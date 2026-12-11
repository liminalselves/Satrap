"""
插件声明式前端解析与安全运行容器

严格校验 meta.yaml 中的 frontend 声明, 并在有界线程池内带超时调用 frontend.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import asdict
import inspect
import json
import math
import re
from typing import Any, Mapping, cast

from satrap.core.log import logger
from satrap.core.plugin_interop.capabilities import PluginHost, StandalonePluginHost
from satrap.core.type.plugin.catalog import PluginCatalogEntry
from satrap.core.type.plugin.frontend import (
    ALL_COMPONENT_TYPES,
    CHAT_BAR_COLLAPSED_MAX,
    CHAT_BAR_DISPLAYS,
    CHAT_BAR_INLINE_MAX,
    CHAT_DOCK_DISALLOWED_TYPES,
    CHAT_DOCK_DISPLAYS,
    FRONTEND_SLOTS,
    INLINE_ALLOWED_TYPES,
    MAX_FRONTEND_DATA_BYTES,
    POPOVER_ALLOWED_PARENTS,
    POPOVER_DISALLOWED_CHILDREN,
    POPOVER_MAX_ITEMS,
    SECTION_MAX_CHILDREN,
    SIDEBAR_ICONS,
    SIDEBAR_MAX_PANELS,
    SLOT_MAX_ITEMS,
    TABLE_COLUMN_KINDS,
    VALID_TONES,
    FrontendActionDecl,
    FrontendActionResult,
    FrontendColumnDecl,
    FrontendComponentDecl,
    FrontendSidebarMeta,
    FrontendSpec,
    FrontendViewContext,
)
from satrap.edictum.plugin.base import _load_module
from satrap.edictum.plugin.config import _parse_schema_mapping, parse_visible_when, validate_config_values

_ACTION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_FRONTEND_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="plugin-frontend")


def _parse_ratio(raw: object, default: float, field_name: str) -> float:
    """解析 0-1 范围内的告警或危险比例阈值"""
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or not 0 < raw <= 1:
        raise ValueError(f"frontend.{field_name} 必须是 (0, 1] 之间的有限数字")
    return float(raw)


def _parse_non_negative_int(raw: object, field_name: str) -> int:
    """解析非负整数限制项"""
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"{field_name} 必须是非负整数")
    return raw


def _parse_single_sidebar_panel(
    spec: dict[str, Any],
    *,
    actions: dict[str, FrontendActionDecl],
    path_label: str,
    require_id: bool,
) -> FrontendSidebarMeta:
    """解析单个侧栏目录面板声明"""
    panel_id = str(spec.get("id") or "").strip()
    if require_id:
        if _ACTION_NAME_RE.fullmatch(panel_id) is None:
            raise ValueError(f"{path_label}.id 不能为空且必须符合标识规范: {panel_id!r}")
    elif panel_id and _ACTION_NAME_RE.fullmatch(panel_id) is None:
        raise ValueError(f"{path_label}.id 非法: {panel_id!r}")
    title = str(spec.get("title") or "").strip()
    if not title:
        raise ValueError(f"{path_label}.title 不能为空")
    description = str(spec.get("description") or "").strip()
    icon = str(spec.get("icon") or "puzzle").strip()
    if icon not in SIDEBAR_ICONS:
        raise ValueError(f"{path_label}.icon 非法: {icon!r}")
    badge = str(spec.get("badge") or "").strip()
    components: tuple[FrontendComponentDecl, ...] = ()
    raw_components = spec.get("components")
    if raw_components is not None:
        if not isinstance(raw_components, list):
            raise ValueError(f"{path_label}.components 必须是数组")
        limit = SLOT_MAX_ITEMS["chat-sidebar"]
        parsed_components = [
            _parse_component(
                comp,
                slot="chat-sidebar",
                actions=actions,
                in_popover=False,
                in_section=False,
                path_label=f"{path_label}.components[{idx}]",
            )
            for idx, comp in enumerate(cast(list[object], raw_components))
        ]
        if len(parsed_components) > limit:
            raise ValueError(f"{path_label}.components 最多允许 {limit} 项")
        components = tuple(parsed_components)
    return FrontendSidebarMeta(
        id=panel_id,
        title=title,
        description=description,
        icon=icon,
        badge=badge,
        components=components,
    )


def _parse_sidebar(
    raw: object,
    *,
    actions: dict[str, FrontendActionDecl] | None = None,
) -> tuple[FrontendSidebarMeta | None, tuple[FrontendSidebarMeta, ...]]:
    """解析并校验 frontend.sidebar 单面板或多面板元信息"""
    if raw is None:
        return None, ()
    if not isinstance(raw, dict):
        raise ValueError("frontend.sidebar 必须是字典")
    spec = cast(dict[str, Any], raw)
    action_map = actions or {}
    if "panels" not in spec:
        meta = _parse_single_sidebar_panel(spec, actions=action_map, path_label="frontend.sidebar", require_id=False)
        return meta, (meta,)
    raw_panels = spec.get("panels")
    if not isinstance(raw_panels, list) or not raw_panels:
        raise ValueError("frontend.sidebar.panels 必须是非空数组")
    if len(raw_panels) > SIDEBAR_MAX_PANELS:
        raise ValueError(f"frontend.sidebar.panels 最多允许 {SIDEBAR_MAX_PANELS} 个面板")
    panels: list[FrontendSidebarMeta] = []
    seen_ids: set[str] = set()
    for idx, raw_panel in enumerate(cast(list[object], raw_panels)):
        if not isinstance(raw_panel, dict):
            raise ValueError(f"frontend.sidebar.panels[{idx}] 必须是对象")
        panel = _parse_single_sidebar_panel(
            cast(dict[str, Any], raw_panel),
            actions=action_map,
            path_label=f"frontend.sidebar.panels[{idx}]",
            require_id=True,
        )
        if panel.id in seen_ids:
            raise ValueError(f"frontend.sidebar.panels 包含重复 id: {panel.id!r}")
        seen_ids.add(panel.id)
        panels.append(panel)
    return panels[0], tuple(panels)


def _parse_actions(raw: object) -> dict[str, FrontendActionDecl]:
    """解析并校验 frontend.actions 白名单"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("frontend.actions 必须是字典")
    actions: dict[str, FrontendActionDecl] = {}
    for raw_name, raw_spec in cast(dict[object, object], raw).items():
        if not isinstance(raw_name, str) or _ACTION_NAME_RE.fullmatch(raw_name) is None:
            raise ValueError(f"frontend.actions 包含非法动作名: {raw_name!r}")
        if not isinstance(raw_spec, dict):
            raise ValueError(f"frontend.actions.{raw_name} 必须是字典")
        spec = cast(dict[str, Any], raw_spec)
        raw_params = spec.get("params")
        params = _parse_schema_mapping(raw_params, depth=1, allow_shorthand=False) if raw_params is not None else {}
        actions[raw_name] = FrontendActionDecl(
            name=raw_name,
            label=str(spec.get("label") or raw_name),
            description=str(spec.get("description") or ""),
            confirm=str(spec.get("confirm") or ""),
            params=params,
        )
    return actions


