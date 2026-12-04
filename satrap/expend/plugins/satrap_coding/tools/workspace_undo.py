"""预览并有条件地撤销同一任务发布的文件变更"""
from __future__ import annotations

from functools import partial
from pathlib import Path
from threading import Event
from uuid import uuid4
import asyncio

from satrap.core.approval.policy import RiskLevel
from satrap.core.log import logger
from satrap.core.type.plugin_interop import PluginInteractionError
from satrap.core.utils.TCBuilder import AsyncTool, Tool
from satrap.core.utils.TCBuilder.utils import tool_error
from satrap.edictum import AsyncSimpleSession, SimpleSession

from .approval import _approve_async, _approve_sync
from .async_write import _commit_async
from .file_batch import BatchFileEdit, FileEditBatch
from .file_io import FileChange, FileEditError, _snapshot
from .file_metadata import restore_undo_metadata
from .paths import _execution_guard, _in_sandbox, _tool_root
from .undo_store import UndoStore, original_bytes, undo_version
from .write_core import _FileWriteCore, _MAX_PATCH_FILES


class _WorkspaceUndoCore(_FileWriteCore):
    """从私有快照构建整批逆向操作并复用文件发布器"""

    tool_name = "workspace_undo"
    description = "预览当前会话的历史任务文件撤销；使用预览 ID 显式批准后按整批恢复"
    params_dict = {
        "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$", "description": "需要恢复的任务 ID"},
        "operation": {"type": "string", "enum": ["preview", "apply"], "default": "preview"},
        "preview_id": {"type": "string", "description": "执行撤销所需的预览回执 ID"},
    }

    def _prepare_undo(
        self, task_id: str, operation: str, preview_id: str,
    ) -> dict[str, object] | tuple[UndoStore, FileEditBatch]:
        """
        按任务记录构建逆向修改, 预览只读取工作区

        参数:
        - task_id: 同会话及工作区内的原始任务 ID
        - operation: preview 生成预览, apply 构建供审批的冻结计划
        - preview_id: apply 时必须匹配的预览标识
        """
        if operation not in ("preview", "apply"):
            return tool_error(self.tool_name, "operation 必须为 preview 或 apply", "invalid_arguments")
        root = _tool_root(self)
        store = self._task_changes
        if store is None:
            return tool_error(self.tool_name, "当前会话没有撤销快照存储", "not_undoable")
        try:
            journal = store.undo(root, task_id)
            with journal.lock():
                state = journal.read()
                if state is None:
                    raise FileEditError("not_undoable", "该任务没有可恢复的原始文件快照")
                if state["receipt"] is not None:
                    if operation == "apply" and state["receipt"].get("preview_id") != preview_id:
                        raise FileEditError("stale_preview", "该任务已经通过另一份预览撤销")
                    return state["receipt"]
                if state["pending"] or state["blocked"]:
                    raise FileEditError("not_undoable", state["blocked"] or "先前发布或撤销的结果未能确认")
                if operation == "apply" and (not preview_id or preview_id != state.get("preview")):
                    raise FileEditError("stale_preview", "请先预览并使用该版本的 preview_id")
                edits: list[BatchFileEdit] = []
                for name, entry in state["paths"].items():
                    if not entry["original"] and not entry["last"]:
                        continue
                    path = root / name
                    if not path.is_relative_to(root) or path == root or path.resolve() != path:
                        raise FileEditError("undo_conflict", f"撤销路径发生变化: {name}")
                    reason = self._protection_reason(path, root)
                    if reason is not None:
                        raise PermissionError(reason)
                    current, version = _snapshot(path)
                    if undo_version(path, version) != entry["last"]:
                        raise FileEditError("undo_conflict", f"任务发布后文件又发生变化: {name}")
                    raw = original_bytes(entry)
                    original = entry["original"]
                    meta = original["metadata"] if original is not None else None
                    restore = (partial(restore_undo_metadata, metadata=original["metadata"], mtime_ns=original["stamp"][3])
                               if original is not None else None)
                    metadata_changed = entry["last"] is not None and meta is not None and entry["last"]["metadata"] != meta
                    if raw == current and not metadata_changed:
                        continue
                    check = _execution_guard(self, self.engine, path)
                    if operation == "apply":
                        check()
                    edits.append(BatchFileEdit(
                        FileChange(path, self.tool_name, current, version, raw, (), force=metadata_changed),
                        check, restore_metadata=restore,
                    ))
                if len(edits) > _MAX_PATCH_FILES:
                    raise FileEditError("not_undoable", f"撤销最多支持 {_MAX_PATCH_FILES} 个净变更路径")
                targets = {edit.change.path for edit in edits}
                if any(parent in targets for target in targets for parent in target.parents):
                    raise FileEditError("undo_conflict", "撤销包含互为父子目录的目标")
                batch = FileEditBatch(tuple(edits))
                if operation == "apply":
                    return journal, batch
                token = state.get("preview") or uuid4().hex
                if token != state.get("preview"):
                    journal.write({**state, "preview": token})
                return {"ok": True, "task_id": task_id, "preview_id": token, "status": "preview", **batch.action()}
        except TimeoutError:
            return tool_error(self.tool_name, "任务正在发布文件, 请稍后重试", "task_busy")
        except (OSError, ValueError, PluginInteractionError) as error:
            return self._write_error(error)

    def _apply(
        self, journal: UndoStore, batch: FileEditBatch, task_id: str, preview_id: str, cancelled: Event | None = None,
    ) -> dict[str, object]:
        """
        在任务锁和共享路径锁下重新校验并提交逆向修改

        参数:
        - journal: 原任务所属的私有撤销日志
        - batch: 用户批准的逆向修改
        - task_id: 已批准的撤销目标任务 ID
        - preview_id: 审批前冻结的任务版本标识
        - cancelled: 异步取消传给文件发布器的信号
        """
        result: dict[str, object] | None = None
        try:
            with journal.lock():
                state = journal.read()
                if state is None or state.get("preview") != preview_id:
                    raise FileEditError("stale_preview", "任务版本已改变, 请重新预览")
                if state["receipt"] is not None:
                    return state["receipt"]
                if state["pending"] or state["blocked"]:
                    raise FileEditError("not_undoable", "此前的文件变更结果无法确认")
                root = _tool_root(self)
                expected = state["paths"]

                def preflight() -> None:
                    """在批次锁内重新核验审批前冻结的文件属性"""
                    for item in batch.files:
                        change = item.change
                        item.check()
                        relative = change.path.relative_to(root).as_posix()
                        if undo_version(change.path, change.version) != expected[relative]["last"]:
                            raise FileEditError("undo_conflict", f"文件访问属性已改变: {relative}")

                journal.write({**state, "pending": True})
                result = (batch.commit(cancelled, preflight=preflight) if batch.files
                          else {"ok": True, "changed": False, "files": []})
                if "tool_name" in result:
                    result["tool_name"] = self.tool_name
                if result.get("ok") or result.get("error_type") == "cleanup_failed":
                    result.update(task_id=task_id, preview_id=preview_id, status="undone")
                    journal.write({**state, "paths": {}, "receipt": result})
                elif result.get("rollback_failed"):
                    journal.write({**state, "blocked": "撤销失败且回滚不完整"})
                else:
                    journal.write(state)
                return result
        except TimeoutError:
            return tool_error(self.tool_name, "任务正在发布文件, 请稍后重试", "task_busy")
        except (OSError, ValueError, PluginInteractionError) as error:
            if result is not None:
                logger.warning(f"[satrap_coding] 无法保存任务 {task_id} 的撤销回执: {error}")
                return {**result, "undo_recorded": False}
            return self._write_error(error)


