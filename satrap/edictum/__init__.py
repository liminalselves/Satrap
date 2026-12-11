"""
edictum: 简易单工作流 Agent 系统

提供 SimpleSession / AsyncSimpleSession: 基于 Session 的高可扩展单 workflow
Agent 框架, 支持命令/工具/MCP/skill/处理器/插件六类能力的注入, 删除, 启停与查看:
- SessionHandler: 函数直注流程 (非 hook), 4 处理点, 优先级排序, before 可改写/拦截
- Plugin: 目录化组合包 (meta.yaml + tools.py/skills.py/mcp.py/handlers.py), 双层启停
- checkpoint 与多模态/流式能力完整
"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from satrap.core.approval.policy import RiskLevel
    from satrap.core.plugin_interop import AsyncService, ImageArtifact, PluginHost, PluginInteractionError, Service
    from satrap.core.type.approval import ApprovalMode, ApprovalRequest, ApprovalResult
    from satrap.core.type.model import RequestContextBlock
    from satrap.core.type.plugin.compatibility import PluginCompatibilityError, PluginEnvironment
    from satrap.edictum.config import EdictumConfigManager
    from satrap.edictum.plugin import Plugin
    from satrap.edictum.registry import (
        EDICTUM_PROVIDER,
        EdictumPluginInstaller,
        EdictumPluginUninstaller,
        EdictumTypeDefinition,
        EdictumTypeRegistry,
        create_default_edictum_type_registry,
    )
    from satrap.edictum.simple_session import (
        AsyncSimpleSession,
        HandlerAbortError,
        HandlerConfig,
        HandlerContext,
        HandlerResult,
        SessionHandler,
        SimpleSession,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ApprovalMode": ("satrap.core.type.approval", "ApprovalMode"),
    "ApprovalRequest": ("satrap.core.type.approval", "ApprovalRequest"),
    "ApprovalResult": ("satrap.core.type.approval", "ApprovalResult"),
    "RiskLevel": ("satrap.core.approval.policy", "RiskLevel"),
    "ImageArtifact": ("satrap.core.plugin_interop", "ImageArtifact"),
    "PluginHost": ("satrap.core.plugin_interop", "PluginHost"),
    "PluginInteractionError": ("satrap.core.plugin_interop", "PluginInteractionError"),
    "Service": ("satrap.core.plugin_interop", "Service"),
    "AsyncService": ("satrap.core.plugin_interop", "AsyncService"),
    "SimpleSession": ("satrap.edictum.simple_session", "SimpleSession"),
    "AsyncSimpleSession": ("satrap.edictum.simple_session", "AsyncSimpleSession"),
    "SessionHandler": ("satrap.edictum.simple_session", "SessionHandler"),
    "RequestContextBlock": ("satrap.core.type.model", "RequestContextBlock"),
    "HandlerConfig": ("satrap.edictum.simple_session", "HandlerConfig"),
    "HandlerContext": ("satrap.edictum.simple_session", "HandlerContext"),
    "HandlerResult": ("satrap.edictum.simple_session", "HandlerResult"),
    "HandlerAbortError": ("satrap.edictum.simple_session", "HandlerAbortError"),
    "Plugin": ("satrap.edictum.plugin", "Plugin"),
    "EDICTUM_PROVIDER": ("satrap.edictum.registry", "EDICTUM_PROVIDER"),
    "EdictumConfigManager": ("satrap.edictum.config", "EdictumConfigManager"),
    "EdictumTypeDefinition": ("satrap.edictum.registry", "EdictumTypeDefinition"),
    "EdictumTypeRegistry": ("satrap.edictum.registry", "EdictumTypeRegistry"),
    "EdictumPluginInstaller": ("satrap.edictum.registry", "EdictumPluginInstaller"),
    "EdictumPluginUninstaller": ("satrap.edictum.registry", "EdictumPluginUninstaller"),
    "create_default_edictum_type_registry": ("satrap.edictum.registry", "create_default_edictum_type_registry"),
    "PluginEnvironment": ("satrap.core.type.plugin.compatibility", "PluginEnvironment"),
    "PluginCompatibilityError": ("satrap.core.type.plugin.compatibility", "PluginCompatibilityError"),
}

__all__ = list(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    """按需导入 edictum 公共组件, 降低包初始化开销。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """返回完整导出列表。"""
    return sorted({*globals(), *__all__})
