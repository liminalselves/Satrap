"""
平台事件处理管线调度器

将平台消息转换为用户调用并交给目标会话执行,
统一应用限流, 超时, 错误反馈和执行前后处理钩子
"""
from __future__ import annotations

from collections import deque
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
import asyncio
from time import monotonic, time
import inspect
import traceback
from uuid import uuid4
from typing import (
    Any,
    Awaitable,
    Callable,
    List,
    cast,
)

from satrap.core.framework.SessionManager import SessionManager
from satrap.core.framework.providers import BindingState
from satrap.core.call_context import bind_call_origin
from satrap.core.config.platform_policy import normalize_group_whitelist, policy_default
from satrap.core.config.wake_overrides import resolve_wake_settings
from satrap.core.framework.UserManager import UserManager
from satrap.core.pipeline.command_entry import (
    OPERATOR_COMMAND_PLUGINS,
    OPERATOR_REQUIRED_FEEDBACK,
    command_name_from_text,
    extract_command_candidate,
    is_operator_only_command,
)
from satrap.core.pipeline.rate_limiter import RateLimiter
from satrap.core.platform.event import MessageChain, MessageEvent
from satrap.core.components import PlatformComponentType
from satrap.core.conversation import ConversationRoute
from satrap.core.pipeline.wake_policy import WakeDecision, evaluate_wake
from satrap.core.pipeline.wake_window import PendingMessage, WakeWindow
from satrap.core.pipeline.wake_timers import WakeTimers
from satrap.core.pipeline.attachments import AsrResolver, resolve_attachments
from satrap.core.pipeline.input_projection import (
    MEDIA_FAILED_FEEDBACK,
    ProjectedInput,
    media_sources,
    project_input,
    resolve_forwards,
    resolve_quotes,
    select_media,
    select_window_media,
)
from satrap.core.pipeline.media_resolve import resolve_media
from satrap.core.pipeline.manual_wake import ManualWakeRequests, ManualWakeTicket
from satrap.core.pipeline.manual_wake_store import ManualWakeStore, ManualWakeStoreError, SendAttemptRecord
from satrap.core.pipeline.request_diagnostics import RequestDiagnostic, RequestDiagnosticLog
from satrap.core.platform import PlatformAdapter
from satrap.core.group_chat.reply import bind_reply_turn
from satrap.core.type.model import UserCall
from satrap.core.utils.attributes import safe_getattr, safe_getattr_str


from satrap.core.APICall.LLMCall.errors import model_error_info
from satrap.core.log import logger
from satrap.core.log.debug.hooks import record_debug
from satrap.core.utils.validation import positive_timeout


_RECEIPT_TO_REQUEST_STATUS = {"success": "sent", "partial": "partial", "failed": "failed", "unknown": "unknown"}
"""手动请求终态取自发送回执, 错误分支的 detail 优先于反馈消息回执"""

_SETTLEMENT_WAIT_SECONDS = 1.5
"""发送收尾等待上限: 超时先按当时证据归并, 记录保持未确认可被后续确认精化"""
_SETTLEMENT_POLL_SECONDS = 0.05
"""发送收尾等待轮询间隔"""
_FLOW_OBSERVATION_QUEUE_LIMIT = 256
"""单会话串行观察队列上限, 防止 /new 持续结算失败时在上游转移无界积压"""

from satrap.core.platform.onebot.adapter import OneBotAdapter


def _record_command_metric(event: MessageEvent, command_text: str | None) -> None:
    """
    补记已经识别的真实平台命令, 与入站消息共用去重身份

    参数:
    - event: 当前真实消息事件
    - command_text: 已冻结命令, 合成消息或非命令为 None
    """
    if command_text is not None:
        from satrap.core.telemetry.capture import bind_scope, record_message, scope_from_origin

        with bind_scope(service="backend"):
            record_message(scope_from_origin(event.call_origin), event.call_origin.source_message_id,
                           received_at=event.platform_message.received_at, command=True)


