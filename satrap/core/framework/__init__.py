"""Satrap 工作流与会话框架公共导出入口"""
from __future__ import annotations

from importlib import import_module
import sys
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .Base import AsyncModelWorkflowFramework, AsyncSession, ModelWorkflowFramework, Session
    from .SessionClassManager import SessionClassConfigManager
    from .SessionManager import SessionEntry, SessionManager, SessionMetadata, SessionPool, SessionRegistry
    from .UserManager import UserInfoStore, UserManager
    from .command import AsyncCommandHandler, CommandHandler
    from .providers import EdictumProvider, SessionClassProvider, SessionProvider, SessionProviderRegistry

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "SessionClassConfigManager": (".SessionClassManager", "SessionClassConfigManager"),
    "SessionManager": (".SessionManager", "SessionManager"),
    "SessionRegistry": (".SessionManager", "SessionRegistry"),
    "SessionPool": (".SessionManager", "SessionPool"),
    "SessionEntry": (".SessionManager", "SessionEntry"),
    "SessionMetadata": (".SessionManager", "SessionMetadata"),
    "UserManager": (".UserManager", "UserManager"),
    "UserInfoStore": (".UserManager", "UserInfoStore"),
    "EdictumProvider": (".providers", "EdictumProvider"),
    "SessionClassProvider": (".providers", "SessionClassProvider"),
    "SessionProvider": (".providers", "SessionProvider"),
    "SessionProviderRegistry": (".providers", "SessionProviderRegistry"),
    "AsyncCommandHandler": (".command", "AsyncCommandHandler"),
    "CommandHandler": (".command", "CommandHandler"),
    "ModelWorkflowFramework": (".Base", "ModelWorkflowFramework"),
    "AsyncModelWorkflowFramework": (".Base", "AsyncModelWorkflowFramework"),
    "Session": (".Base", "Session"),
    "AsyncSession": (".Base", "AsyncSession"),
}

__all__ = list(_LAZY_EXPORTS)


def _load_export(name: str) -> Any:
    """加载并缓存公共组件, 不预先初始化整条框架树。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


class _FrameworkModule(ModuleType):
    """同名子模块加载后仍向调用方提供稳定的公共类导出。"""

    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if name in _LAZY_EXPORTS and isinstance(value, ModuleType):
            return _load_export(name)
        return value


sys.modules[__name__].__class__ = _FrameworkModule


def __getattr__(name: str) -> Any:
    """按需加载框架组件, 避免仅导入子模块时初始化整条框架树。"""
    return _load_export(name)


def __dir__() -> list[str]:
    """返回完整导出列表。"""
    return sorted({*globals(), *__all__})
