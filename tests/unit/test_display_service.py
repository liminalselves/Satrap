"""display 层 ChatPluginRegistry / ChatService 单元测试"""
from __future__ import annotations

from collections.abc import AsyncIterator
import asyncio
from pathlib import Path
import pytest
from typing import Any, cast
from types import SimpleNamespace
import copy
import json
import yaml
import threading

from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.config.model_snapshot import ModelConfigSnapshot
from satrap.core.config.session_overrides import SessionOverrideStore
from satrap.core.memory.store import MemoryStore
from satrap.edictum.plugin.config import PluginConfigManager, parse_config_schema
from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.display.recorder import DisplayRecorder, list_conversations, get_conversation_meta
from satrap.display.plugins import ChatPluginRegistry
from satrap.display.service import ChatService
from satrap.display.server import ChatHTTPServer
from satrap.display.settings import ChatSettingsStore
from satrap.edictum.plugin import load_plugin_meta
from satrap.edictum.plugin.apply import PluginApplySnapshot
from satrap.core.storage import StorageLayout
from satrap.core.memory import store as ms_mod
from satrap.core.type import LLMCallResponse, LLMCallStreamEvent, LLMConfig, EmbeddingConfig, ReRankConfig, ASRConfig


@pytest.mark.asyncio
async def test_model_error_survives_history_reload_and_fork(tmp_path, monkeypatch):
    """失败版本保留部分输出与脱敏原因, 查询和 Fork 均不丢失错误元数据"""
    from satrap.core.type import LLMErrorInfo
    from satrap.core.framework.Base.execution.errors import ModelCallError

    service = _make_service(tmp_path, monkeypatch)
    cid = await service.create_conversation()
    conv = _must_conversation(service, cid)
    info = LLMErrorInfo("rate_limit", "服务商限流", 429, "rate_limit_exceeded")

    async def fail(*args, **kwargs):
        conv.recorder.on_content("部分回答")
        raise ModelCallError(info)

    monkeypatch.setattr(conv.session, "run", fail)
    try:
        assert (await service.send(cid, "问题"))["ok"]
        await _wait_conversation_task(service, cid)
        turns = service.list_turns(cid)
        assert turns[0]["answer"] == "部分回答"
        metadata = turns[0]["response_metadata"]
        assert metadata["status"] == "failed" and metadata["error"]["status"] == 429
        assert "rate_limit_exceeded" in metadata["error_text"]
        assert metadata == turns[0]["variants"][0]["response_metadata"]
        target = DisplayRecorder(tmp_path / "copy.db", "copy")
        try:
            assert conv.recorder.copy_turns_to(target, 1) == 1
            assert target.list_turns()[0]["response_metadata"] == metadata
        finally:
            target.close()
        assert "服务商限流" not in str(conv.session.ctx.get_context())
    finally:
        await service.close()
from satrap.display import service as service_mod


def _must_conversation(service: ChatService, conversation_id: str):
    """取必须存在的会话运行时状态"""
    conv = service.get_conversation(conversation_id)
    if conv is None:
        raise AssertionError(f"会话不存在: {conversation_id}")
    return conv


async def _wait_conversation_task(service: ChatService, conversation_id: str) -> None:
    """等待会话当前任务结束 (会话与任务必须存在)"""
    task = _must_conversation(service, conversation_id).task
    if task is None:
        raise AssertionError(f"会话无进行中任务: {conversation_id}")
    await task


@pytest.mark.asyncio
async def test_chat_inbound_and_outbound_message_scope_match(tmp_path, monkeypatch):
    """同一 Chat 轮次的入站与出站消息共享 session/context/model 归属"""
    from satrap.core.telemetry import capture

    service = _make_service(tmp_path, monkeypatch)
    cid = await service.create_conversation()
    conv = _must_conversation(service, cid)
    scopes = []

    def record(scope, message_id, **kwargs):
        scopes.append((message_id, scope))

    monkeypatch.setattr(capture, "record_message", record)
    try:
        assert (await service.send(cid, "归属测试"))["ok"]
        await _wait_conversation_task(service, cid)
    finally:
        await service.close()
    inbound = next(scope for message_id, scope in scopes if message_id.startswith("input:"))
    outbound = next(scope for message_id, scope in scopes if message_id.startswith("output:"))
    assert (inbound.session_id, inbound.context_id, inbound.model_config) == (
        outbound.session_id, outbound.context_id, outbound.model_config)
    assert inbound.session_id == cid and inbound.context_id == cid and inbound.model_config == conv.model


@pytest.mark.asyncio
async def test_temperature_settings_round_snapshot_retry_restart_and_fork(tmp_path, monkeypatch):
    """温度覆盖可持久修改, 本轮固定参数, 重试与分支继承最新偏好"""
    service = _make_service(tmp_path, monkeypatch)
    server = ChatHTTPServer(service)
    config = LLMConfig(name="default", model="example", api_type="responses", temperature=None)
    configs = {"default": config, "fast": LLMConfig(name="fast", model="fast", api_type="responses", temperature=0.65)}
    monkeypatch.setattr(service._model_cfg, "get_llm_config", lambda name="default": configs[name])
    entered, release = asyncio.Event(), asyncio.Event()
    captured = []
    blocking = False

    class CapturingLLM(_FakeAsyncLLM):
        def __init__(self, cfg):
            from satrap.core.APICall.LLMCall.protocols import select_protocol
            self.temperature, self.model = cfg.temperature, cfg.model
            self.protocol = select_protocol(cfg.api_type, "https://models.test/v1")

        def set_parameters(self, **kwargs):
            for name, value in kwargs.items():
                setattr(self, name, value)

        async def stream_call(self, messages, **kwargs):
            captured.append(self.temperature)
            if blocking:
                entered.set()
                await release.wait()
                captured.append(self.temperature)
            async for event in super().stream_call(messages, **kwargs):
                yield event

    monkeypatch.setattr(service_mod, "build_llm", CapturingLLM)
    try:
        cid = await service.create_conversation()
        path = f"/api/chat/conversations/{cid}/settings"
        assert await server._route("GET", path, b"") == (200, {"temperature": None, "request_temperature": None})
        for value in (True, "0.7", -1, 3, float("nan"), float("inf")):
            assert (await server._route("PATCH", path, json.dumps({"temperature": value}).encode()))[0] == 400
        assert (await server._route("PATCH", path, b'{"unknown":1}'))[0] == 400
        assert (await server._route("PATCH", path, b'{"temperature":0}'))[1]["temperature"] == 0
        assert (await server._route("PATCH", path, b'{}'))[1]["temperature"] == 0
        conv = _must_conversation(service, cid)
        original_llm = conv.session.llm
        blocking = True
        assert (await service.send(cid, "首轮"))["ok"]
        await asyncio.wait_for(entered.wait(), 3)
        assert (await server._route("PATCH", path, b'{"temperature":0.9}'))[0] == 200
        assert conv.session.llm is original_llm and original_llm.temperature == 0
        release.set()
        await _wait_conversation_task(service, cid)
        assert captured == [0, 0]
        blocking = False
        assert (await service.retry(cid))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured[-1] == 0.9
        assert (await service.set_model(cid, "fast"))["ok"]
        assert (await service.get_generation_settings(cid))["request_temperature"] == 0.9
        assert (await service.set_model(cid, "default"))["ok"]
        assert get_conversation_meta(cid, service._display_db_path)["temperature"] == 0.9
        forked = await service.fork(cid, 1)
        assert forked["ok"]
        assert (await service.get_generation_settings(forked["conversation_id"]))["temperature"] == 0.9
        from satrap.core.storage.database import snapshot_session_domain, restore_session_domain
        import sqlite3
        snapshot = snapshot_session_domain(service._display_db_path, cid)
        target_path = tmp_path / "old-display.sqlite"
        target = DisplayRecorder(str(target_path), "bootstrap")
        target.close()
        with sqlite3.connect(target_path) as connection:
            connection.execute("ALTER TABLE conversation_meta DROP COLUMN temperature")
            connection.execute("INSERT INTO conversation_meta VALUES ('legacy', 'default', 'off', NULL, 1)")
        assert get_conversation_meta("legacy", str(target_path))["temperature"] is None
        restore_session_domain(target_path, cid, snapshot)
        assert get_conversation_meta(cid, str(target_path))["temperature"] == 0.9
        service._conversations.pop(cid)
        await service._dispose_conversation_runtime(conv)
        conv = await service._resume_conversation(cid)
        assert conv.temperature == 0.9
        with monkeypatch.context() as patch:
            patch.setattr(conv.recorder, "save_temperature", lambda value: (_ for _ in ()).throw(OSError("保存失败")))
            assert (await server._route("PATCH", path, b'{"temperature":0.1}'))[0] == 400
            assert conv.temperature == 0.9
        assert (await service.send(cid, "恢复跟随", preload_settings={"temperature": None}))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured[-1] is None and conv.temperature is None
        config.temperature = 0.25
        assert service._refresh_chat_model_runtimes("default", config)["refreshed_conversations"] >= 1
        assert (await service.send(cid, "跟随模型"))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured[-1] == 0.25
        assert (await service.send(cid, "显式覆盖", preload_settings={"temperature": 0.4}))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured[-1] == 0.4
        assert (await service.send(cid, "省略保持"))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured[-1] == 0.4
    finally:
        release.set()
        await service.close()


@pytest.mark.asyncio
async def test_chat_defaults_binding_retry_actual_model_and_cold_reselection(tmp_path, monkeypatch):
    """整体默认只影响新会话, 手动切换后的真实发送/重试及旧变体资料保持独立"""
    service = _make_service(tmp_path, monkeypatch)
    server = ChatHTTPServer(service)
    captured = []
    available = {"default", "fast"}
    monkeypatch.setattr(service._model_cfg, "list_llm_configs", lambda **kwargs: {name: {} for name in available})
    monkeypatch.setattr(service._model_cfg, "get_llm_config", lambda name="default": LLMConfig(name=name, model=f"model-{name}", api_key="test", base_url="https://example.invalid"))

    class CapturingLLM(_FakeAsyncLLM):
        def __init__(self, cfg):
            self.model = cfg.model
            self.config_name = cfg.name

        async def stream_call(self, messages, **kwargs):
            captured.append(self.config_name)
            async for item in super().stream_call(messages, **kwargs):
                yield item

    monkeypatch.setattr(service_mod, "build_llm", CapturingLLM)
    try:
        cid = await service.create_conversation()
        draft = await service.preload_conversation()
        status, initial = await server._route("GET", "/api/chat/settings", b"")
        assert status == 200 and initial["default_model"] == "default"
        payload = json.dumps({"default_model": "fast", "expected_revision": initial["revision"]}).encode()
        status, saved = await server._route("PUT", "/api/chat/settings", payload)
        assert status == 200 and saved["default_model"] == "fast"
        assert (await server._route("PUT", "/api/chat/settings", payload))[0] == 409
        invalid = json.dumps({"default_model": "missing", "expected_revision": saved["revision"]}).encode()
        assert (await server._route("PUT", "/api/chat/settings", invalid))[0] == 400
        assert _must_conversation(service, draft).model == "default"
        assert await service.preload_conversation(conversation_id=draft) == draft
        assert _must_conversation(service, draft).model == "default"
        assert _must_conversation(service, await service.create_conversation()).model == "fast"
        assert _must_conversation(service, cid).model == "default"
        assert (await service.send(cid, "原问题", expected_model="default"))["ok"]
        await _wait_conversation_task(service, cid)
        conv = _must_conversation(service, cid)
        original_run = (await service.list_runs(cid))["runs"][0]["id"]
        original_context = copy.deepcopy(conv.session.ctx.get_context())
        plugin_states = conv.plugin_states
        status, binding = await server._route("PUT", f"/api/chat/model?conversation={cid}",
            json.dumps({"model": "fast", "expected_model": "default"}).encode())
        assert status == 200 and binding["model"] == "fast"
        assert conv.session.ctx.get_context() == original_context and conv.plugin_states is plugin_states
        assert get_conversation_meta(cid, service._display_db_path)["model"] == "fast"
        assert (await service.manage_run(cid, original_run, "resume"))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured == ["default"]
        assert service.list_turns(cid)[0]["response_metadata"]["model"] == "default"
        assert not (await service.retry(cid, expected_model="default"))["ok"]
        assert (await service.retry(cid, expected_model="fast"))["ok"]
        await _wait_conversation_task(service, cid)
        assert (await service.send(cid, "新问题", expected_model="fast"))["ok"]
        await _wait_conversation_task(service, cid)
        assert captured == ["default", "fast", "fast"]
        variants = service.list_turns(cid)[0]["variants"]
        assert variants[0]["response_metadata"]["model"] == "default"
        assert variants[0]["response_metadata"]["model_id"] == "model-default"
        assert variants[1]["response_metadata"]["model"] == "fast"
        assert variants[1]["response_metadata"]["model_id"] == "model-fast"
        forked = await service.fork(cid, 1)
        assert forked["ok"]
        fork_id = forked["conversation_id"]
        assert (await service.get_model(fork_id))["model"] == "fast"
        assert service.list_turns(fork_id)[0]["variants"][0]["response_metadata"]["model"] == "fast"
        assert service.list_turns(cid)[0]["variants"][0]["response_metadata"]["model"] == "default"
        assert (await service.set_model(fork_id, "default", expected_model="fast"))["ok"]
        assert (await service.get_model(cid))["model"] == "fast"

        previous_llm, previous_config = conv.session.llm, conv.session._context_config
        with monkeypatch.context() as patch:
            patch.setattr(service_mod, "build_llm", lambda cfg: (_ for _ in ()).throw(ValueError("构造失败")))
            with pytest.raises(ValueError, match="构造失败"):
                await service.set_model(cid, "default", expected_model="fast")
        assert conv.model == "fast" and conv.session.llm is previous_llm
        apply = conv.session.apply_context_config
        def fail_apply(config):
            apply(config)
            if config.name == "default":
                raise ValueError("应用失败")
        with monkeypatch.context() as patch:
            patch.setattr(conv.session, "apply_context_config", fail_apply)
            with pytest.raises(ValueError, match="应用失败"):
                await service.set_model(cid, "default", expected_model="fast")
        assert conv.model == "fast" and conv.session.llm is previous_llm and conv.session._context_config is previous_config
        with monkeypatch.context() as patch:
            patch.setattr(conv.recorder, "save_meta", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("保存失败")))
            with pytest.raises(OSError, match="保存失败"):
                await service.set_model(cid, "default", expected_model="fast")
        assert conv.model == "fast" and conv.session.llm is previous_llm and conv.session._context_config is previous_config
        busy = asyncio.Event()
        conv.task = asyncio.create_task(busy.wait())
        assert not (await service.set_model(cid, "default"))["ok"]
        busy.set(); await conv.task
        conv.task = None

        service._conversations.pop(cid)
        await service._dispose_conversation_runtime(conv)
        assert (await service._resume_conversation(cid)).model == "fast"
        conv = service._conversations.pop(cid)
        await service._dispose_conversation_runtime(conv)
        entered, release = asyncio.Event(), asyncio.Event()
        load = service._load_conversation
        async def paused_load(*args, **kwargs):
            staged = await load(*args, **kwargs)
            entered.set()
            await release.wait()
            return staged
        with monkeypatch.context() as patch:
            patch.setattr(service, "_load_conversation", paused_load)
            switching = asyncio.create_task(service.set_model(cid, "default", expected_model="fast"))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                assert (await service.get_model(cid))["model"] == "fast"
                assert cid not in service._conversations
            finally:
                release.set()
            assert (await switching)["ok"]
        assert (await service.set_model(cid, "fast", expected_model="default"))["ok"]
        conv = service._conversations.pop(cid)
        await service._dispose_conversation_runtime(conv)
        available.remove("fast")
        assert (await service.get_model(cid)) == {"ok": True, "model": "fast", "available": False}
        with pytest.raises(ValueError, match="不可用"):
            await service._resume_conversation(cid)
        assert (await service.set_model(cid, "default", expected_model="fast"))["ok"]
        assert len(service.list_turns(cid)) == 2
        assert (await service.get_model(cid))["model"] == "default"
        assert ChatSettingsStore(tmp_path / "chat_settings.json").read()["default_model"] == "fast"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_chat_retry_rejects_incompatible_media_before_creating_variant(tmp_path, monkeypatch):
    service = _make_service(tmp_path, monkeypatch)
    try:
        cid = await service.create_conversation()
        conv = _must_conversation(service, cid)
        root = service._storage.session_uploads(service._platform_id, cid)
        root.mkdir(parents=True, exist_ok=True)
        image = root / "previous.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 24)
        conv.recorder.start_turn("图片问题", attachments=[{"url": str(image), "type": "image/png", "name": "previous.png"}])
        conv.recorder.end_turn("旧回答")
        before_turns = copy.deepcopy(service.list_turns(cid))
        before_context = copy.deepcopy(conv.session.ctx.get_context())
        result = await service.retry(cid)
        assert not result["ok"] and "输入能力" in result["error"]
        assert service.list_turns(cid) == before_turns
        assert conv.session.ctx.get_context() == before_context
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_chat_paged_history_preserves_variants_tools_and_stable_cursor(tmp_path: Path, monkeypatch: Any) -> None:
    """生产路由覆盖目录分页, 最新轮次分页, 变体按需读取及全量接口兼容"""
    import json
    from urllib.parse import urlencode
    from satrap.display.recorder import query_conversations

    service = _make_service(tmp_path, monkeypatch)
    recorder = DisplayRecorder(service._display_db_path, 'paged')
    recorder.save_meta('default')
    for index in range(123):
        recorder.start_turn(f'问题 {index}')
        recorder.on_tool_start({'name': 'example', 'arguments': {'index': index}, 'call_id': f'call-{index}'})
        recorder.on_tool_end({'name': 'example', 'success': True, 'call_id': f'call-{index}'})
        recorder.end_turn(f'回答 {index}')
    assert recorder.start_retry_variant() is not None
    recorder.end_turn('最新变体')
    recorder.close()
    server = ChatHTTPServer(service)
    try:
        status, page = await server._route('GET', '/api/chat/turns/page?conversation=paged&limit=50', b'')
        assert status == 200 and len(page['turns']) == 50 and page['has_more']
        indexes = [turn['turn_index'] for turn in page['turns']]
        last = page['turns'][-1]
        assert last['variant_count'] == 2 and len(last['variants']) == 1
        assert last['variant_indices'] == [0, 1] and last['answer'] == '最新变体'
        snapshot = service.runtime_snapshot('paged', history_limit=50)
        assert len(snapshot['turns']) == 50 and snapshot['has_more']
        assert snapshot['next_before'] == page['next_before']
        assert len(service.runtime_snapshot('paged')['turns']) == 123
        before = page['next_before']
        status, older = await server._route('GET', f'/api/chat/turns/page?conversation=paged&limit=50&before={before}', b'')
        assert status == 200 and max(turn['turn_index'] for turn in older['turns']) < min(indexes)
        assert older['turns'][0]['tool_calls'][0]['name'] == 'example'
        full = service.list_turns('paged')
        assert len(full) == 123 and len(full[-1]['variants']) == 2
        status, empty = await server._route('GET', '/api/chat/turns/page?conversation=paged&before=0', b'')
        assert status == 200 and empty['turns'] == [] and empty['has_more'] is False
        for identity in ('a', 'b', 'c'):
            item = DisplayRecorder(service._display_db_path, identity)
            item.save_meta('default')
            item.close()
        first = query_conversations(service._display_db_path, page_size=2)
        cursor = (first['items'][-1]['last_at'], first['items'][-1]['conversation_id'])
        second = query_conversations(service._display_db_path, page_size=2, before=cursor)
        assert not {row['conversation_id'] for row in first['items']} & {row['conversation_id'] for row in second['items']}
        status, exact = await server._route('GET', '/api/chat/conversations/page?' + urlencode({'conversation_id': 'paged'}), b'')
        assert status == 200 and [row['conversation_id'] for row in exact['conversations']] == ['paged']
        assert len(list_conversations(service._display_db_path)) == 4
        status, error = await server._route('GET', '/api/chat/conversations/page?' + urlencode({'cursor': json.dumps([float('nan'), 'a'])}), b'')
        assert status == 400
    finally:
        await service.close()


