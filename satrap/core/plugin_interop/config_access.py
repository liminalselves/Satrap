"""
插件受控全局配置读写接口

所有写回均经由 PluginConfigManager 锁与严格校验流程, 禁止绕过 schema 写入未声明字段
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from satrap.core.config.model_snapshot import ModelConfigReader
    from satrap.edictum.plugin.catalog import PluginCatalog
    from satrap.edictum.plugin.config import PluginConfigManager


@dataclass(frozen=True)
class PluginConfigAccess:
    """绑定插件身份的配置读取与局部更新入口"""

    _plugin_name: str
    _catalog: PluginCatalog | None = None
    _manager: PluginConfigManager | None = None
    _models: ModelConfigReader | None = None

    def _entry(self):
        """解析当前插件目录条目以获取权威 config_schema"""
        from satrap.edictum.plugin.catalog import PluginCatalog

        catalog = self._catalog or PluginCatalog()
        entry = catalog.get(self._plugin_name)
        if entry is None:
            raise KeyError(f"插件不存在: {self._plugin_name}")
        return entry

    def get(self) -> dict[str, Any]:
        """
        读取合并 schema 默认值后的当前全局生效配置

        返回:
        - 完整生效配置字典
        """
        from satrap.edictum.plugin.config import PluginConfigManager

        entry = self._entry()
        manager = self._manager or PluginConfigManager()
        return manager.load_global(self._plugin_name, entry.config_schema)

    def patch(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        """
        以事务方式合并并严格校验局部字段更新, 原子写回全局插件配置

        参数:
        - updates: 需要更新的顶层配置键值映射

        返回:
        - 更新并重新加载后的全局生效配置
        """
        from satrap.core.config.asr_references import REFERENCE_SCAN_LOCK
        from satrap.core.storage.file_lock import FileLock
        from satrap.edictum.plugin.config import PluginConfigManager, validate_config_values
        from satrap.edictum.plugin.settings import validate_plugin_settings

        if not isinstance(updates, Mapping):
            raise ValueError("配置更新必须是映射对象")
        entry = self._entry()
        manager = self._manager or PluginConfigManager()
        path = manager.global_path(self._plugin_name)
        with REFERENCE_SCAN_LOCK, FileLock(path.with_name(f".{path.name}.lock")):
            explicit = manager.load_global_explicit(self._plugin_name, entry.config_schema)
            merged = {**explicit, **{str(key): value for key, value in updates.items()}}
            cleaned = validate_config_values(entry.config_schema, merged)
            effective = {**{key: field.default for key, field in entry.config_schema.items()}, **cleaned}
            validate_plugin_settings(self._plugin_name, entry.config_schema, effective, models=self._models)
            return manager.save_global(self._plugin_name, entry.config_schema, cleaned)
