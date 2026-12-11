"""业务链路场景与集中边界契约"""
from __future__ import annotations

from contextlib import closing
import sqlite3
import json
from satrap.core.config.conversation_catalog import platform_catalog, filter_records, record_facets
from satrap.core.storage.database import snapshot_session_domain, delete_session_domain_rows, restore_session_domain
from satrap.core.config.conversation_data import ConversationDataService
from satrap.core.storage.context_catalog import bind_context
from satrap.core.utils.context import ContextManager


def test_stored_message_pages_are_bounded_filter_bound_and_readonly(tmp_path, monkeypatch):
    import satrap.core.config.conversation_data as module
    from satrap.core.config.conversation_data import MessagePageTooLarge

    database = tmp_path / "messages.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE chat_history(id INTEGER PRIMARY KEY, conversation_id TEXT, role TEXT, content TEXT, content_json TEXT, tool_calls TEXT)")
        connection.execute("CREATE INDEX messages_page ON chat_history(conversation_id,id)")
        connection.executemany("INSERT INTO chat_history VALUES(?, 'one', ?, ?, ?, NULL)",
                               ((i, "user" if i % 2 else "assistant", f"消息{i}", json.dumps(f"消息{i}")) for i in range(1, 10001)))
        connection.execute("INSERT INTO chat_history VALUES(10001,'other','user','别的会话',NULL,NULL)")
    service = ConversationDataService(database)
    original, decoded = module._load_message_content, []
    def decode(*args):
        decoded.append(args[0])
        return original(*args)
    monkeypatch.setattr(module, "_load_message_content", decode)
    before = database.read_bytes()
    first = service.messages("one", {"limit": "50"})
    second = service.messages("one", {"limit": "50", "cursor": first["next_cursor"]})
    assert [item["id"] for item in first["items"]] == list(range(1, 51))
    assert [item["id"] for item in second["items"]] == list(range(51, 101))
    assert len(decoded) == 100 and first["has_more"] and second["has_more"]
    assert first["consistency"] == "live" and first["source"] == "storage" and "revision" not in first
    for query in ({"order": "desc"}, {"role": "user"}, {"q": "消息"}):
        with pytest.raises(ValueError, match="游标"):
            service.messages("one", {**query, "cursor": first["next_cursor"]})
    with pytest.raises(ValueError, match="游标"):
        service.messages("other", {"cursor": first["next_cursor"]})
    descending = service.messages("one", {"order": "desc", "limit": "2"})
    assert [item["id"] for item in descending["items"]] == [10000, 9999]
    assert [item["id"] for item in service.messages("one", {"role": "user", "q": "消息9999"})["items"]] == [9999]
    assert database.read_bytes() == before
    missing = tmp_path / "missing.db"
    with pytest.raises(KeyError):
        ConversationDataService(missing).messages("one", {})
    assert not missing.exists()
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE chat_history SET content=? WHERE id=1", ("x" * (8 * 1024 * 1024 + 1),))
    count = len(decoded)
    with pytest.raises(MessagePageTooLarge):
        service.messages("one", {})
    assert len(decoded) == count


def test_managed_media_archive_restore_and_shared_blob_reclamation(tmp_path):
    """回收包携带原媒体, 释放会话不破坏其它持有者, 恢复后引用可读"""
    from satrap.core.storage.maintenance import StorageMaintenanceService
    from satrap.core.utils.media_store import media_scope, current_store, store_for, release_session_media

    layout = StorageLayout(tmp_path / "data")
    database = str(layout.platform_db("chat"))
    context = ContextManager("first_main", db_path=database)
    with media_scope(database, "first_main"):
        reference = current_store().put(b"owned-video", "video/mp4")
        context.add_turn_messages([{"role": "user", "content": [{"type": "video_url", "video_url": {"url": reference}}]}])
        first = current_store()
    second = store_for(database, "second_main")
    first.copy_to(second, set())
    with pytest.raises(ValueError):
        second.read(reference)
    first.copy_to(second, {reference.split("://")[1]})
    context.close()
    maintenance = StorageMaintenanceService(layout)
    archived = maintenance.archive_session("chat", "first")
    with pytest.raises(ValueError):
        first.read(reference)
    assert second.read(reference)[0] == b"owned-video"
    assert maintenance.restore_archive("chat", archived["archive_id"])["ok"] is True
    assert first.read(reference)[0] == b"owned-video"
    release_session_media(database, "second")
    assert first.read(reference)[0] == b"owned-video"
    release_session_media(database, "first")
    assert list((first.root / "blobs").iterdir()) == []
from satrap.core.storage.layout import StorageLayout
from satrap.core.platform import registry
import asyncio
import copy
import threading
from types import SimpleNamespace
from typing import Any
import pytest
from satrap.core.config.conversation_data import ConversationDataConflict
from satrap.core.config.conversation_runtime import manage_platform_data
from satrap.core.framework.SessionManager import SessionEntry
from satrap.core.utils.context import AsyncContextManager
from satrap.display.recorder import DisplayRecorder
import time
from satrap.core.config.platform_message_data import PlatformMessageDataService
from satrap.core.config.platform_messages import ArchiveMessage, MessageScope, PlatformMessageStore
from satrap.core.group_chat.reminders import ReminderStore, ReminderRecorder
from satrap.core.platform.scheduled import ScheduledTarget
from satrap.core.memory.scoped import ScopedMemories, MemoryError
from satrap.core.config.user_directory import UserDirectoryService, UserDirectoryConflict, missing_profile_revision
from satrap.core.framework.UserManager import UserInfoStore
from satrap.core.type import UserInfo

def test_exact_owner_beats_prefix_and_archive_preserves_unrelated_context(tmp_path):
    database = tmp_path / "catalog.db"
    context = ContextManager("custom-workflow-id", db_path=str(database))
    context.add_user_message("工作流")
    bind_context(context, "root", "workflow", "检索")
    unrelated = ContextManager("root_other", db_path=str(database))
    unrelated.add_user_message("其它会话")
    bind_context(unrelated, "different", "main")
    service = ConversationDataService(database)
    records = service.catalog_records()
    assert {row["conversation_id"] for row in records} == {"root", "different"}
    root = next(row for row in records if row["conversation_id"] == "root")
    assert root["context_ids"] == ["custom-workflow-id"]
    assert root["contexts"][0]["name"] == "检索"
    archived = snapshot_session_domain(database, "root")
    assert [row["context_id"] for row in archived["context_catalog"]] == ["custom-workflow-id"]
    assert [row["content"] for row in archived["chat_history"]] == ["工作流"]
    delete_session_domain_rows(database, "root")
    assert service.read("root_other", "context")["items"][0]["content"] == "其它会话"
    restore_session_domain(database, "root", archived)
    assert service.read("custom-workflow-id", "context")["items"][0]["content"] == "工作流"
    context.close()
    unrelated.close()


