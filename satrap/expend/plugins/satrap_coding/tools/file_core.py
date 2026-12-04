"""
编程插件文件读取和待办工具的共用业务实现

统一参数校验, 工作区路径保护和内容读取, 供同步与异步工具入口复用
"""

from __future__ import annotations
from collections.abc import Iterator
from fnmatch import fnmatch
from functools import partial
from itertools import chain
from threading import Lock
from pathlib import Path
from typing import Any
import os
import re
import stat
import sys

from pathspec import GitIgnoreSpec
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

from satrap.expend.plugins.satrap_coding.state import load_todos, normalize_todo_item, save_todos
from satrap.core.file_access.reads import FileRead, prepare_file_read, read_error
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.core.utils.TCBuilder import ToolFailureText
from .approval import _parse_integer_argument
from .file_snapshot import ReadPage, read_file_page
from .git_read import git_ignores_case
from .project_instructions import scoped_project_instructions
from .subagent_context import background_exploration
from .paths import (
    _tool_root,
    _full_access,
    _resolve_path,
    _resolve_grep_file,
    _FileProtectionMixin,
    _tool_environment,
    _session_sandbox_root,
)


class _ReadFileToolCore(_FileProtectionMixin, _ToolBase):
    """分页读取单个文件, 目录外读取使用宿主审批"""

    recovery_policy = "retry"

    tool_name = "read_file"
    description = "分页读取代码或纯文本及目标的目录级 AGENTS.md，行号从 1 开始，修改前取得 read_version。文档和媒体使用 read_document（若有）"
    params_dict = {
        "path": {"type": "string", "minLength": 1, "description": "文件路径，绝对路径或相对工作区"},
        "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "从 0 开始的行偏移"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200, "description": "最多读取多少行"},
    }

    def __init__(self) -> None:
        """初始化 ReadFileTool"""
        super().__init__()

    def _prepare_read(self, path: str, offset: int, limit: int) -> tuple[FileRead, Path, int, int]:
        """
        校验分页并固定宿主文件读取目标

        参数:
        - path: 文件路径, 相对路径基于工作区
        - offset: 起始行偏移
        - limit: 最大返回行数

        返回:
        - 读取计划, 同一次请求的工作区及规范化分页参数; 非法参数或保护路径抛出异常
        """
        from . import _SYSTEM_PROTECTED_ROOT

        start, error = _parse_integer_argument(offset, "offset", minimum=0, maximum=10_000_000)
        if error is not None or start is None:
            raise ValueError(error or "offset 无效")
        page_size, error = _parse_integer_argument(limit, "limit", minimum=1, maximum=2000)
        if error is not None or page_size is None:
            raise ValueError(error or "limit 无效")
        environment = _tool_environment(self)
        root = _tool_root(self)
        read = prepare_file_read(
            self, path, workspace=root, environment=environment,
            current_environment=lambda: _tool_environment(self),
            parameters={"offset": start, "limit": page_size},
            sandbox_root=_session_sandbox_root(getattr(self, "_session", None), self.sandbox_root),
            system_root=_SYSTEM_PROTECTED_ROOT,
        )
        if background_exploration.get() and read.external:
            raise PermissionError("后台探索只能读取会话工作区、上传目录和会话沙箱内的文件")
        return read, root, start, page_size

    def _read_scoped_page(self, target: Path, root: Path, start: int, page_size: int) -> tuple[ReadPage, str]:
        """
        在同一个文件读取权限检查内取得文件分页和适用的项目指令

        参数:
        - target: 已通过当前读取计划权限校验的规范文件路径
        - root: 当前读取计划使用的工作区根
        - start: 本页的 0 基行偏移
        - page_size: 本页最大行数

        返回:
        - 待渲染的文件分页及目录指令附录, 工作区外文件的附录为空
        """
        page = read_file_page(target, start, page_size)
        instructions = scoped_project_instructions(
            root, target.parent, partial(self._protection_reason, root=root), exclude=target,
        )
        return page, instructions

    def _execute(self, path: str, offset: int = 0, limit: int = 200) -> str:
        """
        同步审批并读取本次固定文件

        参数:
        - path: 文件路径
        - offset: 起始行偏移, 默认 0
        - limit: 返回行数, 默认 200

        返回:
        - 分页结果; 无批准或目标失效时返回明确错误
        """
        try:
            read, root, start, page_size = self._prepare_read(path, offset, limit)
            page, instructions = read.read_sync(lambda target: self._read_scoped_page(target, root, start, page_size))
            return page.render(read.session) + instructions
        except Exception as error:
            return read_error(error)