def _parse_columns(raw: object, context: str) -> tuple[FrontendColumnDecl, ...]:
    """解析只读表格列定义"""
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{context}.columns 必须是非空数组")
    columns: list[FrontendColumnDecl] = []
    for idx, item in enumerate(cast(list[object], raw)):
        if not isinstance(item, dict):
            raise ValueError(f"{context}.columns[{idx}] 必须是对象")
        col = cast(dict[str, Any], item)
        key = str(col.get("key") or "").strip()
        label = str(col.get("label") or key).strip()
        kind = str(col.get("kind") or "text").strip()
        if not key:
            raise ValueError(f"{context}.columns[{idx}].key 不能为空")
        if kind not in TABLE_COLUMN_KINDS:
            raise ValueError(f"{context}.columns[{idx}].kind 非法: {kind}")
        columns.append(FrontendColumnDecl(key=key, label=label, kind=kind))
    return tuple(columns)


def _parse_component(
    raw: object,
    *,
    slot: str,
    actions: dict[str, FrontendActionDecl],
    in_popover: bool,
    in_section: bool = False,
    path_label: str,
) -> FrontendComponentDecl:
    """解析并校验单个受控前端组件"""
    if not isinstance(raw, dict):
        raise ValueError(f"{path_label} 必须是对象")
    spec = cast(dict[str, Any], raw)
    ctype = str(spec.get("type") or "").strip()
    if ctype not in ALL_COMPONENT_TYPES:
        raise ValueError(f"{path_label}.type 不受支持: {ctype!r}")
    if in_popover and ctype in POPOVER_DISALLOWED_CHILDREN:
        raise ValueError(f"{path_label} 在 popover 内不支持 {ctype}")
    if in_section and ctype == "section":
        raise ValueError(f"{path_label} 不允许在 section 内嵌套 section")
    if slot == "chat-dock" and not in_popover and ctype in CHAT_DOCK_DISALLOWED_TYPES:
        raise ValueError(f"{path_label} 在 chat-dock 中不支持 {ctype}")

    display = str(spec.get("display") or "").strip()
    if slot == "chat-bar" and not in_popover and not in_section:
        if not display:
            display = "collapsed"
        if display not in CHAT_BAR_DISPLAYS:
            raise ValueError(f"{path_label}.display 非法: {display!r}")
        if display == "inline" and ctype not in INLINE_ALLOWED_TYPES:
            raise ValueError(f"{path_label} 在 chat-bar inline 区域不支持组件 {ctype}")
    elif slot == "chat-dock" and not in_popover and not in_section:
        if not display:
            display = "active"
        if display not in CHAT_DOCK_DISPLAYS:
            raise ValueError(f"{path_label}.display 非法: {display!r}")
    elif display:
        raise ValueError(f"{path_label} 不允许在 {slot} 中声明 display")

    tone = str(spec.get("tone") or "").strip()
    if tone and not (tone.startswith("{") and tone.endswith("}")) and tone not in VALID_TONES:
        raise ValueError(f"{path_label}.tone 非法: {tone!r}")

    action = str(spec.get("action") or "").strip()
    if action and action not in actions:
        raise ValueError(f"{path_label}.action 引用了未声明动作: {action}")
    if ctype in {"button", "toggle", "select"} and not action:
        raise ValueError(f"{path_label} ({ctype}) 必须绑定已声明的 action")

    toggle_action = str(spec.get("toggle_action") or "").strip()
    if toggle_action:
        if ctype != "checklist":
            raise ValueError(f"{path_label} ({ctype}) 不支持 toggle_action")
        if toggle_action not in actions:
            raise ValueError(f"{path_label}.toggle_action 引用了未声明动作: {toggle_action}")

    now_key = str(spec.get("now") or "").strip()
    full_key = str(spec.get("full") or "").strip()
    if ctype in {"ring", "progress"} and (not now_key or not full_key):
        raise ValueError(f"{path_label} ({ctype}) 必须提供 now 和 full 数据键")

    from_key = str(spec.get("from") or "").strip()
    columns: tuple[FrontendColumnDecl, ...] = ()
    if ctype == "table":
        if not from_key:
            raise ValueError(f"{path_label} (table) 必须提供 from 数据键")
        columns = _parse_columns(spec.get("columns"), path_label)
    elif ctype == "checklist" and not from_key:
        raise ValueError(f"{path_label} (checklist) 必须提供 from 数据键")

    options_raw = spec.get("options")
    options = tuple(str(o) for o in cast(list[object], options_raw)) if isinstance(options_raw, list) else ()
    option_labels_raw = spec.get("option_labels")
    option_labels = (
        {str(k): str(v) for k, v in cast(dict[object, object], option_labels_raw).items()}
        if isinstance(option_labels_raw, dict)
        else {}
    )
    payload_raw = spec.get("payload")
    payload = dict(cast(dict[str, Any], payload_raw)) if isinstance(payload_raw, dict) else {}
    if payload_raw is not None and not isinstance(payload_raw, dict):
        raise ValueError(f"{path_label}.payload 必须是对象")

    visible_when = parse_visible_when(path_label, spec.get("visible_when")) or {}

    raw_popover = spec.get("popover")
    popover: list[FrontendComponentDecl] = []
    if raw_popover is not None:
        if in_popover:
            raise ValueError(f"{path_label} 不允许嵌套 popover")
        if in_section:
            raise ValueError(f"{path_label} 不允许在 section 内声明 popover")
        if ctype not in POPOVER_ALLOWED_PARENTS:
            raise ValueError(f"{path_label} ({ctype}) 不支持挂载 popover")
        if not isinstance(raw_popover, list) or len(raw_popover) > POPOVER_MAX_ITEMS:
            raise ValueError(f"{path_label}.popover 必须是最多 {POPOVER_MAX_ITEMS} 项的数组")
        for idx, sub in enumerate(cast(list[object], raw_popover)):
            popover.append(
                _parse_component(
                    sub,
                    slot=slot,
                    actions=actions,
                    in_popover=True,
                    in_section=in_section,
                    path_label=f"{path_label}.popover[{idx}]",
                )
            )

    raw_children = spec.get("children")
    children: list[FrontendComponentDecl] = []
    if raw_children is not None:
        if ctype != "section":
            raise ValueError(f"{path_label} ({ctype}) 不支持 children")
        if not isinstance(raw_children, list) or not raw_children or len(raw_children) > SECTION_MAX_CHILDREN:
            raise ValueError(f"{path_label}.children 必须是 1-{SECTION_MAX_CHILDREN} 项的数组")
        for idx, sub in enumerate(cast(list[object], raw_children)):
            children.append(
                _parse_component(
                    sub,
                    slot=slot,
                    actions=actions,
                    in_popover=False,
                    in_section=True,
                    path_label=f"{path_label}.children[{idx}]",
                )
            )
    elif ctype == "section":
        raise ValueError(f"{path_label} (section) 必须提供非空 children")

    return FrontendComponentDecl(
        type=ctype,
        id=str(spec.get("id") or "").strip(),
        display=display,
        label=str(spec.get("label") or ""),
        value=str(spec.get("value") or ""),
        sublabel=str(spec.get("sublabel") or ""),
        now=now_key,
        full=full_key,
        unit=str(spec.get("unit") or ""),
        warn_at=_parse_ratio(spec.get("warn_at"), 0.75, f"{path_label}.warn_at"),
        danger_at=_parse_ratio(spec.get("danger_at"), 0.9, f"{path_label}.danger_at"),
        detail=str(spec.get("detail") or ""),
        tone=tone,
        from_key=from_key,
        empty_text=str(spec.get("empty_text") or ""),
        title=str(spec.get("title") or ""),
        columns=columns,
        options=options,
        option_labels=option_labels,
        options_from=str(spec.get("options_from") or "").strip(),
        action=action,
        payload=payload,
        confirm=str(spec.get("confirm") or ""),
        visible_when=visible_when,
        collapsible=bool(spec.get("collapsible", False)),
        default_collapsed=bool(spec.get("default_collapsed", False)),
        show_elapsed=bool(spec.get("show_elapsed", False)),
        max_visible=_parse_non_negative_int(spec.get("max_visible"), f"{path_label}.max_visible"),
        toggle_action=toggle_action,
        popover=tuple(popover),
        children=tuple(children),
    )


