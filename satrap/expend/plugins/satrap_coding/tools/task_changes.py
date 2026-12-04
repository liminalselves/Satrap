"""保存当前会话内按任务归属的编程工具文件变更回执"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Literal, cast

from satrap.core.storage.file_lock import FileLock
from satrap.core.storage.persist import atomic_write_text

from .file_io import FileChange
from .file_snapshot import path_key
from .constants import _SYSTEM_PROTECTED_ROOT
from .undo_store import UndoStore

_TASK_ID = re.compile(r"[0-9a-f]{32}")
"""匹配执行引擎生成的任务 ID"""
_DIGEST = re.compile(r"[0-9a-f]{64}")
"""匹配工具计算的 SHA-256 内容版本"""


@dataclass(frozen=True)
class TaskFileChange:
    """一次成功发布的工作区文件操作及其内容版本"""

    path: str
    """源文件的工作区相对路径, 新建时为创建路径"""
    operation: Literal["create", "modify", "move", "delete"]
    """由该次工具发布实际执行的操作"""
    before_sha256: str | None
    """源文件在准备阶段的内容版本, 新建时为 None"""
    after_sha256: str | None
    """本次成功发布的内容版本, 删除时为 None"""
    tool: str
    """执行该操作的编程工具名"""
    actor: Literal["main", "subagent"]
    """主工作流或继承该任务的子工作流"""
    new_path: str | None = None
    """移动后的工作区相对路径, 其他操作为 None"""


def capture_task_file_change(
    root: Path, tool: str, delegated: bool, change: FileChange, destination: Path | None = None,
) -> TaskFileChange | None:
    """
    将已发布的版本快照转换为工作区内的任务变更

    参数:
    - root: 本次写工具使用的规范工作区根
    - tool: 本次写调用的公开工具名
    - delegated: 是否由继承主任务的子代理执行
    - change: 已发布的文件原始版本和最终内容
    - destination: 移动的新路径, 其他操作为 None

    返回:
    - 可记录的任务变更; 无实际变更或与当前工作区无关时返回 None
    """
    if not change.changed:
        return None
    source = change.path.relative_to(root).as_posix() if change.path.is_relative_to(root) else None
    target = destination.relative_to(root).as_posix() if destination is not None and destination.is_relative_to(root) else None
    if source is None and target is None:
        return None
    before = change.version.digest if change.version is not None else None
    actor: Literal["main", "subagent"] = "subagent" if delegated else "main"
    if destination is not None:
        if source is None:
            assert target is not None
            return TaskFileChange(target, "create", None, before, tool, actor)
        if target is None:
            return TaskFileChange(source, "delete", before, None, tool, actor)
        return TaskFileChange(source, "move", before, before, tool, actor, target)
    assert source is not None
    if change.after is None:
        return TaskFileChange(source, "delete", before, None, tool, actor)
    return TaskFileChange(source, "create" if before is None else "modify",
                          before, sha256(change.after).hexdigest(), tool, actor)


@dataclass(frozen=True)
class TaskChangeStore:
    """用会话和工作区隔离持久化的任务文件变更清单"""

    directory: Path
    """编程插件持有的会话数据目录中的任务清单子目录"""
    namespace: str
    """由宿主会话 ID 和会话数据库共同确定的隔离键"""

    def _file(self, workspace: Path, task_id: str) -> Path:
        """用 workspace 和 task_id 选择会话范围内的单个任务文件"""
        if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
            raise ValueError("task_id 必须是任务返回的 32 位十六进制 ID")
        identity = sha256(os.fsencode(f"{self.namespace}\0{path_key(workspace)}\0{task_id}")).hexdigest()
        return self.directory / f"{identity}.json"

    def undo(self, workspace: Path, task_id: str) -> UndoStore:
        """
        取得存放原始正文的私有撤销日志

        参数:
        - workspace: 当前工具绑定的规范工作区
        - task_id: 本会话已知的执行任务 ID
        """
        return UndoStore(_SYSTEM_PROTECTED_ROOT / "coding-undo" / self._file(workspace, task_id).name)

    @staticmethod
    def _read(path: Path) -> list[dict[str, object]]:
        """读取完整清单文件 path, 缺失时返回空列表, 损坏时保留文件并让调用方报告失败"""
        try:
            with path.open(encoding="utf-8") as stream:
                payload: object = json.load(stream)
        except FileNotFoundError:
            return []
        if not isinstance(payload, dict):
            raise ValueError("任务变更清单内容无效")
        entries: object = payload.get("changes")
        if not isinstance(entries, list):
            raise ValueError("任务变更清单内容无效")
        keys = {field.name for field in fields(TaskFileChange)}
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != keys or not isinstance(entry["path"], str)
                    or (entry["new_path"] is not None and not isinstance(entry["new_path"], str))
                    or entry["operation"] not in ("create", "modify", "move", "delete")
                    or entry["actor"] not in ("main", "subagent")
                    or entry["tool"] not in ("write_file", "edit_file", "search_replace", "apply_patch")
                    or any(entry[key] is not None and (
                        not isinstance(entry[key], str) or _DIGEST.fullmatch(entry[key]) is None
                    ) for key in ("before_sha256", "after_sha256"))):
                raise ValueError("任务变更清单包含无效回执")
        return cast(list[dict[str, object]], entries)

    def append(self, workspace: Path, task_id: str, changes: list[TaskFileChange]) -> None:
        """
        把一次成功发布产生的文件变更写进同一任务

        参数:
        - workspace: 发布所使用的工作区
        - task_id: 工具执行作用域内的任务 ID
        - changes: 本次工具发布产生的实际变更, 保留输入顺序
        """
        path = self._file(workspace, task_id)
        with FileLock(path.with_suffix(".lock"), timeout=2):
            existing = self._read(path)
            payload = {"changes": [*existing, *(asdict(change) for change in changes)]}
            atomic_write_text(path, json.dumps(payload, ensure_ascii=True, allow_nan=False), durable=True)

    def read(self, workspace: Path, task_id: str) -> list[dict[str, object]]:
        """
        读取指定任务在当前会话和工作区内的变更

        参数:
        - workspace: 当前工具绑定的规范工作区
        - task_id: 当前任务或本会话已知的历史任务 ID

        返回:
        - 按记录顺序排列的变更, 任务没有记录时返回空列表
        """
        path = self._file(workspace, task_id)
        if not path.exists():
            return []
        with FileLock(path.with_suffix(".lock"), timeout=2):
            return self._read(path)
