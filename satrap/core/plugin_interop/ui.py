"""
插件受控前端刷新通知接口

允许插件在工具或命令修改持久化状态后, 主动向宿主提示指定前端挂载点已变化
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from satrap.core.type.plugin.frontend import FRONTEND_SLOTS

from satrap.core.log import logger


@dataclass(frozen=True)
class PluginUiAccess:
    """暴露给插件工具与前端动作的受控 UI 刷新入口"""

    _owner: str
    """当前插件名称"""
    _notifier: Callable[[str, tuple[str, ...]], None] | None = None
    """宿主注入的非阻塞挂载点刷新通知回调"""

    def notify(self, *slots: str) -> None:
        """
        提示宿主重新拉取并推送当前插件在指定挂载点上的最新视图数据

        参数:
        - slots: 发生状态变更的挂载点列表, 留空表示通知该插件挂载的所有会话级插槽
        """
        normalized = tuple(str(slot).strip() for slot in slots if str(slot).strip())
        for slot in normalized:
            if slot not in FRONTEND_SLOTS:
                raise ValueError(f"不支持的 frontend slot: {slot!r}")
        if self._notifier is None:
            return
        try:
            self._notifier(self._owner, normalized)
        except Exception as error:
            logger.warning(f"[插件UI] 通知插件 {self._owner} 刷新挂载点失败: {error}")
