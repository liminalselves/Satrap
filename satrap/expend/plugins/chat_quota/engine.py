"""
Chat 额度限额引擎: 窗口切分, 四维 Token 定价, 共享/独立池与多分组与(AND)求值

纯宿主只读查询驱动:
- 消费统计全部来源于 Telemetry (buckets + edges + pending), 不在模型调用链引入额外 hook
- 窗口偏移与重置基线独立存放在插件专属目录 adjustments.json, 不污染原始配置或遥测日志
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import time

from satrap.core.plugin_interop.capabilities import PluginHost, StandalonePluginHost
from satrap.core.plugin_interop.telemetry import ModelUsageSummary
from satrap.core.type.plugin.frontend import FrontendViewContext

from satrap.core.log import logger

ADJUSTMENTS_FILE = "adjustments.json"
"""持久化窗口调额偏移与重置时间戳的插件存储文件名"""

VALID_WINDOW_TYPES = frozenset({"hours", "day", "week", "month"})
"""受支持的时间窗口类型集合"""


@dataclass(frozen=True)
class WindowBounds:
    """单个限额池在指定时区下的统计窗口边界"""

    window_type: str
    """窗口类型 (hours / day / week / month)"""
    window_value: int
    """窗口长度正整数"""
    window_key: str
    """当前周期稳定标识, 用于对齐自然周期调额和重置记录"""
    start_ts: float
    """窗口起始 UTC 时间戳 (秒)"""
    end_ts: float
    """查询结束 UTC 时间戳 (秒)"""
    reset_at_ts: float | None
    """自然周期下一次重置 UTC 时间戳, 滚动窗口为 None"""
    description: str
    """面向前端的简明中文窗口描述"""


@dataclass(frozen=True)
class TokenPricing:
    """单个模型的四维 Token 单价定义"""

    input: float
    """非缓存输入 (Uncached Input) 单价"""
    cache_read: float
    """缓存命中读取 (Cache Read) 单价"""
    cache_write: float
    """缓存写入创建 (Cache Write) 单价"""
    output: float
    """模型输出 (Output) 单价"""


@dataclass(frozen=True)
class ScopeQuotaStatus:
    """单个共享池, 独立池或分组的实时额度求值结果"""

    scope: str
    """唯一作用域键名 (shared / isolated:<model> / group:<id>)"""
    kind: str
    """作用域类别 (shared / isolated / group)"""
    label: str
    """展示名称"""
    models: tuple[str, ...]
    """纳入本作用域统计的逻辑模型名称列表"""
    window_type: str
    """窗口类型"""
    window_value: int
    """窗口长度"""
    window_key: str
    """窗口周期标识"""
    window_desc: str
    """窗口说明文案"""
    base_limit: float
    """配置中声明的基础额度上限"""
    delta: float
    """当前窗口人工增减额度偏移量"""
    effective_limit: float
    """生效额度上限 = max(0, base_limit + delta)"""
    used: float
    """当前窗口内已消耗费用"""
    remaining: float
    """当前窗口剩余可用费用 = max(0, effective_limit - used)"""
    ratio: float
    """当前已用占比 (0.0 - inf)"""
    exceeded: bool
    """是否已达到或超出有效限额"""
    reset_at_ts: float | None
    """下一次自然窗口重置时间戳"""


@dataclass(frozen=True)
class QuotaEvaluation:
    """指定模型在当前配置下的与(AND)限额求值结果"""

    model: str
    """被评估的逻辑模型配置名"""
    pool: str
    """该模型当前归属的池类型 (shared 或 isolated)"""
    enabled_enforce: bool
    """是否启用发送拦截"""
    telemetry_disabled: bool
    """宿主使用量遥测是否处于关闭状态"""
    blocked: bool
    """是否应当拦截发送 (enabled_enforce 且任意活跃作用域超限)"""
    active_scopes: tuple[ScopeQuotaStatus, ...]
    """当前模型受约束的所有作用域列表"""
    exceeded_scopes: tuple[ScopeQuotaStatus, ...]
    """其中已超限的作用域列表"""
    primary_scope: ScopeQuotaStatus | None
    """利用率最高的主展示作用域"""
    reject_reason: str
    """若 blocked 为 True 时的用户可见拒绝原因"""


def _safe_float(raw: object, default: float = 0.0) -> float:
    """安全转换配置或存储数值为有限浮点数"""
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return float(str(raw))
    except ValueError:
        return default


def _safe_int(raw: object, default: int = 1, minimum: int = 1) -> int:
    """安全转换配置整数并钳位最小值"""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        return max(minimum, int(raw))   # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _resolve_timezone(tz_name: str) -> ZoneInfo | timezone:
    """解析 IANA 时区, 非法时记警告并回退 UTC"""
    name = tz_name.strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        logger.warning(f"[chat_quota] 时区无效 '{name}', 已回退至 UTC")
        return timezone.utc


def _subtract_months(year: int, month: int, count: int) -> tuple[int, int]:
    """计算倒退指定自然月数后的 (年, 月)"""
    total = year * 12 + (month - 1) - count
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def _add_months(year: int, month: int, count: int) -> tuple[int, int]:
    """计算前进指定自然月数后的 (年, 月)"""
    total = year * 12 + (month - 1) + count
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def compute_window(
    window_type: str,
    window_value: int,
    tz_name: str,
    *,
    now: float | None = None,
) -> WindowBounds:
    """
    计算滚动小时或自然日/周/月的精确时间戳窗口

    参数:
    - window_type: hours / day / week / month
    - window_value: 周期数量正整数
    - tz_name: IANA 时区名称
    - now: 可选参考 UTC 秒级时间戳, 默认取当前时间

    返回:
    - WindowBounds: 含起止时间戳, 周期键与展示描述
    """
    wtype = window_type if window_type in VALID_WINDOW_TYPES else "day"
    wval = max(1, int(window_value))
    now_ts = time.time() if now is None else float(now)
    tz = _resolve_timezone(tz_name)
    local_now = datetime.fromtimestamp(now_ts, tz=tz)

    if wtype == "hours":
        start_ts = now_ts - float(wval) * 3600.0
        return WindowBounds(
            window_type="hours",
            window_value=wval,
            window_key=f"hours:{wval}",
            start_ts=start_ts,
            end_ts=now_ts,
            reset_at_ts=None,
            description=f"近 {wval} 小时",
        )

    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if wtype == "day":
        start_dt = day_start - timedelta(days=wval - 1)
        next_reset = day_start + timedelta(days=1)
        desc = "今日" if wval == 1 else f"近 {wval} 个自然日"
        key = f"day:{start_dt.date().isoformat()}:{wval}"
        return WindowBounds("day", wval, key, start_dt.timestamp(), now_ts, next_reset.timestamp(), desc)

    if wtype == "week":
        monday = day_start - timedelta(days=day_start.weekday())
        start_dt = monday - timedelta(weeks=wval - 1)
        next_reset = monday + timedelta(weeks=1)
        iso_year, iso_week, _ = start_dt.isocalendar()
        desc = "本周" if wval == 1 else f"近 {wval} 个自然周"
        key = f"week:{iso_year:04d}-W{iso_week:02d}:{wval}"
        return WindowBounds("week", wval, key, start_dt.timestamp(), now_ts, next_reset.timestamp(), desc)

    cur_month_start = day_start.replace(day=1)
    s_year, s_month = _subtract_months(cur_month_start.year, cur_month_start.month, wval - 1)
    start_dt = cur_month_start.replace(year=s_year, month=s_month)
    n_year, n_month = _add_months(cur_month_start.year, cur_month_start.month, 1)
    next_reset = cur_month_start.replace(year=n_year, month=n_month)
    desc = "本月" if wval == 1 else f"近 {wval} 个自然月"
    key = f"month:{s_year:04d}-{s_month:02d}:{wval}"
    return WindowBounds("month", wval, key, start_dt.timestamp(), now_ts, next_reset.timestamp(), desc)


def resolve_pricing(config: Mapping[str, Any], model_name: str) -> TokenPricing:
    """
    解析指定模型的四维单价, 未命中独立定价时回退 default_pricing

    参数:
    - config: chat_quota 全局有效配置
    - model_name: 逻辑模型配置名

    返回:
    - TokenPricing: 四个维度的单价对象
    """
    default_raw = config.get("default_pricing")
    base = default_raw if isinstance(default_raw, Mapping) else {}
    fallback = TokenPricing(
        input=max(0.0, _safe_float(base.get("input"), 1.0)),
        cache_read=max(0.0, _safe_float(base.get("cache_read"), 0.1)),
        cache_write=max(0.0, _safe_float(base.get("cache_write"), 1.25)),
        output=max(0.0, _safe_float(base.get("output"), 3.0)),
    )
    entries = config.get("model_pricing")
    if isinstance(entries, list):
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("model") or "").strip() == model_name:
                return TokenPricing(
                    input=max(0.0, _safe_float(item.get("input"), fallback.input)),
                    cache_read=max(0.0, _safe_float(item.get("cache_read"), fallback.cache_read)),
                    cache_write=max(0.0, _safe_float(item.get("cache_write"), fallback.cache_write)),
                    output=max(0.0, _safe_float(item.get("output"), fallback.output)),
                )
    return fallback


def calculate_cost(
    usage: ModelUsageSummary | None,
    pricing: TokenPricing,
    price_unit_tokens: int,
) -> float:
    """
    按四维用量与单价计算费用:
    (uncached_input * input + cache_read * cache_read + cache_write * cache_write + output * output) / unit

    参数:
    - usage: Telemetry 聚合用量对象, None 表示 0 消耗
    - pricing: 四维单价
    - price_unit_tokens: 计价基准 Token 数 (正整数)

    返回:
    - float: 计算出的费用金额
    """
    if usage is None:
        return 0.0
    unit = max(1, int(price_unit_tokens))
    # 兼容未归一化场景: 若 uncached_input 与 input 均为 0 则返回 0, 否则优先采用 uncached_input_tokens
    uncached = usage.uncached_input_tokens
    if uncached == 0 and usage.input_tokens > 0 and usage.cached_tokens < usage.input_tokens:
        uncached = max(0, usage.input_tokens - usage.cached_tokens)
    total = (
        float(uncached) * pricing.input
        + float(usage.cached_tokens) * pricing.cache_read
        + float(usage.cache_write_tokens) * pricing.cache_write
        + float(usage.output_tokens) * pricing.output
    )
    return max(0.0, total / float(unit))


def _load_adjustments(plugin_host: PluginHost | StandalonePluginHost) -> dict[str, Any]:
    """从插件专属存储读取窗口偏移与重置基线"""
    raw = plugin_host.storage.read_json(ADJUSTMENTS_FILE, default={"resets": {}, "deltas": {}})
    if not isinstance(raw, dict):
        return {"resets": {}, "deltas": {}}
    raw_resets = raw.get("resets")
    raw_deltas = raw.get("deltas")
    resets: dict[str, Any] = dict(cast(Mapping[str, Any], raw_resets)) if isinstance(raw_resets, Mapping) else {}
    deltas: dict[str, Any] = dict(cast(Mapping[str, Any], raw_deltas)) if isinstance(raw_deltas, Mapping) else {}
    return {"resets": resets, "deltas": deltas}


def _save_adjustments(plugin_host: PluginHost | StandalonePluginHost, payload: dict[str, Any]) -> None:
    """原子保存窗口偏移与重置基线"""
    plugin_host.storage.write_json_atomic(ADJUSTMENTS_FILE, payload)


def record_quota_adjustment(
    plugin_host: PluginHost | StandalonePluginHost,
    scope: str,
    delta: float,
    *,
    window_key: str,
    reason: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """
    记录一次当前窗口的临时额度增减

    参数:
    - plugin_host: 插件宿主接口
    - scope: 目标范围标识
    - delta: 增减金额
    - window_key: 当前窗口周期键
    - reason: 可选备注
    - now: 可选参考时间戳

    返回:
    - 更新后的 adjustments 文档
    """
    now_ts = time.time() if now is None else float(now)
    data = _load_adjustments(plugin_host)
    entries = list(data["deltas"].get(scope, []))
    entries.append({
        "window_key": window_key,
        "delta": float(delta),
        "reason": reason.strip(),
        "ts": now_ts,
    })
    # 仅保留最近 50 条记录避免单 scope 无限膨胀
    data["deltas"][scope] = entries[-50:]
    _save_adjustments(plugin_host, data)
    return data


def record_window_reset(
    plugin_host: PluginHost | StandalonePluginHost,
    scope: str,
    *,
    window_key: str,
    now: float | None = None,
) -> dict[str, Any]:
    """
    记录指定范围的窗口归零起算时间戳 (不修改底层遥测日志)

    参数:
    - plugin_host: 插件宿主接口
    - scope: 目标范围标识
    - window_key: 当前窗口周期键
    - now: 可选重置时间戳

    返回:
    - 更新后的 adjustments 文档
    """
    now_ts = time.time() if now is None else float(now)
    data = _load_adjustments(plugin_host)
    data["resets"][scope] = {
        "window_key": window_key,
        "reset_ts": now_ts,
    }
    _save_adjustments(plugin_host, data)
    return data


def _scope_adjustment_state(
    adjustments: dict[str, Any],
    scope: str,
    bounds: WindowBounds,
) -> tuple[float, float]:
    """计算指定作用域在本窗口内生效的查询起始时间与额度偏移之和"""
    effective_start = bounds.start_ts
    reset_entry = adjustments.get("resets", {}).get(scope)
    if isinstance(reset_entry, dict):
        reset_ts = _safe_float(reset_entry.get("reset_ts"), 0.0)
        reset_key = str(reset_entry.get("window_key") or "")
        applies = (bounds.window_type == "hours" and reset_ts > bounds.start_ts) or (
            reset_key == bounds.window_key and reset_ts > bounds.start_ts
        )
        if applies and reset_ts > effective_start:
            effective_start = reset_ts

    delta_sum = 0.0
    for item in adjustments.get("deltas", {}).get(scope, []):
        if not isinstance(item, dict):
            continue
        item_ts = _safe_float(item.get("ts"), 0.0)
        item_key = str(item.get("window_key") or "")
        if bounds.window_type == "hours":
            if item_ts >= bounds.start_ts:
                delta_sum += _safe_float(item.get("delta"), 0.0)
        elif item_key == bounds.window_key:
            delta_sum += _safe_float(item.get("delta"), 0.0)
    return effective_start, delta_sum


def _collect_known_models(
    config: Mapping[str, Any],
    plugin_host: PluginHost | StandalonePluginHost,
    extra_models: tuple[str, ...] = (),
) -> list[str]:
    """汇总目录模型, 配置引用的模型与请求上下文模型并保持确定顺序"""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        cleaned = name.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)

    for item in plugin_host.models.list_models("llm"):
        _add(item.name)
    for list_key in ("model_policies", "model_pricing"):
        rows = config.get(list_key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, Mapping):
                    _add(str(row.get("model") or ""))
    groups = config.get("groups")
    if isinstance(groups, list):
        for grp in groups:
            if isinstance(grp, Mapping) and isinstance(grp.get("models"), list):
                for m in grp["models"]:
                    _add(str(m or ""))
    for m in extra_models:
        _add(m)
    return ordered


def _model_policy_map(config: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """构造模型名称到独立策略条目的映射"""
    out: dict[str, Mapping[str, Any]] = {}
    rows = config.get("model_policies")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, Mapping):
                name = str(row.get("model") or "").strip()
                if name:
                    out[name] = row
    return out


VALID_POOL_MODES = frozenset({"isolated_first", "isolated", "shared"})
"""受支持的模型额度池模式集合"""

POOL_LABELS: dict[str, str] = {
    "isolated_first": "先独立后共享",
    "isolated": "仅独立池",
    "shared": "共享池",
}
"""模型额度池模式展示名称映射"""


def _normalize_pool_mode(raw: object, *, has_policy: bool) -> str:
    """规范化模型所属池策略, 独立策略条目未显式指定时默认先独立后共享"""
    val = str(raw or "").strip()
    if val in VALID_POOL_MODES:
        return val
    return "isolated_first" if has_policy else "shared"


def _evaluate_scopes(
    scope_specs: list[dict[str, Any]],
    config: Mapping[str, Any],
    plugin_host: PluginHost | StandalonePluginHost,
    *,
    now_ts: float,
    telemetry_enabled: bool,
    shared_pool_enabled: bool = True,
) -> tuple[list[ScopeQuotaStatus], dict[str, ModelUsageSummary]]:
    """按窗口去重查询 Telemetry 并计算各作用域状态 (支持先独立后共享溢出结转), 同时返回当日参考明细"""
    tz_name = str(config.get("timezone") or "Asia/Shanghai")
    unit = _safe_int(config.get("price_unit_tokens"), 1_000_000, minimum=1)
    adjustments = _load_adjustments(plugin_host)
    usage_cache: dict[float, dict[str, ModelUsageSummary]] = {}
    pricing_cache: dict[str, TokenPricing] = {}

    def _query_window(start_ts: float) -> dict[str, ModelUsageSummary]:
        if not telemetry_enabled:
            return {}
        if start_ts not in usage_cache:
            usage_cache[start_ts] = plugin_host.telemetry.query_llm_usage(
                start=start_ts,
                end=now_ts,
                service="chat",
                model_configs=None,
            )
        return usage_cache[start_ts]

    def _cost_for_model(usage_map: dict[str, ModelUsageSummary], model_name: str) -> float:
        summary = usage_map.get(model_name)
        if summary is None:
            return 0.0
        if model_name not in pricing_cache:
            pricing_cache[model_name] = resolve_pricing(config, model_name)
        return calculate_cost(summary, pricing_cache[model_name], unit)

    # 先求值独立池再求值共享池与分组, 以便汇总 isolated_first 的溢出消耗
    ordered_specs = [s for s in scope_specs if s["kind"] == "isolated"] + [
        s for s in scope_specs if s["kind"] != "isolated"
    ]
    isolated_overflow: dict[str, float] = {}
    status_by_scope: dict[str, ScopeQuotaStatus] = {}

    for spec in ordered_specs:
        scope_key = str(spec["scope"])
        kind = str(spec["kind"])
        bounds = compute_window(
            str(spec["window_type"]),
            _safe_int(spec["window_value"], 1, minimum=1),
            tz_name,
            now=now_ts,
        )
        eff_start, delta_sum = _scope_adjustment_state(adjustments, scope_key, bounds)
        usage_by_model = _query_window(eff_start)
        models = tuple(spec["models"])
        base_limit = max(0.0, _safe_float(spec["limit"], 0.0))
        effective_limit = max(0.0, base_limit + delta_sum)
        window_desc = bounds.description

        if kind == "isolated":
            model_name = models[0]
            raw_used = _cost_for_model(usage_by_model, model_name)
            pool_mode = str(spec.get("pool_mode") or "isolated")
            if pool_mode == "isolated_first" and shared_pool_enabled:
                overflow = max(0.0, raw_used - effective_limit)
                if overflow > isolated_overflow.get(model_name, 0.0):
                    isolated_overflow[model_name] = overflow
                used = min(raw_used, effective_limit)
                exceeded = telemetry_enabled and (raw_used >= effective_limit)
                if exceeded and overflow > 0:
                    window_desc = f"{bounds.description} · 已转入共享池"
            else:
                used = raw_used
                exceeded = telemetry_enabled and (raw_used >= effective_limit)
        elif kind == "shared":
            direct_models = tuple(spec.get("direct_models") or ())
            spillover_models = tuple(spec.get("spillover_models") or ())
            used = sum(_cost_for_model(usage_by_model, m) for m in direct_models)
            for m in spillover_models:
                overflow = isolated_overflow.get(m, 0.0)
                if overflow > 0:
                    used += min(_cost_for_model(usage_by_model, m), overflow)
            exceeded = telemetry_enabled and (used >= effective_limit)
        else:
            used = sum(_cost_for_model(usage_by_model, m) for m in models)
            exceeded = telemetry_enabled and (used >= effective_limit)

        remaining = max(0.0, effective_limit - used)
        ratio = (used / effective_limit) if effective_limit > 0 else (1.0 if used > 0 or telemetry_enabled else 0.0)
        status_by_scope[scope_key] = ScopeQuotaStatus(
            scope=scope_key,
            kind=kind,
            label=str(spec["label"]),
            models=models,
            window_type=bounds.window_type,
            window_value=bounds.window_value,
            window_key=bounds.window_key,
            window_desc=window_desc,
            base_limit=round(base_limit, 6),
            delta=round(delta_sum, 6),
            effective_limit=round(effective_limit, 6),
            used=round(used, 6),
            remaining=round(remaining, 6),
            ratio=round(ratio, 6),
            exceeded=exceeded,
            reset_at_ts=bounds.reset_at_ts,
        )

    statuses = [status_by_scope[str(spec["scope"])] for spec in scope_specs]
    day_bounds = compute_window("day", 1, tz_name, now=now_ts)
    breakdown_usage = _query_window(day_bounds.start_ts)
    return statuses, breakdown_usage


def _rule_label_suffix(window_type: str, window_value: int) -> str:
    """生成多规则场景下的周期简短展示标签"""
    wtype = window_type if window_type in VALID_WINDOW_TYPES else "day"
    wval = max(1, int(window_value))
    if wtype == "hours":
        return f"{wval}小时"
    if wtype == "day":
        return "日" if wval == 1 else f"{wval}日"
    if wtype == "week":
        return "周" if wval == 1 else f"{wval}周"
    return "月" if wval == 1 else f"{wval}月"


_PERIOD_FIELD_DEFS: tuple[tuple[str, str, int], ...] = (
    ("hours_limit", "hours", 5),
    ("day_limit", "day", 1),
    ("week_limit", "week", 1),
    ("month_limit", "month", 1),
)
"""四类固定周期开关字段与默认窗口定义, 结构上避免同周期重复配置"""


def _extract_limit_rules(
    entry: Mapping[str, Any],
    *,
    default_window_type: str,
    default_limit: float,
) -> list[dict[str, Any]]:
    """
    提取限额池或分组的多条周期限额规则;
    优先读取四类固定周期开关字段 (hours_limit / day_limit / week_limit / month_limit),
    同时兼容旧版 limits 数组及单条扁平字段

    参数:
    - entry: shared_pool, model_policies 项或 groups 项字典
    - default_window_type: 缺省周期类型
    - default_limit: 缺省上限金额

    返回:
    - 规范化后的已启用限额规则列表, 每项包含 tag, suffix, window_type, window_value, limit
    """
    raw_rules: list[dict[str, Any]] = []
    if any(field_key in entry for field_key, _, _ in _PERIOD_FIELD_DEFS):
        for field_key, wtype, default_val in _PERIOD_FIELD_DEFS:
            sub = entry.get(field_key)
            if not isinstance(sub, Mapping) or not bool(sub.get("enabled", False)):
                continue
            wval = _safe_int(sub.get("window_value"), default_val, minimum=1)
            limit_val = max(0.0, _safe_float(sub.get("limit"), default_limit))
            raw_rules.append({"window_type": wtype, "window_value": wval, "limit": limit_val})
        if not raw_rules:
            return []
    else:
        limits_raw = entry.get("limits")
        if isinstance(limits_raw, list) and limits_raw:
            for item in cast(list[object], limits_raw):
                if not isinstance(item, Mapping):
                    continue
                if item.get("enabled") is False:
                    continue
                wtype = str(item.get("window_type") or default_window_type).strip()
                if wtype not in VALID_WINDOW_TYPES:
                    wtype = default_window_type
                wval = _safe_int(item.get("window_value"), 1, minimum=1)
                limit_val = max(0.0, _safe_float(item.get("limit"), default_limit))
                raw_rules.append({"window_type": wtype, "window_value": wval, "limit": limit_val})

        if not raw_rules:
            wtype = str(entry.get("window_type") or default_window_type).strip()
            if wtype not in VALID_WINDOW_TYPES:
                wtype = default_window_type
            wval = _safe_int(entry.get("window_value"), 1, minimum=1)
            limit_val = max(0.0, _safe_float(entry.get("limit"), default_limit))
            raw_rules.append({"window_type": wtype, "window_value": wval, "limit": limit_val})

    seen_tags: dict[str, int] = {}
    rules: list[dict[str, Any]] = []
    for item in raw_rules:
        base_tag = f"{item['window_type']}:{item['window_value']}"
        count = seen_tags.get(base_tag, 0) + 1
        seen_tags[base_tag] = count
        tag = base_tag if count == 1 else f"{base_tag}#{count}"
        suffix = _rule_label_suffix(str(item["window_type"]), int(item["window_value"]))
        if count > 1:
            suffix = f"{suffix}#{count}"
        rules.append({**item, "tag": tag, "suffix": suffix})
    return rules


def find_scope_window_key(
    config: Mapping[str, Any],
    scope: str,
    *,
    now: float | None = None,
) -> str:
    """查找指定作用域名称对应的当前周期 window_key, 未知范围抛 ValueError"""
    tz_name = str(config.get("timezone") or "Asia/Shanghai")
    now_ts = time.time() if now is None else float(now)
    extra: list[str] = []
    if scope.startswith("isolated:"):
        parts = scope[len("isolated:"):].split(":", 1)
        if parts[0]:
            extra.append(parts[0])
    known = list(_model_policy_map(config))
    for item in extra:
        if item not in known:
            known.append(item)
    specs, _, _ = _build_all_scope_specs(config, known)
    for spec in specs:
        if spec["scope"] == scope:
            bounds = compute_window(
                str(spec["window_type"]),
                _safe_int(spec["window_value"], 1, minimum=1),
                tz_name,
                now=now_ts,
            )
            return bounds.window_key
    raise ValueError(f"无效或未找到额度范围: {scope}")


def _build_all_scope_specs(
    config: Mapping[str, Any],
    known_models: list[str],
) -> tuple[list[dict[str, Any]], dict[str, str], bool]:
    """生成全部配置的作用域定义 (支持每池/每分组同时多条周期限额), 模型归属策略映射及共享池启用标志"""
    policies = _model_policy_map(config)
    model_pools: dict[str, str] = {}
    for m in known_models:
        p = policies.get(m)
        model_pools[m] = _normalize_pool_mode(p.get("pool") if p is not None else None, has_policy=p is not None)

    specs: list[dict[str, Any]] = []
    shared_raw = config.get("shared_pool")
    shared_cfg: Mapping[str, Any] = cast(Mapping[str, Any], shared_raw) if isinstance(shared_raw, Mapping) else {}
    shared_enabled = bool(shared_cfg.get("enabled", True))
    if shared_enabled:
        direct_shared = tuple(m for m in known_models if model_pools.get(m, "shared") == "shared")
        spillover_models = tuple(m for m in known_models if model_pools.get(m) == "isolated_first")
        shared_rules = _extract_limit_rules(shared_cfg, default_window_type="day", default_limit=10.0)
        multi = len(shared_rules) > 1
        for rule in shared_rules:
            specs.append({
                "scope": f"shared:{rule['tag']}" if multi else "shared",
                "kind": "shared",
                "label": f"共享池 · {rule['suffix']}" if multi else "共享池",
                "models": direct_shared + spillover_models,
                "direct_models": direct_shared,
                "spillover_models": spillover_models,
                "window_type": rule["window_type"],
                "window_value": rule["window_value"],
                "limit": rule["limit"],
            })

    for m in known_models:
        pool_mode = model_pools.get(m, "shared")
        if pool_mode in {"isolated_first", "isolated"}:
            p = policies[m]
            iso_rules = _extract_limit_rules(p, default_window_type="day", default_limit=5.0)
            multi = len(iso_rules) > 1
            for rule in iso_rules:
                specs.append({
                    "scope": f"isolated:{m}:{rule['tag']}" if multi else f"isolated:{m}",
                    "kind": "isolated",
                    "pool_mode": pool_mode,
                    "label": f"独立池 · {m} · {rule['suffix']}" if multi else f"独立池 · {m}",
                    "models": (m,),
                    "window_type": rule["window_type"],
                    "window_value": rule["window_value"],
                    "limit": rule["limit"],
                })

    groups_raw = config.get("groups")
    groups: list[object] = list(cast(list[object], groups_raw)) if isinstance(groups_raw, list) else []
    for grp in groups:
        if not isinstance(grp, Mapping):
            continue
        gid = str(grp.get("id") or "").strip()
        if not gid:
            continue
        gname = str(grp.get("name") or gid).strip()
        models_raw = grp.get("models")
        raw_models: list[object] = list(cast(list[object], models_raw)) if isinstance(models_raw, list) else []
        gmodels = tuple(str(m).strip() for m in raw_models if str(m or "").strip())
        grp_rules = _extract_limit_rules(grp, default_window_type="month", default_limit=20.0)
        multi = len(grp_rules) > 1
        for rule in grp_rules:
            specs.append({
                "scope": f"group:{gid}:{rule['tag']}" if multi else f"group:{gid}",
                "kind": "group",
                "label": f"分组 · {gname} · {rule['suffix']}" if multi else f"分组 · {gname}",
                "models": gmodels,
                "window_type": rule["window_type"],
                "window_value": rule["window_value"],
                "limit": rule["limit"],
            })

    return specs, model_pools, shared_enabled


def _select_active_scopes(
    target_model: str,
    pool: str,
    all_statuses: list[ScopeQuotaStatus],
) -> tuple[list[ScopeQuotaStatus], list[ScopeQuotaStatus], list[ScopeQuotaStatus], list[ScopeQuotaStatus]]:
    """筛选指定模型受约束的作用域列表, 并按独立池、共享池与匹配分组归类"""
    iso_statuses: list[ScopeQuotaStatus] = []
    shared_statuses: list[ScopeQuotaStatus] = []
    group_statuses: list[ScopeQuotaStatus] = []
    active: list[ScopeQuotaStatus] = []
    for item in all_statuses:
        if item.kind == "isolated" and item.models == (target_model,):
            iso_statuses.append(item)
            active.append(item)
        elif item.kind == "shared" and pool in {"shared", "isolated_first"}:
            shared_statuses.append(item)
            active.append(item)
        elif item.kind == "group" and target_model in item.models:
            group_statuses.append(item)
            active.append(item)
    return active, iso_statuses, shared_statuses, group_statuses


def _pick_primary_scope(
    pool: str,
    active_statuses: list[ScopeQuotaStatus],
    iso_statuses: list[ScopeQuotaStatus],
    shared_statuses: list[ScopeQuotaStatus],
    group_statuses: list[ScopeQuotaStatus],
    fallback_scopes: list[ScopeQuotaStatus],
) -> ScopeQuotaStatus | None:
    """选择在对话栏环形进度上最先展示的主作用域 (先独立后共享策略在独立池均有余量时优先展示独立池)"""
    if pool == "isolated_first" and iso_statuses:
        iso_exhausted = any(item.exceeded for item in iso_statuses)
        if not iso_exhausted:
            candidates = [*iso_statuses, *group_statuses]
            return max(candidates, key=lambda item: (item.ratio, item.kind == "isolated", item.used))
        if shared_statuses:
            candidates = [*shared_statuses, *group_statuses]
            return max(candidates, key=lambda item: (item.ratio, item.used))
    pool_set = active_statuses or fallback_scopes
    return max(pool_set, key=lambda item: (item.ratio, item.used)) if pool_set else None


def evaluate_model_quota(
    model_name: str,
    config: Mapping[str, Any],
    plugin_host: PluginHost | StandalonePluginHost,
    *,
    now: float | None = None,
) -> QuotaEvaluation:
    """
    按先独立后共享 / 仅独立 / 仅共享池以及多窗口、多分组与(AND)语义评估模型额度状态

    参数:
    - model_name: 逻辑模型配置名
    - config: chat_quota 全局有效配置
    - plugin_host: 宿主接口
    - now: 可选参考 UTC 时间戳

    返回:
    - QuotaEvaluation: 包含是否阻止, 所有适用作用域及高优先级主作用域
    """
    now_ts = time.time() if now is None else float(now)
    target_model = model_name.strip()
    telemetry_enabled = plugin_host.telemetry.usage_enabled()
    enforce = bool(config.get("enabled_enforce", True))
    currency = str(config.get("currency_symbol") or "$")
    known_models = _collect_known_models(config, plugin_host, extra_models=(target_model,) if target_model else ())
    all_specs, model_pools, shared_enabled = _build_all_scope_specs(config, known_models)
    pool = model_pools.get(target_model, "shared")

    needed_specs = [
        spec for spec in all_specs
        if (spec["kind"] == "isolated" and spec["models"] == (target_model,))
        or (spec["kind"] == "shared" and pool in {"shared", "isolated_first"})
        or (pool in {"shared", "isolated_first"} and spec["kind"] == "isolated" and spec.get("pool_mode") == "isolated_first")
        or (spec["kind"] == "group" and target_model in spec["models"])
    ]
    evaluated_statuses, _ = _evaluate_scopes(
        needed_specs,
        config,
        plugin_host,
        now_ts=now_ts,
        telemetry_enabled=telemetry_enabled,
        shared_pool_enabled=shared_enabled,
    )
    active_statuses, iso_statuses, shared_statuses, group_statuses = _select_active_scopes(
        target_model, pool, evaluated_statuses
    )

    exceeded_pool: list[ScopeQuotaStatus] = []
    if telemetry_enabled:
        iso_exceeded = [item for item in iso_statuses if item.exceeded]
        shared_exceeded = [item for item in shared_statuses if item.exceeded]
        if pool == "isolated_first":
            if iso_exceeded:
                if shared_statuses:
                    if shared_exceeded:
                        exceeded_pool = [*iso_exceeded, *shared_exceeded]
                else:
                    exceeded_pool = iso_exceeded
        elif pool == "isolated":
            exceeded_pool = iso_exceeded
        else:
            exceeded_pool = shared_exceeded

    exceeded_groups = [item for item in group_statuses if item.exceeded]
    exceeded = tuple(exceeded_pool + exceeded_groups)
    blocked = enforce and telemetry_enabled and bool(exceeded)
    primary = _pick_primary_scope(pool, active_statuses, iso_statuses, shared_statuses, group_statuses, [])

    reject_reason = ""
    if blocked:
        parts = [f"{item.label} ({currency}{item.used:.2f} / {currency}{item.effective_limit:.2f})" for item in exceeded]
        reject_reason = f"模型 {target_model or '当前模型'} 已触发额度限额: {'; '.join(parts)}"

    return QuotaEvaluation(
        model=target_model,
        pool=pool,
        enabled_enforce=enforce,
        telemetry_disabled=not telemetry_enabled,
        blocked=blocked,
        active_scopes=tuple(active_statuses),
        exceeded_scopes=exceeded,
        primary_scope=primary,
        reject_reason=reject_reason,
    )


def _format_money(value: float, currency: str) -> str:
    """格式化金额展示字符串"""
    return f"{currency}{value:.2f}"


def _serialize_scope(item: ScopeQuotaStatus, currency: str) -> dict[str, Any]:
    """将 ScopeQuotaStatus 转为前端纯 JSON 结构"""
    delta_sign = "+" if item.delta >= 0 else ""
    return {
        **asdict(item),
        "remaining_text": _format_money(item.remaining, currency),
        "used_text": _format_money(item.used, currency),
        "limit_text": _format_money(item.effective_limit, currency),
        "delta_text": f"{delta_sign}{_format_money(item.delta, currency)}",
    }


def build_frontend_snapshot(
    context: FrontendViewContext,
    config: Mapping[str, Any],
    plugin_host: PluginHost | StandalonePluginHost,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """
    构造面向 chat-bar / chat-setting / plugin-detail 挂载点的标准化额度快照

    参数:
    - context: 只读宿主视图上下文
    - config: chat_quota 当前全局生效配置
    - plugin_host: 宿主接口
    - now: 可选参考 UTC 时间戳

    返回:
    - 不超过 32KiB 限制的纯 JSON 字典
    """
    now_ts = time.time() if now is None else float(now)
    currency = str(config.get("currency_symbol") or "$")
    unit = _safe_int(config.get("price_unit_tokens"), 1_000_000, minimum=1)
    tz_name = str(config.get("timezone") or "Asia/Shanghai")
    telemetry_enabled = plugin_host.telemetry.usage_enabled()
    known_models = _collect_known_models(
        config,
        plugin_host,
        extra_models=(context.model_config,) if context.model_config else (),
    )
    current_model = context.model_config.strip() or (known_models[0] if known_models else "default")

    all_specs, model_pools, shared_enabled = _build_all_scope_specs(config, known_models)
    all_statuses, today_usage = _evaluate_scopes(
        all_specs,
        config,
        plugin_host,
        now_ts=now_ts,
        telemetry_enabled=telemetry_enabled,
        shared_pool_enabled=shared_enabled,
    )
    current_pool = model_pools.get(current_model, "shared")
    active_statuses, iso_statuses, shared_statuses, group_statuses = _select_active_scopes(
        current_model, current_pool, all_statuses
    )

    def _scope_sort_key(item: ScopeQuotaStatus) -> int:
        if item.kind == "isolated" and item.models == (current_model,):
            return 0
        if item.kind == "shared":
            return 1
        if item.kind == "group" and current_model in item.models:
            return 2
        if item.kind == "isolated":
            return 3
        return 4

    ordered_all_statuses = sorted(all_statuses, key=_scope_sort_key)
    primary = _pick_primary_scope(
        current_pool, active_statuses, iso_statuses, shared_statuses, group_statuses, ordered_all_statuses
    )

    model_breakdown: list[dict[str, Any]] = []
    for model_name in known_models:
        summary = today_usage.get(model_name)
        pricing = resolve_pricing(config, model_name)
        cost = calculate_cost(summary, pricing, unit)
        pool_type = model_pools.get(model_name, "shared")
        model_breakdown.append({
            "model": model_name,
            "pool": pool_type,
            "pool_label": POOL_LABELS.get(pool_type, "共享池"),
            "uncached_input_tokens": summary.uncached_input_tokens if summary else 0,
            "cache_read_tokens": summary.cached_tokens if summary else 0,
            "cache_write_tokens": summary.cache_write_tokens if summary else 0,
            "output_tokens": summary.output_tokens if summary else 0,
            "cost": round(cost, 6),
            "cost_text": _format_money(cost, currency),
        })

    if primary is not None:
        primary_used = round(primary.used, 4)
        primary_limit = round(primary.effective_limit, 4)
        ring_label = f"{currency}{primary.used:.2f}"
        primary_detail = f"{primary.label}: {currency}{primary.used:.2f} / {currency}{primary.effective_limit:.2f}"
        primary_summary = f"{currency}{primary.used:.2f} / {currency}{primary.effective_limit:.2f} ({primary.label})"
        primary_scope = primary.scope
    else:
        primary_used = 0.0
        primary_limit = 0.0
        ring_label = "无限额"
        primary_detail = "当前模型未匹配任何活跃限额池或分组"
        primary_summary = "未限制"
        primary_scope = ""

    enforce = bool(config.get("enabled_enforce", True))
    return {
        "currency": currency,
        "timezone": tz_name,
        "telemetry_disabled": not telemetry_enabled,
        "enabled_enforce": enforce,
        "enforce_label": "已开启超限拦截" if enforce else "仅统计展示 (不拦截)",
        "current_model": current_model,
        "current_pool": current_pool,
        "current_pool_label": POOL_LABELS.get(current_pool, "共享池"),
        "has_primary_scope": bool(primary_scope),
        "primary_scope": primary_scope,
        "primary_used": primary_used,
        "primary_limit": primary_limit,
        "ring_label": ring_label,
        "primary_detail": primary_detail,
        "primary_summary": primary_summary,
        "active_scopes": [_serialize_scope(item, currency) for item in active_statuses],
        "all_scopes": [_serialize_scope(item, currency) for item in ordered_all_statuses],
        "model_breakdown": model_breakdown,
    }
