"""Chat UI 子代理只读详情、用户可恢复暂停与主智能体唤醒闭环测试"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import copy
import json
from pathlib import Path
from typing import Any, cast

import pytest

from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.storage import StorageLayout
from satrap.core.type import LLMCallResponse, LLMCallStreamEvent, LLMConfig
from satrap.display import service as service_mod
from satrap.display.plugins import ChatPluginRegistry
from satrap.display.server import ChatHTTPServer
from satrap.display.service import ChatService
from satrap.display.settings import ChatSettingsStore


class _FakeModelConfig:
    """最小 ModelConfigManager 替身"""

    def list_llm_configs(self, mask_api_key: bool = False) -> dict[str, Any]:
        return {"default": {}}

    def get_llm_config(self, name: str = "default") -> LLMConfig:
        return LLMConfig(name=name, model="m", api_key="k", base_url="https://x")


def _make_service(tmp_path: Path, monkeypatch: Any, llm: AsyncLLM) -> ChatService:
    """构造绑定独立临时存储的 ChatService"""
    monkeypatch.setattr(service_mod, "build_llm", lambda _cfg: llm)
    reg = ChatPluginRegistry(state_path=tmp_path / "plugins.json")
    return ChatService(
        cast(ModelConfigManager, _FakeModelConfig()),
        reg,
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
        workspace_roots=[tmp_path],
        settings=ChatSettingsStore(tmp_path / "chat_settings.json"),
    )


async def _wait_task(service: ChatService, cid: str) -> None:
    """等待会话当前正在执行的主轮次结束"""
    conv = service.get_conversation(cid)
    assert conv is not None and conv.task is not None
    await conv.task


@pytest.mark.asyncio
async def test_subagent_list_detail_pause_wakes_main_and_resumes(tmp_path: Path, monkeypatch: Any) -> None:
    """后台持久子代理支持只读列表/详情、用户可恢复暂停唤醒主智能体并可恢复完成"""
    child_entered = asyncio.Event()
    allow_child_finish = asyncio.Event()
    wake_received = asyncio.Event()
    main_requests: list[list[dict[str, Any]]] = []
    child_calls = 0

    class _PauseResumeLLM:
        def __init__(self) -> None:
            self.temperature = 0.7

        async def call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> LLMCallResponse:
            nonlocal child_calls
            child_calls += 1
            if child_calls == 1:
                child_entered.set()
                await asyncio.sleep(30)
                return LLMCallResponse(type="answer", content="unreachable")
            await allow_child_finish.wait()
            return LLMCallResponse(type="answer", content="子代理恢复后完成的结果")

        async def stream_call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> AsyncIterator[LLMCallStreamEvent]:
            main_requests.append(copy.deepcopy(messages))
            idx = len(main_requests)
            if idx == 1:
                response = LLMCallResponse(
                    type="tools_call",
                    content="",
                    tool_calls=[{
                        "id": "call-sub-bg",
                        "name": "subagent",
                        "arguments": {"task": "检查项目配置与入口", "role": "explore", "background": True},
                    }],
                )
            elif idx == 2:
                response = LLMCallResponse(type="answer", content="已派出后台子代理")
            else:
                wake_received.set()
                response = LLMCallResponse(type="answer", content="已收到用户暂停通知，等待您确认")
            yield LLMCallStreamEvent(kind="done", response=response)

        def set_parameters(self, *args: Any, **kwargs: Any) -> None:
            pass

    service = _make_service(tmp_path, monkeypatch, cast(AsyncLLM, _PauseResumeLLM()))
    server = ChatHTTPServer(service)
    try:
        assert (await service.set_plugin_enabled("satrap_coding", True))["ok"]
        cid = await service.create_conversation()
        queue = service.subscribe(cid)

        assert (await service.send(cid, "请在后台探索配置"))["ok"]
        await _wait_task(service, cid)
        await asyncio.wait_for(child_entered.wait(), 5)

        conv = service.get_conversation(cid)
        assert conv is not None
        # 即使此前暂停过后台续跑, 用户显式暂停也必须强制唤醒主智能体并重置计数
        conv.wake_paused = True
        conv.wake_count = 3

        code, listing = await server._route("GET", f"/api/chat/subagents?conversation={cid}", b"")
        assert code == 200 and listing["ok"] is True
        assert len(listing["agents"]) == 1
        agent_summary = listing["agents"][0]
        agent_id = agent_summary["agent_id"]
        assert agent_summary["status"] in ("queued", "running")

        pause_body = json.dumps({"conversation": cid, "agent_id": agent_id}).encode("utf-8")
        pause_code, pause_res = await server._route("POST", "/api/chat/subagents/pause", pause_body)
        assert pause_code == 200
        assert pause_res["ok"] is True
        assert pause_res["paused_by_user"] is True
        assert pause_res["status"] == "interrupted"

        # 确认主智能体被唤醒, 且通知内含 paused_by_user 与 interrupted 状态
        await asyncio.wait_for(wake_received.wait(), 5)
        await _wait_task(service, cid)
        woke_text = str(main_requests[-1])
        assert "paused_by_user=true" in woke_text
        assert "status=interrupted" in woke_text
        assert agent_id in woke_text

        # 检查 WS 广播含 paused_by_user=True
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        assert any(
            ev.get("type") == "subagent_job_update" and ev.get("paused_by_user") is True and ev.get("status") == "interrupted"
            for ev in events
        )

        # 检查数据库状态保持 interrupted 且可恢复
        detail_code, detail = await server._route("GET", f"/api/chat/subagents/{agent_id}?conversation={cid}", b"")
        assert detail_code == 200 and detail["ok"] is True
        assert detail["agent"]["status"] == "interrupted"
        assert detail["runs"][0]["status"] == "interrupted"
        assert len(detail["messages"]) >= 1

        # 经 /api/chat/runs/action resume 恢复完成
        allow_child_finish.set()
        resume_body = json.dumps({
            "conversation": cid,
            "run_id": detail["agent"]["run_id"],
            "action": "resume",
            "agent_id": agent_id,
        }).encode("utf-8")
        resume_code, resume_res = await server._route("POST", "/api/chat/runs/action", resume_body)
        assert resume_code == 200 and resume_res["ok"] is True

        after_list: dict[str, Any] = {}
        for _ in range(50):
            _, after_list = await server._route("GET", f"/api/chat/subagents?conversation={cid}", b"")
            if after_list["agents"][0]["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        assert after_list["agents"][0]["status"] == "completed"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_foreground_subagent_user_pause_returns_interrupted_without_aborting_main(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    """前台持久子代理被用户暂停时不与独占锁死锁, 主轮次可收到中断回执并继续收尾"""
    child_entered = asyncio.Event()
    main_saw_pause = asyncio.Event()
    main_requests: list[list[dict[str, Any]]] = []

    class _ForegroundPauseLLM:
        def __init__(self) -> None:
            self.temperature = 0.7

        async def call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> LLMCallResponse:
            child_entered.set()
            await asyncio.sleep(30)
            return LLMCallResponse(type="answer", content="unreachable")

        async def stream_call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> AsyncIterator[LLMCallStreamEvent]:
            main_requests.append(copy.deepcopy(messages))
            if len(main_requests) == 1:
                response = LLMCallResponse(
                    type="tools_call",
                    content="",
                    tool_calls=[{
                        "id": "call-sub-fg",
                        "name": "subagent",
                        "arguments": {"task": "前台分析任务", "role": "explore", "background": False},
                    }],
                )
            else:
                main_saw_pause.set()
                response = LLMCallResponse(type="answer", content="前台子代理已按您的请求暂停")
            yield LLMCallStreamEvent(kind="done", response=response)

        def set_parameters(self, *args: Any, **kwargs: Any) -> None:
            pass

    service = _make_service(tmp_path, monkeypatch, cast(AsyncLLM, _ForegroundPauseLLM()))
    server = ChatHTTPServer(service)
    try:
        assert (await service.set_plugin_enabled("satrap_coding", True))["ok"]
        cid = await service.create_conversation()
        assert (await service.send(cid, "执行一个前台探索"))["ok"]
        await asyncio.wait_for(child_entered.wait(), 5)

        code, listing = await server._route("GET", f"/api/chat/subagents?conversation={cid}", b"")
        assert code == 200 and len(listing["agents"]) == 1
        agent_id = listing["agents"][0]["agent_id"]

        pause_body = json.dumps({"conversation": cid, "agent_id": agent_id}).encode("utf-8")
        pause_code, pause_res = await server._route("POST", "/api/chat/subagents/pause", pause_body)
        assert pause_code == 200
        assert pause_res["ok"] is True
        assert pause_res["paused_by_user"] is True
        assert pause_res["status"] == "interrupted"

        await asyncio.wait_for(main_saw_pause.wait(), 5)
        await _wait_task(service, cid)
        tool_reply = next(
            row["content"] for row in reversed(main_requests[-1]) if row.get("role") == "tool"
        )
        parsed = json.loads(tool_reply)
        assert parsed["status"] == "interrupted"
        assert parsed["paused_by_user"] is True
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_conversation_states_endpoint_and_runtime_flags(tmp_path: Path, monkeypatch: Any) -> None:
    """会话实时状态接口与列表接口准确反映内存中生成中与待确认状态"""
    entered = asyncio.Event()
    allow_finish = asyncio.Event()

    class _SlowLLM:
        def __init__(self) -> None:
            self.temperature = 0.7

        async def stream_call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> AsyncIterator[LLMCallStreamEvent]:
            entered.set()
            await allow_finish.wait()
            yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(type="answer", content="后台已完成"))

        def set_parameters(self, *args: Any, **kwargs: Any) -> None:
            pass

    service = _make_service(tmp_path, monkeypatch, cast(AsyncLLM, _SlowLLM()))
    server = ChatHTTPServer(service)
    try:
        cid = await service.create_conversation()
        assert (await service.send(cid, "开始异步回复"))["ok"]
        await asyncio.wait_for(entered.wait(), 5)

        code, states = await server._route("GET", "/api/chat/conversations/states", b"")
        assert code == 200
        assert cid in states["generating"]
        assert states["waiting_user"] == []

        page_code, page = await server._route("GET", "/api/chat/conversations/page?limit=20", b"")
        assert page_code == 200
        row = next(item for item in page["conversations"] if item["conversation_id"] == cid)
        assert row["generating"] is True
        assert row["waiting_user"] is False

        allow_finish.set()
        await _wait_task(service, cid)

        done_code, done_states = await server._route("GET", "/api/chat/conversations/states", b"")
        assert done_code == 200
        assert cid not in done_states["generating"]
    finally:
        await service.close()
