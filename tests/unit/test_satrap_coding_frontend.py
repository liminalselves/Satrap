"""satrap_coding 任务清单持久化, 前端视图与 WS 推送单元测试"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.plugin_interop import PluginUiAccess, StandalonePluginHost
from satrap.core.plugin_interop.environment import EnvironmentSnapshot, bind_environment
from satrap.core.storage.layout import StorageLayout
from satrap.core.type.model_config import LLMConfig
from satrap.core.type.plugin.frontend import FrontendViewContext
from satrap.display.plugins import ChatPluginRegistry
from satrap.display.service import ChatService, MSG_PLUGIN_FRONTEND_UPDATE, _Conversation
from satrap.display.settings import ChatSettingsStore
from satrap.edictum.plugin.base import load_plugin_meta
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.frontend import parse_frontend_spec
from satrap.expend.plugins.satrap_coding.commands import build_commands
from satrap.expend.plugins.satrap_coding.frontend import get_frontend_data, invoke_frontend_action
from satrap.expend.plugins.satrap_coding.state import get_plugin_state, load_todos, resolve_coding_data_root
from satrap.expend.plugins.satrap_coding.tools.async_read import AsyncTodoWriteTool
from satrap.expend.plugins.satrap_coding.tools.sync_read import TodoWriteTool


class _FakeSession:
    """最小会话桩, 用于测试 state, commands 与 ui.notify 集成"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.plugin_frontend_notifier = None


class _FakeUiHost:
    """捕获 plugin_host.ui.notify 调用的轻量宿主桩"""

    def __init__(self) -> None:
        self.events: list[tuple[str, ...]] = []
        self.ui = PluginUiAccess("satrap_coding", _notifier=lambda _name, slots: self.events.append(slots))


def test_satrap_coding_meta_frontend_parses_cleanly() -> None:
    """satrap_coding/meta.yaml 中的 frontend 声明应通过严格校验"""
    meta = load_plugin_meta(Path("satrap/expend/plugins/satrap_coding"))
    spec = parse_frontend_spec(meta)
    assert spec is not None
    assert spec.sidebar is not None
    assert spec.sidebar.title == "任务清单"
    assert spec.sidebar.icon == "list-todo"
    assert "toggle_todo" in spec.actions
    index_param = spec.actions["toggle_todo"].params["index"]
    assert index_param.type == "number"
    assert index_param.integer is True
    assert index_param.minimum == 1
    assert "clear_todos" in spec.actions
    assert "chat-sidebar" in spec.slots
    assert "chat-dock" in spec.slots


def test_todo_write_persistence_status_and_frontend_roundtrip(tmp_path: Path) -> None:
    """todo_write 与前端 toggle_todo/clear_todos 围绕 todos.json 双向同步并触发 ui.notify"""
    session_root = tmp_path / "sessions" / "s1"
    session = _FakeSession("s1")
    bind_environment(session, EnvironmentSnapshot(session_root=session_root))

    state = get_plugin_state(session)  # type: ignore[arg-type]
    todos_path = state["todos_path"]
    data_root = resolve_coding_data_root(session_root)
    assert isinstance(todos_path, Path) and data_root is not None
    assert todos_path == data_root / "todos.json"

    sync_tool = TodoWriteTool(state["todos"], todos_path=todos_path)
    async_tool = AsyncTodoWriteTool(state["todos"], todos_path=todos_path)
    fake_ui_host = _FakeUiHost()
    setattr(sync_tool, "_plugin_host", fake_ui_host)
    setattr(async_tool, "_plugin_host", fake_ui_host)

    out_add = sync_tool.execute("add", item=["梳理需求", "实现功能", "补齐测试"])
    assert "任务已添加 (1): 梳理需求" in out_add
    assert "任务已添加 (3): 补齐测试" in out_add
    assert len(fake_ui_host.events) == 1
    assert fake_ui_host.events[-1] == ("chat-sidebar", "chat-dock")

    assert "已开始" in sync_tool.execute("start", index=1)
    assert "已标记失败" in asyncio.run(async_tool.execute("fail", index=2))
    assert "已跳过" in sync_tool.execute("skip", index=3)

    listed = sync_tool.execute("list")
    assert "1. [~] 梳理需求" in listed
    assert "2. [!] 实现功能" in listed
    assert "3. [-] 补齐测试" in listed

    # 新建会话读取同一 session_root 下磁盘持久化的 todos.json
    reloaded = load_todos(todos_path)
    assert [item["status"] for item in reloaded] == ["in_progress", "failed", "skipped"]

    view_notified: list[tuple[str, tuple[str, ...]]] = []
    standalone = StandalonePluginHost(
        "satrap_coding",
        _environment=EnvironmentSnapshot(session_root=session_root),
        _ui_notifier=lambda plugin, slots: view_notified.append((plugin, slots)),
    )
    ctx = FrontendViewContext(slot="chat-sidebar", conversation_id="s1")
    data = get_frontend_data(ctx, {}, plugin_host=standalone)
    assert data["has_todos"] is True
    assert data["total_count"] == 3
    assert data["done_count"] == 0
    assert data["badge_text"] == "0/3"
    assert data["dock_title"] == "0/3 steps"

    # 前端点击勾选第 1 项 -> 工具侧 list 应同步看到 [x]
    action_res = invoke_frontend_action("toggle_todo", {"index": 1}, ctx, {}, plugin_host=standalone)
    assert action_res.ok is True
    assert view_notified[-1] == ("satrap_coding", ("chat-sidebar", "chat-dock"))
    assert "1. [x] 梳理需求" in sync_tool.execute("list")

    # /goal 命令变更应触发 chat-sidebar 通知并写入 frontend 视图
    sync_cmds, _async_cmds = build_commands(session, plugin_host=fake_ui_host)  # type: ignore[arg-type]
    goal_out = sync_cmds["goal"]("完成重构")
    assert "目标已设置" in goal_out
    assert fake_ui_host.events[-1] == ("chat-sidebar",)
    assert "子任务已添加" in sync_cmds["goal"]("todo", "编写单测")
    assert "已标记完成" in sync_cmds["goal"]("todo-done", "1")

    goal_data = get_frontend_data(ctx, {}, plugin_host=standalone)
    assert goal_data["has_goal"] is True
    assert goal_data["goal_text"] == "完成重构"
    assert goal_data["goal_done"] == 1
    assert goal_data["goal_total"] == 1
    assert goal_data["has_goal_subtasks"] is True

    # 前端清空清单后工具与磁盘同步为空
    cleared = invoke_frontend_action("clear_todos", {}, ctx, {}, plugin_host=standalone)
    assert cleared.ok is True
    assert "任务清单为空" in sync_tool.execute("list")


