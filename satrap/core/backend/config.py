"""后端统一配置对象定义, 独立于重型编排器以便轻量服务直接导入。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, cast

from satrap.core.utils.validation import positive_timeout


@dataclass
class BackendConfig:
    """
    后端统一配置

    所有路径为 None 时使用对应 Manager 的默认路径
    """

    source_path: str | None = field(default=None, repr=False, kw_only=True)
    # 仅加载器设置的实际源文件, 不接受配置正文覆盖
    model_config_path: str | None = None
    # 存储路径
    data_root: str | None = None
    session_class_config_path: str | None = None
    edictum_config_path: str | None = None

    default_session_type: str = "default"
    # SessionManager 配置
    max_sessions: int = 1000
    idle_timeout: int = 3600
    session_checkpoint: bool = False
    """会话实例化时默认启用状态检查点 (类级/实例级显式配置优先覆盖)"""

    rate_limit: float = 1.0
    # 调度管线配置
    rate_burst: int = 5
    session_timeout: float | None = 120.0
    """单轮会话执行限时, None 表示不限时, 不影响模型网络超时"""
    error_feedback: bool = True

    session_classes: Dict[str, str] = field(default_factory=dict[str, str])
    # Session 类注册 (name -> class_path)
    session_scan_paths: List[str] = field(default_factory=lambda: [".satrap/session"])
    workspace_roots: List[str] = field(default_factory=list)
    # Chat 项目可浏览和绑定的目录根, 空列表默认列出本机磁盘
    media_allowed_roots: List[str] | None = None
    # 默认目录和显式覆盖语义见 docs/getting-started/configuration.md 的媒体来源白名单

    api_host: str = "127.0.0.1"
    # HTTP API 配置
    api_port: int = 19870
    dashboard_password: str | None = None
    # 前端访问密码的 PBKDF2 自描述哈希, None 表示免密进入

    platforms: List[Dict[str, Any]] = field(default_factory=list[Dict[str, Any]])
    # 平台适配器配置
    administrator_groups: list[dict[str, Any]] = field(default_factory=list)
    # 系统管理组授权来源, 只授予插件范围
    administrator_overrides: list[dict[str, Any]] = field(default_factory=list)
    # 成员例外, 对个人的额外允许与否决, 优先于组授权裁决

    @staticmethod
    def _as_bool(value: Any) -> bool:
        """
        宽松布尔解析: 兼容 YAML 布尔与字符串形式的 true/false/1/0/yes/no

        参数:
        - value: 输入值

        返回:
        - bool: 宽松布尔解析: 兼容 YAML 布尔与字符串形式的 true/false/1/0/yes/no
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackendConfig:
        """
        从字典加载配置

        参数:
        - data: 输入数据

        返回:
        - BackendConfig: 从字典加载配置
        """
        removed_keys = {
            "session_db_path",
            "user_db_path",
            "session_checkpoint_db",
        }
        configured_removed = sorted(key for key in removed_keys if key in data)
        if configured_removed:
            raise ValueError(
                "v2 数据布局不再支持独立数据库路径: " + ", ".join(configured_removed)
            )
        from satrap.core.approval.migration import migrate_approval_admin_config
        data = migrate_approval_admin_config(data)
        classes = data.get("session_classes")
        if classes is None:
            classes = {}
        if not isinstance(classes, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in cast(dict[object, object], classes).items()
        ):
            raise ValueError("session_classes 必须是名称到类路径的对象或 null")
        classes = cast(dict[str, str], classes)
        platforms = data.get("platforms")
        if platforms is None:
            platforms = []
        if not isinstance(platforms, list):
            raise ValueError("platforms 必须是列表或 null")
        platforms = cast(list[dict[str, Any]], platforms)
        api = data.get("api")
        if api is None:
            api = {}
        if not isinstance(api, dict):
            raise ValueError("api 必须是对象或 null")
        api = cast(dict[str, Any], api)
        media_roots = data.get("media_allowed_roots")
        from satrap.core.config.administrator_groups import (
            migrate_legacy_scope_exclusions,
            normalize_administrator_groups,
            normalize_administrator_overrides,
        )
        administrators = normalize_administrator_groups(data.get("administrator_groups"), platforms)
        exceptions = normalize_administrator_overrides(data.get("administrator_overrides"), platforms)
        administrators, exceptions, _pending = migrate_legacy_scope_exclusions(administrators, exceptions)
        if media_roots is not None and (
            not isinstance(media_roots, list)
            or any(not isinstance(root, str) for root in media_roots)
        ):
            raise ValueError("media_allowed_roots 必须是字符串列表或 null")
        return cls(
            model_config_path=data.get("model_config_path"),
            data_root=data.get("data_root"),
            session_class_config_path=data.get("session_class_config_path"),
            edictum_config_path=data.get("edictum_config_path"),
            default_session_type=data.get("default_session_type", "default"),
            max_sessions=int(data.get("max_sessions", 1000)),
            idle_timeout=int(data.get("idle_timeout", 3600)),
            session_checkpoint=cls._as_bool(data.get("session_checkpoint", False)),
            rate_limit=float(data.get("rate_limit", 1.0)),
            rate_burst=int(data.get("rate_burst", 5)),
            session_timeout=(None if data.get("session_timeout", data.get("llm_timeout", 120.0)) is None
                             else positive_timeout(data.get("session_timeout", data.get("llm_timeout", 120.0)), "session_timeout")),
            error_feedback=cls._as_bool(data.get("error_feedback", True)),
            session_classes=dict(classes),
            session_scan_paths=cls._path_list(data, "session_scan_paths", [".satrap/session"]),
            workspace_roots=cls._path_list(data, "workspace_roots", []),
            media_allowed_roots=list(media_roots) if media_roots else None,
            api_host=str(api.get("host", data.get("api_host", "127.0.0.1"))),
            api_port=int(api.get("port", data.get("api_port", 19870))),
            dashboard_password=cls._dashboard_password(api),
            platforms=list(platforms),
            administrator_groups=administrators,
            administrator_overrides=exceptions,
        )

    @staticmethod
    def _dashboard_password(api: dict[str, Any]) -> str | None:
        """
        解析前端访问密码的 PBKDF2 哈希, 空值表示免密

        参数:
        - api: 已校验的 api 配置段

        返回:
        - 哈希字符串或 None; 非字符串非空值明确报错
        """
        value: object = api.get("dashboard_password")
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            raise ValueError("api.dashboard_password 必须是字符串或 null")
        if not value.startswith("pbkdf2_sha256$"):
            raise ValueError("api.dashboard_password 必须是 pbkdf2_sha256 格式哈希")
        return value

    @staticmethod
    def _path_list(data: dict[str, Any], name: str, default: list[str]) -> list[str]:
        """
        读取路径列表, 区分 null 默认值与显式空列表

        参数:
        - data: 配置文档
        - name: 路径列表字段名
        - default: 缺省或 null 时复制的默认值

        返回:
        - 独立字符串列表, 非列表或非字符串项明确报错
        """
        value: object = data.get(name)
        if value is None:
            return list(default)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in cast(list[object], value)):
            raise ValueError(f"{name} 必须是字符串列表或 null")
        return list(cast(list[str], value))