def parse_frontend_spec(meta: Mapping[str, Any]) -> FrontendSpec | None:
    """
    从 meta.yaml 解析并严格校验 frontend 扩展声明

    参数:
    - meta: 插件 meta.yaml 原始字典

    返回:
    - 校验通过的 FrontendSpec; 未声明或显式禁用时返回 None
    """
    raw = meta.get("frontend")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("frontend 声明必须是字典")
    frontend = cast(dict[str, Any], raw)
    if frontend.get("enabled") is False:
        return None

    actions = _parse_actions(frontend.get("actions"))
    sidebar, sidebar_panels = _parse_sidebar(frontend.get("sidebar"), actions=actions)
    raw_slots = frontend.get("slots")
    if raw_slots is None:
        return (
            FrontendSpec(slots={}, actions=actions, sidebar=sidebar, sidebar_panels=sidebar_panels)
            if (actions or sidebar)
            else None
        )
    if not isinstance(raw_slots, dict):
        raise ValueError("frontend.slots 必须是字典")

    slots: dict[str, tuple[FrontendComponentDecl, ...]] = {}
    for slot_name, raw_items in cast(dict[object, object], raw_slots).items():
        if not isinstance(slot_name, str) or slot_name not in FRONTEND_SLOTS:
            raise ValueError(f"不支持的 frontend slot: {slot_name!r}")
        if not isinstance(raw_items, list):
            raise ValueError(f"frontend.slots.{slot_name} 必须是数组")
        items = [
            _parse_component(
                item,
                slot=slot_name,
                actions=actions,
                in_popover=False,
                in_section=False,
                path_label=f"frontend.slots.{slot_name}[{idx}]",
            )
            for idx, item in enumerate(cast(list[object], raw_items))
        ]
        if slot_name == "chat-bar":
            inline_count = sum(1 for item in items if item.display == "inline")
            collapsed_count = sum(1 for item in items if item.display == "collapsed")
            if inline_count > CHAT_BAR_INLINE_MAX:
                raise ValueError(f"chat-bar inline 组件最多允许 {CHAT_BAR_INLINE_MAX} 项")
            if collapsed_count > CHAT_BAR_COLLAPSED_MAX:
                raise ValueError(f"chat-bar collapsed 组件最多允许 {CHAT_BAR_COLLAPSED_MAX} 项")
        else:
            limit = SLOT_MAX_ITEMS[slot_name]
            if len(items) > limit:
                raise ValueError(f"{slot_name} 组件最多允许 {limit} 项")
        slots[slot_name] = tuple(items)

    if "chat-sidebar" in slots and sidebar is None:
        fallback_title = str(meta.get("name") or "插件面板").strip() or "插件面板"
        sidebar = FrontendSidebarMeta(title=fallback_title)
        sidebar_panels = (sidebar,)

    return FrontendSpec(slots=slots, actions=actions, sidebar=sidebar, sidebar_panels=sidebar_panels)


