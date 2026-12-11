"""
编程工具的会话绑定校验

供同步和异步工具共用会话绑定检查
"""

from __future__ import annotations
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from satrap.edictum import AsyncSimpleSession, SimpleSession

SessionT = TypeVar("SessionT", "SimpleSession", "AsyncSimpleSession")


def require_bound_session(session: SessionT | None, tool_name: str) -> SessionT:
    """
    获取已绑定会话, 未绑定时报告工具名称

    参数:
    - session: 工具当前会话, None 表示尚未绑定
    - tool_name: 用于错误定位的工具名

    返回:
    - 已绑定的原会话对象, 未绑定时抛出 RuntimeError
    """
    if session is None:
        raise RuntimeError(f"{tool_name} 未绑定会话")
    return session
