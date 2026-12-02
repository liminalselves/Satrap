"""持久化后台作业的有界状态, 同事务登记宿主唤醒输入"""
from __future__ import annotations

from time import time
from hashlib import sha256
from sqlite3 import Connection
from uuid import uuid4
import json
import re
import weakref

from satrap.core.framework.Base.execution.inbox import TurnInput, TurnInputStore
from satrap.core.framework.Base.execution.store import RunStore
from satrap.core.storage.file_lock import FileLease, FileLock
from satrap.core.type.plugin.background import BackgroundJobKind, BackgroundJobNotice

from .background import BackgroundOwner


_BOOT = uuid4().hex   # 同一进程重建工具时保留正在执行的真实作业
_KEEP_SECONDS = 7 * 24 * 60 * 60
_ACTIVE = {"starting", "running", "queued", "cancelling"}


def subagent_summary(results: list[dict[str, object]]) -> str:
    """按原序汇总整批子代理结果, 每项保留相同的输出预算"""
    marker = "… [单项摘要已截断, 可用 subagent_control 查询]"
    lines = []
    for result in results:
        text = str(result.get("summary") or result.get("error") or "")
        if len(text) > 480:
            text = text[:480 - len(marker)] + marker
        lines.append(f"{result['index']}. [{result['status']}] {text}")
    return "\n".join(lines)


