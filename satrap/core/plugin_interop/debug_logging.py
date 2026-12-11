"""
原生命令的对象级诊断设置接口

真实入口和调用者由宿主核验, 插件不能传入任意群号或通过模型工具修改设置
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, cast
from weakref import ref

from satrap.core.call_context import current_call_origin, current_tool_workflow
from satrap.core.log import logger
from satrap.core.type.debug import DebugMode, DebugObject
from satrap.core.log.debug.context import current_debug_object
from satrap.core.log.debug.policy import policy_store
from satrap.core.type.plugin.authorization import PluginEntryBinding
from satrap.core.type.plugin.permissions import PluginPermissions
from satrap.core.plugin_authorization import authorize_management_permissions, require_plugin_entry_permission

if TYPE_CHECKING:
    from satrap.core.framework.command.async_ import AsyncCommandHandler
    from .capabilities import PluginHost


class _DebugSettings:
    """使用同一对象策略实现插件和流程宿主的诊断命令"""

    def _authorize_object(self, *, global_default: bool = False) -> DebugObject | None:
        raise NotImplementedError

    @staticmethod
    def _require_management(binding: PluginEntryBinding, global_default: bool) -> None:
        require_plugin_entry_permission(binding, refresh=True)
        if current_call_origin() is not None:
            name = "debug_default_manage" if global_default else "debug_manage"
            decision = authorize_management_permissions(binding, (name,))
            if decision.status != "allowed":
                raise PermissionError("当前用户没有高级 Debug 管理权限")
            if global_default and any(grant.source == "administrator_chat" for grant in decision.grants):
                raise PermissionError("群内管理授权不能修改整体 Debug 默认")

    def status(self) -> dict[str, object]:
        """
        查询当前可信对象设置, 不激活其它上下文

        返回:
        - 稳定对象, 模式, 生效值及修订
        """
        obj = self._authorize_object()
        assert obj is not None
        selection = policy_store().read().resolve(obj)
        return {**asdict(selection), "object": obj.payload()}

    def set_mode(self, mode: DebugMode) -> dict[str, object]:
        """
        修改当前对象覆盖, 下一请求读取新设置

        参数:
        - mode: inherit, on 或 off

        返回:
        - 修改后的对象状态
        """
        obj = self._authorize_object()
        assert obj is not None
        store = policy_store()
        previous = store.read().resolve(obj)
        store.set_object(obj, mode, previous.revision)
        origin = current_call_origin()
        logger.info(f"[高级 Debug 设置] object={obj.key} actor={origin.actor_id if origin else 'local'} old={previous.mode} new={mode}")
        return self.status()

    def default_status(self) -> dict[str, object]:
        """
        读取整体默认, 需要全局管理身份

        返回:
        - 整体默认及修订
        """
        self._authorize_object(global_default=True)
        snapshot = policy_store().snapshot()
        policy = snapshot["policy"]
        assert isinstance(policy, dict)
        return {"default_enabled": policy["default_enabled"], "revision": snapshot["revision"]}

    def set_default(self, enabled: bool) -> dict[str, object]:
        """
        修改未覆盖对象动态继承的默认设置

        参数:
        - enabled: 新的默认开关

        返回:
        - 修改后的默认与修订
        """
        self._authorize_object(global_default=True)
        store = policy_store()
        previous = store.snapshot()
        revision = previous["revision"]
        assert isinstance(revision, str)
        store.set_default(enabled, revision)
        origin = current_call_origin()
        logger.info(f"[高级 Debug 设置] default={enabled} actor={origin.actor_id if origin else 'local'}")
        return self.default_status()


@dataclass(frozen=True)
class DebugLoggingAccess(_DebugSettings):
    """绑定插件安装代次和真实原生命令的诊断管理入口"""
    _host: PluginHost

    def _authorize_object(self, *, global_default: bool = False) -> DebugObject | None:
        runtime = self._host._runtime()
        invocation = runtime.require_execution(self._host)
        session = runtime.session()
        if invocation.kind != "commands" or invocation.parent is not None or current_tool_workflow() is not None:
            raise PermissionError("Debug 设置只能由可信用户原生命令管理")
        registry = runtime.command_registry()
        binding = getattr(registry, "_permission_bindings", {}).get(invocation.name)
        if not isinstance(binding, PluginEntryBinding) or binding.plugin_name != invocation.plugin:
            raise PermissionError("Debug 命令缺少有效权限绑定")
        if current_call_origin() is None and session.plugin_environment.session_type == "platform":
            raise PermissionError("平台 Debug 命令缺少真实发话者身份")
        self._require_management(binding, global_default)
        return None if global_default else current_debug_object(session)


@dataclass(frozen=True)
class _FlowDebugSettings(_DebugSettings):
    binding: PluginEntryBinding

    def _authorize_object(self, *, global_default: bool = False) -> DebugObject | None:
        origin = current_call_origin()
        if origin is None:
            raise PermissionError("平台 Debug 命令缺少真实发话者身份")
        self._require_management(self.binding, global_default)
        return None if global_default else DebugObject.from_origin(origin)


def execute_debug_command(access: _DebugSettings, args: tuple[str, ...]) -> str:
    """查询或修改当前诊断对象及全局默认"""
    try:
        if not args or args == ("status",):
            status = access.status()
            return f"当前对象 Debug: {status['mode']}; 生效: {'开启' if status['enabled'] else '关闭'}; revision={status['revision']}"
        if len(args) == 1 and args[0] in {"on", "off", "reset"}:
            mode = cast(DebugMode, {"on": "on", "off": "off", "reset": "inherit"}[args[0]])
            access.set_mode(mode)
            label = {"on": "已开启", "off": "已关闭", "inherit": "已恢复继承默认"}[mode]
            return f"当前对象高级 Debug {label} ({mode}), 从下一请求生效; 设置绑定对象, /new 后继续生效"
        if len(args) == 2 and args[0] == "default" and args[1] in {"status", "on", "off"}:
            result = access.default_status() if args[1] == "status" else access.set_default(args[1] == "on")
            return f"整体 Debug 默认: {'开启' if result['default_enabled'] else '关闭'}; 仅影响继承默认的对象"
        return "用法: /debug on|off|reset|status; /debug default on|off|status"
    except (OSError, ValueError, PermissionError, TimeoutError) as error:
        return f"高级 Debug 设置失败: {error}"


@lru_cache(maxsize=1)
def _debug_permissions() -> PluginPermissions:
    from satrap.edictum.plugin.base import load_plugin_meta
    from satrap.edictum.plugin.catalog import PLUGINS_PRESET_DIR
    from satrap.edictum.plugin.permissions import parse_plugin_permissions

    return parse_plugin_permissions(load_plugin_meta(PLUGINS_PRESET_DIR / "debug_logger"), {})


def register_flow_debug_command(registry: AsyncCommandHandler) -> None:
    """在流程宿主注册 Debug 命令, 使用官方诊断插件的管理权限声明"""
    async def command(*args: str) -> str:
        return await asyncio.to_thread(execute_debug_command, access, args)

    binding = PluginEntryBinding("debug_logger", "commands", "debug", _debug_permissions(), {}, ref(command))
    access = _FlowDebugSettings(binding)
    registry.register_command("debug", command, intro="管理当前对话的流程诊断", permission_binding=binding)
