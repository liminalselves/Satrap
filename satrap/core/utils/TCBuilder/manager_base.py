"""
工具注册, 稳定声明与逐次执行核验

声明只取决于工具和插件开关, 不随调用者权限变化;
实际执行核验当前请求的权限和可用性, 并按工具声明校验参数
"""

from collections.abc import Iterator
from fractions import Fraction
from functools import cache
from math import isfinite

from attrs import fields
from jsonschema.exceptions import ValidationError
from jsonschema.protocols import Validator
from jsonschema.validators import extend, validator_for
from referencing import Registry
from jsonschema import Draft202012Validator
from typing import Dict, Any, Callable, Generic, TypeVar, cast
import traceback, inspect

from satrap.core.plugin_authorization import (bind_authorization_step,
                                              require_plugin_entry_permission, PluginPermissionDenied)
from .utils import tool_error, _safe_json_dumps
from .async_tool import AsyncTool
from .tool import Tool

from satrap.core.log import logger

_ToolT = TypeVar("_ToolT", Tool, AsyncTool)
_SCHEMA_REGISTRY = Registry()
"""解析 Schema 中的本地引用, 执行工具时不从远程获取 Schema"""


@cache
def _exact_multiple_validator(base: type[Validator]) -> type[Validator]:
    """
    扩展所选方言的 multipleOf 校验, 按 JSON 数值的十进制表示整除

    参数:
    - base: 工具 Schema 选定的校验器类

    返回:
    - 按原方言校验且使用精确整除的小数校验器
    """
    native = base.VALIDATORS.get("multipleOf")

    def multiple_of(validator: Validator, divisor: Any, value: Any, schema: Any) -> Iterator[ValidationError]:
        """
        检查小数或整数是否满足 multipleOf, 保留校验器的原始类型规则

        参数:
        - validator: 当前 JSON Schema 校验器
        - divisor: Schema 声明的正除数
        - value: 待检查的原始参数
        - schema: 声明当前约束的 Schema

        返回:
        - 小数无法整除时产生校验问题, 其他情况沿用原校验器
        """
        if not validator.is_type(value, "number"):
            return
        if (isinstance(value, (int, float)) and isinstance(divisor, (int, float))
                and (isinstance(value, float) or isinstance(divisor, float))):
            if isinstance(value, float) and not isfinite(value):
                yield ValidationError("multipleOf 要求有限数值")
            elif Fraction(str(value)) % Fraction(str(divisor)):
                yield ValidationError("数值无法被 multipleOf 整除")
            return
        if native is not None:
            yield from native(validator, divisor, value, schema)

    extended = extend(base, {"multipleOf": multiple_of} if native is not None else {})
    native_evolve = extended.evolve

    def evolve(validator: Validator, **changes: Any) -> Validator:
        """
        沿用库的子 Schema 方言选择和引用上下文, 保留精确数值校验

        参数:
        - validator: 正在下降到子 Schema 的校验器
        - changes: 需要应用到新校验器的变更, 含子 Schema 或引用解析位置

        返回:
        - 保留引用作用域和小数整除校验的子 Schema 校验器
        """
        child = native_evolve(validator, **changes)
        if type(child) is extended:
            return child
        child_class = _exact_multiple_validator(type(child))
        parameters = {field.alias: getattr(child, field.name) for field in fields(type(child)) if field.init}
        # 复制库选定的构造参数, 包含当前引用解析位置和 registry
        return child_class(**parameters)

    setattr(extended, "evolve", evolve)   # 仅扩展本工具创建的类, 不改变全局方言注册表
    return extended


