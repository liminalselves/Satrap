"""
插件受控用户交互问答接口

复用宿主注入的会话输入通道, 为插件提供结构化的同步/异步向用户提问能力
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import asyncio
import inspect
from typing import TYPE_CHECKING, cast

from satrap.core.log import logger

if TYPE_CHECKING:
    from satrap.edictum import AsyncSimpleSession, SimpleSession

    SessionType = SimpleSession | AsyncSimpleSession


def _normalize_options(options: Sequence[str] | None) -> list[str]:
    """清洗可选答案列表并剔除空白条目"""
    if not options:
        return []
    return [str(option).strip() for option in options if str(option).strip()]


def _call_provider(provider: Callable[..., object], question: str, options: Sequence[str] | None) -> object:
    """调用宿主 user_input_provider, 新通道结构化传递选项, 旧通道降级拼接文案"""
    normalized = _normalize_options(options)
    if normalized:
        try:
            inspect.signature(provider).bind(question, normalized)
        except (TypeError, ValueError):
            numbered = "  ".join(f"{index}. {option}" for index, option in enumerate(normalized, 1))
            return provider(f"{question} 可选: {numbered}")
        return provider(question, normalized)
    return provider(question)


@dataclass(frozen=True)
class PluginInteractionAccess:
    """暴露给插件的受控用户提问入口, 底层复用会话 user_input_provider"""

    _session: SessionType | None = None
    """当前关联的会话对象, 无会话或无输入通道时为 None"""

    @property
    def available(self) -> bool:
        """当前上下文是否具备可用且非交互阻塞的用户提问通道"""
        if self._session is None:
            return False
        provider = getattr(self._session, "user_input_provider", None)
        return callable(provider)

    def ask_sync(self, question: str, options: Sequence[str] | None = None) -> str | None:
        """
        同步向用户提问并等待回答

        参数:
        - question: 向用户展示的问题文本
        - options: 可选推荐选项列表

        返回:
        - 用户回答文本; 未配置输入通道或执行异常时返回 None
        """
        if self._session is None:
            return None
        provider = getattr(self._session, "user_input_provider", None)
        if not callable(provider):
            return None
        try:
            answer = _call_provider(cast("Callable[..., object]", provider), question, options)
            if inspect.isawaitable(answer):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    coro = cast("Awaitable[object]", answer)
                    async def _await_answer() -> object:
                        return await coro
                    answer = asyncio.run(_await_answer())
                else:
                    raise RuntimeError("异步事件循环中请使用 interaction.ask_async")
            return str(answer)
        except Exception as error:
            logger.warning(f"[插件交互] 同步向用户提问失败: {error}")
            return None

    async def ask_async(self, question: str, options: Sequence[str] | None = None) -> str | None:
        """
        异步向用户提问并等待回答

        参数:
        - question: 向用户展示的问题文本
        - options: 可选推荐选项列表

        返回:
        - 用户回答文本; 未配置输入通道或执行异常时返回 None
        """
        if self._session is None:
            return None
        provider = getattr(self._session, "user_input_provider", None)
        if not callable(provider):
            return None
        try:
            answer = _call_provider(cast("Callable[..., object]", provider), question, options)
            if inspect.isawaitable(answer):
                answer = await cast("Awaitable[object]", answer)
            return str(answer)
        except Exception as error:
            logger.warning(f"[插件交互] 异步向用户提问失败: {error}")
            return None
