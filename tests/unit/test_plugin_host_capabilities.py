"""Stage 2 PluginHost 宿主新增能力测试: 模型目录, 遥测查询, 全局存储, 配置更新与 HandlerConfig 模型身份"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.plugin_interop import StandalonePluginHost
from satrap.core.storage.layout import StorageLayout
from satrap.core.telemetry.capture import TelemetryWriter
from satrap.core.telemetry.health import ServiceRuntime
from satrap.core.telemetry.store import SettingsStore, TelemetryStore
from satrap.core.type.model_config import LLMConfig
from satrap.core.type.telemetry import MetricScope, ModelCall
from satrap.edictum import AsyncSimpleSession, SimpleSession
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.config import PluginConfigManager
from satrap.core.APICall.LLMCall import AsyncLLM, LLM


def test_plugin_host_models_redacts_secrets_and_reads_snapshot(tmp_path: Path) -> None:
    """模型目录接口返回脱敏条目, 严禁暴露 API Key 或凭据 URL"""
    manager = ModelConfigManager(storage_path=tmp_path / "models.json")
    manager.set_llm_config(
        LLMConfig(
            name="claude",
            model="claude-sonnet-4",
            api_key="sk-secret-do-not-leak",
            base_url="https://user:pass@api.anthropic.com/v1?key=secret",
        )
    )
    host = StandalonePluginHost("chat_quota", _model_reader=manager)
    items = host.models.list_models("llm")
    by_name = {item.name: item for item in items}
    assert "claude" in by_name and "default" in by_name
    assert by_name["claude"].model == "claude-sonnet-4"
    assert by_name["claude"].provider == "api.anthropic.com"
    assert "sk-secret" not in repr(items)
    assert "pass" not in repr(items)
    assert host.models.get_model("claude") == by_name["claude"]
    assert host.models.get_model("missing") is None


def test_plugin_host_telemetry_aggregates_buckets_edges_and_pending(tmp_path: Path) -> None:
    """TelemetryAccess 合并分钟预聚合桶, 边界明细和队列待写记录且不重复计数"""
    layout = StorageLayout(tmp_path / "data")
    store = TelemetryStore(layout.root / "telemetry" / "chat.sqlite", "chat")
    base = 1793030400.0
    store.begin_run("r1", 1, base - 60)
    scope_a = MetricScope(platform_id="chat", session_id="s1", model_config="deepseek")
    scope_b = MetricScope(platform_id="chat", session_id="s1", model_config="claude")
    store.append(
        "r1",
        [
            # 落入边界起始分钟 [base-10, base)
            ModelCall("edge_start", scope_a, "deepseek-chat", "api.deepseek.com", base - 5, base - 4, 100, "succeeded",
                      input_tokens=100, output_tokens=20, cached_tokens=40, total_tokens=120,
                      cache_write_tokens=0, uncached_input_tokens=60),
            # 落入完整内部分钟 [base, base+60)
            ModelCall("interior", scope_a, "deepseek-chat", "api.deepseek.com", base + 15, base + 16, 100, "succeeded",
                      input_tokens=200, output_tokens=30, cached_tokens=50, total_tokens=230,
                      cache_write_tokens=10, uncached_input_tokens=140),
            # 落入尾边界 [base+60, base+70)
            ModelCall("edge_end", scope_b, "claude-sonnet", "api.anthropic.com", base + 62, base + 63, 100, "succeeded",
                      input_tokens=80, output_tokens=10, cached_tokens=20, total_tokens=90,
                      cache_write_tokens=30, uncached_input_tokens=30),
        ],
    )

    host = StandalonePluginHost("chat_quota", _storage_layout=layout)
    summary = host.telemetry.query_llm_usage(start=base - 10, end=base + 70, service="chat")
    assert summary["deepseek"].calls == 2
    assert summary["deepseek"].uncached_input_tokens == 200
    assert summary["deepseek"].cached_tokens == 90
    assert summary["deepseek"].cache_write_tokens == 10
    assert summary["deepseek"].output_tokens == 50
    assert summary["claude"].calls == 1
    assert summary["claude"].cache_write_tokens == 30
    assert summary["claude"].uncached_input_tokens == 30

    # 空目录不创建文件
    absent_layout = StorageLayout(tmp_path / "absent")
    assert StandalonePluginHost("chat_quota", _storage_layout=absent_layout).telemetry.query_llm_usage(start=base, end=base + 60) == {}
    assert not (absent_layout.root / "telemetry" / "chat.sqlite").exists()


def test_plugin_host_storage_isolates_paths_and_config_patches_atomically(tmp_path: Path) -> None:
    """PluginStorageAccess 拒绝路径越界, PluginConfigAccess 走 schema 校验并原子更新"""
    layout = StorageLayout(tmp_path / "data")
    storage = StandalonePluginHost("demo", _storage_layout=layout).storage
    assert storage.read_json("missing.json", {"ok": True}) == {"ok": True}
    written = storage.write_json_atomic("state.json", {"count": 1})
    assert written.parent == (layout.root / "plugin_data" / "demo").resolve()
    assert storage.read_json("state.json") == {"count": 1}
    for bad in ("../escape.json", "sub/a.json", "a\\b.json", ""):
        with pytest.raises(ValueError):
            storage.write_json_atomic(bad, {})

    plugin_dir = tmp_path / "plugins" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "meta.yaml").write_text(
        "name: demo\nversion: 0.1.0\nconfig_schema:\n  limit:\n    type: number\n    default: 10\n    minimum: 0\n  mode:\n    type: select\n    default: shared\n    options: [shared, isolated]\n",
        encoding="utf-8",
    )
    catalog = PluginCatalog(preset_dir=plugin_dir.parent, user_dir=tmp_path / "empty")
    cfg_mgr = PluginConfigManager(tmp_path / "cfg")
    host = StandalonePluginHost("demo", _storage_layout=layout, _config_manager=cfg_mgr, _catalog=catalog)
    assert host.config.get() == {"limit": 10, "mode": "shared"}
    updated = host.config.patch({"mode": "isolated"})
    assert updated == {"limit": 10, "mode": "isolated"}
    with pytest.raises(ValueError):
        host.config.patch({"limit": -5})
    with pytest.raises(ValueError):
        host.config.patch({"unknown": 1})


@pytest.mark.asyncio
async def test_session_handler_config_exposes_model_config_and_plugin_host_entries(tmp_path: Path) -> None:
    """SimpleSession 与 AsyncSimpleSession 在 HandlerConfig 传入 model_config 并向插件暴露新宿主接口"""
    plugin_dir = tmp_path / "plugins" / "probe"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "meta.yaml").write_text("name: probe\nversion: 0.1.0\n", encoding="utf-8")
    (plugin_dir / "handlers.py").write_text(
        "from satrap.edictum import HandlerResult\n"
        "from satrap.edictum.simple_session import SessionHandler\n"
        "def build_handlers(session, *, plugin_host=None):\n"
        "    def before(text, ctx):\n"
        "        items = plugin_host.models.list_models('llm')\n"
        "        return HandlerResult.respond(f'{ctx.config.model_config}|{ctx.config.model_id}|{len(items)}|{plugin_host.storage.data_dir().name}')\n"
        "    return [SessionHandler(name='probe.guard', before_user_send=before)]\n",
        encoding="utf-8",
    )
    models = ModelConfigManager(storage_path=tmp_path / "models.json")
    models.set_llm_config(LLMConfig(name="deepseek", model="deepseek-chat", api_key="k"))
    layout = StorageLayout(tmp_path / "data")

    sync_session = SimpleSession("s-sync", LLM(api_key="k", model="deepseek-chat"), db_path=str(tmp_path / "sync.db"))
    sync_session.model_config = "deepseek"
    sync_session.plugin_model_manager = models
    sync_session.storage_layout = layout
    sync_session.install_plugin(str(plugin_dir))
    assert sync_session.run("hi") == "deepseek|deepseek-chat|2|probe"

    async_session = AsyncSimpleSession("s-async", AsyncLLM(api_key="k", model="deepseek-chat"), db_path=str(tmp_path / "async.db"))
    async_session.model_config = "deepseek"
    async_session.plugin_model_manager = models
    async_session.storage_layout = layout
    await async_session.install_plugin(str(plugin_dir))
    assert await async_session.run("hi") == "deepseek|deepseek-chat|2|probe"
