"""在宿主私有目录记录可撤销的文件版本和提交状态"""
from __future__ import annotations

from base64 import b64decode, b64encode
from hashlib import sha256
from pathlib import Path
from typing import TypedDict, cast
import json

from satrap.core.storage.file_lock import FileLock
from satrap.core.storage.persist import atomic_write_text

from .file_batch import BatchFileEdit
from .file_io import FileEditError, _snapshot
from .file_metadata import undo_metadata
from .file_snapshot import FileVersion, file_stamp, path_key


class UndoVersion(TypedDict):
    """撤销前必须仍匹配的已发布版本"""

    digest: str  # 文件正文 SHA-256
    stamp: list[int]  # 设备号, 文件号, 大小与修改时间
    metadata: dict[str, int | str]  # 必须与原发布一致的访问属性


class UndoPath(TypedDict):
    """单个路径第一次修改前与最后一次发布后的状态"""

    data: str | None  # Base64 原始字节, 原路径不存在时为 None
    original: UndoVersion | None  # 第一次修改前的文件版本
    last: UndoVersion | None  # 最近一次发布后的文件版本, 删除时为 None


class UndoState(TypedDict):
    """跨进程保存的任务撤销状态"""

    paths: dict[str, UndoPath]  # 规范工作区相对路径及其变更状态
    blocked: str | None  # 发现不能可靠撤销的操作时保存原因
    pending: bool  # 已持久化提交意图但尚无可靠结果
    revision: int  # 每次写操作结算后递增, 用于冻结撤销计划
    receipt: dict[str, object] | None  # 实际执行过的撤销回执, 用于重复提交
    preview: str | None  # 本版本已生成的撤销预览 ID


_MAX_ENCODED_BYTES = 12 * 1024 * 1024   # 每任务最多保存约 9 MiB 原始正文
_MAX_PATHS = 256   # 限制跨多轮操作累计的快照路径数


class UndoStore:
    """同一撤销日志由写入者和撤销提交者持有同一把跨进程锁"""

    def __init__(self, path: Path) -> None:
        """将 path 绑定到会话和工作区隔离的任务快照"""
        self.path = path

    def lock(self) -> FileLock:
        """返回写入快照和撤销任务共用的锁"""
        return FileLock(self.path.with_suffix(".lock"), timeout=2)

    def read(self) -> UndoState | None:
        """在持锁时读取撤销快照, 文件缺失表示尚未开始跟踪"""
        try:
            with self.path.open(encoding="utf-8") as stream:
                value: object = json.load(stream)
        except FileNotFoundError:
            return None
        if (not isinstance(value, dict) or not isinstance(value.get("paths"), dict)
                or type(value.get("revision")) is not int or type(value.get("pending")) is not bool
                or (value.get("receipt") is not None and not isinstance(value.get("receipt"), dict))):
            raise ValueError("任务撤销快照格式无效")
        return cast(UndoState, value)

    def write(self, state: UndoState) -> None:
        """在持锁时原子更新已冻结的 state"""
        atomic_write_text(self.path, json.dumps(state, ensure_ascii=True), durable=True)


def undo_version(path: Path, expected: FileVersion | None) -> UndoVersion | None:
    """
    复核发布证据并取得同一文件版本的属性

    参数:
    - path: 已核验在工作区中的目标
    - expected: 准备或发布记录的文件版本, None 表示路径必须空闲

    返回:
    - 用于撤销冲突检查的版本; 空路径返回 None, 其他不一致抛出异常
    """
    if path.resolve() != path:
        raise FileEditError("undo_conflict", f"文件路径已重新指向其他位置: {path}")
    if expected is None:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        raise FileEditError("undo_conflict", f"路径已被占用: {path}")
    info = path.lstat()
    if file_stamp(info)[:4] != expected.stamp[:4]:
        raise FileEditError("undo_conflict", f"文件版本已改变: {path}")
    metadata = undo_metadata(path, info)
    if file_stamp(path.lstat()) != file_stamp(info):
        raise FileEditError("undo_conflict", f"读取文件属性期间版本已改变: {path}")
    return {"digest": expected.digest, "stamp": list(expected.stamp[:4]), "metadata": metadata}


def record_before(
    root: Path, state: UndoState, edits: tuple[BatchFileEdit, ...],
) -> dict[str, UndoPath]:
    """
    计算本次提交将影响的原始快照, 检查历史版本是否连续

    参数:
    - root: 当前任务所在的规范工作区
    - state: 提交前持锁取得的任务快照
    - edits: 等待发布的文件操作

    返回:
    - 加入本批原始版本后的路径快照, 非普通文本或历史断裂时抛出异常
    """
    paths = dict(state["paths"])
    known = {path_key(root / name): name for name in paths}
    for item in edits:
        change = item.change
        if not change.changed:
            continue
        inputs = [(change.path, change.before, change.version)]
        if item.destination is not None:
            inputs.append((item.destination[0], None, None))
        for path, data, expected in inputs:
            if not path.is_relative_to(root):
                raise ValueError("任务包含跨工作区移动或文件修改")
            name = path.relative_to(root).as_posix()
            key = path_key(path)
            if key in known and known[key] != name:
                raise ValueError("任务包含同一文件名的不同大小写路径")
            known[key] = name
            version = undo_version(path, expected)
            if name in paths:
                if paths[name]["last"] != version:
                    raise ValueError(f"路径在任务的两次修改之间发生外部变化: {name}")
                continue
            if data is not None:
                data.decode("utf-8")
                if b"\0" in data:
                    raise ValueError("任务包含非文本文件")
            paths[name] = {"data": b64encode(data).decode("ascii") if data is not None else None,
                           "original": version, "last": version}
    if len(paths) > _MAX_PATHS or sum(len(item["data"] or "") for item in paths.values()) > _MAX_ENCODED_BYTES:
        raise ValueError("任务的撤销快照超过存储上限")
    return paths


def settle_versions(
    root: Path, paths: dict[str, UndoPath], observed: dict[Path, FileVersion | None],
) -> dict[str, UndoPath]:
    """
    用文件发布器回传的文件身份更新最后版本

    参数:
    - root: 当前任务使用的工作区根
    - paths: 提交前已经冻结的所有原始版本
    - observed: 成功发布器实际提交的每个路径及身份
    """
    settled = dict(paths)
    for path, expected in observed.items():
        name = path.relative_to(root).as_posix()
        if expected is not None:
            _, actual = _snapshot(path)
            if actual is None or actual.digest != expected.digest or actual.stamp[:4] != expected.stamp[:4]:
                raise FileEditError("undo_conflict", f"发布后有其他操作修改了文件: {name}")
        settled[name] = {**settled[name], "last": undo_version(path, expected)}
    return settled


def original_bytes(entry: UndoPath) -> bytes | None:
    """解码并校验 entry 持久化的原始字节"""
    encoded, original = entry["data"], entry["original"]
    if encoded is None and original is None:
        return None
    if encoded is None or original is None:
        raise ValueError("撤销快照缺少原始版本")
    raw = b64decode(encoded, validate=True)
    if sha256(raw).hexdigest() != original["digest"]:
        raise ValueError("撤销快照的原始字节校验失败")
    return raw
