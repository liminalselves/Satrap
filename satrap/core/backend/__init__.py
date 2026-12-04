"""Satrap 后端管理组件导出入口"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from satrap.core.backend.BackendManager import BackendManager
    from satrap.core.backend.config import BackendConfig
    from satrap.core.backend.http_api import BackendHTTPServer

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BackendConfig": (".config", "BackendConfig"),
    "BackendManager": (".BackendManager", "BackendManager"),
    "BackendHTTPServer": (".http_api", "BackendHTTPServer"),
}

__all__ = [
    "BackendManager",
    "BackendConfig",
    "BackendHTTPServer",
]


def __getattr__(name: str) -> Any:
    """按需导入后端管理组件, 避免仅读取 BackendConfig 时拉起平台适配器与 Web 框架。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """返回完整导出列表。"""
    return sorted({*globals(), *__all__})