def test_route_history_archive_restore_and_ownership_survive_restart(tmp_path):
    """历史关联持久化、回收及恢复与会话范围一致, 不改写当前会话指针"""
    from dataclasses import replace
    from satrap.core.conversation import ConversationRoute, bind_conversation_route, current_conversation_route
    from contextvars import copy_context
    database = tmp_path / "history.db"
    store = UserInfoStore(database)
    from satrap.core.framework.SessionManager import SessionConfigStore
    from satrap.core.type import SessionConfig
    sessions = SessionConfigStore(database)
    sessions.upsert(SessionConfig(session_id="old", session_type_name="chat", created_at=100, last_used_at=100, history_started_at=99.5))
    route = ConversationRoute("member", "qq", "chat", provider="edictum", scope="group_member", self_id="bot", group_id="group")
    for sid in ("old", "new"):
        store.upsert_context_session(route.owner, route.platform, route.session_type, sid, route.provider, context_key=route.key)
    restarted = UserInfoStore(database)
    assert set(restarted.list_context_history(route)) == {"old", "new"}
    for other in (replace(route, user_id="another"), replace(route, group_id="another"), replace(route, generation=1),
                  replace(route, session_type="another"), replace(route, self_id="another")):
        assert restarted.list_context_history(other) == []
    records = snapshot_session_domain(database, "old")
    assert records["context_session_history"][0]["session_id"] == "old"
    assert records["session_configs"][0]["history_started_at"] == 99.5
    delete_session_domain_rows(database, "old")
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("ALTER TABLE session_configs DROP COLUMN history_started_at")
    assert restarted.list_context_history(route) == ["new"]
    restore_session_domain(database, "old", records)
    assert SessionConfigStore(database).get("old").history_started_at == 99.5
    assert set(restarted.list_context_history(route)) == {"old", "new"}
    assert restarted.get_context_session(route.owner, route.platform, route.session_type, route.provider, context_key=route.key).session_id == "new"
    with bind_conversation_route(route):
        copied = copy_context()
        assert current_conversation_route() is route
    assert copied.run(current_conversation_route) is None

def test_legacy_child_hidden_but_searchable_by_explicit_category(tmp_path):
    database = tmp_path / "catalog.db"
    context = ContextManager("sub_agent_legacy", db_path=str(database))
    context.reset_system_prompt("系统")
    service = ConversationDataService(database)
    records = service.catalog_records()
    assert filter_records(records) == []
    assert filter_records(records, filters={"kind": "legacy_child"})[0]["facets"]["source"] == ["unknown"]
    assert record_facets(records)["kind"] == [{"value": "legacy_child", "label": "旧子代理记录"}]
    context.close()

def test_read_only_legacy_catalog_never_migrates_or_fakes_time(tmp_path):
    database = tmp_path / "old.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE chat_history (conversation_id TEXT, role TEXT, content TEXT)")
        connection.execute("INSERT INTO chat_history VALUES ('unknown', 'user', '旧消息')")
    before = database.read_bytes()
    row = ConversationDataService(database).catalog_records()[0]
    assert row["last_activity_at"] is None
    assert row["facets"]["source"] == ["unknown"]
    assert database.read_bytes() == before

def test_dynamic_platform_and_adapter_labels_without_platform_type_branches(tmp_path, monkeypatch):
    class NewAdapter:
        display_name = "新增平台"

        @classmethod
        def conversation_catalog_metadata(cls, connection, route):
            return {"target": "新增频道", "channel": "自定义频道分类"}

    monkeypatch.setitem(registry._mapping, "future-type", NewAdapter)
    layout = StorageLayout(tmp_path / "data")
    layout.ensure_platform("future-instance")
    platforms = platform_catalog(layout, {"platforms": [{"id": "future-instance", "type": "future-type"}]})
    descriptor = next(item for item in platforms if item["id"] == "future-instance")
    assert descriptor["type_label"] == "新增平台"
    context = ContextManager("root_main", db_path=str(layout.platform_db("future-instance")))
    context.add_user_message("消息")
    bind_context(context, "root", "main")
    with closing(sqlite3.connect(context.db_path)) as connection, connection:
        connection.execute("CREATE TABLE context_sessions (context_key TEXT, session_id TEXT, user_id TEXT, platform TEXT, provider_name TEXT, session_type TEXT)")
        key = "scoped:v1:" + json.dumps(["future-instance", "edictum", "群聊", "group", "bot", "channel-1", ""])
        connection.execute("INSERT INTO context_sessions VALUES (?, 'root', '', 'future-instance', 'edictum', '群聊')", (key,))
    before = layout.platform_db("future-instance").read_bytes()
    row = ConversationDataService(context.db_path).catalog_records(descriptor)[0]
    assert row["title"] == "新增频道"
    assert row["facets"]["target"] == ["future-instance/bot/channel-1"]
    assert row["facets"]["channel"] == ["自定义频道分类"]
    assert row["facets"]["agent"] == ["群聊"]
    assert layout.platform_db("future-instance").read_bytes() == before
    context.close()

def test_legacy_user_route_never_claims_group(tmp_path):
    database = tmp_path / "catalog.db"
    context = ContextManager("root", db_path=str(database))
    context.add_user_message("消息")
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE context_sessions (context_key TEXT, session_id TEXT, user_id TEXT, platform TEXT, provider_name TEXT, session_type TEXT)")
        connection.execute("INSERT INTO context_sessions VALUES ('old-key', 'root', 'user', 'adapter', 'edictum', '旧群聊')")
    row = ConversationDataService(database).catalog_records({"id": "adapter", "type": "unregistered"})[0]
    assert row["facets"]["scope"] == ["legacy_user"]
    assert "target" not in row["facets"]
    assert row["facets"]["user"] == ["adapter/user"]
    assert row["facet_labels"]["scope:legacy_user"] == "旧版用户共享"
    context.close()

def test_activity_tracks_appends_and_edits_separately(tmp_path):
    context = ContextManager("main", db_path=str(tmp_path / "catalog.db"))
    context.add_user_message("新消息")
    before = ConversationDataService(context.db_path).catalog_records()[0]["last_activity_at"]
    context.replace_messages([{"role": "user", "content": "编辑"}])
    after = ConversationDataService(context.db_path).catalog_records()[0]["last_activity_at"]
    assert before == after
    context.close()

def test_empty_shared_context_does_not_hide_main_workflow_messages(tmp_path):
    from satrap.core.framework.Base import Session

    session = Session("root", db_path=str(tmp_path / "catalog.db"))
    workflow = ContextManager("root_main", db_path=session.session_ctx.db_path)
    workflow.add_user_message("实际模型上下文")
    session._track_workflow_context("root_main", workflow)
    row = ConversationDataService(workflow.db_path).catalog_records()[0]
    assert row["context_ids"][0] == "root_main"
    assert row["contexts"][0]["kind"] == "main"
    assert next(context for context in row["contexts"] if context["id"] == "root")["kind"] == "shared"
    assert ConversationDataService(workflow.db_path).read("root", "context")["total"] == 0
    workflow.close()
    session.session_ctx.close()

