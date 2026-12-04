"""
工作流共用的固定 Agent 状态转换

集中定义迭代上限与最终回答协议, 不执行 I/O
"""
from __future__ import annotations

from dataclasses import dataclass
import copy
from itertools import count
from typing import Any, Callable, Generator

from satrap.core.utils.context import add_bot_message, add_tools_call_flow, clear_reasoning_content
from .errors import ModelProtocolError


@dataclass(frozen=True)
class ModelStep:
    """模型步骤的固定输入"""

    key: str
    messages: list[dict[str, Any]]
    final: bool = False
    repair_final: bool = False
    """最终回复包含工具协议时允许的一次无工具收尾"""


@dataclass(frozen=True)
class ToolStep:
    """工具步骤的固定输入"""

    key: str
    call: dict[str, Any]
    messages: list[dict[str, Any]]


def agent_flow(
    user_input: str | list[dict[str, Any]] | None, max_iterations: int,
    *, take_followups: Callable[[], list[str]] | None = None,
    continue_after_reply: Callable[[str], bool] | None = None,
) -> Generator[ModelStep | ToolStep, Any, tuple[list[dict[str, Any]], str]]:
    """
    生成普通与可恢复执行共用的模型和工具步骤

    参数:
    - user_input: 本轮用户输入, None 表示兼容执行器的用户消息已在历史中
    - max_iterations: 最大工具调用轮数, 0 表示不限轮数, 负数按 1 处理
    - take_followups: 每次请求模型前取走排队的补充输入, None 表示没有额外输入
    - continue_after_reply: 有剩余预算时决定是否继续, 参数为下一个模型步骤键

    返回:
    - 接收步骤结果的生成器, 完成时返回本轮消息和最终回答, 最终阶段仍调用工具时抛出 ModelProtocolError
    """
    messages: list[dict[str, Any]] = [] if user_input is None else [{"role": "user", "content": user_input}]
    limit = None if max_iterations == 0 else max(1, max_iterations)
    iterations = count() if limit is None else range(limit + 1)
    for iteration in iterations:
        if take_followups is not None:
            messages.extend({"role": "user", "content": text} for text in take_followups())
        final = iteration == limit
        response = yield ModelStep(f"model:{iteration}", messages, final)
        if final and response.get("tool_protocol_leak"):
            response = yield ModelStep(f"model:{iteration + 1}", messages, final=True, repair_final=True)
        if response.get("tool_protocol_leak") and (final or not response.get("tool_calls")):
            raise ModelProtocolError("模型在正文中返回了工具协议, 无法生成有效回答")
        if response.get("type") == "tools_call" and response.get("finish_reason") == "length":
            raise ModelProtocolError(
                "模型输出达到 max_tokens, 工具调用可能不完整, 未执行; 请增大输出预算或缩短单次工具参数"
            )
        if response.get("type") != "tools_call" or not response.get("tool_calls"):
            content = response.get("content") or ""
            add_bot_message(messages, content, reasoning=response.get("thinking"), protocol_payload=response.get("protocol_payload"))
            if not final and continue_after_reply is not None and continue_after_reply(f"model:{iteration + 1}"):
                continue
            clear_reasoning_content(messages)
            return messages, content
        if final:
            raise ModelProtocolError("模型在禁用工具后仍返回工具调用")
        calls: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for index, call in enumerate(response["tool_calls"]):
            visible = copy.deepcopy(messages)
            if calls:
                add_tools_call_flow(visible, response.get("content") or "", calls, results)
            elif response.get("content"):
                add_bot_message(visible, response["content"])
            tool_message, tool_result = yield ToolStep(f"tool:{iteration}:{index}", call, visible)
            calls.append(tool_message)
            results.append(tool_result)
        add_tools_call_flow(messages, response.get("content") or "", calls, results, response.get("thinking"), protocol_payload=response.get("protocol_payload"))
    raise RuntimeError("任务未生成最终结果")