class PluginFrontendRuntime:
    """负责安全加载和调用插件 frontend.py, 隔离超时与序列化异常"""

    @staticmethod
    def _run_with_timeout(fn: Any, timeout: float, *args: Any, **kwargs: Any) -> Any:
        """在有界线程池内执行同步插件函数并限制等待时长"""
        if inspect.iscoroutinefunction(fn):
            raise TypeError("frontend.py 回调必须为同步函数")
        future = _FRONTEND_EXECUTOR.submit(fn, *args, **kwargs)
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError as error:
            raise TimeoutError(f"插件前端接口执行超时 ({timeout}s)") from error

    @staticmethod
    def _validate_data_payload(data: object, plugin_name: str) -> dict[str, Any]:
        """校验 get_frontend_data 返回纯 JSON 字典且不超过大小上限"""
        if not isinstance(data, dict):
            raise ValueError(f"插件 {plugin_name} 的 get_frontend_data 必须返回字典")
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_FRONTEND_DATA_BYTES:
            raise ValueError(f"插件 {plugin_name} 前端数据超过大小限制 ({len(encoded)} > {MAX_FRONTEND_DATA_BYTES})")
        return cast(dict[str, Any], json.loads(encoded))

    @classmethod
    def read_slot_state(
        cls,
        entry: PluginCatalogEntry,
        context: FrontendViewContext,
        *,
        config: dict[str, Any],
        plugin_host: PluginHost | StandalonePluginHost,
        timeout: float = 2.0,
    ) -> dict[str, Any]:
        """
        读取单个插件在指定挂载点的渲染数据

        参数:
        - entry: 插件目录条目
        - context: 只读前端视图上下文
        - config: 当前插件全局生效配置
        - plugin_host: 宿主接口
        - timeout: 单次读取超时秒数, 默认 2.0

        返回:
        - 含 data 字典或 error 说明的隔离结果
        """
        mod = _load_module(entry.path / "frontend.py", f"{entry.name}.frontend")
        if mod is None:
            return {"data": {}}
        fn = getattr(mod, "get_frontend_data", None)
        if not callable(fn):
            return {"data": {}}
        try:
            raw = cls._run_with_timeout(fn, timeout, context, config, plugin_host=plugin_host)
            return {"data": cls._validate_data_payload(raw, entry.name)}
        except Exception as error:
            logger.error(f"[插件前端] 读取 {entry.name} ({context.slot}) 状态失败: {error}")
            return {"data": {}, "error": str(error)}

    @classmethod
    def invoke_action(
        cls,
        entry: PluginCatalogEntry,
        action: str,
        params: Mapping[str, Any],
        context: FrontendViewContext,
        *,
        config: dict[str, Any],
        plugin_host: PluginHost | StandalonePluginHost,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """
        校验白名单与参数后触发插件前端动作, 成功后回读最新视图数据

        参数:
        - entry: 插件目录条目
        - action: 动作名称
        - params: 前端提交的参数字典
        - context: 只读前端视图上下文
        - config: 当前插件全局生效配置
        - plugin_host: 宿主接口
        - timeout: 单次动作执行超时秒数, 默认 5.0

        返回:
        - 包含 ok, message, config_updated 与最新 data 的结果字典
        """
        if entry.frontend is None or action not in entry.frontend.actions:
            raise ValueError(f"插件 {entry.name} 未声明前端动作: {action}")
        decl = entry.frontend.actions[action]
        if not isinstance(params, Mapping):
            raise ValueError("动作参数必须是对象")
        cleaned_params = validate_config_values(decl.params, dict(params)) if decl.params else {}
        if decl.params:
            for key, fld in decl.params.items():
                if fld.required and key not in cleaned_params:
                    raise ValueError(f"缺少必填动作参数: {key}")

        mod = _load_module(entry.path / "frontend.py", f"{entry.name}.frontend")
        if mod is None:
            raise RuntimeError(f"插件 {entry.name} 缺少 frontend.py")
        fn = getattr(mod, "invoke_frontend_action", None)
        if not callable(fn):
            raise RuntimeError(f"插件 {entry.name} 未实现 invoke_frontend_action")

        raw_result = cls._run_with_timeout(fn, timeout, action, cleaned_params, context, config, plugin_host=plugin_host)
        if raw_result is None:
            action_result = FrontendActionResult(ok=True)
        elif isinstance(raw_result, FrontendActionResult):
            action_result = raw_result
        elif isinstance(raw_result, dict):
            result_map = cast(dict[str, Any], raw_result)
            action_result = FrontendActionResult(
                ok=bool(result_map.get("ok", True)),
                message=str(result_map.get("message") or ""),
                config_updated=bool(result_map.get("config_updated", False)),
            )
        else:
            raise ValueError("invoke_frontend_action 必须返回 FrontendActionResult, dict 或 None")

        # 动作完成后重新读取最新全局配置与前端视图数据
        fresh_config = plugin_host.config.get() if action_result.config_updated else config
        refreshed = cls.read_slot_state(entry, context, config=fresh_config, plugin_host=plugin_host, timeout=2.0)
        return {
            **asdict(action_result),
            "data": refreshed.get("data", {}),
            **({"data_error": refreshed["error"]} if "error" in refreshed else {}),
        }