@pytest.fixture
def saved(tmp_path):
    database = tmp_path / "platform.db"
    context = ContextManager("conversation_main", db_path=str(database), enable_checkpoint=True)
    messages = [{"role": "system", "content": "原始提示词"}, {"role": "user", "content": [{"type": "text", "text": "图片提问"}, {"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}]}, {"role": "assistant", "content": None, "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "probe", "arguments": "{}"}}, {"id": "call-2", "type": "function", "function": {"name": "probe2", "arguments": "{}"}}]}, {"role": "tool", "content": "结果一", "tool_call_id": "call-1"}, {"role": "tool", "content": "结果二", "tool_call_id": "call-2"}, {"role": "assistant", "content": "原始回复", "reasoning_content": "原始思考"}]
    context.replace_messages(messages)
    context.load_context()
    messages = copy.deepcopy(context.get_context())
    recorder = DisplayRecorder(str(database), "conversation")
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("INSERT INTO conversation_meta (conversation_id, model, think, created_at) VALUES ('conversation', 'default', 'off', 1)")
        connection.execute("INSERT INTO display_turns (conversation_id, turn_index, user_input, answer, segments, created_at, active_variant) VALUES ('conversation', 0, '历史输入', '原始回复', '旧片段', 1, 1)")
        turn = connection.execute("SELECT id FROM display_turns").fetchone()[0]
        for variant in range(2):
            connection.execute("INSERT INTO display_turn_variants (turn_id, variant_index, answer, segments, context_messages, created_at) VALUES (?, ?, ?, '旧片段', '保留的模型快照', 1)", (turn, variant, f"版本{variant}"))
        connection.execute("INSERT INTO display_tool_calls (turn_id, seq, name, created_at, variant_index) VALUES (?, 0, 'probe', 1, 1)", (turn,))
    yield database, context, messages, ConversationDataService(database)
    context.close()
    recorder.close()

def test_read_only_catalog_groups_workflow_and_preserves_content(saved, tmp_path):
    database, _, messages, service = saved
    assert ConversationDataService(tmp_path / "missing.db").list_conversations() == {"items": [], "total": 0}
    assert not (tmp_path / "missing.db").exists()
    catalog = service.list_conversations()
    assert catalog["total"] == 1
    assert catalog["items"][0]["context_ids"] == ["conversation_main"]
    assert catalog["items"][0]["message_count"] == len(messages)
    assert service.list_conversations("conversation_main")["total"] == 1
    snapshot = service.read("conversation_main", "context")
    assert [{key: value for key, value in item.items() if key != "index"} for item in snapshot["items"]] == messages
    assert service.read("conversation", "history")["items"][0]["tool_call_records"][0]["name"] == "probe"
    with closing(sqlite3.connect(database)) as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_data_backups'").fetchone()
    with pytest.raises(KeyError):
        service.read("missing", "context")

def test_stored_display_page_keeps_only_current_turn_children(saved):
    _, _, _, service = saved
    page = service.messages("conversation", {"layer": "history", "limit": "1"})
    assert len(page["items"]) == 1 and not page["has_more"]
    turn = page["items"][0]
    assert turn["record_id"].startswith("history:")
    assert [item["answer"] for item in turn["variants"]] == ["版本0", "版本1"]
    assert all("context_messages" not in item for item in turn["variants"])
    assert turn["tool_call_records"][0]["name"] == "probe"


def test_context_edit_preserves_tools_multimodal_and_history_and_rejects_stale(saved):
    database, _, messages, service = saved
    history = service.read("conversation", "history")
    snapshot = service.read("conversation_main", "context")
    result = service.mutate("conversation_main", "context", {"action": "edit", "index": 5, "content": "修改回复", "reasoning_content": "修改思考", "expected_revision": snapshot["revision"]})
    assert result["messages"][1:5] == messages[1:5]
    assert result["messages"][5]["reasoning_content"] == "修改思考"
    assert service.read("conversation", "history")["revision"] == history["revision"]
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM context_runtime_state WHERE conversation_id='conversation_main'").fetchone()[0] == 0
    with pytest.raises(ConversationDataConflict):
        service.mutate("conversation_main", "context", {"action": "clear", "expected_revision": snapshot["revision"]})
    assert len(service.read("conversation_main", "context")["backups"]) == 1

def test_tool_result_deletion_removes_complete_call_group_and_restores(saved):
    _, _, messages, service = saved
    snapshot = service.read("conversation_main", "context")
    result = service.mutate("conversation_main", "context", {"action": "delete", "index": 3, "expected_revision": snapshot["revision"]})
    assert result["messages"] == [messages[0], messages[1], messages[5]]
    current = service.read("conversation_main", "context")
    restored = service.mutate("conversation_main", "context", {"action": "restore", "backup_id": result["backup_id"], "expected_revision": current["revision"]})
    assert restored["messages"] == messages
    assert len(service.read("conversation_main", "context")["backups"]) == 2

def test_clear_preserves_prompt_and_backup_keeps_empty_scope_discoverable(saved):
    _, _, messages, service = saved
    snapshot = service.read("conversation_main", "context")
    result = service.mutate("conversation_main", "context", {"action": "clear", "expected_revision": snapshot["revision"]})
    assert result["messages"] == [messages[0]]
    current = service.read("conversation_main", "context")
    service.mutate("conversation_main", "context", {"action": "clear", "keep_system": False, "expected_revision": current["revision"]})
    assert service.read("conversation_main", "context")["total"] == 0
    assert service.list_conversations()["items"][0]["context_ids"] == ["conversation_main"]

def test_explicit_null_content_remains_null_after_save(saved):
    _, _, _, service = saved
    snapshot = service.read("conversation_main", "context")
    service.mutate("conversation_main", "context", {"action": "edit", "index": 2, "content": None, "expected_revision": snapshot["revision"]})
    assert service.read("conversation_main", "context")["items"][2]["content"] is None

def test_failed_write_rolls_back_backup_and_all_data(saved, monkeypatch):
    _, _, _, service = saved
    snapshot = service.read("conversation_main", "context")
    def fail(connection, conversation, messages):
        connection.execute("DELETE FROM chat_history WHERE conversation_id=?", (conversation,))
        raise sqlite3.OperationalError("模拟磁盘写入失败")
    monkeypatch.setattr(service, "_write_context", fail)
    with pytest.raises(sqlite3.OperationalError):
        service.mutate("conversation_main", "context", {"action": "clear", "expected_revision": snapshot["revision"]})
    after = service.read("conversation_main", "context")
    assert after["revision"] == snapshot["revision"]
    assert after["backups"] == []

def test_display_edit_delete_restore_do_not_change_context_or_other_variants(saved):
    _, _, _, service = saved
    context = service.read("conversation_main", "context")
    history = service.read("conversation", "history")
    service.mutate("conversation", "history", {"action": "edit", "index": 0, "user_input": "展示输入", "answer": "展示回复", "thinking": "展示思考", "expected_revision": history["revision"]})
    changed = service.read("conversation", "history")
    item = changed["items"][0]
    assert item["variants"][0]["answer"] == "版本0"
    assert item["variants"][1]["answer"] == "展示回复"
    assert item["variants"][1]["segments"] is None
    assert item["variants"][1]["context_messages"] == "保留的模型快照"
    assert item["tool_call_records"][0]["name"] == "probe"
    deleted = service.mutate("conversation", "history", {"action": "delete", "index": 0, "expected_revision": changed["revision"]})
    empty = service.read("conversation", "history")
    assert empty["total"] == 0
    service.mutate("conversation", "history", {"action": "restore", "backup_id": deleted["backup_id"], "expected_revision": empty["revision"]})
    assert service.read("conversation", "history")["items"] == changed["items"]
    assert service.read("conversation_main", "context")["revision"] == context["revision"]

