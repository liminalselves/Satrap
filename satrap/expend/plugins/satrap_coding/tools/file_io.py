"""准备经过已读校验的文件变更, 并在原始版本上原子提交"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
from bisect import bisect_right
from codecs import BOM_UTF8
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event

from satrap.core.log import logger
from satrap.core.storage.file_lock import FileLock
from satrap.core.utils.TCBuilder.utils import tool_error
from satrap.core.utils.paths import get_db_path

from .file_metadata import copy_windows_dacl
from .file_snapshot import FileVersion, LINE_END, ReadObservation, file_stamp, get_read_observation, path_key, unchanged_file


_END_OF_ROW = re.compile(rb"(?:" + LINE_END.pattern + rb")\Z")
_FILE_NEWLINE = re.compile(rb"\r\n|\r|\n")
_MATCH_FILE_NEWLINE = rb"(?:\r\n|\r(?!\n)|(?<!\r)\n)"


class FileEditError(ValueError):
    """可由模型按错误码修复的文件编辑失败"""

    def __init__(self, code: str, message: str, *, lines: tuple[int, int] | None = None) -> None:
        """
        保存结构化工具回执所需的信息

        参数:
        - code: 稳定错误码
        - message: 供模型阅读的错误原因
        - lines: 建议补读的 1 基闭区间, 0 表示空文件
        """
        super().__init__(message)
        self.code = code
        self.lines = lines
        self.index: int | None = None
        self.conflicting_index: int | None = None

    def result(self, tool_name: str) -> dict[str, object]:
        """为 tool_name 编码错误和重试所需的分页信息"""
        message = f"第 {self.index} 个替换项: {self}" if self.index is not None else str(self)
        result = tool_error(tool_name, message, self.code)
        if self.lines is not None:
            first, last = self.lines
            result["read_again"] = {"offset": max(0, first - 1), "limit": max(1, min(2000, last - first + 1))}
        if self.index is not None:
            result["index"] = self.index
        if self.conflicting_index is not None:
            result["conflicting_index"] = self.conflicting_index
        return result


def _snapshot(path: Path, *, writable: bool = False) -> tuple[bytes | None, FileVersion | None]:
    """
    读取原始字节和文件身份, 文件不存在时返回空快照

    参数:
    - path: 文件的规范路径
    - writable: 同时核验操作系统对已有文件的写权限
    """
    try:
        stream = path.open("r+b" if writable else "rb")
    except FileNotFoundError:
        return None, None
    with stream:
        original = file_stamp(os.fstat(stream.fileno()))
        raw = stream.read()
        if not unchanged_file(path, stream.fileno(), original):
            raise FileEditError("stale_file", "文件在读取期间发生变化, 请重新读取", lines=(1, 200))
    return raw, FileVersion(original, hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True)
class FileChange:
    """一次编辑从原始快照到最终字节的完整提交计划"""

    path: Path  # 宿主校验后的规范路径
    operation: str  # 请求本次修改的工具名
    before: bytes | None  # 原始文件字节, None 表示目标不存在
    version: FileVersion | None  # 用于等待后复核的文件身份和内容
    after: bytes  # 审批和原子提交共用的最终字节
    ranges: tuple[tuple[int, int], ...]  # 发生字节变化的原始 1 基行范围

    @property
    def changed(self) -> bool:
        """目标不存在或最终字节有变化时需要提交"""
        return self.before != self.after

    def action(self) -> dict[str, object]:
        """生成对应提交字节的审批材料和完整 diff"""
        previous = (self.before or b"").decode("utf-8", errors="backslashreplace")
        updated = self.after.decode("utf-8", errors="backslashreplace")
        return {
            "path": str(self.path), "existed": self.before is not None,
            "before_sha256": self.version.digest if self.version else hashlib.sha256(b"").hexdigest(),
            "before": previous, "after": updated,
            "diff": "".join(difflib.unified_diff(previous.splitlines(True), updated.splitlines(True),
                                                 fromfile=str(self.path), tofile=str(self.path))),
        }

    def commit(self, check: Callable[[], None], cancelled: Event | None = None) -> dict[str, object]:
        """
        按路径串行复核快照, 使用同目录临时文件原子发布

        参数:
        - check: 提交前重新核验权限和来源的回调
        - cancelled: 异步调用取消时阻止尚未发布的变更
        """
        result: dict[str, object] = {
            "ok": True, "path": str(self.path), "changed": self.changed,
            "applied": int(self.changed) if self.operation == "write_file" else len(self.ranges),
            "changed_ranges": [{"start_line": first, "end_line": last} for first, last in self.ranges],
        }
        key = hashlib.sha256(os.fsencode(path_key(self.path))).hexdigest()
        lock = FileLock(Path(get_db_path()).resolve().parent / "locks" / "file-edits" / f"{key}.lock", timeout=2)
        staged: Path | None = None
        published = False

        def verify() -> None:
            """在锁内复核工具权限, 原文件身份和取消状态"""
            check()
            current, stamp = _snapshot(self.path, writable=self.changed and self.before is not None)
            if stamp != self.version or current != self.before:
                raise FileEditError("stale_file", "文件在提交前发生变化, 请重新读取", lines=(1, 200))
            if cancelled is not None and cancelled.is_set():
                raise FileEditError("cancelled", "已取消文件修改")

        try:
            with lock:
                verify()
                if not self.changed:
                    return result
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=self.path.parent, prefix=".satrap-edit-", delete=False) as stream:
                    staged = Path(stream.name)
                    if self.before is not None:
                        copy_windows_dacl(self.path, staged)
                    stream.write(self.after)
                    stream.flush()
                    if self.before is not None and os.name != "nt":
                        staged.chmod(stat.S_IMODE(self.path.stat().st_mode))
                    os.fsync(stream.fileno())
                verify()
                check()
                if cancelled is not None and cancelled.is_set():
                    raise FileEditError("cancelled", "已取消文件修改")
                if self.before is None:
                    try:
                        if os.name == "nt":
                            os.rename(staged, self.path)  # Windows 的 rename 要求目标不存在
                            staged = None
                        else:
                            os.link(staged, self.path)  # POSIX 用硬链接实现无覆盖发布
                    except FileExistsError as error:
                        raise FileEditError("stale_file", "目标文件已被创建, 请重新读取", lines=(1, 200)) from error
                else:
                    os.replace(staged, self.path)
                    staged = None
                published = True
            return result
        except FileEditError as error:
            return error.result(self.operation)
        except TimeoutError as error:
            return tool_error(self.operation, str(error), "write_busy")
        except (OSError, ValueError) as error:
            logger.warning(f"[satrap_coding] 文件提交失败, 路径={self.path}, 原因={error}")
            if published:
                return result
            code = "permission_denied" if isinstance(error, PermissionError) else "write_failed"
            return tool_error(self.operation, str(error), code)
        finally:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(f"[satrap_coding] 无法清理文件修改临时文件, 路径={staged}, 原因={error}")


@dataclass(frozen=True)
class _Patch:
    """基于同一原始正文定位的一段字节替换"""

    start: int  # 原字节起点
    end: int  # 原字节终点, 不含该位置
    text: bytes  # 替换后的原始字节
    lines: tuple[int, int]  # 跨越的原始 1 基行号
    index: int  # 所属的 1 基请求项序号


def _require_coverage(observed: ReadObservation, first: int, last: int) -> None:
    """检查 observed 是否覆盖从 first 到 last 的原始行"""
    if observed.covers(first, last):
        return
    missing = first
    for lo, hi in observed.ranges:
        if hi < missing:
            continue
        if lo > missing:
            last = min(last, lo - 1)
            break
        missing = hi + 1
    raise FileEditError("unread_range", "修改范围包含未完整读取的行, 请用 read_file 补读", lines=(missing, last))


def _encode_text(value: str, original: bytes, fallback: bytes) -> bytes:
    """
    编码待写文本, 只转换文件换行符以保留 Unicode 正文

    参数:
    - value: 模型提供的待写文本
    - original: 被替换的原始字节, 优先沿用其中的 CRLF, LF 或 CR
    - fallback: 新增文件换行时使用的缺省字节

    返回:
    - 保留正文且沿用原文件换行风格的 UTF-8 字节
    """
    endings = (match.group() for match in _FILE_NEWLINE.finditer(original))
    return _FILE_NEWLINE.sub(lambda _: next(endings, fallback), value.encode("utf-8"))


def _patches(
    body: bytes, starts: list[int], fallback: bytes, observed: ReadObservation, item: Mapping[str, object], index: int,
) -> list[_Patch]:
    """
    在原始正文上验证并定位单个文本或行范围替换

    参数:
    - body: 原始 UTF-8 正文, 不含 BOM
    - starts: 每个物理行的字节起点
    - fallback: 新增行时使用的默认换行符
    - observed: 当前执行者对原始版本的已读证据
    - item: 待校验的替换参数
    - index: 替换项的 1 基序号
    """
    mode, new = item.get("mode", "text"), item.get("new")
    if not isinstance(new, str):
        raise FileEditError("invalid_arguments", "new 必须为文本")
    if mode == "lines":
        if item.keys() - {"mode", "new", "start_line", "end_line", "expected_old"}:
            raise FileEditError("invalid_arguments", "按行和文本模式的参数不可混用")
        first, last = item.get("start_line"), item.get("end_line")
        if (not isinstance(first, int) or isinstance(first, bool) or not isinstance(last, int)
                or isinstance(last, bool) or not 1 <= first <= last <= len(starts)):
            raise FileEditError("invalid_range", f"行范围必须满足 1 <= start_line <= end_line <= {len(starts)}")
        _require_coverage(observed, first, last)
        start, end = starts[first - 1], starts[last] if last < len(starts) else len(body)
        original = body[start:end]
        newline = _END_OF_ROW.search(original)
        if "expected_old" in item:
            expected = item["expected_old"]
            if not isinstance(expected, str):
                raise FileEditError("invalid_arguments", "expected_old 必须为文本")
            normalized = _FILE_NEWLINE.sub(b"\n", original)
            expected_text = _FILE_NEWLINE.sub(b"\n", expected.encode("utf-8"))
            visible = _FILE_NEWLINE.sub(b"\n", original[:newline.start()]) if newline is not None else normalized
            if expected_text not in (normalized, visible):
                raise FileEditError("expected_old_mismatch", "指定行的原文与 expected_old 不符", lines=(first, last))
        replacement = b""
        if new:
            logical = _FILE_NEWLINE.sub(b"\n", new.encode("utf-8")).removesuffix(b"\n")
            replacement = _encode_text(logical.decode("utf-8"), original, fallback)
            if newline is not None:
                replacement += newline.group()
        return [_Patch(start, end, replacement, (first, last), index)]
    if mode != "text" or item.keys() - {"mode", "new", "old", "replace_all"}:
        raise FileEditError("invalid_arguments", "mode 必须为 text 或 lines, 两种模式的参数不可混用")
    old, replace_all = item.get("old"), item.get("replace_all", False)
    if not isinstance(old, str) or not old or not isinstance(replace_all, bool):
        raise FileEditError("invalid_arguments", "文本模式需要非空 old 和布尔值 replace_all")
    fragments = _FILE_NEWLINE.split(old.encode("utf-8"))
    literal = _MATCH_FILE_NEWLINE.join(re.escape(fragment) for fragment in fragments)
    matches = re.finditer(rb"(?=(" + literal + rb"))", body)
    found: list[_Patch] = []
    for match in matches:
        if found and not replace_all:
            raise FileEditError("ambiguous_match", "old 有多处匹配, 请补足上下文或设置 replace_all")
        start, end = match.span(1)
        lines = bisect_right(starts, start), bisect_right(starts, end - 1)
        if replace_all:
            _require_coverage(observed, *lines)
            if found and start < found[-1].end:
                raise FileEditError("overlapping_edits", "同一替换项的匹配范围存在重叠")
        original = body[start:end]
        found.append(_Patch(start, end, _encode_text(new, original, fallback), lines, index))
    if not found:
        raise FileEditError("no_match", "未找到匹配文本")
    if not replace_all:
        _require_coverage(observed, *found[0].lines)
    return found


def prepare_change(
    path: Path, operation: str, session: object, read_version: str | None, arguments: Mapping[str, object],
) -> FileChange:
    """
    在请求审批前验证版本, 模式和覆盖范围, 计算完整的写入结果

    参数:
    - path: 已通过宿主保护检查的真实目标
    - operation: write_file, edit_file 或 search_replace
    - session: 工具绑定的会话, 用于查找实际执行者记录
    - read_version: read_file 返回的当前文件版本, 新建文件可以省略
    - arguments: 操作特有的参数
    """
    observed = get_read_observation(session, path, read_version)
    if observed is None:
        if operation != "write_file" or read_version is not None or path.exists():
            raise FileEditError("read_required", "请先用 read_file 读取目标并传入本工作流取得的 read_version", lines=(1, 200))
        before, version = None, None
    else:
        before, version = _snapshot(path)
    if observed is not None and version != observed.version:
        raise FileEditError("stale_file", "文件版本已变化, 请重新读取", lines=(1, 200))
    body = (before or b"").removeprefix(BOM_UTF8)
    bom = BOM_UTF8 if before and before.startswith(BOM_UTF8) else b""
    starts = [0] if body else []
    first_ending = _FILE_NEWLINE.search(body)
    fallback = first_ending.group() if first_ending else os.linesep.encode("ascii")
    starts.extend(match.end() for match in LINE_END.finditer(body) if match.end() < len(body))
    if operation == "write_file":
        content, append = arguments["content"], arguments["append"]
        if not isinstance(content, str) or not isinstance(append, bool):
            raise FileEditError("invalid_arguments", "content 必须为文本, append 必须为布尔值")
        total = len(starts)
        rows = (total if append else min(1, total), total)
        if observed is not None:
            _require_coverage(observed, *rows)
        prefix = before if append and before is not None else bom
        original = b"" if append else body
        encoded = _encode_text(content, original, fallback)
        if not append and bom:
            encoded = encoded.removeprefix(BOM_UTF8)
        after = prefix + encoded
        whole_file_ranges: tuple[tuple[int, int], ...] = ()
        if before != after:
            if total:
                whole_file_ranges = (rows,)
            elif encoded:
                end = sum(1 for _ in LINE_END.finditer(encoded)) + int(_END_OF_ROW.search(encoded) is None)
                whole_file_ranges = ((1, end),)
        return FileChange(path, operation, before, version, after, whole_file_ranges)

    assert observed is not None and before is not None
    replacements = arguments.get("replacements") if operation == "search_replace" else [arguments]
    if not isinstance(replacements, list) or not replacements:
        raise FileEditError("invalid_arguments", "replacements 必须为非空数组")
    patches: list[_Patch] = []
    for index, item in enumerate(replacements, 1):
        try:
            if not isinstance(item, dict):
                raise FileEditError("invalid_arguments", "替换项必须是对象")
            patches.extend(_patches(body, starts, fallback, observed, item, index))
        except FileEditError as error:
            if operation == "search_replace":
                error.index = index
            raise

    chunks = [bom]
    ranges: list[tuple[int, int]] = []
    cursor = 0
    previous: _Patch | None = None
    for patch in sorted(patches, key=lambda entry: entry.start):
        if previous is not None and patch.start < cursor:
            error = FileEditError("overlapping_edits", "替换范围存在重叠, 请调整替换项")
            if operation == "search_replace":
                error.conflicting_index, error.index = sorted((patch.index, previous.index))
            raise error
        chunks.extend((body[cursor:patch.start], patch.text))
        if body[patch.start:patch.end] != patch.text:
            ranges.append(patch.lines)
        cursor, previous = patch.end, patch
    chunks.append(body[cursor:])
    after = b"".join(chunks)
    return FileChange(path, operation, before, version, after, tuple(ranges) if before != after else ())
