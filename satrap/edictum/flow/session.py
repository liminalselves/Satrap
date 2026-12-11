"""
流程会话 (issue #4): 多 workflow 由节点图编排

每个 WF 节点一个 AsyncModelWorkflowFramework, 各自 tools_manager 与 ctx;
目录插件按会话级规格配置, 仅在选用它们的 WF 内安装并隔离工具
"""
from __future__ import annotations

from satrap.core.call_context import bind_call_origin, current_flow_run, current_flow_workflow
from satrap.core.framework.Base import AsyncModelWorkflowFramework, AsyncSession
from satrap.core.log.debug.capture import DebugTrace, current_trace, debug_request, related_request_id
from satrap.core.log.debug.hooks import record_debug
from satrap.core.plugin_interop.debug_logging import register_flow_debug_command
from satrap.core.platform.event import MessageChain
from satrap.core.platform.receipt import SendReceipt
from satrap.core.utils.TCBuilder import AsyncToolsManager
from satrap.core.type.flow.definition import FlowDefinition, FlowNodeInstance
from satrap.core.type.flow.workflow import ResolvedFlowModel
from satrap.core.type.debug import DebugObject
from satrap.core.type.plugin.spec import PluginSpec
from satrap.core.config.model_snapshot import ModelConfigReader
from satrap.core.utils.context_policy import apply_context_policy
from satrap.edictum.flow.definition import parse_flow_definition
from satrap.edictum.flow.instances import FlowNodeInstancePool, config_fingerprint
from satrap.edictum.flow.message_projection import (
    flow_message_from_archive, flow_message_from_event, render_flow_messages, trigger_message_id,
)
from satrap.core.type.flow.ports import FlowMessage
from satrap.edictum.flow.node_resources import MeteredClient, NodeResources
from satrap.edictum.flow.registry import DEFAULT_SOURCE_MAX_MESSAGES, THRESHOLD_FIELDS, FlowNodeRegistry, threshold_limit
from satrap.edictum.flow.store import FlowConflictError, FlowStore
from satrap.edictum.flow.analysis import analyze
from satrap.edictum.flow.validate import validate
from satrap.edictum.flow.budget import FlowCallBudget, BudgetExceeded
from satrap.edictum.plugin.config import PluginConfigManager
from satrap.edictum.plugin.catalog import PluginCatalog
from satrap.edictum.plugin.apply import PluginApplySnapshot
from satrap.edictum.plugin.runtime import install_plugin_spec_async
from satrap.edictum.plugin.settings import resolve_runtime_specs

from collections import deque
from contextlib import AbstractContextManager, nullcontext
from typing import Any
import asyncio
import contextvars
import inspect
import time
import uuid

from satrap.core.log import logger


current_flow_event: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "satrap_flow_current_event", default=None,
)
"""触发本次运行的平台消息事件 (MessageEvent); 后台触发为 None"""

NEW_EVENT_QUEUE_LIMIT = 256
NEW_DRAIN_TIMEOUT_SECONDS = 120.0

_MANUAL_EVENT_IDS_EXTRA = "flow_manual_event_ids"
_MANUAL_ERRORS_EXTRA = "flow_manual_errors"
_MANUAL_BATCH_EXTRA = "flow_manual_wake_batch"