def test_backup_scope_isolation_and_archive_round_trip(saved):
    database, _, _, service = saved
    current = service.read("conversation_main", "context")
    result = service.mutate("conversation_main", "context", {"action": "clear", "expected_revision": current["revision"]})
    history = service.read("conversation", "history")
    with pytest.raises(KeyError):
        service.mutate("conversation", "history", {"action": "restore", "backup_id": result["backup_id"], "expected_revision": history["revision"]})
    records = snapshot_session_domain(database, "conversation")
    assert len(records["conversation_data_backups"]) == 1
    delete_session_domain_rows(database, "conversation")
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM conversation_data_backups").fetchone()[0] == 0
    restore_session_domain(database, "conversation", records)
    assert service.read("conversation_main", "context")["backups"][0]["id"] == result["backup_id"]

def test_materialized_checkpoint_restoration_and_foreign_scope_rejection(saved):
    _, context, messages, service = saved
    checkpoint = context.state_store.materialize_edit_protection(context._scope())
    snapshot = service.read("conversation_main", "context")
    service.mutate("conversation_main", "context", {"action": "clear", "expected_revision": snapshot["revision"]})
    current = service.read("conversation_main", "context")
    restored = service.mutate("conversation_main", "context", {"action": "checkpoint", "checkpoint_id": checkpoint.checkpoint_id, "expected_revision": current["revision"]})
    assert restored["messages"] == messages
    with pytest.raises(KeyError):
        service.mutate("conversation", "context", {"action": "checkpoint", "checkpoint_id": checkpoint.checkpoint_id, "expected_revision": service.read("conversation", "context")["revision"]})

@pytest.mark.parametrize("content", [[1], [{"text": "缺少类型"}], {"type": "text"}])
def test_invalid_multimodal_edit_does_not_write(saved, content):
    _, _, _, service = saved
    before = service.read("conversation_main", "context")
    with pytest.raises(ValueError):
        service.mutate("conversation_main", "context", {"action": "edit", "index": 1, "content": content, "expected_revision": before["revision"]})
    assert service.read("conversation_main", "context")["revision"] == before["revision"]

@pytest.mark.asyncio
async def test_live_async_context_is_updated_and_busy_round_is_rejected(saved):
    database, _, _, service = saved
    context = AsyncContextManager("conversation_main", db_path=str(database))
    await context.initialize()
    entry = SessionEntry(session=SimpleNamespace(_all_contexts=lambda: {"main": context}), session_type="probe", created_at=1, last_used=1)
    manager: Any = SimpleNamespace(pool=SimpleNamespace(list_entries=lambda: {"conversation": entry}), _entry_creation_lock=threading.RLock())
    snapshot = await manage_platform_data(str(database), manager, "conversation_main", "context", {})
    assert snapshot["source"] == "memory"
    await manage_platform_data(str(database), manager, "conversation_main", "context", {"action": "edit", "index": 5, "content": "活动实例修改", "expected_revision": snapshot["revision"]})
    assert context.get_context()[-1]["content"] == "活动实例修改"
    await context.add_user_message("后续输入")
    assert service.read("conversation_main", "context")["items"][-2]["content"] == "活动实例修改"
    entry.active_calls = 1
    before = service.read("conversation_main", "context")
    busy_snapshot = await manage_platform_data(str(database), manager, "conversation_main", "context", {})
    assert busy_snapshot["source"] == "storage" and busy_snapshot["read_notice"]
    assert busy_snapshot["items"] == before["items"]
    with pytest.raises(ConversationDataConflict):
        await manage_platform_data(str(database), manager, "conversation_main", "context", {"action": "clear", "expected_revision": before["revision"]})
    assert service.read("conversation_main", "context")["revision"] == before["revision"]

    cold = ContextManager("conversation_old", db_path=str(database))
    cold.add_user_message("旧工作流消息")
    cold.close()
    historical = await manage_platform_data(str(database), manager, "conversation_old", "context", {})
    assert historical["source"] == "storage" and historical["items"][0]["content"] == "旧工作流消息"
    with pytest.raises(ConversationDataConflict):
        await manage_platform_data(str(database), manager, "conversation_old", "context", {"action": "clear", "expected_revision": historical["revision"]})

@pytest.mark.asyncio
async def test_cancelled_edit_finishes_disk_and_memory_before_releasing_instance(saved, monkeypatch):
    database, _, _, service = saved
    context = AsyncContextManager("conversation_main", db_path=str(database))
    await context.initialize()
    entry = SessionEntry(session=SimpleNamespace(_all_contexts=lambda: {"main": context}), session_type="probe", created_at=1, last_used=1)
    manager: Any = SimpleNamespace(pool=SimpleNamespace(list_entries=lambda: {"conversation": entry}), _entry_creation_lock=threading.RLock())
    entered = threading.Event()
    proceed = threading.Event()
    original = ConversationDataService._write_context
    def slow_write(connection, conversation, messages):
        entered.set()
        assert proceed.wait(3)
        original(connection, conversation, messages)
    monkeypatch.setattr(ConversationDataService, "_write_context", staticmethod(slow_write))
    before = service.read("conversation_main", "context")
    task = asyncio.create_task(manage_platform_data(str(database), manager, "conversation_main", "context", {"action": "clear", "expected_revision": before["revision"]}))
    for _ in range(100):
        if entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered.is_set()
    task.cancel()
    await asyncio.sleep(0.02)
    assert entry.async_operation_lock.locked()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not entry.async_operation_lock.locked()
    assert context.get_context() == [{"role": "system", "content": "原始提示词"}]
    assert service.read("conversation_main", "context")["items"][0]["content"] == "原始提示词"

def test_missing_backup_and_invalid_clear_option_do_not_write(saved):
    database, _, _, service = saved
    snapshot = service.read("conversation_main", "context")
    for operation, failure in (({"action": "restore", "backup_id": "missing"}, KeyError), ({"action": "clear", "keep_system": "false"}, ValueError)):
        with pytest.raises(failure):
            service.mutate("conversation_main", "context", {**operation, "expected_revision": snapshot["revision"]})
        assert service.read("conversation_main", "context")["revision"] == snapshot["revision"]
    with closing(sqlite3.connect(database)) as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_data_backups'").fetchone()

