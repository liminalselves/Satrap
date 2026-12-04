"""
编程子代理的角色, 工具权限和独立工作流

探索角色按父会话的实时状态收窄到内置只读工具, 执行角色继承有效工具和审批约束,
同步和异步入口共用委派参数及批量结果契约
"""
from __future__ import annotations

from dataclasses import dataclass
from time import monotonic, time
from typing import Any, Callable, Generic, Literal, NotRequired, TypedDict, TypeVar, cast
import asyncio, traceback, uuid

from satrap.core.framework.Base.execution.errors import ModelCallError
from satrap.core.framework.Base.execution.engine import run_async, run_sync
from satrap.core.framework.Base.execution.inbox import TurnInputLease, bind_turn_inputs
from satrap.core.framework.Base.execution.store import RunConflictError, fingerprint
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
from .subagent_models import SubagentModels, SubagentRole
from .subagent_store import SubagentControlError, SubagentStore

from satrap.core.log import logger

_LLMT = TypeVar("_LLMT", LLM, AsyncLLM)
_ManagerT = TypeVar("_ManagerT", ToolsManager, AsyncToolsManager)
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
    role: SubagentRole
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
    status: Literal["completed", "failed", "timed_out", "queued", "running", "interrupted", "needs_attention", "cancelled"]
    """任务正常结束, 执行失败或超过时限"""
    summary: NotRequired[str]
    """正常结束时的子代理最终回答"""
    error: NotRequired[str]
    """失败时供父代理使用的错误说明"""
    agent_id: NotRequired[str]
    """持久化子会话的标识"""
    run_id: NotRequired[str]
    """负责生成本项结果的执行轮次"""
    messages: NotRequired[list[dict[str, str]]]
    """本轮收到的补充指令标识及其处理状态"""
    step_id: NotRequired[str]
    """结果未知且需要用户确认的工具检查点标识"""
    model_config: NotRequired[str]
    """持久子会话显式选择的模型配置名称"""
    model: NotRequired[str]
    """建立子会话时实际使用的上游模型标识"""
    paused_by_user: NotRequired[bool]
    """是否由用户在前端触发了可恢复暂停"""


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

    def __init__(self, *, role_models: SubagentModels | None = None) -> None:
        """
        初始化当前安装代次可见的委派角色

        参数:
        - role_models: 当前插件模型设置, 独立工具省略时沿用父模型
        """
        super().__init__()
        self._role_models = role_models or SubagentModels({}, None)
        """为每个委派角色解析可用模型"""
        if self._role_models.expose_advance_worker:
            self.params_dict = {
                **self.params_dict,
                "role": {"type": "string", "enum": ["explore", "worker", "advance_worker"],
                         "description": "explore 只读调研, worker 和 advance_worker 均为单项执行并沿用父会话审批, "
                                        "省略时单项用 worker, 数组用 explore"},
            }
            self.description = f"{self.description} advance_worker 同样用于单项实现并沿用父会话审批。"

    @staticmethod
    def _prepare_request(
        task: str | list[str], role: str, max_turns: int | float | str, timeout_seconds: int | None,
    ) -> _SubagentRequest | str:
        """
        解析委派参数和角色默认值

        参数:
        - task: 单项任务文本或按顺序提供的独立任务数组
        - role: 指定 explore、worker 或 advance_worker, 空字符串表示按输入形态选择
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
        if selected not in ("explore", "worker", "advance_worker"):
            raise ValueError("未知子代理角色")
        if selected != "explore" and (batch or timeout_seconds is not None):
            raise ValueError("执行角色仅支持单项任务, timeout_seconds 仅用于 explore")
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


def _is_timeout(error: Exception) -> bool:
    """统一识别执行时限和模型请求超时"""
    return isinstance(error, TimeoutError) or isinstance(error, ModelCallError) and error.info.code == "network_timeout"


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
    if _is_timeout(error):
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
        result = results[0]
        if "agent_id" in result:
            return {**result, "ok": result["status"] == "completed", "role": request.role}
        return result.get("summary", result.get("error", ""))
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
        role: SubagentRole = "worker",
        restrict_current: bool = False,
        model_config_name: str = "",
    ):
        """
        初始化 _CodingSubAgent

        参数:
        - llm: 模型实例
        - tools_manager: 工具管理器实例
        - system_prompt: 可选角色指令, 空字符串使用角色默认提示
        - tools: 可选工具白名单, None 表示继承角色和父会话共同允许的工具
        - role: 决定子代理的工具范围, 默认 worker
        - restrict_current: 接续时取原白名单和当前授权的交集, 新委派仍拒绝无效名称
        - model_config_name: 本子会话选定的命名模型配置, 空值表示继承父模型
        """
        parent_tools = dict(tools_manager.tools)
        parent_guard = tools_manager.effectiveness_guard
        allowed = {
            name: tool for name, tool in parent_tools.items()
            if name not in _DELEGATION_TOOLS and (
                role != "explore" or (type(tool) in _READ_ONLY_TOOLS
                                     and (not isinstance(tool, (CodeNavTool, AsyncCodeNavTool)) or tool.configured))
            )
            and tool.assert_tool() and tool.is_enabled() and (parent_guard is None or parent_guard(name))
        }
        if tools is not None:
            if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
                raise ValueError("tools 必须是工具名称数组")
            unavailable = [name for name in tools if name not in allowed]
            if unavailable and not restrict_current:
                raise ValueError(f"子代理工具不可用: {', '.join(unavailable)}")
            allowed = {name: allowed[name] for name in tools if name in allowed}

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
        self.model_config_name = model_config_name
        """供持久化与恢复使用的逻辑模型配置名称"""
        self.tools_manager = sub_manager
        self.role = role
        """执行开始时确定的工具范围与流程"""
        if role == "explore":
            self.system_prompt = f"{_EXPLORE_PROMPT}\n\n{system_prompt}" if system_prompt else _EXPLORE_PROMPT
        else:
            self.system_prompt = system_prompt or _SUBAGENT_PROMPT
        self.context_id = f"coding_sub_{uuid.uuid4().hex[:8]}"
        self.persistence: tuple[SubagentStore, dict[str, Any]] | None = None
        """持久化子会话及其当前预留执行, 独立内存实例为空"""
        self._pause_requested: bool = False
        """是否由用户触发了可恢复暂停"""

    def bind_persistence(self, store: SubagentStore, anchor: dict[str, Any]) -> None:
        """绑定子会话目录中已校验的执行记录"""
        self.context_id = store.runs_scope(anchor["id"])
        self.persistence = store, anchor

    def persistent_options(self) -> tuple[dict[str, Any], TurnInputLease]:
        """构造可恢复执行所需的数据库、输入租约以及作用域"""
        assert self.persistence is not None
        store, row = self.persistence
        return (
            {"context_id": self.context_id, "db_path": str(store.parent.database), "recoverable": True},
            TurnInputLease(self.context_id, store.turn_id(row["run_id"]), 0, lambda _: None),
        )

    def recovery_fingerprint(self) -> str:
        """绑定持久请求的角色提示、目录和后台权限模式"""
        assert self.persistence is not None
        _, row = self.persistence
        return fingerprint([row["options"], row["workspace"], row["worktree_id"]])

    def record_failure(self, error: Exception) -> None:
        """记录时限等引擎外状态, 执行冲突交由控制入口读取活动状态"""
        assert self.persistence is not None
        store, row = self.persistence
        if isinstance(error, RunConflictError):
            message = str(error)
            if "配置" in message or "历史" in message:
                raise SubagentControlError("configuration_changed", message) from error
            if "正在执行" in message or "其他进程" in message:
                return
        if _is_timeout(error):
            store.finish(row, "timed_out")
        elif not isinstance(error, SubagentControlError):
            store.finish(row, "failed")

    def persistent_result(self, index: int, task: str, error: Exception | None = None) -> _ExploreResult:
        """返回稳定标识和本轮状态, 运行异常按现有探索工具约定记录"""
        assert self.persistence is not None
        store, anchor = self.persistence
        row = store.get_by_id(anchor["id"])
        result = store.describe(row, anchor["run_id"])
        if error is not None and result["status"] in {"failed", "timed_out"}:
            result["error"] = _explore_error(index, task, self.context_id, error).get("error")
        return cast(_ExploreResult, {**result, "index": index, "task": task})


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

    def run_persistent(self, index: int, task: str, max_turns: int, timeout: int | None) -> _ExploreResult:
        """在原子会话内同步执行或恢复已预留的轮次"""
        assert self.persistence is not None
        store, row = self.persistence
        existing = self.persistent_result(index, task)
        if existing["status"] in {"completed", "cancelled", "timed_out", "needs_attention"}:
            return existing
        options, lease = self.persistent_options()
        try:
            deadline = store.start(row, timeout, self.system_prompt)
            if deadline is not None and deadline <= time():
                raise TimeoutError("探索任务已到达执行时限")
            sub = ModelWorkflowFramework(self.llm, tools_manager=self.tools_manager, **options)
            sub.recovery_origin = {"turn_id": lease.turn_id, "variant_index": 0}
            sub.recovery_plugin_fingerprint = self.recovery_fingerprint()
            with bind_turn_inputs(lease):
                run_sync(sub, user_input=row["input"] or None, max_iterations=max_turns, callback=False,
                         reserved_run_id=row["run_id"],
                         deadline=None if deadline is None else monotonic() + max(0, deadline - time()))
        except SubagentControlError:
            raise
        except Exception as error:
            self.record_failure(error)
            return self.persistent_result(index, task, error)
        next_run = store.continue_pending(row)
        if next_run is not None:
            self.bind_persistence(store, next_run)
            return self.run_persistent(index, task, max_turns, timeout)
        return self.persistent_result(index, task)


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

    async def run_persistent(self, index: int, task: str, max_turns: int, timeout: int | None) -> _ExploreResult:
        """在原子会话内异步执行或恢复已预留的轮次"""
        assert self.persistence is not None
        store, row = self.persistence
        options, lease = self.persistent_options()
        try:
            async with store.async_lock:
                existing = self.persistent_result(index, task)
                if existing["status"] in {"completed", "cancelled", "timed_out", "needs_attention"}:
                    return existing
                deadline = store.start(row, timeout, self.system_prompt)
                if deadline is not None and deadline <= time():
                    raise TimeoutError("探索任务已到达执行时限")
                sub = AsyncModelWorkflowFramework(self.llm, tools_manager=self.tools_manager, **options)
                await sub.initialize()
            sub.recovery_origin = {"turn_id": lease.turn_id, "variant_index": 0}
            sub.recovery_plugin_fingerprint = self.recovery_fingerprint()
            async with asyncio.timeout(None if deadline is None else max(0, deadline - time())):
                with bind_turn_inputs(lease):
                    await run_async(sub, user_input=row["input"] or None, max_iterations=max_turns, callback=False,
                                    reserved_run_id=row["run_id"], storage_lock=store.async_lock)
        except SubagentControlError:
            raise
        except asyncio.CancelledError:
            async with store.async_lock:
                if self._pause_requested:
                    store.pause(row)
                else:
                    store.finish(row, "cancelled")
            raise
        except Exception as error:
            async with store.async_lock:
                self.record_failure(error)
                return self.persistent_result(index, task, error)
        async with store.async_lock:
            next_run = store.continue_pending(row)
            if next_run is None:
                return self.persistent_result(index, task)
        self.bind_persistence(store, next_run)
        return await self.run_persistent(index, task, max_turns, timeout)
