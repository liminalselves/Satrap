"""Satrap 公共 API 导出入口"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from ._version import __version__

if TYPE_CHECKING:
    from .core.APICall.ImageCall import (
        AsyncImageGen,
        CharacterPrompt,
        GeneratedImage,
        ImageGen,
        ImageGenError,
        ImageGenParams,
        ImageGenResponse,
        ImageInput,
        NovelAIParams,
        PreciseReference,
        VibeEncoding,
        VibeReference,
    )
    from .core.APICall.LLMCall import AsyncLLM, LLM
    from .core.framework import AsyncModelWorkflowFramework, AsyncSession, ModelWorkflowFramework, Session
    from .core.framework.Base.execution import (
        AgentExecutionError,
        ModelCallError,
        ModelProtocolError,
        RunConflictError,
        RunNeedsAttention,
    )
    from .core.log import Logger
    from .core.type import ContextUsageSnapshot, LLMCallResponse, LLMCallStreamEvent, TokenUsage
    from .core.utils.TCBuilder import AsyncTool, AsyncToolsManager, Tool, ToolsManager
    from .core.utils.context import AsyncContextManager, ContextManager, ContextOverflowError, PreparedModelContext
    from .core.utils.mcp import MCPClient, MCPToolAdapter
    from .core.utils.skills import Skill, SkillTool, SkillsManager
    from .edictum import AsyncSimpleSession, Plugin, PluginCompatibilityError, PluginEnvironment, SessionHandler, SimpleSession

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ContextManager": (".core.utils.context", "ContextManager"),
    "AsyncContextManager": (".core.utils.context", "AsyncContextManager"),
    "ContextOverflowError": (".core.utils.context", "ContextOverflowError"),
    "PreparedModelContext": (".core.utils.context", "PreparedModelContext"),
    "ModelWorkflowFramework": (".core.framework", "ModelWorkflowFramework"),
    "AsyncModelWorkflowFramework": (".core.framework", "AsyncModelWorkflowFramework"),
    "Session": (".core.framework", "Session"),
    "AsyncSession": (".core.framework", "AsyncSession"),
    "ToolsManager": (".core.utils.TCBuilder", "ToolsManager"),
    "AsyncToolsManager": (".core.utils.TCBuilder", "AsyncToolsManager"),
    "Tool": (".core.utils.TCBuilder", "Tool"),
    "AsyncTool": (".core.utils.TCBuilder", "AsyncTool"),
    "MCPClient": (".core.utils.mcp", "MCPClient"),
    "MCPToolAdapter": (".core.utils.mcp", "MCPToolAdapter"),
    "Skill": (".core.utils.skills", "Skill"),
    "SkillsManager": (".core.utils.skills", "SkillsManager"),
    "SkillTool": (".core.utils.skills", "SkillTool"),
    "LLM": (".core.APICall.LLMCall", "LLM"),
    "AsyncLLM": (".core.APICall.LLMCall", "AsyncLLM"),
    "ImageGen": (".core.APICall.ImageCall", "ImageGen"),
    "AsyncImageGen": (".core.APICall.ImageCall", "AsyncImageGen"),
    "ImageGenParams": (".core.APICall.ImageCall", "ImageGenParams"),
    "NovelAIParams": (".core.APICall.ImageCall", "NovelAIParams"),
    "ImageInput": (".core.APICall.ImageCall", "ImageInput"),
    "CharacterPrompt": (".core.APICall.ImageCall", "CharacterPrompt"),
    "PreciseReference": (".core.APICall.ImageCall", "PreciseReference"),
    "VibeEncoding": (".core.APICall.ImageCall", "VibeEncoding"),
    "VibeReference": (".core.APICall.ImageCall", "VibeReference"),
    "GeneratedImage": (".core.APICall.ImageCall", "GeneratedImage"),
    "ImageGenResponse": (".core.APICall.ImageCall", "ImageGenResponse"),
    "ImageGenError": (".core.APICall.ImageCall", "ImageGenError"),
    "LLMCallResponse": (".core.type", "LLMCallResponse"),
    "LLMCallStreamEvent": (".core.type", "LLMCallStreamEvent"),
    "TokenUsage": (".core.type", "TokenUsage"),
    "ContextUsageSnapshot": (".core.type", "ContextUsageSnapshot"),
    "Logger": (".core.log", "Logger"),
    "SimpleSession": (".edictum", "SimpleSession"),
    "AsyncSimpleSession": (".edictum", "AsyncSimpleSession"),
    "SessionHandler": (".edictum", "SessionHandler"),
    "Plugin": (".edictum", "Plugin"),
    "PluginEnvironment": (".edictum", "PluginEnvironment"),
    "PluginCompatibilityError": (".edictum", "PluginCompatibilityError"),
    "AgentExecutionError": (".core.framework.Base.execution", "AgentExecutionError"),
    "ModelCallError": (".core.framework.Base.execution", "ModelCallError"),
    "ModelProtocolError": (".core.framework.Base.execution", "ModelProtocolError"),
    "RunConflictError": (".core.framework.Base.execution", "RunConflictError"),
    "RunNeedsAttention": (".core.framework.Base.execution", "RunNeedsAttention"),
}

__all__ = list(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    """按需导入 Satrap 顶层公共导出, 避免无关子服务拉起全量依赖。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """返回完整导出列表, 保持静态检查与自省兼容。"""
    return sorted({*globals(), *__all__, "__version__"})
