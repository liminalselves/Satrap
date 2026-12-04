"""
模型工具调用构建组件

定义同步和异步工具基类及工具管理器,
负责生成模型工具描述, 校验调用参数并统一包装执行结果
"""

from __future__ import annotations

from typing import Dict, Iterable, Mapping, Tuple, Any, cast
import copy
import json
from satrap.core.log import logger


_SENSITIVE_ARGUMENT_NAMES = {
    "access_token",
    "api_key",
    "api_secret",
    "authorization",
    "credential",
    "password",
    "private_key",
    "secret",
    "token",
}

"""工具参数日志中必须脱敏的字段名"""


class ToolFailureText(str):
    """保留既有文本接口, 同时为模型工具循环提供显式失败结果"""

    failure: dict[str, object]
    """供工具调用记录、诊断和模型回填使用的结构化失败"""

    def __new__(cls, text: str, details: Mapping[str, object] | None = None) -> ToolFailureText:
        """
        将文本失败结果与可信工具提供的机器状态关联

        参数:
        - text: 直接调用或旧消费者期望的文本
        - details: 错误码、原因和其他结果字段, 省略时以原文作为原因

        返回:
        - 附带结构化失败状态的文本对象
        """
        result = super().__new__(cls, text)
        result.failure = {"error": text, **(details or {}), "ok": False}
        return result


def tool_outcome(result: Any) -> Any:
    """
    将带显式状态的兼容文本转换为工具循环使用的结果

    参数:
    - result: 工具实现返回的直接结果

    返回:
    - 文本失败对应的结构化结果, 其他值保持原样
    """
    return result.failure if isinstance(result, ToolFailureText) else result


def tool_error(tool_name: str, message: str, error_type: str) -> Dict[str, object]:
    """
    创建框架统一的工具失败结果

    参数:
    - tool_name: 工具名称
    - message: 消息内容
    - error_type: 稳定错误类型

    返回:
    - Dict[str, object]: 扁平失败结果, 框架兜底与各插件共用同一形状
    """
    return {
        "error": message,
        "ok": False,
        "error_type": error_type,
        "tool_name": tool_name,
    }


def _safe_json_dumps(data: object) -> str:
    """
    安全序列化工具参数

    参数:
    - data: 输入数据

    返回:
    - str: 安全序列化工具参数
    """
    try:
        return json.dumps(data, ensure_ascii=False)
    except TypeError:
        return json.dumps(str(data), ensure_ascii=False)


def _redact_argument_value(value: object, depth: int = 0) -> object:
    """
    递归脱敏工具参数中的凭据字段并限制递归深度

    参数:
    - value: 原始参数值
    - depth: 当前递归深度

    返回:
    - object: 可安全写入日志的参数副本
    """
    if depth >= 4:
        return "<省略>"
    if isinstance(value, dict):
        output: dict[str, object] = {}
        for raw_key, item in cast(dict[object, object], value).items():
            key = str(raw_key)
            normalized = key.strip().lower().replace("-", "_")
            if normalized in _SENSITIVE_ARGUMENT_NAMES or normalized.endswith(
                ("_token", "_password", "_secret", "_api_key")
            ):
                output[key] = "********"
            else:
                output[key] = _redact_argument_value(item, depth + 1)
        return output
    if isinstance(value, (list, tuple)):
        sequence = cast(list[object] | tuple[object, ...], value)
        return [_redact_argument_value(item, depth + 1) for item in sequence]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return f"<{type(value).__name__}>"


def _summarize_arguments(arguments: object, max_length: int = 500) -> str:
    """
    生成日志用参数摘要

    参数:
    - arguments: 调用参数
    - max_length: 最大length

    返回:
    - str: 生成日志用参数摘要
    """
    summary = _safe_json_dumps(_redact_argument_value(arguments))
    if len(summary) <= max_length:
        return summary
    return summary[:max_length] + "..."


def _tool_execution_error(
    tool_name: str, error: Exception, arguments: object, *, async_: bool = False
) -> Dict[str, object]:
    """
    记录工具异常详情并构造不含异常文本的安全返回值

    参数:
    - tool_name: 工具名称
    - error: 捕获的异常
    - arguments: 工具调用参数
    - async_: 是否为异步工具

    返回:
    - Dict[str, object]: 安全的结构化工具错误
    """
    mode = "异步工具" if async_ else "工具"
    args_summary = _summarize_arguments(arguments)
    logger.error(
        f"[执行{mode}] 工具 {tool_name} 执行出错: {type(error).__name__}: {error}, 参数: {args_summary}"
    )
    from satrap.core.type.plugin_interop import PluginInteractionError

    if isinstance(error, PluginInteractionError):
        result = tool_error(tool_name, "插件能力调用失败", error.code)
        result["dependency"] = {"plugin": error.plugin, "capability": error.capability,
                                "reason": error.reason_code, "replaced_by": list(error.replaced_by)}
        return result
    return tool_error(
        tool_name,
        f"工具执行失败: {type(error).__name__}",
        "execution_error",
    )


def create_tool_defined(
    tool_name: str,
    description: str,
    params_dict: Mapping[str, Tuple[str, str] | Dict[str, Any]],
    required: Iterable[str] | None = None,
) -> Dict[str, Any]:
    """
    创建 OpenAI function calling 工具定义

    参数:
    - tool_name: 工具名称
    - description: 工具用途和选择边界
    - params_dict: 参数名到 (类型, 描述) 或完整 JSON Schema 的映射
    - required: 必填参数; None 保留直接调用时的全部必填行为, 工具基类按 execute 签名传入

    返回:
    - 符合 OpenAI function calling 格式的工具定义; 失败时返回空字典
    """
    properties: dict[str, dict[str, Any]] = {}
    required_params = list(params_dict) if required is None else list(required)

    try:
        for param_name, spec in params_dict.items():
            if isinstance(spec, dict):
                properties[param_name] = copy.deepcopy(spec)
            else:
                param_type, param_desc = spec
                properties[param_name] = {"type": param_type, "description": param_desc}
        unknown = set(required_params) - set(properties)
        if unknown:
            raise ValueError(f"必填参数未声明: {', '.join(sorted(unknown))}")
    except Exception as e:
        logger.error(f"[创建工具] 工具定义 {tool_name} 生成失败: {e}")
        return {}

    return {
        "type": "function",
        "function": {
            "name": tool_name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required_params,
                "additionalProperties": False,
            },
        },
    }


def strict_tool_definition(definition: Dict[str, Any], required: list[str]) -> Dict[str, Any]:
    """
    把工具定义改为只要求指定参数且拒绝未声明参数

    参数:
    - definition: create_tool_defined 生成的工具定义, 会被就地修改
    - required: 必填参数名列表, 其余已声明参数视为可选

    返回:
    - 修改后的同一个工具定义; 定义为空时原样返回
    """
    if not definition:
        return definition
    parameters = definition["function"]["parameters"]
    parameters["required"] = list(required)
    parameters["additionalProperties"] = False
    return definition
