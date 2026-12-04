"""使用会话语言服务器执行只读的定义、引用和文档符号查询"""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
import asyncio
import os
import re
import subprocess

from satrap.core.log import logger
from satrap.core.utils.TCBuilder import AsyncTool, Tool, tool_error
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.edictum import AsyncSimpleSession, SimpleSession

from .lsp_transport import LanguageServers, NavigationError
from .paths import _FileProtectionMixin, _resolve_path, _tool_environment, _tool_root


_LANGUAGES = {".py": ("python", "python"), ".pyi": ("python", "python"),
              ".ts": ("typescript", "typescript"), ".tsx": ("typescript", "typescriptreact"),
              ".js": ("typescript", "javascript"), ".jsx": ("typescript", "javascriptreact"),
              ".mts": ("typescript", "typescript"), ".cts": ("typescript", "typescript"),
              ".mjs": ("typescript", "javascript"), ".cjs": ("typescript", "javascript")}
_METHODS = {"definition": "textDocument/definition", "references": "textDocument/references",
            "document_symbols": "textDocument/documentSymbol"}
_LINES = re.compile(r"\r\n|\n|\r")
_DOCUMENT_LIMIT = 2 * 1024 * 1024
_WINDOWS_URI_DRIVE = re.compile(r"^/[A-Za-z]:/")


def _document(path: Path) -> tuple[str, str]:
    """读取有界的 UTF-8 文件 path 和原始字节版本"""
    if not path.is_file():
        raise NavigationError("invalid_document", "代码导航需要普通文件")
    with path.open("rb") as stream:
        data = stream.read(_DOCUMENT_LIMIT + 1)
    if len(data) > _DOCUMENT_LIMIT:
        raise NavigationError("document_too_large", "代码导航支持最多 2 MiB 的文件")
    return data.decode("utf-8-sig"), sha256(data).hexdigest()


def _position(text: str, line: int, column: int, encoding: str, *, public: bool = False) -> int:
    """
    在工具的字符列与 LSP 的协商编码之间转换

    参数:
    - text: 不含换行符的单行内容
    - line: 已验证的 1 基行号, 用于错误定位
    - column: 工具列从 1 开始, LSP 列从 0 开始
    - encoding: 服务器选定的 UTF-8、UTF-16 或 UTF-32
    - public: True 将 LSP 列转换成工具列, 默认使用反方向
    """
    codec, unit = ("utf-16-le", 2) if encoding == "utf-16" else (encoding, 1)
    if encoding == "utf-32":
        if public and 0 <= column <= len(text):
            return column + 1
        if not public and 1 <= column <= len(text) + 1:
            return column - 1
    elif public:
        encoded = text.encode(codec)
        if 0 <= column * unit <= len(encoded):
            return len(encoded[:column * unit].decode(codec)) + 1
    elif 1 <= column <= len(text) + 1:
        return len(text[:column - 1].encode(codec)) // unit
    raise NavigationError("invalid_position", f"第 {line} 行的列号无效")


