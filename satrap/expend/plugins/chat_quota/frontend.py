"""
chat_quota 声明式前端数据提供与快捷操作处理模块

所有回调均为同步函数, 在 PluginFrontendRuntime 有界线程池中受超时保护执行
"""
from __future__ import annotations

from typing import Any

from satrap.expend.plugins.chat_quota.engine import (
    POOL_LABELS,
    VALID_POOL_MODES,
    build_frontend_snapshot,
    find_scope_window_key,
    record_quota_adjustment,
    record_window_reset,
)
from satrap.core.plugin_interop.capabilities import PluginHost, StandalonePluginHost
from satrap.core.type.plugin.frontend import FrontendActionResult, FrontendViewContext


def get_frontend_data(
    context: FrontendViewContext,
    config: dict[str, Any],
    *,
    plugin_host: PluginHost | StandalonePluginHost,
) -> dict[str, Any]:
    """
    返回挂载点渲染所需的全部额度快照数据

    参数:
    - context: 只读前端视图上下文
    - config: 当前全局生效配置
    - plugin_host: 宿主能力接口

    返回:
    - 纯 JSON 可序列化字典
    """
    return build_frontend_snapshot(context, config, plugin_host)


def _default_period_fields() -> dict[str, dict[str, Any]]:
    """构造新独立策略条目的四类周期开关默认对象"""
    return {
        "hours_limit": {"enabled": False, "window_value": 5, "limit": 5.0},
        "day_limit": {"enabled": True, "window_value": 1, "limit": 5.0},
        "week_limit": {"enabled": False, "window_value": 1, "limit": 20.0},
        "month_limit": {"enabled": False, "window_value": 1, "limit": 50.0},
    }


def _update_model_pool_policies(
    config: dict[str, Any],
    model_name: str,
    pool: str,
) -> list[dict[str, Any]]:
    """更新或追加指定模型的共享/独立池策略条目"""
    raw_list = config.get("model_policies")
    policies: list[dict[str, Any]] = []
    updated = False
    period_keys = {"hours_limit", "day_limit", "week_limit", "month_limit", "limits", "window_type"}
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            if str(entry.get("model") or "").strip() == model_name:
                entry["pool"] = pool
                if not any(k in entry for k in period_keys):
                    entry.update(_default_period_fields())
                updated = True
            policies.append(entry)
    if not updated:
        policies.append({
            "model": model_name,
            "pool": pool,
            **_default_period_fields(),
        })
    return policies


def invoke_frontend_action(
    action: str,
    params: dict[str, Any],
    context: FrontendViewContext,
    config: dict[str, Any],
    *,
    plugin_host: PluginHost | StandalonePluginHost,
) -> FrontendActionResult:
    """
    执行白名单声明的 chat_quota 前端快捷修改动作

    参数:
    - action: 动作名称
    - params: 已通过 schema 校验的参数字典
    - context: 只读前端视图上下文
    - config: 当前全局生效配置
    - plugin_host: 宿主能力接口

    返回:
    - FrontendActionResult: 包含执行结果与 config_updated 标记
    """
    if action == "set_model_pool":
        target_model = str(params["model"]).strip()
        pool = str(params["pool"]).strip()
        if not target_model:
            raise ValueError("模型名称不能为空")
        if pool not in VALID_POOL_MODES:
            raise ValueError(f"非法池类型: {pool}")
        fresh_cfg = plugin_host.config.get() or config
        policies = _update_model_pool_policies(fresh_cfg, target_model, pool)
        plugin_host.config.patch({"model_policies": policies})
        pool_label = POOL_LABELS.get(pool, pool)
        return FrontendActionResult(
            ok=True,
            message=f"已将 {target_model} 切换至{pool_label}",
            config_updated=True,
        )

    if action == "adjust_quota":
        scope = str(params["scope"]).strip()
        delta = float(params["delta"])
        reason = str(params.get("reason") or "").strip()
        fresh_cfg = plugin_host.config.get() or config
        window_key = find_scope_window_key(fresh_cfg, scope)
        record_quota_adjustment(plugin_host, scope, delta, window_key=window_key, reason=reason)
        sign = "+" if delta >= 0 else ""
        return FrontendActionResult(
            ok=True,
            message=f"已调整 {scope} 当前窗口额度 ({sign}{delta:.2f})",
            config_updated=False,
        )

    if action == "reset_window":
        scope = str(params["scope"]).strip()
        fresh_cfg = plugin_host.config.get() or config
        window_key = find_scope_window_key(fresh_cfg, scope)
        record_window_reset(plugin_host, scope, window_key=window_key)
        return FrontendActionResult(
            ok=True,
            message=f"已将 {scope} 当前窗口已用额度归零重新统计",
            config_updated=False,
        )

    raise ValueError(f"不支持的前端动作: {action}")
