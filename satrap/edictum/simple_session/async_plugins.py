"""异步目录插件的安装, 失败回滚与能力卸载"""

from __future__ import annotations
import asyncio
import inspect
import traceback
import weakref
from pathlib import Path
from .recovery import plugin_fingerprint
from satrap.core.plugin_interop.codec import parse_interop
from satrap.core.plugin_interop.capabilities import wrap_plugin_command
from satrap.core.plugin_interop.service import Service, AsyncService
from satrap.edictum.plugin.compatibility import check_plugin_compatibility
from satrap.edictum.plugin.permissions import parse_plugin_permissions, validate_permission_install
from satrap.core.type.plugin.authorization import PluginEntryBinding
from satrap.core.plugin_authorization import bind_plugin_tool, bind_plugin_service
from typing import Any
from satrap.edictum.plugin.config import parse_config_schema
from satrap.core.type.plugin.config import schema_to_payload
from satrap.edictum.plugin.settings import (
    EffectivePluginConfig,
    PluginInstallConfig,
    resolve_session_plugin_config,
)
from satrap.edictum.plugin.resources import PluginResources, MODEL_TYPES
from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.utils.TCBuilder import AsyncTool
from satrap.edictum.plugin import (
    Plugin,
    collect_cleanup,
    collect_commands,
    collect_handlers,
    collect_mcp_clients,
    collect_skills,
    collect_tools,
    collect_services,
    load_plugin_meta,
    parse_capability_descriptions,
)
from satrap.core.utils.attributes import safe_getattr_callable

from satrap.core.log import logger
from .utils import (
    _assert_sync_callbacks,
    _command_intro,
    _add_plugin_sys_path,
    _remove_plugin_sys_path,
    _warn_undeclared_capabilities,
    SessionHandler,
)
from .utils import _plugin_config_manager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .async_ import AsyncSimpleSession


async def install_workflow_plugin(
    session: Any, wf: Any, path: str, config: dict[str, Any] | None = None,
) -> Plugin:
    """
    复用异步目录插件安装器, 为每个流程 WF 保留独立插件宿主

    参数:
    - session: 流程会话, 提供插件环境与实例配置
    - wf: 已初始化的目标工作流
    - path: 插件目录
    - config: 可选插件配置覆盖

    返回:
    - 安装后的插件句柄, 安装失败时传播原异常
    """
    from .async_ import AsyncSimpleSession

    hosts = getattr(session, "_workflow_plugin_hosts", None)
    if hosts is None:
        hosts = {}
        session._workflow_plugin_hosts = hosts
    host = hosts.get(wf)
    if host is None:
        host = AsyncSimpleSession(
            session.session_id, wf.llm, db_path=session.session_ctx.db_path,
            enable_checkpoint=False, plugin_environment=getattr(session, "plugin_environment", None),
        )
        host._wf = wf
        host.plugin_override_store = session.plugin_override_store
        host.plugin_model_manager = session.plugin_model_manager
        host.storage_layout = session.storage_layout
        host.storage_platform_id = session.storage_platform_id
        for attr in ("_plugin_environment", "memory_db", "memory_scope", "_user_manager"):
            if hasattr(session, attr):
                setattr(host, attr, getattr(session, attr))
        previous_guard = wf.tools_manager.effectiveness_guard

        def workflow_tool_effective(tool_name: str) -> bool:
            tool = wf.tools_manager.tools.get(tool_name)
            # flow_snapshot 等 WF 内置工具不属于目录插件宿主; owner_plugin 只是其能力命名,
            # 不能要求宿主 _plugins 里存在同名目录插件。目录插件工具仍走完整启停/权限判定。
            if tool is not None and tool.owner_plugin == "flow_snapshot":
                return previous_guard(tool_name) if previous_guard is not None else True
            return host._tool_effective(tool_name)

        host._workflow_tool_guard = workflow_tool_effective
        host._previous_workflow_tool_guard = previous_guard
        wf.tools_manager.effectiveness_guard = workflow_tool_effective
        hosts[wf] = host
    return await install_plugin(host, path, config)


