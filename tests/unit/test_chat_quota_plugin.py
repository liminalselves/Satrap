"""Stage 5 chat_quota 插件核心算法, Handler 拦截与声明式前端动作全链路测试"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.plugin_interop import StandalonePluginHost
from satrap.core.storage.layout import StorageLayout
from satrap.core.telemetry.store import SettingsStore, TelemetryStore
from satrap.core.type.model_config import LLMConfig
from satrap.core.type.plugin.frontend import FrontendViewContext
from satrap.core.type.telemetry import MetricScope, ModelCall
from satrap.edictum import HandlerResult, SimpleSession
from satrap.edictum.plugin import PLUGINS_PRESET_DIR
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.config import PluginConfigManager
from satrap.edictum.plugin.frontend import PluginFrontendRuntime
from satrap.expend.plugins.chat_quota.engine import (
    TokenPricing,
    build_frontend_snapshot,
    calculate_cost,
    compute_window,
    evaluate_model_quota,
)
from satrap.core.plugin_interop.telemetry import ModelUsageSummary


def _set_usage_enabled(path: Path, enabled: bool) -> None:
    """设置测试遥测采集总开关状态"""
    sstore = SettingsStore(path)
    cur, rev = sstore.read()
    sstore.save({**cur.payload(), "usage_enabled": enabled}, rev)


def _setup_quota_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    telemetry_enabled: bool = True,
) -> tuple[StorageLayout, ModelConfigManager, PluginConfigManager, TelemetryStore]:
    """初始化带遥测库与模型目录的 chat_quota 隔离测试环境"""
    monkeypatch.setattr("satrap.edictum.plugin.config.CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr("satrap.core.telemetry.store.get_config_path", lambda name: tmp_path / name)
    layout = StorageLayout(tmp_path / "data")
    _set_usage_enabled(tmp_path / "telemetry.json", telemetry_enabled)
    store = TelemetryStore(layout.root / "telemetry" / "chat.sqlite", "chat")

    models = ModelConfigManager(storage_path=tmp_path / "models.json")
    models.set_llm_config(LLMConfig(name="deepseek", model="deepseek-chat", api_key="k1"))
    models.set_llm_config(LLMConfig(name="claude", model="claude-sonnet-4", api_key="k2"))
    models.set_llm_config(LLMConfig(name="gpt", model="gpt-5", api_key="k3"))

    cfg_mgr = PluginConfigManager(config_dir=tmp_path / "cfg")
    return layout, models, cfg_mgr, store


def _append_usage(
    store: TelemetryStore,
    call_id: str,
    model_config: str,
    ts: float,
    *,
    uncached_input: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    output: int = 0,
) -> None:
    """向 chat 遥测库写入一条成功 LLM 调用记录"""
    store.begin_run(f"run-{call_id}", 1, ts)
    store.append(
        f"run-{call_id}",
        [
            ModelCall(
                call_id,
                MetricScope(platform_id="chat", session_id="s1", model_config=model_config),
                f"{model_config}-id",
                "api.example.com",
                ts,
                ts + 0.5,
                500,
                "succeeded",
                input_tokens=uncached_input + cache_read,
                output_tokens=output,
                cached_tokens=cache_read,
                cache_write_tokens=cache_write,
                uncached_input_tokens=uncached_input,
                total_tokens=uncached_input + cache_read + cache_write + output,
            )
        ],
    )


def test_pricing_and_window_calculations() -> None:
    """验证四维单价公式及滚动小时/自然日/周/月时区窗口边界"""
    summary = ModelUsageSummary(
        model_config="claude",
        model="claude-sonnet-4",
        calls=1,
        input_tokens=1_500_000,
        uncached_input_tokens=1_000_000,
        output_tokens=200_000,
        cached_tokens=500_000,
        cache_write_tokens=300_000,
        usage_missing_calls=0,
    )
    pricing = TokenPricing(input=3.0, cache_read=0.3, cache_write=3.75, output=15.0)
    # 1.0M * 3 + 0.5M * 0.3 + 0.3M * 3.75 + 0.2M * 15 = 3 + 0.15 + 1.125 + 3 = 7.275
    assert calculate_cost(summary, pricing, 1_000_000) == pytest.approx(7.275)

    # 2026-11-25 14:30 Asia/Shanghai (Wed)
    ref = datetime(2026, 11, 25, 14, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    w_hours = compute_window("hours", 6, "Asia/Shanghai", now=ref)
    assert w_hours.start_ts == pytest.approx(ref - 6 * 3600)
    assert w_hours.reset_at_ts is None

    w_day = compute_window("day", 1, "Asia/Shanghai", now=ref)
    assert datetime.fromtimestamp(w_day.start_ts, ZoneInfo("Asia/Shanghai")).hour == 0
    assert w_day.window_key == "day:2026-11-25:1"

    w_week = compute_window("week", 1, "Asia/Shanghai", now=ref)
    assert datetime.fromtimestamp(w_week.start_ts, ZoneInfo("Asia/Shanghai")).day == 23

    w_month = compute_window("month", 1, "Asia/Shanghai", now=ref)
    assert datetime.fromtimestamp(w_month.start_ts, ZoneInfo("Asia/Shanghai")).day == 1


def test_shared_isolated_and_multigroup_and_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享池/独立池互不干扰, 且任意命中分组均按 AND 语义拦截"""
    layout, models, cfg_mgr, store = _setup_quota_env(tmp_path, monkeypatch)
    now_ts = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc).timestamp()

    # deepseek 消耗 $2 (共享池), gpt 消耗 $4 (共享池), claude 消耗 $6 (独立池)
    # 配置 1M unit, input=$1/1M => 每 1_000_000 uncached_input = $1
    _append_usage(store, "c1", "deepseek", now_ts - 60, uncached_input=2_000_000)
    _append_usage(store, "c2", "gpt", now_ts - 50, uncached_input=4_000_000)
    _append_usage(store, "c3", "claude", now_ts - 40, uncached_input=6_000_000)

    config: dict[str, Any] = {
        "enabled_enforce": True,
        "currency_symbol": "$",
        "price_unit_tokens": 1_000_000,
        "timezone": "UTC",
        "default_pricing": {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 3.0},
        "model_pricing": [],
        "shared_pool": {"enabled": True, "window_type": "day", "window_value": 1, "limit": 8.0},
        "model_policies": [
            {"model": "claude", "pool": "isolated", "window_type": "day", "window_value": 1, "limit": 10.0},
        ],
        "groups": [
            {"id": "team_a", "name": "研发组", "models": ["deepseek", "gpt"], "window_type": "day", "window_value": 1, "limit": 10.0},
            {"id": "premium", "name": "高配组", "models": ["claude", "gpt"], "window_type": "day", "window_value": 1, "limit": 9.0},
        ],
    }

    host = StandalonePluginHost(
        "chat_quota",
        _storage_layout=layout,
        _model_reader=models,
        _config_manager=cfg_mgr,
    )

    # deepseek: 共享池 used = deepseek($2) + gpt($4) = $6 < $8 (不计独立池 claude $6), team_a = $6 < $10 -> 放行
    eval_ds = evaluate_model_quota("deepseek", config, host, now=now_ts)
    assert eval_ds.pool == "shared"
    assert eval_ds.blocked is False
    scopes_ds = {s.scope: s for s in eval_ds.active_scopes}
    assert set(scopes_ds) == {"shared", "group:team_a"}
    assert scopes_ds["shared"].used == pytest.approx(6.0)

    # claude: isolated($6 < $10), premium($6+$4 = $10 >= $9) -> 因 AND 命中 premium 分组被拦截!
    eval_claude = evaluate_model_quota("claude", config, host, now=now_ts)
    assert eval_claude.pool == "isolated"
    assert eval_claude.blocked is True
    assert [s.scope for s in eval_claude.exceeded_scopes] == ["group:premium"]
    assert "高配组" in eval_claude.reject_reason

    # 失效/缺失模型不崩溃, 降级按 0 消耗计算
    eval_missing = evaluate_model_quota("deleted-model", config, host, now=now_ts)
    assert eval_missing.blocked is False