async def test_actual_chat_application_reports_lock_and_partial_failure(tmp_path: Path, monkeypatch: Any) -> None:
    """实际 Chat 会话等待原锁, 来源撤销时任务显示失败并保留原部分失败结果"""
    manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: manager)
    monkeypatch.setenv("SATRAP_API_TOKEN", "test-chat-application-token-at-least-thirty-two-characters")
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)
    server = ChatHTTPServer(svc, port=0)
    key = "actual-chat-operation-001"
    conv = None
    try:
        cid = await svc.create_conversation(model="default")
        conv = _must_conversation(svc, cid)
        old_handle = conv.session.list_plugins()[0]
        entry = svc._plugins.catalog.get("chat_commands")
        if entry is None:
            raise AssertionError("测试插件未加载")
        manager.save_global("chat_commands", entry.config_schema, {"about_text": "第一次快照"})
        await conv.plugin_lock.acquire()
        status, result = await server._route("POST", "/api/chat/plugins/reconcile", json.dumps({"operation_id": key, "plugin_name": "chat_commands"}).encode("utf-8"))
        assert status == 202
        for _attempt in range(100):
            status, result = await server._route("GET", f"/api/runtime-operations/{key}", b"")
            if result["instances"] and result["instances"][0]["phase"] == "waiting_lock":
                break
            await asyncio.sleep(0.01)
        assert status == 200 and result["instances"][0]["session_id"] == cid and result["instances"][0]["phase"] == "waiting_lock"
        assert conv.session.list_plugins()[0] is old_handle
        manager.save_global("chat_commands", entry.config_schema, {"about_text": "仅重试才能使用的新参数"})
        conv.plugin_lock.release()
        for _attempt in range(100):
            status, result = await server._route("GET", f"/api/runtime-operations/{key}", b"")
            if result["status"] != "running":
                break
            await asyncio.sleep(0.01)
        assert result["status"] == "failed" and result["result"]["ok"] and not result["result"]["applied"]
        assert result["instances"][0]["status"] == "failed" and result["result"]["failed"] == 1
        assert conv.session.list_plugins()[0] is old_handle
        assert "等待期间已变化" in result["result"]["sessions"][0]["error"]
        retried = await svc.reconcile_plugins(plugin_name="chat_commands")
        assert retried["applied"] and await conv.session.run("/about") == "仅重试才能使用的新参数"
    finally:
        if conv is not None and conv.plugin_lock.locked():
            conv.plugin_lock.release()
        operation = server.applications._operations.get(key)
        if operation is not None and operation.task is not None:
            await asyncio.wait_for(asyncio.shield(operation.task), 4)
        await svc.close()


@pytest.mark.asyncio
async def test_chat_data_edit_updates_live_context_without_rewriting_display(tmp_path, monkeypatch):
    service = _make_service(tmp_path, monkeypatch)
    try:
        cid = await service.create_conversation()
        await service.send(cid, "原始输入")
        await _wait_conversation_task(service, cid)
        conversation = _must_conversation(service, cid)
        context_id = conversation.session.ctx.conversation_id
        server = ChatHTTPServer(service)
        request = {"conversation_id": context_id, "layer": "context"}
        status, current = await server._route("POST", "/api/chat/conversation-data", json.dumps(request).encode("utf-8"))
        assert status == 200
        assert current["source"] == "memory"
        edited_index = next(item["index"] for item in current["items"] if item["role"] == "user")
        status, saved = await server._route("POST", "/api/chat/conversation-data", json.dumps({**request, "action": "edit", "index": edited_index, "content": "模型上下文输入", "expected_revision": current["revision"]}).encode("utf-8"))
        assert status == 200 and saved["saved"]
        assert conversation.session.ctx.get_context()[edited_index]["content"] == "模型上下文输入"
        assert conversation.recorder.list_turns()[0]["user_input"] == "原始输入"
        history_request = {"conversation_id": cid, "layer": "history"}
        _, history = await server._route("POST", "/api/chat/conversation-data", json.dumps(history_request).encode("utf-8"))
        status, _ = await server._route("POST", "/api/chat/conversation-data", json.dumps({**history_request, "action": "edit", "index": 0, "user_input": "只修改展示", "answer": "展示答案", "expected_revision": history["revision"]}).encode("utf-8"))
        assert status == 200
        assert conversation.recorder.list_turns()[0]["answer"] == "展示答案"
        assert conversation.session.ctx.get_context()[edited_index]["content"] == "模型上下文输入"
        await service.send(cid, "后续输入")
        status, refused = await server._route("POST", "/api/chat/conversation-data", json.dumps({**request, "action": "clear", "expected_revision": saved["revision"]}).encode("utf-8"))
        assert status == 409 and "进行" in refused["error"]
        status, busy_snapshot = await server._route("POST", "/api/chat/conversation-data", json.dumps(request).encode("utf-8"))
        assert status == 200 and busy_snapshot["source"] == "storage" and busy_snapshot["read_notice"]
        await _wait_conversation_task(service, cid)
        assert conversation.session.ctx.get_context()[edited_index]["content"] == "模型上下文输入"
    finally:
        await service.close()


# ---------- ChatPluginRegistry 测试 ----------


def _write_plugin(base: Path, name: str, tools: dict[str, str] | None = None) -> Path:
    """在指定目录写一个最小插件 (meta.yaml)"""
    pdir = base / name
    pdir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"name": name, "version": "0.1.0", "description": f"{name} 插件"}
    if tools:
        meta["tools"] = tools
    dumped = cast(Any, yaml).safe_dump(meta, allow_unicode=True)   # pyyaml 无完整类型声明
    (pdir / "meta.yaml").write_text(dumped if isinstance(dumped, str) else "", encoding="utf-8")
    return pdir


def test_registry_scan_enable_and_capability_persist(tmp_path: Path, monkeypatch: Any):
    """扫描默认不启用, 启用与能力开关写入 json 跨实例持久, 非法类别返回 False"""
    preset = tmp_path / "preset"
    _write_plugin(preset, "plug_a", tools={"shell": "执行命令", "read_file": "读文件"})
    monkeypatch.setattr("satrap.display.plugins.PLUGINS_PRESET_DIR", preset)
    monkeypatch.setattr("satrap.display.plugins.USER_PLUGINS_DIR", tmp_path / "user")

    state = tmp_path / "state.json"
    reg = ChatPluginRegistry(state_path=state)
    plugins = reg.scan()
    assert len(plugins) == 1
    p = plugins[0]
    assert p["name"] == "plug_a" and p["enabled"] is False   # 默认不启用
    tool_names = [t["name"] for t in p["capabilities"]["tools"]]
    assert "shell" in tool_names and "read_file" in tool_names
    assert reg.is_enabled("plug_a") is False
    reg.set_enabled("plug_a", True)
    assert reg.is_enabled("plug_a") is True and state.is_file()
    assert reg.set_capability("plug_a", "tools", "shell", False) is True
    assert reg.capability_enabled("plug_a", "tools", "shell") is False
    assert reg.capability_enabled("plug_a", "tools", "other") is True   # 默认 True
    assert reg.set_capability("plug_a", "bad_kind", "x", True) is False
    reg2 = ChatPluginRegistry(state_path=state)
    assert reg2.is_enabled("plug_a") is True


def test_registry_official_overrides_user(tmp_path: Path, monkeypatch: Any):
    """同名插件官方目录优先"""
    preset = tmp_path / "preset"
    user = tmp_path / "user"
    _write_plugin(preset, "dup")
    _write_plugin(user, "dup")
    monkeypatch.setattr("satrap.display.plugins.PLUGINS_PRESET_DIR", preset)
    monkeypatch.setattr("satrap.display.plugins.USER_PLUGINS_DIR", user)

    reg = ChatPluginRegistry(state_path=tmp_path / "state.json")
    pdir = reg.get_plugin_dir("dup")
    assert pdir is not None
    assert pdir == preset / "dup"


# ---------- ChatService 测试 ----------


class _FakeAsyncLLM(AsyncLLM):
    """流式返回固定内容的 fake LLM"""

    def __init__(self) -> None:
        self.temperature = 0.7   # 与真实兼容协议默认值一致, 恢复指纹不能依赖缺失属性

    async def call(self, messages: list[dict[str, Any]], **kw: Any) -> LLMCallResponse:
        return LLMCallResponse(type="answer", content="答复")

    async def stream_call(self, messages: list[dict[str, Any]], **kw: Any) -> AsyncIterator[LLMCallStreamEvent]:
        yield LLMCallStreamEvent(kind="thinking_delta", delta="思考中")
        yield LLMCallStreamEvent(kind="content_delta", delta="答")
        yield LLMCallStreamEvent(kind="content_delta", delta="复")
        yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(type="answer", content="答复"))

    def set_parameters(self, **kwargs: Any) -> None:
        pass


class _FakeModelConfig:
    """最小 ModelConfigManager 替身"""

    def list_llm_configs(self, mask_api_key: bool = False) -> dict[str, Any]:
        return {"default": {}, "fast": {}}

    def get_llm_config(self, name: str = "default") -> Any:
        return LLMConfig(name=name, model="m", api_key="k", base_url="https://x")


def _as_model_config(fake: Any) -> ModelConfigManager:
    """ModelConfigManager 替身类型边界: 替身实现配置查询调用面, cast 集中在此工厂"""
    return cast(ModelConfigManager, fake)


def _make_service(tmp_path: Path, monkeypatch: Any) -> ChatService:
    """构造 ChatService, build_llm 替换为 fake"""
    def _fake_build_llm(cfg: Any) -> AsyncLLM:
        return _FakeAsyncLLM()

    monkeypatch.setattr(service_mod, "build_llm", _fake_build_llm)
    reg = ChatPluginRegistry(state_path=tmp_path / "plugins.json")
    return ChatService(
        _as_model_config(_FakeModelConfig()),
        reg,
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
        workspace_roots=[tmp_path],   # 业务测试使用隔离工作区, 不探测宿主机磁盘
        settings=ChatSettingsStore(tmp_path / "chat_settings.json"),
    )