async def close_workflow_plugin_hosts(session: Any) -> None:
    """
    卸载流程各 WF 的目录插件并释放其资源

    参数:
    - session: 持有插件宿主的流程会话, 重复调用安全
    """
    hosts = getattr(session, "_workflow_plugin_hosts", {})
    for wf, host in list(hosts.items()):
        for plugin in reversed(host.list_plugins()):
            await uninstall_plugin(host, plugin.name)
        if wf.tools_manager.effectiveness_guard is getattr(host, "_workflow_tool_guard", None):
            wf.tools_manager.effectiveness_guard = getattr(host, "_previous_workflow_tool_guard", None)
        del hosts[wf]


async def install_plugin(
    self: AsyncSimpleSession, path: str, config: dict[str, Any] | None = None
) -> Plugin:
    """
    安装目录插件 (异步版支持 mcp.py, 自动接入 MCP 客户端)

    参数:
    - path: 路径
    - config: 配置信息

    任一步失败时回滚已注册能力/MCP 连接与 sys.path, 不留孤儿

    config: 会话级插件配置覆盖, 与全局配置合成后注入 get_tools 工厂

    返回:
    - Plugin: 安装目录插件 (异步版支持 mcp.py, 自动接入 MCP 客户端)
    """
    plugin_dir = Path(path)
    meta = dict(config.metadata_snapshot) if isinstance(config, PluginInstallConfig) and config.metadata_snapshot is not None else load_plugin_meta(plugin_dir)
    check_plugin_compatibility(meta, self.plugin_environment).require()
    if self._wf is None:
        await self.initialize()
    _add_plugin_sys_path(plugin_dir)
    tool_states: dict[str, bool] = {}
    skill_states: dict[str, bool] = {}
    handler_states: dict[str, bool] = {}
    command_states: dict[str, bool] = {}
    mcp_states: dict[str, bool] = {}
    mcp_clients: dict[str, tuple[Any, list[Any]]] = {}
    resources = None
    installed_plugin: Plugin | None = None
    name = ""
    plugin_host = None
    initial_capabilities = config.initial_capabilities if isinstance(config, PluginInstallConfig) else {}
    previous_tools = [(tool, tool.is_enabled()) for tool in self._require_wf().tools_manager.tools.values()]
    cleanup = None
    try:
        name = str(meta.get("name") or "").strip()
        if not name:
            raise ValueError(f"插件 {path} 的 meta.yaml 缺少 name")
        with self._registry_lock:
            if name in self._plugins:
                raise ValueError(f"插件 {name} 已安装")
        wf = self._require_wf()

        interop = parse_interop(meta)
        plugin_host = self._plugin_interop.prepare(name, interop)

        config_schema = parse_config_schema(meta)
        permissions = parse_plugin_permissions(meta, config_schema)
        # 合成插件配置: schema.default < 全局 json < 会话覆盖
        if isinstance(config, EffectivePluginConfig):
            plugin_config = dict(config)
        else:
            plugin_config = _plugin_config_manager().resolve(
                name, config_schema, config
            )
            plugin_config = resolve_session_plugin_config(
                self, name, config_schema, plugin_config
            )
        model_manager = getattr(self, "plugin_model_manager", None)
        if isinstance(config, PluginInstallConfig) and config.model_snapshot is not None:
            model_manager = config.model_snapshot
        if model_manager is None and any(
            item.type in MODEL_TYPES for item in config_schema.values()
        ):
            model_manager = ModelConfigManager(auto_create=False)
        resources = PluginResources(
            model_manager, config_schema, plugin_config, async_=True
        )

        cleanup = collect_cleanup(plugin_dir, name, self)
        services = collect_services(plugin_dir, name, AsyncService, self, plugin_config, resources, plugin_host=plugin_host)
        for service in services.values():
            bind_plugin_service(service, name, permissions, plugin_config, self)
            if not initial_capabilities.get("services", {}).get(service.service_name, True):
                service.disable()
        for t in collect_tools(
            plugin_dir, name, AsyncTool, self, plugin_config, resources, plugin_host=plugin_host
        ):
            tname = t.get_tool_name()
            if tname in wf.tools_manager.tools or tname in tool_states:
                raise ValueError(f"插件 {name} 的工具 {tname} 与已注册工具冲突")
            t.owner_plugin = name
            bind_plugin_tool(t, name, permissions, getattr(t, "config", plugin_config), self)
            wf.tools_manager.register_tool(t)
            tool_states[tname] = initial_capabilities.get("tools", {}).get(tname, True)
            if not tool_states[tname]:
                t.disable()

        mgr = self._get_skills_manager()
        for s in collect_skills(plugin_dir, name, self, plugin_config, plugin_host=plugin_host):
            key = s.skill_id or s.name
            if key in mgr.skills or key in skill_states:
                raise ValueError(f"插件 {name} 的技能 {key} 与已加载技能冲突")
            mgr._register_skill(s)
            skill_states[key] = config.initial_skills.get(key, True) if isinstance(config, PluginInstallConfig) else True

        for h in collect_handlers(
            plugin_dir, name, self, SessionHandler, plugin_config, resources, plugin_host=plugin_host
        ):
            self._validate_handler(h)
            _assert_sync_callbacks(h)
            with self._registry_lock:
                if h.name in self._handlers or h.name in handler_states:
                    raise ValueError(
                        f"插件 {name} 的处理器 {h.name} 与已注册处理器冲突"
                    )
                h.owner_plugin = name
                self._handler_seq += 1
                h._seq = self._handler_seq
                self._handlers[h.name] = h
            handler_states[h.name] = initial_capabilities.get("handlers", {}).get(h.name, True)
            if not handler_states[h.name]:
                h.enabled = False

        descriptions = parse_capability_descriptions(meta)
        _sync_commands, async_commands = collect_commands(
            plugin_dir, name, self, plugin_config, resources, plugin_host=plugin_host
        )
        for cname, chandler in async_commands.items():
            chandler = wrap_plugin_command(self._plugin_interop, name, cname, chandler)
            async_commands[cname] = chandler
            if cname in self.command_handler.commands or cname in command_states:
                raise ValueError(f"插件 {name} 的命令 {cname} 与已注册命令冲突")
            self.command_handler.register_command(
                cname, chandler, intro=_command_intro(chandler, descriptions.get("commands", {}).get(cname)),
                permission_binding=PluginEntryBinding(name, "commands", cname, permissions, plugin_config, weakref.ref(chandler), weakref.ref(self))
                if cname in permissions.commands or getattr(chandler, "requires_native_scope", False) is True else None,
            )
            command_states[cname] = initial_capabilities.get("commands", {}).get(cname, True)
            if not command_states[cname]:
                self.command_handler.disable_command(cname)

        for mcp_name, client in collect_mcp_clients(plugin_dir, name, self, plugin_config, resources, plugin_host=plugin_host).items():
            if mcp_name in self._mcp_clients or mcp_name in mcp_states:
                raise ValueError(f"插件 {name} 的 MCP 连接 {mcp_name} 与已接入连接冲突")
            try:
                adapters = await client.register_tools(
                    wf.tools_manager, name_prefix=name
                )
            except (Exception, asyncio.CancelledError):
                close = safe_getattr_callable(client, "close")
                if close is not None:
                    await close()
                raise
            for adapter in adapters:
                adapter.owner_plugin = name
            mcp_clients[mcp_name] = (client, list(adapters))
            mcp_states[mcp_name] = initial_capabilities.get("mcp", {}).get(mcp_name, True)
            if not mcp_states[mcp_name]:
                for adapter in adapters:
                    adapter.disable()

        plugin = Plugin(
            recovery_fingerprint=plugin_fingerprint(plugin_dir, plugin_config, model_manager, config_schema),
            name=name,
            version=str(meta.get("version") or ""),
            author=str(meta.get("author") or ""),
            repo=str(meta.get("repo") or ""),
            description=str(meta.get("description") or ""),
            path=str(plugin_dir),
        )
        plugin.resources = resources
        validate_permission_install(permissions, tool_states, async_commands, services)
        plugin._session = self
        plugin._cleanup = cleanup
        plugin.tools = tool_states
        plugin.skills = skill_states
        plugin.mcp = mcp_states
        plugin._mcp_clients = mcp_clients
        plugin.handlers = handler_states
        plugin.commands = command_states
        plugin.interop = interop
        plugin._metadata = dict(meta)
        plugin._services = services
        plugin.services = {service_name: initial_capabilities.get("services", {}).get(service_name, True) for service_name in services}
        plugin.capability_descriptions = descriptions
        # 命令帮助与能力展示共用声明, 未匹配项仅警告, 不额外注册能力
        plugin.config_schema = schema_to_payload(config_schema)
        _warn_undeclared_capabilities(
            name,
            plugin.capability_descriptions,
            {
                "tools": tool_states,
                "skills": skill_states,
                "mcp": mcp_states,
                "handlers": handler_states,
                "commands": command_states,
                "services": plugin.services,
            },
        )
        with self._registry_lock:
            self._plugins[name] = plugin
            installed_plugin = plugin
        for key, enabled in skill_states.items():
            if not enabled:
                await mgr.deactivate_async(key, wf)
            elif not await mgr.activate_async(key, wf):
                raise RuntimeError(f"插件 {name} 的技能 {key} 激活失败")
        self._plugin_interop.activate(plugin, services)
        await self._plugin_interop.synchronize_skills_async()
        logger.info(f"[edictum] 插件 {name} 已安装")
        return plugin
    except (Exception, asyncio.CancelledError):
        if plugin_host is not None:
            self._plugin_interop.remove(name)
        logger.error(f"[edictum] 插件安装失败, 插件={name}\n{traceback.format_exc()}")
        if resources is not None:
            await resources.aclose()
        _remove_plugin_sys_path(plugin_dir)
        wf = self._wf
        if wf is not None:
            for tname in tool_states:
                wf.tools_manager.unregister_tool(tname)
        mgr = self._skills_manager
        if mgr is not None:
            for key in skill_states:
                if wf is not None:
                    await mgr.deactivate_async(key, wf)
                mgr.unregister_skill(key)
        if installed_plugin is not None:
            with self._registry_lock:
                self._plugins.pop(name, None)
        for hname in handler_states:
            with self._registry_lock:
                handler = self._take_handler_locked(hname)
            if handler is not None:
                await asyncio.to_thread(self._close_handler, hname, handler)
        for cname in command_states:
            self.command_handler.unregister_command(cname)
        for mcp_name, (client, adapters) in mcp_clients.items():
            if wf is not None:
                for adapter in adapters:
                    wf.tools_manager.unregister_tool(adapter.get_tool_name())
            close = safe_getattr_callable(client, "close")
            if close is not None:
                try:
                    await close()
                except Exception:
                    logger.error(f"[edictum] 插件 {name} 的 MCP {mcp_name} 回滚关闭失败\n{traceback.format_exc()}")
        for tool, was_enabled in previous_tools:
            tool.enable() if was_enabled else tool.disable()   # 安装回滚后保留已有工具的启用状态
        if cleanup is not None:
            try:
                result = cleanup(self)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.error(f"[edictum] 插件 {name} 安装回滚清理失败\n{traceback.format_exc()}")
        await self._plugin_interop.synchronize_skills_async()
        raise