class WorkspaceUndoTool(_WorkspaceUndoCore, Tool):
    """同步预览和审批任务文件撤销"""

    def execute(self, task_id: str, operation: str = "preview", preview_id: str = "") -> dict[str, object] | str:
        """
        预览或执行任务撤销

        参数:
        - task_id: 原始文件变更任务
        - operation: preview 或 apply
        - preview_id: apply 前一次预览的 ID
        """
        prepared = self._prepare_undo(task_id, operation, preview_id)
        if isinstance(prepared, dict):
            return prepared
        journal, batch = prepared
        session = self._session
        assert isinstance(session, SimpleSession)
        if any(not _in_sandbox(edit.change.path, session, self.sandbox_root) for edit in batch.files):
            allowed, reason = _approve_sync(session, self.engine, "file_write", RiskLevel.WRITE,
                                            f"撤销任务 {task_id}", action=batch.action(), tool_name=self.tool_name)
            if not allowed:
                return reason
        return self._apply(journal, batch, task_id, preview_id)


class AsyncWorkspaceUndoTool(_WorkspaceUndoCore, AsyncTool):
    """异步预览和审批任务文件撤销"""

    async def execute(self, task_id: str, operation: str = "preview", preview_id: str = "") -> dict[str, object] | str:
        """
        预览或执行任务撤销

        参数:
        - task_id: 原始文件变更任务
        - operation: preview 或 apply
        - preview_id: apply 前一次预览的 ID
        """
        prepared = await asyncio.to_thread(self._prepare_undo, task_id, operation, preview_id)
        if isinstance(prepared, dict):
            return prepared
        journal, batch = prepared
        session = self._session
        assert isinstance(session, AsyncSimpleSession)
        if any(not _in_sandbox(edit.change.path, session, self.sandbox_root) for edit in batch.files):
            action = await asyncio.to_thread(batch.action)
            allowed, reason = await _approve_async(session, self.engine, "file_write", RiskLevel.WRITE,
                                                   f"撤销任务 {task_id}", action=action, tool_name=self.tool_name)
            if not allowed:
                return reason
        return await _commit_async(partial(self._apply, journal, batch, task_id, preview_id))

    async def run_for_user(
        self, task_id: str, operation: str = "preview", preview_id: str = "",
    ) -> dict[str, object]:
        """
        供前端用户直接确认后预览或执行任务撤销, 不在聊天空闲期触发模型工具审批卡

        参数:
        - task_id: 原始文件变更任务 ID
        - operation: preview 或 apply
        - preview_id: apply 前一次预览的 ID

        返回:
        - 与 workspace_undo 契约一致的字典结果
        """
        prepared = await asyncio.to_thread(self._prepare_undo, task_id, operation, preview_id)
        if isinstance(prepared, dict):
            return prepared
        journal, batch = prepared
        return await _commit_async(partial(self._apply, journal, batch, task_id, preview_id))
