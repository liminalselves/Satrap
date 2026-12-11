"""会话内后台探索任务, 调度和控制均在宿主事件循环执行"""

from __future__ import annotations

import asyncio
import sqlite3
from contextvars import Context
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, cast
import json, traceback
from uuid import uuid4

from satrap.core.framework.Base.execution.inbox import collect_background_result
from satrap.core.call_context import current_tool_task
from satrap.core.plugin_interop.environment import acquire_worktree_lease, background_workspace_context, current_worktree_id
from satrap.core.log import logger
from satrap.core.type.plugin.background import BackgroundJobNotice
from satrap.core.utils.TCBuilder import AsyncTool, tool_error

from .approval import _parse_integer_argument
from .background import BackgroundOwner, background_owner
from .job_store import BackgroundJobStore, subagent_summary
from .subagent import DEFAULT_SUBAGENT_CONCURRENCY, _MAX_TASKS, _AsyncCodingSubAgent, _explore_error
from .subagent_context import background_exploration
from .subagent_control import CONTROL_PARAMS, DurableSubagents, control_error, has_pending_messages
from .subagent_store import SubagentControlError, SubagentStartRequired

_Status = Literal["queued", "running", "cancelling", "completed", "failed", "timed_out", "cancelled",
                  "interrupted", "needs_attention"]
_TERMINAL = frozenset({"completed", "failed", "timed_out", "cancelled", "interrupted", "needs_attention"})
_JOB_LIMIT = 32   # 上限内优先回收最早创建的已结束任务
_JobNotifier = Callable[[str, str], None]


@dataclass
class _Instruction:
    """一条补充指令及其是否进入实际模型请求的状态"""

    id: str
    """供父代理在后续状态查询中关联本次补充"""
    text: str
    """带来源提示的补充文本, 仅用于当前子代理"""
    status: Literal["queued", "staged", "applied", "discarded"] = "queued"
    """正在构建请求时暂存, 请求准备完成才确认已应用"""

    def public(self) -> dict[str, str]:
        """暂存期间继续向父代理报告排队状态"""
        return {"message_id": self.id, "status": "queued" if self.status == "staged" else self.status}


@dataclass
class _JobItem:
    """同一子代理上的原始任务及后续探索状态"""

    index: int
    """原始输入顺序, 从 1 开始"""
    task: str
    """原始任务描述, 继续探索时保留用于识别"""
    agent: _AsyncCodingSubAgent
    """保留工具范围及已提交的子会话上下文"""
    status: _Status = "queued"
    """当前执行阶段, 收到取消请求后等待实际结束"""
    future: asyncio.Task[None] | None = None
    """当前执行所用的后台任务, 结束后释放"""
    instructions: list[_Instruction] = field(default_factory=list[_Instruction])
    """保留最近补充指令及其模型消费状态"""
    summary: str | None = None
    """最近一次执行成功时的模型回答"""
    error: str | None = None
    """最近一次异常结束的原因"""
    paused_by_user: bool = False
    """是否由用户手动触发了可恢复暂停"""
    pause_seq: int = 0
    """同一子任务被用户手动暂停的序号, 用于构造唯一唤醒通知 ID"""

    def take_instructions(self) -> list[str]:
        """按提交顺序将尚未处理的补充指令加入正在准备的请求"""
        items = [item for item in self.instructions if item.status == "queued"]
        for item in items:
            item.status = "staged"
        return [item.text for item in items]

    def apply_instructions(self) -> None:
        """模型请求准备完成时确认本次使用的补充指令"""
        for item in self.instructions:
            if item.status == "staged":
                item.status = "applied"

    def snapshot(self, *, include_messages: bool = True) -> dict[str, object]:
        """输出可序列化的当前状态和可用结果"""
        result: dict[str, object] = {"index": self.index, "task": self.task, "status": self.status}
        if self.summary is not None:
            result["summary"] = self.summary
        if self.error is not None:
            result["error"] = self.error
        if self.instructions:
            result["messages"] = [item.public() for item in self.instructions]
        if self.agent.persistence is not None:
            _, row = self.agent.persistence
            result.update(agent_id=row["id"], run_id=row["run_id"])
            if include_messages:
                saved = self.agent.persistent_result(self.index, self.task)
                for field_name in ("messages", "step_id"):
                    if (value := saved.get(field_name)) is not None:
                        result[field_name] = value
        return result