async def uninstall_plugin(self: AsyncSimpleSession, name: str) -> bool:
    """
    卸载插件: 回收其全部能力 (含断开 MCP 连接), 不留孤儿

    参数:
    - name: 名称

    返回:
    - bool: 卸载插件: 回收其全部能力 (含断开 MCP 连接), 不留孤儿
    """
    self._plugin_interop.check_remove(name)
    with self._registry_lock:
        plugin = self._plugins.pop(name, None)
    if plugin is None:
        return False
    self._plugin_interop.remove(name)
    _remove_plugin_sys_path(Path(plugin.path))
    wf = self._require_wf()
    for tname in plugin.tools:
        wf.tools_manager.unregister_tool(tname)
    mgr = self._skills_manager
    if mgr is not None:
        for sname in plugin.skills:
            await mgr.deactivate_async(sname, wf)
            mgr.unregister_skill(sname)
    for mcp_name, (client, adapters) in plugin._mcp_clients.items():
        for adapter in adapters:
            wf.tools_manager.unregister_tool(adapter.get_tool_name())
        close = safe_getattr_callable(client, "close")
        if close is not None:
            try:
                await close()
            except Exception as e:
                logger.warning(f"[edictum] 插件 {name} 的 MCP {mcp_name} 断开失败: {e}")
    for hname in list(plugin.handlers):
        with self._registry_lock:
            handler = self._take_handler_locked(hname)
        if handler is not None:
            await asyncio.to_thread(self._close_handler, hname, handler)
    for cname in plugin.commands:
        self.command_handler.unregister_command(cname)
    cleanup = plugin._cleanup
    if cleanup is not None:
        try:
            result = cleanup(self)
            if inspect.isawaitable(result):
                await result
        except Exception as e:
            logger.warning(f"[edictum] 插件 {name} 清理回调失败: {e}")
    if plugin.resources is not None:
        await plugin.resources.aclose()
    await self._plugin_interop.synchronize_skills_async()
    logger.info(f"[edictum] 插件 {name} 已卸载")
    return True