@pytest.mark.asyncio
async def test_chat_model_delete_checks_default_and_conversation_references(tmp_path: Path, monkeypatch: Any):
    """Chat 自身删除入口拒绝默认和活跃会话引用, 改绑后允许删除"""
    service = _make_service(tmp_path, monkeypatch)
    try:
        blocked_default = service.delete_model("default")
        assert blocked_default["code"] == "config_in_use"
        cid = await service.create_conversation(model="fast")
        blocked = service.delete_model("fast")
        assert blocked["code"] == "config_in_use"
        assert any(item.get("conversation_id") == cid for item in blocked["references"])
        assert (await service.set_model(cid, "default"))["ok"]
        monkeypatch.setattr(service._model_cfg, "remove_llm_config", lambda name: name == "fast", raising=False)
        assert service.delete_model("fast") == {"ok": True}
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_chat_rag_sqlite_startup_failure_is_degraded(tmp_path: Path, monkeypatch: Any):
    """RAG 启动扫描损坏时保留 Chat HTTP 服务"""
    from sqlite3 import DatabaseError

    service = _make_service(tmp_path, monkeypatch)

    async def fail_start(self, platforms):
        raise DatabaseError("database disk image is malformed")

    monkeypatch.setattr("satrap.display.server.RagJobManager.start", fail_start)
    server = ChatHTTPServer(service, host="127.0.0.1", port=0)
    await server.start()
    try:
        assert server._server is not None
        assert server._rag_jobs is None
    finally:
        await server.stop()
        await service.close()


@pytest.mark.asyncio
async def test_generated_file_chat_download_retry_fork_and_cross_conversation_rejection(tmp_path: Path, monkeypatch: Any):
    """真实沙箱与插件产物贯通 Chat、鉴权 HTTP、回复版本、分支及租约"""
    import aiohttp
    from satrap.core.server_auth import ServerAuth
    from satrap.core.storage.file_lock import FileLock
    from satrap.core.file_access.artifacts import artifact_lease
    from support.group_models import Script, AsyncModel
    configs = PluginConfigManager(tmp_path / "plugin-config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: configs)
    from satrap.edictum import simple_session as ss_mod
    monkeypatch.setattr(ss_mod, "PluginConfigManager", lambda: configs)
    service = _make_service(tmp_path, monkeypatch)
    script = Script([
        LLMCallResponse("tools_call", "", tool_calls=[{"id": "write", "name": "code_sandbox", "arguments": {
            "operation": "run", "code": "with open('report.csv', 'w', encoding='utf-8') as f:\n    f.write('项目,数量\\n中文,42\\n')"}}]),
        LLMCallResponse("tools_call", "", tool_calls=[{"id": "file", "name": "send_file", "arguments": {"path": "report.csv", "name": "报告.csv"}}]),
        LLMCallResponse("message", "文件已准备好"), LLMCallResponse("message", "重试版本没有文件"),
    ])
    monkeypatch.setattr(service_mod, "build_llm", lambda cfg: AsyncModel(script))
    assert (await service.set_plugin_enabled("base_take", True))["ok"]
    cid = await service.create_conversation()
    token = "file-download-test-token-with-at-least-32-characters"
    server = ChatHTTPServer(service, host="127.0.0.1", port=0)
    server.auth = ServerAuth.create("127.0.0.1", 0, token=token)
    await server.start()
    port = cast(Any, server._server).sockets[0].getsockname()[1]
    try:
        assert (await service.send(cid, "生成报告并发送"))["ok"]
        await _wait_conversation_task(service, cid)
        turns = service.list_turns(cid)
        assert turns[0]["answer"] == "文件已准备好"
        assert len(turns[0]["output_files"]) == 1, script.requests[-1][0]
        file = turns[0]["output_files"][0]
        root = service._storage.session_artifacts(service._platform_id, cid)
        original = _must_conversation(service, cid).session
        from satrap.core.plugin_interop.environment import environment_snapshot
        generated = cast(Path, environment_snapshot(original).sandbox_root) / "report.csv"
        expected = generated.read_bytes()
        generated.unlink()
        url = f"http://127.0.0.1:{port}/api/chat/files/{cid}/{file['file_id']}"
        async with aiohttp.ClientSession() as anonymous:
            async with anonymous.get(url) as response:
                assert response.status == 401
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as browser:
            async with browser.post(f"http://127.0.0.1:{port}/auth/session", headers={"Authorization": f"Bearer {token}"}) as response:
                assert response.status == 200
                await response.read()
            async with browser.get(url) as response:
                assert response.status == 200 and await response.read() == expected
        async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"}) as client:
            async with client.get(url) as response:
                assert response.status == 200 and await response.read() == expected
                assert response.headers["Content-Type"] == "application/octet-stream"
                assert response.headers["Content-Disposition"].startswith("attachment;")
            async with client.get(url.replace(cid, "other-conversation")) as response:
                assert response.status == 404
            with artifact_lease(root):
                with pytest.raises(TimeoutError):
                    with FileLock(root.parent.parent.parent / "locks" / (root.parent.name + ".lock"), timeout=.02):
                        pass
            assert (await service.retry(cid))["ok"]
            await _wait_conversation_task(service, cid)
            turns = service.list_turns(cid)
            assert turns[0]["output_files"] == []
            assert turns[0]["variants"][0]["output_files"] == [file]
            assert (await service.select_variant(cid, 0, 0))["ok"]
            forked = await service.fork(cid, 1)
            assert forked["ok"]
            fork_id = forked["conversation_id"]
            assert service.list_turns(fork_id)[0]["output_files"] == [file]
            deleted = await service.delete_conversation(cid)
            fork_url = f"http://127.0.0.1:{port}/api/chat/files/{fork_id}/{file['file_id']}"
            async with client.get(fork_url) as response:
                assert response.status == 200 and await response.read() == expected
            async with client.get(url) as response:
                assert response.status == 404
            from satrap.core.storage.maintenance import StorageMaintenanceService
            restored = StorageMaintenanceService(service._storage).restore_archive(service._platform_id, deleted["archive_id"], database_path=service._display_db_path)
            assert restored["ok"]
            await service.close()
            resumed = _make_service(tmp_path, monkeypatch)
            server.service = resumed
            try:
                async with client.get(url) as response:
                    assert response.status == 200 and await response.read() == expected
                assert resumed.list_turns(cid)[0]["output_files"] == [file]
                cached = resumed._storage.session_artifacts(resumed._platform_id, cid) / file["file_id"]
                cached.write_bytes(b"tampered")
                async with client.get(url) as response:
                    assert response.status == 404
            finally:
                await resumed.close()
    finally:
        await server.stop()
        await service.close()


@pytest.mark.asyncio
async def test_command_history_setting_survives_preload_restart_and_fork(tmp_path, monkeypatch):
    """Chat 初始开关在首条命令前生效, 重启和分支继承, HTTP 拒绝非布尔值"""
    service = _make_service(tmp_path, monkeypatch)
    server = ChatHTTPServer(service)
    cid = await service.preload_conversation()
    result = await service.send(cid, "/help", preload_settings={"command_history_enabled": True})
    assert result["ok"] is True
    await _wait_conversation_task(service, cid)
    session = _must_conversation(service, cid).session
    assert session.ctx.get_context()[0] == {"role": "user", "content": "/help"}
    fork = await service.fork(cid, 1)
    assert fork["ok"] is True
    assert (await service.get_command_history(fork["conversation_id"]))["command_history_enabled"] is True
    status, _ = await server._route("PUT", f"/api/chat/command-history?conversation={cid}", b'{"command_history_enabled":"false"}')
    assert status == 400
    await service.close()
    resumed = _make_service(tmp_path, monkeypatch)
    try:
        assert (await resumed.get_command_history(cid))["command_history_enabled"] is True
        assert (await resumed.set_command_history(cid, False))["ok"] is True
        assert (await resumed.get_command_history(cid))["command_history_enabled"] is False
        excluded = await resumed.create_conversation()
        for text in ("/help", "/help", "分支之后的问题一", "分支之后的问题二"):
            assert (await resumed.send(excluded, text))["ok"] is True
            await _wait_conversation_task(resumed, excluded)
        empty_fork = await resumed.fork(excluded, 1)
        assert empty_fork["ok"] is True
        assert _must_conversation(resumed, empty_fork["conversation_id"]).session.ctx.get_context() == []
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_default_agent_prompt_preload_isolation_restart_and_fork(tmp_path, monkeypatch):
    """内置提示在首次调用前生效, 持久化和分支继承且不影响其他会话"""
    from satrap.core.utils.context.request import BASE_AGENT_PROMPT
    service = _make_service(tmp_path, monkeypatch)
    server = ChatHTTPServer(service)
    cid = await service.preload_conversation(default_agent_prompt_enabled=True)
    assert (await service.get_default_agent_prompt(cid))["default_agent_prompt_enabled"] is True
    assert (await service.send(cid, "测试"))["ok"] is True
    await _wait_conversation_task(service, cid)
    assert _must_conversation(service, cid).session._wf.default_agent_prompt_enabled is True
    assert BASE_AGENT_PROMPT not in str(_must_conversation(service, cid).session.ctx.get_context())
    other = await service.create_conversation()
    assert (await service.get_default_agent_prompt(other))["default_agent_prompt_enabled"] is False
    fork = await service.fork(cid, 1)
    assert fork["ok"]
    fork_id = fork["conversation_id"]
    assert (await service.get_default_agent_prompt(fork_id))["default_agent_prompt_enabled"] is True
    status, _ = await server._route("PUT", f"/api/chat/default-agent-prompt?conversation={cid}",
                                    b'{"default_agent_prompt_enabled":"false"}')
    assert status == 400
    await service.close()
    resumed = _make_service(tmp_path, monkeypatch)
    try:
        assert (await resumed.get_default_agent_prompt(cid))["default_agent_prompt_enabled"] is True
        assert (await resumed.get_default_agent_prompt(fork_id))["default_agent_prompt_enabled"] is True
        status, body = await ChatHTTPServer(resumed)._route(
            "PUT", f"/api/chat/default-agent-prompt?conversation={fork_id}", b'{"default_agent_prompt_enabled":false}',
        )
        assert status == 200 and body["default_agent_prompt_enabled"] is False
        assert (await resumed.get_default_agent_prompt(cid))["default_agent_prompt_enabled"] is True
    finally:
        await resumed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_limit", [0, 3])
async def test_max_iterations_setting_survives_preload_restart_fork_and_clear(tmp_path, monkeypatch, initial_limit):
    """Chat 默认不限迭代, 首次发送支持零与正数, 会话覆盖可恢复与清除"""
    service = _make_service(tmp_path, monkeypatch)
    server = ChatHTTPServer(service)
    cid = await service.preload_conversation()
    assert (await service.get_max_iterations(cid))["max_iterations"] == 0
    result = await service.send(cid, "hi", preload_settings={"max_iterations": initial_limit})
    assert result["ok"] is True
    await _wait_conversation_task(service, cid)
    session = _must_conversation(service, cid).session
    assert session.default_max_iterations == initial_limit and session.configured_max_iterations == 0
    assert (await service.get_max_iterations(cid))["max_iterations"] == initial_limit
    assert (await service.set_max_iterations(cid, 5))["max_iterations"] == 5
    fork = await service.fork(cid, 1)
    assert fork["ok"] is True
    assert (await service.get_max_iterations(fork["conversation_id"]))["max_iterations"] == 5
    endpoint = f"/api/chat/max-iterations?conversation={cid}"
    for invalid in (b'"5"', b'-1', b'false'):
        status, _ = await server._route("PUT", endpoint, b'{"max_iterations":' + invalid + b'}')
        assert status == 400
    status, body = await server._route("PUT", endpoint, b'{"max_iterations":0}')
    assert status == 200 and body["max_iterations"] == 0
    await service.close()
    resumed = _make_service(tmp_path, monkeypatch)
    try:
        assert (await resumed.get_max_iterations(cid))["max_iterations"] == 0
        fork_id = fork["conversation_id"]
        assert (await resumed.get_max_iterations(fork_id))["max_iterations"] == 5
        assert (await resumed.set_max_iterations(fork_id, None))["max_iterations"] == 0
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_chat_run_pagination_preserves_python_all_results(tmp_path, monkeypatch):
    """HTTP 使用分页, Python 无参接口仍返回全部摘要"""
    from satrap.edictum.simple_session.recovery import store_for_session

    service = _make_service(tmp_path, monkeypatch)
    try:
        cid = await service.create_conversation()
        session = _must_conversation(service, cid).session
        store = store_for_session(session)
        for _ in range(23):
            run = store.create({}, "c", "f")
            store.update(run, status="completed")
        store.create({}, "c", "f")
        assert len(await session.list_runs()) == 24
        server = ChatHTTPServer(service)
        status, first = await server._route("GET", f"/api/chat/runs?conversation={cid}", b"")
        assert status == 200 and len(first["runs"]) == 20 and first["next_cursor"]
        status, second = await server._route("GET", f"/api/chat/runs?conversation={cid}&cursor={first['next_cursor']}", b"")
        assert status == 200 and len(second["runs"]) == 4 and second["next_cursor"] is None
        assert not ({row["id"] for row in first["runs"]} & {row["id"] for row in second["runs"]})
        status, pending = await server._route("GET", f"/api/chat/runs?conversation={cid}&unfinished=true", b"")
        assert status == 200 and len(pending["runs"]) == 1
        for query in ("limit=101", "limit=bad", "cursor=invalid"):
            status, _ = await server._route("GET", f"/api/chat/runs?conversation={cid}&{query}", b"")
            assert status == 400
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_chat_resume_after_service_restart_then_retry_and_fork(tmp_path, monkeypatch):
    """续跑保持原轮次, retry 创建新执行, fork 不继承旧任务执行权"""
    requests = []

    class RecoveringModel(_FakeAsyncLLM):
        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            response = False if len(requests) == 1 else LLMCallResponse("answer", f"回答{len(requests)}")
            yield LLMCallStreamEvent(kind="done", response=response)

    svc = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda cfg: RecoveringModel())
    cid = await svc.create_conversation(model="default")
    await svc.send(cid, "问题")
    await _wait_conversation_task(svc, cid)
    runs = (await svc.list_runs(cid))["runs"]
    assert runs[0]["status"] == "failed"
    run_id = runs[0]["id"]
    await svc.close()

    resumed = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda cfg: RecoveringModel())
    try:
        result = await resumed.manage_run(cid, run_id, "resume")
        assert result["ok"], result
        await _wait_conversation_task(resumed, cid)
        assert requests[0] == requests[1]
        turns = resumed.list_turns(cid)
        assert len(turns) == 1
        assert turns[0]["answer"] == "回答2"
        assert turns[0]["variant_count"] == 1
        assert (await resumed.list_runs(cid))["runs"][0]["status"] == "completed"

        result = await resumed.retry(cid)
        assert result["ok"], result
        await _wait_conversation_task(resumed, cid)
        assert len((await resumed.list_runs(cid))["runs"]) == 2
        assert resumed.list_turns(cid)[0]["variant_count"] == 2
        forked = await resumed.fork(cid, 1)
        assert forked["ok"]
        assert (await resumed.list_runs(forked["conversation_id"]))["runs"] == []
        denied = await resumed.manage_run(forked["conversation_id"], run_id, "resume")
        assert denied["ok"] is False
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_chat_override_api_defers_busy_session_and_fork_inherits_parameters(tmp_path, monkeypatch):
    """Chat HTTP 入口验证覆盖版本, 执行中延后应用, 分支继承独立覆盖"""
    svc = _make_service(tmp_path, monkeypatch)
    manager = ModelConfigManager(tmp_path / "models.json")
    manager.set_llm_config(LLMConfig(model="test", api_key="secret-test-key"), "default")
    svc._model_cfg = manager
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: PluginConfigManager(tmp_path / "plugin-config"))
    monkeypatch.setattr("satrap.edictum.plugin.settings.PluginConfigManager", lambda: PluginConfigManager(tmp_path / "plugin-config"))
    cid = await svc.create_conversation()
    conv = svc.get_conversation(cid)
    assert conv is not None
    server = ChatHTTPServer(svc)
    url = f"/api/chat/session-plugin-config?conversation_id={cid}&plugin=rag"
    try:
        status, result = await server._route("GET", url, b"")
        assert status == 200 and result["revision"] == 0
        assert "secret-test-key" not in json.dumps(result)
        conv.task = asyncio.create_task(asyncio.sleep(30))
        status, result = await server._route("PUT", url, json.dumps({"overrides": {"top_k": 2}, "expected_revision": 0}).encode())
        assert status == 200 and result["runtime"]["status"] == "next_turn"
        status, _ = await server._route("PUT", url, b'{"overrides":{},"expected_revision":0}')
        assert status == 409
        conv.task.cancel()
        await asyncio.gather(conv.task, return_exceptions=True)
        result = await svc.fork(cid, 0)
        copied = svc.session_plugin_config(result["conversation_id"], "rag")
        assert copied["overrides"] == {"top_k": 2}
        assert not svc._storage.session_root("chat", result["conversation_id"]).exists()
        store = SessionOverrideStore(svc._storage.platform_db("chat"))
        store.replace(result["conversation_id"], "plugins.rag", {"top_k": 3}, expected_revision=copied["revision"])
        assert store.read(cid, "plugins.rag")["overrides"] == {"top_k": 2}
    finally:
        if conv.task is not None:
            conv.task.cancel()
            await asyncio.gather(conv.task, return_exceptions=True)
        await svc.close()