class _ToolsRegistry(Generic[_ToolT]):
    def get_tools_definitions(self) -> list[dict[str, Any]]:
        """
        获取所有工具的 OpenAI 格式定义

        返回:
        - 一个列表, 每个元素为所有已注册工具的 OpenAI 格式定义
        """
        # Step.1 只依据安装开关构建声明, 调用者权限和对话能力在执行时检查
        with bind_authorization_step():
            return [
                tool.get_tool_defined()
                for tool in self.tools.values()
                if tool.assert_tool() and tool.is_enabled()
                and (self.effectiveness_guard is None or self.effectiveness_guard(tool.get_tool_name()))
            ]

    def is_tool_enabled(self, tool_name: str) -> bool:
        """
        检查指定工具是否启用

        参数:
        - tool_name: 工具名称

        返回:
        - bool: 检查结果
        """
        tool = self.tools.get(tool_name)
        return bool(tool and tool.is_enabled())

    @staticmethod
    def get_call_info(call_info: Dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
        """
        获取工具调用信息

        参数:
        - call_info: 工具调用信息, 格式为 {"name": "工具名", "arguments": {"param1": "值1", "param2": "值2", ...}}

        返回:
        - 一个元组 (工具名, 参数字典)
        """
        if not isinstance(call_info, dict):
            return "", {}

        tool_name: str = str(call_info.get("name", ""))
        arguments: Any = call_info.get("arguments", {})
        if arguments is None:
            arguments = {}
        return tool_name, arguments

    @staticmethod
    def create_call_message(call_info: Dict[str, Any] | None) -> Dict[str, Any]:
        """
        创建工具调用消息

        参数:
        - call_info: 工具调用信息, 格式为 {"name": "工具名", "arguments": {"param1": "值1", "param2": "值2", ...}}

        返回:
        - 一个字典, 符合 OpenAI function calling 的工具调用消息格式

        例如:
        ```
        {
            "id": "call_abc123",
            "type": "function",
            "function": {
                "name": "sum",
                "arguments": "{"a": 1, "b": 2}"
            }
        }
        ```
        """
        if not isinstance(call_info, dict):
            call_info = {}

        tool_name = call_info.get("name", "")
        tool_call_id = call_info.get("id", "")
        arguments = call_info.get("arguments", {})
        if arguments is None:
            arguments = {}
        # 创建工具调用消息

        return {
            "id": tool_call_id,
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": _safe_json_dumps(cast(object, arguments)),
            },
        }

    @staticmethod
    def validate_call_info(call_info: Dict[str, Any] | None) -> Dict[str, Any] | None:
        """
        校验工具调用信息

        参数:
        - call_info: 调用信息

        返回:
        - Dict[str, Any] | None: 校验工具调用信息
        """
        if not isinstance(call_info, dict):
            return tool_error("", "工具调用信息必须是字典", "invalid_tool_call")

        tool_name = call_info.get("name", "")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return tool_error(
                "", "工具调用缺少有效工具名称", "invalid_tool_call"
            )

        argument_error = call_info.get("argument_error")
        if isinstance(argument_error, str) and argument_error:
            return tool_error(tool_name, argument_error, "invalid_arguments")

        arguments = call_info.get("arguments", {})
        if arguments is not None and not isinstance(arguments, dict):
            return tool_error(
                tool_name, f"工具 {tool_name} 参数必须是字典", "invalid_arguments"
            )

        return None

    def __init__(self):
        """初始化 ToolsManager"""
        self.tools: Dict[str, _ToolT] = {}
        self.effectiveness_guard: Callable[[str], bool] | None = None
        """生效过滤钩子 (执行路径合成): 返回 False 时工具视为不可用 (如所属插件已禁用); None 不启用"""
        self.tool_call_start: Callable[[Dict[str, Any]], None] | None = None
        """工具调用前观察钩子: 收到 {name, arguments, call_id}; None 不启用 (回调异常隔离, 不影响执行)"""
        self.tool_call_end: Callable[[Dict[str, Any]], None] | None = None
        """工具调用后观察钩子: 收到 {name, arguments, call_id, success}; None 不启用 (回调异常隔离, 不影响执行)"""

    @staticmethod
    def _notify_tool_observer(
        hook: Callable[[Dict[str, Any]], None] | None,
        event: Dict[str, Any],
    ) -> None:
        """
        触发工具观察钩子 (异常隔离: 观察者绝不能拖垮工具执行主流程)

        参数:
        - hook: 钩子函数
        - event: 事件
        """
        if hook is None:
            return
        try:
            hook(event)
        except Exception as e:
            logger.warning(f"[执行工具] 工具观察钩子异常 (已忽略): {e}")

    def _prepare_execution(
        self, tool_name: str, arguments: Dict[str, Any] | None
    ) -> tuple[_ToolT | None, Dict[str, Any], Dict[str, object] | None]:
        """统一工具参数和可用性校验, 执行方式由入口决定"""
        if not isinstance(tool_name, str) or not tool_name.strip():
            return None, {}, tool_error("", "工具名称无效", "invalid_tool_call")

        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return (
                None,
                {},
                tool_error(
                    tool_name, f"工具 {tool_name} 参数必须是字典", "invalid_arguments"
                ),
            )

        if tool_name not in self.tools:
            return (
                None,
                {},
                tool_error(tool_name, f"工具 {tool_name} 不存在", "not_found"),
            )

        tool = self.tools[tool_name]
        if not tool.is_enabled():
            return (
                None,
                {},
                tool_error(tool_name, f"工具 {tool_name} 已禁用", "disabled"),
            )
        guard = self.effectiveness_guard
        if guard is not None and not guard(tool_name):
            return (
                None,
                {},
                tool_error(
                    tool_name,
                    f"工具 {tool_name} 当前不可用 (所属插件已禁用)",
                    "disabled",
                ),
            )

        binding = getattr(tool, "_plugin_entry_binding", None)
        # 来源可用性与入口权限属于同一步判定, 共用同一份结果; 工具执行时的复检在此作用域之外
        with bind_authorization_step():
            if binding is not None:
                try:
                    require_plugin_entry_permission(binding)
                except PluginPermissionDenied as error:
                    return None, {}, tool_error(tool_name, str(error), error.code)
            if not tool.is_available_for_call():
                logger.warning(f"[执行工具] 当前来源不可用, 工具={tool_name}")
                return None, {}, tool_error(tool_name, "当前对话不能使用此工具", "wrong_conversation")

        try:
            signature = inspect.signature(tool.execute)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            try:
                signature.bind(**arguments)
            except TypeError as error:
                return None, {}, tool_error(
                    tool_name, f"工具 {tool_name} 参数错误: {error}", "invalid_arguments"
                )

        schema_error = self._validate_argument_schema(tool, arguments)
        if schema_error is not None:
            return None, {}, schema_error

        return tool, arguments, None

    @staticmethod
    def _validate_argument_schema(tool: _ToolT, arguments: dict[str, Any]) -> dict[str, object] | None:
        """
        用当前工具公开的 JSON Schema 校验参数

        参数:
        - tool: 已通过权限与可用性检查的工具
        - arguments: 已绑定到工具签名的原始参数字典

        返回:
        - 合法时为 None, 否则返回带字段路径或定义错误的工具失败结果
        """
        tool_name = tool.get_tool_name()
        try:
            schema = tool.get_tool_defined().get("function", {}).get("parameters")
            if schema is None:
                return None
            base = validator_for(schema, default=Draft202012Validator)
            validator = _exact_multiple_validator(base)(schema, registry=_SCHEMA_REGISTRY)
            error = next(validator.iter_errors(arguments), None)
        except Exception as error:
            stack = "".join(traceback.format_tb(error.__traceback__))
            # 验证器异常详情可能包含原始参数, 日志只保留异常类型与堆栈
            logger.error(f"[执行工具] 工具 {tool_name} 的参数 Schema 无法校验: {type(error).__name__}\n{stack}")
            return tool_error(tool_name, f"工具 {tool_name} 的参数 Schema 无法校验", "invalid_tool_schema")

        if error is None:
            return None
        expected = f"应为 {error.validator_value}" if error.validator == "type" else f"不符合 {error.validator or 'Schema'} 约束"
        reason = f"工具 {tool_name} 参数 {error.json_path} {expected}"
        logger.warning(f"[执行工具] {reason}")
        return tool_error(tool_name, reason, "invalid_arguments")
