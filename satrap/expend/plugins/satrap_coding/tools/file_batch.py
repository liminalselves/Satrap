"""在共享写锁内执行已审批的多文件修改, 失败时有条件地恢复本批发布的文件"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from errno import EEXIST, ENOTEMPTY, ENOTSUP, EXDEV
import os
from pathlib import Path
from stat import S_ISDIR
from threading import Event

from satrap.core.log import logger
from satrap.core.type.plugin_interop import PluginInteractionError
from satrap.core.utils.TCBuilder.utils import tool_error

from .file_io import FileChange, FileEditError, StagedEdit, _snapshot, file_edit_lock, stage_edit
from .file_metadata import unlink_file
from .file_snapshot import FileVersion, file_stamp, path_key


@dataclass(frozen=True)
class BatchFileEdit:
    """一个已准备的文件及其提交前复核条件"""

    change: FileChange  # 预检时固定的文件原始版本和最终字节
    check: Callable[[], None]  # 审批前冻结的目标权限与会话来源
    destination: tuple[Path, Callable[[], None]] | None = None  # 移动的目标路径及其独立授权
    restore_metadata: Callable[[Path], None] | None = None  # 撤销时还原暂存文件属性的回调

    @property
    def paths(self) -> tuple[Path, ...]:
        """返回同一操作需要保护并锁定的所有路径"""
        return (self.change.path,) if self.destination is None else (self.change.path, self.destination[0])

    def verify(self, cancelled: Event | None = None) -> None:
        """复核源版本和目标空闲状态, cancelled 指示当前批次已取消"""
        self.change.verify(self.check, cancelled)
        if self.destination is not None:
            target, check = self.destination
            check()
            try:
                target.lstat()
            except FileNotFoundError:
                return
            raise FileEditError("stale_file", "移动的目标路径已被占用")

    def action(self) -> dict[str, object]:
        """生成独立的删除, 移动或写入审批项"""
        result = self.change.action()
        if self.destination is not None:
            target, _ = self.destination
            result.update(operation="move", new_path=str(target), after=result["before"], diff="")
        elif self.change.after is None:
            result["operation"] = "delete"
        elif self.change.force:
            result["restore_metadata"] = True
        return result

    def receipt(self) -> dict[str, object]:
        """返回该操作实际变更的路径"""
        result = {**self.change.receipt(), "created": self.change.before is None}
        if self.destination is not None:
            result.update(operation="move", new_path=str(self.destination[0]))
        elif self.change.after is None:
            result["operation"] = "delete"
        return result


def _verify_published(path: Path, content: bytes, stamp: tuple[int, ...]) -> FileVersion:
    """
    确认文件仍是本批发布或移出的版本

    参数:
    - path: 待核验的当前路径
    - content: 预期字节
    - stamp: 文件身份, 可省略移动或建立硬链接会改变的 ctime
    """
    if path.resolve() == path:
        raw, version = _snapshot(path)
        if version is not None and raw == content and version.stamp[:len(stamp)] == stamp:
            if file_stamp(path.lstat())[:4] == version.stamp[:4]:
                return version
    raise FileEditError("stale_file", "文件已被其他操作修改, 保留当前内容")


@dataclass
class _StagedWrite:
    """已准备的新建或修改及其回滚记录"""

    item: BatchFileEdit  # 已审批的单路径操作
    backup: StagedEdit | None  # 原文件的暂存入口, 新建时为空
    updated: StagedEdit  # 待发布的最终内容
    published: bool = False  # 已发布新内容, 或已暂移待替换的原文件
    detached: bool = False  # Windows 不支持硬链接时, 原文件已暂移但替换内容尚未发布
    version: FileVersion | None = None  # 发布后核验出的文件身份

    def publish(self, cancelled: Event | None) -> None:
        """提交预先准备的内容, cancelled 取消尚未发布的修改"""
        change = self.item.change
        assert change.after is not None
        expected = file_stamp(self.updated.path.stat())[:4]
        self.item.verify(cancelled)
        if self.backup is not None:
            assert change.before is not None and change.version is not None
            self.backup.path.unlink()
            try:
                os.link(change.path, self.backup.path)  # 保留原文件身份, 数据流以及其他硬链接
            except OSError as error:
                if os.name != "nt" or (error.errno != ENOTSUP and getattr(error, "winerror", None) not in (1, 50)):
                    raise
                self.item.verify(cancelled)
                os.rename(change.path, self.backup.path)  # Windows 无覆盖移动保留原件
                self.detached = self.published = True
                _verify_published(self.backup.path, change.before, change.version.stamp[:4])
            else:
                original = _verify_published(self.backup.path, change.before, change.version.stamp[:4])
                _verify_published(change.path, change.before, original.stamp)
        self.item.check()
        if cancelled is not None and cancelled.is_set():
            raise FileEditError("cancelled", "已取消文件修改")
        if self.backup is None or self.detached:
            self.updated.create(change.path)
        else:
            self.updated.replace(change.path)
        self.detached = False
        self.published = True
        self.version = _verify_published(change.path, change.after, expected)

    def rollback(self) -> None:
        """只还原仍属于本批的文件, 已被移除的新建文件无需再清理"""
        change = self.item.change
        path = change.path
        if self.detached:
            assert self.backup is not None
            if path.resolve() != path:
                raise FileEditError("stale_file", "源路径已被其他操作占用")
            self.backup.create(path)
            return
        if self.backup is None and path.resolve() == path and not path.exists():
            return
        if self.version is None:
            raise FileEditError("stale_file", "无法确认目标仍指向本次发布的文件")
        assert change.after is not None
        _verify_published(path, change.after, self.version.stamp)
        if self.backup is None:
            unlink_file(path)
        else:
            assert change.before is not None and change.version is not None
            _verify_published(self.backup.path, change.before, change.version.stamp[:4])
            self.backup.replace(path)


@dataclass
class _StagedRemoval:
    """先隔离原件再完成删除或移动, 批次成功前保留原件"""

    item: BatchFileEdit  # 已审批的删除或移动
    original: StagedEdit  # 原件暂存位置, 发布前由本批独占创建
    backup: StagedEdit  # 审批时的独立字节副本, 不与原件或移动目标共享文件身份
    resources: ExitStack  # 管理跨文件系统发布使用的临时文件
    cleanup_errors: list[dict[str, str]]  # 当前批次的暂存文件清理错误
    published: bool = False  # 原件已从源路径移开
    moved: bool = False  # 移动目标已发布
    restored: bool = False  # 源路径已恢复, 无需保留额外备份
    version: FileVersion | None = None  # 移动后目标的文件身份

    def publish(self, cancelled: Event | None) -> None:
        """隔离已读原件, 有目的路径时以无覆盖方式发布到新位置"""
        change = self.item.change
        assert change.before is not None and change.version is not None
        self.item.verify(cancelled)
        os.replace(change.path, self.original.path)
        self.published = True
        original = _verify_published(self.original.path, change.before, change.version.stamp[:4])
        if self.item.destination is None:
            return
        target, check = self.item.destination
        check()
        if cancelled is not None and cancelled.is_set():
            raise FileEditError("cancelled", "已取消文件移动")
        try:
            os.link(self.original.path, target)  # 同一文件系统保留原件身份与权限
            expected = original.stamp[:4]
        except FileExistsError as error:
            raise FileEditError("stale_file", "移动的目标路径已被占用") from error
        except OSError as error:
            if error.errno not in (EXDEV, ENOTSUP) and getattr(error, "winerror", None) not in (1, 17, 50):
                raise
            staged = stage_edit(target, change.before, False, self.resources, copy_from=self.original.path,
                                cleanup_errors=self.cleanup_errors)
            expected = file_stamp(staged.path.stat())[:4]
            check()
            if cancelled is not None and cancelled.is_set():
                raise FileEditError("cancelled", "已取消文件移动")
            staged.create(target)
        self.moved = True
        self.version = _verify_published(target, change.before, expected)

    def verify_original(self) -> None:
        """清理暂存原件前, 检测其他进程是否仍在改写"""
        change = self.item.change
        assert change.before is not None and change.version is not None
        _verify_published(self.original.path, change.before, change.version.stamp[:4])

    def rollback(self) -> None:
        """源路径空闲且移动目标仍属于本批时恢复原件"""
        change = self.item.change
        assert change.before is not None
        target = self.item.destination[0] if self.moved and self.item.destination is not None else None
        stamp: tuple[int, ...] = ()
        if target is not None:
            if self.version is None:
                raise FileEditError("stale_file", "无法确认移动目标仍属于本次发布")
            _verify_published(target, change.before, self.version.stamp)
            identity = file_stamp(self.original.path.stat())[:2]
            stamp = self.version.stamp[:4] if identity == self.version.stamp[:2] else self.version.stamp
        if change.path.resolve() != change.path:
            raise FileEditError("stale_file", "源路径已被其他操作占用")
        self.original.create(change.path)
        self.restored = True
        if target is not None:
            _verify_published(target, change.before, stamp)
            unlink_file(target)

    def retain_backup(self) -> dict[str, str]:
        """源路径恢复失败时保留审批前副本和仍有外部更新的原件"""
        self.backup.retained = True
        result = {"backup_path": str(self.backup.path)}
        try:
            current, _ = _snapshot(self.original.path)
            changed = current is not None and current != self.item.change.before
        except (OSError, ValueError):
            changed = True  # 无法确认原件内容时也不应清理
        if changed:
            self.original.retained = True
            result["preserved_path"] = str(self.original.path)
        return result


@dataclass(frozen=True)
class FileEditBatch:
    """在一次授权中提交的有序文件修改"""

    files: tuple[BatchFileEdit, ...]  # 按工具调用的输入顺序保存每个文件

    def action(self) -> dict[str, object]:
        """为审批界面和审批模型提供每个实际变更文件的完整差异"""
        return {"files": [item.action() for item in self.files if item.change.changed]}

    def commit(
        self, cancelled: Event | None = None, *, observed: dict[Path, FileVersion | None] | None = None,
        preflight: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        """
        先锁定并复核所有文件, 失败时恢复已发布部分

        参数:
        - cancelled: 当前批次的取消信号, 同步发布可省略
        - observed: 可选的成功发布证据输出, 删除路径的值为 None
        - preflight: 获取全部写锁后核验额外版本约束, 普通写入省略
        """
        indexed = tuple(enumerate(self.files, start=1))
        staged: dict[int, _StagedWrite | _StagedRemoval] = {}  # 按输入序号存放待发布操作和回滚记录
        directories: dict[Path, tuple[int, int]] = {}  # 由本批创建的目录及其文件系统身份
        locks, resources = ExitStack(), ExitStack()
        result: dict[str, object] | None = None
        rolled_back: list[str] = []
        rollback_failed: list[dict[str, str]] = []
        cleanup_failed: list[dict[str, str]] = []
        index, item = indexed[0]
        try:
            targets = [(path, index, item) for index, item in indexed for path in item.paths]
            for path, index, item in sorted(targets, key=lambda target: path_key(target[0])):
                locks.enter_context(file_edit_lock(path))
            if preflight is not None:
                preflight()
            for index, item in indexed:
                item.verify(cancelled)
            for index, item in indexed:
                change = item.change
                if not change.changed:
                    continue
                if change.after is None:
                    assert change.before is not None
                    if item.destination is not None:
                        self._make_parents(*item.destination, directories)
                    original = stage_edit(change.path, b"", False, resources, cleanup_errors=cleanup_failed)
                    backup = stage_edit(change.path, change.before, True, resources, cleanup_errors=cleanup_failed)
                    staged[index] = _StagedRemoval(item, original, backup, resources, cleanup_failed)
                    continue
                backup = None
                if change.before is None:
                    self._make_parents(change.path, item.check, directories)
                    item.check()
                else:
                    backup = stage_edit(change.path, b"", False, resources, cleanup_errors=cleanup_failed)
                updated = stage_edit(change.path, change.after, change.before is not None, resources,
                                     cleanup_errors=cleanup_failed, restore_metadata=item.restore_metadata)
                staged[index] = _StagedWrite(item, backup, updated)
            for index, item in indexed:
                item.verify(cancelled)
            for index, item in indexed:
                if index in staged:
                    staged[index].publish(cancelled)
            for index, item in indexed:
                operation = staged.get(index)
                if isinstance(operation, _StagedRemoval):
                    operation.verify_original()
        except Exception as error:
            result = self._failure(error)
            result.update(file_index=index, path=str(item.change.path))
            if item.destination is not None:
                result["new_path"] = str(item.destination[0])
            rolled_back, rollback_failed = self._rollback(staged)
        finally:
            try:
                resources.close()
                if result is not None:
                    rollback_failed.extend(self._remove_empty_parents(directories))
            finally:
                try:
                    locks.close()
                except OSError as error:
                    logger.warning(f"[satrap_coding] 释放批量文件写锁失败: {error}")
        if result is not None:
            if rolled_back or rollback_failed:
                result.update(rolled_back=rolled_back, rollback_failed=rollback_failed)
            if rollback_failed:
                result["cause"] = result["error_type"]
                result["error_type"] = "rollback_incomplete"
            if cleanup_failed:
                result["cleanup_failed"] = cleanup_failed
            return result
        receipt: dict[str, object] = {
            "ok": True, "changed": bool(staged),
            "files": [item.receipt() for item in self.files],
        }
        if observed is not None:
            for operation in staged.values():
                item = operation.item
                observed[item.change.path] = operation.version if isinstance(operation, _StagedWrite) else None
                if item.destination is not None:
                    observed[item.destination[0]] = operation.version
        if cleanup_failed:
            receipt.update(tool_error("apply_patch", "文件变更已发布, 部分暂存文件未能清理", "cleanup_failed"))
            receipt["cleanup_failed"] = cleanup_failed
        return receipt

    @staticmethod
    def _make_parents(path: Path, check: Callable[[], None], created: dict[Path, tuple[int, int]]) -> None:
        """
        由外到内创建缺少的父目录, 只记录本批实际创建的目录

        参数:
        - path: 要创建的文件路径
        - check: 已冻结的授权与目标路径核验回调
        - created: 保存本批创建的目录及设备和文件号
        """
        missing: list[Path] = []
        parent = path.parent
        while parent != parent.parent and not parent.is_dir():
            missing.append(parent)
            parent = parent.parent
        for parent in reversed(missing):
            check()
            try:
                parent.mkdir()
            except FileExistsError:
                if not parent.is_dir():
                    raise
            else:
                created[parent] = file_stamp(parent.lstat())[:2]

    @staticmethod
    def _remove_empty_parents(created: dict[Path, tuple[int, int]]) -> list[dict[str, str]]:
        """清理 created 中由本批建立且仍为空的目录, 保留其他执行者留下的内容"""
        failed: list[dict[str, str]] = []
        for directory, identity in reversed(created.items()):
            try:
                info = directory.lstat()
                if S_ISDIR(info.st_mode) and file_stamp(info)[:2] == identity and directory.resolve() == directory:
                    directory.rmdir()
            except FileNotFoundError:
                continue
            except OSError as error:
                if error.errno not in (EEXIST, ENOTEMPTY):
                    failed.append({"path": str(directory), "reason": str(error)})
            except RuntimeError as error:
                failed.append({"path": str(directory), "reason": str(error)})
        return failed

    @staticmethod
    def _rollback(staged: dict[int, _StagedWrite | _StagedRemoval]) -> tuple[list[str], list[dict[str, str]]]:
        """沿 staged 的反序恢复已发布的操作, 回执暴露无法自动恢复的原件位置"""
        restored: list[str] = []
        failed: list[dict[str, str]] = []
        for operation in reversed(staged.values()):
            if not operation.published:
                continue
            path = str(operation.item.change.path)
            try:
                operation.rollback()
                restored.append(path)
            except (OSError, RuntimeError, ValueError) as error:
                detail = {"path": path, "reason": str(error)}
                if isinstance(operation, _StagedRemoval):
                    if operation.item.destination is not None:
                        detail["new_path"] = str(operation.item.destination[0])
                    if not operation.restored:
                        detail.update(operation.retain_backup())
                elif operation.backup is not None:
                    operation.backup.retained = True
                    detail["backup_path"] = str(operation.backup.path)
                failed.append(detail)
        return restored, failed

    @staticmethod
    def _failure(error: Exception) -> dict[str, object]:
        """将发布阶段的 error 转为可定位、可恢复的工具错误"""
        if isinstance(error, FileEditError):
            return error.result("apply_patch")
        if isinstance(error, TimeoutError):
            return tool_error("apply_patch", str(error), "write_busy")
        if isinstance(error, (PermissionError, PluginInteractionError)):
            return tool_error("apply_patch", str(error), "permission_denied")
        logger.warning(f"[satrap_coding] 批量文件提交失败: {error}")
        return tool_error("apply_patch", str(error), "write_failed")
