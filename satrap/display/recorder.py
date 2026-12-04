"""
展示层旁路记录: 独立 db 存储用户侧对话显示数据 (供前端聊天页消费)

定位: 面向前端的展示数据层, 与 satrap 后端核心 (core 会话/工作流, edictum 简易会话)
解耦 -- 本体只负责把对话显示数据落库, 经 api 层暴露给前端

设计动机:
- ContextManager 的 chat_history 是"模型视角"上下文: 不存 thinking (写入前清除),
且总结压缩会删除原始轮次 -- 不适合作为前端聊天显示的数据源
- DisplayRecorder 在 SimpleSession 外部旁路: 复用 content_callback / thinking_callback
  与 ToolsManager 的 tool_call_start/tool_call_end 可选钩子, 把每轮对话的
  用户输入 / thinking / 最终输出 / 工具调用状态 写入独立 db, 完全不改动会话内部

数据粒度 (对话级 + 工具明细):
- display_turns: 一轮一条 (user_input / thinking / answer), start_turn 即插入
  (answer 先空, end_turn 回填), 使工具调用可实时关联 turn_id
- display_tool_calls: 一轮内每次工具调用一条, success 三态
  (NULL=进行中 / 1=完成 / 0=失败), 执行前插入 (进行中), 执行后按 call_id 更新
- display_turn_variants: Retry 产生的持久化回复版本, 保存展示内容和本轮模型上下文增量
-- 长 shell 命令执行中前端可实时显示"进行中", 避免用户以为卡死

线程安全: 回调可能经 to_thread 在工作线程执行 (异步会话), 写入用独立连接 + 锁保护
"""
from __future__ import annotations

import threading
from pathlib import Path
import sqlite3
from typing import Any, cast
import copy
import json
import time
import uuid

from satrap.core.utils.paths import get_db_path

from satrap.core.log import logger

_ARG_VALUE_LIMIT = 20
# 工具参数单值截断长度 (只记录模型填入参数的前 N 字符)


