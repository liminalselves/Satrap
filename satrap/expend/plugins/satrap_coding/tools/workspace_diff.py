"""
只读的工作区和任务变更查询

工作区视图使用固定参数调用 Git, 任务视图查询本插件记录的实际发布回执
"""
from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryFile

from satrap.core.call_context import current_tool_task
from satrap.core.file_access.reads import run_file_read_in_thread
from satrap.core.utils.proc_env import sanitized_child_env
from satrap.core.utils.TCBuilder import AsyncTool, Tool
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.edictum import AsyncSimpleSession, SimpleSession
from .approval import _parse_integer_argument
from .file_snapshot import path_key
from .paths import _FileProtectionMixin, _resolve_path, _tool_environment, _tool_root
from .task_changes import TaskChangeStore

_SUMMARY_LIMIT = 500
"""变更和未跟踪路径各自最多返回的条数"""
_PATCH_LIMIT = 32 * 1024
"""单文件补丁最多返回的字节数"""
_DIFF_OPTIONS = (
    "--relative", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=dirty",
)
"""只比较当前工作区, 关闭外部差异程序与子模块内部扫描"""


class _WorkspaceDiffToolCore(_FileProtectionMixin, _ToolBase):
    """查询 Git 工作区或当前会话中的任务变更"""

    tool_name = "workspace_diff"
    description = "默认查看 Git 工作区相对 HEAD 的变更；scope=task 查询任务实际发布的文件操作及版本"
    params_dict = {
        "path": {"type": "string", "default": "", "description": "工作区内的单文件路径，用于查看补丁或筛选任务记录"},
        "scope": {"type": "string", "enum": ["workspace", "task"], "default": "workspace", "description": "共享工作区或单个任务"},
        "task_id": {"type": "string", "default": "", "description": "scope=task 时可传本会话已知的任务 ID，默认当前任务"},
        "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "scope=task 的起始记录偏移，使用 next_offset 接续"},
    }
    recovery_policy = "retry"

    def __init__(self, *, task_changes: TaskChangeStore | None = None) -> None:
        """
        初始化工作区和任务变更查询工具

        参数:
        - task_changes: 本会话的任务清单存储, 独立工具可省略
        """
        super().__init__()
        self._task_changes = task_changes

    def _execute(self, path: str = "", scope: str = "workspace", task_id: str = "", offset: int = 0) -> str:
        """
        查询共享工作区或任务范围内的变更

        参数:
        - path: 可选的工作区内单个文件路径
        - scope: workspace 查询 Git, task 查询实际发布的工具变更
        - task_id: 可选的本会话任务 ID, 未提供时使用当前任务
        - offset: 任务视图起始记录偏移, 从 0 开始

        返回:
        - JSON 变更摘要或可读错误
        """
        if scope not in ("workspace", "task") or (scope == "workspace" and (task_id or offset)):
            return "错误: scope 必须是 workspace 或 task, task_id 和 offset 仅用于 task"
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

            if scope == "task":
                return self._task_diff(root, selected, task_id, offset)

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

    def _task_diff(self, root: Path, path: str | None, task_id: str, offset: int) -> str:
        """
        从本会话的持久清单中返回属于任务的历史记录

        参数:
        - root: 当前工作区根, 用于隔离记录和核验可见路径
        - path: 选填的文件路径, 可匹配移动前或移动后的路径
        - task_id: 选填的本会话历史任务 ID
        - offset: 从 0 开始的记录偏移

        返回:
        - JSON 变更记录页, 不从当前文件内容推断归属
        """
        task = current_tool_task()
        task_id = task_id or (task[0] if task is not None else "")
        if self._task_changes is None or not task_id:
            return "错误: 没有可查询的任务, 请提供本会话的 task_id"
        start, error = _parse_integer_argument(offset, "offset", minimum=0, maximum=sys.maxsize)
        if start is None or error is not None:
            return error or "错误: offset 无效"
        rows = self._task_changes.read(root, task_id)
        selected = path_key(Path(path)) if path is not None else None
        changes = []
        for row in rows:
            names = [Path(name) for name in (row["path"], row["new_path"]) if isinstance(name, str)]
            if selected is not None and not any(path_key(name) == selected for name in names):
                continue
            if any(not name.parts or name.anchor or ".." in name.parts
                   or not self._visible_path(root / name, root) for name in names):
                continue
            changes.append(row)
        end = start + _SUMMARY_LIMIT
        return json.dumps({
            "scope": "task", "task_id": task_id,
            "changes": changes[start:end], "next_offset": end if end < len(changes) else None,
        }, ensure_ascii=False).encode("utf-8", errors="backslashreplace").decode("utf-8")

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

    def execute(self, path: str = "", scope: str = "workspace", task_id: str = "", offset: int = 0) -> str:
        """
        同步查询工作区或任务的变更

        参数:
        - path: 可选的单文件路径
        - scope: 默认 workspace, 可选 task 查看任务清单
        - task_id: 任务视图的可选历史任务标识, 默认当前任务
        - offset: 任务记录偏移, 默认 0

        返回:
        - 当前视图的 JSON 或查询失败说明
        """
        return self._read_in_environment(partial(self._execute, path, scope, task_id, offset))


class AsyncWorkspaceDiffTool(_WorkspaceDiffToolCore, AsyncTool):
    """异步会话的只读工作区变更工具"""

    async def execute(self, path: str = "", scope: str = "workspace", task_id: str = "", offset: int = 0) -> str:
        """
        异步查询工作区或任务的变更

        参数:
        - path: 可选的单文件路径
        - scope: 默认 workspace, 可选 task 查看任务清单
        - task_id: 任务视图的可选历史任务标识, 默认当前任务
        - offset: 任务记录偏移, 默认 0

        返回:
        - 当前视图的 JSON 或查询失败说明
        """
        environment = _tool_environment(self)
        read = partial(self._execute, path, scope, task_id, offset)
        return await run_file_read_in_thread(partial(self._read_in_environment, read, environment))
