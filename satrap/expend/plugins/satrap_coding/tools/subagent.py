"""
编程子代理的角色, 工具权限和独立工作流

探索角色按父会话的实时状态收窄到内置只读工具, 执行角色继承有效工具和审批约束,
同步和异步入口共用委派参数及批量结果契约
"""
from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any, Callable, Generic, Literal, NotRequired, TypedDict, TypeVar, cast
import traceback, uuid

from satrap.core.framework.Base.execution.errors import ModelCallError
from satrap.core.framework.Base.execution.engine import run_async, run_sync
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.core.utils.TCBuilder import AsyncToolsManager, ToolsManager, tool_error
from satrap.core.APICall.LLMCall import AsyncLLM, LLM
from satrap.core.framework.Base import (
    AsyncModelWorkflowFramework,
    ModelWorkflowFramework,
)
from .async_read import AsyncGlobFilesTool, AsyncGrepFilesTool, AsyncListDirTool, AsyncReadFileTool
from .sync_read import GlobFilesTool, GrepFilesTool, ListDirTool, ReadFileTool
from .code_nav import AsyncCodeNavTool, CodeNavTool
from .approval import _parse_integer_argument
from .constants import _SUBAGENT_PROMPT

from satrap.core.log import logger

_LLMT = TypeVar("_LLMT", LLM, AsyncLLM)
_ManagerT = TypeVar("_ManagerT", ToolsManager, AsyncToolsManager)
_SubagentRole = Literal["explore", "worker"]
_MAX_TASKS = 32
_EXPLORE_TIMEOUT_SECONDS = 120
_MAX_EXPLORE_TIMEOUT_SECONDS = 3 * 60 * 60
DEFAULT_SUBAGENT_CONCURRENCY = 3
"""未配置时, 同一异步会话可同时运行的子代理数"""
MAX_SUBAGENT_CONCURRENCY = 32
"""同一异步会话可配置的并发上限"""
_DELEGATION_TOOLS = frozenset({"subagent", "sub_agent", "subagent_control"})
_READ_ONLY_TOOLS = frozenset({
    ReadFileTool, ListDirTool, GlobFilesTool, GrepFilesTool,
    AsyncReadFileTool, AsyncListDirTool, AsyncGlobFilesTool, AsyncGrepFilesTool,
    CodeNavTool, AsyncCodeNavTool,
})
_EXPLORE_PROMPT = "你负责一个独立的只读调研任务。只读文件和搜索，不修改环境。返回发现、依据和未解决的问题。"


@dataclass(frozen=True)
class _SubagentRequest:
    """通过输入校验的子任务与执行范围"""

    tasks: list[str]
    """任务正文, 顺序与调用者输入一致"""
    batch: bool
    """是否以数组传入, 决定返回结构"""
    role: _SubagentRole
    """解析默认值后的工具范围和执行角色"""
    max_turns: int
    """单项任务的工具迭代轮数上限"""
    timeout_seconds: int | None
    """探索任务取得运行名额后的时限, 执行角色为 None"""


class _ExploreResult(TypedDict):
    """一项探索任务的终态结果"""

    index: int
    """任务在输入数组中的序号, 从 1 开始"""
    task: str
    """原始任务正文, 用于关联结果"""
    status: Literal["completed", "failed", "timed_out"]
    """任务正常结束, 执行失败或超过时限"""
    summary: NotRequired[str]
    """正常结束时的子代理最终回答"""
    error: NotRequired[str]
    """失败时供父代理使用的错误说明"""


