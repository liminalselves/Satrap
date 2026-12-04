"""插件宿主接口, 专用服务及交互错误的公共导出"""

from satrap.core.plugin_interop.interaction import PluginInteractionAccess
from satrap.core.plugin_interop.capabilities import PluginHost, StandalonePluginHost
from satrap.core.plugin_interop.telemetry import ModelUsageSummary
from satrap.core.plugin_interop.models import ModelCatalogItem
from satrap.core.type.plugin_interop import ImageArtifact, PluginInteractionError
from satrap.core.plugin_interop.service import AsyncService, Service
from satrap.core.plugin_interop.ui import PluginUiAccess

__all__ = [
    "AsyncService",
    "ImageArtifact",
    "ModelCatalogItem",
    "ModelUsageSummary",
    "PluginHost",
    "PluginInteractionAccess",
    "PluginInteractionError",
    "PluginUiAccess",
    "Service",
    "StandalonePluginHost",
]
