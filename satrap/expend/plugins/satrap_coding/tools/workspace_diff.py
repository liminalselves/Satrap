"""
只读的 Git 工作区变更查询

使用固定参数调用 Git, 并限制可返回的路径和补丁范围
"""
from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryFile

from satrap.core.file_access.reads import run_file_read_in_thread
from satrap.core.utils.proc_env import sanitized_child_env
from satrap.core.utils.TCBuilder import AsyncTool, Tool
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.edictum import AsyncSimpleSession, SimpleSession
from .paths import _FileProtectionMixin, _resolve_path, _tool_environment, _tool_root

_SUMMARY_LIMIT = 500
"""变更和未跟踪路径各自最多返回的条数"""
_PATCH_LIMIT = 32 * 1024
"""单文件补丁最多返回的字节数"""
_DIFF_OPTIONS = (
    "--relative", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=dirty",
)
"""只比较当前工作区, 关闭外部差异程序与子模块内部扫描"""


class _WorkspaceDiffToolCore(_FileProtectionMixin, _ToolBase):
    """按 Git HEAD 查询整个工作区的变更或单文件补丁"""

    tool_name = "workspace_diff"
    description = "查看当前 Git 工作区相对 HEAD 的变更和未跟踪文件名；传 path 查看单文件补丁"
    params_dict = {
        "path": {"type": "string", "default": "", "description": "单个文件的工作区内路径；省略时返回工作区摘要"},
    }
    recovery_policy = "retry"

    def _execute(self, path: str = "") -> str:
        """返回共享工作区相对 HEAD 的摘要或 path 指定的单文件补丁"""
        root = _tool_root(self)
        try:
            selected = None
            if path:
                target = _resolve_path(path, root)
                requested = root / path
                candidate = requested.parent.resolve() / requested.name
                if not candidate.is_relative_to(root) or target.is_dir():
                    return "错误: path 必须指向工作区内的单个文件"
                if not self._visible_path(candidate, root):
                    return "错误: 文件位于受保护路径"
                selected = candidate.relative_to(root).as_posix()

            executable = self._git_executable()
            if executable is None:
                return "错误: 未找到 Git, 无法查看工作区变更"
            env = {key: value for key, value in sanitized_child_env().items() if not key.upper().startswith("GIT_")}
            env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
            git = [
                executable, "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false",
                "-c", "core.quotePath=false", "-C", str(root),
            ]
            repo = self._run_git(git, env, "rev-parse", "--show-toplevel", allow_failure=True)
            if repo is None or not root.is_relative_to(Path(os.fsdecode(repo.rstrip(b"\r\n"))).resolve()):
                return "错误: 当前工作区不在 Git 工作树中"
            head = self._run_git(git, env, "rev-parse", "--verify", "HEAD^{commit}", allow_failure=True)
            if head is None:
                return "错误: 当前 Git 工作区没有可比较的 HEAD 提交"
            base = head.decode("ascii").strip()

            filters = self._run_git(
                git, env, "config", "--null", "--name-only", "--get-regexp",
                r"^filter\..*\.(clean|smudge|process|required)$", accepted_codes=(0, 1),
            )
            assert filters is not None
            for key in set(os.fsdecode(filters).split("\0")) - {""}:
                git.extend(("-c", f"{key}={'false' if key.endswith('.required') else ''}"))
            diff = ("diff", *_DIFF_OPTIONS)
            pathspec = selected or "."
            names = self._run_git(git, env, *diff, "--name-status", "-z", base, "--", pathspec)
            untracked = self._run_git(git, env, "ls-files", "--others", "--exclude-standard", "-z", "--", pathspec)
            assert names is not None and untracked is not None
            entries = os.fsdecode(names).split("\0")[:-1]
            changes = [
                {"path": name, "status": status}
                for status, name in zip(entries[::2], entries[1::2])
                if self._visible_path(root / name, root)
            ]
            others = [
                name for name in os.fsdecode(untracked).split("\0") if name and self._visible_path(root / name, root)
            ]
            result: dict[str, object] = {
                "scope": "workspace",
                "base": "HEAD",
                "note": "当前工作区变更, 可能包含其他任务或用户的改动",
            }
            if selected is None:
                result.update(
                    changes=sorted(changes, key=lambda entry: entry["path"])[:_SUMMARY_LIMIT],
                    untracked=sorted(others)[:_SUMMARY_LIMIT],
                    truncated=len(changes) > _SUMMARY_LIMIT or len(others) > _SUMMARY_LIMIT,
                )
            else:
                if any(name != selected for name in (*entries[1::2], *others)):
                    return "错误: path 必须指向工作区内的单个文件"
                patch = b""
                if changes:
                    patch = self._run_git(git, env, *diff, "--patch", base, "--", selected, limit=_PATCH_LIMIT) or b""
                result.update(
                    path=selected, changes=changes, untracked=others,
                    diff=patch[:_PATCH_LIMIT].decode("utf-8", errors="replace"),
                    truncated=len(patch) > _PATCH_LIMIT,
                )
            return json.dumps(result, ensure_ascii=False).encode("utf-8", errors="backslashreplace").decode("utf-8")
        except subprocess.TimeoutExpired:
            return "错误: Git 查询超时"
        except (OSError, RuntimeError, ValueError) as error:
            return f"错误: 无法查看工作区变更: {error}"

    def _visible_path(self, path: Path, root: Path) -> bool:
        """只返回工作区内且符合文件保护策略的路径, 包括已删除的文件"""
        try:
            return path.resolve().is_relative_to(root) and self._protection_reason(path, root) is None
        except (OSError, RuntimeError):
            return False

    @staticmethod
    def _git_executable() -> str | None:
        """在宿主 PATH 的绝对目录查找 Git, 忽略隐式当前目录和脚本"""
        directories = [directory for directory in os.get_exec_path() if os.path.isabs(directory)]
        if os.name == "nt":
            return next((str(Path(directory) / "git.exe") for directory in directories
                         if (Path(directory) / "git.exe").is_file()), None)
        return shutil.which("git", path=os.pathsep.join(directories)) if directories else None

    @staticmethod
    def _run_git(
        git: list[str], env: dict[str, str], *args: str,
        accepted_codes: tuple[int, ...] = (0,), allow_failure: bool = False, limit: int | None = None,
    ) -> bytes | None:
        """
        运行固定的 Git 查询, 单文件补丁只读取有界字节数

        参数:
        - git: 已固定的 Git 可执行文件和通用参数
        - env: 去除 Git 路径覆盖和敏感变量的子进程环境
        - args: 具体查询参数
        - accepted_codes: 被调用命令允许的退出码
        - allow_failure: 命令失败时返回 None, 由上层解释
        - limit: 最多读取的输出字节数, 另读一个字节用于判断是否截断
        """
        with TemporaryFile() as output:
            process = subprocess.run(
                [*git, *args], env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE, timeout=10,
            )
            if process.returncode not in accepted_codes:
                if allow_failure:
                    return None
                raise ValueError(process.stderr.decode("utf-8", errors="replace").strip() or "Git 查询失败")
            output.seek(0)
            return output.read() if limit is None else output.read(limit + 1)

    def _bind(self, session: SimpleSession | AsyncSimpleSession) -> None:
        """绑定所属会话, 复用工作区环境与保护路径规则"""
        self._session = session


class WorkspaceDiffTool(_WorkspaceDiffToolCore, Tool):
    """同步会话的只读工作区变更工具"""

    def execute(self, path: str = "") -> str:
        """同步查询工作区摘要或 path 指定的单文件补丁"""
        return self._read_in_environment(partial(self._execute, path))


class AsyncWorkspaceDiffTool(_WorkspaceDiffToolCore, AsyncTool):
    """异步会话的只读工作区变更工具"""

    async def execute(self, path: str = "") -> str:
        """异步查询工作区摘要或 path 指定的单文件补丁"""
        environment = _tool_environment(self)
        return await run_file_read_in_thread(partial(self._read_in_environment, partial(self._execute, path), environment))