@pytest.mark.asyncio
async def test_chat_friend_instance_tools_api_preserves_revision_and_restores_inheritance(tmp_path, monkeypatch):
    """Chat 复用同一好友工具覆盖协议, 不允许旧版本覆盖新配置"""
    svc = _make_service(tmp_path, monkeypatch)
    models = ModelConfigManager(tmp_path / "models.json")
    models.set_llm_config(LLMConfig(model="test", api_key="secret-test-key"), "default")
    svc._model_cfg = models
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: PluginConfigManager(tmp_path / "plugin-config"))
    monkeypatch.setattr("satrap.display.plugins.PluginConfigManager", lambda: PluginConfigManager(tmp_path / "plugin-config"))
    monkeypatch.setattr("satrap.edictum.plugin.settings.PluginConfigManager", lambda: PluginConfigManager(tmp_path / "plugin-config"))
    cid = await svc.create_conversation()
    server = ChatHTTPServer(svc)
    url = f"/api/chat/session-plugin-config?conversation_id={cid}&plugin=friend_manager"
    try:
        status, initial = await server._route("GET", url, b"")
        assert status == 200 and len(initial["tool_descriptions"]) == 3
        payload = {"overrides": {}, "expected_revision": initial["revision"],
                   "tool_overrides": {"friend_manager_send_request": False}, "expected_tool_revision": initial["tool_revision"]}
        status, saved = await server._route("PUT", url, json.dumps(payload).encode("utf-8"))
        assert status == 200 and not saved["tool_overrides"]["friend_manager_send_request"]
        status, _ = await server._route("PUT", url, json.dumps(payload).encode("utf-8"))
        assert status == 409
        status, reset = await server._route("PUT", url, json.dumps({"overrides": {}, "expected_revision": saved["revision"],
                                                                  "tool_overrides": {}, "expected_tool_revision": saved["tool_revision"]}).encode("utf-8"))
        assert status == 200 and reset["tool_overrides"] == {}
    finally:
        await svc.close()


@pytest.mark.parametrize("failure", ["cancel", "error"])
async def test_retry_preparation_reserves_and_restores_context(tmp_path: Path, monkeypatch: Any, failure: str):
    svc = _make_service(tmp_path, monkeypatch)
    cid = await svc.create_conversation()
    await svc.send(cid, "原问题")
    conv = svc.get_conversation(cid)
    assert conv is not None and conv.task is not None
    await conv.task
    original = copy.deepcopy(conv.session.ctx.get_context())
    entered = asyncio.Event()
    release = asyncio.Event()
    original_delete = conv.session.ctx.del_last_chat

    async def blocked_delete(n: int):
        await original_delete(n)
        entered.set()
        await release.wait()
        raise ValueError("模拟准备失败")

    monkeypatch.setattr(conv.session.ctx, "del_last_chat", blocked_delete)
    task = asyncio.create_task(svc.retry(cid))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not (await svc.retry(cid))["ok"]
        assert not (await svc.send(cid, "并发消息"))["ok"]
        assert not (await svc.select_variant(cid, 0, 0))["ok"]
        with pytest.raises(ValueError, match="正在生成"):
            await svc.delete_conversation(cid)
        if failure == "cancel":
            assert (await svc.cancel(cid))["ok"]
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            assert not (await task)["ok"]
        assert conv.session.ctx.get_context() == original
        assert cid not in svc._operations
        last_turn = conv.recorder.last_turn()
        assert last_turn is not None and last_turn["variant_count"] == 1
        monkeypatch.setattr(conv.session.ctx, "del_last_chat", original_delete)
        assert (await svc.retry(cid))["ok"]
        await conv.task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await svc.close()


async def test_concurrent_resume_publishes_only_initialized_runtime(tmp_path: Path, monkeypatch: Any):
    svc = _make_service(tmp_path, monkeypatch)
    cid = await svc.create_conversation()
    await svc.close()
    entered = asyncio.Event()
    release = asyncio.Event()
    original = svc._install_enabled_plugins
    installations = 0

    async def blocked_install(session):
        nonlocal installations
        installations += 1
        entered.set()
        await release.wait()
        return await original(session)

    monkeypatch.setattr(svc, "_install_enabled_plugins", blocked_install)
    tasks = [asyncio.create_task(svc._resume_conversation(cid)) for _ in range(2)]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert svc.get_conversation(cid) is None
        release.set()
        first, second = await asyncio.gather(*tasks)
        assert first is second and installations == 1
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await svc.close()


async def test_concurrent_preload_and_send_share_initialization(tmp_path: Path, monkeypatch: Any):
    svc = _make_service(tmp_path, monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = svc._install_enabled_plugins
    installations = 0

    async def blocked_install(session):
        nonlocal installations
        installations += 1
        entered.set()
        await release.wait()
        return await original(session)

    monkeypatch.setattr(svc, "_install_enabled_plugins", blocked_install)
    first = asyncio.create_task(svc.preload_conversation(conversation_id="shared"))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert svc.get_conversation("shared") is None
        second = asyncio.create_task(svc.send("shared", "hello"))
        await asyncio.sleep(0)
        assert not (await svc.send("shared", "duplicate"))["ok"]
        release.set()
        assert await first == "shared"
        assert (await second)["ok"] and installations == 1
        conv = svc.get_conversation("shared")
        assert conv is not None and conv.task is not None
        await conv.task
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        if second is not None:
            await asyncio.gather(second, return_exceptions=True)
        await svc.close()


def test_service_list_models(tmp_path: Path, monkeypatch: Any):
    svc = _make_service(tmp_path, monkeypatch)
    assert set(svc.list_models()) == {"default", "fast"}


def test_service_send_and_turns(tmp_path: Path, monkeypatch: Any):
    """send 立即返回, 后台 run 完成后 turns 落库且 WS 收到事件"""
    svc = _make_service(tmp_path, monkeypatch)

    async def _run() -> tuple[str, list[dict[str, Any]]]:
        cid = await svc.create_conversation(model="default")
        queue = svc.subscribe(cid)
        result = await svc.send(cid, "你好", think="medium")
        assert result["ok"] is True
        # 等待后台 run 完成
        conv = svc.get_conversation(cid)
        assert conv is not None and conv.task is not None
        await conv.task
        # 收集 WS 事件
        events: list[dict[str, Any]] = []
        while not queue.empty():
            events.append(queue.get_nowait())
        return cid, events

    cid, events = asyncio.run(_run())

    types = [e["type"] for e in events]
    # WS 事件: turn_start + thinking + content*2 + turn_done
    assert "turn_start" in types
    assert "thinking_delta" in types
    assert types.count("content_delta") == 2
    assert "turn_done" in types
    done = next(event for event in events if event["type"] == "turn_done")
    assert done["context_stats"]["request_count"] == 1
    assert done["context_stats"]["last_request"]["strategy"] == "sliding"

    turns = svc.list_turns(cid)
    # turns 落库
    assert len(turns) == 1
    assert turns[0]["user_input"] == "你好"
    assert turns[0]["answer"] == "答复"
    assert "思考中" in (turns[0]["thinking"] or "")
    assert turns[0]["context_stats"]["request_count"] == 1
    assert turns[0]["variants"][0]["context_stats"]["request_count"] == 1

    convs = list_conversations(str(svc._display_db_path))
    # 会话列表
    assert any(c["conversation_id"] == cid for c in convs)


async def test_service_broadcasts_subagent_completion_for_current_runtime(tmp_path: Path, monkeypatch: Any):
    """后台探索完成消息走会话实时队列, 被替换的会话不能继续发布"""
    service = _make_service(tmp_path, monkeypatch)
    try:
        cid = await service.create_conversation()
        queue = service.subscribe(cid)
        conv = _must_conversation(service, cid)
        notify = conv.session.subagent_job_notifier
        assert notify is not None
        notify("job-1", "completed")
        event = queue.get_nowait()
        assert event["type"] == "subagent_job_update"
        assert (event["conversation_id"], event["job_id"], event["status"]) == (cid, "job-1", "completed")
        assert set(event) == {"type", "conversation_id", "job_id", "status", "ts", "seq", "stream_id"}
        old = service._conversations.pop(cid)
        try:
            notify("job-2", "cancelled")
            assert queue.empty()
        finally:
            service._conversations[cid] = old
    finally:
        await service.close()


async def test_chat_steer_targets_active_variant_and_replays_its_saved_input(tmp_path: Path, monkeypatch: Any) -> None:
    """最终回答前接受的补充进入同轮, 中断恢复后重放同一份模型请求"""
    from satrap.core.type import LLMErrorInfo

    requests: list[list[dict[str, Any]]] = []
    first_entered = asyncio.Event()
    release = asyncio.Event()

    class GuidedModel(_FakeAsyncLLM):
        """首个模型回答期间留出投递窗口, 第二步模拟模型故障"""

        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            step = len(requests)
            if step == 1:
                first_entered.set()
                await release.wait()
            if step == 2:
                yield LLMCallStreamEvent(kind="error", error_info=LLMErrorInfo("model_call_failed", "暂时失败"))
            else:
                yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(type="answer", content=f"回答 {step}"))

    service = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: GuidedModel())
    cid = await service.create_conversation()
    queue = service.subscribe(cid)
    server = ChatHTTPServer(service)
    try:
        sent = await service.send(cid, "读取现有测试")
        await asyncio.wait_for(first_entered.wait(), 5)
        payload = {"conversation": cid, "expected_turn_id": sent["turn_id"], "expected_variant_index": 0,
                   "text": "先分析失败用例", "client_message_id": "steer-1"}

        async def steer(**overrides):
            """通过实际 HTTP 路由提交带轮次版本的补充消息"""
            return await server._route("POST", "/api/chat/steer", json.dumps({**payload, **overrides}).encode("utf-8"))

        assert (await steer(expected_variant_index=1))[0] == 409
        status, receipt = await steer()
        assert status == 200 and receipt["status"] == "queued"
        assert await steer() == (status, receipt)
        assert (await steer(text="另一条消息"))[0] == 409
        release.set()
        await _wait_conversation_task(service, cid)
        assert (await steer(client_message_id="late-input"))[0] == 409
        input_states = []
        while not queue.empty():
            event = queue.get_nowait()
            if event["type"] == "turn_input_update":
                input_states.append(event["status"])
        assert input_states == ["queued", "applied"]
        assert [item["content"] for item in requests[1] if item["role"] == "user"].count("先分析失败用例") == 1
        run_id = (await service.list_runs(cid))["runs"][0]["id"]
    finally:
        await service.close()

    resumed = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: GuidedModel())
    try:
        assert (await resumed.manage_run(cid, run_id, "resume"))["ok"]
        await _wait_conversation_task(resumed, cid)
        assert requests[1] == requests[2]
        turns = resumed.list_turns(cid)
        assert len(turns) == 1 and turns[0]["answer"] == "回答 3"
        assert turns[0]["turn_inputs"][0]["status"] == "applied"
        context = _must_conversation(resumed, cid).session.ctx.get_context()
        assert sum(row.get("content") == "先分析失败用例" for row in context) == 1
        assert (await resumed.retry(cid))["ok"]
        await _wait_conversation_task(resumed, cid)
        assert sum(row.get("content") == "读取现有测试" for row in requests[3]) == 1
        assert not any(row.get("content") == "先分析失败用例" for row in requests[3])
        assert (await resumed.select_variant(cid, turns[0]["turn_index"], 0))["ok"]
        branch = await resumed.fork(cid, turns[0]["turn_index"] + 1)
        assert branch["ok"]
        copied = resumed.list_turns(branch["conversation_id"])[0]["turn_inputs"]
        assert [(row["text"], row["status"]) for row in copied] == [("先分析失败用例", "applied")]
        assert (await resumed.list_runs(branch["conversation_id"]))["runs"] == []
        assert (await resumed.select_variant(cid, turns[0]["turn_index"], 1))["ok"]
        assert not any(row.get("content") == "先分析失败用例" for row in _must_conversation(resumed, cid).session.ctx.get_context())
    finally:
        await resumed.close()


