"""持久子会话目录, 使用主会话归属和执行存储区分调度状态与运行状态"""

from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection
from time import time
from typing import Any, Callable
from uuid import uuid4
import asyncio
import json, re, weakref

from satrap.core.framework.Base.execution.inbox import TurnInput, TurnInputStore
from satrap.core.framework.Base.execution.store import RunStore, async_storage_lock, encode, fingerprint
from satrap.core.storage.subagent_schema import SUBAGENT_SCHEMA
from satrap.core.storage.context_catalog import CATALOG_WRITE
from satrap.core.storage.file_lock import FileLease, FileLock
from satrap.core.call_context import current_tool_step

from .background import BackgroundOwner, background_owner


_BOOT = uuid4().hex
"""用于辨别服务重启前预留而未开跑的任务"""


class SubagentStartRequired(Exception):
    """补充消息需要在原工作区中创建新轮次, 当前事务没有写入"""


class SubagentControlError(ValueError):
    """携带控制工具可直接返回的结构化错误类型"""

    def __init__(self, code: str, message: str):
        """
        保存可供工具调用方处理的错误

        参数:
        - code: 稳定错误类型
        - message: 可见的错误说明
        """
        super().__init__(message)
        self.code = code
        """控制工具错误响应的 error_type"""


class SubagentStore:
    """以所属父会话为边界保存子代理身份及待运行请求"""

    def __init__(self, database: str | Path, scope: str):
        """
        初始化子会话目录

        参数:
        - database: 父会话使用的 SQLite 文件
        - scope: 拥有子会话的父会话 ID
        """
        self.parent = RunStore(database, scope)
        """共享数据库及父会话作用域"""
        self._boot_locks = self.parent.database.parent / "locks" / "coding-subagents" / fingerprint([
            str(self.parent.database), scope,
        ])
        """当前父会话的进程存活锁目录"""
        lease = FileLease(self._boot_locks / f"{_BOOT}.lock", shared=True)
        self._release_boot = weakref.finalize(self, lease.close)
        """子会话目录失效后释放进程租约"""
        with self.parent.connect() as db:
            db.executescript(SUBAGENT_SCHEMA)

    @property
    def async_lock(self) -> asyncio.Lock:
        """与父工作流共用该数据库的短事务协调锁"""
        return async_storage_lock(self.parent.database)

    def runs(self, agent_id: str) -> RunStore:
        """
        取得此父会话下指定子代理的通用执行存储

        参数:
        - agent_id: 调用方已经确认归属的子会话 ID

        返回:
        - 保持独立执行作用域的同库存储
        """
        return RunStore(self.parent.database, self.runs_scope(agent_id), initialized=True)

    def _boot_alive(self, boot: str) -> bool:
        """通过操作系统锁判断调度进程是否仍可交付任务"""
        if boot == _BOOT:
            return True
        if re.fullmatch(r"[0-9a-f]{32}", boot) is None:
            return False
        try:
            with FileLock(self._boot_locks / f"{boot}.lock", timeout=0):
                return False
        except TimeoutError:
            return True

    @staticmethod
    def turn_id(run_id: str) -> int:
        """从随机任务 ID 派生步骤输入所需的稳定整数轮次键"""
        return int(run_id[:15], 16)

    def register(
        self, tasks: list[str], options: dict[str, Any], workspace: Path, worktree_id: str | None,
        *, before_create: Callable[[], None] | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """
        一次事务登记整批子会话, 父工具步骤重放时返回原标识

        参数:
        - tasks: 原始输入顺序的委派任务
        - options: 冻结的角色, 提示, 工具和执行选项
        - workspace: 委派使用的规范工作区
        - worktree_id: 宿主当前绑定的工作树标识
        - before_create: 仅新委派在写入前检查调度容量

        返回:
        - 委派标识及各项初始执行记录
        """
        owner = encode(background_owner())
        step = current_tool_step()
        dispatch = fingerprint([self.parent.scope, owner, step]) if step is not None else uuid4().hex
        serialized = encode(options)
        with self.parent.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM coding_subagents WHERE scope=? AND dispatch=? ORDER BY position",
                              (self.parent.scope, dispatch)).fetchall()
            if rows and [(row["task"], row["options"], row["workspace"], row["worktree_id"]) for row in rows] != [
                (task, serialized, str(workspace), worktree_id) for task in tasks
            ]:
                raise SubagentControlError("configuration_changed", "原委派的参数或工作区已改变")
            if not rows:
                if before_create is not None:
                    before_create()
                for position, task in enumerate(tasks, 1):
                    run_id = uuid4().hex
                    db.execute("""INSERT INTO coding_subagents VALUES
                        (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (self.parent.scope, uuid4().hex, dispatch, position, owner, worktree_id,
                         str(workspace), task, serialized, run_id, run_id, task, None, _BOOT, "queued", time()))
                rows = db.execute("SELECT * FROM coding_subagents WHERE scope=? AND dispatch=? ORDER BY position",
                                  (self.parent.scope, dispatch)).fetchall()
        return dispatch, [dict(row) for row in rows]

    def get(self, agent_id: str, *, owner: BackgroundOwner) -> dict[str, Any]:
        """
        按父会话与调用者读取子代理, 越权和不存在使用相同错误

        参数:
        - agent_id: 请求访问的持久子会话 ID
        - owner: 宿主提供的可信调用身份, 嵌入会话可为 None

        返回:
        - 子会话记录, 无访问权限时抛出控制错误
        """
        with self.parent.connect() as db:
            row = db.execute("SELECT * FROM coding_subagents WHERE scope=? AND id=? AND owner=?",
                             (self.parent.scope, agent_id, encode(owner))).fetchone()
        if row is None:
            raise SubagentControlError("agent_not_found", "当前调用方的子代理不存在")
        return dict(row)

    def get_by_id(self, agent_id: str) -> dict[str, Any]:
        """供已确认归属的调度器重新读取自身更新的子会话"""
        with self.parent.connect() as db:
            row = db.execute("SELECT * FROM coding_subagents WHERE scope=? AND id=?",
                             (self.parent.scope, agent_id)).fetchone()
        if row is None:
            raise SubagentControlError("agent_not_found", "子代理已删除")
        return dict(row)

    def job(self, job_id: str, owner: BackgroundOwner) -> list[dict[str, Any]]:
        """按原批次顺序取得当前发起者可见的后台子项"""
        with self.parent.connect() as db:
            rows = db.execute("""SELECT * FROM coding_subagents WHERE scope=? AND dispatch=? AND owner=?
                AND json_extract(options,'$.background')=1 ORDER BY position""",
                (self.parent.scope, job_id, encode(owner))).fetchall()
        return [dict(row) for row in rows]

    def for_job(self, job_id: str, owner: BackgroundOwner, index: int | None) -> dict[str, Any]:
        """用原有批次参数定位单项子会话"""
        rows = self.job(job_id, owner)
        if not rows:
            raise SubagentControlError("context_unavailable", "该后台作业没有可接续的子会话")
        if index is None and len(rows) != 1:
            raise ValueError("批量作业需要指定 index")
        if index is not None and not 1 <= index <= len(rows):
            raise ValueError("index 超出任务批次范围")
        return rows[(index or 1) - 1]

    def page(self, owner: BackgroundOwner, limit: int, cursor: str) -> dict[str, Any]:
        """
        按稳定标识分页返回当前调用者的子会话摘要

        参数:
        - owner: 请求列表的可信调用者身份
        - limit: 本页返回上限
        - cursor: 上页最后一个子会话 ID, 空字符串从头开始

        返回:
        - 子会话摘要与可选的下一页游标
        """
        with self.parent.connect() as db:
            rows = db.execute("""SELECT * FROM coding_subagents
                WHERE scope=? AND owner=? AND id>? ORDER BY id LIMIT ?""",
                (self.parent.scope, encode(owner), cursor, limit + 1)).fetchall()
        return {"ok": True, "agents": [self.describe(dict(row)) for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}

    def describe(self, row: dict[str, Any], run_id: str = "") -> dict[str, Any]:
        """
        合成指定轮次的状态

        参数:
        - row: 调用方已校验归属的子会话记录
        - run_id: 指定历史轮次, 空字符串查询最新轮次

        返回:
        - 可公开的状态、摘要和消息投递标记, 不包含模型请求或工具参数
        """
        agent_id = row["id"]
        run_id = run_id or row["run_id"]
        store = self.runs(agent_id)
        with store.connect() as db:
            run = db.execute("SELECT status,result,error FROM agent_runs WHERE scope=? AND id=?",
                             (store.scope, run_id)).fetchone()
            if run is None and run_id != row["run_id"]:
                raise SubagentControlError("run_not_found", "该子代理不存在指定执行")
            messages = db.execute("""SELECT id,step_key,discarded FROM agent_turn_inputs
                WHERE scope=? AND turn_id=? AND kind='subagent_steer' ORDER BY created_at,rowid""",
                (store.scope, self.turn_id(run_id))).fetchall()
            step = db.execute("""SELECT step_key FROM agent_steps
                WHERE run_id=? AND kind='tool' AND status='running' AND recovery_policy='manual'
                ORDER BY rowid LIMIT 1""", (run_id,)).fetchone() if run is not None else None
        status = run["status"] if run is not None else row["state"]
        if run_id == row["run_id"]:
            if row["state"] in {"timed_out", "cancelled"} and status != "completed":
                status = row["state"]
            elif row["state"] == "queued" and status in {"failed", "interrupted", "running"}:
                status = "queued" if self._boot_alive(row["boot"]) else "interrupted"
            elif status in {"queued", "running"} and not self._boot_alive(row["boot"]):
                status = "interrupted"
        options = json.loads(row["options"])
        result = {"ok": True, "agent_id": agent_id, "run_id": run_id, "task": row["task"],
                  "role": options["role"], "status": status, "worktree_id": row["worktree_id"]}
        if options.get("model_config"):
            result.update(model_config=options["model_config"], model=options["model"])
        if run is not None and status == "completed":
            result["summary"] = run["result"] or ""
        if step is not None and status in {"interrupted", "failed", "needs_attention"}:
            result.update(status="needs_attention", step_id=step["step_key"], error="工具步骤结果未知, 等待用户确认")
        if messages:
            result["messages"] = [{"message_id": message["id"], "status": "discarded" if message["discarded"]
                                   else "applied" if message["step_key"] is not None else "queued"}
                                  for message in messages]
        return result

    def start(self, row: dict[str, Any], timeout: int | None, system_prompt: str) -> float | None:
        """
        登记执行者和时限, 首次启动时原子初始化系统提示

        参数:
        - row: 当前执行预留记录
        - timeout: 探索轮次执行时限秒数, 执行角色为 None
        - system_prompt: 第一次执行时写入的最终角色提示

        返回:
        - 探索轮次的绝对截止时间, 恢复沿用已保存的时间
        """
        with self.parent.connect() as db:
            cursor = db.execute("""UPDATE coding_subagents SET boot=?,state='running',
                deadline=COALESCE(deadline,?),updated_at=? WHERE scope=? AND id=? AND run_id=?
                AND state NOT IN ('cancelled','timed_out') RETURNING deadline""",
                (_BOOT, time() + timeout if timeout is not None else None, time(),
                 self.parent.scope, row["id"], row["run_id"]))
            updated = cursor.fetchone()
            cursor.close()
            if updated is not None:
                scope = self.runs_scope(row["id"])
                db.execute("""INSERT INTO chat_history(conversation_id,role,content)
                    SELECT ?,'system',? WHERE NOT EXISTS
                    (SELECT 1 FROM chat_history WHERE conversation_id=?)""", (scope, system_prompt, scope))
                db.execute(CATALOG_WRITE, (scope, self.parent.scope, "subagent", None, "coding", time(), None, None))
        if updated is None:
            raise SubagentControlError("run_conflict", "子代理执行已更换或结束")
        return updated[0]

    def requeue(self, row: dict[str, Any]) -> dict[str, Any]:
        """登记由当前进程重新排队的后台轮次, 保留原输入和期限"""
        with self.parent.connect() as db:
            cursor = db.execute("""UPDATE coding_subagents SET boot=?,state='queued',updated_at=?
                WHERE scope=? AND id=? AND run_id=? AND state NOT IN ('cancelled','timed_out')""",
                (_BOOT, time(), self.parent.scope, row["id"], row["run_id"]))
            if cursor.rowcount != 1:
                raise SubagentControlError("run_conflict", "子代理执行已换轮或结束")
        return {**row, "boot": _BOOT, "state": "queued"}

    def finish(self, row: dict[str, Any], status: str) -> None:
        """
        保存引擎之外的调度终态

        参数:
        - row: 完成或取消的轮次记录, 换轮后不覆盖后继记录
        - status: 调度终态, 取消和超时同时作废未分派的输入
        """
        with self.parent.connect() as db:
            db.execute("""UPDATE coding_subagents SET state=?,updated_at=?
                WHERE scope=? AND id=? AND run_id=?""",
                (status, time(), self.parent.scope, row["id"], row["run_id"]))
            if status in {"cancelled", "timed_out"}:
                db.execute("""UPDATE agent_turn_inputs SET discarded=1 WHERE scope=? AND turn_id=?
                    AND step_key IS NULL AND kind='subagent_steer'""",
                    (self.runs_scope(row["id"]), self.turn_id(row["run_id"])))

    def runs_scope(self, agent_id: str) -> str:
        """生成随父会话一起归档的子工作流作用域"""
        return f"{self.parent.scope}_coding_sub_{agent_id}"

    def message(self, row: dict[str, Any], text: str, *, allow_start: bool = True) -> tuple[dict[str, Any], str, bool]:
        """
        原子接收补充消息, 必要时为已完成子会话预留下一轮

        参数:
        - row: 已完成调用者校验的子会话记录
        - text: 父代理提交的补充指令
        - allow_start: 调用方已验证原工作区时允许创建下一轮, 否则只接受已有活跃轮次

        返回:
        - 最新记录, 消息标识及是否创建了新轮次
        """
        store = self.runs(row["id"])
        inbox = TurnInputStore(store)
        step = current_tool_step()
        message_id = fingerprint([row["id"], step]) if step is not None else uuid4().hex
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM coding_subagents WHERE scope=? AND id=?",
                                 (self.parent.scope, row["id"])).fetchone()
            if current is None:
                raise SubagentControlError("agent_not_found", "子代理已删除")
            row = dict(current)
            if db.execute("SELECT 1 FROM agent_turn_inputs WHERE scope=? AND id=?", (store.scope, message_id)).fetchone():
                return row, message_id, False
            run = db.execute("SELECT status FROM agent_runs WHERE scope=? AND id=?",
                             (store.scope, row["run_id"])).fetchone()
            status = run["status"] if run is not None else row["state"]
            if row["state"] == "queued" and status in {"failed", "interrupted", "running"}:
                status = "queued"
            fresh = status == "completed"
            if fresh:
                if not allow_start:
                    raise SubagentStartRequired()
                row = self._next_run(db, row)
            elif status not in {"running", "queued"} or not self._boot_alive(row["boot"]):
                raise SubagentControlError("resume_required", "请先恢复该子代理的中断执行")
            queued = db.execute("""SELECT COUNT(*) FROM agent_turn_inputs WHERE scope=? AND turn_id=?
                AND step_key IS NULL AND discarded=0""", (store.scope, self.turn_id(row["run_id"]))).fetchone()[0]
            if queued >= 32:
                raise SubagentControlError("input_limit", "当前轮次待处理的补充指令已达上限")
            inbox.insert(db, TurnInput(message_id, "subagent_steer", text, self.turn_id(row["run_id"]), 0))
        return row, message_id, fresh

    def _next_run(self, db: Connection, row: dict[str, Any]) -> dict[str, Any]:
        """预留下一轮并将上一轮收尾时未分派的补充消息一并转入"""
        run_id = uuid4().hex
        db.execute("""UPDATE coding_subagents SET run_id=?,input='',state='queued',boot=?,deadline=NULL,updated_at=?
            WHERE scope=? AND id=?""", (run_id, _BOOT, time(), self.parent.scope, row["id"]))
        db.execute("""UPDATE agent_turn_inputs SET turn_id=? WHERE scope=? AND turn_id=?
            AND step_key IS NULL AND discarded=0 AND kind='subagent_steer'""",
            (self.turn_id(run_id), self.runs_scope(row["id"]), self.turn_id(row["run_id"])))
        return {**row, "run_id": run_id, "input": "", "state": "queued", "boot": _BOOT, "deadline": None}

    def continue_pending(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """为最后一次模型请求冻结后才收到的补充消息预留新轮次"""
        with self.parent.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM coding_subagents a JOIN agent_runs r ON r.id=a.run_id
                WHERE a.scope=? AND a.id=? AND a.run_id=? AND r.status='completed'
                AND EXISTS(SELECT 1 FROM agent_turn_inputs i WHERE i.scope=r.scope AND i.turn_id=?
                AND i.step_key IS NULL AND i.discarded=0 AND i.kind='subagent_steer')""",
                (self.parent.scope, row["id"], row["run_id"], self.turn_id(row["run_id"]))).fetchone():
                return None
            return self._next_run(db, row)