@dataclass
class _Job:
    """一次委派调用中的有序任务集合"""

    id: str
    """用于跨工具调用查询的会话内任务标识"""
    owner: BackgroundOwner
    """发起委派的路由和调用方身份, 嵌入式会话可无来源"""
    items: list[_JobItem]
    """按委派输入顺序排列的子任务"""
    max_turns: int
    """每次子代理执行的模型工具轮数上限"""
    timeout_seconds: int
    """每项任务从取得运行名额开始的时限, 完成后续跑重新计时"""
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    """状态发生变化时唤醒等待者"""
    execution: int = 1
    """整批结束后再次接续时递增, 用于完成通知去重"""
    worktree_id: str | None = None
    """启动时实际使用的独立工作树"""
    task_id: str | None = None
    """发起委派的主任务 ID"""
    workspace_context: Context = field(default_factory=background_workspace_context)
    """从原轮次选择性继承的工作区, 不含用户或审批上下文"""

    def notice(self) -> BackgroundJobNotice:
        """整理本批次终态和逐项摘要, 保留任务输入顺序"""
        summary = subagent_summary([item.snapshot(include_messages=False) for item in self.items])
        return BackgroundJobNotice(self.id, self.execution, "subagent", self.status, summary,
                                   wake=self.status != "cancelled", worktree_id=self.worktree_id)

    @property
    def status(self) -> str:
        """汇总整批任务状态, 不同终态归为 partial"""
        statuses = {item.status for item in self.items}
        if len(statuses) == 1:
            return self.items[0].status
        for active in ("running", "cancelling", "queued"):
            if active in statuses:
                return active
        return "partial"

    def snapshot(self, item: _JobItem | None = None, *, include_messages: bool = True) -> dict[str, object]:
        """
        返回任务状态和按输入顺序排列的结果

        参数:
        - item: 指定时只返回这一项, 否则返回整批
        - include_messages: 查询时附加补充指令状态, 内部快照可跳过
        """
        items = self.items if item is None else [item]
        status = self.status if item is None else item.status
        return {"ok": True, "job_id": self.id, "status": status,
                "results": [entry.snapshot(include_messages=include_messages) for entry in items]}


