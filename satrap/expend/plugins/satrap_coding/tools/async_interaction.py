"""
异步用户询问与命令执行工具

复用公共业务规则, 根据操作性质协调会话交互与文件执行
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from satrap.core.approval.policy import PermissionEngine
from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.core.utils.TCBuilder import AsyncTool, AsyncToolsManager, tool_error
from .sync_interaction import ShellTool, _shell_definition
from satrap.edictum import AsyncSimpleSession
from .validation import require_bound_session
from .subagent import (
    _AsyncCodingSubAgent, _ExploreResult, _SubAgentToolCore, _explore_error, _explore_output,
)
from .subagent_jobs import SubagentJobs
from .subagent_control import DurableSubagents, control_error
from .subagent_models import SubagentModels
from .subagent_store import SubagentControlError
from .shell_jobs import ShellJobs
from .approval import _parse_integer_argument, _ask_user_async, _approve_async
from .paths import _tool_root, _resolve_path, _execution_guard, _full_access
from .shell import _prepare_shell

from satrap.core.log import logger

class AsyncAskUserTool(AsyncTool):
    """向用户询问请求 (异步)"""

    tool_name = "ask_user"
    description = "缺少必要信息或需要用户确认时，提出一个问题并等待回答；可提供 2-3 个常用选项"
    params_dict = {
        "question": {"type": "string", "minLength": 1, "description": "要问用户的问题"},
        "options": {"type": "array", "maxItems": 3, "items": {"type": "string", "minLength": 1}, "description": "可选回答；不需要选项时省略"},
    }

    def __init__(self) -> None:
        """初始化 AsyncAskUserTool"""
        super().__init__()
        self._session: AsyncSimpleSession | None = None

    async def execute(self, question: str, options: list[str] | None = None) -> str:
        """
        异步向用户询问并返回回复

        参数:
        - question: 需要用户回答的问题
        - options: 推荐选项, 默认 None 表示不提供选项

        返回:
        - 用户回复或需要回复的说明; 未绑定会话时抛出 RuntimeError
        """
        session = require_bound_session(self._session, self.tool_name)
        answer = await _ask_user_async(session, question, options)
        if answer is None:
            return (
                "需要用户回复: "
                + question
                + " (未配置 user_input_provider, 请回复后继续)"
            )
        return f"用户回复: {answer}"

    def _bind(self, session: AsyncSimpleSession) -> None:
        """
        在工具注册前绑定所属会话

        参数:
        - session: 工具后续执行使用的会话
        """
        self._session = session


class AsyncShellTool(AsyncTool):
    """执行本机 shell 命令 (异步), 按 user/auto/full-access 决定审批"""

    tool_name = "shell"
    description = ShellTool.description
    params_dict = {
        "command": {"type": "string", "minLength": 1, "description": "要执行的完整命令"},
        "cwd": {"type": "string", "default": "", "description": "工作目录；省略表示当前会话工作区"},
        "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 120, "description": "超时秒数"},
        "shell": {"type": "string", "enum": ["auto", "powershell", "cmd", "bash", "sh"], "default": "auto", "description": "命令解释器"},
    }

    def __init__(
        self, engine: PermissionEngine, allowed_env: frozenset[str] = frozenset(),
        default_timeout: int = 120, *, jobs: ShellJobs | None = None,
    ) -> None:
        """
        初始化 AsyncShellTool

        参数:
        - engine: 执行引擎
        - allowed_env: 本会话 shell 子进程显式放行的环境变量名
        - default_timeout: 省略执行参数时使用的超时秒数
        - jobs: 当前插件的后台 Shell 注册表, None 表示只开放前台调用
        """
        super().__init__()
        self.engine = engine
        self.allowed_env = allowed_env
        self.default_timeout = default_timeout
        self.params_dict = {**self.params_dict, "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": default_timeout, "description": "超时秒数"}}
        self._jobs = jobs
        if jobs is not None:
            self.params_dict["background"] = {"type": "boolean", "default": False,
                                               "description": "等待审批及实际启动后返回 job_id, 命令在后台继续"}
            self.description += "设置 background=true 启动后台命令，随后可用 shell_control 读取结果。"
        self._session: AsyncSimpleSession | None = None

    def get_tool_defined(self) -> dict[str, Any]:
        """
        返回当前实例的 Shell 模型调用定义

        返回:
        - dict[str, Any]: 仅命令必填的工具定义
        """
        return _shell_definition(super().get_tool_defined(), self.default_timeout)

    async def execute(
        self,
        command: str,
        cwd: str = "",
        timeout: int | float | str | None = None,
        shell: str = "auto",
        *, background: bool = False,
    ) -> str | dict[str, object]:
        """
        异步审批并执行 Shell 命令

        参数:
        - command: 待审批的 Shell 命令
        - cwd: 工作目录, 默认空字符串表示工作区根目录
        - timeout: 超时秒数, None 表示使用实例配置, 范围 1-3600
        - shell: Shell 类型, 默认 auto 按系统选择
        - background: 是否在确认进程实际启动后将其交给后台任务表

        返回:
        - 执行结果, 参数错误或审批拒绝说明; 未绑定会话时抛出 RuntimeError
        """
        # Step.1 检查会话绑定并准备命令参数
        session = require_bound_session(self._session, self.tool_name)
        from . import _run_shell

        if type(background) is not bool or (background and self._jobs is None):
            return tool_error(self.tool_name, "后台执行参数无效或当前会话未注册后台 Shell", "invalid_arguments")

        timeout_value, error = _parse_integer_argument(
            self.default_timeout if timeout is None else timeout,
            "timeout",
            minimum=1,
            maximum=3600,
        )
        if error is not None or timeout_value is None:
            return error or "错误: timeout 无效"
        try:
            root = _tool_root(self)
            workdir_path = _resolve_path(cwd, root, full_access=_full_access(self)) if cwd else root
            args, risk, description = _prepare_shell(command, shell, root, workdir_path)
            check = _execution_guard(self, self.engine, workdir_path)
            check()
            allowed_env = self.allowed_env
        except (OSError, ValueError) as e:
            logger.warning(f"[satrap_coding] Shell 准备失败: {e}")
            return f"错误: {e}"
        # Step.2 请求命令执行审批
        action: dict[str, Any] = {"command": command, "argv": args, "interpreter": args[0], "cwd": str(workdir_path),
                                  "timeout": timeout_value, "allowed_env": sorted(allowed_env)}
        if background:
            action["background"] = True
            description = f"后台运行: {description}"
        allowed, message = await _approve_async(session, self.engine, "shell", risk, description, action=action, tool_name=self.tool_name)
        if not allowed:
            return message
        if background and self._jobs is not None:
            try:
                return await self._jobs.start(args, workdir_path, timeout_value, allowed_env, check)
            except ValueError as error:
                logger.warning("[编程插件] 后台 Shell 未受理")
                return tool_error(self.tool_name, str(error), "background_start_failed")
        # Step.3 在实际执行线程内核验来源与权限后运行固定参数
        cancelled = threading.Event()

        def run() -> str:
            """紧邻启动本机进程执行最终复核"""
            try:
                check()
                return _run_shell(args, workdir_path, timeout_value, allow=allowed_env, cancelled=cancelled)
            except (OSError, ValueError) as error:
                logger.warning(f"[satrap_coding] Shell 执行取消: {error}")
                return f"执行已取消: {error}"
        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled.set()
            raise

    def _bind(self, session: AsyncSimpleSession) -> None:
        """
        在工具注册前绑定所属会话

        参数:
        - session: 工具后续执行使用的会话
        """
        self._session = session


class AsyncSubAgentTool(_SubAgentToolCore, AsyncTool):
    """异步委派单项任务或在会话并发限制内完成只读探索"""

    description = (
        _SubAgentToolCore.description + "设置 background=true 可启动后台探索，返回的 job_id 供 subagent_control 使用。"
    )
    params_dict: dict[str, Any] = {
        **_SubAgentToolCore.params_dict,
        "background": {"type": "boolean", "default": False,
                       "description": "后台执行只读探索并立即返回 job_id, 仅支持 explore"},
    }

    def __init__(self, llm: AsyncLLM, tools_manager: AsyncToolsManager, *, jobs: SubagentJobs | None = None,
                 durable: DurableSubagents | None = None, role_models: SubagentModels | None = None) -> None:
        """
        初始化 AsyncSubAgentTool

        参数:
        - llm: 模型实例
        - tools_manager: 工具管理器实例
        - jobs: 与控制工具共享的会话任务表, 独立构造时创建自己的任务表
        - durable: 宿主共享的子会话目录, 独立内存实例省略
        - role_models: 当前安装的角色模型设置, 省略时普通角色继承父模型
        """
        super().__init__(role_models=role_models)
        self.llm = llm
        self.tools_manager = tools_manager
        self._jobs = jobs if jobs is not None else SubagentJobs()
        self._slots = self._jobs.slots
        """同一会话工具实例的共享并发名额, 多批任务共同使用"""
        self._durable = durable
        """当前父会话的子代理持久化入口"""
        self.recovery_policy = "retry" if durable is not None else "manual"
        """只有具备持久化委派去重的工具允许恢复父步骤"""

    async def execute(
        self,
        task: str | list[str],
        tools: list[str] | None = None,
        system_prompt: str = "",
        max_turns: int | float | str = 20,
        *,
        role: str = "",
        timeout_seconds: int | None = None,
        background: bool = False,
    ) -> str | dict[str, object]:
        """
        异步执行角色限定的子任务

        参数:
        - task: 一项任务文本或多项相互独立的只读任务数组
        - tools: 可选工具白名单, 省略时使用父会话和角色共同允许的工具
        - system_prompt: 可选角色指令, 省略时使用角色默认提示
        - max_turns: 最大工具迭代轮数, 范围 1-100, 默认 20
        - role: explore、worker 或已启用的 advance_worker, 省略时按任务输入形态选择
        - timeout_seconds: 可选探索时限秒数, 默认 120, 从取得并发名额开始计时
        - background: 是否脱离父轮次执行只读探索, 启用时默认选择 explore

        返回:
        - 持久子会话执行结果或批量结果, 独立内存实例保留文本返回
        """
        try:
            if type(background) is not bool:
                raise ValueError("background 必须是布尔值")
            if background and role not in ("", "explore"):
                raise ValueError("后台任务仅支持 explore 角色")
            if background:
                role = "explore"
            request = self._prepare_request(task, role, max_turns, timeout_seconds)
            if isinstance(request, str):
                return request
            parent = self._durable.session.llm if self._durable is not None else self.llm
            llm, model_name = self._role_models.select(request.role, parent)
            agents = [_AsyncCodingSubAgent(llm, self.tools_manager, system_prompt, tools, role=request.role,
                                           model_config_name=model_name)
                      for _ in request.tasks]
            if self._durable is not None:
                async with self._durable.store.async_lock:
                    self._durable.register(request, list(agents), system_prompt, background=background,
                                           before_create=self._jobs.reserve_slot if background else None)
                    if background and request.timeout_seconds is not None:
                        return self._jobs.start(request.tasks, agents, request.max_turns, request.timeout_seconds)
            if background and request.timeout_seconds is not None:
                return self._jobs.start(request.tasks, agents, request.max_turns, request.timeout_seconds)
            if self._durable is not None:
                async def run(index: int, text: str, agent: _AsyncCodingSubAgent) -> _ExploreResult:
                    """为持久化前台任务获取会话共享名额并支持用户可恢复暂停"""
                    assert agent.persistence is not None
                    agent_id = str(agent.persistence[1]["id"])
                    current_task = asyncio.current_task()
                    if current_task is not None:
                        self._jobs._foreground[agent_id] = (agent, current_task)
                    try:
                        async with self._slots:
                            return await agent.run_persistent(index, text, request.max_turns, request.timeout_seconds)
                    except asyncio.CancelledError:
                        if agent._pause_requested:
                            agent._pause_requested = False
                            res = agent.persistent_result(index, text)
                            res["paused_by_user"] = True
                            res["error"] = (
                                "已由用户手动暂停，状态已保存为可恢复检查点；"
                                "请向用户说明当前进展，未经用户确认请勿重新委派。"
                            )
                            return res
                        raise
                    finally:
                        if current_task is not None and self._jobs._foreground.get(agent_id) == (agent, current_task):
                            self._jobs._foreground.pop(agent_id, None)

                results = await asyncio.gather(*(
                    run(index, text, agent)
                    for index, (text, agent) in enumerate(zip(request.tasks, agents, strict=True), 1)
                ))
                return _explore_output(request, results)
        except SubagentControlError as error:
            return control_error(self.tool_name, error)
        except ValueError as error:
            return self._input_error(error)

        if request.timeout_seconds is None:
            async with self._slots:
                return await agents[0].forward(request.tasks[0], request.max_turns)

        results = await asyncio.gather(*(
            self._run_exploration(index, description, agent, request.max_turns, request.timeout_seconds)
            for index, (description, agent) in enumerate(zip(request.tasks, agents), 1)
        ))
        return _explore_output(request, results)

    async def _run_exploration(
        self, index: int, task: str, agent: _AsyncCodingSubAgent, max_turns: int, timeout_seconds: int,
    ) -> _ExploreResult:
        """
        在共享并发限制内执行一项只读探索

        参数:
        - index: 任务在输入中的序号, 从 1 开始
        - task: 输入任务正文
        - agent: 已限定工具范围的异步子代理
        - max_turns: 此任务的工具轮数上限
        - timeout_seconds: 实际执行时限, 排队时间不计入

        返回:
        - 可与同批任务独立收集的终态结果
        """
        async with self._slots:
            try:
                async with asyncio.timeout(timeout_seconds):
                    summary = await agent.forward(task, max_turns)
                return {"index": index, "task": task, "status": "completed", "summary": summary}
            except Exception as error:
                return _explore_error(index, task, agent.context_id, error)