async def enable_plugin(self: AsyncSimpleSession, name: str) -> bool:
    """
    启用插件 (按独立状态恢复名下能力, 独立停用的保持停用)

    参数:
    - name: 名称

    返回:
    - bool: 启用插件 (按独立状态恢复名下能力, 独立停用的保持停用)
    """
    with self._registry_lock:
        plugin = self._plugins.get(name)
        if plugin is None:
            return False
        check_plugin_compatibility(load_plugin_meta(Path(plugin.path)), self.plugin_environment).require()
        if plugin.enabled:
            return True
        self._plugin_interop.check_change(name, enabled=True)
        plugin.enabled = True
    # 工具/处理器/MCP 由执行路径合成承担 (effectiveness_guard / _enabled_handlers), 无需恢复循环
    try:
        await self._plugin_interop.synchronize_skills_async()
    except (Exception, asyncio.CancelledError):
        plugin.enabled = False
        await self._plugin_interop.synchronize_skills_async()
        raise
    for cname, st in plugin.commands.items():
        if st:
            self.command_handler.enable_command(cname)
    return True


async def disable_plugin(self: AsyncSimpleSession, name: str) -> bool:
    """
    停用插件 (压制名下全部能力, 不改独立状态; 工具/处理器由执行路径合成压制)

    参数:
    - name: 名称

    返回:
    - bool: 停用插件 (压制名下全部能力, 不改独立状态; 工具/处理器由执行路径合成压制)
    """
    with self._registry_lock:
        plugin = self._plugins.get(name)
        if plugin is None:
            return False
        if not plugin.enabled:
            return True
        self._plugin_interop.check_change(name, enabled=False)
        plugin.enabled = False
        self._plugin_interop.revoke_references(name)
    try:
        await self._plugin_interop.synchronize_skills_async()
    except (Exception, asyncio.CancelledError):
        plugin.enabled = True
        await self._plugin_interop.synchronize_skills_async()
        raise
    for cname in plugin.commands:
        self.command_handler.disable_command(cname)
    return True
