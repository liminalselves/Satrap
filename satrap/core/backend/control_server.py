"""
后端控制服务 - 独立运行, 用于启动/停止/监控后端

这是一个简单的 HTTP 服务, 独立于主后端运行,
提供启动, 停止, 重启后端的功能, 以及配置文件的读写
默认监听 127.0.0.1:19871

特性:
- 单实例锁防止重复启动
- PID 文件管理
- 前端关闭时自动停止后端
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
import urllib.request
import urllib.error
import urllib.parse
import http.client
import dataclasses
import threading
import subprocess
import traceback
import argparse
import asyncio
import binascii
import errno
import re
from weakref import WeakKeyDictionary
from pathlib import Path
import secrets
import atexit
import ctypes
import signal
from typing import Any, Literal, cast
import base64
import copy
import json
import hashlib
import sys
import os
import time
import zipfile
import sqlite3

from satrap.core.config.session_instance_service import SessionInstanceConfigService
from satrap.core.log import logger
from satrap.core.config.loader import ConfigLoader, ConfigLoadError
from satrap.core.log.policy import LoggingPolicyStore, LoggingPolicyConflict
from satrap.core.framework.SessionClassManager import SessionClassConfigManager, SessionClassConfigUnavailable
from satrap.core.config.session_class_service import SessionClassConfigService
from satrap.core.framework.BackGroundManager import ConfigInUseError, ConfigReferenceScanError, ModelConfigManager
from satrap.core.framework.session_discovery import SessionClassDiscoveryService, create_default_session_dir
from satrap.core.config.session_overrides import OverrideConflictError
from satrap.core.config.group_directory import GroupDirectoryStore
from satrap.core.config.group_store import GroupConfigConflict, GroupLegacyConflict
from satrap.core.framework.SessionManager import SessionConfigStore
from satrap.core.type.session_provider import SESSION_CLASS_PROVIDER
from satrap.core.config.edictum_service import EdictumConfigService, config_revision, split_expected_revision
from satrap.core.config.conversation_catalog import MAX_CONVERSATION_ID_LENGTH, platform_catalog, filter_records, record_facets, conversation_aggregates
from satrap.core.config.conversation_data import ConversationDataService, ConversationDataConflict, MessagePageTooLarge
from satrap.core.config.platform_message_data import platform_archive_catalog, platform_archive_operation
from satrap.core.config.group_chat_data import summary_management, parse_sticker_upload, native_sticker_catalog, sticker_settings_management
from satrap.core.memory.management import memory_management
from satrap.core.memory.scoped import MemoryError
from satrap.core.group_chat.stickers import StickerStore
from satrap.core.group_chat.assets import MAX_IMAGE_BYTES
from satrap.core.type.group_chat import GroupChatError
from satrap.core.group_chat.reminder_management import reminder_management
from satrap.core.group_chat.reminders import ReminderError
from satrap.core.config.platform_messages import MessageArchiveError
from satrap.core.config.conversation_runtime import perform_data_operation
from satrap.core.config.user_directory import UserDirectoryService, UserDirectoryConflict, missing_profile_revision
from satrap.core.config.edictum_references import list_edictum_config_references, rename_edictum_config_references
from satrap.core.framework.UserManager import UserInfoStore
from satrap.core.config.model_service import ASR_TEST_MAX_AUDIO_BYTES, ModelConfigService
from satrap.core.config.rag_service import RagOperationError, rag_admin_request, rag_upload_document, require_stored_session
from satrap.core.config.rag_jobs import RagJobError, RagJobManager, rag_jobs_response
from satrap.core.config.maintenance_settings import MaintenanceRunner, MaintenanceSettingsStore
from satrap.core.utils.async_worker import RAG_WORKERS, WorkerBusyError
from satrap.core.utils.performance import PhaseTimings
from satrap.core.utils.application_progress import ApplicationOperations, ApplicationProgressError, progress_phase
from satrap.core.telemetry.health import ServiceRuntime
from satrap.core.type.telemetry import ServiceProbe
from satrap.core.backend.plugin_application import relay_plugin_application, runtime_result
from satrap.core.config.versions import ConfigVersionService, ConfigVersionsResult
from satrap.edictum.plugin.settings import PluginSettingsService, model_options, validate_model_values
from satrap.core.backend.static_ui import DEFAULT_STATIC_DIR, SPAStaticService
from satrap.core.backend.ui_config import build_ui_config
from satrap.core.config.document import (
    ConfigRevisionConflict,
    config_document_revision,
    create_default_config,
    delete_platform,
    find_config_path,
    load_config_document,
    merge_masked_secrets,
    redact_config_document,
    save_config_document,
    upsert_platform,
    validate_config_document,
    validate_platforms,
)
from satrap.core.utils.documents import DEFAULT_MAX_FILE_SIZE
from satrap.core.utils.minihttp import (
    DEFAULT_BODY_TIMEOUT,
    DEFAULT_HEADER_TIMEOUT,
    HTTPRequestError,
    KEEPALIVE_IDLE_TIMEOUT,
    KEEPALIVE_MAX_REQUESTS,
    MAX_HEADER_BYTES,
    encode_json_response,
    parse_content_length,
    read_request_body,
    read_request_headers,
    should_keep_alive,
)
from satrap.core.server_auth import ServerAuth, is_loopback_host
from satrap.core.runtime_paths import get_runtime_path
from satrap.core.utils.paths import get_project_root
from satrap.display.recorder import query_conversations
from satrap.edictum.registry import create_default_edictum_type_registry
from satrap.edictum.config import EdictumConfigManager
from satrap.edictum.plugin.archive import PluginAlreadyInstalled, PluginArchiveInstaller, MAX_ARCHIVE_BYTES
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.config import PluginConfigManager
from satrap.edictum.plugin.frontend import PluginFrontendRuntime
from satrap.core.plugin_interop.capabilities import StandalonePluginHost
from satrap.core.type.plugin.frontend import FRONTEND_SLOTS, FrontendViewContext
from satrap.core.config.plugin_service import PluginHealth, PluginHealthCoverage, PluginHealthSource, PluginManagementService
from satrap.display.plugins import ChatPluginRegistry
from satrap.core.storage import CHAT_PLATFORM_ID, LOCAL_PLATFORM_ID, StorageLayout, StorageMaintenanceService
from satrap.core.config.conversation_data import invalidate_conversation_catalog_cache
from satrap.core.rag import RagService
from satrap.core.utils.local_probe import is_local_tcp_port_listening

_DEFAULT_URLOPEN = urllib.request.urlopen
_DEFAULT_STORAGE_MAINTENANCE_SERVICE = StorageMaintenanceService
_RUNTIME_PROBE_CACHE_TTL = 2.0
_STORAGE_AUDIT_CACHE_TTL = 5.0
_RUNTIME_CACHE_EPOCH = 0
_STORAGE_AUDIT_CACHE_EPOCH = 0
_STORAGE_AUDIT_CACHE: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, Any]]] = {}
_STORAGE_AUDIT_FLIGHTS: dict[
    tuple[asyncio.AbstractEventLoop, tuple[str, tuple[str, ...]], int],
    asyncio.Task[dict[str, Any]],
] = {}
_PLUGIN_HEALTH_CACHE: dict[
    tuple[tuple[str, str], ...],
    tuple[float, dict[str, PluginHealthSource], dict[str, list[dict[str, Any]]], float],
] = {}
_PLUGIN_HEALTH_FLIGHTS: dict[
    tuple[asyncio.AbstractEventLoop, tuple[tuple[str, str], ...], int],
    asyncio.Task[tuple[dict[str, PluginHealthSource], dict[str, list[dict[str, Any]]], float]],
] = {}
_AGENT_COUNTS_CACHE: dict[
    tuple[str, int],
    tuple[float, dict[tuple[str, str], dict[str, int]], dict[str, object]],
] = {}
_AGENT_COUNTS_FLIGHTS: dict[
    tuple[asyncio.AbstractEventLoop, str, int, int],
    asyncio.Task[tuple[dict[tuple[str, str], dict[str, int]], dict[str, object]]],
] = {}
_INTERNAL_HTTP_SESSIONS: WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = WeakKeyDictionary()
_MANAGED_HTTP_LOOPS: set[asyncio.AbstractEventLoop] = set()


def _invalidate_runtime_probe_caches() -> None:
    """在后端启停或插件/平台写操作后立即失效运行态探活短期缓存"""
    global _RUNTIME_CACHE_EPOCH
    _RUNTIME_CACHE_EPOCH += 1
    _PLUGIN_HEALTH_CACHE.clear()
    _AGENT_COUNTS_CACHE.clear()


def _invalidate_storage_audit_cache() -> None:
    """在清理、回收站恢复/彻底删除或历史变动后立即失效存储审计短期缓存"""
    global _STORAGE_AUDIT_CACHE_EPOCH
    _STORAGE_AUDIT_CACHE_EPOCH += 1
    _STORAGE_AUDIT_CACHE.clear()


def _run_storage_audit(layout: StorageLayout, configured_platforms: set[str]) -> dict[str, Any]:
    """在工作线程中扫描存储占用并汇总审计报告"""
    items = StorageMaintenanceService(layout).scan(configured_platforms)
    return {
        "items": [item.to_dict() for item in items],
        "summary": StorageMaintenanceService.audit_summary(items),
    }


async def _storage_audit_snapshot(config_data: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """按单飞并发合并与短期 TTL 返回存储审计报告"""
    layout = _configured_storage_layout(config_data)
    configured_platforms = {
        CHAT_PLATFORM_ID,
        *_configured_platform_ids(config_data),
    }
    cache_key = (str(layout.platforms_root.resolve()), tuple(sorted(configured_platforms)))
    can_cache = StorageMaintenanceService is _DEFAULT_STORAGE_MAINTENANCE_SERVICE
    now = time.monotonic()
    if can_cache and not force:
        cached = _STORAGE_AUDIT_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _STORAGE_AUDIT_CACHE_TTL:
            return copy.deepcopy(cached[1])
    epoch = _STORAGE_AUDIT_CACHE_EPOCH
    if force:
        result = await asyncio.to_thread(_run_storage_audit, layout, configured_platforms)
    else:
        loop = asyncio.get_running_loop()
        flight_key = (loop, cache_key, epoch)
        task = _STORAGE_AUDIT_FLIGHTS.get(flight_key)
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(_run_storage_audit, layout, configured_platforms))
            _STORAGE_AUDIT_FLIGHTS[flight_key] = task
        try:
            result = await task
        finally:
            if _STORAGE_AUDIT_FLIGHTS.get(flight_key) is task:
                _STORAGE_AUDIT_FLIGHTS.pop(flight_key, None)
    if can_cache and epoch == _STORAGE_AUDIT_CACHE_EPOCH:
        _STORAGE_AUDIT_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))
        if len(_STORAGE_AUDIT_CACHE) > 8:
            _STORAGE_AUDIT_CACHE.pop(next(iter(_STORAGE_AUDIT_CACHE)))
    return copy.deepcopy(result)


def _urlopen_local_fast(request: urllib.request.Request, *, timeout: float) -> Any:
    """对未监听的本机回环 HTTP 端口立即按 ConnectionRefusedError 失败, 其余请求正常走 urlopen"""
    if urllib.request.urlopen is _DEFAULT_URLOPEN:
        parsed = urllib.parse.urlsplit(request.full_url)
        if parsed.scheme == "http" and parsed.hostname:
            port = parsed.port or 80
            if is_local_tcp_port_listening(parsed.hostname, port) is False:
                raise urllib.error.URLError(
                    ConnectionRefusedError(errno.ECONNREFUSED, f"connection refused: {parsed.hostname}:{port}")
                )
    return urllib.request.urlopen(request, timeout=timeout)

PROJECT_ROOT = get_project_root()
# 项目根目录

DATA_DIR = PROJECT_ROOT / ".satrap"
# 数据目录
DATA_DIR.mkdir(parents=True, exist_ok=True)

CONTROL_PID_FILE = get_runtime_path("control_server.pid")
# PID 文件路径
BACKEND_PID_FILE = get_runtime_path("backend.pid")

from satrap.core.config.group_store import GROUP_APPROVAL_ACTIONS
from satrap.core.config.group_events import EVENT_KINDS, event_values
from satrap.core.config.group_policy import policy_values, resolve_group_policy
from satrap.core.config.group_session import group_binding_chain, resolve_group_session
from satrap.core.config.wake_overrides import GROUP_KEYS


@dataclasses.dataclass(frozen=True)
class BackendRuntimeRecord:
    """控制服务写入的后端进程身份记录"""

    pid: int
    runtime_id: str
    host: str
    port: int

_backend_process: subprocess.Popen[bytes] | None = None
# 后端进程

_LIFECYCLE_LOCK = asyncio.Lock()
# 串行化 /start, /stop, /restart

CONFIG_PATH = find_config_path(PROJECT_ROOT)
PLUGIN_INSTALLER = PluginArchiveInstaller(PluginCatalog())
# 配置文件路径

CORS_HEADERS = {
    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Max-Age": "86400",
}
# CORS 头

_CONTROL_AUTH = ServerAuth.create("127.0.0.1", 19871, session_namespace="control")
"""控制服务共享鉴权策略"""
_PLUGIN_APPLICATIONS = ApplicationOperations()
"""当前控制进程的有界应用任务, 不保存配置正文或共享工具授权"""
_PASSWORD_LOGIN_FAILURES: dict[str, list[float]] = {}
"""访问密码登录失败时间戳, 按客户端地址限速"""

CONTROL_MAX_BODY_BYTES = 1024 * 1024
"""控制服务 JSON 请求体最大字节数"""

ASR_TEST_MAX_BODY_BYTES = ASR_TEST_MAX_AUDIO_BYTES * 4 // 3 + 4096
"""ASR 转录测试请求体上限, 覆盖 base64 4/3 膨胀与 JSON 包装, 超出音频上限的请求在读取阶段即被拒绝"""


def _expected_revision(ctx: "_RouteContext") -> str | None:
    """
    读取查询串中的 expected_revision

    参数:
    - ctx: 请求上下文

    返回:
    - str | None: 客户端读取时的修订; 未提供时为 None 表示无条件保存, 不用当前值伪造恒等比对
    """
    values = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True).get("expected_revision")
    return values[0] if values else None

CONTROL_MAX_CONNECTIONS = 256
"""控制服务最大并发连接数"""

_CONTROL_ACTIVE_CONNECTIONS = 0
_CONTROL_RUNTIME = ServiceRuntime("control")
_RAG_JOBS: RagJobManager | None = None
"""控制服务当前并发连接数"""

CONTROL_STATIC_UI = SPAStaticService(
    DEFAULT_STATIC_DIR,
    excluded_prefixes=(
        "/status",
        "/start",
        "/stop",
        "/restart",
        "/shutdown",
        "/config",
        "/ui-config.json",
    ),
)
"""控制服务使用的 React SPA 静态文件服务"""


def _write_pid_file(pid_file: Path, pid: int) -> None:
    """
    写入 PID 文件

    参数:
    - pid_file: pid文件
    - pid: 进程 ID
    """
    try:
        pid_file.write_text(str(pid), encoding="utf-8")
    except Exception:
        pass


def _read_pid_file(pid_file: Path) -> int | None:
    """
    读取 PID 文件

    参数:
    - pid_file: pid文件

    返回:
    - int | None: 读取 PID 文件
    """
    try:
        if pid_file.exists():
            return int(pid_file.read_text(encoding="utf-8").strip())
    except Exception:
        pass
    return None


def _write_backend_runtime(record: BackendRuntimeRecord) -> None:
    """
    写入可验证的后端进程身份记录

    参数:
    - record: 后端运行时身份
    """
    try:
        BACKEND_PID_FILE.write_text(
            json.dumps(dataclasses.asdict(record), ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def _read_backend_runtime() -> BackendRuntimeRecord | None:
    """
    读取结构化后端进程身份记录

    返回:
    - 有效结构化记录; 旧版整数 PID 或损坏内容返回 None
    """
    try:
        raw_payload: object = json.loads(BACKEND_PID_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw_payload, dict):
            return None
        payload = cast(dict[str, object], raw_payload)
        raw_pid = payload.get("pid", 0)
        raw_port = payload.get("port", 0)
        if not isinstance(raw_pid, (int, str)) or not isinstance(raw_port, (int, str)):
            return None
        runtime_id = str(payload.get("runtime_id", "")).strip()
        host = str(payload.get("host", "")).strip()
        pid = int(raw_pid)
        port = int(raw_port)
        if pid <= 0 or not runtime_id or not host or not 1 <= port <= 65535:
            return None
        return BackendRuntimeRecord(pid, runtime_id, host, port)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _configured_backend_address() -> tuple[str, int]:
    """
    从当前配置读取后端绑定地址

    返回:
    - 后端主机与端口, 配置无效时使用默认地址
    """
    try:
        document = load_config_document(CONFIG_PATH)
        raw_api: object = document.get("api", {})
        api = cast(dict[str, object], raw_api) if isinstance(raw_api, dict) else {}
        raw_host = api.get("host", document.get("api_host", "127.0.0.1"))
        raw_port = api.get("port", document.get("api_port", 19870))
        if not isinstance(raw_port, (int, str)):
            raise ValueError("后端端口无效")
        host = str(raw_host).strip()
        port = int(raw_port)
        if not host or not 1 <= port <= 65535:
            raise ValueError("后端地址无效")
        return host, port
    except (OSError, TypeError, ValueError):
        return "127.0.0.1", 19870


def _connect_host(host: str) -> str:
    """
    把通配绑定地址转换为本机可连接地址

    参数:
    - host: 后端绑定主机

    返回:
    - 可供控制服务连接的主机地址
    """
    if host == "0.0.0.0":
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def _configured_chat_url(path: str) -> str:
    """
    从受信任的宿主环境解析 Chat 服务地址, 支持独立容器

    参数:
    - path: 控制服务自身固定的接口路径, 不来自请求指定的 URL

    返回:
    - 共享探测与内部调用使用的 HTTP 地址
    """
    host = _connect_host(os.getenv("SATRAP_CHAT_HOST", "127.0.0.1").strip())
    port = int(os.getenv("SATRAP_CHAT_PORT", "19872"))
    if not host or any(char in host for char in "/@?#") or not 1 <= port <= 65535:
        raise ValueError("Chat 宿主地址无效")
    authority = f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"
    return f"http://{authority}{path}"


def _runtime_matches(record: BackendRuntimeRecord, health: Mapping[str, object]) -> bool:
    """
    校验健康响应与 PID 文件是否属于同一运行时

    参数:
    - record: PID 文件中的运行时身份
    - health: 后端健康响应

    返回:
    - PID 与随机运行时 ID 均一致时返回 True
    """
    try:
        raw_pid = health.get("pid", 0)
        if not isinstance(raw_pid, (int, str)):
            return False
        return (
            int(raw_pid) == record.pid
            and str(health.get("runtime_id", "")) == record.runtime_id
        )
    except (TypeError, ValueError):
        return False


def _remove_pid_file(pid_file: Path) -> None:
    """
    删除 PID 文件

    参数:
    - pid_file: pid文件
    """
    try:
        if pid_file.exists():
            pid_file.unlink()
    except Exception:
        pass


def _is_process_running(pid: int) -> bool:
    """
    检查进程是否在运行

    参数:
    - pid: 进程 ID

    返回:
    - bool: 检查结果
    """
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)   # Windows 进程查询权限标志
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def _check_single_instance() -> bool:
    """
    检查是否已有控制服务实例在运行

    返回 True 表示可以继续启动, False 表示已有实例

    返回:
    - bool: 检查结果
    """
    if not CONTROL_PID_FILE.exists():
        return True

    old_pid = _read_pid_file(CONTROL_PID_FILE)
    if old_pid is None:
        return True

    if _is_process_running(old_pid):
        try:
            url = "http://127.0.0.1:19871/status"
            with urllib.request.urlopen(_authenticated_request(url), timeout=1) as response:
                if response.status == 200:
                    return False   # 已有实例在运行
        except Exception:
            pass
        # 检查是否是我们的控制服务

    _remove_pid_file(CONTROL_PID_FILE)
    # 旧进程已不存在, 清理 PID 文件
    return True


def _cleanup_backend() -> None:
    """清理后端进程"""
    global _backend_process

    host, port = _configured_backend_address()
    record = _read_backend_runtime()
    recorded_health: dict[str, Any] = {}
    if record is not None:
        recorded_health = _check_backend_health(record.host, record.port)

    try:
        connect_host = _connect_host(host)
        req = _authenticated_request(
            f"http://{connect_host}:{port}/api/shutdown",
            method="POST",
        )
        urllib.request.urlopen(req, timeout=2)
    except Exception:
        pass
    # 尝试通过 API 停止

    if _backend_process is not None:
        try:
            _backend_process.terminate()
            _backend_process.wait(timeout=5)
        except Exception:
            try:
                _backend_process.kill()
            except Exception:
                pass
        _backend_process = None
    # 终止我们启动的进程

    if (
        record is not None
        and _runtime_matches(record, recorded_health)
        and _is_process_running(record.pid)
    ):
        try:
            os.kill(record.pid, signal.SIGTERM)
        except Exception:
            pass
    # 仅在健康响应证明身份一致时终止 PID 文件指向的进程

    _remove_pid_file(BACKEND_PID_FILE)


def _cleanup_control() -> None:
    """清理控制服务"""
    _cleanup_backend()
    _remove_pid_file(CONTROL_PID_FILE)


def _get_backend_cmd(host: str = "127.0.0.1", port: int = 19870) -> list[str]:
    """
    获取后端启动命令

    参数:
    - host: 主机
    - port: 端口

    返回:
    - list[str]: 后端启动命令
    """
    return [
        sys.executable,
        "-m",
        "satrap.main",
        "--api-host", host,
        "--api-port", str(port),
        "--config", str(CONFIG_PATH.resolve()),
        "run",
    ]


def _check_backend_health(host: str | None = None, port: int | None = None) -> dict[str, Any]:
    """
    检查后端健康状态

    参数:
    - host: 可选主机, 未提供时读取当前配置
    - port: 可选端口, 未提供时读取当前配置

    返回:
    - dict[str, Any]: 检查结果
    """
    try:
        configured_host, configured_port = _configured_backend_address()
        target_host = _connect_host(host or configured_host)
        target_port = port or configured_port
        url = f"http://{target_host}:{target_port}/api/health"
        with _urlopen_local_fast(_authenticated_request(url), timeout=2) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        try:
            payload: object = json.loads(error.read().decode("utf-8"))
            if isinstance(payload, dict):
                return cast(dict[str, Any], payload)
        except (TypeError, ValueError, UnicodeDecodeError):
            pass
        return {"running": False, "error": f"HTTP {error.code}"}
    except urllib.error.URLError:
        return {"running": False}
    except Exception as e:
        return {"running": False, "error": str(e)}


async def _read_json_body(
    reader: asyncio.StreamReader,
    raw_request: bytes,
) -> dict[str, Any]:
    """
    读取并解析 JSON 请求体

    参数:
    - reader: 流读取器
    - raw_request: HTTP 请求头

    返回:
    - dict[str, Any]: JSON 对象
    """
    body = await read_request_body(
        reader,
        raw_request,
        max_bytes=CONTROL_MAX_BODY_BYTES,
        timeout=DEFAULT_BODY_TIMEOUT,
        required=True,
    )
    payload: object = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return dict(cast(dict[str, Any], payload))


def _request_origin(raw_request: bytes) -> str:
    """
    从 HTTP 请求头解析当前控制服务来源地址

    参数:
    - raw_request: HTTP 请求头

    返回:
    - str: 控制服务来源地址
    """
    for raw_line in raw_request.split(b"\r\n")[1:]:
        if raw_line.lower().startswith(b"host:"):
            host = raw_line.split(b":", 1)[1].strip().decode("utf-8")
            if host:
                return f"http://{host}"
    return "http://127.0.0.1:19871"


def _request_headers(raw_request: bytes) -> dict[str, str]:
    """
    解析 HTTP 请求头

    参数:
    - raw_request: HTTP 请求头

    返回:
    - dict[str, str]: 小写键名的请求头
    """
    headers: dict[str, str] = {}
    for raw_line in raw_request.split(b"\r\n")[1:]:
        if b":" not in raw_line:
            continue
        key, value = raw_line.split(b":", 1)
        headers[key.decode("utf-8").strip().lower()] = value.decode("utf-8").strip()
    return headers


async def _send_control_json(
    writer: asyncio.StreamWriter,
    status: int,
    body: Mapping[str, object],
    origin: str | None = None,
    extra_headers: dict[str, str] | None = None,
    *,
    request_headers: Mapping[str, str] | None = None,
    keep_alive: bool = False,
) -> None:
    """
    发送控制服务 JSON 响应并按请求来源附加精确 CORS 与可选压缩/长连接头

    参数:
    - writer: 流写入器
    - status: HTTP 状态码
    - body: JSON 响应对象
    - origin: 请求来源
    - extra_headers: 额外响应头
    - request_headers: 小写键名的请求头
    - keep_alive: 是否保留 TCP 长连接
    """
    response_body, headers = encode_json_response(
        body,
        request_headers,
        base_headers={**_CONTROL_AUTH.cors_headers(origin), **(extra_headers or {})},
    )
    status_text = "OK" if status == 200 else "Error"
    connection_headers = (
        f"Connection: keep-alive\r\nKeep-Alive: timeout={int(KEEPALIVE_IDLE_TIMEOUT)}, max={KEEPALIVE_MAX_REQUESTS}\r\n"
        if keep_alive
        else "Connection: close\r\n"
    )
    response = (
        f"HTTP/1.1 {status} {status_text}\r\n"
        "Content-Type: application/json\r\n"
        f"{connection_headers}"
        f"Content-Length: {len(response_body)}\r\n"
    )
    response += "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    writer.write((response + "\r\n").encode("utf-8") + response_body)
    await writer.drain()


def _authenticated_request(url: str, method: str = "GET") -> urllib.request.Request:
    """
    构造携带共享 Bearer 令牌的内部管理请求

    参数:
    - url: 内部管理接口地址
    - method: HTTP 方法, 默认 GET

    返回:
    - 携带共享 Bearer 令牌的请求对象
    """
    request = urllib.request.Request(url, method=method)
    request.add_header("Authorization", f"Bearer {_CONTROL_AUTH.token}")
    return request


def _is_control_api_path(path: str) -> bool:
    """
    判断路径是否属于控制服务管理 API

    参数:
    - path: 已解析的 HTTP 路径

    返回:
    - 路径属于控制 API 时返回 True
    """
    return path in {"/api/skills", "/api/logs", "/api/health"} or path.startswith((
        "/status",
        "/start",
        "/stop",
        "/restart",
        "/shutdown",
        "/config",
        "/chat/history",
        "/storage",
        "/api/platforms/",
        "/api/group-chat/",
        "/api/skills/",
        "/api/debug/",
        "/api/stats/",
        "/api/activity",
        "/api/platform-actions",
        "/api/logs/",
    ))


def _asr_in_use_checker(config_name: str) -> list[dict[str, str]]:
    """删除/重命名 ASR 配置前扫描平台绑定与插件引用 (含会话覆盖)"""
    from satrap.core.config.asr_references import list_asr_config_references

    return list_asr_config_references(config_name, config_path=CONFIG_PATH, layout=_configured_storage_layout())


def _img_in_use_checker(config_name: str) -> list[dict[str, str]]:
    """扫描图片模型在插件全局, Agent, 会话和群中的引用"""
    from satrap.core.config.img_references import list_img_config_references

    raw_path = load_config_document(CONFIG_PATH).get("edictum_config_path")
    named_path = Path(str(raw_path)) if raw_path else None
    if named_path is not None and not named_path.is_absolute():
        named_path = PROJECT_ROOT / named_path
    return list_img_config_references(config_name, config_path=CONFIG_PATH, layout=_configured_storage_layout(),
                                      edictum_config_path=named_path)


def _llm_in_use_checker(config_name: str) -> list[dict[str, str]]:
    """删除或重命名模型前扫描逐群绑定与 Chat 模型引用"""
    from satrap.core.config.chat_references import list_chat_model_references
    from satrap.core.config.group_references import list_group_references

    platforms = load_config_document(CONFIG_PATH).get("platforms", [])
    if not isinstance(platforms, list):
        raise ValueError("平台配置不是数组")
    ids = [str(item.get("id") or "") for item in platforms if isinstance(item, dict)]
    layout = _configured_storage_layout()
    references = list_group_references("llm", config_name, layout=layout, platform_ids=ids)
    references.extend(list_chat_model_references(config_name, database_path=layout.platform_db("chat")))
    return references


def _named_group_references(target: str, name: str) -> list[dict[str, str]]:
    """
    控制服务删除或重命名会话配置前扫描已保存和实际运行的绑定

    参数:
    - target: session_class 或 edictum
    - name: 命名配置名称

    返回:
    - 所有绑定层的结构化引用, 运行声明不完整时抛出异常
    """
    from satrap.core.config.agent_references import list_agent_references

    document = load_config_document(CONFIG_PATH)
    platforms = document.get("platforms", [])
    if not isinstance(platforms, list):
        raise ValueError("平台配置不是数组")
    platforms = list(platforms)
    health = _check_backend_health()
    if health.get("running"):
        adapters = health.get("adapters")
        if not isinstance(adapters, dict):
            raise RuntimeError("无法核查运行中的 Agent 绑定")
        for adapter_id, adapter in adapters.items():
            if not isinstance(adapter, dict) or not adapter.get("session_provider") or not adapter.get("session_type"):
                raise RuntimeError("运行中的适配器缺少 Agent 绑定声明")
            platforms.append({"id": adapter_id, "type": adapter.get("config_type") or adapter.get("type"),
                              "session_provider": adapter["session_provider"], "session_type": adapter["session_type"],
                              "session_bindings": adapter.get("session_bindings", {})})
    classes = _session_class_config_service().manager.list_configs() if target == "session_class" else None
    return list_agent_references(target, name, platforms=platforms, layout=_configured_storage_layout(),
                                 default_session_type=str(document.get("default_session_type") or "default"),
                                 session_classes=classes)


_MODEL_CONFIG_MANAGERS: OrderedDict[tuple[str, int], ModelConfigManager] = OrderedDict()
_MODEL_MANAGER_LOCK = threading.RLock()
_SESSION_CLASS_MANAGERS: OrderedDict[tuple[str, tuple[str, ...], int], SessionClassConfigManager] = OrderedDict()
_SESSION_MANAGER_LOCK = threading.RLock()
_MANAGER_CACHE_MAX = 8


def _cached_model_config_manager(storage_path: Path | None) -> ModelConfigManager:
    """按解析后的存储路径复用 ModelConfigManager, 内部事务锁仍按文件指纹校验一致性"""
    resolved = storage_path if storage_path is not None else ModelConfigManager._default_storage_path()
    key = (os.path.normcase(os.path.abspath(resolved)), id(ModelConfigManager))
    with _MODEL_MANAGER_LOCK:
        manager = _MODEL_CONFIG_MANAGERS.get(key)
        if manager is None:
            manager = ModelConfigManager(
                storage_path=storage_path,
                asr_in_use_checker=lambda name: _asr_in_use_checker(name),
                llm_in_use_checker=lambda name: _llm_in_use_checker(name),
                img_in_use_checker=lambda name: _img_in_use_checker(name),
            )
            _MODEL_CONFIG_MANAGERS[key] = manager
            while len(_MODEL_CONFIG_MANAGERS) > _MANAGER_CACHE_MAX:
                _MODEL_CONFIG_MANAGERS.popitem(last=False)
        else:
            _MODEL_CONFIG_MANAGERS.move_to_end(key)
        return manager


def _model_config_service() -> ModelConfigService:
    """
    根据当前后端配置创建共享模型配置服务

    返回:
    - ModelConfigService: 使用当前模型配置文件的领域服务
    """
    config_data = load_config_document(CONFIG_PATH)
    raw_path = config_data.get("model_config_path")
    storage_path: Path | None = None
    if raw_path:
        storage_path = Path(str(raw_path))
        if not storage_path.is_absolute():
            storage_path = PROJECT_ROOT / storage_path
    return ModelConfigService(_cached_model_config_manager(storage_path))


def _session_class_config_service() -> SessionClassConfigService:
    """
    根据当前后端配置创建共享会话类配置服务

    返回:
    - SessionClassConfigService: 使用当前会话类配置文件的领域服务
    """
    config_data = load_config_document(CONFIG_PATH)
    raw_path = config_data.get("session_class_config_path")
    storage_path: Path | None = None
    if raw_path:
        storage_path = Path(str(raw_path))
        if not storage_path.is_absolute():
            storage_path = PROJECT_ROOT / storage_path
    scan_paths = _configured_session_scan_paths(config_data)
    resolved = storage_path if storage_path is not None else SessionClassConfigManager._default_storage_path()
    key = (os.path.normcase(os.path.abspath(resolved)), tuple(scan_paths), id(SessionClassConfigManager))
    with _SESSION_MANAGER_LOCK:
        manager = _SESSION_CLASS_MANAGERS.get(key)
        if manager is None:
            manager = SessionClassConfigManager(
                storage_path=storage_path,
                session_scan_paths=scan_paths,
            )
            _SESSION_CLASS_MANAGERS[key] = manager
            while len(_SESSION_CLASS_MANAGERS) > _MANAGER_CACHE_MAX:
                _SESSION_CLASS_MANAGERS.popitem(last=False)
        else:
            _SESSION_CLASS_MANAGERS.move_to_end(key)
            manager.refresh_if_changed()
    return SessionClassConfigService(
        manager, reference_checker=lambda name: _named_group_references("session_class", name),
    )


_DEFAULT_EDICTUM_TYPE_REGISTRY_FACTORY = create_default_edictum_type_registry
_CACHED_EDICTUM_TYPE_REGISTRY: Any = None
_EDICTUM_REGISTRY_LOCK = threading.Lock()


def _edictum_type_registry():
    """在默认类型注册表构造器未被替换时复用只读 EdictumTypeRegistry"""
    global _CACHED_EDICTUM_TYPE_REGISTRY
    if create_default_edictum_type_registry is not _DEFAULT_EDICTUM_TYPE_REGISTRY_FACTORY:
        return create_default_edictum_type_registry()
    if _CACHED_EDICTUM_TYPE_REGISTRY is None:
        with _EDICTUM_REGISTRY_LOCK:
            if _CACHED_EDICTUM_TYPE_REGISTRY is None:
                _CACHED_EDICTUM_TYPE_REGISTRY = create_default_edictum_type_registry()
    return _CACHED_EDICTUM_TYPE_REGISTRY


def _edictum_storage_path(config_data: dict[str, Any]) -> Path | None:
    """从主配置解析 Edictum 命名配置存储路径"""
    raw_path = config_data.get("edictum_config_path")
    if not raw_path:
        return None
    storage_path = Path(str(raw_path))
    if not storage_path.is_absolute():
        storage_path = PROJECT_ROOT / storage_path
    return storage_path


def _edictum_config_service(catalog: PluginCatalog | None = None) -> EdictumConfigService:
    """
    根据当前后端配置创建共享 Edictum 冷配置服务

    参数:
    - catalog: 可选的已加载目录快照

    返回:
    - EdictumConfigService: 使用当前 Edictum 配置文件的领域服务
    """
    timings = PhaseTimings()
    with timings.phase('main_config_read_ms'):
        config_data = load_config_document(CONFIG_PATH)
    storage_path = _edictum_storage_path(config_data)
    with timings.phase('dependencies_ms'):
        models = _model_config_service().manager
    with timings.phase('edictum_read_ms'):
        registry = _edictum_type_registry()
        manager = EdictumConfigManager(registry, storage_path=storage_path, plugin_catalog=catalog, models=models)
        service = EdictumConfigService(
            manager, registry, models=models, rag=RagService(_configured_storage_layout(config_data), models, "local"),
            reference_checker=lambda name: _named_group_references("edictum", name),
        )
    logger.debug(f"[Edictum 配置] 服务读取完成, timings_ms={timings.to_payload()}")
    return service


_DEFAULT_EDICTUM_CONFIG_SERVICE = _edictum_config_service


def _configured_storage_path(config_data: dict[str, Any], key: str) -> Path | None:
    """
    将配置中的可选存储路径解析为项目内绝对路径

    参数:
    - config_data: 当前后端配置文档
    - key: 路径配置键

    返回:
    - Path | None: 未配置时返回 None
    """
    raw_path = config_data.get(key)
    if not raw_path:
        return None
    storage_path = Path(str(raw_path))
    if not storage_path.is_absolute():
        storage_path = PROJECT_ROOT / storage_path
    return storage_path


def _session_instance_config_service(platform_id: str, *, readonly: bool = False) -> SessionInstanceConfigService:
    """
    根据当前后端配置创建指定平台的会话实例冷管理服务

    参数:
    - platform_id: 平台实例 ID
    - readonly: 列表查询不初始化或迁移领域数据库

    返回:
    - SessionInstanceConfigService: 共享运行时数据库的冷管理服务
    """
    config_data = load_config_document(CONFIG_PATH)
    raw_data_root = str(config_data.get("data_root") or os.getenv("SATRAP_DATA_ROOT") or "").strip()
    data_root = Path(raw_data_root) if raw_data_root else PROJECT_ROOT / ".satrap" / "data"
    if not data_root.is_absolute():
        data_root = PROJECT_ROOT / data_root
    storage_layout = StorageLayout(data_root)
    database = storage_layout.platform_db(platform_id)
    session_class_manager = SessionClassConfigManager(
        storage_path=_configured_storage_path(config_data, "session_class_config_path"),
        session_scan_paths=_configured_session_scan_paths(config_data),
    )
    edictum_registry = create_default_edictum_type_registry()
    edictum_manager = EdictumConfigManager(
        edictum_registry,
        storage_path=_configured_storage_path(config_data, "edictum_config_path"),
    )
    return SessionInstanceConfigService(
        SessionConfigStore(database, readonly=readonly),
        UserInfoStore(database, readonly=readonly),
        session_class_manager,
        edictum_manager,
        platform_id,
        storage_layout,
        platform=next((item for item in (config_data.get("platforms") or []) if isinstance(item, dict) and item.get("id") == platform_id), None),
    )


def _configured_storage_layout(
    config_data: dict[str, Any] | None = None,
) -> StorageLayout:
    """
    根据当前配置返回 v2 数据布局

    参数:
    - config_data: 可选后端配置文档

    返回:
    - StorageLayout: 当前数据布局
    """
    document = config_data if config_data is not None else load_config_document(CONFIG_PATH)
    raw_data_root = str(document.get("data_root") or os.getenv("SATRAP_DATA_ROOT") or "").strip()
    data_root = Path(raw_data_root) if raw_data_root else PROJECT_ROOT / ".satrap" / "data"
    if not data_root.is_absolute():
        data_root = PROJECT_ROOT / data_root
    return StorageLayout(data_root)


def _configured_platform_ids(config_data: dict[str, Any] | None = None) -> list[str]:
    """
    返回可冷管理的平台实例 ID, 始终包含 local

    参数:
    - config_data: 可选后端配置文档

    返回:
    - list[str]: 去重后的平台实例 ID
    """
    document = config_data if config_data is not None else load_config_document(CONFIG_PATH)
    result = [LOCAL_PLATFORM_ID]
    raw_platforms: object = document.get("platforms", [])
    if isinstance(raw_platforms, list):
        for raw_platform in cast(list[object], raw_platforms):
            if not isinstance(raw_platform, dict):
                continue
            platform_id = str(cast(dict[str, Any], raw_platform).get("id", "")).strip()
            if (
                platform_id
                and platform_id != CHAT_PLATFORM_ID
                and platform_id not in result
            ):
                result.append(platform_id)
    return result


def _check_chat_health() -> bool:
    """检查独立 Chat 服务是否正在运行"""
    try:
        request = _authenticated_request(_configured_chat_url("/api/chat/health"))
        with urllib.request.urlopen(request, timeout=0.4) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def _require_chat_stopped() -> None:
    """阻止冷写操作与运行中的 Chat 服务争用状态"""
    if _check_chat_health():
        raise RuntimeError("Chat 服务正在运行, 请使用热管理接口")


def _cold_chat_history_query(
    *,
    search: str = "",
    project_id: str | None = None,
    model: str = "",
    turn_count: str = "all",
    older_than_days: float | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """
    从 Chat 平台数据库冷查询历史

    参数:
    - search: 标题或会话 ID 搜索文本
    - project_id: 项目 ID 或 `__none__`
    - model: 模型配置名称
    - turn_count: 轮数过滤
    - older_than_days: 最后使用时间过滤
    - page: 页码
    - page_size: 每页数量

    返回:
    - dict[str, Any]: 冷管理分页结果
    """
    layout = _configured_storage_layout()
    result = query_conversations(
        str(layout.platform_db(CHAT_PLATFORM_ID)),
        search=search,
        project_id=project_id,
        model=model,
        turn_count=turn_count,
        older_than_days=older_than_days,
        page=page,
        page_size=page_size,
    )
    for item in cast(list[dict[str, Any]], result["items"]):
        item.update({"active": False, "generating": False, "waiting_user": False})
    result.update(StorageMaintenanceService(layout).session_size_snapshot(CHAT_PLATFORM_ID))
    result["mode"] = "cold"
    return result


def _cold_chat_history_targets(
    mode: str,
    conversation_ids: list[str],
    filters: dict[str, Any],
) -> list[str]:
    """
    解析冷管理批量回收目标

    参数:
    - mode: selected、empty、single 或 filtered
    - conversation_ids: 显式选择的会话 ID
    - filters: 自定义过滤条件

    返回:
    - list[str]: 去重后的目标会话 ID
    """
    if mode == "selected":
        targets = list(dict.fromkeys(item.strip() for item in conversation_ids if item.strip()))
        if not targets:
            raise ValueError("至少选择一个会话")
        return targets
    if mode in {"empty", "single"}:
        query_filters: dict[str, Any] = {"turn_count": mode}
    elif mode != "filtered":
        raise ValueError(f"未知批量删除模式: {mode}")
    else:
        query_filters = dict(filters)
    raw_days = query_filters.get("older_than_days")
    page = 1
    results: list[str] = []
    while True:
        batch = _cold_chat_history_query(
            search=str(query_filters.get("search") or ""),
            project_id=str(query_filters.get("project_id") or "") or None,
            model=str(query_filters.get("model") or ""),
            turn_count=str(query_filters.get("turn_count") or "all"),
            older_than_days=float(raw_days) if raw_days is not None else None,
            page=page,
            page_size=200,
        )
        results.extend(
            str(item["conversation_id"])
            for item in cast(list[dict[str, Any]], batch["items"])
        )
        if len(results) >= int(batch["total"]):
            return results
        page += 1


def _edictum_config_references(config_name: str) -> list[dict[str, str]]:
    """
    列出全部可管理平台中的 Edictum 配置引用

    参数:
    - config_name: Edictum 配置名称

    返回:
    - list[dict[str, str]]: 平台和会话引用
    """
    return list_edictum_config_references(
        _configured_storage_layout(),
        _configured_platform_ids(),
        config_name,
    )


def _rename_edictum_config_references(
    old_name: str,
    new_name: str,
) -> list[dict[str, str]]:
    """
    迁移全部可管理平台中的 Edictum 配置引用

    参数:
    - old_name: 原配置名称
    - new_name: 新配置名称

    返回:
    - list[dict[str, str]]: 已迁移的平台和会话引用
    """
    return rename_edictum_config_references(
        _configured_storage_layout(),
        _configured_platform_ids(),
        old_name,
        new_name,
    )


def _require_backend_stopped() -> None:
    """阻止冷写操作与运行中的后端争用活跃会话状态"""
    if bool(_check_backend_health().get("running", False)):
        raise RuntimeError("平台后端运行中, 请使用热管理接口")


def _configured_session_scan_paths(
    config_data: dict[str, Any] | None = None,
) -> list[str]:
    """
    读取配置中的会话扫描目录

    参数:
    - config_data: 已加载的配置, 未提供时读取当前配置文件

    返回:
    - list[str]: 保持配置顺序的扫描目录, 显式空列表表示不扫描
    """
    document = config_data if config_data is not None else load_config_document(CONFIG_PATH)
    raw_paths: object = document.get("session_scan_paths")
    if raw_paths is None:
        return [".satrap/session"]
    if not isinstance(raw_paths, list) or any(not isinstance(item, str) for item in cast(list[object], raw_paths)):
        raise ValueError("session_scan_paths 必须是字符串列表或 null")
    paths: list[str] = []
    for item in cast(list[object], raw_paths):
        text = str(item).strip()
        if text:
            paths.append(text)
    return paths


def _resolve_session_scan_paths(paths: list[str]) -> list[str]:
    """
    将会话扫描目录按项目根目录解析为绝对路径

    参数:
    - paths: 配置中的扫描目录

    返回:
    - list[str]: 可供发现服务使用的绝对路径
    """
    resolved: list[str] = []
    for item in paths:
        path = Path(item)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        resolved.append(str(path.resolve()))
    return resolved


ControlResponse = tuple[int, Mapping[str, object]]


@dataclasses.dataclass(frozen=True)
class _RouteContext:
    """控制路由处理器上下文: 同时携带解析路径 (urlsplit) 与原始路径 (含 query)"""

    method: str
    path: str
    raw_path: str
    reader: asyncio.StreamReader
    raw_request: bytes


async def _route_group_directory(ctx: _RouteContext) -> ControlResponse | None:
    """
    后端停止时读取和编辑已确认账号的群目录与接入模式

    参数:
    - ctx: 控制路由请求上下文

    返回:
    - 群目录接口响应; 路径不属于此区段时返回 None
    """
    if not ctx.path.startswith("/api/platforms/"):
        return None
    parts = ctx.path.removeprefix("/api").split("/")
    if len(parts) < 4 or parts[1] != "platforms" or parts[3] != "groups":
        return None
    adapter_id = urllib.parse.unquote(parts[2])
    try:
        document = load_config_document(CONFIG_PATH)
        platform = next(
            (item for item in validate_platforms(document.get("platforms", [])) if item["id"] == adapter_id),
            None,
        )
        if platform is None or platform["type"] not in {"onebot", "aiocqhttp"}:
            return 404, {"error": "OneBot 平台不存在", "reason": "platform_not_found"}
        layout = _configured_storage_layout(document)
        store = await asyncio.to_thread(GroupDirectoryStore, layout.platform_db(adapter_id))
        accounts = await asyncio.to_thread(store.list_accounts)
        configured = str(platform["settings"].get("self_id") or "")
        current = configured if any(item["self_id"] == configured for item in accounts) else ""
        if ctx.method == "GET" and parts[4:] == ["accounts"]:
            return 200, {"items": accounts, "current_account": current,
                         "waiting_for_account": not current, "offline_snapshot": True}
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
        self_id = query.get("account", [""])[0]
        if ctx.method == "GET" and parts[4:] == []:
            if not self_id:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            listing, sync = await asyncio.gather(
                asyncio.to_thread(
                    store.list_groups, self_id, query=query.get("q", [""])[0],
                    membership=query.get("membership", ["joined"])[0],
                    response=query.get("response", ["all"])[0],
                    page=int(query.get("page", ["1"])[0]),
                    page_size=int(query.get("page_size", ["25"])[0]),
                    response_gate=bool(platform.get("enable", True)) and bool(platform["settings"].get("enable_group", True)),
                    platform_snapshot=platform,
                ),
                asyncio.to_thread(store.sync_status, self_id),
            )
            return 200, {**listing, "account": self_id, "current_account": current,
                         "account_generation": None, "sync": sync, "offline_snapshot": True}
        if ctx.method == "GET" and parts[4:] == ["settings"]:
            if not self_id:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            record = await asyncio.to_thread(store.read_account, self_id)
            if record is None:
                return 404, {"error": "账号群配置不存在", "reason": "account_not_found"}
            from satrap.core.platform.onebot.group_actions import action_metadata

            counts = await asyncio.to_thread(store.approval_inheritance_counts, self_id)
            return 200, {**record, "current": current == self_id, "offline_snapshot": True,
                         "approval_actions": [action_metadata(action) for action in sorted(GROUP_APPROVAL_ACTIONS)],
                         "approval_inheriting_counts": counts}
        if ctx.method == "PATCH" and parts[4:] == ["settings"]:
            if (await asyncio.to_thread(_check_backend_health)).get("running"):
                return 409, {"error": "后端正在运行, 请使用运行时群配置接口", "reason": "use_runtime_api"}
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            expected_self_id = payload.get("expected_self_id")
            revision = payload.get("expected_revision")
            mode = payload.get("mode")
            defaults = payload.get("approval_defaults", {})
            if (not isinstance(expected_self_id, str) or not isinstance(revision, int)
                    or isinstance(revision, bool) or not isinstance(mode, str) or not isinstance(defaults, dict)):
                return 400, {"error": "群接入设置参数无效", "reason": "invalid_settings"}
            if not current or expected_self_id != current:
                return 409, {"error": "机器人账号已变化或尚未确认", "reason": "account_changed"}
            saved = await asyncio.to_thread(
                store.patch_account, expected_self_id, expected_revision=revision,
                mode=mode, approval_defaults=cast(dict[str, object], defaults),
            )
            from satrap.core.platform.onebot.group_actions import action_metadata

            counts = await asyncio.to_thread(store.approval_inheritance_counts, expected_self_id)
            return 200, {**saved, "current": True, "offline_snapshot": True,
                         "approval_actions": [action_metadata(action) for action in sorted(GROUP_APPROVAL_ACTIONS)],
                         "approval_inheriting_counts": counts, "apply_status": "pending"}
        if len(parts) == 6 and parts[5] == "config" and ctx.method in {"GET", "PATCH"}:
            from satrap.core.config.group_approval import effective_approval

            group_id = urllib.parse.unquote(parts[4])
            if ctx.method == "GET":
                if not self_id:
                    return 400, {"error": "account 必填", "reason": "missing_account"}
                account = await asyncio.to_thread(store.read_account, self_id)
                record = await asyncio.to_thread(store.group_record, self_id, group_id)
                if account is None or record is None:
                    return 404, {"error": "群记录不存在", "reason": "group_record_not_found"}
            else:
                if (await asyncio.to_thread(_check_backend_health)).get("running"):
                    return 409, {"error": "后端正在运行, 请使用运行时群配置接口", "reason": "use_runtime_api"}
                payload = await _read_json_body(ctx.reader, ctx.raw_request)
                expected_self_id = payload.get("expected_self_id")
                revision = payload.get("expected_revision")
                base = payload.get("base_revision")
                section = payload.get("section")
                values = payload.get("values")
                if (not isinstance(expected_self_id, str) or not isinstance(revision, int)
                        or isinstance(revision, bool) or not isinstance(base, str)
                        or section not in {"policy", "approval", "events"} or not isinstance(values, dict)):
                    return 400, {"error": "群配置参数无效", "reason": "invalid_group_config"}
                fingerprint = hashlib.sha256(json.dumps(platform, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
                if base != fingerprint:
                    return 409, {"error": "平台基础配置已变化", "reason": "group_config_conflict"}
                if not current or expected_self_id != current:
                    return 409, {"error": "机器人账号已变化", "reason": "account_changed"}
                if not await asyncio.to_thread(store.group_exists, expected_self_id, group_id):
                    return 404, {"error": "群记录不存在", "reason": "group_record_not_found"}
                await asyncio.to_thread(
                    store.patch_group, expected_self_id, group_id, section, cast(dict[str, object], values),
                    expected_revision=revision,
                )
                self_id = expected_self_id
                account = await asyncio.to_thread(store.read_account, self_id)
                record = await asyncio.to_thread(store.group_record, self_id, group_id)
                if account is None or record is None:
                    raise RuntimeError("群配置保存后读取失败")
            config = await asyncio.to_thread(store.read_group, self_id, group_id)
            instance_summary = await asyncio.to_thread(
                store.scoped_session_summary, adapter_id, self_id, group_id, config["route_generation"],
            )
            raw_policy = config["explicit"].get("policy", {})
            if not isinstance(raw_policy, dict):
                raise RuntimeError("群策略数据损坏")
            values = policy_values(raw_policy)
            resolved, sources = resolve_group_policy(platform["settings"], group_id, raw_policy)
            gate = bool(platform.get("enable", True)) and bool(platform["settings"].get("enable_group", True))
            enabled = gate and bool(values.get("enabled", account["mode"] == "all"))
            source = "platform" if not gate else "group" if "enabled" in values else "account"
            effective = {key: resolved.get(key) for key in sorted(GROUP_KEYS)}
            effective["enabled"] = enabled
            sources["enabled"] = {"source": source, "source_index": None,
                                  "source_label": {"platform": "平台总开关", "group": "本群", "account": "账号接入模式"}[source]}
            session_explicit = config["explicit"].get("session", {})
            approval_explicit = config["explicit"].get("approval", {})
            events_explicit = config["explicit"].get("events", {})
            if (not isinstance(session_explicit, dict) or not isinstance(approval_explicit, dict)
                    or not isinstance(events_explicit, dict)):
                raise RuntimeError("群配置数据损坏")
            session_platform = platform
            if not platform.get("session_type"):
                from satrap.core.config.agent_routing import resolve_platform_session_type

                provider = str(platform.get("session_provider") or "session_class")
                classes = await asyncio.to_thread(_session_class_config_service().manager.list_configs) if provider == "session_class" else None
                default_name = resolve_platform_session_type(
                    str(platform.get("type") or ""), "", provider,
                    default_session_type=str(document.get("default_session_type") or "default"), session_classes=classes,
                )
                session_platform = {**platform, "session_type": default_name}
            session_effective, session_sources = resolve_group_session(session_platform, session_explicit)
            event_overrides = event_values(events_explicit)
            approval_pairs = {
                action: effective_approval(action, account["approval_defaults"], approval_explicit)
                for action in sorted(GROUP_APPROVAL_ACTIONS)
            }
            return 200, {
                "account": self_id, "current_account": current, "group": record,
                "explicit": config["explicit"], "revision": config["revision"],
                "saved_revision": config["revision"], "active_revision": None,
                "apply_status": "pending", "route_generation": config["route_generation"],
                "session_instances": instance_summary,
                "binding_chain": group_binding_chain(session_platform, session_explicit),
                "base_revision": hashlib.sha256(json.dumps(platform, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
                "effective": {"policy": effective, "session": session_effective,
                              "approval": {action: pair[0] for action, pair in approval_pairs.items()},
                              "events": {kind: event_overrides.get(kind, True) for kind in sorted(EVENT_KINDS)}},
                "sources": {"policy": {key: sources.get(key) for key in (*sorted(GROUP_KEYS), "enabled")},
                            "session": session_sources,
                            "approval": {action: pair[1] for action, pair in approval_pairs.items()},
                            "events": {kind: "group" if kind in event_overrides else "default" for kind in sorted(EVENT_KINDS)}},
                "capabilities": {"policy_fields": ["enabled", *sorted(GROUP_KEYS)],
                                 "session_fields": ["binding", "scope"],
                                 "approval_actions": sorted(GROUP_APPROVAL_ACTIONS),
                                 "event_kinds": sorted(EVENT_KINDS)},
                "offline_snapshot": True,
            }
    except (GroupConfigConflict, GroupLegacyConflict) as error:
        return 409, {"error": str(error), "reason": "group_config_conflict"}
    except (OSError, RuntimeError) as error:
        return 503, {"error": str(error), "reason": "group_service_unavailable"}
    except (ValueError, json.JSONDecodeError) as error:
        return 400, {"error": str(error), "reason": "invalid_group_query"}
    return None


_STATUS_PROBE_TASK: asyncio.Task[tuple[dict[str, Any], ServiceProbe]] | None = None


async def _run_status_probe() -> tuple[dict[str, Any], ServiceProbe]:
    """向后端发起单次健康探测并返回响应与探针度量"""
    measured_at, started = time.time(), time.monotonic()
    health = await asyncio.to_thread(_check_backend_health)
    reachable = bool(health.get("running")) or "healthy" in health
    probe: ServiceProbe = {
        "target_service": "backend",
        "measured_at": measured_at,
        "latency_ms": (time.monotonic() - started) * 1000 if reachable else None,
        "state": "available" if reachable else "auth_required" if str(health.get("error")) in {"HTTP 401", "HTTP 403"} else "offline",
    }
    return health, probe


async def _probe_backend_status_singleflight() -> tuple[dict[str, Any], ServiceProbe]:
    """合并同一事件循环内的并发 /status 健康探测, 避免重复打到后端"""
    global _STATUS_PROBE_TASK
    loop = asyncio.get_running_loop()
    task = _STATUS_PROBE_TASK
    if task is not None and not task.done() and task.get_loop() is loop:
        return await task
    task = asyncio.create_task(_run_status_probe())
    _STATUS_PROBE_TASK = task
    try:
        return await task
    finally:
        if _STATUS_PROBE_TASK is task:
            _STATUS_PROBE_TASK = None


async def _route_ui_config_status(ctx: _RouteContext) -> ControlResponse | None:
    """
    ui-config 与后端状态区段: GET /ui-config.json, GET /status

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/ui-config.json":
        try:
            config_data = load_config_document(CONFIG_PATH)
            raw_api_config: object = config_data.get("api", {})
            api_config = (
                cast(dict[str, object], raw_api_config)
                if isinstance(raw_api_config, dict)
                else {}
            )
            raw_host = api_config.get("host", "127.0.0.1")
            raw_port = api_config.get("port", 19870)
            backend_host = raw_host if isinstance(raw_host, str) else "127.0.0.1"
            backend_port = int(raw_port) if isinstance(raw_port, (int, str)) else 19870
            origin = _request_origin(ctx.raw_request)
            origin_host = urllib.parse.urlsplit(origin).hostname
            if origin_host and not is_loopback_host(origin_host):
                # 非回环来源按访问主机下发后端与聊天地址, 公网/局域网访问可用
                backend_host = origin_host
                chat_host = origin_host
            else:
                chat_host = "127.0.0.1"
            return 200, build_ui_config(
                backend_host=backend_host,
                backend_port=backend_port,
                control_api=origin,
                chat_host=chat_host,
            )
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "GET" and ctx.path == "/api/health":
        return 200, dict(_CONTROL_RUNTIME.snapshot())

    if ctx.method == "GET" and ctx.path == "/status":
        health, probe = await _probe_backend_status_singleflight()
        return 200, {
            "running": health.get("running", False),
            "managed": _backend_process is not None and _backend_process.poll() is None,
            "health": health,
            "probe": probe,
        }

    return None


