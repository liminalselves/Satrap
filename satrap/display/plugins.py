"""
聊天插件注册表: 扫描插件目录 + 独立 json 记录启用状态

与平台后端隔离:
- 扫描 satrap/expend/plugins (官方) + .satrap/plugins (用户) 拿插件清单,
  但默认不安装 -- 清单来自 meta.yaml 的能力声明 (parse_capability_descriptions)
- 启用状态独立记录于 .satrap/config/chat_plugins.json (不碰 session_class_config.json),
  前端勾选后由 ChatService 对活动会话执行 install_plugin / uninstall_plugin

启用状态 json 结构:
{
  "satrap_coding": {
    "enabled": true,
    "capabilities": {"tools": {"shell": false}, "skills": {}, ...}
  }
}
- enabled: 插件聚合开关 (默认 false = 扫描到但不装)
- capabilities: 能力独立启用状态 (默认 true), 能力生效 = 插件启用 AND 独立启用
"""
from __future__ import annotations

from satrap.core.storage.persist import atomic_write_json
from dataclasses import asdict
from satrap.core.type.plugin.compatibility import PluginEnvironment

from collections import OrderedDict
from collections.abc import Iterable
import copy
import os
import threading
from pathlib import Path
from typing import Any, cast
import json
from satrap.core.storage.file_lock import FileLock
from satrap.core.utils.file_snapshot import file_fingerprint
from satrap.core.config.document import ConfigRevisionConflict, config_document_revision

from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.config import PluginConfigManager
from satrap.core.type.plugin.spec import PluginSpec
from satrap.edictum.plugin.spec import parse_plugin_specs
from satrap.edictum.plugin import (
    PLUGINS_PRESET_DIR,
    USER_PLUGINS_DIR,
    CAPABILITY_KINDS,
)

from satrap.core.log import logger

CAPABILITY_LABELS = {
    "tools": "工具",
    "skills": "技能",
    "mcp": "MCP",
    "handlers": "处理器",
    "commands": "命令",
}
# 能力类别中文名 (供前端展示)

from satrap.core.config_paths import get_config_path
from satrap.edictum.plugin.apply import PluginApplySnapshot


def _default_state_path() -> Path:
    """
    插件启用状态 json 默认路径 (.satrap/config/chat_plugins.json)

    返回:
    - Path: 插件启用状态 json 默认路径 (.satrap/config/chat_plugins.json)
    """

    return get_config_path("chat_plugins.json")


_CHAT_STATE_CACHE: OrderedDict[tuple[str, object, str], dict[str, dict[str, Any]]] = OrderedDict()
_CHAT_STATE_CACHE_LOCK = threading.RLock()
_CHAT_STATE_CACHE_MAX = 16


def _invalidate_chat_state_cache(state_path: Path) -> None:
    """清理指定状态路径的所有只读解析缓存"""
    norm_path = os.path.normcase(os.path.abspath(state_path))
    with _CHAT_STATE_CACHE_LOCK:
        for key in [k for k in _CHAT_STATE_CACHE if k[0] == norm_path]:
            _CHAT_STATE_CACHE.pop(key, None)


