"""插件配置域适配器: 复用通用会话覆盖服务, 合并全局和命名配置"""
from __future__ import annotations
from satrap.core.type.plugin.compatibility import PluginEnvironment

from dataclasses import replace
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from satrap.core.config.session_overrides import SessionOverrideService, SessionOverrideStore
from satrap.edictum.plugin.resources import model_reference_fingerprint, MODEL_TYPES, named_model_config
from satrap.core.type.plugin.config import ConfigField, schema_to_payload
from satrap.edictum.plugin.config import PluginConfigManager, validate_config_values

from satrap.core.type.plugin.spec import PluginSpec
from satrap.edictum.plugin.spec import parse_plugin_specs
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.core.type.plugin.catalog import PluginCatalogEntry
from satrap.edictum.plugin.apply import PluginApplySnapshot
from satrap.core.log import logger
from satrap.core.config.model_snapshot import ModelConfigReader

if TYPE_CHECKING:
    from satrap.core.framework.Base import AsyncSession, Session
    from satrap.core.rag import RagService


class PluginInstallConfig(dict[str, Any]):
    """安装参数携带首次技能状态, 不混入插件业务配置字段"""

    def __init__(self, values: dict[str, Any], *, initial_skills: dict[str, bool] | None = None,
                 model_snapshot: ModelConfigReader | None = None,
                 initial_capabilities: dict[str, dict[str, bool]] | None = None,
                 metadata_snapshot: dict[str, Any] | None = None) -> None:
        """
        构建兼容字典的安装参数

        参数:
        - values: 插件业务配置
        - initial_skills: 首次安装的技能独立开关, 默认 None 使用启用状态
        - model_snapshot: 可选旧资源来源, 仅用于生命周期回滚且不作为业务参数传给插件
        - initial_capabilities: 首次发布前的六类能力开关, 默认沿用原能力初始状态
        - metadata_snapshot: 回滚使用的旧元数据, 默认读取当前 meta.yaml
        """
        super().__init__(values)
        self.initial_skills = dict(initial_skills or {})
        self.model_snapshot = model_snapshot
        self.initial_capabilities = {kind: dict(states) for kind, states in (initial_capabilities or {}).items()}
        self.metadata_snapshot = deepcopy(metadata_snapshot) if metadata_snapshot is not None else None


class EffectivePluginConfig(PluginInstallConfig):
    """运行协调器已合成的配置快照, 回滚时不能再次读取最新覆盖"""