def setup(tmp_path):
    now = [time.time()]
    archive = PlatformMessageStore(tmp_path / 'platform.db', 'future', clock=lambda: now[0])
    scopes = [MessageScope('future', account, 'group', group) for account, group in [('bot:/a', '群/一'), ('bot:/b', '群/一'), ('bot:/a', '群/二')]]
    memories, reminders = [], []
    store = ReminderStore(archive.database, clock=lambda: now[0])
    for index, scope in enumerate(scopes):
        archive.record(scope, ArchiveMessage('same', 'member', now[0], '请求来源'))
        archive.record(scope, ArchiveMessage('other', 'member', now[0], '另一个来源'))
        repository = ScopedMemories(archive, scope)
        memory = repository.mutate('create', {'kind': 'group_rule', 'key': 'rule', 'title': '群记忆', 'content': f'独立记忆正文{index}', 'source_message_ids': ['same']},
                                   actor='operator', operator=True, operation_id='memory')['memory']
        reminder = store.create(scope, actor='member', text='检查结果', mentions=[], source_message_id='same', operation_id='reminder', time_spec={'after_seconds': 10})['reminder']
        memories.append(memory)
        reminders.append(reminder)
    service = PlatformMessageDataService(archive)
    return archive, store, service, scopes, memories, reminders, now

def payload(scope, action='delete', **values):
    return {'self_id': scope.self_id, 'conversation_kind': scope.conversation_kind, 'chat_id': scope.chat_id,
            'action': action, 'expected_revision': 0, **({'message_ids': ['same']} if action == 'delete' else {}), **values}

def test_default_archive_delete_keeps_memory_and_reminders(tmp_path):
    archive, store, service, scopes, memories, reminders, _ = setup(tmp_path)
    result = service.operate(payload(scopes[0]))
    memory = ScopedMemories(archive, scopes[0]).get(memories[0]['memory_id'])['memory']
    assert memory['source_status'] == 'unavailable' and memory['content'] == '独立记忆正文0'
    assert store.get(scopes[0], reminders[0]['reminder_id'])['reminder']['state'] == 'scheduled'
    assert 'deleted_memory_count' not in result and 'cancelled_reminder_count' not in result

def test_selected_cleanup_is_scoped_permanent_and_clears_pending_body(tmp_path):
    archive, store, service, scopes, memories, reminders, _ = setup(tmp_path)
    repository = ScopedMemories(archive, scopes[0])
    proposal = repository.mutate('create', {'kind': 'group_rule', 'key': 'pending', 'content': '待审秘密正文', 'source_message_ids': ['same']},
                                 actor='member', current_message='same', operation_id='pending')
    unlinked = repository.mutate('create', {'kind': 'group_rule', 'key': 'keep', 'content': '其他来源记忆', 'source_message_ids': ['other']},
                                 actor='operator', operator=True, operation_id='unlinked')['memory']
    result = service.operate(payload(scopes[0], delete_memories=True, cancel_reminders=True))
    assert result['deleted_memory_count'] == result['cleared_memory_proposal_count'] == result['cancelled_reminder_count'] == 1
    assert result['sending_reminder_count'] == 0
    with pytest.raises(MemoryError):
        repository.get(memories[0]['memory_id'])
    assert repository.get(unlinked['memory_id'])['memory']['content'] == '其他来源记忆'
    assert repository.proposals()['items'][0]['state'] == 'conflicted'
    with closing(store._connect()) as connection:
        assert connection.execute('SELECT payload_json FROM memory_proposals WHERE proposal_id=?', (proposal['proposal_id'],)).fetchone()[0] == '{}'
        assert '独立记忆正文0' not in json.dumps([tuple(row) for row in connection.execute('SELECT * FROM memory_audit')], ensure_ascii=False)
    service.operate(payload(scopes[0], 'restore', backup_id=result['backup_id'], expected_revision=1))
    assert archive.get(scopes[0], 'same')['status'] == 'active'
    assert store.get(scopes[0], reminders[0]['reminder_id'])['reminder']['state'] == 'cancelled'
    with pytest.raises(MemoryError):
        repository.get(memories[0]['memory_id'])
    for scope, memory, reminder in zip(scopes[1:], memories[1:], reminders[1:]):
        assert ScopedMemories(archive, scope).get(memory['memory_id'])['memory']['state'] == 'active'
        assert store.get(scope, reminder['reminder_id'])['reminder']['state'] == 'scheduled'

def test_clear_includes_operator_records_and_does_not_cancel_claimed_send(tmp_path):
    archive, store, service, scopes, _, reminders, now = setup(tmp_path)
    scope = scopes[0]
    repository = ScopedMemories(archive, scope)
    repository.mutate('create', {'kind': 'group_rule', 'key': 'manual', 'content': '人工记忆'}, actor='operator', operator=True, operation_id='manual')
    operator = store.create(scope, actor='operator', creator_kind='operator', text='人工提醒', mentions=[], source_message_id='', operation_id='manual', time_spec={'after_seconds': 10})['reminder']
    now[0] += 10

    async def guard():
        return True

    target = ScheduledTarget(scope, None, 'policy', reminders[0]['reminder_id'], 'attempt', guard)
    assert ReminderRecorder(store, reminders[0], 'attempt').plan(target, [{'index': 0, 'kind': 'message'}])
    result = service.operate(payload(scope, 'clear', delete_memories=True, cancel_reminders=True))
    assert result['deleted_memory_count'] == 2 and result['cancelled_reminder_count'] == result['sending_reminder_count'] == 1
    assert repository.list()['items'] == []
    assert store.get(scope, operator['reminder_id'])['reminder']['state'] == 'cancelled'
    assert store.get(scope, reminders[0]['reminder_id'])['reminder']['state'] == 'sending'