class _SubAgentToolCore(_ToolBase):
    """同步与异步委派工具的共同声明及参数校验"""

    tool_name = "subagent"
    """供模型调用的编程子代理工具名"""
    description = "在独立上下文中委派任务。explore 用于只读调研并支持批量；worker 用于单项实现并沿用父会话审批。"
    """说明角色用途及批量任务的适用范围"""
    params_dict = {
        "task": {
            "anyOf": [
                {"type": "string", "minLength": 1},
                {"type": "array", "minItems": 1, "maxItems": _MAX_TASKS, "items": {"type": "string", "minLength": 1}},
            ],
            "description": "一项完整任务或多个相互独立的只读任务, 每项写明背景和预期输出",
        },
        "role": {"type": "string", "enum": ["explore", "worker"],
                 "description": "explore 只读调研, worker 单项执行, 省略时单项用 worker, 数组用 explore"},
        "tools": {"type": "array", "items": {"type": "string"},
                  "description": "可选工具白名单, 在父会话与角色允许的范围内进一步收窄"},
        "system_prompt": {"type": "string", "description": "可选角色指令, 工具范围仍由角色和父会话决定"},
        "max_turns": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20, "description": "每项任务最大工具迭代轮数"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": _MAX_EXPLORE_TIMEOUT_SECONDS,
                            "description": "explore 每项任务的时限秒数, 省略时为 120"},
    }
    """向模型公开的角色选择, 工具白名单和执行限制"""

    @staticmethod
    def _prepare_request(
        task: str | list[str], role: str, max_turns: int | float | str, timeout_seconds: int | None,
    ) -> _SubagentRequest | str:
        """
        解析委派参数和角色默认值

        参数:
        - task: 单项任务文本或按顺序提供的独立任务数组
        - role: 指定 explore 或 worker, 空字符串表示按输入形态选择
        - max_turns: 单项工具迭代轮数限制
        - timeout_seconds: 可选探索时限, 省略时使用默认秒数

        返回:
        - 可执行的请求或既有轮数错误文本; 其他无效输入抛出 ValueError
        """
        turns, error = _parse_integer_argument(max_turns, "max_turns", minimum=1, maximum=100)
        if error is not None or turns is None:
            return error or "错误: max_turns 无效"
        batch = isinstance(task, list)
        if not isinstance(task, (str, list)):
            raise ValueError("task 必须是任务文本或任务数组")
        tasks = task.copy() if isinstance(task, list) else [task]
        if not 1 <= len(tasks) <= _MAX_TASKS or any(not isinstance(text, str) or not text.strip() for text in tasks):
            raise ValueError(f"task 必须包含 1 至 {_MAX_TASKS} 项非空任务文本")
        selected = role or ("explore" if batch else "worker")
        if selected not in ("explore", "worker"):
            raise ValueError("role 必须是 explore 或 worker")
        if selected == "worker" and (batch or timeout_seconds is not None):
            raise ValueError("worker 仅支持单项任务, timeout_seconds 仅用于 explore")
        if selected == "explore":
            if timeout_seconds is None:
                timeout_seconds = _EXPLORE_TIMEOUT_SECONDS
            timeout_seconds, error = _parse_integer_argument(
                timeout_seconds, "timeout_seconds", minimum=1, maximum=_MAX_EXPLORE_TIMEOUT_SECONDS,
            )
            if error is not None or timeout_seconds is None:
                raise ValueError(error or "timeout_seconds 无效")
        return _SubagentRequest(tasks, batch, selected, turns, timeout_seconds)

    def _input_error(self, error: ValueError) -> dict[str, object]:
        """
        报告无法启动的委派请求

        参数:
        - error: 参数或工具范围错误

        返回:
        - 可供父代理修正的工具失败结果
        """
        logger.warning("[编程子代理] 委派参数或工具范围无效")
        return tool_error(self.get_tool_name(), str(error), "invalid_arguments")


def _explore_error(index: int, task: str, context_id: str, error: Exception) -> _ExploreResult:
    """
    将单项探索失败转换为可汇总结果

    参数:
    - index: 输入顺序中的任务序号, 从 1 开始
    - task: 原始任务正文
    - context_id: 子工作流标识, 用于诊断关联
    - error: 任务抛出的执行异常

    返回:
    - 带任务序号和安全错误说明的失败结果
    """
    if isinstance(error, TimeoutError) or (isinstance(error, ModelCallError) and error.info.code == "network_timeout"):
        logger.warning(f"[编程子代理] 探索任务超时, context_id={context_id}, index={index}")
        return {"index": index, "task": task, "status": "timed_out", "error": "子任务执行超时"}
    stack = "".join(traceback.format_tb(error.__traceback__))
    logger.error(f"[编程子代理] 探索任务失败, context_id={context_id}, index={index}: {type(error).__name__}\n{stack}")
    message = error.info.text if isinstance(error, ModelCallError) else "子任务执行失败, 请查看诊断日志"
    return {"index": index, "task": task, "status": "failed", "error": message}


def _explore_output(request: _SubagentRequest, results: list[_ExploreResult]) -> str | dict[str, object]:
    """
    根据输入形态返回探索结果

    参数:
    - request: 原委派请求, 用于识别单项或批量调用
    - results: 按输入顺序排列的各项终态

    返回:
    - 单项调用返回文本, 批量返回带总状态的逐项结果
    """
    if not request.batch:
        return results[0].get("summary", results[0].get("error", ""))
    return {"ok": all(result["status"] == "completed" for result in results), "role": "explore", "results": results}


