"""连接宿主配置的语言服务器, 复用每个工作区的有界 JSON-RPC 会话"""
from __future__ import annotations

from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any
import json
import os
import shutil
import subprocess

from satrap.core.log import logger
from satrap.core.utils.proc_env import sanitized_child_env

from .shell import _stop_shell


class NavigationError(ValueError):
    """具有稳定工具错误码的语言服务器查询失败"""

    def __init__(self, code: str, message: str) -> None:
        """保存工具回执使用的 code 和 message"""
        super().__init__(message)
        self.code = code


def parse_server_command(value: object) -> tuple[str, ...]:
    """
    解析宿主预先配置的语言服务器参数数组

    参数:
    - value: JSON 字符串数组配置, 空字符串用于禁用该语言
    """
    if value in (None, ""):
        return ()
    if not isinstance(value, str):
        raise ValueError("语言服务器命令必须为 JSON 字符串数组")
    args = json.loads(value)
    if not isinstance(args, list) or not args or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in args):
        raise ValueError("语言服务器命令必须由非空字符串组成")
    first = Path(args[0])
    if not first.is_absolute() and first.name != args[0]:
        raise ValueError("语言服务器可执行文件应为绝对路径或宿主 PATH 上的名称")
    return tuple(args)


def _resolve_command(command: tuple[str, ...]) -> tuple[str, ...]:
    """在启动时解析 command, 允许宿主在配置后安装对应语言服务器"""
    first = Path(command[0])
    if first.is_absolute():
        executable = str(first.resolve())
    else:
        directories = [part for part in os.get_exec_path() if os.path.isabs(part)]
        executable = shutil.which(first.name, path=os.pathsep.join(directories)) if directories else None
    if executable is None or not Path(executable).is_file() or Path(executable).suffix.lower() in (".bat", ".cmd"):
        raise NavigationError("lsp_unavailable", "找不到语言服务器可执行文件, Windows 脚本可通过绝对路径的解释器启动")
    return (executable, *command[1:])


