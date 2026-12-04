"""编程子代理角色的模型配置与历史模型恢复"""

from __future__ import annotations

from typing import Any, Literal, TypeVar, cast

from satrap.core.APICall.LLMCall import LLM, AsyncLLM
from satrap.core.config.model_snapshot import ModelConfigReader
from satrap.edictum.plugin.resources import PluginResources

from .subagent_store import SubagentControlError


SubagentRole = Literal["explore", "worker", "advance_worker"]
"""子代理工具协议支持的角色"""

_MODEL_FIELDS: dict[SubagentRole, str] = {
    "explore": "subagent_explore_model",
    "worker": "subagent_worker_model",
    "advance_worker": "subagent_advance_worker_model",
}
"""各角色对应的插件模型资源键"""

_LLMT = TypeVar("_LLMT", LLM, AsyncLLM)


class SubagentModels:
    """根据安装设置选择新委派模型, 按持久记录恢复历史模型"""

    def __init__(self, config: dict[str, Any], resources: PluginResources | None):
        """
        绑定当前安装代次的角色模型设置

        参数:
        - config: 合成后的插件配置
        - resources: 由宿主管理的模型客户端资源, 独立工具可省略
        """
        self._names = {role: str(config.get(field) or "").strip() for role, field in _MODEL_FIELDS.items()}
        """每个角色选中的命名模型, 空字符串表示未指定"""
        self._resources = resources
        """模型资源的生命周期由插件宿主管理"""
        self.expose_advance_worker = (
            config.get("subagent_advance_worker_enabled") is True and bool(self._names["advance_worker"])
        )
        """仅在开关和模型均已设置时向父代理发布高级执行角色"""

    def select(self, role: SubagentRole, parent: _LLMT) -> tuple[_LLMT, str]:
        """
        选择一次新委派所用的实际客户端

        参数:
        - role: 已解析的委派角色
        - parent: 父会话当前模型, 普通角色未配置时使用

        返回:
        - 同步或异步模型客户端及实际使用的命名配置, 继承时名称为空
        """
        name = self._names[role]
        if role == "advance_worker" and not self.expose_advance_worker:
            raise SubagentControlError("role_unavailable", "高级执行角色需要在插件设置中启用并选择模型")
        if not name:
            return parent, ""
        client = self._resources.get(_MODEL_FIELDS[role]) if self._resources is not None else None
        return self._checked_client(name, parent, client), name

    def restore(self, name: str, parent: _LLMT, *, reader: ModelConfigReader | None) -> _LLMT:
        """
        恢复子会话原有模型, 避免用新设置替换在途任务的模型

        参数:
        - name: 子会话中记录的模型配置名称, 空值表示继承父会话
        - parent: 父会话当前模型
        - reader: 回滚快照中缺少历史模型时可使用的宿主只读来源

        返回:
        - 原模型客户端; 原配置无法解析时返回控制错误
        """
        if not name:
            return parent
        try:
            client = self._resources.restore_llm(name, fallback=reader) if self._resources is not None else None
        except ValueError as error:
            raise SubagentControlError("model_unavailable", f"子代理的模型配置不可用: {name}") from error
        return self._checked_client(name, parent, client)

    @staticmethod
    def _checked_client(name: str, parent: _LLMT, client: object) -> _LLMT:
        """
        确保模型资源与父会话执行模式一致

        参数:
        - name: 用于错误定位的模型配置名称
        - parent: 判断同步或异步模式的父会话模型
        - client: 宿主解析出的候选模型客户端

        返回:
        - 与父会话执行模式一致的模型; 缺失或不匹配时抛出控制错误
        """
        expected = AsyncLLM if isinstance(parent, AsyncLLM) else LLM
        if not isinstance(client, expected):
            raise SubagentControlError("model_unavailable", f"子代理的模型配置不可用: {name}")
        return cast(_LLMT, client)