def test_isolated_first_spillover_and_all_pools_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """isolated_first 先扣独立池, 独立池用尽后溢出结转至共享池; 浮层快照展示全部池且以当前模型优先"""
    layout, models, cfg_mgr, store = _setup_quota_env(tmp_path, monkeypatch)
    now_ts = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc).timestamp()

    # gpt (shared) 消耗 $4; claude (isolated_first, limit=$5) 先消耗 $3
    _append_usage(store, "sp_gpt", "gpt", now_ts - 60, uncached_input=4_000_000)
    _append_usage(store, "sp_claude_1", "claude", now_ts - 50, uncached_input=3_000_000)

    config: dict[str, Any] = {
        "enabled_enforce": True,
        "currency_symbol": "$",
        "price_unit_tokens": 1_000_000,
        "timezone": "UTC",
        "default_pricing": {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 3.0},
        "model_pricing": [],
        "shared_pool": {"enabled": True, "window_type": "day", "window_value": 1, "limit": 10.0},
        "model_policies": [
            {"model": "claude", "pool": "isolated_first", "window_type": "day", "window_value": 1, "limit": 5.0},
            {"model": "deepseek", "pool": "isolated", "window_type": "day", "window_value": 1, "limit": 4.0},
        ],
        "groups": [
            {"id": "team_x", "name": "实验组", "models": ["claude"], "window_type": "day", "window_value": 1, "limit": 15.0},
        ],
    }
    host = StandalonePluginHost("chat_quota", _storage_layout=layout, _model_reader=models, _config_manager=cfg_mgr)

    # 独立池仍有余量 ($3 / $5): claude 不阻断, shared 仅计 gpt ($4), 主环展示 isolated:claude
    eval_1 = evaluate_model_quota("claude", config, host, now=now_ts)
    assert eval_1.pool == "isolated_first"
    assert eval_1.blocked is False
    assert eval_1.primary_scope is not None
    assert eval_1.primary_scope.scope == "isolated:claude"
    scopes_1 = {s.scope: s for s in eval_1.active_scopes}
    assert scopes_1["isolated:claude"].used == pytest.approx(3.0)
    assert scopes_1["shared"].used == pytest.approx(4.0)

    # claude 再消耗 $4 -> 总共 $7 (独立池上限 $5 + 溢出 $2 进入 shared => shared = $4 + $2 = $6 < $10)
    _append_usage(store, "sp_claude_2", "claude", now_ts - 40, uncached_input=4_000_000)
    eval_2 = evaluate_model_quota("claude", config, host, now=now_ts)
    assert eval_2.blocked is False
    assert eval_2.primary_scope is not None
    assert eval_2.primary_scope.scope == "shared"
    scopes_2 = {s.scope: s for s in eval_2.active_scopes}
    assert scopes_2["isolated:claude"].used == pytest.approx(5.0)
    assert scopes_2["isolated:claude"].exceeded is True
    assert scopes_2["shared"].used == pytest.approx(6.0)

    # 前端快照包含全部池与分组 (包括 deepseek 独立池), 且按当前模型关联度排序
    snap = build_frontend_snapshot(
        FrontendViewContext(slot="chat-bar", model_config="claude"),
        config,
        host,
        now=now_ts,
    )
    assert [item["scope"] for item in snap["all_scopes"]] == [
        "isolated:claude",
        "shared",
        "group:team_x",
        "isolated:deepseek",
    ]

    # gpt 再消耗 $4 -> shared = $8(gpt) + $2(claude溢出) = $10 >= $10 => isolated:claude 与 shared 均耗尽, claude 被阻断
    _append_usage(store, "sp_gpt_2", "gpt", now_ts - 30, uncached_input=4_000_000)
    eval_3 = evaluate_model_quota("claude", config, host, now=now_ts)
    assert eval_3.blocked is True
    assert {s.scope for s in eval_3.exceeded_scopes} == {"isolated:claude", "shared"}


