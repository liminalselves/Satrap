"""
插件声明式前端扩展数据契约与严格白名单

约束插件可挂载的宿主插槽, 组件白名单, 数量上限和动作声明结构;
插件不提供 HTML / CSS / JS, 样式与响应式布局全部由宿主接管
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from satrap.core.type.plugin.config import ConfigField, schema_to_payload

FRONTEND_SLOTS = ("chat-bar", "chat-setting", "plugin-detail", "chat-dock", "chat-sidebar")
"""允许插件声明的前端宿主挂载点"""

CHAT_BAR_DISPLAYS = ("inline", "collapsed")
"""chat-bar 挂载点支持的展示位置: 栏内常显或右侧面板收起"""

CHAT_DOCK_DISPLAYS = ("always", "active", "auto")
"""chat-dock 挂载点支持的显示策略: 常驻, 仅存在活动内容, 或由侧栏开关自动收敛"""

INLINE_ALLOWED_TYPES = frozenset({"ring", "badge", "toggle", "button"})
"""chat-bar inline 位置允许的紧凑组件白名单"""

CHAT_DOCK_DISALLOWED_TYPES = frozenset({"table", "section"})
"""chat-dock 挂载点禁止直接声明的重型组件类型"""

ALL_COMPONENT_TYPES = frozenset(
    {"ring", "badge", "line-item", "progress", "table", "button", "toggle", "select", "checklist", "section"}
)
"""全部受控前端组件类型"""

POPOVER_ALLOWED_PARENTS = frozenset({"ring", "badge"})
"""允许挂载点击浮层 popover 的父组件类型"""

POPOVER_DISALLOWED_CHILDREN = frozenset({"table", "section"})
"""popover 浮层内部不允许嵌套的组件类型"""

TABLE_COLUMN_KINDS = frozenset({"text", "number", "progress", "badge"})
"""表格列支持的渲染类型"""

CHECKLIST_STATUSES = frozenset({"pending", "in_progress", "done", "failed", "skipped"})
"""checklist 组件支持的步骤状态集合"""

SIDEBAR_ICONS = frozenset(
    {"list-todo", "activity", "bot", "cpu", "folder", "git-branch", "git-compare", "terminal", "puzzle", "sparkles", "layers"}
)
"""chat-sidebar 插件目录项允许使用的安全图标白名单"""

SIDEBAR_MAX_PANELS = 4
"""单插件在 chat-sidebar 中最多声明的二级面板数"""

VALID_TONES = frozenset({"", "neutral", "teal", "green", "orange", "red", "accent"})
"""受控语义色调白名单"""

CHAT_BAR_INLINE_MAX = 2
"""单插件在 chat-bar inline 区域最多声明的组件数"""

CHAT_BAR_COLLAPSED_MAX = 6
"""单插件在 chat-bar collapsed 区域最多声明的组件数"""

SLOT_MAX_ITEMS: dict[str, int] = {
    "chat-setting": 8,
    "plugin-detail": 12,
    "chat-dock": 3,
    "chat-sidebar": 16,
}
"""非 chat-bar 挂载点的单插件最大组件数"""

POPOVER_MAX_ITEMS = 6
"""单个 popover 浮层内最多声明的组件数"""

SECTION_MAX_CHILDREN = 10
"""单个 section 容器内最多声明的子组件数"""

MAX_FRONTEND_DATA_BYTES = 65536
"""单次 get_frontend_data 返回 JSON 的最大 UTF-8 字节数 (64 KiB)"""


@dataclass(frozen=True)
class FrontendSidebarMeta:
    """插件声明挂载到聊天右侧边栏时的目录与徽标元信息"""

    title: str
    """侧栏卡片与总览目录显示的标题"""
    description: str = ""
    """侧栏总览目录中的简短说明文案"""
    icon: str = "puzzle"
    """侧栏入口图标名, 必须属于 SIDEBAR_ICONS"""
    badge: str = ""
    """绑定到侧栏 get_frontend_data 返回结果的徽标模板"""
    id: str = ""
    """多面板模式下的面板唯一标识, 单面板时可为空"""
    components: tuple[FrontendComponentDecl, ...] = ()
    """多面板模式下该面板专属的受控组件列表, 为空时沿用 chat-sidebar 默认组件"""

    def to_payload(self) -> dict[str, Any]:
        """转换为前端可读的侧栏元信息字典"""
        return {
            **({"id": self.id} if self.id else {}),
            "title": self.title,
            **({"description": self.description} if self.description else {}),
            "icon": self.icon,
            **({"badge": self.badge} if self.badge else {}),
            **({"components": [comp.to_payload() for comp in self.components]} if self.components else {}),
        }


@dataclass(frozen=True)
class FrontendActionDecl:
    """插件声明的可触发前端交互动作"""

    name: str
    """动作唯一标识, 在当前插件内有效"""
    label: str = ""
    """前端按钮或表单弹窗显示的动作标题"""
    description: str = ""
    """动作说明文案, 供弹窗或提示展示"""
    confirm: str = ""
    """可选二次确认提示语, 非空时触发前要求用户确认"""
    params: dict[str, ConfigField] = field(default_factory=lambda: dict[str, ConfigField]())
    """动作入参声明映射, 复用 ConfigField 做严格校验与弹窗表单渲染"""

    def to_payload(self) -> dict[str, Any]:
        """转换为前端可读的纯 JSON 描述"""
        return {
            "name": self.name,
            **({"label": self.label} if self.label else {}),
            **({"description": self.description} if self.description else {}),
            **({"confirm": self.confirm} if self.confirm else {}),
            **({"params": schema_to_payload(self.params)} if self.params else {}),
        }


@dataclass(frozen=True)
class FrontendColumnDecl:
    """声明式只读表格的列定义"""

    key: str
    """行数据字典中的字段键名"""
    label: str
    """表头显示文案"""
    kind: str = "text"
    """列渲染类型: text, number, progress 或 badge"""

    def to_payload(self) -> dict[str, Any]:
        """转换为前端表格列描述"""
        return {"key": self.key, "label": self.label, "kind": self.kind}


@dataclass(frozen=True)
class FrontendComponentDecl:
    """单个受控前端组件声明"""

    type: str
    """组件类型, 必须属于 ALL_COMPONENT_TYPES"""
    id: str = ""
    """可选组件稳定标识"""
    display: str = ""
    """chat-bar 下的 inline/collapsed, 或 chat-dock 下的 always/active/auto, 其他插槽为空串"""
    label: str = ""
    """组件主标题或文本模板"""
    value: str = ""
    """绑定的文本模板或状态字段键名"""
    sublabel: str = ""
    """辅助副标题文本模板"""
    now: str = ""
    """ring / progress 组件的当前值字段键名"""
    full: str = ""
    """ring / progress 组件的上限值字段键名"""
    unit: str = ""
    """数值后缀单位文本"""
    warn_at: float = 0.75
    """ring / progress 触发警告色的比例阈值, 默认 0.75"""
    danger_at: float = 0.9
    """ring / progress 触发危险色的比例阈值, 默认 0.9"""
    detail: str = ""
    """ring / progress 的补充说明文本模板"""
    tone: str = ""
    """语义色调或绑定数据键模板"""
    from_key: str = ""
    """动态数组循环来源键名 (对应 YAML 中的 from)"""
    empty_text: str = ""
    """table 数据为空时的提示文案"""
    title: str = ""
    """table 或区域标题"""
    columns: tuple[FrontendColumnDecl, ...] = ()
    """table 类型的列定义元组"""
    options: tuple[str, ...] = ()
    """select 类型的静态选项列表"""
    option_labels: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    """select 选项值到展示文案的映射"""
    options_from: str = ""
    """select 类型的动态选项数组来源键名"""
    action: str = ""
    """button / toggle / select 绑定的动作名称"""
    payload: dict[str, Any] = field(default_factory=dict)
    """触发 action 时附带的静态或 {key} 模板参数"""
    confirm: str = ""
    """组件级二次确认文案, 优先于动作默认 confirm"""
    visible_when: dict[str, Any] = field(default_factory=dict)
    """根据数据字段控制组件显隐的条件映射"""
    collapsible: bool = False
    """checklist / section 是否允许折叠"""
    default_collapsed: bool = False
    """checklist / section 初始渲染是否默认折叠"""
    show_elapsed: bool = False
    """checklist 在生成过程中是否显示已耗时指示"""
    max_visible: int = 0
    """checklist 默认展示的最大条目数, 0 表示完整展示"""
    toggle_action: str = ""
    """checklist 点击单条勾选状态时触发的白名单动作名"""
    popover: tuple[FrontendComponentDecl, ...] = ()
    """ring / badge 点击展开的浮层子组件列表"""
    children: tuple[FrontendComponentDecl, ...] = ()
    """section 分区容器内部包含的子组件列表"""

    def to_payload(self) -> dict[str, Any]:
        """转换为前端可渲染的纯 JSON 描述"""
        out: dict[str, Any] = {"type": self.type}
        for attr in ("id", "display", "label", "value", "sublabel", "now", "full", "unit",
                     "detail", "tone", "empty_text", "title", "options_from", "action", "confirm",
                     "toggle_action"):
            val = getattr(self, attr)
            if val:
                out[attr] = val
        if self.from_key:
            out["from"] = self.from_key
        if self.type in {"ring", "progress"}:
            out["warn_at"] = self.warn_at
            out["danger_at"] = self.danger_at
        if self.collapsible:
            out["collapsible"] = True
        if self.default_collapsed:
            out["default_collapsed"] = True
        if self.show_elapsed:
            out["show_elapsed"] = True
        if self.max_visible > 0:
            out["max_visible"] = self.max_visible
        if self.columns:
            out["columns"] = [col.to_payload() for col in self.columns]
        if self.options:
            out["options"] = list(self.options)
        if self.option_labels:
            out["option_labels"] = dict(self.option_labels)
        if self.payload:
            out["payload"] = deepcopy(self.payload)
        if self.visible_when:
            out["visible_when"] = deepcopy(self.visible_when)
        if self.popover:
            out["popover"] = [item.to_payload() for item in self.popover]
        if self.children:
            out["children"] = [item.to_payload() for item in self.children]
        return out


@dataclass(frozen=True)
class FrontendSpec:
    """插件完整的声明式前端扩展规格"""

    slots: dict[str, tuple[FrontendComponentDecl, ...]] = field(default_factory=lambda: dict[str, tuple[FrontendComponentDecl, ...]]())
    """按挂载点索引的受控组件声明"""
    actions: dict[str, FrontendActionDecl] = field(default_factory=lambda: dict[str, FrontendActionDecl]())
    """插件白名单声明的前端触发动作"""
    sidebar: FrontendSidebarMeta | None = None
    """插件挂载到 chat-sidebar 时的侧栏元信息"""
    sidebar_panels: tuple[FrontendSidebarMeta, ...] = ()
    """插件挂载到 chat-sidebar 时声明的面板列表 (支持单面板兼容或多面板拆分)"""

    def to_payload(self) -> dict[str, Any]:
        """转换为纯 JSON 可序列化的前端规格"""
        out: dict[str, Any] = {
            "slots": {slot: [item.to_payload() for item in items] for slot, items in self.slots.items()},
            "actions": {name: act.to_payload() for name, act in self.actions.items()},
        }
        if self.sidebar is not None:
            out["sidebar"] = self.sidebar.to_payload()
        if len(self.sidebar_panels) > 1 or any(panel.id for panel in self.sidebar_panels):
            out["sidebar_panels"] = [panel.to_payload() for panel in self.sidebar_panels]
        return out


@dataclass(frozen=True)
class FrontendViewContext:
    """传递给插件 frontend.py 的只读宿主视图上下文"""

    slot: str
    """当前请求的前端挂载点名称"""
    conversation_id: str = ""
    """当前关联对话 ID, 非对话场景为空串"""
    model_config: str = ""
    """当前前端选中的逻辑模型配置名, 未知时为空串"""
    session_type: str = "chat"
    """宿主入口类型, 默认 chat"""


@dataclass(frozen=True)
class FrontendActionResult:
    """插件前端动作执行后的标准回执"""

    ok: bool = True
    """动作是否执行成功"""
    message: str = ""
    """返回给前端提示的简短结果文案"""
    config_updated: bool = False
    """动作是否修改了持久化插件配置, 为 True 时触发宿主热协调"""