class _SubAgentCore(Generic[_LLMT, _ManagerT]):
    """为每个子代理创建限定工具视图和独立上下文标识"""

    def __init__(
        self,
        llm: _LLMT,
        tools_manager: _ManagerT,
        system_prompt: str,
        tools: list[str] | None = None,
        *,
        role: _SubagentRole = "worker",
    ):
        """
        初始化 _CodingSubAgent

        参数:
        - llm: 模型实例
        - tools_manager: 工具管理器实例
        - system_prompt: 可选角色指令, 空字符串使用角色默认提示
        - tools: 可选工具白名单, None 表示继承角色和父会话共同允许的工具
        - role: 决定子代理的工具范围, 默认 worker
        """
        parent_tools = dict(tools_manager.tools)
        parent_guard = tools_manager.effectiveness_guard
        allowed = {
            name: tool for name, tool in parent_tools.items()
            if name not in _DELEGATION_TOOLS and (
                role == "worker" or (type(tool) in _READ_ONLY_TOOLS
                                     and (not isinstance(tool, (CodeNavTool, AsyncCodeNavTool)) or tool.configured))
            )
            and tool.assert_tool() and tool.is_enabled() and (parent_guard is None or parent_guard(name))
        }
        if tools is not None:
            if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
                raise ValueError("tools 必须是工具名称数组")
            unavailable = [name for name in tools if name not in allowed]
            if unavailable:
                raise ValueError(f"子代理工具不可用: {', '.join(unavailable)}")
            allowed = {name: allowed[name] for name in tools}

        sub_manager = type(tools_manager)()
        sub_manager.tools.update(cast(Any, allowed))
        # 保存已选工具的身份, 调用时重新核对父管理器的启用和替代状态
        def still_available(name: str) -> bool:
            """
            按父管理器实时检查子代理工具

            参数:
            - name: 子代理尝试调用或公布的工具名

            返回:
            - 原工具仍存在且有效时为 True
            """
            tool = allowed.get(name)
            guard = tools_manager.effectiveness_guard
            return (tool is not None and tools_manager.tools.get(name) is tool and tool.is_enabled()
                    and (guard is None or guard(name)))

        sub_manager.effectiveness_guard = still_available
        sub_manager.tool_call_start = tools_manager.tool_call_start
        sub_manager.tool_call_end = tools_manager.tool_call_end
        self.llm = llm
        self.tools_manager = sub_manager
        self.role = role
        """执行开始时确定的工具范围与流程"""
        if role == "explore":
            self.system_prompt = f"{_EXPLORE_PROMPT}\n\n{system_prompt}" if system_prompt else _EXPLORE_PROMPT
        else:
            self.system_prompt = system_prompt or _SUBAGENT_PROMPT
        self.context_id = f"coding_sub_{uuid.uuid4().hex[:8]}"


class _CodingSubAgent(_SubAgentCore[LLM, ToolsManager]):
    """独立上下文的子代理 (自定义 system prompt / 工具白名单 / 迭代上限)"""

    def forward(self, task: str, max_turns: int = 20, *, deadline: float | None = None) -> str:
        """
        执行 `forward` 操作

        参数:
        - task: 任务描述
        - max_turns: 最大轮数
        - deadline: 探索任务的绝对单调时钟时限, None 表示不设额外时限

        返回:
        - str: 执行 `forward` 操作
        """
        sub = ModelWorkflowFramework(
            self.llm,
            context_id=self.context_id,
            tools_manager=self.tools_manager,
            system_prompt=self.system_prompt,
            persist_context=False,
        )
        if self.role == "explore":
            result = run_sync(sub, user_input=task, max_iterations=max_turns, recoverable=False, deadline=deadline)
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError("探索任务已到达执行时限")
            return result
        return sub.tools_agent(task, max_iterations=max_turns)


class _AsyncCodingSubAgent(_SubAgentCore[AsyncLLM, AsyncToolsManager]):
    """异步独立上下文的子代理"""

    _workflow: AsyncModelWorkflowFramework | None = None
    """第一次执行时创建, 后台补充任务可复用已提交的子会话历史"""

    async def forward(
        self, task: str, max_turns: int = 20, *, take_followups: Callable[[], list[str]] | None = None,
        on_model_request: Callable[[], None] | None = None,
    ) -> str:
        """
        执行 `forward` 操作

        参数:
        - task: 任务描述
        - max_turns: 最大轮数
        - take_followups: 后台探索每次请求模型前取走待处理指令, 默认无补充输入
        - on_model_request: 后台模型请求准备完成时确认本步补充指令已消费

        返回:
        - str: 执行 `forward` 操作
        """
        sub = self._workflow
        if sub is None:
            sub = AsyncModelWorkflowFramework(
                self.llm,
                context_id=self.context_id,
                tools_manager=self.tools_manager,
                system_prompt=self.system_prompt,
                persist_context=False,
            )
            await sub.initialize()
            self._workflow = sub
        if self.role == "explore":
            if take_followups is not None:
                return await run_async(sub, user_input=task, callback=False, max_iterations=max_turns,
                                       recoverable=False, take_followups=take_followups, on_model_request=on_model_request)
            return await sub.full_agent(task, callback=False, max_iterations=max_turns)
        return await sub.tools_agent(task, max_iterations=max_turns)