async def _route_chat_history(ctx: _RouteContext) -> ControlResponse | None:
    """
    chat 历史冷管理区段: 查询/删除/回收站列表/恢复/清除

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.path == "/chat/history/storage" and ctx.method in {"GET", "POST"}:
        return 200, await asyncio.to_thread(
            StorageMaintenanceService(_configured_storage_layout()).session_size_snapshot,
            CHAT_PLATFORM_ID, refresh=ctx.method == "POST",
        )
    if ctx.method == "GET" and ctx.path == "/chat/history":
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            raw_days = str(query.get("older_than_days", [""])[0]).strip()
            return 200, await asyncio.to_thread(
                _cold_chat_history_query,
                search=str(query.get("search", [""])[0]),
                project_id=str(query.get("project_id", [""])[0]) or None,
                model=str(query.get("model", [""])[0]),
                turn_count=str(query.get("turn_count", ["all"])[0]),
                older_than_days=float(raw_days) if raw_days else None,
                page=int(query.get("page", ["1"])[0]),
                page_size=int(query.get("page_size", ["50"])[0]),
            )
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/chat/history/delete":
        try:
            await asyncio.to_thread(_require_chat_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            raw_ids = payload.get("conversation_ids", [])
            raw_filters = payload.get("filters", {})
            if not isinstance(raw_ids, list) or not isinstance(raw_filters, dict):
                raise ValueError("conversation_ids 必须是数组且 filters 必须是对象")
            targets = _cold_chat_history_targets(
                str(payload.get("mode") or "selected"),
                [str(item) for item in cast(list[object], raw_ids)],
                dict(cast(dict[str, Any], raw_filters)),
            )
            service = StorageMaintenanceService(_configured_storage_layout())
            results: list[dict[str, Any]] = []
            for conversation_id in targets:
                try:
                    archived = await asyncio.to_thread(
                        service.archive_session,
                        CHAT_PLATFORM_ID,
                        conversation_id,
                    )
                    results.append({
                        "ok": True,
                        "conversation_id": conversation_id,
                        "archive_id": archived["archive_id"],
                    })
                except Exception as error:
                    results.append({
                        "ok": False,
                        "conversation_id": conversation_id,
                        "error": str(error),
                    })
            if any(item.get("ok", False) for item in results):
                _invalidate_storage_audit_cache()
                invalidate_conversation_catalog_cache()
            return 200, {
                "ok": all(item.get("ok", False) for item in results),
                "deleted_count": sum(1 for item in results if item.get("ok", False)),
                "results": results,
            }
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "GET" and ctx.path == "/chat/history/trash":
        try:
            items = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).list_archives,
                CHAT_PLATFORM_ID,
            )
            return 200, {
                "items": items,
                "total": len(items),
                "storage_size_bytes": sum(int(item["size_bytes"]) for item in items),
                "mode": "cold",
            }
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/chat/history/trash/restore":
        try:
            await asyncio.to_thread(_require_chat_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            archive_id = str(payload.get("archive_id") or "").strip()
            if not archive_id:
                raise ValueError("archive_id 不能为空")
            restored = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).restore_archive,
                CHAT_PLATFORM_ID,
                archive_id,
            )
            _invalidate_storage_audit_cache()
            invalidate_conversation_catalog_cache()
            return 200, restored
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/chat/history/trash/purge":
        try:
            await asyncio.to_thread(_require_chat_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            archive_id = str(payload.get("archive_id") or "").strip()
            if not archive_id:
                raise ValueError("archive_id 不能为空")
            purged = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).purge_archive,
                CHAT_PLATFORM_ID,
                archive_id,
            )
            _invalidate_storage_audit_cache()
            return 200, {
                "ok": purged,
                "archive_id": archive_id,
            }
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_lifecycle(ctx: _RouteContext) -> ControlResponse | None:
    """
    生命周期区段: POST /start, /stop, /restart (直接维护 _backend_process)

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method != "POST" or ctx.path not in ("/start", "/stop", "/restart"):
        return None
    # 检查进程状态到写入 _backend_process 之间有多处让出, 生命周期操作必须串行, 否则并发启动会拉起两个后端
    async with _LIFECYCLE_LOCK:
        if ctx.path in {"/start", "/restart"}:
            try:
                loader = ConfigLoader.from_yaml if CONFIG_PATH.suffix.lower() in {".yaml", ".yml"} else ConfigLoader.from_json
                await asyncio.to_thread(loader, CONFIG_PATH)
            except ConfigLoadError as error:
                return 400, {"ok": False, "code": "config_invalid", "config_path": error.path, "error": str(error)}
        return await _run_lifecycle(ctx)


