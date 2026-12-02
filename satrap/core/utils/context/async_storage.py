"""
异步上下文存储

管理消息与运行时状态的 SQLite 持久化, 共用核心层的内存失效逻辑
"""

from __future__ import annotations

import aiosqlite
from typing import List, Dict, Any
from types import TracebackType
import json
import os
import traceback
import time

from satrap.core.utils.vision import content_text_projection
from .utils import (
    _SUMMARY_PROMPT_VERSION,
    _ContextRuntimeState,
    _messages_domain,
    _message_content_json,
    _load_message_content,
    _load_tool_calls,
    _protocol_payload_json,
    _load_optional_protocol_payload,
)
from .base import _ContextCore

from satrap.core.storage.context_catalog import CATALOG_SCHEMA, CATALOG_INDEX, CATALOG_WRITE, catalog_values

from satrap.core.log import logger


_INITIALIZED_DB_SCHEMAS: set[tuple[str, int, int]] = set()


def _db_identity(db_path: str) -> tuple[str, int, int] | None:
    """返回已持久化数据库文件的稳定身份, 内存库与空文件返回 None。"""
    if not db_path or db_path == ":memory:" or db_path.startswith("file:"):
        return None
    try:
        stat_result = os.stat(db_path)
    except OSError:
        return None
    if stat_result.st_size <= 0:
        return None
    return (os.path.normcase(os.path.abspath(db_path)), stat_result.st_dev, stat_result.st_ino)