async def test_chat_background_results_attach_when_busy_and_coalesce_when_idle(tmp_path: Path, monkeypatch: Any) -> None:
    """同一完成投递按会话状态消费, 重复终态与同批到达的通知合并"""
    from satrap.core.type.plugin.background import BackgroundJobNotice

    entered = asyncio.Event()
    release = asyncio.Event()
    background_entered = asyncio.Event()
    requests: list[list[dict[str, Any]]] = []

    class BackgroundModel(_FakeAsyncLLM):
        """捕获模型请求并人为延长首次用户轮次"""

        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                entered.set()
                await release.wait()
            if len(requests) == 3:
                background_entered.set()
            yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(type="answer", content="处理完成"))

    service = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: BackgroundModel())
    try:
        cid = await service.create_conversation()
        conv = _must_conversation(service, cid)
        notify = conv.session.background_job_notifier
        assert notify is not None
        await service.send(cid, "开始任务")
        await asyncio.wait_for(entered.wait(), 5)
        notify(BackgroundJobNotice("child", 1, "subagent", "completed", "child-result-marker"))
        release.set()
        await _wait_conversation_task(service, cid)
        assert len(requests) == 2 and "child-result-marker" in str(requests[1])
        assert len(service.list_turns(cid)) == 1

        shell = BackgroundJobNotice("shell", 1, "shell", "completed", "shell-result-marker")
        notify(shell)
        notify(shell)
        notify(BackgroundJobNotice("child", 2, "subagent", "completed", "child-followup-marker"))
        await asyncio.wait_for(background_entered.wait(), 5)
        await _wait_conversation_task(service, cid)
        turns = service.list_turns(cid)
        assert len(turns) == 2 and turns[1]["turn_source"] == "background"
        assert [row["kind"] for row in turns[1]["turn_inputs"]] == ["shell_result", "subagent_result"]
        assert "shell-result-marker" in str(requests[2]) and "child-followup-marker" in str(requests[2])
        assert str(requests[2]).count("shell-result-marker") == 1
        assert (await service.retry(cid))["ok"]
        await _wait_conversation_task(service, cid)
        assert str(requests[3]).count("shell-result-marker") == 1
        assert service.list_turns(cid)[1]["turn_source"] == "background"
    finally:
        await service.close()


@pytest.mark.parametrize("action", ["resume", "abort", "restart_then_abort"])
async def test_chat_background_wake_waits_for_unfinished_turn(tmp_path: Path, monkeypatch: Any, action: str) -> None:
    """后台结果不能抢先修改失败轮次的恢复基线, 恢复或放弃后仍能消费"""
    from satrap.core.type.plugin.background import BackgroundJobNotice

    entered = asyncio.Event()
    fail = asyncio.Event()
    wake_checked = asyncio.Event()
    delivered = asyncio.Event()
    requests: list[list[dict[str, Any]]] = []

    class RecoveringModel(_FakeAsyncLLM):
        """首次模型请求等通知入队后失败, 后续请求正常回答"""

        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                entered.set()
                await fail.wait()
                yield LLMCallStreamEvent(kind="done", response=False)
                return
            if "wait-for-recovery-marker" in str(messages):
                delivered.set()
            yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(type="answer", content="处理完成"))

    service = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: RecoveringModel())
    wake = service._wake_background

    async def watch_wake(conversation_id, expected):
        """暴露一次实际的后台调度结果, 避免用固定延时判断是否唤醒"""
        try:
            return await wake(conversation_id, expected)
        finally:
            wake_checked.set()

    monkeypatch.setattr(service, "_wake_background", watch_wake)
    try:
        cid = await service.create_conversation()
        notify = _must_conversation(service, cid).session.background_job_notifier
        assert notify is not None
        turn = await service.send(cid, "必须能恢复的任务")
        await asyncio.wait_for(entered.wait(), 5)
        notify(BackgroundJobNotice("child", 1, "subagent", "completed", "wait-for-recovery-marker"))
        fail.set()
        await _wait_conversation_task(service, cid)
        await asyncio.wait_for(wake_checked.wait(), 5)
        runs = (await service.list_runs(cid))["runs"]
        assert len(service.list_turns(cid)) == 1
        assert len(runs) == 1 and runs[0]["status"] == "failed"
        assert service._turn_input_store(cid).has_background()
        if action == "restart_then_abort":
            await service.close()
            service = _make_service(tmp_path, monkeypatch)
            monkeypatch.setattr(service_mod, "build_llm", lambda _: RecoveringModel())
        result = await service.manage_run(cid, runs[0]["id"], "resume" if action == "resume" else "abort")
        assert result["ok"], result
        await asyncio.wait_for(delivered.wait(), 5)
        await _wait_conversation_task(service, cid)
        turns = service.list_turns(cid)
        if action == "resume":
            assert result["turn_id"] == turn["turn_id"]
            assert requests[0] == requests[1] and len(turns) == 1
            assert turns[0]["answer"] == "处理完成"
        else:
            assert len(turns) == 2 and turns[1]["turn_source"] == "background"
        assert not service._turn_input_store(cid).has_background()
    finally:
        fail.set()
        await service.close()


async def test_chat_stop_pauses_automatic_wake_and_discards_unused_steer(tmp_path: Path, monkeypatch: Any) -> None:
    """停止后保留后台结果供下轮使用, 未送达的用户补充不进入其他轮次"""
    from satrap.core.type.plugin.background import BackgroundJobNotice

    entered = asyncio.Event()
    requests: list[list[dict[str, Any]]] = []

    class StoppableModel(_FakeAsyncLLM):
        """仅阻塞可由用户停止的第一轮"""

        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                entered.set()
                await asyncio.Event().wait()
            yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(type="answer", content="下一轮完成"))

    service = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: StoppableModel())
    try:
        cid = await service.create_conversation()
        conv = _must_conversation(service, cid)
        sent = await service.send(cid, "会被取消的任务")
        await asyncio.wait_for(entered.wait(), 5)
        assert service.steer(cid, sent["turn_id"], 0, "stop-steer", "未送出的补充")["ok"]
        assert (await service.cancel(cid))["ok"]
        notify = conv.session.background_job_notifier
        assert notify is not None
        notify(BackgroundJobNotice("after-stop", 1, "shell", "completed", "retained-result"))
        await asyncio.sleep(0)
        assert conv.task is not None and conv.task.done() and len(requests) == 1
        assert service.list_turns(cid)[0]["turn_inputs"][0]["status"] == "discarded"
        assert (await service.send(cid, "继续处理结果"))["ok"]
        await _wait_conversation_task(service, cid)
        assert len(requests) == 2 and "retained-result" in str(requests[1])
        assert "未送出的补充" not in str(requests[1])
    finally:
        await service.close()


async def test_chat_steer_waits_for_tool_batch_and_closes_at_final_request(tmp_path: Path, monkeypatch: Any) -> None:
    """补充不会打断正在执行的工具批次, 最后一条模型请求开始后拒绝迟到追加"""
    from satrap.core.utils.TCBuilder import AsyncTool

    tool_entered = asyncio.Event()
    release_tool = asyncio.Event()
    final_entered = asyncio.Event()
    release_final = asyncio.Event()
    requests: list[list[dict[str, Any]]] = []

    class BlockingTool(AsyncTool):
        """保留工具开始与完成之间的用户追加输入窗口"""

        tool_name = "blocking_probe"
        description = "等待测试完成"
        params_dict = {}

        async def execute(self) -> str:
            tool_entered.set()
            await release_tool.wait()
            return "tool-result"

    class ToolModel(_FakeAsyncLLM):
        """用一次工具调用耗尽工具预算, 随后等待最终回答"""

        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                result = LLMCallResponse(type="tools_call", content="", tool_calls=[{
                    "id": "probe", "name": "blocking_probe", "arguments": {},
                }])
            else:
                final_entered.set()
                await release_final.wait()
                result = LLMCallResponse(type="answer", content="处理完成")
            yield LLMCallStreamEvent(kind="done", response=result)

    service = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: ToolModel())
    try:
        cid = await service.create_conversation()
        conv = _must_conversation(service, cid)
        conv.session.add_tool(BlockingTool())
        conv.session.default_max_iterations = 1
        sent = await service.send(cid, "运行工具")
        await asyncio.wait_for(tool_entered.wait(), 5)
        assert service.steer(cid, sent["turn_id"], 0, "during-tool", "工具运行中追加")["status"] == "queued"
        assert len(requests) == 1
        release_tool.set()
        await asyncio.wait_for(final_entered.wait(), 5)
        assert [row["role"] for row in requests[1][-2:]] == ["tool", "user"]
        assert requests[1][-1]["content"] == "工具运行中追加"
        assert service.steer(cid, sent["turn_id"], 0, "final-late", "最终回答中追加")["code"] == "turn_conflict"
        release_final.set()
        await _wait_conversation_task(service, cid)
        assert len(service.list_turns(cid)) == 1
    finally:
        release_tool.set()
        release_final.set()
        await service.close()


