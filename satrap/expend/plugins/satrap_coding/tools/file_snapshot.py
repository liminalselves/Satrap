"""文件版本, 物理行分页和执行者独立的已读范围"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from threading import Lock
from uuid import uuid4
from collections import OrderedDict
from dataclasses import dataclass
from codecs import BOM_UTF8

from satrap.core.call_context import current_tool_workflow


LINE_END = re.compile(rb"\r\n|[\r\n\v\f\x1c-\x1e]|\xc2\x85|\xe2\x80[\xa8\xa9]")
_PARTIAL_ENDS = (b"\xe2\x80", b"\r", b"\xc2", b"\xe2")
_LINE_LIMIT = 16 * 1024
_PAGE_LIMIT = 1024 * 1024
_HISTORY_LIMIT = 128
_HISTORY_LOCK = Lock()


@dataclass(frozen=True)
class FileVersion:
    """同一真实文件的内容和文件系统身份"""

    stamp: tuple[int, int, int, int, int]  # 设备, 文件号, 长度及两种修改时间
    digest: str  # 文件全部原始字节的 SHA-256


def file_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """从文件信息 info 提取身份和修改时间"""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def unchanged_file(path: Path, fd: int, stamp: tuple[int, int, int, int, int]) -> bool:
    """
    检查打开的文件未改变且路径仍指向该文件

    参数:
    - path: 正在核验的规范路径
    - fd: 本次读取使用的打开文件描述符
    - stamp: 开始读取前从同一描述符取得的文件身份
    """
    current = file_stamp(os.fstat(fd))
    try:
        named = file_stamp(path.stat())
    except FileNotFoundError:
        return False
    # Windows 的 fstat 与按名称 stat 可能报告不同的 ctime, 仅在同一描述符来源比较它
    return stamp == current and (current[:4] == named[:4] if os.name == "nt" else current == named)


def path_key(path: Path) -> str:
    """为已解析的目标 path 生成同一主机上的规范路径键"""
    return os.path.normcase(str(path))


@dataclass(frozen=True)
class ReadPage:
    """同一次原始字节读取产生的模型输出和完整可见行"""

    path: Path  # 已通过宿主校验的真实目标
    version: FileVersion  # 与分页输出来自同一次读取的文件版本
    start: int  # 请求起始行的 0 基偏移
    total: int  # 文件总物理行数
    lines: tuple[tuple[str, bool], ...]  # 行文本及是否完整且可无损解码
    omitted: bool  # 是否因字节上限裁掉了当前页内容

    def render(self, session: object | None) -> str:
        """
        向实际执行者记录本页证据并返回模型可见结果

        参数:
        - session: 工具绑定的会话, 宿主直接调用时作为执行者
        """
        version = _observe(session, self)
        first = self.start + 1 if self.lines else 0
        last = self.start + len(self.lines) if self.lines else 0
        rows = [f"{number}\t{text}" if complete else f"{number}\t{text} [未完整读取]"
                for number, (text, complete) in enumerate(self.lines, first)]
        if self.omitted:
            rows.append("[输出已截断: 单行上限 16 KiB, 总内容上限 1 MiB]")
        return "\n".join([f"{self.path} 行 {first}-{last}/{self.total} (read_version={version})", *rows])


def read_file_page(path: Path, start: int, page_size: int) -> ReadPage:
    """
    用同一个流给原始文件计算摘要, 只保留分页所需的行内容

    参数:
    - path: 已核验的真实文件路径
    - start: 起始行的 0 基偏移
    - page_size: 最多返回的物理行数
    """
    digest = hashlib.sha256()
    lines: list[tuple[str, bool]] = []
    row = bytearray()
    number, row_size, page_bytes = 0, 0, 0
    omitted = False

    def retain(piece: bytes) -> None:
        """记录当前行片段 piece 的尺寸和可见前缀"""
        nonlocal row_size
        if start <= number < start + page_size:
            budget = min(_LINE_LIMIT - len(row), _PAGE_LIMIT - page_bytes - len(row))
            row.extend(piece[:budget])
        row_size += len(piece)

    def finish() -> None:
        """计入完整物理行, 单独标记截断或非法 UTF-8"""
        nonlocal number, row_size, page_bytes, omitted
        if start <= number < start + page_size:
            complete = len(row) == row_size
            omitted |= not complete
            try:
                display = row.decode("utf-8")
            except UnicodeDecodeError:
                display = row.decode("utf-8", errors="replace" if complete else "ignore")
                complete = False
            lines.append((display, complete))
            page_bytes += len(row)
            row.clear()
        number += 1
        row_size = 0

    with path.open("rb") as stream:
        stamp = file_stamp(os.fstat(stream.fileno()))
        first = True
        pending = b""
        while raw := stream.read(64 * 1024):
            digest.update(raw)
            chunk = pending + (raw.removeprefix(BOM_UTF8) if first else raw)
            first = False
            pending = next((ending for ending in _PARTIAL_ENDS if chunk.endswith(ending)), b"")
            if pending:
                chunk = chunk[:-len(pending)]
            position = 0
            for match in LINE_END.finditer(chunk):
                retain(chunk[position:match.start()])
                finish()
                position = match.end()
            retain(chunk[position:])
        if pending != b"\r":
            retain(pending)
        if pending == b"\r" or row_size:
            finish()
        if not unchanged_file(path, stream.fileno(), stamp):
            raise OSError("文件在读取期间发生变化, 请重新读取")
    return ReadPage(path, FileVersion(stamp, digest.hexdigest()), start, number, tuple(lines), omitted)


@dataclass(frozen=True)
class ReadObservation:
    """一个版本在同一执行者中累计的已读范围"""

    path: str  # 版本绑定的规范路径键
    session: object | None  # 版本绑定的宿主会话, 避免复用工作流时跨会话共享
    version: FileVersion  # 版本绑定的文件身份和摘要
    ranges: tuple[tuple[int, int], ...]  # 合并后的 1 基闭区间
    empty: bool  # 空文件是否从偏移 0 成功读取

    def covers(self, first: int, last: int) -> bool:
        """检查从 first 到 last 的闭区间是否已完整读取, 0 表示空文件"""
        return self.empty if first == 0 else any(lo <= first and hi >= last for lo, hi in self.ranges)


def _history(session: object | None) -> OrderedDict[str, ReadObservation] | None:
    """在实际工作流中取版本记录, 无模型调用时使用绑定的 session"""
    owner = current_tool_workflow()
    if owner is None:
        owner = session
    namespace = getattr(owner, "__dict__", None)
    if namespace is None:
        return None
    return namespace.setdefault("_satrap_coding_read_history", OrderedDict())


def _observe(session: object | None, page: ReadPage) -> str:
    """在权限复核后的返回边界记录 page, 按绑定会话或工作流隔离"""
    key = path_key(page.path)
    with _HISTORY_LOCK:
        history = _history(session)
        token = uuid4().hex
        if history is None:
            return token
        prior = None
        for candidate, observation in reversed(history.items()):
            if observation.session is session and observation.path == key and observation.version == page.version:
                token, prior = candidate, observation
                break
        ranges = list(prior.ranges) if prior else []
        ranges.extend((line, line) for line, (_, complete) in enumerate(page.lines, page.start + 1) if complete)
        merged: list[tuple[int, int]] = []
        for first, last in sorted(ranges):
            if merged and first <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
            else:
                merged.append((first, last))
        empty = (prior is not None and prior.empty) or page.total == page.start == 0
        history[token] = ReadObservation(key, session, page.version, tuple(merged), empty)
        history.move_to_end(token)
        if len(history) > _HISTORY_LIMIT:
            history.popitem(last=False)
    return token


def get_read_observation(session: object, path: Path, token: str | None) -> ReadObservation | None:
    """
    查找由当前执行者读取且绑定到目标路径的版本

    参数:
    - session: 写工具绑定的会话
    - path: 已解析的真实目标
    - token: 模型从 read_file 取得的版本号
    """
    if not isinstance(token, str) or not token:
        return None
    with _HISTORY_LOCK:
        history = _history(session)
        prior = history.get(token) if history is not None else None
        if prior is not None and prior.session is session and prior.path == path_key(path):
            return prior
    return None
