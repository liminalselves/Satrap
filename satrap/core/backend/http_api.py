"""
后端内嵌 HTTP + WebSocket 服务器 (管理 API 与前端静态托管)

基于共享基类 satrap.core.utils.minihttp.MiniHTTPServer, 只保留本服务特有逻辑:
- /api/* 管理路由: health / config / session-classes / edictum / models / users / checkpoint / shutdown
- /ws/logs, /ws/status WebSocket 推送
- 静态文件 / SPA 入口 (satrap-ui/dist, 生产模式托管前端构建产物)
"""
from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlsplit
import dataclasses
import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
import json
import traceback
import time

import re

from satrap.core.pipeline.request_diagnostics import DIAGNOSTIC_STAGES, parse_stages
from satrap.core.config.conversation_runtime import manage_platform_data
from satrap.core.config.conversation_data import ConversationDataConflict
from satrap.core.config.session_routes import read_session_routes
from satrap.core.config.group_store import GroupConfigConflict, GroupLegacyConflict
from satrap.core.config.session_class_service import SessionClassConfigService
from satrap.core.framework.session_discovery import SessionClassDiscoveryService, create_default_session_dir
from satrap.core.type.session_provider import SESSION_CLASS_PROVIDER
from satrap.core.framework.BackGroundManager import ConfigInUseError, ConfigReferenceScanError
from satrap.core.framework.SessionClassManager import SessionClassConfigUnavailable
from satrap.core.config.edictum_service import EdictumConfigService, config_revision, split_expected_revision
from satrap.core.config.model_service import ModelConfigService
from satrap.core.backend.static_ui import DEFAULT_STATIC_DIR, SPAStaticService
from satrap.core.backend.ui_config import build_ui_config
from satrap.core.utils.minihttp import MiniHTTPServer
from satrap.core.utils.async_worker import RAG_WORKERS, WorkerBusyError
from satrap.core.utils.application_progress import ApplicationProgressError
from satrap.core.log.stream import standard_log_stream
from satrap.core.storage import CHAT_PLATFORM_ID, LOCAL_PLATFORM_ID, StorageMaintenanceService
from satrap.api import checkpoint as checkpoint_api
from satrap.api import user as user_api

from satrap.core.log import logger

if TYPE_CHECKING:
    from satrap.core.backend.BackendManager import BackendManager
    from satrap.core.framework.SessionManager import SessionManager
    from satrap.core.framework.UserManager import UserManager

STATIC_DIR = DEFAULT_STATIC_DIR
# 静态文件目录 - 前端构建产物

RouteResponse = tuple[int, Mapping[str, Any]]
# 管理 API 响应: (状态码, JSON 体)

from satrap.core.group_chat.reminders import ReminderError
from satrap.core.type.group_chat import GroupChatError


def _parse_json_object(body: bytes) -> dict[str, Any]:
    """
    将请求体解析为 JSON 对象

    参数:
    - body: 请求体

    返回:
    - dict[str, Any]: JSON 对象
    """
    payload: object = json.loads(body or b"{}")
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return dict(cast(dict[str, Any], payload))


def _platform_runtimes(backend: BackendManager) -> dict[str, tuple[SessionManager, UserManager]]:
    """
    获取后端的平台运行时映射

    参数:
    - backend: 后端实例

    返回:
    - dict[str, tuple[SessionManager, UserManager]]: 平台 ID 到会话和用户管理器的映射
    """
    getter = getattr(backend, "list_platform_runtimes", None)
    if callable(getter):
        runtimes = cast("dict[str, tuple[SessionManager, UserManager]]", getter())
        return {
            platform_id: runtime
            for platform_id, runtime in runtimes.items()
            if platform_id != CHAT_PLATFORM_ID
        }
    session_manager = getattr(backend, "session_manager", None)
    user_manager = getattr(backend, "user_manager", None)
    if session_manager is None:
        return {}
    return cast("dict[str, tuple[SessionManager, UserManager]]", {LOCAL_PLATFORM_ID: (session_manager, user_manager)})


def _platform_db_path(backend: BackendManager, platform_id: str) -> str:
    """
    返回指定平台实例的数据库路径

    参数:
    - backend: 后端实例
    - platform_id: 平台实例 ID

    返回:
    - str: 平台数据库路径
    """
    getter = getattr(backend, "platform_db_path", None)
    if callable(getter):
        return str(getter(platform_id))
    return str(backend.checkpoint_db_path)


_WAKE_INPUT_REASONS = frozenset({
    "invalid_request_id", "invalid_prompt", "invalid_message_id_or_conflicting_prompt",
    "explicit_group_and_route_user_required",
})
"""属于请求参数错误的手动唤醒拒绝原因, 返回 400 而非冲突类 409"""


def _wake_status_code(result: Mapping[str, Any]) -> int:
    """
    把手动唤醒结果映射为 HTTP 状态码

    参数:
    - result: BackendManager.wake_platform 的返回

    返回:
    - int: 参数错误 400, 其他拒绝 409, 接受与重复 200
    """
    if result.get("status") != "rejected":
        return 200
    return 400 if result.get("reason") in _WAKE_INPUT_REASONS else 409


