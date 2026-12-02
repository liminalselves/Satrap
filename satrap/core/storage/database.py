"""平台数据库中的会话级数据清理操作"""
from __future__ import annotations

from satrap.core.storage.context_catalog import BACKUP_INDEX, ensure_conversation_indexes

from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any, cast
import json
import time

from satrap.core.schema_names import SESSION_OVERRIDE_TABLE
from satrap.core.storage.context_catalog import CATALOG_SCHEMA
from satrap.core.storage.subagent_schema import SUBAGENT_SCHEMA


_RESTORABLE_TABLES = frozenset({
    "session_configs",
    SESSION_OVERRIDE_TABLE,
    "rag_knowledge_bases", "rag_jobs", "rag_documents",
    "conversation_meta",
    "display_turns",
    "display_turn_variants",
    "display_tool_calls",
    "chat_history",
    "conversation_data_backups",
    "agent_runs",
    "agent_steps",
    "agent_step_inputs",
    "agent_turn_inputs",
    "coding_subagents",
    "state_scopes",
    "state_checkpoints",
    "state_snapshots",
    "memories",
    "context_sessions",
    "context_session_history",
    "context_catalog",
    "user_info",
})
"""允许从会话归档恢复的数据库表"""


def _related_scope_pattern(session_id: str) -> str:
    """
    返回匹配会话工作流子上下文的安全 LIKE 模式

    参数:
    - session_id: 主会话 ID

    返回:
    - str: 仅匹配 `会话ID_子上下文` 的转义模式
    """
    escaped = session_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "\\_%"


def _table_names(connection: sqlite3.Connection) -> set[str]:
    """返回数据库中的全部普通表名"""
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    """
    返回允许恢复表的实际列名

    参数:
    - connection: SQLite 连接
    - table: 已通过服务端白名单校验的表名

    返回:
    - set[str]: 数据库架构中存在的列名
    """
    if table not in _RESTORABLE_TABLES:
        raise ValueError(f"归档包含不允许恢复的表: {table}")
    return {
        str(row[1])
        for row in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    }


def _validated_restore_columns(
    table: str,
    row: Mapping[str, object],
    available_columns: set[str],
) -> list[str]:
    """
    校验归档行的列名并保持原始字段顺序

    参数:
    - table: 目标表名
    - row: 归档中的单行记录
    - available_columns: 目标表的实际列名

    返回:
    - list[str]: 可以安全用于 INSERT 的列名
    """
    columns = list(row)
    if not columns:
        raise ValueError(f"归档表 {table} 包含空记录")
    unknown_columns = set(columns) - available_columns
    if unknown_columns:
        names = ", ".join(sorted(unknown_columns))
        raise ValueError(f"归档表 {table} 包含未知列: {names}")
    return columns