@pytest.mark.parametrize(("explicit_wait", "task_count"), [(False, 1), (True, 1), (False, 32)])
async def test_chat_actual_subagent_completion_is_delivered_once(
    tmp_path: Path, monkeypatch: Any, explicit_wait: bool, task_count: int,
) -> None:
    """真实插件完成结果能唤醒空闲主轮次, 已由控制工具取走时不会再自动投递"""
    child_can_finish = asyncio.Event()
    model_received_result = asyncio.Event()
    requests: list[list[dict[str, Any]]] = []
    tasks = [f"查看配置-{number:02}" for number in range(1, task_count + 1)]

    class DelegatingModel(_FakeAsyncLLM):
        """主代理用流式入口委派, 子代理用独立普通调用执行"""

        async def call(self, messages, **kwargs):
            await child_can_finish.wait()
            if task_count > 1:
                task = next(row["content"] for row in reversed(messages) if row["role"] == "user")
                result = f"background-result-{task[-2:]}"
                return LLMCallResponse(type="answer", content=result.ljust(510 if task == tasks[0] else 480, "x"))
            return LLMCallResponse(type="answer", content="job-result-through-plugin-host")

        async def stream_call(self, messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            index = len(requests)
            response = LLMCallResponse(type="answer", content="当前轮结束")
            if index == 1:
                response = LLMCallResponse(type="tools_call", content="", tool_calls=[{
                    "id": "spawn", "name": "subagent", "arguments": {
                        "task": tasks if task_count > 1 else tasks[0], "background": True,
                    },
                }])
            elif index == 2 and explicit_wait:
                root_result = next(row["content"] for row in reversed(messages) if row["role"] == "tool")
                job_id = json.loads(root_result)["job_id"]
                child_can_finish.set()
                response = LLMCallResponse(type="tools_call", content="", tool_calls=[{
                    "id": "wait", "name": "subagent_control", "arguments": {"operation": "wait", "job_id": job_id},
                }])
            elif index == 3:
                model_received_result.set()
            yield LLMCallStreamEvent(kind="done", response=response)

    service = _make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(service_mod, "build_llm", lambda _: DelegatingModel())
    try:
        assert (await service.set_plugin_enabled("satrap_coding", True))["ok"]
        cid = await service.create_conversation()
        assert (await service.send(cid, "委派一个后台探索"))["ok"]
        if not explicit_wait:
            await _wait_conversation_task(service, cid)
            assert len(requests) == 2
            child_can_finish.set()
        await asyncio.wait_for(model_received_result.wait(), 15 if task_count > 1 else 5)
        await _wait_conversation_task(service, cid)
        if task_count > 1:
            delivered = str(requests[2])
            assert "background-result-01" in delivered and "单项摘要已截断" in delivered
            for number in range(2, task_count + 1):
                marker = f"background-result-{number:02}".ljust(480, "x")
                assert delivered.count(marker) == 1
        else:
            assert str(requests[2]).count("job-result-through-plugin-host") == 1
        turns = service.list_turns(cid)
        assert len(turns) == (1 if explicit_wait else 2)
        if explicit_wait:
            assert not service._turn_input_store(cid).has_background()
            assert "turn_inputs" not in turns[0]
        else:
            assert turns[1]["turn_source"] == "background"
            assert turns[1]["turn_inputs"][0]["kind"] == "subagent_result"
    finally:
        child_can_finish.set()
        await service.close()


def test_service_model_policy_hot_update_defers_running_conversation(tmp_path: Path, monkeypatch: Any):
    """生成中的 Chat 会话应在本轮结束后安全应用最新上下文策略"""
    manager = ModelConfigManager(storage_path=tmp_path / "models.json")
    manager.set_llm_config(
        LLMConfig(name="default", model="m", api_key="k", base_url="https://x"),
        "default",
    )
    def build_fake_llm(_config: LLMConfig) -> _FakeAsyncLLM:
        """返回测试使用的异步模型替身"""
        llm = _FakeAsyncLLM()
        llm.network_timeout = _config.network_timeout
        return llm

    monkeypatch.setattr(service_mod, "build_llm", build_fake_llm)
    svc = ChatService(
        manager,
        ChatPluginRegistry(state_path=tmp_path / "plugins.json"),
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
    )

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = svc.get_conversation(cid)
        assert conv is not None
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _slow_run(*args: Any, **kwargs: Any) -> str:
            entered.set()
            await release.wait()
            return "完成"

        monkeypatch.setattr(conv.session, "run", _slow_run)
        assert (await svc.send(cid, "开始"))["ok"] is True
        await entered.wait()
        result = svc.update_model(
            "default",
            {
                "network_timeout": 23.5,
                "context_window": 10000,
                "history_ratio": 0.6,
                "context_strategy": "summarize",
                "context_threshold": 0.75,
                "truncation_floor": 0.25,
                "summary_keep_recent_turns": 3,
            },
        )
        assert result["refreshed_conversations"] == 0
        assert result["deferred_conversations"] == 1
        assert conv.session.ctx.exceed_process == "sliding"

        release.set()
        assert conv.task is not None
        await conv.task
        assert conv.pending_model_config is None
        assert conv.session.ctx.exceed_process == "summarize"
        assert conv.session.ctx.history_budget == 6000
        assert conv.session.ctx.trigger_tokens == 4500
        assert conv.session.ctx.floor_tokens == 1500
        assert conv.session.ctx.summary_keep_recent_turns == 3
        assert conv.session.llm.network_timeout == 23.5
        assert conv.model == "default"
        assert ModelConfigManager(storage_path=tmp_path / "models.json").get_llm_config("default").network_timeout == 23.5
        assert svc.add_model({"name": "fast", "model": "model-fast", "api_key": "k", "base_url": "https://x", "network_timeout": 7.5})["ok"]
        assert manager.get_llm_config("fast").network_timeout == 7.5
        await svc.close()

    asyncio.run(_run())


def test_service_ask_user_round_trip(tmp_path: Path, monkeypatch: Any):
    """ask_user 经 WS 发出问题并由 HTTP 服务层回填回答"""
    svc = _make_service(tmp_path, monkeypatch)

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = svc.get_conversation(cid)
        assert conv is not None
        provider = conv.session.user_input_provider
        assert provider is not None
        queue = svc.subscribe(cid)

        async def _run_with_question(
            user_input: str,
            img_urls: list[str] | None = None,
            *,
            video_urls: list[str] | None = None,
            thinking: str = "off",
        ) -> str:
            answer = provider("请选择", ["继续", "取消"])
            if isinstance(answer, str):
                return answer
            return await answer

        monkeypatch.setattr(conv.session, "run", _run_with_question)
        assert (await svc.send(cid, "开始询问"))["ok"] is True
        turn_start = await asyncio.wait_for(queue.get(), timeout=1)
        assert turn_start["type"] == "turn_start"
        event = await asyncio.wait_for(queue.get(), timeout=1)
        assert event["type"] == "ask_user"
        assert event["question"] == "请选择"
        assert event["options"] == ["继续", "取消"]
        request_id = event["request_id"]

        replay_queue = svc.subscribe(cid)
        replay = svc.runtime_snapshot(cid)["pending_user_inputs"][0]
        assert replay_queue.empty()
        assert replay["request_id"] == request_id
        assert replay["options"] == ["继续", "取消"]

        assert svc.answer_user_input(cid, request_id, "1") == {"ok": True}
        assert conv.task is not None
        await asyncio.wait_for(conv.task, timeout=1)
        assert svc.answer_user_input(cid, request_id, "重复回答")["ok"] is False

        end = await asyncio.wait_for(queue.get(), timeout=1)
        assert end["type"] == "ask_user_end"
        assert end["status"] == "answered"
        done = await asyncio.wait_for(queue.get(), timeout=1)
        assert done["type"] == "turn_done"
        assert done["answer"] == "1"
        assert not conv.pending_user_inputs
        await svc.close()

    asyncio.run(_run())


def test_service_cancel_pending_ask_user(tmp_path: Path, monkeypatch: Any):
    """取消生成会结束等待中的 ask_user 请求"""
    svc = _make_service(tmp_path, monkeypatch)

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = svc.get_conversation(cid)
        assert conv is not None
        provider = conv.session.user_input_provider
        assert provider is not None

        async def _run_with_question(
            user_input: str,
            img_urls: list[str] | None = None,
            *,
            video_urls: list[str] | None = None,
            thinking: str = "off",
        ) -> str:
            answer = provider("是否取消?")
            if isinstance(answer, str):
                return answer
            return await answer

        monkeypatch.setattr(conv.session, "run", _run_with_question)
        queue = svc.subscribe(cid)
        assert (await svc.send(cid, "开始询问"))["ok"] is True
        assert (await asyncio.wait_for(queue.get(), timeout=1))["type"] == "turn_start"
        assert (await asyncio.wait_for(queue.get(), timeout=1))["type"] == "ask_user"

        assert await svc.cancel(cid) == {"ok": True}
        events = [queue.get_nowait(), queue.get_nowait()]
        assert [event["type"] for event in events] == ["ask_user_end", "turn_done"]
        assert events[0]["status"] == "cancelled"
        assert not conv.pending_user_inputs
        await svc.close()

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_initial_approval_is_applied_before_first_turn_and_survives_rebuild(tmp_path, monkeypatch):
    """首轮 HTTP 请求在任务启动前应用选择, 重建和恢复不丢模式, 后续消息不能覆盖"""
    from satrap.core.approval.state import session_approval

    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("permissions", True)
    server = ChatHTTPServer(svc)
    seen = []
    original = svc._run_turn
    async def observe(conv, *args, **kwargs):
        seen.append(session_approval(conv.session).mode)
        await original(conv, *args, **kwargs)
    monkeypatch.setattr(svc, "_run_turn", observe)
    latest = ""
    try:
        for mode in ("user", "auto", "full-access"):
            cid = await svc.preload_conversation()
            before = _must_conversation(svc, cid)
            assert session_approval(before.session).mode == "user"
            payload = {"conversation": cid, "text": "第一轮", "model": "fast", "approval_mode": mode}
            status, result = await server._route("POST", "/api/chat/send", json.dumps(payload).encode("utf-8"))
            assert status == 200 and result["ok"], result
            await _wait_conversation_task(svc, cid)
            after = _must_conversation(svc, cid)
            assert after is not before and after.persisted
            assert seen[-1] == mode
            assert (await svc.get_approval(cid))["mode"] == mode
            status, result = await server._route("POST", "/api/chat/send", json.dumps(
                {**payload, "text": "后续消息", "approval_mode": "user" if mode != "user" else "full-access"}
            ).encode("utf-8"))
            assert status == 200 and result["ok"]
            await _wait_conversation_task(svc, cid)
            assert seen[-1] == mode
            latest = cid
    finally:
        await svc.close()
    resumed = _make_service(tmp_path, monkeypatch)
    try:
        assert (await resumed.get_approval(latest))["mode"] == "full-access"
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_initial_approval_rejects_invalid_or_unavailable_modes_without_starting_turn(tmp_path, monkeypatch):
    """初始模式无效或插件不可用时拒绝首轮, 不静默降级, 未选择模式的旧客户端照常发送"""
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("permissions", False)
    server = ChatHTTPServer(svc)
    try:
        cid = await svc.preload_conversation()
        for mode in ("invalid", None, True, {"mode": "auto"}, "auto", "full-access"):
            status, result = await server._route("POST", "/api/chat/send", json.dumps(
                {"conversation": cid, "text": "不应启动", "approval_mode": mode}
            ).encode("utf-8"))
            assert status == 400 and not result["ok"], result
            conv = _must_conversation(svc, cid)
            assert not conv.persisted and conv.task is None and not conv.recorder.list_turns()
        assert not list_conversations(str(svc._display_db_path))
        result = await svc.send(cid, "未预选模式的普通对话")
        assert result["ok"]
        await _wait_conversation_task(svc, cid)
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_chat_routes_reject_invalid_think_before_starting_turn(tmp_path, monkeypatch):
    """创建/发送/重试在 HTTP 边界拒绝非法思考强度"""
    svc = _make_service(tmp_path, monkeypatch)
    server = ChatHTTPServer(svc)
    try:
        status, result = await server._route("POST", "/api/chat/conversations", json.dumps(
            {"model": "fast", "think": "extreme"}
        ).encode("utf-8"))
        assert status == 400 and "思考强度" in result["error"]
        cid = await svc.preload_conversation()
        for path, payload in (
            ("/api/chat/send", {"conversation": cid, "text": "不应启动", "think": "extreme"}),
            ("/api/chat/retry", {"conversation": cid, "think": "extreme"}),
        ):
            status, result = await server._route("POST", path, json.dumps(payload).encode("utf-8"))
            assert status == 400 and "思考强度" in result["error"]
        conv = _must_conversation(svc, cid)
        assert conv.task is None and not conv.recorder.list_turns()
    finally:
        await svc.close()


def test_service_preload_is_invisible_until_first_send(tmp_path: Path, monkeypatch: Any):
    """预加载只创建内存运行时, 首次发送时才写入会话列表"""
    svc = _make_service(tmp_path, monkeypatch)

    async def _run() -> str:
        cid = await svc.preload_conversation(model="default", think="off")
        conv = svc.get_conversation(cid)
        assert conv is not None and conv.persisted is False
        assert list_conversations(str(svc._display_db_path)) == []

        result = await svc.send(
            cid,
            "你好",
            think="high",
            preload_settings={
                "model": "default",
                "temperature": 0.3,
                "system_prompt": "测试提示词",
                "project_id": None,
            },
        )
        assert result["ok"] is True
        conv = svc.get_conversation(cid)
        assert conv is not None and conv.persisted is True
        assert conv.default_think == "high"
        assert conv.temperature == 0.3
        assert conv.system_prompt == "测试提示词"
        assert conv.task is not None
        await conv.task
        await svc.close()
        return cid

    cid = asyncio.run(_run())
    conversations = list_conversations(str(svc._display_db_path))
    assert [item["conversation_id"] for item in conversations] == [cid]
    assert conversations[0]["turn_count"] == 1


def test_service_preload_rebuilds_on_model_or_config_change(tmp_path: Path, monkeypatch: Any):
    """模型切换与同名模型参数变化都使预加载指纹失效, 并在同一 ID 下重建"""
    built: list[tuple[str | None, float | None]] = []

    class _MutableModelConfig(_FakeModelConfig):
        temperature = 0.1

        def get_llm_config(self, name: str = "default") -> LLMConfig:
            return LLMConfig(
                name=name,
                model="m",
                api_key="k",
                base_url="https://x",
                temperature=self.temperature,
            )

    def _fake_build_llm(cfg: Any) -> AsyncLLM:
        built.append((cfg.name, cfg.temperature))
        return _FakeAsyncLLM()

    model_config = _MutableModelConfig()
    monkeypatch.setattr(service_mod, "build_llm", _fake_build_llm)
    svc = ChatService(
        _as_model_config(model_config),
        ChatPluginRegistry(state_path=tmp_path / "plugins.json"),
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
    )

    async def _run() -> None:
        # 模型切换
        cid = await svc.preload_conversation(model="default")
        result = await svc.send(
            cid, "切换模型",
            preload_settings={"model": "fast", "system_prompt": "", "project_id": None},
        )
        assert result["ok"] is True
        conv = svc.get_conversation(cid)
        assert conv is not None and conv.task is not None
        await conv.task
        assert conv.model == "fast"
        meta = get_conversation_meta(cid, db_path=str(svc._display_db_path))
        assert meta is not None and meta["model"] == "fast"
        # 同名模型参数变化
        cid2 = await svc.preload_conversation(model="default")
        model_config.temperature = 0.9
        result2 = await svc.send(cid2, "参数已修改", preload_settings={"model": "default"})
        assert result2["ok"] is True
        conv2 = svc.get_conversation(cid2)
        assert conv2 is not None and conv2.task is not None
        await conv2.task
        await svc.close()

    asyncio.run(_run())
    assert [name for name, _ in built] == ["default", "fast", "default", "default"]
    assert built[0][1] == 0.1 and built[-1][1] == 0.9


def test_service_runtime_fingerprint_tracks_plugin_capability_and_config(
    tmp_path: Path,
    monkeypatch: Any,
):
    """插件能力开关和全局配置变化都应改变会话运行时指纹"""

    preset = tmp_path / "preset"
    plugin_dir = _write_plugin(preset, "plug", tools={"shell": "执行命令"})
    meta = cast(
        dict[str, Any],
        cast(Any, yaml).safe_load((plugin_dir / "meta.yaml").read_text(encoding="utf-8")),
    )
    meta["config_schema"] = {
        "mode": {"type": "string", "default": "safe", "description": "运行模式"},
    }
    dumped = cast(Any, yaml).safe_dump(meta, allow_unicode=True)
    (plugin_dir / "meta.yaml").write_text(str(dumped), encoding="utf-8")
    monkeypatch.setattr("satrap.display.plugins.PLUGINS_PRESET_DIR", preset)
    monkeypatch.setattr("satrap.display.plugins.USER_PLUGINS_DIR", tmp_path / "user")

    config_manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: config_manager)
    registry = ChatPluginRegistry(state_path=tmp_path / "plugins.json")
    registry.set_enabled("plug", True)
    svc = ChatService(
        _as_model_config(_FakeModelConfig()),
        registry,
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
    )

    first = svc._runtime_fingerprint("default", system_prompt=None, project_id=None, temperature=None)
    registry.set_capability("plug", "tools", "shell", False)
    second = svc._runtime_fingerprint("default", system_prompt=None, project_id=None, temperature=None)
    assert second != first

    schema = parse_config_schema(load_plugin_meta(plugin_dir))
    config_manager.save_global("plug", schema, {"mode": "fast"})
    third = svc._runtime_fingerprint("default", system_prompt=None, project_id=None, temperature=None)
    assert third != second


def _write_chat_commands(tmp_path: Path, monkeypatch: Any) -> None:
    """使用专属 Chat 测试插件验证命令配置和热更新"""
    root = tmp_path / "chat_plugins"
    plugin = root / "chat_commands"
    plugin.mkdir(parents=True)
    (plugin / "meta.yaml").write_text(
        "name: chat_commands\nversion: 0.1.0\napplicability:\n  session_types: [chat]\n"
        "commands:\n  about: 说明\nconfig_schema:\n  about_text:\n    type: string\n    default: ''\n",
        encoding="utf-8",
    )
    (plugin / "commands.py").write_text(
        "def build_commands(session, config=None):\n"
        "    async def about():\n        return (config or {}).get('about_text', '')\n"
        "    return {}, {'about': about}\n", encoding="utf-8",
    )
    monkeypatch.setattr("satrap.display.plugins.PLUGINS_PRESET_DIR", root)
    monkeypatch.setattr("satrap.display.plugins.USER_PLUGINS_DIR", tmp_path / "empty")


def test_chat_plugin_capability_updates_active_session(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Chat 子能力开关应通过插件命名空间即时更新活跃会话"""
    config_manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: config_manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)
    svc._plugins.set_capability("chat_commands", "commands", "about", False)

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = svc.get_conversation(cid)
        assert conv is not None
        plugin = next(item for item in conv.session.list_plugins() if item.name == "chat_commands")
        assert plugin.commands["about"] is False

        result = await svc.set_plugin_capability(
            "chat_commands",
            "commands",
            "about",
            True,
        )

        assert result["ok"] is True
        assert result["sessions"][0]["status"] == "applied"
        assert plugin.commands["about"] is True
        await svc.close()

    asyncio.run(_run())


def test_chat_plugin_config_hot_reinstalls_active_session(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Chat 插件配置保存后应通过共享协调器热重装活跃会话"""
    config_manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: config_manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = svc.get_conversation(cid)
        assert conv is not None

        result = await svc.save_plugin_config(
            "chat_commands",
            {"about_text": "Chat 热重装说明"},
        )

        assert result["ok"] is True
        assert result["applied"] is True
        assert result["sessions"][0]["plugins"][0]["action"] == "reinstall"
        assert await conv.session.run("/about") == "Chat 热重装说明"
        await svc.close()

    asyncio.run(_run())


def test_chat_plugin_reconcile_reads_global_cold_writes(tmp_path: Path, monkeypatch: Any) -> None:
    """独立管理页写入全局参数后, Chat 协调接口更新实际命令"""
    from satrap.core.config.plugin_service import PluginManagementService

    config_manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: config_manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)
    cold = PluginManagementService(svc._plugins.catalog, {}, svc._plugins, manager=config_manager)

    async def run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = _must_conversation(svc, cid)
        assert await conv.session.run("/about") == ""
        before = cold.get_config("chat_commands")
        cold.save_config("chat_commands", {"about_text": "来自管理页"}, before["revision"])
        status, result = await ChatHTTPServer(svc)._route("POST", "/api/chat/plugins/reconcile", b'{"plugin_name":"chat_commands"}')
        assert status == 200 and result["applied"]
        assert await conv.session.run("/about") == "来自管理页"
        snapshot_status, snapshot = await ChatHTTPServer(svc)._route("GET", "/api/chat/plugins/runtime", b"")
        assert snapshot_status == 200
        actual = snapshot["sessions"][0]["plugins"][0]
        assert actual["capabilities"]["loaded"]["commands"] == {"about": True}
        assert "config" not in actual
        external = ChatPluginRegistry(svc._plugins.state_path)
        external.catalog = svc._plugins.catalog
        external.set_enabled("chat_commands", False)
        await ChatHTTPServer(svc)._route("POST", "/api/chat/plugins/reconcile", b"{}")
        assert not svc.plugin_runtime_snapshot()["sessions"][0]["plugins"][0]["enabled"]
        await svc.close()

    asyncio.run(run())


