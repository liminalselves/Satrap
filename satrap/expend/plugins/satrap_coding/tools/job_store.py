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


class BackgroundJobStore:
    """使用会话执行库隔离作业状态, 以作业 ID 和执行序号去重"""

    def __init__(self, store: RunStore, *, wake_chat: bool) -> None:
        """
        绑定持久化后台作业与主轮次输入存储

        参数:
        - store: 当前主工作流的执行存储, scope 作为隔离键
        - wake_chat: Chat 作业终态同时写入主轮次持久输入队列
        """
        self.store = store
        self.inbox = TurnInputStore(store)
        self.wake_chat = wake_chat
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
                snapshot.update(status="interrupted", error=message)
                for result in snapshot.get("results", []):
                    if result["status"] in _ACTIVE:
                        result.update(status="interrupted", error=message)
                db.execute("""
                    UPDATE coding_background_jobs SET status='interrupted', snapshot=?, updated_at=?
                    WHERE scope=? AND kind=? AND id=?
                """, (json.dumps(snapshot, ensure_ascii=False), time(), self.store.scope, row["kind"], row["id"]))
                notice = BackgroundJobNotice(row["id"], row["execution"], row["kind"], "interrupted", message,
                                             worktree_id=row["worktree_id"])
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