class _ListDirToolCore(_FileProtectionMixin, _ToolBase):
    """列出工作区内目录内容"""

    recovery_policy = "retry"

    tool_name = "list_dir"
    description = "查看目录内容及适用的目录级 AGENTS.md；新建文件前查看其所在目录，不传 path 时列出工作区根目录"
    params_dict = {
        "path": {"type": "string", "default": "", "description": "目录路径；省略表示工作区根目录"},
    }

    def _execute(self, path: str = "") -> str:
        """
        执行

        参数:
        - path: 路径

        返回:
        - str: 执行
        """
        try:
            root = _tool_root(self)
            base = _resolve_path(path, root, full_access=_full_access(self)) if path else root
        except ValueError as e:
            return ToolFailureText(f"错误: {e}", {"error_type": "invalid_path"})
        reason = self._protection_reason(base, root)
        if reason is not None:
            return ToolFailureText(f"拒绝读取: {reason}", {"error_type": "permission_denied"})
        if not base.is_dir():
            return ToolFailureText(f"错误: 目录不存在: {base}", {"error_type": "not_found"})
        entries = sorted(base.iterdir())
        lines = [f"{base}/:"]
        for entry in entries[:200]:
            tag = "/" if entry.is_dir() else ""
            lines.append(f"  {entry.name}{tag}")
        if len(entries) > 200:
            lines.append(f"  ... 共 {len(entries)} 项")
        instructions = scoped_project_instructions(root, base, partial(self._protection_reason, root=root))
        return "\n".join(lines) + instructions


class _GlobFilesToolCore(_FileProtectionMixin, _ToolBase):
    """按 glob 模式搜索工作区内文件"""

    recovery_policy = "retry"

    tool_name = "glob_files"
    description = "按 glob 模式查找文件名，例如 **/*.py；搜索文件内容用 grep_files"
    params_dict = {
        "pattern": {"type": "string", "minLength": 1, "description": "glob 模式，默认相对工作区"},
    }

    def _execute(self, pattern: str) -> str:
        """
        执行

        参数:
        - pattern: 匹配模式

        返回:
        - str: 执行
        """
        root = _tool_root(self)
        base, search = root, pattern
        if Path(pattern).is_absolute():
            if not _full_access(self):
                return "错误: 绝对 glob 路径需要 full-access"
            parts = Path(pattern).parts
            index = next((i for i, part in enumerate(parts) if any(c in part for c in "*?[")), len(parts) - 1)
            base, search = Path(*parts[:index]), str(Path(*parts[index:]))
        matches = [
            str(p.relative_to(root) if p.is_relative_to(root) else p).replace(os.sep, "/")
            for p in base.glob(search)
            if p.is_file()
            and (_full_access(self) or p.resolve().is_relative_to(root))
            and self._protection_reason(p, root) is None
        ]
        matches.sort()
        if not matches:
            return "未找到匹配文件"
        return "\n".join(matches[:100]) + (
            f"\n... 共 {len(matches)} 个" if len(matches) > 100 else ""
        )


