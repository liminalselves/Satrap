"""Stage 4 插件声明式前端扩展协议, 安全容器与 Chat/Control 路由测试"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

import satrap.core.backend.control_server as control_server
from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.plugin_interop import StandalonePluginHost
from satrap.core.storage.layout import StorageLayout
from satrap.core.type.model_config import LLMConfig
from satrap.core.type.plugin.frontend import FrontendViewContext
from satrap.display.plugins import ChatPluginRegistry
from satrap.display.server import ChatHTTPServer
from satrap.display.service import ChatService
from satrap.display.settings import ChatSettingsStore
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.config import PluginConfigManager
from satrap.edictum.plugin.frontend import PluginFrontendRuntime, parse_frontend_spec


def _write_demo_plugin(
    root: Path,
    name: str = "demo_ui",
    *,
    meta_extra: str = "",
    frontend_py: str = "",
) -> Path:
    """在临时目录创建一个声明式前端插件"""
    pdir = root / name
    pdir.mkdir(parents=True, exist_ok=True)
    meta_yaml = f"""
name: {name}
version: "1.0.0"
description: 演示前端扩展插件
reload_mode: hot
applicability:
  session_types: [chat]
  platforms: "*"
config_schema:
  enforce:
    type: bool
    label: 开启拦截
    default: true
