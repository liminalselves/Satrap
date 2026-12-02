"""可恢复主轮次的补充输入与后台结果队列"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import sqlite3
from time import time
from typing import TYPE_CHECKING, Callable, Iterator, Literal, cast

from satrap.core.plugin_interop.environment import current_worktree_id

if TYPE_CHECKING:
    from .store import RunStore


BACKGROUND_RESULT_PREFIX = "[后台任务结果 · 仅供参考]\n"
BACKGROUND_TURN_PROMPT = BACKGROUND_RESULT_PREFIX + "处理本轮收到的后台任务结果。"

_Kind = Literal["user_steer", "subagent_steer", "subagent_result", "shell_result"]

INBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_turn_inputs (
    scope TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
    turn_id INTEGER, variant_index INTEGER, run_id TEXT, step_key TEXT,
    discarded INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    PRIMARY KEY(scope, id)
);
CREATE INDEX IF NOT EXISTS agent_turn_inputs_turn ON agent_turn_inputs(scope, turn_id, variant_index, created_at);
CREATE INDEX IF NOT EXISTS agent_turn_inputs_step ON agent_turn_inputs(scope, run_id, step_key);
"""


@dataclass(frozen=True)
class TurnInput:
    """持久化用户补充消息或后台工具结果"""

    id: str
    """同一会话内用于重试和通知去重的标识"""
    kind: _Kind
    """来源类型, 影响模型可见文本和用户授权证据"""
    text: str
    """已校验的用户消息或有界任务结果"""
    turn_id: int | None = None
    """展示轮次标识, 后台结果消费前无固定目标"""
    variant_index: int | None = None
    """目标或实际消费的回复版本"""
    step_key: str | None = None
    """已记录该输入的模型步骤键"""
    discarded: bool = False
    """停止轮次后作废的未执行输入"""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> TurnInput:
        """
        从当前作用域的输入记录恢复数据

        参数:
        - row: 已查询的输入记录
        """
        return cls(row["id"], row["kind"], row["text"], row["turn_id"], row["variant_index"], row["step_key"], bool(row["discarded"]))

    def model_message(self) -> dict[str, str]:
        """按模型消息格式渲染, 后台结果使用可审计的固定前缀"""
        text = self.text
        if self.kind == "subagent_steer":
            text = "[父代理补充指令]\n" + text
        elif self.kind != "user_steer":
            text = BACKGROUND_RESULT_PREFIX + text
        return {"role": "user", "content": text}

    def public(self) -> dict[str, object]:
        """输出用于实时事件和历史回读的输入状态"""
        return {
            "input_id": self.id, "kind": self.kind, "text": self.text,
            "turn_id": self.turn_id, "variant_index": self.variant_index,
            "status": "discarded" if self.discarded else "applied" if self.step_key is not None else "queued",
        }


