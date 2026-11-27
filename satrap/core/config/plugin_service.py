"""插件管理目录, 汇总来源与配置引用而不导入插件代码"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, TypedDict
import hashlib
import json

from satrap.display.plugins import ChatPluginRegistry
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.config import PluginConfigManager, validate_config_values
from satrap.core.type.plugin.config import schema_to_payload
from satrap.edictum.plugin.settings import validate_plugin_settings
from satrap.core.config.asr_references import REFERENCE_SCAN_LOCK
from satrap.core.config.agent_routing import validate_session_bindings
from satrap.core.config.document import ConfigRevisionConflict, config_document_revision
from satrap.core.config.model_snapshot import ModelConfigReader
from satrap.core.storage.file_lock import FileLock
from satrap.core.config.edictum_service import EdictumConfigService
from satrap.core.type.plugin.compatibility import PluginEnvironment
from satrap.edictum.plugin.spec import parse_plugin_specs
from satrap.edictum.registry import EDICTUM_PROVIDER

if TYPE_CHECKING:
    from satrap.core.rag import RagService


class PluginHealthSource(TypedDict):
    """运行服务观测结果, 认证失败与离线分开"""

    service: str
    state: Literal["available", "offline", "auth_required", "error"]
    as_of: float | None


class PluginHealthCoverage(TypedDict):
    """当前配置期望来源的观测覆盖"""

    complete: bool
    expected_services: list[str]
    sources: list[PluginHealthSource]


class PluginHealth(TypedDict):
    """批量目录中的独立健康资料"""

    state: Literal["healthy", "attention", "disabled", "unknown"]
    reason: Literal["ok", "instance_error", "execution_off", "all_disabled", "not_used", "source_unavailable", "not_loaded"]
    """判定依据, 前端据此说明未知或停用的原因"""
    as_of: float | None
    coverage: PluginHealthCoverage
    instances: list[dict[str, object]]


class PluginManagementService:
    """独立管理页的插件元数据服务"""

    def __init__(
        self,
        catalog: PluginCatalog,
        configs: dict[str, dict[str, Any]],
        chat: ChatPluginRegistry,
        *,
        manager: PluginConfigManager | None = None,
        models: ModelConfigReader | None = None,
        rag: RagService | None = None,
        edictum: EdictumConfigService | None = None,
    ) -> None:
        """
        初始化插件目录服务

        参数:
        - catalog: 共享插件目录
        - configs: Edictum 命名配置快照
        - chat: Chat 插件状态注册表
        - manager: 全局参数管理器, 默认使用共享用户配置目录
        - models: 可选的模型引用校验服务
        - rag: 可选的知识库引用校验服务
        - edictum: 可选的命名配置写入服务
        """
        self.catalog = catalog
        self.configs = configs
        self.chat = chat
        self.chat.catalog = catalog
        self.manager = manager or PluginConfigManager()
        self.models = models
        self.rag = rag
        self.edictum = edictum

    def _revision(self, name: str) -> str:
        """
        计算配置文件版本, 保留缺失文件与空配置的区别

        参数:
        - name: 插件名称

        返回:
        - 原始文件内容的 SHA256, 文件缺失时为 missing
        """
        path = self.manager.global_path(name)
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "missing"

    def get_config(self, name: str) -> dict[str, Any]:
        """
        读取全局显式配置、生效配置和并发版本

        参数:
        - name: 目录中的插件名称

        返回:
        - 全局配置快照, 不存在时抛出 KeyError
        """
        entry = self.catalog.get(name)
        if entry is None:
            raise KeyError(f"插件不存在: {name}")
        path = self.manager.global_path(name)
        with REFERENCE_SCAN_LOCK, FileLock(path.with_name(f".{path.name}.lock")):
            overrides = self.manager.load_global_explicit(name, entry.config_schema)
            host = self.manager.host_state(name)
            return {"ok": True, "schema": schema_to_payload(entry.config_schema), "overrides": overrides,
                    "config": {**{key: field.default for key, field in entry.config_schema.items()}, **overrides},
                    "revision": self._revision(name), "updated_at": host["updated_at"]}

    def save_config(self, name: str, values: dict[str, Any], expected_revision: str) -> dict[str, Any]:
        """
        校验并保存全局显式参数, 拒绝覆盖其他页面的并发修改

        参数:
        - name: 插件名称
        - values: 显式配置, 空对象恢复全部默认值
        - expected_revision: 编辑开始时读取的文件版本

        返回:
        - 保存后的完整快照, 冲突时抛出 ConfigRevisionConflict
        """
        entry = self.catalog.get(name)
        if entry is None:
            raise KeyError(f"插件不存在: {name}")
        path = self.manager.global_path(name)
        with REFERENCE_SCAN_LOCK, FileLock(path.with_name(f".{path.name}.lock")):
            if not expected_revision or self._revision(name) != expected_revision:
                raise ConfigRevisionConflict("全局参数已被其他页面修改, 请重新读取后合并")
            cleaned = validate_config_values(entry.config_schema, values)
            effective = {**{key: field.default for key, field in entry.config_schema.items()}, **cleaned}
            validate_plugin_settings(name, entry.config_schema, effective, models=self.models, rag=self.rag)
            self.manager.save_global(name, entry.config_schema, cleaned)
            return {**self.get_config(name), "saved": True}

    # ---------- 插件节点全局默认 (<插件名>.flow_nodes.json) ----------

    def get_flow_nodes(self, name: str) -> dict[str, Any]:
        """
        读取插件节点全局默认与并发版本

        参数:
        - name: 目录中的插件名称

        返回:
        - {"ok": True, "nodes": {节点名: {version, config}}, "revision": str, "schema": {节点名: 配置schema}}
        """
        entry = self.catalog.get(name)
        if entry is None:
            raise KeyError(f"插件不存在: {name}")
        nodes = self.manager.load_flow_nodes_global(name)
        return {
            "ok": True,
            "nodes": nodes,
            "revision": self.manager.flow_nodes_revision(name),
            "schema": {node.type.rsplit(".", 1)[-1]: node.to_payload()["schema"] for node in entry.flow_nodes},
        }

    def save_flow_nodes(self, name: str, nodes: dict[str, Any], expected_revision: str) -> dict[str, Any]:
        """
        校验并保存插件节点全局默认, 字段按各节点 config_schema 校验

        参数:
        - name: 插件名称
        - nodes: {节点名: {version?: int, config: {字段: 值}}}
        - expected_revision: 编辑开始时读取的文件版本

        返回:
        - 保存后的完整快照; 并发冲突抛 ConfigRevisionConflict
        """
        entry = self.catalog.get(name)
        if entry is None:
            raise KeyError(f"插件不存在: {name}")
        declared = {node.type.rsplit(".", 1)[-1]: node for node in entry.flow_nodes}
        cleaned: dict[str, dict[str, Any]] = {}
        for node_name, spec in nodes.items():
            node_type = declared.get(str(node_name))
            if node_type is None:
                raise ValueError(f"插件 {name} 未声明节点 {node_name}")
            if not isinstance(spec, dict):
                raise ValueError(f"节点 {node_name} 的默认必须是对象")
            spec_map = dict(spec)
            config = spec_map.get("config") or {}
            if not isinstance(config, dict):
                raise ValueError(f"节点 {node_name}.config 必须是对象")
            version = spec_map.get("version", node_type.version)
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise ValueError(f"节点 {node_name}.version 必须是正整数")
            if version != node_type.version:
                # 插件全局默认写入时必须是当前契约版本; 低版本由宿主加载时迁移
                raise ValueError(f"节点 {node_name}.version 必须等于当前契约版本 {node_type.version}")
            cleaned[str(node_name)] = {
                "version": version,
                "config": validate_config_values(node_type.config_schema, config),
            }
        saved = self.manager.save_flow_nodes_global(name, cleaned, expected_revision=expected_revision)
        return {**self.get_flow_nodes(name), "saved": True, "nodes": saved}

    def list_plugins(self) -> list[dict[str, Any]]:
        """
        汇总目录来源与使用位置数量

        返回:
        - 插件列表, 使用数量包含已配置的 Chat 和所有引用该插件的命名配置
        """
        refs_by_plugin: dict[str, list[str]] = {}
        for config_name, config in self.configs.items():
            seen: set[str] = set()
            for item in config.get("plugins", []):
                plugin_name = item if isinstance(item, str) else item.get("name") if isinstance(item, dict) else None
                if isinstance(plugin_name, str) and plugin_name not in seen:
                    seen.add(plugin_name)
                    refs_by_plugin.setdefault(plugin_name, []).append(config_name)

        if hasattr(self.catalog, "_payload_records_readonly"):
            records = list(self.catalog._payload_records_readonly())
        else:
            preset_root = self.catalog.preset_dir.resolve()
            records = [(entry, "", entry.path.resolve().is_relative_to(preset_root)) for entry in self.catalog.scan()]

        names = [entry.name for entry, _, _ in records]
        if hasattr(self.chat, "summary_states"):
            chat_summary = self.chat.summary_states(names)
        else:
            chat_summary = {
                item["name"]: (bool(item.get("enabled", False)), bool(item.get("configured", False)))
                for item in self.chat.scan()
            }
        if hasattr(self.manager, "host_states_for"):
            host_states = self.manager.host_states_for(names)
        else:
            host_states = {name: self.manager.host_state(name) for name in names}

        result: list[dict[str, Any]] = []
        for entry, raw_json, is_builtin in records:
            references = refs_by_plugin.get(entry.name, [])
            chat_enabled, chat_configured = chat_summary.get(entry.name, (False, False))
            payload = json.loads(raw_json) if raw_json else entry.to_payload()
            host = host_states[entry.name]
            payload.update(
                source="builtin" if is_builtin else "user",
                # Chat 默认启用的插件未写入配置也算使用位置, 与健康判定口径一致
                usage_count=len(references) + int(chat_configured or chat_enabled),
                edictum_configs=list(references),
                chat_enabled=chat_enabled,
                execution_enabled=host["execution_enabled"],
                host_revision=host["revision"],
            )
            result.append(payload)
        return result

    def enabled_plugin_names(self) -> set[str]:
        """
        汇总任一使用位置按书面配置启用的插件名称

        返回:
        - Chat 已配置且启用, 或任一 Edictum 命名配置中条目启用的插件名称集合; 命名配置自身的启用开关不影响
        """
        enabled = {item["name"] for item in self.chat.scan() if item.get("configured") and item.get("enabled")}
        for config in self.configs.values():
            for item in config.get("plugins", []):
                if isinstance(item, str):
                    enabled.add(item)
                elif isinstance(item, dict) and isinstance(item.get("name"), str) and item.get("enabled", True):
                    enabled.add(item["name"])
        return enabled

    def loaded_plugins_by_platform(self, platforms: list[dict[str, Any]]) -> dict[str, set[str]]:
        """
        按平台已写入的会话绑定汇总各平台加载的插件

        参数:
        - platforms: 规范化平台配置列表

        返回:
        - 平台 ID 到插件名称集合; 平台与命名配置的启用开关不影响结果, 只看插件条目自身启用与适用声明
        """
        result: dict[str, set[str]] = {}
        for platform in platforms:
            platform_type = str(platform.get("type", ""))
            names: set[str] = set()
            config_names: set[str] = set()
            if str(platform.get("session_provider", "session_class")) == EDICTUM_PROVIDER:
                config_names.add(str(platform.get("session_type", "")))
            for binding in validate_session_bindings(platform.get("session_bindings")).values():
                if binding.get("mode") == "value" and binding.get("provider") == EDICTUM_PROVIDER:
                    config_names.add(str(binding.get("config_name", "")))
            for config_name in config_names:
                config = self.configs.get(config_name)
                if config is None:
                    continue
                for item in config.get("plugins", []):
                    name = item if isinstance(item, str) else item.get("name") if isinstance(item, dict) else None
                    if not isinstance(name, str) or (isinstance(item, dict) and not item.get("enabled", True)):
                        continue
                    entry = self.catalog.get(name)
                    if entry is not None and platform_type and entry.check_environment(PluginEnvironment("platform", platform_type)).allowed:
                        names.add(name)
            result[str(platform.get("id", ""))] = names
        return result

    def get_usages(self, name: str) -> dict[str, Any]:
        """
        列出可添加的位置及各位置的独立配置快照

        参数:
        - name: 插件名称

        返回:
        - Chat 与所有 Edictum 命名配置的位置, 包含并发版本及可用性
        """
        entry = self.catalog.get(name)
        if entry is None:
            raise KeyError(f"插件不存在: {name}")
        self.chat.refresh()
        chat = next(item for item in self.chat.scan() if item["name"] == name)
        locations = [{"kind": "chat", "id": "chat", "label": "Chat", "present": chat["configured"], "enabled": chat["enabled"],
                      "capabilities": {kind: {item["name"]: item["enabled"] for item in items} for kind, items in chat["capabilities"].items()},
                      "revision": chat["revision"], "availability": chat["availability"], "parent_enabled": True}]
        types = {item["name"]: item for item in self.edictum.list_types()} if self.edictum else {}
        for config_name, config in self.configs.items():
            existing = next((item for item in config.get("plugins", []) if (item if isinstance(item, str) else item.get("name")) == name), None)
            state = {"enabled": True, "capabilities": {}} if isinstance(existing, str) else existing or {}
            can_add = bool(types.get(config.get("edictum_type"), {}).get("capabilities", {}).get("plugins", True))
            locations.append({"kind": "edictum", "id": config_name, "label": config_name,
                              "present": existing is not None, "enabled": state.get("enabled", True), "capabilities": state.get("capabilities", {}),
                              "revision": config_document_revision(config), "parent_enabled": config.get("enabled", True),
                              "availability": {"allowed": can_add, "message": "激活实例时校验适用平台" if can_add else "此 Edictum 类型不支持插件"}})
        return {"ok": True, "locations": locations}

    def save_usage(self, name: str, kind: str, location_id: str, state: dict[str, Any], expected_revision: str) -> dict[str, Any]:
        """
        保存一个位置的插件引用, 保留其他插件及已有参数覆盖

        参数:
        - name: 插件名称
        - kind: chat 或 edictum
        - location_id: Chat 固定标识或命名配置名称
        - state: present、enabled 和 capabilities 草稿
        - expected_revision: 该使用位置的编辑版本

        返回:
        - 最新位置快照及 saved 标识; 冲突时不写入配置
        """
        entry = self.catalog.get(name)
        if entry is None:
            raise KeyError(f"插件不存在: {name}")
        if set(state) - {"present", "enabled", "capabilities"} or not isinstance(state.get("present"), bool) or not isinstance(state.get("enabled"), bool):
            raise ValueError("使用位置配置必须包含布尔值 present 和 enabled")
        spec = parse_plugin_specs([{"name": name, "enabled": state["enabled"], "capabilities": state.get("capabilities", {}),
                                   "config_version": entry.config_version}], self.catalog, require_available=True)[0]
        if kind == "chat" and location_id == "chat":
            if state["present"] and spec.enabled:
                entry.check_environment(PluginEnvironment("chat")).require()
            self.chat.configure(name, {"enabled": spec.enabled, "capabilities": spec.capabilities} if state["present"] else None, expected_revision)
        elif kind == "edictum" and self.edictum is not None:
            current = self.edictum.get(location_id)
            if current is None:
                raise KeyError("Edictum 配置不存在")
            if config_document_revision(current) != expected_revision:
                raise ConfigRevisionConflict("Edictum 配置已被修改, 请重新读取后合并")
            existing = next((item for item in current.get("plugins", []) if (item if isinstance(item, str) else item.get("name")) == name), None)
            replacement = {**(existing if isinstance(existing, dict) else {}), "name": name, "enabled": spec.enabled, "capabilities": spec.capabilities,
                           **({"config_version": spec.config_version} if spec.config_version else {})}
            if state["present"] and spec.enabled:
                definition = next(item for item in self.edictum.list_types() if item["name"] == current["edictum_type"])
                if not definition["capabilities"]["plugins"]:
                    raise ValueError("此 Edictum 类型不支持插件")
            others = [item for item in current.get("plugins", []) if (item if isinstance(item, str) else item.get("name")) != name]
            if state["present"]:
                others.append(replacement)
            self.edictum.update(location_id, {"plugins": others}, expected_revision=expected_revision)
            self.configs = self.edictum.list_configs()
        else:
            raise ValueError("未知使用位置")
        return {**self.get_usages(name), "saved": True}
