"""同步和异步写工具共用的参数定义, 路径保护和快照准备"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from threading import Event

from satrap.core.approval.policy import PermissionEngine
from satrap.core.call_context import current_tool_task
from satrap.core.log import logger
from satrap.core.type.plugin_interop import PluginInteractionError
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.core.utils.TCBuilder.utils import tool_error
from satrap.edictum import AsyncSimpleSession, SimpleSession

from .file_batch import BatchFileEdit, FileEditBatch
from .file_io import FileChange, FileEditError, prepare_change
from .file_snapshot import FileVersion, path_key
from .paths import _FileProtectionMixin, _execution_guard, _full_access, _in_sandbox, _resolve_path, _tool_root
from .task_changes import TaskChangeStore, capture_task_file_change
from .undo_store import UndoState, record_before, settle_versions


_PATH = {"type": "string", "minLength": 1, "description": "文件路径，绝对路径或相对工作区"}
_CONTENT = {"type": "string", "description": "要写入的内容"}
_VERSION = {"type": "string", "minLength": 1, "description": "当前工作流从 read_file 取得的文件版本"}
_NEW = {"type": "string", "description": "替换文本，按行模式下空字符串删除所选行"}
_TEXT_FIELDS = {
    "old": {"type": "string", "minLength": 1, "description": "必须精确匹配的原文，仅用于文本模式"},
    "replace_all": {"type": "boolean", "default": False, "description": "替换全部匹配，否则要求唯一匹配"},
}
_LINE_FIELDS = {
    "start_line": {"type": "integer", "minimum": 1, "description": "起始行号，从 1 开始，包含该行"},
    "end_line": {"type": "integer", "minimum": 1, "description": "结束行号，包含该行"},
    "expected_old": {"type": "string", "description": "可选的原文校验，按行范围比较"},
}
_REPLACEMENTS = {
    "type": "array", "minItems": 1,
    "items": {
        "type": "object",
        "oneOf": [
            {"properties": {"mode": {"type": "string", "enum": ["text"]}, "new": _NEW, **_TEXT_FIELDS},
             "required": ["old", "new"], "additionalProperties": False},
            {"properties": {"mode": {"type": "string", "enum": ["lines"]}, "new": _NEW, **_LINE_FIELDS},
             "required": ["mode", "start_line", "end_line", "new"], "additionalProperties": False},
        ],
    },
    "description": "替换列表，支持文本或行范围模式，全部基于同一原始版本",
}
_MAX_PATCH_FILES = 32  # 限制单次审批需要同时审阅及锁定的文件数


class _FileWriteCore(_FileProtectionMixin, _ToolBase):
    """统一写工具的会话绑定, 权限边界和错误格式"""

    def __init__(self, engine: PermissionEngine, *, task_changes: TaskChangeStore | None = None) -> None:
        """
        初始化文件工具的会话权限和变更记录入口

        参数:
        - engine: 会话共享的审批及计划模式状态
        - task_changes: 可选的会话任务清单存储, 独立工具可省略
        """
        super().__init__()
        self.engine = engine
        self._session: SimpleSession | AsyncSimpleSession | None = None
        self._task_changes = task_changes

    def _bind(self, session: SimpleSession | AsyncSimpleSession) -> None:
        """注册时绑定工具所属的宿主会话 session"""
        self._session = session

    def _target(self, path: str) -> tuple[Path, Callable[[], None]]:
        """解析请求路径 path 并冻结提交前复核所需的权限条件"""
        abs_path = _resolve_path(path, _tool_root(self), full_access=_full_access(self))
        check = _execution_guard(self, self.engine, abs_path)
        check()
        return abs_path, check

    def _requires_approval(self, change: FileChange, session: SimpleSession | AsyncSimpleSession) -> bool:
        """当 change 有实际变更且目标位于 session 的沙箱外时请求审批"""
        return change.changed and not _in_sandbox(change.path, session, self.sandbox_root)

    def _write_error(self, error: OSError | ValueError | PluginInteractionError) -> dict[str, object]:
        """将准备阶段的 error 转成模型可读的结构化错误"""
        if isinstance(error, FileEditError):
            return error.result(self.get_tool_name())
        logger.warning(f"[satrap_coding] 文件准备失败: {error}")
        if isinstance(error, (PermissionError, PluginInteractionError)):
            code = "permission_denied"
        else:
            code = "invalid_arguments" if isinstance(error, ValueError) else "write_failed"
        return tool_error(self.get_tool_name(), str(error), code)

    def _prepare(
        self, path: Path, session: SimpleSession | AsyncSimpleSession, version: str | None, changes: Mapping[str, object],
    ) -> FileChange:
        """
        计算已通过边界检查的文件修改

        参数:
        - path: 已规范化的目标路径
        - session: 工具绑定的会话
        - version: read_file 返回的文件版本
        - changes: 当前操作使用的修改参数
        """
        return prepare_change(path, self.get_tool_name(), session, version, changes)

    def _commit_file(
        self, change: FileChange, check: Callable[[], None], cancelled: Event | None = None,
    ) -> dict[str, object]:
        """
        提交单文件修改, 在同一工作线程记录成功回执

        参数:
        - change: 已预检且批准的最终内容
        - check: 提交前复核文件边界的函数
        - cancelled: 异步取消信号, 同步调用省略

        返回:
        - 文件提交回执, 记录成功时附上任务 ID
        """
        return self._commit_recorded(
            (BatchFileEdit(change, check),), lambda observed: change.commit(check, cancelled, observed=observed),
        )

    def _commit_recorded(
        self, edits: tuple[BatchFileEdit, ...],
        publish: Callable[[dict[Path, FileVersion | None] | None], dict[str, object]],
    ) -> dict[str, object]:
        """
        先持久化撤销意图, 再发布文件并保存实际版本

        参数:
        - edits: 本次已预检的单文件或批量编辑
        - publish: 实际提交入口, 可接收发布身份的输出字典
        """
        task = current_tool_task()
        store = self._task_changes
        workspace = _tool_root(self)
        if (task is None or store is None
                or not any(item.change.changed and any(path.is_relative_to(workspace) for path in item.paths)
                           for item in edits)):
            return publish(None)
        task_id, _ = task
        journal = store.undo(workspace, task_id)
        result = None
        try:
            with journal.lock():
                previous = journal.read()
                initial: UndoState = {"paths": {}, "blocked": None, "pending": False, "revision": 0,
                                      "receipt": None, "preview": None}
                if previous is None and store.read(workspace, task_id):
                    initial["blocked"] = "任务包含早于撤销日志的文件操作"
                initial = previous or initial
                if initial["receipt"] is not None:
                    raise FileEditError("task_already_undone", "文件变更已经撤销, 请使用新的任务修改")
                blocked = initial["blocked"] or ("先前的文件提交结果未能确认" if initial["pending"] else None)
                paths = initial["paths"]
                if blocked is None:
                    try:
                        paths = record_before(workspace, initial, edits)
                    except (OSError, ValueError) as error:
                        blocked = str(error)
                        logger.info(f"[satrap_coding] 任务 {task_id} 无法完整撤销: {error}")
                draft: UndoState = {**initial, "paths": paths, "blocked": blocked, "pending": True}
                journal.write(draft)
                observed: dict[Path, FileVersion | None] = {}
                result = publish(observed)
                if result.get("rollback_failed"):
                    journal.write({**draft, "blocked": "文件操作回滚不完整", "pending": False})
                    return result
                if not (result.get("ok") or result.get("error_type") == "cleanup_failed") or not result.get("changed"):
                    journal.write(initial)
                    return result
                if blocked is None:
                    try:
                        paths = settle_versions(workspace, paths, observed)
                    except (OSError, ValueError) as error:
                        blocked = str(error)
                        logger.warning(f"[satrap_coding] 无法确认任务 {task_id} 发布后的版本: {error}")
                journal.write({**draft, "paths": paths if blocked is None else {}, "blocked": blocked,
                               "pending": False, "revision": initial["revision"] + 1, "preview": None})
                return {**self._record_changes(result, workspace, edits), "undo_available": blocked is None}
        except FileEditError as error:
            return self._write_error(error)
        except (OSError, ValueError) as error:
            logger.warning(f"[satrap_coding] 任务 {task_id} 的撤销快照记录失败: {error}")
            if result is not None:
                return {**self._record_changes(result, workspace, edits), "undo_available": False}
            return tool_error(self.get_tool_name(), str(error), "snapshot_failed")

    def _record_changes(
        self, result: dict[str, object], workspace: Path, edits: tuple[BatchFileEdit, ...],
    ) -> dict[str, object]:
        """
        仅把成功发布的实际文件变更归属到活动任务

        参数:
        - result: 已发生的文件发布回执
        - workspace: 本次发布所使用的工作区
        - edits: 对应的文件原始版本和最终内容, 移动项含新路径

        返回:
        - 发布回执; 存储失败时保留文件发布结果并标明 task_changes_recorded 为 False
        """
        task = current_tool_task()
        store = self._task_changes
        published = result.get("ok") or result.get("error_type") == "cleanup_failed"
        if store is None or task is None or not published or not result.get("changed"):
            return result
        task_id, delegated = task
        rows = []
        for edit in edits:
            destination = edit.destination[0] if edit.destination is not None else None
            row = capture_task_file_change(workspace, self.get_tool_name(), delegated, edit.change, destination)
            if row is not None:
                rows.append(row)
        if not rows:
            return result
        try:
            store.append(workspace, task_id, rows)
        except (OSError, ValueError) as error:
            logger.warning(f"[satrap_coding] 无法记录任务 {task_id} 的文件变更: {error}")
            return {**result, "task_id": task_id, "task_changes_recorded": False}
        return {**result, "task_id": task_id}


class _WriteFileCore(_FileWriteCore):
    """新建, 覆盖或追加文件的模型工具定义"""

    tool_name = "write_file"
    description = "新建或覆盖文件。新建前用 list_dir 查看适用的目录指令；覆盖已有文件需 read_file 完整读取；append=true 需读取最后一行"
    params_dict = {
        "path": _PATH,
        "content": _CONTENT,
        "append": {"type": "boolean", "default": False, "description": "为 true 时追加到末尾"},
        "read_version": _VERSION,
    }


class _EditFileCore(_FileWriteCore):
    """单个文本或行范围替换的模型工具定义"""

    tool_name = "edit_file"
    description = "修改 read_file 已完整返回的行。文本模式默认要求 old 唯一匹配；按行模式使用 1 基闭区间"
    params_dict = {
        "path": _PATH, "read_version": _VERSION, "new": _NEW,
        "mode": {"type": "string", "enum": ["text", "lines"], "default": "text", "description": "选择文本或行范围"},
        **_TEXT_FIELDS, **_LINE_FIELDS,
    }


class _SearchReplaceCore(_FileWriteCore):
    """在一次文件快照上应用多个互不重叠的替换"""

    tool_name = "search_replace"
    description = "在同一份 read_file 快照上批量替换。全部按原文定位，任一项失败或重叠则整批取消"
    params_dict = {
        "path": _PATH, "read_version": _VERSION,
        "replacements": _REPLACEMENTS,
    }


class _ApplyPatchCore(_FileWriteCore):
    """在一批内新建, 修改, 移动或删除文本文件"""

    tool_name = "apply_patch"
    description = "批量新建、修改、移动或删除 UTF-8 文本文件。新建或移动前用 list_dir 查看目标的目录指令；除新建外须提供 read_version"
    params_dict = {
        "files": {
            "type": "array", "minItems": 1, "maxItems": _MAX_PATCH_FILES,
            "items": {
                "type": "object",
                "oneOf": [
                    {
                        "properties": {"path": _PATH, "read_version": _VERSION, "replacements": _REPLACEMENTS},
                        "required": ["path", "read_version", "replacements"],
                        "additionalProperties": False,
                    },
                    {
                        "properties": {"path": _PATH, "content": _CONTENT},
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                    {
                        "properties": {
                            "path": _PATH, "read_version": _VERSION,
                            "new_path": {**_PATH, "description": "移动的新路径，目标必须不存在"},
                        },
                        "required": ["path", "read_version", "new_path"],
                        "additionalProperties": False,
                    },
                    {
                        "properties": {
                            "path": _PATH, "read_version": _VERSION,
                            "delete": {"type": "boolean", "const": True, "description": "删除当前文件时设为 true"},
                        },
                        "required": ["path", "read_version", "delete"],
                        "additionalProperties": False,
                    },
                ],
            },
            "description": "操作按数组顺序发布，每个路径只出现一次（包括移动目标），新建和移动目标必须不存在",
        },
    }

    def _prepare_batch(
        self, files: list[dict[str, object]], session: SimpleSession | AsyncSimpleSession,
    ) -> FileEditBatch | dict[str, object]:
        """
        在审批前为每个文件验证路径和匹配范围, 冻结本批全部字节

        参数:
        - files: 每项的路径和对应的新建, 修改, 移动或删除参数
        - session: 持有已读证据及权限的宿主会话
        """
        if not isinstance(files, list) or not 1 <= len(files) <= _MAX_PATCH_FILES:
            return tool_error(self.tool_name, f"files 必须包含 1 至 {_MAX_PATCH_FILES} 个文件", "invalid_arguments")
        paths: set[str] = set()
        identities: set[tuple[int, int]] = set()
        edits: list[BatchFileEdit] = []
        for index, entry in enumerate(files, start=1):
            path = entry.get("path") if isinstance(entry, dict) else None
            target: Path | None = None
            new_path: str | None = None
            try:
                if not isinstance(entry, dict) or not isinstance(path, str) or not path:
                    raise FileEditError("invalid_arguments", "每项必须提供非空的 path")
                target, check = self._target(path)
                destination = None
                if "new_path" in entry:
                    raw = entry["new_path"]
                    if not isinstance(raw, str) or not raw:
                        raise FileEditError("invalid_arguments", "new_path 必须为非空文本")
                    new_path = raw
                    destination = self._target(raw)
                    self._check_new_path(raw)
                change = self._prepare_patch_entry(path, target, session, entry)
                item = BatchFileEdit(change, check, destination)
                keys = {path_key(member) for member in item.paths}
                if len(keys) != len(item.paths) or keys & paths:
                    raise FileEditError("duplicate_file", "新建、修改、移动和删除的路径不能重复")
                try:
                    before = change.before or b""
                    if b"\0" in before or b"\0" in (change.after or b""):
                        raise UnicodeError("文件包含 NUL")
                    before.decode("utf-8")
                except UnicodeError as error:
                    raise FileEditError("invalid_file", "批量编辑只支持 UTF-8 文本文件") from error
                if change.version is not None:
                    identity = change.version.stamp[:2]
                    if identity[1] and identity in identities:
                        raise FileEditError("duplicate_file", "不同路径指向同一个文件")
                    identities.add(identity)
                paths.update(keys)
                edits.append(item)
            except (OSError, ValueError, PluginInteractionError) as error:
                result = {**self._write_error(error), "file_index": index, "path": str(target) if target else path}
                if new_path is not None:
                    result["new_path"] = new_path
                return result
        for index, item in enumerate(edits, start=1):
            try:
                if any(path_key(parent) in paths for member in item.paths for parent in member.parents):
                    raise FileEditError("path_conflict", "同一批次不能让文件同时作为另一目标的父目录")
                item.check()
                if item.destination is not None:
                    item.destination[1]()
            except (OSError, ValueError, PluginInteractionError) as error:
                return {**self._write_error(error), "file_index": index, "path": str(item.change.path)}
        return FileEditBatch(tuple(edits))

    def _prepare_patch_entry(
        self, path: str, target: Path, session: SimpleSession | AsyncSimpleSession, entry: dict[str, object],
    ) -> FileChange:
        """
        按操作语义准备一个已经通过边界检查的源文件

        参数:
        - path: 用户提供的原始路径, 用于发现指向不存在目标的链接
        - target: 解析并检查权限后的实际文件路径
        - session: 提供当前执行者已读证据的宿主会话
        - entry: 包含本次操作字段的原始请求
        """
        if set(entry) == {"path", "content"}:
            if not isinstance(entry["content"], str):
                raise FileEditError("invalid_arguments", "content 必须为文本")
            self._check_new_path(path)
            try:
                return prepare_change(target, "write_file", session, None, {"content": entry["content"], "append": False})
            except FileEditError as error:
                if error.code == "read_required":
                    raise FileEditError("file_exists", "新建目标已经存在, 请读取后使用修改操作") from error
                raise
        version = entry.get("read_version")
        if not isinstance(version, str) or not version:
            raise FileEditError("invalid_arguments", "read_version 必须为非空文本")
        fields = set(entry)
        if fields == {"path", "read_version", "replacements"}:
            return prepare_change(target, "search_replace", session, version, entry)
        if fields == {"path", "read_version", "new_path"} or (
            fields == {"path", "read_version", "delete"} and entry["delete"] is True
        ):
            if (_tool_root(self) / path).is_symlink():
                raise FileEditError("invalid_file", "移动或删除的源必须是普通文件")
            return prepare_change(target, "file_delete", session, version, entry)
        raise FileEditError("invalid_arguments", "每项只能指定新建、修改、移动或删除中的一种操作")

    def _check_new_path(self, path: str) -> None:
        """校验新建或移动的原始 path, 已存在但目标为空的链接也视为占用"""
        try:
            (_tool_root(self) / path).lstat()
        except FileNotFoundError:
            return
        raise FileEditError("file_exists", "目标路径已经存在")

    def _batch_requires_approval(self, batch: FileEditBatch, session: SimpleSession | AsyncSimpleSession) -> bool:
        """当 batch 含有 session 沙箱外的实际修改时申请整批审批"""
        return any(
            item.change.changed and any(not _in_sandbox(path, session, self.sandbox_root) for path in item.paths)
            for item in batch.files
        )

    def _commit_batch(self, batch: FileEditBatch, cancelled: Event | None = None) -> dict[str, object]:
        """
        发布已审批批次并一次记录该批的成功回执

        参数:
        - batch: 已冻结的文件内容和审批条件
        - cancelled: 异步取消信号, 同步调用省略

        返回:
        - 批次回执; 批次整体失败时不生成成功变更记录
        """
        return self._commit_recorded(batch.files, lambda observed: batch.commit(cancelled, observed=observed))
