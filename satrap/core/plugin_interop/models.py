"""
插件只读脱敏模型目录接口

仅暴露模型配置名, 实际模型标识和基址主机名, 严禁暴露 API Key 或完整凭据 URL
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from satrap.core.config.model_snapshot import ModelConfigReader
    from satrap.core.framework.BackGroundManager import ConfigTarget

_MODEL_TARGET_MAP: dict[str, str] = {
    "llm": "llm",
    "embed": "embedding",
    "embedding": "embedding",
    "rerank": "rerank",
    "asr": "asr",
    "img": "img",
}


@dataclass(frozen=True)
class ModelCatalogItem:
    """脱敏后的单个模型配置条目"""

    name: str
    """后端配置中的逻辑模型名"""
    kind: str
    """模型类别, 如 llm, embed, rerank, asr 或 img"""
    model: str
    """实际发送给上游接口的物理模型名"""
    provider: str
    """从配置 base_url 提取的主机名, 不含认证凭据或路径"""


def _extract_provider_host(base_url: object) -> str:
    """提取配置地址的主机名, 不保留用户名, 密码或查询参数"""
    if not isinstance(base_url, str) or not base_url.strip():
        return ""
    try:
        return urlsplit(base_url.strip()).hostname or ""
    except ValueError:
        return ""


@dataclass(frozen=True)
class ModelCatalogAccess:
    """提供只读模型目录查询, 不泄漏连接凭据"""

    _reader: ModelConfigReader | None

    def _raw_configs(self, kind: str) -> Mapping[str, Mapping[str, Any]]:
        """读取指定类型的脱敏模型配置映射"""
        target = cast("ConfigTarget | None", _MODEL_TARGET_MAP.get(kind))
        if target is None:
            raise ValueError(f"未知模型类型: {kind}")
        if self._reader is None:
            return {}
        list_snapshot = getattr(self._reader, "list_configs", None)
        if callable(list_snapshot):
            data = list_snapshot(target, mask_api_key=True)
            return cast(Mapping[str, Mapping[str, Any]], data) if isinstance(data, Mapping) else {}
        list_method = getattr(self._reader, f"list_{target}_configs", None)
        if callable(list_method):
            data = list_method(mask_api_key=True)
            return cast(Mapping[str, Mapping[str, Any]], data) if isinstance(data, Mapping) else {}
        return {}

    def list_models(self, kind: str = "llm") -> list[ModelCatalogItem]:
        """
        列出指定类别的已配置模型清单

        参数:
        - kind: 模型类型, 默认 llm

        返回:
        - 按配置名排序的脱敏模型条目列表
        """
        configs = self._raw_configs(kind)
        normalized_kind = "embed" if kind == "embedding" else kind
        items: list[ModelCatalogItem] = []
        for name, cfg in sorted(configs.items()):
            items.append(
                ModelCatalogItem(
                    name=str(name),
                    kind=normalized_kind,
                    model=str(cfg.get("model") or ""),
                    provider=_extract_provider_host(cfg.get("base_url")),
                )
            )
        return items

    def get_model(self, name: str, *, kind: str = "llm") -> ModelCatalogItem | None:
        """
        按逻辑配置名查询单个脱敏模型条目

        参数:
        - name: 逻辑模型配置名
        - kind: 模型类型, 默认 llm

        返回:
        - 匹配的模型条目, 不存在时返回 None
        """
        target = name.strip()
        if not target:
            return None
        for item in self.list_models(kind):
            if item.name == target:
                return item
        return None
