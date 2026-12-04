"""安全出站请求兼容入口, 同步异步共用地址校验规则"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email.message import Message
from http import HTTPStatus
from importlib import import_module
from ssl import SSLContext, create_default_context
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
import asyncio
import http.client
import ipaddress
import os
import socket

from satrap.core.utils.async_worker import DNS_WORKERS
from .utils import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    DEFAULT_MAX_RESPONSE_BYTES,
    TRUSTED_DOWNLOAD_HOSTS_ENV_NAME,
    OutboundHTTPError,
    OutboundHTTPResponse,
    OutboundResponseTooLargeError,
    ResolvedOutboundTarget,
    UnsafeOutboundURLError,
    _REDIRECT_STATUSES,
    _merge_query_params,
    _resolve_addresses,
    normalize_hostname,
    resolve_outbound_http_url,
    resolve_outbound_redirect,
    same_origin,
    trusted_hosts_from_env,
    validate_outbound_http_url,
    validate_outbound_redirect,
)
from .sync import (
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _read_sync_response,
    _sync_request_once,
    safe_sync_get,
)

if TYPE_CHECKING:
    import aiohttp
    from aiohttp.abc import AbstractResolver, ResolveResult
    from .async_ import (
        _PinnedResolver,
        _async_request_once,
        _read_async_response,
        safe_async_get,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "_PinnedResolver": (".async_", "_PinnedResolver"),
    "_read_async_response": (".async_", "_read_async_response"),
    "_async_request_once": (".async_", "_async_request_once"),
    "safe_async_get": (".async_", "safe_async_get"),
    "AbstractResolver": ("aiohttp.abc", "AbstractResolver"),
    "ResolveResult": ("aiohttp.abc", "ResolveResult"),
    "aiohttp": ("aiohttp", None),
}


def __getattr__(name: str) -> Any:
    """按需加载 aiohttp 异步出站依赖, 同步调用与服务启动免于提前导入 aiohttp。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = import_module(module_name, __name__ if module_name.startswith(".") else None)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """返回完整导出列表。"""
    return sorted({*globals(), *_LAZY_EXPORTS})