async def _run_lifecycle(ctx: _RouteContext) -> ControlResponse | None:
    """
    在生命周期锁内执行启动, 停止或重启

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    global _backend_process
    if ctx.method == "POST" and ctx.path == "/start":
        _invalidate_runtime_probe_caches()
        health = await asyncio.to_thread(_check_backend_health)
        # 检查是否已在运行
        if health.get("running"):
            return 200, {"ok": True, "message": "后端已在运行中"}
        if _backend_process is not None and _backend_process.poll() is None:
            return 200, {"ok": True, "message": "后端正在启动中"}
        old_runtime = await asyncio.to_thread(_read_backend_runtime)
        if old_runtime is not None:
            old_health = await asyncio.to_thread(_check_backend_health, old_runtime.host, old_runtime.port)
        else:
            old_health = {}
        if (
            old_runtime is not None
            and _runtime_matches(old_runtime, old_health)
            and _is_process_running(old_runtime.pid)
        ):
            try:
                os.kill(old_runtime.pid, signal.SIGTERM)
                await asyncio.sleep(1)
            except Exception:
                pass
        # 只清理身份可验证的旧后端进程

        backend_host, backend_port = _configured_backend_address()
        runtime_id = secrets.token_urlsafe(24)
        cmd = _get_backend_cmd(backend_host, backend_port)
        # 启动后端

        startupinfo = None
        creationflags = 0
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = subprocess.CREATE_NO_WINDOW

        try:
            _backend_process = await asyncio.to_thread(
                subprocess.Popen, cmd, cwd=str(PROJECT_ROOT), env={**os.environ, "SATRAP_BACKEND_RUNTIME_ID": runtime_id},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, startupinfo=startupinfo, creationflags=creationflags,
            )

            await asyncio.to_thread(
                _write_backend_runtime,
                BackendRuntimeRecord(_backend_process.pid, runtime_id, _connect_host(backend_host), backend_port),
            )
            # 记录后端 PID

            for _ in range(30):   # 最多等待 15 秒
                await asyncio.sleep(0.5)
                if _backend_process.poll() is not None:
                    return 500, {"ok": False, "code": "backend_start_failed", "config_path": str(CONFIG_PATH.resolve()),
                                 "error": "后端进程已退出, 请检查后端日志中的配置或启动错误"}
                health = await asyncio.to_thread(_check_backend_health)
                if health.get("running"):
                    _invalidate_runtime_probe_caches()
                    return 200, {"ok": True, "message": "后端已启动"}
            return 200, {"ok": True, "message": "后端启动中，请稍候..."}
            # 等待后端就绪

        except Exception as e:
            return 500, {"ok": False, "error": str(e)}

    if ctx.method == "POST" and ctx.path == "/stop":
        await asyncio.to_thread(_cleanup_backend)
        _invalidate_runtime_probe_caches()
        return 200, {"ok": True, "message": "后端已停止"}

    if ctx.method == "POST" and ctx.path == "/restart":
        await asyncio.to_thread(_cleanup_backend)
        _invalidate_runtime_probe_caches()
        await asyncio.sleep(1)

        backend_host, backend_port = _configured_backend_address()
        runtime_id = secrets.token_urlsafe(24)
        cmd = _get_backend_cmd(backend_host, backend_port)
        # 启动
        startupinfo = None
        creationflags = 0
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = subprocess.CREATE_NO_WINDOW

        try:
            _backend_process = await asyncio.to_thread(
                subprocess.Popen, cmd, cwd=str(PROJECT_ROOT), env={**os.environ, "SATRAP_BACKEND_RUNTIME_ID": runtime_id},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, startupinfo=startupinfo, creationflags=creationflags,
            )
            await asyncio.to_thread(
                _write_backend_runtime,
                BackendRuntimeRecord(_backend_process.pid, runtime_id, _connect_host(backend_host), backend_port),
            )
            return 200, {"ok": True, "message": "后端重启中"}
        except Exception as e:
            return 500, {"ok": False, "error": str(e)}

    return None


def _read_telemetry_source(service: str, path: str) -> dict[str, object]:
    """
    使用宿主配置和内部凭据读取固定服务, 不接受用户提供地址

    参数:
    - service: backend 或 chat
    - path: 统计模块生成的固定内部查询

    返回:
    - 有界 JSON 资料, 不可用时只暴露固定原因码
    """
    from satrap.core.telemetry.api import SourceUnavailable

    if service == "backend":
        host, port = _configured_backend_address()
        host = _connect_host(host)
    elif service == "chat":
        url = _configured_chat_url(path)
    else:
        raise ValueError("未知统计来源")
    if service == "backend":
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        url = f"http://{authority}{path}"
    try:
        with _urlopen_local_fast(_authenticated_request(url), timeout=2) as response:
            body = response.read(8_000_001)
            if len(body) > 8_000_000:
                raise SourceUnavailable("error", "source_response_too_large")
            value = json.loads(body)
            if not isinstance(value, dict):
                raise SourceUnavailable("error", "source_invalid_response")
            return cast(dict[str, object], value)
    except urllib.error.HTTPError as error:
        raise SourceUnavailable("auth_required" if error.code in {401, 403} else "error",
                                "service_auth_required" if error.code in {401, 403} else "unsupported_version" if error.code == 404 else "source_http_error") from error
    except http.client.HTTPException as error:
        # IncompleteRead 等协议层异常转为固定来源状态, 由统计聚合隔离单个来源
        raise SourceUnavailable("error", "source_http_exception") from error
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        raise SourceUnavailable("offline", "service_unreachable") from error


async def _route_telemetry(ctx: _RouteContext) -> ControlResponse | None:
    """
    处理已鉴权的全局统计和配置, 单来源失败不拖垮其它来源

    参数:
    - ctx: 既有 HTTP 解析与认证后的请求

    返回:
    - 统计响应或 None
    """
    if not ctx.path.startswith("/api/stats/") and ctx.path not in {"/config/telemetry", "/api/activity", "/api/activity/local"}:
        return None
    from satrap.core.telemetry.api import QUERY_WORKERS, telemetry_response
    from satrap.core.type.telemetry import JsonValue, Service
    from collections.abc import Callable

    try:
        layout = await QUERY_WORKERS.run(_configured_storage_layout)
    except (ValueError, OSError, WorkerBusyError) as error:
        logger.warning(f"[统计] 当前存储配置或查询队列不可用: {type(error).__name__}")
        return 503, {"error": "当前统计存储配置或查询队列不可用", "code": "telemetry_unavailable"}
    body = await _read_json_body(ctx.reader, ctx.raw_request) if ctx.method == "PUT" else None
    return await telemetry_response(ctx.method, ctx.raw_path, "control", layout, payload=body,
                                    fetch=cast(Callable[[Service, str], dict[str, JsonValue]], _read_telemetry_source))


async def _action_backend_request(
    path: str, payload: object = None, *, pass_through_not_found: bool = False,
) -> tuple[int, dict[str, object]]:
    """
    异步访问固定 Backend, 长审批等待不占用统计或 SQLite 工作线程

    参数:
    - path: 宿主生成的审批接口路径
    - payload: 可选的已校验决策批次, 缺少时为 GET
    - pass_through_not_found: 为真时 404 按业务结果原样返回 (如会话未激活); 默认视为后端版本不支持该接口

    返回:
    - 有界 JSON 响应, 发送后连接不确定时不重试或改走其它执行路径
    """
    import aiohttp
    from satrap.core.platform.action_catalog import ACTION_READS
    from satrap.core.telemetry.api import SourceUnavailable

    def request_spec() -> tuple[str, dict[str, str], str, int]:
        """
        在线程中读取服务地址和内部认证资料

        返回:
        - 仅当前配置允许的地址, 请求头及主机端口
        """
        host, port = _configured_backend_address()
        host = _connect_host(host)
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        request = _authenticated_request(f"http://{authority}{path}")
        return request.full_url, dict(request.header_items()), host, port
    url, headers, target_host, target_port = await ACTION_READS.run(request_spec)
    unpatched_client = getattr(aiohttp.ClientSession, "__module__", "").startswith("aiohttp")
    if unpatched_client and is_local_tcp_port_listening(target_host, target_port) is False:
        raise SourceUnavailable('error' if payload is not None else 'offline',
                                'decision_unconfirmed' if payload is not None else 'service_unreachable')
    timeout = aiohttp.ClientTimeout(total=330 if payload is not None else 3)
    loop = asyncio.get_running_loop()
    method_name = 'POST' if payload is not None else 'GET'

    async def _send_with_session(session: Any, request_timeout: Any = None) -> tuple[int, dict[str, object]]:
        kwargs: dict[str, Any] = {'json': payload, 'headers': headers}
        if request_timeout is not None:
            kwargs['timeout'] = request_timeout
        async with session.request(method_name, url, **kwargs) as response:
            if response.status in {401, 403}:
                raise SourceUnavailable('auth_required', 'service_auth_required')
            if response.status == 404 and not pass_through_not_found:
                raise SourceUnavailable('error', 'unsupported_version')
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > 8_000_000:
                    raise SourceUnavailable('error', 'source_response_too_large')
            result = json.loads(data)
            if not isinstance(result, dict):
                raise SourceUnavailable('error', 'source_invalid_response')
            return response.status, cast(dict[str, object], result)

    try:
        if unpatched_client and loop in _MANAGED_HTTP_LOOPS:
            pooled = _INTERNAL_HTTP_SESSIONS.get(loop)
            if pooled is None or pooled.closed:
                pooled = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=16, keepalive_timeout=15.0))
                _INTERNAL_HTTP_SESSIONS[loop] = pooled
            return await _send_with_session(pooled, request_timeout=timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            return await _send_with_session(session)
    except (aiohttp.ClientError, TimeoutError) as error:
        raise SourceUnavailable('error' if payload is not None else 'offline',
                                'decision_unconfirmed' if payload is not None else 'service_unreachable') from error


_DEFAULT_ACTION_BACKEND_REQUEST = _action_backend_request


async def _route_platform_actions(ctx: _RouteContext) -> ControlResponse | None:
    """
    提供统一审批目录和批量入口, Backend 不可用时只允许本地记忆审批

    参数:
    - ctx: 已通过 Control 认证的请求

    返回:
    - 原业务账本的目录或逐项处理结果, 认证失败不改走离线执行
    """
    if ctx.path not in {'/api/platform-actions', '/api/platform-actions/summary', '/api/platform-actions/decisions'}:
        return None
    from satrap.core.platform.action_catalog import ACTION_READS, UnifiedActionQuery, cold_action_scopes, unified_action_catalog
    from satrap.core.platform.action_decisions import DecisionItem, DecisionTarget, parse_decisions, run_decisions
    from satrap.core.memory.management import memory_management
    from satrap.core.telemetry.api import SourceUnavailable

    try:
        is_decision = ctx.path.endswith('/decisions')
        if ctx.method != ('POST' if is_decision else 'GET'):
            return 405, {'error': '审批接口方法无效', 'code': 'method_not_allowed'}
        values = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
        if any(len(parts) != 1 for parts in values.values()):
            raise ValueError('审批查询不能重复')
        params = {name: parts[0] for name, parts in values.items()}
        payload = await _read_json_body(ctx.reader, ctx.raw_request) if is_decision else None
        items = parse_decisions(payload) if is_decision else []
        if is_decision and params:
            raise ValueError('批量决策不接受查询参数')
        summary = ctx.path.endswith('/summary')
        query = UnifiedActionQuery.parse(params, summary=summary) if not is_decision else None
        suffix = '/summary' if summary or is_decision else ''
        target = '/api/platform-actions/unified' + suffix + ('?' + urllib.parse.urlencode(params) if params else '')
        try:
            status, response = await _action_backend_request(target)
            if status != 200 or not is_decision:
                return status, response
        except SourceUnavailable as error:
            if error.state != 'offline':
                raise
        else:
            try:
                return await _action_backend_request('/api/platform-actions/decisions', payload)
            except SourceUnavailable as error:
                logger.warning(f'[统一审批] 决策回执未确认: {error.reason_code}')
                receipts: list[dict[str, object]] = [{'key': item.key, 'result': 'unknown', 'action': None,
                                       'error': {'code': error.reason_code, 'message': '执行回执尚未确认, 请先查询原记录, 不要重复提交'}} for item in items]
                return 200, {'items': receipts}
        document = await ACTION_READS.run(load_config_document, CONFIG_PATH)
        layout = await ACTION_READS.run(_configured_storage_layout, document)
        scopes = await ACTION_READS.run(cold_action_scopes, layout, _configured_platform_ids(document))
        if not is_decision:
            assert query is not None
            result = await unified_action_catalog(scopes, query, summary=summary)
            result['complete'] = False
            warnings = result.get('warnings')
            if isinstance(warnings, list):
                warnings.append('Backend 离线, 当前账号采用最后确认记录; 群/好友动作不可审批')
            result['sources'] = [{'service': 'backend', 'state': 'stale', 'reason_code': 'service_unreachable'}]
            return 200, result
        async def dispatch(item: DecisionItem, target: DecisionTarget) -> object:
            """
            离线时仅复用原记忆管理事务, 不执行任何平台网络动作

            参数:
            - item: 已核验当前范围的记忆提案
            - target: 原记忆作用域与基准修订

            返回:
            - 原记忆管理服务的结果
            """
            if item.source != 'memory':
                raise PermissionError('平台离线')
            return await ACTION_READS.run(memory_management, layout, document, item.platform_id,
                {'self_id': item.self_id, 'chat_id': target.group_id, 'conversation_kind': 'group'}, 'decide', item.action_id,
                {'approve': item.approve, 'expected_revision': target.base_revision})
        return 200, await run_decisions(items, scopes, dispatch)
    except SourceUnavailable as error:
        logger.warning(f'[统一审批] Backend 来源不可用: {error.reason_code}')
        return 503, {'error': '审批来源当前不可用', 'code': error.reason_code,
                     'sources': [{'service': 'backend', 'state': error.state, 'reason_code': error.reason_code}]}
    except (ValueError, TypeError) as error:
        logger.warning(f'[统一审批] 参数无效: {type(error).__name__}')
        return 400, {'error': str(error), 'code': 'invalid_action_query'}
    except Exception:
        logger.error('[统一审批] 请求失败\n' + traceback.format_exc())
        return 503, {'error': '审批存储或处理队列暂不可用', 'code': 'actions_unavailable'}


async def _route_logging(ctx: _RouteContext) -> ControlResponse | None:
    """
    独立管理日志策略, 保存不触发后端重启

    参数:
    - ctx: 已通过控制服务鉴权的请求上下文

    返回:
    - 策略快照或清理结果, 无关路径返回 None; 失败返回明确状态
    """
    from satrap.core.log.api import log_response

    logs = log_response(ctx.method, ctx.raw_path)
    if logs is not None:
        return logs
    from satrap.core.log.debug.api import debug_response

    advanced = await debug_response(ctx.method, ctx.raw_path, "control")
    if advanced is not None:
        return advanced
    if ctx.path == "/config/debug-logging/contexts":
        from satrap.core.log.debug.catalog import available_contexts

        try:
            if ctx.method != "GET":
                return 405, {"error": "已有上下文只支持 GET"}
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
            if set(query) - {"platform_id", "cursor", "limit"} or any(len(items) != 1 for items in query.values()):
                raise ValueError("已有上下文查询参数无效")
            return 200, await RAG_WORKERS.run(available_contexts, _configured_storage_layout(), query.get("platform_id", ["chat"])[0],
                                             cursor=query.get("cursor", [""])[0], limit=int(query.get("limit", ["50"])[0]))
        except (ValueError, TypeError) as error:
            return 400, {"error": str(error)}
        except (OSError, sqlite3.Error):
            return 503, {"error": "已有上下文目录暂时不可用"}
    if ctx.path == "/config/debug-logging":
        from satrap.core.log.debug.policy import DebugPolicy, policy_store

        try:
            settings = policy_store()
            if ctx.method == "GET":
                return 200, await RAG_WORKERS.run(settings.snapshot)
            if ctx.method == "PUT":
                payload = await _read_json_body(ctx.reader, ctx.raw_request)
                revision = payload.get("expected_revision")
                if not isinstance(revision, str):
                    raise ValueError("缺少高级 Debug 设置修订")
                policy = DebugPolicy.parse(payload.get("policy"))
                saved = await RAG_WORKERS.run(settings.save, policy, revision)
                logger.info(f"[高级 Debug 设置] 面板修改成功 revision={saved['revision']} default={policy.default_enabled} objects={len(policy.objects)}")
                return 200, saved
            return 405, {"error": "高级 Debug 设置不支持此方法"}
        except ConfigRevisionConflict as error:
            return 409, {"error": str(error)}
        except (ValueError, TypeError) as error:
            return 400, {"error": str(error)}
        except (OSError, TimeoutError) as error:
            logger.warning(f"[高级 Debug 设置] 保存或读取失败: {type(error).__name__}")
            return 503, {"error": "高级 Debug 设置暂时不可用"}
    if ctx.path not in {"/config/logging", "/config/logging/cleanup"}:
        return None
    try:
        service = LoggingPolicyStore()
        if ctx.method == "GET" and ctx.path == "/config/logging":
            return 200, await RAG_WORKERS.run(service.snapshot)
        if ctx.method == "PUT" and ctx.path == "/config/logging":
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            return 200, await RAG_WORKERS.run(service.save, payload.get("policy"), payload.get("expected_revision"))
        if ctx.method == "POST" and ctx.path == "/config/logging/cleanup":
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            result = await RAG_WORKERS.run(service.cleanup, expected_revision=payload.get("expected_revision"))
            assert result is not None
            return 200, {"ok": not result["errors"], "result": result}
        logger.warning(f"[ControlServer] 日志管理不支持请求方法: {ctx.method}, {ctx.path}")
        return 405, {"ok": False, "error": "请求方法不支持"}
    except LoggingPolicyConflict as error:
        logger.warning(f"[ControlServer] 日志策略版本冲突: {error}")
        return 409, {"ok": False, "error": str(error)}
    except (WorkerBusyError, TimeoutError) as error:
        logger.warning(f"[ControlServer] 日志管理忙碌: {error}")
        return 503, {"ok": False, "error": str(error)}
    except ValueError as error:
        logger.warning(f"[ControlServer] 日志管理输入或配置无效: {error}")
        return 400, {"ok": False, "error": str(error)}
    except Exception as error:
        logger.error(f"[ControlServer] 日志管理失败: {error}\n{traceback.format_exc()}")
        return 500, {"ok": False, "error": "日志管理失败, 请查看日志"}


def _administrator_runtime_request(section_revision: str, *, apply: bool = False) -> dict[str, Any]:
    """
    确认同一配置来源的运行宿主已应用管理员权限

    参数:
    - section_revision: 保存区段的实际修订
    - apply: 是否请求应用, 默认只读状态

    返回:
    - applied, next_start 或 unconfirmed, 连接或业务失败不会误报已生效
    """
    host, port = _configured_backend_address()
    host = _connect_host(host)
    host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    request = _authenticated_request(f"http://{host}:{port}/api/administrators/{'apply' if apply else 'status'}", "POST" if apply else "GET")
    if apply:
        request.data = json.dumps({"section_revision": section_revision}).encode("utf-8")
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read(1024 * 1024))
        if (not isinstance(payload, dict) or payload.get("ok") is not True or not payload.get("runtime_id")
                or not payload.get("config_path") or Path(payload["config_path"]).resolve() != CONFIG_PATH.resolve()):
            raise ValueError("无法确认运行宿主和当前配置来源一致")
        status = "applied" if payload.get("section_revision") == section_revision else "unconfirmed"
        return {"status": status, "section_revision": payload.get("section_revision"), "runtime_id": payload["runtime_id"],
                "error": "" if status == "applied" else "运行中的管理员配置尚未同步"}
    except urllib.error.HTTPError as error:
        try:
            message = json.loads(error.read(65536)).get("error", f"HTTP {error.code}")
        except (ValueError, AttributeError):
            message = f"HTTP {error.code}"
        logger.warning(f"[管理员设置] 运行应用未确认: {message}")
        return {"status": "unconfirmed", "error": str(message)}
    except urllib.error.URLError as error:
        refused = isinstance(error.reason, ConnectionRefusedError)
        logger.debug(f"[管理员设置] 宿主连接不可用: {error.reason}")
        return {"status": "next_start" if refused else "unconfirmed", "error": "" if refused else str(error.reason)}
    except Exception as error:
        logger.warning(f"[管理员设置] 运行状态无法确认: {error}")
        return {"status": "unconfirmed", "error": str(error)}


def _administrator_settings_snapshot(config: Mapping[str, Any], catalog: PluginCatalog | None = None) -> dict[str, Any]:
    """
    构造带插件启用状态标注的管理员设置快照

    参数:
    - config: 已保存或刚写入的配置文档
    - catalog: 当前请求已加载的目录, 默认沿原同步入口加载

    返回:
    - 设置页快照, 插件载荷附带 enabled 与 loaded_platforms 供界面隐藏未启用和平台未加载的插件
    """
    from satrap.core.config.administrator_settings import administrator_settings_snapshot

    service = _plugin_management_service(catalog)
    return administrator_settings_snapshot(config, enabled_plugins=service.enabled_plugin_names(),
                                           platform_plugins=service.loaded_plugins_by_platform(validate_platforms(config.get("platforms", []))))


def _read_administrator_settings_snapshot(catalog: PluginCatalog) -> dict[str, Any]:
    """
    在线程内读取管理员文档与目录, 不连接运行宿主

    参数:
    - catalog: 当前请求固定的元数据目录

    返回:
    - 当前设置快照, 保留原修订及迁移规则
    """
    return _administrator_settings_snapshot(load_config_document(CONFIG_PATH), catalog)


async def _route_administrator_settings(ctx: _RouteContext) -> ControlResponse | None:
    """
    管理员区段的读取, 保存, 草稿预览及独立热应用

    参数:
    - ctx: 已通过控制服务鉴权的请求上下文

    返回:
    - 区段与应用状态, 版本冲突 409, 非法草稿 400, 无关路径 None
    """
    root = "/config/administrator-groups"
    if ctx.path not in {root, root + "/apply", root + "/preview", root + "/snapshot", root + "/runtime"}:
        return None
    from satrap.core.config.administrator_settings import administrator_settings_snapshot, save_administrator_groups, preview_administrator_groups

    try:
        if ctx.method == "GET" and ctx.path in {root, root + "/snapshot", root + "/runtime"}:
            catalog = await PluginCatalog().snapshot_async()
            snapshot = await RAG_WORKERS.run(_read_administrator_settings_snapshot, catalog)
            if ctx.path == root + "/snapshot":
                return 200, {"ok": True, **snapshot, "runtime": {"status": "unconfirmed", "error": "尚未确认运行状态"}}
            runtime = await RAG_WORKERS.run(_administrator_runtime_request, snapshot["section_revision"])
            if ctx.path == root + "/runtime":
                return 200, {"ok": True, "section_revision": snapshot["section_revision"], "runtime": runtime}
            return 200, {"ok": True, **snapshot, "runtime": runtime}
        if ctx.method == "PUT" and ctx.path == root:
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            if set(payload) - {"groups", "overrides", "expected_revision", "rebind_members", "rebind_overrides", "rebind_chats"} or "groups" not in payload:
                raise ValueError("管理员保存正文无效")
            if "overrides" not in payload:
                raise ValueError("管理员保存正文必须显式携带 overrides, 缺失按键清空成员例外处理")
            expected_revision = payload.get("expected_revision")
            if not isinstance(expected_revision, str) or not expected_revision:
                raise ValueError("保存管理员配置需要有效的版本号")
            saved = await asyncio.to_thread(
                save_administrator_groups, CONFIG_PATH, payload["groups"], overrides=payload["overrides"],
                expected_revision=expected_revision, rebind_members=payload.get("rebind_members"),
                rebind_overrides=payload.get("rebind_overrides"), rebind_chats=payload.get("rebind_chats"))
            snapshot = await asyncio.to_thread(_administrator_settings_snapshot, saved)
            runtime = await asyncio.to_thread(_administrator_runtime_request, snapshot["section_revision"], apply=True)
            return 200, {"ok": True, **snapshot, "runtime": runtime}
        if ctx.method == "POST" and ctx.path == root + "/preview":
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            if set(payload) - {"groups", "overrides", "rebind_members", "rebind_overrides", "rebind_chats"} or "groups" not in payload:
                raise ValueError("管理员预览正文无效")
            if "overrides" not in payload:
                raise ValueError("管理员预览正文必须显式携带 overrides, 缺失按键清空成员例外处理")
            preview = await asyncio.to_thread(
                preview_administrator_groups, load_config_document(CONFIG_PATH), payload["groups"],
                overrides=payload["overrides"], rebind_members=payload.get("rebind_members"),
                rebind_overrides=payload.get("rebind_overrides"), rebind_chats=payload.get("rebind_chats"))
            return 200, {"ok": True, **preview}
        if ctx.method == "POST" and ctx.path == root + "/apply":
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            snapshot = await asyncio.to_thread(administrator_settings_snapshot, load_config_document(CONFIG_PATH))
            if set(payload) != {"section_revision"} or payload["section_revision"] != snapshot["section_revision"]:
                raise ConfigRevisionConflict("管理员配置已变化, 请重新读取后应用")
            runtime = await asyncio.to_thread(_administrator_runtime_request, snapshot["section_revision"], apply=True)
            return 200, {"ok": True, "runtime": runtime, "section_revision": snapshot["section_revision"]}
        return 405, {"ok": False, "error": "此管理员接口不支持该方法"}
    except WorkerBusyError as error:
        logger.warning(f"[管理员设置] 读取队列已满: {error}")
        return 503, {"ok": False, "error": str(error)}
    except ConfigRevisionConflict as error:
        logger.warning(f"[管理员设置] 保存或应用冲突: {error}")
        return 409, {"ok": False, "error": str(error), "code": "config_revision_conflict"}
    except (ValueError, OSError, TypeError) as error:
        logger.warning(f"[管理员设置] 请求失败: {error}")
        return 400, {"ok": False, "error": str(error)}
    except Exception:
        logger.error(f"[管理员设置] 请求异常: {traceback.format_exc()}")
        return 500, {"ok": False, "error": "管理员设置请求失败, 请查看后端日志"}


_CONFIG_VERSION_SERVICES: dict[tuple[str, str], ConfigVersionService] = {}
_CONFIG_VERSION_LOCK = threading.Lock()


def _invalidate_config_reads() -> None:
    """内容核验发现变化或人工刷新时撤销进程内读取快照"""
    PluginCatalog().invalidate()
    EdictumConfigManager.invalidate_read_snapshots()


def _config_versions(resources: tuple[str, ...] | None, force: bool) -> ConfigVersionsResult:
    """
    在线程中复用来源探测器, 路径切换不共享旧主文档

    参数:
    - resources: 可选资源名集合, None 表示全部
    - force: 强制核验内容并使读取快照失效

    返回:
    - 仅包含变化标识与可用状态的响应
    """
    key = (os.path.abspath(CONFIG_PATH), os.path.abspath(PROJECT_ROOT))
    with _CONFIG_VERSION_LOCK:
        service = _CONFIG_VERSION_SERVICES.get(key)
        if service is None:
            service = ConfigVersionService(CONFIG_PATH, PROJECT_ROOT, on_content_change=_invalidate_config_reads)
            if len(_CONFIG_VERSION_SERVICES) >= 16:
                _CONFIG_VERSION_SERVICES.pop(next(iter(_CONFIG_VERSION_SERVICES)))
            _CONFIG_VERSION_SERVICES[key] = service
    if force:
        _invalidate_config_reads()
    return service.get(force=force) if resources is None else service.get(resources, force=force)


def _read_config_snapshot(resource: str, model_type: str = 'llm') -> dict[str, object]:
    """
    在同一工作线程中读取正文及前后版本, 减少浏览器网络往返

    参数:
    - resource: 模型, 会话类, Edictum 或插件目录资源
    - model_type: 模型分类

    返回:
    - 来源稳定的正文和版本信封, 来源持续变化时抛出 RuntimeError
    """
    resources = {'models': ('models',), 'session_classes': ('session_classes',),
                 'edictum_configs': ('edictum_configs', 'plugin_catalog'),
                 'plugin_catalog': ('plugin_catalog', 'edictum_configs', 'chat_plugins')}
    if resource not in resources:
        raise ValueError('不支持的配置快照资源')
    for _ in range(3):
        before = _config_versions(resources[resource], False)['resources']
        if any(value.get('state') in {'damaged', 'unreadable'} for value in before.values()):
            raise ValueError('配置来源损坏或不可读')
        if resource == 'models':
            data = _model_config_service().list_configs(model_type)
        elif resource == 'session_classes':
            data = _session_class_config_service().list_configs()
        elif resource == 'edictum_configs':
            data = _edictum_config_service(PluginCatalog().snapshot()).list_configs()
        else:
            data = _list_plugins_readonly(PluginCatalog().snapshot())
        after = _config_versions(resources[resource], False)['resources']
        if before == after:
            return {'data': data, 'versions': after}
    raise RuntimeError('配置来源在读取期间变化, 请重试')


def _read_config_overview() -> dict[str, object]:
    """
    只返回仪表盘所需数量, 避免传输全部模型配置和能力声明

    返回:
    - 来源版本, 模型分类数量及会话类数量
    """
    for _ in range(3):
        before = _config_versions(('models', 'session_classes'), False)['resources']
        if any(value.get('state') in {'damaged', 'unreadable'} for value in before.values()):
            raise ValueError('配置来源损坏或不可读')
        models = _model_config_service().manager.get_runtime_configs()
        count = len(_session_class_config_service().list_configs())
        after = _config_versions(('models', 'session_classes'), False)['resources']
        if before == after:
            return {'ok': True, 'model_counts': {name: len(values) for name, values in models.items()},
                    'session_count': count, 'versions': after}
    raise RuntimeError('配置来源在读取期间变化, 请重试')


async def _route_config_document(ctx: _RouteContext) -> ControlResponse | None:
    """
    配置文档与平台区段: /config, /config/default, /config/validate, /config/platforms

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == 'GET' and ctx.path in {'/config/overview', '/config/snapshot'}:
        try:
            if ctx.path == '/config/overview':
                return 200, await RAG_WORKERS.run(_read_config_overview)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            resource = query.get('resource', [''])[0]
            snapshot = await RAG_WORKERS.run(_read_config_snapshot, resource, query.get('type', ['llm'])[0])
            if resource == 'plugin_catalog' and 'health' in query.get('include', [''])[0].split(','):
                snapshot = {'data': await _plugin_health(cast(list[dict[str, Any]], snapshot['data'])), 'versions': snapshot['versions']}
            return 200, snapshot
        except WorkerBusyError as error:
            return 503, {'error': str(error)}
        except RuntimeError as error:
            return 409, {'error': str(error), 'code': 'config_version_changed'}
        except (OSError, TypeError, ValueError) as error:
            return 400, {'error': str(error)}

    if ctx.method == 'GET' and ctx.path == '/config/versions':
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            if set(query) - {'resources', 'force'} or query.get('force', ['false']) not in (['false'], ['true']):
                raise ValueError('配置版本探测参数无效')
            resources = tuple(name for value in query.get('resources', []) for name in value.split(',')) or None
            return 200, await RAG_WORKERS.run(_config_versions, resources, query.get('force') == ['true'])
        except WorkerBusyError as error:
            logger.warning(f'[配置版本] 工作队列已满: {error}')
            return 503, {'ok': False, 'error': str(error)}
        except ValueError as error:
            logger.warning(f'[配置版本] 参数无效: {error}')
            return 400, {'ok': False, 'error': str(error)}
        except RuntimeError as error:
            logger.warning(f'[配置版本] 来源变化: {error}')
            return 409, {'ok': False, 'error': '配置来源在读取期间变化, 请重试', 'code': 'config_version_changed'}
        except Exception:
            logger.error(f'[配置版本] 探测失败\n{traceback.format_exc()}')
            return 500, {'ok': False, 'error': '无法探测配置版本, 请查看控制服务日志'}

    if ctx.method == "GET" and ctx.path == "/config":
        try:
            config_data = load_config_document(CONFIG_PATH)
            # 原始配置编辑需要真实凭据才能通过校验; 保存仍合并掩码值以兼容旧客户端
            return 200, {
                "ok": True,
                "config": config_data,
                "revision": config_document_revision(config_data),
                "path": str(CONFIG_PATH),
                "exists": CONFIG_PATH.exists(),
            }
        except (OSError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "PUT" and ctx.path == "/config":
        try:
            current_config = load_config_document(CONFIG_PATH)
            submitted_config = await _read_json_body(ctx.reader, ctx.raw_request)
            merged_config = merge_masked_secrets(current_config, submitted_config)
            if not isinstance(merged_config, dict):
                raise ValueError("配置正文必须是对象")
            from satrap.core.config.administrator_settings import prepare_administrator_groups, prepare_administrator_overrides

            merged_config["administrator_groups"] = prepare_administrator_groups(
                current_config, merged_config.get("administrator_groups", current_config.get("administrator_groups", [])),
            )
            merged_config["administrator_overrides"] = prepare_administrator_overrides(
                current_config, merged_config.get("administrator_overrides", current_config.get("administrator_overrides", [])),
            )
            config_data = await asyncio.to_thread(save_config_document, CONFIG_PATH, merged_config, expected_revision=_expected_revision(ctx))
            return 200, {
                "ok": True,
                "message": "配置已保存",
                "revision": config_document_revision(config_data),
                "config": config_data,
                "path": str(CONFIG_PATH),
                "exists": True,
            }
        except ConfigRevisionConflict as e:
            logger.warning(f"[配置设置] 保存冲突: {e}")
            return 409, {"ok": False, "error": str(e), "code": "config_revision_conflict"}
        except (json.JSONDecodeError, OSError, ValueError) as e:
            logger.warning(f"[配置设置] 保存失败: {e}")
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/default":
        try:
            config_data = create_default_config(CONFIG_PATH)
            return 200, {
                "ok": True,
                "message": "默认配置已创建",
                "config": config_data,
                "path": str(CONFIG_PATH),
                "exists": True,
            }
        except (OSError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/validate":
        try:
            config_data = validate_config_document(await _read_json_body(ctx.reader, ctx.raw_request))
            return 200, {"ok": True, "config": config_data}
        except (json.JSONDecodeError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "GET" and ctx.path == "/config/platforms":
        try:
            from satrap.core.platform.catalog import adapter_catalog

            config_data = load_config_document(CONFIG_PATH)
            platforms = validate_platforms(config_data.get("platforms", []))
            return 200, {
                "ok": True,
                "platforms": redact_config_document(platforms),
                "adapter_types": adapter_catalog(),
                "default_session_type": str(config_data.get("default_session_type") or "default"),
                "exists": CONFIG_PATH.exists(),
                "revision": config_document_revision(config_data),
            }
        except (OSError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/platforms":
        try:
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            config_data = load_config_document(CONFIG_PATH)
            expected_revision = _expected_revision(ctx)
            safe_payload = merge_masked_secrets({}, payload)
            config_data["platforms"] = upsert_platform(config_data.get("platforms", []), safe_payload)
            saved_config = await asyncio.to_thread(save_config_document, CONFIG_PATH, config_data, expected_revision=expected_revision)
            return 200, {
                "ok": True,
                "platforms": redact_config_document(saved_config["platforms"]),
                "revision": config_document_revision(saved_config),
                "message": "平台已创建",
            }
        except ConfigRevisionConflict as e:
            return 409, {"ok": False, "error": str(e), "code": "config_revision_conflict"}
        except (json.JSONDecodeError, OSError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "PUT" and ctx.path.startswith("/config/platforms/"):
        try:
            original_id = urllib.parse.unquote(ctx.path.removeprefix("/config/platforms/"))
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            config_data = load_config_document(CONFIG_PATH)
            current_platforms = validate_platforms(config_data.get("platforms", []))
            current_platform = next(
                (item for item in current_platforms if item["id"] == original_id),
                cast(dict[str, Any], {}),
            )
            expected_revision = _expected_revision(ctx)
            safe_payload = merge_masked_secrets(current_platform, payload)
            config_data["platforms"] = upsert_platform(
                current_platforms,
                safe_payload,
                original_id=original_id,
            )
            saved_config = await asyncio.to_thread(save_config_document, CONFIG_PATH, config_data, expected_revision=expected_revision)
            return 200, {
                "ok": True,
                "platforms": redact_config_document(saved_config["platforms"]),
                "revision": config_document_revision(saved_config),
                "message": "平台已更新",
            }
        except ConfigRevisionConflict as e:
            return 409, {"ok": False, "error": str(e), "code": "config_revision_conflict"}
        except (json.JSONDecodeError, OSError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    if ctx.method == "DELETE" and ctx.path.startswith("/config/platforms/"):
        try:
            platform_id = urllib.parse.unquote(ctx.path.removeprefix("/config/platforms/"))
            config_data = load_config_document(CONFIG_PATH)
            expected_revision = _expected_revision(ctx)
            config_data["platforms"] = delete_platform(config_data.get("platforms", []), platform_id)
            saved_config = await asyncio.to_thread(save_config_document, CONFIG_PATH, config_data, expected_revision=expected_revision)
            return 200, {
                "ok": True,
                "platforms": redact_config_document(saved_config["platforms"]),
                "revision": config_document_revision(saved_config),
                "message": "平台已删除",
            }
        except ConfigRevisionConflict as e:
            return 409, {"ok": False, "error": str(e), "code": "config_revision_conflict"}
        except (OSError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}

    return None


async def _route_models(ctx: _RouteContext) -> ControlResponse | None:
    """
    模型配置区段: GET /config/models 与 /config/models/{type}/{name} 前缀

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/config/models":
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            model_type = str(query.get("type", ["llm"])[0])
            return 200, _model_config_service().list_configs(model_type)
        except (OSError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.path.startswith("/config/models/"):
        parts = ctx.path.removeprefix("/config/models/").split("/", 1)
        if len(parts) == 2 and parts[1].endswith("/api-key"):
            if ctx.method != "POST":
                return 404, {"error": "not found"}
            model_type = urllib.parse.unquote(parts[0])
            name = urllib.parse.unquote(parts[1][:-len("/api-key")])
            try:
                return 200, {"api_key": _model_config_service().reveal_api_key(model_type, name)}
            except KeyError:
                logger.warning(f"[模型配置] 查看密钥失败, 配置不存在: {model_type}/{name}")
                return 404, {"error": "模型配置不存在"}
            except (OSError, ValueError) as error:
                logger.warning(f"[模型配置] 查看密钥失败: {model_type}/{name}, {error}")
                return 400, {"error": str(error)}
        if len(parts) == 2 and parts[0] == "img" and parts[1].endswith("/test"):
            if ctx.method != "POST":
                return 404, {"error": "not found"}
            name = urllib.parse.unquote(parts[1][:-len("/test")])
            try:
                payload = await _read_json_body(ctx.reader, ctx.raw_request)
                if not isinstance(payload, dict) or set(payload) != {"prompt"}:
                    raise ValueError("图片模型测试仅接受 prompt 字段")
                result = await _model_config_service().test_img_config(name, payload["prompt"])
                return 200, {"ok": True, **result}
            except (HTTPRequestError, ValueError) as error:
                return 400, {"ok": False, "error": str(error)}
            except Exception as error:
                logger.warning(f"[图片模型] 测试失败: {type(error).__name__}")
                return 502, {"ok": False, "error": "图片生成失败, 请检查模型配置或服务状态"}
        if len(parts) == 2 and parts[0] == "asr" and parts[1].endswith("/test"):
            # ASR 转录测试: POST /config/models/asr/{name}/test, 请求体 {filename, audio_base64}
            if ctx.method != "POST":
                return 404, {"error": f"not found: {ctx.method} {ctx.path}"}
            name = urllib.parse.unquote(parts[1][: -len("/test")])
            try:
                body = await read_request_body(
                    ctx.reader, ctx.raw_request,
                    max_bytes=ASR_TEST_MAX_BODY_BYTES, timeout=DEFAULT_BODY_TIMEOUT, required=True,
                )
                payload: object = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                data = cast(dict[str, Any], payload)
                filename = data.get("filename")
                audio_base64 = data.get("audio_base64")
                if not isinstance(filename, str) or not filename.strip():
                    raise ValueError("缺少音频文件名")
                if not isinstance(audio_base64, str) or not audio_base64:
                    raise ValueError("缺少 audio_base64 音频内容")
                audio = base64.b64decode(audio_base64, validate=True)
                result = await _model_config_service().test_asr_config(name, filename.strip(), audio)
                return 200, {"ok": True, **result}
            except (HTTPRequestError, binascii.Error, UnicodeDecodeError, ValueError) as e:
                return 400, {"ok": False, "error": str(e)}
            except Exception as e:
                return 502, {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if len(parts) != 2:
            return 404, {"error": f"not found: {ctx.method} {ctx.path}"}
        model_type = urllib.parse.unquote(parts[0])
        name = urllib.parse.unquote(parts[1])
        try:
            service = _model_config_service()
            if ctx.method == "POST":
                service.create(model_type, name, await _read_json_body(ctx.reader, ctx.raw_request))
                return 200, {"ok": True}
            if ctx.method == "PATCH":
                service.update(model_type, name, await _read_json_body(ctx.reader, ctx.raw_request))
                return 200, {"ok": True}
            if ctx.method == "DELETE":
                if service.delete(model_type, name):
                    return 200, {"ok": True}
                return 404, {"error": "not found"}
            return 404, {"error": f"not found: {ctx.method} {ctx.path}"}
        except ConfigInUseError as e:
            return 409, {"ok": False, "error": str(e), "code": "config_in_use", "references": e.references}
        except ConfigReferenceScanError as e:
            # 扫描不完整: 503 表示"暂时无法判定", 不能伪称已经找到具体引用
            return 503, {"ok": False, "error": str(e), "code": "asr_reference_scan_failed", "reason": e.reason}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_wake_dry_run(ctx: _RouteContext) -> ControlResponse | None:
    """
    唤醒策略试算区段: POST /config/wake-dry-run

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "POST" and ctx.path == "/config/wake-dry-run":
        from satrap.core.pipeline.wake_dry_run import dry_run_wake

        try:
            result = await dry_run_wake(await _read_json_body(ctx.reader, ctx.raw_request))
            return 200, result
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"ok": False, "error": str(e)}
    return None


async def _route_session_class_collection_get(ctx: _RouteContext) -> ControlResponse | None:
    """
    会话类集合读取区段: GET /config/session-classes

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/config/session-classes":
        try:
            configs = await RAG_WORKERS.run(lambda: _session_class_config_service().list_with_metadata())
            return 200, await _agent_instance_counts(configs, "session_class")
        except WorkerBusyError as error:
            return 503, {"error": str(error), "code": "worker_busy"}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_storage(ctx: _RouteContext) -> ControlResponse | None:
    """
    存储维护区段: /storage/audit, /storage/cleanup, /storage/trash 系列

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/storage/audit":
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            force_refresh = (
                str(query.get("refresh", [""])[0]).lower() in {"1", "true"}
                or str(query.get("force", [""])[0]).lower() in {"1", "true"}
            )
            config_data = load_config_document(CONFIG_PATH)
            return 200, await _storage_audit_snapshot(config_data, force=force_refresh)
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/storage/cleanup":
        try:
            await asyncio.to_thread(_require_backend_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            raw_ids = payload.get("item_ids", [])
            if not isinstance(raw_ids, list):
                raise ValueError("item_ids 必须是数组")
            results = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).cleanup,
                [str(item) for item in cast(list[object], raw_ids)],
            )
            _invalidate_storage_audit_cache()
            invalidate_conversation_catalog_cache()
            return 200, {
                "ok": all(item.get("ok", False) for item in results),
                "results": results,
            }
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/storage/trash/restore":
        try:
            await asyncio.to_thread(_require_backend_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            restored = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).restore_archive,
                str(payload.get("platform_id", "")).strip(),
                str(payload.get("archive_id", "")).strip(),
            )
            _invalidate_storage_audit_cache()
            invalidate_conversation_catalog_cache()
            return 200, restored
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/storage/trash/purge":
        try:
            await asyncio.to_thread(_require_backend_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            deleted = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).purge_archive,
                str(payload.get("platform_id", "")).strip(),
                str(payload.get("archive_id", "")).strip(),
            )
            _invalidate_storage_audit_cache()
            return 200, {"ok": deleted}
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/storage/trash/purge-batch":
        try:
            await asyncio.to_thread(_require_backend_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            raw_refs = payload.get("archive_refs")
            if raw_refs is not None and not isinstance(raw_refs, list):
                raise ValueError("archive_refs 必须是数组")
            archive_refs = [
                dict(cast(dict[str, str], item))
                for item in cast(list[object], raw_refs or [])
                if isinstance(item, dict)
            ]
            raw_days = payload.get("older_than_days")
            results = await asyncio.to_thread(
                StorageMaintenanceService(_configured_storage_layout()).purge_archives,
                archive_refs=archive_refs,
                older_than_days=(float(raw_days) if raw_days is not None else None),
                platform_id=str(payload.get("platform_id", "")).strip() or None,
            )
            _invalidate_storage_audit_cache()
            return 200, {
                "ok": all(item.get("ok", False) for item in results),
                "results": results,
            }
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_validation_maintenance(ctx: _RouteContext) -> ControlResponse | None:
    """
    提供无副作用的原始 YAML 预检与带修订的维护设置

    参数:
    - ctx: 已通过 Control 鉴权的请求

    返回:
    - 真实解析位置或维护策略, 无关路径返回 None
    """
    if ctx.path not in {"/config/validate-yaml", "/config/storage-maintenance"}:
        return None
    try:
        if ctx.path == "/config/validate-yaml" and ctx.method == "POST":
            from satrap.core.config.document import validate_yaml_document

            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            if not isinstance(payload, dict) or set(payload) != {"yaml"} or not isinstance(payload["yaml"], str):
                raise ValueError("必须提供且仅提供 yaml 文本")
            return 200, await RAG_WORKERS.run(validate_yaml_document, payload["yaml"])
        if ctx.path == "/config/storage-maintenance":
            settings = MaintenanceSettingsStore()
            if ctx.method == "GET":
                return 200, dict(await RAG_WORKERS.run(settings.read))
            if ctx.method == "PUT":
                saved_settings = dict(await RAG_WORKERS.run(settings.save, await _read_json_body(ctx.reader, ctx.raw_request)))
                _invalidate_storage_audit_cache()
                return 200, saved_settings
        return 405, {"error": "该入口不支持此方法", "code": "method_not_allowed"}
    except ConfigRevisionConflict as error:
        return 409, {"error": str(error), "code": "revision_conflict"}
    except WorkerBusyError as error:
        return 503, {"error": str(error), "code": "worker_busy"}
    except OSError as error:
        logger.error(f"[维护设置] 存储不可用, type={type(error).__name__}")
        return 500, {"error": "维护设置存储不可用", "code": "storage_unavailable"}
    except (TypeError, ValueError) as error:
        return 400, {"error": str(error), "code": "invalid_request"}


def _conversation_data_request(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """
    将数据请求交给运行服务, 仅连接拒绝时允许冷管理

    参数:
    - url: 内部已知服务地址
    - payload: 数据层及操作参数

    返回:
    - 运行服务响应; 明确未运行时返回 None, 超时等故障不进行冷写入
    """
    request = _authenticated_request(url, "POST")
    request.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read(16 * 1024 * 1024))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read(1024 * 1024))
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            return None
        raise


async def _route_conversation_users(ctx: _RouteContext) -> ControlResponse | None:
    """
    从动态平台目录查询和维护用户资料, 支持后端未运行时浏览

    参数:
    - ctx: 已认证的控制请求

    返回:
    - 分页目录, 单个用户详情或修改结果; 所有失败在此边界捕获并记录
    """
    if ctx.path != "/config/conversations/users" or ctx.method not in {"GET", "POST"}:
        return None
    platform = ""
    identity = ""
    try:
        document = load_config_document(CONFIG_PATH)
        layout = _configured_storage_layout(document)
        descriptors = platform_catalog(layout, document)
        if ctx.method == "POST":
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            platform = payload.get("platform_id", "")
            identity = payload.get("user_id", "")
            descriptor = next((item for item in descriptors if item["id"] == platform), None)
            if descriptor is None:
                raise ValueError("请选择目录中的平台实例")
            if payload.get("action") == "create":
                if not isinstance(identity, str) or not identity.strip() or not isinstance(payload.get("nickname", ""), str):
                    raise ValueError("用户 ID 和昵称必须是有效文本")
                await RAG_WORKERS.run(layout.ensure_platform, platform, platform_type=descriptor["type"])
            service = UserDirectoryService(layout.platform_db(platform), descriptor)
            return 200, await RAG_WORKERS.run(service.mutate, payload)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
        platform = query.get("platform_id", [""])[0]
        identity = query.get("user_id", [""])[0]
        selected = [item for item in descriptors if not platform or item["id"] == platform]
        platform_type = query.get("platform_type", [""])[0]
        selected = [item for item in selected if not platform_type or item["type"] == platform_type]
        if platform and not selected:
            raise ValueError("平台实例不存在或不属于所选类型")
        items = []
        warnings = []
        for descriptor in selected:
            try:
                service = UserDirectoryService(layout.platform_db(descriptor["id"]), descriptor)
                items.extend(await RAG_WORKERS.run(service.records))
            except Exception as error:
                logger.error(f"[用户目录] 读取失败: {descriptor['id']}, {error}\n{traceback.format_exc()}")
                if platform:
                    raise
                warnings.append(f"{descriptor['id']}: 用户资料读取失败")
        if identity:
            if not platform:
                raise ValueError("查看用户详情必须指定平台实例")
            return 200, {"user": next((item for item in items if item["user_id"] == identity), None)}
        text = query.get("q", [""])[0].casefold()
        matched = [item for item in items if not text or text in f"{item['user_id']} {item['user_nickname']} {item['platform_id']}".casefold()]
        offset = max(0, int(query.get("offset", ["0"])[0]))
        limit = min(100, max(1, int(query.get("limit", ["40"])[0])))
        return 200, {"items": matched[offset:offset + limit], "total": len(matched), "warnings": warnings, "new_revision": missing_profile_revision()}
    except UserDirectoryConflict as error:
        logger.warning(f"[用户资料] 编辑冲突: {platform}/{identity}, {error}")
        return 409, {"error": str(error)}
    except KeyError as error:
        logger.warning(f"[用户资料] 数据不存在: {platform}/{identity}, {error}")
        return 404, {"error": str(error)}
    except (ValueError, TypeError) as error:
        logger.warning(f"[用户资料] 请求无效: {platform}/{identity}, {error}")
        return 400, {"error": str(error)}
    except WorkerBusyError as error:
        logger.warning(f"[用户资料] 工作队列已满: {error}")
        return 503, {"error": str(error)}
    except Exception as error:
        logger.error(f"[用户资料] 操作失败: {platform}/{identity}, {error}\n{traceback.format_exc()}")
        return 500, {"error": "用户资料操作失败, 请查看控制服务日志"}


async def _route_platform_archive(ctx: _RouteContext) -> ControlResponse | None:
    """
    在认证后的请求边界读取或管理平台消息档案, 存储失败不终止控制进程

    参数:
    - ctx: 已认证的控制请求

    返回:
    - 档案目录/管理结果或明确错误, 路径不匹配时返回 None
    """
    prefix = "/config/conversations/archive"
    if (ctx.path, ctx.method) not in {(prefix, "GET"), (prefix + "/data", "POST")}:
        return None
    try:
        layout = _configured_storage_layout()
        document = load_config_document(CONFIG_PATH)
        if ctx.method == "GET":
            query = {key: values[0] for key, values in urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query).items()}
            return 200, await RAG_WORKERS.run(platform_archive_catalog, layout, document, query)
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        return 200, await RAG_WORKERS.run(platform_archive_operation, layout, document, payload)
    except MessageArchiveError as exc:
        log_failure = logger.error if exc.code == "archive_unavailable" else logger.warning
        log_failure(f"[消息档案] 管理请求失败, 代码={exc.code}: {exc}")
        status = {"archive_unavailable": 503, "revision_conflict": 409, "backup_superseded": 409,
                  "not_found": 404, "backup_not_found": 404}.get(exc.code, 400)
        return status, {"error": str(exc), "code": exc.code}
    except (ValueError, TypeError) as exc:
        logger.warning(f"[消息档案] 管理参数无效: {exc}")
        return 400, {"error": str(exc), "code": "invalid_argument"}
    except WorkerBusyError as exc:
        logger.warning(f"[消息档案] 管理工作队列已满: {exc}")
        return 503, {"error": "档案管理繁忙, 请稍后重试", "code": "unavailable"}
    except Exception as exc:
        logger.error(f"[消息档案] 管理操作失败: {type(exc).__name__}: {exc}")
        return 503, {"error": "平台消息档案不可用, 请查看控制服务日志", "code": "archive_unavailable"}


async def _route_group_chat_content(ctx: _RouteContext) -> ControlResponse | None:
    """
    在认证控制入口管理冷热平台的摘要

    参数:
    - ctx: 已认证 HTTP 请求

    返回:
    - 列表, 详情或删除结果; 未匹配时返回 None
    """
    match = re.fullmatch(r"/api/platforms/([^/]+)/group-chat/summaries(?:/([^/]+))?", ctx.path)
    if match is None or ctx.method not in {"GET", "DELETE"}:
        return None
    try:
        platform_id, summary_id = (urllib.parse.unquote(value or "") for value in match.groups())
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("摘要参数不能重复")
        query = {key: values[0] for key, values in parsed.items()}
        payload = await _read_json_body(ctx.reader, ctx.raw_request) if ctx.method == "DELETE" else None
        action = "delete" if ctx.method == "DELETE" else "get" if summary_id else "list"
        result = await RAG_WORKERS.run(summary_management, _configured_storage_layout(), load_config_document(CONFIG_PATH),
                                       platform_id, query, action, summary_id, payload)
        return 200, result
    except (GroupChatError, MessageArchiveError) as exc:
        logger.warning(f"[群摘要] 管理操作失败, 错误={exc.code}: {exc}")
        return {"not_found": 404, "revision_conflict": 409, "unavailable": 503}.get(exc.code, 400), {"error": str(exc), "code": exc.code}
    except (ValueError, TypeError) as exc:
        logger.warning(f"[群摘要] 管理参数无效: {exc}")
        return 400, {"error": str(exc), "code": "invalid_argument"}
    except WorkerBusyError as exc:
        logger.warning(f"[群摘要] 管理队列繁忙: {exc}")
        return 503, {"error": "群摘要管理繁忙, 请稍后重试", "code": "unavailable"}
    except Exception:
        logger.error(f"[群摘要] 管理异常: {traceback.format_exc()}")
        return 503, {"error": "群摘要暂不可用, 请查看控制服务日志", "code": "unavailable"}


async def _route_memories(ctx: _RouteContext) -> ControlResponse | None:
    """
    管理群记忆与提案, 与模型工具开关独立认证

    参数:
    - ctx: 已认证控制请求

    返回:
    - 管理响应, 未匹配返回 None
    """
    match = re.fullmatch(r"/api/platforms/([^/]+)/memory/(memories|proposals)(?:/([^/]+))?(?:/(decision))?", ctx.path)
    if match is None:
        return None
    try:
        platform, kind, identity, decision = [urllib.parse.unquote(item or "") for item in match.groups()]
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("记忆参数不能重复")
        query = {key: values[0] for key, values in parsed.items()}
        if kind == "proposals":
            action = "decide" if identity and decision and ctx.method == "POST" else "proposals" if not identity and ctx.method == "GET" else ""
        else:
            action = ("get" if identity else "list") if ctx.method == "GET" else "create" if ctx.method == "POST" and not identity else "update" if ctx.method == "PATCH" and identity else "delete" if ctx.method == "DELETE" and identity else ""
        if not action:
            return 405, {"error": "该入口不支持此操作"}
        payload = await _read_json_body(ctx.reader, ctx.raw_request) if ctx.method != "GET" else None
        result = await RAG_WORKERS.run(memory_management, _configured_storage_layout(), load_config_document(CONFIG_PATH), platform, query, action, identity, payload)
        return 200, result
    except MemoryError as exc:
        logger.warning(f"[长期记忆] 管理操作拒绝, 错误={exc.code}: {exc}")
        return {"not_found": 404, "revision_conflict": 409, "idempotency_conflict": 409, "unavailable": 503}.get(exc.code, 400), {"error": str(exc), "code": exc.code}
    except (ValueError, TypeError) as exc:
        logger.warning(f"[长期记忆] 管理参数无效: {exc}")
        return 400, {"error": str(exc), "code": "invalid_argument"}
    except Exception:
        logger.error("[长期记忆] 管理操作异常" + "\n" + traceback.format_exc())
        return 503, {"error": "长期记忆暂不可用, 请查看控制服务日志", "code": "unavailable"}


async def _route_reminders(ctx: _RouteContext) -> ControlResponse | None:
    """
    在认证控制入口查看和取消冷热平台的提醒

    参数:
    - ctx: 已认证请求

    返回:
    - 提醒数据或实际取消结果, 不匹配时为 None
    """
    match = re.fullmatch(r"/api/platforms/([^/]+)/group-chat/reminders(?:/([^/]+))?(?:/(cancel))?", ctx.path)
    if match is None:
        return None
    try:
        platform, identity, cancel = [urllib.parse.unquote(value or "") for value in match.groups()]
        action = "cancel" if identity and cancel and ctx.method == "POST" else ("get" if identity else "list") if ctx.method == "GET" and not cancel else ""
        if not action:
            return 405, {"error": "该入口不支持此操作"}
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("提醒参数不能重复")
        query = {key: values[0] for key, values in parsed.items()}
        payload = await _read_json_body(ctx.reader, ctx.raw_request) if action == "cancel" else None
        result = await RAG_WORKERS.run(reminder_management, _configured_storage_layout(), load_config_document(CONFIG_PATH), platform, query, action, identity, payload)
        return 200, result
    except ReminderError as exc:
        logger.warning(f"[提醒管理] 操作拒绝, 错误={exc.code}: {exc}")
        return {"not_found": 404, "revision_conflict": 409, "unavailable": 503}.get(exc.code, 400), {"error": str(exc), "code": exc.code}
    except (ValueError, TypeError) as exc:
        logger.warning(f"[提醒管理] 参数无效: {exc}")
        return 400, {"error": str(exc), "code": "invalid_argument"}
    except Exception:
        logger.error("[提醒管理] 操作异常" + "\n" + traceback.format_exc())
        return 503, {"error": "提醒数据暂不可用", "code": "unavailable"}


async def _route_skills(ctx: _RouteContext) -> ControlResponse | None:
    """
    经已认证控制入口调用技能插件的统一管理逻辑

    参数:
    - ctx: 当前管理请求

    返回:
    - 操作结果, 未匹配时返回 None
    """
    if ctx.path != "/api/skills" and not ctx.path.startswith("/api/skills/"):
        return None
    from satrap.expend.plugins.skills.management import skill_management
    from satrap.expend.plugins.skills.store import SkillConflict
    from satrap.core.utils.outbound import OutboundHTTPError
    try:
        payload = await _read_json_body(ctx.reader, ctx.raw_request) if ctx.method != "GET" else {}
        if not isinstance(payload, dict):
            raise ValueError("技能管理请求必须是对象")
        name = urllib.parse.unquote(ctx.path.removeprefix("/api/skills").lstrip("/"))
        return 200, await RAG_WORKERS.run(skill_management, ctx.method, name, payload)
    except SkillConflict as error:
        return 409, {"error": str(error)}
    except (OSError, ValueError, TypeError) as error:
        return 400, {"error": str(error)}
    except OutboundHTTPError as error:
        return 502, {"error": str(error)}


async def _route_group_chat_media(ctx: _RouteContext) -> ControlResponse | None:
    """
    在已认证控制入口管理表情, 上传与逐群授权

    参数:
    - ctx: 已认证路由上下文

    返回:
    - 管理结果或明确错误, 未匹配时返回 None
    """
    global_match = re.fullmatch(r"/api/group-chat/(stickers|native-stickers)(?:/([^/]+)(?:/(preview))?)?", ctx.path)
    scope_match = re.fullmatch(r"/api/platforms/([^/]+)/group-chat/sticker-settings", ctx.path)
    if global_match is None and scope_match is None:
        return None
    try:
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("表情参数不能重复")
        query = {key: values[0] for key, values in parsed.items()}
        document = load_config_document(CONFIG_PATH)
        layout = _configured_storage_layout(document)
        store = StickerStore(layout)
        if scope_match:
            if ctx.method not in {"GET", "PUT"}:
                return 405, {"error": "该入口仅支持查看和保存设置"}
            payload = await _read_json_body(ctx.reader, ctx.raw_request) if ctx.method == "PUT" else None
            result = await RAG_WORKERS.run(sticker_settings_management, layout, document,
                                           urllib.parse.unquote(scope_match[1]), query, payload)
        else:
            assert global_match is not None
            kind, identity, preview = global_match.groups()
            identity = urllib.parse.unquote(identity or "")
            if kind == "native-stickers" and ctx.method == "GET" and not identity and set(query) == {"platform_id"}:
                result = await RAG_WORKERS.run(native_sticker_catalog, layout, document, query["platform_id"])
            elif kind == "stickers" and ctx.method == "GET" and identity and preview and not query:
                result = await RAG_WORKERS.run(store.preview, identity)
            elif kind == "stickers" and ctx.method == "GET" and not identity and not set(query) - {"keyword", "limit", "cursor"}:
                result = await RAG_WORKERS.run(store.list, keyword=query.get("keyword", ""), limit=int(query.get("limit", "20")), cursor=query.get("cursor"))
            elif kind == "stickers" and ctx.method == "POST" and identity == "upload" and not query:
                body = await read_request_body(ctx.reader, ctx.raw_request, max_bytes=MAX_IMAGE_BYTES + 65536,
                                               timeout=DEFAULT_BODY_TIMEOUT, required=True)
                metadata, image = parse_sticker_upload(_request_headers(ctx.raw_request).get("content-type", ""), body)
                result = await RAG_WORKERS.run(store.create, metadata, image)
            elif kind == "stickers" and ctx.method == "POST" and identity == "native" and not query:
                payload = await _read_json_body(ctx.reader, ctx.raw_request)
                if set(payload) != {"platform_id", "native_key", "name", "tags", "collection", "idempotency_key"}:
                    raise ValueError("原生表情字段不符")
                catalog = await RAG_WORKERS.run(native_sticker_catalog, layout, document, payload["platform_id"])
                if payload["native_key"] not in {item["key"] for item in catalog["items"]}:
                    raise ValueError("原生表情不在适配器确认目录中")
                metadata = {key: payload[key] for key in ("name", "tags", "collection", "idempotency_key")}
                result = await RAG_WORKERS.run(store.create, metadata, adapter_type=catalog["adapter_type"], native_key=payload["native_key"])
            elif kind == "stickers" and ctx.method in {"PATCH", "DELETE"} and identity and not preview and not query:
                payload = await _read_json_body(ctx.reader, ctx.raw_request)
                result = await RAG_WORKERS.run(store.mutate, identity, payload, delete=ctx.method == "DELETE")
                await RAG_WORKERS.run(store.purge)
            else:
                raise ValueError("表情管理路径, 方法或参数不符")
        return 200, result
    except GroupChatError as exc:
        logger.warning(f"[群表情] 管理拒绝, 原因={exc.code}: {exc}")
        return {"not_found": 404, "revision_conflict": 409, "quota_exceeded": 413}.get(exc.code, 400), {"error": str(exc), "code": exc.code}
    except (ValueError, TypeError, UnicodeError) as exc:
        logger.warning(f"[群表情] 管理参数错误: {exc}")
        return 400, {"error": str(exc), "code": "invalid_argument"}
    except HTTPRequestError as exc:
        logger.warning(f"[群表情] 上传请求拒绝, 状态={exc.status}: {exc.message}")
        return exc.status, {"error": exc.message, "code": "invalid_request"}
    except WorkerBusyError:
        logger.warning("[群表情] 管理队列繁忙")
        return 503, {"error": "表情管理繁忙, 请稍后重试", "code": "unavailable"}
    except Exception:
        logger.error(f"[群表情] 管理异常: {traceback.format_exc()}")
        return 503, {"error": "表情管理暂不可用, 请查看控制服务日志", "code": "unavailable"}


async def _route_stored_messages(ctx: _RouteContext) -> ControlResponse | None:
    """
    只读浏览已保存消息, 不转交运行实例或取得编辑锁

    参数:
    - ctx: 已通过 Control 鉴权的请求

    返回:
    - 数据库范围分页或稳定错误, 无关路径返回 None
    """
    if ctx.path != "/config/conversations/messages" or ctx.method != "GET":
        return None
    try:
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query, keep_blank_values=True)
        if any(len(values) != 1 for values in parsed.values()) or set(parsed) - {"platform_id", "conversation_id", "layer", "q", "role", "limit", "cursor", "order"}:
            raise ValueError("消息查询包含重复或未知参数")
        query = {key: values[0] for key, values in parsed.items()}
        platform, conversation = query.get("platform_id", "local"), query.get("conversation_id", "")

        def read() -> Mapping[str, object]:
            """
            在线程中核验平台身份并读取当前数据库页

            返回:
            - 已限定平台与实际上下文或展示对话的存储快照
            """
            document = load_config_document(CONFIG_PATH)
            layout = _configured_storage_layout(document)
            if not any(item["id"] == platform for item in platform_catalog(layout, document)):
                raise KeyError("平台不存在")
            return ConversationDataService(layout.platform_db(platform)).messages(conversation, query)

        return 200, await RAG_WORKERS.run(read)
    except KeyError:
        return 404, {"error": "平台或已保存对话不存在", "code": "conversation_not_found"}
    except MessagePageTooLarge as error:
        return 413, {"error": str(error), "code": "message_too_large"}
    except WorkerBusyError as error:
        return 503, {"error": str(error), "code": "worker_busy"}
    except json.JSONDecodeError as error:
        logger.error(f"[历史只读分页] 已存正文无法解码, type={type(error).__name__}")
        return 500, {"error": "已保存对话数据不可解码", "code": "storage_unavailable"}
    except ValueError as error:
        return 400, {"error": str(error), "code": "invalid_request"}
    except (OSError, sqlite3.DatabaseError) as error:
        logger.error(f"[历史只读分页] 读取失败, type={type(error).__name__}")
        return 500, {"error": "已保存对话数据不可读取", "code": "storage_unavailable"}