class SubagentJobs:
    """管理一个异步会话中的后台探索及前后台共享运行名额"""

    def __init__(
        self, notify: _JobNotifier | None = None, *, report: Callable[[BackgroundJobNotice], None] | None = None,
        max_concurrency: int = DEFAULT_SUBAGENT_CONCURRENCY, store: BackgroundJobStore | None = None,
    ) -> None:
        """
        创建会话任务表

        参数:
        - notify: 整批到达终态时接收任务标识和状态的宿主回调
        - report: 向主工作流交付整批完成结果的宿主接口
        - max_concurrency: 前后台共享的并发上限, 由工具工厂校验, 默认 3
        - store: 主工作流的持久作业存储, 无文件数据库时可省略
        """
        self.slots = asyncio.Semaphore(max_concurrency)
        """供前台和后台子代理共同使用的并发名额"""
        self._jobs: dict[str, _Job] = {}
        self._foreground: dict[str, tuple[_AsyncCodingSubAgent, asyncio.Task[Any]]] = {}
        self._notify = notify
        self._report = report
        self._closed = False
        self._store = store

    def reserve_slot(self) -> None:
        """为新批次腾出容量, 只回收已经结束的批次"""
        if self._closed:
            raise ValueError("会话的后台探索已关闭")
        while len(self._jobs) >= _JOB_LIMIT:
            expired = next((job for job in self._jobs.values() if self._finished(job)), None)
            if expired is None:
                raise ValueError("后台任务已达到会话上限, 请等待已有任务结束")
            del self._jobs[expired.id]

    def start(
        self, tasks: list[str], agents: list[_AsyncCodingSubAgent], max_turns: int, timeout_seconds: int,
    ) -> dict[str, object]:
        """
        注册一批后台探索并立即返回状态

        参数:
        - tasks: 按原始输入顺序排列的任务文本
        - agents: 对应任务的独立探索代理
        - max_turns: 每次探索执行的模型工具轮数上限
        - timeout_seconds: 取得名额后的单项执行时限
        """
        if self._closed:
            raise ValueError("会话的后台探索已关闭")
        persistence = agents[0].persistence
        job_id = persistence[1]["dispatch"] if persistence is not None else uuid4().hex
        if job_id in self._jobs:
            return self._jobs[job_id].snapshot()
        owner = background_owner()
        if persistence is not None and self._store is not None:
            saved = self._store.get("subagent", owner, job_id)
            if saved is not None:
                return saved
        self.reserve_slot()
        items = [_JobItem(index, task, agent) for index, (task, agent) in enumerate(zip(tasks, agents, strict=True), 1)]
        for item in items:
            if item.agent.persistence is not None:
                saved = item.agent.persistent_result(item.index, item.task)
                item.status, item.summary = saved["status"], saved.get("summary")
        task = current_tool_task()
        job = _Job(job_id, owner, items, max_turns, timeout_seconds,
                   worktree_id=current_worktree_id(), task_id=task[0] if task else None)
        try:
            self._save(job)
        except (OSError, sqlite3.Error) as error:
            logger.warning(f"[编程子代理] 未能登记后台探索 {job.id}: {error}")
            raise ValueError("无法保存后台探索启动状态") from error
        self._jobs[job.id] = job
        for item in items:
            item.agent.tools_manager.tool_call_start = None
            item.agent.tools_manager.tool_call_end = None
            if item.status == "queued":
                self._schedule(job, item, item.task)
        return job.snapshot()

    def continue_durable(self, durable: DurableSubagents, row: dict[str, Any]) -> dict[str, Any]:
        """接续持久化后台子项并保留原批次和终态投递身份"""
        if self._closed:
            raise ValueError("会话的后台探索已关闭")
        job_id = row["dispatch"]
        job = self._jobs.get(job_id)
        owner = background_owner()
        if job is None:
            options = json.loads(row["options"])
            rows = durable.store.job(job_id, owner)
            items = []
            for record in rows:
                agent = cast(_AsyncCodingSubAgent, durable.make_agent(record, asynchronous=True))
                result = agent.persistent_result(record["position"], record["task"])
                items.append(_JobItem(record["position"], record["task"], agent, status=result["status"],
                                      summary=result.get("summary"), error=result.get("error")))
            if not items:
                raise SubagentControlError("context_unavailable", "后台作业没有可用的子会话")
            execution = self._store.adopt_subagent(owner, job_id) if self._store is not None else 1
            job = _Job(job_id, owner, items, options["max_turns"], options["timeout_seconds"],
                       execution=execution, worktree_id=row["worktree_id"])
            self._jobs[job_id] = job
        else:
            if job.owner != owner:
                raise ValueError("当前调用方的后台任务不存在")
            if self._finished(job):
                job.execution += 1
        item = job.items[row["position"] - 1]
        if item.future is not None:
            return job.snapshot(item)
        row = durable.store.requeue(row)
        item.agent = cast(_AsyncCodingSubAgent, durable.make_agent(row, asynchronous=True))
        item.agent.tools_manager.tool_call_start = None
        item.agent.tools_manager.tool_call_end = None
        item.paused_by_user = False
        item.agent._pause_requested = False
        item.status, item.summary, item.error = "queued", None, None
        self._save(job)
        self._schedule(job, item, row["input"])
        return job.snapshot(item)

    def _save(self, job: _Job, notice: BackgroundJobNotice | None = None) -> None:
        """保存 job 的分项状态, 同时登记可选的终态通知 notice"""
        if self._store is not None:
            snapshot = job.snapshot(include_messages=False)
            results = []
            for result in cast(list[dict[str, object]], snapshot["results"]):
                for field in ("task", "summary", "error"):
                    value = result.get(field)
                    if isinstance(value, str) and len(value) > 32768:
                        result[field] = value[:32768]
                        result["truncated"] = True
                results.append(result)
            snapshot["results"] = results
            self._store.save("subagent", job.owner, snapshot, execution=job.execution,
                             worktree_id=job.worktree_id, task_id=job.task_id, notice=notice)

    def _checkpoint(self, job: _Job, notice: BackgroundJobNotice | None = None) -> None:
        """记录已发生的 job 状态变化, 存储异常由日志保留"""
        try:
            self._save(job, notice)
        except (OSError, sqlite3.Error) as error:
            logger.warning(f"[编程子代理] 保存后台作业 {job.id} 失败: {error}")

    def _schedule(self, job: _Job, item: _JobItem, text: str | _Instruction) -> None:
        """
        以空调用上下文启动任务, 不继承发起轮次的身份或审批作用域

        参数:
        - job: 提供本次执行限制的委派任务
        - item: 本次执行的子任务
        - text: 启动输入或需要跟踪送达状态的补充指令
        """
        context = job.workspace_context.copy()
        try:
            lease = context.run(acquire_worktree_lease)
        except (OSError, RuntimeError) as error:
            self._settle(job, item, error=error)
            return
        future = asyncio.create_task(self._run(job, item, text), context=context)
        item.future = future
        if lease is not None:
            future.add_done_callback(lambda _: lease.close(), context=Context())
        future.add_done_callback(lambda finished: self._done(job, item, finished), context=Context())

    async def _run(self, job: _Job, item: _JobItem, text: str | _Instruction) -> None:
        """
        占用一个运行名额并串行处理同一上下文中的补充指令

        参数:
        - job: 记录并发运行状态的委派任务
        - item: 本次探索的子任务
        - text: 初始输入或需要跟踪送达状态的补充指令
        """
        await asyncio.sleep(0)   # 先让启动调用关联 Task 并返回排队状态
        async with self.slots:
            item.status = "running"
            job.changed.set()
            background_exploration.set(True)   # 任务使用独立上下文, 工作线程继承相同的文件访问边界
            if item.agent.persistence is not None:
                store, _ = item.agent.persistence
                async with store.async_lock:
                    self._checkpoint(job)
                result = await item.agent.run_persistent(item.index, item.task, job.max_turns, job.timeout_seconds)
                item.status, item.summary, item.error = result["status"], result.get("summary"), result.get("error")
                async with store.async_lock:
                    self._settle(job, item)
                return
            self._checkpoint(job)
            async with asyncio.timeout(job.timeout_seconds):
                while True:
                    if isinstance(text, _Instruction):
                        text.status = "staged"
                    prompt = text.text if isinstance(text, _Instruction) else text
                    item.summary = await item.agent.forward(prompt, job.max_turns, take_followups=item.take_instructions,
                                                            on_model_request=item.apply_instructions)
                    followup = next((entry for entry in item.instructions if entry.status == "queued"), None)
                    if followup is None:
                        break
                    text = followup   # 模型返回最终回答时刚收到的指令进入下一轮
            self._settle(job, item)   # 在返回事件循环前确定终态, 后续指令可以安全开始新执行

    def _done(self, job: _Job, item: _JobItem, future: asyncio.Task[None]) -> None:
        """
        回收已退出的执行并发布终态, 包括尚未开始就被取消的任务

        参数:
        - job: 执行所属的委派任务
        - item: 已经退出的子任务
        - future: 已经结束的异步执行对象
        """
        if item.future is future:
            error = None if future.cancelled() else future.exception()
            self._settle(job, item, cancelled=future.cancelled(), error=error)

    def _settle(self, job: _Job, item: _JobItem, *, cancelled: bool = False, error: BaseException | None = None) -> None:
        """
        汇总单项结果并在整批完成时通知宿主

        参数:
        - job: 执行所属的委派任务
        - item: 需要记录结果的子任务
        - cancelled: 执行已响应取消
        - error: 执行失败时的原始异常
        """
        if item.paused_by_user:
            item.paused_by_user = False
            item.agent._pause_requested = False
            item.status, item.summary, item.error = "interrupted", None, "已由用户手动暂停"
            row_id = ""
            run_id = ""
            if item.agent.persistence is not None:
                store, row = item.agent.persistence
                store.pause(row)
                row_id = str(row["id"])
                run_id = str(row["run_id"])
            item.future = None
            job.changed.set()
            excerpt = item.task[:240] + ("…" if len(item.task) > 240 else "")
            pause_summary = (
                f"用户已手动暂停后台子代理 (agent_id={row_id or '-'}, run_id={run_id or '-'}, "
                f"job_id={job.id}, index={item.index}, status=interrupted, paused_by_user=true)。\n"
                f"任务内容: {excerpt}\n"
                "说明: 该子代理已保存检查点并暂停执行，请向用户反馈当前状态并等待确认，未经用户明确指示请勿重新派发同一任务。"
            )
            pause_notice = BackgroundJobNotice(
                f"{job.id}:pause:{(row_id or str(item.index))[:8]}",
                job.execution * 100 + item.pause_seq,
                "subagent",
                "interrupted",
                pause_summary,
                wake=True,
                worktree_id=job.worktree_id,
            )
            self._checkpoint(job, pause_notice if not self._closed else None)
            if not self._closed:
                try:
                    if self._notify is not None:
                        self._notify(pause_notice.job_id, "interrupted")
                        if self._finished(job):
                            self._notify(job.id, job.status)
                    if self._report is not None:
                        self._report(pause_notice)
                except Exception:
                    logger.error(f"[编程子代理] 发布用户暂停唤醒通知失败, job_id={job.id}\n{traceback.format_exc()}")
            return
        if cancelled or item.status == "cancelling":
            item.status, item.summary = "cancelled", None
            if item.agent.persistence is not None:
                store, row = item.agent.persistence
                store.finish(row, "cancelled")
        elif error is not None:
            item.summary = None
            if isinstance(error, Exception):
                result = _explore_error(item.index, item.task, item.agent.context_id, error)
                item.status, item.error = result["status"], result.get("error")
            else:
                item.status, item.error = "failed", "子任务异常退出"
        elif item.agent.persistence is None:
            item.status = "completed"
        item.future = None
        for instruction in item.instructions:
            if instruction.status in ("queued", "staged"):
                instruction.status = "discarded"
        job.changed.set()
        notice = job.notice() if not self._closed and self._finished(job) else None
        self._checkpoint(job, notice)
        if not self._closed and self._finished(job):
            try:
                if self._notify is not None:
                    self._notify(job.id, job.status)
                if self._report is not None and notice is not None:
                    self._report(notice)
            except Exception:
                logger.error(f"[编程子代理] 发布后台任务完成事件失败, job_id={job.id}\n{traceback.format_exc()}")

    @staticmethod
    def _finished(job: _Job, item: _JobItem | None = None) -> bool:
        """
        判断指定范围是否全部到达终态

        参数:
        - job: 未指定子任务时检查的整批任务
        - item: 可选的单项等待目标
        """
        return item.status in _TERMINAL if item is not None else all(entry.status in _TERMINAL for entry in job.items)

    @staticmethod
    def _cancel(job: _Job, item: _JobItem) -> bool:
        """
        请求取消执行, 保留状态直到底层协程退出

        参数:
        - job: 需要唤醒等待者的委派任务
        - item: 接收取消请求的子任务

        返回:
        - 本次已发出取消请求时为 True
        """
        future = item.future
        if future is not None and not future.done() and item.status != "cancelling":
            item.status = "cancelling"
            future.cancel()
            job.changed.set()
            return True
        return False

    async def pause_item_by_user(self, agent_id: str) -> dict[str, Any]:
        """
        由用户在前端触发可恢复暂停, 保留检查点并在后台模式唤醒主智能体

        参数:
        - agent_id: 目标持久子代理标识

        返回:
        - 含 ok, agent_id, run_id, status, paused_by_user 的最新状态描述
        """
        owner = background_owner()
        for job in list(self._jobs.values()):
            if job.owner != owner:
                continue
            for item in job.items:
                persistence = item.agent.persistence
                if persistence is None or str(persistence[1]["id"]) != agent_id:
                    continue
                future = item.future
                if future is None or future.done() or item.status not in ("queued", "running", "cancelling"):
                    raise SubagentControlError("run_conflict", "该子代理当前未在运行，无需暂停")
                item.paused_by_user = True
                item.pause_seq += 1
                item.agent._pause_requested = True
                if item.status != "cancelling":
                    item.status = "cancelling"
                future.cancel()
                job.changed.set()
                await asyncio.gather(future, return_exceptions=True)
                if item.future is future:
                    await asyncio.sleep(0)
                store, _row = persistence
                latest = store.describe(store.get_by_id(agent_id))
                return {**latest, "job_id": job.id, "paused_by_user": True}

        fg_entry = self._foreground.get(agent_id)
        if fg_entry is not None:
            fg_agent, fg_task = fg_entry
            if not fg_task.done() and fg_agent.persistence is not None:
                fg_agent._pause_requested = True
                fg_task.cancel()
                await asyncio.gather(fg_task, return_exceptions=True)
                store, _row = fg_agent.persistence
                latest = store.describe(store.get_by_id(agent_id))
                return {**latest, "paused_by_user": True}

        raise SubagentControlError("run_conflict", "该子代理当前未在运行，无需暂停")

    async def control(
        self, operation: str, job_id: str, index: int | None, timeout_seconds: int, instructions: str,
    ) -> dict[str, object]:
        """
        对调用方可见的后台任务执行单次控制操作

        参数:
        - operation: status, wait, cancel 或 message
        - job_id: 后台委派返回的任务标识
        - index: 从 1 开始的子任务位置, None 表示整批
        - timeout_seconds: wait 的最长阻塞时间, 超时即返回当前状态
        - instructions: message 需要发送的补充文本
        """
        owner = background_owner()
        if operation == "list" and not self._closed:
            jobs = (await asyncio.to_thread(self._store.recent, "subagent", owner) if self._store is not None
                    else [job.snapshot() for job in self._jobs.values() if job.owner == owner])
            return {"ok": True, "jobs": jobs}
        job = self._jobs.get(job_id)
        if not self._closed and job is None and self._store is not None:
            await asyncio.to_thread(self._store.recover)
            saved = await asyncio.to_thread(self._store.get, "subagent", owner, job_id)
            if saved is not None:
                if operation == "message":
                    raise ValueError("已持久化的旧子代理作业没有可接续的实时上下文")
                results = saved.get("results", [])
                assert isinstance(results, list)
                if operation == "wait" and (index is None or len(results) == 1):
                    collect_background_result(f"job:subagent:{job_id}:{saved['execution']}")
                if index is not None:
                    if not 1 <= index <= len(results):
                        raise ValueError("index 超出任务批次范围")
                    item = results[index - 1]
                    saved = {**saved, "results": [item], "status": item["status"]}
                if operation == "cancel":
                    return {**saved, "cancel_requested": False, "reason": "already_terminal" if
                            all(entry["status"] in _TERMINAL for entry in cast(list[dict[str, Any]], saved["results"]))
                            else "not_running"}
                return saved
        if self._closed or job is None or job.owner != owner:
            raise ValueError("当前调用方的后台任务不存在或会话已关闭")
        if index is not None and not 1 <= index <= len(job.items):
            raise ValueError("index 超出任务批次范围")
        item = None if index is None else job.items[index - 1]

        if operation == "wait":
            try:
                async with asyncio.timeout(timeout_seconds):
                    while not self._finished(job, item):
                        job.changed.clear()
                        await job.changed.wait()
            except TimeoutError:
                return {**job.snapshot(item), "wait_timed_out": True}
            if item is None or len(job.items) == 1:
                collect_background_result(job.notice().input_id)
        elif operation == "cancel":
            if self._finished(job, item):
                return {**job.snapshot(item), "cancel_requested": False, "reason": "already_terminal"}
            targets = job.items if item is None else [item]
            requested = sum(self._cancel(job, entry) for entry in targets)
            if requested:
                self._checkpoint(job)
                return {**job.snapshot(item), "cancel_requested": True}
            reason = "already_cancelling" if any(entry.status == "cancelling" for entry in targets) else "not_running"
            return {**job.snapshot(item), "cancel_requested": False, "reason": reason}
        elif operation == "message":
            if item is None and len(job.items) == 1:
                item = job.items[0]
            if item is None or not instructions.strip():
                raise ValueError("message 需要非空 instructions, 批量任务还需要指定 index")
            message = _Instruction(uuid4().hex, f"[父代理补充指令]\n{instructions}")
            if item.status not in ("completed", "queued", "running"):
                raise ValueError("只能向排队中、运行中或已完成的任务补充指令")
            if len(item.instructions) >= 32:
                expired = next((entry for entry in item.instructions if entry.status in ("applied", "discarded")), None)
                if expired is None:
                    raise ValueError("当前子任务待处理的补充指令已达上限")
                item.instructions.remove(expired)
            item.instructions.append(message)
            if item.status == "completed":
                if self._finished(job):
                    job.execution += 1
                item.status, item.summary = "queued", None
                self._checkpoint(job)
                self._schedule(job, item, message)
                job.changed.set()
            return {**job.snapshot(item), "message": message.public()}
        elif operation != "status":
            raise ValueError("operation 必须是 status、wait、cancel 或 message")
        return job.snapshot(item)

    def close(self) -> None:
        """停止接受任务并请求取消所有未退出的探索"""
        self._closed = True
        for job in self._jobs.values():
            for item in job.items:
                self._cancel(job, item)

    async def drain(self) -> None:
        """等候已取消的探索退出, 然后释放保留的子会话上下文"""
        futures = [item.future for job in self._jobs.values() for item in job.items if item.future is not None]
        if futures:
            await asyncio.shield(asyncio.gather(*futures, return_exceptions=True))
        self._jobs.clear()


