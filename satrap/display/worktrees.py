"""为 Chat 任务创建和管理独立的 Git 工作树"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import json
import os
import re
import subprocess

from satrap.core.log import logger
from satrap.core.storage.file_lock import FileLock
from satrap.core.storage.persist import atomic_write_text
from satrap.core.file_access.paths import protection_reason
from satrap.expend.plugins.satrap_coding.tools.git_read import git_executable, readonly_git_environment


@dataclass(frozen=True)
class ManagedWorktree:
    """会话私有清单所登记的工作树归属"""

    worktree_id: str   # 宿主生成的工作树 ID
    repository: str   # 原仓库顶层规范路径
    source: str   # 用户当前绑定的项目目录, 可以是仓库子目录
    base_commit: str   # 创建时解析并冻结的提交
    ready: bool   # Git 成功检出后才允许启动任务


class WorktreeStore:
    """持久记录工作树, 所有 Git 修改仅面向宿主生成的目标路径"""

    def __init__(self, directory: Path, root: Path | None = None) -> None:
        """
        绑定当前会话的清单存储和工作树目录

        参数:
        - directory: 私有的会话状态目录
        - root: 受宿主管理的实际检出根, 默认使用当前系统用户的专用目录
        """
        self.directory = directory
        self.root = (root or Path.home() / ".satrap-worktrees").resolve()

    def _record_path(self, worktree_id: str) -> Path:
        """以合法的 worktree_id 定位当前会话的持久归属记录"""
        if re.fullmatch(r"[0-9a-f]{32}", worktree_id) is None:
            raise ValueError("工作树 ID 无效")
        return self.directory / f"{worktree_id}.json"

    def _checkout(self, worktree_id: str) -> Path:
        """从经持久清单验证的 worktree_id 派生唯一工作树路径"""
        self._record_path(worktree_id)
        checkout = self.root / worktree_id
        if checkout.resolve() != checkout:
            raise ValueError("受管工作树路径已重新指向其他位置")
        return checkout

    @staticmethod
    def _git(root: Path, *args: str, accepted: tuple[int, ...] = (0,)) -> bytes:
        """
        执行宿主构造的非交互 Git 请求

        参数:
        - root: 已校验的原仓库或受管检出目录
        - args: 固定命令参数, 用户引用只在明确的参数位置传入
        - accepted: Git 对特定查询的正常退出码
        """
        git = git_executable()
        if not git:
            raise ValueError("未找到 Git, 无法使用任务工作树")
        env = readonly_git_environment()
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        try:
            result = subprocess.run(
                [git, "--no-pager", "--literal-pathspecs", "-C", str(root), "-c", f"core.hooksPath={os.devnull}",
                 "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false", *args],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError("Git 工作树操作超时") from error
        if result.returncode not in accepted:
            reason = result.stderr.decode("utf-8", errors="replace").strip()[:1500]
            raise ValueError(f"Git 工作树操作失败: {reason}")
        return result.stdout

    def create(self, source: Path, base_ref: str = "HEAD") -> ManagedWorktree:
        """
        从本地已有提交建立独立工作树

        参数:
        - source: 当前会话已授权绑定的原项目目录
        - base_ref: 本地可解析的提交引用, 省略时使用 HEAD
        """
        if not source.is_dir() or source.resolve() != source or not base_ref or "\0" in base_ref:
            raise ValueError("项目工作区或基础引用无效")
        repository = Path(os.fsdecode(self._git(source, "rev-parse", "--show-toplevel").strip())).resolve()
        if not source.is_relative_to(repository) or self.root.is_relative_to(repository):
            raise ValueError("项目目录或受管工作树根与 Git 仓库冲突")
        commit = self._git(repository, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}").decode("ascii").strip()
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) is None:
            raise ValueError("基础引用未能解析为本地 Git 提交")
        if source != repository:
            subdir = source.relative_to(repository).as_posix()
            if self._git(repository, "cat-file", "-t", f"{commit}:{subdir}").strip() != b"tree":
                raise ValueError("基础提交没有对应的项目子目录")
        common = self._git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        lock = self.root / ".locks" / f"{sha256(common).hexdigest()}.lock"
        with FileLock(lock, timeout=5):
            if self._git(repository, "config", "--get-regexp", r"^filter\.", accepted=(0, 1)):
                raise ValueError("仓库配置了外部 Git 过滤器, 暂无法安全自动检出")
            worktree_id = uuid4().hex
            record = ManagedWorktree(worktree_id, str(repository), str(source), commit, False)
            path = self._record_path(worktree_id)
            self._write(path, record)
            checkout = self._checkout(worktree_id)
            self._git(repository, "worktree", "add", "--detach", str(checkout), commit)
            workspace = checkout / source.relative_to(repository)
            if not workspace.is_dir() or workspace.resolve() != workspace:
                raise ValueError("基础提交没有对应的项目子目录")
            record = ManagedWorktree(worktree_id, str(repository), str(source), commit, True)
            self._write(path, record)
            return record

    @staticmethod
    def _write(path: Path, record: ManagedWorktree) -> None:
        """持久化 worktree 归属记录, 先登记后执行 Git 副作用"""
        atomic_write_text(path, json.dumps(asdict(record), ensure_ascii=True), durable=True)

    def load(self, worktree_id: str, source: Path) -> tuple[ManagedWorktree, Path]:
        """
        恢复同会话创建的工作树并核验原项目身份

        参数:
        - worktree_id: 已登记的工作树 ID
        - source: 当前会话实际绑定的项目目录
        """
        try:
            raw = json.loads(self._record_path(worktree_id).read_text(encoding="utf-8"))
            record = ManagedWorktree(**raw)
        except (OSError, ValueError, TypeError) as error:
            raise ValueError("找不到当前会话的受管工作树") from error
        checkout = self._checkout(worktree_id)
        if not record.ready or record.worktree_id != worktree_id or Path(record.source) != source:
            raise ValueError("工作树的所有者或原项目绑定已改变")
        repository = Path(record.repository)
        workspace = checkout / source.relative_to(repository)
        if not workspace.is_dir() or workspace.resolve() != workspace:
            raise ValueError("受管工作树目录不可用")
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if self._git(checkout, *common).strip() != self._git(repository, *common).strip():
            raise ValueError("受管工作树与原 Git 仓库的绑定已改变")
        if Path(os.fsdecode(self._git(checkout, "rev-parse", "--show-toplevel").strip())).resolve() != checkout:
            raise ValueError("受管工作树顶层目录已改变")
        return record, workspace

    def diff(self, worktree_id: str, source: Path) -> dict[str, object]:
        """
        返回相对创建提交的补丁及新文件列表

        参数:
        - worktree_id: 本会话拥有的工作树 ID
        - source: 原项目绑定目录
        """
        path = self._record_path(worktree_id)
        with FileLock(path.with_suffix(".lease"), timeout=1):
            record, workspace = self.load(worktree_id, source)
            checkout = self._checkout(worktree_id)
            options = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")
            tracked = self._git(checkout, "diff", *options, "--name-only", "-z", record.base_commit, "--")
            untracked = self._git(checkout, "ls-files", "--others", "--exclude-standard", "-z")
            changed = self._visible_paths(checkout, workspace, tracked)
            added = self._visible_paths(checkout, workspace, untracked)
            budget = 512 * 1024
            diff = bytearray()
            skipped: list[str] = []
            truncated = False
            for names, is_new in ((changed, False), (added, True)):
                for name in names:
                    if is_new:
                        target = checkout / name
                        if not target.is_file() or target.stat().st_size > budget:
                            skipped.append(name)
                            continue
                        patch = self._git(checkout, "diff", "--no-index", *options, "--",
                                          "/dev/null", name, accepted=(0, 1))
                    else:
                        patch = self._git(checkout, "diff", *options, record.base_commit, "--", name)
                    if len(diff) + len(patch) > budget:
                        skipped.append(name)
                        truncated = True
                        continue
                    diff.extend(patch)
            return {**asdict(record), "patch": diff.decode("utf-8", errors="replace"),
                    "truncated": truncated, "untracked": added, "omitted_paths": skipped}

    @staticmethod
    def _visible_paths(checkout: Path, workspace: Path, data: bytes) -> list[str]:
        """
        对导出的真实文件路径应用工作区边界和保护规则

        参数:
        - checkout: Git 检出根, 用于解释 Git 输出的相对路径
        - workspace: 任务绑定的项目路径, 可能只覆盖检出的一个子目录
        - data: Git 返回的 NUL 分隔文件名
        """
        paths = []
        for raw in data.split(b"\0"):
            if not raw:
                continue
            name = os.fsdecode(raw)
            candidate = checkout / name
            if (candidate.is_relative_to(workspace) and candidate.resolve() == candidate
                    and protection_reason(candidate, workspace) is None):
                paths.append(name)
        return paths

    def release(self, worktree_id: str, source: Path) -> None:
        """
        回收没有未交付变更的受管工作树

        参数:
        - worktree_id: 本会话拥有且宿主确认未在执行的工作树 ID
        - source: 原项目绑定目录
        """
        record_path = self._record_path(worktree_id)
        with FileLock(record_path.with_suffix(".lease"), timeout=1):
            record, _ = self.load(worktree_id, source)
            checkout = self._checkout(worktree_id)
            if (self._git(checkout, "status", "--porcelain=v1", "--untracked-files=all", "--ignored")
                    or self._git(checkout, "rev-parse", "HEAD").decode("ascii").strip() != record.base_commit):
                raise ValueError("工作树有修改、未跟踪文件或独立提交, 请先交付")
            self._git(Path(record.repository), "worktree", "remove", str(checkout))
            record_path.unlink()

    def list_records(self, source: Path) -> list[dict[str, object]]:
        """
        列举当前会话针对 source 登记的受管工作树及其脏状态与独立提交摘要

        参数:
        - source: 原项目绑定目录

        返回:
        - 按最近更新时间倒序排列的工作树记录字典列表
        """
        if not self.directory.exists():
            return []
        files = sorted(self.directory.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        items: list[dict[str, object]] = []
        for path in files:
            worktree_id = path.stem
            if re.fullmatch(r"[0-9a-f]{32}", worktree_id) is None:
                continue
            try:
                record, _ = self.load(worktree_id, source)
                checkout = self._checkout(worktree_id)
                exists = checkout.exists()
                changed_count = 0
                dirty = False
                has_commits = False
                if exists:
                    status_raw = self._git(checkout, "status", "--porcelain=v1", "--untracked-files=all")
                    changed_lines = [line for line in status_raw.decode("utf-8", errors="replace").splitlines() if line.strip()]
                    changed_count = len(changed_lines)
                    dirty = changed_count > 0
                    head = self._git(checkout, "rev-parse", "HEAD").decode("ascii").strip()
                    has_commits = head != record.base_commit
                items.append({
                    **asdict(record),
                    "exists": exists,
                    "dirty": dirty,
                    "changed_count": changed_count,
                    "has_commits": has_commits,
                    "updated_at": path.stat().st_mtime,
                })
            except (OSError, ValueError) as error:
                logger.warning(f"[工作树] 跳过无效或不可用记录 {worktree_id}: {error}")
        return items