frontend:
  enabled: true
  actions:
    toggle_enforce:
      label: 切换开关
      params:
        enabled:
          type: bool
          required: true
  slots:
    chat-bar:
      - type: ring
        id: quota-ring
        display: inline
        label: "额度"
        now: used
        full: limit
        unit: "$"
        popover:
          - type: line-item
            label: "当前模型"
            value: "{{model}}"
          - type: toggle
            label: "拦截超限"
            action: toggle_enforce
            value: "{{enforce}}"
            payload:
              enabled: "{{value}}"
      - type: line-item
        display: collapsed
        label: "已用"
        value: "{{used}} / {{limit}}"
    plugin-detail:
      - type: line-item
        label: "状态"
        value: "{{status_text}}"
{meta_extra}
""".strip()
    (pdir / "meta.yaml").write_text(meta_yaml, encoding="utf-8")
    if frontend_py:
        (pdir / "frontend.py").write_text(frontend_py, encoding="utf-8")
    return pdir


def test_parse_frontend_spec_valid_and_rejects_violations() -> None:
    """白名单严格拒绝非法挂载点, 组件类型, 超限数量与危险属性"""
    valid = parse_frontend_spec(
        {
            "frontend": {
                "enabled": True,
                "actions": {
                    "reset": {
                        "label": "重置",
                        "confirm": "确认重置?",
                        "params": {"scope": {"type": "str", "required": True}},
                    }
                },
                "slots": {
                    "chat-bar": [
                        {
                            "type": "ring",
                            "display": "inline",
                            "now": "used",
                            "full": "limit",
                            "popover": [{"type": "button", "label": "重置", "action": "reset"}],
                        },
                        {"type": "line-item", "label": "摘要", "value": "{summary}"},
                    ],
                    "plugin-detail": [
                        {
                            "type": "table",
                            "from": "rows",
                            "columns": [{"key": "model", "label": "模型", "kind": "text"}],
                        }
                    ],
                },
            }
        }
    )
    assert valid is not None
    assert len(valid.slots["chat-bar"]) == 2
    assert valid.slots["chat-bar"][1].display == "collapsed"

    # 非法 slot
    with pytest.raises(ValueError, match="slot"):
        parse_frontend_spec({"frontend": {"slots": {"custom-slot": []}}})

    # 非法组件类型
    with pytest.raises(ValueError, match="不受支持"):
        parse_frontend_spec({"frontend": {"slots": {"chat-setting": [{"type": "script"}]}}})

    # chat-bar inline 不允许 table / line-item 等非紧凑组件
    with pytest.raises(ValueError, match="inline"):
        parse_frontend_spec(
            {"frontend": {"slots": {"chat-bar": [{"type": "line-item", "display": "inline", "label": "a"}]}}}
        )

    # chat-bar inline 超过上限 2 个
    with pytest.raises(ValueError, match="最多允许 2"):
        parse_frontend_spec(
            {
                "frontend": {
                    "slots": {
                        "chat-bar": [
                            {"type": "badge", "display": "inline", "label": "1"},
                            {"type": "badge", "display": "inline", "label": "2"},
                            {"type": "badge", "display": "inline", "label": "3"},
                        ]
                    }
                }
            }
        )

    # 未声明 action
    with pytest.raises(ValueError, match="未声明动作"):
        parse_frontend_spec(
            {"frontend": {"slots": {"chat-setting": [{"type": "button", "label": "点我", "action": "missing"}]}}}
        )

    # 嵌套 popover 与 popover 内 table 均拒绝
    with pytest.raises(ValueError, match="嵌套 popover"):
        parse_frontend_spec(
            {
                "frontend": {
                    "slots": {
                        "chat-bar": [
                            {
                                "type": "ring",
                                "display": "inline",
                                "now": "a",
                                "full": "b",
                                "popover": [{"type": "badge", "label": "x", "popover": []}],
                            }
                        ]
                    }
                }
            }
        )
    with pytest.raises(ValueError, match="不支持 table"):
        parse_frontend_spec(
            {
                "frontend": {
                    "slots": {
                        "chat-bar": [
                            {
                                "type": "ring",
                                "display": "inline",
                                "now": "a",
                                "full": "b",
                                "popover": [
                                    {"type": "table", "from": "rows", "columns": [{"key": "a", "label": "A"}]}
                                ],
                            }
                        ]
                    }
                }
            }
        )


def test_plugin_frontend_runtime_isolation_size_limit_and_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """沙箱运行期隔离超时, 异常与 32KiB 上限, 动作修改配置后自动回读"""
    monkeypatch.setattr("satrap.edictum.plugin.config.CONFIG_DIR", tmp_path / "cfg")
    plugins_root = tmp_path / "plugins"

    big_dir = _write_demo_plugin(
        plugins_root,
        "big_ui",
        frontend_py=(
            "def get_frontend_data(ctx, cfg, *, plugin_host):\n"
            "    return {'blob': 'x' * 40000}\n"
        ),
    )
    slow_dir = _write_demo_plugin(
        plugins_root,
        "slow_ui",
        frontend_py=(
            "import time\n"
            "def get_frontend_data(ctx, cfg, *, plugin_host):\n"
            "    time.sleep(0.2)\n"
            "    return {'ok': True}\n"
        ),
    )
    ok_dir = _write_demo_plugin(
        plugins_root,
        "ok_ui",
        frontend_py=(
            "from satrap.core.type.plugin.frontend import FrontendActionResult\n"
            "def get_frontend_data(ctx, cfg, *, plugin_host):\n"
            "    return {'used': 2.5, 'limit': 10.0, 'model': ctx.model_config, 'enforce': cfg.get('enforce', True), 'status_text': '正常'}\n"
            "def invoke_frontend_action(action, params, ctx, cfg, *, plugin_host):\n"
            "    if action == 'toggle_enforce':\n"
            "        plugin_host.config.patch({'enforce': params['enabled']})\n"
            "        return FrontendActionResult(ok=True, message='已更新', config_updated=True)\n"
            "    return FrontendActionResult(ok=False, message='未知动作')\n"
        ),
    )

    catalog = PluginCatalog(preset_dir=plugins_root, user_dir=tmp_path / "user_plugins")
    ctx = FrontendViewContext(slot="chat-bar", model_config="deepseek")

    big_entry = catalog.get("big_ui")
    assert big_entry is not None
    res_big = PluginFrontendRuntime.read_slot_state(
        big_entry, ctx, config={}, plugin_host=StandalonePluginHost("big_ui")
    )
    assert res_big["data"] == {}
    assert "超过大小限制" in res_big["error"]

    slow_entry = catalog.get("slow_ui")
    assert slow_entry is not None
    res_slow = PluginFrontendRuntime.read_slot_state(
        slow_entry, ctx, config={}, plugin_host=StandalonePluginHost("slow_ui"), timeout=0.05
    )
    assert res_slow["data"] == {}
    assert "超时" in res_slow["error"]

    ok_entry = catalog.get("ok_ui")
    assert ok_entry is not None
    cfg_mgr = PluginConfigManager(config_dir=tmp_path / "cfg")
    host = StandalonePluginHost("ok_ui", _config_manager=cfg_mgr, _catalog=catalog)
    res_action = PluginFrontendRuntime.invoke_action(
        ok_entry,
        "toggle_enforce",
        {"enabled": False},
        ctx,
        config={"enforce": True},
        plugin_host=host,
    )
    assert res_action["ok"] is True
    assert res_action["config_updated"] is True
    assert res_action["data"]["enforce"] is False


def test_chat_and_control_frontend_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Chat 与 Control 的插件前端读取及动作接口按约定工作并同步配置"""
    monkeypatch.setattr("satrap.edictum.plugin.config.CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(control_server, "_configured_storage_layout", lambda: StorageLayout(tmp_path / "data"))
    monkeypatch.setattr(control_server, "ModelConfigManager", lambda: ModelConfigManager(storage_path=tmp_path / "models.json"))

    plugins_root = tmp_path / "plugins"
    _write_demo_plugin(
        plugins_root,
        "ok_ui",
        frontend_py=(
            "from satrap.core.type.plugin.frontend import FrontendActionResult\n"
            "def get_frontend_data(ctx, cfg, *, plugin_host):\n"
            "    return {'used': 3, 'limit': 10, 'model': ctx.model_config, 'enforce': cfg.get('enforce', True), 'status_text': f'enforce={cfg.get(\"enforce\", True)}'}\n"
            "def invoke_frontend_action(action, params, ctx, cfg, *, plugin_host):\n"
            "    if action == 'toggle_enforce':\n"
            "        plugin_host.config.patch({'enforce': params['enabled']})\n"
            "        return FrontendActionResult(ok=True, message='已切换', config_updated=True)\n"
            "    raise ValueError('bad action')\n"
        ),
    )
    catalog = PluginCatalog(preset_dir=plugins_root, user_dir=tmp_path / "user_plugins")
    registry = ChatPluginRegistry(state_path=tmp_path / "chat_plugins.json")
    registry.catalog = catalog
    model_mgr = ModelConfigManager(storage_path=tmp_path / "models.json")
    model_mgr.set_llm_config(LLMConfig(name="deepseek", model="deepseek-chat", api_key="k"))
    settings = ChatSettingsStore(tmp_path / "chat_settings.json")
    service = ChatService(
        model_mgr,
        registry,
        storage_layout=StorageLayout(tmp_path / "data"),
        workspace_roots=[tmp_path],
        settings=settings,
    )
    server = ChatHTTPServer(service)

    # 未启用时 chat-bar 不返回该插件
    status, payload = asyncio.run(server._route("GET", "/api/chat/plugins/frontend?slot=chat-bar&model=deepseek", b""))
    assert status == 200
    assert payload["items"] == []

    # 启用后返回完整声明与实时数据
    registry.set_enabled("ok_ui", True)
    status, payload = asyncio.run(server._route("GET", "/api/chat/plugins/frontend?slot=chat-bar&model=deepseek", b""))
    assert status == 200
    assert len(payload["items"]) == 1
    assert payload["items"][0]["plugin"] == "ok_ui"
    assert payload["items"][0]["data"]["model"] == "deepseek"
    assert payload["items"][0]["data"]["enforce"] is True

    # 通过 Chat POST 动作修改全局配置并回读最新状态
    action_body = json.dumps({"action": "toggle_enforce", "params": {"enabled": False}, "slot": "chat-bar", "model": "deepseek"}).encode("utf-8")
    status, action_res = asyncio.run(server._route("POST", "/api/chat/plugins/ok_ui/frontend/action", action_body))
    assert status == 200
    assert action_res["ok"] is True
    assert action_res["config_updated"] is True
    assert action_res["data"]["enforce"] is False
    assert action_res["runtime"]["ok"] is True

    # 非法 slot 返回 400
    status, _ = asyncio.run(server._route("GET", "/api/chat/plugins/frontend?slot=bad", b""))
    assert status == 400

    # 验证 Control 路由 /config/plugins/{name}/frontend 与 /frontend/action
    class _FakeCatalog(PluginCatalog):
        async def snapshot_async(self) -> PluginCatalog:
            return catalog

    monkeypatch.setattr(control_server, "PluginCatalog", _FakeCatalog)
    applied: list[str | None] = []

    async def _fake_apply(*, plugin_name: str | None = None, **_kwargs: Any) -> list[dict[str, Any]]:
        applied.append(plugin_name)
        return [{"target": "Chat", "status": "applied", "sessions": []}]

    monkeypatch.setattr(control_server, "_apply_plugin_runtime", _fake_apply)

    async def _empty_reader(data: bytes) -> asyncio.StreamReader:
        reader = asyncio.StreamReader()
        if data:
            reader.feed_data(data)
        reader.feed_eof()
        return reader

    async def _run_control_checks() -> None:
        r_get = await _empty_reader(b"")
        ctx_get = control_server._RouteContext(
            method="GET",
            path="/config/plugins/ok_ui/frontend",
            raw_path="/config/plugins/ok_ui/frontend?slot=plugin-detail",
            reader=r_get,
            raw_request=b"GET /config/plugins/ok_ui/frontend?slot=plugin-detail HTTP/1.1\r\n\r\n",
        )
        resp_get = await control_server._route_plugin_config(ctx_get)
        assert resp_get is not None
        code, data = resp_get
        assert code == 200
        assert data["items"][0]["data"]["status_text"] == "enforce=False"

        post_bytes = json.dumps({"action": "toggle_enforce", "params": {"enabled": True}, "slot": "plugin-detail"}).encode("utf-8")
        r_post = await _empty_reader(post_bytes)
        ctx_post = control_server._RouteContext(
            method="POST",
            path="/config/plugins/ok_ui/frontend/action",
            raw_path="/config/plugins/ok_ui/frontend/action",
            reader=r_post,
            raw_request=f"POST /config/plugins/ok_ui/frontend/action HTTP/1.1\r\nContent-Length: {len(post_bytes)}\r\n\r\n".encode("ascii"),
        )
        resp_post = await control_server._route_plugin_config(ctx_post)
        assert resp_post is not None
        code2, data2 = resp_post
        assert code2 == 200
        assert data2["ok"] is True
        assert data2["config_updated"] is True
        assert data2["data"]["status_text"] == "enforce=True"
        assert applied == ["ok_ui"]

    asyncio.run(_run_control_checks())