async def _route_conversation_data(ctx: _RouteContext) -> ControlResponse | None:
    """
    对话目录只读查询和冷热统一的数据操作入口

    参数:
    - ctx: 已认证的控制请求

    返回:
    - 数据响应, 不匹配时返回 None; 所有失败分支记录日志
    """
    prefix = "/config/conversations"
    if ctx.path not in {prefix, prefix + "/platforms", prefix + "/data"} or ctx.method not in {"GET", "POST"}:
        return None
    platform = "local"
    conversation = ""
    try:
        layout = _configured_storage_layout()
        descriptors = platform_catalog(layout, load_config_document(CONFIG_PATH))
        if ctx.path == prefix + "/platforms" and ctx.method == "GET":
            return 200, {"platforms": [item["id"] for item in descriptors], "items": descriptors}
        if ctx.path == prefix and ctx.method == "GET":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            identity = query.get('conversation_id', [''])[0]
            if len(identity) > MAX_CONVERSATION_ID_LENGTH:
                raise ValueError(f"conversation_id 不能超过 {MAX_CONVERSATION_ID_LENGTH} 个字符")
            platform = query.get("platform_id", ["local"])[0]
            all_platforms = query.get("scope", [""])[0] == "all"
            selected_platforms = descriptors if all_platforms else [next((item for item in descriptors if item["id"] == platform), {"id": platform, "type": "unknown"})]
            platform_type = query.get("platform_type", [""])[0]
            if platform_type:
                selected_platforms = [item for item in selected_platforms if item["type"] == platform_type]
            items: list[dict[str, Any]] = []
            warnings: list[str] = []
            semaphore = asyncio.Semaphore(4)

            async def read_platform(descriptor: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
                """
                有界并发读取单个平台目录

                参数:
                - descriptor: 平台描述

                返回:
                - 目录记录及可选失败说明
                """
                async with semaphore:
                    try:
                        service = ConversationDataService(layout.platform_db(descriptor['id']))
                        rows = await RAG_WORKERS.run(service.catalog_records, descriptor, identity)
                        return rows, None
                    except Exception as error:
                        logger.error(f"[对话目录] 平台目录读取失败: {descriptor['id']}, {error}\n{traceback.format_exc()}")
                        if not all_platforms:
                            raise
                        return [], f"{descriptor['id']}: 读取失败"

            for rows, warning in await asyncio.gather(*(read_platform(descriptor) for descriptor in selected_platforms)):
                items.extend(rows)
                if warning:
                    warnings.append(warning)
            items.sort(key=lambda item: (-(item["last_activity_at"] or 0), item["platform_id"], item["conversation_id"]))
            filters = {key.removeprefix("filter."): values[0] for key, values in query.items() if key.startswith("filter.")}
            matched = filter_records(items, query.get("q", [""])[0], filters)
            identity = query.get("conversation_id", [""])[0]
            if identity:
                matched = [item for item in matched if item["conversation_id"] == identity or identity in item["context_ids"]]
            offset = max(0, int(query.get("offset", ["0"])[0]))
            limit = min(100, max(1, int(query.get("limit", ["40"])[0])))
            summary: dict[str, object] = {"aggregates": conversation_aggregates(matched), "aggregates_complete": not warnings} if "aggregates" in query.get("include", [""])[0].split(",") else {}
            return 200, {"items": matched[offset:offset + limit], "total": len(matched), "facets": record_facets(items), "facets_scope": "result" if identity else "platform", "facet_names": {key: label for item in items for key, label in cast(dict[str, str], item["facet_names"]).items()}, "warnings": warnings, **summary}
        if ctx.path != prefix + "/data" or ctx.method != "POST":
            return None
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        platform = payload.get("platform_id", "local")
        conversation = payload.get("conversation_id", "")
        if not isinstance(platform, str) or not platform.strip() or not isinstance(conversation, str) or not conversation.strip():
            raise ValueError("缺少有效的平台和对话 ID")
        if platform == "chat":
            url = _configured_chat_url("/api/chat/conversation-data")
        else:
            host, port = _configured_backend_address()
            host = _connect_host(host)
            host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            url = f"http://{host}:{port}/api/conversation-data"
        response = await RAG_WORKERS.run(_conversation_data_request, url, payload)
        if response is not None:
            if response[0] >= 400:
                logger.warning(f"[对话数据] 运行服务拒绝操作: {platform}/{conversation}, HTTP {response[0]}, {response[1].get('error', '')}")
            elif payload.get("action") not in {None, "read"}:
                _invalidate_storage_audit_cache()
                invalidate_conversation_catalog_cache(layout.platform_db(platform))
            return response
        logger.info(f"[对话数据] 服务未运行, 使用冷管理: {platform}/{conversation}")
        cold_result = await RAG_WORKERS.run(perform_data_operation, str(layout.platform_db(platform)), conversation, str(payload.get("layer", "context")), payload)
        if payload.get("action") not in {None, "read"}:
            _invalidate_storage_audit_cache()
            invalidate_conversation_catalog_cache(layout.platform_db(platform))
        return 200, cold_result
    except ConversationDataConflict as error:
        logger.warning(f"[对话数据] 编辑冲突: {platform}/{conversation}, {error}")
        return 409, {"error": str(error)}
    except KeyError as error:
        logger.warning(f"[对话数据] 数据不存在: {platform}/{conversation}, {error}")
        return 404, {"error": str(error)}
    except (ValueError, TypeError) as error:
        logger.warning(f"[对话数据] 请求无效: {platform}/{conversation}, {error}")
        return 400, {"error": str(error)}
    except WorkerBusyError as error:
        logger.warning(f"[对话数据] 工作队列已满: {error}")
        return 503, {"error": str(error)}
    except Exception as error:
        logger.error(f"[对话数据] 操作失败: {platform}/{conversation}, {error}\n{traceback.format_exc()}")
        return 500, {"error": "对话数据操作失败, 请查看控制服务日志"}


def _plugin_management_service(catalog: PluginCatalog | None = None) -> PluginManagementService:
    """
    创建复用冷配置与引用校验的插件管理服务

    参数:
    - catalog: 可选的已加载目录快照

    返回:
    - 共享目录、全局参数与使用配置的领域服务
    """
    catalog = catalog or PluginCatalog().snapshot()
    service = _edictum_config_service(catalog)
    return PluginManagementService(catalog, service.list_configs(), ChatPluginRegistry(),
                                   manager=PluginConfigManager(), models=service.models,
                                   rag=service.rag, edictum=service)


_DEFAULT_PLUGIN_MANAGEMENT_SERVICE = _plugin_management_service


def _list_plugins_readonly(catalog: PluginCatalog | None = None) -> list[dict[str, Any]]:
    """仅用于只读插件列表, 跳过与列表无关的 RagService 和 ModelConfigManager 构造"""
    resolved_catalog = catalog or PluginCatalog().snapshot()
    if (
        _plugin_management_service is not _DEFAULT_PLUGIN_MANAGEMENT_SERVICE
        or _edictum_config_service is not _DEFAULT_EDICTUM_CONFIG_SERVICE
    ):
        return _plugin_management_service(resolved_catalog).list_plugins()
    config_data = load_config_document(CONFIG_PATH)
    manager = EdictumConfigManager(
        _edictum_type_registry(),
        storage_path=_edictum_storage_path(config_data),
        plugin_catalog=resolved_catalog,
    )
    return PluginManagementService(
        resolved_catalog,
        manager.list_configs(),
        ChatPluginRegistry(),
        manager=PluginConfigManager(),
    ).list_plugins()


def _read_plugin_global_config(name: str, catalog: PluginCatalog) -> dict[str, Any]:
    """
    单插件参数读取不构造命名配置, 模型与知识库服务

    参数:
    - name: 插件名称
    - catalog: 当前请求固定的元数据目录

    返回:
    - 沿用全局参数与内容 revision 的读取快照
    """
    return PluginManagementService(catalog, {}, ChatPluginRegistry(), manager=PluginConfigManager()).get_config(name)


def _plugin_runtime_request(target: str, url: str, scope: dict[str, str] | None = None) -> dict[str, Any]:
    """
    请求运行服务重新加载插件配置, 保留失败与未运行的区别

    参数:
    - target: Chat 或 Edictum 服务标识
    - url: 经过认证的内部协调接口地址
    - scope: 可选插件名称及命名配置范围

    返回:
    - 应用状态及逐会话结果; 连接拒绝表示下次激活应用, 超时或业务失败表示 error
    """
    request = _authenticated_request(url, "POST")
    request.data = json.dumps(scope or {}, ensure_ascii=False).encode("utf-8")
    request.add_header("Content-Type", "application/json")
    try:
        with _urlopen_local_fast(request, timeout=45) as response:
            payload = json.loads(response.read(2 * 1024 * 1024))
        if not isinstance(payload, dict):
            raise ValueError("运行服务返回了无效结果")
        return runtime_result(target, payload)
    except urllib.error.HTTPError as error:
        return {"target": target, "status": "error", "error": f"运行服务返回 HTTP {error.code}", "sessions": []}
    except urllib.error.URLError as error:
        refused = isinstance(error.reason, ConnectionRefusedError)
        return {"target": target, "status": "next_activation" if refused else "error", "error": "" if refused else str(error.reason), "sessions": []}
    except (OSError, TypeError, ValueError) as error:
        return {"target": target, "status": "error", "error": str(error), "sessions": []}


def _plugin_runtime_targets(kind: str | None, location_id: str | None) -> list[tuple[str, str]]:
    """
    固定当前批次的内部服务地址和使用位置, 不在查询中重新路由

    参数:
    - kind: 可选 chat 或 edictum 使用位置类别
    - location_id: 命名配置名称或固定 chat

    返回:
    - 所选内部服务的标识及 POST 地址
    """
    if kind is None and location_id is not None:
        raise ValueError("location_id 必须同时提供 kind")
    if kind is not None and (kind not in {"chat", "edictum"} or not location_id or (kind == "chat" and location_id != "chat")):
        raise ValueError("未知插件应用位置")
    urls: list[tuple[str, str]] = []
    if kind in {None, "chat"}:
        urls.append(("Chat", _configured_chat_url("/api/chat/plugins/reconcile")))
    if kind in {None, "edictum"}:
        host, port = _configured_backend_address()
        host = _connect_host(host)
        host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        urls.append(("Edictum", f"http://{host}:{port}/api/edictum/plugins/reconcile"))
    return urls


_DEFAULT_PLUGIN_RUNTIME_TARGETS = _plugin_runtime_targets


async def _apply_plugin_runtime(*, plugin_name: str | None = None, kind: str | None = None, location_id: str | None = None,
                                operation_id: str | None = None) -> list[dict[str, Any]]:
    """
    分别协调 Chat 与 Edictum, 单个服务失败不阻断其他服务

    参数:
    - plugin_name: 可选插件引用过滤
    - kind: 可选 chat 或 edictum 使用位置类别
    - location_id: Edictum 命名配置名称, Chat 固定为 chat
    - operation_id: 可选控制任务 ID, 提供时以短 HTTP 查询等待实际子任务结果

    返回:
    - 所选服务独立的运行应用结果
    """
    _invalidate_runtime_probe_caches()
    with progress_phase("config_read_ms"):
        urls = await RAG_WORKERS.run(_plugin_runtime_targets, kind, location_id)
    scope = {"plugin_name": plugin_name} if plugin_name else {}
    if kind == "edictum":
        scope["config_name"] = cast(str, location_id)
    pending = (RAG_WORKERS.run(_plugin_runtime_request, target, url, scope) if operation_id is None
               else relay_plugin_application(target, url, scope, operation_id, _authenticated_request) for target, url in urls)
    results = await asyncio.gather(*pending, return_exceptions=True)
    normalized = []
    for index, result in enumerate(results):
        if isinstance(result, dict):
            normalized.append(result)
        else:
            detail = "".join(traceback.format_exception(result)) if isinstance(result, BaseException) else str(result)
            logger.error(f"[插件应用] {urls[index][0]} 协调失败\n{detail}")
            normalized.append({"target": urls[index][0], "status": "error", "error": str(result), "sessions": []})
    return normalized


def _plugin_snapshot_request(target: str, url: str, name: str | None) -> dict[str, Any]:
    """
    读取运行服务的插件状态, 不触发配置应用

    参数:
    - target: Chat 或 Edictum
    - url: 内部只读运行列表地址
    - name: 要查看的插件名称

    返回:
    - 目标服务状态与关联的实例快照, 服务不可用时保留明确状态
    """
    try:
        try:
            with _urlopen_local_fast(_authenticated_request(url), timeout=3) as response:
                payload = json.loads(response.read(2 * 1024 * 1024))
        except urllib.error.HTTPError as error:
            if error.code == 404 and url.endswith("/api/edictum/plugins/runtime"):
                fallback_url = url[:-len("/api/edictum/plugins/runtime")] + "/api/sessions"
                with _urlopen_local_fast(_authenticated_request(fallback_url), timeout=3) as response:
                    payload = json.loads(response.read(2 * 1024 * 1024))
            else:
                raise
        instances: list[dict[str, Any]] = []
        for session in payload.get("sessions", []):
            plugins = session.get("plugins", session.get("runtime", {}).get("plugins", []))
            for plugin in plugins:
                if name is not None and plugin.get("name") != name:
                    continue
                instances.append({"platform_id": session.get("platform_id", "chat"), "session_id": session.get("session_id", session.get("conversation_id")),
                                  "location_id": "chat" if target == "Chat" else session.get("session_type_name"), "plugin": plugin})
        return {"target": target, "status": "available", "instances": instances}
    except urllib.error.HTTPError as error:
        return {"target": target, "status": "auth_required" if error.code in {401, 403} else "error", "error": f"运行服务返回 HTTP {error.code}", "instances": []}
    except urllib.error.URLError as error:
        refused = isinstance(error.reason, ConnectionRefusedError)
        return {"target": target, "status": "stopped" if refused else "error", "error": "" if refused else str(error), "instances": []}
    except (OSError, TypeError, ValueError, AttributeError) as error:
        return {"target": target, "status": "error", "error": str(error), "instances": []}


_DEFAULT_PLUGIN_SNAPSHOT_REQUEST = _plugin_snapshot_request


async def _collect_plugin_health_snapshot(
    urls: tuple[tuple[str, str], ...],
) -> tuple[dict[str, PluginHealthSource], dict[str, list[dict[str, Any]]], float]:
    """向运行服务采集一次插件运行快照并按插件名归并"""
    outcomes = await asyncio.gather(*(RAG_WORKERS.run(_plugin_snapshot_request, target, url, None) for target, url in urls), return_exceptions=True)
    sources: dict[str, PluginHealthSource] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    observed = time.time()
    for (target, _), result in zip(urls, outcomes):
        available = isinstance(result, dict) and result.get("status") == "available"
        sources[target] = PluginHealthSource(service=target, state="available" if available else "error", as_of=observed if available else None)
        if isinstance(result, dict):
            if result.get("status") == "stopped":
                sources[target]["state"] = "offline"
            elif result.get("status") == "auth_required":
                sources[target]["state"] = "auth_required"
            for instance in result.get("instances", []):
                plugin = instance.get("plugin", {})
                if isinstance(plugin.get("name"), str):
                    by_name.setdefault(plugin["name"], []).append({"service": target, **instance})
    return sources, by_name, observed


async def _plugin_health(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    每个服务仅读取一次实例列表, 批量补齐插件健康资料

    参数:
    - items: 当前请求固定的目录与使用位置

    返回:
    - 附带来源覆盖和实际加载状态的插件目录
    """
    targets = await RAG_WORKERS.run(_plugin_runtime_targets, None, None)
    urls = tuple((target, url.replace("/reconcile", "/runtime") if target == "Chat" else url.replace("/api/edictum/plugins/reconcile", "/api/edictum/plugins/runtime"))
                 for target, url in targets)
    use_cache = (
        _plugin_runtime_targets is _DEFAULT_PLUGIN_RUNTIME_TARGETS
        and _plugin_snapshot_request is _DEFAULT_PLUGIN_SNAPSHOT_REQUEST
    )
    now = time.monotonic()
    cached = _PLUGIN_HEALTH_CACHE.get(urls) if use_cache else None
    if cached is not None and now - cached[0] < _RUNTIME_PROBE_CACHE_TTL:
        sources, by_name, observed = cached[1], cached[2], cached[3]
    else:
        loop = asyncio.get_running_loop()
        epoch = _RUNTIME_CACHE_EPOCH
        flight_key = (loop, urls, epoch)
        task = _PLUGIN_HEALTH_FLIGHTS.get(flight_key)
        if task is None or task.done():
            task = asyncio.create_task(_collect_plugin_health_snapshot(urls))
            _PLUGIN_HEALTH_FLIGHTS[flight_key] = task
        try:
            sources, by_name, observed = await task
        finally:
            if _PLUGIN_HEALTH_FLIGHTS.get(flight_key) is task:
                _PLUGIN_HEALTH_FLIGHTS.pop(flight_key, None)
        if use_cache and epoch == _RUNTIME_CACHE_EPOCH:
            _PLUGIN_HEALTH_CACHE[urls] = (time.monotonic(), sources, by_name, observed)
            if len(_PLUGIN_HEALTH_CACHE) > 8:
                _PLUGIN_HEALTH_CACHE.pop(next(iter(_PLUGIN_HEALTH_CACHE)))
    result_items: list[dict[str, Any]] = []
    for item in items:
        expected = (["Chat"] if item.get("chat_enabled") else []) + (["Edictum"] if item.get("edictum_configs") else [])
        # 只用期望来源的样本判定: Chat 未启用时其停用样本不代表平台侧状态
        samples = [sample for sample in by_name.get(item["name"], []) if sample["service"] in expected]
        complete = all(sources[target]["state"] == "available" for target in expected)
        state: Literal["healthy", "attention", "disabled", "unknown"]
        reason: Literal["ok", "instance_error", "execution_off", "all_disabled", "not_used", "source_unavailable", "not_loaded"]
        # 停用只在书面配置或完整观测下成立; 部分来源离线时其余服务的停用样本不代表整体
        if not item.get("execution_enabled", True):
            state, reason = "disabled", "execution_off"
        elif any(sample["plugin"].get("error") or sample["plugin"].get("status") in {"error", "blocked", "restart_required"} for sample in samples):
            state, reason = "attention", "instance_error"
        elif not expected:
            state, reason = "disabled", "not_used"
        elif not complete:
            state, reason = "unknown", "source_unavailable"
        elif not samples:
            state, reason = "unknown", "not_loaded"
        elif all(not sample["plugin"].get("enabled", True) for sample in samples):
            state, reason = "disabled", "all_disabled"
        else:
            state, reason = "healthy", "ok"
        health = PluginHealth(state=state, reason=reason, as_of=observed if complete and samples else None,
                              coverage=PluginHealthCoverage(complete=complete, expected_services=expected, sources=[sources[target] for target in expected]),
                              instances=cast(list[dict[str, object]], samples))
        result_items.append({**item, "health": health})
    return result_items


async def _fetch_agent_instance_counts(provider: str) -> tuple[dict[tuple[str, str], dict[str, int]], dict[str, object]]:
    """向后端拉取一次 /api/agents/runtime 并按 (provider, agent) 汇总"""
    from satrap.core.telemetry.api import SourceUnavailable

    try:
        status, payload = await _action_backend_request("/api/agents/runtime")
        entries = payload.get("items")
        if status != 200 or not isinstance(entries, list) or payload.get("complete") is not True:
            raise SourceUnavailable("error", "source_invalid_response")
        counts: dict[tuple[str, str], dict[str, int]] = {}
        for raw_entry in cast(list[object], entries):
            if not isinstance(raw_entry, dict):
                raise SourceUnavailable("error", "source_invalid_response")
            entry = cast(dict[str, object], raw_entry)
            agent = entry.get("agent")
            entry_provider = entry.get("provider")
            if not isinstance(agent, str) or not isinstance(entry_provider, str):
                raise SourceUnavailable("error", "source_invalid_response")
            if any(not isinstance(entry.get(key), int) or isinstance(entry[key], bool) or cast(int, entry[key]) < 0 for key in ("active_instances", "running_instances")):
                raise SourceUnavailable("error", "source_invalid_response")
            key = (entry_provider, agent)
            if key in counts:
                raise SourceUnavailable("error", "source_invalid_response")
            counts[key] = {metric: cast(int, entry[metric]) for metric in ("active_instances", "running_instances")}
        source: dict[str, object] = {"state": "available", "as_of": payload.get("as_of"), "complete": True}
    except SourceUnavailable as error:
        counts = {}
        source = {"state": error.state, "as_of": None, "complete": False, "reason_code": error.reason_code}
    return counts, source


async def _agent_instance_counts(configs: dict[str, dict[str, Any]], provider: str) -> dict[str, dict[str, Any]]:
    """
    一次读取运行服务内存计数, 离线或未获认证时数量保持未知

    参数:
    - configs: 本次请求的命名 Agent 目录
    - provider: edictum 或 session_class

    返回:
    - 附带实例计数及其来源覆盖的目录
    """
    host, port = await RAG_WORKERS.run(_configured_backend_address)
    cache_key = (_connect_host(host), int(port))
    use_cache = _action_backend_request is _DEFAULT_ACTION_BACKEND_REQUEST
    now = time.monotonic()
    cached = _AGENT_COUNTS_CACHE.get(cache_key) if use_cache else None
    if cached is not None and now - cached[0] < _RUNTIME_PROBE_CACHE_TTL:
        all_counts, source = cached[1], cached[2]
    else:
        loop = asyncio.get_running_loop()
        epoch = _RUNTIME_CACHE_EPOCH
        flight_key = (loop, cache_key[0], cache_key[1], epoch)
        task = _AGENT_COUNTS_FLIGHTS.get(flight_key)
        if task is None or task.done():
            task = asyncio.create_task(_fetch_agent_instance_counts(provider))
            _AGENT_COUNTS_FLIGHTS[flight_key] = task
        try:
            all_counts, source = await task
        finally:
            if _AGENT_COUNTS_FLIGHTS.get(flight_key) is task:
                _AGENT_COUNTS_FLIGHTS.pop(flight_key, None)
        if use_cache and epoch == _RUNTIME_CACHE_EPOCH:
            _AGENT_COUNTS_CACHE[cache_key] = (time.monotonic(), all_counts, source)
            if len(_AGENT_COUNTS_CACHE) > 8:
                _AGENT_COUNTS_CACHE.pop(next(iter(_AGENT_COUNTS_CACHE)))
    return {name: {**config, "active_instances": all_counts.get((provider, name), {}).get("active_instances", 0) if source["complete"] else None,
                   "running_instances": all_counts.get((provider, name), {}).get("running_instances", 0) if source["complete"] else None,
                   "runtime_source": source} for name, config in configs.items()}


async def _route_plugin_usages(ctx: _RouteContext) -> ControlResponse | None:
    """
    管理使用位置并读取运行快照, 草稿保存后独立协调服务

    参数:
    - ctx: 已认证的路由上下文

    返回:
    - 使用位置配置或运行实例, 不匹配时返回 None
    """
    prefix = "/config/plugins/"
    action = ctx.path.rsplit("/", 1)[-1]
    if not ctx.path.startswith(prefix) or action not in {"usages", "runtime"} or ctx.method not in {"GET", "PUT"}:
        return None
    name = urllib.parse.unquote(ctx.path[len(prefix):-len(action)-1])
    try:
        catalog = await PluginCatalog().snapshot_async()
        if action == "runtime" and ctx.method == "GET":
            if catalog.get(name) is None:
                raise KeyError("插件不存在")
            host, port = _configured_backend_address()
            host = _connect_host(host)
            host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            urls = [("Chat", _configured_chat_url("/api/chat/plugins/runtime")),
                    ("Edictum", f"http://{host}:{port}/api/edictum/plugins/runtime")]
            results = await asyncio.gather(*(RAG_WORKERS.run(_plugin_snapshot_request, target, url, name) for target, url in urls), return_exceptions=True)
            return 200, {"ok": True, "services": [result if isinstance(result, dict) else {"target": urls[index][0], "status": "error", "error": str(result), "instances": []} for index, result in enumerate(results)]}
        if action != "usages":
            return None
        service = await RAG_WORKERS.run(_plugin_management_service, catalog)
        if ctx.method == "GET":
            return 200, await RAG_WORKERS.run(service.get_usages, name)
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        if not isinstance(payload.get("state"), dict) or any(not isinstance(payload.get(key), str) for key in ("kind", "location_id", "expected_revision")):
            raise ValueError("缺少使用位置、配置草稿或版本")
        if "apply_runtime" in payload and not isinstance(payload["apply_runtime"], bool):
            raise ValueError("apply_runtime 必须为布尔值")
        result = await RAG_WORKERS.run(service.save_usage, name, payload["kind"], payload["location_id"], payload["state"], payload["expected_revision"])
        _invalidate_runtime_probe_caches()
    except ConfigRevisionConflict as error:
        return 409, {"error": str(error)}
    except KeyError as error:
        return 404, {"error": str(error)}
    except WorkerBusyError as error:
        return 503, {"error": str(error)}
    except (OSError, TypeError, ValueError) as error:
        return 400, {"error": str(error)}
    if payload.get("apply_runtime") is False:
        return 200, result
    return 200, {**result, "runtime": await _apply_plugin_runtime(plugin_name=name, kind=payload["kind"], location_id=payload["location_id"])}


async def _route_plugin_config(ctx: _RouteContext) -> ControlResponse | None:
    """
    管理全局参数及重试运行应用, 保存与应用结果分别返回

    参数:
    - ctx: 已认证的路由上下文

    返回:
    - 全局配置快照或应用结果, 不匹配时返回 None
    """
    if ctx.path == "/config/plugins/reconcile" and ctx.method == "POST":
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        for field in ("plugin_name", "kind", "location_id"):
            if field in payload and (not isinstance(payload[field], str) or not payload[field].strip()):
                return 400, {"error": f"{field} 必须是非空字符串"}
        if ("kind" in payload) != ("location_id" in payload) or payload.get("kind") not in {None, "chat", "edictum"} or (payload.get("kind") == "chat" and payload.get("location_id") != "chat"):
            return 400, {"error": "未知插件应用位置"}
        scope = {key: payload[key] for key in ("plugin_name", "kind", "location_id") if key in payload}
        if "operation_id" in payload:
            try:
                operation_id = _PLUGIN_APPLICATIONS.validate_id(payload["operation_id"])
                async def apply_runtime() -> dict[str, Any]:
                    """控制任务只保存运行结果, 配置正文仍沿原保存事务独立返回"""
                    runtime = await _apply_plugin_runtime(**scope, operation_id=operation_id)
                    return {"ok": all(item.get("status") != "error" for item in runtime), "runtime": runtime}
                return 202, _PLUGIN_APPLICATIONS.submit(operation_id, {"route": ctx.path, **scope}, apply_runtime)
            except ApplicationProgressError as error:
                return error.status, {"error": str(error)}
        return 200, {"ok": True, "runtime": await _apply_plugin_runtime(**scope)}
    if ctx.path.startswith("/config/plugins/") and ctx.path.endswith("/flow-nodes") and ctx.method in {"GET", "PUT"}:
        name = urllib.parse.unquote(ctx.path[len("/config/plugins/"):-len("/flow-nodes")])
        try:
            catalog = await PluginCatalog().snapshot_async()
            service = await RAG_WORKERS.run(_plugin_management_service, catalog)
            if ctx.method == "GET":
                return 200, await RAG_WORKERS.run(service.get_flow_nodes, name)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            nodes = payload.get("config")
            revision = payload.get("expected_revision")
            if not isinstance(nodes, dict) or not isinstance(revision, str):
                raise ValueError("缺少 config 对象或 expected_revision")
            return 200, await RAG_WORKERS.run(service.save_flow_nodes, name, nodes, revision)
        except ConfigRevisionConflict as error:
            return 409, {"error": str(error)}
        except KeyError as error:
            return 404, {"error": str(error)}
        except WorkerBusyError as error:
            return 503, {"error": str(error)}
        except (OSError, TypeError, ValueError) as error:
            return 400, {"error": str(error)}

    if ctx.path.startswith("/config/plugins/") and ctx.path.endswith("/frontend") and ctx.method == "GET":
        name = urllib.parse.unquote(ctx.path[len("/config/plugins/"):-len("/frontend")])
        if not name or "/" in name:
            return None
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
        slot = str((query.get("slot") or ["plugin-detail"])[0] or "plugin-detail").strip()
        conversation_id = str((query.get("conversation") or [""])[0] or "").strip()
        model_name = str((query.get("model") or [""])[0] or "").strip()
        if slot not in FRONTEND_SLOTS:
            return 400, {"error": f"不支持的前端挂载点: {slot}"}
        catalog = await PluginCatalog().snapshot_async()
        entry = catalog.get(name)
        if entry is None:
            return 404, {"error": f"插件不存在: {name}"}
        if entry.frontend is None or slot not in entry.frontend.slots:
            return 200, {"ok": True, "slot": slot, "items": []}
        mgr = PluginConfigManager()
        host = StandalonePluginHost(
            name,
            _storage_layout=_configured_storage_layout(),
            _model_reader=ModelConfigManager(),
            _config_manager=mgr,
            _catalog=catalog,
        )
        config = await RAG_WORKERS.run(mgr.load_global, name, entry.config_schema)
        context = FrontendViewContext(
            slot=slot,
            conversation_id=conversation_id,
            model_config=model_name,
            session_type="control",
        )
        state_result = await asyncio.to_thread(
            PluginFrontendRuntime.read_slot_state,
            entry,
            context,
            config=config,
            plugin_host=host,
        )
        return 200, {
            "ok": True,
            "slot": slot,
            "items": [{
                "plugin": entry.name,
                "version": entry.version,
                "description": entry.description,
                "components": [comp.to_payload() for comp in entry.frontend.slots[slot]],
                "actions": {act_name: act.to_payload() for act_name, act in entry.frontend.actions.items()},
                "data": state_result.get("data", {}),
                **({"error": state_result["error"]} if "error" in state_result else {}),
            }],
        }

    if ctx.path.startswith("/config/plugins/") and ctx.path.endswith("/frontend/action") and ctx.method == "POST":
        name = urllib.parse.unquote(ctx.path[len("/config/plugins/"):-len("/frontend/action")])
        if not name or "/" in name:
            return None
        try:
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            action_name = str(payload.get("action") or "").strip()
            if not action_name:
                raise ValueError("缺少 action 参数")
            raw_params = payload.get("params")
            if raw_params is None:
                params: dict[str, Any] = {}
            elif isinstance(raw_params, dict):
                params = cast(dict[str, Any], raw_params)
            else:
                raise ValueError("params 必须是对象")
            slot = str(payload.get("slot") or "plugin-detail").strip() or "plugin-detail"
            if slot not in FRONTEND_SLOTS:
                raise ValueError(f"不支持的前端挂载点: {slot}")
            conversation_id = str(payload.get("conversation") or "").strip()
            model_name = str(payload.get("model") or "").strip()
            catalog = await PluginCatalog().snapshot_async()
            entry = catalog.get(name)
            if entry is None:
                raise KeyError(f"插件不存在: {name}")
            mgr = PluginConfigManager()
            host = StandalonePluginHost(
                name,
                _storage_layout=_configured_storage_layout(),
                _model_reader=ModelConfigManager(),
                _config_manager=mgr,
                _catalog=catalog,
            )
            config = await RAG_WORKERS.run(mgr.load_global, name, entry.config_schema)
            context = FrontendViewContext(
                slot=slot,
                conversation_id=conversation_id,
                model_config=model_name,
                session_type="control",
            )
            result = await asyncio.to_thread(
                PluginFrontendRuntime.invoke_action,
                entry,
                action_name,
                params,
                context,
                config=config,
                plugin_host=host,
            )
        except KeyError as error:
            return 404, {"error": str(error)}
        except WorkerBusyError as error:
            return 503, {"error": str(error)}
        except (OSError, TypeError, ValueError) as error:
            return 400, {"error": str(error)}
        except (RuntimeError, TimeoutError) as error:
            logger.error(f"[控制服务] 触发插件前端动作失败 ({name}): {error}")
            return 500, {"error": str(error)}
        if result.get("config_updated"):
            runtime = await _apply_plugin_runtime(plugin_name=name)
            return 200, {"ok": bool(result.get("ok", True)), "plugin": name, **result, "runtime": runtime}
        return 200, {"ok": bool(result.get("ok", True)), "plugin": name, **result}

    prefix = "/config/plugins/"
    if not ctx.path.startswith(prefix) or not ctx.path.endswith("/config") or ctx.method not in {"GET", "PUT"}:
        return None
    name = urllib.parse.unquote(ctx.path[len(prefix):-len("/config")])
    try:
        catalog = await PluginCatalog().snapshot_async()
        if ctx.method == "GET":
            return 200, await RAG_WORKERS.run(_read_plugin_global_config, name, catalog)
        service = await RAG_WORKERS.run(_plugin_management_service, catalog)
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        values = payload.get("config")
        revision = payload.get("expected_revision")
        if "apply_runtime" in payload and not isinstance(payload["apply_runtime"], bool):
            raise ValueError("apply_runtime 必须为布尔值")
        if not isinstance(values, dict) or not isinstance(revision, str):
            raise ValueError("缺少 config 对象或 expected_revision")
        result = await RAG_WORKERS.run(service.save_config, name, values, revision)
        _invalidate_runtime_probe_caches()
    except ConfigRevisionConflict as error:
        return 409, {"error": str(error)}
    except KeyError as error:
        return 404, {"error": str(error)}
    except WorkerBusyError as error:
        return 503, {"error": str(error)}
    except (OSError, TypeError, ValueError) as error:
        return 400, {"error": str(error)}
    if payload.get("apply_runtime") is False:
        return 200, result
    return 200, {**result, "runtime": await _apply_plugin_runtime(plugin_name=name)}


async def _route_plugin_execution(ctx: _RouteContext) -> ControlResponse | None:
    """
    独立保存宿主执行总闸, 保留每个使用位置的原始配置

    参数:
    - ctx: 已通过 Control 鉴权的管理请求

    返回:
    - 保存结果及逐服务应用状态, 无关路径返回 None
    """
    prefix = "/config/plugins/"
    if not ctx.path.startswith(prefix) or not ctx.path.endswith("/execution") or ctx.method not in {"GET", "PUT"}:
        return None
    name = urllib.parse.unquote(ctx.path[len(prefix):-len("/execution")])
    try:
        catalog = await PluginCatalog().snapshot_async()
        if catalog.get(name) is None:
            return 404, {"error": "插件不存在", "code": "not_found"}
        manager = PluginConfigManager()
        if ctx.method == "GET":
            return 200, dict(await RAG_WORKERS.run(manager.host_state, name))
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        if not isinstance(payload, dict) or set(payload) != {"execution_enabled", "expected_revision"}:
            raise ValueError("必须提供 execution_enabled 和 expected_revision")
        state = await RAG_WORKERS.run(manager.save_execution, name, payload["execution_enabled"], payload["expected_revision"])
        _invalidate_runtime_probe_caches()
    except ConfigRevisionConflict as error:
        return 409, {"error": str(error), "code": "revision_conflict"}
    except WorkerBusyError as error:
        return 503, {"error": str(error), "code": "worker_busy"}
    except (OSError, TypeError, ValueError) as error:
        return 400, {"error": str(error), "code": "invalid_request"}
    runtime = await _apply_plugin_runtime(plugin_name=name)
    return 200, {"saved": True, **state, "runtime": runtime}


async def _route_plugin_application(ctx: _RouteContext) -> ControlResponse | None:
    """
    在原控制鉴权之后只读查询进程内应用任务, 查询不提交或重试写操作

    参数:
    - ctx: 已认证的控制路由上下文

    返回:
    - 本进程任务快照或明确的输入/未知记录错误, 不匹配时为 None
    """
    prefix = "/config/operations/" if ctx.path.startswith("/config/operations/") else "/config/plugin-operations/"
    if ctx.method != "GET" or not ctx.path.startswith(prefix):
        return None
    try:
        return 200, _PLUGIN_APPLICATIONS.get(ctx.path[len(prefix):])
    except ApplicationProgressError as error:
        return error.status, {"error": str(error)}


async def _route_platform_execution(ctx: _RouteContext) -> ControlResponse | None:
    """
    保存平台启停意图并复用已有热应用流程, 回执不冒充已生效

    参数:
    - ctx: 已通过 Control 鉴权的启停请求

    返回:
    - 保存修订和后台应用身份, 无关路径返回 None
    """
    match = re.fullmatch(r"/api/platforms/([^/]+)/(enable|disable)", ctx.path)
    if ctx.method != "POST" or match is None:
        return None
    platform_id, desired = urllib.parse.unquote(match[1]), match[2] == "enable"
    try:
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        if not isinstance(payload, dict) or set(payload) - {"expected_revision", "operation_id"}:
            raise ValueError("启停请求只接受 expected_revision 和 operation_id")
        expected = payload.get("expected_revision", _expected_revision(ctx))
        if not isinstance(expected, str) or not expected:
            raise ValueError("必须提供最近读取的 expected_revision")
        operation_id = _PLUGIN_APPLICATIONS.validate_id(payload.get("operation_id", secrets.token_urlsafe(24)))

        def save() -> str:
            """
            按现有文档 CAS 保存一个平台的总开关

            返回:
            - 实际保存后的整份配置修订
            """
            document = load_config_document(CONFIG_PATH)
            platforms = validate_platforms(document.get("platforms", []))
            target = next((item for item in platforms if item["id"] == platform_id), None)
            if target is None:
                raise KeyError("平台不存在")
            target["enable"] = desired
            document["platforms"] = platforms
            saved = save_config_document(CONFIG_PATH, document, expected_revision=expected)
            return config_document_revision(saved)

        revision = await RAG_WORKERS.run(save)
        _invalidate_runtime_probe_caches()
    except ConfigRevisionConflict as error:
        return 409, {"error": str(error), "code": "config_revision_conflict"}
    except KeyError:
        return 404, {"error": "平台不存在", "code": "not_found"}
    except ApplicationProgressError as error:
        return error.status, {"error": str(error), "code": "invalid_operation_id"}
    except WorkerBusyError as error:
        return 503, {"error": str(error), "code": "worker_busy"}
    except (OSError, TypeError, ValueError) as error:
        return 400, {"error": str(error), "code": "invalid_request"}

    async def apply() -> dict[str, Any]:
        """
        等待原配置应用回执, 请求不确定时不重发

        返回:
        - 已确认的目标平台状态或明确的未确认原因
        """
        from satrap.core.telemetry.api import SourceUnavailable

        try:
            status, result = await _action_backend_request("/api/config/reload", {"expected_config_revision": revision})
            raw_rows = result.get("platforms")
            rows: list[object] = cast(list[object], raw_rows) if isinstance(raw_rows, list) else []
            target = next((cast(dict[str, object], item) for item in rows if isinstance(item, dict) and cast(dict[str, object], item).get("id") == platform_id), None)
            actual = target.get("status") if target else None
            state = "applied" if actual == "applied" else "pending" if actual in {"pending_restart", "pending"} else "failed" if status != 200 or actual == "failed" else "unconfirmed"
            runtime: dict[str, object] = {"status": state, "reason_code": None if state == "applied" else actual or "application_unconfirmed"}
        except SourceUnavailable as error:
            runtime = {"status": "pending" if error.state == "offline" else "unconfirmed", "reason_code": error.reason_code}
        return {"ok": runtime["status"] in {"applied", "pending"}, "saved": True, "desired_enabled": desired,
                "revision": revision, "operation_id": operation_id, "runtime": runtime}

    try:
        application = _PLUGIN_APPLICATIONS.submit(operation_id, {"route": ctx.path, "revision": revision, "platform_id": platform_id}, apply)
        return 202, {"saved": True, "desired_enabled": desired, "revision": revision, "operation_id": operation_id,
                     "runtime": {"status": "pending"}, "application": application}
    except ApplicationProgressError as error:
        return 200, {"saved": True, "desired_enabled": desired, "revision": revision, "operation_id": None,
                     "runtime": {"status": "unconfirmed", "reason_code": "application_not_accepted"}, "error": str(error)}


async def _route_plugin_install(ctx: _RouteContext) -> ControlResponse | None:
    """
    处理 ZIP 预览、安装及取消, 保持普通 JSON 请求体限制

    参数:
    - ctx: 已通过认证的路由上下文

    返回:
    - 安装结果或校验错误, 不匹配时返回 None
    """
    if ctx.path not in {"/config/plugins/preview", "/config/plugins/install", "/config/plugins/discard"} or ctx.method != "POST":
        return None
    try:
        if ctx.path.endswith("/preview"):
            content = await read_request_body(ctx.reader, ctx.raw_request, max_bytes=MAX_ARCHIVE_BYTES, timeout=DEFAULT_BODY_TIMEOUT, required=True)
            return 200, await RAG_WORKERS.run(PLUGIN_INSTALLER.preview, content)
        payload = await _read_json_body(ctx.reader, ctx.raw_request)
        token = payload.get("token")
        if not isinstance(token, str) or not token:
            raise ValueError("缺少安装预览凭据")
        if ctx.path.endswith("/discard"):
            await RAG_WORKERS.run(PLUGIN_INSTALLER.discard, token)
            return 200, {"ok": True}
        installed = await RAG_WORKERS.run(PLUGIN_INSTALLER.install, token)
        _invalidate_runtime_probe_caches()
        return 200, installed
    except PluginAlreadyInstalled as error:
        return 409, {"error": str(error), "code": "plugin_already_installed", "installed_version": error.installed_version}
    except WorkerBusyError as error:
        return 503, {"error": str(error)}
    except (OSError, TypeError, ValueError, zipfile.BadZipFile, RuntimeError) as error:
        return 400, {"error": str(error)}


async def _route_edictum_metadata(ctx: _RouteContext) -> ControlResponse | None:
    """
    Edictum 元数据与集合读取区段: types/plugins/sessions 的 GET

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/config/plugins":
        try:
            catalog = await PluginCatalog().snapshot_async()
            items = await RAG_WORKERS.run(_list_plugins_readonly, catalog)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            if "health" in query.get("include", [""])[0].split(","):
                items = await _plugin_health(items)
            return 200, {"plugins": items}
        except WorkerBusyError as e:
            logger.warning(f"[插件目录] 工作队列已满: {e}")
            return 503, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "GET" and ctx.path == "/config/edictum/types":
        try:
            # 走共享服务: flow 类型需要附带节点/端口契约, 编辑器据此渲染节点面板
            return 200, {"types": await RAG_WORKERS.run(lambda: _edictum_config_service().list_types())}
        except WorkerBusyError as e:
            logger.warning(f"[Edictum 类型] 工作队列已满: {e}")
            return 503, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/edictum/flow/validate":
        try:
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            if isinstance(payload, dict) and payload.get("platform_id"):
                from satrap.core.telemetry.api import SourceUnavailable
                try:
                    return await asyncio.wait_for(
                        _action_backend_request("/api/config/edictum/flow/validate", payload), timeout=3
                    )
                except (OSError, TimeoutError, SourceUnavailable):
                    pass  # 后端不可用时仍允许冷校验, 能力未知
            service = _edictum_config_service()
            return 200, await RAG_WORKERS.run(lambda: service.validate_flow(payload))
        except WorkerBusyError as e:
            logger.warning(f"[Edictum 流程校验] 工作队列已满: {e}")
            return 503, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "GET" and ctx.path == "/config/edictum/flow/runtime":
        # 运行状态只存在于后端进程内的活会话, 控制服务代理到后端
        query = urllib.parse.urlsplit(ctx.raw_path).query
        try:
            # 404 是业务结果 (平台未运行/会话未激活), 原样透传, 前端据此显示"会话未运行"
            status, result = await _action_backend_request(
                f"/api/config/edictum/flow/runtime?{query}", pass_through_not_found=True)
            return status, result
        except Exception as error:
            return 503, {"error": f"后端不可用: {error}"}

    if ctx.method == "GET" and ctx.path == "/config/edictum/plugins":
        try:
            catalog = await PluginCatalog().snapshot_async()
            return 200, {"plugins": await RAG_WORKERS.run(catalog.list_payloads)}
        except WorkerBusyError as e:
            logger.warning(f"[Edictum 插件] 工作队列已满: {e}")
            return 503, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "GET" and ctx.path == "/config/edictum/sessions":
        try:
            catalog = await PluginCatalog().snapshot_async()
            configs = await RAG_WORKERS.run(lambda: _edictum_config_service(catalog).list_with_metadata())
            return 200, await _agent_instance_counts(configs, "edictum")
        except WorkerBusyError as e:
            logger.warning(f"[Edictum 配置] 工作队列已满: {e}")
            return 503, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_session_plugin_config(ctx: _RouteContext) -> ControlResponse | None:
    """平台会话覆盖入口, 读写共用配置服务且不激活会话"""
    if ctx.path == "/config/plugin-model-options" and ctx.method == "GET":
        return 200, {"options": model_options(_model_config_service().manager)}
    if ctx.path != "/config/session-plugin-config" or ctx.method not in {"GET", "PUT"}:
        return None
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
        platform_id = query.get("platform_id", [""])[0]
        session_id = query.get("session_id", [""])[0]
        name = query.get("plugin", [""])[0]
        if platform_id not in _configured_platform_ids():
            raise ValueError("平台不存在")
        instances = _session_instance_config_service(platform_id)
        instance = instances.store.get(session_id)
        if instance is None:
            raise ValueError("会话不存在")
        edictum = _edictum_config_service()
        entry = edictum.plugin_catalog.get(name)
        if entry is None:
            raise ValueError("插件不存在")
        named: dict[str, Any] = {}
        plugin_specs: list[Any] = []
        if instance.provider_name == "edictum" and instance.session_type_name:
            definition = edictum.manager.get_config(instance.session_type_name) or {}
            plugin_specs = (instance.session_config or {}).get("plugins", definition.get("plugins", []))
            for item in definition.get("plugins", []):
                if isinstance(item, dict):
                    item = cast(dict[str, Any], item)
                    if item.get("name") == name:
                        named = item.get("config", {})
        models = _model_config_service().manager
        service = PluginSettingsService(instances.storage_layout.platform_db(platform_id), models=models, rag=RagService(instances.storage_layout, models, platform_id, session_id))
        tool_settings: dict[str, Any] = {}
        spec = None
        if name == "friend_manager":
            from satrap.edictum.plugin.spec import parse_plugin_specs
            spec = next((item for item in parse_plugin_specs(plugin_specs, edictum.plugin_catalog) if item.name == name), None)
            if spec is None:
                spec = parse_plugin_specs([{"name": name, "config_version": entry.config_version}], edictum.plugin_catalog)[0]
            named = spec.config
            tool_settings = service.tool_settings(session_id, spec, entry)
        if ctx.method == "PUT":
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            values = payload.get("overrides", {})
            if not isinstance(values, dict):
                raise ValueError("overrides 必须是对象")
            values = cast(dict[str, Any], values)
            validate_model_values(models, entry.config_schema, values)
            await RAG_WORKERS.run(service.save, session_id, name, entry.config_schema, values, expected_revision=payload.get("expected_revision"), named=named,
                                  tool_overrides=payload.get("tool_overrides"), expected_tool_revision=payload.get("expected_tool_revision"))
            if spec is not None:
                tool_settings = service.tool_settings(session_id, spec, entry)
        return 200, {
            "ok": True, **service.get(session_id, name, entry.config_schema, named),
            **tool_settings,
            "model_options": model_options(models), "runtime": {"status": "next_turn"},
        }
    except OverrideConflictError as error:
        return 409, {"error": str(error)}
    except WorkerBusyError as error:
        return 503, {"error": str(error)}
    except (OSError, TypeError, ValueError) as error:
        return 400, {"error": str(error)}


async def _route_rag(ctx: _RouteContext) -> ControlResponse | None:
    """统一 RAG 管理入口, 阻塞索引和模型调用在线程执行"""
    jobs_path = ctx.path.startswith(("/config/rag/jobs", "/config/rag/documents"))
    if not (jobs_path or (ctx.path == "/config/rag" and ctx.method in {"GET", "POST"}) or (ctx.path == "/config/rag/upload" and ctx.method == "POST")):
        return None
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
        platform_id = query.get("platform_id", ["local"])[0]
        session_id = query.get("session_id", [""])[0]
        def scoped_service() -> RagService:
            """在线程中读取配置及存储身份, 不阻塞 Control 事件循环"""
            if platform_id not in {*_configured_platform_ids(), "chat", "local"}:
                raise ValueError("平台不存在")
            layout = _configured_storage_layout()
            if session_id:
                require_stored_session(layout.platform_db(platform_id), session_id)
            return RagService(layout, _model_config_service().manager, platform_id, session_id)

        service = await RAG_WORKERS.run(scoped_service)
        if jobs_path:
            uploading = ctx.path == "/config/rag/jobs/upload" and ctx.method == "POST"
            content = await read_request_body(ctx.reader, ctx.raw_request, max_bytes=DEFAULT_MAX_FILE_SIZE, timeout=DEFAULT_BODY_TIMEOUT, required=True) if uploading else None
            request = await _read_json_body(ctx.reader, ctx.raw_request) if ctx.method == "POST" and not uploading else {}
            if not isinstance(request, dict):
                raise ValueError("请求体必须为对象")
            return await rag_jobs_response(_RAG_JOBS, service, ctx.method, ctx.path.removeprefix("/config/rag"),
                                           {key: values[0] for key, values in query.items()}, request, content)
        if ctx.path.endswith("/upload"):
            service._get(query.get("kb_id", [""])[0])
            content = await read_request_body(ctx.reader, ctx.raw_request, max_bytes=DEFAULT_MAX_FILE_SIZE, timeout=DEFAULT_BODY_TIMEOUT, required=True)
            return 200, await RAG_WORKERS.run(
                rag_upload_document, service, query.get("kb_id", [""])[0],
                query.get("file_name", [""])[0], content, query.get("source", [""])[0],
            )
        payload = {key: values[0] for key, values in query.items()} if ctx.method == "GET" else await _read_json_body(ctx.reader, ctx.raw_request)
        return 200, await RAG_WORKERS.run(rag_admin_request, service, ctx.method, payload)
    except RagJobError as error:
        return error.status, {"error": str(error), "code": error.code}
    except RagOperationError as error:
        return error.status, {"error": str(error), "stage": error.stage}
    except WorkerBusyError as error:
        return 503, {"error": str(error)}
    except (OSError, TypeError, ValueError, asyncio.TimeoutError) as error:
        # asyncio.TimeoutError 兼容 3.10 的 concurrent.futures 系超时 (3.11+ 为内置别名)
        return 400, {"error": str(error)}


async def _route_session_instances(ctx: _RouteContext) -> ControlResponse | None:
    """
    会话实例冷管理区段: 集合 GET/POST, bulk-delete 与前缀单项 DELETE

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/config/session-instances":
        try:
            def collect() -> list[dict[str, Any]]:
                """在线程中读取冷实例与路由, 不初始化领域表"""
                sessions: list[dict[str, Any]] = []
                for platform_id in _configured_platform_ids():
                    sessions.extend(_session_instance_config_service(platform_id, readonly=True).list_instances())
                sessions.sort(key=lambda item: float(item.get("last_used_at") or 0), reverse=True)
                return sessions

            sessions = await RAG_WORKERS.run(collect)
            return 200, {"sessions": sessions}
        except WorkerBusyError as error:
            return 503, {"error": str(error), "code": "worker_busy"}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/session-instances":
        try:
            await asyncio.to_thread(_require_backend_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            raw_params: object = payload.get("params", {})
            if not isinstance(raw_params, dict):
                raise ValueError("params 必须是对象")
            adapter_id = str(payload.get("adapter_id", "")).strip()
            platform_id = str(payload.get("platform_id", "")).strip() or adapter_id or LOCAL_PLATFORM_ID
            if platform_id not in _configured_platform_ids():
                raise ValueError(f"未知平台实例: {platform_id}")
            extra_params = dict(cast(dict[str, Any], raw_params))
            if adapter_id:
                extra_params["adapter_id"] = adapter_id
            created = _session_instance_config_service(platform_id).create_instance(
                str(payload.get("session_provider") or payload.get("provider_name") or SESSION_CLASS_PROVIDER),
                str(payload.get("session_type") or payload.get("class_name") or ""),
                session_id=str(payload.get("session_id", "")).strip() or None,
                llm_name=str(payload.get("llm_name", "")).strip() or None,
                extra_params=extra_params,
            )
            serialized = dataclasses.asdict(created)
            serialized["platform_id"] = platform_id
            serialized["active"] = False
            serialized["runtime"] = {}
            return 200, {"ok": True, "session": serialized}
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/session-instances/bulk-delete":
        try:
            await asyncio.to_thread(_require_backend_stopped)
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            mode = str(payload.get("mode", "selected")).strip()
            platform_ids = _configured_platform_ids()
            targets: dict[str, list[str]] = {}
            if mode == "selected":
                raw_refs: object = payload.get("session_refs", [])
                if not isinstance(raw_refs, list):
                    raise ValueError("session_refs 必须是数组")
                for raw_ref in cast(list[object], raw_refs):
                    if not isinstance(raw_ref, dict):
                        raise ValueError("session_refs 的每一项必须是对象")
                    ref = cast(dict[str, Any], raw_ref)
                    platform_id = str(ref.get("platform_id", "")).strip()
                    session_id = str(ref.get("session_id", "")).strip()
                    if platform_id not in platform_ids:
                        raise ValueError(f"未知平台实例: {platform_id}")
                    if session_id:
                        targets.setdefault(platform_id, []).append(session_id)
                if not any(targets.values()):
                    raise ValueError("至少选择一个会话实例")
            elif mode in {"empty", "single"}:
                targets = {platform_id: [] for platform_id in platform_ids}
            else:
                raise ValueError(f"未知批量删除模式: {mode}")
            deleted_refs: list[dict[str, str]] = []
            for platform_id, session_ids in targets.items():
                deleted = _session_instance_config_service(platform_id).delete_by_mode(
                    mode,
                    session_ids,
                )
                deleted_refs.extend(
                    {"platform_id": platform_id, "session_id": session_id}
                    for session_id in deleted
                )
            return 200, {
                "ok": True,
                "deleted_count": len(deleted_refs),
                "deleted_ids": [item["session_id"] for item in deleted_refs],
                "deleted_refs": deleted_refs,
            }
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.path.startswith("/config/session-instances/"):
        session_id = urllib.parse.unquote(ctx.path.removeprefix("/config/session-instances/")).strip()
        try:
            if ctx.method != "DELETE":
                return 404, {"error": f"not found: {ctx.method} {ctx.path}"}
            if not session_id:
                return 400, {"error": "session_id 不能为空"}
            await asyncio.to_thread(_require_backend_stopped)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            platform_id = str(query.get("platform_id", [""])[0]).strip()
            if platform_id not in _configured_platform_ids():
                raise ValueError(f"未知平台实例: {platform_id}")
            deleted = _session_instance_config_service(platform_id).delete_instances([session_id])
            if deleted:
                return 200, {
                    "ok": True,
                    "deleted_count": 1,
                    "deleted_ids": deleted,
                    "deleted_refs": [{"platform_id": platform_id, "session_id": session_id}],
                }
            return 404, {"error": "会话实例不存在"}
        except RuntimeError as e:
            return 409, {"error": str(e)}
        except (OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_edictum_mutations(ctx: _RouteContext) -> ControlResponse | None:
    """
    Edictum 变更与详情区段: 集合 POST 与前缀 GET/PATCH/动作 POST/DELETE

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "POST" and ctx.path == "/config/edictum/sessions":
        try:
            created = _edictum_config_service().create(
                await _read_json_body(ctx.reader, ctx.raw_request)
            )
            return 200, {"ok": True, "config": created, "revision": config_revision(created)}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.path.startswith("/config/edictum/sessions/"):
        suffix = ctx.path.removeprefix("/config/edictum/sessions/")
        action = ""
        if suffix.endswith("/enable"):
            suffix = suffix.removesuffix("/enable")
            action = "enable"
        elif suffix.endswith("/disable"):
            suffix = suffix.removesuffix("/disable")
            action = "disable"
        name = urllib.parse.unquote(suffix)
        try:
            service = _edictum_config_service()
            if ctx.method == "GET" and not action:
                config_entry = service.get(name)
                if config_entry is None:
                    return 404, {"error": "not found"}
                return 200, {**config_entry, "revision": config_revision(config_entry)}
            if ctx.method == "PATCH" and not action:
                payload, expected_revision = split_expected_revision(
                    await _read_json_body(ctx.reader, ctx.raw_request))
                previous = service.get(name)
                try:
                    final_name, updated = service.update(name, payload, expected_revision=expected_revision)
                except ConfigRevisionConflict as e:
                    current = service.get(name)
                    return 409, {
                        "error": str(e), "code": "config_revision_conflict",
                        "revision": config_revision(current) if current is not None else None,
                    }
                migrated_refs: list[dict[str, str]] = []
                if final_name != name:
                    try:
                        migrated_refs = _rename_edictum_config_references(
                            name,
                            final_name,
                        )
                    except Exception:
                        if previous is not None:
                            service.update(final_name, {**previous, "name": name})
                        raise
                return 200, {
                    "ok": True,
                    "name": final_name,
                    "config": updated,
                    "revision": config_revision(updated),
                    "migrated_refs": migrated_refs,
                }
            if ctx.method == "POST" and action:
                updated = service.set_enabled(name, action == "enable")
                return 200, {"ok": True, "config": updated, "revision": config_revision(updated)}
            if ctx.method == "DELETE" and not action:
                references = _edictum_config_references(name)
                if references:
                    return 409, {
                        "error": f"Edictum 配置仍被 {len(references)} 个会话实例引用",
                        "references": references,
                    }
                if service.delete(name):
                    return 200, {"ok": True}
                return 404, {"error": "not found"}
            return 404, {"error": f"not found: {ctx.method} {ctx.path}"}
        except ConfigInUseError as e:
            return 409, {"ok": False, "error": str(e), "code": "config_in_use", "references": e.references}
        except ConfigReferenceScanError as e:
            return 503, {"ok": False, "error": str(e), "code": "agent_reference_scan_failed", "reason": e.reason}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_session_class_collection_post(ctx: _RouteContext) -> ControlResponse | None:
    """
    会话类集合创建区段: POST /config/session-classes

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "POST" and ctx.path == "/config/session-classes":
        try:
            created = _session_class_config_service().create(
                await _read_json_body(ctx.reader, ctx.raw_request)
            )
            return 200, {"ok": True, "config": created}
        except SessionClassConfigUnavailable as e:
            return 409, {"ok": False, "error": str(e), "code": "session_class_config_unavailable"}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_discovery(ctx: _RouteContext) -> ControlResponse | None:
    """
    会话类发现区段: GET /config/session/discovery 与 POST 扫描目录创建

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.method == "GET" and ctx.path == "/config/session/discovery":
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(ctx.raw_path).query)
            requested_paths = [item for item in query.get("path", []) if item.strip()]
            configured_paths = _configured_session_scan_paths()
            if any(item not in configured_paths for item in requested_paths):
                raise ValueError("只能扫描配置中的 Session 目录")
            scan_paths = requested_paths or configured_paths
            resolved_configured_paths = _resolve_session_scan_paths(configured_paths)
            resolved_scan_paths = _resolve_session_scan_paths(scan_paths)
            results = [
                item.to_dict()
                for item in SessionClassDiscoveryService(
                    resolved_configured_paths
                ).discover(resolved_scan_paths)
            ]
            return 200, {"paths": configured_paths, "results": results}
        except (ImportError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    if ctx.method == "POST" and ctx.path == "/config/session/discovery/directories":
        try:
            payload = await _read_json_body(ctx.reader, ctx.raw_request)
            requested_path = str(payload.get("path", "")).strip()
            configured_paths = _configured_session_scan_paths()
            if requested_path and requested_path not in configured_paths:
                raise ValueError("只能创建配置中的 Session 扫描目录")
            target_paths = [requested_path] if requested_path else configured_paths
            target = create_default_session_dir(_resolve_session_scan_paths(target_paths))
            return 200, {"ok": True, "path": str(target)}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _route_session_class_details(ctx: _RouteContext) -> ControlResponse | None:
    """
    会话类详情区段: /config/session-classes/ 前缀的 GET/PATCH/动作 POST/DELETE

    参数:
    - ctx: 路由处理器上下文

    返回:
    - ControlResponse | None: 路径不属于本区段时返回 None
    """
    if ctx.path.startswith("/config/session-classes/"):
        suffix = ctx.path.removeprefix("/config/session-classes/")
        action = ""
        if suffix.endswith("/enable"):
            suffix = suffix.removesuffix("/enable")
            action = "enable"
        elif suffix.endswith("/disable"):
            suffix = suffix.removesuffix("/disable")
            action = "disable"
        name = urllib.parse.unquote(suffix)
        try:
            service = _session_class_config_service()
            if ctx.method == "GET" and not action:
                config_entry = service.get(name)
                if config_entry is None:
                    return 404, {"error": "not found"}
                return 200, config_entry
            if ctx.method == "PATCH" and not action:
                updated = service.update(name, await _read_json_body(ctx.reader, ctx.raw_request))
                return 200, {"ok": True, "config": updated}
            if ctx.method == "POST" and action:
                updated = service.set_enabled(name, action == "enable")
                return 200, {"ok": True, "config": updated}
            if ctx.method == "DELETE" and not action:
                if service.delete(name):
                    return 200, {"ok": True}
                return 404, {"error": "not found"}
            return 404, {"error": f"not found: {ctx.method} {ctx.path}"}
        except ConfigInUseError as e:
            return 409, {"ok": False, "error": str(e), "code": "config_in_use", "references": e.references}
        except ConfigReferenceScanError as e:
            return 503, {"ok": False, "error": str(e), "code": "agent_reference_scan_failed", "reason": e.reason}
        except SessionClassConfigUnavailable as e:
            return 409, {"ok": False, "error": str(e), "code": "session_class_config_unavailable"}
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            return 400, {"error": str(e)}

    return None


async def _handle_request(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """
    处理 HTTP 请求

    参数:
    - reader: 流读取器
    - writer: 流写入器
    """
    global _CONTROL_ACTIVE_CONNECTIONS
    origin: str | None = None

    if _CONTROL_ACTIVE_CONNECTIONS >= CONTROL_MAX_CONNECTIONS:
        await _send_control_json(writer, 503, {"error": "service unavailable"})
        writer.close()
        return

    _CONTROL_ACTIVE_CONNECTIONS += 1
    try:
        for request_index in range(KEEPALIVE_MAX_REQUESTS):
            timeout = DEFAULT_HEADER_TIMEOUT if request_index == 0 else KEEPALIVE_IDLE_TIMEOUT
            try:
                raw_request = await read_request_headers(
                    reader,
                    max_bytes=MAX_HEADER_BYTES,
                    timeout=timeout,
                )
            except HTTPRequestError as error:
                if request_index > 0 and error.status in (400, 408) and error.message in (
                    "incomplete request headers",
                    "request header timeout",
                ):
                    break
                raise
            first_line = raw_request.split(b"\r\n")[0].decode()
            parts = first_line.split(" ")
            method = parts[0]
            raw_path = parts[1] if len(parts) > 1 else "/"
            http_version = parts[2].upper() if len(parts) > 2 else "HTTP/1.0"
            path = urllib.parse.urlsplit(raw_path).path
            headers = _request_headers(raw_request)
            origin = headers.get("origin")

            if not _CONTROL_AUTH.origin_allowed(origin):
                await _send_control_json(writer, 403, {"error": "origin not allowed"}, request_headers=headers)
                break

            keep_alive = (request_index + 1 < KEEPALIVE_MAX_REQUESTS) and should_keep_alive(http_version, headers)

            if method == "OPTIONS":
                response = "HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n"
                response += (
                    f"Connection: keep-alive\r\nKeep-Alive: timeout={int(KEEPALIVE_IDLE_TIMEOUT)}, max={KEEPALIVE_MAX_REQUESTS}\r\n"
                    if keep_alive
                    else "Connection: close\r\n"
                )
                response_headers = {**CORS_HEADERS, **_CONTROL_AUTH.cors_headers(origin)}
                for k, v in response_headers.items():
                    response += f"{k}: {v}\r\n"
                response += "\r\n"
                writer.write(response.encode())
                await writer.drain()
                if not keep_alive:
                    break
                continue
            # CORS 预检

            if method == "POST" and path == "/auth/session":
                has_unread_body = bool(parse_content_length(raw_request))
                effective_keep_alive = keep_alive and not has_unread_body
                peer: tuple[object, ...] | None = writer.get_extra_info("peername")
                peer_host = str(peer[0]) if isinstance(peer, tuple) and peer else ""
                restored = await asyncio.to_thread(_CONTROL_AUTH.restore_session, peer_host, origin, headers, writer.get_extra_info('ssl_object') is not None)
                if restored is None:
                    await _send_control_json(
                        writer, 401, {"error": "unauthorized"}, origin,
                        request_headers=headers, keep_alive=effective_keep_alive,
                    )
                    if not effective_keep_alive:
                        break
                    continue
                await _send_control_json(
                    writer,
                    200,
                    {"ok": True},
                    origin,
                    restored,
                    request_headers=headers,
                    keep_alive=effective_keep_alive,
                )
                if not effective_keep_alive:
                    break
                continue

            if method == "POST" and path == "/auth/logout":
                has_unread_body = bool(parse_content_length(raw_request))
                effective_keep_alive = keep_alive and not has_unread_body
                await asyncio.to_thread(_CONTROL_AUTH.revoke_cookie, headers)
                await _send_control_json(
                    writer,
                    200,
                    {"ok": True},
                    origin,
                    {"Set-Cookie": _CONTROL_AUTH.expired_session_cookie()},
                    request_headers=headers,
                    keep_alive=effective_keep_alive,
                )
                if not effective_keep_alive:
                    break
                continue

            if method == "GET" and path == "/auth/password/status":
                from satrap.core.auth_password import dashboard_password_hash
                try:
                    required = await asyncio.to_thread(dashboard_password_hash) is not None
                except ValueError as error:
                    await _send_control_json(writer, 500, {"error": str(error)}, origin, request_headers=headers)
                    break
                await _send_control_json(
                    writer, 200, {"password_required": required}, origin,
                    request_headers=headers, keep_alive=keep_alive,
                )
                if not keep_alive:
                    break
                continue

            if method == "POST" and path == "/auth/password/login":
                from satrap.core.auth_password import dashboard_password_hash, verify_dashboard_password
                login_peer = writer.get_extra_info("peername")
                login_host = str(login_peer[0]) if isinstance(login_peer, tuple) and login_peer else ""
                now = time.monotonic()
                failures = [stamp for stamp in _PASSWORD_LOGIN_FAILURES.get(login_host, []) if now - stamp < 60]
                if len(failures) >= 5:
                    await _send_control_json(writer, 429, {"error": "尝试过于频繁, 请稍后重试"}, origin, request_headers=headers)
                    break
                try:
                    login_payload = await _read_json_body(reader, raw_request)
                except (HTTPRequestError, json.JSONDecodeError, ValueError):
                    await _send_control_json(writer, 400, {"error": "请求格式无效"}, origin, request_headers=headers)
                    break
                try:
                    stored = await asyncio.to_thread(dashboard_password_hash)
                except ValueError as error:
                    await _send_control_json(writer, 500, {"error": str(error)}, origin, request_headers=headers)
                    break
                if stored is not None and not await asyncio.to_thread(verify_dashboard_password, stored, login_payload.get("password")):
                    failures.append(now)
                    _PASSWORD_LOGIN_FAILURES[login_host] = failures
                    await _send_control_json(writer, 401, {"error": "unauthorized"}, origin, request_headers=headers)
                    break
                _PASSWORD_LOGIN_FAILURES.pop(login_host, None)
                try:
                    cookie = await asyncio.to_thread(_CONTROL_AUTH.session_cookie, stored is not None and login_payload.get('remember') is True, _CONTROL_AUTH.cookie_secure(origin, writer.get_extra_info('ssl_object') is not None))
                except RuntimeError as error:
                    await _send_control_json(writer, 503, {'error': str(error)}, origin, request_headers=headers)
                    break
                await _send_control_json(
                    writer,
                    200,
                    {"ok": True},
                    origin,
                    {"Set-Cookie": cookie},
                    request_headers=headers,
                    keep_alive=keep_alive,
                )
                if not keep_alive:
                    break
                continue

            if method == "PUT" and path == "/auth/password":
                has_unread_body = bool(parse_content_length(raw_request))
                if not await asyncio.to_thread(_CONTROL_AUTH.authorized, headers):
                    await _send_control_json(
                        writer, 401, {"error": "unauthorized"}, origin,
                        request_headers=headers, keep_alive=keep_alive and not has_unread_body,
                    )
                    if not (keep_alive and not has_unread_body):
                        break
                    continue
                from satrap.core.auth_password import dashboard_password_hash, update_dashboard_password, verify_dashboard_password
                try:
                    password_payload = await _read_json_body(reader, raw_request)
                except (HTTPRequestError, json.JSONDecodeError, ValueError):
                    await _send_control_json(writer, 400, {"error": "请求格式无效"}, origin, request_headers=headers)
                    break
                if set(password_payload) != {"new_password", "current_password"}:
                    await _send_control_json(writer, 400, {"error": "参数必须是 current_password 与 new_password"}, origin, request_headers=headers)
                    break
                try:
                    stored = await asyncio.to_thread(dashboard_password_hash)
                except ValueError as error:
                    await _send_control_json(writer, 500, {"error": str(error)}, origin, request_headers=headers)
                    break
                if stored is not None and not await asyncio.to_thread(verify_dashboard_password, stored, password_payload.get("current_password")):
                    await _send_control_json(writer, 403, {"error": "当前密码不正确"}, origin, request_headers=headers)
                    break
                new_password = password_payload.get("new_password")
                try:
                    hashed = await asyncio.to_thread(update_dashboard_password, new_password if isinstance(new_password, str) else None)
                except (OSError, ValueError) as error:
                    await _send_control_json(writer, 400, {"error": str(error)}, origin, request_headers=headers)
                    break
                await _send_control_json(
                    writer, 200, {"ok": True, "password_required": hashed is not None}, origin,
                    request_headers=headers, keep_alive=keep_alive,
                )
                if not keep_alive:
                    break
                continue

            if method == "GET" and not _is_control_api_path(path) and path != "/ui-config.json" and await CONTROL_STATIC_UI.serve(
                writer,
                raw_path,
                headers,
            ):
                await writer.drain()
                break

            if _is_control_api_path(path) and not await asyncio.to_thread(_CONTROL_AUTH.authorized, headers):
                has_unread_body = bool(parse_content_length(raw_request))
                effective_keep_alive = keep_alive and not has_unread_body
                await _send_control_json(
                    writer, 401, {"error": "unauthorized"}, origin,
                    request_headers=headers, keep_alive=effective_keep_alive,
                )
                if not effective_keep_alive:
                    break
                continue

            from satrap.core.log.debug.api import stream_debug_export
            if await stream_debug_export(writer, method, raw_path, headers, _CONTROL_AUTH, "control"):
                break

            status = 200
            body: Mapping[str, object] = {}

            if method == "POST" and path == "/shutdown":
                body = {"ok": True, "message": "控制服务即将停止"}

                response_body = json.dumps(body).encode()
                # 发送响应后再停止
                response = f"HTTP/1.1 {status} OK\r\n"
                response += "Content-Type: application/json\r\n"
                response += f"Content-Length: {len(response_body)}\r\n"
                response_headers = {**CORS_HEADERS, **_CONTROL_AUTH.cors_headers(origin)}
                for k, v in response_headers.items():
                    response += f"{k}: {v}\r\n"
                response += "\r\n"

                writer.write(response.encode() + response_body)
                await writer.drain()
                writer.close()

                asyncio.get_event_loop().call_later(0.5, lambda: os._exit(0))
                # 延迟停止
                return

            route_context = _RouteContext(method, path, raw_path, reader, raw_request)
            for route_handler in (
                _route_ui_config_status,
                _route_chat_history,
                _route_lifecycle,
                _route_telemetry,
                _route_platform_actions,
                _route_logging,
                _route_administrator_settings,
                _route_config_document,
                _route_group_directory,
                _route_models,
                _route_wake_dry_run,
                _route_session_class_collection_get,
                _route_storage,
                _route_validation_maintenance,
                _route_conversation_users,
                _route_platform_archive,
                _route_group_chat_content,
                _route_memories,
                _route_reminders,
                _route_group_chat_media,
                _route_skills,
                _route_conversation_data,
                _route_stored_messages,
                _route_plugin_install,
                _route_plugin_application,
                _route_platform_execution,
                _route_plugin_config,
                _route_plugin_execution,
                _route_plugin_usages,
                _route_edictum_metadata,
                _route_session_instances,
                _route_session_plugin_config,
                _route_rag,
                _route_edictum_mutations,
                _route_session_class_collection_post,
                _route_discovery,
                _route_session_class_details,
            ):
                route_response = await route_handler(route_context)
                if route_response is not None:
                    status, body = route_response
                    break
            else:
                status = 404
                body = {"error": "not found"}

            # 仅在路由处理完后仍不确定是否读完 body 时, 对报错/非读取路由保守关闭?
            # 实际上只有未消费 body 的 POST/PUT/PATCH 返回了错误才可能残留 body,
            # 对所有 2xx 或 GET 均安全复用; 非 GET 且 status >= 400 且带 Content-Length 时关闭连接
            has_body = bool(parse_content_length(raw_request))
            effective_keep_alive = keep_alive and not (has_body and status >= 400 and method not in {"GET", "HEAD"})
            await _send_control_json(
                writer, status, body, origin,
                request_headers=headers, keep_alive=effective_keep_alive,
            )
            if not effective_keep_alive:
                break

    except HTTPRequestError as error:
        await _send_control_json(writer, error.status, {"error": error.message}, origin)
    except Exception as error:
        logger.error(f"[ControlServer] 未处理异常: {type(error).__name__}: {error}")
        await _send_control_json(writer, 500, {"error": "internal server error"}, origin)
    finally:
        _CONTROL_ACTIVE_CONNECTIONS -= 1
        writer.close()


async def run_server(host: str = "127.0.0.1", port: int = 19871):
    """
    运行控制服务

    参数:
    - host: 主机
    - port: 端口
    """
    global _CONTROL_AUTH, _PLUGIN_APPLICATIONS, _CONTROL_RUNTIME
    _CONTROL_RUNTIME = ServiceRuntime("control")
    _CONTROL_AUTH = ServerAuth.create(host, port, session_namespace="control")

    # 检查单实例
    if not await asyncio.to_thread(_check_single_instance):
        print("Control server is already running")
        sys.exit(1)
    _PLUGIN_APPLICATIONS = ApplicationOperations()

    await asyncio.to_thread(_write_pid_file, CONTROL_PID_FILE, os.getpid())
    # 写入 PID 文件

    atexit.register(_cleanup_control)
    # 注册退出清理

    if sys.platform != "win32":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    # 注册信号处理

    server = await asyncio.start_server(
        _handle_request,
        host,
        port,
        limit=MAX_HEADER_BYTES + 4,
    )
    from satrap.core.telemetry.capture import start_service_capture

    global _RAG_JOBS
    try:
        job_layout = await asyncio.to_thread(_configured_storage_layout)
        _RAG_JOBS = RagJobManager(job_layout, "control", _CONTROL_RUNTIME.runtime_id, lambda: _model_config_service().manager)
        await _RAG_JOBS.start([*await asyncio.to_thread(_configured_platform_ids), "chat", "local"])
    except (OSError, ValueError, sqlite3.DatabaseError) as error:
        _RAG_JOBS = None
        logger.warning(f"[RAG 任务] 启动未就绪, Control 继续提供服务: {type(error).__name__}")
    telemetry_writer = None
    try:
        telemetry_writer = await start_service_capture("control", _CONTROL_RUNTIME, await asyncio.to_thread(_configured_storage_layout))
    except (OSError, ValueError) as error:
        logger.warning(f"[统计] 当前配置无法绑定采集目录: {type(error).__name__}")
    maintenance_runner: MaintenanceRunner | None = None
    try:
        maintenance_layout = await asyncio.to_thread(_configured_storage_layout)
        maintenance_runner = MaintenanceRunner(maintenance_layout, layout_is_current=lambda: _configured_storage_layout().root == maintenance_layout.root)
        if not await maintenance_runner.start():
            await maintenance_runner.close()
            maintenance_runner = None
            logger.warning("[回收区] 该数据根已有维护任务, 当前进程不重复启动")
    except (OSError, ValueError) as error:
        maintenance_runner = None
        logger.warning(f"[回收区] 自动维护未就绪: {type(error).__name__}")
    print(f"Backend control server running at http://{host}:{port}")
    print("Endpoints:")
    print("  GET  /status   - Get backend status")
    print("  POST /start    - Start backend")
    print("  POST /stop     - Stop backend")
    print("  POST /restart  - Restart backend")
    print("  POST /shutdown - Stop control server and backend")
    print("  GET  /config   - Read config file")
    print("  PUT  /config   - Save config file")
    print("  POST /config/default - Create default config file")
    print("  POST /config/validate - Validate config file")
    print("  GET/POST/PUT/DELETE /config/platforms - Manage platform config")
    print("  GET/POST/PATCH/DELETE /config/models - Manage model config")
    print("  GET/POST/PATCH/DELETE /config/session-classes - Manage session class config")
    print("  GET  /config/session/discovery - Discover session classes")
    print("  POST /config/session/discovery/directories - Create session scan directory")

    server_loop = asyncio.get_running_loop()
    _MANAGED_HTTP_LOOPS.add(server_loop)
    try:
        async with server:
            await server.serve_forever()
    finally:
        _MANAGED_HTTP_LOOPS.discard(server_loop)
        pooled_session = _INTERNAL_HTTP_SESSIONS.pop(server_loop, None)
        if pooled_session is not None and not pooled_session.closed:
            await pooled_session.close()
        try:
            if maintenance_runner is not None:
                await maintenance_runner.close()
        finally:
            try:
                if _RAG_JOBS is not None:
                    await _RAG_JOBS.close()
                    _RAG_JOBS = None
            finally:
                if telemetry_writer is not None:
                    await asyncio.to_thread(telemetry_writer.close)


def main():
    """入口函数"""
    logger.set_service("control")
    parser = argparse.ArgumentParser(description="Backend Control Server")
    parser.add_argument("--host", default="127.0.0.1", help="Listen host")
    parser.add_argument("--port", type=int, default=19871, help="Listen port")
    args = parser.parse_args()

    try:
        asyncio.run(run_server(args.host, args.port))
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        _cleanup_control()


if __name__ == "__main__":
    main()