def test_chat_apply_snapshot_shared_by_instances_and_keeps_unchanged_handle(tmp_path: Path, monkeypatch: Any) -> None:
    """三个真实 Chat 实例复用一次全局解析, 独立覆盖未变化时不重装"""
    manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)

    async def run() -> None:
        try:
            ids = [await svc.create_conversation(model="default") for _ in range(3)]
            convs = [_must_conversation(svc, cid) for cid in ids]
            local = convs[1].session
            store = local.plugin_override_store
            if store is None:
                raise AssertionError("测试实例缺少覆盖存储")
            store.replace(local.session_id, "plugins.chat_commands", {"about_text": "本实例覆盖"}, expected_revision=0)
            await svc.reconcile_plugins(plugin_name="chat_commands")
            handles = [conv.session.list_plugins()[0] for conv in convs]
            entry = svc._plugins.catalog.get("chat_commands")
            if entry is None:
                raise AssertionError("测试插件未加载")
            schema = entry.config_schema
            manager.save_global("chat_commands", schema, {"about_text": "新全局参数"})
            load = manager.load_global_explicit
            reads = []

            def counted(name, schema):
                """记录单次应用的正文解析次数"""
                reads.append(name)
                return load(name, schema)

            monkeypatch.setattr(manager, "load_global_explicit", counted)
            result = await svc.reconcile_plugins(plugin_name="chat_commands")
            assert result["ok"] and result["applied"] and reads == ["chat_commands"]
            assert len(result["sessions"]) == 3
            assert [await conv.session.run("/about") for conv in convs] == ["新全局参数", "本实例覆盖", "新全局参数"]
            assert convs[1].session.list_plugins()[0] is handles[1]
            assert result["sessions"][1]["plugins"] == []
            assert convs[0].session.list_plugins()[0] is not handles[0]
            assert convs[2].session.list_plugins()[0] is not handles[2]
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_chat_model_resources_share_capture_reject_stale_source_and_rollback(tmp_path: Path, monkeypatch: Any) -> None:
    """三个真实 Chat 实例共享四类模型来源, 排队变化拒绝且失败回滚旧资源"""
    globals_ = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: globals_)
    monkeypatch.setattr("satrap.edictum.plugin.settings.PluginConfigManager", lambda: globals_)
    _write_chat_commands(tmp_path, monkeypatch)
    plugin = tmp_path / "chat_plugins" / "model_probe"
    plugin.mkdir()
    (plugin / "meta.yaml").write_text(
        "name: model_probe\nversion: 0.1.0\nconfig_schema:\n"
        "  fail:\n    type: bool\n    default: false\n"
        "  llm:\n    type: llm\n    default: default\n"
        "  embed:\n    type: embed\n    default: resource\n"
        "  rerank:\n    type: rerank\n    default: resource\n"
        "  asr:\n    type: asr\n    default: resource\n", encoding="utf-8",
    )
    (plugin / "tools.py").write_text(
        "def get_tools(session, config, *, resources):\n"
        "    session._model_probe = resources\n"
        "    if config['fail']:\n        raise ValueError('model probe failed')\n"
        "    return []\n", encoding="utf-8",
    )
    svc = _make_service(tmp_path, monkeypatch)
    models = ModelConfigManager(tmp_path / "models.json")
    models.update_llm_config("default", model="old", api_key="test")
    models.set_embedding_config(EmbeddingConfig(model="embedding-old", api_key="test"), "resource")
    models.set_rerank_config(ReRankConfig(model="rerank-old", api_key="test", base_url="http://localhost:1"), "resource")
    models.set_asr_config(ASRConfig(model="asr-old", api_key="test"), "resource")
    svc._model_cfg = models
    svc._plugins.set_enabled("model_probe", True)
    writer = ModelConfigManager(models.storage_path)
    reads = []
    read = ModelConfigSnapshot.read
    captured = threading.Event()
    capture = PluginApplySnapshot.capture

    def counted(source):
        """记录实际模型文件解析, 不刷新运行期管理器"""
        reads.append(source.storage_path)
        return read(source)

    def record(*args, **kwargs):
        """通知真实来源捕获完成, 不改变快照内容"""
        snapshot = capture(*args, **kwargs)
        captured.set()
        return snapshot

    try:
        ids = [await svc.create_conversation(model="default") for _ in range(3)]
        convs = [_must_conversation(svc, cid) for cid in ids]
        sessions = [cast(Any, conv.session) for conv in convs]
        main_models = [session.llm for session in sessions]
        writer.set_embedding_config(EmbeddingConfig(model="embedding-new", api_key="test", dimensions=7), "resource")
        writer.set_rerank_config(ReRankConfig(model="rerank-new", api_key="test", base_url="http://localhost:2"), "resource")
        writer.set_asr_config(ASRConfig(model="asr-new", api_key="test"), "resource")
        monkeypatch.setattr(ModelConfigSnapshot, "read", counted)
        applied = await svc.reconcile_plugins(plugin_name="model_probe")
        assert applied["applied"] and reads == [models.storage_path]
        old_handles = [session.list_plugins()[0] for session in sessions]
        for session in sessions:
            assert {key: value[1].model for key, value in session._model_probe._configs.items()} == {
                "llm": "old", "embed": "embedding-new", "rerank": "rerank-new", "asr": "asr-new",
            }
            assert session._model_probe._clients == {} and session.plugin_model_manager is models
        assert models.get_embedding_config("resource").model == "embedding-new"
        repeated = await svc.reconcile_plugins(plugin_name="model_probe")
        assert repeated["applied"] and all(not item["plugins"] for item in repeated["sessions"])
        assert [session.list_plugins()[0] for session in sessions] == old_handles
        monkeypatch.setattr(PluginApplySnapshot, "capture", record)
        ready = asyncio.Event()
        reconcile = service_mod.reconcile_plugin_states_async

        async def observed_reconcile(*args, **kwargs):
            """其它目标进入真实安装阶段后再改写, 避免将捕获重试误当排队变化"""
            ready.set()
            return await reconcile(*args, **kwargs)

        monkeypatch.setattr(service_mod, "reconcile_plugin_states_async", observed_reconcile)
        await convs[0].plugin_lock.acquire()
        task = asyncio.create_task(svc.reconcile_plugins(plugin_name="model_probe"))
        try:
            assert await asyncio.to_thread(captured.wait, 2)
            await asyncio.wait_for(ready.wait(), 2)
            writer.set_embedding_config(EmbeddingConfig(model="embedding-latest", api_key="test", dimensions=9), "resource")
        finally:
            convs[0].plugin_lock.release()
        stale = await asyncio.wait_for(task, 2)
        assert not stale["sessions"][0]["ok"] and "等待期间已变化" in stale["sessions"][0]["error"]
        assert sessions[0].list_plugins()[0] is old_handles[0]
        entry = svc._plugins.catalog.get("model_probe")
        if entry is None:
            raise AssertionError("测试插件不存在")
        globals_.save_global("model_probe", entry.config_schema, {"fail": True})
        failed = await svc.reconcile_plugins(plugin_name="model_probe")
        assert not failed["applied"] and failed["failed"] == 3
        assert all(item["plugins"][0]["status"] == "rolled_back" for item in failed["sessions"])
        assert all(session._model_probe._configs["embed"][1].model == "embedding-new" for session in sessions)
        assert [conv.session for conv in convs] == sessions and [session.llm for session in sessions] == main_models
        assert all(session.plugin_model_manager is models for session in sessions)
        models.storage_path.write_text("broken", encoding="utf-8")
        handles = [session.list_plugins()[0] for session in sessions]
        with pytest.raises(ValueError):
            await svc.reconcile_plugins(plugin_name="model_probe")
        assert [session.list_plugins()[0] for session in sessions] == handles
        svc._plugins.set_enabled("model_probe", False)
        disabled = await svc.reconcile_plugins(plugin_name="model_probe")
        assert disabled["applied"] and all(not session.list_plugins() for session in sessions)
        assert models.storage_path.read_text(encoding="utf-8") == "broken"
    finally:
        await svc.close()


@pytest.mark.parametrize("source", ["global", "chat_state"])
def test_chat_queued_apply_rejects_changed_source_and_retries_latest(tmp_path: Path, monkeypatch: Any, source: str) -> None:
    """等待会话锁期间来源变化不应用旧快照, 显式重试再加载新参数"""
    manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)
    captured = threading.Event()
    to_thread = asyncio.to_thread

    async def prepared(func, *args, **kwargs):
        """在完整准备线程返回后通知, 不把捕获中途的可重试快照误认作最终批次"""
        result = await to_thread(func, *args, **kwargs)
        if getattr(func, "__name__", "") == "prepare":
            captured.set()
        return result

    async def run() -> None:
        try:
            cid = await svc.create_conversation(model="default")
            conv = _must_conversation(svc, cid)
            old_handle = conv.session.list_plugins()[0]
            entry = svc._plugins.catalog.get("chat_commands")
            if entry is None:
                raise AssertionError("测试插件未加载")
            schema = entry.config_schema
            manager.save_global("chat_commands", schema, {"about_text": "不应应用的旧参数"})
            monkeypatch.setattr(service_mod.asyncio, "to_thread", prepared)
            await conv.plugin_lock.acquire()
            task = asyncio.create_task(svc.reconcile_plugins(plugin_name="chat_commands"))
            try:
                assert await asyncio.to_thread(captured.wait, 2)
                if source == "global":
                    manager.save_global("chat_commands", schema, {"about_text": "最新参数"})
                else:
                    external = ChatPluginRegistry(svc._plugins.state_path)
                    external.catalog = svc._plugins.catalog
                    external.set_capability("chat_commands", "commands", "about", False)
            finally:
                conv.plugin_lock.release()
            rejected = await asyncio.wait_for(task, 2)
            assert rejected["ok"] and not rejected["applied"] and rejected["failed"] == 1
            assert "等待期间已变化" in rejected["sessions"][0]["error"]
            assert rejected["sessions"][0]["timings_ms"]["config_read_ms"] >= 0
            assert conv.session.list_plugins()[0] is old_handle
            assert await conv.session.run("/about") == ""
            result = await svc.reconcile_plugins(plugin_name="chat_commands")
            assert result["ok"] and result["applied"]
            if source == "global":
                assert await conv.session.run("/about") == "最新参数"
            else:
                assert conv.session.list_plugins()[0].commands["about"] is False
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["session", "entry", "new_conversation"])
def test_chat_application_freezes_instances_before_capture_and_rechecks_after_source(tmp_path: Path, monkeypatch: Any, change: str) -> None:
    """Chat 在捕获前固定实例, 同对象替换及来源核验期间变化均保留旧插件"""
    manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)
    captured = threading.Event()
    capture = PluginApplySnapshot.capture

    async def run() -> None:
        conv = None
        original = None
        cid = ""
        try:
            cid = await svc.create_conversation(model="default")
            conv = _must_conversation(svc, cid)
            other_id = await svc.create_conversation(model="default")
            other = _must_conversation(svc, other_id)
            original = conv.session
            handle = original.list_plugins()[0]
            other_handle = other.session.list_plugins()[0]
            entry = svc._plugins.catalog.get("chat_commands")
            if entry is None:
                raise AssertionError("测试插件未加载")
            manager.save_global("chat_commands", entry.config_schema, {"about_text": "changed"})

            def record(catalog, manager, **kwargs):
                """捕获真实来源并通知测试可替换实例"""
                snapshot = capture(catalog, manager, **kwargs)
                captured.set()
                return snapshot

            monkeypatch.setattr(PluginApplySnapshot, "capture", record)
            await conv.plugin_lock.acquire()
            task = asyncio.create_task(svc.reconcile_plugins(plugin_name="chat_commands"))
            try:
                assert await asyncio.to_thread(captured.wait, 2)
                if change == "session":
                    conv.session = other.session
                elif change == "entry":
                    svc._conversations[cid] = other
                elif change == "new_conversation":
                    await svc.create_conversation(model="default")
            finally:
                conv.plugin_lock.release()
            result = await asyncio.wait_for(task, 5)
            assert len(result["sessions"]) == 2
            item = next(item for item in result["sessions"] if item["conversation_id"] == cid)
            if change == "new_conversation":
                assert result["applied"] and item["ok"] and result["failed"] == 0
            else:
                assert not item["ok"] and item["error"] == "会话运行时已变化" and result["failed"] == 1
                assert original.list_plugins()[0] is handle
            assert other.session.list_plugins()[0] is not other_handle
        finally:
            if conv is not None and original is not None:
                conv.session = original
                svc._conversations[cid] = conv
            await svc.close()

    asyncio.run(run())


def test_chat_corrupt_state_does_not_disable_existing_runtime(tmp_path: Path, monkeypatch: Any) -> None:
    """损坏启用状态使应用明确失败, 不把空状态当成应卸载全部插件"""
    manager = PluginConfigManager(tmp_path / "plugin_config")
    monkeypatch.setattr(service_mod, "PluginConfigManager", lambda: manager)
    _write_chat_commands(tmp_path, monkeypatch)
    svc = _make_service(tmp_path, monkeypatch)
    svc._plugins.set_enabled("chat_commands", True)

    async def run() -> None:
        try:
            cid = await svc.create_conversation(model="default")
            conv = _must_conversation(svc, cid)
            old_handle = conv.session.list_plugins()[0]
            svc._plugins.state_path.write_text("broken", encoding="utf-8")
            with pytest.raises(ValueError):
                await svc.reconcile_plugins(plugin_name="chat_commands")
            assert conv.session.list_plugins()[0] is old_handle
            assert svc._plugins.is_enabled("chat_commands")
            assert await conv.session.run("/about") == ""
        finally:
            await svc.close()

    asyncio.run(run())


def test_service_preload_timeout_purges_empty_runtime(tmp_path: Path, monkeypatch: Any):
    """未发送的预加载会话超时后应释放内存并清除私有目录"""
    svc = _make_service(tmp_path, monkeypatch)
    svc._preload_ttl_seconds = 0.01

    async def _run() -> tuple[str, Path]:
        cid = await svc.preload_conversation()
        session_root = svc._storage.session_root("chat", cid)
        assert not session_root.exists()
        (session_root / "uploads").mkdir(parents=True)
        (session_root / "uploads" / "draft.txt").write_text("draft", encoding="utf-8")
        await asyncio.sleep(0.05)
        assert svc.get_conversation(cid) is None
        await svc.close()
        return cid, session_root

    cid, session_root = asyncio.run(_run())
    assert not session_root.exists()
    assert all(item["conversation_id"] != cid for item in list_conversations(str(svc._display_db_path)))