class TurnInputStore:
    """读写执行数据库中单一会话的补充输入"""

    def __init__(self, store: RunStore) -> None:
        """
        绑定工作流的执行存储

        参数:
        - store: 已限定数据库及作用域的运行记录
        """
        self.store = store

    def get(self, input_id: str) -> TurnInput | None:
        """
        读取会话内某条受理记录

        参数:
        - input_id: 客户端补充消息或后台完成通知的标识
        """
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM agent_turn_inputs WHERE scope=? AND id=?", (self.store.scope, input_id)).fetchone()
        return TurnInput.from_row(row) if row is not None else None

    def enqueue(self, item: TurnInput) -> bool:
        """
        原子接收输入, 同一标识首次写入后保持原记录

        参数:
        - item: 会话内经过校验的补充输入
        """
        with self.store.connect() as db:
            return self.insert(db, item)

    def insert(self, db: sqlite3.Connection, item: TurnInput) -> bool:
        """
        在已有事务中受理输入, 供后台作业与终态共同提交

        参数:
        - db: 调用方持有的会话数据库事务
        - item: 经过宿主校验并带稳定 ID 的输入
        """
        cursor = db.execute("""
                INSERT INTO agent_turn_inputs(scope, id, kind, text, turn_id, variant_index, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(scope, id) DO NOTHING
        """, (self.store.scope, item.id, item.kind, item.text, item.turn_id, item.variant_index, time()))
        return cursor.rowcount == 1

    def pending(self, turn_id: int, variant_index: int) -> list[TurnInput]:
        """
        取得本版本输入和会话级后台结果, 顺序与受理一致

        参数:
        - turn_id: 当前展示轮次标识
        - variant_index: 当前回复版本
        """
        with self.store.connect() as db:
            rows = db.execute("""
                SELECT * FROM agent_turn_inputs WHERE scope=? AND discarded=0 AND step_key IS NULL
                AND (CASE WHEN turn_id IS NOT NULL THEN (turn_id=? AND variant_index=?)
                          WHEN json_valid(text) THEN json_extract(text, '$.worktree_id') IS ?
                          ELSE ? IS NULL END) ORDER BY created_at, rowid
            """, (self.store.scope, turn_id, variant_index, current_worktree_id(), current_worktree_id())).fetchall()
        return [TurnInput.from_row(row) for row in rows]

    def has_background(self) -> bool:
        """检查会话是否还有可投递的后台结果"""
        with self.store.connect() as db:
            return db.execute("""
                SELECT 1 FROM agent_turn_inputs WHERE scope=? AND turn_id IS NULL AND discarded=0 AND step_key IS NULL LIMIT 1
            """, (self.store.scope,)).fetchone() is not None

    def next_background(self) -> TurnInput | None:
        """取得最早尚未应用的后台输入, 供宿主绑定正确的工作树后唤醒"""
        with self.store.connect() as db:
            row = db.execute("""
                SELECT * FROM agent_turn_inputs WHERE scope=? AND turn_id IS NULL AND discarded=0 AND step_key IS NULL
                ORDER BY created_at, rowid LIMIT 1
            """, (self.store.scope,)).fetchone()
        return TurnInput.from_row(row) if row is not None else None

    def discard_background(self, input_id: str) -> None:
        """作废工作树已不可访问的待投递 input_id, 后台作业仍可单独查询"""
        with self.store.connect() as db:
            db.execute("""
                UPDATE agent_turn_inputs SET discarded=1 WHERE scope=? AND id=? AND turn_id IS NULL AND step_key IS NULL
            """, (self.store.scope, input_id))

    def saved_step(self, run_id: str, step_key: str) -> list[TurnInput]:
        """
        读取恢复时必须重放的输入快照

        参数:
        - run_id: 恢复的任务标识
        - step_key: 恢复的模型步骤键
        """
        with self.store.connect() as db:
            rows = db.execute("""
                SELECT * FROM agent_turn_inputs WHERE scope=? AND run_id=? AND step_key=? ORDER BY created_at, rowid
            """, (self.store.scope, run_id, step_key)).fetchall()
        return [TurnInput.from_row(row) for row in rows]

    def discard_pending(self, turn_id: int, variant_index: int) -> list[TurnInput]:
        """
        结束不可继续的轮次时标记未消费的用户补充输入

        参数:
        - turn_id: 结束的展示轮次标识
        - variant_index: 结束的回复版本
        """
        with self.store.connect() as db:
            rows = db.execute("""
                UPDATE agent_turn_inputs SET discarded=1 WHERE scope=? AND turn_id=? AND variant_index=?
                AND discarded=0 AND step_key IS NULL RETURNING *
            """, (self.store.scope, turn_id, variant_index)).fetchall()
        return [TurnInput.from_row(row) for row in rows]

    def history(self, turn_ids: list[int]) -> list[TurnInput]:
        """
        查找历史窗口内关联的输入, 供重连恢复界面

        参数:
        - turn_ids: 当前历史分页中的展示轮次标识
        """
        with self.store.connect() as db:
            rows = db.execute("""
                SELECT * FROM agent_turn_inputs WHERE scope=? AND turn_id IN (SELECT value FROM json_each(?))
                ORDER BY created_at, rowid
            """, (self.store.scope, json.dumps(turn_ids))).fetchall()
        return [TurnInput.from_row(row) for row in rows]

    def copy_background_for_retry(self, turn_id: int, source_variant: int, target_variant: int) -> None:
        """
        为自动轮次的新回复版本重放原来消费的后台输入

        参数:
        - turn_id: 正在重新生成的展示轮次
        - source_variant: 消费了原任务结果的回复版本
        - target_variant: 重试时分配的新回复版本
        """
        with self.store.connect() as db:
            db.execute("""
                INSERT INTO agent_turn_inputs(scope, id, kind, text, turn_id, variant_index, created_at)
                SELECT scope, id || ':retry:' || ?, kind, text, turn_id, ?, created_at
                FROM agent_turn_inputs WHERE scope=? AND turn_id=? AND variant_index=?
                AND kind IN ('subagent_result', 'shell_result') AND step_key IS NOT NULL
                ON CONFLICT(scope, id) DO NOTHING
            """, (target_variant, target_variant, self.store.scope, turn_id, source_variant))

    def copy_display_history(self, source: TurnInputStore, copies: dict[tuple[int, int], int]) -> None:
        """
        将分支复制的选中回复版本输入保留为历史, 不继承原任务执行权

        参数:
        - source: 源会话的轮次输入队列
        - copies: 源轮次和版本到分支新轮次的映射
        """
        mapped = []
        for item in source.history(list(dict.fromkeys(turn_id for turn_id, _ in copies))):
            if item.turn_id is not None and item.variant_index is not None:
                target = copies.get((item.turn_id, item.variant_index))
                if target is not None:
                    mapped.append((self.store.scope, item.id, item.kind, item.text, target,
                                   item.step_key, int(item.discarded or item.step_key is None), time()))
        if mapped:
            with self.store.connect() as db:
                db.executemany("""
                    INSERT INTO agent_turn_inputs(scope,id,kind,text,turn_id,variant_index,step_key,discarded,created_at)
                    VALUES (?,?,?,?,?,0,?,?,?)
                """, mapped)