def test_storage_failure_rolls_back_archive_and_long_term_cleanup(tmp_path):
    archive, store, service, scopes, memories, reminders, _ = setup(tmp_path)
    with closing(store._connect()) as connection:
        connection.execute("CREATE TRIGGER refuse_cancel BEFORE UPDATE ON group_chat_reminders BEGIN SELECT RAISE(FAIL, 'storage fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match='storage fault'):
        service.operate(payload(scopes[0], delete_memories=True, cancel_reminders=True))
    assert archive.get(scopes[0], 'same')['status'] == 'active'
    assert archive.management_state(scopes[0])['revision'] == 0
    assert ScopedMemories(archive, scopes[0]).get(memories[0]['memory_id'])['memory']['content'] == '独立记忆正文0'
    assert store.get(scopes[0], reminders[0]['reminder_id'])['reminder']['state'] == 'scheduled'

@pytest.mark.parametrize('option', ['delete_memories', 'cancel_reminders'])
def test_cleanup_flags_cannot_coerce_strings_to_destructive_true(tmp_path, option):
    archive, _, service, scopes, _, _, _ = setup(tmp_path)
    with pytest.raises(ValueError, match='布尔值'):
        service.operate(payload(scopes[0], **{option: 'false'}))
    assert archive.get(scopes[0], 'same')['status'] == 'active'

def _service(tmp_path):
    database = tmp_path / "platform.db"
    store = UserInfoStore(database)
    store.upsert(UserInfo(user_id="member", user_nickname="昵称", user_platform="future", user_session=["manual", "missing"]))
    store.upsert(UserInfo(user_id="empty", user_nickname="无对话"))
    for identity in ("manual", "owned", "group"):
        context = ContextManager(identity, db_path=str(database))
        context.add_user_message(identity)
        bind_context(context, identity, "main")
        context.close()
    with closing(sqlite3.connect(database)) as connection, connection:
        for scope, owner, session in (("group_member", "member", "owned"), ("group", "", "group"), ("group_member", "unprofiled", "owned")):
            key = "scoped:v1:" + json.dumps(["future-instance", "edictum", "test", scope, "bot", "group-id", owner])
            connection.execute("INSERT INTO context_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (key, owner, "future", "edictum", "test", session, 1, 1))
    return UserDirectoryService(database, {"id": "future-instance", "type": "future", "label": "未来平台"})

def test_readonly_missing_database_and_missing_tables(tmp_path):
    service = UserDirectoryService(tmp_path / "missing" / "platform.db", {"id": "other"})
    assert service.records() == []
    assert not service.database.parent.exists()
    service.database.parent.mkdir()
    with closing(sqlite3.connect(service.database)) as connection:
        connection.execute("CREATE TABLE other (value TEXT)")
        connection.commit()
    before = service.database.read_bytes()
    assert service.records() == []
    assert service.database.read_bytes() == before

def test_directory_ownership_keeps_empty_users_and_does_not_assign_shared_groups(tmp_path):
    service = _service(tmp_path)
    before = service.database.read_bytes()
    users = {item["user_id"]: item for item in service.records()}
    assert users["empty"]["conversations"] == []
    assert not users["unprofiled"]["has_profile"]
    member = {item["conversation_id"]: item for item in users["member"]["conversations"]}
    assert member["owned"]["routed"] and not member["owned"]["manual"]
    assert member["manual"]["manual"] and not member["manual"]["routed"]
    assert not member["missing"]["exists"]
    assert "group" not in member
    assert service.database.read_bytes() == before

def test_edit_clear_nickname_cas_and_deletion_preserve_messages_routes(tmp_path):
    service = _service(tmp_path)
    user = next(item for item in service.records() if item["user_id"] == "member")
    updated = service.mutate({"action": "update", "user_id": "member", "nickname": "", "expected_revision": user["revision"]})["user"]
    assert updated["user_nickname"] == ""
    with pytest.raises(UserDirectoryConflict):
        service.mutate({"action": "delete", "user_id": "member", "expected_revision": user["revision"]})
    deleted = service.mutate({"action": "delete", "user_id": "member", "expected_revision": updated["revision"]})["user"]
    assert not deleted["has_profile"]
    assert [item["conversation_id"] for item in deleted["conversations"]] == ["owned"]
    with closing(sqlite3.connect(service.database)) as connection:
        assert connection.execute("SELECT count(*) FROM chat_history").fetchone()[0] == 3
        assert connection.execute("SELECT count(*) FROM context_sessions").fetchone()[0] == 3

def test_associations_validate_platform_sessions_and_leave_route_intact(tmp_path):
    service = _service(tmp_path)
    user = next(item for item in service.records() if item["user_id"] == "member")
    with pytest.raises(KeyError):
        service.mutate({"action": "associate", "user_id": "member", "session_id": "ghost", "expected_revision": user["revision"]})
    assert next(item for item in service.records() if item["user_id"] == "member")["revision"] == user["revision"]
    added = service.mutate({"action": "associate", "user_id": "member", "session_id": "owned", "expected_revision": user["revision"]})["user"]
    removed = service.mutate({"action": "dissociate", "user_id": "member", "session_id": "owned", "expected_revision": added["revision"]})["user"]
    assert next(item for item in removed["conversations"] if item["conversation_id"] == "owned")["routed"]
    assert "owned" not in removed["user_session"]

def test_create_profile_and_duplicate_conflict(tmp_path):
    service = UserDirectoryService(tmp_path / "platform.db", {"id": "new", "type": "new-type"})
    data = {"action": "create", "user_id": "id", "nickname": "", "expected_revision": missing_profile_revision()}
    result = service.mutate(data)
    assert result["user"]["user_platform"] == "new-type"
    with pytest.raises(UserDirectoryConflict):
        service.mutate(data)
    with pytest.raises(ValueError):
        service.mutate({"action": "delete", "user_id": "id"})

def test_broken_association_is_visible_and_does_not_hide_other_users(tmp_path):
    service = _service(tmp_path)
    with closing(sqlite3.connect(service.database)) as connection, connection:
        connection.execute("UPDATE user_info SET user_session='invalid-json' WHERE user_id='member'")
    users = {item["user_id"]: item for item in service.records()}
    assert users["member"]["warning"]
    assert users["member"]["conversations"][0]["conversation_id"] == "owned"
    assert users["empty"]["has_profile"]
    with pytest.raises(ValueError):
        service.mutate({"action": "associate", "user_id": "member", "session_id": "manual", "expected_revision": users["member"]["revision"]})


def test_exact_catalog_query_work_does_not_grow_with_unrelated_history():
    """精确 ID 查询的 SQL 工作量不随无关会话和展示轮次线性增长"""
    from satrap.core.config.conversation_catalog import conversation_records
    from satrap.core.storage.context_catalog import CATALOG_SCHEMA, ensure_conversation_indexes
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("CREATE TABLE session_configs(session_id TEXT PRIMARY KEY, session_type_name TEXT, provider_name TEXT, session_config TEXT, last_used_at REAL);"
                                 "CREATE TABLE display_turns(conversation_id TEXT, turn_index INTEGER, created_at REAL, user_input TEXT);"
                                 "CREATE INDEX turns_identity ON display_turns(conversation_id,turn_index);"
                                 "CREATE TABLE chat_history(conversation_id TEXT); CREATE INDEX history_identity ON chat_history(conversation_id);")
        connection.execute(CATALOG_SCHEMA)
        connection.execute("CREATE TABLE context_sessions(context_key TEXT PRIMARY KEY, session_id TEXT, user_id TEXT, platform TEXT, provider_name TEXT, session_type TEXT)")
        connection.execute("CREATE TABLE context_session_history(context_key TEXT, session_id TEXT, first_used_at REAL, last_used_at REAL)")
        connection.execute("CREATE TABLE conversation_meta(conversation_id TEXT PRIMARY KEY)")
        connection.execute("CREATE TABLE conversation_data_backups(id TEXT PRIMARY KEY, conversation_id TEXT)")
        ensure_conversation_indexes(connection)
        for table, column in (("context_catalog", "session_id"), ("context_sessions", "session_id"), ("conversation_data_backups", "conversation_id")):
            plan = list(connection.execute(f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE {column}=?", ("s000000",)))
            assert all("SCAN " + table not in row[3] for row in plan)
        def add(first, last):
            connection.executemany("INSERT INTO session_configs VALUES(?, 'simple', 'session_class', '{}', 1)", [(f"s{index:06}",) for index in range(first,last)])
            connection.executemany("INSERT INTO display_turns VALUES(?, ?, 1, '问题')", [(f"s{index:06}", turn) for index in range(first,last) for turn in range(10)])
            connection.executemany("INSERT INTO chat_history VALUES(?)", [(f"s{index:06}_main",) for index in range(first,last)])
            connection.executemany("INSERT INTO context_catalog(context_id, session_id) VALUES(?,?)", [(f"s{index:06}_main", f"s{index:06}") for index in range(first,last)])
            connection.executemany("INSERT INTO context_sessions VALUES(?,?, 'user', 'test', 'session_class', 'simple')", [(f"route{index}", f"s{index:06}") for index in range(first,last)])
            connection.executemany("INSERT INTO conversation_data_backups VALUES(?,?)", [(f"backup{index}", f"s{index:06}_main") for index in range(first,last)])
            connection.executemany("INSERT INTO conversation_meta VALUES(?)", [(f"m{index:06}",) for index in range(first,last)])
            connection.executemany("INSERT INTO context_session_history VALUES(?,?,1,2)", [(f"route{index}", f"old{index:06}") for index in range(first,last)])
        def measured():
            ticks = [0]
            def progress():
                ticks[0] += 1
                return 0
            connection.set_progress_handler(progress, 1)
            try:
                rows = conversation_records(connection, requested="s000000")
            finally:
                connection.set_progress_handler(None, 0)
            assert len(rows) == 1 and rows[0]['history_count'] == 10 and rows[0]['message_count'] == 1
            return ticks[0]
        add(0, 10)
        small = measured()
        add(10, 2010)
        large = measured()
        assert large < small * 2


def test_existing_auxiliary_tables_gain_indexes_during_store_startup(tmp_path):
    """旧数据库在写入存储启动时补索引, 随后的只读精确查询不扫描辅助表"""
    from satrap.core.framework.SessionManager import SessionConfigStore
    from satrap.core.storage.context_catalog import CATALOG_SCHEMA
    database = tmp_path / "legacy.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(CATALOG_SCHEMA)
        connection.execute("CREATE TABLE context_sessions(context_key TEXT PRIMARY KEY, session_id TEXT)")
        connection.execute("CREATE TABLE conversation_data_backups(id TEXT PRIMARY KEY, conversation_id TEXT)")
    SessionConfigStore(database)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        for table, column in (("context_catalog", "session_id"), ("context_sessions", "session_id"), ("conversation_data_backups", "conversation_id")):
            plan = list(connection.execute(f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE {column}=?", ("target",)))
            assert all("SCAN " + table not in row[3] for row in plan)


@pytest.mark.parametrize("requested", ["s000000", "s000000_child_more", "missing_child_more", "m000000_child_more"])
def test_exact_and_legacy_catalog_queries_stay_bounded(requested):
    """精确命中, 旧前缀和未命中均使用键查找, 不随无关主会话数据线性增长"""
    from satrap.core.config.conversation_catalog import conversation_records
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE session_configs(session_id TEXT PRIMARY KEY)")
        connection.execute("CREATE TABLE conversation_meta(conversation_id TEXT PRIMARY KEY)")
        connection.executemany("INSERT INTO session_configs VALUES(?)", [("s000000",), ("s000000_child",)])
        connection.execute("INSERT INTO conversation_meta VALUES('m000000')")
        connection.execute("CREATE TABLE chat_history(conversation_id TEXT)")
        connection.execute("CREATE INDEX history_identity ON chat_history(conversation_id)")
        connection.executemany("INSERT INTO chat_history VALUES(?)", [("s000000_child_more",), ("m000000_child_more",)])
        def measure():
            steps = [0]
            connection.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 1)
            try:
                rows = conversation_records(connection, requested=requested)
            finally:
                connection.set_progress_handler(None, 0)
            if requested == "missing_child_more":
                assert rows == []
            else:
                expected = "s000000_child" if requested == "s000000_child_more" else requested.split("_child")[0]
                assert rows[0]["conversation_id"] == expected
            return steps[0]
        small = measure()
        connection.executemany("INSERT INTO session_configs VALUES(?)", [(f"unrelated_s{index}",) for index in range(2000)])
        connection.executemany("INSERT INTO conversation_meta VALUES(?)", [(f"unrelated_m{index}",) for index in range(2000)])
        assert measure() < small * 2


def test_restored_history_routes_have_session_index_before_user_store_starts(tmp_path):
    """归档恢复独立建立历史会话索引, 不依赖 UserInfoStore 后续启动"""
    from satrap.core.storage.database import restore_session_domain
    database = tmp_path / "restored.db"
    restore_session_domain(database, "target", {"context_session_history": [
        {"context_key": "route", "session_id": "target", "first_used_at": 1, "last_used_at": 1},
    ]})
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        plans = connection.execute("EXPLAIN QUERY PLAN SELECT * FROM context_session_history WHERE session_id=?", ("target",)).fetchall()
        assert all("SCAN context_session_history" not in row[3] for row in plans)


@pytest.mark.parametrize("config,meta,requested,expected", [
    ("abc", "abc_def", "abc_def", "abc_def"),
    ("abc_def", "abc", "abc_def", "abc_def"),
    ("a_b", "a_b_c", "a_b_c_d", "a_b_c"),
    ("a_b_c", "a_b", "a_b_c_d", "a_b_c"),
    ("a", "a_" + "b_" * 70 + "c", "a_" + "b_" * 70 + "c_d", "a_" + "b_" * 70 + "c"),
    ("a", "unrelated", "a_" + "b_" * 70 + "c", "a"),
])
def test_catalog_exact_and_longest_prefix_are_global(config, meta, requested, expected):
    """所有来源表的精确键优先于旧前缀, 最长前缀不受来源表顺序或批次影响"""
    from satrap.core.config.conversation_catalog import conversation_records
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("CREATE TABLE session_configs(session_id TEXT PRIMARY KEY);"
                                 "CREATE TABLE conversation_meta(conversation_id TEXT PRIMARY KEY);"
                                 "CREATE TABLE chat_history(conversation_id TEXT);")
        connection.execute("INSERT INTO session_configs VALUES(?)", (config,))
        connection.execute("INSERT INTO conversation_meta VALUES(?)", (meta,))
        connection.execute("INSERT INTO chat_history VALUES(?)", (requested,))
        rows = conversation_records(connection, requested=requested)
        assert [row["conversation_id"] for row in rows] == [expected]
        assert rows[0]["message_count"] == 1


def test_catalog_identifier_limit_and_prefix_memory_are_bounded():
    """拒绝超长输入且在合法长度上限内逐批分配前缀, 避免平方级峰值内存"""
    import tracemalloc
    from satrap.core.config.conversation_catalog import MAX_CONVERSATION_ID_LENGTH, conversation_records
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE session_configs(session_id TEXT PRIMARY KEY)")
        statements = []
        connection.set_trace_callback(statements.append)
        with pytest.raises(ValueError, match="conversation_id"):
            conversation_records(connection, requested="_" * (MAX_CONVERSATION_ID_LENGTH + 1))
        assert statements == []
        connection.set_trace_callback(None)
        tracemalloc.start()
        try:
            assert conversation_records(connection, requested="_" * MAX_CONVERSATION_ID_LENGTH) == []
            assert tracemalloc.get_traced_memory()[1] < 2 * 1024 * 1024
        finally:
            tracemalloc.stop()
        boundary = "x" * MAX_CONVERSATION_ID_LENGTH
        connection.execute("INSERT INTO session_configs VALUES(?)", (boundary,))
        assert conversation_records(connection, requested=boundary)[0]["conversation_id"] == boundary


@pytest.mark.parametrize("source", ["session_configs", "conversation_meta", "display_turns", "context_sessions", "context_session_history", "context_catalog"])
@pytest.mark.parametrize("requested", ["root", "root_child", "root_child_deep"])
@pytest.mark.parametrize("with_history", [False, True])
def test_exact_catalog_matches_full_directory_for_every_root_source(source, requested, with_history):
    """各类根来源在精确, 旧前缀和父会话查询中与完整目录一致, 不吞并独立子会话"""
    from satrap.core.config.conversation_catalog import conversation_records
    from satrap.core.storage.context_catalog import CATALOG_SCHEMA, ensure_conversation_indexes
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("CREATE TABLE session_configs(session_id TEXT PRIMARY KEY); INSERT INTO session_configs VALUES('root');"
                                 "CREATE TABLE conversation_meta(conversation_id TEXT PRIMARY KEY);"
                                 "CREATE TABLE display_turns(conversation_id TEXT, turn_index INTEGER, created_at REAL, user_input TEXT);"
                                 "CREATE INDEX turns_identity ON display_turns(conversation_id,turn_index);"
                                 "CREATE TABLE chat_history(conversation_id TEXT); CREATE INDEX history_identity ON chat_history(conversation_id);"
                                 "CREATE TABLE context_sessions(context_key TEXT PRIMARY KEY, session_id TEXT, user_id TEXT, platform TEXT, provider_name TEXT, session_type TEXT);"
                                 "CREATE TABLE context_session_history(context_key TEXT, session_id TEXT, first_used_at REAL, last_used_at REAL);")
        connection.execute(CATALOG_SCHEMA)
        ensure_conversation_indexes(connection)
        connection.execute("INSERT INTO context_session_history VALUES('orphan-route', 'root_child_deep', 1, 2)")
        if source == "session_configs":
            connection.execute("INSERT INTO session_configs VALUES('root_child')")
        elif source == "conversation_meta":
            connection.execute("INSERT INTO conversation_meta VALUES('root_child')")
        elif source == "display_turns":
            connection.execute("INSERT INTO display_turns VALUES('root_child', 0, 1, '子会话标题')")
        elif source in {"context_sessions", "context_session_history"}:
            current = "root_child" if source == "context_sessions" else "other"
            connection.execute("INSERT INTO context_sessions VALUES('route', ?, 'user', 'test', 'session_class', 'simple')", (current,))
            if source == "context_session_history":
                connection.execute("INSERT INTO context_session_history VALUES('route', 'root_child', 1, 2)")
        else:
            connection.execute("INSERT INTO context_catalog(context_id,session_id) VALUES('opaque-context','root_child')")
        if with_history:
            connection.executemany("INSERT INTO chat_history VALUES(?)", [("root_main",), ("root_child",), ("root_child_deep",)])
        complete = conversation_records(connection)
        expected = [row for row in complete if row["conversation_id"] == requested or requested in row["context_ids"]]
        assert conversation_records(connection, requested=requested) == expected


def test_conversation_records_uses_batch_adapter_metadata_once(monkeypatch):
    """支持批量标签的适配器按整个目录合并查询一次, 而不是按路由逐条 N+1 查询"""
    from satrap.core.config.conversation_catalog import conversation_records, filter_records
    from satrap.core.platform import PlatformAdapter

    calls: list[list[str]] = []

    class BatchAdapter(PlatformAdapter):
        display_name = "批量平台"
        conversation_catalog_fields = {"target": "群聊目标"}

        @classmethod
        def conversation_catalog_metadata(cls, connection, route):
            raise AssertionError("不应退回逐条标签查询")

        @classmethod
        def conversation_catalog_metadata_batch(cls, connection, routes):
            calls.append([route["session_id"] for route in routes])
            return [{"target": f"标签-{route['group_id']}"} for route in routes]

    monkeypatch.setitem(registry._mapping, "batch-proto", BatchAdapter)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(
            "CREATE TABLE session_configs(session_id TEXT PRIMARY KEY);"
            "CREATE TABLE context_sessions(context_key TEXT PRIMARY KEY, session_id TEXT, user_id TEXT, platform TEXT, provider_name TEXT, session_type TEXT);"
        )
        for index in range(5):
            sid = f"s-{index}"
            key = "scoped:v1:" + json.dumps(["bp", "edictum", "simple", "group", "bot", f"g-{index}", ""])
            connection.execute("INSERT INTO session_configs VALUES (?)", (sid,))
            connection.execute("INSERT INTO context_sessions VALUES (?, ?, '', 'bp', 'edictum', 'simple')", (key, sid))
        rows = conversation_records(connection, {"id": "bp", "type": "batch-proto"})
    assert len(calls) == 1
    assert sorted(calls[0]) == [f"s-{i}" for i in range(5)]
    assert len(filter_records(rows, "")) == 5
    assert [r["conversation_id"] for r in filter_records(rows, "标签-g-3")] == ["s-3"]


def test_conversation_data_catalog_cache_fingerprint_isolation_and_wal_invalidation(tmp_path, monkeypatch):
    """ConversationDataService.catalog_records 按 DB+WAL 指纹与适配器签名缓存并隔离返回对象"""
    from satrap.core.config import conversation_data as cd
    from satrap.core.platform import PlatformAdapter

    db_path = tmp_path / "wal_catalog.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE session_configs (session_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO session_configs VALUES ('alpha')")

    cd.invalidate_conversation_catalog_cache(db_path)
    calls = 0
    orig = cd.conversation_records

    def spy_records(connection, platform=None, requested=""):
        nonlocal calls
        calls += 1
        return orig(connection, platform, requested)

    monkeypatch.setattr(cd, "conversation_records", spy_records)
    svc = ConversationDataService(db_path)
    first = svc.catalog_records({"id": "qq", "type": "unknown"})
    assert calls == 1
    first[0]["title"] = "tampered"
    second = svc.catalog_records({"id": "qq", "type": "unknown"})
    assert calls == 1
    assert second[0]["title"] == "alpha"

    # WAL 模式下的原地新增写入必须让缓存立即失效
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("INSERT INTO session_configs VALUES ('beta')")
    third = svc.catalog_records({"id": "qq", "type": "unknown"})
    assert calls == 2
    assert {item["conversation_id"] for item in third} == {"alpha", "beta"}

    # 适配器签名变更也必须触发缓存未命中
    class CustomAdapter(PlatformAdapter):
        @classmethod
        def conversation_catalog_metadata(cls, connection, route):
            return {}

    monkeypatch.setitem(registry._mapping, "dynamic-proto", CustomAdapter)
    svc.catalog_records({"id": "dyn", "type": "dynamic-proto"})
    assert calls == 3
    monkeypatch.setitem(registry._mapping, "dynamic-proto", PlatformAdapter)
    svc.catalog_records({"id": "dyn", "type": "dynamic-proto"})
    assert calls == 4