def test_service_send_concurrent_rejected(tmp_path: Path, monkeypatch: Any):
    """同一会话上一个 run 未完成时拒绝并发 send"""
    svc = _make_service(tmp_path, monkeypatch)

    async def _run() -> dict[str, Any]:
        cid = await svc.create_conversation()
        # 手动放一个未完成的 task 占位
        conv = svc.get_conversation(cid)
        assert conv is not None
        conv.task = asyncio.ensure_future(asyncio.sleep(10))
        try:
            return await svc.send(cid, "x")
        finally:
            conv.task.cancel()

    result = asyncio.run(_run())
    assert result["ok"] is False
    assert "仍在进行" in result["error"]


def test_service_send_missing_conversation(tmp_path: Path, monkeypatch: Any):
    svc = _make_service(tmp_path, monkeypatch)
    result = asyncio.run(svc.send("not-exist", "x"))
    assert result["ok"] is False
    assert "不存在" in result["error"]


def test_service_delete_conversation_cascades_data_and_trashes_files(
    tmp_path: Path,
    monkeypatch: Any,
):
    """删除 Chat 会话应清理上下文和会话记忆, 并把全部私有文件移入回收区"""

    svc = _make_service(tmp_path, monkeypatch)
    conversation_id = asyncio.run(svc.create_conversation())
    session_root = svc._storage.session_root("chat", conversation_id)
    (session_root / "sandbox").mkdir(parents=True)
    (session_root / "sandbox" / "result.txt").write_text("data", encoding="utf-8")
    memory = MemoryStore(
        db_path=svc._chat_db_path,
        scope=f"session:{conversation_id}",
    )
    memory.add("私有记忆", "仅属于当前会话")

    result = asyncio.run(svc.delete_conversation(conversation_id))

    assert result["ok"] is True
    assert not session_root.exists()
    trashed = list((svc._storage.trash_root("chat") / "sessions").iterdir())
    assert len(trashed) == 1
    assert (trashed[0] / "files" / "sandbox" / "result.txt").read_text(encoding="utf-8") == "data"
    assert (trashed[0] / "manifest.json").exists()
    assert (trashed[0] / "records.json").exists()
    assert memory.list_all() == []
    assert svc.list_turns(conversation_id) == []


def test_service_plugin_enable_no_plugins(tmp_path: Path, monkeypatch: Any):
    """无插件目录时 enable 返回不存在"""
    monkeypatch.setattr("satrap.display.plugins.PLUGINS_PRESET_DIR", tmp_path / "none1")
    monkeypatch.setattr("satrap.display.plugins.USER_PLUGINS_DIR", tmp_path / "none2")
    svc = _make_service(tmp_path, monkeypatch)
    result = asyncio.run(svc.set_plugin_enabled("ghost", True))
    assert result["ok"] is False
    assert "不存在" in result["error"]


def test_service_think_default_and_retry_override(tmp_path: Path, monkeypatch: Any):
    """send 未显式传 think 用会话默认; retry 传入 think 时按指定强度重发不回落默认"""
    recorded: list[Any] = []

    class _RecLLM(_FakeAsyncLLM):
        async def stream_call(self, messages: list[dict[str, Any]], **kw: Any) -> Any:
            recorded.append(kw.get("thinking"))
            async for ev in super().stream_call(messages, **kw):
                yield ev

    monkeypatch.setattr(service_mod, "build_llm", lambda cfg: _RecLLM())
    reg = ChatPluginRegistry(state_path=tmp_path / "plugins.json")
    svc = ChatService(
        _as_model_config(_FakeModelConfig()),
        reg,
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
    )

    async def _run() -> None:
        cid = await svc.create_conversation(model="default", think="high")
        conv = svc.get_conversation(cid)
        assert conv is not None and conv.default_think == "high"
        result = await svc.send(cid, "你好")   # 不传 think -> 用会话默认 high
        assert result["ok"] is True and conv.task is not None
        await conv.task
        meta = get_conversation_meta(cid, db_path=str(svc._display_db_path))
        assert meta is not None and meta["think"] == "high"
        # retry 显式传入 think 覆盖默认
        cid2 = await svc.create_conversation(model="default", think="off")
        conv2 = svc.get_conversation(cid2)
        assert conv2 is not None
        sent = await svc.send(cid2, "你好", think="low")
        assert sent["ok"] is True and sent["conversation_id"] == cid2
        assert sent["turn_index"] == 0 and sent["variant_index"] == 0
        assert conv2.task is not None
        await conv2.task
        retried = await svc.retry(cid2, think="high")
        assert retried["ok"] is True and conv2.task is not None
        await conv2.task
        await svc.close()

    asyncio.run(_run())
    assert recorded == ["high", "low", "high"]


def test_service_retry_preserves_variants_and_switches_context(tmp_path: Path, monkeypatch: Any):
    """Retry 保留旧回复, 新生成不携带旧回答, 左右切换同步模型上下文"""
    model_inputs: list[list[dict[str, Any]]] = []

    class _VariantLLM(_FakeAsyncLLM):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_call(
            self,
            messages: list[dict[str, Any]],
            **kw: Any,
        ) -> AsyncIterator[LLMCallStreamEvent]:
            self.calls += 1
            model_inputs.append([dict(message) for message in messages])
            answer = f"版本{self.calls}"
            yield LLMCallStreamEvent(kind="content_delta", delta=answer)
            yield LLMCallStreamEvent(
                kind="done",
                response=LLMCallResponse(type="answer", content=answer),
            )

    def build_variant_llm(_config: LLMConfig) -> _VariantLLM:
        """返回支持回复版本测试的模型替身"""
        return _VariantLLM()

    monkeypatch.setattr(service_mod, "build_llm", build_variant_llm)
    svc = ChatService(
        _as_model_config(_FakeModelConfig()),
        ChatPluginRegistry(state_path=tmp_path / "plugins.json"),
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
    )

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        conv = svc.get_conversation(cid)
        assert conv is not None
        first = await svc.send(cid, "问题")
        assert first["turn_index"] == 0
        assert conv.task is not None
        await conv.task

        retried = await svc.retry(cid)
        assert retried["turn_index"] == 0 and retried["variant_index"] == 1
        assert conv.task is not None
        await conv.task
        turns = svc.list_turns(cid)
        assert len(turns) == 1
        assert turns[0]["variant_count"] == 2 and turns[0]["active_variant"] == 1
        assert [item["answer"] for item in turns[0]["variants"]] == ["版本1", "版本2"]
        assert not any(message.get("content") == "版本1" for message in model_inputs[1])

        selected = await svc.select_variant(cid, 0, 0)
        assert selected["ok"] is True and selected["turn"]["answer"] == "版本1"
        assert conv.session.ctx.get_context()[-1]["content"] == "版本1"
        selected = await svc.select_variant(cid, 0, 1)
        assert selected["ok"] is True and selected["turn"]["answer"] == "版本2"
        assert conv.session.ctx.get_context()[-1]["content"] == "版本2"

    asyncio.run(_run())


def test_service_fork_copies_display_and_model_context(tmp_path: Path, monkeypatch: Any):
    """Fork 同时复制展示轮次和模型实际使用的上下文"""
    def build_fake_llm(_config: LLMConfig) -> _FakeAsyncLLM:
        """返回 Fork 测试使用的异步模型替身"""
        return _FakeAsyncLLM()

    monkeypatch.setattr(service_mod, "build_llm", build_fake_llm)
    svc = ChatService(
        _as_model_config(_FakeModelConfig()),
        ChatPluginRegistry(state_path=tmp_path / "plugins.json"),
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
    )

    async def _run() -> None:
        cid = await svc.create_conversation(model="default")
        source = svc.get_conversation(cid)
        assert source is not None
        await svc.send(cid, "第一问")
        assert source.task is not None
        await source.task
        await svc.send(cid, "第二问")
        assert source.task is not None
        await source.task

        result = await svc.fork(cid, 1)
        forked = svc.get_conversation(result["conversation_id"])
        assert forked is not None and result["copied_turns"] == 1
        assert len(forked.recorder.list_turns()) == 1
        context = forked.session.ctx.get_context()
        assert any(message.get("content") == "第一问" for message in context)
        assert any(message.get("content") == "答复" for message in context)
        assert not any(message.get("content") == "第二问" for message in context)

    asyncio.run(_run())


def test_service_memory_failure_propagation(tmp_path: Path, monkeypatch: Any):
    """记忆管理接口: 存储层失败必须传播为 ok=False (不再无条件假成功)"""

    monkeypatch.setattr(ms_mod, "DEFAULT_MEMORY_DB", tmp_path / "memory.db")
    svc = _make_service(tmp_path, monkeypatch)

    scope = "session:test-memory"
    result = svc.add_memory("  ", "内容", scope=scope)
    # 空标题/空内容 -> 失败传播
    assert result["ok"] is False and result["error"]

    added = svc.add_memory("标题", "内容", tags="a, b", importance=3, scope=scope)
    # 正常添加
    assert added["ok"] is True
    memory_id = added["memory"]["memory_id"]

    assert svc.update_memory("不存在的id", content="x", scope=scope)["ok"] is False
    # 更新/删除不存在的 ID -> 失败传播
    assert svc.delete_memory("不存在的id", scope=scope)["ok"] is False

    assert svc.update_memory(memory_id, content="新内容", scope=scope)["ok"] is True
    # 正常更新/删除仍成功
    assert svc.delete_memory(memory_id, scope=scope)["ok"] is True


async def test_concurrent_retry_must_reserve_conversation(tmp_path):
    recorder = DisplayRecorder(str(tmp_path / "display.db"), "audit")
    recorder.start_turn("original")
    recorder.end_turn("answer", context_messages=[{"role": "user", "content": "original"}])
    entered = asyncio.Event()
    release = asyncio.Event()
    counts = {"deletions": 0, "runs": 0}

    async def delete_turn(n):
        counts["deletions"] += 1
        entered.set()
        await release.wait()   # 固定在生产重试流程的上下文回退 await 处制造交错

    async def run_turn(*args, **kwargs):
        counts["runs"] += 1

    session = SimpleNamespace(
        _context_config=LLMConfig(name="default"),
        command_handler=SimpleNamespace(_is_cmd=lambda _: False),
        ctx=SimpleNamespace(conversation_id="audit_main", del_last_chat=delete_turn, static_message=lambda: 0, get_context=lambda: []),
    )
    conv = service_mod._Conversation("audit", cast(service_mod.AsyncSimpleSession, session), recorder, "default", default_think="off")
    service = ChatService.__new__(ChatService)
    service._model_cfg = _as_model_config(_FakeModelConfig())
    service._conversations = {"audit": conv}
    service._operations = {}
    service._broadcast = lambda conv, msg: None
    service._run_turn = run_turn
    tasks = []
    try:
        tasks.append(asyncio.create_task(service.retry("audit")))
        await asyncio.wait_for(entered.wait(), 2)
        tasks.append(asyncio.create_task(service.retry("audit")))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 2)
        await asyncio.sleep(0)
        assert counts["deletions"] == 1 and sum(bool(r["ok"]) for r in results) == 1, (
            f"counts={counts}, results={results}"
        )
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if conv.task is not None:
            await conv.task
        recorder.close()


@pytest.mark.asyncio
async def test_visual_attachments_rejected_before_turn_creation(tmp_path, monkeypatch):
    service = _make_service(tmp_path, monkeypatch)
    try:
        cid = await service.create_conversation()
        conv = service.get_conversation(cid)
        assert conv is not None
        upload = service.save_upload(cid, "image.png", b"image")
        attachment = {"name": "image.png", "url": upload["file_url"], "type": upload["file_type"]}
        rejected = await service.send(cid, "看图", attachments=[attachment])
        assert rejected["ok"] is False
        assert "未启用" in rejected["error"]
        assert conv.recorder.list_turns() == []
        assert conv.task is None
        conv.session.llm.supports_visual_input = True
        images, videos = service._attachment_media(conv, [attachment])
        assert images == [str(Path(upload["file_url"]).resolve())]
        assert videos == []
        preview = service.preview_media(cid, upload["file_url"])
        assert preview["data_url"] == "data:image/png;base64,aW1hZ2U="
        server = ChatHTTPServer(service)
        from urllib.parse import urlencode
        status, body = await server._route("GET", "/api/chat/media?" + urlencode({
            "conversation": cid, "source": upload["file_url"],
        }), b"")
        assert status == 200 and body == preview
        foreign = tmp_path / "private.png"
        foreign.write_bytes(b"private")
        with pytest.raises(ValueError, match="当前会话已上传"):
            service.preview_media(cid, str(foreign))
        rejected = await service.send(cid, "看图", attachments=[{**attachment, "url": str(foreign)}])
        assert rejected["ok"] is False
        assert "当前会话已上传" in rejected["error"]
        assert conv.recorder.list_turns() == []
        other = await service.create_conversation()
        other_upload = service.save_upload(other, "other.mp4", b"video")
        with pytest.raises(ValueError, match="当前会话已上传"):
            service._attachment_media(conv, [{"url": other_upload["file_url"], "type": "video/mp4"}])
        video = service.save_upload(cid, "video.mp4", b"video")
        assert service._attachment_media(conv, [{"url": video["file_url"], "type": "video/mp4"}]) == (
            [], [str(Path(video["file_url"]).resolve())],
        )
        conv.session.llm.supports_visual_input = False
        conv.session.llm.supports_native_video_input = True
        assert service._attachment_media(conv, [{"url": video["file_url"], "type": "video/mp4"}])[1]
        with pytest.raises(ValueError, match="未启用"):
            service._attachment_media(conv, [attachment])
        from satrap.core.utils.media_store import store_for
        import hashlib
        store = store_for(conv.session.ctx.db_path, conv.session.ctx.conversation_id)
        blob = store.root / "blobs" / hashlib.sha256(b"video").hexdigest()
        assert blob.read_bytes() == Path(video["file_url"]).read_bytes() == b"video"
        assert blob.samefile(video["file_url"])
        assert server._request_body_limit("POST", "/api/chat/upload") > 32 * 1024 * 1024 * 4 // 3
    finally:
        await service.close()


def test_retry_snapshot_exposes_registered_files_before_variant_completion(tmp_path):
    """新回复变体生成期间的分页恢复包含已登记文件, 不串入旧变体"""
    recorder = DisplayRecorder(tmp_path / "display.db", "retry-files")
    try:
        recorder.start_turn("问题")
        recorder.end_turn("原回答")
        assert recorder.start_retry_variant() is not None
        file = {"file_id": "sf_" + "a" * 32, "name": "chart.png", "size": 10, "sha256": "a" * 64, "mime": "image/png"}
        recorder.add_output_file(file, recorder.recovery_origin())
        page = recorder.snapshot_turns(limit=50)
        assert page[0]["generating"] and page[0]["output_files"] == [file]
        assert next(variant for variant in page[0]["variants"] if variant["variant_index"] == 0)["output_files"] == []
    finally:
        recorder.close()
