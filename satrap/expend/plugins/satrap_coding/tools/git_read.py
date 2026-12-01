"""编程只读工具共用的 Git 程序解析和配置查询"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

from satrap.core.utils.proc_env import sanitized_child_env


def git_executable() -> str | None:
    """
    在宿主 PATH 的绝对目录查找 Git

    返回:
    - 系统 Git 程序的绝对路径, 未安装时返回 None
    """
    directories = [directory for directory in os.get_exec_path() if os.path.isabs(directory)]
    if os.name == "nt":
        return next((str(Path(directory) / "git.exe") for directory in directories
                     if (Path(directory) / "git.exe").is_file()), None)
    return shutil.which("git", path=os.pathsep.join(directories)) if directories else None


def readonly_git_environment() -> dict[str, str]:
    """
    构造不会沿用 Git 路径覆盖或交互提示的查询环境

    返回:
    - 已清理敏感变量并关闭可选写锁及懒加载的子进程环境
    """
    env = {key: value for key, value in sanitized_child_env().items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    return env


def git_ignores_case(directory: Path) -> bool:
    """
    读取工作树的实际忽略路径大小写设置

    参数:
    - directory: 搜索工作区根或显式搜索的外部目录

    返回:
    - 仅当目录位于 Git 工作树且 core.ignorecase 生效时返回 True
    """
    executable = git_executable()
    if executable is None:
        return False
    git = [executable, "--no-pager", "-C", str(directory)]
    env = readonly_git_environment()
    try:
        result = subprocess.run(
            [*git, "config", "--bool", "--get", "core.ignorecase"], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2,
        )
        if result.returncode or result.stdout.strip() != b"true":
            return False
        worktree = subprocess.run(
            [*git, "rev-parse", "--is-inside-work-tree"], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2,
        )
        return not worktree.returncode and worktree.stdout.strip() == b"true"
    except (OSError, subprocess.TimeoutExpired):
        return False
