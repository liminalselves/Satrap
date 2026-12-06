"""
聊天展示层独立 HTTP + WebSocket 服务

基于共享基类 satrap.core.utils.minihttp.MiniHTTPServer, 只保留本服务特有逻辑:

与平台后端 (BackendManager) 完全隔离:
- 不初始化平台适配器 / 事件分发 / Pipeline / SessionManager / UserManager
- 仅经 ModelConfigManager 读 .satrap/config/model_config.json (与平台后端同一份配置)
- 独立端口 (默认 19872), 独立进程: python -m satrap.display.server

API (前缀 /api/chat/):
- GET  /api/chat/health                     健康检查
- GET  /api/chat/models                     LLM 配置名列表
- POST /api/chat/conversations              新建会话 {model, think, system_prompt} -> {conversation_id}
- POST /api/chat/conversations/preload      预分配 ID 并加载 Session 与插件, 不持久化空会话
- GET  /api/chat/conversations              会话列表 (display db)
- GET  /api/chat/conversations/states       实时生成与待确认状态 {generating, waiting_user}
- GET  /api/chat/history                    历史分页、过滤和统计
- POST /api/chat/history/delete             批量回收历史
- GET  /api/chat/history/trash              历史回收站
- POST /api/chat/history/trash/restore      恢复历史
- POST /api/chat/history/trash/purge        永久删除回收项
- POST /api/chat/turns/variant              切换最后一轮回复版本
- GET  /api/chat/turns?conversation=xxx     对话轮次 (含工具明细)
- POST /api/chat/send                       发送 {conversation, text, think} -> 立即返回, WS 推流
- POST /api/chat/ask-user/answer            回填 ask_user 工具等待的用户回答
- GET  /api/chat/plugins                    插件清单 (扫描 + 启用状态)
- POST /api/chat/plugins/{name}/enable      启用插件 (对活动会话即时 install)
- POST /api/chat/plugins/{name}/disable     停用插件 (对活动会话即时 uninstall)
- POST /api/chat/plugins/{name}/capability  能力独立启停 {kind, cap, enabled}
- GET  /api/chat/plugins/{name}/config      插件配置 (schema + 当前值)
- PUT  /api/chat/plugins/{name}/config      保存插件配置 {config}
- GET  /api/chat/plugins/frontend           声明式前端挂载点渲染数据
- POST /api/chat/plugins/{name}/frontend/action 触发插件声明式前端动作
- GET  /api/chat/memories?scope=xxx         列出记忆
- POST /api/chat/memories                   添加记忆 {title, content, tags, importance, scope}
- PUT  /api/chat/memories/{id}              更新记忆 {title, content, tags, importance}
- DELETE /api/chat/memories/{id}?scope=xxx  删除记忆

WebSocket:
- /ws/chat?conversation=xxx                 订阅会话实时事件 (thinking/content/tool/ask_user/turn_done)
"""
from __future__ import annotations

from urllib.parse import unquote, urlsplit, quote, parse_qs
import argparse
import asyncio
import math
import base64
import signal
import sqlite3
from typing import Any, cast
import json
import traceback

from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.config.session_overrides import OverrideConflictError
from satrap.core.config.conversation_data import ConversationDataService, ConversationDataConflict, MessagePageTooLarge
from satrap.core.config.rag_service import RagOperationError, rag_admin_request, rag_upload_document, require_stored_session
from satrap.core.config.rag_jobs import RagJobError, RagJobManager, rag_jobs_response
from satrap.core.config.model_snapshot import ModelConfigSnapshot
from satrap.core.utils.async_worker import WorkerBusyError, RAG_WORKERS, BoundedAsyncWorker
from satrap.edictum.plugin.settings import model_options
from satrap.core.utils.documents import DEFAULT_MAX_FILE_SIZE
from satrap.core.utils.minihttp import MiniHTTPServer
from satrap.core.utils.application_progress import ApplicationProgressError
from satrap.core.config.loader import ConfigLoader
from satrap.core.type.model import validate_runtime_thinking

from satrap.display.recorder import list_conversations, query_conversations
from satrap.display.plugins import ChatPluginRegistry
from satrap.display.service import ChatService
from satrap.display.settings import validate_temperature
from satrap.core.storage import StorageMaintenanceService
from satrap.core.rag import RagService

from satrap.core.log import logger
from satrap.core.telemetry.health import ServiceRuntime
from satrap.core.file_access.artifacts import CHUNK_BYTES

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 19872
CHAT_READ_WORKERS = BoundedAsyncWorker('chat-read', workers=4, capacity=32)


