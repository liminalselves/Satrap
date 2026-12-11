"""连接子会话目录、宿主工作区和同步控制工具"""

from __future__ import annotations

from pathlib import Path
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Callable, cast
import json
import sqlite3

from satrap.core.APICall.LLMCall import AsyncLLM, LLM
from satrap.core.log import logger
from satrap.core.plugin_interop.environment import current_worktree_id, environment_snapshot
from satrap.core.utils.TCBuilder import Tool, tool_error

from .background import background_owner
from .subagent import _CodingSubAgent, _AsyncCodingSubAgent, _SubagentRequest
from .subagent_models import SubagentModels
from .subagent_store import SubagentControlError, SubagentStartRequired, SubagentStore


CONTROL_PARAMS: dict[str, Any] = {
    "operation": {"type": "string", "enum": ["status", "wait", "cancel", "message", "list", "resume"]},
    "job_id": {"type": "string", "description": "既有后台批次标识"},
    "agent_id": {"type": "string", "description": "稳定的子会话标识"},
    "run_id": {"type": "string", "description": "指定执行轮次, resume 必填"},
    "index": {"type": "integer", "minimum": 1, "maximum": 32, "description": "批次内从 1 开始的序号"},
    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 60, "default": 30},
    "instructions": {"type": "string", "minLength": 1, "description": "message 的补充任务正文"},
    "scope": {"type": "string", "enum": ["jobs", "agents"], "default": "jobs"},
    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
    "cursor": {"type": "string", "description": "子会话列表的 next_cursor"},
}
"""同步和异步控制工具共用的参数协议"""


_Agent = _CodingSubAgent | _AsyncCodingSubAgent


def has_pending_messages(status: dict[str, Any]) -> bool:
    """
    判断已完成轮次是否留有需要单独接续的补充消息

    参数:
    - status: 子会话目录返回的轮次状态

    返回:
    - 至少有一条尚未绑定到模型步骤的消息时为 True
    """
    return any(entry["status"] == "queued" for entry in status.get("messages", ()))


