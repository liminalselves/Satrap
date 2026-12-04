"""异步文件写入, 精确修改和批量替换入口"""
from __future__ import annotations

import asyncio
from threading import Event
from collections.abc import Callable, Mapping
from functools import partial
from typing import cast

from satrap.core.approval.policy import RiskLevel
from satrap.core.utils.TCBuilder import AsyncTool
from satrap.edictum import AsyncSimpleSession

from .approval import _approve_async
from .validation import require_bound_session
from .write_core import _ApplyPatchCore, _EditFileCore, _FileWriteCore, _SearchReplaceCore, _WriteFileCore


async def _commit_async(commit: Callable[[Event], dict[str, object]]) -> dict[str, object]:
    """在线程中运行 commit, 取消时等待实际发布或回滚完成"""
    cancelled = Event()
    task = asyncio.create_task(asyncio.to_thread(commit, cancelled))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        result = task.result()
        if (result.get("ok") and result.get("changed")) or result.get("rollback_failed") or result.get("cleanup_failed"):
            return result  # 返回已发生的发布或尚未恢复的文件
        raise


class _AsyncFileWriter(_FileWriteCore, AsyncTool):
    """在异步工具入口协调审批与原子提交"""

    async def _run(self, path: str, read_version: str | None, changes: Mapping[str, object]) -> dict[str, object] | str:
        """
        固定修改内容, 等待审批并提交

        参数:
        - path: 请求的文件路径
        - read_version: 当前工作流通过 read_file 取得的文件版本
        - changes: 写入或替换参数
        """
        session = require_bound_session(cast(AsyncSimpleSession | None, self._session), self.get_tool_name())
        try:
            target, check = self._target(path)
            change = await asyncio.to_thread(self._prepare, target, session, read_version, changes)
        except (OSError, ValueError) as error:
            return self._write_error(error)
        if self._requires_approval(change, session):
            action = await asyncio.to_thread(change.action)
            allowed, message = await _approve_async(
                session, self.engine, "file_write", RiskLevel.WRITE, f"{self.tool_name} {target}",
                action=action, tool_name=self.get_tool_name(),
            )
            if not allowed:
                return message
        return await _commit_async(partial(self._commit_file, change, check))


class AsyncWriteFileTool(_WriteFileCore, _AsyncFileWriter):
    """异步执行文件写入或追加"""

    async def execute(self, path: str, content: str, append: bool = False, *, read_version: str | None = None) -> dict[str, object] | str:
        """
        验证修改证据后执行操作

        参数:
        - path: 文件路径
        - content: 写入内容
        - append: 是否追加到文件结尾, 默认为覆盖
        - read_version: 当前版本, 仅新建文件时可以省略
        """
        return await self._run(path, read_version, {"content": content, "append": append})

class AsyncEditFileTool(_EditFileCore, _AsyncFileWriter):
    """异步执行单个文本或行范围替换"""

    async def execute(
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
        return await self._run(path, read_version, {"mode": mode, "new": new, **changes})

class AsyncSearchReplaceTool(_SearchReplaceCore, _AsyncFileWriter):
    """异步执行原始版本上的批量替换"""

    async def execute(self, path: str, replacements: list[dict[str, object]], read_version: str) -> dict[str, object] | str:
        """
        验证修改证据后执行操作

        参数:
        - path: 文件路径
        - replacements: 一起在原始文件上定位的替换项
        - read_version: read_file 返回的当前版本
        """
        return await self._run(path, read_version, {"replacements": replacements})


class AsyncApplyPatchTool(_ApplyPatchCore, AsyncTool):
    """异步协调多文件预检, 审批与提交"""

    async def execute(self, files: list[dict[str, object]]) -> dict[str, object] | str:
        """使用 files 指定的路径, 文件版本和操作参数, 在线程中提交整批变更"""
        session = require_bound_session(cast(AsyncSimpleSession | None, self._session), self.tool_name)
        batch = await asyncio.to_thread(self._prepare_batch, files, session)
        if isinstance(batch, dict):
            return batch
        if self._batch_requires_approval(batch, session):
            action = await asyncio.to_thread(batch.action)
            allowed, message = await _approve_async(
                session, self.engine, "file_write", RiskLevel.WRITE, f"批量变更 {len(batch.files)} 个文件",
                action=action, tool_name=self.tool_name,
            )
            if not allowed:
                return message
        return await _commit_async(partial(self._commit_batch, batch))
