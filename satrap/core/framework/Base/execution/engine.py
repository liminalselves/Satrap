"""
工作流统一执行协议与原生 I/O 驱动

普通与可恢复模式共用模型和工具循环, 仅执行记录与提交策略不同,
动态 JSON 字段限于模型请求和步骤存储边界, 固定指令与工作流使用明确类型
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from contextlib import nullcontext
import asyncio
import inspect
import copy
from time import monotonic
from typing import Any, Callable, Generator, TYPE_CHECKING, TypedDict, Unpack, cast
from uuid import uuid4

from satrap.core.type.model import RequestContextBlock

from satrap.core.utils.context.request import freeze_request_blocks, serialize_request_blocks, restore_request_blocks, compose_agent_system_suffix
from satrap.core.utils.context import PreparedModelContext
from satrap.core.type.model import LLMCallResponse, LLMErrorInfo, TokenUsage
from satrap.core.log import logger

from satrap.core.utils.media import user_media_content, freeze_tool_result, project_messages
from .errors import ModelCallError
from satrap.core.call_context import bind_tool_workflow
from .store import RunStore, RunConflictError, RunNeedsAttention, async_storage_lock, fingerprint
from .flow import ModelStep, agent_flow
from .inbox import TurnInputStore, capture_job_result_collection, lease_for_run
from .tool_protocol import ToolProtocolFilter, filter_model_response

if TYPE_CHECKING:
    from ..async_workflow import AsyncModelWorkflowFramework
    from ..sync_workflow import ModelWorkflowFramework

    Workflow = ModelWorkflowFramework | AsyncModelWorkflowFramework


class ExecutionOptions(TypedDict, total=False):
    """同步和异步驱动器传入共用循环的可选参数"""

    user_input: str | None
    run_id: str | None
    reserved_run_id: str | None
    """宿主预留标识, 已存在时按同一任务恢复"""
    stream: bool
    callback: bool
    thinking: str
    img_urls: list[str] | None
    video_urls: list[str] | None
    max_iterations: int
    recoverable: bool
    initial_response: LLMCallResponse | None
    request_blocks: tuple[RequestContextBlock, ...]
    take_followups: Callable[[], list[str]] | None
    """非持久化执行在模型轮次边界接收的补充输入"""
    on_model_request: Callable[[], None] | None
    """模型请求准备完成后确认非持久化输入已纳入本次请求"""


@dataclass
class FreezeInput:
    """在执行记录创建前固定用户媒体, 异步驱动使用工作线程"""

    text: str
    images: list[str] | None
    videos: list[str] | None


@dataclass
class Prepare:
    """准备本轮模型上下文与工具定义"""

    step: ModelStep
    tools: list[dict[str, Any]] | None
    images: list[str] | None
    request_blocks: tuple[RequestContextBlock, ...]
    system_suffix: str = ""


@dataclass
class InvokeModel:
    """调用模型或消费兼容接口提供的首次响应"""

    request: dict[str, Any]
    stream: bool
    callback: bool
    initial_response: LLMCallResponse | None = None
    final: bool = False
    """收尾正文通过完整性检查后再发送, 允许丢弃失败的尝试"""


@dataclass
class InvokeTool:
    """使用工作流工具管理器执行单个调用"""

    call: dict[str, Any]
    messages: list[dict[str, Any]]
    task_id: str
    """本轮工具归属的执行 ID, 可恢复执行沿用持久化任务 ID"""
    step_key: str | None
    """可恢复执行的步骤键, 供有持久化幂等入口的工具使用"""
    collected_results: list[str] = field(default_factory=list[str])
    """工具显式等待并返回的后台结果通知, 与步骤结果同时保存"""


@dataclass
class Reload:
    """重新加载已提交历史, 可在成功后生成检查点"""

    checkpoint: bool = False


@dataclass
class RecordUsage:
    """保存模型请求的上下文准备统计与真实用量"""

    prepared: PreparedModelContext
    usage: TokenUsage | None


@dataclass
class Commit:
    """将完整一轮消息交给上下文存储, 不创建执行记录"""

    messages: list[dict[str, Any]]


@dataclass
class ReplaceHistory:
    """为兼容执行器预先保存的用户消息补齐固定媒体"""

    messages: list[dict[str, Any]]


Action = FreezeInput | Prepare | InvokeModel | InvokeTool | Reload | RecordUsage | Commit | ReplaceHistory


def configuration(wf: Workflow) -> str:
    """
    计算用于恢复校验的配置指纹, 不保存 API 密钥

    参数:
    - wf: 提供当前模型, 工具和插件配置的工作流

    返回:
    - 配置与工具实现的摘要字符串
    """
    model = {key: getattr(wf.llm, key, None) for key in (
        "model", "base_url", "temperature", "top_p", "max_tokens",
        "supports_visual_input", "supports_native_video_input", "video_frame_interval", "thinking_fields", "omit_none_thinking_fields",
    )}
    if getattr(wf.llm, "api_type", "chat_completions") != "chat_completions":
        model["api_type"] = wf.llm.api_type
    if getattr(wf.llm, "supports_native_video_input", False) and getattr(wf.llm, "native_video_transport", "data_url") != "data_url":
        model["native_video_transport"] = wf.llm.native_video_transport
    tools: list[dict[str, Any]] = []
    registry = cast(dict[str, Any], wf.tools_manager.tools)
    for name, tool in sorted(registry.items()):
        try:
            source = inspect.getsource(cast(Any, type(tool)))
        except (OSError, TypeError):
            source = f"{type(tool).__module__}.{type(tool).__qualname__}"
        tools.append({"name": name, "source": source, "enabled": tool.is_enabled(),
                      "definition": tool.get_tool_defined(), "owner": tool.owner_plugin,
                      "recovery": getattr(tool, "recovery_policy", "manual")})
    return fingerprint({"model": model, "tools": tools, "plugins": getattr(wf, "recovery_plugin_fingerprint", ""),
                        "default_agent_prompt_enabled": wf.default_agent_prompt_enabled})


def prepared_metadata(prepared: PreparedModelContext) -> dict[str, Any]:
    """
    提取上下文准备统计, 不复制消息正文

    参数:
    - prepared: 完整上下文准备结果

    返回:
    - 可持久化的统计字段字典
    """
    return {field.name: getattr(prepared, field.name) for field in fields(prepared) if field.name != "messages"}


def restore_prepared(metadata: dict[str, Any]) -> PreparedModelContext:
    """
    从已保存统计重建上下文准备对象

    参数:
    - metadata: 保存的统计字段, 兼容旧执行记录

    返回:
    - 消息列表为空的准备对象, 仅用于重建用量统计
    """
    return PreparedModelContext(**{"messages": [], **metadata})


def execute(
    wf: Workflow, *, user_input: str | None = "", run_id: str | None = None,
    reserved_run_id: str | None = None,
    stream: bool = False, callback: bool = True, thinking: str = "default",
    img_urls: list[str] | None = None, max_iterations: int = 10,
    video_urls: list[str] | None = None,
    recoverable: bool = True, initial_response: LLMCallResponse | None = None,
    request_blocks: tuple[RequestContextBlock, ...] = (),
    take_followups: Callable[[], list[str]] | None = None,
    on_model_request: Callable[[], None] | None = None,
) -> Generator[Action, Any, str]:
    """
    驱动共用 Agent 循环, 按固定策略选择是否持久化步骤

    参数:
    - wf: 提供模型, 上下文和工具的工作流
    - user_input: 本轮用户输入, 默认空字符串; None 用于已有用户消息的兼容调用
    - run_id: 待恢复任务 ID, 默认 None 表示新任务
    - reserved_run_id: 宿主预留的新任务或恢复标识, 不与 run_id 同时使用
    - stream: 是否使用流式模型调用, 默认 False
    - callback: 是否回传模型内容, 默认 True
    - thinking: 模型思考强度, 默认 default 不发送思考参数
    - img_urls: 附加图片地址, 默认 None
    - video_urls: 附加视频地址, 默认 None
    - max_iterations: 最大工具轮数, 默认 10, 0 表示不限轮数, 负数按 1 处理
    - recoverable: 是否记录执行步骤, 默认 True; workflow 入口显式传入自身配置
    - initial_response: 已取得的首次模型响应, 默认 None, 仅用于非持久化兼容执行
    - request_blocks: 本轮固定资料, 默认空元组, 恢复时使用任务保存的快照
    - take_followups: 非持久化循环在模型轮次边界读取的补充输入, 默认不读取
    - on_model_request: 请求已准备好时发布输入消费状态, 默认无回调

    返回:
    - 固定执行指令生成器, 成功时返回最终回答, 失败或取消向外传播
    """
    if run_id is not None and not recoverable:
        raise ValueError("普通执行不能恢复任务")
    if reserved_run_id is not None and (not recoverable or run_id is not None):
        raise ValueError("预留任务标识只用于可恢复执行, 不可同时指定恢复标识")
    if initial_response is not None and recoverable:
        raise ValueError("已有模型响应不能作为可恢复任务的起点")
    if take_followups is not None and recoverable:
        raise ValueError("可恢复任务不能接收未持久化的补充输入")
    resuming = run_id is not None
    store = RunStore(wf.ctx.db_path, wf.ctx.conversation_id) if recoverable else None
    # Step.1 获取执行权并准备新任务或恢复输入
    with store.claim() if store is not None else nullcontext():
        if store is not None and reserved_run_id is not None:
            with store.connect() as db:
                if db.execute("SELECT 1 FROM agent_runs WHERE scope=? AND id=?",
                              (store.scope, reserved_run_id)).fetchone():
                    run_id, resuming = reserved_run_id, True
        payload: dict[str, Any] = {
            "user_input": user_input, "stream": stream, "thinking": thinking,
            "img_urls": img_urls, "max_iterations": max_iterations,
            "origin": getattr(wf, "recovery_origin", {}),
            "context_start": len(wf.ctx.get_context()),
            "request_blocks": serialize_request_blocks(freeze_request_blocks(request_blocks)),
        }
        if run_id is None and (img_urls or video_urls):
            content = yield FreezeInput(user_input or "", img_urls, video_urls)
            if user_input is None:
                history = copy.deepcopy(wf.ctx.get_context())
                for message in reversed(history):
                    if message.get("role") == "user":
                        existing = message.get("content", "")
                        parts = existing if isinstance(existing, list) else [{"type": "text", "text": existing}]
                        message["content"] = parts + [part for part in content[1:] if part not in parts]
                        break
                else:
                    raise ValueError("媒体输入需要关联用户消息")
                yield ReplaceHistory(history)
            else:
                payload["user_input"] = content
            payload["img_urls"] = None
        context_fingerprint = ""
        if store is not None:
            yield Reload()
            config = configuration(wf)
            payload["context_start"] = len(wf.ctx.get_context())
            if run_id is None:
                run_id = store.create(payload, store.history_signature(), config, run_id=reserved_run_id)
            else:
                run = store.get(run_id)
                if run["status"] == "completed":
                    wf.last_run_id = run_id
                    wf.reset_context_stats()
                    with store.connect() as db:
                        keys = db.execute("SELECT step_key FROM agent_steps WHERE run_id=? AND kind='model' AND status='completed' ORDER BY CAST(substr(step_key,7) AS INTEGER)", (run_id,)).fetchall()
                    for row in keys:
                        completed = store.step(run_id, row["step_key"])
                        if completed is not None and "_prepared" in completed["input"]:
                            usage_data = completed["result"].get("usage")
                            yield RecordUsage(restore_prepared(completed["input"]["_prepared"]),
                                              TokenUsage(**usage_data) if usage_data is not None else None)
                    yield Reload(checkpoint=True)
                    return run["result"] or ""
                if run["status"] == "cancelled":
                    raise RunConflictError("已取消任务不能恢复")
                if reserved_run_id is not None and run["status"] == "running":
                    store.update(run_id, status="interrupted")   # 已取得独占执行权, 先结算旧执行者留下的运行状态
                if run["context_fingerprint"] != store.history_signature():
                    raise RunConflictError("会话历史已修改, 请创建新任务或分支")
                if run["config_fingerprint"] != config:
                    raise RunConflictError("模型或工具配置已改变, 不能恢复旧任务")
                payload = run["payload"]
                store.update(run_id, status="running")
            context_fingerprint = store.get(run_id)["context_fingerprint"]
        wf.last_run_id = run_id
        task_id = run_id or uuid4().hex
        wf.reset_context_stats()
        frozen_blocks = restore_request_blocks(payload.get("request_blocks", []))
        lease = lease_for_run(wf.ctx.conversation_id, payload.get("origin")) if store is not None else None
        inbox = TurnInputStore(store) if store is not None and (lease is not None or resuming) else None

        def continue_after_reply(key: str) -> bool:
            """
            判断提前返回的答复之后是否还有已记录或待处理的输入

            参数:
            - key: 下一模型请求的步骤标识, 恢复时优先遵循已记录步骤
            """
            if store is None or run_id is None:
                return False
            if resuming and store.step(run_id, key) is not None:
                return True
            if lease is None or inbox is None:
                return False
            if inbox.pending(lease.turn_id, lease.variant_index):
                return True
            lease.seal()
            return False

        flow = agent_flow(payload["user_input"], payload["max_iterations"], take_followups=take_followups,
                          continue_after_reply=continue_after_reply if lease is not None or resuming else None)
        step = next(flow)
        # Step.2 执行模型与工具步骤, 仅可恢复模式读取和保存执行记录
        try:
            while True:
                request: dict[str, Any] = {}
                if store is not None and context_fingerprint != store.history_signature():
                    raise RunConflictError("执行期间会话历史已改变, 已停止后续步骤")
                saved = store.step(run_id, step.key) if store is not None and run_id is not None else None
                inputs = ()
                if isinstance(step, ModelStep) and inbox is not None and run_id is not None:
                    if step.final and lease is not None:
                        lease.seal()
                    if saved is not None:
                        inputs = tuple(inbox.saved_step(run_id, step.key))
                    elif lease is not None:
                        if not step.final:
                            lease.accepting = True   # 恢复运行跨过已记录步骤后才接收新输入
                        inputs = tuple(inbox.pending(lease.turn_id, lease.variant_index))
                    step.messages.extend(item.model_message() for item in inputs)
                if saved is not None and saved["status"] == "completed":
                    value = saved["result"]
                    if isinstance(step, ModelStep) and not value.get("tool_protocol_leak"):
                        scanner = ToolProtocolFilter()
                        content = scanner.feed(value.get("content") or "", final=True)
                        if scanner.leaked:
                            value = {**value, "content": content, "tool_protocol_leak": True}
                elif isinstance(step, ModelStep):
                    seeded = initial_response if step.key == "model:0" else None
                    if saved is None and seeded is None:
                        tools = None if step.final else wf.tools_manager.get_tools_definitions()
                        catalog = wf.skill_runtime.catalog(wf) if wf.skill_runtime is not None else ""
                        system_suffix = compose_agent_system_suffix(
                            catalog, final=step.final, default_agent_prompt_enabled=wf.default_agent_prompt_enabled,
                        )
                        if step.repair_final:
                            system_suffix += "\n上一条收尾输出包含工具协议。只用自然语言汇报已有结果和剩余事项。"
                        prepared = yield Prepare(step, tools, payload["img_urls"], frozen_blocks, system_suffix)
                        request = {"messages": prepared.messages, "tools": tools,
                                   "thinking": payload["thinking"], "img_urls": payload["img_urls"],
                                   "_prepared": prepared_metadata(prepared)}
                        if store is not None and run_id is not None:
                            store.start_model_step(run_id, step.key, request, inputs=inputs, input_lease=lease)
                            if lease is not None:
                                for item in inputs:
                                    lease.notify(replace(item, turn_id=lease.turn_id, variant_index=lease.variant_index, step_key=step.key))
                    elif saved is not None and store is not None and run_id is not None:
                        request, _ = store.model_request(run_id, step.key)
                    if on_model_request is not None:
                        on_model_request()
                    response = yield InvokeModel(request, payload["stream"], callback, seeded, final=step.final)
                    if not isinstance(response, LLMCallResponse):
                        raise ModelCallError("模型调用失败")
                    if response.error_info is not None:
                        raise ModelCallError(response.error_info)
                    if response.tool_protocol_leak:
                        logger.warning(f"[Agent 执行] 已隔离正文中的工具协议, context_id={wf.ctx.conversation_id}, step={step.key}")
                    value = asdict(response)
                    if store is not None and run_id is not None:
                        store.finish_step(run_id, step.key, value)
                else:
                    if store is not None and run_id is not None:
                        if saved is None:
                            tool = wf.tools_manager.tools.get(step.call.get("name", ""))
                            policy = getattr(tool, "recovery_policy", "manual")
                            store.start_step(run_id, step.key, "tool", step.call, policy)
                        elif saved["recovery_policy"] == "approved_retry":
                            store.consume_retry(run_id, step.key)
                        elif saved["recovery_policy"] != "retry":
                            raise RunNeedsAttention(f"工具步骤 {step.key} 的执行结果未知, 请确认是否重试")
                    action = InvokeTool(step.call, step.messages, task_id, step.key if store is not None else None)
                    value = yield action
                    if store is not None and run_id is not None:
                        store.finish_step(run_id, step.key, value, collected=action.collected_results)
                if isinstance(step, ModelStep):
                    stored_request = saved["input"] if saved is not None and saved["status"] == "completed" else request
                    if "_prepared" in stored_request:
                        usage = TokenUsage(**value["usage"]) if value.get("usage") is not None else None
                        yield RecordUsage(restore_prepared(stored_request["_prepared"]), usage)
                try:
                    step = flow.send(value)
                except StopIteration as ended:
                    messages, result = ended.value
                    # Step.3 成功后提交整轮消息, 可恢复模式同时提交任务完成状态
                    if store is not None and run_id is not None:
                        store.commit_messages(run_id, messages, result)
                        yield Reload(checkpoint=True)
                    else:
                        yield Commit(messages)
                    return result
        except BaseException as exc:
            if store is not None and run_id is not None and store.get(run_id)["status"] != "completed":
                state = "needs_attention" if isinstance(exc, RunNeedsAttention) else (
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else
                    "interrupted" if not isinstance(exc, Exception) else "failed")
                store.update(run_id, status=state, error=str(exc))
            raise


def _request_kwargs(request: dict[str, Any]) -> dict[str, Any]:
    """
    提取模型调用参数并去掉内部统计字段

    参数:
    - request: 已准备或从执行记录恢复的模型请求

    返回:
    - 模型参数字典, thinking 为 off 时不显式传递该字段
    """
    return {key: value for key, value in request.items() if key not in {"messages", "_prepared"} and (key != "thinking" or value != "default")}


async def _run_async_scoped(
    wf: AsyncModelWorkflowFramework, *, storage_lock: asyncio.Lock | None = None,
    **kwargs: Unpack[ExecutionOptions],
) -> str:
    """
    原生异步执行共用 Agent 指令

    参数:
    - wf: 已完成初始化的异步工作流
    - storage_lock: 并发子工作流共用的存储边界, 模型及工具调用期间不持有
    - kwargs: execute 的可选参数, recoverable 默认 True, 普通入口须显式传入 False

    返回:
    - 最终模型回答, 执行失败或取消时抛出异常
    """
    driver = execute(wf, **kwargs)
    storage = storage_lock if storage_lock is not None else nullcontext()
    try:
        async with storage:
            action = next(driver)
        while True:
            if isinstance(action, FreezeInput):
                value = await asyncio.to_thread(user_media_content, action.text, action.images, action.videos, wf.llm)
            elif isinstance(action, Prepare):
                value = await wf.ctx.prepare_model_context(llm=wf.llm, pending_messages=action.step.messages,
                                                           tools=action.tools, img_urls=action.images, request_blocks=action.request_blocks, system_suffix=action.system_suffix)
                from satrap.core.log.debug.hooks import record_debug

                record_debug("context_preparation", "end", metadata={"context_id": wf.ctx.conversation_id, **prepared_metadata(value)})
            elif isinstance(action, InvokeTool):
                with bind_tool_workflow(wf, action.messages, task_id=action.task_id, step_key=action.step_key), capture_job_result_collection(action.collected_results):
                    tool_message, tool_result = await wf.tools_manager.execute_tool_call(action.call)
                value = (tool_message, await asyncio.to_thread(freeze_tool_result, tool_result, wf.llm))
            elif isinstance(action, Commit):
                async with storage:
                    value = await wf.ctx._commit_turn_messages(action.messages)
            elif isinstance(action, ReplaceHistory):
                async with storage:
                    value = await wf.ctx.replace_messages(action.messages)
            elif isinstance(action, Reload):
                async with storage:
                    value = await wf.ctx.load_context()
                    if action.checkpoint:
                        await wf.ctx._maybe_auto_checkpoint()
            elif isinstance(action, RecordUsage):
                wf._record_context_request(action.prepared, action.usage)
                async with storage:
                    value = await wf.ctx.record_model_usage(action.prepared, action.usage)
            elif isinstance(action, InvokeModel):
                value = None
                request = {**action.request, "messages": await asyncio.to_thread(project_messages, action.request.get("messages", []), True, wf.llm)}
                if action.stream and action.initial_response is None:
                    scanner = ToolProtocolFilter()
                    async for event in wf.llm.stream_call(request["messages"], **_request_kwargs(request)):
                        if event.kind == "error":
                            raise ModelCallError(event.error_info or LLMErrorInfo("model_call_failed", "模型调用失败"))
                        if event.kind == "done":
                            value = event.response
                        elif event.kind == "content_delta":
                            delta = scanner.feed(event.delta)
                            if action.callback and not action.final and delta:
                                await wf._content_callback(delta)
                        elif action.callback and event.kind == "thinking_delta" and wf.return_thinking:
                            await (wf.thinking_callback or wf._content_callback)(event.delta)
                    value, delta = _finish_stream_text(action, value, scanner)
                    if action.callback and delta:
                        await wf._content_callback(delta)
                else:
                    value = action.initial_response or await wf.llm.call(request["messages"], **_request_kwargs(request))
                    if isinstance(value, LLMCallResponse) and value.error_info is not None:
                        raise ModelCallError(value.error_info)
                    if isinstance(value, LLMCallResponse):
                        value = filter_model_response(value)
                        if action.callback:
                            if wf.return_thinking and value.thinking:
                                await (wf.thinking_callback or wf._content_callback)(value.thinking)
                            if not action.final or not (value.tool_protocol_leak or value.tool_calls):
                                await wf._content_callback(value.content)
            else:
                raise RuntimeError("未知执行指令")
            async with storage:
                action = driver.send(value)
    except StopIteration as ended:
        return ended.value
    except BaseException as exc:
        async with storage:
            try:
                driver.throw(exc)
            finally:
                driver.close()
        raise


def _run_sync_scoped(
    wf: ModelWorkflowFramework, *, deadline: float | None = None, **kwargs: Unpack[ExecutionOptions],
) -> str:
    """
    原生同步执行共用 Agent 指令

    参数:
    - wf: 同步工作流
    - deadline: 可选绝对单调时钟时间, 到期后停止启动后续步骤
    - kwargs: execute 的可选参数, recoverable 默认 True, 普通入口须显式传入 False

    返回:
    - 最终模型回答, 执行失败或取消时抛出异常
    """
    driver = execute(wf, **kwargs)
    try:
        action = next(driver)
        while True:
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError("同步工作流已到达执行时限")
            if isinstance(action, FreezeInput):
                value = user_media_content(action.text, action.images, action.videos, wf.llm)
            elif isinstance(action, Prepare):
                value = wf.ctx.prepare_model_context(llm=wf.llm, pending_messages=action.step.messages,
                                                     tools=action.tools, img_urls=action.images, request_blocks=action.request_blocks, system_suffix=action.system_suffix)
                from satrap.core.log.debug.hooks import record_debug

                record_debug("context_preparation", "end", metadata={"context_id": wf.ctx.conversation_id, **prepared_metadata(value)})
            elif isinstance(action, InvokeTool):
                with bind_tool_workflow(wf, action.messages, task_id=action.task_id, step_key=action.step_key):
                    tool_message, tool_result = wf.tools_manager.execute_tool_call(action.call)
                value = (tool_message, freeze_tool_result(tool_result, wf.llm))
            elif isinstance(action, Commit):
                value = wf.ctx._commit_turn_messages(action.messages)
            elif isinstance(action, ReplaceHistory):
                value = wf.ctx.replace_messages(action.messages)
            elif isinstance(action, Reload):
                value = wf.ctx.load_context()
                if action.checkpoint:
                    wf.ctx._maybe_auto_checkpoint()
            elif isinstance(action, RecordUsage):
                wf._record_context_request(action.prepared, action.usage)
                value = wf.ctx.record_model_usage(action.prepared, action.usage)
            elif isinstance(action, InvokeModel):
                value = None
                request = {**action.request, "messages": project_messages(action.request.get("messages", []), True, wf.llm)}
                if action.stream and action.initial_response is None:
                    scanner = ToolProtocolFilter()
                    for event in wf.llm.stream_call(request["messages"], **_request_kwargs(request)):
                        if event.kind == "error":
                            raise ModelCallError(event.error_info or LLMErrorInfo("model_call_failed", "模型调用失败"))
                        if event.kind == "done":
                            value = event.response
                        elif event.kind == "content_delta":
                            delta = scanner.feed(event.delta)
                            if action.callback and not action.final and delta:
                                wf._content_callback(delta)
                        elif action.callback and event.kind == "thinking_delta" and wf.return_thinking:
                            (wf.thinking_callback or wf._content_callback)(event.delta)
                    value, delta = _finish_stream_text(action, value, scanner)
                    if action.callback and delta:
                        wf._content_callback(delta)
                else:
                    value = action.initial_response or wf.llm.call(request["messages"], **_request_kwargs(request))
                    if isinstance(value, LLMCallResponse) and value.error_info is not None:
                        raise ModelCallError(value.error_info)
                    if isinstance(value, LLMCallResponse):
                        value = filter_model_response(value)
                        if action.callback:
                            if wf.return_thinking and value.thinking:
                                (wf.thinking_callback or wf._content_callback)(value.thinking)
                            if not action.final or not (value.tool_protocol_leak or value.tool_calls):
                                wf._content_callback(value.content)
            else:
                raise RuntimeError("未知执行指令")
            action = driver.send(value)
    except StopIteration as ended:
        return ended.value
    except BaseException as exc:
        try:
            driver.throw(exc)
        finally:
            driver.close()
        raise


def _finish_stream_text(action: InvokeModel, value: object, scanner: ToolProtocolFilter) -> tuple[object, str]:
    """
    同步和异步驱动共用流式收尾, 最终正文检查通过后才发布

    参数:
    - action: 当前模型执行指令, 指定是否为收尾请求
    - value: 流结束事件返回的完整响应
    - scanner: 本次增量正文的过滤状态

    返回:
    - 可持久化的模型响应和本次可安全发送的剩余正文
    """
    tail = scanner.feed("", final=True)
    if not isinstance(value, LLMCallResponse):
        return value, ""
    value = filter_model_response(value, partial_leak=scanner.leaked)
    if action.final:
        return value, "" if value.tool_protocol_leak or value.tool_calls or value.error_info else value.content
    return value, tail


async def run_async(wf: AsyncModelWorkflowFramework, *, storage_lock: asyncio.Lock | None = None,
                    **kwargs: Unpack[ExecutionOptions]) -> str:
    """
    在工作流媒体与取消作用域中执行异步任务

    参数:
    - wf: 实际异步工作流
    - storage_lock: 共享数据库的子工作流用于协调异步上下文读写, 默认沿用普通入口
    - kwargs: 执行参数

    返回:
    - 最终模型回复
    """
    from satrap.core.utils.media_store import media_scope
    from satrap.core.utils.media_frames import cancellable_media
    if storage_lock is None and wf.ctx.persistent and str(wf.ctx.db_path) != ":memory:":
        storage_lock = async_storage_lock(wf.ctx.db_path)
    with media_scope(wf.ctx.db_path, wf.ctx.conversation_id), cancellable_media():
        return await _run_async_scoped(wf, storage_lock=storage_lock, **kwargs)


def run_sync(wf: ModelWorkflowFramework, *, deadline: float | None = None, **kwargs: Unpack[ExecutionOptions]) -> str:
    """
    在工作流媒体与取消作用域中执行同步任务

    参数:
    - wf: 实际同步工作流
    - deadline: 可选绝对单调时钟时间, 当前阻塞操作返回后检查
    - kwargs: 执行参数

    返回:
    - 最终模型回复
    """
    from satrap.core.utils.media_store import media_scope
    from satrap.core.utils.media_frames import cancellable_media
    with media_scope(wf.ctx.db_path, wf.ctx.conversation_id), cancellable_media():
        return _run_sync_scoped(wf, deadline=deadline, **kwargs)