class LanguageServer:
    """单个工作树上的串行 LSP 客户端, 保持打开文档和编码协商"""

    def __init__(self, root: Path, command: tuple[str, ...]) -> None:
        """
        启动可信配置指定的语言服务器并完成协议握手

        参数:
        - root: 本实例服务的规范工作区
        - command: 已解析成参数数组的可信可执行文件及参数
        """
        self.root = root
        self.encoding = "utf-16"
        self.documents: dict[str, tuple[str, int]] = {}
        self.lock = Lock()
        self._serial = 0
        self._events: Queue[dict[str, Any] | None] = Queue(maxsize=256)
        self._closed = False
        self._workspace = [{"uri": root.as_uri(), "name": root.name or "workspace"}]
        self.process = subprocess.Popen(
            _resolve_command(command), cwd=root, env=sanitized_child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt", close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        Thread(target=self._listen, daemon=True, name="satrap-lsp-reader").start()
        try:
            answer = self.request("initialize", {
                "processId": os.getpid(), "rootUri": root.as_uri(), "workspaceFolders": self._workspace,
                "capabilities": {"general": {"positionEncodings": ["utf-16", "utf-8", "utf-32"]}},
            })
            encoding = answer.get("capabilities", {}).get("positionEncoding", "utf-16") if isinstance(answer, dict) else None
            if encoding not in ("utf-16", "utf-8", "utf-32"):
                raise NavigationError("lsp_protocol_error", "语言服务器返回了不支持的位置编码")
            self.encoding = encoding
            self.notify("initialized", {})
        except BaseException:
            self.close()
            raise

    def _listen(self) -> None:
        """持续读取 stdout 上受限长度的 LSP 帧, EOF 时通知请求者"""
        stream = self.process.stdout
        assert stream is not None
        try:
            while not self._closed:
                size = None
                lines = 0
                while header := stream.readline(8193):
                    if len(header) > 8192 or lines > 16:
                        raise ValueError("LSP 帧头超过上限")
                    if header in (b"\r\n", b"\n"):
                        break
                    lines += 1
                    name, sep, value = header.partition(b":")
                    if sep and name.lower() == b"content-length":
                        size = int(value.strip())
                if not header:
                    break
                if size is None or not 0 < size <= 8 * 1024 * 1024:
                    raise ValueError("LSP 帧长度无效")
                message = json.loads(stream.read(size))
                if not isinstance(message, dict):
                    raise ValueError("LSP 响应必须为对象")
                if "id" in message:
                    self._events.put(message, timeout=1)
        except Exception as error:
            if not self._closed:
                logger.warning(f"[代码导航] 语言服务器输出中断, 工作区={self.root}: {error}")
        finally:
            try:
                self._events.put_nowait(None)
            except Exception:
                # 队列已满时请求仍可按正常时限退出
                logger.debug("[代码导航] 语言服务器响应队列已满")

    def _send(self, message: dict[str, Any]) -> None:
        """将 JSON-RPC message 写入显式 UTF-8 的二进制管道"""
        data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=True).encode("utf-8")
        stream = self.process.stdin
        if self._closed or stream is None or self.process.poll() is not None:
            raise NavigationError("lsp_unavailable", "语言服务器已退出")
        finished = Event()
        errors: list[OSError | ValueError] = []

        def write_frame() -> None:
            """在线程中写入帧, 服务器停止读入时由等待方结束进程"""
            try:
                stream.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
                stream.flush()
            except (OSError, ValueError) as error:
                errors.append(error)
            finally:
                finished.set()

        Thread(target=write_frame, daemon=True, name="satrap-lsp-writer").start()
        if not finished.wait(5):
            self.close()
            raise NavigationError("lsp_timeout", "语言服务器未及时读取请求")
        if errors:
            raise NavigationError("lsp_unavailable", "无法向语言服务器写入请求") from errors[0]

    def notify(self, method: str, params: dict[str, Any]) -> None:
        """发送不等待结果的 method 和 params"""
        self._send({"method": method, "params": params})

    def request(self, method: str, params: dict[str, Any]) -> Any:
        """
        请求 method 并处理等待期间的无副作用服务器回调

        参数:
        - method: Satrap 实现支持的固定 LSP 方法
        - params: 按当前服务器编码构造的协议参数
        """
        self._serial += 1
        tag = self._serial
        self._send({"id": tag, "method": method, "params": params})
        deadline = monotonic() + 15
        while monotonic() < deadline:
            try:
                response = self._events.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                break
            if response is None:
                raise NavigationError("lsp_unavailable", "语言服务器连接已关闭")
            callback = response.get("method")
            if callback is not None:
                request_id = response["id"]
                if callback == "workspace/configuration":
                    items = response.get("params", {}).get("items", [])
                    self._send({"id": request_id, "result": [None for _ in items]})
                elif callback == "workspace/workspaceFolders":
                    self._send({"id": request_id, "result": self._workspace})
                elif callback == "workspace/applyEdit":
                    self._send({"id": request_id, "result": {"applied": False, "failureReason": "只读代码导航"}})
                else:
                    self._send({"id": request_id, "error": {"code": -32601, "message": "Unsupported client request"}})
                continue
            if response["id"] != tag:
                continue
            if response.get("error") is not None:
                error = response["error"]
                if isinstance(error, dict) and error.get("code") == -32601:
                    raise NavigationError("lsp_unsupported", "语言服务器不支持此查询")
                raise NavigationError("lsp_query_failed", "语言服务器拒绝了此查询")
            return response.get("result")
        raise NavigationError("lsp_timeout", "等待语言服务器响应超时")

    def update(self, uri: str, language: str, text: str, digest: str) -> None:
        """
        同步已读取的文档正文, 版本序号在同一个服务器内递增

        参数:
        - uri: 源文件地址
        - language: 对应该文件的标准 LSP 语言标识
        - text: 当前文件的完整正文
        - digest: 用于跳过重复同步的内容版本
        """
        previous = self.documents.get(uri)
        if previous is None:
            if len(self.documents) >= 128:
                opened = next(iter(self.documents))
                self.notify("textDocument/didClose", {"textDocument": {"uri": opened}})
                del self.documents[opened]
            self.notify("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": language, "version": 1, "text": text,
            }})
            self.documents[uri] = digest, 1
        elif previous[0] != digest:
            version = previous[1] + 1
            self.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                                                 "contentChanges": [{"text": text}]})
            self.documents[uri] = digest, version

    def close(self) -> None:
        """回收服务器进程及它启动的工作进程"""
        self._closed = True
        if self.process.poll() is None:
            _stop_shell(self.process)
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=3)
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                stream.close()


class LanguageServers:
    """按会话持有按工作区和实际启动参数区分的服务池"""

    def __init__(self) -> None:
        """初始化空池, 实际查询时才启动语言服务器"""
        self._instances: dict[tuple[Path, tuple[str, ...]], LanguageServer] = {}
        self._lock = Lock()
        self._closed = False

    def get(self, root: Path, command: tuple[str, ...]) -> LanguageServer:
        """查询或启动 root 和 command 对应的工作区语言服务"""
        with self._lock:
            if self._closed:
                raise NavigationError("lsp_unavailable", "语言服务器池已关闭")
            key = root, command
            server = self._instances.get(key)
            if server is not None and not server._closed and server.process.poll() is None:
                return server
            if server is not None:
                server.close()
            if key not in self._instances and len(self._instances) >= 8:
                idle = next((item for item in self._instances if not self._instances[item].lock.locked()), None)
                if idle is None:
                    raise NavigationError("lsp_busy", "当前会话的语言服务器均在查询中")
                self._instances.pop(idle).close()
            server = LanguageServer(root, command)
            self._instances[key] = server
            return server

    def close(self) -> None:
        """阻止后续实例启动并回收现有语言服务器"""
        with self._lock:
            self._closed = True
            servers = list(self._instances.values())
            self._instances.clear()
        for server in servers:
            try:
                server.close()
            except (OSError, subprocess.SubprocessError) as error:
                logger.warning(f"[代码导航] 回收语言服务器失败: {error}")