class PipelineScheduler:
    """
    消息管线调度器

    接收 MessageEvent, 依次执行:
    来源范围与 preprocessor 链
    停止状态与权限检查
    唤醒词/@ 检查与模型调用限流
    会话路由与整轮执行 (可选会话限时)
    后处理: 兜底发送回复
    """
    def __init__(
        self,
        session_manager: SessionManager,
        rate_limiter: RateLimiter | None = None,
        session_timeout: float | None = 120.0,
        error_feedback: bool = True,
        user_manager: UserManager | None = None,
    ):
        """
        参数:
        - session_manager: 会话管理器实例
        - rate_limiter: 可选的限流器, 传 None 禁用限流
        - session_timeout: 单轮会话执行限时秒数, 默认 120, None 表示不限时
        - error_feedback: 出错/限流时是否发送反馈消息给用户
        - user_manager: 用户管理器, 传 None 禁用上下文路由
        """
        self.session_manager = session_manager
        self.rate_limiter = rate_limiter
        self.session_timeout = None if session_timeout is None else positive_timeout(session_timeout, "session_timeout")
        self.error_feedback = error_feedback
        self.user_manager = user_manager
        self.preprocessors: List[Callable[[MessageEvent], Awaitable[bool] | bool]] = []
        self._session_turns: dict[tuple[int, str, str], tuple[asyncio.Lock, int]] = {}
        self.platform_runtimes: dict[str, tuple[SessionManager, UserManager]] = {}
        self.wake_window = WakeWindow()
        self.wake_timers = WakeTimers(self.wake_window)
        self.manual_wakes = ManualWakeRequests()
        self.manual_wake_store: ManualWakeStore | None = None
        self.request_diagnostics = RequestDiagnosticLog()
        self.asr_resolver: AsrResolver | None = None
        self._flow_manual_tasks: set[asyncio.Task[Any]] = set()
        """已观察手动唤醒的独立结算任务; 串行观察不等待后台 WF, 引用由调度器持有防回收"""

    async def clear_manual_wakes(self, adapter_id: str) -> None:
        """
        撤销平台残留手动请求并把持久化记录推进到停止语义

        参数:
        - adapter_id: 平台实例 ID

        持久化回写在线程池执行: 文件锁争用最多等一个锁超时, 不能在事件循环里同步等待;
        回写失败只告警, 存储不可用不阻断平台停止与热重载
        """
        self.manual_wakes.clear_adapter(adapter_id)
        store = self.manual_wake_store
        if store is not None:
            try:
                await asyncio.to_thread(store.adapter_stopped, adapter_id)
            except (ManualWakeStoreError, OSError) as error:
                logger.warning(
                    f"[PipelineScheduler] 平台停止状态未落盘 adapter={adapter_id}: {type(error).__name__}",
                )
        self.request_diagnostics.clear_adapter(adapter_id)

    def _record_diagnostic(
        self, event: MessageEvent, stage: str, status: str, *, reason_code: str = "", reason: str = "",
        decision: str = "", attachments: str = "", notes: str = "", turn_id: str = "", send_status: str = "",
    ) -> None:
        """
        在决策/限流/补全/模型/发送各阶段就地采集诊断

        参数:
        - event: 当前事件, 定位字段取自冻结的 call_origin
        - stage: wake_decision/rate_limit/projection/model/send
        - status: ok/partial/failed/unknown/dropped/skipped
        - reason_code: 脱敏原因码, 与展示用 reason 分开
        - reason: 展示用原因
        - decision: 判定结果, 缺省与 status 一致
        - attachments: 附件失败或跳过类型摘要
        - notes: 截断等说明
        - turn_id: 关联的发送尝试标识
        - send_status: 发送回执状态

        采集只写进程内环形结构, 不执行阻塞磁盘操作, 失败不影响管线执行
        """
        try:
            origin = event.call_origin
            from satrap.core.log.debug.capture import record_debug

            record_debug(stage, "end", status=status, metadata={"reason_code": reason_code, "reason": reason,
                         "attachments": attachments, "notes": notes, "turn_id": turn_id, "send_status": send_status})
            self.request_diagnostics.record(RequestDiagnostic(
                adapter_id=origin.adapter_id, session_id=event.session_id, actor_id=event.get_sender_id(),
                stage=stage, decision=decision or status, reason=reason, recorded_at=time(), status=status,
                reason_code=reason_code, attachments=attachments, notes=notes, turn_id=turn_id,
                send_status=send_status, message_id=origin.source_message_id, request_id=origin.request_id,
                self_id=origin.self_id,
            ))
        except Exception as error:
            logger.debug(f"[PipelineScheduler] 诊断采集失败 stage={stage}: {type(error).__name__}")

    def _record_rejection(self, event: MessageEvent, stage: str, reason: str, *, send_status: str = "",
                          reason_code: str = "") -> None:
        """在决策/限流拒绝点就地采集环形记录, 采集失败不影响管线执行"""
        self._record_diagnostic(
            event, stage, "dropped", reason_code=reason_code or stage, reason=reason,
            decision="dropped", send_status=send_status,
        )

    async def _update_manual_request(
        self, event: MessageEvent, ticket: ManualWakeTicket, status: str, detail: str, *, refine: bool = False,
    ) -> None:
        """持久化手动请求状态, 落盘失败不阻断业务但必须对运维可见"""
        store = self.manual_wake_store
        if store is None:
            return
        adapter_id = event.call_origin.adapter_id
        try:
            outcome = await asyncio.to_thread(
                store.update_request, adapter_id, ticket.request_id, status, detail, refine=refine,
            )
        except Exception as error:
            logger.warning(
                f"[PipelineScheduler] 手动请求状态回写异常 adapter={adapter_id} "
                f"request_id={ticket.request_id} status={status}: {type(error).__name__}",
            )
            return
        if outcome == "persisted":
            return
        if outcome in {"no_op", "degraded"}:
            # 同目标终态的重复写入与历史 unknown 不改写属预期结论, 降级已在状态转换时记录
            logger.debug(
                f"[PipelineScheduler] 手动请求状态未推进 adapter={adapter_id} "
                f"request_id={ticket.request_id} status={status} outcome={outcome}",
            )
            return
        message = (
            f"[PipelineScheduler] 手动请求状态未落盘 adapter={adapter_id} "
            f"request_id={ticket.request_id} status={status} outcome={outcome}"
        )
        if outcome == "invalid":
            # 状态取值来自管线自身, 非法说明调用点写错
            logger.error(message)
        elif outcome == "missing":
            # 受理过的手动请求必须有记录: 状态推进真的没生效或被过早清理, 不能按正常未推进静默
            logger.warning(f"{message} 记录不存在")
        elif outcome == "conflict":
            # 平台停止等路径已写终态而管线结论不同: 保留原终态不覆盖, 但冲突必须可见
            logger.warning(f"{message} 已有终态与新结论冲突")
        else:
            logger.warning(message)

    async def _adjudicate_manual_request(
        self, event: MessageEvent, ticket: ManualWakeTicket, manual_detail: str | None,
    ) -> tuple[str, str]:
        """
        按同一 request_id 的全部业务发送尝试归并请求终态

        参数:
        - event: 触发本次执行的事件
        - ticket: 已受理的手动唤醒票据
        - manual_detail: 管线错误出口原因, 无错误为 None

        返回:
        - tuple[str, str]: 请求终态与脱敏原因; 已提交但未确认的副作用保守判 unknown,
          不接受"模型超时即失败"覆盖工具已经写出的内容
        """
        store = self.manual_wake_store
        adapter_id = event.call_origin.adapter_id
        # 业务回执只作为进程内补充证据: 错误反馈回执不参与请求结论
        receipt = event.last_business_receipt
        outcome: dict[str, Any] | None = None
        if store is not None:
            outcome = await self._await_send_settlement(store, ticket.request_id, adapter_id)
        if outcome is None or (outcome["attempts"] == 0 and receipt is not None):
            # 存储不可用或平台不记录发送尝试: 按业务回执裁决, 不因缺少段证据而放宽
            if ticket.cancelled:
                return "failed", "cancelled"
            if manual_detail is not None:
                return "failed", manual_detail
            if receipt is None:
                return "failed", "no_response"
            return _RECEIPT_TO_REQUEST_STATUS[receipt.status], receipt.reason
        pending, planned, confirmed, failed = outcome["pending"], outcome["planned"], outcome["confirmed"], outcome["failed"]
        # 取消来源有两类: 事件被外部撤销, 以及本轮执行协程被取消或超时打断
        cancelled = ticket.cancelled or manual_detail == "cancelled"
        reasons = list(outcome["reasons"])
        if cancelled:
            reasons.append("cancelled")
        if manual_detail is not None and manual_detail != "cancelled":
            reasons.append(manual_detail)
        if pending or outcome["legacy_confirmed"]:
            # 有已提交未确认的动作 (或用途未知的历史记录) 一律保守为 unknown
            return "unknown", ";".join(reasons) or "in_flight_unconfirmed"
        if confirmed and (failed or planned or manual_detail is not None):
            return "partial", ";".join([*reasons, "confirmed_prefix"])
        if confirmed:
            return "sent", ";".join(reasons)
        if cancelled:
            return "failed", "cancelled_before_send"
        return "failed", manual_detail or "no_confirmed_send"

    def _record_send_diagnostic(self, event: MessageEvent, manual_detail: str | None) -> None:
        """
        发送收尾阶段诊断: 与补全阶段的失败分开, 展示发送证据而不是覆盖成单一失败

        参数:
        - event: 当前事件
        - manual_detail: 管线错误出口原因, 无错误为 None
        """
        if not event.is_wake:
            # 未被唤醒的事件没有任何发送动作, 决策阶段的记录已经是完整结论
            return
        outcome = None
        store = self.manual_wake_store
        if store is not None:
            try:
                outcome = store.request_send_outcome(event.call_origin.request_id, event.call_origin.adapter_id)
            except Exception as error:
                logger.debug(f"[PipelineScheduler] 发送证据查询失败: {type(error).__name__}")
        receipt = event.last_business_receipt
        if outcome is None or outcome["attempts"] == 0:
            if receipt is None:
                # 既无业务尝试也无业务回执: 本轮没有发出业务内容, 不把管线出口原因冒充成发送失败
                self._record_diagnostic(
                    event, "send", "skipped", reason_code="no_business_send",
                    reason="没有业务发送尝试与回执", notes=manual_detail or "",
                )
                return
            self._record_diagnostic(
                event, "send", _RECEIPT_TO_REQUEST_STATUS[receipt.status], reason_code=receipt.status,
                reason=receipt.reason or "平台不记录发送尝试, 按进程内回执裁决", send_status=receipt.status,
            )
            return
        if outcome["pending"] or outcome["legacy_confirmed"]:
            status, code = "unknown", "in_flight_unconfirmed"
        elif outcome["confirmed"] and (outcome["failed"] or outcome["planned"]):
            status, code = "partial", "confirmed_prefix"
        elif outcome["confirmed"]:
            status, code = "sent", "all_segments_confirmed"
        else:
            status, code = "failed", manual_detail or "no_confirmed_send"
        self._record_diagnostic(
            event, "send", status, reason_code=code,
            reason=f"业务段 已确认 {outcome['confirmed']} 未确认 {outcome['pending']} 失败 {outcome['failed']}",
            turn_id=",".join(cast(list[str], outcome["turn_ids"])),
            notes="|".join(cast(list[str], outcome["reasons"])),
        )

    def _request_attempts(self, event: MessageEvent) -> list[SendAttemptRecord]:
        """本请求已登记的发送尝试, 只读内存状态, 不执行磁盘操作"""
        store = self.manual_wake_store
        if store is None:
            return []
        try:
            return store.lookup_attempts(event.call_origin.request_id, event.call_origin.adapter_id)
        except Exception as error:
            logger.debug(f"[PipelineScheduler] 发送尝试查询失败: {type(error).__name__}")
            return []

    def _request_turn_ids(self, event: MessageEvent) -> str:
        """本请求的发送尝试标识 (最多 4 条), 供诊断关联到具体尝试"""
        return ",".join(item["turn_id"] for item in self._request_attempts(event)[:4])

    def _record_projection(
        self, event: MessageEvent, quote_status: str, forward_status: str,
        attachments: Sequence[object], projected: ProjectedInput,
    ) -> None:
        """
        补全与投影阶段诊断: 附件与引用补全结果独立成条, 不与最终发送结果混同

        参数:
        - event: 当前事件
        - quote_status: 引用回源结果
        - forward_status: 转发补全结果
        - attachments: 附件处理结果 (AttachmentResult 序列)
        - projected: 投影结果, 提供 notes 与 attachment_status
        """
        codes: list[str] = []
        resolved = 0
        failed = 0
        for item in attachments:
            status = str(safe_getattr_str(item, "status"))
            kind = str(safe_getattr_str(item, "kind")) or "attachment"
            if status == "resolved":
                resolved += 1
                continue
            reason = str(safe_getattr_str(item, "reason"))
            # 只记录类别, 状态与原因码: 不保存转写内容与文件名
            codes.append(f"{kind}:{status}:{reason or 'none'}")
            if status in {"failed", "too_large", "unsupported"}:
                failed += 1
        for label, status in (("quote", quote_status), ("forward", forward_status)):
            if status not in {"none", "resolved", ""}:
                codes.append(f"{label}:{status}")
        overflow = event.get_extra("wake_window_overflow")
        if failed and not resolved:
            verdict = "failed"
        elif failed or overflow or any(code.endswith(":skipped:none") for code in codes):
            verdict = "partial"
        elif codes:
            verdict = "skipped"
        else:
            verdict = "ok"
        self._record_diagnostic(
            event, "projection", verdict,
            reason_code=str(safe_getattr_str(projected, "attachment_status")) or "none",
            reason=f"附件已解析 {resolved} 项, 未完成 {len(codes)} 项",
            attachments=",".join(codes[:8]), notes="|".join([*(getattr(projected, "notes", ()) or ()), *([f"wake_window_budget:{overflow}"] if overflow else [])]),
            turn_id=self._request_turn_ids(event),
        )

    def _record_command(self, event: MessageEvent) -> None:
        """平台命令入口命中: 只记既有投影阶段, 命令不产生附件与窗口产物"""
        self._record_diagnostic(
            event, "projection", "ok", reason_code="command_candidate",
            reason="平台命令入口已冻结正文, 跳过上下文补全", turn_id=self._request_turn_ids(event),
        )

    async def _await_send_settlement(self, store: ManualWakeStore, request_id: str, adapter_id: str) -> dict[str, Any] | None:
        """
        有界等待发送尝试收尾后再归并, 收尾超时仍返回当时证据

        参数:
        - store: 发送尝试存储
        - request_id: 逻辑请求标识
        - adapter_id: 平台实例 ID

        返回:
        - dict[str, Any] | None: 发送证据; 查询失败返回 None
        """
        deadline = monotonic() + _SETTLEMENT_WAIT_SECONDS
        outcome: dict[str, Any] | None = None
        while True:
            try:
                outcome = await asyncio.to_thread(store.request_send_outcome, request_id, adapter_id)
            except Exception as error:
                # 查询失败会让归并退化为仅按业务回执裁决, 属于需要可见的存储故障
                logger.warning(
                    f"[PipelineScheduler] 发送证据查询失败 request_id={request_id} "
                    f"adapter={adapter_id}: {type(error).__name__}",
                )
                return None
            if outcome["attempts"] == 0 or outcome["pending"] == 0 or monotonic() >= deadline:
                return outcome
            await asyncio.sleep(_SETTLEMENT_POLL_SECONDS)

    def add_preprocessor(self, fn: Callable[[MessageEvent], Awaitable[bool] | bool]):
        """
        添加预处理器, 在权限与唤醒检查前依次调用; 返回 False 则丢弃事件

        参数:
        - fn: 待调用函数, 支持同步或异步, 返回值为可等待对象时自动等待
        """
        self.preprocessors.append(fn)

    def set_platform_runtimes(
        self,
        runtimes: dict[str, tuple[SessionManager, UserManager]],
    ) -> None:
        """
        设置按平台实例隔离的运行时管理器

        参数:
        - runtimes: 平台实例 ID 到会话和用户管理器的映射
        """
        self.platform_runtimes = dict(runtimes)

    async def execute(self, event: MessageEvent) -> None:
        """
        按可信对象冻结诊断设置后执行完整管线

        参数:
        - event: 当前实际平台消息
        """
        from satrap.core.type.debug import DebugObject
        from satrap.core.log.debug.capture import debug_request

        try:
            obj = DebugObject.from_origin(event.call_origin)
        except ValueError:
            await self._execute(event)
            return
        source_request_id = event.call_origin.request_id
        repeated_wake = self.wake_timers.tickets.get(event) is not None
        trace_id = f"{source_request_id}:wake:{uuid4().hex}" if repeated_wake else source_request_id
        with debug_request(obj, trace_id, parent_request_id=source_request_id if repeated_wake else "", input_data={
            "text": event.get_message_str(), "actor_id": event.call_origin.actor_id,
            "message_id": event.call_origin.source_message_id, "source_request_id": source_request_id,
        }) as trace:
            if trace is not None:
                trace.status = "skipped"
                trace.emit("queue", "end", metadata={"waiting_seconds": max(0, monotonic() - event.queued_at),
                           "received_at": event.platform_message.received_at})
            await self._execute(event)

    async def _execute(self, event: MessageEvent) -> None:
        """
        执行完整管线

        参数:
        - event: 消息事件
        """
        manual_detail: str | None = None
        flow_owns_cleanup = False
        flow_owns_manual = False
        try:
            manual_ticket = self.manual_wakes.tickets.get(event)
            if manual_ticket is not None and manual_ticket.cancelled:
                return
            deadline_ticket = self.wake_timers.tickets.get(event)
            if deadline_ticket is not None and deadline_ticket.cancelled:
                return
            source_platform_id = event.get_platform_id()
            platform_runtime = self.platform_runtimes.get(source_platform_id)
            session_manager = platform_runtime[0] if platform_runtime else self.session_manager
            user_manager = platform_runtime[1] if platform_runtime else self.user_manager

            if event.is_stopped() or not event.call_llm or not self._allows_source(event):
                return
            for processor in self.preprocessors:
                if event.is_stopped() or not event.call_llm:
                    return
                from satrap.core.log.debug.capture import record_debug

                processor_name = getattr(processor, "__name__", type(processor).__name__)
                record_debug("preprocessor", "start", metadata={"name": processor_name})
                verdict = processor(event)
                if inspect.isawaitable(verdict):
                    verdict = await cast(Awaitable[bool], verdict)
                record_debug("preprocessor", "end", status="accepted" if verdict else "dropped", metadata={"name": processor_name})
                if not verdict:
                    logger.debug(f"[PipelineScheduler] preprocessor 丢弃事件: {event.session_id}")
                    return

            # Step.1 停止状态和权限先于唤醒及模型额度检查
            if event.is_stopped() or not event.call_llm:
                return
            if not self._allows_source(event) or not await self._check_permission(event):
                return

            # Step.1.5 会话绑定闸门: 定义被禁用或失效时在入窗与排程前拒绝,
            # 否则禁用期间的消息会被窗口或定时器留存, 恢复后补进模型; 也不消耗额度与媒体解析
            if event.session_type:
                binding = session_manager.provider_registry.binding_status(event.session_type, event.session_provider)
                if binding.state is not BindingState.RUNNABLE:
                    disabled = binding.state is BindingState.DISABLED
                    # 定义被禁用属于正常配置状态, 逐条 DEBUG; 绑定失效属于配置错误, 必须对运维可见
                    if disabled:
                        logger.debug(
                            f"[PipelineScheduler] 会话定义已禁用, 消息丢弃 adapter={source_platform_id} "
                            f"provider={event.session_provider} type={event.session_type}"
                        )
                    else:
                        logger.warning(
                            f"[PipelineScheduler] 会话绑定不可用, 消息丢弃 adapter={source_platform_id} "
                            f"provider={event.session_provider} type={event.session_type}: {binding.reason}"
                        )
                    reason_code = "binding_disabled" if disabled else "binding_invalid"
                    self._record_rejection(event, "projection", binding.reason, reason_code=reason_code)
                    manual_detail = reason_code
                    return

            # flow 自行决定唤醒, 但必须在稳定路由锁内解析并复核当前会话。
            # 不持有会话执行锁, 以免阻塞流程中的其他消息。
            if self._is_flow_definition(session_manager, event):
                route, extra_params = self._conversation_route(event, user_manager)
                async with AsyncExitStack() as turn:
                    session_id = event.session_id
                    if route is not None and user_manager is not None:
                        await turn.enter_async_context(self._session_turn(session_manager, route.lock_key, namespace="route"))
                        if not await self._queued_source_current(event, session_manager):
                            return
                        session_id = self._resolve_session(user_manager, session_manager, event, route, extra_params)
                        if not session_id:
                            return
                    if not await self._queued_source_current(event, session_manager):
                        return
                    flow_session = await self._flow_session_for(session_manager, session_id, event, route, extra_params)
                    if not await self._queued_source_current(event, session_manager):
                        return
                    if not self._is_flow_definition(session_manager, event):
                        return
                    if (manual_ticket is not None and manual_ticket.cancelled) or (deadline_ticket is not None and deadline_ticket.cancelled):
                        return
                    if flow_session is not None:
                        if manual_ticket is None and deadline_ticket is None:
                            command = extract_command_candidate(event)
                            if command is not None and command_name_from_text(command) == "debug":
                                _record_command_metric(event, command)
                                with bind_call_origin(event.call_origin):
                                    response, _ = await flow_session.command_handler.process_message(command)
                                if response:
                                    await event.send(MessageChain.from_text(response))
                                return
                        if manual_ticket is not None:
                            event.is_wake = True
                            event.set_extra("require_send_tracking", True)
                            if manual_ticket.snapshot:
                                batch = self._claim_wake_batch(
                                    event, manual_ticket.snapshot, False, False, deadline=False)
                                if not batch:
                                    manual_detail = "window_unavailable"
                                    return
                                event.set_extra("flow_manual_wake_batch", batch)
                                self.wake_timers.cancel_route(event)
                            await self._update_manual_request(event, manual_ticket, "executing", "")
                        accepted = self._enqueue_flow_observation(flow_session, event)
                        flow_owns_cleanup = True
                        flow_owns_manual = manual_ticket is not None and accepted
                        if not accepted:
                            manual_detail = "flow_observation_dropped"
                        return

            # Step.2 评估独立唤醒规则并记录命中原因
            if deadline_ticket is not None and not self._automatic_policy_current(event):
                deadline_ticket.cancelled = True
                self._record_rejection(event, "wake_decision", "旧补偿事件的策略已失效", reason_code="stale_wake_policy")
                return
            self._apply_wake_policy(event)
            wake_decision = event.get_extra("wake_decision")
            all_wake = isinstance(wake_decision, WakeDecision) and wake_decision.rule == "all" and manual_ticket is None and deadline_ticket is None
            if not self._validate_wake_decision(event, wake_decision, all_wake):
                return
            if not event.is_private_chat() and not event.is_wake_up() and event.policy_settings.get("wake_on_quote_self") is True:
                await self._apply_quote_wake(event)
            # Step.2.1 平台命令入口: 在唤醒窗口与输入投影之前冻结纯命令正文, 合成事件不参与判定
            command_text = (
                extract_command_candidate(event)
                if manual_ticket is None and deadline_ticket is None
                else None
            )
            _record_command_metric(event, command_text)
            pending = manual_ticket.snapshot if manual_ticket is not None else ()
            automatic_eligible = (
                not event.is_private_chat()
                and event.policy_settings.get("wake_mode", policy_default("wake_mode")) in {"frequency", "necessity"}
                and self._automatic_policy_current(event)
            )
            automatic = False
            if manual_ticket is not None:
                event.is_wake = True
            elif not event.is_private_chat() and command_text is None:
                pending = deadline_ticket.snapshot if deadline_ticket is not None else self.wake_window.observe(event)
                overflow = event.get_extra("wake_window_overflow")
                if all_wake and overflow:
                    self._record_diagnostic(event, "projection", "partial", reason_code="wake_window_budget",
                                            reason=f"待处理窗口容量限制: {overflow}")
                if automatic_eligible and not event.is_wake_up():
                    decision = self.wake_window.decide(event, pending, deadline=deadline_ticket is not None)
                    event.set_extra("wake_decision", decision)
                    if decision.triggered:
                        automatic = True
                        event.is_wake = True
            if not event.is_private_chat() and not event.is_wake_up():
                decision = event.get_extra("wake_decision")
                if isinstance(decision, WakeDecision):
                    self._record_rejection(
                        event, "wake_decision", f"{decision.rule}: {decision.reason}", reason_code=decision.rule,
                    )
                else:
                    self._record_rejection(
                        event, "wake_decision", "not_woken: 未命中唤醒条件", reason_code="not_woken",
                    )
                if deadline_ticket is None:
                    self.wake_timers.schedule(event)
                else:
                    # 到期复查未触发: 仅冷却中才重排, 且不早于冷却结束, 避免零延迟忙循环
                    if isinstance(decision, WakeDecision) and decision.rule == "cooldown":
                        self.wake_timers.schedule(event, earliest=monotonic() + self.wake_window.cooldown_remaining(event))
                return

            message = event.get_message_str()
            top_components = event.get_messages()
            has_context = any(
                c.type in {PlatformComponentType.Reply, PlatformComponentType.Forward, PlatformComponentType.Record, PlatformComponentType.File}
                for c in top_components
            )
            # 命令候选的正文由组件渲染得到, 不依赖平台侧渲染文本, 因此不受该空值判定约束
            if command_text is None and (all_wake or not pending) and not message and not has_context and not media_sources(top_components, "image") and not media_sources(top_components, "video"):
                if all_wake:
                    self.wake_window.discard(event)
                    self._record_rejection(event, "projection", "当前消息没有可处理的正文或附件", reason_code="empty_input")
                return

            # Step.3 只有已唤醒且允许处理的请求消耗模型额度
            if self.rate_limiter:
                rate_key = f"{source_platform_id}:{event.session_id}"
                allowed, wait = await self.rate_limiter.check(rate_key)
                if not allowed:
                    if all_wake:
                        self.wake_window.discard(event)
                    logger.debug(
                        f"[PipelineScheduler] 限流丢弃事件: session={event.session_id}, "
                        f"需等待 {wait:.1f}s"
                    )
                    if self.error_feedback:
                        await self._send_feedback(event, "请求频率过高, 请稍后再试")
                    receipt = event.last_send_receipt
                    self._record_rejection(
                        event, "rate_limit", f"请求频率限制, 需等待 {wait:.1f}s", reason_code="rate_limited",
                        send_status=receipt.status if receipt is not None else "",
                    )
                    manual_detail = "rate_limited"
                    return

            # Step.3.1 受保护命令要求已授权操作员: 判定晚于限流, 拒绝同样受同一限流约束
            if command_text is not None and not self._operator_allowed(event, command_text):
                if self.error_feedback:
                    await self._send_feedback(event, OPERATOR_REQUIRED_FEEDBACK)
                receipt = event.last_send_receipt
                self._record_rejection(
                    event, "projection", "受保护命令仅允许已授权操作员执行", reason_code="operator_required",
                    send_status=receipt.status if receipt is not None else "",
                )
                manual_detail = "operator_required"
                return

            # Step.5 先取得稳定路由执行权, 再解析当前会话并取得目标会话执行权
            session_id = event.session_id
            route, extra_params = self._conversation_route(event, user_manager)
            async with AsyncExitStack() as turn:
                if route is not None and user_manager is not None:
                    await turn.enter_async_context(self._session_turn(session_manager, route.lock_key, namespace="route"))
                    if not await self._queued_source_current(event, session_manager):
                        return
                    session_id = self._resolve_session(user_manager, session_manager, event, route, extra_params)
                    if not session_id:
                        return
                # flow 会话已在 Step.1.9 提前接管; 走到这里一定不是 flow
                await turn.enter_async_context(self._session_turn(session_manager, session_id))
                if not await self._queued_source_current(event, session_manager):
                    return
                if automatic and not self._automatic_policy_current(event):
                    return
                if all_wake and not self._all_submission_current(event, session_manager):
                    return
                if deadline_ticket is not None and deadline_ticket.cancelled:
                    return
                if manual_ticket is not None and manual_ticket.cancelled:
                    return
                batch: tuple[PendingMessage, ...] = ()
                if pending:
                    claimed = self._claim_wake_batch(event, pending, automatic, all_wake, deadline=deadline_ticket is not None)
                    if claimed is None:
                        return
                    batch = claimed
                    if automatic and not batch:
                        return
                    if manual_ticket is not None and manual_ticket.snapshot and not batch:
                        return
                    if batch:
                        self.wake_timers.cancel_route(event)
                images: list[str] = []
                videos: list[str] = []
                projected: ProjectedInput | None = None
                if command_text is not None:
                    # Step.4 命令候选: 冻结正文即唯一输入, 跳过引用/转发/附件/媒体与投影, 不产生无用下载
                    message = command_text
                    self._record_command(event)
                else:
                    # Step.4 认领成功后才按预算补全引用/转发/附件并投影, 未认领批次不浪费下载与转写
                    window_synthetic = deadline_ticket is not None or (manual_ticket is not None and bool(manual_ticket.snapshot))
                    quote_status = "none" if window_synthetic else await resolve_quotes(event)
                    forward_status = "none" if window_synthetic else await resolve_forwards(event)
                    attachments = () if window_synthetic else await resolve_attachments(event, self.asr_resolver)
                    # 媒体选中与投影共用同一份, 保证下载集合与实际进入模型的集合一致
                    selection = select_media(event, quote_status)
                    if isinstance(event.adapter, OneBotAdapter):
                        identity = await event.adapter.resolve_self_identity(event.get_self_id(), event.get_group_id())
                        selection = replace(selection, self_identity=identity)
                        event.set_extra("bot_identity", identity)
                    window_batch = batch if window_synthetic else tuple(item for item in batch if item.request_id != event.call_origin.request_id)
                    selection = select_window_media(event, selection, window_batch, quote_status, forward_status, attachments, window_synthetic)
                    media_results = await resolve_media(event, selection)
                    event.set_extra("media_resolution", media_results)
                    projected = project_input(event, quote_status, forward_status, attachments, selection)
                    event.set_extra("input_projection", projected)
                    # 只把失败的媒体送进诊断通道: 解析成功的条目不需要诊断码
                    diagnostic_items = [*(item for item in media_results if item.status != "resolved"), *attachments]
                    self._record_projection(event, quote_status, forward_status, diagnostic_items, projected)
                    message, images, videos = projected.message, list(projected.images), list(projected.videos)
                    if projected.media_only_unavailable:
                        # 纯媒体消息的媒体全部解析失败: 确定性反馈后结束, 不调用模型
                        if self.error_feedback:
                            await self._send_feedback(event, MEDIA_FAILED_FEEDBACK)
                        manual_detail = "media_unavailable"
                        return
                    if not message and not images and not videos:
                        manual_detail = "empty_message"
                        return
                user_call = UserCall(
                    session_id=session_id,
                    session_provider=event.session_provider,
                    session_type=event.session_type,
                    message=message,
                    img_urls=images,
                    video_urls=videos,
                    route=route,
                    origin=event.call_origin,
                    group_session_overrides=event.group_session_overrides if not event.is_private_chat() else None,
                    group_config_revision=event.group_config_revision if not event.is_private_chat() else None,
                    group_route_generation=event.group_route_generation if not event.is_private_chat() else None,
                    request_blocks=projected.request_blocks if projected is not None else (),
                    received_at=event.queued_at,
                    received_wall_at=event.platform_message.received_at,
                )
                from satrap.core.log.debug.capture import record_debug

                record_debug("projection_input", "end", bodies={"input": {"text": message, "images": images, "videos": videos}},
                             metadata={"command": command_text is not None, "requested_session": session_id})
                # Step.6 执行会话并限制等待时间
                if manual_ticket is not None:
                    # 已受理请求要求发送证据: 记录不可用时工具与回复不得冒充可恢复
                    event.set_extra("require_send_tracking", True)
                    await self._update_manual_request(event, manual_ticket, "executing", "")
                with bind_reply_turn(event) as reply_turn:
                    session_deadline = asyncio.timeout(self.session_timeout)
                    try:
                        async with session_deadline:
                            response = await session_manager.handle_call_async(user_call)
                    except asyncio.TimeoutError:
                        if not session_deadline.expired():
                            raise   # 网络或工具自身抛出的超时不是会话限时到期
                        from satrap.core.log.debug.capture import current_trace

                        debug = current_trace()
                        if debug is not None:
                            debug.status = "timeout"
                        logger.warning(f"[PipelineScheduler] code=session_timeout 会话执行超时: {event.session_id}, 限时={self.session_timeout}s")
                        self._record_diagnostic(
                            event, "model", "unknown", reason_code="session_timeout", reason="会话执行超时",
                            turn_id=self._request_turn_ids(event),
                        )
                        if self.error_feedback:
                            await self._send_feedback(event, "请求失败 [session_timeout]: 本轮会话执行超时, 请缩小任务范围或调整会话限时")
                        manual_detail = "session_timeout"
                        return
                    if reply_turn.failed:
                        from satrap.core.log.debug.capture import current_trace

                        debug = current_trace()
                        if debug is not None:
                            debug.status = "failed"
                        if command_text is None:
                            self._record_diagnostic(event, "model", "failed", reason_code="session_execution_failed",
                                                    reason="会话执行失败, 已禁止本轮后续回复", turn_id=self._request_turn_ids(event))
                        manual_detail = "session_execution_failed"
                        return
                    if user_call.context_reset_at is not None:
                        self._reset_context_window(event, user_call.context_reset_at)
                        record_debug("context_reset", "end", metadata={"reset_at": user_call.context_reset_at, "session_id": user_call.session_id})
                    from satrap.core.log.debug.capture import current_trace

                    debug = current_trace()
                    if debug is not None:
                        debug.status = event.last_business_receipt.status if event.last_business_receipt is not None else "success"
                    record_debug("session_result", "end", status="returned", bodies={"output": response})
                    if command_text is None:
                        self._record_diagnostic(
                            event, "model", "ok", reason_code="completed",
                            reason=f"模型输出 {len(response)} 字符" if response else "模型无输出",
                            turn_id=self._request_turn_ids(event),
                        )
                    # 命令未调用模型: 不为它写 model 阶段记录, 其结论由 projection 阶段的原因码与发送阶段给出

                    if response and not event.has_send_operation():
                        await event.send(MessageChain.from_text(response))
                    # ---------- 后处理: 兜底发送回复 ----------
                    # 如果 Session 内部已通过 content_callback 发送过消息
                    # event.has_send_operation() 返回 True, 避免重复发送

        except asyncio.CancelledError:
            # 取消与超时都可能在发送已经发生之后到达, 记原因后交给 finally 归并真实副作用
            manual_detail = "cancelled"
            raise
        except (ValueError, TypeError, KeyError) as e:
            from satrap.core.log.debug.capture import current_trace

            debug = current_trace()
            if debug is not None:
                debug.status = "failed"
            # 配置或输入结构问题属于运维可见的日志, 不向每条消息的发送者刷反馈
            logger.error(f"[PipelineScheduler] 管线配置或输入错误 session={event.session_id} request={event.call_origin.request_id}: {type(e).__name__}: {e}")
            manual_detail = f"pipeline_input:{type(e).__name__}"
        except Exception as e:
            info = model_error_info(e)
            from satrap.core.log.debug.capture import current_trace

            debug = current_trace()
            if debug is not None:
                debug.status = "timeout" if info.code.endswith("timeout") else "failed"
            log = logger.error if info.code == "internal_error" else logger.warning
            log(f"[PipelineScheduler] session={event.session_id} request={event.call_origin.request_id}: {info.text}")
            manual_detail = f"pipeline_error:{type(e).__name__}"
            if self.error_feedback:
                await self._send_feedback(event, info.text)
        finally:
            if not flow_owns_manual:
                ticket = self.manual_wakes.tickets.get(event)
                if ticket is not None:
                    await self._finish_manual_request(event, manual_detail)
                else:
                    self._record_send_diagnostic(event, manual_detail)
            if not flow_owns_cleanup:
                event.cleanup_temporary_local_files()

    # ---------- 可覆写钩子 ----------

    @asynccontextmanager
    async def _session_turn(self, manager: SessionManager, session_id: str, *, namespace: str = "session") -> AsyncIterator[None]:
        """
        按最终会话串行执行模型和回复, 不保留空闲锁

        参数:
        - manager: 隔离的会话管理器
        - session_id: 路由解析后的最终会话 ID
        - namespace: session 表示实际会话, route 表示切换前后稳定的来源范围

        返回:
        - 持有本轮执行权的异步上下文
        """
        key = (id(manager), namespace, session_id)
        existing = self._session_turns.get(key)
        if existing is None:
            lock, users = asyncio.Lock(), 0
        else:
            lock, users = existing
        # get 默认值会每条消息实例化 Lock, 仅首次创建
        self._session_turns[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self._session_turns[key]
            if users == 1:
                del self._session_turns[key]
            else:
                self._session_turns[key] = (lock, users - 1)

    def _conversation_route(self, event: MessageEvent, user_manager: Any) -> tuple[ConversationRoute | None, dict[str, str] | None]:
        """按事件的有效绑定和上下文范围构造稳定路由。"""
        scope = str(event.policy_settings.get("context_scope", "legacy_user")) if not event.is_private_chat() else "legacy_user"
        if event.agent_route_generation:
            scope = event.agent_context_scope
        generation = event.group_route_generation if not event.is_private_chat() else 0
        if (scope != "legacy_user" or generation > 0 or event.agent_route_generation) and (not user_manager or not event.session_type):
            raise ValueError("隔离上下文需要 UserManager 和命名会话配置")
        if not user_manager or not event.session_type:
            return None, None
        platform_id, extra_params = self._resolve_route_adapter(event)
        return ConversationRoute(
            user_id=event.get_sender_id(), platform=platform_id,
            session_type=event.session_type, provider=event.session_provider,
            scope=scope, self_id=event.get_self_id(), group_id=event.get_group_id(),
            generation=generation, conversation_kind=event.conversation_kind,
            conversation_id=event.conversation_id, binding_generation=event.agent_route_generation,
        ), extra_params

    def _resolve_session(
        self, user_manager: Any, manager: SessionManager, event: MessageEvent,
        route: ConversationRoute, extra_params: dict[str, str] | None,
    ) -> str:
        """在路由锁内解析当前映射; 无映射时记录并拒绝。"""
        route_args = {"route": route} if route.key is not None else {}
        resolved = user_manager.resolve_session(
            user_id=event.get_sender_id(), platform=route.platform,
            session_provider=event.session_provider, session_type=event.session_type or "",
            class_cfg_mgr=safe_getattr(manager, "class_cfg_mgr"),
            extra_params=extra_params, **route_args,
        )
        if not resolved:
            logger.warning(f"[PipelineScheduler] 未解析到会话, 消息丢弃 session={event.session_id} provider={event.session_provider}")
        return resolved

    def _is_flow_definition(self, manager: SessionManager, event: MessageEvent) -> bool:
        """每次读取当前定义, 避免配置变更后沿用旧类型。"""
        provider_get = getattr(getattr(manager, "provider_registry", None), "get", None)
        if not callable(provider_get) or asyncio.iscoroutinefunction(provider_get):
            return False
        try:
            provider = provider_get(event.session_provider or "edictum")
            candidate = getattr(provider, "get_definition", None)
            if not callable(candidate) or asyncio.iscoroutinefunction(candidate):
                return False
            definition = candidate(event.session_type or "")
        except Exception as error:
            logger.debug(f"[PipelineScheduler] flow 定义读取失败 session={event.session_id}: {error}")
            return False
        metadata = getattr(definition, "metadata", None)
        return isinstance(metadata, dict) and metadata.get("edictum_type") == "flow"

    async def _flow_session_for(
        self, manager: SessionManager, session_id: str, event: MessageEvent,
        route: ConversationRoute | None, extra_params: dict[str, str] | None,
    ) -> Any | None:
        """
        按会话类型拿流程会话实例, 未激活时先走正常创建路径激活

        参数:
        - manager: 绑定本平台的会话管理器
        - session_id: 路由解析后的最终会话 ID
        - event: 当前消息事件
        - route: 会话路由
        - extra_params: 路由附加参数

        返回:
        - AsyncFlowSession | None: 流程会话; 不是 flow 类型返回 None
        """
        from satrap.edictum.flow.session import AsyncFlowSession

        if not self._is_flow_definition(manager, event):
            return None
        pool = getattr(manager, "pool", None)
        entries_fn = getattr(pool, "list_entries", None)
        entries = entries_fn() if callable(entries_fn) and not asyncio.iscoroutinefunction(entries_fn) else {}
        if not isinstance(entries, dict):
            entries = {}
        entry = entries.get(session_id)
        if entry is not None and isinstance(entry.session, AsyncFlowSession):
            self._adopt_flow_session(entry.session)
            return entry.session
        # 等待路由锁期间定义可能变化, 即使已有活跃会话也必须按当前定义判定。
        session_type = event.session_type or ""
        entry = None
        try:
            config = manager._resolve_or_create_session_config(UserCall(
                session_id=session_id or None,
                session_provider=event.session_provider,
                session_type=session_type,
                message=event.get_message_str(),
                route=route,
                origin=event.call_origin,
                received_at=event.queued_at,
                received_wall_at=event.platform_message.received_at,
            ))
            entry = await manager._acquire_or_create_entry_async(config)
        except Exception as error:
            logger.error(f"[PipelineScheduler] flow 会话创建失败 session={session_id}: {error}")
            return None
        try:
            if entry is None or not isinstance(entry.session, AsyncFlowSession):
                return None
            self._adopt_flow_session(entry.session)
            return entry.session
        finally:
            # 旁路不占会话租约: observe 由流程会话自己管理生命周期
            if entry is not None:
                manager.pool.release(entry)

    async def _finish_manual_request(self, event: MessageEvent, manual_detail: str | None) -> None:
        """在普通管线或 flow 完整结束后统一归并发送证据并推进票据终态"""
        ticket = self.manual_wakes.tickets.get(event)
        if ticket is None:
            return
        self._record_send_diagnostic(event, manual_detail)
        if ticket.status == "pending":
            ticket.status = "processed"
        if self.manual_wake_store is not None:
            final_status, final_detail = await self._adjudicate_manual_request(event, ticket, manual_detail)
            await self._update_manual_request(event, ticket, final_status, final_detail, refine=True)

    def _spawn_flow_manual_task(self, coro: Any, event: MessageEvent) -> None:
        """创建有引用的手动请求后台任务; 完成回调负责移除并接收任务异常"""
        try:
            task = asyncio.create_task(coro, name=f"flow-manual-finalize-{event.call_origin.request_id}")
        except BaseException:
            coro.close()
            raise
        self._flow_manual_tasks.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self._flow_manual_tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                logger.error(f"[PipelineScheduler] flow 手动请求收尾失败: {error}")
        task.add_done_callback(finished)

    def _spawn_flow_manual_finalizer(self, event: MessageEvent, reason: str) -> None:
        """队列回调无法 await 时, 独立收尾被丢弃的手动请求并接收任务异常"""
        self._spawn_flow_manual_task(self._finish_manual_request(event, reason), event)

    def _spawn_flow_manual_settlement(self, session: Any, event: MessageEvent) -> None:
        """手动观察已投递: 独立任务等待后台 WF 收尾并归并终态, 临时文件所有权随之移交"""
        async def settle() -> None:
            detail: str | None = None
            try:
                detail = await session.wait_for_manual_observation(event)
            except asyncio.CancelledError:
                detail = "cancelled"
                raise
            except Exception as error:
                detail = "flow_observation_failed"
                logger.error(f"[PipelineScheduler] flow 手动观察等待失败: {error}")
            finally:
                try:
                    await self._finish_manual_request(event, detail)
                finally:
                    event.cleanup_temporary_local_files()

        self._spawn_flow_manual_task(settle(), event)

    def _enqueue_flow_observation(self, session: Any, event: MessageEvent) -> bool:
        """锁内只向目标会话投递; 返回事件是否进入会话拥有的串行观察队列。"""
        if getattr(session, "_closed", False):
            event.cleanup_temporary_local_files()
            record_debug("flow_observation", "queue_drop", status="dropped", metadata={
                "session": session.session_id, "reason": "session_closed", "dropped_messages": 1,
            })
            return False
        queue = getattr(session, "_scheduler_observations", None)
        if queue is None:
            queue = deque()
            session._scheduler_observations = queue
        if len(queue) >= _FLOW_OBSERVATION_QUEUE_LIMIT:
            dropped = queue.popleft()
            dropped.cleanup_temporary_local_files()
            self._spawn_flow_manual_finalizer(dropped, "flow_observation_dropped")
            record_debug("flow_new", "queue_drop", metadata={
                "session": session.session_id, "reason": "scheduler_queue_capacity",
                "capacity": _FLOW_OBSERVATION_QUEUE_LIMIT,
                "dropped_message_id": dropped.platform_message.message_id,
            })
            if not getattr(session, "_new_done", True):
                # 与溢出入队同序执行持久化 drop, 不让阈值稍后重放已丢弃的旧批。
                session._spawn_observer_task(
                    session._drop_new_backlog(), name=f"flow-new-overflow-{session.session_id}")
        queue.append(event)
        if getattr(session, "_scheduler_observer_task", None) is None:
            async def drain() -> None:
                try:
                    while queue:
                        current = queue.popleft()
                        manual_detail: str | None = None
                        ticket = self.manual_wakes.tickets.get(current)
                        spawned = False
                        try:
                            if ticket is not None and ticket.cancelled:
                                manual_detail = "cancelled"
                            else:
                                await session.observe(current)
                                # /new 的 observe 会将当前消息交给独立结算任务;
                                # 等待它完成再消费后续消息, 避免回放期间插队或提前清理文件。
                                settle_task = getattr(session, "_settle_task", None)
                                if settle_task is not None:
                                    await settle_task
                            if ticket is not None and manual_detail is None:
                                # 手动唤醒的 WF 等待转入独立结算任务, 串行观察立即继续;
                                # 临时文件的清理责任一并移交, 本循环不再触碰。
                                try:
                                    self._spawn_flow_manual_settlement(session, current)
                                except Exception as error:
                                    manual_detail = "flow_observation_failed"
                                    logger.error(f"[PipelineScheduler] flow 手动结算任务创建失败: {error}")
                                else:
                                    spawned = True
                        except asyncio.CancelledError:
                            manual_detail = "cancelled"
                            raise
                        except Exception as error:
                            manual_detail = "flow_observation_failed" if ticket is not None else None
                            logger.error(f"[PipelineScheduler] flow 消息观察失败: {error}")
                        finally:
                            if not spawned:
                                if ticket is not None:
                                    await self._finish_manual_request(current, manual_detail)
                                current.cleanup_temporary_local_files()
                finally:
                    # 关闭会话时取消任务, 尚未观察的事件也必须释放临时文件。
                    while queue:
                        dropped = queue.popleft()
                        await self._finish_manual_request(dropped, "flow_observation_dropped")
                        dropped.cleanup_temporary_local_files()
                    session._scheduler_observer_task = None

            coro = drain()
            try:
                task = session._spawn_observer_task(coro, name=f"flow-scheduler-{session.session_id}")
                if task is None:
                    while queue:
                        dropped = queue.popleft()
                        if dropped is not event:
                            self._spawn_flow_manual_finalizer(dropped, "flow_observation_dropped")
                        dropped.cleanup_temporary_local_files()
                    return False
                session._scheduler_observer_task = task

                def cleanup_unstarted(done: asyncio.Task[Any]) -> None:
                    # 协程首次运行前被 close 取消时, drain 的 finally 不会执行。
                    if session._scheduler_observer_task is done:
                        while queue:
                            dropped = queue.popleft()
                            self._spawn_flow_manual_finalizer(dropped, "flow_observation_dropped")
                            dropped.cleanup_temporary_local_files()
                        session._scheduler_observer_task = None

                task.add_done_callback(cleanup_unstarted)
            except BaseException:
                coro.close()
                queue.pop()
                raise
        return True

    def _adopt_flow_session(self, session: Any) -> None:
        """把调度器的 error_feedback 开关同步给流程会话"""
        session.error_feedback = bool(self.error_feedback)

    async def _queued_source_current(self, event: MessageEvent, manager: SessionManager) -> bool:
        """
        在路由与会话等待之后复核来源, 拒绝旧事件创建会话或回灌正文

        参数:
        - event: 已通过首轮准入的事件
        - manager: 绑定本平台的会话管理器

        返回:
        - 来源、绑定及权限仍有效时为 True, 否则撤销当前窗口行并记录拒绝
        """
        route_current = event.agent_route_is_current() and (
            event.is_private_chat() or not isinstance(event.adapter, OneBotAdapter)
            or event.adapter.group_route(event.get_group_id())[1] == event.group_route_generation
        )
        if not route_current:
            stage, code, reason = "wake_decision", "binding_changed", "等待期间对话路由已变化"
        elif event.session_type and manager.provider_registry.binding_status(event.session_type, event.session_provider).state is not BindingState.RUNNABLE:
            stage, code, reason = "projection", "binding_changed", "等待期间会话绑定已不可用"
        elif event.is_stopped() or not event.call_llm or not self._allows_source(event) or not await self._check_permission(event):
            stage, code, reason = "wake_decision", "source_or_permission_revoked", "排队期间来源或权限已失效"
        else:
            return True
        self.wake_window.discard(event)
        self._record_rejection(event, stage, reason, reason_code=code)
        return False

    def _reset_context_window(self, event: MessageEvent, cutoff: float) -> None:
        """
        撤销旧窗口及旧补偿, 再为边界之后保留的消息安排唤醒

        参数:
        - event: 新会话实际生效的命令事件
        - cutoff: 宿主发布的成功边界
        """
        self.wake_window.reset(event, cutoff)
        self.wake_timers.reset_route(event)
        key = self.wake_window.key(event)
        for queued, ticket in list(self.manual_wakes.tickets.items()):
            if self.wake_window.key(queued) == key and any(
                (row.received_at, row.received_sequence) <= (cutoff, event.queued_sequence) for row in ticket.snapshot
            ):
                ticket.cancelled = True
                ticket.status = "cancelled"

    @staticmethod
    def _allows_source(event: MessageEvent) -> bool:
        """
        检查平台启停与群范围, 包括绕过适配器入口的事件

        参数:
        - event: 待处理事件

        返回:
        - 是否允许进入模型管线
        """
        adapter = event.adapter
        if not isinstance(adapter, PlatformAdapter):
            return True
        if not adapter.config.enable:
            return False
        if not event.agent_route_is_current():
            logger.debug(f"[PipelineScheduler] Agent 路由已变化: {event.session_id}")
            return False
        settings = adapter.config.settings
        if adapter.config.type not in {"onebot", "aiocqhttp"}:
            return True
        if event.is_private_chat():
            return bool(settings.get("enable_private", True))

        if isinstance(adapter, OneBotAdapter):
            return adapter.allows_group(event.get_group_id())
        groups = normalize_group_whitelist(settings.get("group_whitelist", []))
        return bool(settings.get("enable_group", True)) and (not groups or event.get_group_id() in groups)

    def _validate_wake_decision(self, event: MessageEvent, decision: object, all_wake: bool) -> bool:
        """拒绝全触发的不合格来源, 当前普通请求撤销旧自动参与计时及补偿事件"""
        if isinstance(decision, WakeDecision) and decision.rule == "all_ineligible":
            self._record_rejection(event, "wake_decision", decision.reason, reason_code=decision.rule)
            return False
        if all_wake:
            if not self._all_policy_current(event):
                self._record_rejection(event, "wake_decision", "每条消息触发策略已变化", reason_code="stale_wake_policy")
                return False
            self.wake_timers.cancel_route(event, invalidate_tickets=True)
        return True

    def _all_submission_current(self, event: MessageEvent, manager: SessionManager) -> bool:
        """在会话执行权内复核全触发有效策略和绑定, 拒绝时撤销当前窗口内容"""
        if not self._all_policy_current(event):
            self.wake_window.discard(event)
            self._record_rejection(event, "wake_decision", "等待期间每条消息触发策略已变化", reason_code="stale_wake_policy")
            return False
        if event.session_type:
            binding = manager.provider_registry.binding_status(event.session_type, event.session_provider)
            if binding.state is not BindingState.RUNNABLE:
                self.wake_window.discard(event)
                self._record_rejection(event, "projection", binding.reason, reason_code="binding_changed")
                return False
        return True

    def _claim_wake_batch(self, event: MessageEvent, pending: tuple[PendingMessage, ...], automatic: bool,
                         all_wake: bool, *, deadline: bool) -> tuple[PendingMessage, ...] | None:
        """原子消费候选, 全触发纯文本已被竞争提交消费时拒绝重放, 附件原事件仍可继续"""
        required = event.call_origin.request_id if all_wake and any(
            item.request_id == event.call_origin.request_id and item.window_complete for item in pending
        ) else None
        batch = self.wake_window.claim(event, pending, automatic, deadline=deadline,
                                       required_request_id=required, preserve_rich_events=all_wake)
        if required is not None and not batch:
            self._record_rejection(event, "wake_decision", "当前消息已被其它提交消费, 已过期或不再位于窗口中", reason_code="window_unavailable")
            return None
        return batch

    @staticmethod
    def _current_wake_policy(event: MessageEvent) -> dict[str, Any] | None:
        """读取当前路由有效策略, 不使用接收时的旧快照或缓存授权"""
        if not isinstance(event.adapter, PlatformAdapter):
            return None
        current = (
            event.adapter.resolve_policy_settings(event.call_origin.chat_id)
            if isinstance(event.adapter, OneBotAdapter) and not event.is_private_chat()
            else resolve_wake_settings(event.adapter.config.settings, event.call_origin.chat_id if not event.is_private_chat() else "")
        )
        if event.agent_route_generation:
            if not event.agent_route_is_current():
                return None
            current["context_scope"] = event.agent_context_scope
        return current

    @staticmethod
    def _all_policy_current(event: MessageEvent) -> bool:
        """全触发提交前复核有效模式与范围, 无效的阈值和冷却参数不影响此模式"""
        current = PipelineScheduler._current_wake_policy(event)
        return current is not None and current.get("wake_mode", policy_default("wake_mode")) == "all" and current.get("context_scope", "legacy_user") == event.policy_settings.get("context_scope", "legacy_user")

    @staticmethod
    def _automatic_policy_current(event: MessageEvent) -> bool:
        """
        防止已失效的自动规则向新窗口提交内容

        参数:
        - event: 携带接收时策略快照的事件

        返回:
        - bool: 自动参与相关配置是否仍与当前实例一致
        """
        current = PipelineScheduler._current_wake_policy(event)
        if current is None:
            return False
        keys = {key for key in set(current) | set(event.policy_settings) if key.startswith("wake_") or key == "context_scope"}
        return all(current.get(key) == event.policy_settings.get(key) for key in keys)

    @staticmethod
    def _operator_allowed(event: MessageEvent, command_text: str) -> bool:
        """
        判定受保护命令的发起者是否为已授权操作员

        参数:
        - event: 当前事件
        - command_text: 平台入口冻结的命令正文

        返回:
        - 非受保护命令或非平台来源为 True; 平台来源需本插件宿主管理权限或旧操作员名单
        """
        command_name = command_name_from_text(command_text)
        if not is_operator_only_command(command_name):
            return True
        origin = event.call_origin
        # 管理面与库内直调已过管理面认证, 不继承为平台操作员
        if origin.actor_kind != "platform_user":
            return True
        from satrap.core.platform import current_adapter_manager
        manager = current_adapter_manager()
        administrators = getattr(manager, "administrator_service", None)
        if administrators is not None:
            try:
                if administrators.resolve(origin, OPERATOR_COMMAND_PLUGINS[command_name]).allowed:
                    return True
            except Exception:
                logger.error(f"[平台命令] 宿主管理权限核验失败: {traceback.format_exc()}")
                return False
        # 新宿主管理权限可通过前置门, 插件入口仍需执行实际管理权限检查
        operators = event.policy_settings.get("command_operators")
        if not origin.actor_id or not isinstance(operators, list):
            return False
        return any(isinstance(item, str) and item.strip() == origin.actor_id for item in operators)

    @staticmethod
    async def _apply_quote_wake(event: MessageEvent) -> None:
        """
        用引用回源预算确认被引用者是否为机器人, 是则视为明确唤醒

        参数:
        - event: 未被其他规则唤醒且开启 wake_on_quote_self 的群消息
        """
        if not any(c.type == PlatformComponentType.Reply for c in event.get_messages()):
            return
        status = await resolve_quotes(event)
        reply = next(c for c in event.get_messages() if c.type == PlatformComponentType.Reply)
        if status == "resolved" and safe_getattr_str(reply, "sender_id") == event.call_origin.self_id:
            event.is_wake = True
            event.set_extra("wake_decision", WakeDecision(True, "quote_self", "引用了机器人的消息", event.call_origin.self_id))
        # 回源结果保留在 Reply 字段上, 后续投影不重复请求; 失败或引用他人不改变未唤醒状态

    @staticmethod
    def _apply_wake_policy(event: MessageEvent) -> None:
        """
        根据可信组件设置唤醒标志并保留上游明确标志

        参数:
        - event: 待评估事件, 仅扫描顶层正文与提及
        """
        decision = evaluate_wake(event)
        event.set_extra("wake_decision", decision)
        if decision.triggered and not event.is_private_chat():
            event.is_wake = True

    async def _check_permission(self, event: MessageEvent) -> bool:
        """
        权限检查, 默认通过; 子类可覆写

        参数:
        - event: 事件

        返回:
        - bool: 权限检查, 默认通过; 子类可覆写
        """
        return True

    async def _send_feedback(self, event: MessageEvent, text: str):
        """
        发送反馈消息给用户

        参数:
        - event: 事件
        - text: 待处理文本

        反馈消息按 error_feedback 记录: 不进入业务送达证据, 提示发送成功不改变请求结论
        """
        try:
            await event.send(MessageChain.from_text(text), purpose="error_feedback")
        except Exception as e:
            logger.warning(f"[PipelineScheduler] 发送反馈消息失败: {e}")

    def _resolve_route_adapter(self, event: MessageEvent) -> tuple[str, dict[str, str] | None]:
        """
        解析事件应绑定到哪个适配器实例

        参数:
        - event: 事件

        返回:
        - tuple[str, dict[str, str] | None]: 解析事件应绑定到哪个适配器实例
        """
        source_adapter_id = event.get_platform_id()
        if not source_adapter_id:
            return "", None
        return source_adapter_id, {"adapter_id": source_adapter_id}