class AsyncSubagentControlTool(AsyncTool):
    """供父代理查询、等待、取消或接续会话内的后台探索"""

    tool_name = "subagent_control"
    description = "查询持久子会话、发补充指令或恢复中断轮次。后台探索还支持按 job_id 查询、等待和取消。"
    params_dict: dict[str, Any] = CONTROL_PARAMS
    """按子会话或后台批次寻址的参数定义"""

    def __init__(self, jobs: SubagentJobs, *, durable: DurableSubagents | None = None) -> None:
        """
        绑定子代理工具所在会话的任务表

        参数:
        - jobs: 当前会话的后台探索任务表
        - durable: 当前父会话的持久子会话目录, 独立构造时可省略
        """
        super().__init__()
        self._jobs = jobs
        self._durable = durable
        """当前父会话可访问的持久子会话"""

    def host_target(self, agent_id: str, run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """为宿主任务管理接口查询当前会话有权管理的子轮次"""
        if self._durable is None:
            raise SubagentControlError("context_unavailable", "持久子会话不可用")
        return self._durable.target(agent_id, "", None, run_id)

    def authorize_uncertain_step(self, agent_id: str, run_id: str, step_id: str) -> None:
        """仅由宿主用户接口确认一次未知结果步骤的重试"""
        row, result = self.host_target(agent_id, run_id)
        if (row["run_id"] != run_id or result["status"] != "needs_attention"
                or result.get("step_id") != step_id):
            raise SubagentControlError("run_conflict", "该任务没有指定的待确认步骤")
        assert self._durable is not None
        self._durable.require_workspace(row)
        self._durable.store.runs(agent_id).authorize_retry(run_id, step_id, interrupted=True)

    async def pause_by_user(self, agent_id: str) -> dict[str, Any]:
        """由宿主前端触发指定运行中子代理的可恢复暂停并通知主智能体"""
        if self._durable is None:
            raise SubagentControlError("context_unavailable", "持久子会话不可用")
        owner = background_owner()
        self._durable.store.get(agent_id, owner=owner)
        return await self._jobs.pause_item_by_user(agent_id)

    async def execute(
        self, operation: str, job_id: str = "", *, index: int | None = None, timeout_seconds: int = 30,
        instructions: str = "", agent_id: str = "", run_id: str = "", scope: str = "jobs",
        limit: int = 20, cursor: str = "",
    ) -> dict[str, object]:
        """
        校验控制参数并对指定任务执行操作

        参数:
        - operation: 查询, 等待, 取消, 发消息, 分页或恢复
        - job_id: 启动后台探索后返回的任务标识
        - index: 可选的任务序号, 从 1 开始
        - timeout_seconds: wait 的最长等待时间, 默认 30 秒
        - instructions: message 要发送的补充文本
        - agent_id: 新接口使用的持久子会话标识
        - run_id: 可选的查询轮次, 恢复时必填
        - scope: list 的 jobs 或 agents 视图
        - limit: 子会话分页数目上限, 默认 20
        - cursor: 子会话分页的 next_cursor
        """
        try:
            if not isinstance(job_id, str) or not isinstance(instructions, str):
                raise ValueError("job_id 和 instructions 必须是文本")
            if operation != "list" and not (job_id or agent_id):
                raise ValueError("操作需要 agent_id 或 job_id")
            if index is not None:
                index, error = _parse_integer_argument(index, "index", minimum=1, maximum=_MAX_TASKS)
                if error is not None:
                    raise ValueError(error)
            duration, error = _parse_integer_argument(timeout_seconds, "timeout_seconds", minimum=1, maximum=60)
            if error is not None or duration is None:
                raise ValueError(error or "timeout_seconds 无效")
            if self._durable is not None and (agent_id or run_id or scope == "agents" or operation in {"message", "resume"}):
                return await self._control_durable(operation, job_id, index, duration, instructions, agent_id, run_id,
                                                   limit, cursor)
            return await self._jobs.control(operation, job_id, index, duration, instructions)
        except (ValueError, OSError, sqlite3.Error) as error:
            return control_error(self.get_tool_name(), error)

    async def _control_durable(
        self, operation: str, job_id: str, index: int | None, timeout: int, instructions: str,
        agent_id: str, run_id: str, limit: int, cursor: str,
    ) -> dict[str, Any]:
        """通过持久身份处理控制请求, 后台等待和取消沿用批次调度器"""
        durable = self._durable
        assert durable is not None
        if operation == "list":
            return await asyncio.to_thread(durable.store.page, background_owner(), limit, cursor)
        row, status = durable.target(agent_id, job_id, index, run_id)
        options = json.loads(row["options"])
        if operation == "status":
            return status
        if operation in {"wait", "cancel"}:
            if not options["background"] or run_id and run_id != row["run_id"]:
                raise ValueError("wait 或 cancel 仅用于当前后台执行")
            return await self._jobs.control(operation, row["dispatch"], row["position"], timeout, "")
        message_id = ""
        if operation == "message":
            if run_id or not instructions.strip():
                raise ValueError("message 需要非空 instructions 并定位到最新轮次")
            try:
                async with durable.store.async_lock:
                    row, message_id, _ = durable.store.message(row, instructions, allow_start=False)
            except SubagentStartRequired:
                pass
            else:
                current = durable.store.describe(row)
                message = next((entry for entry in current.get("messages", []) if entry["message_id"] == message_id),
                               {"message_id": message_id, "status": "queued"})
                current["message"] = message
                if job_id:
                    return {**await self._jobs.control("status", job_id, index, timeout, ""),
                            "message": message}
                return current
        elif operation == "resume":
            async with durable.store.async_lock:
                pending = durable.resume_target(row, status, run_id, lambda: {})
                if pending and (pending["status"] != "completed" or not has_pending_messages(pending)):
                    return pending
        else:
            raise ValueError("不支持的子代理控制操作")
        execution: _AsyncCodingSubAgent | dict[str, Any]
        async with durable.scoped_workspace(row):
            durable.saved_model(options)
            async with durable.store.async_lock:
                if operation == "message":
                    row, message_id, fresh = durable.store.message(row, instructions)
                    if not fresh:
                        return {**durable.store.describe(row), "message": {"message_id": message_id, "status": "queued"}}
                elif status["status"] == "completed":
                    successor = durable.store.continue_pending(row)
                    if successor is None:
                        return status
                    row = successor
                if options["background"]:
                    execution = self._jobs.continue_durable(durable, row)
                else:
                    execution = cast(_AsyncCodingSubAgent, durable.make_agent(row, asynchronous=True))
            if isinstance(execution, _AsyncCodingSubAgent):
                async with self._jobs.slots:
                    result = dict(await execution.run_persistent(row["position"], row["task"],
                                                                 options["max_turns"], options["timeout_seconds"]))
            else:
                result = execution
        if message_id:
            latest = durable.store.describe(durable.store.get_by_id(row["id"]))
            result["message"] = next((entry for entry in latest.get("messages", []) if entry["message_id"] == message_id),
                                     {"message_id": message_id, "status": "queued"})
        return result
