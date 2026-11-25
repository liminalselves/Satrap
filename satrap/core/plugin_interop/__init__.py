"""插件宿主接口, 专用服务及交互错误的公共导出"""

from satrap.core.plugin_interop.capabilities import PluginHost, StandalonePluginHost
from satrap.core.plugin_interop.models import ModelCatalogItem
from satrap.core.plugin_interop.telemetry import ModelUsageSummary
from satrap.core.type.plugin_interop import ImageArtifact, PluginInteractionError
from satrap.core.plugin_interop.service import AsyncService, Service

__all__ = [
    "AsyncService",
    "ImageArtifact",
    "ModelCatalogItem",
    "ModelUsageSummary",
    "PluginHost",
    "PluginInteractionError",
    "Service",
    "StandalonePluginHost",
]
