"""读取工作区项目指令, 供轮次处理器和文件工具共用"""
from __future__ import annotations

from collections.abc import Callable
from codecs import getincrementaldecoder
from pathlib import Path
from stat import S_ISREG
import os

from .file_snapshot import file_stamp, unchanged_file

from satrap.core.log import logger


PROJECT_INSTRUCTIONS_LIMIT = 128 * 1024
"""根目录指令和单次目录指令附录各自可读取的正文字节数"""


def read_project_instruction(
    source: Path, protection: Callable[[Path], str | None], limit: int = PROJECT_INSTRUCTIONS_LIMIT,
) -> tuple[str, int]:
    """
    有界读取单个规范路径上的 UTF-8 项目指令

    参数:
    - source: 工作区内按实际目录拼出的 AGENTS.md 路径
    - protection: 按当前工作区和沙箱核验路径的回调
    - limit: 本文件可使用的剩余正文字节数

    返回:
    - 解码正文和占用的字节数; 路径受保护, 文件缺失或校验失败时返回空正文和 0
    """
    try:
        named = source.lstat()
        if not S_ISREG(named.st_mode) or source.resolve(strict=True) != source or protection(source) is not None:
            return "", 0
        flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with open(source, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
            stamp = file_stamp(os.fstat(stream.fileno()))
            if stamp[:4] != file_stamp(named)[:4] or source.resolve(strict=True) != source:
                raise OSError("项目指令的来源已改变")
            data = stream.read(limit + 1)
            if not unchanged_file(source, stream.fileno(), stamp) or source.resolve(strict=True) != source:
                raise OSError("读取期间项目指令已改变")
        truncated = len(data) > limit
        decoder = getincrementaldecoder("utf-8-sig")()
        content = decoder.decode(data[:limit], final=not truncated).strip()
    except FileNotFoundError:
        return "", 0
    except (OSError, RuntimeError, UnicodeError) as error:
        logger.warning(f"[satrap_coding] 读取项目指令失败: {source}: {error}")
        return "", 0
    if truncated:
        budget = f"{limit // 1024} KiB" if limit % 1024 == 0 else f"{limit} 字节"
        content += f"\n[AGENTS.md 内容超过 {budget}, 已截断]"
    return content, min(len(data), limit)


def scoped_project_instructions(
    root: Path, directory: Path, protection: Callable[[Path], str | None], *, exclude: Path | None = None,
) -> str:
    """
    加载从工作区根以下到目标目录沿途的 AGENTS.md

    参数:
    - root: 当前操作冻结的规范工作区根, 根目录指令由轮次处理器单独加载
    - directory: 已通过文件工具权限校验的规范目录
    - protection: 当前工具使用的受保护路径检查
    - exclude: 工具已显式读取的源文件, 有值时避免重复附加同一个文件

    返回:
    - 附带工作区相对来源的指令正文, 按外层到内层排列; 无适用指令时返回空字符串
    """
    if directory == root or not directory.is_relative_to(root):
        return ""
    remaining = PROJECT_INSTRUCTIONS_LIMIT
    blocks: list[str] = []
    for parent in (directory, *directory.parents):
        if parent == root:
            break
        if not remaining:
            blocks.append("[本次目录指令达到 128 KiB, 较上层目录可能未加载]")
            break
        source = parent / "AGENTS.md"
        if source == exclude:
            continue
        content, size = read_project_instruction(source, protection, remaining)
        remaining -= size   # 总量不足时优先保留与目标最近的指令
        if content:
            blocks.append(f"【目录项目指令 · {source.relative_to(root).as_posix()}】\n{content}")
    if not blocks:
        return ""
    return "\n\n以下项目指令仅适用于各自的目录及其子目录, 更具体的目录指令优先\n\n" + "\n\n".join(reversed(blocks))
