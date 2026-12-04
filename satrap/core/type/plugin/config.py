"""插件配置字段与宿主状态契约。"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, TypedDict, cast
import math
import re

_TIME_RE = re.compile(r"^(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)$")
_MAX_LIST_ITEMS = 100
_MODEL_FIELD_TYPES = frozenset({"llm", "embed", "rerank", "asr", "img"})

class PluginHostState(TypedDict):
    """宿主管理状态, 与插件作者的参数结构分开保存"""

    execution_enabled: bool
    """宿主是否允许插件执行, 状态损坏时按禁用处理"""
    revision: int
    """宿主状态的递增修订号, 尚无显式状态时为 0"""
    updated_at: float | None
    """插件配置更新的 Unix 时间戳, 单位秒, 未记录时为 None"""
    execution_updated_at: float | None
    """执行开关更新的 Unix 时间戳, 单位秒, 未设置时为 None"""


@dataclass
class ConfigField:
    """单个配置项声明 (来自 meta.yaml config_schema)"""

    name: str
    """meta.yaml 中配置项的键, 用于合成配置和定位校验错误"""
    type: str = "string"
    """配置值的声明类型, 默认 string, 决定表单与校验方式"""
    default: Any = None
    """未配置或宽松校验失败时回退的值, 未声明时为 None"""
    description: str = ""
    """供配置界面展示的用途说明, 未声明时为空串"""
    options: list[str] = field(default_factory=lambda: list[str]())
    """select 类型的可选值, 空列表表示不限制选项"""
    required: bool = False
    """是否要求提供非空配置, 默认 False, 构造插件资源时检查"""
    nullable: bool = False
    """是否允许显式 null, 默认 False, 宽松校验时 null 回退默认值"""
    session_overridable: bool = True
    """是否允许会话级配置覆盖该项, 默认允许"""
    minimum: float | None = None
    """严格数字校验的包含性下限, None 表示不限制下限"""
    maximum: float | None = None
    """严格数字校验的包含性上限, None 表示不限制上限"""
    integer: bool = False
    """严格数字校验是否要求整数并归一化为 int, 默认 False"""
    scope: str = ""
    """元数据声明的配置作用域提示, 空串表示未指定"""
    label: str = ""
    """配置界面的显示标签, 空串表示未指定"""
    option_labels: dict[str, str] = field(default_factory=dict[str, str])
    """选项值到显示标签的映射, 空映射表示没有自定义标签"""
    strict: bool = False
    """是否对显式值启用严格校验而非对非法输入回退默认值, 默认 False"""
    group: str = ""
    """属性面板分组名, 空串表示不分组"""
    visible_when: dict[str, Any | list[Any]] | None = None
    """显示条件 {字段: 值 或 [值, ...]}: 全部满足才显示, 只影响前端展示, 后端照常校验"""
    fields: dict[str, ConfigField] = field(default_factory=lambda: dict[str, ConfigField]())
    """object 类型的子字段定义映射, 空映射表示非对象类型"""
    item_schema: dict[str, ConfigField] = field(default_factory=lambda: dict[str, ConfigField]())
    """list 类型的元素对象字段定义映射, 空映射表示非数组类型"""
    display: str = ""
    """list 类型的推荐前端展示样式, 支持 table, cards 或空串"""
    unique_by: str = ""
    """list 类型中用于校验元素唯一性的子字段名, 空串表示不限制唯一"""
    min_items: int | None = None
    """list 类型的最小元素数量, None 表示不限制"""
    max_items: int | None = None
    """list 类型的最大元素数量, None 表示使用系统硬上限"""
    sync_from: str = ""
    """list 类型可选的自动同步模型来源类型, 如 llm, 空串表示不支持同步"""
    item_label: str = ""
    """list 卡片展示时的标题模板, 空串时按默认序号展示"""

    def default_value(self) -> Any:
        """
        返回字段生效默认值, 为容器类型补齐空容器而不是 None

        返回:
        - 归一化后的默认值
        """
        if self.default is not None:
            return self.default
        if self.nullable:
            return None
        if self.type == "object":
            return {key: fld.default_value() for key, fld in self.fields.items()}
        if self.type in {"list", "llms", "knowledge_bases"}:
            return []
        return None

    def _check_unique_items(self, items: list[dict[str, Any]]) -> None:
        """校验对象列表中声明了 unique_by 的字段值不重复"""
        if not self.unique_by:
            return
        seen: set[Any] = set()
        for item in items:
            key_val = item.get(self.unique_by)
            if key_val is None or key_val == "":
                continue
            marker = key_val if isinstance(key_val, (str, int, float, bool)) else str(key_val)
            if marker in seen:
                raise ValueError(f"{self.name}.{self.unique_by} 不能重复: {key_val}")
            seen.add(marker)

    def validate_strict(self, value: Any) -> Any:
        """管理接口严格校验显式值, 不以默认值吞掉非法输入"""
        if value is None:
            if self.nullable:
                return None
            raise ValueError(f"{self.name} 不允许 null")
        if self.type == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{self.name} 必须是布尔值")
        elif self.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{self.name} 必须是有限数字")
            if self.integer and int(value) != value:
                raise ValueError(f"{self.name} 必须是整数")
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"{self.name} 不能小于 {self.minimum}")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"{self.name} 不能大于 {self.maximum}")
            if self.integer:
                value = int(value)
        elif self.type in {"knowledge_bases", "llms"}:
            label = "知识库 ID 数组" if self.type == "knowledge_bases" else "模型名称数组"
            if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in cast(list[object], value)):
                raise ValueError(f"{self.name} 必须是{label}")
            value = list(dict.fromkeys(cast(list[str], value)))
        elif self.type == "object":
            if not isinstance(value, dict):
                raise ValueError(f"{self.name} 必须是对象")
            raw_obj = cast(dict[object, Any], value)
            cleaned_obj: dict[str, Any] = {}
            for key in raw_obj:
                if not isinstance(key, str) or key not in self.fields:
                    raise ValueError(f"{self.name} 包含未声明子字段: {key}")
            for sub_key, sub_field in self.fields.items():
                if sub_key in raw_obj:
                    cleaned_obj[sub_key] = sub_field.validate_strict(raw_obj[sub_key])
                else:
                    default_val = sub_field.default_value()
                    if sub_field.required and (default_val is None or default_val == "" or default_val == []):
                        raise ValueError(f"{self.name}.{sub_key} 不能为空")
                    if default_val is not None:
                        cleaned_obj[sub_key] = default_val
            return cleaned_obj
        elif self.type == "list":
            if not isinstance(value, list):
                raise ValueError(f"{self.name} 必须是数组")
            raw_items = cast(list[object], value)
            limit = self.max_items if self.max_items is not None else _MAX_LIST_ITEMS
            if len(raw_items) > limit:
                raise ValueError(f"{self.name} 最多允许 {limit} 项")
            if self.min_items is not None and len(raw_items) < self.min_items:
                raise ValueError(f"{self.name} 至少需要 {self.min_items} 项")
            cleaned_list: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_items):
                if not isinstance(item, dict):
                    raise ValueError(f"{self.name}[{idx}] 必须是对象")
                item_map = cast(dict[object, Any], item)
                for key in item_map:
                    if not isinstance(key, str) or key not in self.item_schema:
                        raise ValueError(f"{self.name}[{idx}] 包含未声明字段: {key}")
                cleaned_item: dict[str, Any] = {}
                for sub_key, sub_field in self.item_schema.items():
                    if sub_key in item_map:
                        cleaned_item[sub_key] = sub_field.validate_strict(item_map[sub_key])
                    else:
                        default_val = sub_field.default_value()
                        if sub_field.required and (default_val is None or default_val == "" or default_val == []):
                            raise ValueError(f"{self.name}[{idx}].{sub_key} 不能为空")
                        if default_val is not None:
                            cleaned_item[sub_key] = default_val
                cleaned_list.append(cleaned_item)
            self._check_unique_items(cleaned_list)
            return cleaned_list
        else:
            if not isinstance(value, str):
                raise ValueError(f"{self.name} 必须是字符串")
            if self.type == "select" and self.options and value not in self.options:
                raise ValueError(f"{self.name} 不在可选值中")
            if self.type == "time" and _TIME_RE.fullmatch(value) is None:
                raise ValueError(f"{self.name} 必须是 HH:MM 格式 (00:00-24:00)")
        return value

    def validate(self, value: Any) -> Any:
        """
        校验并归一化一个值, 非法时回退默认值并警告

        参数:
        - value: 输入值

        返回:
        - Any: 校验并归一化一个值, 非法时回退默认值并警告
        """
        if self.strict:
            return self.validate_strict(value)
        if value is None:
            if self.nullable:
                return None
            return self.default_value()
        if self.type in {*_MODEL_FIELD_TYPES, "knowledge_base", "knowledge_bases"}:
            return self.validate_strict(value)
        from satrap.core.log import logger

        try:
            if self.type == "llms":
                if not isinstance(value, list):
                    logger.warning(f"[插件配置] {self.name} 列表格式非法, 回退默认")
                    return self.default_value()
                return list(dict.fromkeys(str(item).strip() for item in cast(list[object], value) if isinstance(item, str) and item.strip()))
            if self.type == "object":
                if not isinstance(value, dict):
                    logger.warning(f"[插件配置] {self.name} 对象格式非法, 回退默认")
                    return self.default_value()
                raw_obj = cast(dict[object, Any], value)
                return {
                    sub_key: sub_field.validate(raw_obj[sub_key]) if sub_key in raw_obj else sub_field.default_value()
                    for sub_key, sub_field in self.fields.items()
                }
            if self.type == "list":
                if not isinstance(value, list):
                    logger.warning(f"[插件配置] {self.name} 数组格式非法, 回退默认")
                    return self.default_value()
                limit = self.max_items if self.max_items is not None else _MAX_LIST_ITEMS
                cleaned_items: list[dict[str, Any]] = []
                for item in cast(list[object], value)[:limit]:
                    if not isinstance(item, dict):
                        continue
                    item_map = cast(dict[object, Any], item)
                    cleaned_items.append({
                        sub_key: sub_field.validate(item_map[sub_key]) if sub_key in item_map else sub_field.default_value()
                        for sub_key, sub_field in self.item_schema.items()
                    })
                return cleaned_items
            if self.type == "bool":
                # 显式映射, 避免 bool("false") == True 的 fail-open
                if isinstance(value, bool):
                    return value
                if isinstance(value, (int, float)) and value in (0, 1):
                    return bool(value)
                if isinstance(value, str):
                    mapped = {"true": True, "1": True, "yes": True, "on": True,
                              "false": False, "0": False, "no": False, "off": False}.get(value.strip().lower())
                    if mapped is not None:
                        return mapped
                logger.warning(f"[插件配置] {self.name} 布尔值 {value!r} 无法识别, 回退默认 {self.default!r}")
                return self.default
            if self.type == "number":
                if isinstance(value, bool):
                    return self.default
                if isinstance(value, (int, float)):
                    return value
                return float(str(value))
            if self.type == "select":
                text = str(value)
                if self.options and text not in self.options:
                    logger.warning(f"[插件配置] {self.name} 值 {text} 不在可选 {self.options}, 回退默认")
                    return self.default
                return text
            if self.type == "time":
                text = str(value).strip()
                if _TIME_RE.fullmatch(text) is None:
                    logger.warning(f"[插件配置] {self.name} 值 {value!r} 不是 HH:MM, 回退默认 {self.default!r}")
                    return self.default
                return text
            # string / path / textarea 统一按字符串
            return str(value)
        except (TypeError, ValueError):
            logger.warning(f"[插件配置] {self.name} 值 {value!r} 非法, 回退默认 {self.default!r}")
            return self.default


def schema_to_payload(schema: dict[str, ConfigField]) -> dict[str, dict[str, Any]]:
    """
    把 schema 转为可序列化 payload (供前端渲染表单)

    参数:
    - schema: 数据结构定义

    返回:
    - dict[str, dict[str, Any]]: 把 schema 转为可序列化 payload (供前端渲染表单)
    """
    return {
        key: {
            "type": fld.type,
            "default": fld.default_value() if fld.type in {"object", "list", "llms"} and fld.default is None else fld.default,
            "description": fld.description,
            "options": fld.options,
            "required": fld.required,
            "nullable": fld.nullable,
            "session_overridable": fld.session_overridable,
            "minimum": fld.minimum,
            "maximum": fld.maximum,
            "integer": fld.integer,
            "scope": fld.scope,
            **({"label": fld.label} if fld.label else {}),
            **({"option_labels": fld.option_labels} if fld.option_labels else {}),
            **({"group": fld.group} if fld.group else {}),
            **({"visible_when": dict(fld.visible_when)} if fld.visible_when else {}),
            **({"fields": schema_to_payload(fld.fields)} if fld.fields else {}),
            **({"item_schema": schema_to_payload(fld.item_schema)} if fld.item_schema else {}),
            **({"display": fld.display} if fld.display else {}),
            **({"unique_by": fld.unique_by} if fld.unique_by else {}),
            **({"min_items": fld.min_items} if fld.min_items is not None else {}),
            **({"max_items": fld.max_items} if fld.max_items is not None else {}),
            **({"sync_from": fld.sync_from} if fld.sync_from else {}),
            **({"item_label": fld.item_label} if fld.item_label else {}),
        }
        for key, fld in schema.items()
    }