class _CodeNavCore(_FileProtectionMixin, _ToolBase):
    """只允许查询被冻结工作区内的普通源码和可访问结果"""

    tool_name = "code_nav"
    recovery_policy = "retry"
    description = "在已配置的 Python 或 JavaScript/TypeScript 语言服务器中查定义、查引用或列文档符号，行列从 1 开始"
    params_dict = {
        "operation": {"type": "string", "enum": list(_METHODS)},
        "path": {"type": "string", "minLength": 1, "description": "相对于工作区的源码文件路径"},
        "line": {"type": "integer", "minimum": 1, "default": 1, "description": "从 1 开始的行号"},
        "column": {"type": "integer", "minimum": 1, "default": 1, "description": "从 1 开始的 Unicode 字符列"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
    }

    def __init__(self, pool: LanguageServers, commands: dict[str, tuple[str, ...]]) -> None:
        """
        绑定会话语言服务器池和宿主配置

        参数:
        - pool: 插件卸载时统一关闭的服务器池
        - commands: 按语言组选择的可信启动参数
        """
        super().__init__()
        self._pool = pool
        self._commands = commands
        self._session: SimpleSession | AsyncSimpleSession | None = None

    def _bind(self, session: SimpleSession | AsyncSimpleSession) -> None:
        """为工具绑定提供实时工作区的 session"""
        self._session = session

    @property
    def configured(self) -> bool:
        """供探索子代理筛选已配置语言服务器的导航工具"""
        return any(self._commands.values())

    def _locations(self, root: Path, source: Path, result: object, encoding: str) -> list[dict[str, Any]]:
        """
        归一化协议位置并过滤工作区外或受保护文件

        参数:
        - root: 查询使用的规范工作区
        - source: 文档符号没有显式 URI 时使用的源文件
        - result: 响应中的 Location、LocationLink 或 DocumentSymbol
        - encoding: 服务器使用的列编码
        """
        pending = list(reversed(result)) if isinstance(result, list) else [result]
        locations = {}
        documents: dict[Path, list[str]] = {}
        while pending:
            item = pending.pop()
            if not isinstance(item, dict):
                continue
            children = item.get("children")
            if isinstance(children, list):
                pending.extend(reversed(children))
            location = item.get("location", item)
            if not isinstance(location, dict):
                continue
            url = location.get("targetUri") or location.get("uri")
            span = location.get("targetSelectionRange") or location.get("selectionRange") or location.get("range")
            try:
                if url is None:
                    target = source
                elif isinstance(url, str):
                    parsed = urlsplit(url)
                    if (parsed.scheme != "file" or parsed.netloc not in ("", "localhost")
                            or parsed.query or parsed.fragment):
                        continue
                    decoded = unquote(parsed.path, errors="strict")
                    # Pyright 在 Windows 返回 file:///c%3A/... , 先解码盘符再转为本地路径
                    if os.name == "nt" and _WINDOWS_URI_DRIVE.match(decoded):
                        decoded = decoded[1:]
                    candidate = Path(decoded)
                    if not candidate.is_absolute():
                        continue
                    target = candidate.resolve()
                else:
                    continue
                if not target.is_relative_to(root) or self._protection_reason(target, root) is not None:
                    continue
                if target not in documents:
                    if len(documents) >= 512:
                        raise NavigationError("lsp_result_limit", "结果涉及超过 512 个文件, 请缩小查询范围")
                    documents[target] = _LINES.split(_document(target)[0])
                start, end = span["start"], span["end"]
                first, last = start["line"] + 1, end["line"] + 1
                lines = documents[target]
                if not 1 <= first <= last <= len(lines):
                    continue
                left = _position(lines[first - 1], first, start["character"], encoding, public=True)
                right = _position(lines[last - 1], last, end["character"], encoding, public=True)
                if first == last and right < left:
                    continue
            except NavigationError as error:
                if error.code == "lsp_result_limit":
                    raise
                continue
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                continue   # 忽略语言服务器报告的过期或不可访问位置
            name = item.get("name")
            rel = target.relative_to(root).as_posix()
            row: dict[str, Any] = {"path": rel, "line": first, "column": left, "end_line": last, "end_column": right}
            if isinstance(name, str):
                row["name"] = name
            if type(item.get("kind")) is int:
                row["kind"] = item["kind"]
            locations[(rel, first, left, last, right, name if isinstance(name, str) else "")] = row
        return [locations[key] for key in sorted(locations)]

    def _query(self, operation: str, path: str, line: int, column: int, limit: int) -> dict[str, object]:
        """
        同步当前版本并执行有界的只读导航请求

        参数:
        - operation: definition、references 或 document_symbols
        - path: 工作区内的源文件
        - line: 1 基行号
        - column: 1 基字符列号
        - limit: 返回的最大位置数
        """
        try:
            if operation not in _METHODS or any(type(value) is not int or value < 1 for value in (line, column, limit)) or limit > 500:
                raise NavigationError("invalid_arguments", "导航操作或行列与结果上限无效")
            environment = _tool_environment(self)
            root = _tool_root(self)
            target = _resolve_path(path, root)
            reason = self._protection_reason(target, root)
            if reason is not None:
                raise NavigationError("permission_denied", reason)
            family, language = _LANGUAGES.get(target.suffix.lower(), ("", ""))
            if not family:
                raise NavigationError("lsp_unsupported", "当前文件类型尚未接入代码导航")
            command = self._commands.get(family, ())
            if not command:
                raise NavigationError("lsp_unavailable", f"宿主尚未配置 {family} 语言服务器")
            text, digest = _document(target)
            uri = target.as_uri()
            server = self._pool.get(root, command)
            with server.lock:
                params: dict[str, Any] = {"textDocument": {"uri": uri}}
                if operation != "document_symbols":
                    lines = _LINES.split(text)
                    if line > len(lines):
                        raise NavigationError("invalid_position", "行号超出文件范围")
                    params["position"] = {"line": line - 1, "character": _position(lines[line - 1], line, column, server.encoding)}
                if operation == "references":
                    params["context"] = {"includeDeclaration": True}
                server.update(uri, language, text, digest)
                try:
                    raw = server.request(_METHODS[operation], params)
                except NavigationError as error:
                    if error.code in ("lsp_timeout", "lsp_unavailable"):
                        server.close()
                    raise
                locations = self._locations(root, target, raw, server.encoding)
            if environment != _tool_environment(self) or target.resolve() != target or _document(target)[1] != digest:
                raise NavigationError("stale_document", "工作区或源文件在查询期间改变")
            return {"ok": True, "locations": locations[:limit], "truncated": len(locations) > limit,
                    "document_sha256": digest, "language": language}
        except NavigationError as error:
            logger.info(f"[代码导航] 查询 {operation} 未完成: {error}")
            return tool_error(self.tool_name, str(error), error.code)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            logger.warning(f"[代码导航] 查询 {operation} 失败: {error}")
            return tool_error(self.tool_name, str(error), "lsp_query_failed")


class CodeNavTool(_CodeNavCore, Tool):
    """同步代码导航工具"""

    def execute(self, operation: str, path: str, line: int = 1, column: int = 1, limit: int = 100) -> dict[str, object]:
        """
        同步执行只读导航

        参数:
        - operation: definition、references 或 document_symbols
        - path: 工作区内文件
        - line: 1 基行号
        - column: 1 基字符列
        - limit: 最多返回的位置数
        """
        return self._query(operation, path, line, column, limit)


class AsyncCodeNavTool(_CodeNavCore, AsyncTool):
    """异步代码导航工具"""

    async def execute(self, operation: str, path: str, line: int = 1, column: int = 1, limit: int = 100) -> dict[str, object]:
        """
        在线程执行只读导航, 避免阻塞会话事件循环

        参数:
        - operation: definition、references 或 document_symbols
        - path: 工作区内文件
        - line: 1 基行号
        - column: 1 基字符列
        - limit: 最多返回的位置数
        """
        return await asyncio.to_thread(self._query, operation, path, line, column, limit)