class _GrepFilesToolCore(_FileProtectionMixin, _ToolBase):
    """正则搜索工作区内文件内容"""

    recovery_policy = "retry"

    tool_name = "grep_files"
    description = "用正则分页搜索文件内容，默认遵守 .gitignore；结果截断时使用返回的 next_offset"
    params_dict = {
        "pattern": {"type": "string", "minLength": 1, "description": "正则表达式"},
        "path": {"type": "string", "default": "", "description": "搜索目录或单个文件；省略表示工作区根目录"},
        "glob": {"type": "string", "default": "", "description": "文件过滤模式，例如 *.py；省略表示全部文件"},
        "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "从 0 开始的匹配结果偏移"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100, "description": "本页最多返回的匹配数"},
        "include_ignored": {"type": "boolean", "default": False, "description": "包含被 .gitignore 排除的文件，保护路径仍跳过"},
    }

    def _execute(
        self, pattern: str, path: str = "", glob: str = "",
        offset: int = 0, limit: int = 100, include_ignored: bool = False,
    ) -> str:
        """
        执行

        参数:
        - pattern: 匹配模式
        - path: 搜索目录或单个文件, 默认工作区根
        - glob: 文件匹配模式, 单文件时匹配文件名, 默认不额外过滤
        - offset: 跳过的匹配行数
        - limit: 本页最多返回的匹配数
        - include_ignored: 是否包含被 .gitignore 排除的文件

        返回:
        - str: 匹配行及下一页偏移, 路径错误携带结构化失败状态
        """
        start, error = _parse_integer_argument(offset, "offset", minimum=0, maximum=sys.maxsize)
        if start is None or error is not None:
            return error or "错误: offset 无效"
        page_size, error = _parse_integer_argument(limit, "limit", minimum=1, maximum=500)
        if page_size is None or error is not None:
            return error or "错误: limit 无效"
        next_offset = start + page_size
        if not isinstance(include_ignored, bool):
            return "错误: include_ignored 必须是布尔值"
        try:
            root = _tool_root(self)
            full_access = _full_access(self)
            base = _resolve_path(path, root, full_access=full_access) if path else root
        except (OSError, RuntimeError, ValueError) as e:
            return ToolFailureText(f"错误: {e}", {"error_type": "invalid_path"})
        reason = self._protection_reason(base, root)
        if reason is not None:
            return ToolFailureText(f"错误: {reason}", {"error_type": "permission_denied"})
        try:
            mode = base.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            return ToolFailureText(f"错误: 搜索路径不存在: {base}", {"error_type": "not_found"})
        except OSError as e:
            return ToolFailureText(f"错误: 无法访问搜索路径 {base}: {e}", {"error_type": "read_failed"})
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            return ToolFailureText(f"错误: 搜索路径必须是普通文件或目录: {base}", {"error_type": "invalid_path"})
        single_file = base if stat.S_ISREG(mode) else None
        directory = single_file.parent if single_file is not None else base
        try:
            regex = re.compile(pattern)
        except re.error as e:
            return f"错误: 正则无效: {e}"
        glob_parts = Path(glob).parts if glob else ()
        if glob and (not glob_parts or Path(glob).anchor or glob.endswith(("/", os.sep))):
            return "未找到匹配内容"
        hits: list[str] = []
        try:
            for path_entry in self._search_files(directory, root, full_access, include_ignored, single_file=single_file):
                if glob_parts and not self._matches_glob(path_entry.relative_to(directory).parts, glob_parts):
                    continue
                resolved = _resolve_grep_file(path_entry, root, full_access=full_access)
                if resolved is None or self._protection_reason(resolved, root) is not None:
                    if single_file is not None:
                        return ToolFailureText(f"错误: 无法读取搜索文件: {path_entry}", {"error_type": "read_failed"})
                    continue
                try:
                    with resolved.open(encoding="utf-8", errors="ignore") as stream:
                        lines = chain.from_iterable(map(str.splitlines, stream))
                        for lineno, line in enumerate(lines, start=1):
                            if not regex.search(line):
                                continue
                            if start:
                                start -= 1
                                continue
                            if len(hits) == page_size:
                                return "\n".join(hits) + f"\n... 结果截断, next_offset={next_offset}"
                            label = path_entry.relative_to(root) if path_entry.is_relative_to(root) else path_entry
                            hits.append(f"{label}:{lineno}: {line[:200]}")
                except OSError:
                    if single_file is not None:
                        raise
        except (OSError, ValueError) as e:
            return ToolFailureText(f"错误: 无法搜索 {base}: {e}", {"error_type": "read_failed"})
        return "\n".join(hits) or "未找到匹配内容"

    @staticmethod
    def _matches_glob(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
        """
        按递归 glob 方式从任意目录层级匹配路径, ** 可跨零个或多个层级

        参数:
        - parts: 文件相对搜索目录的路径片段
        - pattern: 文件过滤模式的路径片段
        """
        positions = set(range(len(parts)))
        for segment in pattern:
            if not positions:
                return False
            if segment == "**":
                positions = set(range(min(positions), len(parts) + 1))
            else:
                positions = {i + 1 for i in positions if i < len(parts) and fnmatch(parts[i], segment)}
        return len(parts) in positions

    def _search_files(
        self, base: Path, root: Path, full_access: bool, include_ignored: bool,
        *, single_file: Path | None = None,
    ) -> Iterator[Path]:
        """
        按目录条目名称顺序遍历, 从工作区根继承 .gitignore 并在下钻前应用保护规则

        参数:
        - base: 本次搜索的起始目录
        - root: 当前工具工作区根, 用于继承规则和判断访问范围
        - full_access: 是否允许显式搜索工作区外目录
        - include_ignored: 是否跳过 .gitignore 匹配
        - single_file: 只搜索 base 下的指定文件, None 表示递归目录
        """
        ignore_case = not include_ignored and git_ignores_case(root if base.is_relative_to(root) else base)

        def ignore_pattern(line: str) -> GitIgnoreSpecPattern:
            """按 Git 工作树的设置编译单条规则, 保留字符类和取反语义"""
            pattern = GitIgnoreSpecPattern(line)
            if ignore_case and pattern.regex is not None:
                flags = (pattern.regex.flags & ~re.UNICODE) | re.IGNORECASE | re.ASCII
                regex = re.compile(pattern.regex.pattern, flags)
                return GitIgnoreSpecPattern(regex, include=pattern.include)
            return pattern

        def extend_rules(directory: Path, rules: tuple[tuple[Path, GitIgnoreSpec], ...]) -> tuple[tuple[Path, GitIgnoreSpec], ...]:
            """追加本目录的忽略规则, 忽略规则文件本身不能经由链接读取"""
            source = directory / ".gitignore"
            if include_ignored or source.is_symlink() or not source.is_file():
                return rules
            if self._protection_reason(source, root) is not None:
                return rules
            try:
                with source.open(encoding="utf-8-sig", errors="surrogateescape") as stream:
                    patterns = [pattern for pattern in map(ignore_pattern, stream) if pattern.include is not None]
                # 直接传入已编译规则, 避免不同 PathSpec 版本对规则工厂的类型限制
                return (*rules, (directory, GitIgnoreSpec(patterns))) if patterns else rules
            except (OSError, ValueError) as e:
                raise ValueError(f"无法读取忽略规则 {source}: {e}") from e

        def is_ignored(candidate: Path, rules: tuple[tuple[Path, GitIgnoreSpec], ...], *, directory: bool) -> bool:
            """由最深且对候选路径有明确匹配的规则决定是否忽略"""
            suffix = "/" if directory else ""
            for origin, spec in reversed(rules):
                match = spec.check_file(candidate.relative_to(origin).as_posix() + suffix)
                if match.include is not None:
                    return match.include
            return False

        def walk(directory: Path, inherited: tuple[tuple[Path, GitIgnoreSpec], ...]) -> Iterator[Path]:
            """在当前目录读取规则, 然后按名称顺序递归处理允许访问的条目"""
            rules = extend_rules(directory, inherited)
            try:
                entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
            except OSError:
                if directory == base:
                    raise
                return
            for entry in entries:
                try:
                    resolved = entry.resolve()
                    if (not full_access and not resolved.is_relative_to(root)) or self._protection_reason(resolved, root):
                        continue
                    is_directory = entry.is_dir()
                except (OSError, RuntimeError):
                    continue
                if is_ignored(entry, rules, directory=is_directory):
                    continue
                if is_directory:
                    if resolved == entry and not entry.is_symlink():
                        yield from walk(entry, rules)
                else:
                    yield entry

        rules: tuple[tuple[Path, GitIgnoreSpec], ...] = ()
        if not include_ignored and base.is_relative_to(root):
            directory = root
            for part in base.relative_to(root).parts:
                rules = extend_rules(directory, rules)
                directory /= part
                if is_ignored(directory, rules, directory=True):
                    return
        if single_file is None:
            yield from walk(base, rules)
        elif not is_ignored(single_file, extend_rules(base, rules), directory=False):
            yield single_file


class _TodoWriteToolCore(_ToolBase):
    """任务清单: 多步任务跟踪 (会话级状态)"""

    tool_name = "todo_write"
    description = "管理多步任务清单：add 添加，start 开始，done 完成，fail 标记失败，skip 跳过，list 查看，clear 清空"
    params_dict = {
        "operation": {
            "type": "string",
            "enum": ["add", "start", "done", "fail", "skip", "list", "clear"],
            "description": "要执行的操作",
        },
        "item": {
            "anyOf": [{"type": "string"}, {"type": "array", "minItems": 1, "items": {"type": "string"}}],
            "description": "operation=add 时填写单条非空任务文本, 或按添加顺序填写非空任务文本数组",
        },
        "index": {"type": "integer", "minimum": 1, "description": "任务序号，从 1 开始；operation=start|done|fail|skip 时填写"},
    }

    _STATUS_LABELS = {
        "start": ("in_progress", "已开始"),
        "done": ("done", "已完成"),
        "fail": ("failed", "已标记失败"),
        "skip": ("skipped", "已跳过"),
    }
    _LIST_GLYPHS = {
        "pending": " ",
        "in_progress": "~",
        "done": "x",
        "failed": "!",
        "skipped": "-",
    }

    def __init__(self, todos: dict[str, Any], todos_path: Path | None = None) -> None:
        """
        初始化 TodoWriteTool

        参数:
        - todos: 当前会话的清单状态, items 保存有序任务条目
        - todos_path: 可选的持久化文件路径 (todos.json)
        """
        super().__init__()
        self.todos = todos
        self._todos_path = todos_path
        self._lock = Lock()
        """串行化同一工具的清单操作, 使批量追加和返回序号始终一致"""

    def _sync_from_disk(self) -> list[dict[str, Any]]:
        """同步前端点击或同会话其他工具写入的持久化任务状态"""
        items: list[dict[str, Any]] = self.todos["items"]
        if self._todos_path is not None and self._todos_path.exists():
            items[:] = load_todos(self._todos_path)
        return items

    def _persist_and_notify(self, items: list[dict[str, Any]]) -> None:
        """将任务变更原子写入磁盘并通知宿主刷新前端挂载点"""
        save_todos(self._todos_path, items)
        host = getattr(self, "_plugin_host", None)
        ui = getattr(host, "ui", None) if host is not None else None
        if ui is not None:
            ui.notify("chat-sidebar", "chat-dock")

    def _execute(self, operation: str, item: str | list[str] = "", index: int = 0) -> str:
        """
        执行会话内任务清单操作

        参数:
        - operation: 清单操作, 支持 add, start, done, fail, skip, list, clear
        - item: add 使用的单条文本或非空文本数组, 按输入顺序追加, 默认空字符串
        - index: start/done/fail/skip 使用的任务序号, 从 1 开始, 默认 0 表示未提供

        返回:
        - 操作结果或参数错误说明, 批量添加成功时逐行返回任务序号和内容
        """
        op = (operation or "").strip().lower()
        with self._lock:
            items = self._sync_from_disk()
            if op == "add":
                entries = [item] if isinstance(item, str) else item
                if not isinstance(entries, list) or not entries or any(
                    not isinstance(text, str) or not text.strip() for text in entries
                ):
                    return "用法: todo_write operation=add item=<非空任务文本或非空任务文本数组>"
                added: list[dict[str, Any]] = []
                for offset, text in enumerate(entries, len(items) + 1):
                    normalized = normalize_todo_item(
                        {"text": text.strip(), "done": False, "status": "pending"},
                        fallback_id=f"todo-{offset}",
                    )
                    if normalized is not None:
                        added.append(normalized)
                first = len(items) + 1
                items.extend(added)
                self._persist_and_notify(items)
                return "\n".join(f"任务已添加 ({number}): {entry['text']}" for number, entry in enumerate(added, first))
            if op in self._STATUS_LABELS:
                parsed_index, error = _parse_integer_argument(
                    index,
                    "index",
                    minimum=1,
                    maximum=max(1, len(items)),
                )
                if error is not None or parsed_index is None or parsed_index > len(items):
                    return f"任务序号无效: {index} (共 {len(items)} 项)"
                next_status, verb = self._STATUS_LABELS[op]
                entry = items[parsed_index - 1]
                entry["status"] = next_status
                entry["done"] = next_status == "done"
                self._persist_and_notify(items)
                return f"任务 {parsed_index} {verb}: {entry['text']}"
            if op == "list":
                if not items:
                    return "任务清单为空"
                lines: list[str] = []
                for idx, entry in enumerate(items, 1):
                    status = str(entry.get("status") or ("done" if entry.get("done") else "pending"))
                    glyph = self._LIST_GLYPHS.get(status, "x" if entry.get("done") else " ")
                    lines.append(f"{idx}. [{glyph}] {entry['text']}")
                return "\n".join(lines)
            if op == "clear":
                count = len(items)
                items.clear()
                self._persist_and_notify(items)
                return f"任务清单已清空 ({count} 项)"
        return "用法: todo_write operation=add|start|done|fail|skip|list|clear"