class DurableSubagents:
    """当前会话内的持久化子代理目录及工作流构造器"""

    def __init__(self, session: Any, workspace: Path, store: SubagentStore, *,
                 role_models: SubagentModels | None = None):
        """
        绑定会话和持久子会话目录

        参数:
        - session: 提供当前模型、工具和宿主环境的父会话
        - workspace: 宿主未绑定工作区时采用的插件配置工作区
        - store: 父会话拥有的子会话目录
        - role_models: 当前安装的托管模型资源, 用于恢复历史模型
        """
        self.session = session
        """提供本次操作有效配置的父会话"""
        self.workspace = workspace
        """插件默认工作区, 任务工作树绑定优先"""
        self.store = store
        """父会话所属的子会话目录"""
        self._role_models = role_models or SubagentModels({}, None)
        """按存档的配置名称重建历史子会话模型"""

    def _workspace(self) -> Path:
        """读取当前实际绑定的规范工作区"""
        return (environment_snapshot(self.session).workspace_root or self.workspace).resolve()

    def register(
        self, request: _SubagentRequest, agents: list[_Agent], system_prompt: str, *, background: bool = False,
        before_create: Callable[[], None] | None = None,
    ) -> None:
        """
        固定每个子代理的持久身份和原始权限范围

        参数:
        - request: 已验证的任务和执行限制
        - agents: 按输入顺序创建的子代理
        - system_prompt: 用户传入的可选补充角色指令
        - background: 是否使用异步后台只读边界
        - before_create: 新委派登记前的调度容量检查
        """
        options = {"role": request.role, "tools": sorted(agents[0].tools_manager.tools),
                   "system_prompt": system_prompt, "max_turns": request.max_turns,
                   "timeout_seconds": request.timeout_seconds, "background": background,
                   "model": getattr(agents[0].llm, "model", None)}
        if agents[0].model_config_name:
            options["model_config"] = agents[0].model_config_name
        _, rows = self.store.register(request.tasks, options, self._workspace(), current_worktree_id(),
                                      before_create=before_create)
        for agent, row in zip(agents, rows, strict=True):
            agent.bind_persistence(self.store, {**row, "run_id": row["initial_run_id"]})

    def require_workspace(self, row: dict[str, Any]) -> None:
        """校验执行使用原工作区及未被释放的工作树"""
        try:
            workspace = self._workspace()
            available = (str(workspace) == row["workspace"] and current_worktree_id() == row["worktree_id"]
                         and workspace.is_dir())
        except (OSError, RuntimeError) as error:
            raise SubagentControlError("workspace_unavailable", "子代理的原工作区已不可用") from error
        if not available:
            raise SubagentControlError("workspace_unavailable", "请在该子代理的原工作区或工作树执行")

    @asynccontextmanager
    async def scoped_workspace(self, row: dict[str, Any]) -> AsyncIterator[None]:
        """
        通过宿主临时绑定子代理原工作区, 并在期间持有工作树租约

        参数:
        - row: 已通过父会话和调用者归属核验的子会话记录
        """
        binder = getattr(self.session, "bind_subagent_workspace", None)
        if binder is None:
            self.require_workspace(row)
            yield
            return
        async with binder(row["worktree_id"], row["workspace"]):
            self.require_workspace(row)
            yield

    def make_agent(self, row: dict[str, Any], *, asynchronous: bool) -> _Agent:
        """从当前有效工具重新构造存量子会话, 范围不超出原授权"""
        self.require_workspace(row)
        options = json.loads(row["options"])
        llm = self.saved_model(options)
        args = (self.session.tools_manager, options["system_prompt"], options["tools"])
        settings = {"role": options["role"], "restrict_current": True, "model_config_name": options.get("model_config") or ""}
        agent: _Agent
        if asynchronous:
            agent = _AsyncCodingSubAgent(cast(AsyncLLM, llm), *args, **settings)
        else:
            agent = _CodingSubAgent(cast(LLM, llm), *args, **settings)
        agent.bind_persistence(self.store, row)
        return agent

    def saved_model(self, options: dict[str, Any]) -> LLM | AsyncLLM:
        """
        重建或预检旧子会话的命名模型, 在排队前发现模型引用已失效

        参数:
        - options: 已通过归属校验的持久子会话选项

        返回:
        - 已选定的实际模型客户端
        """
        return self._role_models.restore(options.get("model_config") or "", self.session.llm,
                                         reader=getattr(self.session, "plugin_model_manager", None))

    def target(
        self, agent_id: str, job_id: str, index: int | None, run_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """按新标识或既有批次索引定位有权限的控制目标"""
        if agent_id and (job_id or index is not None):
            raise ValueError("agent_id 不能和 job_id 或 index 同时使用")
        owner = background_owner()
        row = self.store.get(agent_id, owner=owner) if agent_id else self.store.for_job(job_id, owner, index)
        return row, self.store.describe(row, run_id)

    @staticmethod
    def resume_target(
        row: dict[str, Any], status: dict[str, Any], run_id: str, execute: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """恢复当前可继续的轮次, 并发请求返回同一轮状态"""
        if not run_id or run_id != row["run_id"]:
            raise SubagentControlError("run_conflict", "resume 需要当前未完成的 run_id")
        state = status["status"]
        if state in {"running", "queued", "completed", "needs_attention"}:
            return status
        if state not in {"failed", "interrupted"}:
            raise SubagentControlError("run_conflict", "该轮已取消或已超时")
        return execute()


def control_error(tool: str, error: Exception) -> dict[str, Any]:
    """记录子会话控制失败并输出约定的错误类型"""
    logger.warning(f"[编程子代理] 控制作业失败: {error}")
    return tool_error(tool, str(error), error.code if isinstance(error, SubagentControlError) else "invalid_arguments")


class SubagentControlTool(Tool):
    """同步查询、补充和恢复子会话, 执行型操作阻塞到本轮返回"""

    tool_name = "subagent_control"
    """主代理调用的工具名称"""
    description = "查询子代理会话、发补充消息或恢复中断轮次。同步执行时等待本轮结果。"
    """公布同步可用的控制操作"""
    params_dict = {**CONTROL_PARAMS, "operation": {"type": "string", "enum": ["status", "message", "list", "resume"]}}
    """同步工具不开放后台等待或取消入口"""

    def __init__(self, durable: DurableSubagents):
        """
        绑定同步子会话控制工具

        参数:
        - durable: 当前会话内可访问的子会话目录
        """
        super().__init__()
        self._durable = durable
        """拥有子代理的父会话"""

    def execute(
        self, operation: str, job_id: str = "", *, agent_id: str = "", run_id: str = "",
        index: int | None = None, instructions: str = "", scope: str = "jobs", limit: int = 20,
        cursor: str = "", timeout_seconds: int = 30,
    ) -> dict[str, Any]:
        """
        对持久化子代理执行同步操作

        参数:
        - operation: 查询, 分页, 发消息或恢复
        - job_id: 共用协议中的后台批次标识, 同步入口没有后台批次
        - agent_id: 子会话标识
        - run_id: 可选查询轮次, 恢复时必填
        - index: 共用协议中的后台批次索引
        - instructions: 发送给子代理的补充任务
        - scope: agents 分页查询子会话, jobs 查询后台批次
        - limit: 每页会话上限
        - cursor: 上页返回的 next_cursor
        - timeout_seconds: 异步 wait 专用参数

        返回:
        - 子代理状态, 执行结果或结构化错误
        """
        durable = self._durable
        try:
            if operation == "list":
                return (durable.store.page(background_owner(), limit, cursor) if scope == "agents"
                        else {"ok": True, "jobs": []})
            row, status = durable.target(agent_id, job_id, index, run_id)
            if operation == "status":
                return status
            if operation == "message":
                if run_id or not instructions.strip():
                    raise ValueError("message 需要非空 instructions, 目标为同一子代理的最新轮次")
                try:
                    row, message_id, fresh = durable.store.message(row, instructions, allow_start=False)
                except SubagentStartRequired:
                    durable.require_workspace(row)
                    durable.saved_model(json.loads(row["options"]))
                    row, message_id, fresh = durable.store.message(row, instructions)
                if not fresh:
                    return {**durable.store.describe(row), "message": {"message_id": message_id, "status": "queued"}}
                return {**self._run(row), "message": {"message_id": message_id, "status": "applied"}}
            if operation == "resume":
                if status["status"] == "completed" and run_id == row["run_id"] and has_pending_messages(status):
                    durable.require_workspace(row)
                    successor = durable.store.continue_pending(row)
                    if successor is not None:
                        return self._run(successor)
                return durable.resume_target(row, status, run_id, lambda: self._run(row))
            raise ValueError("同步控制仅支持 list、status、message 或 resume")
        except (ValueError, OSError, sqlite3.Error) as error:
            return control_error(self.tool_name, error)

    def _run(self, row: dict[str, Any]) -> dict[str, Any]:
        """用当前宿主配置执行同步轮次"""
        agent = cast(_CodingSubAgent, self._durable.make_agent(row, asynchronous=False))
        options = json.loads(row["options"])
        return dict(agent.run_persistent(row["position"], row["task"], options["max_turns"], options["timeout_seconds"]))