def test_multi_window_limits_on_pools_and_groups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享池, 独立池与分组同时配置多条天/周/小时限额时按与(AND)语义生效并正确溢出与展示"""
    layout, models, cfg_mgr, store = _setup_quota_env(tmp_path, monkeypatch)
    # 2026-11-25 15:00 UTC (周三), 同周周一 2026-11-23 10:00 UTC
    now_ts = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc).timestamp()
    monday_ts = datetime(2026, 11, 23, 10, 0, tzinfo=timezone.utc).timestamp()

    # gpt (shared): 本周一消耗 $18, 今日消耗 $8 (日=$8 < $10, 周=$26 >= $25)
    _append_usage(store, "mw_gpt_mon", "gpt", monday_ts, uncached_input=18_000_000)
    _append_usage(store, "mw_gpt_today", "gpt", now_ts - 600, uncached_input=8_000_000)
    # deepseek (isolated: 5小时上限 $3, 日上限 $10): 2小时前消耗 $3.5
    _append_usage(store, "mw_ds_2h", "deepseek", now_ts - 7200, uncached_input=3_500_000)
    # claude (isolated_first: 日上限 $5, 周上限 $20): 本周一消耗 $14, 今日消耗 $6 (今日溢出 $1 到共享池)
    _append_usage(store, "mw_claude_mon", "claude", monday_ts, uncached_input=14_000_000)
    _append_usage(store, "mw_claude_today", "claude", now_ts - 300, uncached_input=6_000_000)

    config: dict[str, Any] = {
        "enabled_enforce": True,
        "currency_symbol": "$",
        "price_unit_tokens": 1_000_000,
        "timezone": "UTC",
        "default_pricing": {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 3.0},
        "model_pricing": [],
        "shared_pool": {
            "enabled": True,
            "hours_limit": {"enabled": False, "window_value": 5, "limit": 5.0},
            "day_limit": {"enabled": True, "window_value": 1, "limit": 10.0},
            "week_limit": {"enabled": True, "window_value": 1, "limit": 25.0},
            "month_limit": {"enabled": False, "window_value": 1, "limit": 75.0},
        },
        "model_policies": [
            {
                "model": "deepseek",
                "pool": "isolated",
                "hours_limit": {"enabled": True, "window_value": 5, "limit": 3.0},
                "day_limit": {"enabled": True, "window_value": 1, "limit": 10.0},
                "week_limit": {"enabled": False, "window_value": 1, "limit": 20.0},
                "month_limit": {"enabled": False, "window_value": 1, "limit": 50.0},
            },
            {
                "model": "claude",
                "pool": "isolated_first",
                "hours_limit": {"enabled": False, "window_value": 5, "limit": 5.0},
                "day_limit": {"enabled": True, "window_value": 1, "limit": 5.0},
                "week_limit": {"enabled": True, "window_value": 1, "limit": 20.0},
                "month_limit": {"enabled": False, "window_value": 1, "limit": 50.0},
            },
        ],
        "groups": [
            {
                "id": "eng",
                "name": "工程组",
                "models": ["gpt", "claude"],
                "hours_limit": {"enabled": False, "window_value": 5, "limit": 10.0},
                "day_limit": {"enabled": True, "window_value": 1, "limit": 15.0},
                "week_limit": {"enabled": False, "window_value": 1, "limit": 30.0},
                "month_limit": {"enabled": True, "window_value": 1, "limit": 50.0},
            },
        ],
    }
    host = StandalonePluginHost("chat_quota", _storage_layout=layout, _model_reader=models, _config_manager=cfg_mgr)

    # deepseek 仅 5h 超限 ($3.5 >= $3, 日=$3.5 < $10) -> 即刻拦截
    eval_ds = evaluate_model_quota("deepseek", config, host, now=now_ts)
    assert eval_ds.blocked is True
    assert [s.scope for s in eval_ds.exceeded_scopes] == ["isolated:deepseek:hours:5"]

    # gpt 共享池日规则未超 ($8 + claude溢出$1 = $9 < $10), 周规则已超 ($26 + $1 = $27 >= $25), eng组未超(月=$46 < $50) -> 仅周规则触发拦截
    eval_gpt = evaluate_model_quota("gpt", config, host, now=now_ts)
    assert eval_gpt.blocked is True
    assert [s.scope for s in eval_gpt.exceeded_scopes] == ["shared:week:1"]

    # claude: 独立池日规则已耗尽 ($6 >= $5 -> 转入共享池$1), 周规则未超 ($20 <= $20 为 >=20! 注意: 周=20>=20 也命中独立池周上限); 共享池周规则已超 -> 阻断
    eval_claude = evaluate_model_quota("claude", config, host, now=now_ts)
    assert eval_claude.blocked is True
    assert {s.scope for s in eval_claude.exceeded_scopes} == {
        "isolated:claude:day:1",
        "isolated:claude:week:1",
        "shared:week:1",
    }

    snap = build_frontend_snapshot(
        FrontendViewContext(slot="chat-bar", model_config="claude"),
        config,
        host,
        now=now_ts,
    )
    assert [item["scope"] for item in snap["all_scopes"]] == [
        "isolated:claude:day:1",
        "isolated:claude:week:1",
        "shared:day:1",
        "shared:week:1",
        "group:eng:day:1",
        "group:eng:month:1",
        "isolated:deepseek:hours:5",
        "isolated:deepseek:day:1",
    ]
    # 调额与重置支持直接定位多规则作用域键 shared:week:1
    from satrap.expend.plugins.chat_quota.engine import find_scope_window_key, record_quota_adjustment

    wkey = find_scope_window_key(config, "shared:week:1", now=now_ts)
    assert wkey.startswith("week:")
    record_quota_adjustment(host, "shared:week:1", 5.0, window_key=wkey, now=now_ts)
    eval_gpt_after = evaluate_model_quota("gpt", config, host, now=now_ts)
    assert eval_gpt_after.blocked is False

    # 停用所有周期开关不崩溃且返回空作用域; 验证 meta.yaml 默认生成四周期对象
    disabled_cfg = {
        **config,
        "shared_pool": {
            "enabled": True,
            "hours_limit": {"enabled": False, "window_value": 5, "limit": 5.0},
            "day_limit": {"enabled": False, "window_value": 1, "limit": 10.0},
            "week_limit": {"enabled": False, "window_value": 1, "limit": 25.0},
            "month_limit": {"enabled": False, "window_value": 1, "limit": 75.0},
        },
        "model_policies": [],
        "groups": [],
    }
    assert evaluate_model_quota("gpt", disabled_cfg, host, now=now_ts).blocked is False
    entry = PluginCatalog(preset_dir=PLUGINS_PRESET_DIR, user_dir=tmp_path / "u").get("chat_quota")
    assert entry is not None
    default_shared = entry.config_schema["shared_pool"].default_value()
    assert set(default_shared) == {"enabled", "hours_limit", "day_limit", "week_limit", "month_limit"}


def test_chat_quota_handler_and_frontend_actions_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """meta.yaml, handlers.py(before_user_send 拦截) 与 frontend.py 4 个动作完整协同工作"""
    layout, models, cfg_mgr, store = _setup_quota_env(tmp_path, monkeypatch)
    now_ts = datetime.now(timezone.utc).timestamp() - 30
    # deepseek 当日已消耗 $12 (超过默认 shared_pool limit=10.0)
    _append_usage(store, "c_over", "deepseek", now_ts, uncached_input=12_000_000)

    catalog = PluginCatalog(preset_dir=PLUGINS_PRESET_DIR, user_dir=tmp_path / "user_plugins")
    entry = catalog.get("chat_quota")
    assert entry is not None
    assert entry.reload_mode == "hot"
    assert entry.frontend is not None
    assert {"chat-bar", "chat-setting", "plugin-detail"} <= set(entry.frontend.slots)
    assert "toggle_enforce" not in entry.frontend.actions
    assert all(comp.display != "collapsed" for comp in entry.frontend.slots["chat-bar"])
    popover_types = {child.type for child in entry.frontend.slots["chat-bar"][0].popover}
    assert popover_types == {"line-item", "progress"}

    # 安装插件到 SimpleSession(chat 环境) 并通过 before_user_send 触发超限拦截
    from satrap.core.APICall.LLMCall import LLM
    from satrap.core.type.plugin.compatibility import PluginCompatibilityError, PluginEnvironment

    embedded_session = SimpleSession(
        "s-embedded",
        LLM(api_key="k", model="deepseek-chat"),
        db_path=str(tmp_path / "embedded.db"),
    )
    with pytest.raises(PluginCompatibilityError):
        embedded_session.install_plugin(str(entry.path))

    session = SimpleSession(
        "s-quota",
        LLM(api_key="k", model="deepseek-chat"),
        db_path=str(tmp_path / "quota.db"),
        plugin_environment=PluginEnvironment("chat"),
    )
    session.model_config = "deepseek"
    session.plugin_model_manager = models
    session.storage_layout = layout
    plugin_inst = session.install_plugin(str(entry.path))
    assert plugin_inst.handlers == {"chat_quota.guard": True}
    guard = session._handlers["chat_quota.guard"]
    from satrap.edictum.simple_session.utils import HandlerConfig, HandlerContext

    ctx = HandlerContext(
        config=HandlerConfig(
            original_input="你好",
            img_urls=None,
            thinking="default",
            max_iterations=4,
            call_id="c1",
            model_config="deepseek",
            model_id="deepseek-chat",
        ),
        text="你好",
    )
    blocked_res = guard.before_user_send("你好", ctx)  # type: ignore[misc]
    assert isinstance(blocked_res, HandlerResult)
    assert blocked_res.action == "reject"
    # session.run 经 before_user_send 短路拒绝且不触发 LLM 网络请求
    assert "已触发额度限额" in session.run("你好")

    # 通过 frontend.py 动作调高 shared 额度 +5 (10 -> 15 > 12), 随即放行
    host = StandalonePluginHost(
        "chat_quota",
        _storage_layout=layout,
        _model_reader=models,
        _config_manager=cfg_mgr,
        _catalog=catalog,
    )
    view_ctx = FrontendViewContext(slot="chat-bar", model_config="deepseek")
    base_cfg = cfg_mgr.load_global("chat_quota", entry.config_schema)

    res_adj = PluginFrontendRuntime.invoke_action(
        entry, "adjust_quota", {"scope": "shared", "delta": 5.0, "reason": "临时扩容"}, view_ctx, config=base_cfg, plugin_host=host
    )
    assert res_adj["ok"] is True
    assert res_adj["data"]["primary_limit"] == pytest.approx(15.0)
    assert guard.before_user_send("你好", ctx) == "你好"  # type: ignore[misc]

    # set_model_pool 切换至 isolated (默认 limit=5 < 12) 后重新触发拦截
    res_pool = PluginFrontendRuntime.invoke_action(
        entry, "set_model_pool", {"model": "deepseek", "pool": "isolated"}, view_ctx, config=base_cfg, plugin_host=host
    )
    assert res_pool["ok"] is True
    assert res_pool["config_updated"] is True
    assert res_pool["data"]["current_pool"] == "isolated"
    blocked_iso = guard.before_user_send("你好", ctx)  # type: ignore[misc]
    assert isinstance(blocked_iso, HandlerResult) and blocked_iso.action == "reject"

    # reset_window 将 isolated:deepseek 当前窗口归零, 即使无新调额也立刻放行
    res_reset = PluginFrontendRuntime.invoke_action(
        entry, "reset_window", {"scope": "isolated:deepseek"}, view_ctx, config=cfg_mgr.load_global("chat_quota", entry.config_schema), plugin_host=host
    )
    assert res_reset["ok"] is True
    assert res_reset["data"]["primary_used"] == pytest.approx(0.0)
    assert guard.before_user_send("你好", ctx) == "你好"  # type: ignore[misc]

    # 通过配置关闭 enabled_enforce 并写入超限用量: 放行且前端正确回读 enabled_enforce=False
    _append_usage(store, "c_over2", "deepseek", now_ts + 20, uncached_input=9_000_000)
    host.config.patch({"enabled_enforce": False})
    snap_enforce_off = build_frontend_snapshot(
        FrontendViewContext(slot="chat-bar", model_config="deepseek"),
        cfg_mgr.load_global("chat_quota", entry.config_schema),
        host,
    )
    assert snap_enforce_off["enabled_enforce"] is False
    assert guard.before_user_send("你好", ctx) == "你好"  # type: ignore[misc]

    # telemetry 关闭时明确标记 telemetry_disabled 警告且不阻塞
    _set_usage_enabled(tmp_path / "telemetry.json", False)
    snap_off = build_frontend_snapshot(
        FrontendViewContext(slot="plugin-detail", model_config="deepseek"),
        cfg_mgr.load_global("chat_quota", entry.config_schema),
        host,
    )
    assert snap_off["telemetry_disabled"] is True
    assert guard.before_user_send("你好", ctx) == "你好"  # type: ignore[misc]
