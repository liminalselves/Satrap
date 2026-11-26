"""配置加载, 文档校验和配置领域服务"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from satrap.core.config.edictum_service import EdictumConfigService
    from satrap.core.config.session_instance_service import SessionInstanceConfigService

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "EdictumConfigService": (".edictum_service", "EdictumConfigService"),
    "SessionInstanceConfigService": (".session_instance_service", "SessionInstanceConfigService"),
}

__all__ = ["EdictumConfigService", "SessionInstanceConfigService"]


def __getattr__(name: str) -> Any:
    """按需导入配置领域服务, 避免访问子模块时提前加载全部依赖。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """返回可用导出成员。"""
    return sorted({*globals(), *__all__})
