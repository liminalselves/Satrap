"""
宿主环境的版本化绑定

环境快照只保存目录和作用域资料, 不包含当前发话者;
宿主统一绑定版本化目录, 插件不再读取 coding 路径属性
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from contextlib import contextmanager
from contextvars import Context, ContextVar
from collections.abc import Iterator
from threading import RLock
from pathlib import Path

from satrap.core.storage.file_lock import FileLease


@dataclass(frozen=True)
class EnvironmentSnapshot:
    """单次操作使用的不可变宿主环境"""

    workspace_root: Path | None = None
    upload_root: Path | None = None
    sandbox_root: Path | None = None
    scope: str = ""
    project: str = ""
    revision: int = 0
    session_root: Path | None = None
    artifacts_root: Path | None = None
    worktree_id: str | None = None
    """宿主为当前任务绑定的受管 Git 工作树标识"""


_LOCK = RLock()
_WORKTREE: ContextVar[tuple[object, Path | None, Path, str] | None] = ContextVar("satrap_task_worktree", default=None)


@contextmanager
def bind_task_worktree(session: object, source: Path, workspace: Path, worktree_id: str) -> Iterator[None]:
    """
    仅为当前任务及子代理覆盖工作区, 会话的持久项目绑定仍由宿主管理

    参数:
    - session: 宿主已校验的会话实例
    - source: 工作树创建时使用的原项目目录
    - workspace: 受管工作树内实际提供给工具的项目目录
    - worktree_id: 已持久化的工作树标识
    """
    token = _WORKTREE.set((session, source, workspace, worktree_id))
    try:
        yield
    finally:
        _WORKTREE.reset(token)


def background_workspace_context() -> Context:
    """仅继承任务工作区, 让后台探索不继承用户身份或工具审批"""
    context = Context()
    context.run(_WORKTREE.set, _WORKTREE.get())
    return context


def acquire_worktree_lease() -> FileLease | None:
    """为当前任务工作树取得独立租约, 后台进程结束前保持有效"""
    task = _WORKTREE.get()
    if task is None:
        return None
    environment = environment_snapshot(task[0])
    if environment.session_root is None:
        raise RuntimeError("受管工作树没有会话存储目录")
    return FileLease(environment.session_root / "cache" / "worktrees" / f"{task[3]}.lease", shared=True)


def current_worktree_id() -> str | None:
    """返回当前任务的工作树标识, 用于后台作业和输入队列归属"""
    task = _WORKTREE.get()
    return task[3] if task is not None else None


@contextmanager
def bind_default_workspace() -> Iterator[None]:
    """临时回到会话原项目, 退出后恢复调用方原先的任务工作树"""
    token = _WORKTREE.set(None)
    try:
        yield
    finally:
        _WORKTREE.reset(token)


def _base_environment(session: object | None) -> EnvironmentSnapshot:
    """读取 session 的持久宿主快照, 不受当前任务的工作区覆盖影响"""
    snapshot: object = getattr(session, "_plugin_environment", None)
    return snapshot if isinstance(snapshot, EnvironmentSnapshot) else EnvironmentSnapshot()


def bind_environment(session: object, snapshot: EnvironmentSnapshot) -> EnvironmentSnapshot:
    """
    更新会话宿主绑定并递增版本

    参数:
    - session: 实际宿主会话
    - snapshot: 新的环境资料, 输入 revision 不作为版本来源

    返回:
    - 已绑定的快照; 内容未变化时沿用原版本
    """
    with _LOCK:
        previous = _base_environment(session)
        roots = {"workspace_root": snapshot.workspace_root, "upload_root": snapshot.upload_root,
                 "sandbox_root": snapshot.sandbox_root, "session_root": snapshot.session_root,
                 "artifacts_root": snapshot.artifacts_root}
        candidate = replace(snapshot, revision=previous.revision, worktree_id=None,
                            **{name: value.resolve() if value is not None else None for name, value in roots.items()})
        if previous == candidate:
            return previous
        candidate = replace(candidate, revision=previous.revision + 1)
        setattr(session, "_plugin_environment", candidate)
        return candidate


def environment_snapshot(session: object | None) -> EnvironmentSnapshot:
    """
    取得宿主环境, 未绑定时返回空快照

    参数:
    - session: 实际宿主会话, 独立工具可传 None

    返回:
    - 冻结环境资料, 尚未绑定的目录为 None
    """
    with _LOCK:
        snapshot = _base_environment(session)
        task = _WORKTREE.get()
        if task is None or task[0] is not session:
            return snapshot
        _, source, workspace, worktree_id = task
        if snapshot.workspace_root != source or not workspace.is_dir() or workspace.resolve() != workspace:
            raise RuntimeError("任务工作区已失效, 请检查受管 worktree")
        return replace(snapshot, workspace_root=workspace, worktree_id=worktree_id)
