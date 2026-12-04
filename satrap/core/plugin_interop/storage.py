"""
插件跨会话全局数据存储接口

按 StorageLayout 隔离到 plugin_data/<plugin_name>/, 禁止路径越界并采用锁与原子写
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from satrap.core.log import logger
from satrap.core.storage.file_lock import FileLock
from satrap.core.storage.layout import StorageLayout
from satrap.core.storage.persist import atomic_write_json
from satrap.edictum.plugin.config import is_valid_plugin_name

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


@dataclass(frozen=True)
class PluginStorageAccess:
    """绑定插件名与数据根的隔离存储入口"""

    _layout: StorageLayout | None
    _plugin_name: str

    def data_dir(self, *, create: bool = False) -> Path:
        """
        返回插件专属全局数据目录

        参数:
        - create: 是否在不存在时自动创建目录, 默认 False

        返回:
        - 规范化后的插件专属目录路径
        """
        if not is_valid_plugin_name(self._plugin_name):
            raise ValueError(f"非法插件名称: {self._plugin_name}")
        layout = self._layout or StorageLayout()
        base = (layout.root / "plugin_data").resolve()
        target = (base / self._plugin_name).resolve()
        if target.parent != base:
            raise ValueError(f"插件存储目录越界: {self._plugin_name}")
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return target

    def _safe_file(self, filename: str, *, create_dir: bool = False) -> Path:
        """校验单段文件名并解析到插件专属目录内"""
        if not isinstance(filename, str) or _SAFE_FILENAME_RE.fullmatch(filename) is None or ".." in filename:
            raise ValueError(f"非法存储文件名: {filename!r}")
        root = self.data_dir(create=create_dir)
        path = (root / filename).resolve()
        if path.parent != root:
            raise ValueError(f"存储路径越界: {filename!r}")
        return path

    def read_json(self, filename: str, default: Any = None) -> Any:
        """
        读取插件全局存储中的 JSON 文件

        参数:
        - filename: 仅允许单段安全文件名
        - default: 文件缺失时返回的默认值

        返回:
        - 解析后的 JSON 数据; 文件不存在时返回 default 副本
        """
        path = self._safe_file(filename)
        if not path.is_file():
            return deepcopy(default)
        try:
            with FileLock(path.with_name(f".{path.name}.lock")):
                if not path.is_file():
                    return deepcopy(default)
                return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as error:
            logger.error(f"[插件存储] 读取 {self._plugin_name}/{filename} 失败: {type(error).__name__}")
            raise ValueError(f"读取插件存储失败: {filename}") from error

    def write_json_atomic(self, filename: str, payload: Any, *, max_bytes: int = 262144) -> Path:
        """
        校验大小并原子写入插件全局 JSON 文件

        参数:
        - filename: 仅允许单段安全文件名
        - payload: 待写入的纯 JSON 数据
        - max_bytes: 最大 UTF-8 字节数, 默认 256 KiB

        返回:
        - 写入完成的目标文件路径
        """
        encoded = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        if len(encoded) > max_bytes:
            raise ValueError(f"插件数据文件超过大小限制 ({len(encoded)} > {max_bytes})")
        path = self._safe_file(filename, create_dir=True)
        with FileLock(path.with_name(f".{path.name}.lock")):
            atomic_write_json(path, payload, indent=2)
        return path