class BackgroundJobStore:
    """使用会话执行库隔离作业状态, 以作业 ID 和执行序号去重"""

    def __init__(self, store: RunStore, *, wake_chat: bool, subagent_scope: str | None = None) -> None:
        """
        绑定持久化后台作业与主轮次输入存储

        参数:
        - store: 当前主工作流的执行存储, scope 作为隔离键
        - wake_chat: Chat 作业终态同时写入主轮次持久输入队列
        - subagent_scope: 子会话目录归属的父会话, 省略时等于工作流作用域
        """
        self.store = store
        self.inbox = TurnInputStore(store)
        self.wake_chat = wake_chat
        self._subagent_scope = subagent_scope or store.scope
        """用于重启结算时定位子工作流执行记录"""
        self._boot = _BOOT
        self._lock_root = store.database.parent / "locks" / "coding-jobs" / sha256(
            f"{store.database}\0{store.scope}".encode("utf-8"),
        ).hexdigest()
        lease = FileLease(self._lock_root / f"{self._boot}.lock", shared=True)
        self._lease = weakref.finalize(self, lease.close)
        with store.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS coding_background_jobs (
                    scope TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL,
                    boot TEXT NOT NULL, execution INTEGER NOT NULL, status TEXT NOT NULL,
                    worktree_id TEXT, task_id TEXT, snapshot TEXT NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY(scope, kind, id)
                )
            """)
        self.recover()

    def recover(self) -> None:
        """结算旧进程尚未确认的作业, 不自动重复执行"""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""
                SELECT * FROM coding_background_jobs WHERE scope=? AND boot!=?
                AND status IN ('starting','running','queued','cancelling')
            """, (self.store.scope, self._boot)).fetchall()
            live: dict[str, bool] = {}
            for row in rows:
                boot = row["boot"]
                if boot not in live:
                    live[boot] = self._alive(boot)
                if live[boot]:
                    continue
                snapshot = json.loads(row["snapshot"])
                message = "宿主重启后无法确认原作业是否退出或已产生副作用"
                durable = row["kind"] == "subagent" and any(
                    "agent_id" in result for result in snapshot.get("results", []))
                for result in snapshot.get("results", []):
                    run = None
                    if durable and "agent_id" in result:
                        run = db.execute("""
                            SELECT a.run_id, a.state, r.status, r.result FROM coding_subagents a
                            LEFT JOIN agent_runs r ON r.id=a.run_id AND r.scope=?
                            WHERE a.scope=? AND a.dispatch=? AND a.id=?""",
                            (f"{self._subagent_scope}_coding_sub_{result['agent_id']}", self._subagent_scope,
                             row["id"], result["agent_id"])).fetchone()
                    if result["status"] not in _ACTIVE and (run is None or run["run_id"] == result.get("run_id")):
                        continue
                    if run is not None:
                        result["run_id"] = run["run_id"]
                    result.pop("summary", None)
                    result.pop("error", None)
                    if run is not None and run["status"] == "completed":
                        result.update(status="completed", summary=run["result"] or "")
                    elif run is not None and run["state"] in {"timed_out", "cancelled"}:
                        result.update(status=run["state"], error=message)
                    elif run is not None and run["status"] in {"failed", "needs_attention", "cancelled"}:
                        result.update(status=run["status"], error=message)
                    else:
                        result.update(status="interrupted", error=message)
                if durable:
                    states = {result["status"] for result in snapshot["results"]}
                    status = next(iter(states)) if len(states) == 1 else "partial"
                    summary = subagent_summary(snapshot["results"])
                    snapshot.update(status=status)
                else:
                    status, summary = "interrupted", message
                    snapshot.update(status=status, error=summary)
                db.execute("""
                    UPDATE coding_background_jobs SET status=?, snapshot=?, updated_at=?
                    WHERE scope=? AND kind=? AND id=?
                """, (status, json.dumps(snapshot, ensure_ascii=False), time(), self.store.scope, row["kind"], row["id"]))
                notice = BackgroundJobNotice(row["id"], row["execution"], row["kind"], status, summary,
                                             worktree_id=row["worktree_id"], wake=status != "cancelled")
                self._enqueue(db, notice)
            db.execute("""
                DELETE FROM coding_background_jobs WHERE scope=? AND updated_at<?
                AND status NOT IN ('starting','running','queued','cancelling')
            """, (self.store.scope, time() - _KEEP_SECONDS))

    def _alive(self, boot: str) -> bool:
        """检查 boot 对应进程是否仍持有该会话的后台作业租约"""
        if re.fullmatch(r"[0-9a-f]{32}", boot) is None:
            return False
        try:
            with FileLock(self._lock_root / f"{boot}.lock", timeout=0):
                return False
        except TimeoutError:
            return True

    def close(self) -> None:
        """只在调用方已经完成后台工作时主动释放进程租约"""
        self._lease()

    def adopt_subagent(self, owner: BackgroundOwner, job_id: str) -> int:
        """接手已结束或已失去执行者的子代理批次, 分配下一次通知序号"""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT boot,execution,status FROM coding_background_jobs
                WHERE scope=? AND kind='subagent' AND id=? AND owner=?""",
                (self.store.scope, job_id, json.dumps(owner))).fetchone()
            if row is None:
                return 1
            if row["status"] in _ACTIVE and (row["boot"] == self._boot or self._alive(row["boot"])):
                raise ValueError("后台批次仍由活动执行者持有")
            execution = row["execution"] + 1
            db.execute("""UPDATE coding_background_jobs SET boot=?,execution=? WHERE scope=? AND kind='subagent' AND id=?""",
                       (self._boot, execution, self.store.scope, job_id))
            return execution

    def _enqueue(self, db: Connection, notice: BackgroundJobNotice) -> None:
        """将 notice 在调用方事务 db 中登记为稳定 ID 的主 Agent 输入"""
        if self.wake_chat and notice.wake:
            kind = "shell_result" if notice.kind == "shell" else "subagent_result"
            self.inbox.insert(db, TurnInput(notice.input_id, kind, notice.input_text()))

    def save(
        self, kind: BackgroundJobKind, owner: BackgroundOwner, snapshot: dict[str, object],
        *, execution: int = 1, worktree_id: str | None = None, task_id: str | None = None,
        notice: BackgroundJobNotice | None = None,
    ) -> None:
        """
        保存最新快照和可能的一次终态通知

        参数:
        - kind: 后台 Shell 或后台探索
        - owner: 当前会话中可查询该作业的发起者身份
        - snapshot: 控制工具返回的状态及有界输出
        - execution: 作业每次接续时递增的序号
        - worktree_id: 作业所属的独立工作区, 普通会话为空
        - task_id: 发起工具调用的主任务 ID
        - notice: 本次执行的终态通知, 中间状态省略
        """
        with self.store.connect() as db:
            updated = db.execute("""
                INSERT INTO coding_background_jobs(scope,kind,id,owner,boot,execution,status,worktree_id,task_id,snapshot,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,kind,id) DO UPDATE SET execution=excluded.execution, status=excluded.status,
                    snapshot=excluded.snapshot, updated_at=excluded.updated_at
                WHERE coding_background_jobs.boot=excluded.boot AND coding_background_jobs.execution<=excluded.execution
            """, (self.store.scope, kind, snapshot["job_id"], json.dumps(owner), self._boot, execution,
                  snapshot["status"], worktree_id, task_id, json.dumps(snapshot, ensure_ascii=False), time()))
            if notice is not None and updated.rowcount == 1:
                self._enqueue(db, notice)

    def get(self, kind: BackgroundJobKind, owner: BackgroundOwner, job_id: str) -> dict[str, object] | None:
        """按 kind, owner 和 job_id 读取同一会话的作业完整快照"""
        with self.store.connect() as db:
            row = db.execute("""
                SELECT snapshot, execution, worktree_id FROM coding_background_jobs WHERE scope=? AND kind=? AND owner=? AND id=?
            """, (self.store.scope, kind, json.dumps(owner), job_id)).fetchone()
        return ({**json.loads(row["snapshot"]), "execution": row["execution"], "worktree_id": row["worktree_id"]}
                if row is not None else None)

    def recent(self, kind: BackgroundJobKind, owner: BackgroundOwner) -> list[dict[str, object]]:
        """按最近更新时间返回 kind 和 owner 范围内最多 32 个作业摘要"""
        with self.store.connect() as db:
            rows = db.execute("""
                SELECT id,status,execution,worktree_id,task_id,updated_at FROM coding_background_jobs
                WHERE scope=? AND kind=? AND owner=? ORDER BY updated_at DESC,id LIMIT 32
            """, (self.store.scope, kind, json.dumps(owner))).fetchall()
        return [{"job_id": row["id"], **{key: row[key] for key in row.keys() if key != "id"}} for row in rows]