class BackendHTTPServer(MiniHTTPServer):
    """
    内嵌 HTTP 服务器, 提供管理 API

    基于共享基类 (asyncio.start_server, 零外部依赖)
    默认监听 127.0.0.1:19870, 仅接受本地连接
    """

    def __init__(
        self,
        backend: BackendManager,
        host: str = "127.0.0.1",
        port: int = 19870,
        *,
        static_dir: str | Path | None = None,
    ):
        """
        初始化 BackendHTTPServer

        参数:
        - backend: 后端实例
        - host: 监听地址
        - port: 监听端口
        - static_dir: 前端静态文件目录
        """
        super().__init__(
            host=host,
            port=port,
            log_errors=True,
            session_namespace="backend",
        )
        self.backend = backend
        self._static_ui = SPAStaticService(
            static_dir or STATIC_DIR,
            excluded_prefixes=("/api/", "/ui-config.json"),
        )

    # ---------- 静态文件服务 ----------

    async def _serve_static(
        self,
        writer: asyncio.StreamWriter,
        path: str,
        request_headers: dict[str, str] | None = None,
    ) -> bool:
        """
        服务静态文件或 SPA 入口 (仅非 API 路径)

        参数:
        - writer: 流写入器
        - path: 路径
        - request_headers: 小写键名的 HTTP 请求头

        返回:
        - bool: 服务静态文件或 SPA 入口 (仅非 API 路径)
        """
        return await self._static_ui.serve(writer, path, request_headers)

    # ---------- WebSocket 端点分发 ----------

    async def _ws_dispatch(
        self, path: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """
        按路径分发到对应的 WebSocket 处理器

        参数:
        - path: 路径
        - reader: 流读取器
        - writer: 流写入器
        """
        parsed_path = urlsplit(path)
        if parsed_path.path == "/ws/logs":
            query = parse_qs(parsed_path.query)
            try:
                history_lines = int(query.get("lines", ["100"])[0])
            except ValueError:
                history_lines = 100
            await self._ws_log_handler(reader, writer, max(50, min(history_lines, 500)))
        elif parsed_path.path == "/ws/status":
            await self._ws_status_handler(reader, writer)
        else:
            await self._ws_close(writer, 1008, "unknown endpoint")

    async def _ws_log_handler(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        history_lines: int = 100,
    ):
        """
        WebSocket 日志推送处理器

        参数:
        - reader: 流读取器
        - writer: 流写入器
        - history_lines: 首次连接时推送的历史行数
        """
        subscription = standard_log_stream.subscribe(history_limit=history_lines)
        try:
            for entry in subscription.history:
                await self._ws_send(writer, {
                    "type": "log",
                    "data": {"content": entry.content, "level": entry.level},
                })
            # 发送指定条数的标准日志历史

            while not reader.at_eof():
                try:
                    entry = await asyncio.wait_for(subscription.queue.get(), timeout=1)
                except asyncio.TimeoutError:
                    # 3.10 中 wait_for 抛 asyncio.TimeoutError 而非内置 TimeoutError
                    continue
                await self._ws_send(writer, {
                    "type": "log",
                    "data": {"content": entry.content, "level": entry.level},
                })
        except asyncio.CancelledError:
            pass
        except Exception as e:
            try:
                await self._ws_send(writer, {"type": "error", "message": str(e)})
            except Exception:
                pass
        finally:
            standard_log_stream.unsubscribe(subscription.subscription_id)

    async def _ws_status_handler(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """
        WebSocket 状态推送处理器

        参数:
        - reader: 流读取器
        - writer: 流写入器
        """
        last_status = None

        try:
            while True:
                if reader.at_eof():
                    break
                # 检查客户端是否关闭连接

                health = await self.backend.health()
                # 获取当前状态
                current_status = {
                    "running": health.get("running", False),
                    "adapters": health.get("adapters", {}),
                }

                if current_status != last_status:
                    await self._ws_send(writer, {
                        "type": "status",
                        "data": current_status
                    })
                    last_status = current_status
                # 状态变化时推送

                await asyncio.sleep(2)   # 2秒轮询间隔

        except asyncio.CancelledError:
            pass
        except Exception as e:
            try:
                await self._ws_send(writer, {"type": "error", "message": str(e)})
            except Exception:
                pass

    # ---------- API 路由 ----------

    async def _route(
        self,
        method: str,
        path: str,
        body: bytes,
    ) -> RouteResponse:
        """
        路由分发到 BackendManager 对应方法

        按源码区段顺序依次尝试各资源处理器, 处理器返回 None 表示路径不属于该区段

        参数:
        - method: HTTP 方法
        - path: 路径
        - body: 请求体

        返回:
        - tuple[int, dict[str, Any]]: 路由分发到 BackendManager 对应方法
        """
        operation_status = self.application_status(method, path)
        if operation_status is not None:
            return operation_status
        if path.startswith("/api/stats/") or path.split("?", 1)[0] == "/api/activity/local":
            from satrap.core.telemetry.api import telemetry_response

            stats = await telemetry_response(method, path, "backend", self.backend._storage)
            if stats is not None:
                return stats
        for handler in (
            self._route_administrators,
            self._route_ui_health_reload,
            self._route_platform_connection,
            self._route_unified_actions,
            self._route_platform_actions,
            self._route_friends,
            self._route_account_requests,
            self._route_reminders,
            self._route_groups,
            self._route_edictum_runtime_plugins,
            self._route_storage,
            self._route_skills,
            self._route_shutdown,
            self._route_session_class_collection,
            self._route_edictum_config,
            self._route_discovery,
            self._route_session_instances,
            self._route_session_class_items,
            self._route_models,
            self._route_user,
            self._route_conversation_data,
            self._route_checkpoint,
        ):
            response = await handler(method, path, body)
            if response is not None:
                return response
        return 404, {"error": f"unknown route: {method} {path}"}

    async def _route_administrators(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        读取或应用已保存的管理员配置, 沿用服务管理 API 鉴权

        参数:
        - method: HTTP 方法
        - path: 精确接口路径
        - body: 仅可携带已保存区段修订

        返回:
        - 运行修订, 非法请求 400, 保存版本冲突 409, 无关路径 None
        """
        from satrap.core.config.document import ConfigRevisionConflict

        if method == "GET" and path == "/api/administrators/status":
            return 200, self.backend.administrator_runtime_status()
        if method != "POST" or path != "/api/administrators/apply":
            return None
        try:
            payload = _parse_json_object(body)
            if set(payload) != {"section_revision"}:
                raise ValueError("应用接口只接受 section_revision, 不接受管理员配置正文")
            result = await asyncio.to_thread(self.backend.apply_saved_administrator_groups, payload["section_revision"])
            return 200, result
        except ConfigRevisionConflict as error:
            logger.warning(f"[管理员设置] 运行应用冲突: {error}")
            return 409, {"ok": False, "code": "config_revision_conflict", "error": str(error)}
        except (ValueError, OSError) as error:
            logger.warning(f"[管理员设置] 运行应用失败: {error}")
            return 400, {"ok": False, "error": str(error)}
        except Exception:
            logger.error(f"[管理员设置] 运行应用异常: {traceback.format_exc()}")
            return 500, {"ok": False, "error": "管理员配置应用失败, 请查看后端日志"}

    async def _route_platform_connection(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        分发平台只读通信探测请求

        参数:
        - method: HTTP 请求方法
        - path: 请求路径
        - body: 请求正文, 此端点不接收凭据或目标地址

        返回:
        - RouteResponse | None: 通信结果, 不匹配时返回 None
        """
        parts = urlsplit(path).path.split("/")
        if method != "POST" or len(parts) != 5 or parts[:3] != ["", "api", "platforms"] or parts[4] != "connection-test":
            return None
        result = await self.backend.check_platform_connection(unquote(parts[3]))
        return 200, dataclasses.asdict(result)

    async def _route_reminders(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        已认证后台的人工提醒操作, 创建和恢复重新核验当前平台

        参数:
        - method: HTTP 方法
        - path: 路径和完整群身份查询参数
        - body: 创建或动作参数

        返回:
        - 实际任务结果, 不匹配时为 None
        """
        from satrap.core.group_chat.reminder_management import reminder_management, reminder_scope

        parsed = urlsplit(path)
        match = re.fullmatch(r"/api/platforms/([^/]+)/group-chat/reminders(?:/([^/]+))?(?:/(cancel|resume))?", parsed.path)
        if match is None:
            return None
        try:
            platform, identity, action = [unquote(item or "") for item in match.groups()]
            raw_query = parse_qs(parsed.query, keep_blank_values=True)
            if any(len(values) != 1 for values in raw_query.values()):
                raise ReminderError("invalid_argument", "提醒参数不能重复")
            query = {key: values[0] for key, values in raw_query.items()}
            scope = reminder_scope(platform, query)
            if method == "GET" and not action:
                result = await asyncio.to_thread(reminder_management, self.backend.storage_layout, dataclasses.asdict(self.backend.config),
                                                 platform, query, "get" if identity else "list", identity)
                return 200, result
            if method == "POST":
                payload = _parse_json_object(body)
                if not identity:
                    return 200, await self.backend.reminder_host.create(scope, payload)
                if set(payload) != {"expected_revision"}:
                    raise ReminderError("invalid_argument", "提醒动作需要最近查看的 expected_revision")
                if action == "resume":
                    return 200, await self.backend.reminder_host.resume(scope, identity, payload["expected_revision"])
                if action == "cancel":
                    result = await asyncio.to_thread(reminder_management, self.backend.storage_layout, dataclasses.asdict(self.backend.config),
                                                     platform, query, "cancel", identity, payload)
                    return 200, result
            return 405, {"error": "该提醒入口不支持此操作", "reason": "invalid_operation"}
        except (ReminderError, GroupChatError) as exc:
            logger.warning(f"[提醒接口] 操作拒绝, 错误={exc.code}: {exc}")
            return {"not_found": 404, "revision_conflict": 409, "idempotency_conflict": 409, "permission_changed": 409,
                    "unavailable": 503}.get(exc.code, 400), {"error": str(exc), "reason": exc.code}
        except (ValueError, TypeError) as exc:
            logger.warning(f"[提醒接口] 参数无效: {exc}")
            return 400, {"error": str(exc), "reason": "invalid_argument"}
        except Exception:

            logger.error("[提醒接口] 请求失败" + "\n" + traceback.format_exc())
            return 503, {"error": "提醒服务暂不可用", "reason": "unavailable"}

    async def _route_unified_actions(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        为 Control 提供带项修订的目录与批量决策, 原目录接口保持不变

        参数:
        - method: 已认证的 HTTP 方法
        - path: 内部统一审批路径与筛选
        - body: 经过大小限制的 JSON 正文

        返回:
        - 统一目录或逐项决定结果, 无关路径返回 None
        """
        from satrap.core.platform.action_catalog import ACTION_READS, UnifiedActionQuery, unified_action_catalog
        from satrap.core.platform.action_decisions import DecisionItem, DecisionTarget, parse_decisions, run_decisions
        from satrap.core.memory.management import memory_management

        parsed = urlsplit(path)
        if parsed.path not in {'/api/platform-actions/unified', '/api/platform-actions/unified/summary', '/api/platform-actions/decisions'}:
            return None
        try:
            scopes = self.backend.action_scopes()
            if parsed.path.endswith('/decisions'):
                if method != 'POST' or parsed.query:
                    return 405, {'error': '批量决策只支持无查询参数的 POST', 'code': 'method_not_allowed'}
                items = parse_decisions(_parse_json_object(body))
                async def dispatch(item: DecisionItem, target: DecisionTarget) -> object:
                    """
                    复用原业务服务, 状态占用和权限复核仍在原路径执行

                    参数:
                    - item: 固定动作身份与决定
                    - target: 当前真实业务定位

                    返回:
                    - 原服务结果, 外层重新读取账本确认终态
                    """
                    if item.source == 'memory':
                        return await ACTION_READS.run(memory_management, self.backend._storage,
                            {'platforms': self.backend.config.platforms}, item.platform_id,
                            {'self_id': item.self_id, 'chat_id': target.group_id, 'conversation_kind': 'group'},
                            'decide', item.action_id, {'approve': item.approve, 'expected_revision': target.base_revision})
                    if item.source == 'friend':
                        return await self.backend.friend_service(item.platform_id).decide(item.self_id, item.action_id, item.approve)
                    return await self.backend.decide_group_action(item.platform_id, item.self_id, target.group_id, item.action_id, approve=item.approve)
                return 200, await run_decisions(items, scopes, dispatch)
            if method != 'GET':
                return 405, {'error': '审批目录只支持 GET', 'code': 'method_not_allowed'}
            values = parse_qs(parsed.query, keep_blank_values=True)
            if any(len(parts) != 1 for parts in values.values()):
                raise ValueError('审批查询不能包含重复参数')
            summary = parsed.path.endswith('/summary')
            query = UnifiedActionQuery.parse({key: parts[0] for key, parts in values.items()}, summary=summary)
            return 200, await unified_action_catalog(scopes, query, summary=summary)
        except (ValueError, TypeError) as error:
            logger.warning(f'[统一审批] 参数无效: {type(error).__name__}')
            return 400, {'error': str(error), 'code': 'invalid_action_query'}
        except Exception:
            logger.error('[统一审批] 请求失败\n' + traceback.format_exc())
            return 503, {'error': '审批目录或处理队列暂不可用', 'code': 'actions_unavailable'}

    async def _route_platform_actions(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        查询统一动作目录, 人工决策仍由原业务路由处理

        参数:
        - method: HTTP 方法
        - path: 路径与筛选参数
        - body: 未使用的请求体

        返回:
        - 汇总结果或不匹配时的 None
        """
        parsed = urlsplit(path)
        if parsed.path not in {'/api/platform-actions', '/api/platform-actions/summary'}:
            return None
        if method != 'GET':
            return 405, {'error': '动作目录仅支持读取'}
        query = parse_qs(parsed.query)
        try:
            if any(key not in {'platform_id', 'account', 'source', 'state', 'target', 'action_id', 'cursor', 'limit'} or len(values) != 1 for key, values in query.items()):
                raise ValueError('动作查询包含未知或重复参数')
            return 200, await self.backend.platform_actions(
                summary=parsed.path.endswith('/summary'), platform_id=query.get('platform_id', [''])[0],
                account=query.get('account', ['current'])[0], source=query.get('source', ['all'])[0],
                state=query.get('state', ['pending'])[0], target=query.get('target', [''])[0],
                action_id=query.get('action_id', [''])[0], cursor=query.get('cursor', [''])[0],
                limit=int(query.get('limit', ['50'])[0]),
            )
        except ValueError as error:
            return 400, {'error': str(error), 'reason': 'invalid_action_query'}

    async def _route_friends(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        已登录后台的人工好友操作, 不依赖模型插件开关

        参数:
        - method: HTTP 方法
        - path: 路径和查询参数
        - body: JSON 请求体

        返回:
        - 好友接口响应, 不匹配时为 None
        """
        from satrap.core.friends.service import failure, text_id
        parsed = urlsplit(path)
        parts = parsed.path.split("/")
        if len(parts) < 5 or parts[:3] != ["", "api", "platforms"] or parts[4] != "friends":
            return None
        query = parse_qs(parsed.query)
        try:
            host = self.backend.friend_service(unquote(parts[3]))
            tail = parts[5:]
            if method == "GET" and tail == ["info"]:
                return 200, await host.info()
            if method == "GET":
                account = text_id(query.get("account", [""])[0], "机器人账号")
                if not tail:
                    return 200, await host.list_friends(account, actor="panel", query=query.get("q", [""])[0],
                                                       limit=int(query.get("limit", ["20"])[0]), cursor=query.get("cursor", [None])[0])
                if tail == ["requests"]:
                    return 200, await host.requests(account, int(query.get("limit", ["20"])[0]), query.get("cursor", [None])[0],
                                                     view=query.get("view", ["active"])[0], request_category=query.get("request_category", ["all"])[0])
                if tail == ["request-policy"]:
                    return 200, await host.request_policy(account)
                if tail == ["actions"]:
                    return 200, await host.actions(account, int(query.get("page", ["1"])[0]), int(query.get("limit", ["20"])[0]))
                if len(tail) == 2 and tail[0] == "actions":
                    host.context(account)
                    store = await host.store()
                    return 200, await asyncio.to_thread(store.get, account, unquote(tail[1]))
                if tail == ["policy"]:
                    return 200, await host.policy(account)
            if method in {"POST", "PATCH"}:
                payload = _parse_json_object(body)
                account = text_id(payload.get("expected_self_id"), "机器人账号")
                if method == "PATCH" and tail == ["request-policy"]:
                    if set(payload) != {"expected_self_id", "credential_days", "history_days"}:
                        raise ValueError("申请保留设置参数无效")
                    return 200, await host.request_policy(account, {key: payload[key] for key in ("credential_days", "history_days")})
                if method == "POST" and len(tail) == 3 and tail[0] == "requests" and tail[2] in {"recheck", "delete"}:
                    required = {"expected_self_id"} if tail[2] == "recheck" else {"expected_self_id", "expected_revision"}
                    if set(payload) != required:
                        raise ValueError("申请操作参数无效")
                    if tail[2] == "recheck":
                        return 200, await host.recheck_request(account, unquote(tail[1]))
                    return 200, await host.delete_request(account, unquote(tail[1]), payload["expected_revision"])
                if method == "POST" and tail == ["actions"]:
                    if set(payload) != {"expected_self_id", "action_id", "action_type", "params"}:
                        raise ValueError("好友动作参数无效")
                    result = await host.submit(account, payload["action_id"], payload["action_type"], payload["params"], actor="panel")
                    return 200, result
                if method == "POST" and len(tail) == 3 and tail[0] == "actions" and tail[2] == "decision":
                    if set(payload) != {"expected_self_id", "approve"}:
                        raise ValueError("好友审批参数无效")
                    return 200, await host.decide(account, unquote(tail[1]), payload["approve"])
                if method == "PATCH" and tail == ["policy"]:
                    if set(payload) != {"expected_self_id", "protected_friend_ids"}:
                        raise ValueError("保护名单参数无效")
                    return 200, await host.policy(account, payload["protected_friend_ids"])
            return 404, {"error": "好友接口不存在", "reason": "not_found"}
        except Exception as error:
            code, message, _ = failure(error)
            logger.warning(f"[好友接口] 请求失败 code={code} reason={message}")
            status = 403 if code in {"permission_denied", "protected_friend"} else 409 if code in {"stale_account", "action_conflict"} else 503 if code in {"unavailable", "unconfirmed", "busy"} else 400
            return status, {"error": message, "reason": code}

    async def _route_account_requests(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        已登录后台的账号入群邀请查询, 处理与人工审批

        参数:
        - method: HTTP 请求方法
        - path: 路径和查询参数
        - body: JSON 请求正文

        返回:
        - 匹配时的明确响应, 不匹配时为 None
        """
        parsed = urlsplit(path)
        parts = parsed.path.split('/')
        if len(parts) < 6 or parts[:3] != ['', 'api', 'platforms'] or parts[4:6] != ['account-requests', 'group-invites']:
            return None
        adapter_id = unquote(parts[3])
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if any(len(values) != 1 for values in query.values()) or set(query) - {'account', 'view', 'limit', 'cursor', 'state', 'page'}:
                raise ValueError('账号邀请查询参数无效')
            tail = parts[6:]
            if method == 'GET':
                account = query.get('account', [''])[0]
                if not account:
                    raise ValueError('必须指定机器人账号')
                if not tail:
                    return 200, await self.backend.account_group_invites(adapter_id, account,
                        view=query.get('view', ['active'])[0], limit=int(query.get('limit', ['20'])[0]), cursor=query.get('cursor', [None])[0])
                if tail == ['actions']:
                    return 200, await self.backend.account_invite_actions(adapter_id, account,
                        state=query.get('state', ['pending'])[0], page=int(query.get('page', ['1'])[0]))
            if method == 'POST':
                payload = _parse_json_object(body)
                account = payload.get('expected_self_id')
                if not isinstance(account, str) or not account:
                    raise ValueError('必须确认机器人账号')
                if not tail:
                    if set(payload) - {'expected_self_id', 'action_id', 'request_id', 'approve', 'expected_revision', 'reason'}:
                        raise ValueError('账号邀请参数含未知字段')
                    action_id = payload.get('action_id')
                    if not isinstance(action_id, str) or not action_id:
                        raise ValueError('必须提供幂等 action_id')
                    params = {key: value for key, value in payload.items() if key not in {'expected_self_id', 'action_id'}}
                    result = await self.backend.submit_account_group_invite(adapter_id, account, params, actor_kind='panel', action_id=action_id)
                    return (202 if result['state'] in {'pending', 'executing'} else 200), result
                if len(tail) == 3 and tail[0] == 'actions' and tail[2] == 'decision':
                    if set(payload) != {'expected_self_id', 'approve'} or type(payload.get('approve')) is not bool:
                        raise ValueError('账号邀请审批参数无效')
                    return 200, await self.backend.decide_account_invite(adapter_id, account, unquote(tail[1]), approve=payload['approve'])
            return 405, {'error': '账号邀请入口不支持此操作'}
        except PermissionError as error:
            logger.warning(f'[账号邀请] 请求被拒绝: {error}')
            return 403, {'error': str(error)}
        except LookupError as error:
            logger.warning(f'[账号邀请] 记录不可用: {error}')
            return 404, {'error': str(error)}
        except GroupConfigConflict as error:
            logger.warning(f'[账号邀请] 操作冲突: {error}')
            return 409, {'error': str(error)}
        except (ValueError, TypeError) as error:
            logger.warning(f'[账号邀请] 参数无效: {error}')
            return 400, {'error': str(error)}
        except Exception:
            logger.error('[账号邀请] 请求失败\n' + traceback.format_exc())
            return 503, {'error': '账号邀请服务暂不可用, 请查看后端日志'}

    async def _route_groups(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        群目录分页和显式同步任务接口

        参数:
        - method: HTTP 请求方法
        - path: 含查询参数的请求路径
        - body: JSON 请求正文

        返回:
        - 匹配群目录路由时返回状态与响应, 其他路径返回 None
        """
        parsed = urlsplit(path)
        parts = parsed.path.split("/")
        if len(parts) < 5 or parts[:3] != ["", "api", "platforms"] or parts[4] != "groups":
            return None
        adapter_id = unquote(parts[3])
        query = parse_qs(parsed.query)
        account = query.get("account", [""])[0]
        try:
            if method == "GET" and parts[5:] == ["accounts"]:
                return 200, await self.backend.group_accounts(adapter_id)
            if method == "GET" and parts[5:] == ["settings"]:
                if not account:
                    return 400, {"error": "account 必填", "reason": "missing_account"}
                return 200, await self.backend.group_settings(adapter_id, account)
            if method == "GET" and parts[5:] == ["bindings"]:
                if not account:
                    return 400, {"error": "account 必填", "reason": "missing_account"}
                return 200, await self.backend.group_binding_options(adapter_id, account)
            if method == "PATCH" and parts[5:] == ["settings"]:
                payload = _parse_json_object(body)
                self_id = payload.get("expected_self_id")
                defaults = payload.get("approval_defaults", {})
                revision = payload.get("expected_revision")
                mode = payload.get("mode")
                if (not isinstance(self_id, str) or not isinstance(defaults, dict)
                        or not isinstance(revision, int) or isinstance(revision, bool)
                        or not isinstance(mode, str)):
                    return 400, {"error": "群接入设置参数无效", "reason": "invalid_settings"}
                saved = await self.backend.patch_group_settings(
                    adapter_id, self_id, revision, mode, cast(dict[str, object], defaults),
                )
                return 200, saved
            if method == "POST" and parts[5:] == ["settings", "apply"]:
                payload = _parse_json_object(body)
                self_id = payload.get("expected_self_id")
                revision = payload.get("saved_revision")
                if (not isinstance(self_id, str) or not self_id or not isinstance(revision, int)
                        or isinstance(revision, bool)):
                    return 400, {"error": "账号设置应用参数无效", "reason": "invalid_settings"}
                return 200, await self.backend.apply_group_settings(adapter_id, self_id, revision)
            if method == "GET" and len(parts) == 5:
                if not account:
                    return 400, {"error": "account 必填", "reason": "missing_account"}
                page = int(query.get("page", ["1"])[0])
                page_size = int(query.get("page_size", ["25"])[0])
                result = await self.backend.list_groups(
                    adapter_id, account, query=query.get("q", [""])[0],
                    membership=query.get("membership", ["joined"])[0],
                    response=query.get("response", ["all"])[0], page=page, page_size=page_size,
                )
                return 200, result
            if method == "POST" and parts[5:] == ["sync"]:
                payload = _parse_json_object(body)
                expected_self_id = payload.get("expected_self_id")
                if not isinstance(expected_self_id, str) or not expected_self_id:
                    return 400, {"error": "expected_self_id 必填", "reason": "missing_account"}
                return 202, await self.backend.trigger_group_sync(adapter_id, expected_self_id)
            if method == "GET" and len(parts) == 7 and parts[5] == "sync":
                if not account:
                    return 400, {"error": "account 必填", "reason": "missing_account"}
                return 200, await self.backend.group_sync_status(adapter_id, account, unquote(parts[6]))
            if len(parts) >= 7 and parts[5] not in {"sync", "settings", "accounts", "bindings"}:
                config_route = await self._route_group_config(method, parts, body, adapter_id, account)
                if config_route is not None:
                    return config_route
            if len(parts) >= 7 and parts[5] not in {"sync", "settings", "accounts", "bindings"}:
                action_route = await self._route_group_actions(method, parts, query, body, adapter_id, account)
                if action_route is not None:
                    return action_route
        except LookupError as error:
            return 404, {"error": str(error), "reason": "group_record_not_found"}
        except (GroupConfigConflict, GroupLegacyConflict) as error:
            return 409, {"error": str(error), "reason": "group_config_conflict"}
        except ValueError as error:
            reason = "account_changed" if "账号已变化" in str(error) else "invalid_group_query"
            return (409 if reason == "account_changed" else 400), {"error": str(error), "reason": reason}
        except PermissionError as error:
            return 403, {"error": str(error), "reason": "group_action_forbidden"}
        except RuntimeError as error:
            return 503, {"error": str(error), "reason": "group_service_unavailable"}
        return None

    async def _route_group_config(
        self, method: str, parts: list[str], body: bytes, adapter_id: str, account: str,
    ) -> RouteResponse | None:
        """分派单群策略、会话、审批配置和唤醒试算接口"""
        if method == "GET" and len(parts) == 7 and parts[6] == "config":
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_config(adapter_id, account, unquote(parts[5]))
        if method == "PATCH" and len(parts) == 7 and parts[6] == "config":
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            revision = payload.get("expected_revision")
            base = payload.get("base_revision")
            section = payload.get("section")
            values = payload.get("values")
            if (not isinstance(self_id, str) or not isinstance(revision, int)
                    or isinstance(revision, bool) or not isinstance(base, str)
                    or section not in {"policy", "session", "approval", "events"} or not isinstance(values, dict)):
                return 400, {"error": "群配置参数无效", "reason": "invalid_group_config"}
            return 200, await self.backend.patch_group_config(
                adapter_id, self_id, unquote(parts[5]), expected_revision=revision,
                base_revision=base, section=section, values=cast(dict[str, object], values),
            )
        if method == "POST" and len(parts) == 8 and parts[6:] == ["config", "apply"]:
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            revision = payload.get("saved_revision")
            if not isinstance(self_id, str) or not isinstance(revision, int) or isinstance(revision, bool):
                return 400, {"error": "应用参数无效", "reason": "invalid_apply_request"}
            return 200, await self.backend.apply_group_config(adapter_id, self_id, unquote(parts[5]), revision)
        if method == "POST" and len(parts) == 7 and parts[6] == "dry-run":
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            revision = payload.get("expected_revision")
            base = payload.get("base_revision")
            values = payload.get("values")
            scenario = payload.get("scenario", {})
            if (not isinstance(self_id, str) or not isinstance(revision, int)
                    or isinstance(revision, bool) or not isinstance(base, str)
                    or not isinstance(values, dict) or not isinstance(scenario, dict)):
                return 400, {"error": "群策略试算参数无效", "reason": "invalid_group_dry_run"}
            return 200, await self.backend.dry_run_group_policy(
                adapter_id, self_id, unquote(parts[5]), expected_revision=revision,
                base_revision=base, values=cast(dict[str, object], values),
                scenario=cast(dict[str, object], scenario),
            )
        return None

    async def _route_group_actions(
        self, method: str, parts: list[str], query: dict[str, list[str]], body: bytes,
        adapter_id: str, account: str,
    ) -> RouteResponse | None:
        """按固定账号和群身份分派管理动作及人工审批接口"""
        group_id = unquote(parts[5])
        if method == "POST" and parts[6:] == ["send"]:
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            action_id = payload.get("action_id")
            message = payload.get("message")
            if not all(isinstance(value, str) for value in (self_id, action_id, message)):
                return 400, {"error": "手动发送参数无效", "reason": "invalid_group_send"}
            result = await self.backend.send_group_message(
                adapter_id, cast(str, self_id), group_id, cast(str, action_id), cast(str, message),
            )
            return 200, result
        if method == "POST" and parts[6:] == ["wake"]:
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            request_id = payload.get("request_id")
            prompt = payload.get("prompt")
            if not all(isinstance(value, str) for value in (self_id, request_id, prompt)):
                return 400, {"error": "手动唤醒参数无效", "reason": "invalid_group_wake"}
            result = await self.backend.wake_group(
                adapter_id, cast(str, self_id), group_id, cast(str, request_id), cast(str, prompt),
            )
            return _wake_status_code(result), result
        if method == "GET" and len(parts) == 8 and parts[6] == "wake":
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_wake_status(
                adapter_id, account, group_id, unquote(parts[7]),
            )
        if method == "GET" and parts[6:] == ["diagnostics"]:
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, self.backend.group_request_diagnostics(
                adapter_id, account, group_id, stage=query.get("stage", [""])[0],
                request_id=query.get("request_id", [""])[0], limit=int(query.get("limit", ["50"])[0]),
            )
        if method == "GET" and len(parts) == 8 and parts[6] == "diagnostics":
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, self.backend.group_request_diagnostic_detail(
                adapter_id, account, group_id, unquote(parts[7]),
            )
        if method == "GET" and parts[6:] == ["events"]:
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_events(
                adapter_id, account, group_id, limit=int(query.get("limit", ["50"])[0]),
            )
        if method == "GET" and parts[6:] == ["members"]:
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_members(
                adapter_id, account, group_id, query=query.get("q", [""])[0],
                page=int(query.get("page", ["1"])[0]),
                page_size=int(query.get("page_size", ["25"])[0]),
            )
        if method == "GET" and parts[6:] == ["info"]:
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_info(adapter_id, account, group_id)
        if method == "GET" and parts[6:] == ["action-types"]:
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_action_types(adapter_id, account, group_id)
        if method == "GET" and parts[6:] == ["actions"]:
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            return 200, await self.backend.group_actions(
                adapter_id, account, group_id,
                state=query.get("state", ["pending"])[0],
                page=int(query.get("page", ["1"])[0]),
                page_size=int(query.get("page_size", ["25"])[0]),
            )
        if method == "GET" and len(parts) == 8 and parts[6] == "actions":
            if not account:
                return 400, {"error": "account 必填", "reason": "missing_account"}
            record = await self.backend.group_action(adapter_id, account, group_id, unquote(parts[7]))
            if record["action_type"] == "handle_group_request" and record["params"].get("sub_type") == "invite":
                return 400, {"error": "机器人入群邀请请在账号入群邀请入口处理", "reason": "account_request_required"}
            return 200, record
        if method == "POST" and parts[6:] == ["actions"]:
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            action_id = payload.get("action_id")
            action_type = payload.get("action_type")
            params = payload.get("params")
            if not all(isinstance(value, str) for value in (self_id, action_id, action_type)) or not isinstance(params, dict):
                return 400, {"error": "群动作参数无效", "reason": "invalid_group_action"}
            if action_type == "handle_group_request" and params.get("sub_type") == "invite":
                return 400, {"error": "机器人入群邀请请在账号入群邀请入口处理", "reason": "account_request_required"}
            result = await self.backend.submit_group_action(
                adapter_id, cast(str, self_id), group_id, cast(str, action_id), cast(str, action_type),
                cast(dict[str, object], params), actor_kind="panel",
            )
            return (202 if result["state"] in {"pending", "executing"} else 200), result
        if method == "POST" and len(parts) == 9 and parts[6] == "actions" and parts[8] == "decision":
            payload = _parse_json_object(body)
            self_id = payload.get("expected_self_id")
            approve = payload.get("approve")
            if not isinstance(self_id, str) or type(approve) is not bool:
                return 400, {"error": "审批参数无效", "reason": "invalid_group_decision"}
            record = await self.backend.group_action(adapter_id, self_id, group_id, unquote(parts[7]))
            if record["action_type"] == "handle_group_request" and record["params"].get("sub_type") == "invite":
                return 400, {"error": "机器人入群邀请请在账号入群邀请入口处理", "reason": "account_request_required"}
            return 200, await self.backend.decide_group_action(
                adapter_id, self_id, group_id, unquote(parts[7]), approve=approve,
            )
        return None

    async def _route_ui_health_reload(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """UI 配置 / 健康检查 / 配置热加载 (精确路径)"""
        backend = self.backend

        if method == "POST" and path == "/api/platforms/recover-store":
            try:
                payload = _parse_json_object(body)
                if set(payload) != {"store"} or not isinstance(payload["store"], str):
                    raise ValueError("仅接受 store 字符串字段")
                result = await backend.recover_platform_store(payload["store"])
            except (ValueError, json.JSONDecodeError) as error:
                return 400, {"ok": False, "error": str(error), "reason": "invalid_store"}
            status = 200 if result["ok"] else 503 if result["reason"] == "store_unavailable" else 409
            return status, result

        if method == "POST" and path == "/api/platforms/wake":
            try:
                payload = _parse_json_object(body)
            except (ValueError, json.JSONDecodeError) as error:
                return 400, {"status": "rejected", "error": str(error)}
            result = await backend.wake_platform(payload, operator="management")
            return _wake_status_code(result), result

        if method == "GET" and path.startswith("/api/platforms/wake/rejections"):
            # 唤醒决策/限流拒绝记录: GET /api/platforms/wake/rejections[?adapter_id=...&limit=...]
            # 必须先于通用 /api/platforms/wake/{request_id} 分支匹配, 避免被当作 request_id
            query = parse_qs(urlsplit(path).query)
            adapter_id = query.get("adapter_id", [None])[0]
            raw_limit = query.get("limit", ["50"])[0]
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return 400, {"error": "invalid_limit"}
            return 200, {"records": backend.wake_rejections(adapter_id, limit)}

        if method == "GET" and path.startswith("/api/platforms/wake/diagnostics"):
            # 请求诊断: GET /api/platforms/wake/diagnostics[?adapter_id=&stage=&request_id=&limit=]
            # stage 支持逗号分隔多值, 命中任一阶段的请求即保留 (仍返回该请求全部阶段); 取值须属于 DIAGNOSTIC_STAGES
            # 与 rejections 一样必须先于通用 /api/platforms/wake/{request_id} 分支匹配
            parsed = urlsplit(path)
            query = parse_qs(parsed.query)
            adapter_id = query.get("adapter_id", [None])[0]
            stage = query.get("stage", [""])[0]
            request_id = query.get("request_id", [""])[0]
            raw_limit = query.get("limit", ["50"])[0]
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return 400, {"error": "invalid_limit"}
            try:
                parse_stages(stage)
            except ValueError:
                return 400, {"error": "invalid_stage", "stages": sorted(DIAGNOSTIC_STAGES)}
            tail = unquote(parsed.path.removeprefix("/api/platforms/wake/diagnostics")).strip("/")
            if tail:
                if len(tail) > 128 or chr(10) in tail:
                    return 400, {"status": "rejected", "reason": "invalid_request_id"}
                detail = backend.request_diagnostic_detail(tail, adapter_id)
                if detail.get("reason") == "not_found":
                    return 404, detail
                if detail.get("reason") == "scheduler_unavailable":
                    return 503, detail
                return 200, detail
            return 200, backend.request_diagnostics(adapter_id, stage=stage, request_id=request_id, limit=limit)

        if method == "GET" and path.startswith("/api/platforms/wake/"):
            # 手动唤醒状态查询: GET /api/platforms/wake/{request_id}[?adapter_id=...]
            parsed = urlsplit(path)
            request_id = unquote(parsed.path.removeprefix("/api/platforms/wake/")).strip()
            adapter_id = parse_qs(parsed.query).get("adapter_id", [None])[0]
            if not request_id or len(request_id) > 128 or "\n" in request_id:
                return 400, {"status": "rejected", "reason": "invalid_request_id"}
            result = await backend.manual_wake_status(request_id, adapter_id)
            reason = result.get("reason")
            if reason == "not_found":
                return 404, result
            if reason in {"store_unavailable", "store_degraded"}:
                return 503, result
            return 200, result

        if method == "GET" and path == "/ui-config.json":
            return 200, build_ui_config(
                backend_host=backend.config.api_host,
                backend_port=backend.config.api_port,
            )
        # 接口: GET /ui-config.json

        if method == "GET" and path == "/api/health":
            health = await backend.health()
            return (200 if health.get("healthy", False) else 503), health
        # 接口: GET /api/health

        if method == "POST" and path == "/api/config/reload":
            try:
                payload = _parse_json_object(body)
                revision = payload.get("expected_config_revision")
                if revision is not None and (not isinstance(revision, str) or not revision):
                    raise ValueError("expected_config_revision 必须是非空字符串")
            except (ValueError, json.JSONDecodeError) as error:
                return 400, {"ok": False, "error": str(error)}
            return 200, await backend.reload_config(revision)
        # 接口: POST /api/config/reload

        return None

    async def _route_edictum_runtime_plugins(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """Edictum 插件与运行时配置的热更预览/协调/只读运行态 (精确路径)"""
        backend = self.backend

        if method == "GET" and path == "/api/edictum/plugins/runtime":
            sessions: list[dict[str, Any]] = []
            for platform_id, (session_manager, _) in _platform_runtimes(backend).items():
                pool = getattr(session_manager, "pool", None)
                list_entries = getattr(pool, "list_entries", None)
                if not callable(list_entries):
                    continue
                for session_id, entry in list_entries().items():
                    if getattr(entry, "retiring", False):
                        continue
                    runtime = session_manager.get_session_runtime_metadata(session_id)
                    plugins = runtime.get("plugins") if isinstance(runtime, dict) else None
                    if plugins:
                        sessions.append({
                            "platform_id": platform_id,
                            "session_id": session_id,
                            "session_type_name": getattr(entry, "session_type", ""),
                            "plugins": plugins,
                        })
            return 200, {"ok": True, "sessions": sessions}
        # 接口: GET /api/edictum/plugins/runtime

        if method == "POST" and path == "/api/edictum/plugins/preview":
            try:
                payload = _parse_json_object(body)
                raw_refs = payload.get("session_refs")
                if raw_refs is not None and not isinstance(raw_refs, list):
                    raise ValueError("session_refs 必须是数组")
                session_refs: list[dict[str, str]] | None = None
                if isinstance(raw_refs, list):
                    session_refs = []
                    for raw_ref in cast(list[object], raw_refs):
                        if isinstance(raw_ref, dict):
                            session_refs.append(dict(cast(dict[str, str], raw_ref)))
                desired_plugins = payload.get("plugins") if "plugins" in payload else None
                sessions = backend.preview_edictum_plugin_changes(
                    config_name=str(payload.get("config_name") or "").strip() or None,
                    session_refs=session_refs,
                    desired_plugins=desired_plugins,
                )
                return 200, {
                    "ok": all(item.get("ok", False) for item in sessions),
                    "edictum_sessions": sessions,
                }
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/edictum/plugins/preview

        if method == "POST" and path == "/api/edictum/plugins/reconcile":
            try:
                payload = _parse_json_object(body)
                if "plugin_name" in payload and (not isinstance(payload["plugin_name"], str) or not payload["plugin_name"].strip()):
                    raise ValueError("plugin_name 必须是非空字符串")
                raw_refs = payload.get("session_refs")
                if raw_refs is not None and not isinstance(raw_refs, list):
                    raise ValueError("session_refs 必须是数组")
                session_refs = None
                if isinstance(raw_refs, list):
                    session_refs = []
                    for raw_ref in cast(list[object], raw_refs):
                        if isinstance(raw_ref, dict):
                            session_refs.append(dict(cast(dict[str, str], raw_ref)))
                scope: dict[str, Any] = {
                    "config_name": str(payload.get("config_name") or "").strip() or None,
                    "session_refs": session_refs,
                    "concurrency": max(1, min(int(payload.get("concurrency") or 4), 16)),
                    **({"plugin_name": payload["plugin_name"].strip()} if "plugin_name" in payload else {}),
                }

                async def apply_plugins() -> dict[str, Any]:
                    """保留原协调和逐实例结果, 任务模式只改变等待与查询方式"""
                    sessions = await backend.reconcile_edictum_plugins_async(**scope)
                    return {"ok": all(item.get("ok", False) for item in sessions), "edictum_sessions": sessions}

                if "operation_id" in payload:
                    return 202, self.applications.submit(payload["operation_id"], {"route": path, **scope}, apply_plugins)
                return 200, await apply_plugins()
            except ApplicationProgressError as error:
                return error.status, {"error": str(error)}
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/edictum/plugins/reconcile

        if method == "POST" and path == "/api/edictum/runtime/preview":
            try:
                payload = _parse_json_object(body)
                raw_refs = payload.get("session_refs")
                if raw_refs is not None and not isinstance(raw_refs, list):
                    raise ValueError("session_refs 必须是数组")
                session_refs = None
                if isinstance(raw_refs, list):
                    session_refs = [
                        dict(cast(dict[str, str], item))
                        for item in cast(list[object], raw_refs)
                        if isinstance(item, dict)
                    ]
                raw_config = payload.get("config")
                if raw_config is not None and not isinstance(raw_config, dict):
                    raise ValueError("config 必须是对象")
                sessions = backend.preview_edictum_runtime_changes(
                    config_name=str(payload.get("config_name") or "").strip() or None,
                    session_refs=session_refs,
                    desired_config=(
                        dict(cast(dict[str, Any], raw_config))
                        if isinstance(raw_config, dict)
                        else None
                    ),
                )
                return 200, {
                    "ok": all(item.get("ok", False) for item in sessions),
                    "edictum_sessions": sessions,
                }
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/edictum/runtime/preview

        if method == "POST" and path == "/api/edictum/runtime/apply":
            try:
                payload = _parse_json_object(body)
                raw_refs = payload.get("session_refs")
                if raw_refs is not None and not isinstance(raw_refs, list):
                    raise ValueError("session_refs 必须是数组")
                session_refs = None
                if isinstance(raw_refs, list):
                    session_refs = [
                        dict(cast(dict[str, str], item))
                        for item in cast(list[object], raw_refs)
                        if isinstance(item, dict)
                    ]
                scope = {
                    "config_name": str(payload.get("config_name") or "").strip() or None,
                    "session_refs": session_refs,
                    "concurrency": max(1, min(int(payload.get("concurrency") or 4), 16)),
                }

                async def apply_runtime() -> dict[str, Any]:
                    """完整应用仍复用原锁, 来源复核和失败回滚"""
                    sessions = await backend.reconcile_edictum_runtime_async(**scope)
                    return {"ok": all(item.get("ok", False) for item in sessions), "edictum_sessions": sessions}

                if "operation_id" in payload:
                    return 202, self.applications.submit(payload["operation_id"], {"route": path, **scope}, apply_runtime)
                return 200, await apply_runtime()
            except ApplicationProgressError as error:
                return error.status, {"error": str(error)}
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/edictum/runtime/apply

        return None

    async def _route_skills(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        经已认证后端入口管理外部技能

        参数:
        - method: 请求方法
        - path: 管理资源路径
        - body: JSON 管理参数

        返回:
        - 操作结果, 未匹配时返回 None
        """
        from satrap.expend.plugins.skills.management import skill_management
        from satrap.expend.plugins.skills.store import SkillConflict
        from satrap.core.utils.outbound import OutboundHTTPError
        resource = urlsplit(path).path
        if resource != "/api/skills" and not resource.startswith("/api/skills/"):
            return None
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(payload, dict):
                raise ValueError("技能管理请求必须是对象")
            name = unquote(resource.removeprefix("/api/skills").lstrip("/"))
            return 200, await asyncio.to_thread(skill_management, method, name, payload)
        except SkillConflict as error:
            return 409, {"error": str(error)}
        except (OSError, ValueError, TypeError) as error:
            return 400, {"error": str(error)}
        except OutboundHTTPError as error:
            return 502, {"error": str(error)}

    async def _route_storage(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """存储审计 / 清理 / 回收站恢复与清除 (urlsplit 解析路径)"""
        backend = self.backend
        storage_route = urlsplit(path).path

        if method == "GET" and storage_route == "/api/storage/audit":
            service = StorageMaintenanceService(backend.storage_layout)
            configured_platforms = {
                LOCAL_PLATFORM_ID,
                CHAT_PLATFORM_ID,
                *(
                    str(item.get("id", "")).strip()
                    for item in backend.config.platforms
                    if str(item.get("id", "")).strip()
                ),
            }
            items = await asyncio.to_thread(service.scan, configured_platforms)
            return 200, {
                "items": [item.to_dict() for item in items],
                "summary": service.audit_summary(items),
            }
        # 接口: GET /api/storage/audit

        if method == "POST" and storage_route == "/api/storage/cleanup":
            try:
                payload = _parse_json_object(body)
                raw_ids = payload.get("item_ids", [])
                if not isinstance(raw_ids, list):
                    raise ValueError("item_ids 必须是数组")
                results = await asyncio.to_thread(
                    StorageMaintenanceService(backend.storage_layout).cleanup,
                    [str(item) for item in cast(list[object], raw_ids)],
                )
                return 200, {
                    "ok": all(item.get("ok", False) for item in results),
                    "results": results,
                }
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/storage/cleanup

        if method == "POST" and storage_route == "/api/storage/trash/restore":
            try:
                payload = _parse_json_object(body)
                result = await asyncio.to_thread(
                    StorageMaintenanceService(backend.storage_layout).restore_archive,
                    str(payload.get("platform_id", "")).strip(),
                    str(payload.get("archive_id", "")).strip(),
                )
                return 200, result
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/storage/trash/restore

        if method == "POST" and storage_route == "/api/storage/trash/purge":
            try:
                payload = _parse_json_object(body)
                deleted = await asyncio.to_thread(
                    StorageMaintenanceService(backend.storage_layout).purge_archive,
                    str(payload.get("platform_id", "")).strip(),
                    str(payload.get("archive_id", "")).strip(),
                )
                return 200, {"ok": deleted}
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/storage/trash/purge

        if method == "POST" and storage_route == "/api/storage/trash/purge-batch":
            try:
                payload = _parse_json_object(body)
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
                    StorageMaintenanceService(backend.storage_layout).purge_archives,
                    archive_refs=archive_refs,
                    older_than_days=(float(raw_days) if raw_days is not None else None),
                    platform_id=str(payload.get("platform_id", "")).strip() or None,
                )
                return 200, {
                    "ok": all(item.get("ok", False) for item in results),
                    "results": results,
                }
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/storage/trash/purge-batch

        return None

    async def _route_shutdown(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """后端关闭请求 (调度关闭事件后立即应答)"""
        if method == "POST" and path == "/api/shutdown":
            asyncio.get_event_loop().call_soon(self.backend.request_shutdown)
            return 200, {"ok": True}
        # 接口: POST /api/shutdown

        return None

    async def _route_session_class_collection(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """会话类配置集合 (GET 无管理器时响应空表, POST 无管理器时 fallthrough)"""
        backend = self.backend

        if method == "GET" and path == "/api/config/session-classes":
            mgr = backend.session_class_mgr
            if mgr:
                return 200, SessionClassConfigService(mgr).list_configs()
            return 200, {}
        # 接口: GET /api/config/session-classes

        if method == "POST" and path == "/api/config/session-classes" and backend.session_class_mgr:
            try:
                payload = _parse_json_object(body)
                SessionClassConfigService(backend.session_class_mgr).create(payload)
                return 200, {"ok": True}
            except SessionClassConfigUnavailable as e:
                return 409, {"ok": False, "error": str(e), "code": "session_class_config_unavailable"}
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: POST /api/config/session-classes

        return None

    async def _route_edictum_config(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """Edictum 冷配置 (类型表 / 集合 / 前缀项: 详情, 更新, 启停, 删除)"""
        backend = self.backend

        if (
            method == "GET"
            and path == "/api/config/edictum/types"
            and backend.edictum_config_manager
            and backend.edictum_type_registry
        ):
            service = EdictumConfigService(
                backend.edictum_config_manager,
                backend.edictum_type_registry,
                models=backend.model_config_manager,
            )
            return 200, {"types": service.list_types()}
        # 接口: GET /api/config/edictum/types

        if (
            method == "GET"
            and path == "/api/config/edictum/sessions"
            and backend.edictum_config_manager
            and backend.edictum_type_registry
        ):
            service = EdictumConfigService(
                backend.edictum_config_manager,
                backend.edictum_type_registry,
                models=backend.model_config_manager,
            )
            return 200, service.list_with_metadata()
        # 接口: GET /api/config/edictum/sessions

        if (
            method == "POST"
            and path == "/api/config/edictum/sessions"
            and backend.edictum_config_manager
            and backend.edictum_type_registry
        ):
            try:
                service = EdictumConfigService(
                    backend.edictum_config_manager,
                    backend.edictum_type_registry,
                    models=backend.model_config_manager,
                )
                created = service.create(_parse_json_object(body))
                return 200, {"ok": True, "config": created, "revision": config_revision(created)}
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: POST /api/config/edictum/sessions

        if (
            method == "POST"
            and path == "/api/config/edictum/flow/validate"
            and backend.edictum_config_manager
            and backend.edictum_type_registry
        ):
            try:
                service = EdictumConfigService(
                    backend.edictum_config_manager,
                    backend.edictum_type_registry,
                    models=backend.model_config_manager,
                    adapter_resolver=lambda platform_id: (
                        backend.adapter_manager.get_adapter(platform_id) if backend.adapter_manager else None
                    ),
                )
                return 200, service.validate_flow(_parse_json_object(body))
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: POST /api/config/edictum/flow/validate

        if method == "GET" and path.startswith("/api/config/edictum/flow/runtime"):
            try:
                query = parse_qs(urlsplit(path).query)
                platform_id = query.get("platform_id", [""])[0].strip()
                session_id = query.get("session_id", [""])[0].strip()
                if not platform_id or not session_id:
                    return 400, {"error": "platform_id 与 session_id 必填"}
                runtime = backend.get_platform_runtime(platform_id)
                if runtime is None:
                    return 404, {"error": f"平台实例未运行: {platform_id}"}
                entry = runtime[0].pool.list_entries().get(session_id)
                if entry is None:
                    return 404, {"error": f"会话未激活: {session_id}"}
                from satrap.edictum.flow.session import AsyncFlowSession
                if not isinstance(entry.session, AsyncFlowSession):
                    return 400, {"error": f"会话不是流程类型: {session_id}"}
                return 200, await entry.session.runtime_status()
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: GET /api/config/edictum/flow/runtime?platform_id&session_id

        edictum_prefix = "/api/config/edictum/sessions/"
        if (
            path.startswith(edictum_prefix)
            and backend.edictum_config_manager
            and backend.edictum_type_registry
        ):
            suffix = path[len(edictum_prefix):]
            action = ""
            if suffix.endswith("/enable"):
                suffix = suffix[:-len("/enable")]
                action = "enable"
            elif suffix.endswith("/disable"):
                suffix = suffix[:-len("/disable")]
                action = "disable"
            name = unquote(suffix)
            service = EdictumConfigService(
                backend.edictum_config_manager,
                backend.edictum_type_registry,
                models=backend.model_config_manager,
                reference_checker=lambda name: backend.group_resource_references("edictum", name),
            )
            try:
                if method == "GET" and not action:
                    config_entry = service.get(name)
                    if config_entry is None:
                        return 404, {"error": "not found"}
                    return 200, {**config_entry, "revision": config_revision(config_entry)}
                if method in {"PATCH", "PUT"} and not action:
                    # 局部导入: config.document 顶层依赖后端包, 模块级导入会形成循环
                    from satrap.core.config.document import ConfigRevisionConflict

                    payload, expected_revision = split_expected_revision(_parse_json_object(body))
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
                            migrated_refs = backend.rename_edictum_config_references(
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
                if method == "POST" and action:
                    updated = service.set_enabled(name, action == "enable")
                    return 200, {"ok": True, "config": updated, "revision": config_revision(updated)}
                if method == "DELETE" and not action:
                    references = backend.list_edictum_config_references(name)
                    if references:
                        return 409, {
                            "error": f"Edictum 配置仍被 {len(references)} 个会话实例引用",
                            "references": references,
                        }
                    if service.delete(name):
                        return 200, {"ok": True}
                    return 404, {"error": "not found"}
            except ConfigInUseError as e:
                return 409, {"ok": False, "error": str(e), "code": "config_in_use", "references": e.references}
            except ConfigReferenceScanError as e:
                return 503, {"ok": False, "error": str(e), "code": "agent_reference_scan_failed", "reason": e.reason}
            except Exception as e:
                return 400, {"error": str(e)}

        return None

    async def _route_discovery(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """会话类目录发现与创建 (partition("?") 解析路径)"""
        backend = self.backend
        route_path, _, query_string = path.partition("?")

        if method == "GET" and route_path == "/api/session/discovery":
            try:
                query = parse_qs(query_string)
                requested_paths = [item for item in query.get("path", []) if item.strip()]
                configured_paths = list(backend.config.session_scan_paths)
                if any(item not in configured_paths for item in requested_paths):
                    raise ValueError("只能扫描配置中的 Session 目录")
                scan_paths = requested_paths or configured_paths
                results = [
                    item.to_dict()
                    for item in SessionClassDiscoveryService(configured_paths).discover(scan_paths)
                ]
                return 200, {"paths": list(backend.config.session_scan_paths), "results": results}
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: GET /api/session/discovery

        if method == "POST" and route_path == "/api/session/discovery/directories":
            try:
                payload = _parse_json_object(body)
                requested_path = str(payload.get("path", "")).strip()
                configured_paths = list(backend.config.session_scan_paths)
                if requested_path and requested_path not in configured_paths:
                    raise ValueError("只能创建配置中的 Session 扫描目录")
                target = create_default_session_dir([requested_path] if requested_path else configured_paths)
                return 200, {"ok": True, "path": str(target)}
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: POST /api/session/discovery/directories

        return None

    async def _route_session_instances(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """会话实例 (列表 / 创建 / 批量删除 / 重启 / 删除, partition("?") 解析路径)"""
        backend = self.backend
        route_path, _, _ = path.partition("?")

        if method == "GET" and route_path == "/api/agents/runtime":
            summaries: dict[tuple[str, str], dict[str, Any]] = {}
            for session_manager, _ in _platform_runtimes(backend).values():
                for item in session_manager.agent_instance_summary():
                    key = (item["provider"], item["agent"])
                    current = summaries.setdefault(key, {**item, "active_instances": 0, "running_instances": 0})
                    current["active_instances"] += item["active_instances"]
                    current["running_instances"] += item["running_instances"]
            return 200, {"items": list(summaries.values()), "as_of": time.time(), "complete": True}

        if method == "GET" and route_path == "/api/sessions":
            def collect() -> list[dict[str, Any]]:
                """
                在线程中读取持久目录和运行资料

                返回:
                - 保持旧字段的会话列表
                """
                sessions: list[dict[str, Any]] = []
                platforms = {str(item.get("id")): item for item in backend.config.platforms}
                for platform_id, (session_manager, user_manager) in _platform_runtimes(backend).items():
                    active_ids = {item.session_id for item in session_manager.list_sessions()}
                    configs = session_manager.list_session_configs()
                    database = user_manager.store.db_path if user_manager is not None else session_manager.store.db_path
                    routes = read_session_routes(database, platforms.get(platform_id), [item.session_id for item in configs if item.session_id])
                    for item in configs:
                        serialized = dataclasses.asdict(item)
                        serialized["platform_id"] = platform_id
                        serialized["active"] = item.session_id in active_ids
                        serialized["runtime"] = session_manager.get_session_runtime_metadata(item.session_id or "")
                        serialized["route"] = routes.get(item.session_id or "")
                        sessions.append(serialized)
                sessions.sort(key=lambda item: float(item.get("last_used_at") or 0), reverse=True)
                return sessions

            try:
                sessions = await RAG_WORKERS.run(collect)
                parameters = parse_qs(urlsplit(path).query)
                values = parameters.get("include", [""])
                if len(values) != 1:
                    raise ValueError("include 不能重复")
                include = set(values[0].split(",")) - {""}
                if include:
                    from satrap.core.telemetry.query import batch_session_metrics
                    from satrap.core.telemetry.store import TelemetryStore

                    metric_summaries = await RAG_WORKERS.run(batch_session_metrics, TelemetryStore(backend.storage_layout.root / "telemetry/backend.sqlite", "backend"),
                                                     [(item["platform_id"], item["session_id"]) for item in sessions], include)
                    for item in sessions:
                        item["metrics"] = metric_summaries[(item["platform_id"], item["session_id"])]
                return 200, {"sessions": sessions}
            except WorkerBusyError as error:
                return 503, {"error": str(error), "code": "worker_busy"}
            except ValueError as error:
                return 400, {"error": str(error), "code": "invalid_request"}
        # 接口: GET /api/sessions

        if method == "POST" and route_path == "/api/sessions/bulk-delete":
            try:
                payload = _parse_json_object(body)
                mode = str(payload.get("mode", "selected")).strip()
                runtimes = _platform_runtimes(backend)
                targets: dict[str, list[str]] = {}
                if mode == "empty":
                    for platform_id, (session_manager, _) in runtimes.items():
                        targets[platform_id] = session_manager.store.list_ids_by_message_count(0)
                elif mode == "single":
                    for platform_id, (session_manager, _) in runtimes.items():
                        targets[platform_id] = session_manager.store.list_ids_by_message_count(1)
                elif mode == "selected":
                    raw_refs = cast(object, payload.get("session_refs", []))
                    if not isinstance(raw_refs, list):
                        raise ValueError("session_refs 必须是数组")
                    for raw_ref in cast(list[object], raw_refs):
                        if not isinstance(raw_ref, dict):
                            raise ValueError("session_refs 的每一项必须是对象")
                        ref = cast(dict[str, Any], raw_ref)
                        platform_id = str(ref.get("platform_id", "")).strip()
                        session_id = str(ref.get("session_id", "")).strip()
                        if platform_id not in runtimes:
                            raise ValueError(f"未知平台实例: {platform_id}")
                        if session_id:
                            targets.setdefault(platform_id, []).append(session_id)
                    if not any(targets.values()):
                        raise ValueError("至少选择一个会话实例")
                else:
                    raise ValueError(f"未知批量删除模式: {mode}")
                deleted_refs: list[dict[str, str]] = []
                for platform_id, session_ids in targets.items():
                    if not session_ids:
                        continue
                    session_manager = runtimes[platform_id][0]
                    deleted_ids = await session_manager.delete_sessions_async(session_ids)
                    deleted_refs.extend(
                        {"platform_id": platform_id, "session_id": session_id}
                        for session_id in deleted_ids
                    )
                return 200, {
                    "ok": True,
                    "deleted_count": len(deleted_refs),
                    "deleted_ids": [item["session_id"] for item in deleted_refs],
                    "deleted_refs": deleted_refs,
                }
            except Exception as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/sessions/bulk-delete

        session_path_prefix = "/api/sessions/"
        if (
            method == "POST"
            and route_path.startswith(session_path_prefix)
            and route_path.endswith("/restart")
        ):
            session_id = unquote(
                route_path[len(session_path_prefix):-len("/restart")]
            ).strip()
            if not session_id:
                return 400, {"error": "session_id 不能为空"}
            platform_id = self._query_param(path, "platform_id")
            runtime = _platform_runtimes(backend).get(platform_id)
            if runtime is None:
                return 404, {"error": f"平台实例不存在: {platform_id}"}
            session_manager = runtime[0]
            if session_manager.get_session_config(session_id) is None:
                return 404, {"error": "会话实例不存在"}
            result = await session_manager.restart_session_async(session_id)
            return (200 if result.get("ok", False) else 400), result
        # 接口: POST /api/sessions/{session_id}/restart

        if (
            method == "DELETE"
            and route_path.startswith(session_path_prefix)
        ):
            session_id = unquote(route_path[len(session_path_prefix):]).strip()
            if not session_id:
                return 400, {"error": "session_id 不能为空"}
            platform_id = self._query_param(path, "platform_id")
            runtimes = _platform_runtimes(backend)
            if not platform_id:
                matches = [
                    runtime_id
                    for runtime_id, (session_manager, _) in runtimes.items()
                    if session_manager.get_session_config(session_id) is not None
                ]
                if len(matches) != 1:
                    return 400, {"error": "删除会话实例必须提供 platform_id"}
                platform_id = matches[0]
            runtime = runtimes.get(platform_id)
            if runtime is None:
                return 404, {"error": f"平台实例不存在: {platform_id}"}
            deleted_ids = await runtime[0].delete_sessions_async([session_id])
            if not deleted_ids:
                return 404, {"error": "会话实例不存在"}
            return 200, {
                "ok": True,
                "deleted_count": 1,
                "deleted_ids": deleted_ids,
                "deleted_refs": [{"platform_id": platform_id, "session_id": session_id}],
            }
        # 接口: DELETE /api/sessions/{session_id}

        if (
            method == "POST"
            and route_path == "/api/sessions"
        ):
            try:
                payload = _parse_json_object(body)
                adapter_id = str(payload.get("adapter_id", "")).strip()
                platform_id = str(payload.get("platform_id", "")).strip() or adapter_id or LOCAL_PLATFORM_ID
                runtime = _platform_runtimes(backend).get(platform_id)
                if runtime is None:
                    raise ValueError(f"未知平台实例: {platform_id}")
                session_manager = runtime[0]
                provider_name = str(
                    payload.get("session_provider")
                    or payload.get("provider_name")
                    or SESSION_CLASS_PROVIDER
                ).strip()
                definition_name = str(
                    payload.get("session_type")
                    or payload.get("class_name")
                    or ""
                ).strip()
                if not definition_name:
                    raise ValueError("session_type 不能为空")
                resolved = session_manager.provider_registry.resolve_definition(
                    definition_name,
                    provider_name,
                )
                if resolved is None:
                    raise ValueError(
                        f"未知会话定义: provider={provider_name}, name={definition_name}"
                    )
                _, definition = resolved
                raw_extra_params = cast(object, payload.get("params") or {})
                if not isinstance(raw_extra_params, dict):
                    raise ValueError("params 必须是对象")
                extra_params = dict(cast(dict[str, Any], raw_extra_params))
                if adapter_id:
                    extra_params["adapter_id"] = adapter_id
                llm_name = str(payload.get("llm_name", "")).strip()
                if llm_name:
                    model_key = definition.model_key or "model_name"
                    extra_params[model_key] = llm_name
                requested_session_id = str(payload.get("session_id", "")).strip()
                if (
                    requested_session_id
                    and session_manager.get_session_config(requested_session_id) is not None
                ):
                    raise ValueError(f"session_id 已存在: {requested_session_id}")
                config = session_manager.register_session_from_provider_config(
                    provider_name,
                    definition_name,
                    session_id=requested_session_id or None,
                    extra_params=extra_params,
                )
                if bool(payload.get("activate", False)):
                    session_id = config.session_id or ""
                    if not await session_manager.activate_session_async(session_id):
                        await session_manager.remove_session_async(
                            session_id,
                            remove_config=True,
                        )
                        raise ValueError(
                            f"会话实例激活失败: provider={provider_name}, name={definition_name}"
                        )
                serialized = dataclasses.asdict(config)
                serialized["platform_id"] = platform_id
                serialized["active"] = bool(payload.get("activate", False))
                serialized["runtime"] = session_manager.get_session_runtime_metadata(
                    config.session_id or ""
                )
                return 200, {"ok": True, "session": serialized}
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: POST /api/sessions

        return None

    async def _route_session_class_items(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """会话类配置项 (启停 / 详情 / 更新 / 删除, 原始 path 前缀匹配)"""
        backend = self.backend
        path_prefix = "/api/config/session-classes/"

        for suffix, enabled in (("/enable", True), ("/disable", False)):
            if method == "POST" and path.startswith(path_prefix) and path.endswith(suffix) and backend.session_class_mgr:
                name = unquote(path[len(path_prefix):-len(suffix)])
                try:
                    updated = SessionClassConfigService(backend.session_class_mgr).set_enabled(name, enabled)
                except SessionClassConfigUnavailable as e:
                    return 409, {"ok": False, "error": str(e), "code": "session_class_config_unavailable"}
                return 200, {"ok": True, "config": updated}
        # 接口: POST /api/config/session-classes/{name}/enable
        # 接口: POST /api/config/session-classes/{name}/disable

        # 接口: GET /api/config/session-classes/{name}
        if method == "GET" and path.startswith(path_prefix) and backend.session_class_mgr:
            name = unquote(path[len(path_prefix):])
            cfg = SessionClassConfigService(backend.session_class_mgr).get(name)
            if cfg is None:
                return 404, {"error": "not found"}
            return 200, cfg

        if method in {"PATCH", "PUT"} and path.startswith(path_prefix) and backend.session_class_mgr:
            name = unquote(path[len(path_prefix):])
            try:
                payload = _parse_json_object(body)
                updated = SessionClassConfigService(
                    backend.session_class_mgr,
                    reference_checker=lambda current: backend.group_resource_references("session_class", current),
                ).update(name, payload)
                return 200, {"ok": True, "config": updated}
            except ConfigInUseError as e:
                return 409, {"ok": False, "error": str(e), "code": "config_in_use", "references": e.references}
            except ConfigReferenceScanError as e:
                return 503, {"ok": False, "error": str(e), "code": "agent_reference_scan_failed", "reason": e.reason}
            except SessionClassConfigUnavailable as e:
                return 409, {"ok": False, "error": str(e), "code": "session_class_config_unavailable"}
            except Exception as e:
                return 400, {"error": str(e)}
        # 接口: PUT /api/config/session-classes/{name}

        if method == "DELETE" and path.startswith(path_prefix) and backend.session_class_mgr:
            name = unquote(path[len(path_prefix):])
            try:
                if SessionClassConfigService(
                    backend.session_class_mgr,
                    reference_checker=lambda current: backend.group_resource_references("session_class", current),
                ).delete(name):
                    return 200, {"ok": True}
                return 404, {"error": "not found"}
            except ConfigInUseError as e:
                return 409, {"ok": False, "error": str(e), "code": "config_in_use", "references": e.references}
            except ConfigReferenceScanError as e:
                return 503, {"ok": False, "error": str(e), "code": "agent_reference_scan_failed", "reason": e.reason}
            except SessionClassConfigUnavailable as e:
                return 409, {"ok": False, "error": str(e), "code": "session_class_config_unavailable"}
            except Exception as error:
                logger.error(f"[Agent 配置] 删除 session_class/{name} 失败: {error}\n{traceback.format_exc()}")
                return 400, {"error": str(error)}
        # 接口: DELETE /api/config/session-classes/{name}

        return None

    async def _route_models(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """模型配置 (集合查询 / 项创建, 更新, 删除, 原始 path 前缀匹配)"""
        backend = self.backend

        if method == "GET" and path.startswith("/api/config/models") and backend.model_config_manager:
            typ = "llm"
            qs = path.split("?", 1)[1] if "?" in path else ""
            for pair in qs.split("&"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    if k == "type":
                        typ = v
            try:
                return 200, ModelConfigService(backend.model_config_manager).list_configs(typ)
            except ValueError as e:
                return 400, {"error": str(e)}
        # 接口: GET /api/config/models?type=llm

        model_prefix = "/api/config/models/"
        # 接口: POST/PATCH/DELETE /api/config/models/{type}/{name}
        if path.startswith(model_prefix) and backend.model_config_manager:
            parts = path[len(model_prefix):].split("/", 1)
            if len(parts) != 2:
                return 404, {"error": f"unknown route: {method} {path}"}
            typ = unquote(parts[0])
            name = unquote(parts[1])
            service = ModelConfigService(backend.model_config_manager)
            try:
                if method == "POST":
                    service.create(typ, name, json.loads(body or b"{}"))
                    return 200, {"ok": True}
                if method == "PATCH":
                    service.update(typ, name, json.loads(body or b"{}"))
                    return 200, {"ok": True}
                if method == "DELETE":
                    if service.delete(typ, name):
                        return 200, {"ok": True}
                    return 404, {"error": "not found"}
            except Exception as e:
                return 400, {"error": str(e)}

        return None

    async def _route_user(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """用户管理 (列表 / 详情 / 会话列表 / 创建, 更新, 删除, 绑定, 解绑)"""
        backend = self.backend

        # 接口: GET /api/users (列表, 支持 ?limit=) / GET /api/users?user_id=xxx (详情)
        # 接口: GET /api/user/sessions?user_id=xxx
        # 接口: POST /api/user/{create|update|delete|bind|unbind}
        if path.startswith("/api/user"):
            try:
                platform_id = self._query_param(path, "platform_id") or LOCAL_PLATFORM_ID
                user_db = _platform_db_path(backend, platform_id)
                if method == "GET" and path.startswith("/api/users"):
                    user_id = self._query_param(path, "user_id")
                    if user_id:
                        return 200, user_api.get_user(user_db, user_id)
                    limit = int(self._query_param(path, "limit") or "200")
                    if not 1 <= limit <= 1000:
                        return 400, {"error": "limit 必须在 1 到 1000 之间"}
                    return 200, user_api.list_users(user_db, limit=limit)
                if method == "GET" and path.startswith("/api/user/sessions"):
                    user_id = self._query_param(path, "user_id")
                    if not user_id:
                        return 400, {"error": "缺少 user_id 参数"}
                    return 200, user_api.list_user_sessions(user_db, user_id)
                if method == "POST":
                    payload = json.loads(body or b"{}")
                    platform_id = str(payload.get("platform_id", "")).strip() or LOCAL_PLATFORM_ID
                    user_db = _platform_db_path(backend, platform_id)
                    user_id = str(payload.get("user_id", "")).strip()
                    if not user_id:
                        return 400, {"error": "缺少 user_id 参数"}
                    if path == "/api/user/create":
                        return 200, user_api.create_user(
                            user_db, user_id,
                            platform=str(payload.get("platform", "")) or platform_id,
                            nickname=str(payload.get("nickname", "")),
                        )
                    if path == "/api/user/update":
                        return 200, user_api.update_user(
                            user_db, user_id,
                            nickname=payload.get("nickname"),
                            platform=payload.get("platform"),
                        )
                    if path == "/api/user/delete":
                        return 200, user_api.delete_user(user_db, user_id)
                    if path == "/api/user/bind":
                        session_id = str(payload.get("session_id", "")).strip()
                        if not session_id:
                            return 400, {"error": "缺少 session_id 参数"}
                        return 200, user_api.bind_session(user_db, user_id, session_id)
                    if path == "/api/user/unbind":
                        session_id = str(payload.get("session_id", "")).strip()
                        if not session_id:
                            return 400, {"error": "缺少 session_id 参数"}
                        return 200, user_api.unbind_session(user_db, user_id, session_id)
            except (ValueError, KeyError, IndexError) as e:
                return 400, {"error": str(e)}

        return None

    async def _route_conversation_data(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """
        在活动实例的操作锁内查看或修改对话数据

        参数:
        - method: HTTP 方法
        - path: 请求地址
        - body: JSON 操作参数

        返回:
        - 明确的成功或失败响应, 不匹配时返回 None
        """
        if urlsplit(path).path != "/api/conversation-data" or method != "POST":
            return None
        platform = "local"
        conversation = ""
        try:
            payload = _parse_json_object(body)
            platform = payload.get("platform_id", "local")
            conversation = payload.get("conversation_id", "")
            if not isinstance(platform, str) or not platform:
                raise ValueError("缺少平台 ID")
            if not isinstance(conversation, str) or not conversation:
                raise ValueError("缺少对话 ID")
            manager = _platform_runtimes(self.backend).get(platform, (None, None))[0]
            return 200, await manage_platform_data(_platform_db_path(self.backend, platform), manager, conversation, str(payload.get("layer", "context")), payload)
        except ConversationDataConflict as error:
            logger.warning(f"[对话数据] {platform}/{conversation} 编辑冲突: {error}")
            return 409, {"error": str(error)}
        except KeyError as error:
            logger.warning(f"[对话数据] {platform}/{conversation} 数据不存在: {error}")
            return 404, {"error": str(error)}
        except (ValueError, TypeError) as error:
            logger.warning(f"[对话数据] {platform}/{conversation} 请求无效: {error}")
            return 400, {"error": str(error)}
        except Exception as error:
            logger.error(f"[对话数据] {platform}/{conversation} 操作失败: {error}\n{traceback.format_exc()}")
            return 500, {"error": "对话数据操作失败, 请查看后端日志"}

    async def _route_checkpoint(self, method: str, path: str, body: bytes) -> RouteResponse | None:
        """会话检查点 (列表 / 分支 / 血缘 / 审计 / 创建, 回滚, 重试, 分叉)"""
        backend = self.backend

        # 接口: GET /api/checkpoints?conversation=xxx
        # 接口: GET /api/checkpoint/branches?conversation=xxx
        # 接口: GET /api/checkpoint/lineage?checkpoint_id=xxx
        # 接口: GET /api/checkpoint/audit?conversation=xxx
        # 接口: POST /api/checkpoint/{create|rollback|retry|fork}
        if path.startswith("/api/checkpoint"):
            try:
                platform_id = self._query_param(path, "platform_id") or LOCAL_PLATFORM_ID
                db = _platform_db_path(backend, platform_id)
                if method == "GET" and path.startswith("/api/checkpoints"):
                    conv = self._query_param(path, "conversation")
                    return 200, checkpoint_api.list_checkpoints(db, conv)
                if method == "GET" and path.startswith("/api/checkpoint/branches"):
                    conv = self._query_param(path, "conversation")
                    return 200, checkpoint_api.list_branches(db, conv)
                if method == "GET" and path.startswith("/api/checkpoint/lineage"):
                    cid = self._query_param(path, "checkpoint_id")
                    return 200, checkpoint_api.trace_lineage(db, cid)
                if method == "GET" and path.startswith("/api/checkpoint/audit"):
                    conv = self._query_param(path, "conversation")
                    return 200, checkpoint_api.list_mutations(db, conv)
                if method == "POST":
                    payload = json.loads(body or b"{}")
                    platform_id = str(payload.get("platform_id", "")).strip() or LOCAL_PLATFORM_ID
                    db = _platform_db_path(backend, platform_id)
                    conv = str(payload.get("conversation", "")).strip()
                    if not conv:
                        return 400, {"error": "缺少 conversation 参数"}
                    if path == "/api/checkpoint/create":
                        return 200, checkpoint_api.create_checkpoint(
                            db, conv,
                            name=str(payload.get("name", "")),
                            description=str(payload.get("description", "")),
                        )
                    if path == "/api/checkpoint/rollback":
                        return 200, checkpoint_api.rollback_checkpoint(
                            db, conv, str(payload.get("checkpoint_id", ""))
                        )
                    if path == "/api/checkpoint/retry":
                        return 200, checkpoint_api.retry_checkpoint(
                            db, conv, str(payload.get("checkpoint_id", ""))
                        )
                    if path == "/api/checkpoint/fork":
                        cid = payload.get("checkpoint_id")
                        return 200, checkpoint_api.fork_checkpoint(
                            db, conv,
                            branch_name=str(payload.get("branch_name", "")),
                            checkpoint_id=str(cid) if cid else None,
                        )
            except (ValueError, KeyError, IndexError) as e:
                return 400, {"error": str(e)}

        return None
