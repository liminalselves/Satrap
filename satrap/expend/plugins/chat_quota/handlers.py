"""
chat_quota 处理器: 在发送消息前依据共享池, 独立池与分组与(AND)策略拦截超限请求

无运行期 LLM/Workflow Hook, 消费数据仅在进入主流程前汇总 Telemetry 结果
"""
from __future__ import annotations

from typing import Any

from satrap.expend.plugins.chat_quota.engine import evaluate_model_quota
from satrap.core.plugin_interop.capabilities import PluginHost
from satrap.edictum import (
    HandlerContext,
    HandlerResult,
    SessionHandler,
)

from satrap.core.log import logger


def build_handlers(
    session: Any,
    config: dict[str, Any] | None = None,
    *,
    plugin_host: PluginHost | None = None,
) -> list[SessionHandler]:
    """
    构造 chat_quota 会话处理器, 发送消息前检查额度并按配置拦截

    参数:
    - session: 当前会话实例
    - config: 挂载时生效的插件配置快照
    - plugin_host: 显式注入的宿主能力对象

    返回:
    - list[SessionHandler]: 包含 chat_quota.guard 的处理器列表
    """
    fallback_cfg = dict(config or {})

    def before_user_send(text: str, ctx: HandlerContext) -> str | HandlerResult:
        """进入工作流前校验当前模型在共享池, 独立池及所属分组下的剩余额度"""
        if plugin_host is None:
            logger.warning("[chat_quota] 未注入 plugin_host, 已跳过额度检查")
            return text
        live_cfg = plugin_host.config.get() or fallback_cfg
        model_name = ctx.config.model_config or str(getattr(session, "model_config", "") or "")
        evaluation = evaluate_model_quota(model_name, live_cfg, plugin_host)
        if evaluation.blocked:
            logger.info(f"[chat_quota] 已拦截超限发送: model={model_name}, reason={evaluation.reject_reason}")
            return HandlerResult.reject(evaluation.reject_reason)
        return text

    return [
        SessionHandler(
            name="chat_quota.guard",
            priority=-10,
            error_policy="continue",
            before_user_send=before_user_send,
        )
    ]
