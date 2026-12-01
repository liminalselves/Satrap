"""同步和异步写工具共用的参数定义, 路径保护和快照准备"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from satrap.core.approval.policy import PermissionEngine
from satrap.core.log import logger
from satrap.core.utils.TCBuilder.tool_base import _ToolBase
from satrap.core.utils.TCBuilder.utils import tool_error
from satrap.edictum import AsyncSimpleSession, SimpleSession

from .file_io import FileChange, FileEditError, prepare_change
from .paths import _FileProtectionMixin, _execution_guard, _full_access, _in_sandbox, _resolve_path, _tool_root


_PATH = {"type": "string", "minLength": 1, "description": "文件路径，绝对路径或相对工作区"}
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


class _FileWriteCore(_FileProtectionMixin, _ToolBase):
    """统一写工具的会话绑定, 权限边界和错误格式"""

    def __init__(self, engine: PermissionEngine) -> None:
        """用会话共享的权限引擎 engine 初始化文件写工具"""
        super().__init__()
        self.engine = engine
        self._session: SimpleSession | AsyncSimpleSession | None = None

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

    def _write_error(self, error: OSError | ValueError) -> dict[str, object]:
        """将准备阶段的 error 转成模型可读的结构化错误"""
        if isinstance(error, FileEditError):
            return error.result(self.get_tool_name())
        logger.warning(f"[satrap_coding] 文件准备失败: {error}")
        if isinstance(error, PermissionError):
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


class _WriteFileCore(_FileWriteCore):
    """新建, 覆盖或追加文件的模型工具定义"""

    tool_name = "write_file"
    description = "新建或覆盖文件。覆盖已有文件需 read_file 完整读取；append=true 需读取已有文件最后一行"
    params_dict = {
        "path": _PATH,
        "content": {"type": "string", "description": "要写入的内容"},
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
        "replacements": {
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
        },
    }