def test_chat_service_coalesces_plugin_frontend_ws_push(tmp_path: Path) -> None:
    """ChatService._schedule_plugin_frontend_push 合并短时间重复通知并经 WS 推送含 sidebar 的条目"""
    layout = StorageLayout(tmp_path / "data")
    model_cfg = ModelConfigManager(storage_path=tmp_path / "models.json")
    model_cfg.set_llm_config(LLMConfig(name="deepseek", model="deepseek-chat", api_key="k", base_url="http://localhost/v1"))
    settings = ChatSettingsStore(tmp_path / "chat_settings.json")

    registry = ChatPluginRegistry(state_path=tmp_path / "chat_plugins.json")
    registry.catalog = PluginCatalog(preset_dir=Path("satrap/expend/plugins"), user_dir=tmp_path / "user_plugins")
    registry.set_enabled("satrap_coding", True)

    svc = ChatService(model_cfg, registry, storage_layout=layout, workspace_roots=[tmp_path], settings=settings)

    class _DummySession:
        def __init__(self, sid: str) -> None:
            self.session_id = sid
            self.model_config = "deepseek"

    class _DummyRecorder:
        def close(self) -> None:
            pass

    async def _run() -> None:
        conv_id = "conv-ui-push"
        session_root = layout.session_root("chat", conv_id)
        session = _DummySession(conv_id)
        bind_environment(session, EnvironmentSnapshot(session_root=session_root))

        state = get_plugin_state(session)  # type: ignore[arg-type]
        tool = TodoWriteTool(state["todos"], todos_path=state["todos_path"])

        conv = _Conversation(
            conversation_id=conv_id,
            session=session,  # type: ignore[arg-type]
            recorder=_DummyRecorder(),  # type: ignore[arg-type]
            model="deepseek",
        )
        svc._conversations[conv_id] = conv
        svc._bind_plugin_frontend_notifier(conv)

        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)

        class _Q:
            def put_nowait(self, item: dict[str, Any]) -> None:
                q.put_nowait(item)

            def invalidate(self) -> None:
                pass

        conv.subscribers.add(_Q())  # type: ignore[arg-type]
        setattr(
            tool,
            "_plugin_host",
            StandalonePluginHost(
                "satrap_coding",
                _environment=EnvironmentSnapshot(session_root=session_root),
                _ui_notifier=getattr(session, "plugin_frontend_notifier"),
            ),
        )

        # 连续两次快速变更应在同一个 50ms 防抖批次里合并推送
        tool.execute("add", item="第一步")
        tool.execute("start", index=1)
        push_task = conv.frontend_push_task
        assert push_task is not None
        await push_task

        received: list[dict[str, Any]] = []
        while not q.empty():
            received.append(q.get_nowait())

        assert len(received) == 2
        slots = {msg["slot"]: msg for msg in received}
        assert all(msg["type"] == MSG_PLUGIN_FRONTEND_UPDATE and msg["plugin"] == "satrap_coding" for msg in received)
        assert "chat-dock" in slots and "chat-sidebar" in slots
        assert slots["chat-sidebar"]["item"]["sidebar"]["title"] == "任务清单"
        assert slots["chat-dock"]["item"]["data"]["todos"][0]["status"] == "in_progress"

    asyncio.run(_run())