def _truncate_arguments(arguments: Any, limit: int = _ARG_VALUE_LIMIT) -> str:
    """
    把工具参数序列化为 JSON, 每个值截断到前 limit 字符 (只记录模型填入参数, 不记录结果)

    参数:
    - arguments: 调用参数
    - limit: 数量上限

    返回:
    - str: 把工具参数序列化为 JSON, 每个值截断到前 limit 字符 (只记录模型填入参数, 不记录结果)
    """
    if not isinstance(arguments, dict):
        return "{}"
    truncated: dict[str, str] = {}
    for k, v in cast(dict[Any, Any], arguments).items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
        s = str(s)
        truncated[str(k)] = s[:limit] + "…" if len(s) > limit else s
    try:
        return json.dumps(truncated, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    """
    表是否存在 (项目功能: 表可能尚未创建, 如只登记过项目的库)

    参数:
    - conn: 数据库连接
    - name: 名称

    返回:
    - bool: 表是否存在 (项目功能: 表可能尚未创建, 如只登记过项目的库)
    """
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _ensure_project_schema_locked(conn: sqlite3.Connection) -> None:
    """
    确保 projects 表存在

    参数:
    - conn: 数据库连接
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS projects (
            project_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            root_path TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )


def _ensure_column_locked(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    declaration: str,
) -> None:
    """
    确保表中存在指定列

    参数:
    - conn: 数据库连接
    - table: 表名
    - column: 列名
    - declaration: SQLite 列声明
    """
    columns = {
        str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


class DisplayRecorder:
    """
    展示层旁路记录器: 把一轮对话的输入/思考/输出/工具调用写入独立 db

    用法 (外层组合, 零侵入会话):
    ```python
    recorder = DisplayRecorder(conversation_id=session_id)  # db 默认 local 平台的 platform.db
    session = SimpleSession(
        session_id, llm,
        content_callback=recorder.on_content,
        thinking_callback=recorder.on_thinking,
        return_thinking=True, stream=True,
    )
    session.tools_manager.tool_call_start = recorder.on_tool_start
    session.tools_manager.tool_call_end = recorder.on_tool_end

    recorder.start_turn(user_input)
    answer = session.run(user_input, thinking="medium")
    recorder.end_turn(answer)
    ```
    """

    def __init__(self, db_path: str | None = None, conversation_id: str = "") -> None:
        """
        初始化记录器

        参数:
        - db_path: 展示层 db 路径, 默认 local 平台的 platform.db
          (与 CM 的 chat_history.db 分离)
        - conversation_id: 会话 ID (与 CM conversation_id 对齐, 便于关联)
        """
        self.db_path = db_path or get_db_path()
        self.conversation_id = conversation_id
        self._lock = threading.RLock()
        """可重入锁: 允许持锁方法内调 _get_conn (其内部也拿锁), 避免死锁"""
        self._conn: sqlite3.Connection | None = None
        self._init_db()
        # turn_index 起始: 查库取 max+1, 之后内存自增 (跨重启连续, 单会话内无需每次查库)
        self._next_turn_index = self._load_max_turn_index() + 1
        # 本轮暂存: start_turn 时初始化, end_turn 时消费
        self._turn_id: int | None = None
        self._thinking_parts: list[str] = []
        self._answer_parts: list[str] = []
        self._tool_seq = 0
        self._variant_index = 0
        # segments: 按时间顺序记录段 (thinking/tool/content)
        self._segments: list[dict[str, Any]] = []

    # ---------- db 基础 ----------

    def _get_conn(self) -> sqlite3.Connection:
        """
        获取复用连接 (check_same_thread=False, 由 _lock 保证串行)

        返回:
        - sqlite3.Connection: 复用连接 (check_same_thread=False, 由 _lock 保证串行)
        """
        with self._lock:
            if self._conn is None:
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
                self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            return self._conn

    def close(self) -> None:
        """关闭连接 (进程退出或不再使用时调用)"""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _init_db(self) -> None:
        """初始化表结构"""
        conn = self._get_conn()
        with self._lock:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS display_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    turn_index INTEGER NOT NULL,
                    user_input TEXT NOT NULL,
                    thinking TEXT,
                    answer TEXT NOT NULL DEFAULT '',
                    attachments TEXT,
                    segments TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conv_turn ON display_turns (conversation_id, turn_index)"
            )
            _ensure_column_locked(
                conn,
                "display_turns",
                "active_variant",
                "INTEGER NOT NULL DEFAULT 0",
            )
            _ensure_column_locked(conn, "display_turns", "context_stats", "TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS display_tool_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_id INTEGER NOT NULL,
                    seq INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    arguments TEXT,
                    success INTEGER,
                    call_id TEXT,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (turn_id) REFERENCES display_turns(id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_turn ON display_tool_calls (turn_id)"
            )
            _ensure_column_locked(
                conn,
                "display_tool_calls",
                "variant_index",
                "INTEGER NOT NULL DEFAULT 0",
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS display_turn_variants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_id INTEGER NOT NULL,
                    variant_index INTEGER NOT NULL,
                    thinking TEXT,
                    answer TEXT NOT NULL DEFAULT '',
                    segments TEXT,
                    context_messages TEXT,
                    created_at REAL NOT NULL,
                    UNIQUE(turn_id, variant_index),
                    FOREIGN KEY (turn_id) REFERENCES display_turns(id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_turn_variant"
                " ON display_turn_variants (turn_id, variant_index)"
            )
            _ensure_column_locked(conn, "display_turn_variants", "context_stats", "TEXT")
            _ensure_column_locked(conn, "display_turn_variants", "output_files", "TEXT NOT NULL DEFAULT '[]'")
            _ensure_column_locked(conn, "display_turn_variants", "response_metadata", "TEXT")
            # 既有展示轮次按第 0 个回复版本登记
            conn.execute(
                """
                INSERT OR IGNORE INTO display_turn_variants
                    (turn_id, variant_index, thinking, answer, segments, context_messages, context_stats, created_at)
                SELECT id, 0, thinking, answer, segments, NULL, context_stats, created_at FROM display_turns
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_meta (
                    conversation_id TEXT PRIMARY KEY,
                    model TEXT NOT NULL DEFAULT 'default',
                    think TEXT NOT NULL DEFAULT 'off',
                    project_id TEXT,
                    created_at REAL NOT NULL,
                    temperature REAL
                )
                """
            )
            _ensure_project_schema_locked(conn)
            _ensure_column_locked(conn, "conversation_meta", "temperature", "REAL")
            conn.commit()

    def _load_max_turn_index(self) -> int:
        """
        查当前会话最大 turn_index (无记录返回 -1, 使起始为 0)

        返回:
        - int:  -1, 使起始为 0)
        """
        conn = self._get_conn()
        with self._lock:
            row = conn.execute(
                "SELECT MAX(turn_index) FROM display_turns WHERE conversation_id = ?",
                (self.conversation_id,),
            ).fetchone()
        return int(row[0]) if row and row[0] is not None else -1

    # ---------- 会话元数据 ----------

    def save_meta(self, model: str, think: str = "default", project_id: str | None = None, *, temperature: float | None = None) -> None:
        """
        保存会话元数据及新会话的初始温度覆盖

        参数:
        - model: 模型名称
        - think: 思考模式
        - project_id: 项目 ID
        - temperature: 新会话的温度覆盖, None 表示跟随模型; 已有记录由独立设置入口更新

        重复保存时只更新 model/think, 项目和温度覆盖保留既有值, 分别通过专用入口修改
        """
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT INTO conversation_meta (conversation_id, model, think, project_id, created_at, temperature) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(conversation_id) DO UPDATE SET model=excluded.model, think=excluded.think",
                (self.conversation_id, model, think, project_id, time.time(), temperature),
            )
            conn.commit()

    def save_temperature(self, temperature: float | None) -> None:
        """
        单独保存温度覆盖, 不覆盖会话模型及项目绑定

        参数:
        - temperature: 覆盖值, None 表示恢复跟随模型
        """
        with self._lock:
            conn = self._get_conn()
            changed = conn.execute("UPDATE conversation_meta SET temperature=? WHERE conversation_id=?", (temperature, self.conversation_id))
            if changed.rowcount != 1:
                raise ValueError("会话元数据不存在")
            conn.commit()

    # ---------- 生命周期 ----------

    def start_turn(
        self,
        user_input: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        """
        run 前调用: 插入 turn 行 (answer 先空), 使工具调用可实时关联 turn_id

        参数:
        - user_input: 用户输入
        - attachments: 附件列表

        返回:
        - dict[str, int]: 新轮次的数据库 ID, turn_index 和 variant_index
        """
        with self._lock:
            turn_index = self._next_turn_index
            self._next_turn_index += 1
            conn = self._get_conn()
            att_json = json.dumps(attachments, ensure_ascii=False) if attachments else None
            cur = conn.execute(
                "INSERT INTO display_turns (conversation_id, turn_index, user_input, thinking, answer, attachments, segments, created_at)"
                " VALUES (?, ?, ?, NULL, '', ?, NULL, ?)",
                (self.conversation_id, turn_index, user_input, att_json, time.time()),
            )
            conn.commit()
            self._turn_id = int(cur.lastrowid or 0)
            self._thinking_parts = []
            self._answer_parts = []
            self._tool_seq = 0
            self._variant_index = 0
            self._segments = []
            return {
                "turn_id": self._turn_id,
                "turn_index": turn_index,
                "variant_index": self._variant_index,
            }

    def recovery_origin(self) -> dict[str, int]:
        """返回当前轮次身份, 供执行记录在进程重启后重新关联"""
        with self._lock:
            return {"turn_id": self._turn_id, "variant_index": self._variant_index} if self._turn_id is not None else {}

    def add_output_file(self, metadata: dict[str, object], expected: dict[str, int]) -> None:
        """
        立即持久化本轮文件, 不绑定后来的重试版本

        参数:
        - metadata: 不包含服务器路径的受控文件资料
        - expected: 宿主冻结的轮次与回复版本
        """
        with self._lock:
            if not expected or expected != self.recovery_origin():
                raise ValueError("文件所属回复已经结束或切换")
            conn = self._get_conn()
            row = conn.execute("SELECT output_files FROM display_turn_variants WHERE turn_id=? AND variant_index=?",
                               (self._turn_id, self._variant_index)).fetchone()
            files = json.loads(row[0]) if row else []
            if len(files) >= 16:
                raise ValueError("单次回复最多交付 16 个文件")
            files.append(metadata)
            conn.execute("INSERT INTO display_turn_variants(turn_id, variant_index, created_at, output_files) VALUES(?, ?, ?, ?) "
                         "ON CONFLICT(turn_id, variant_index) DO UPDATE SET output_files=excluded.output_files",
                         (self._turn_id, self._variant_index, time.time(), json.dumps(files, ensure_ascii=False)))
            conn.commit()

    def find_output_file(self, file_id: str) -> dict[str, object] | None:
        """
        仅从当前会话的真实回复版本解析可下载附件

        参数:
        - file_id: 不透明文件 ID, 不接受路径

        返回:
        - 已登记文件资料或 None, 不跨会话查找
        """
        with self._lock:
            row = self._get_conn().execute("SELECT item.value FROM display_turn_variants v JOIN display_turns t ON t.id=v.turn_id "
                                          "JOIN json_each(v.output_files) item WHERE t.conversation_id=? AND json_extract(item.value, '$.file_id')=? LIMIT 1",
                                          (self.conversation_id, file_id)).fetchone()
            if row is not None:
                item: object = json.loads(row[0])
                if isinstance(item, dict):
                    return cast(dict[str, object], item)
        return None

    def resume_turn(self, turn_id: int, variant_index: int) -> dict[str, Any]:
        """恢复原轮次的记录通道, 不创建新回复版本"""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT turn_index,user_input,active_variant FROM display_turns WHERE id=? AND conversation_id=?",
                (turn_id, self.conversation_id),
            ).fetchone()
            if row is None or int(row[2]) != variant_index:
                raise ValueError("原轮次不存在或已选择其他回复版本")
            self._turn_id = turn_id
            self._variant_index = variant_index
            self._thinking_parts = []
            self._answer_parts = []
            self._segments = []
            count = conn.execute("SELECT COUNT(*) FROM display_tool_calls WHERE turn_id=?", (turn_id,)).fetchone()
            self._tool_seq = int(count[0])
            metadata = conn.execute("SELECT response_metadata FROM display_turn_variants WHERE turn_id=? AND variant_index=?",
                                    (turn_id, variant_index)).fetchone()
            return {"turn_id": turn_id, "turn_index": int(row[0]), "variant_index": variant_index,
                    "user_input": str(row[1]), "response_metadata": json.loads(metadata[0]) if metadata and metadata[0] else None}

    def end_turn(
        self,
        fallback_answer: str = "",
        *,
        context_messages: list[dict[str, Any]] | None = None,
        context_stats: dict[str, Any] | None = None,
        response_metadata: dict[str, object] | None = None,
    ) -> dict[str, int] | None:
        """
        run 后调用: 回填 thinking / answer / segments (answer 优先回调流拼接, 空则用 run 返回值兜底)

        参数:
        - fallback_answer: 回退回答
        - context_messages: 本回复对应的模型上下文增量
        - context_stats: 本回复对应的上下文与 token 统计
        - response_metadata: 本次使用模型或脱敏失败资料, 不进入模型上下文

        返回:
        - dict[str, int] | None: 已完成轮次和回复版本标识
        """
        if self._turn_id is None:
            return None
        thinking = "".join(self._thinking_parts) or None
        answer = "".join(self._answer_parts) or fallback_answer
        segments_json = json.dumps(self._segments, ensure_ascii=False) if self._segments else None
        context_json = (
            json.dumps(context_messages, ensure_ascii=False) if context_messages is not None else None
        )
        stats_json = json.dumps(context_stats, ensure_ascii=False) if context_stats else None
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "UPDATE display_turns SET thinking = ?, answer = ?, segments = ?, context_stats = ?, active_variant = ?"
                " WHERE id = ?",
                (thinking, answer, segments_json, stats_json, self._variant_index, self._turn_id),
            )
            conn.execute(
                """
                INSERT INTO display_turn_variants
                    (turn_id, variant_index, thinking, answer, segments, context_messages, context_stats, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(turn_id, variant_index) DO UPDATE SET
                    thinking=excluded.thinking,
                    answer=excluded.answer,
                    segments=excluded.segments,
                    context_messages=excluded.context_messages,
                    context_stats=excluded.context_stats,
                    created_at=excluded.created_at
                """,
                (
                    self._turn_id,
                    self._variant_index,
                    thinking,
                    answer,
                    segments_json,
                    context_json,
                    stats_json,
                    time.time(),
                ),
            )
            conn.execute("UPDATE display_turn_variants SET response_metadata=? WHERE turn_id=? AND variant_index=?",
                         (json.dumps(response_metadata, ensure_ascii=False) if response_metadata else None, self._turn_id, self._variant_index))
            conn.commit()
            turn_id = self._turn_id
            turn_row = conn.execute(
                "SELECT turn_index FROM display_turns WHERE id = ?",
                (turn_id,),
            ).fetchone()
            count_row = conn.execute(
                "SELECT COUNT(*) FROM display_turn_variants WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            result = {
                "response_metadata": response_metadata,
                "turn_id": turn_id,
                "turn_index": int(turn_row[0]) if turn_row else -1,
                "variant_index": self._variant_index,
                "variant_count": int(count_row[0]) if count_row else 0,
                "output_files": json.loads(conn.execute("SELECT output_files FROM display_turn_variants WHERE turn_id=? AND variant_index=?",
                                                         (turn_id, self._variant_index)).fetchone()[0]),
            }
            self._turn_id = None
            self._segments = []
            return result

    def start_retry_variant(self) -> dict[str, Any] | None:
        """
        为最后一轮开始新的回复版本, 保留现有回复

        返回:
        - dict[str, Any] | None: 待重试轮次信息, 无轮次时返回 None
        """
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT id, turn_index, user_input, attachments, active_variant FROM display_turns"
                " WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1",
                (self.conversation_id,),
            ).fetchone()
            if row is None:
                return None
            turn_id = int(row[0])
            current_variant = int(row[4] or 0)
            context_row = conn.execute(
                "SELECT context_messages FROM display_turn_variants"
                " WHERE turn_id = ? AND variant_index = ?",
                (turn_id, current_variant),
            ).fetchone()
            max_row = conn.execute(
                "SELECT MAX(variant_index) FROM display_turn_variants WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            next_variant = int(max_row[0]) + 1 if max_row and max_row[0] is not None else 1
            self._turn_id = turn_id
            self._variant_index = next_variant
            self._thinking_parts = []
            self._answer_parts = []
            self._tool_seq = 0
            self._segments = []
            return {
                "turn_id": turn_id,
                "turn_index": int(row[1]),
                "user_input": str(row[2]),
                "attachments": json.loads(row[3]) if row[3] else None,
                "variant_index": next_variant,
                "previous_variant": current_variant,
                "previous_context_messages": (
                    json.loads(context_row[0]) if context_row and context_row[0] else None
                ),
            }

    def abort_active_variant(self) -> None:
        """取消尚未完成的回复版本并清理其工具调用"""
        with self._lock:
            if self._turn_id is not None:
                conn = self._get_conn()
                conn.execute(
                    "DELETE FROM display_tool_calls WHERE turn_id = ? AND variant_index = ?",
                    (self._turn_id, self._variant_index),
                )
                conn.commit()
            self._turn_id = None
            self._thinking_parts = []
            self._answer_parts = []
            self._tool_seq = 0
            self._segments = []

    # ---------- 注入 SimpleSession 的回调 ----------

    def on_thinking(self, delta: str) -> None:
        """
        thinking_callback: 追加思考增量到缓冲, 并记录 segments 时间顺序

        参数:
        - delta: 增量内容
        """
        if delta:
            self._thinking_parts.append(delta)
            # 追加到当前 thinking 段或新建段
            if self._segments and self._segments[-1].get("type") == "thinking":
                self._segments[-1]["content"] += delta
            else:
                self._segments.append({"type": "thinking", "content": delta})

    def on_content(self, delta: str) -> None:
        """
        content_callback: 追加正文增量到缓冲, 并记录 segments 时间顺序

        参数:
        - delta: 增量内容
        """
        if delta:
            self._answer_parts.append(delta)
            # 追加到当前 content 段或新建段
            if self._segments and self._segments[-1].get("type") == "content":
                self._segments[-1]["content"] += delta
            else:
                self._segments.append({"type": "content", "content": delta})

    # ---------- 注入 ToolsManager 的观察钩子 ----------

    def on_tool_start(self, event: dict[str, Any]) -> None:
        """
        tool_call_start: 插入工具调用行 (success=NULL 进行中), 前端实时显示"正在执行";
        同时记录 segments 时间顺序

        参数:
        - event: 事件
        """
        if self._turn_id is None:
            return
        tool_data: dict[str, Any] = {
            "seq": self._tool_seq,
            "name": str(event.get("name", "")),
            "arguments": _truncate_arguments(event.get("arguments")),
            "success": None,
            "call_id": str(event.get("call_id", "")),
            "created_at": time.time(),
        }
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT INTO display_tool_calls"
                " (turn_id, variant_index, seq, name, arguments, success, call_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    self._turn_id,
                    self._variant_index,
                    tool_data["seq"],
                    tool_data["name"],
                    tool_data["arguments"],
                    tool_data["call_id"],
                    tool_data["created_at"],
                ),
            )
            conn.commit()
            self._tool_seq += 1
        # 记录 tool segment
        self._segments.append({"type": "tool", "tool": tool_data})

    def on_tool_end(self, event: dict[str, Any]) -> None:
        """
        tool_call_end: 按 call_id 更新 success (1=完成 / 0=失败), 并同步 segments 中的 tool 状态

        参数:
        - event: 事件
        """
        if self._turn_id is None:
            return
        success = 1 if event.get("success") else 0
        call_id = str(event.get("call_id", ""))
        with self._lock:
            conn = self._get_conn()
            if call_id:
                conn.execute(
                    "UPDATE display_tool_calls SET success = ?"
                    " WHERE turn_id = ? AND variant_index = ? AND call_id = ?",
                    (success, self._turn_id, self._variant_index, call_id),
                )
            else:
                conn.execute(
                    "UPDATE display_tool_calls SET success = ?"
                    " WHERE turn_id = ? AND variant_index = ? AND success IS NULL"
                    " AND id = (SELECT MAX(id) FROM display_tool_calls"
                    " WHERE turn_id = ? AND variant_index = ? AND success IS NULL)",
                    (
                        success,
                        self._turn_id,
                        self._variant_index,
                        self._turn_id,
                        self._variant_index,
                    ),
                )
                # 无 call_id 兜底: 更新本轮最近一条进行中的记录
            conn.commit()
        # 同步更新 segments 中的 tool 状态
        for seg in self._segments:
            if seg.get("type") == "tool" and seg.get("tool", {}).get("call_id") == call_id:
                seg["tool"]["success"] = bool(success)
                break

    # ---------- 查询 (供前端) ----------

    def snapshot_turns(self, limit: int | None = None) -> list[dict[str, Any]]:
        """
        在持久化轮次上叠加当前生成缓冲, 供断线恢复

        参数:
        - limit: 可选最新轮次数量上限

        返回:
        - 按时间排列且包含当前生成缓冲的轮次
        """
        with self._lock:
            turns = self.list_turns(limit=limit, latest=limit is not None, all_variants=limit is None)
            active_turn_id = self._turn_id
            if active_turn_id is None:
                return turns
            for turn in turns:
                if turn["id"] != active_turn_id:
                    continue
                turn.update(
                    answer="".join(self._answer_parts), thinking="".join(self._thinking_parts) or None,
                    segments=copy.deepcopy(self._segments), active_variant=self._variant_index, generating=True,
                    tool_calls=self._list_tool_calls_locked(self._get_conn(), active_turn_id, self._variant_index),
                )
                active = {key: turn[key] for key in ("answer", "thinking", "segments", "tool_calls", "created_at", "context_stats")}
                files = self._get_conn().execute("SELECT output_files FROM display_turn_variants WHERE turn_id=? AND variant_index=?",
                                                 (active_turn_id, self._variant_index)).fetchone()
                active["output_files"] = json.loads(files[0]) if files else []
                turn["output_files"] = active["output_files"]
                active["variant_index"] = self._variant_index
                turn["variants"] = [item for item in turn["variants"] if item["variant_index"] != self._variant_index] + [active]
                turn["variant_count"] = len(turn["variants"])
                if limit is not None:
                    indices = sorted(set(turn.get('variant_indices', []) + [self._variant_index]))
                    turn['variant_indices'] = indices
                    turn['variant_count'] = len(indices)
            return turns

    def list_turns(self, limit: int | None = None, offset: int = 0, *, before: int | None = None, latest: bool = False, all_variants: bool = True) -> list[dict[str, Any]]:
        """
        列出当前会话的对话轮次 (按 turn_index 升序), 每轮含工具调用明细和 segments 时间顺序

        参数:
        - limit: 数量上限
        - offset: 偏移量
        - before: 仅读取此轮次之前的消息
        - latest: 从最新轮次选取, 返回仍按时间正序排列
        - all_variants: 是否读取非当前回答变体的完整内容

        返回:
        - list[dict[str, Any]]: 列出当前会话的对话轮次 (按 turn_index 升序), 每轮含工具调用明细和 segments 时间顺序
        """
        conn = self._get_conn()
        with self._lock:
            selection = "SELECT id FROM display_turns WHERE conversation_id = ?"
            params: list[Any] = [self.conversation_id]
            if before is not None:
                selection += ' AND turn_index < ?'
                params.append(before)
            selection += ' ORDER BY turn_index ' + ('DESC' if latest else 'ASC')
            if limit is not None:
                selection += " LIMIT ? OFFSET ?"
                params += [limit, offset]
            conn.execute("SAVEPOINT display_history_read")   # 轮次, 变体与工具查询共用快照
            try:
                rows = conn.execute(
                    "SELECT id, turn_index, user_input, thinking, answer, attachments, segments,"
                    " context_stats, created_at, active_variant FROM display_turns"
                    f" WHERE id IN ({selection}) ORDER BY turn_index ASC", params,
                ).fetchall()
                variant_rows = conn.execute(
                    "SELECT turn_id, variant_index, thinking, answer, segments, context_stats, created_at, output_files, response_metadata"
                    f" FROM display_turn_variants WHERE turn_id IN ({selection})"
                    + ('' if all_variants else ' AND variant_index=(SELECT active_variant FROM display_turns WHERE id=display_turn_variants.turn_id)')
                    + ' ORDER BY variant_index ASC', params,
                ).fetchall()
                tool_rows = conn.execute(
                    "SELECT turn_id, variant_index, seq, name, arguments, success, call_id, created_at"
                    f" FROM display_tool_calls WHERE turn_id IN ({selection})"
                    + ('' if all_variants else ' AND variant_index=(SELECT active_variant FROM display_turns WHERE id=display_tool_calls.turn_id)')
                    + ' ORDER BY seq ASC', params,
                ).fetchall()
                variant_indices = {row[0]: sorted(int(value) for value in row[1].split(',')) for row in conn.execute(f'SELECT turn_id, GROUP_CONCAT(variant_index) FROM display_turn_variants WHERE turn_id IN ({selection}) GROUP BY turn_id', params)} if not all_variants else {}
            finally:
                conn.execute("RELEASE display_history_read")
            tools: dict[tuple[int, int], list[dict[str, Any]]] = {}
            for row in tool_rows:
                tools.setdefault((row[0], int(row[1])), []).append({
                    "seq": row[2], "name": row[3], "arguments": row[4],
                    "success": None if row[5] is None else bool(row[5]),
                    "call_id": row[6], "created_at": row[7],
                })
            variants: dict[int, list[dict[str, Any]]] = {}
            for row in variant_rows:
                variants.setdefault(row[0], []).append({
                    "variant_index": int(row[1]), "thinking": row[2], "answer": row[3],
                    "segments": json.loads(row[4]) if row[4] else None,
                    "context_stats": json.loads(row[5]) if row[5] else None,
                    "created_at": row[6], "tool_calls": tools.get((row[0], int(row[1])), []),
                    "output_files": json.loads(row[7]),
                    "response_metadata": json.loads(row[8]) if row[8] else None,
                })
            turns: list[dict[str, Any]] = [
                {
                    "id": r[0],
                    "turn_index": r[1],
                    "user_input": r[2],
                    "thinking": r[3],
                    "answer": r[4],
                    "attachments": json.loads(r[5]) if r[5] else None,
                    "segments": json.loads(r[6]) if r[6] else None,
                    "context_stats": json.loads(r[7]) if r[7] else None,
                    "created_at": r[8],
                    "active_variant": int(r[9] or 0),
                    "variant_count": len(variant_indices.get(r[0], variants.get(r[0], []))),
                    **({'variant_indices': variant_indices.get(r[0], [])} if not all_variants else {}),
                    "tool_calls": tools.get((r[0], int(r[9] or 0)), []),
                    "variants": variants.get(r[0], []),
                    "response_metadata": next((item["response_metadata"] for item in variants.get(r[0], []) if item["variant_index"] == int(r[9] or 0)), None),
                    "output_files": next((item["output_files"] for item in variants.get(r[0], []) if item["variant_index"] == int(r[9] or 0)), []),
                }
                for r in rows
            ]
        return turns

    @staticmethod
    def _list_tool_calls_locked(
        conn: sqlite3.Connection,
        turn_id: int,
        variant_index: int = 0,
    ) -> list[dict[str, Any]]:
        """
        列出某轮的工具调用 (按 seq 升序); 调用方需已持有 _lock

        参数:
        - conn: 数据库连接
        - turn_id: 轮次ID
        - variant_index: 回复版本索引

        返回:
        - list[dict[str, Any]]: 列出某轮的工具调用 (按 seq 升序); 调用方需已持有 _lock
        """
        rows = conn.execute(
            "SELECT seq, name, arguments, success, call_id, created_at"
            " FROM display_tool_calls WHERE turn_id = ? AND variant_index = ? ORDER BY seq ASC",
            (turn_id, variant_index),
        ).fetchall()
        return [
            {
                "seq": r[0],
                "name": r[1],
                "arguments": r[2],
                # success: None=进行中 / True=完成 / False=失败
                "success": None if r[3] is None else bool(r[3]),
                "call_id": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]

    @classmethod
    def _list_variants_locked(
        cls,
        conn: sqlite3.Connection,
        turn_id: int,
    ) -> list[dict[str, Any]]:
        """
        列出轮次的全部回复版本

        参数:
        - conn: 数据库连接
        - turn_id: 轮次数据库 ID

        返回:
        - list[dict[str, Any]]: 按版本索引排序的回复版本
        """
        rows = conn.execute(
            "SELECT variant_index, thinking, answer, segments, context_stats, created_at, output_files, response_metadata"
            " FROM display_turn_variants WHERE turn_id = ? ORDER BY variant_index ASC",
            (turn_id,),
        ).fetchall()
        return [
            {
                "variant_index": int(row[0]),
                "thinking": row[1],
                "answer": row[2],
                "segments": json.loads(row[3]) if row[3] else None,
                "context_stats": json.loads(row[4]) if row[4] else None,
                "created_at": row[5],
                "output_files": json.loads(row[6]),
                "response_metadata": json.loads(row[7]) if row[7] else None,
                "tool_calls": cls._list_tool_calls_locked(conn, turn_id, int(row[0])),
            }
            for row in rows
        ]

    # ---------- 删除 / 复制 (供 retry / fork) ----------

    def variant_context(
        self,
        turn_index: int,
        variant_index: int,
    ) -> list[dict[str, Any]] | None:
        """
        读取回复版本对应的模型上下文增量

        参数:
        - turn_index: 轮次索引
        - variant_index: 回复版本索引

        返回:
        - list[dict[str, Any]] | None: 上下文增量, 旧数据未知时返回 None
        """
        with self._lock:
            row = self._get_conn().execute(
                "SELECT v.context_messages FROM display_turn_variants v"
                " JOIN display_turns t ON t.id = v.turn_id"
                " WHERE t.conversation_id = ? AND t.turn_index = ? AND v.variant_index = ?",
                (self.conversation_id, turn_index, variant_index),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return cast(list[dict[str, Any]], json.loads(row[0]))

    def save_variant_context(
        self,
        turn_index: int,
        variant_index: int,
        messages: list[dict[str, Any]],
    ) -> bool:
        """
        补写回复版本的模型上下文增量

        参数:
        - turn_index: 轮次索引
        - variant_index: 回复版本索引
        - messages: 模型上下文增量

        返回:
        - bool: 是否找到并更新目标版本
        """
        with self._lock:
            conn = self._get_conn()
            cursor = conn.execute(
                "UPDATE display_turn_variants SET context_messages = ?"
                " WHERE turn_id = (SELECT id FROM display_turns"
                " WHERE conversation_id = ? AND turn_index = ?) AND variant_index = ?",
                (
                    json.dumps(messages, ensure_ascii=False),
                    self.conversation_id,
                    turn_index,
                    variant_index,
                ),
            )
            conn.commit()
            return cursor.rowcount > 0

    def activate_variant(self, turn_index: int, variant_index: int) -> dict[str, Any] | None:
        """
        激活指定回复版本并同步展示层当前值

        参数:
        - turn_index: 轮次索引
        - variant_index: 回复版本索引

        返回:
        - dict[str, Any] | None: 激活后的完整轮次
        """
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT t.id, v.thinking, v.answer, v.segments, v.context_stats"
                " FROM display_turns t JOIN display_turn_variants v ON v.turn_id = t.id"
                " WHERE t.conversation_id = ? AND t.turn_index = ? AND v.variant_index = ?",
                (self.conversation_id, turn_index, variant_index),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE display_turns SET thinking = ?, answer = ?, segments = ?, context_stats = ?, active_variant = ?"
                " WHERE id = ?",
                (row[1], row[2], row[3], row[4], variant_index, row[0]),
            )
            conn.commit()
        return self.get_turn(turn_index)

    def get_turn(self, turn_index: int) -> dict[str, Any] | None:
        """
        按索引读取单个展示轮次

        参数:
        - turn_index: 轮次索引

        返回:
        - dict[str, Any] | None: 匹配轮次
        """
        return next(
            (turn for turn in self.list_turns(limit=1, before=turn_index + 1, latest=True) if int(turn["turn_index"]) == turn_index),
            None,
        )

    def last_turn(self) -> dict[str, Any] | None:
        """
        读取最后一个展示轮次

        返回:
        - dict[str, Any] | None: 最后轮次
        """
        turns = self.list_turns(limit=1, latest=True)
        return turns[-1] if turns else None

    def has_context_deltas_before(self, up_to_index: int) -> bool:
        """
        区分明确保存的空上下文增量与没有增量记录的旧数据

        参数:
        - up_to_index: 不包含的结束轮次索引

        返回:
        - 至少存在一轮且所有已选版本都明确保存过增量时为 True
        """
        with self._lock:
            row = self._get_conn().execute(
                "SELECT COUNT(*), SUM(CASE WHEN v.context_messages IS NULL THEN 1 ELSE 0 END)"
                " FROM display_turns t LEFT JOIN display_turn_variants v"
                " ON v.turn_id=t.id AND v.variant_index=t.active_variant"
                " WHERE t.conversation_id=? AND t.turn_index<?",
                (self.conversation_id, up_to_index),
            ).fetchone()
        return bool(row and row[0] > 0 and row[1] == 0)

    def active_context_before(self, up_to_index: int) -> list[dict[str, Any]]:
        """
        拼接指定轮次之前所有已选回复的模型上下文增量

        参数:
        - up_to_index: 不包含的结束轮次索引

        返回:
        - list[dict[str, Any]]: 可写入新会话的模型上下文消息
        """
        result: list[dict[str, Any]] = []
        with self._lock:
            rows = self._get_conn().execute(
                "SELECT t.turn_index, v.context_messages FROM display_turns t"
                " JOIN display_turn_variants v"
                " ON v.turn_id = t.id AND v.variant_index = t.active_variant"
                " WHERE t.conversation_id = ? AND t.turn_index < ? ORDER BY t.turn_index ASC",
                (self.conversation_id, up_to_index),
            ).fetchall()
        for _, raw_messages in rows:
            if raw_messages:
                result.extend(cast(list[dict[str, Any]], json.loads(raw_messages)))
        return result

    def delete_last_turn(self) -> dict[str, Any] | None:
        """
        删除最大 turn_index 的记录及其工具调用, 返回被删记录 (无记录返回 None)

        返回:
        - dict[str, Any] | None: 被删记录 (无记录返回 None)
        """
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT id, turn_index, user_input FROM display_turns"
                " WHERE conversation_id = ? ORDER BY turn_index DESC LIMIT 1",
                (self.conversation_id,),
            ).fetchone()
            if row is None:
                return None
            turn_id, turn_index, user_input = row[0], row[1], row[2]
            conn.execute("DELETE FROM display_tool_calls WHERE turn_id = ?", (turn_id,))
            conn.execute("DELETE FROM display_turn_variants WHERE turn_id = ?", (turn_id,))
            conn.execute("DELETE FROM display_turns WHERE id = ?", (turn_id,))
            conn.commit()
            # 回退计数器
            self._next_turn_index = turn_index
            return {"id": turn_id, "turn_index": turn_index, "user_input": user_input}

    def delete_conversation(self) -> None:
        """删除当前会话的全部数据 (turns + tool_calls + meta)"""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "DELETE FROM display_tool_calls WHERE turn_id IN (SELECT id FROM display_turns WHERE conversation_id = ?)",
                (self.conversation_id,),
            )
            conn.execute(
                "DELETE FROM display_turn_variants WHERE turn_id IN"
                " (SELECT id FROM display_turns WHERE conversation_id = ?)",
                (self.conversation_id,),
            )
            conn.execute("DELETE FROM display_turns WHERE conversation_id = ?", (self.conversation_id,))
            conn.execute("DELETE FROM conversation_meta WHERE conversation_id = ?", (self.conversation_id,))
            conn.commit()

    def copy_turns_to(
        self, target: DisplayRecorder, up_to_index: int, *, turn_copies: dict[tuple[int, int], int] | None = None,
    ) -> int:
        """
        把 turn_index < up_to_index 的轮次复制到 target recorder, 返回复制条数

        参数:
        - target: 目标
        - up_to_index: upto索引
        - turn_copies: 可选的源轮次和选中版本到新轮次的映射, 供复制补充输入

        返回:
        - int: 复制条数
        """
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT t.id, t.turn_index, t.user_input, t.thinking, t.answer, t.attachments,"
                " t.segments, t.context_stats, t.created_at, t.active_variant, v.context_messages, v.output_files, v.response_metadata"
                " FROM display_turns t LEFT JOIN display_turn_variants v"
                " ON v.turn_id = t.id AND v.variant_index = t.active_variant"
                " WHERE t.conversation_id = ? AND t.turn_index < ? ORDER BY t.turn_index ASC",
                (self.conversation_id, up_to_index),
            ).fetchall()
            snapshot = [
                (
                    row,
                    conn.execute(
                        "SELECT seq, name, arguments, success, call_id, created_at"
                        " FROM display_tool_calls WHERE turn_id = ? AND variant_index = ?"
                        " ORDER BY seq ASC",
                        (row[0], row[9]),
                    ).fetchall(),
                )
                for row in rows
            ]
        count = 0
        with target._lock:
            tconn = target._get_conn()
            for row, tools in snapshot:
                cur = tconn.execute(
                    "INSERT INTO display_turns"
                    " (conversation_id, turn_index, user_input, thinking, answer, attachments,"
                    " segments, context_stats, created_at, active_variant) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (
                        target.conversation_id,
                        row[1],
                        row[2],
                        row[3],
                        row[4],
                        row[5],
                        row[6],
                        row[7],
                        row[8],
                    ),
                )
                new_turn_id = int(cur.lastrowid or 0)
                if turn_copies is not None:
                    turn_copies[(int(row[0]), int(row[9] or 0))] = new_turn_id
                tconn.execute(
                    "INSERT INTO display_turn_variants"
                    " (turn_id, variant_index, thinking, answer, segments, context_messages, context_stats, created_at, output_files, response_metadata)"
                    " VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_turn_id,
                        row[3],
                        row[4],
                        row[6],
                        row[10],
                        row[7],
                        row[8],
                        row[11] or "[]",
                        row[12],
                    ),
                )
                for tool in tools:
                    tconn.execute(
                        "INSERT INTO display_tool_calls"
                        " (turn_id, variant_index, seq, name, arguments, success, call_id, created_at)"
                        " VALUES (?, 0, ?, ?, ?, ?, ?, ?)",
                        (new_turn_id, tool[0], tool[1], tool[2], tool[3], tool[4], tool[5]),
                    )
                tconn.commit()
                count += 1
            if count > 0:
                target._next_turn_index = max(
                    target._next_turn_index,
                    snapshot[-1][0][1] + 1,
                )
        return count



def query_conversations(
    db_path: str | None = None,
    *,
    search: str = "",
    project_id: str | None = None,
    model: str = "",
    turn_count: str = "all",
    older_than_days: float | None = None,
    page: int = 1,
    page_size: int = 50,
    before: tuple[float, str] | None = None,
    _all: bool = False,
    identity: str = '',
) -> dict[str, Any]:
    """
    查询 Chat 历史会话并返回分页结果

    只读取已有数据库, 不因冷查询创建文件或数据表

    参数:
    - db_path: 展示层 db 路径, 默认 local 平台的 platform.db
    - search: 标题或会话 ID 搜索文本
    - project_id: 项目 ID, `__none__` 表示无项目
    - model: 模型配置名称
    - turn_count: 轮数过滤, 支持 all、empty、single
    - older_than_days: 仅返回超过指定未使用天数的会话
    - page: 页码, 从 1 开始
    - page_size: 每页数量
    - before: 可选稳定游标, 由活动时间和会话 ID 组成
    - _all: 内部全量读取, 避免通过循环分页重复聚合全部轮次
    - identity: 可选精确会话 ID

    返回:
    - dict[str, Any]: 会话列表、总数和分页信息
    """
    path = Path(db_path or get_db_path())
    normalized_page = max(int(page), 1)
    normalized_page_size = max(1, min(int(page_size), 200))
    if not path.exists():
        return {
            "items": [],
            "total": 0,
            "page": normalized_page,
            "page_size": normalized_page_size,
        }
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        conn.execute('BEGIN')   # 计数与当前页共享同一只读快照
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        has_turns = "display_turns" in tables
        has_meta = "conversation_meta" in tables
        if not has_turns and not has_meta:
            return {
                "items": [],
                "total": 0,
                "page": normalized_page,
                "page_size": normalized_page_size,
            }
        fast_total: int | None = None

        def read_rows(sql: str) -> list[Any]:
            """
            对可直接表达的查询执行 SQL 分页, Unicode 文本搜索保留原 casefold 语义

            参数:
            - sql: 归一化列名后的只读目录查询

            返回:
            - 当前页或兼容搜索所需的行
            """
            nonlocal fast_total

            def fetch_rows(query: str, parameters: list[object]) -> list[Any]:
                """
                仅为选中的会话读取标题, 避免聚合全部历史时读取正文

                参数:
                - query: 已完成筛选和分页的目录 SQL
                - parameters: SQL 绑定参数

                返回:
                - 补齐首条输入的目录行
                """
                if not has_turns:
                    return conn.execute(query, parameters).fetchall()
                titled = conn.execute(
                    'SELECT directory.*, (SELECT user_input FROM display_turns first_turn '
                    'WHERE first_turn.conversation_id=directory.conversation_id '
                    f'ORDER BY first_turn.turn_index ASC LIMIT 1) FROM ({query}) directory', parameters,
                ).fetchall()
                return [(*row[:3], row[-1] if row[-1] is not None else row[3], *row[4:-1]) for row in titled]

            if search.strip():
                return fetch_rows(sql, [])
            conditions: list[str] = []
            arguments: list[object] = []
            if identity:
                conditions.append('conversation_id=?')
                arguments.append(identity)
            if project_id == '__none__':
                conditions.append("(project_id IS NULL OR project_id='')")
            elif project_id:
                conditions.append('project_id=?')
                arguments.append(project_id)
            if model.strip():
                conditions.append("COALESCE(NULLIF(model, ''), 'default')=?")
                arguments.append(model.strip())
            if turn_count in {'empty', 'single'}:
                conditions.append('turn_count=?')
                arguments.append(0 if turn_count == 'empty' else 1)
            if older_than_days is not None:
                conditions.append('last_at<=?')
                arguments.append(time.time() - max(float(older_than_days), 0) * 86400)
            selected = f'SELECT * FROM ({sql}) directory' + (' WHERE ' + ' AND '.join(conditions) if conditions else '')
            count_query, count_arguments = selected, list(arguments)
            counted = not _all or before is not None
            if counted:
                selected = f'SELECT directory.*, COUNT(*) OVER () AS directory_total FROM ({selected}) directory'
            if before is not None:
                selected = f'SELECT * FROM ({selected}) filtered WHERE (last_at<? OR (last_at=? AND conversation_id>?))'
                arguments.extend((before[0], before[0], before[1]))
            selected += ' ORDER BY last_at DESC, conversation_id ASC'
            if not _all:
                selected += ' LIMIT ? OFFSET ?'
                arguments.extend((normalized_page_size, (normalized_page - 1) * normalized_page_size))
            rows = fetch_rows(selected, arguments)
            if counted:
                fast_total = int(rows[0][8]) if rows else int(conn.execute(f'SELECT COUNT(*) FROM ({count_query})', count_arguments).fetchone()[0])
                rows = [row[:8] for row in rows]
            if fast_total is None:
                fast_total = len(rows)
            return rows

        if has_turns and has_meta:
            rows = read_rows(
                """
                WITH turn_stats AS (
                    SELECT t.conversation_id,
                           COUNT(*) AS turn_count,
                           MAX(t.created_at) AS last_at
                    FROM display_turns t
                    GROUP BY t.conversation_id
                )
                SELECT m.conversation_id, COALESCE(s.turn_count, 0) AS turn_count,
                       COALESCE(s.last_at, m.created_at, 0) AS last_at, '新对话' AS first_input,
                       m.project_id, m.model, m.think, m.created_at
                FROM conversation_meta m
                LEFT JOIN turn_stats s ON s.conversation_id = m.conversation_id
                UNION ALL
                SELECT s.conversation_id, s.turn_count, s.last_at, '新对话',
                       NULL, 'default', 'off', s.last_at
                FROM turn_stats s
                WHERE s.conversation_id NOT IN (SELECT conversation_id FROM conversation_meta)
                """
            )
        elif has_meta:
            rows = read_rows(
                "SELECT conversation_id, 0 AS turn_count, COALESCE(created_at, 0) AS last_at, '新对话' AS first_input, project_id, model, think, created_at "
                "FROM conversation_meta"
            )
        else:
            rows = read_rows(
                """
                SELECT conversation_id, COUNT(*) AS turn_count, MAX(created_at) AS last_at,
                       '新对话' AS first_input,
                       NULL AS project_id, 'default' AS model, 'off' AS think, MIN(created_at) AS created_at
                FROM display_turns
                GROUP BY conversation_id
                """
            )
        items: list[dict[str, Any]] = [
            {
                "conversation_id": str(r[0]),
                "turn_count": int(r[1] or 0),
                "last_at": float(r[2] or r[7] or 0),
                "title": str(r[3] or "新对话"),
                "project_id": r[4],
                "model": str(r[5] or "default"),
                "think": str(r[6] or "default"),
                "created_at": float(r[7] or 0),
            }
            for r in rows
        ]
        if fast_total is not None:
            return {'items': items, 'total': fast_total, 'page': normalized_page, 'page_size': normalized_page_size}

        keyword = search.strip().casefold()
        if identity:
            items = [item for item in items if item['conversation_id'] == identity]
        if keyword:
            items = [
                item
                for item in items
                if keyword in str(item["title"]).casefold()
                or keyword in str(item["conversation_id"]).casefold()
            ]
        if project_id == "__none__":
            items = [item for item in items if not item.get("project_id")]
        elif project_id:
            items = [item for item in items if item.get("project_id") == project_id]
        if model.strip():
            items = [item for item in items if item.get("model") == model.strip()]
        if turn_count == "empty":
            items = [item for item in items if item["turn_count"] == 0]
        elif turn_count == "single":
            items = [item for item in items if item["turn_count"] == 1]
        if older_than_days is not None:
            cutoff = time.time() - max(float(older_than_days), 0) * 86400
            items = [item for item in items if float(item["last_at"]) <= cutoff]
        items.sort(key=lambda item: (-float(item['last_at']), str(item['conversation_id'])))
        total = len(items)
        if before is not None:
            timestamp, identity = before
            items = [item for item in items if (-float(item['last_at']), str(item['conversation_id'])) > (-timestamp, identity)]
        offset = (normalized_page - 1) * normalized_page_size
        return {
            "items": items if _all else items[offset:offset + normalized_page_size],
            "total": total,
            "page": normalized_page,
            "page_size": normalized_page_size,
        }
    finally:
        conn.close()


def list_conversations(db_path: str | None = None) -> list[dict[str, Any]]:
    """
    列出全部 Chat 历史会话

    参数:
    - db_path: 展示层数据库路径

    返回:
    - list[dict[str, Any]]: 按最近使用时间倒序的全部会话
    """
    return cast(list[dict[str, Any]], query_conversations(db_path, _all=True)['items'])


# ---------- 项目 (工作区文件夹绑定) ----------


def create_project(name: str, root_path: str, db_path: str | None = None) -> dict[str, Any]:
    """
    创建项目 (绑定工作区文件夹), 返回项目记录

    参数:
    - name: 名称
    - root_path: 根目录路径
    - db_path: 数据库路径

    返回:
    - dict[str, Any]: 项目记录
    """
    path = db_path or get_db_path()
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        _ensure_project_schema_locked(conn)
        project_id = uuid.uuid4().hex
        record: dict[str, Any] = {
            "project_id": project_id,
            "name": name.strip(),
            "root_path": root_path,
            "created_at": time.time(),
        }
        conn.execute(
            "INSERT INTO projects (project_id, name, root_path, created_at) VALUES (?, ?, ?, ?)",
            (project_id, record["name"], root_path, record["created_at"]),
        )
        conn.commit()
        return record
    finally:
        conn.close()


def list_projects(db_path: str | None = None) -> list[dict[str, Any]]:
    """
    列出全部项目 (按创建时间正序)

    参数:
    - db_path: 数据库路径

    返回:
    - list[dict[str, Any]]: 列出全部项目 (按创建时间正序)
    """
    path = db_path or get_db_path()
    if not Path(path).exists():
        return []
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        _ensure_project_schema_locked(conn)
        conn.commit()
        rows = conn.execute(
            "SELECT project_id, name, root_path, created_at FROM projects ORDER BY created_at ASC"
        ).fetchall()
        return [
            {"project_id": r[0], "name": r[1], "root_path": r[2], "created_at": r[3]}
            for r in rows
        ]
    finally:
        conn.close()


def get_project(project_id: str, db_path: str | None = None) -> dict[str, Any] | None:
    """
    按 ID 查项目, 不存在返回 None

    参数:
    - project_id: 项目 ID
    - db_path: 数据库路径

    返回:
    - dict[str, Any] | None:  None
    """
    path = db_path or get_db_path()
    if not Path(path).exists():
        return None
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        _ensure_project_schema_locked(conn)
        conn.commit()
        row = conn.execute(
            "SELECT project_id, name, root_path, created_at FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            return None
        return {"project_id": row[0], "name": row[1], "root_path": row[2], "created_at": row[3]}
    finally:
        conn.close()


def delete_project(project_id: str, db_path: str | None = None) -> bool:
    """
    删除项目: 仅解绑其下会话 (project_id 置 NULL), 不动会话数据与磁盘文件

    参数:
    - project_id: 项目 ID
    - db_path: 数据库路径

    返回:
    - bool: 删除项目: 仅解绑其下会话 (project_id 置 NULL), 不动会话数据与磁盘文件
    """
    path = db_path or get_db_path()
    if not Path(path).exists():
        return False
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        _ensure_project_schema_locked(conn)
        if _has_table(conn, "conversation_meta"):
            conn.execute(
                "UPDATE conversation_meta SET project_id = NULL WHERE project_id = ?",
                (project_id,),
            )
        cursor = conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def set_conversation_project(conversation_id: str, project_id: str | None, db_path: str | None = None) -> bool:
    """
    改绑会话所属项目 (None 表示移出项目), 会话不存在返回 False

    参数:
    - conversation_id: 会话 ID
    - project_id: 项目 ID
    - db_path: 数据库路径

    返回:
    - bool:  False
    """
    path = db_path or get_db_path()
    if not Path(path).exists():
        return False
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        _ensure_project_schema_locked(conn)
        if not _has_table(conn, "conversation_meta"):
            return False
        cursor = conn.execute(
            "UPDATE conversation_meta SET project_id = ? WHERE conversation_id = ?",
            (project_id, conversation_id),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def get_conversation_meta(conversation_id: str, db_path: str | None = None) -> dict[str, Any] | None:
    """
    查询会话元数据及温度覆盖, 旧表缺少温度列时按继承处理

    参数:
    - conversation_id: 会话 ID
    - db_path: 数据库路径

    返回 None 表示会话不存在

    返回:
    - dict[str, Any] | None: 模型, 思考, 项目及温度覆盖, 无会话时返回 None
    """
    path = db_path or get_db_path()
    if not Path(path).exists():
        return None
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        _ensure_project_schema_locked(conn)
        conn.commit()
        if not _has_table(conn, "conversation_meta"):
            return None
        columns = {str(column[1]) for column in conn.execute("PRAGMA table_info(conversation_meta)")}
        temperature_column = "temperature" if "temperature" in columns else "NULL AS temperature"
        row = conn.execute(
            f"SELECT model, think, created_at, project_id, {temperature_column} FROM conversation_meta WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row is None:
            return None
        return {"model": row[0], "think": row[1] or "default", "created_at": row[2], "project_id": row[3], "temperature": row[4]}
    finally:
        conn.close()