def snapshot_session_domain(database: str | Path, session_id: str) -> dict[str, list[dict[str, Any]]]:
    """
    导出恢复一个会话所需的数据库记录

    参数:
    - database: 平台数据库路径
    - session_id: 会话 ID

    返回:
    - dict[str, list[dict[str, Any]]]: 按表组织的 JSON 安全记录
    """
    database_path = Path(database)
    if not database_path.exists():
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    with sqlite3.connect(str(database_path)) as connection:
        connection.row_factory = sqlite3.Row
        tables = _table_names(connection)
        related_pattern = _related_scope_pattern(session_id)
        selectors: dict[str, tuple[str, tuple[object, ...]]] = {
            "coding_subagents": ("scope = ?", (session_id,)),
            "agent_runs": ("scope = ? OR scope LIKE ? ESCAPE '\\'", (session_id, related_pattern)),
            "agent_turn_inputs": ("scope = ? OR scope LIKE ? ESCAPE '\\'", (session_id, related_pattern)),
            "agent_steps": (
                "run_id IN (SELECT id FROM agent_runs WHERE scope = ? OR scope LIKE ? ESCAPE '\\')",
                (session_id, related_pattern),
            ),
            "agent_step_inputs": (
                "run_id IN (SELECT id FROM agent_runs WHERE scope = ? OR scope LIKE ? ESCAPE '\\')",
                (session_id, related_pattern),
            ),
            "session_configs": ("session_id = ?", (session_id,)),
            SESSION_OVERRIDE_TABLE: ("session_id = ?", (session_id,)),
            "rag_knowledge_bases": ("session_id = ? AND scope = 'session'", (session_id,)),
            "rag_jobs": ("session_id = ? AND kb_id IN (SELECT id FROM rag_knowledge_bases WHERE session_id=? AND scope='session')", (session_id, session_id)),
            "rag_documents": ("session_id = ? AND kb_id IN (SELECT id FROM rag_knowledge_bases WHERE session_id=? AND scope='session')", (session_id, session_id)),
            "conversation_meta": ("conversation_id = ?", (session_id,)),
            "display_turns": ("conversation_id = ?", (session_id,)),
            "display_turn_variants": (
                "turn_id IN (SELECT id FROM display_turns WHERE conversation_id = ?)",
                (session_id,),
            ),
            "display_tool_calls": (
                "turn_id IN (SELECT id FROM display_turns WHERE conversation_id = ?)",
                (session_id,),
            ),
            "chat_history": (
                "conversation_id = ? OR conversation_id LIKE ? ESCAPE '\\'",
                (session_id, related_pattern),
            ),
            "conversation_data_backups": (
                "conversation_id = ? OR conversation_id LIKE ? ESCAPE '\\'",
                (session_id, related_pattern),
            ),
            "state_scopes": (
                "namespace = ? AND (scope_id = ? OR scope_id LIKE ? ESCAPE '\\')",
                ("conversation", session_id, related_pattern),
            ),
            "state_checkpoints": (
                "namespace = ? AND (scope_id = ? OR scope_id LIKE ? ESCAPE '\\')",
                ("conversation", session_id, related_pattern),
            ),
            "state_snapshots": (
                "namespace = ? AND (scope_id = ? OR scope_id LIKE ? ESCAPE '\\')",
                ("conversation", session_id, related_pattern),
            ),
            "memories": (
                "scope = ? OR scope LIKE ? ESCAPE '\\'",
                (f"session:{session_id}", f"session:{related_pattern}"),
            ),
            "context_sessions": ("session_id = ?", (session_id,)),
            "context_session_history": ("session_id = ?", (session_id,)),
        }
        if "context_catalog" in tables:
            selectors["context_catalog"] = ("session_id=? OR (session_id IS NULL AND (context_id=? OR context_id LIKE ? ESCAPE '\\'))", (session_id, session_id, related_pattern))
            for table, (where, params) in list(selectors.items()):
                column = {"chat_history": "conversation_id", "conversation_data_backups": "conversation_id", "state_scopes": "scope_id", "state_checkpoints": "scope_id", "state_snapshots": "scope_id", "agent_runs": "scope", "agent_steps": "scope", "agent_step_inputs": "scope", "agent_turn_inputs": "scope"}.get(table)
                if column:
                    original = f"{column} = ? OR {column} LIKE ? ESCAPE '\\'"
                    expanded = f"({original}) AND {column} NOT IN (SELECT context_id FROM context_catalog WHERE session_id IS NOT NULL AND session_id<>?) OR {column} IN (SELECT context_id FROM context_catalog WHERE session_id=?)"
                    selectors[table] = (where.replace(original, "(" + expanded + ")"), (*params, session_id, session_id))
        for table, (where, params) in selectors.items():
            if table not in tables:
                continue
            rows = connection.execute(
                f"SELECT * FROM {table} WHERE {where}",
                params,
            ).fetchall()
            if rows:
                result[table] = [dict(row) for row in rows]
        if "user_info" in tables:
            user_rows: list[dict[str, Any]] = []
            for row in connection.execute("SELECT * FROM user_info").fetchall():
                try:
                    sessions: object = json.loads(row["user_session"] or "[]")
                except Exception:
                    sessions = []
                if isinstance(sessions, list) and session_id in {
                    str(item) for item in cast(list[object], sessions)
                }:
                    user_rows.append(dict(row))
            if user_rows:
                result["user_info"] = user_rows
    return result