@dataclass
class TurnInputLease:
    """宿主为一个明确的可恢复主轮次开放的输入通道"""

    scope: str
    """工作流上下文作用域, 子工作流不会消费主轮次输入"""
    turn_id: int
    """宿主负责校验的展示轮次标识"""
    variant_index: int
    """宿主负责校验的回复版本"""
    notify: Callable[[TurnInput], None]
    """模型步骤保存成功后通知宿主的回调"""
    accepting: bool = True
    """是否允许用户继续向这一版本追加输入"""

    def seal(self) -> None:
        """关闭本轮用户输入, 避免结束后误收迟到投递"""
        self.accepting = False


_CURRENT_LEASE: ContextVar[TurnInputLease | None] = ContextVar("turn_input_lease", default=None)


@dataclass
class _ResultCollection:
    """单个工具步骤内可撤销的结果收集范围"""

    results: list[str]
    """已由这个工具步骤返回、稍后将和执行结果一起提交的通知标识"""
    active: bool = True
    """步骤退出后, 复制出去的上下文也不能继续修改该收集结果"""


_COLLECTED_RESULTS: ContextVar[_ResultCollection | None] = ContextVar("collected_background_results", default=None)


@contextmanager
def capture_job_result_collection(results: list[str]) -> Iterator[None]:
    """
    为单次工具执行记录它明确取走的后台结果

    参数:
    - results: 工具步骤将随返回值原子提交的通知标识
    """
    collection = _ResultCollection(results)
    token = _COLLECTED_RESULTS.set(collection)
    try:
        yield
    finally:
        collection.active = False
        _COLLECTED_RESULTS.reset(token)


def collect_background_result(input_id: str) -> None:
    """
    在活动工具步骤中标记结果已由显式等待返回

    参数:
    - input_id: 应随工具结果提交去重的宿主通知标识
    """
    collection = _COLLECTED_RESULTS.get()
    if collection is not None and collection.active:
        collection.results.append(input_id)


@contextmanager
def bind_turn_inputs(lease: TurnInputLease | None) -> Iterator[None]:
    """
    为本轮异步执行绑定宿主输入通道

    参数:
    - lease: 当前主轮次输入通道, None 表示普通轮次
    """
    token = _CURRENT_LEASE.set(lease)
    try:
        yield
    finally:
        if lease is not None:
            lease.seal()
        _CURRENT_LEASE.reset(token)


def lease_for_run(scope: str, origin: object) -> TurnInputLease | None:
    """
    校验运行记录与宿主通道绑定到相同轮次

    参数:
    - scope: 当前工作流作用域
    - origin: 执行记录保存的宿主轮次来源
    """
    lease = _CURRENT_LEASE.get()
    if lease is None or lease.scope != scope or not isinstance(origin, dict):
        return None
    keys = cast(dict[str, object], origin)
    if keys.get("turn_id") == lease.turn_id and keys.get("variant_index") == lease.variant_index:
        return lease
    return None
