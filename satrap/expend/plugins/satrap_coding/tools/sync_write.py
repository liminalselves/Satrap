"""同步文件写入, 精确修改和批量替换入口"""
from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from satrap.core.approval.policy import RiskLevel
from satrap.core.utils.TCBuilder import Tool
from satrap.edictum import SimpleSession

from .approval import _approve_sync
from .validation import require_bound_session
from .write_core import _ApplyPatchCore, _EditFileCore, _FileWriteCore, _SearchReplaceCore, _WriteFileCore


class _SyncFileWriter(_FileWriteCore, Tool):
    """在同步工具入口协调审批与原子提交"""

    def _run(self, path: str, read_version: str | None, changes: Mapping[str, object]) -> dict[str, object] | str:
        """
        固定修改内容, 等待审批并提交

        参数:
        - path: 请求的文件路径
        - read_version: 当前工作流通过 read_file 取得的文件版本
        - changes: 写入或替换参数
        """
        session = require_bound_session(cast(SimpleSession | None, self._session), self.get_tool_name())
        try:
            target, check = self._target(path)
            change = self._prepare(target, session, read_version, changes)
        except (OSError, ValueError) as error:
            return self._write_error(error)
        if self._requires_approval(change, session):
            action = change.action()
            allowed, message = _approve_sync(
                session, self.engine, "file_write", RiskLevel.WRITE, f"{self.tool_name} {target}",
                action=action, tool_name=self.get_tool_name(),
            )
            if not allowed:
                return message
        return self._commit_file(change, check)


class WriteFileTool(_WriteFileCore, _SyncFileWriter):
    """同步执行文件写入或追加"""

    def execute(self, path: str, content: str, append: bool = False, *, read_version: str | None = None) -> dict[str, object] | str:
        """
        验证修改证据后执行操作

        参数:
        - path: 文件路径
        - content: 写入内容
        - append: 是否追加到文件结尾, 默认为覆盖
        - read_version: 当前版本, 仅新建文件时可以省略
        """
        return self._run(path, read_version, {"content": content, "append": append})

class EditFileTool(_EditFileCore, _SyncFileWriter):
    """同步执行单个文本或行范围替换"""

    def execute(
        self, path: str, new: str, read_version: str, *, mode: str = "text", **changes: object,
    ) -> dict[str, object] | str:
        """
        验证修改证据后执行操作

        参数:
        - path: 文件路径
        - new: 替换文本, 按行模式下空文本删除所选行
        - read_version: read_file 返回的当前版本
        - mode: text 精确匹配或 lines 按行替换
        - changes: 文本模式传 old 和可选的 replace_all, 行模式传 1 基闭区间 start_line 和 end_line,
          可用 expected_old 校验选中行的原文
        """
        return self._run(path, read_version, {"mode": mode, "new": new, **changes})

class SearchReplaceTool(_SearchReplaceCore, _SyncFileWriter):
    """同步执行原始版本上的批量替换"""

    def execute(self, path: str, replacements: list[dict[str, object]], read_version: str) -> dict[str, object] | str:
        """
        验证修改证据后执行操作

        参数:
        - path: 文件路径
        - replacements: 一起在原始文件上定位的替换项
        - read_version: read_file 返回的当前版本
        """
        return self._run(path, read_version, {"replacements": replacements})


class ApplyPatchTool(_ApplyPatchCore, Tool):
    """同步协调多文件预检, 审批与提交"""

    def execute(self, files: list[dict[str, object]]) -> dict[str, object] | str:
        """使用 files 指定的路径, 文件版本和操作参数提交一批变更"""
        session = require_bound_session(cast(SimpleSession | None, self._session), self.tool_name)
        batch = self._prepare_batch(files, session)
        if isinstance(batch, dict):
            return batch
        if self._batch_requires_approval(batch, session):
            allowed, message = _approve_sync(
                session, self.engine, "file_write", RiskLevel.WRITE, f"批量变更 {len(batch.files)} 个文件",
                action=batch.action(), tool_name=self.tool_name,
            )
            if not allowed:
                return message
        return self._commit_batch(batch)