def restore_session_domain(
    database: str | Path,
    session_id: str,
    records: dict[str, list[dict[str, Any]]],
    *,
    restore_id: str | None = None,
    restore_metadata: str = "",
) -> None:
    """
    在目标会话 ID 未被占用时恢复数据库记录

    参数:
    - database: 平台数据库路径
    - session_id: 会话 ID
    - records: snapshot_session_domain 产生的记录
    """
    database_path = Path(database)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    if any(records.get(table) for table in ("agent_runs", "agent_step_inputs", "agent_turn_inputs", "coding_subagents")):
        from satrap.core.framework.Base.execution.store import RunStore

        RunStore(database_path, session_id)  # 兼容尚未加载恢复功能的旧数据库结构
    if records.get("coding_subagents"):
        with closing(sqlite3.connect(str(database_path))) as setup:
            setup.executescript(SUBAGENT_SCHEMA)
    with closing(sqlite3.connect(str(database_path))) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")   # 身份检查和插入共用写事务, 防止并发恢复交错
        if restore_id is not None:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS archive_restores "
                "(archive_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, metadata TEXT NOT NULL, "
                "completed INTEGER NOT NULL DEFAULT 0)"
            )
            receipt = connection.execute(
                "SELECT session_id, metadata FROM archive_restores WHERE archive_id = ?", (restore_id,),
            ).fetchone()
            if receipt is not None:
                if receipt["session_id"] != session_id or receipt["metadata"] != restore_metadata:
                    raise ValueError("恢复凭据与归档不匹配")
                return   # 先前提交已成功, 不重复恢复数据库记录
        if SESSION_OVERRIDE_TABLE in records:
            from satrap.core.config.session_overrides import ensure_override_tables
            # core.config 包导出依赖存储维护模块, 延迟到恢复时避免循环导入
            ensure_override_tables(connection)
        if any(table in records for table in ("rag_knowledge_bases", "rag_jobs", "rag_documents")):
            from satrap.core.rag import ensure_rag_tables
            # RAG 依赖 storage 包且会加载可选 FAISS, 延迟到知识库恢复时导入
            ensure_rag_tables(connection)
        if "context_catalog" in records:
            connection.execute(CATALOG_SCHEMA)
        if "context_session_history" in records:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS context_session_history ("
                "context_key TEXT NOT NULL, session_id TEXT NOT NULL, first_used_at REAL NOT NULL, "
                "last_used_at REAL NOT NULL, PRIMARY KEY(context_key, session_id))"
            )
        if "conversation_data_backups" in records:
            connection.execute("CREATE TABLE IF NOT EXISTS conversation_data_backups (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, layer TEXT NOT NULL, payload TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL)")
            connection.execute(BACKUP_INDEX)
        tables = _table_names(connection)
        if "session_configs" in records and "session_configs" in tables and "history_started_at" not in _table_columns(connection, "session_configs"):
            connection.execute("ALTER TABLE session_configs ADD COLUMN history_started_at REAL")
            # 恢复可早于 SessionManager 初始化, 保留新版归档中的会话起点
        if "conversation_meta" in records and "conversation_meta" in tables and "temperature" not in _table_columns(connection, "conversation_meta"):
            connection.execute("ALTER TABLE conversation_meta ADD COLUMN temperature REAL")
            # 新归档恢复到旧库时保留会话温度覆盖, 旧归档缺少该值则继承模型
        if "display_turn_variants" in records and "display_turn_variants" in tables and "output_files" not in _table_columns(connection, "display_turn_variants"):
            connection.execute("ALTER TABLE display_turn_variants ADD COLUMN output_files TEXT NOT NULL DEFAULT '[]'")
        ensure_conversation_indexes(connection)
        schemas: dict[str, set[str]] = {}
        for table in records:
            if table not in _RESTORABLE_TABLES:
                raise ValueError(f"归档包含不允许恢复的表: {table}")
            if table not in tables:
                raise ValueError(f"目标数据库缺少归档表: {table}")
            schemas[table] = _table_columns(connection, table)
        owned_contexts = {str(row.get("context_id")) for row in records.get("context_catalog", []) if row.get("session_id") == session_id}
        for row in records.get("context_catalog", []):
            if row.get("session_id") not in {None, session_id} or (row.get("session_id") is None and row.get("context_id") != session_id and not str(row.get("context_id", "")).startswith(session_id + "_")):
                raise ValueError("上下文目录包含归档外的会话归属")
        turn_ids = {row.get("id") for row in records.get("display_turns", [])}
        run_ids = {row.get("id") for row in records.get("agent_runs", [])}
        step_ids = {(row.get("run_id"), row.get("step_key")) for row in records.get("agent_steps", []) if row.get("kind") == "model"}
        bodies = {(row.get("run_id"), row.get("step_key")) for row in records.get("agent_step_inputs", [])}
        rag_ids = {row.get("id") for row in records.get("rag_knowledge_bases", [])}
        for step in records.get("agent_steps", []):
            metadata = json.loads(step.get("input") or "{}")
            if isinstance(metadata, dict) and metadata.get("_format") == 2 and (step.get("run_id"), step.get("step_key")) not in bodies:
                raise ValueError("归档缺少模型请求正文")
        for table, rows in records.items():
            for row in rows:
                _validated_restore_columns(table, row, schemas[table])
                identity_column = {
                    "session_configs": "session_id", "conversation_meta": "conversation_id",
                    SESSION_OVERRIDE_TABLE: "session_id",
                    "rag_knowledge_bases": "session_id",
                    "rag_jobs": "session_id", "rag_documents": "session_id",
                    "coding_subagents": "scope",
                    "display_turns": "conversation_id", "context_sessions": "session_id", "context_session_history": "session_id",
                }.get(table)
                if identity_column and row.get(identity_column) != session_id:
                    raise ValueError(f"归档表 {table} 的会话身份不匹配")
                if table == "rag_knowledge_bases" and row.get("scope") != "session":
                    raise ValueError("会话归档不能恢复全局知识库")
                if table in {"rag_jobs", "rag_documents"} and row.get("kb_id") not in rag_ids:
                    raise ValueError("知识库任务或文档引用了归档外的知识库")
                if table in ("display_turn_variants", "display_tool_calls") and row.get("turn_id") not in turn_ids:
                    raise ValueError(f"归档表 {table} 引用了归档外的轮次")
                if table == "agent_steps" and row.get("run_id") not in run_ids:
                    raise ValueError("执行步骤引用了归档外的任务")
                if table == "agent_step_inputs" and (row.get("run_id") not in run_ids or (row.get("run_id"), row.get("step_key")) not in step_ids):
                    raise ValueError("请求正文引用了归档外的模型步骤")
                if table == "agent_turn_inputs" and row.get("run_id") is not None and (row.get("run_id"), row.get("step_key")) not in step_ids:
                    raise ValueError("轮次输入引用了归档外的模型步骤")
                if table == "agent_step_inputs":
                    body = json.loads(row.get("body") or "{}")
                    if not isinstance(body, dict) or body.get("version") != 2 or (body.get("base") is not None and (not isinstance(body["base"], str) or (row.get("run_id"), body["base"]) not in step_ids)):
                        raise ValueError("请求正文版本无效或引用了其他任务的步骤")
                scope_column = {
                    "agent_runs": "scope", "agent_turn_inputs": "scope",
                    "chat_history": "conversation_id", "state_scopes": "scope_id",
                    "conversation_data_backups": "conversation_id",
                    "state_checkpoints": "scope_id", "state_snapshots": "scope_id", "memories": "scope",
                }.get(table)
                if scope_column:
                    expected = f"session:{session_id}" if table == "memories" else session_id
                    scope = str(row.get(scope_column, ""))
                    if scope != expected and not scope.startswith(expected + "_") and scope not in owned_contexts:
                        raise ValueError(f"归档表 {table} 的会话范围不匹配")
                if table.startswith("state_") and row.get("namespace") != "conversation":
                    raise ValueError(f"归档表 {table} 的命名空间不匹配")
                if table == "user_info":
                    try:
                        sessions = json.loads(row.get("user_session") or "[]")
                    except (TypeError, ValueError) as error:
                        raise ValueError("归档用户会话列表无效") from error
                    if not isinstance(sessions, list) or session_id not in sessions:
                        raise ValueError("归档用户会话身份不匹配")
        identity_checks = {
            "session_configs": ("session_id", session_id),
            "conversation_meta": ("conversation_id", session_id),
        }
        for table, (column, value) in identity_checks.items():
            if table not in tables:
                continue
            existed = connection.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ?",
                (value,),
            ).fetchone()
            if existed is not None:
                raise ValueError(f"会话 ID 已存在: {session_id}")
        try:
            for table, rows in records.items():
                if table == "user_info":
                    continue
                for row in rows:
                    if table == "coding_subagents":
                        row = {**row, "boot": "", "state": "interrupted" if row["state"] in {"running", "queued"} else row["state"]}
                    if table == "agent_runs" and str(row.get("scope", "")).startswith(session_id + "_coding_sub_") and row.get("status") == "running":
                        row = {**row, "status": "interrupted"}
                    if table == "agent_steps" and row.get("recovery_policy") == "approved_retry":
                        row = {**row, "recovery_policy": "manual"}
                    if table == "rag_jobs" and row.get("status") in {"queued", "running"}:
                        row = {**row, "status": "interrupted", "phase": "finished", "finished_at": time.time(),
                               "error_json": json.dumps({"phase": row.get("phase", "queued"), "code": "archive_restored", "message": "归档恢复, 未自动重放任务"}), "input_name": ""}
                    if table == "rag_documents" and row.get("status") in {"queued", "indexing"}:
                        row = {**row, "status": "failed", "error_json": json.dumps({"phase": "finished", "code": "archive_restored", "message": "归档恢复, 原任务已中断"})}
                    columns = _validated_restore_columns(table, row, schemas[table])
                    placeholders = ",".join("?" for _ in columns)
                    connection.execute(
                        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})",
                        tuple(row[column] for column in columns),
                    )
            if "user_info" in tables:
                for row in records.get("user_info", []):
                    columns = _validated_restore_columns(
                        "user_info",
                        row,
                        schemas["user_info"],
                    )
                    user_id = str(row.get("user_id", ""))
                    current = connection.execute(
                        "SELECT user_session FROM user_info WHERE user_id = ?",
                        (user_id,),
                    ).fetchone()
                    if current is None:
                        placeholders = ",".join("?" for _ in columns)
                        connection.execute(
                            f"INSERT INTO user_info ({','.join(columns)}) VALUES ({placeholders})",
                            tuple(row[column] for column in columns),
                        )
                        continue
                    try:
                        sessions: object = json.loads(current["user_session"] or "[]")
                    except Exception:
                        sessions = []
                    normalized = (
                        [str(item) for item in cast(list[object], sessions)]
                        if isinstance(sessions, list)
                        else []
                    )
                    if session_id not in normalized:
                        normalized.append(session_id)
                    connection.execute(
                        "UPDATE user_info SET user_session = ? WHERE user_id = ?",
                        (json.dumps(normalized, ensure_ascii=False), user_id),
                    )
            if restore_id is not None:
                connection.execute(
                    "INSERT INTO archive_restores (archive_id, session_id, metadata) VALUES (?, ?, ?)",
                    (restore_id, session_id, restore_metadata),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def preserved_session_ids(connection: sqlite3.Connection) -> set[str]:
    """
    从同一数据库快照读取需要保留的会话和明确归属的上下文标识

    参数:
    - connection: 只读快照或写事务连接

    返回:
    - 现存会话, 它们登记的上下文以及明确声明的独立上下文集合
    """
    tables = _table_names(connection)
    sessions: set[str] = set()
    for table, column in (("session_configs", "session_id"), ("conversation_meta", "conversation_id")):
        if table in tables:
            sessions.update(str(row[0]) for row in connection.execute(f"SELECT {column} FROM {table}"))
    protected = set(sessions)
    if "context_catalog" in tables:
        for context_id, owner, kind in connection.execute("SELECT context_id, session_id, context_kind FROM context_catalog"):
            if owner in sessions or (owner is None and kind == "standalone"):
                protected.add(str(context_id))
    return protected


def preserved_session_scope(connection: sqlite3.Connection, identity: str, protected_ids: set[str] | None = None) -> bool:
    """
    判断标识是否属于现存会话或明确登记的独立上下文

    参数:
    - connection: 当前数据库快照或写事务连接
    - identity: 待检查的会话或上下文标识
    - protected_ids: 同一快照的保留标识集合, 不提供时从当前事务读取

    返回:
    - 精确归属, 旧工作流前缀或潜在删除范围涉及现存会话时为 True
    """
    preserved = preserved_session_ids(connection) if protected_ids is None else protected_ids
    return any(identity == root or identity.startswith(root + "_") or root.startswith(identity + "_") for root in preserved)


def delete_session_domain_rows(database: str | Path, session_id: str, *, orphan_only: bool = False) -> None:
    """
    删除指定会话的上下文, 检查点和长期记忆记录

    参数:
    - database: 平台数据库路径
    - session_id: 会话 ID
    - orphan_only: 默认 False; 孤儿清理时在同一写事务内拒绝涉及现存会话的数据
    """
    database_path = Path(database)
    if not database_path.exists():
        return
    with sqlite3.connect(str(database_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if orphan_only and preserved_session_scope(connection, session_id):
            raise ValueError("该范围仍属于现存会话或独立上下文, 拒绝孤儿清理, 请重新扫描")
        tables = _table_names(connection)
        related_pattern = _related_scope_pattern(session_id)
        if "display_tool_calls" in tables and "display_turns" in tables:
            connection.execute(
                "DELETE FROM display_tool_calls WHERE turn_id IN "
                "(SELECT id FROM display_turns WHERE conversation_id = ?)",
                (session_id,),
            )
        if "display_turn_variants" in tables and "display_turns" in tables:
            connection.execute(
                "DELETE FROM display_turn_variants WHERE turn_id IN "
                "(SELECT id FROM display_turns WHERE conversation_id = ?)",
                (session_id,),
            )
        if "display_turns" in tables:
            connection.execute(
                "DELETE FROM display_turns WHERE conversation_id = ?",
                (session_id,),
            )
        if "conversation_meta" in tables:
            connection.execute(
                "DELETE FROM conversation_meta WHERE conversation_id = ?",
                (session_id,),
            )
        catalog_owners = dict(connection.execute("SELECT context_id, session_id FROM context_catalog")) if "context_catalog" in tables else {}
        scopes = {session_id} | {identity for identity, owner in catalog_owners.items() if owner == session_id}
        for table, column in (("chat_history", "conversation_id"), ("context_runtime_state", "conversation_id"), ("conversation_data_backups", "conversation_id"), ("state_scopes", "scope_id"), ("state_checkpoints", "scope_id"), ("state_snapshots", "scope_id"), ("agent_runs", "scope"), ("agent_turn_inputs", "scope"), ("coding_background_jobs", "scope")):
            if table in tables:
                suffix = " WHERE namespace='conversation'" if table.startswith("state_") else ""
                for row in connection.execute(f"SELECT DISTINCT {column} FROM {table}{suffix}"):
                    identity = str(row[0])
                    if identity.startswith(session_id + "_") and catalog_owners.get(identity) in {None, session_id}:
                        scopes.add(identity)
        scopes.update(identity for identity, owner in catalog_owners.items() if owner is None and identity.startswith(session_id + "_"))
        placeholders = ",".join("?" for _ in scopes)
        params = tuple(sorted(scopes))
        for table in ("agent_step_inputs", "agent_steps"):
            if table in tables and "agent_runs" in tables:
                connection.execute(f"DELETE FROM {table} WHERE run_id IN (SELECT id FROM agent_runs WHERE scope IN ({placeholders}))", params)
        for table, column in (("agent_turn_inputs", "scope"), ("agent_runs", "scope"), ("coding_background_jobs", "scope"), ("coding_subagents", "scope"), ("chat_history", "conversation_id"), ("context_runtime_state", "conversation_id"), ("conversation_data_backups", "conversation_id"), ("context_catalog", "context_id")):
            if table in tables:
                connection.execute(f"DELETE FROM {table} WHERE {column} IN ({placeholders})", params)
        for table in ("session_configs", SESSION_OVERRIDE_TABLE):
            if table in tables:
                connection.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
        if "rag_knowledge_bases" in tables:
            for table in ("rag_jobs", "rag_documents"):
                if table in tables:
                    connection.execute(f"DELETE FROM {table} WHERE session_id=? AND kb_id IN (SELECT id FROM rag_knowledge_bases WHERE session_id=? AND scope='session')", (session_id, session_id))
            connection.execute("DELETE FROM rag_knowledge_bases WHERE session_id=? AND scope='session'", (session_id,))
        for table in ("state_checkpoints", "state_snapshots", "state_scopes"):
            if table in tables:
                connection.execute(f"DELETE FROM {table} WHERE namespace='conversation' AND scope_id IN ({placeholders})", params)
        if "memories" in tables:
            connection.execute("DELETE FROM memories WHERE scope=? OR scope LIKE ? ESCAPE '\\'", (f"session:{session_id}", f"session:{related_pattern}"))
        if "context_sessions" in tables:
            connection.execute(
                "DELETE FROM context_sessions WHERE session_id = ?",
                (session_id,),
            )
        if "context_session_history" in tables:
            connection.execute("DELETE FROM context_session_history WHERE session_id=?", (session_id,))
        if "user_info" in tables:
            rows = connection.execute(
                "SELECT user_id, user_session FROM user_info"
            ).fetchall()
            for user_id, raw_sessions in rows:
                try:
                    sessions: object = json.loads(raw_sessions or "[]")
                except Exception:
                    sessions = []
                if not isinstance(sessions, list):
                    continue
                normalized = [str(item) for item in cast(list[object], sessions)]
                remaining = [item for item in normalized if item != session_id]
                if remaining != normalized:
                    connection.execute(
                        "UPDATE user_info SET user_session = ? WHERE user_id = ?",
                        (json.dumps(remaining, ensure_ascii=False), user_id),
                    )
        connection.commit()
