"""
插件只读 Telemetry 用量聚合接口

基于宿主 StorageLayout 只读查询各服务统计库并合并内存待写调用, 不创建空库或绕过采集开关
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import math
from typing import TYPE_CHECKING, Literal, cast

from satrap.core.log import logger
from satrap.core.storage.layout import StorageLayout
from satrap.core.type.telemetry import ModelCall, Service

if TYPE_CHECKING:
    from satrap.core.telemetry.capture import writer_for_service
    from satrap.core.telemetry.store import SettingsStore, TelemetryStore


@dataclass(frozen=True)
class ModelUsageSummary:
    """指定时间窗口内按逻辑模型配置汇总的 LLM 用量"""

    model_config: str
    """逻辑模型配置名, 未绑定时回退为空串"""
    model: str
    """最近观测到的物理模型名"""
    calls: int
    """窗口内去重后的实际模型请求次数"""
    input_tokens: int
    """已报告的总输入 token 数"""
    uncached_input_tokens: int
    """扣除缓存读与缓存写后的普通输入 token 数"""
    output_tokens: int
    """已报告的输出 token 数"""
    cached_tokens: int
    """已报告的缓存读 token 数"""
    cache_write_tokens: int
    """已报告的缓存写 token 数"""
    usage_missing_calls: int
    """未返回任何 token 用量的调用次数"""


def _safe_int(value: object) -> int:
    """读取非布尔非负整数, 缺失或异常值按 0 兼容"""
    if type(value) is int and value >= 0:
        return value
    return 0


def _resolve_uncached(input_tokens: int, cached_tokens: int, cache_write_tokens: int, raw_uncached: object) -> int:
    """兼容历史缺少 uncached_input_tokens 字段的统计行"""
    if type(raw_uncached) is int and raw_uncached >= 0:
        return raw_uncached
    return max(0, input_tokens - cached_tokens - cache_write_tokens)


@dataclass(frozen=True)
class TelemetryAccess:
    """向插件提供受控只读用量查询"""

    _layout: StorageLayout | None = None
    _settings_store: SettingsStore | None = None

    def _effective_layout(self) -> StorageLayout:
        """解析当前生效的数据目录布局"""
        return self._layout or StorageLayout()

    def usage_enabled(self) -> bool:
        """
        检查全局模型用量采集是否处于开启状态

        返回:
        - 开启返回 True; 显式关闭或设置损坏时返回 False
        """
        from satrap.core.telemetry.capture import writer_for_service
        from satrap.core.telemetry.store import SettingsStore

        layout = self._effective_layout()
        for service in ("chat", "backend", "control"):
            writer = writer_for_service(cast(Service, service), layout.root)
            if writer is not None:
                return bool(writer.settings.usage_enabled)
        store = self._settings_store or SettingsStore()
        try:
            settings, _ = store.read()
            return bool(settings.usage_enabled)
        except (OSError, ValueError) as error:
            logger.error(f"[插件遥测] 读取统计设置失败, 按停用处理: {type(error).__name__}")
            return False

    def query_llm_usage(
        self,
        *,
        start: float,
        end: float,
        service: Service | Literal["all"] = "chat",
        model_configs: Sequence[str] | None = None,
    ) -> dict[str, ModelUsageSummary]:
        """
        查询指定时间窗口内的 LLM Token 消耗汇总 (包含队列中待写调用)

        参数:
        - start: 窗口左闭起点 Unix 时间戳
        - end: 窗口右开终点 Unix 时间戳
        - service: 查询的服务来源, 默认 chat, 可选 all 聚合三服务
        - model_configs: 可选逻辑模型配置名过滤集合

        返回:
        - 以 model_config 为键的用量汇总字典; 无数据时返回空字典
        """
        from satrap.core.telemetry.capture import writer_for_service
        from satrap.core.telemetry.store import TelemetryStore

        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            raise ValueError("统计查询时间窗口无效")
        if start == end:
            return {}

        wanted = set(model_configs) if model_configs is not None else None
        if wanted is not None and not wanted:
            return {}

        from satrap.core.telemetry.capture import writer_for_service
        from satrap.core.telemetry.store import SettingsStore

        layout = self._effective_layout()
        services: tuple[Service, ...] = ("control", "backend", "chat") if service == "all" else (service,)

        # 累加结构: model_config -> [model, calls, input, uncached, output, cached, cache_write, missing]
        acc: dict[str, list[object]] = {}

        def add_record(
            model_config: str,
            model: str,
            *,
            calls: int,
            input_tokens: int,
            uncached_input_tokens: int,
            output_tokens: int,
            cached_tokens: int,
            cache_write_tokens: int,
            missing: int,
        ) -> None:
            if wanted is not None and model_config not in wanted:
                return
            slot = acc.get(model_config)
            if slot is None:
                slot = [model, 0, 0, 0, 0, 0, 0, 0]
                acc[model_config] = slot
            elif model:
                slot[0] = model
            slot[1] = cast(int, slot[1]) + calls
            slot[2] = cast(int, slot[2]) + input_tokens
            slot[3] = cast(int, slot[3]) + uncached_input_tokens
            slot[4] = cast(int, slot[4]) + output_tokens
            slot[5] = cast(int, slot[5]) + cached_tokens
            slot[6] = cast(int, slot[6]) + cache_write_tokens
            slot[7] = cast(int, slot[7]) + missing

        interior_start = math.ceil(start / 60) * 60
        interior_end = math.floor(end / 60) * 60
        edges = [(start, end)] if interior_start >= interior_end else [
            (start, min(interior_start, end)),
            (max(interior_end, start), end),
        ]

        for svc in services:
            seen_call_ids: set[str] = set()
            store = TelemetryStore(layout.root / "telemetry" / f"{svc}.sqlite", svc)
            if store.path.is_file():
                try:
                    with store.connect() as db:
                        # Step.1 读取完整分钟预聚合桶
                        if interior_start < interior_end:
                            cursor = db.execute(
                                "SELECT dimensions_json, counters_json FROM metric_buckets "
                                "WHERE granularity=60 AND bucket>=? AND bucket<? "
                                "AND json_extract(counters_json,'$.calls')>0",
                                (interior_start, interior_end),
                            )
                            while rows := cursor.fetchmany(512):
                                for row in rows:
                                    dims = cast(dict[str, object], json.loads(row[0]))
                                    counts = cast(dict[str, object], json.loads(row[1]))
                                    cfg_name = str(dims.get("model_config") or "")
                                    if wanted is not None and cfg_name not in wanted:
                                        continue
                                    inp = _safe_int(counts.get("input_tokens"))
                                    cached = _safe_int(counts.get("cached_tokens"))
                                    cwrite = _safe_int(counts.get("cache_write_tokens"))
                                    if "uncached_input_tokens_reported" in counts:
                                        uncached = _safe_int(counts.get("uncached_input_tokens"))
                                    else:
                                        uncached = max(0, inp - cached - cwrite)
                                    add_record(
                                        cfg_name,
                                        str(dims.get("model") or ""),
                                        calls=_safe_int(counts.get("calls")),
                                        input_tokens=inp,
                                        uncached_input_tokens=uncached,
                                        output_tokens=_safe_int(counts.get("output_tokens")),
                                        cached_tokens=cached,
                                        cache_write_tokens=cwrite,
                                        missing=_safe_int(counts.get("usage_missing_calls")),
                                    )

                        # Step.2 读取首尾边界分钟内的明细行
                        for low, high in edges:
                            if low >= high:
                                continue
                            for row in db.execute(
                                "SELECT call_id, scope_json, model, usage_json FROM model_calls "
                                "WHERE started_at>=? AND started_at<?",
                                (low, high),
                            ):
                                call_id = str(row["call_id"])
                                seen_call_ids.add(call_id)
                                scope = cast(dict[str, object], json.loads(row["scope_json"]))
                                cfg_name = str(scope.get("model_config") or "")
                                if wanted is not None and cfg_name not in wanted:
                                    continue
                                usage = cast(dict[str, object], json.loads(row["usage_json"]))
                                inp = _safe_int(usage.get("input_tokens"))
                                cached = _safe_int(usage.get("cached_tokens"))
                                cwrite = _safe_int(usage.get("cache_write_tokens"))
                                out = _safe_int(usage.get("output_tokens"))
                                uncached = _resolve_uncached(inp, cached, cwrite, usage.get("uncached_input_tokens"))
                                missing = int(all(value is None for value in usage.values()))
                                add_record(
                                    cfg_name,
                                    str(row["model"] or ""),
                                    calls=1,
                                    input_tokens=inp,
                                    uncached_input_tokens=uncached,
                                    output_tokens=out,
                                    cached_tokens=cached,
                                    cache_write_tokens=cwrite,
                                    missing=missing,
                                )
                except Exception as error:
                    logger.error(f"[插件遥测] 只读查询 {svc} 统计库失败: {type(error).__name__}")

            # Step.3 合并写入器队列中尚未落盘的调用, 消除批写延迟误差
            writer = writer_for_service(svc, layout.root)
            if writer is not None:
                for call in writer.pending_model_calls():
                    if not isinstance(call, ModelCall):
                        continue
                    if not (start <= call.started_at < end) or call.call_id in seen_call_ids:
                        continue
                    # 若启动落入内部整分钟区间的边界外, 不应该重复, 但由于待写记录通常在当前秒级, 落于 edges 区间内
                    seen_call_ids.add(call.call_id)
                    cfg_name = call.scope.model_config or ""
                    if wanted is not None and cfg_name not in wanted:
                        continue
                    inp = _safe_int(call.input_tokens)
                    cached = _safe_int(call.cached_tokens)
                    cwrite = _safe_int(call.cache_write_tokens)
                    out = _safe_int(call.output_tokens)
                    uncached = _resolve_uncached(inp, cached, cwrite, call.uncached_input_tokens)
                    reported = any(
                        v is not None
                        for v in (
                            call.input_tokens,
                            call.output_tokens,
                            call.cached_tokens,
                            call.cache_write_tokens,
                            call.uncached_input_tokens,
                            call.total_tokens,
                        )
                    )
                    add_record(
                        cfg_name,
                        call.model,
                        calls=1,
                        input_tokens=inp,
                        uncached_input_tokens=uncached,
                        output_tokens=out,
                        cached_tokens=cached,
                        cache_write_tokens=cwrite,
                        missing=int(not reported),
                    )

        return {
            cfg_name: ModelUsageSummary(
                model_config=cfg_name,
                model=cast(str, slot[0]),
                calls=cast(int, slot[1]),
                input_tokens=cast(int, slot[2]),
                uncached_input_tokens=cast(int, slot[3]),
                output_tokens=cast(int, slot[4]),
                cached_tokens=cast(int, slot[5]),
                cache_write_tokens=cast(int, slot[6]),
                usage_missing_calls=cast(int, slot[7]),
            )
            for cfg_name, slot in acc.items()
        }