class ChatPluginRegistry:
    """
    聊天插件注册表: 扫描清单 + 启用状态管理

    线程安全: json 读写与内存状态由锁保护
    """

    def __init__(self, state_path: str | Path | None = None) -> None:
        """
        初始化 ChatPluginRegistry

        参数:
        - state_path: 状态路径
        """
        self._lock = threading.RLock()
        self.state_path = Path(state_path) if state_path else _default_state_path()
        self.catalog = PluginCatalog(
            preset_dir=PLUGINS_PRESET_DIR,
            user_dir=USER_PLUGINS_DIR,
        )
        # 插件名 -> {"enabled": bool, "capabilities": {kind: {cap: bool}}}
        self._states: dict[str, dict[str, Any]] = {}
        self._load()

    # ---------- 状态持久化 ----------

    def _load(self, strict: bool = False) -> None:
        """
        读取插件状态, 写入前严格读取以避免覆盖损坏文件

        参数:
        - strict: 为 True 时读取失败抛出异常, 默认保留原有启动兜底行为
        """
        with self._lock:
            previous = self._states
            self._states = {}
            if not self.state_path.is_file():
                if strict:
                    _invalidate_chat_state_cache(self.state_path)
                return
            if strict:
                _invalidate_chat_state_cache(self.state_path)
            else:
                signature = file_fingerprint(self.state_path, missing_ok=True)
                if signature is None:
                    return
                norm_path = os.path.normcase(os.path.abspath(self.state_path))
                cache_key = (norm_path, signature, self.catalog.snapshot_token())
                with _CHAT_STATE_CACHE_LOCK:
                    cached = _CHAT_STATE_CACHE.get(cache_key)
                    if cached is not None:
                        _CHAT_STATE_CACHE.move_to_end(cache_key)
                        self._states = copy.deepcopy(cached)
                        return
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if strict and not isinstance(raw, dict):
                    raise ValueError("Chat 插件配置必须是对象")
                if isinstance(raw, dict):
                    for name, st in cast(dict[str, Any], raw).items():
                        if isinstance(st, dict):
                            st_dict = cast(dict[str, Any], st)
                            self._states[str(name)] = {
                                "enabled": bool(st_dict.get("enabled", False)),
                                "capabilities": self._normalize_caps(st_dict.get("capabilities")),
                                **({"config_version": st_dict["config_version"]} if "config_version" in st_dict else {}),
                                **({"migration_state": st_dict["migration_state"]} if "migration_state" in st_dict else {}),
                            }
                from satrap.edictum.approval_migration import migrate_approval_specs
                migrated = migrate_approval_specs([{"name": name, **state} for name, state in self._states.items()], self.catalog)
                self._states = {item["name"]: {key: value for key, value in item.items() if key != "name"} for item in migrated}
                if not strict:
                    with _CHAT_STATE_CACHE_LOCK:
                        _CHAT_STATE_CACHE[cache_key] = copy.deepcopy(self._states)
                        _CHAT_STATE_CACHE.move_to_end(cache_key)
                        while len(_CHAT_STATE_CACHE) > _CHAT_STATE_CACHE_MAX:
                            _CHAT_STATE_CACHE.popitem(last=False)
            except (OSError, ValueError) as e:
                if strict:
                    self._states = previous
                    raise
                logger.warning(f"[聊天插件] 读取启用状态失败, 已重置: {e}")

    @staticmethod
    def _normalize_caps(raw: Any) -> dict[str, dict[str, bool]]:
        """
        规范化能力状态为 {kind: {cap: bool}} (仅保留合法类别)

        参数:
        - raw: 原始数据

        返回:
        - dict[str, dict[str, bool]]: 规范化能力状态为 {kind: {cap: bool}} (仅保留合法类别)
        """
        caps: dict[str, dict[str, bool]] = {k: {} for k in CAPABILITY_KINDS}
        if not isinstance(raw, dict):
            return caps
        raw_dict = cast(dict[str, Any], raw)
        for kind in CAPABILITY_KINDS:
            sub: Any = raw_dict.get(kind)
            if isinstance(sub, dict):
                caps[kind] = {str(c): bool(v) for c, v in cast(dict[Any, Any], sub).items()}
        return caps

    def _save(self) -> None:
        """写 json 启用状态 (调用方需已持有锁)"""
        atomic_write_json(self.state_path, self._states, indent=2)
        _invalidate_chat_state_cache(self.state_path)

    def summary_states(self, names: Iterable[str]) -> dict[str, tuple[bool, bool]]:
        """
        轻量批量查询插件在 Chat 侧的 (enabled, configured) 状态, 避免构建完整能力列表

        参数:
        - names: 插件名称集合

        返回:
        - 插件名称到 (enabled, configured) 的映射
        """
        result: dict[str, tuple[bool, bool]] = {}
        with self._lock:
            for name in names:
                configured = name in self._states
                state = self._states.get(name)
                if state is None:
                    result[name] = (name == "debug_logger", False)
                    continue
                if name == "friend_manager":
                    from satrap.edictum.friend_migration import migrate_friend_switch_specs
                    state = migrate_friend_switch_specs([{"name": name, **state}], PluginConfigManager())[0]
                result[name] = (bool(state.get("enabled", False)), configured)
        return result

    # ---------- 扫描 ----------

    def scan(self) -> list[dict[str, Any]]:
        """
        扫描插件目录, 返回清单 (合并启用状态)

        官方目录优先 (同名冲突时覆盖用户目录); 能力清单来自 meta.yaml 声明

        返回:
        - list[dict[str, Any]]: 清单 (合并启用状态)
        """
        result: list[dict[str, Any]] = []
        with self._lock:
            for entry in self.catalog.scan():
                name = entry.name
                state = self._states.get(name, {"enabled": name == "debug_logger", "capabilities": {}})
                if name == "friend_manager" and name in self._states:
                    from satrap.edictum.friend_migration import migrate_friend_switch_specs
                    state = migrate_friend_switch_specs([{"name": name, **state}], PluginConfigManager())[0]
                cap_states = state.get("capabilities", {})
                capabilities: dict[str, list[dict[str, Any]]] = {}
                for kind in CAPABILITY_KINDS:
                    items: list[dict[str, Any]] = []
                    for cap_name, desc in entry.capabilities.get(kind, {}).items():
                        items.append({
                            "name": cap_name,
                            "description": desc,
                            "enabled": bool(cap_states.get(kind, {}).get(cap_name, True)),
                        })
                    capabilities[kind] = items
                result.append({
                    "name": name,
                    "version": entry.version,
                    "description": entry.description,
                    "dir": str(entry.path),
                    "compatibility": dict(entry.compatibility),
                    "applicability": dict(entry.applicability),
                    "availability": asdict(entry.check_environment(PluginEnvironment("chat"))),
                    "enabled": bool(state.get("enabled", False)),
                    "configured": name in self._states,
                    "revision": config_document_revision(self._states.get(name)),
                    "capabilities": capabilities,
                })
        return result

    def refresh(self, *, strict: bool = False) -> None:
        """
        重新读取由冷配置管理入口保存的 Chat 插件状态

        参数:
        - strict: 在线应用时显式失败, 默认保留原启动兜底行为
        """
        self._load(strict=strict)

    def configure(self, name: str, state: dict[str, Any] | None, expected_revision: str) -> None:
        """
        原子添加、更新或移除一个 Chat 插件配置

        参数:
        - name: 已通过目录和能力校验的插件名称
        - state: 聚合开关和子能力状态, None 表示移除
        - expected_revision: 该插件编辑开始时的配置版本
        """
        with self._lock, FileLock(self.state_path.with_name(f".{self.state_path.name}.lock")):
            self._load(strict=True)
            if config_document_revision(self._states.get(name)) != expected_revision:
                raise ConfigRevisionConflict("Chat 插件配置已被修改, 请重新读取后合并")
            if state is None:
                self._states.pop(name, None)
            else:
                entry = self.catalog.get(name)
                self._states[name] = {"enabled": state["enabled"], "capabilities": self._normalize_caps(state.get("capabilities")),
                                      **({"config_version": entry.config_version} if entry is not None and entry.config_version else {})}
            self._save()

    def get_plugin_dir(self, name: str) -> Path | None:
        """
        取插件目录 (官方优先), 供 install_plugin 使用

        参数:
        - name: 名称

        返回:
        - Path | None: 取插件目录 (官方优先), 供 install_plugin 使用
        """
        entry = self.catalog.get(name)
        return entry.path if entry is not None else None

    def resolve_specs(
        self,
        config_manager: PluginConfigManager | None = None,
        *, snapshot: PluginApplySnapshot | None = None,
        catalog: PluginCatalog | None = None,
    ) -> list[PluginSpec]:
        """
        解析 Chat 当前插件状态为统一运行规格

        参数:
        - config_manager: 插件全局配置管理器
        - snapshot: 可选单次应用来源, 默认实时读取
        - catalog: 可选已固定的插件目录快照

        返回:
        - list[PluginSpec]: 插件运行规格
        """
        manager = config_manager or PluginConfigManager()
        active_catalog = snapshot.catalog if snapshot is not None else (catalog.snapshot() if catalog is not None else self.catalog.snapshot())
        raw_items: list[dict[str, Any]] = []
        with self._lock:
            states: dict[str, dict[str, Any]] = {
                name: {
                    "enabled": bool(state.get("enabled", False)),
                    "capabilities": self._normalize_caps(state.get("capabilities")),
                    **({"config_version": state["config_version"]} if "config_version" in state else {}),
                    **({"migration_state": state["migration_state"]} if "migration_state" in state else {}),
                }
                for name, state in self._states.items()
            }
        for entry in active_catalog._scan_readonly():
            state: dict[str, Any] = states.get(
                entry.name,
                {"enabled": entry.name == "debug_logger", "capabilities": {}},
            )
            raw_items.append({
                "name": entry.name,
                "enabled": state["enabled"] and entry.check_environment(PluginEnvironment("chat")).allowed,
                "capabilities": state["capabilities"],
                "config_version": state.get("config_version", entry.config_version if entry.name not in states else 0),
                **({"migration_state": state["migration_state"]} if "migration_state" in state else {}),
            })
        return parse_plugin_specs(
            raw_items,
            active_catalog,
            require_available=True,
            migration_manager=manager,
            config_resolver=lambda entry, _config: snapshot.global_config(entry.name) if snapshot is not None else manager.load_global(
                entry.name,
                entry.config_schema,
            ),
        )

    # ---------- 启用状态 ----------

    def is_enabled(self, name: str) -> bool:
        """
        插件是否启用

        参数:
        - name: 名称

        返回:
        - bool: 插件是否启用
        """
        with self._lock:
            return bool(self._states.get(name, {}).get("enabled", name == "debug_logger"))

    def set_enabled(self, name: str, enabled: bool) -> None:
        """
        设置插件聚合开关并持久化

        参数:
        - name: 名称
        - enabled: 是否启用
        """
        if enabled:
            entry = self.catalog.get(name)
            if entry is not None:
                entry.check_environment(PluginEnvironment("chat")).require()
        with self._lock, FileLock(self.state_path.with_name(f".{self.state_path.name}.lock")):
            self._load(strict=True)
            st = self._states.setdefault(name, {"enabled": False, "capabilities": {}})
            st["enabled"] = bool(enabled)
            self._save()

    def set_capability(self, name: str, kind: str, cap: str, enabled: bool) -> bool:
        """
        设置能力独立启用状态并持久化; 类别非法返回 False

        参数:
        - name: 名称
        - kind: 类型
        - cap: 能力名称
        - enabled: 是否启用

        返回:
        - bool:  False
        """
        if kind not in CAPABILITY_KINDS:
            return False
        with self._lock, FileLock(self.state_path.with_name(f".{self.state_path.name}.lock")):
            self._load(strict=True)
            st = self._states.setdefault(name, {"enabled": False, "capabilities": {}})
            caps = self._normalize_caps(st.get("capabilities"))
            caps[kind][cap] = bool(enabled)
            st["capabilities"] = caps
            self._save()
        return True

    def capability_enabled(self, name: str, kind: str, cap: str) -> bool:
        """
        能力独立启用状态 (默认 True)

        参数:
        - name: 名称
        - kind: 类型
        - cap: 能力名称

        返回:
        - bool: 能力独立启用状态 (默认 True)
        """
        with self._lock:
            caps = self._states.get(name, {}).get("capabilities", {})
            return bool(caps.get(kind, {}).get(cap, True))