class ChatHTTPServer(MiniHTTPServer):
    """聊天展示层 HTTP + WS 服务器 (基于共享基类, 零依赖 asyncio)"""

    def __init__(
        self,
        service: ChatService,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
    ) -> None:
        """
        初始化 ChatHTTPServer

        参数:
        - service: 服务实例
        - host: 监听地址
        - port: 监听端口
        """
        super().__init__(
            host=host,
            port=port,
            log_errors=True,
            session_namespace="chat",
        )
        self.service = service
        self._service_runtime = ServiceRuntime("chat")
        from satrap.core.telemetry.capture import TelemetryWriter
        self._telemetry_writer: TelemetryWriter | None = None
        self._rag_jobs: RagJobManager | None = None

    async def start(self) -> None:
        """启动"""
        from satrap.core.telemetry.capture import start_service_capture

        self._telemetry_writer = await start_service_capture("chat", self._service_runtime, self.service._storage)
        try:
            await super().start()
            self._rag_jobs = RagJobManager(self.service._storage, "chat", self._service_runtime.runtime_id, lambda: ModelConfigSnapshot.read(self.service._model_cfg))
            try:
                await self._rag_jobs.start([self.service._platform_id])
            except (OSError, ValueError, sqlite3.DatabaseError) as error:
                self._rag_jobs = None
                logger.warning(f"[RAG 任务] 启动未就绪, Chat 继续提供服务: {type(error).__name__}")
        except BaseException:
            if self._telemetry_writer is not None:
                await asyncio.to_thread(self._telemetry_writer.close)
                self._telemetry_writer = None
            raise
        logger.info(f"[聊天服务] HTTP API: http://{self.host}:{self.port}")

    async def stop(self) -> None:
        """停止 HTTP 后排空采集队列, 调用方先结束聊天任务"""
        try:
            await super().stop()
        finally:
            try:
                if self._rag_jobs is not None:
                    await self._rag_jobs.close()
                    self._rag_jobs = None
            finally:
                if self._telemetry_writer is not None:
                    await asyncio.to_thread(self._telemetry_writer.close)
                    self._telemetry_writer = None

    # ---------- WebSocket 端点分发 ----------

    async def _ws_dispatch(
        self, path: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """
        按路径分发 WebSocket 端点

        参数:
        - path: 路径
        - reader: 流读取器
        - writer: 流写入器
        """
        if path.split("?", 1)[0] == "/ws/chat":
            await self._ws_chat_handler(reader, writer, path)
        else:
            await self._ws_close(writer, 1008, "unknown endpoint")

    async def _ws_chat_handler(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str
    ) -> None:
        """
        订阅会话广播, 把队列消息经 WS 推给客户端

        参数:
        - reader: 流读取器
        - writer: 流写入器
        - path: 路径
        """
        conversation_id = self._query_param(path, "conversation")
        if not conversation_id:
            await self._ws_send(writer, {"type": "error", "message": "missing conversation"})
            await self._ws_close(writer, 1008, "missing conversation")
            return

        queue = self.service.subscribe(conversation_id)
        try:
            raw_limit = self._query_param(path, 'history_limit')
            history_limit = min(100, max(1, int(raw_limit))) if raw_limit else None
            snapshot = self.service.runtime_snapshot(conversation_id, history_limit=history_limit)
            await asyncio.wait_for(self._ws_send(writer, snapshot), timeout=5.0)
            while True:
                if reader.at_eof():
                    break
                    # 等待广播消息 (带超时以便检测客户端断开)
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if msg["type"] == "resync_required":
                    await asyncio.wait_for(self._ws_send(writer, msg), timeout=5.0)
                    await asyncio.wait_for(self._ws_close(writer, 1013, "resync required"), timeout=2.0)
                    return
                if msg.get("seq", 0) <= snapshot["seq"]:
                    continue
                await asyncio.wait_for(self._ws_send(writer, msg), timeout=5.0)
        except asyncio.CancelledError:
            pass
        except asyncio.TimeoutError:
            writer.transport.abort()   # 慢客户端不能无限占用发送协程
        except Exception as e:
            logger.warning(f"[聊天服务] WS 推送异常: {e}")
        finally:
            self.service.unsubscribe(conversation_id, queue)

    # ---------- API 路由 ----------

    def _request_body_limit(self, method: str, path: str) -> int:
        """
        为文件上传单独设置 32 MiB 上限

        参数:
        - method: HTTP 方法
        - path: 请求路径

        返回:
        - 当前路由的请求体字节上限
        """
        if method == "POST" and urlsplit(path).path == "/api/chat/upload":
            return 32 * 1024 * 1024 * 4 // 3 + 65536
        if method == "POST" and urlsplit(path).path in {"/api/chat/rag/upload", "/api/chat/rag/jobs/upload"}:
            return DEFAULT_MAX_FILE_SIZE
        return super()._request_body_limit(method, path)

    async def _stream_response(self, writer: asyncio.StreamWriter, method: str, path: str, headers: dict[str, str]) -> bool:
        """
        经统一鉴权后下载当前会话附件, 路径只接受会话和不透明 ID

        参数:
        - writer: 当前 HTTP 连接
        - method: HTTP 方法
        - path: 请求路径
        - headers: 已验证来源的请求头

        返回:
        - 下载路由已处理时为 True, 其它请求返回 False
        """
        clean = urlsplit(path).path
        prefix = "/api/chat/files/"
        if method != "GET" or not clean.startswith(prefix):
            return False
        parts = clean[len(prefix):].split("/")
        origin = headers.get("origin")
        if len(parts) != 2 or not all(parts):
            self._send_json(writer, 404, {"error": "文件不存在"}, origin)
            return True
        task = asyncio.create_task(asyncio.to_thread(self.service.open_output_file, unquote(parts[0]), unquote(parts[1])))
        try:
            opened = await asyncio.shield(task)
        except asyncio.CancelledError:
            result = await asyncio.gather(task, return_exceptions=True)
            if result and isinstance(result[0], tuple):
                result[0][0].close()
                result[0][2].close()
            raise
        except (OSError, ValueError):
            self._send_json(writer, 404, {"error": "文件不存在、正在维护或已不可用"}, origin)
            return True
        stream, artifact, lease = opened
        try:
            cors = {**self._cors, **self.auth.cors_headers(origin)}
            response = {**cors, "Content-Type": "application/octet-stream", "Content-Length": str(artifact.size),
                        "Content-Disposition": "attachment; filename=download; filename*=UTF-8''" + quote(artifact.name, safe=""),
                        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", "Connection": "close"}
            writer.write(("HTTP/1.1 200 OK\r\n" + "".join(f"{key}: {value}\r\n" for key, value in response.items()) + "\r\n").encode("ascii"))
            async with asyncio.timeout(60):
                while chunk := await asyncio.to_thread(stream.read, CHUNK_BYTES):
                    writer.write(chunk)
                    await asyncio.wait_for(writer.drain(), timeout=5)
        except (OSError, TimeoutError):
            writer.transport.abort()
        finally:
            stream.close()
            lease.close()
        return True

    async def _route_model_settings(self, method: str, path: str, body: bytes) -> tuple[int, dict[str, Any]] | None:
        """
        路由整体默认和会话模型设置, 复用服务鉴权与会话互斥

        参数:
        - method: HTTP 方法
        - path: 包含会话查询参数的路径
        - body: JSON 请求正文

        返回:
        - 已确认设置或明确的冲突/失败响应, 无关路径返回 None
        """
        from satrap.core.config.document import ConfigRevisionConflict
        clean = urlsplit(path).path
        if clean not in {"/api/chat/settings", "/api/chat/model"}:
            return None
        if method not in {"GET", "PUT"}:
            return 405, {"error": "模型设置仅支持 GET 和 PUT"}
        try:
            if clean == "/api/chat/settings":
                if method == "GET":
                    return 200, dict(await self.service.get_settings())
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict) or set(payload) != {"default_model", "expected_revision"}:
                    raise ValueError("Chat 默认设置参数无效")
                return 200, dict(await self.service.set_settings(payload["default_model"], payload["expected_revision"]))
            conversation_id = self._query_param(path, "conversation")
            if not conversation_id:
                raise ValueError("缺少 conversation")
            if method == "GET":
                return 200, dict(await self.service.get_model(conversation_id))
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict) or not {"model"} <= set(payload) <= {"model", "expected_model"}:
                raise ValueError("会话模型设置参数无效")
            if not isinstance(payload["model"], str) or (payload.get("expected_model") is not None and not isinstance(payload["expected_model"], str)):
                raise ValueError("模型配置名必须是字符串")
            result = await self.service.set_model(conversation_id, payload["model"], payload.get("expected_model"))
            return (200 if result.get("ok") else 409), result
        except ConfigRevisionConflict as error:
            logger.warning(f"[Chat 模型设置] 保存冲突: {error}")
            return 409, {"error": str(error)}
        except (OSError, TypeError, ValueError, TimeoutError) as error:
            logger.warning(f"[Chat 模型设置] 读取或保存失败: {error}")
            return 400, {"error": str(error)}

    async def _route_creation(self, method: str, path: str, body: bytes) -> tuple[int, dict[str, Any]] | None:
        """
        路由正式与预加载会话创建, 未指定模型时只解析一次整体默认

        参数:
        - method: HTTP 方法
        - path: 请求路径
        - body: 创建选项 JSON

        返回:
        - 新会话 ID 或参数错误, 无关路径返回 None
        """
        clean = urlsplit(path).path
        if method != "POST" or clean not in {"/api/chat/conversations", "/api/chat/conversations/preload"}:
            return None
        try:
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("创建参数必须是对象")
            values = cast(dict[str, object], payload)
            prompt_enabled = values.get("default_agent_prompt_enabled", False)
            if not isinstance(prompt_enabled, bool):
                raise ValueError("default_agent_prompt_enabled 必须为布尔值")
            model = str(values["model"]) if values.get("model") is not None else None
            create = self.service.preload_conversation if clean.endswith("/preload") else self.service.create_conversation
            cid = await create(model=model, temperature=validate_temperature(values.get("temperature")),
                think=validate_runtime_thinking(values.get("think") or "default"), system_prompt=str(values.get("system_prompt") or "") or None,
                project_id=str(values.get("project_id") or "") or None, default_agent_prompt_enabled=prompt_enabled)
            return 200, {"ok": True, "conversation_id": cid}
        except (OSError, TypeError, ValueError) as error:
            logger.warning(f"[Chat 创建] 创建会话失败: {error}")
            return 400, {"ok": False, "error": str(error)}

    async def _route_rag_jobs(self, method: str, path: str, body: bytes) -> tuple[int, dict[str, object]]:
        """
        在 Chat 自身鉴权后处理知识库后台任务

        参数:
        - method: HTTP 方法
        - path: 包含知识库范围的请求路径
        - body: JSON 或二进制上传正文

        返回:
        - 新任务, 只读目录或稳定错误
        """
        svc = self.service
        clean = urlsplit(path).path
        try:
            query = {key: values[0] for key, values in parse_qs(urlsplit(path).query).items()}
            if query.get("platform_id", svc._platform_id) != svc._platform_id:
                raise ValueError("平台不属于当前 Chat 服务")
            session_id = query.get("session_id", "")
            if session_id and session_id not in svc._conversations:
                await RAG_WORKERS.run(require_stored_session, svc._storage.platform_db(svc._platform_id), session_id)
            service = RagService(svc._storage, svc._model_cfg, svc._platform_id, session_id)
            uploading = clean == "/api/chat/rag/jobs/upload" and method == "POST"
            payload: object = json.loads(body or b"{}") if method == "POST" and not uploading else {}
            if not isinstance(payload, dict):
                raise ValueError("请求体必须为对象")
            return await rag_jobs_response(self._rag_jobs, service, method, clean.removeprefix("/api/chat/rag"), query, cast(dict[str, object], payload), body if uploading else None)
        except RagJobError as error:
            return error.status, {"error": str(error), "code": error.code}
        except WorkerBusyError as error:
            return 503, {"error": str(error), "code": "rag_queue_full"}
        except (OSError, TypeError, ValueError, TimeoutError) as error:
            return 400, {"error": str(error), "code": "invalid_request"}

    async def _route_stored_messages(self, path: str) -> tuple[int, dict[str, object]]:
        """
        使用 Chat 自己的认证和数据库读取已保存消息

        参数:
        - path: 带会话身份的只读消息路径

        返回:
        - 存储分页, 不改变当前实例内存与编辑修订
        """
        try:
            clean = urlsplit(path).path
            identity = unquote(clean[len("/api/chat/conversations/"):-len("/messages")])
            parsed = parse_qs(urlsplit(path).query, keep_blank_values=True)
            if any(len(values) != 1 for values in parsed.values()) or set(parsed) - {"layer", "q", "role", "limit", "cursor", "order"}:
                raise ValueError("消息查询包含重复或未知参数")
            service = ConversationDataService(self.service._storage.platform_db(self.service._platform_id))
            result = await CHAT_READ_WORKERS.run(service.messages, identity, {key: values[0] for key, values in parsed.items()})
            return 200, dict(result)
        except KeyError:
            return 404, {"error": "已保存对话不存在", "code": "conversation_not_found"}
        except MessagePageTooLarge as error:
            return 413, {"error": str(error), "code": "message_too_large"}
        except WorkerBusyError as error:
            return 503, {"error": str(error), "code": "worker_busy"}
        except (sqlite3.DatabaseError, OSError, json.JSONDecodeError) as error:
            logger.error(f"[历史只读分页] 读取失败, type={type(error).__name__}")
            return 500, {"error": "已保存对话数据不可读取", "code": "storage_unavailable"}
        except (TypeError, ValueError) as error:
            return 400, {"error": str(error), "code": "invalid_request"}

    def _route_models(self, method: str, clean: str, body: bytes) -> tuple[int, dict[str, Any]] | None:
        """路由模型配置管理, 与模型列表和运行时绑定读取保持独立"""
        svc = self.service
        if method == "GET" and clean == "/api/chat/models/detail":
            return 200, svc.list_models_detail()
        if method == "POST" and clean == "/api/chat/models":
            payload = json.loads(body or b"{}")
            return 200, svc.add_model(payload)
        if clean.startswith("/api/chat/models/"):
            model_name = unquote(clean[len("/api/chat/models/"):])
            if method == "PUT":
                payload = json.loads(body or b"{}")
                return 200, svc.update_model(model_name, payload)
            if method == "DELETE":
                result = svc.delete_model(model_name)
                status = 409 if result.get("code") in {"config_in_use", "config_reference_scan_failed"} else 200
                return status, result
            return 405, {"error": f"method not allowed: {method}"}
        return None

    async def _route_plugins(
        self,
        method: str,
        path: str,
        clean: str,
        body: bytes,
    ) -> tuple[int, dict[str, Any]] | None:
        """分发 Chat 插件管理, 配置及声明式前端路由"""
        svc = self.service
        if method == "GET" and clean == "/api/chat/plugins":
            return 200, {"plugins": svc.list_plugins()}

        if method == "POST" and clean == "/api/chat/plugins/reconcile":
            try:
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict) or ("plugin_name" in payload and (not isinstance(payload["plugin_name"], str) or not payload["plugin_name"].strip())):
                    raise ValueError("plugin_name 必须是非空字符串")
                plugin_scope: dict[str, str] = {"plugin_name": payload["plugin_name"].strip()} if "plugin_name" in payload else {}
                if "operation_id" in payload:
                    return 202, self.applications.submit(payload["operation_id"], {"route": clean, **plugin_scope}, lambda: svc.reconcile_plugins(**plugin_scope))
                return 200, await svc.reconcile_plugins(**plugin_scope)
            except ApplicationProgressError as error:
                return error.status, {"error": str(error)}
            except (TypeError, ValueError) as error:
                return 400, {"error": str(error)}

        if method == "GET" and clean == "/api/chat/plugins/runtime":
            return 200, svc.plugin_runtime_snapshot()

        if method == "GET" and clean == "/api/chat/plugins/frontend":
            slot = self._query_param(path, "slot").strip() or "chat-bar"
            conversation_id = self._query_param(path, "conversation").strip()
            model_name = self._query_param(path, "model").strip()
            plugin_name = self._query_param(path, "plugin").strip()
            try:
                return 200, await svc.get_plugin_frontend_slot(
                    slot,
                    conversation_id=conversation_id,
                    model_config=model_name,
                    plugin_name=plugin_name,
                )
            except (TypeError, ValueError) as error:
                return 400, {"error": str(error)}

        if method == "POST" and clean.startswith("/api/chat/plugins/") and clean.endswith("/frontend/action"):
            rest = clean[len("/api/chat/plugins/"):-len("/frontend/action")]
            name = unquote(rest)
            if not name or "/" in name:
                return 404, {"error": f"unknown route: {method} {path}"}
            try:
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    return 400, {"error": "请求体必须是对象"}
                action_name = str(payload.get("action") or "").strip()
                if not action_name:
                    return 400, {"error": "缺少 action 参数"}
                raw_params = payload.get("params")
                if raw_params is None:
                    params: dict[str, Any] = {}
                elif isinstance(raw_params, dict):
                    params = cast(dict[str, Any], raw_params)
                else:
                    return 400, {"error": "params 必须是对象"}
                slot = str(payload.get("slot") or "chat-bar").strip() or "chat-bar"
                conversation_id = str(payload.get("conversation") or "").strip()
                model_name = str(payload.get("model") or "").strip()
                result = await svc.invoke_plugin_frontend_action(
                    name,
                    action_name,
                    params,
                    slot=slot,
                    conversation_id=conversation_id,
                    model_config=model_name,
                )
                return 200, result
            except KeyError as error:
                return 404, {"error": str(error)}
            except (json.JSONDecodeError, TypeError, ValueError) as error:
                return 400, {"error": str(error)}
            except (RuntimeError, TimeoutError) as error:
                logger.error(f"[聊天服务] 触发插件前端动作失败 ({name}): {error}")
                return 500, {"error": str(error)}

        if clean.startswith("/api/chat/plugins/") and clean.endswith("/config"):
            rest = clean[len("/api/chat/plugins/"):]
            name = unquote(rest[:rest.index("/")])
            if method == "GET":
                return 200, svc.get_plugin_config(name)
            if method == "PUT":
                payload = json.loads(body or b"{}")
                cfg = payload.get("config")
                if not isinstance(cfg, dict):
                    return 400, {"error": "缺少 config 对象"}
                return 200, await svc.save_plugin_config(
                    name,
                    dict(cast(dict[str, Any], cfg)),
                )
            return 405, {"error": f"method not allowed: {method}"}

        if method == "POST" and clean.startswith("/api/chat/plugins/"):
            rest = clean[len("/api/chat/plugins/"):]
            parts = rest.split("/")
            name = unquote(parts[0])
            action = parts[1] if len(parts) > 1 else ""
            if action == "enable":
                return 200, await svc.set_plugin_enabled(name, True)
            if action == "disable":
                return 200, await svc.set_plugin_enabled(name, False)
            if action == "capability":
                payload = json.loads(body or b"{}")
                result = await svc.set_plugin_capability(
                    name,
                    str(payload.get("kind") or ""),
                    str(payload.get("cap") or ""),
                    bool(payload.get("enabled", True)),
                )
                return (200 if result.get("ok") else 400), result
            return 404, {"error": f"unknown plugin action: {action}"}
        return None

    async def _route_workspace(self, method: str, path: str, clean: str, body: bytes) -> tuple[int, dict[str, Any]] | None:
        """处理工作区变更、安全撤销、受管 Worktree 与子代理只读/暂停路由"""
        svc = self.service
        if method == "POST" and clean == "/api/chat/worktree":
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict) or any(not isinstance(payload.get(key), str) or not payload[key]
                                                    for key in ("conversation", "worktree_id", "operation")):
                return 400, {"ok": False, "code": "invalid_request", "error": "缺少会话、工作树或操作"}
            result = await svc.manage_worktree(payload["conversation"], payload["worktree_id"], payload["operation"])
            return (200 if result.get("ok") else 400), result

        if method == "GET" and clean == "/api/chat/worktrees":
            conv = self._query_param(path, "conversation")
            if not conv:
                return 400, {"ok": False, "error": "缺少 conversation 参数"}
            try:
                return 200, await svc.list_worktrees(conv)
            except KeyError as error:
                return 404, {"ok": False, "error": str(error)}

        if method == "GET" and clean == "/api/chat/workspace/changes":
            conv = self._query_param(path, "conversation")
            if not conv:
                return 400, {"ok": False, "error": "缺少 conversation 参数"}
            scope = self._query_param(path, "scope") or "workspace"
            task_id = self._query_param(path, "task_id") or ""
            rel_path = self._query_param(path, "path") or ""
            try:
                offset = max(0, int(self._query_param(path, "offset") or 0))
            except ValueError:
                return 400, {"ok": False, "error": "offset 参数无效"}
            try:
                return 200, await svc.get_workspace_changes(
                    conv, scope=scope, task_id=task_id, path=rel_path, offset=offset,
                )
            except KeyError as error:
                return 404, {"ok": False, "error": str(error)}

        if method == "POST" and clean == "/api/chat/workspace/undo":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip() if isinstance(payload, dict) else ""
            task_id = str(payload.get("task_id") or "").strip() if isinstance(payload, dict) else ""
            operation = str(payload.get("operation") or "preview").strip() if isinstance(payload, dict) else "preview"
            preview_id = str(payload.get("preview_id") or "").strip() if isinstance(payload, dict) else ""
            if not conv or not task_id:
                return 400, {"ok": False, "code": "invalid_request", "error": "缺少 conversation 或 task_id 参数"}
            result = await svc.undo_workspace_task(conv, task_id, operation=operation, preview_id=preview_id)
            code = str(result.get("code") or result.get("error_type") or "")
            status = 200 if result.get("ok") else (409 if code in {
                "workspace_busy", "stale_preview", "undo_conflict", "not_undoable", "task_busy",
            } else 400)
            return status, result

        if method == "GET" and clean == "/api/chat/subagents":
            conv = self._query_param(path, "conversation")
            if not conv:
                return 400, {"ok": False, "error": "缺少 conversation 参数"}
            try:
                limit = max(1, min(100, int(self._query_param(path, "limit") or 30)))
            except ValueError:
                return 400, {"ok": False, "error": "limit 参数无效"}
            cursor = self._query_param(path, "cursor")
            try:
                return 200, await svc.list_subagents(conv, limit=limit, cursor=cursor)
            except KeyError as error:
                return 404, {"ok": False, "error": str(error)}

        if method == "POST" and clean == "/api/chat/subagents/pause":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip() if isinstance(payload, dict) else ""
            agent_id = str(payload.get("agent_id") or "").strip() if isinstance(payload, dict) else ""
            if not conv or not agent_id:
                return 400, {"ok": False, "error": "缺少 conversation 或 agent_id 参数"}
            result = await svc.pause_subagent(conv, agent_id)
            return (200 if result.get("ok") else 409), result

        if method == "GET" and clean.startswith("/api/chat/subagents/"):
            agent_id = unquote(clean.removeprefix("/api/chat/subagents/")).strip()
            conv = self._query_param(path, "conversation")
            if not conv or not agent_id:
                return 400, {"ok": False, "error": "缺少 conversation 或 agent_id 参数"}
            run_id = self._query_param(path, "run_id")
            try:
                result = await svc.get_subagent_detail(conv, agent_id, run_id=run_id)
            except KeyError as error:
                return 404, {"ok": False, "error": str(error)}
            return (200 if result.get("ok") else 404), result
        return None

    async def _route(self, method: str, path: str, body: bytes) -> tuple[int, dict[str, Any]]:
        svc = self.service
        operation_status = self.application_status(method, path)
        if operation_status is not None:
            return operation_status
        clean = path.split("?", 1)[0]
        if clean.startswith("/api/chat/conversations/") and clean.endswith("/settings"):
            conversation_id = clean.removeprefix("/api/chat/conversations/").removesuffix("/settings")
            if not conversation_id or "/" in conversation_id:
                return 400, {"error": "会话 ID 无效"}
            try:
                if method == "GET":
                    return 200, await svc.get_generation_settings(conversation_id)
                if method == "PATCH":
                    payload = json.loads(body or b"{}")
                    if not isinstance(payload, dict):
                        raise ValueError("会话生成参数必须为对象")
                    return 200, await svc.set_generation_settings(conversation_id, cast(dict[str, object], payload))
                return 405, {"error": "会话生成参数仅支持 GET 和 PATCH"}
            except (OSError, TypeError, ValueError) as error:
                return 400, {"error": str(error)}
        if method == "GET" and clean.startswith("/api/chat/conversations/") and clean.endswith("/messages"):
            return await self._route_stored_messages(path)
        if clean.startswith("/api/stats/") or clean == "/api/activity/local":
            from satrap.core.telemetry.api import telemetry_response

            stats = await telemetry_response(method, path, "chat", svc._storage)
            if stats is not None:
                return stats
        model_settings = await self._route_model_settings(method, path, body)
        if model_settings is not None:
            return model_settings
        creation = await self._route_creation(method, path, body)
        if creation is not None:
            return creation

        if method == "GET" and clean == "/api/chat/health":
            persisted = sum(1 for conv in svc._conversations.values() if conv.persisted)
            return 200, {
                **self._service_runtime.snapshot(),
                "ok": True,
                "conversations": persisted,
                "preloaded": len(svc._conversations) - persisted,
            }

        if method == "POST" and clean == "/api/chat/conversation-data":
            conversation = ""
            try:
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("请求体必须是对象")
                conversation = payload.get("conversation_id", "")
                result = await svc.manage_conversation_data(payload)
                if not result.get("ok"):
                    logger.warning(f"[对话数据] Chat/{conversation} 操作被拒绝: {result.get('error')}")
                    return 409, result
                return 200, result
            except ConversationDataConflict as error:
                logger.warning(f"[对话数据] Chat/{conversation} 编辑冲突: {error}")
                return 409, {"error": str(error)}
            except KeyError as error:
                logger.warning(f"[对话数据] Chat/{conversation} 数据不存在: {error}")
                return 404, {"error": str(error)}
            except (ValueError, TypeError) as error:
                logger.warning(f"[对话数据] Chat/{conversation} 请求无效: {error}")
                return 400, {"error": str(error)}
            except Exception as error:
                logger.error(f"[对话数据] Chat/{conversation} 操作失败: {error}\n{traceback.format_exc()}")
                return 500, {"error": "对话数据操作失败, 请查看 Chat 日志"}

        if clean == "/api/chat/default-agent-prompt" and method in {"GET", "PUT"}:
            conversation_id = self._query_param(path, "conversation")
            try:
                if not conversation_id:
                    raise ValueError("缺少 conversation")
                if method == "GET":
                    return 200, await svc.get_default_agent_prompt(conversation_id)
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict) or set(payload) != {"default_agent_prompt_enabled"}:
                    raise ValueError("内置提示设置参数无效")
                result = await svc.set_default_agent_prompt(conversation_id, payload["default_agent_prompt_enabled"])
                return (200 if result.get("ok") else 409), result
            except (OSError, TypeError, ValueError) as error:
                logger.warning(f"[内置提示] 设置读取或更新失败: {error}")
                return 400, {"error": str(error)}

        if clean == "/api/chat/command-history" and method in {"GET", "PUT"}:
            conversation_id = self._query_param(path, "conversation")
            try:
                if not conversation_id:
                    raise ValueError("缺少 conversation")
                if method == "GET":
                    return 200, await svc.get_command_history(conversation_id)
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict) or set(payload) != {"command_history_enabled"}:
                    raise ValueError("命令历史设置参数无效")
                result = await svc.set_command_history(conversation_id, payload["command_history_enabled"])
                return (200 if result.get("ok") else 409), result
            except (OSError, TypeError, ValueError) as error:
                logger.warning(f"[命令历史] 设置读取或更新失败: {error}")
                return 400, {"error": str(error)}

        if clean == "/api/chat/max-iterations" and method in {"GET", "PUT"}:
            conversation_id = self._query_param(path, "conversation")
            try:
                if not conversation_id:
                    raise ValueError("缺少 conversation")
                if method == "GET":
                    return 200, await svc.get_max_iterations(conversation_id)
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict) or set(payload) != {"max_iterations"}:
                    raise ValueError("最大迭代设置参数无效")
                result = await svc.set_max_iterations(conversation_id, payload["max_iterations"])
                return (200 if result.get("ok") else 409), result
            except (OSError, TypeError, ValueError) as error:
                logger.warning(f"[最大迭代] 设置读取或更新失败: {error}")
                return 400, {"error": str(error)}

        if clean == "/api/chat/approval" and method in {"GET", "PUT"}:
            conversation_id = self._query_param(path, "conversation")
            try:
                if not conversation_id:
                    raise ValueError("缺少 conversation")
                if method == "GET":
                    result = await svc.get_approval(conversation_id)
                else:
                    payload = json.loads(body or b"{}")
                    if not isinstance(payload, dict) or set(payload) != {"mode", "expected_revision"}:
                        raise ValueError("审批设置参数无效")
                    result = await svc.set_approval(conversation_id, payload["mode"], payload["expected_revision"])
                return (200 if result.get("ok") else 409), result
            except (OSError, TypeError, ValueError) as error:
                logger.warning(f"[编程审批] 设置读取或更新失败, 会话={conversation_id}, 原因={error}")
                return 400, {"error": str(error)}

        if method == "GET" and clean == "/api/chat/models":
            return 200, {"models": svc.list_models()}

        if clean == "/api/chat/plugin-model-options" and method == "GET":
            svc._model_cfg.reload()
            return 200, {"options": model_options(svc._model_cfg)}

        if clean.startswith(("/api/chat/rag/jobs", "/api/chat/rag/documents")):
            return await self._route_rag_jobs(method, path, body)

        if (clean == "/api/chat/rag" and method in {"GET", "POST"}) or (clean == "/api/chat/rag/upload" and method == "POST"):
            try:
                session_id = self._query_param(path, "session_id")
                if session_id and session_id not in svc._conversations:
                    require_stored_session(svc._storage.platform_db(svc._platform_id), session_id)
                payload = {"kb_id": self._query_param(path, "kb_id")} if method == "GET" or clean.endswith("/upload") else json.loads(body or b"{}")
                svc._model_cfg.reload()
                service = RagService(svc._storage, svc._model_cfg, svc._platform_id, session_id)
                if clean.endswith("/upload"):
                    return 200, await RAG_WORKERS.run(
                        rag_upload_document, service, self._query_param(path, "kb_id"),
                        self._query_param(path, "file_name"), body, self._query_param(path, "source"),
                    )
                return 200, await RAG_WORKERS.run(rag_admin_request, service, method, payload)
            except RagOperationError as error:
                return error.status, {"error": str(error), "stage": error.stage}
            except WorkerBusyError as error:
                return 503, {"error": str(error)}
            except (OSError, TypeError, ValueError, TimeoutError) as error:
                return 400, {"error": str(error)}

        if clean == "/api/chat/session-plugin-config" and method in {"GET", "PUT"}:
            try:
                conversation_id = self._query_param(path, "conversation_id")
                name = self._query_param(path, "plugin")
                if method == "GET":
                    return 200, svc.session_plugin_config(conversation_id, name)
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("请求体必须是对象")
                payload = cast(dict[str, Any], payload)
                revision = payload.get("expected_revision")
                if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
                    raise ValueError("expected_revision 必须是非负整数")
                return 200, await svc.save_session_plugin_config(
                    conversation_id, name, payload.get("overrides", {}), revision,
                    tool_overrides=payload.get("tool_overrides"), expected_tool_revision=payload.get("expected_tool_revision"),
                )
            except OverrideConflictError as error:
                return 409, {"error": str(error)}
            except WorkerBusyError as error:
                return 503, {"error": str(error)}
            except (TypeError, ValueError) as error:
                return 400, {"error": str(error)}

        model_management = self._route_models(method, clean, body)
        if model_management is not None:
            return model_management

        if method == "GET" and clean == "/api/chat/conversations":
            conversations = await CHAT_READ_WORKERS.run(list_conversations, db_path=svc._display_db_path)
            return 200, {"conversations": svc.attach_runtime_states(conversations)}

        if method == "GET" and clean == "/api/chat/conversations/states":
            return 200, svc.list_conversation_states()

        if method == 'GET' and clean == '/api/chat/conversations/page':
            try:
                limit = max(1, min(100, int(self._query_param(path, 'limit') or '50')))
                raw_cursor = self._query_param(path, 'cursor')
                cursor = json.loads(raw_cursor) if raw_cursor else None
                if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 2 or type(cursor[0]) not in (int, float) or not math.isfinite(float(cursor[0])) or not isinstance(cursor[1], str)):
                    raise ValueError('无效的会话分页游标')
                before = (float(cursor[0]), cursor[1]) if cursor is not None else None
                result = await CHAT_READ_WORKERS.run(query_conversations, db_path=svc._display_db_path, search=self._query_param(path, 'search'), project_id=self._query_param(path, 'project_id') or None, page_size=limit + 1, before=before, identity=self._query_param(path, 'conversation_id'))
                rows = result['items']
                selected = svc.attach_runtime_states([{**row, 'title': str(row['title'])[:100]} for row in rows[:limit]])
                next_cursor = json.dumps([selected[-1]['last_at'], selected[-1]['conversation_id']]) if len(rows) > limit else None
                return 200, {'conversations': selected, 'has_more': next_cursor is not None, 'next_cursor': next_cursor}
            except (TypeError, ValueError, json.JSONDecodeError) as error:
                return 400, {'error': str(error)}

        if method == "GET" and clean == "/api/chat/history":
            raw_days = self._query_param(path, "older_than_days")
            try:
                return 200, svc.query_history(
                    search=self._query_param(path, "search"),
                    project_id=self._query_param(path, "project_id") or None,
                    model=self._query_param(path, "model"),
                    turn_count=self._query_param(path, "turn_count") or "all",
                    older_than_days=float(raw_days) if raw_days else None,
                    page=int(self._query_param(path, "page") or 1),
                    page_size=int(self._query_param(path, "page_size") or 50),
                )
            except (TypeError, ValueError) as error:
                return 400, {"error": str(error)}
        if clean == "/api/chat/history/storage" and method in {"GET", "POST"}:
            return 200, await asyncio.to_thread(
                StorageMaintenanceService(svc._storage).session_size_snapshot,
                svc._platform_id, refresh=method == "POST",
            )
        # 接口: GET /api/chat/history

        if method == "POST" and clean == "/api/chat/history/delete":
            try:
                parsed_payload: object = json.loads(body or b"{}")
                if not isinstance(parsed_payload, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                payload = cast(dict[str, object], parsed_payload)
                raw_ids = payload.get("conversation_ids", [])
                raw_filters = payload.get("filters", {})
                if not isinstance(raw_ids, list) or not isinstance(raw_filters, dict):
                    raise ValueError("conversation_ids 必须是数组且 filters 必须是对象")
                return 200, await svc.delete_conversations(
                    mode=str(payload.get("mode") or "selected"),
                    conversation_ids=[str(item) for item in cast(list[object], raw_ids)],
                    filters=dict(cast(dict[str, Any], raw_filters)),
                    force=bool(payload.get("force", False)),
                )
            except (TypeError, ValueError) as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/chat/history/delete

        if method == "GET" and clean == "/api/chat/history/trash":
            return 200, svc.list_history_archives()
        # 接口: GET /api/chat/history/trash

        if method == "POST" and clean == "/api/chat/history/trash/restore":
            try:
                payload = json.loads(body or b"{}")
                archive_id = str(payload.get("archive_id") or "").strip()
                if not archive_id:
                    raise ValueError("archive_id 不能为空")
                return 200, svc.restore_history_archive(archive_id)
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/chat/history/trash/restore

        if method == "POST" and clean == "/api/chat/history/trash/purge":
            try:
                payload = json.loads(body or b"{}")
                archive_id = str(payload.get("archive_id") or "").strip()
                if not archive_id:
                    raise ValueError("archive_id 不能为空")
                return 200, svc.purge_history_archive(archive_id)
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
                return 400, {"error": str(error)}
        # 接口: POST /api/chat/history/trash/purge

        if method == "POST" and clean.startswith("/api/chat/conversations/") and clean.endswith("/project"):
            conv_id = unquote(clean[len("/api/chat/conversations/"):-len("/project")])
            if not conv_id:
                return 400, {"error": "缺少 conversation_id"}
            payload = json.loads(body or b"{}")
            project_id = payload.get("project_id")
            result = svc.set_conversation_project(conv_id, str(project_id) if project_id else None)
            return (200 if result.get("ok") else 400), result
        # 会话改绑项目: POST /api/chat/conversations/{id}/project  (project_id 为 null = 移出项目)

        if method == "GET" and clean == "/api/fs/browse":
            dir_path = self._query_param(path, "path") or ""
            result = svc.browse_directories(dir_path)
            return (200 if result.get("ok") else 400), result
        # 目录浏览: GET /api/fs/browse?path=xxx  (前端新建项目选择工作区; 只列子目录, 只读)

        if clean == "/api/projects":
            if method == "GET":
                return 200, {"projects": svc.list_projects()}
            if method == "POST":
                payload = json.loads(body or b"{}")
                result = svc.create_project(
                    str(payload.get("name") or ""),
                    str(payload.get("root_path") or ""),
                )
                return (200 if result.get("ok") else 400), result
        # 项目 (工作区文件夹绑定)

        if method == "DELETE" and clean.startswith("/api/projects/"):
            project_id = unquote(clean[len("/api/projects/"):])
            if not project_id:
                return 400, {"error": "缺少 project_id"}
            return 200, svc.delete_project(project_id)
        # 接口: DELETE /api/projects/{id}  (仅解绑会话, 不动磁盘)

        if method == "DELETE" and clean.startswith("/api/chat/conversations/"):
            conv_id = unquote(clean[len("/api/chat/conversations/"):])
            if not conv_id:
                return 400, {"error": "缺少 conversation_id"}
            try:
                return 200, await svc.delete_conversation(conv_id)
            except ValueError as error:
                return 409, {"error": str(error)}
        # 接口: DELETE /api/chat/conversations/{id}

        if method == 'GET' and clean == '/api/chat/turns/page':
            conversation = self._query_param(path, 'conversation')
            if not conversation:
                return 400, {'error': '缺少 conversation 参数'}
            try:
                limit = max(1, min(100, int(self._query_param(path, 'limit') or '50')))
                before_text = self._query_param(path, 'before')
                before = int(before_text) if before_text else None
                rows = await CHAT_READ_WORKERS.run(svc.list_turns, conversation, limit=limit + 1, before=before, latest=True, all_variants=False)
                selected = rows[-limit:]
                return 200, {'turns': selected, 'has_more': len(rows) > limit,
                             'next_before': selected[0]['turn_index'] if selected else None}
            except (TypeError, ValueError) as error:
                return 400, {'error': str(error)}

        if method == "GET" and clean == "/api/chat/turns":
            conv = self._query_param(path, "conversation")
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            return 200, {"turns": await CHAT_READ_WORKERS.run(svc.list_turns, conv)}

        if method == "POST" and clean == "/api/chat/send":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            text = str(payload.get("text") or "")
            think = payload.get("think")
            attachments = payload.get("attachments")   # 返回类型: list[dict] | None
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            # think 缺省 (None) 时由 ChatService 用会话默认
            if think is not None:
                try:
                    think = validate_runtime_thinking(think)
                except ValueError as error:
                    logger.warning(f"[Chat 发送] 非法思考强度: {error}")
                    return 400, {"error": str(error), "code": "invalid_request"}
            preload_settings = {
                key: payload[key]
                for key in ("model", "temperature", "system_prompt", "project_id", "approval_mode", "command_history_enabled", "max_iterations", "default_agent_prompt_enabled")
                if key in payload
            }
            result = await svc.send(
                conv,
                text,
                think=think,
                attachments=attachments,
                preload_settings=preload_settings,
                expected_model=str(payload["expected_model"]) if payload.get("expected_model") is not None else None,
                workspace_mode=str(payload.get("workspace_mode", "shared")),
                base_ref=str(payload["base_ref"]) if payload.get("base_ref") is not None else None,
            )
            return (200 if result.get("ok") else 400), result

        if method == "POST" and clean == "/api/chat/steer":
            payload = json.loads(body or b"{}")
            steer_fields = ("conversation", "client_message_id", "text")
            if (not isinstance(payload, dict) or any(not isinstance(payload.get(key), str) for key in steer_fields)
                    or not payload["conversation"].strip() or type(payload.get("expected_turn_id")) is not int
                    or type(payload.get("expected_variant_index")) is not int):
                return 400, {"ok": False, "code": "invalid_request", "error": "缺少或无效的会话、轮次版本及补充消息"}
            result = svc.steer(payload["conversation"].strip(), payload["expected_turn_id"],
                               payload["expected_variant_index"], payload["client_message_id"], payload["text"])
            return (200 if result.get("ok") else 400 if result.get("code") == "invalid_request" else 409), result

        workspace_route = await self._route_workspace(method, path, clean, body)
        if workspace_route is not None:
            return workspace_route

        if method == "POST" and clean == "/api/chat/ask-user/answer":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            request_id = str(payload.get("request_id") or "").strip()
            answer = str(payload.get("answer") or "")
            if not conv or not request_id:
                return 400, {"error": "缺少 conversation / request_id 参数"}
            result = svc.answer_user_input(conv, request_id, answer)
            return (200 if result.get("ok") else 400), result
        # ask_user 工具回答回填

        if method == "GET" and clean == "/api/chat/media":
            conversation = self._query_param(path, "conversation")
            source = self._query_param(path, "source")
            if not conversation or not source:
                return 400, {"error": "缺少 conversation / source 参数"}
            try:
                return 200, await asyncio.to_thread(svc.preview_media, conversation, source)
            except (ValueError, OSError) as error:
                return 400, {"error": str(error)}

        if method == "POST" and clean == "/api/chat/upload":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            file_name = str(payload.get("file_name") or "")
            file_data_b64 = str(payload.get("file_data") or "")
            if not conv or not file_name or not file_data_b64:
                return 400, {"error": "缺少 conversation / file_name / file_data"}
            try:
                file_data = base64.b64decode(file_data_b64)
            except Exception:
                return 400, {"error": "file_data base64 解码失败"}
            try:
                return 200, await asyncio.to_thread(svc.save_upload, conv, file_name, file_data)
            except (OSError, ValueError) as error:
                logger.warning(f"[媒体上传] 无法保存: {error}")
                return 400, {"error": str(error)}
        # 文件上传

        if method == "GET" and clean == "/api/chat/runs":
            conv = self._query_param(path, "conversation")
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            try:
                result = await svc.list_runs(conv, limit=int(self._query_param(path, "limit") or 20), cursor=self._query_param(path, "cursor") or None, unfinished=self._query_param(path, "unfinished") == "true")
            except ValueError as error:
                return 400, {"ok": False, "error": str(error)}
            return (200 if result.get("ok") else 404), result

        if method == "POST" and clean == "/api/chat/runs/action":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            run_id = str(payload.get("run_id") or "").strip()
            if not conv or not run_id:
                return 400, {"error": "缺少 conversation 或 run_id 参数"}
            agent_id = payload.get("agent_id", "")
            if not isinstance(agent_id, str):
                return 400, {"ok": False, "error": "agent_id 必须是文本"}
            if agent_id:
                result = await svc.manage_run(conv, run_id, str(payload.get("action") or ""),
                                              str(payload.get("step_id") or ""), agent_id=agent_id)
            else:
                result = await svc.manage_run(conv, run_id, str(payload.get("action") or ""), str(payload.get("step_id") or ""))
            return (200 if result.get("ok") else 409), result

        if method == "POST" and clean == "/api/chat/retry":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            think = payload.get("think")
            if think is not None:
                try:
                    think = validate_runtime_thinking(think)
                except ValueError as error:
                    logger.warning(f"[Chat 重试] 非法思考强度: {error}")
                    return 400, {"error": str(error), "code": "invalid_request"}
            result = await svc.retry(conv, think=think,
                                     expected_model=str(payload["expected_model"]) if payload.get("expected_model") is not None else None)
            return (200 if result.get("ok") else 400), result
        # 重试与分支

        if method == "POST" and clean == "/api/chat/turns/variant":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            try:
                turn_index = int(payload["turn_index"])
                variant_index = int(payload["variant_index"])
            except (KeyError, TypeError, ValueError):
                return 400, {"error": "turn_index 和 variant_index 必须是整数"}
            result = await svc.select_variant(conv, turn_index, variant_index)
            return (200 if result.get("ok") else 409), result

        if method == "POST" and clean == "/api/chat/fork":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            turn_index = int(payload.get("turn_index") or 0)
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            result = await svc.fork(conv, turn_index)
            return (200 if result.get("ok") else 400), result

        if method == "POST" and clean == "/api/chat/cancel":
            payload = json.loads(body or b"{}")
            conv = str(payload.get("conversation") or "").strip()
            if not conv:
                return 400, {"error": "缺少 conversation 参数"}
            result = await svc.cancel(conv)
            return (200 if result.get("ok") else 400), result
        # 取消生成

        if clean.startswith("/api/chat/plugins"):
            plugin_resp = await self._route_plugins(method, path, clean, body)
            if plugin_resp is not None:
                return plugin_resp

        if method == "GET" and clean == "/api/chat/memories":
            scope = self._query_param(path, "scope")
            return 200, svc.list_memories(scope)
        # 接口: GET /api/chat/memories?scope=xxx

        if method == "POST" and clean == "/api/chat/memories":
            payload = json.loads(body or b"{}")
            title = str(payload.get("title") or "").strip()
            content = str(payload.get("content") or "").strip()
            if not title or not content:
                return 400, {"error": "title 与 content 不能为空"}
            return 200, svc.add_memory(
                title, content,
                tags=str(payload.get("tags") or ""),
                importance=int(payload.get("importance") or 1),
                scope=str(payload.get("scope") or ""),
            )
        # 接口: POST /api/chat/memories

        if clean.startswith("/api/chat/memories/"):
            memory_id = unquote(clean[len("/api/chat/memories/"):])
            if method == "PUT":
                payload = json.loads(body or b"{}")
                fields: dict[str, Any] = {}
                for key in ("title", "content", "tags", "importance"):
                    if key in payload:
                        fields[key] = payload[key]
                scope = str(payload.get("scope") or "")
                return 200, svc.update_memory(memory_id, scope=scope, **fields)
            if method == "DELETE":
                scope = self._query_param(path, "scope")
                return 200, svc.delete_memory(memory_id, scope=scope)
            return 405, {"error": f"method not allowed: {method}"}
        # 接口: PUT /api/chat/memories/{id}  /  DELETE /api/chat/memories/{id}?scope=xxx

        return 404, {"error": f"unknown route: {method} {path}"}


# ---------- 入口 ----------

async def _run(host: str, port: int) -> None:
    backend_config = ConfigLoader.autodetect()
    model_cfg = ModelConfigManager(storage_path=backend_config.model_config_path)
    plugins = ChatPluginRegistry()
    service = ChatService(
        model_cfg,
        plugins,
        workspace_roots=backend_config.workspace_roots,
    )
    server = ChatHTTPServer(service, host=host, port=port)
    await server.start()
    print(f"Satrap 聊天服务已启动: http://{host}:{port} (按 Ctrl+C 停止)")

    stop = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in ("SIGINT", "SIGTERM"):
        try:
            loop.add_signal_handler(getattr(signal, sig), stop.set)
        except (NotImplementedError, AttributeError):
            pass
    try:
        await stop.wait()
    finally:
        await service.close()
        await server.stop()
        logger.info("[聊天服务] 已停止")


def main() -> None:
    """执行 `main` 操作"""
    logger.set_service("chat")
    parser = argparse.ArgumentParser(description="Satrap 聊天展示层服务")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