class _AsyncStorage(_ContextCore):

    async def initialize(self):
        """
        异步初始化数据库表并加载上下文
        需在实例化后手动调用, 或使用 async with 语句
        """
        overridden = (
            type(self)._init_db_table is not _AsyncStorage._init_db_table
            or type(self).load_context is not _AsyncStorage.load_context
        )
        if not self.persistent or overridden:
            await self._init_db_table()
            if self.state_store is not None:
                self.state_store.register_domain(_messages_domain())
            await self.load_context()
            logger.info(f"[异步上下文管理] 初始化完成，对话 ID: {self.conversation_id}")
            return

        needs_summary_invalidation = False
        async with aiosqlite.connect(self.db_path) as conn:
            await self._ensure_db_table_on(conn)
            if self.state_store is not None:
                self.state_store.register_domain(_messages_domain())
            needs_summary_invalidation = await self._load_context_on(conn)
        if needs_summary_invalidation:
            await self._invalidate_summary(persist=True)
        logger.info(f"[异步上下文管理] 初始化完成，对话 ID: {self.conversation_id}")

    async def __aenter__(self):
        """
        支持 async with 语句

        返回:
        - 支持 async with 语句
        """
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ):
        """
        退出时确保数据保存

        参数:
        - exc_type: exc类型
        - exc_val: 异常值
        - exc_tb: 异常回溯
        """
        if not self.keep_in_memory:
            await self.save_context()

    async def _ensure_db_table_on(self, conn: aiosqlite.Connection) -> None:
        """在指定连接上确保数据库表结构存在, 同文件同一进程内已核验过的跳过只读与 DDL。"""
        if not self.persistent:
            return
        db_id = _db_identity(self.db_path)
        if db_id is not None and db_id in _INITIALIZED_DB_SCHEMAS:
            return
        try:
            cursor = await conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index') "
                "AND name IN ('chat_history', 'context_runtime_state', 'context_catalog', 'idx_conv_id', 'idx_context_catalog_session')"
            )
            existing_objects = {row[0] for row in await cursor.fetchall()}
            required_objects = {"chat_history", "context_runtime_state", "context_catalog", "idx_conv_id", "idx_context_catalog_session"}
            if required_objects.issubset(existing_objects):
                ch_cols = {row[1] for row in await (await conn.execute("PRAGMA table_info(chat_history)")).fetchall()}
                rs_cols = {row[1] for row in await (await conn.execute("PRAGMA table_info(context_runtime_state)")).fetchall()}
                required_ch = {"content_json", "tool_call_id", "tool_calls", "reasoning_content", "protocol_payload"}
                if required_ch.issubset(ch_cols) and "api_cached_tokens" in rs_cols:
                    db_id = _db_identity(self.db_path)
                    if db_id is not None:
                        _INITIALIZED_DB_SCHEMAS.add(db_id)
                    return

            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT,
                    content_json TEXT,
                    tool_call_id TEXT,
                    tool_calls TEXT,
                    reasoning_content TEXT,
                    protocol_payload TEXT
                )
            """
            )

            await conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_conv_id ON chat_history (conversation_id)"""
            )

            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS context_runtime_state (
                    conversation_id TEXT PRIMARY KEY,
                    summary TEXT NOT NULL DEFAULT '',
                    covered_turn_count INTEGER NOT NULL DEFAULT 0,
                    summary_model TEXT,
                    summary_prompt_version INTEGER NOT NULL DEFAULT 1,
                    usage_model TEXT,
                    api_input_tokens INTEGER,
                    estimated_input_tokens INTEGER,
                    api_output_tokens INTEGER,
                    api_total_tokens INTEGER,
                    api_cached_tokens INTEGER,
                    updated_at REAL NOT NULL
                )
            """
            )

            try:
                await conn.execute(
                    "ALTER TABLE context_runtime_state ADD COLUMN api_cached_tokens INTEGER"
                )
            except aiosqlite.OperationalError:
                pass

            for col in (
                "content_json",
                "tool_call_id",
                "tool_calls",
                "reasoning_content",
                "protocol_payload",
            ):
                try:
                    await conn.execute(
                        f"ALTER TABLE chat_history ADD COLUMN {col} TEXT"
                    )
                except aiosqlite.OperationalError:
                    pass

            await conn.execute(CATALOG_SCHEMA)
            await conn.execute(CATALOG_INDEX)
            await conn.commit()
            db_id = _db_identity(self.db_path)
            if db_id is not None:
                _INITIALIZED_DB_SCHEMAS.add(db_id)
        except Exception as e:
            logger.error(
                f"[异步上下文管理] 初始化数据库表失败：{e}, ID: {self.conversation_id}\n{traceback.format_exc()}"
            )

    async def _init_db_table(self):
        """初始化数据库表结构"""
        if not self.persistent:
            return
        db_id = _db_identity(self.db_path)
        if db_id is not None and db_id in _INITIALIZED_DB_SCHEMAS:
            return
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                await self._ensure_db_table_on(conn)
        except Exception as e:
            logger.error(
                f"[异步上下文管理] 初始化数据库表失败：{e}, ID: {self.conversation_id}\n{traceback.format_exc()}"
            )

    async def _sync(self):
        """根据 keep_in_memory 策略决定是否立即写入数据库"""
        if not self.keep_in_memory:
            await self.save_context()

    async def _load_context_on(self, conn: aiosqlite.Connection) -> bool:
        """复用已打开的连接加载消息历史与运行时状态, 返回是否需持久化失效摘要。"""
        try:
            cursor = await conn.execute(
                "SELECT role, content, content_json, tool_call_id, tool_calls, reasoning_content, protocol_payload FROM chat_history WHERE conversation_id = ? ORDER BY id ASC",
                (self.conversation_id,),
            )
            rows = list(await cursor.fetchall())

            self._messages: List[Dict[str, Any]] = []
            for row_index, row in enumerate(rows, start=1):
                msg = {"role": row[0], "content": _load_message_content(row[1], row[2])}
                if row[3] is not None:
                    msg["tool_call_id"] = row[3]
                tool_calls = _load_tool_calls(row[4], self.conversation_id, row_index)
                if tool_calls is not None:
                    msg["tool_calls"] = tool_calls
                if row[5] is not None:
                    msg["reasoning_content"] = row[5]
                if row[6] is not None:
                    protocol_payload = _load_optional_protocol_payload(row[6], self.conversation_id, row_index)
                    if protocol_payload is not None:
                        msg["protocol_payload"] = protocol_payload
                self._messages.append(msg)
            self._saved_count = len(rows)
            return await self._load_runtime_state_on(conn, defer_invalidate=True)
        except Exception as e:
            logger.error(
                f"[异步上下文管理] 加载上下文失败：{self.conversation_id}: {e}, ID: {self.conversation_id}\n{traceback.format_exc()}"
            )
            self._messages = []
            self._saved_count = 0
            return False

    async def load_context(self):
        """从数据库加载当前 ID 的上下文信息到内存中"""
        if not self.persistent:
            return
        needs_summary_invalidation = False
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                needs_summary_invalidation = await self._load_context_on(conn)
        except Exception as e:
            logger.error(
                f"[异步上下文管理] 加载上下文失败：{self.conversation_id}: {e}, ID: {self.conversation_id}\n{traceback.format_exc()}"
            )
            self._messages = []
            self._saved_count = 0
            return
        if needs_summary_invalidation:
            await self._invalidate_summary(persist=True)

    async def _load_runtime_state_on(self, conn: aiosqlite.Connection, *, defer_invalidate: bool = False) -> bool:
        """从指定连接加载总结缓存和 usage 校准状态。"""
        cursor = await conn.execute(
            "SELECT summary, covered_turn_count, summary_model, summary_prompt_version, "
            "usage_model, api_input_tokens, estimated_input_tokens, api_output_tokens, api_total_tokens, "
            "api_cached_tokens "
            "FROM context_runtime_state WHERE conversation_id = ?",
            (self.conversation_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            self._runtime_state = _ContextRuntimeState()
            self._runtime_state_dirty = False
            return False
        self._runtime_state = _ContextRuntimeState(
            summary=str(row[0] or ""),
            covered_turn_count=int(row[1] or 0),
            summary_model=str(row[2]) if row[2] else None,
            summary_prompt_version=int(row[3] or _SUMMARY_PROMPT_VERSION),
            usage_model=str(row[4]) if row[4] else None,
            api_input_tokens=int(row[5]) if row[5] is not None else None,
            estimated_input_tokens=int(row[6]) if row[6] is not None else None,
            api_output_tokens=int(row[7]) if row[7] is not None else None,
            api_total_tokens=int(row[8]) if row[8] is not None else None,
            api_cached_tokens=int(row[9]) if row[9] is not None else None,
        )
        self._runtime_state_dirty = False
        conversation_turns = self._conversation_turns(self._messages)
        if (
            self._runtime_state.summary_prompt_version != _SUMMARY_PROMPT_VERSION
            or self._runtime_state.covered_turn_count > len(conversation_turns)
        ):
            if defer_invalidate:
                return True
            await self._invalidate_summary(persist=True)
        return False

    async def _load_runtime_state(self) -> None:
        """加载当前对话的总结缓存和 usage 校准状态"""
        async with aiosqlite.connect(self.db_path) as conn:
            await self._load_runtime_state_on(conn, defer_invalidate=False)

    async def _write_runtime_state(self, conn: aiosqlite.Connection) -> None:
        """
        将运行时状态写入当前异步事务

        参数:
        - conn: aiosqlite 连接
        """
        state = self._runtime_state
        await conn.execute(
            "INSERT INTO context_runtime_state "
            "(conversation_id, summary, covered_turn_count, summary_model, summary_prompt_version, "
            "usage_model, api_input_tokens, estimated_input_tokens, api_output_tokens, api_total_tokens, "
            "api_cached_tokens, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(conversation_id) DO UPDATE SET "
            "summary = excluded.summary, covered_turn_count = excluded.covered_turn_count, "
            "summary_model = excluded.summary_model, summary_prompt_version = excluded.summary_prompt_version, "
            "usage_model = excluded.usage_model, api_input_tokens = excluded.api_input_tokens, "
            "estimated_input_tokens = excluded.estimated_input_tokens, api_output_tokens = excluded.api_output_tokens, "
            "api_total_tokens = excluded.api_total_tokens, api_cached_tokens = excluded.api_cached_tokens, "
            "updated_at = excluded.updated_at",
            (
                self.conversation_id,
                state.summary,
                state.covered_turn_count,
                state.summary_model,
                state.summary_prompt_version,
                state.usage_model,
                state.api_input_tokens,
                state.estimated_input_tokens,
                state.api_output_tokens,
                state.api_total_tokens,
                state.api_cached_tokens,
                time.time(),
            ),
        )

    async def _save_runtime_state(self) -> None:
        """持久化当前对话的总结缓存和 usage 校准状态"""
        if not self.persistent:
            self._runtime_state_dirty = False
            return
        async with aiosqlite.connect(self.db_path, isolation_level=None) as conn:
            await self._write_runtime_state(conn)
            # 单条 UPSERT 在 SQLite 线程内直接提交, 避免检查点同步写入等候事件循环提交
        self._runtime_state_dirty = False

    async def _invalidate_summary(self, persist: bool = False) -> None:
        """
        清除因历史编辑而失效的总结缓存

        参数:
        - persist: 是否立即保存到数据库, 默认 False 仅重置内存状态
        """
        self._reset_summary_state()
        if persist:
            await self._save_runtime_state()

    async def save_context(self, *, raise_on_error: bool = False):
        """
        保存当前上下文到数据库

        参数:
        - raise_on_error: 保存失败时是否向外抛出异常, 默认 False 保留旧接口的日志处理

        增量策略: 纯追加时只 INSERT 尾部新消息 (O(1));
        编辑/外部修改 (标记 dirty) 或状态未知时全量重写
        """
        if not self.persistent:
            self._saved_count = len(self._messages)
            self._runtime_state_dirty = False
            return
        prev_saved = self._saved_count  # 失败时恢复水位, 保证重试幂等
        try:
            async with aiosqlite.connect(self.db_path) as conn:
                if self._saved_count < 0 or self._saved_count > len(self._messages):
                    await conn.execute(
                        "DELETE FROM chat_history WHERE conversation_id = ?",
                        (self.conversation_id,),
                    )
                    # 全量重写: 消息列表被编辑过, 行 id 将重新分配
                    self._saved_count = 0

                new_messages = self._messages[self._saved_count :]
                if new_messages:
                    data_to_insert = [
                        (
                            self.conversation_id,
                            msg["role"],
                            content_text_projection(msg.get("content")),
                            _message_content_json(msg.get("content")),
                            msg.get("tool_call_id"),
                            (
                                json.dumps(msg["tool_calls"], ensure_ascii=False)
                                if msg.get("tool_calls")
                                else None
                            ),
                            msg.get("reasoning_content"),
                            _protocol_payload_json(msg.get("protocol_payload")),
                        )
                        for msg in new_messages
                    ]
                    await conn.executemany(
                        "INSERT INTO chat_history (conversation_id, role, content, content_json, tool_call_id, tool_calls, reasoning_content, protocol_payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        data_to_insert,
                    )
                await conn.execute(CATALOG_WRITE, catalog_values(self, appended=bool(new_messages) and prev_saved >= 0, modified=prev_saved < 0))
                if self._runtime_state_dirty:
                    await self._write_runtime_state(conn)
                await conn.commit()
                # 提交成功后才推进已保存水位
                self._saved_count = len(self._messages)
                self._runtime_state_dirty = False

        except Exception as e:
            logger.error(
                f"[异步上下文管理] 保存上下文失败：{self.conversation_id}: {e}, ID: {self.conversation_id}\n{traceback.format_exc()}"
            )
            self._saved_count = prev_saved  # 恢复水位, 下次保存重试 (全量重写路径幂等)
            if raise_on_error:
                raise
