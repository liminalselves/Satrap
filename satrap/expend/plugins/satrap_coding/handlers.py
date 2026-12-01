"""
satrap_coding 处理器: 持续目标和工作区项目指令

持续目标拼接到模型输入, 项目指令记录为可恢复的本轮请求资料
"""
from __future__ import annotations

from codecs import getincrementaldecoder
from pathlib import Path
from typing import Any

from satrap.core.log import logger
from satrap.core.type.model import RequestContextBlock
from satrap.core.utils.config_text import comma_names
from satrap.expend.plugins.satrap_coding.core.goal_state import GoalState
from satrap.expend.plugins.satrap_coding.state import get_plugin_state
from satrap.edictum import (
    AsyncSimpleSession,
    HandlerContext,
    PluginHost,
    SessionHandler,
    SimpleSession,
)
from satrap.expend.plugins.satrap_coding.tools.paths import _protection_reason, _session_sandbox_root, _workspace_root

_HEADER = "【持续目标】\n"
_PROJECT_INSTRUCTIONS_LIMIT = 128 * 1024
"""工作区项目指令正文的最大读取字节数"""


SessionType = SimpleSession | AsyncSimpleSession
"""插件支持的会话类型"""


class _GoalInjector:
    """目标注入器 (带缓存失效)"""

    def __init__(self, goals: GoalState, session: SessionType) -> None:
        """
        初始化 _GoalInjector

        参数:
        - goals: 目标列表
        - session: 会话
        """
        self.goals = goals
        self.session = session
        self._cache: tuple[str, str] = ("", "")
        """缓存: (目标块, 拼接结果)"""

    def inject(self, text: str) -> str:
        """
        返回注入后的文本 (无内容时透传)

        参数:
        - text: 待处理文本

        返回:
        - str: 注入后的文本 (无内容时透传)
        """
        goal_block = self.goals.to_context_block(self.session.session_id)
        if not goal_block:
            return text
        if goal_block != self._cache[0]:
            self._cache = (goal_block, _HEADER + goal_block + "\n")
        return self._cache[1] + text


def _read_project_instructions(root: Path, protected_dirs: frozenset[str], sandbox_root: Path) -> RequestContextBlock | None:
    """
    读取工作区根目录的普通 AGENTS.md 文件

    参数:
    - root: 本轮使用的工作区根
    - protected_dirs: 插件实例配置的保护目录名
    - sandbox_root: 本轮生效的会话沙箱根
    """
    source = root / "AGENTS.md"
    try:
        if source.is_symlink() or not source.is_file():
            return None
        if _protection_reason(source, root, protected_dirs, sandbox_root=sandbox_root) is not None:
            return None
        with source.open("rb") as stream:
            data = stream.read(_PROJECT_INSTRUCTIONS_LIMIT + 1)
        truncated = len(data) > _PROJECT_INSTRUCTIONS_LIMIT
        decode = getincrementaldecoder("utf-8-sig")()
        content = decode.decode(data[:_PROJECT_INSTRUCTIONS_LIMIT], final=not truncated).strip()
    except (OSError, UnicodeError) as error:
        logger.debug(f"[satrap_coding] 读取工作区 AGENTS.md 失败: {error}")
        return None
    if not content:
        return None
    if truncated:
        content += f"\n[AGENTS.md 内容超过 {_PROJECT_INSTRUCTIONS_LIMIT // 1024} KiB, 已截断]"
    return RequestContextBlock(
        name="AGENTS.md", producer="satrap_coding",
        content=f"【项目指令 · 工作区根目录 AGENTS.md】\n{content}",
    )


def build_handlers(
    session: SessionType, config: dict[str, Any] | None = None,
    *, plugin_host: PluginHost | None = None,
) -> list[SessionHandler]:
    """
    构建持续目标和工作区项目指令处理器

    参数:
    - session: 会话
    - config: 与工具和命令共用的合成插件配置
    - plugin_host: 可选的受控宿主入口, 提供本轮绑定的工作区和沙箱

    返回:
    - list[SessionHandler]: 会话进入模型前运行的处理器
    """
    state = get_plugin_state(session, config=config)
    goals = state["goals"]
    assert isinstance(goals, GoalState)
    injector = _GoalInjector(goals, session)
    cfg = config or {}
    workspace_root = Path(str(cfg["workspace_root"])).resolve() if cfg.get("workspace_root") else None
    sandbox_root = Path(str(cfg["sandbox_root"])).resolve() if cfg.get("sandbox_root") else None
    protected_dirs = frozenset(name.lower() for name in comma_names(cfg.get("protected_dirs")))

    def before_user_send(text: str, ctx: HandlerContext) -> str:
        return injector.inject(text)

    def before_model_reply(ctx: HandlerContext) -> None:
        """在首个模型调用前加入项目指令, 恢复时复用持久化的资料快照"""
        environment = plugin_host.environment_snapshot() if plugin_host is not None else None
        root = (Path(environment.workspace_root).resolve() if environment and environment.workspace_root
                else _workspace_root(session, workspace_root))
        sandbox = (Path(environment.sandbox_root).resolve() if environment and environment.sandbox_root
                   else _session_sandbox_root(session, sandbox_root))
        block = _read_project_instructions(root, protected_dirs, sandbox)
        if block is not None and (plugin_host is None or plugin_host.environment_snapshot() == environment):
            ctx.request_blocks.append(block)

    return [SessionHandler(
        name="satrap_coding.inject", priority=1, before_user_send=before_user_send, before_model_reply=before_model_reply,
    )]  # 优先级 1 使持续目标排在 memory 的记忆之后