class AsyncFlowSession(AsyncSession):
    """流程会话: 每个 WF 节点一个 AsyncModelWorkflowFramework"""

    def __init__(
        self,
        session_id: str,
        *,
        flow: dict[str, Any] | None = None,
        content_callback: Any = None,
        db_path: str | None = None,
        enable_checkpoint: bool = False,
        model_resolver: Any = None,
        plugin_installer: Any = None,
        plugin_catalog: PluginCatalog | None = None,
        plugin_config: Any = None,
        plugin_specs: list[PluginSpec] | None = None,
        message_store: Any = None,
        flow_name: str = "",
        history_start: float | None = None,
        new_from: str | None = None,
        **kwargs: Any,
    ) -> None:
        """
        初始化流程会话

        参数:
        - session_id: 会话 ID
        - flow: params.flow 原始定义
        - content_callback: 内容回调
        - db_path: 上下文数据库路径
        - enable_checkpoint: 是否启用会话级检查点
        - model_resolver: 按节点生效 model_name 解析 ResolvedFlowModel 或测试模型对象的可调用对象
        - plugin_installer: 往指定 WF 安装一个插件的可调用对象 (session, wf, path, config)
        - plugin_catalog: 插件目录 (PluginCatalog); 插件节点实现经它定位
        - plugin_config: 插件配置管理器 (PluginConfigManager); 插件节点全局默认经它读取
        - plugin_specs: 插件页的会话级规格, None 表示没有配置目录插件
        - message_store: 消息档案 (PlatformMessageStore); 阈值磁贴与桶的数据来源,
          缺省则由首次 observe 从事件适配器补入
        - flow_name: 命名流程配置名, 持久化分组的第二维; 缺省退化为 session_id
        - history_start: 档案起点 (秒); 起点之前的消息对桶/阈值不可见 (/new 语义)
        - new_from: /new 切换时的旧会话 id; 提供则首次接管按各节点 on_new 结算
        - kwargs: 其他会话参数
        """
        init_kwargs: dict[str, Any] = {"enable_checkpoint": enable_checkpoint}
        if db_path is not None:
            init_kwargs["db_path"] = db_path
        super().__init__(session_id, content_callback, **init_kwargs)
        register_flow_debug_command(self.command_handler)
        self._model_resolver = model_resolver
        self._plugin_installer = plugin_installer
        self._plugin_catalog = plugin_catalog
        self._plugin_config = plugin_config
        self._plugin_specs = {spec.name: spec for spec in plugin_specs or []}
        """插件页保存的会话级规格, 各 WF 共同使用"""
        self.applied_workflow_plugin_specs: list[PluginSpec] | None = None
        """完成 WF 安装时的有效插件规格, 尚未初始化时为 None"""
        self._plugin_apply_snapshot: PluginApplySnapshot | None = None
        """候选初始化期间固定的插件配置来源, 初始化结束后释放"""
        self._defer_runtime_start = False
        """候选会话延迟到接管首个事件时清理运行代次并启动定时器"""
        self._message_store = message_store
        self._named_flow = flow_name or ""
        self._history_start = history_start
        self._new_from = new_from
        self._new_done = new_from is None
        """/new 结算是否已完成; 直接创建 (非 /new) 的会话无需结算"""
        self._new_checked = False
        """首次 observe 是否已吸收过属性补丁 (/new 边界由 SessionManager 构造后注入)"""
        self._raw_flow = flow or {}
        self._definition: FlowDefinition | None = None
        self._issues: list[Any] = []
        self._resolved: dict[str, dict[str, Any]] = {}
        """{节点 id: 四层合并后的生效配置}"""
        self._drives: dict[str, set[str]] = {}
        """{磁贴 id: 它实际驱动的 WF 集合} (经逻辑门传播, 来自静态分析)"""
        self._workflows: dict[str, AsyncModelWorkflowFramework] = {}
        """节点 id -> WF 实例"""
        self._owned_workflow_clients: dict[str, Any] = {}
        """节点 id -> 由生产 resolver 构建并需随会话释放的原始模型客户端"""
        self._flow_store: FlowStore | None = None
        self._invalidated_run_ids: set[str] = set()
        """持久化作废失败时的内存第二道防护; 提交线程与发送边界共同检查。"""
        self._scope_key: str = ""
        self._bound_scope: Any = None
        """当前对话的冻结 MessageScope; 后台发送目标"""
        self._bound_adapter: Any = None
        self._engine: Any = None
        self._transform: Any = None
        self._resumed = False
        """重启恢复是否已跑过: 首个 observe 按已持久化位置补触发未完成批次"""
        self._tile_last_at: dict[str, float] = {}
        """{磁贴 id: 上次有触发发出时刻}; idle_seconds 按磁贴判断"""
        self._inflight: dict[tuple[str, str], int] = {}
        """{(磁贴, WF): 已下发未提交的最大 seq}; 防止 on_busy=queue 重复入队同一批"""
        self._failure_notified: dict[str, bool] = {}
        self._wake_count: dict[str, int] = {}
        self._wake_last: dict[str, float] = {}
        """{唤醒磁贴 id: 上次自定义规则触发的时刻}; 冷却用"""
        self._idle_task: Any = None
        """idle_seconds 阈值的定时检查任务 (P1-4); 消息不来也照样触发"""
        self._budget: FlowCallBudget | None = None
        self._closed = False
        self.error_feedback = True
        """跟随调度器 error_feedback 开关; 调度器每次 observe 前刷新"""
        self._model_reader_cache: Any = None
        self._instances = FlowNodeInstancePool()
        """插件节点实例池 (P2-2); 类写法按生效配置指纹重建"""
        self._plugin_impls: dict[str, dict[str, Any]] = {}
        """{插件名: {节点名: 实现}}; 插件重载时重新加载"""
        self._plugin_impl_stamp: dict[str, int] = {}
        """{插件名: flow_nodes.py mtime 纳秒}; 变化时重载实现"""
        self._catalog_stamp: tuple[Any, ...] | None = None
        """插件目录, 节点声明, 实现与全局默认的快照标识; None 表示尚未扫描"""
        self._registry = FlowNodeRegistry()
        self._node_types: dict[str, Any] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=50)
        """诊断不可用时的运行事件降级视图; 正常状态接口优先读诊断记录"""
        self._observer_tasks: set[asyncio.Task[Any]] = set()
        """出站观察与 /new 结算任务; 入档和消息回调只投递, 不等待流程逻辑"""
        self._settle_task: asyncio.Task[Any] | None = None
        self._new_events: deque[Any] = deque()
        """/new 结算期间暂存的消息, 完成后按到达顺序处理"""

    async def _async_init(self) -> None:
        """解析定义, 静态检查, 按 WF 节点装配 AsyncModelWorkflowFramework"""
        if self._definition is not None:
            raise RuntimeError("流程会话初始化未完成, 请重建会话")
        from satrap.edictum.flow.definition import migrate_flow_definition
        self._refresh_registry()
        # 迁移: 节点实例/流程默认/连线/插件全局默认各自按版本走 (P0-7)
        # 插件升级后首次加载: 迁移 <插件名>.flow_nodes.json 并写回 (写前备份, P0-7)
        from satrap.edictum.flow.definition import _migrate_config_dict
        migrate_funcs: dict[str, Any] = {}
        plugin_names = {t.plugin for t in self._registry.all_types() if t.plugin}
        for name in plugin_names:
            impls = self._plugin_impls.get(name) or {}
            migrate = impls.get("migrate") or getattr(impls.get("Migrate"), "migrate", None)
            if callable(migrate):
                migrate_funcs[name] = migrate
        plugin_defaults: dict[str, dict[str, dict[str, Any]]] = {}
        for name in plugin_names:
            raw = self._plugin_defaults(name)
            if not raw:
                continue
            plugin_defaults[name] = raw
            if self._plugin_config is not None and name in migrate_funcs:
                def _migrate(saved: dict[str, dict[str, Any]], _name: str = name) -> dict[str, dict[str, Any]]:
                    out: dict[str, dict[str, Any]] = {}
                    for node_name, entry in saved.items():
                        type_name = f"{_name}.{node_name}"
                        node_type = self._registry.get(type_name)
                        if node_type is None:
                            out[node_name] = entry
                            continue
                        version, config = _migrate_config_dict(
                            node_type, int(entry.get("version", 1)),
                            dict(entry.get("config") or {}), migrate_funcs.get(_name), node_name,
                        )
                        out[node_name] = {"version": version, "config": config}
                    return out
                try:
                    plugin_defaults[name] = self._plugin_config.migrate_flow_nodes_global(name, _migrate)
                except Exception as error:
                    logger.warning(f"[流程会话] {name} 节点默认迁移写回失败: {error}")
        definition, migrated_defaults, _ = migrate_flow_definition(
            parse_flow_definition(self._raw_flow), self._registry,
            plugin_defaults=plugin_defaults, migrate_funcs=migrate_funcs,
        )
        self._validate_for_runtime(definition)
        resolved_plugins: dict[str, PluginSpec] = {}
        self._definition = definition
        self._node_types = {n.id: self._registry.get(n.type) for n in definition.nodes.values()}
        if definition.budget is not None:
            self._budget = FlowCallBudget(
                max_calls=definition.budget.max_calls,
                window_minutes=definition.budget.window_minutes,
                count=definition.budget.count,
            )
        else:
            self._budget = FlowCallBudget(max_calls=0)
        # 阈值位置与状态槽的持久化存取, 任何流程都需要 (不只装 flow_snapshot 的)
        self._flow_store = FlowStore(self.session_ctx.db_path, "", self._flow_name())
        if not self._scope_key:
            self._scope_key = self.session_id
        self._flow_store.scope_key = self._scope_key
        if self._bound_scope is not None:
            self._flow_store.adapter_id = self._bound_scope.adapter_id
        self._refresh_resolved()
        for node in definition.nodes.values():
            node_type = self._registry.get(node.type)
            if node_type is None or node_type.role != "workflow":
                continue
            wf_id = self.workflow_id_assign(node.id)
            resolved = self._resolve_model(node)
            wf = AsyncModelWorkflowFramework(
                resolved.client,
                context_id=wf_id,
                tools_manager=AsyncToolsManager(),
                db_path=self.session_ctx.db_path,
            )
            await wf.initialize()
            if resolved.config is not None:
                apply_context_policy(wf.ctx, resolved.config)
            if resolved.owned:
                self._owned_workflow_clients[node.id] = resolved.client
            # 计量包装: 每次模型调用前检查预算 (P2-1)
            node_id = node.id
            wf.llm = MeteredClient(wf.llm, lambda nid=node_id: self._spend("wf", nid, per_run=True))
            self._track_workflow_context(wf_id, wf.ctx)
            self._workflows[node.id] = wf
            self._bind_snapshot_tools(node, wf)
            self._bind_reply_tool(node, wf)
            self._bind_handoff_tools(node, wf)
            await self._install_node_plugins(node, wf, resolved_plugins)
        await self._refresh_instances()
        if not self._defer_runtime_start:
            await self._start_flow_runtime()
        self.applied_workflow_plugin_specs = list(resolved_plugins.values())

    def _validate_for_runtime(self, definition: FlowDefinition) -> None:
        """
        根据会话级启用状态及已知平台能力检查流程

        参数:
        - definition: 已解析和迁移的流程定义
        """
        catalog = {entry.name: entry for entry in self._plugin_catalog.scan()} if self._plugin_catalog is not None else None
        plugin_config = self._plugin_config if self._plugin_config is not None else PluginConfigManager()
        execution_enabled = {name: plugin_config.host_state(name)["execution_enabled"] for name in catalog or {}}
        scope = self._bound_scope
        adapter = self._bound_adapter
        group_capability = getattr(adapter, "supports_scheduled_group_send", None)
        private_capability = getattr(adapter, "supports_scheduled_private_send", None)
        self._issues = validate(
            definition, self._registry, plugin_catalog=catalog,
            plugin_execution_enabled=execution_enabled,
            session_plugins={name: spec.enabled for name, spec in self._plugin_specs.items()},
            conversation_kinds=[scope.conversation_kind] if scope is not None else None,
            scheduled_send_group=group_capability if type(group_capability) is bool else None,
            scheduled_send_private=private_capability if type(private_capability) is bool else None,
        )
        disabled_issue = next((i for i in self._issues if i.code == "flow_plugin_not_enabled"), None)
        if disabled_issue is not None:
            raise RuntimeError(f"WF {disabled_issue.node}: {disabled_issue.message}")
        if any(i.level == "error" for i in self._issues):
            raise ValueError("流程定义存在错误, 请先通过 /config/edictum/flow/validate 检查")

    async def initialize_for_restart(
        self, *, previous: AsyncFlowSession | None = None,
        plugin_snapshot: PluginApplySnapshot | None = None, models: ModelConfigReader | None = None,
    ) -> None:
        """
        在替换旧会话之前校验并装配候选 WF

        参数:
        - previous: 当前流程实例, 有已绑定的对话时沿用其平台能力做候选校验
        - plugin_snapshot: 本次应用的固定全局插件参数, None 时读取实时配置
        - models: 按本次应用捕获的模型来源, None 时沿用会话的模型管理器
        """
        self._defer_runtime_start = True
        self._plugin_apply_snapshot = plugin_snapshot
        original_models = self.plugin_model_manager
        if previous is not None:
            self._bound_scope = previous._bound_scope
            self._bound_adapter = previous._bound_adapter
        if models is not None:
            self.plugin_model_manager = models
        try:
            await self.initialize()
        finally:
            self._bound_scope = None
            self._bound_adapter = None
            self.plugin_model_manager = original_models
            for host in getattr(self, "_workflow_plugin_hosts", {}).values():
                host.plugin_model_manager = original_models
            self._plugin_apply_snapshot = None

    async def _start_flow_runtime(self) -> None:
        """接管对话后清除旧运行代次, 再启动当前实例的定时检查"""
        if self._flow_store is not None:
            await asyncio.to_thread(self._flow_store.clear_run_tokens, self._scope_key)
        self._start_idle_timer()

    def _refresh_resolved(self) -> None:
        """重算全部节点的生效配置 (四层合并) 与磁贴->WF 驱动表"""
        if self._definition is None:
            return
        from satrap.edictum.flow.definition import resolve_node_config
        resolved: dict[str, dict[str, Any]] = {}
        for node in self._definition.nodes.values():
            node_type = self._node_types.get(node.id)
            if node_type is None:
                continue
            plugin_defaults = self._plugin_defaults(node_type.plugin) if node_type.plugin else {}
            resolved[node.id] = resolve_node_config(
                node_type, node, self._definition.defaults, plugin_defaults,
            ).values
        self._resolved = resolved
        analysis = analyze(self._definition, self._registry, resolved)
        self._drives = {tile: set(wfs) for tile, wfs in analysis.drives.items()}

    def _config(self, node_id: str) -> dict[str, Any]:
        """节点生效配置 (四层合并); 未解析到时退回实例 config"""
        if node_id in self._resolved:
            return self._resolved[node_id]
        if self._definition is None:
            return {}
        if not self._resolved:
            self._refresh_resolved()
            if node_id in self._resolved:
                return self._resolved[node_id]
        node = self._definition.nodes.get(node_id)
        return dict(node.config) if node is not None else {}

    def _model_reader(self) -> Any:
        """插件模型配置读取器, 惰性创建"""
        if self._model_reader_cache is None:
            from satrap.core.framework.BackGroundManager import ModelConfigManager
            self._model_reader_cache = ModelConfigManager(auto_create=False)
        return self._model_reader_cache

    def _start_idle_timer(self) -> None:
        """按最小 idle_seconds 起后台定时检查; 消息不来时阈值也照常触发 (P1-4)"""
        if self._definition is None:
            return
        idles = [
            threshold_limit(self._config(node.id), "idle_seconds")
            for node in self._definition.nodes.values() if node.type == "threshold"
        ]
        period = min((x for x in idles if x > 0), default=0)
        if period <= 0:
            return
        interval = max(5.0, period / 2)

        async def _loop() -> None:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self._ensure_engine()
                    await self._check_thresholds(background=True)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    with self._flow_debug("定时阈值") as trace:
                        if trace is not None:
                            trace.status = "failed"
                        self._record_flow_diagnostic("flow_threshold", "error", status="failed",
                                                     metadata={"error_type": type(error).__name__})
                    logger.warning(f"[流程会话] idle 检查异常: {error}")

        self._idle_task = asyncio.create_task(_loop(), name=f"flow-idle-{self.session_id}")

    # ---------- 插件节点实现与实例 (P2-2) ----------

    def _refresh_registry(self) -> bool:
        """配置, 声明或实现变化时重建注册表; 未变化时不做节点解析和磁盘默认读取"""
        entries = [] if self._plugin_catalog is None else list(self._plugin_catalog.scan())
        stamp = tuple(sorted(
            (
                entry.name, str(entry.path), entry.version, repr(entry.flow_nodes),
                (entry.path / "flow_nodes.py").stat().st_mtime_ns
                if (entry.path / "flow_nodes.py").is_file() else 0,
                self._plugin_config.flow_nodes_file_stamp(entry.name)
                if self._plugin_config is not None and entry.flow_nodes else None,
            )
            for entry in entries if entry.flow_nodes
        ))
        if stamp == self._catalog_stamp and self._catalog_stamp is not None:
            return False
        self._catalog_stamp = stamp
        self._registry = FlowNodeRegistry()
        self._plugin_impls = {}
        self._plugin_impl_stamp = {}
        for entry in entries:
            if not entry.flow_nodes:
                continue
            self._registry.register_plugin_nodes(entry.name, list(entry.flow_nodes))
            module = (entry.path / "flow_nodes.py")
            self._plugin_impl_stamp[entry.name] = module.stat().st_mtime_ns if module.is_file() else 0
            from satrap.edictum.flow.plugin_nodes import load_flow_node_functions
            try:
                impls = load_flow_node_functions(entry.path, f"satrap_flow_plugin_{entry.name}")
            except Exception as error:
                logger.warning(f"[流程会话] 插件 {entry.name} flow_nodes.py 加载失败: {error}")
                impls = {}
            self._plugin_impls[entry.name] = impls
        return True

    def _node_impl(self, node_id: str) -> Any:
        """取插件节点的实现 (函数或 FlowNode 子类); 内置/未知返回 None"""
        node = self._definition.nodes.get(node_id) if self._definition else None
        node_type = self._node_types.get(node_id) if node is not None else None
        if node_type is None or not node_type.plugin:
            return None
        return self._plugin_impls.get(node_type.plugin, {}).get(node_type.type.rsplit(".", 1)[-1])

    async def _refresh_instances(self) -> None:
        """重算各插件节点的生效配置指纹, 变化时经池子重建实例"""
        if self._definition is None:
            return
        from satrap.edictum.flow.definition import resolve_node_config
        for node_id, node in self._definition.nodes.items():
            node_type = self._node_types.get(node_id)
            if node_type is None or not node_type.plugin:
                continue
            impl = self._node_impl(node_id)
            if impl is None:
                continue
            plugin_defaults = self._plugin_defaults(node_type.plugin)
            resolved = resolve_node_config(node_type, node, self._definition.defaults, plugin_defaults)
            fingerprint = config_fingerprint(resolved.values)
            ctx = self._node_ctx(node, node_type, resolved.values)
            await self._instances.ensure(node_id, impl, fingerprint, ctx)

    def _plugin_defaults(self, plugin: str) -> dict[str, dict[str, Any]]:
        """读插件节点全局默认; 未注入管理器时按空表"""
        if self._plugin_config is None or not plugin:
            return {}
        try:
            return self._plugin_config.load_flow_nodes_global(plugin)
        except Exception as error:
            logger.warning(f"[流程会话] 插件 {plugin} 节点默认读取失败, 按空处理: {error}")
            return {}

    def _node_ctx(self, node: FlowNodeInstance, node_type: Any, resolved: dict[str, Any]) -> Any:
        """给插件 setup/条件/transform 用的轻量 ctx; resources 按节点模型字段构造"""
        from types import SimpleNamespace
        return SimpleNamespace(
            config=resolved, node_id=node.id, session_id=self.session_id,
            diagnostic=lambda *a, **kw: None,
            resources=NodeResources(self, node, node_type.config_schema, resolved),
            service=lambda *a, **kw: None,
        )

    def _bind_snapshot_tools(self, node: FlowNodeInstance, wf: AsyncModelWorkflowFramework) -> None:
        """
        给装了 flow_snapshot 的 WF 注入状态槽工具, 只绑它连着的状态槽

        参数:
        - node: WF 节点实例
        - wf: 已装配的工作流
        """
        plugins = [p.strip() for p in str(self._config(node.id).get("plugins") or "").splitlines() if p.strip()]
        if "flow_snapshot" not in plugins:
            return
        # 找这个 WF 写着的状态槽 (text -> state.write) 并读它的 max_chars
        assert self._definition is not None
        allowed: dict[str, int] = {}
        for e in self._definition.edges:
            if e.source != node.id or e.source_port != "text":
                continue
            target = self._definition.nodes.get(e.target)
            if target is None or target.type != "state" or e.target_port != "write":
                continue
            max_chars = int(self._config(e.target).get("max_chars") or 6000)
            allowed[e.target] = max_chars
        self._flow_snapshot_binding = (self._flow_store, allowed)
        from satrap.expend.plugins.flow_snapshot.tools import get_tools
        for tool in get_tools(self):
            wf.tools_manager.register_tool(tool)

    def _bind_reply_tool(self, node: FlowNodeInstance, wf: AsyncModelWorkflowFramework) -> None:
        """
        给连着平台回复节点的 WF 注入 flow_reply 工具 (P1-8)

        参数:
        - node: WF 节点实例
        - wf: 已装配的工作流
        """
        assert self._definition is not None
        quote = False
        connected = False
        for e in self._definition.edges:
            if e.source != node.id or e.source_port != "text":
                continue
            target = self._definition.nodes.get(e.target)
            if target is None or target.type != "output":
                continue
            connected = True
            if str(self._config(e.target).get("send_mode") or "flow_reply") == "flow_reply":
                quote = bool(self._config(e.target).get("quote", False))
        if not connected:
            return
        from satrap.edictum.flow.reply_tool import AsyncFlowReplyTool
        wf.tools_manager.register_tool(AsyncFlowReplyTool(self._reply_send, quote=quote))

    def _bind_handoff_tools(self, node: FlowNodeInstance, wf: AsyncModelWorkflowFramework) -> None:
        """
        给 WF 注入它 caller 边连着的交接工具 (tool 磁贴), 调用时触发下游 WF

        参数:
        - node: WF 节点实例
        - wf: 已装配的工作流
        """
        assert self._definition is not None
        for e in self._definition.edges:
            if e.source != node.id or e.source_port != "tool" or e.target_port != "caller":
                continue
            tile = self._definition.nodes.get(e.target)
            tile_type = self._node_types.get(e.target)
            if tile is None or tile_type is None or tile_type.role != "trigger" or tile.type != "tool":
                continue
            wf.tools_manager.register_tool(self._make_handoff_tool(node.id, e.target))

    def _make_handoff_tool(self, caller_id: str, tile_id: str) -> Any:
        """构造一个交接工具: 调用即向该磁贴发 call 事件"""
        from satrap.core.utils.TCBuilder import AsyncTool

        session = self
        tile_cfg = self._config(tile_id)
        resolved_tool_name = str(tile_cfg.get("tool_name") or f"handoff_{tile_id}")
        resolved_description = str(tile_cfg.get("tool_description") or "把任务交接给下游工作流")
        max_calls = int(tile_cfg.get("max_calls") or 1)
        tile_node = self._definition.nodes.get(tile_id)
        tile_title = tile_node.title if tile_node is not None else tile_id

        class _HandoffTool(AsyncTool):
            tool_name = resolved_tool_name
            description = resolved_description
            params_dict = {"payload": ("string", "交给下游的内容")}

            def __init__(self) -> None:
                super().__init__()
                self.config: dict[str, Any] = {}
                self._used: dict[str, int] = {}

            async def execute(self, payload: str = "") -> dict[str, Any]:
                run = current_flow_run.get()
                run_id = run[2] if run else ""
                used = self._used.get(run_id, 0)
                if used >= max_calls:
                    return {"ok": False, "error": f"每次运行最多调用 {max_calls} 次"}
                self._used[run_id] = used + 1
                from satrap.core.type.flow.events import FlowEvent
                source_event = current_flow_event.get()
                message = None
                if source_event is not None:
                    message = session._event_to_flow_message(source_event)
                event = FlowEvent(
                    event_id=uuid.uuid4().hex, kind="call", tile=tile_id,
                    why=f"{tile_title}: 交接调用", payload=str(payload or ""),
                    source_wf=caller_id, message=message, source_event=source_event,
                    debug_parent_id=related_request_id(),
                )
                await session._ensure_engine()
                delivered = await session._engine.handoff(tile_id, event)
                session._record_flow_diagnostic("flow_handoff", "end", status="success" if delivered else "blocked",
                                                metadata={"tile": tile_id, "wf": caller_id, "run_id": run_id,
                                                          "event_id": event.event_id})
                return {"ok": delivered, "delivered": delivered,
                        "target": tile_title}

        return _HandoffTool()

    async def _install_node_plugins(
        self, node: FlowNodeInstance, wf: AsyncModelWorkflowFramework, resolved_plugins: dict[str, PluginSpec],
    ) -> None:
        """
        按会话级规格向 WF 安装它选用的目录插件

        参数:
        - node: 声明插件选择的 WF 节点
        - wf: 已初始化的目标 WF
        - resolved_plugins: 供所有 WF 共用的有效规格缓存, 首次选用插件时填入
        """
        plugins = [p.strip() for p in str(self._config(node.id).get("plugins") or "").splitlines() if p.strip()]
        installer = self._plugin_installer
        snapshot = self._plugin_apply_snapshot
        catalog = snapshot.catalog if snapshot is not None else self._plugin_catalog
        for name in plugins:
            if name == "debug_logger":
                continue   # 旧配置中的节点级挂载由流程原生命令接管
            if name == "flow_snapshot":
                continue   # 内置插件由 _bind_snapshot_tools 注入
            spec = self._plugin_specs.get(name)
            if spec is None or not spec.enabled:
                raise RuntimeError(f"WF {node.id} 使用的插件 {name} 未在插件页启用")
            if installer is None:
                raise RuntimeError(f"WF {node.id} 需要插件 {name}, 但会话没有插件安装器")
            if catalog is None:
                raise RuntimeError(f"WF {node.id} 缺少插件 {name} 的目录")
            try:
                resolved = resolved_plugins.get(name)
                if resolved is None:
                    resolved = resolve_runtime_specs(self, [spec], catalog, snapshot=snapshot)[0]
                    resolved_plugins[name] = resolved
                await install_plugin_spec_async(lambda path, config: installer(self, wf, path, config), resolved)
            except Exception as error:
                raise RuntimeError(f"WF {node.id} 安装插件 {name} 失败: {error}") from error

    async def _reply_send(self, text: str, quote_trigger: bool) -> bool:
        """flow_reply 的实际发送: 本次运行有来源消息走前台, 否则走后台发送"""
        from satrap.edictum.flow.reply_tool import send_flow_reply
        source_event = current_flow_event.get()
        sender = None
        if source_event is not None:
            async def sender(text: str) -> bool:
                receipt = await source_event.send(
                    MessageChain.from_text(text), explicit_reply=not quote_trigger)
                return getattr(receipt, "status", "") == "success"
        run = current_flow_run.get()
        run_id = run[2] if run else ""

        async def scheduled_sender(scope: Any, scheduled_text: str) -> Any:
            return await self._send_scheduled_scope(scope, scheduled_text, run_id=run_id)

        sent = await send_flow_reply(
            send_scheduled=scheduled_sender,
            scope=self._bound_scope, text=text,
            foreground_sender=sender, quote_trigger=quote_trigger,
        )
        self._record_flow_diagnostic("flow_reply", "end", status="success" if sent else "failed",
                                     metadata={"run_id": run_id, "channel": "foreground" if sender else "scheduled"})
        return sent

    def _flow_name(self) -> str:
        """流程配置名, 用作持久化分组的第二维; 缺省退化为 session_id"""
        return self._named_flow or self.session_id

    def _resolve_model(self, node: FlowNodeInstance) -> ResolvedFlowModel:
        """严格解析 WF 的生效模型, 缺名、缺解析器或空结果均不回退"""
        model_name = str(self._config(node.id).get("model_name") or "").strip()
        if not model_name:
            raise ValueError(f"WF 节点 {node.id} 未配置模型")
        if self._model_resolver is None:
            raise ValueError(f"WF 节点 {node.id} 的模型 {model_name} 缺少配置解析器")
        resolved = self._model_resolver(model_name)
        if resolved is None:
            raise ValueError(f"WF 节点 {node.id} 的模型配置不存在: {model_name}")
        if isinstance(resolved, ResolvedFlowModel):
            return resolved
        return ResolvedFlowModel(client=resolved)

    def workflow_for(self, node_id: str) -> AsyncModelWorkflowFramework:
        """
        按节点 id 取 WF 实例

        参数:
        - node_id: WF 节点 id

        返回:
        - AsyncModelWorkflowFramework: 对应 WF; 不存在抛 KeyError
        """
        return self._workflows[node_id]

    def workflows(self) -> dict[str, AsyncModelWorkflowFramework]:
        """全部 WF 实例 {节点 id: WF}"""
        return dict(self._workflows)

    async def reload_models(self, model_resolver: Any) -> None:
        """用当前模型来源逐 WF 重建客户端, 任一解析失败时保留全部旧模型"""
        self._model_resolver = model_resolver
        if not self._workflows or self._definition is None:
            return
        prepared: list[tuple[str, AsyncModelWorkflowFramework, ResolvedFlowModel]] = []
        try:
            for node_id, wf in self._workflows.items():
                node = self._definition.nodes.get(node_id)
                if node is not None:
                    prepared.append((node_id, wf, self._resolve_model(node)))
        except Exception:
            for _, _, resolved in prepared:
                if resolved.owned:
                    await self._close_model_client(resolved.client)
            raise

        previous: list[Any] = []
        for node_id, wf, resolved in prepared:
            old_owned = self._owned_workflow_clients.pop(node_id, None)
            if old_owned is not None:
                previous.append(old_owned)
            if resolved.owned:
                self._owned_workflow_clients[node_id] = resolved.client
            wf.llm = MeteredClient(
                resolved.client, lambda nid=node_id: self._spend("wf", nid, per_run=True),
            )
            if resolved.config is not None:
                apply_context_policy(wf.ctx, resolved.config)
            host = getattr(self, "_workflow_plugin_hosts", {}).get(wf)
            if host is not None:
                host._init_llm = wf.llm
        for client in previous:
            await self._close_model_client(client)

    @staticmethod
    async def _close_model_client(client: Any) -> None:
        """关闭 flow 自建的同步或异步模型客户端, 外部测试替身不进入此路径"""
        target = getattr(client, "client", client)
        close = getattr(target, "aclose", None) or getattr(target, "close", None)
        if not callable(close):
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            logger.warning(f"[流程会话] 模型客户端关闭失败: {error}")

    # ---------- 消息入口 ----------

    async def observe(self, event: Any) -> None:
        """
        流程会话的消息入口: 每条入站消息都先到这里, 由内部决定唤醒谁

        参数:
        - event: 平台消息事件 (MessageEvent)
        """
        # 先绑定真实对话与适配器, 初始化校验才能使用实际会话类型和后台发送能力
        self._bind_archive(event)
        with self._flow_debug("入站", parent=event.call_origin.request_id) as trace:
            if trace is not None:
                self._record_flow_diagnostic("flow_observation", "start", metadata={
                    "message_id": event.call_origin.source_message_id,
                })
            await self._observe(event)

    async def _observe(self, event: Any) -> None:
        await self._ensure_initialized()
        if self._definition is None or self._closed:
            return
        if self._defer_runtime_start:
            async with self._initialize_lock:
                if self._defer_runtime_start:
                    self._validate_for_runtime(self._definition)
                    await self._start_flow_runtime()
                    self._defer_runtime_start = False
        event.set_extra("flow_observed", True)
        # SessionManager 经属性注入的 /new 边界在构造后到达, 首个 observe 才读
        if not self._new_checked:
            self._new_checked = True
            if self._new_from is None:
                self._new_from = getattr(self, "_flow_new_from", None)
            if self._history_start is None:
                self._history_start = getattr(self, "_flow_history_start", None)
            self._new_done = self._new_from is None
        # /new 结算可能运行多个批次; 消息入口只排队, 由独立任务结算后按序处理
        if not self._new_done:
            if len(self._new_events) >= NEW_EVENT_QUEUE_LIMIT:
                dropped = self._new_events.popleft()
                await self._drop_new_backlog()
                record_debug("flow_new", "queue_drop", metadata={
                    "session": self.session_id, "reason": "queue_capacity",
                    "capacity": NEW_EVENT_QUEUE_LIMIT,
                    "dropped_message_id": getattr(dropped.platform_message, "message_id", ""),
                })
            self._new_events.append(event)
            if self._settle_task is None:
                self._settle_task = self._spawn_observer_task(
                    self._settle_new_observations(), name=f"flow-new-{self.session_id}")
            return
        await self._observe_ready(event)

    async def _observe_ready(self, event: Any) -> None:
        """处理已完成 /new 结算的消息; 仅配置变化时重建节点状态"""
        if self._refresh_registry():
            if self._definition is not None:
                self._node_types = {
                    n.id: self._registry.get(n.type) for n in self._definition.nodes.values()
                }
            self._refresh_resolved()
            await self._refresh_instances()
        resumed = not self._resumed
        if resumed:
            self._resumed = True
            await self._resume_unfinished()
        await self._handle_observed(event, check_thresholds=not resumed)

    async def _drop_new_backlog(self) -> None:
        """/new 暂存溢出时按 drop 推进所有阈值位置, 后续回放不会重复触发旧批"""
        if self._definition is None or self._flow_store is None or self._message_store is None:
            return
        latest = await asyncio.to_thread(
            self._message_store.latest_seq_by_scope_key, self._scope_key)
        for node in self._definition.nodes.values():
            if node.type != "threshold":
                continue
            for wf_id in self._threshold_wfs(node.id):
                await asyncio.to_thread(
                    self._flow_store.drop_position_by_scope_key,
                    self._scope_key, node.id, wf_id, latest)

    async def _settle_new_observations(self) -> None:
        """后台完成 /new 结算并回放暂存消息; 失败时保留边界供下次重试"""
        try:
            with self._flow_debug("会话切换", parent=related_request_id()):
                await self._settle_new()
            self._new_done = True
            while self._new_events and not self._closed:
                # 成功处理后才出队; 异常保留下次 /new 结算重试, 不丢首条待回放消息。
                event = self._new_events[0]
                with self._flow_debug("入站回放", parent=event.call_origin.request_id):
                    await self._observe_ready(event)
                self._new_events.popleft()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error(f"[流程会话] /new 后台结算失败: {error}")
        finally:
            self._settle_task = None

    def _spawn_observer_task(self, coro: Any, *, name: str) -> asyncio.Task[Any] | None:
        """创建有引用的观察任务; 会话关闭后拒绝新任务并关闭未调度协程。"""
        if self._closed:
            coro.close()
            return None
        task = asyncio.create_task(coro, name=name)
        self._observer_tasks.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self._observer_tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                logger.error(f"[流程会话] 后台观察任务失败: {error}")

        task.add_done_callback(finished)
        return task

    async def observe_outbound(self, scope: Any, snapshot: Any) -> None:
        """
        已确认的出站消息入口: 由适配器档案采集回调, 让阈值按最新消息位置推进

        参数:
        - scope: 对话身份 (MessageScope)
        - snapshot: 已入档的消息 (ArchiveMessage)
        """
        if (self._closed or self._definition is None or self._bound_scope is None
                or scope.key != self._scope_key):
            return
        self._spawn_observer_task(
            self._observe_outbound(scope, snapshot), name=f"flow-outbound-{self.session_id}")

    async def _observe_outbound(self, scope: Any, snapshot: Any) -> None:
        """在独立任务中处理本 scope 的出站消息; 其他对话的通知直接忽略"""
        if scope.key != self._scope_key or self._closed:
            return
        try:
            obj = self._flow_debug_object()
            parent = related_request_id(obj) if obj is not None else ""
            with self._flow_debug("出站回流", parent=parent) as trace:
                if trace is not None:
                    self._record_flow_diagnostic("flow_observation", "start", metadata={
                        "message_id": getattr(snapshot, "message_id", ""), "direction": "outbound",
                    })
                await self._ensure_initialized()
                await self._ensure_engine()
                await self._check_thresholds()
        except Exception as error:
            logger.warning(f"[流程会话] 出站观察处理失败: {error}")

    async def _resume_unfinished(self) -> None:
        """
        重启恢复: 会话重建后瞬态 (排队/合并/AND 窗/唤醒计数/调用计数) 已丢弃,
        阈值位置与状态槽在库中保留; 已提交位置落后的 WF 按阈值批次重新触发
        """
        record_debug("flow_resume", "start", metadata={"session": self.session_id})
        # _check_thresholds 对每个磁贴的每个 WF 按已提交位置取积压并重触发;
        # 引擎是新建的, on_busy 队列空, 触发直接走
        try:
            await self._ensure_engine()
            await self._check_thresholds()
        except Exception as error:
            logger.warning(f"[流程会话] 重启恢复检查失败: {error}")
        record_debug("flow_resume", "end", metadata={"session": self.session_id})

    async def _settle_new(self) -> None:
        """
        /new 结算: 按各节点 on_new 处理持久化状态与位置

        状态槽 on_new=clear 清回版本 0; 阈值磁贴 on_new=drop 直接把每个
        驱动 WF 的已提交位置跳到最新 seq; drain 先按已提交位置把每个
        落后 WF 的积压批次跑完 (受 max_batch 限制, 120 秒上限), 再让
        档案起点生效
        """
        if self._definition is None or self._flow_store is None:
            return
        record_debug("flow_new", "start", metadata={"session": self.session_id, "from": self._new_from})
        latest = await asyncio.to_thread(
            self._message_store.latest_seq_by_scope_key, self._scope_key) if self._message_store else 0
        # Step.1 状态槽: clear 的清回版本 0
        for node in self._definition.nodes.values():
            if node.type != "state":
                continue
            if str(self._config(node.id).get("on_new") or "keep") == "clear":
                await asyncio.to_thread(
                    self._flow_store.clear_state_by_scope_key, self._scope_key, node.id)
        # Step.2 阈值磁贴: drain 先跑完积压 (带 120 秒上限), drop 直接跳最新
        for node in self._definition.nodes.values():
            if node.type != "threshold":
                continue
            config = self._config(node.id)
            mode = str(config.get("on_new") or "drop")
            wf_ids = self._threshold_wfs(node.id)
            if mode == "drain" and self._message_store is not None:
                if any(threshold_limit(config, field) for field in THRESHOLD_FIELDS):
                    positions = await asyncio.to_thread(
                        self._flow_store.positions_for_tile_by_scope_key, self._scope_key, node.id)
                    await self._drain_threshold(node, wf_ids, positions, latest)
                    continue
                mode = "drop"  # 阈值全关时直接推进到新档案起点
            if mode == "drop":
                for wf_id in wf_ids:
                    await asyncio.to_thread(
                        self._flow_store.drop_position_by_scope_key,
                        self._scope_key, node.id, wf_id, latest)
        record_debug("flow_new", "end", metadata={"session": self.session_id})

    async def _drain_threshold(
        self, node: FlowNodeInstance, wf_ids: list[str], positions: dict[str, int], latest: int,
    ) -> None:
        """
        drain: 落后的 WF 各按 max_batch 把积压批次跑完, 超过 120 秒的按 drop 结算

        参数:
        - node: 阈值磁贴节点
        - wf_ids: 该磁贴驱动的 WF
        - positions: {wf_id: 已提交位置}
        - latest: 档案当前最新 seq
        """
        deadline = time.monotonic() + NEW_DRAIN_TIMEOUT_SECONDS
        await self._ensure_engine()
        for wf_id in wf_ids:
            committed = positions.get(wf_id, 0)
            while committed < latest:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # 超时按 drop 结算并写诊断
                    await asyncio.to_thread(
                        self._flow_store.drop_position_by_scope_key,
                        self._scope_key, node.id, wf_id, latest)
                    record_debug("flow_new", "drain_timeout", metadata={
                        "tile": node.id, "wf": wf_id, "dropped_to": latest})
                    logger.warning(f"[流程会话] {node.title} 对 {wf_id} 的 /new drain 超过 120 秒, 按 drop 跳到最新")
                    break
                pending = await asyncio.to_thread(
                    self._message_store.after_by_scope_key,
                    self._scope_key, committed,
                    int(self._config(node.id).get("max_batch") or 200),
                    received_from=None,
                    include_outbound=self._threshold_includes_outbound(node.id),
                )
                if not pending:
                    break
                from satrap.core.type.flow.events import FlowEvent
                event = FlowEvent(
                    event_id=uuid.uuid4().hex, kind="batch", tile=node.id,
                    why=f"/new drain: {node.title}",
                    batch=tuple(self._to_flow_message(m) for m in pending),
                    batch_from=committed, batch_to=pending[-1]["seq"],
                    debug_parent_id=related_request_id(),
                )
                try:
                    # 经引擎统一调度, 与常规触发共享 busy/queue, 不直接并发调用 _run_workflow
                    await self._engine.fire(node.id, event, targets={wf_id})
                    await asyncio.wait_for(self._wait_wf_idle(wf_id), timeout=remaining)
                except asyncio.TimeoutError:
                    # 先取消并收殓旧 WF, 再 drop; 否则旧任务可能在位置跳变后晚提交或晚发送。
                    await self._engine.cancel_workflow(wf_id)
                    await asyncio.to_thread(
                        self._flow_store.drop_position_by_scope_key,
                        self._scope_key, node.id, wf_id, latest)
                    record_debug("flow_new", "drain_timeout", metadata={
                        "tile": node.id, "wf": wf_id, "dropped_to": latest})
                    logger.warning(f"[流程会话] {node.title} 对 {wf_id} 的 /new drain 超过 120 秒, 按 drop 跳到最新")
                    break
                except Exception as error:
                    logger.warning(f"[流程会话] drain 运行失败 {wf_id}: {error}")
                committed = await asyncio.to_thread(
                    lambda: self._flow_store.positions_for_tile_by_scope_key(
                        self._scope_key, node.id).get(wf_id, committed))
                if committed <= event.batch_from:
                    # 位置没推进 (运行失败) 按 drop 结算剩余
                    await asyncio.to_thread(
                        self._flow_store.drop_position_by_scope_key,
                        self._scope_key, node.id, wf_id, latest)
                    break

    async def _wait_wf_idle(self, wf_id: str) -> None:
        """等待指定 WF 的在飞与排队事件全部结束"""
        while self._engine is not None and self._engine._wf[wf_id].busy:
            await asyncio.sleep(0.01)

    async def _ensure_engine(self) -> None:
        """触发引擎惰性装配 (恢复与常规 observe 共用)"""
        if self._engine is not None:
            return
        from satrap.edictum.flow.engine import ConditionEvaluator, TriggerEngine
        self._engine = TriggerEngine(
            self._definition,
            self._node_types,
            evaluate_condition=ConditionEvaluator(
                release_ref=self._instances.release_ref,
                diagnostic=self._record_flow_diagnostic,
            ),
            resolve_state=self._state_view_async,
            calls_used=self._calls_used,
            resolve_condition=lambda node: self._instances.acquire(node.id),
            release_ref=self._instances.release_ref,
            resolve_config=self._config,
            forget_event=self._forget_event,
        )
        self._engine._diag = self._record_flow_diagnostic
        self._engine.on_trigger(self._on_wf_trigger)

    def _record_flow_diagnostic(self, category: str, phase: str, **kwargs: Any) -> None:
        """给触发摘要补持久化查询维度; 正文仍由诊断正文的既有策略管理"""
        bodies = kwargs.get("bodies") or {}
        output = bodies.get("output") or {}
        metadata = dict(kwargs.get("metadata") or {})
        metadata.update(flow_name=self._flow_name(), scope_key=self._scope_key)
        for key in ("tile", "gate", "wf", "event_id", "run_id", "why", "reason"):
            if key in output:
                metadata[key] = output[key]
        kwargs["metadata"] = metadata
        record_debug(category, phase, **kwargs)

    def _flow_debug_object(self) -> DebugObject | None:
        scope = self._bound_scope
        if scope is None or scope.conversation_kind not in {"group", "private"}:
            return None
        try:
            return DebugObject(scope.adapter_id, scope.self_id, scope.conversation_kind, scope.chat_id)
        except ValueError:
            return None

    def _flow_debug(self, title: str, *, parent: str = "", request_id: str = "") -> AbstractContextManager[DebugTrace | None]:
        """为独立调度或运行建立作用域, 沿用当前对话的采集策略"""
        obj = self._flow_debug_object()
        if obj is None:
            return nullcontext()
        return debug_request(obj, request_id or f"flow-{uuid.uuid4().hex}",
                             context_id=self.session_id, title=f"{self._flow_name()} · {title}",
                             parent_request_id=parent)

    def _forget_event(self, event_id: str) -> None:
        """事件全部 WF 引用结束后清理共享 transform 结果"""
        if self._transform is not None:
            self._transform.forget(event_id)

    def _calls_used(self, kind: str, scope: str, window_seconds: float, target: str = "") -> int:
        """条件节点 ctx.calls() 的实际查询: 按参数过滤调用计数"""
        if self._budget is None:
            return 0
        try:
            return self._budget.calls(
                kind="wf" if kind == "wf" else "all",
                scope="target" if scope == "target" else "flow",
                target=target,
                window_seconds=window_seconds or 3600,
            )
        except Exception:
            return 0

    def _spend(self, source: str, node_id: str, *, per_run: bool = False) -> None:
        """一次模型调用前的原子扣减; 从 contextvar 取本次运行的归属"""
        if self._budget is None:
            return
        run = current_flow_run.get()
        event_id, run_id = "", ""
        if run is not None:
            event_id = run[1]
            if source == "wf" and run[0] == node_id:
                run_id = run[2]
        limit = int(self._config(node_id).get("max_calls_per_run") or 0) if per_run else 0
        self._budget.check_and_spend(
            source=source, node_id=node_id, event_id=event_id,
            run_id=run_id, per_run_limit=limit,
        )

    def _bind_archive(self, event: Any) -> None:
        """从事件适配器补入消息档案库与 scope 键; 已注入或已绑定时跳过"""
        adapter = getattr(event, "adapter", None)
        if adapter is not None:
            if adapter is not self._bound_adapter:
                self._bound_adapter = adapter
                # 出站已确认消息经档案采集回调也走 observe (合同 10.1 的发送证据)
                observers = getattr(adapter, "_flow_observers", None)
                if observers is None:
                    observers = set()
                    adapter._flow_observers = observers
                observers.add(self.observe_outbound)
        if self._bound_scope is not None:
            return
        if adapter is None:
            return
        if self._message_store is None:
            store = getattr(adapter, "message_archive", None)
            if store is not None:
                self._message_store = store
        try:
            scope = adapter.message_archive_scope(event.platform_message)
        except Exception:
            scope = None
        if scope is not None:
            self._scope_key = scope.key
            self._bound_scope = scope
            if self._flow_store is not None:
                self._flow_store.scope_key = scope.key
                self._flow_store.adapter_id = scope.adapter_id

    @staticmethod
    def _is_manual_wake(event: Any) -> bool:
        """识别 scheduler 已受理并标记的控制面板唤醒, 不信任消息正文中的身份"""
        origin = getattr(event, "call_origin", None)
        return bool(
            getattr(event, "is_wake", False)
            and getattr(origin, "actor_kind", "") == "management"
            and getattr(origin, "request_id", "")
            and event.get_extra("require_send_tracking", False)
        )

    @staticmethod
    def _record_manual_error(event: Any, reason: str) -> None:
        """记录本次手动观察的分支失败, 多分支原因在请求结算时合并"""
        errors = list(event.get_extra(_MANUAL_ERRORS_EXTRA, ()) or ())
        if reason not in errors:
            errors.append(reason)
        event.set_extra(_MANUAL_ERRORS_EXTRA, errors)

    async def _manual_wake_payload(self, event: Any) -> tuple[str, tuple[str, ...]]:
        """构造手动 prompt 或实际认领窗口; message_id 回源形态不重复附加原消息"""
        batch = tuple(event.get_extra(_MANUAL_BATCH_EXTRA, ()) or ())
        if not batch:
            if event.call_origin.source_message_id:
                return "", ()
            return event.get_message_str() or "", ()
        messages: list[FlowMessage] = []
        for item in batch:
            row = None
            if self._message_store is not None and self._bound_scope is not None and item.message_id:
                try:
                    row = await asyncio.to_thread(
                        self._message_store.get, self._bound_scope, item.message_id)
                except Exception as error:
                    logger.warning(f"[流程会话] 手动窗口档案回读失败 message_id={item.message_id}: {error}")
            if row is not None:
                messages.append(flow_message_from_archive(row, self._bound_scope))
            else:
                messages.append(FlowMessage(
                    message_id=item.message_id, position=0, sender_id=item.actor_id,
                    nickname=item.nickname, text=item.text, is_bot=False,
                    mentions_bot=False, time=item.received_at,
                ))
        payload = render_flow_messages(messages, private=self._is_private_scope(), current_id=None)
        return payload, tuple(item.message_id for item in batch if item.message_id)

    async def wait_for_manual_observation(self, event: Any) -> str | None:
        """等待一次手动观察产生的全部 FlowEvent 下游完成, 返回分支失败原因"""
        event_ids = tuple(event.get_extra(_MANUAL_EVENT_IDS_EXTRA, ()) or ())
        if self._engine is not None and event_ids:
            await self._engine.wait_for_events(event_ids)
        errors = tuple(event.get_extra(_MANUAL_ERRORS_EXTRA, ()) or ())
        return ";".join(errors) or None

    async def _handle_observed(self, event: Any, *, check_thresholds: bool = True) -> None:
        """分发一条已观察的消息; 首次恢复已检查最新阈值时不重复检查"""
        if event.get_extra("manual_wake_cancelled", False):
            return
        await self._ensure_engine()
        # 每条消息都过阈值磁贴 (按 seq); 唤醒磁贴只在唤醒判定通过时发事件
        if check_thresholds:
            await self._check_thresholds()
        manual = self._is_manual_wake(event)
        if manual:
            event.set_extra(_MANUAL_EVENT_IDS_EXTRA, [])
            event.set_extra(_MANUAL_ERRORS_EXTRA, [])
        is_private = bool(getattr(event, "is_private_chat", lambda: False)())
        try:
            from satrap.core.pipeline.wake_policy import evaluate_wake
            decision = evaluate_wake(event)
        except Exception:
            decision = None
        if manual or is_private:
            decision_triggered = True
        else:
            decision_triggered = decision is not None and decision.triggered
        payload, payload_message_ids = await self._manual_wake_payload(event) if manual else ("", ())
        for node in self._definition.nodes.values():
            if node.type != "wake":
                continue
            cfg = self._config(node.id)
            if not manual:
                if cfg.get("use_platform_policy", True):
                    if not decision_triggered:
                        continue
                else:
                    # 自定义唤醒规则不走平台判定: 自定义规则可以扩大唤醒范围 (P1-15)
                    if not self._wake_custom_hit(node, event):
                        continue
            from satrap.core.type.flow.events import FlowEvent
            msg = None if payload_message_ids else self._event_to_flow_message(event)
            flow_event = FlowEvent(
                event_id=uuid.uuid4().hex, kind="message", tile=node.id,
                why="控制面板手动唤醒" if manual else f"唤醒: {getattr(decision, 'reason', 'custom')}",
                message=msg, payload=payload, payload_message_ids=payload_message_ids,
                source_event=event,
                debug_parent_id=related_request_id(),
            )
            if manual:
                event.get_extra(_MANUAL_EVENT_IDS_EXTRA).append(flow_event.event_id)
            fire_result = await self._engine.fire(node.id, flow_event)
            if manual and fire_result in {"when_false", "when_error"}:
                self._record_manual_error(event, f"flow_{fire_result}")

    def _is_private_scope(self) -> bool:
        """当前绑定的对话是否私聊; 尚未绑定时按群聊"""
        return self._bound_scope is not None and self._bound_scope.conversation_kind == "private"

    def _event_to_flow_message(self, event: Any) -> Any:
        """把平台消息事件转成 FlowMessage"""
        return flow_message_from_event(event)

    async def _on_wf_trigger(self, wf_id: str, event: Any) -> None:
        """WF 被触发: 拉取输入并运行, 结果按 send_mode 发送"""
        while event is not None:
            run_id = uuid.uuid4().hex
            with self._flow_debug(self._title_of(wf_id), parent=event.debug_parent_id, request_id=f"flow-{run_id}"):
                event = await self._run_workflow(wf_id, event, run_id)

    async def _run_workflow(self, wf_id: str, event: Any, run_id: str) -> Any:
        """执行一次 WF 运行; 状态槽提交/位置推进/失败处理按运行时契约"""
        self._events.append({"at": time.time(), "kind": "run_start",
                             "wf": wf_id, "run_id": run_id, "event_id": event.event_id, "why": event.why})
        self._record_flow_diagnostic("flow_run", "start", metadata={
            "wf": wf_id, "run_id": run_id, "event_id": event.event_id, "tile": event.tile,
            "why": event.why, "source_wf": event.source_wf,
        })
        tile = event.tile if event.kind == "batch" else ""
        if tile:
            self._inflight[(tile, wf_id)] = event.batch_to
        deadline = time.monotonic() + float(self._config(wf_id).get("timeout_seconds") or 60)
        try:
            # 每次运行都有持久化代际; 取消任务的 finally 先作废令牌,
            # 已进入 to_thread 的提交随后也只能在同一事务里确认令牌有效后写入。
            await asyncio.to_thread(
                self._flow_store.begin_run_token, self._scope_key, wf_id, run_id)
            # 运行开始时的状态槽版本快照: CAS 要对比这个起点, 不是运行结束时的版本
            base_versions = await asyncio.to_thread(self._snapshot_base_versions, wf_id)
            wf = self._workflows[wf_id]
            # 拉取输入 (P1-7 的共享求值在事件内生效), 使用本次 WF 的剩余时间
            pulled = await self._pull_inputs(
                wf_id, run_id, event, timeout=max(0.001, deadline - time.monotonic()))
            run_token = current_flow_run.set((wf_id, event.event_id, run_id))
            event_token = current_flow_event.set(getattr(event, "source_event", None))
            wf_token = current_flow_workflow.set(wf)
            try:
                source_event = getattr(event, "source_event", None)
                if source_event is not None:
                    # 前台运行: 绑定来源消息的回复轮次与调用身份 (P1-11)
                    from satrap.core.group_chat.reply import bind_reply_turn
                    with bind_reply_turn(source_event), bind_call_origin(source_event.call_origin):
                        output = await asyncio.wait_for(
                            self._wf_run(wf, wf_id, pulled, event),
                            timeout=max(0.001, deadline - time.monotonic()),
                        )
                else:
                    with bind_call_origin(None):
                        output = await asyncio.wait_for(
                            self._wf_run(wf, wf_id, pulled, event),
                            timeout=max(0.001, deadline - time.monotonic()),
                        )
            finally:
                current_flow_workflow.reset(wf_token)
                current_flow_event.reset(event_token)
                current_flow_run.reset(run_token)
            # 状态槽提交与阈值位置推进 (同事务); CAS 用运行开始时的版本
            commits = await self._pending_commits(wf_id, event, run_id, base_versions)
            if commits or tile:
                committed_seq = await asyncio.to_thread(
                    self._flow_store.commit_states_by_scope_key,
                    self._scope_key, tile, wf_id, event.batch_to, commits,
                    run_token=run_id, invalidated_run_ids=self._invalidated_run_ids,
                )
                for commit in commits:
                    self._record_flow_diagnostic("flow_state", "commit", metadata={
                        "state": commit.state_id, "version": commit.base_version + 1,
                        "covers_to": commit.covers_to, "run_id": run_id})
            # 发送: send_mode 决定前台回复或后台发送
            await self._send_output(wf_id, output or "", event, run_id=run_id)
            # done 事件
            await self._engine.complete(wf_id, event, output or "", debug_parent_id=related_request_id())
            self._events.append({"at": time.time(), "kind": "run_end", "wf": wf_id,
                                 "run_id": run_id, "status": "ok"})
            self._record_flow_diagnostic("flow_run", "end", status="success", metadata={"wf": wf_id, "run_id": run_id})
            self._failure_notified.pop(wf_id, None)
        except Exception as error:
            self._discard_pending(wf_id)
            source_event = getattr(event, "source_event", None)
            if source_event is not None and self._is_manual_wake(source_event):
                self._record_manual_error(source_event, "flow_workflow_failed")
            self._events.append({"at": time.time(), "kind": "run_end", "wf": wf_id,
                                 "run_id": run_id, "status": "failed", "error": str(error)[:200]})
            trace = current_trace()
            if trace is not None:
                trace.status = "timeout" if isinstance(error, TimeoutError) else "failed"
            self._record_flow_diagnostic("flow_run", "end", status="failed",
                                         metadata={"wf": wf_id, "run_id": run_id, "error_type": type(error).__name__},
                                         bodies={"output": {"error": str(error)[:500]}})
            logger.error(f"[流程会话] 流程 {self._flow_name()} 节点 {wf_id} 运行失败 "
                         f"run={run_id} scope={self._scope_key}: {error}")
            if isinstance(error, BudgetExceeded):
                record_debug("flow_budget", "exceeded", metadata={
                    "wf": wf_id, "run_id": run_id, "error": str(error)[:200]})
            if isinstance(error, FlowConflictError):
                record_debug("flow_state", "conflict", status="failed", metadata={
                    "wf": wf_id, "run_id": run_id, "code": error.code,
                    "flow_name": self._flow_name(), "scope_key": self._scope_key})
            await self._notify_failure(
                wf_id, str(error), getattr(event, "source_event", None), run_id=run_id)
        finally:
            try:
                await asyncio.to_thread(
                    self._flow_store.finish_run_token, self._scope_key, run_id)
            except Exception as error:
                # 持久化删除失败时不能放行尚未进入事务的提交线程。
                # 已持锁的提交会先完成, finish 才可能在等待写锁时失败。
                self._invalidated_run_ids.add(run_id)
                logger.warning(f"[流程会话] 作废运行代际失败 run={run_id}: {error}")
            if tile:
                # 本次批次结束: 位置未推进时 inflight 回落到 committed (允许重试);
                # 推进成功时位置已覆盖, inflight 同步清掉;
                # last_batch_to 同步回落, 失败批次的"在飞上限"不再阻止重试
                committed = await asyncio.to_thread(
                    lambda: self._flow_store.positions_for_tile_by_scope_key(
                        self._scope_key, tile).get(wf_id, 0))
                self._inflight[(tile, wf_id)] = committed
                state = self._engine._wf.get(wf_id) if self._engine is not None else None
                if state is not None:
                    state.last_batch_to = max(committed, state.last_batch_to)
            if self._budget is not None:
                self._budget.end_run(run_id)
            if self._transform is not None:
                self._transform.forget_run(run_id)
            next_event = await self._engine.finish(wf_id, event)
        return next_event

    async def _wf_run(self, wf: Any, wf_id: str, pulled: list[Any], event: Any) -> str:
        """
        运行一次 full_agent; 包装便于前后台路径共用

        每次运行按生效配置重置系统提示词; keep_history 关闭时先清空上一轮的对话
        """
        config = self._config(wf_id)
        prompt = str(config.get("prompt") or "")
        history = [m for m in wf.ctx.get_context() if m.get("role") != "system"] if config.get("keep_history", False) else []
        # 整体替换而不是逐项编辑: 编辑接口每次都会写一份保护检查点
        await wf.ctx.replace_messages(([{"role": "system", "content": prompt}] if prompt.strip() else []) + history)
        user_input = await self._compose_input(wf_id, pulled, event)
        return await wf.full_agent(
            user_input=user_input,
            callback=False,
            max_iterations=int(config.get("max_steps") or 8),
            thinking=str(config.get("thinking") or "default"),
        )

    def _snapshot_base_versions(self, wf_id: str) -> dict[str, int]:
        """记录运行开始时各状态槽的版本, CAS 对比这个起点"""
        if self._flow_store is None or self._definition is None:
            return {}
        out: dict[str, int] = {}
        for e in self._definition.edges:
            if e.source != wf_id or e.source_port != "text":
                continue
            target = self._definition.nodes.get(e.target)
            if target is None or target.type != "state" or e.target_port != "write":
                continue
            try:
                row = self._flow_store.state_by_scope_key(self._scope_key, e.target)
                out[e.target] = int(row["version"])
            except Exception:
                out[e.target] = 0
        return out

    def _discard_pending(self, wf_id: str) -> None:
        """失败运行不留待提交内容: 清空 snapshot_write 的 _pending"""
        wf = self._workflows.get(wf_id)
        if wf is None:
            return
        for tool in wf.tools_manager.tools.values():
            pending = getattr(tool, "pending", None)
            clear = getattr(tool, "clear", None)
            if callable(pending) and callable(clear):
                try:
                    clear()
                except Exception:
                    pass

    async def _pull_inputs(
        self, wf_id: str, run_id: str, event: Any, timeout: float | None = None,
    ) -> list[Any]:
        """按 WF.input 口连线拉取上游数据节点, 传递本次运行的剩余超时"""
        from satrap.edictum.flow.transform import TransformEvaluator
        if self._transform is None:
            self._transform = TransformEvaluator(
                self._definition,
                self._node_types,
                resolve_transform=lambda node, run_id: self._instances.acquire(node.id),
                resolve_state=self._state_view_async,
                release_ref=self._instances.release_ref,
                resolve_source=self._source_messages_async,
                resolve_config=self._config,
                build_ctx=lambda node, resolved: self._node_ctx(
                    node, self._node_types.get(node.id), resolved),
                diagnostic=self._record_flow_diagnostic,
                is_private=self._is_private_scope,
            )
        inputs: list[Any] = []
        for e in self._definition.edges:
            if e.target == wf_id and e.target_port == "input":
                try:
                    inputs.append(await self._transform.pull(
                        wf_id, e.source, run_id, event, timeout=timeout))
                except Exception as error:
                    logger.warning(f"[流程会话] 拉取 {e.source} 失败: {error}")
                    raise
        return inputs

    async def _source_messages_async(self, query: dict[str, Any] | None = None) -> tuple[Any, ...]:
        """在线程中读取直连或 assemble 明确请求的有界窗口"""
        return await asyncio.to_thread(self._source_messages, query)

    def _source_messages(self, query: dict[str, Any] | None = None) -> tuple[Any, ...]:
        """source 只执行有界窗口查询; 未传查询时也使用默认最新条数上限。"""
        if self._message_store is None or not self._scope_key:
            return ()
        query = query or {"latest_n": DEFAULT_SOURCE_MAX_MESSAGES}
        try:
            rows = self._message_store.flow_window_by_scope_key(
                self._scope_key, after=int(query.get("after") or 0),
                pending_limit=int(query.get("pending_limit") or 0),
                latest_n=int(query.get("latest_n") or 0),
                received_from=self._history_start,
                include_outbound=bool(query.get("include_outbound", True)),
            )
            return tuple(self._to_flow_message(m) for m in rows)
        except Exception as error:
            logger.warning(f"[流程会话] source 窗口读取档案失败: {error}")
            record_debug("flow_source", "read_failed", status="failed", metadata={
                "flow_name": self._flow_name(), "scope_key": self._scope_key,
                "source_node": str(query.get("source_node") or ""),
                "latest_n": query.get("latest_n") or 0,
                "error": str(error)[:500],
            })
            return ()

    async def _compose_input(self, wf_id: str, pulled: list[Any], event: Any) -> str:
        """把拉取结果和触发负载拼成 WF 的 user_input; writer_reads_previous 自动带上上一版"""
        parts: list[str] = []
        private = self._is_private_scope()
        current_id = trigger_message_id(event)
        if event.kind == "batch" and event.batch:
            parts.append(f"本批消息 #{event.batch_from + 1}–#{event.batch_to}:\n"
                         + render_flow_messages(event.batch, private=private, current_id=current_id))
        if event.payload:
            parts.append(event.payload)
        for value in pulled:
            if isinstance(value, tuple):
                # 直连的消息合成一段逐行带发送者; 拼装块已在 transform 渲染
                messages = [item for item in value if isinstance(item, FlowMessage)]
                if messages:
                    parts.append(render_flow_messages(messages, private=private, current_id=current_id))
                parts.extend(getattr(item, "text", str(item)) for item in value if not isinstance(item, FlowMessage))
            elif isinstance(value, str) and value:
                parts.append(value)
        # 写入方读取上一版: 该 WF 写的每个开了开关的状态槽自动带上一版内容
        if self._definition is not None:
            for e in self._definition.edges:
                if e.source != wf_id or e.source_port != "text":
                    continue
                target = self._definition.nodes.get(e.target)
                if target is None or target.type != "state" or e.target_port != "write":
                    continue
                if not self._config(e.target).get("writer_reads_previous", True):
                    continue
                view = await self._state_view_async(e.target)
                if view.content:
                    parts.append(f"上一版快照 ({e.target}):\n{view.content}")
        return "\n\n".join(parts) or "(空)"

    async def _pending_commits(
        self, wf_id: str, event: Any, run_id: str, base_versions: dict[str, int],
    ) -> list[Any]:
        """收集 snapshot_write 的待提交内容, 转成 StateCommit; CAS 起点用运行开始时的版本"""
        from satrap.edictum.flow.store import StateCommit
        commits: list[StateCommit] = []
        for tool in self._workflows[wf_id].tools_manager.tools.values():
            pending = getattr(tool, "pending", None)
            if not callable(pending):
                continue
            for state_id, content in pending().items():
                covers_to = event.batch_to
                if event.kind != "batch":
                    row = await asyncio.to_thread(
                        self._flow_store.state_by_scope_key, self._scope_key, state_id)
                    covers_to = row["covers_to"]
                commits.append(StateCommit(
                    state_id=state_id, content=content,
                    base_version=base_versions.get(state_id, 0),
                    covers_to=covers_to, run_id=run_id))
            tool.clear()
        return commits

    async def _state_view_async(self, state_id: str) -> Any:
        """在线程中读取状态槽, 避免同步 SQLite 阻塞事件循环"""
        return await asyncio.to_thread(self._state_view, state_id)

    def _state_view(self, state_id: str) -> Any:
        """state 槽的只读视图"""
        from satrap.core.type.flow.ports import StateView
        row = self._flow_store.state_by_scope_key(self._scope_key, state_id)
        return StateView(content=row["content"], version=row["version"],
                         covers_to=row["covers_to"], committed_at=row["committed_at"])

    async def _send_output(self, wf_id: str, output: str, event: Any, *, run_id: str = "") -> None:
        """按平台回复节点的 send_mode 发送 WF 输出; 已作废代际不得开始新发送"""
        for e in self._definition.edges:
            if e.source != wf_id or e.source_port != "text":
                continue
            target = self._definition.nodes.get(e.target)
            if target is None or target.type != "output":
                continue
            send_mode = str(self._config(e.target).get("send_mode") or "flow_reply")
            if send_mode == "final_text" and output:
                source_event = getattr(event, "source_event", None)
                if source_event is not None and self._is_manual_wake(source_event):
                    # 手动请求要求可追踪的业务发送证据; 普通流程仍走后台 scheduled 通道。
                    receipt = await source_event.send(MessageChain.from_text(output))
                else:
                    receipt = await self._send_scheduled_scope(self._bound_scope, output, run_id=run_id)
                self._record_flow_diagnostic("flow_reply", "end", status=getattr(receipt, "status", "unknown"),
                                             metadata={"node": e.target, "wf": wf_id, "run_id": run_id,
                                                       "event_id": event.event_id, "mode": send_mode})
            # flow_reply: 模型已通过工具发过了, 不做兜底
            # group_chat_reply: 由 group_chat 插件自己发, 不干预

    async def _send_scheduled_scope(self, scope: Any, text: str, *, run_id: str = "") -> Any:
        """
        后台发送 (无来源消息路径): 经适配器 ScheduledTarget 通道, 证据落 flow_send_log

        参数:
        - scope: 冻结的 MessageScope
        - text: 发送文本

        返回:
        - SendReceipt; 通道不可用或目标非法时返回 failed
        """
        adapter = self._bound_adapter
        if adapter is None or scope is None:
            return SendReceipt("failed", reason="no_send_channel")
        supported = (adapter.supports_scheduled_group_send if scope.conversation_kind == "group"
                     else adapter.supports_scheduled_private_send)
        if not supported:
            return SendReceipt("failed", reason="scheduled_send_unsupported")
        sender = getattr(adapter, "group_chat_send_scheduled", None)
        if not callable(sender):
            return SendReceipt("failed", reason="scheduled_send_unsupported")
        database = getattr(self._message_store, "database", None)
        if database is None:
            return SendReceipt("failed", reason="no_send_log_db")
        if run_id and not await self._run_token_active(run_id):
            return SendReceipt("failed", reason="run_invalidated")
        from satrap.core.platform.scheduled import ScheduledTarget
        from satrap.edictum.flow.reply_tool import FlowSendRecorder
        recorder = FlowSendRecorder(database, scope.key)
        connection = adapter.group_chat_connection_token()
        session = self

        async def guard() -> bool:
            """每段网络 I/O 前复核适配器身份, 连接代次、会话存活和运行代际"""
            current = (
                self._bound_adapter is adapter
                and adapter.group_chat_connection_token() == connection
                and bool(adapter.config.enable)
                and not session._closed
            )
            if not current:
                return False
            return not run_id or await self._run_token_active(run_id)

        target = ScheduledTarget(
            scope=scope, connection_token=connection, policy_revision="",
            reminder_id=f"flow-{self._flow_name()}", attempt_id=recorder.attempt_id,
            guard=guard,
        )
        return await sender(target, MessageChain.from_text(text), recorder)

    async def _run_token_active(self, run_id: str) -> bool:
        """发送边界 fail closed: 无法确认代际有效时不开始新的网络 I/O"""
        if self._flow_store is None or run_id in self._invalidated_run_ids:
            return False
        try:
            return await asyncio.to_thread(
                self._flow_store.run_token_active, self._scope_key, run_id)
        except Exception as error:
            logger.warning(f"[流程会话] 运行代际检查失败 run={run_id}: {error}")
            return False

    def _wake_custom_hit(self, node: FlowNodeInstance, event: Any) -> bool:
        """自定义唤醒规则: @ / 唤醒词 / 新消息数, 任一满足; 冷却独立生效"""
        text = event.get_message_str() or ""
        config = self._config(node.id)
        now = time.monotonic()
        hit = False
        if config.get("mention", True):
            if bool(getattr(event, "is_private_chat", lambda: False)()):
                hit = True
            else:
                try:
                    from satrap.core.pipeline.wake_policy import is_self_mention
                    hit = any(is_self_mention(c, event.call_origin.self_id)
                              for c in event.get_messages())
                except Exception:
                    hit = False
        if not hit:
            words = [x.strip() for x in str(config.get("wake_words") or "").splitlines() if x.strip()]
            hit = any(word in text for word in words)
        new_messages = int(config.get("new_messages") or 0)
        if not hit and new_messages > 0:
            count = self._wake_count.get(node.id, 0) + 1
            self._wake_count[node.id] = count
            if count >= new_messages:
                hit = True
        if not hit:
            return False
        # 冷却: 上次自定义触发后 cooldown 秒内不再触发 (未触发过的节点不按 0.0 计算开机时长)
        cooldown = float(config.get("cooldown") or 0)
        last = self._wake_last.get(node.id)
        if cooldown > 0 and last is not None and now - last < cooldown:
            return False
        self._wake_last[node.id] = now
        self._wake_count[node.id] = 0
        return True

    async def _check_thresholds(self, *, background: bool = False) -> None:
        """按 seq 检查阈值磁贴, 每个 WF 只看自己位置之后的消息, 只触发满足的 WF"""
        if self._message_store is None or not self._scope_key or self._flow_store is None:
            return
        for node in self._definition.nodes.values():
            if node.type != "threshold":
                continue
            wf_ids = self._threshold_wfs(node.id)
            if self._flow_store.scope_key != self._scope_key:
                self._flow_store.scope_key = self._scope_key
            positions = await asyncio.to_thread(
                self._flow_store.ensure_positions_for_tile, node.id, wf_ids)
            config = self._config(node.id)
            if not any(threshold_limit(config, field) for field in THRESHOLD_FIELDS):
                continue
            # 首次部署、新 scope 和新增驱动都从当前桶末尾开始, 不回放触发前的历史。
            include_outbound = self._threshold_includes_outbound(node.id)
            batch_limit = int(config.get("max_batch") or 200)
            fired = False
            for wf_id, committed in positions.items():
                # 已下发未提交的批次不再重复入队: inflight 阻止运行中同一批再入队;
                # 失败/结束后 inflight 清掉, 位置未推进的按 committed 重新读批
                floor = max(committed, self._inflight.get((node.id, wf_id), committed))
                pending = await asyncio.to_thread(
                    self._message_store.after_by_scope_key,
                    self._scope_key, floor, batch_limit,
                    received_from=self._history_start, include_outbound=include_outbound,
                )
                # 出站可补充已有的入站批次, 单独由出站形成的尾部不能再启动流程
                first_inbound = next((row for row in pending if row.get("direction") != "outbound"), None)
                if first_inbound is None and len(pending) == batch_limit:
                    # 继续检查单批窗口之后是否有入站, 避免长出站积压卡住游标
                    later = await asyncio.to_thread(
                        self._message_store.after_by_scope_key, self._scope_key, pending[-1]["seq"], 1,
                        received_from=self._history_start, include_outbound=False,
                    )
                    first_inbound = later[0] if later else None
                if first_inbound is None:
                    continue
                hit = self._threshold_hit(node.id, config, pending, first_inbound_at=first_inbound.get("received_at"))
                if not hit:
                    continue
                batch_to = pending[-1]["seq"]
                # busy 只由引擎在运行结束时清除; 位置落后不能作为复位依据
                from satrap.core.type.flow.events import FlowEvent
                with self._flow_debug("定时阈值") if background else nullcontext():
                    event = FlowEvent(
                        event_id=uuid.uuid4().hex, kind="batch", tile=node.id,
                        why=f"{node.title}: {hit}",
                        batch=tuple(self._to_flow_message(m) for m in pending),
                        batch_from=committed, batch_to=batch_to,
                        debug_parent_id=related_request_id() if current_trace() is not None else "",
                    )
                    # targets 限定传播终点, 忙碌时由引擎按 on_busy 处理
                    result = await self._engine.fire(node.id, event, targets={wf_id})
                fired = fired or result == "fired"
            if fired:
                # 同一磁贴的所有 WF 共用同一轮 idle 基准, 不在循环中提前刷新
                self._tile_last_at[node.id] = time.time()

    def _threshold_wfs(self, tile_id: str) -> list[str]:
        """一个阈值磁贴 event 输出实际驱动的 WF 节点 id 列表 (经逻辑门传播, 来自静态分析)"""
        if self._definition is None:
            return []
        if not self._resolved:
            self._refresh_resolved()
        return sorted(self._drives.get(tile_id, ()))

    def _threshold_includes_outbound(self, tile_id: str) -> bool:
        """沿磁贴的消息输入读取相连消息桶的出站筛选"""
        if self._definition is None:
            return True
        node_id, port = tile_id, "messages"
        visited: set[str] = set()
        while node_id not in visited:
            visited.add(node_id)
            edge = next((edge for edge in self._definition.edges
                         if edge.target == node_id and edge.target_port == port), None)
            if edge is None or self._definition.nodes[edge.source].type != "bucket":
                break
            node_id, port = edge.source, "in"
            if not self._config(node_id).get("include_outbound", True):
                return False
        return True

    def _threshold_hit(
        self, tile_id: str, config: dict[str, Any], pending: list[Any], *, first_inbound_at: float | None,
    ) -> str | None:
        """按消息数/字符数/闲置时间判定是否触发"""
        count = len(pending)
        if count <= 0:
            return None
        messages_limit = threshold_limit(config, "messages")
        if messages_limit and count >= messages_limit:
            return f"{count} 条 ≥ {messages_limit}"
        chars_limit = threshold_limit(config, "chars")
        if chars_limit:
            chars = sum(len(str(m.get("text") or "")) for m in pending)
            if chars >= chars_limit:
                return f"{chars} 字 ≥ {chars_limit}"
        idle_seconds = threshold_limit(config, "idle_seconds")
        if idle_seconds and count >= max(1, int(config.get("min_messages") or 1)):
            now = time.time()
            last = self._tile_last_at.get(tile_id)
            baseline = last if last is not None else (first_inbound_at or now)
            elapsed = now - baseline
            if elapsed >= idle_seconds:
                duration = f"{int(elapsed / 60)} 分钟" if elapsed >= 60 else f"{int(elapsed)} 秒"
                label = "距上次触发" if last is not None else "距首条待处理入站"
                return f"{label} {duration}"
        return None

    def _to_flow_message(self, item: Any) -> Any:
        """档案消息转 FlowMessage"""
        return flow_message_from_archive(item, self._bound_scope)

    async def _notify_failure(
        self, wf_id: str, reason: str, source_event: Any = None, *, run_id: str = "",
    ) -> None:
        """
        按运行时契约 10.1: 同一 WF 连续失败只告知一次, 成功后复位;
        前台失败回复到来源消息, 后台走发送通道; 跟随 error_feedback 开关

        参数:
        - wf_id: 失败的 WF 节点 id
        - reason: 简短失败原因
        - source_event: 本次运行的来源消息; None 表示后台运行, 不再读取已重置的上下文
        - run_id: 失败运行的代际; 后台失败告知也遵守同一代际边界
        """
        if self._failure_notified.get(wf_id):
            return
        self._failure_notified[wf_id] = True
        node = self._definition.nodes.get(wf_id)
        title = node.title if node is not None else wf_id
        logger.warning(f"[流程会话] {title} 本次运行失败: {reason[:120]}")
        if not self.error_feedback:
            return
        text = f"{title} 本次运行失败: {reason[:120]}"
        try:
            if source_event is not None:
                await source_event.send(MessageChain.from_text(text), purpose="error_feedback")
            else:
                from satrap.core.platform import error_feedback_send
                with error_feedback_send():
                    await self._send_scheduled_scope(self._bound_scope, text, run_id=run_id)
        except Exception as error:
            logger.warning(f"[流程会话] 失败告知发送失败: {error}")

    async def install_plugin_to_workflow(
        self,
        node_id: str,
        path: str,
        config: dict[str, Any] | None = None,
    ) -> Any:
        """
        往指定 WF 安装一个插件 (P0-6 注册的 plugin_installer 委托)

        参数:
        - node_id: 目标 WF 节点 id
        - path: 插件目录
        - config: 会话级插件配置

        返回:
        - 安装结果
        """
        if self._plugin_installer is None:
            raise TypeError("流程会话未配置插件安装器")
        return await self._plugin_installer(self, self._workflows[node_id], path, config)

    async def close_flow_nodes(self) -> None:
        """会话释放: 停 idle 任务, 取消运行中的 WF, 关闭全部插件节点实例"""
        self._closed = True
        pending_observations = getattr(self, "_scheduler_observations", ())
        if pending_observations:
            # evict/reload 不把平台事件转交给另一个会话实例; 丢弃必须可诊断,
            # 阈值可从档案恢复, 仅存在于事件里的唤醒判定不跨实例保留。
            record_debug("flow_observation", "queue_drop", status="dropped", metadata={
                "session": self.session_id, "reason": "session_close",
                "dropped_messages": len(pending_observations),
            })
        adapter = self._bound_adapter
        observers = getattr(adapter, "_flow_observers", None) if adapter is not None else None
        if observers is not None:
            observers.discard(self.observe_outbound)
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        for task in tuple(self._observer_tasks):
            task.cancel()
        if self._observer_tasks:
            await asyncio.gather(*tuple(self._observer_tasks), return_exceptions=True)
        self._observer_tasks.clear()
        self._settle_task = None
        if self._engine is not None:
            try:
                await self._engine.shutdown()
            except Exception as error:
                logger.warning(f"[流程会话] 引擎关闭异常: {error}")
        await self._instances.close_all()
        from satrap.edictum.simple_session.async_plugins import close_workflow_plugin_hosts
        await close_workflow_plugin_hosts(self)
        owned_clients = list(self._owned_workflow_clients.values())
        self._owned_workflow_clients.clear()
        for client in owned_clients:
            await self._close_model_client(client)

    @staticmethod
    def _runtime_event(event: dict[str, Any], *, persisted: bool) -> dict[str, Any]:
        """持久化触发摘要和内存运行摘要使用同一返回字段结构。"""
        if persisted:
            metadata = dict(event.get("metadata") or {})
            phase = str(event.get("phase") or "")
            status = str(event.get("status") or "")
            recorded_at = float(event.get("recorded_at") or 0.0)
            event_id = str(event.get("event_id") or "")
            request_id = str(event.get("request_id") or "")
            sequence = int(event.get("sequence") or 0)
        else:
            metadata = {key: value for key, value in event.items()
                        if key not in {"at", "kind", "status"}}
            phase = str(event.get("kind") or "")
            status = str(event.get("status") or "")
            recorded_at = float(event.get("at") or 0.0)
            event_id, request_id, sequence = "", "", -1
        return {"event_id": event_id, "request_id": request_id, "sequence": sequence,
                "phase": phase, "status": status, "recorded_at": recorded_at,
                "metadata": metadata}

    def _memory_runtime_events(self) -> list[dict[str, Any]]:
        """内存降级事件与 debug_store 事件同构, 不暴露另一套裸 kind/at 格式。"""
        return [self._runtime_event(event, persisted=False) for event in self._events]

    async def runtime_status(self) -> dict[str, Any]:
        """异步读取流程运行状态; 所有同步 SQLite 访问均离开事件循环"""
        out: dict[str, Any] = {
            "flow_name": self._flow_name(),
            "session_id": self.session_id,
            "scope_key": self._scope_key,
            "history_start": self._history_start,
            "tiles": {},
            "states": {},
            "running_wfs": self._engine.running_workflows() if self._engine is not None else [],
            "events": [],
            "events_source": "debug_store",
            "node_status": self._instances.status(),
            # 只有流程定义配置了 budget 才返回用量; 未配置时为 None, 前端不显示
            "budget": self._budget.usage()
            if self._budget is not None and self._definition is not None and self._definition.budget is not None
            else None,
        }

        def read_events() -> list[Any]:
            from satrap.core.log.debug.capture import debug_store
            store = debug_store()
            return store.recent_flow_triggers(
                self._flow_name(), self._scope_key) if store is not None else []

        try:
            persisted = await asyncio.to_thread(read_events)
            if persisted:
                out["events"] = [self._runtime_event(event, persisted=True) for event in persisted]
            else:
                out["events"] = self._memory_runtime_events()
                out["events_source"] = "memory_fallback"
        except Exception as error:
            logger.warning(f"[流程会话] 读取持久化触发摘要失败: {error}")
            out["events"] = self._memory_runtime_events()
            out["events_source"] = "memory_fallback"
        if self._flow_store is None or self._definition is None:
            return out

        def read_persistent() -> tuple[dict[Any, int], int, dict[str, Any]]:
            positions = self._flow_store.positions_for_scope_key(self._scope_key)
            latest = self._message_store.latest_seq_by_scope_key(
                self._scope_key) if self._message_store else 0
            states = self._flow_store.states_for_scope_key(self._scope_key)
            return positions, latest, states

        positions, latest, out["states"] = await asyncio.to_thread(read_persistent)
        tiles: dict[str, dict[str, Any]] = {}
        for (tile_id, wf_id), committed in positions.items():
            entry = tiles.setdefault(tile_id, {"title": self._title_of(tile_id), "wfs": {}})
            entry["wfs"][wf_id] = {"committed": committed, "backlog": max(0, latest - committed)}
        out["tiles"] = tiles
        return out

    def _title_of(self, node_id: str) -> str:
        """节点显示名"""
        node = self._definition.nodes.get(node_id) if self._definition else None
        return node.title if node is not None else node_id

    @property
    def issues(self) -> list[Any]:
        """静态检查发现的问题列表"""
        return self._issues