class PluginSettingsService:
    """Chat 与平台插件共用的持久化配置入口"""

    def __init__(self, database: str | Path, manager: PluginConfigManager | None = None, *,
                 models: ModelConfigReader | None = None, rag: RagService | None = None) -> None:
        self.manager = manager or PluginConfigManager()
        self.models = models
        self.rag = rag
        self.overrides = SessionOverrideService(SessionOverrideStore(database))

    def _register(self, name: str, schema: dict[str, ConfigField]) -> str:
        namespace = f"plugins.{name}"
        from satrap.edictum.friend_migration import FRIEND_SWITCHES
        self.overrides.register(namespace, lambda values: validate_config_values(schema, {
            key: value for key, value in values.items() if name != "friend_manager" or key not in FRIEND_SWITCHES
        }, session_override=True))
        return namespace

    def get(
        self, session_id: str, name: str, schema: dict[str, ConfigField], named: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """返回显式覆盖, 生效配置, 上层配置和逐字段来源"""
        namespace = self._register(name, schema)
        if name in {"base_take", "memory"}:
            from satrap.edictum.memory_migration import migrate_memory_overrides
            migrate_memory_overrides(self.overrides.store, session_id)
        if name in {"satrap_coding", "permissions"}:
            from satrap.edictum.approval_migration import migrate_approval_overrides
            migrate_approval_overrides(self.overrides.store, session_id)
        global_values = self.manager.load_global_explicit(name, schema)
        layers = [("default", {key: item.default for key, item in schema.items()}), ("global", global_values)]
        if named:
            layers.append(("named", validate_config_values(schema, named)))
        result = self.overrides.resolve(session_id, namespace, layers)
        if name == "friend_manager":
            from satrap.edictum.friend_migration import FRIEND_SWITCHES
            result["overrides"] = {key: value for key, value in result["overrides"].items() if key not in FRIEND_SWITCHES}
        inherited: dict[str, Any] = {}
        inherited_sources: dict[str, str] = {}
        for source, values in layers:
            inherited.update(values)
            inherited_sources.update({key: source for key in values})
        return {**result, "inherited": inherited, "inherited_sources": inherited_sources, "schema": schema_to_payload(schema)}

    def save(
        self, session_id: str, name: str, schema: dict[str, ConfigField], values: dict[str, Any], *,
        expected_revision: int, named: dict[str, Any] | None = None,
        tool_overrides: dict[str, bool] | None = None, expected_tool_revision: int | None = None,
    ) -> dict[str, Any]:
        """
        校验并保存实例参数和可选工具覆盖, 关联修订冲突时整体回滚

        参数:
        - session_id: 当前会话 ID
        - name: 插件名称
        - schema: 插件配置字段定义
        - values: 实例显式参数, 删除字段即恢复继承
        - expected_revision: 参数覆盖的当前修订号
        - named: 可选的上层命名配置, 默认 None
        - tool_overrides: 可选的好友工具显式状态, 默认 None 保持原工具覆盖
        - expected_tool_revision: 携带工具覆盖时必填的当前工具修订号

        返回:
        - 保存后的参数, 来源和修订号; 校验或冲突失败时抛出异常供 API 捕获
        """
        namespace = self._register(name, schema)
        cleaned = validate_config_values(schema, values, session_override=True)
        inherited = self.get(session_id, name, schema, named)["inherited"]
        validate_plugin_settings(name, schema, {**inherited, **cleaned}, models=self.models, rag=self.rag)
        if tool_overrides is not None:
            from satrap.edictum.friend_migration import FRIEND_SWITCHES
            if name != "friend_manager" or not isinstance(tool_overrides, dict) or set(tool_overrides) - set(FRIEND_SWITCHES.values()) or any(type(state) is not bool for state in tool_overrides.values()) or type(expected_tool_revision) is not int or expected_tool_revision < 0:
                raise ValueError("实例工具覆盖或修订号无效")
            self.overrides.store.replace_many(session_id, {namespace: (cleaned, expected_revision),
                                               "plugin_capabilities.friend_manager": (tool_overrides, expected_tool_revision)})
        else:
            self.overrides.save(session_id, namespace, values, expected_revision=expected_revision)
        return self.get(session_id, name, schema, named)

    def tool_settings(self, session_id: str, spec: PluginSpec, entry: PluginCatalogEntry) -> dict[str, Any]:
        """
        在现有实例设置中展示迁移后的工具覆盖, 保留修改和恢复继承入口

        参数:
        - session_id: 当前会话 ID
        - spec: 当前上层安装规格
        - entry: 插件目录条目

        返回:
        - 好友写工具的覆盖, 上层状态和独立修订号, 其它插件返回空对象
        """
        if spec.name != "friend_manager":
            return {}
        from satrap.edictum.friend_migration import FRIEND_SWITCHES, migrate_friend_overrides
        migrate_friend_overrides(self.overrides.store, session_id, spec)
        record = self.overrides.store.read(session_id, "plugin_capabilities.friend_manager")
        return {"tool_overrides": record["overrides"], "tool_revision": record["revision"],
                "inherited_tools": {tool: spec.capabilities.get("tools", {}).get(tool, True) for tool in FRIEND_SWITCHES.values()},
                "tool_descriptions": {tool: entry.capabilities.get("tools", {}).get(tool, tool) for tool in FRIEND_SWITCHES.values()}}


def _validate_model_field_value(models: ModelConfigReader, definition: ConfigField, value: Any) -> None:
    """递归校验单个字段及嵌套容器中的模型配置引用"""
    if value is None:
        return
    if definition.type in MODEL_TYPES:
        if value:
            named_model_config(models, definition.type, str(value))
    elif definition.type == "llms" and isinstance(value, list):
        for item in value:
            if item:
                named_model_config(models, "llm", str(item))
    elif definition.type == "object" and isinstance(value, dict):
        for sub_key, sub_def in definition.fields.items():
            if sub_key in value:
                _validate_model_field_value(models, sub_def, value[sub_key])
    elif definition.type == "list" and isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            for sub_key, sub_def in definition.item_schema.items():
                if sub_key in item:
                    _validate_model_field_value(models, sub_def, item[sub_key])


def validate_model_values(models: ModelConfigReader, schema: dict[str, ConfigField], values: dict[str, Any]) -> None:
    """保存时校验显式模型引用, 允许未启用插件暂存空字段"""
    if not isinstance(values, dict):
        raise ValueError("插件配置必须是对象")
    for key, value in values.items():
        definition = schema.get(key)
        if definition is not None:
            _validate_model_field_value(models, definition, value)


def validate_plugin_settings(name: str, schema: dict[str, ConfigField], values: dict[str, Any], *,
                             models: ModelConfigReader | None = None, rag: RagService | None = None) -> None:
    """所有入口共用字段, 模型引用与领域关联校验"""
    checked = {
        key: value for key, value in values.items()
        if not (value is None and key in schema and schema[key].default is None and not schema[key].nullable)
    }
    cleaned = validate_config_values(schema, checked)
    if models is not None:
        validate_model_values(models, schema, cleaned)
    if name == "rag":
        from satrap.core.rag import validate_rag_config
        # RAG 会加载可选的 FAISS 依赖, 仅在使用知识库功能时导入
        validate_rag_config(cleaned)
        if rag is not None:
            rag.validate_references(cleaned)


def model_options(models: ModelConfigReader) -> dict[str, list[dict[str, str]]]:
    """选择器只返回名称和模型标识, 不返回连接地址与凭据"""
    return {
        kind: [{"value": name, "label": name, "model": str(value.get("model") or "")}
               for name, value in getattr(models, f"list_{target}_configs")(mask_api_key=True).items()]
        for kind, target in MODEL_TYPES.items()
    }


def resolve_session_plugin_config(
    session: Session | AsyncSession, name: str, schema: dict[str, ConfigField], base: dict[str, Any],
) -> dict[str, Any]:
    """在调用方合并结果之上应用数据库覆盖, 独立会话可显式注入存储"""
    store = getattr(session, "plugin_override_store", None)
    if store is None:
        return dict(base)
    if name in {"base_take", "memory"}:
        from satrap.edictum.memory_migration import migrate_memory_overrides
        migrate_memory_overrides(store, session.session_id)
    if name in {"satrap_coding", "permissions"}:
        from satrap.edictum.approval_migration import migrate_approval_overrides
        migrate_approval_overrides(store, session.session_id)
    values = store.read(session.session_id, f"plugins.{name}")["overrides"]
    if name == "friend_manager":
        from satrap.edictum.friend_migration import FRIEND_SWITCHES
        values = {key: value for key, value in values.items() if key not in FRIEND_SWITCHES}
    return {**base, **validate_config_values(schema, values, session_override=True)}


def resolve_runtime_specs(session: Session | AsyncSession, specs: list[PluginSpec], catalog: PluginCatalog, *,
                          snapshot: PluginApplySnapshot | None = None) -> list[PluginSpec]:
    """
    把全局, 命名和会话配置合成为可比较的运行目标

    参数:
    - session: 当前实例, 覆盖仍从其数据库读取
    - specs: 待合成规格
    - catalog: 当前目录或固定目录
    - snapshot: 可选单次应用快照, 默认实时读取全局参数

    返回:
    - 已合成参数, 能力覆盖和模型引用版本的运行目标
    """
    catalog = catalog.snapshot()
    manager: PluginConfigManager | None = None
    store = getattr(session, "plugin_override_store", None)
    if store is not None and any(spec.name == "base_take" for spec in specs):
        from satrap.edictum.memory_migration import migrate_memory_overrides
        if migrate_memory_overrides(store, session.session_id) and not any(spec.name == "memory" for spec in specs):
            specs = [*specs, *parse_plugin_specs(["memory"], catalog, require_available=True)]
    models = getattr(session, "plugin_model_manager", None)
    resolved: list[PluginSpec] = []
    for spec in specs:
        entry = catalog._get_readonly(spec.name)
        if entry is None:
            resolved.append(spec)
            continue
        if spec.name == "friend_manager" and store is not None:
            from satrap.edictum.friend_migration import migrate_friend_overrides
            tool_overrides = migrate_friend_overrides(store, session.session_id, spec)
            spec = replace(spec, capabilities={**spec.capabilities, "tools": {**spec.capabilities.get("tools", {}), **tool_overrides}})
        if snapshot is None:
            if manager is None:
                manager = PluginConfigManager()
            config = manager.resolve(spec.name, entry.config_schema, spec.config)
        else:
            config = snapshot.global_config(spec.name)
            for key, value in spec.config.items():
                field = entry.config_schema.get(key)
                if field is None:
                    logger.warning(f"[插件配置] {spec.name} 会话覆盖键 {key} 未在 schema 声明, 忽略")
                    continue
                config[key] = field.validate(value)
        config = resolve_session_plugin_config(session, spec.name, entry.config_schema, config)
        revision = model_reference_fingerprint(models, entry.config_schema, config) if models is not None and spec.enabled else ""
        # 停用或移除插件不构建资源, 不因模型文件损坏而阻止卸载
        resolved.append(replace(spec, config=config, resources_revision=revision, config_resolved=True,
                                availability=entry.check_environment(getattr(session, "plugin_environment", PluginEnvironment()))))
    return resolved
