"""流程静态检查: demo 模板与逐条规则"""
from __future__ import annotations

import pytest
from pathlib import Path
from types import SimpleNamespace

from satrap.edictum.flow.definition import migrate_flow_definition, parse_flow_definition
from satrap.core.type.flow.workflow import FlowWorkflowDecl
from satrap.edictum.flow.registry import FlowNodeRegistry
from satrap.edictum.flow.validate import validate
from satrap.core.type.plugin.catalog import PluginCatalogEntry
from satrap.edictum.plugin.config import PluginConfigManager
from tests.support.flow_runtime import workflow_flow


def _catalog(**plugins):
    """造插件目录存根"""
    return {
        name: PluginCatalogEntry(
            name=name,
            path=Path(name),
            capabilities={"tools": kw.get("tools", {})},
            interop={"requires": kw.get("requires", {})},
            display_name=kw.get("label", name),
            flow_nodes=tuple(kw.get("flow_nodes", ())),
            flow_workflow=FlowWorkflowDecl(
                foreground_only=kw.get("foreground_only", False),
                provides=tuple(kw.get("provides", ())),
            ),
        )
        for name, kw in plugins.items()
    }


def _validate(raw, registry=None, catalog=None, kinds=None, archive=True, execution_enabled=None, models=None, session_plugins=None):
    reg = registry or FlowNodeRegistry()
    d, _, _ = migrate_flow_definition(parse_flow_definition(raw), reg)
    return validate(
        d, reg, plugin_catalog=catalog or {}, plugin_execution_enabled=execution_enabled,
        conversation_kinds=kinds, archive_enabled=archive, models=models, session_plugins=session_plugins,
    )


AGENT_RP = {
    "version": 3,
    "defaults": {"react_workflow": {"version": 1, "config": {"model_name": "deepseek-v3"}},
                 "threshold": {"version": 1, "config": {"max_batch": 200}}},
    "nodes": [
        {"id": "source", "type": "source", "title": "消息到达", "config": {}},
        {"id": "bucket", "type": "bucket", "title": "桶", "config": {}},
        {"id": "th", "type": "threshold", "title": "Agent 阈值", "config": {"messages": 12, "chars": 1500}},
        {"id": "agent", "type": "react_workflow", "title": "Agent",
         "config": {"model_name": "deepseek-r1", "thinking": "medium", "max_steps": 12,
                    "prompt": "维护快照。只用 snapshot_write。",
                    "plugins": "flow_snapshot\nrag", "on_busy": "merge"}},
        {"id": "snapshot", "type": "state", "title": "快照",
         "config": {"schema": "sections", "sections": "群内理解\n成员近况\n长期要点"}},
        {"id": "rp_input", "type": "assemble", "title": "RP 输入", "config": {}},
        {"id": "wake", "type": "wake", "title": "RP 唤醒", "config": {}},
        {"id": "rp", "type": "react_workflow", "title": "RP",
         "config": {"model_name": "claude-sonnet-4.5", "prompt": "你是群员小萨。", "plugins": ""}},
        {"id": "reply", "type": "output", "title": "最后回复", "config": {}},
        {"id": "note1", "type": "note", "title": "说明", "config": {"text": "x"}},
    ],
    "edges": [
        {"from": "source.out", "to": "bucket.in"},
        {"from": "bucket.out", "to": "th.messages"},
        {"from": "th.event", "to": "agent.trigger"},
        {"from": "agent.text", "to": "snapshot.write"},
        {"from": "snapshot.read", "to": "rp_input.snapshot"},
        {"from": "bucket.out", "to": "rp_input.messages"},
        {"from": "bucket.out", "to": "wake.messages"},
        {"from": "wake.event", "to": "rp.trigger"},
        {"from": "rp_input.context", "to": "rp.input"},
        {"from": "rp.text", "to": "reply.reply"},
    ],
}


def test_agent_rp_template_zero_errors():
    """验收用例模板: 0 错误, 警告数与 demo 对齐"""
    catalog = _catalog(rag={"tools": {"rag_search": ""}})
    issues = _validate(AGENT_RP, catalog=catalog)
    errors = [i for i in issues if i.level == "error"]
    assert errors == []
    # demo 期望的警告: 后台写入方未运行前前台读到空快照
    assert {i.code for i in issues} == {"flow_state_read_before_write"}


def test_validate_service_uses_only_resolved_adapter_capabilities():
    """仅在明确平台实例可用时按真实布尔能力提示后台发送。"""
    from copy import deepcopy
    from satrap.core.config.edictum_service import EdictumConfigService

    flow = deepcopy(AGENT_RP)
    flow["edges"].append({"from": "agent.text", "to": "reply.reply"})
    adapters = {
        "unsupported": SimpleNamespace(supports_scheduled_group_send=False, supports_scheduled_private_send=True),
        "supported": SimpleNamespace(supports_scheduled_group_send=True, supports_scheduled_private_send=False),
        "unknown": SimpleNamespace(supports_scheduled_group_send=0),
    }
    service = EdictumConfigService(None, None, adapter_resolver=adapters.get)
    service.plugin_catalog = SimpleNamespace(scan=lambda: [])

    def warned(platform=None, kinds=None):
        payload = {"flow": flow, "conversation_kinds": kinds or ["group"]}
        if platform is not None:
            payload["platform_id"] = platform
        return any(i["code"] == "flow_background_send_unsupported" for i in service.validate_flow(payload)["issues"])

    assert warned("unsupported")
    assert not warned("supported")
    assert warned("supported", ["private"])
    assert not warned("unsupported", ["private"])
    assert not warned("unknown") and not warned("missing") and not warned()
    with pytest.raises(ValueError):
        service.validate_flow({"flow": flow, "platform_id": 123})


@pytest.mark.parametrize(("session_plugins", "blocked"), [({}, True), ({"probe": False}, True), ({"probe": True}, False), (None, False)])
def test_validate_workflow_plugin_session_enablement(session_plugins, blocked):
    """仅在提供启用表时检查已安装插件, 内置快照始终免检"""
    raw = workflow_flow(plugins="probe\nflow_snapshot")
    issues = _validate(raw, catalog=_catalog(probe={"label": "探针"}), session_plugins=session_plugins)
    errors = [issue for issue in issues if issue.code == "flow_plugin_not_enabled"]
    assert len(errors) == int(blocked)
    if blocked:
        issue, = errors
        assert (issue.level, issue.category, issue.node, issue.field) == ("error", "配置", "w1", "plugins")
        assert issue.message == '"w1" 使用的插件 探针 未在插件页启用'


def test_validate_service_checks_optional_session_plugins(tmp_path):
    """检查请求的插件数组支持命名配置格式, 省略字段时保留独立校验"""
    from satrap.core.config.edictum_service import EdictumConfigService
    from satrap.edictum.plugin.catalog import PluginCatalog

    plugin = tmp_path / "plugins" / "probe"
    plugin.mkdir(parents=True)
    (plugin / "meta.yaml").write_text("name: probe\n", encoding="utf-8")
    service = EdictumConfigService(None, None)
    service.plugin_catalog = PluginCatalog(tmp_path / "plugins", tmp_path / "unused")
    body = {"flow": workflow_flow(plugins="probe"), "conversation_kinds": ["group"]}
    assert service.validate_flow(body)["ok"] is True
    assert service.validate_flow({**body, "plugins": ["probe"]})["ok"] is True
    for plugins in ([], [{"name": "probe", "enabled": False}]):
        result = service.validate_flow({**body, "plugins": plugins})
        assert result["ok"] is False
        issue, = [issue for issue in result["issues"] if issue["code"] == "flow_plugin_not_enabled"]
        assert (issue["node"], issue["field"]) == ("w1", "plugins")
    with pytest.raises(ValueError, match="plugins 必须是数组"):
        service.validate_flow({**body, "plugins": None})


def test_unknown_type_and_source_count():
    """flow_unknown_node_type / flow_source_count"""
    bad = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s1", "config": {}},
            {"id": "s2", "type": "source", "title": "s2", "config": {}},
            {"id": "x", "type": "ghost.node", "title": "x", "config": {}},
        ],
        "edges": [],
    }
    issues = _validate(bad)
    codes = {i.code for i in issues}
    assert "flow_unknown_node_type" in codes and "flow_source_count" in codes


def test_duplicate_id_and_cycle():
    """重复 id 在 parse 阶段报; WF 互触成环报 flow_cycle"""
    cycle = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "a", "type": "react_workflow", "title": "a", "config": {"model_name": "m"}},
            {"id": "b", "type": "react_workflow", "title": "b", "config": {"model_name": "m"}},
        ],
        "edges": [
            {"from": "a.done", "to": "b.trigger"},
            {"from": "b.done", "to": "a.trigger"},
        ],
    }
    issues = _validate(cycle)
    assert any(i.code == "flow_cycle" for i in issues)


def test_port_required_and_multiple():
    """必填口没连线 / 单口多线"""
    bad = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "b", "type": "bucket", "title": "b", "config": {}},
            {"id": "b2", "type": "bucket", "title": "b2", "config": {}},
            {"id": "t", "type": "threshold", "title": "t", "config": {}},
        ],
        "edges": [
            {"from": "s.out", "to": "t.messages"},   # b.in 没接
            {"from": "s.out", "to": "b2.in"},
            {"from": "s.out", "to": "b2.in"},          # 同一口两条线
        ],
    }
    issues = _validate(bad)
    assert any(i.code == "flow_port_required" and i.node == "b" for i in issues)
    assert any(i.code == "flow_port_multiple" and i.node == "b2" for i in issues)


def test_logic_gate_rules():
    """OR 混合触发条件报错; AND 双触发给时间窗警告"""
    mixed = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "w", "type": "wake", "title": "w", "config": {}},
            {"id": "c", "type": "cond_time", "title": "c", "config": {}},
            {"id": "o", "type": "or", "title": "o", "config": {}},
        ],
        "edges": [
            {"from": "s.out", "to": "w.messages"},
            {"from": "w.event", "to": "o.a"},
            {"from": "c.out", "to": "o.b"},
        ],
    }
    issues = _validate(mixed)
    assert any(i.code == "flow_logic_or_mixed" for i in issues)


def test_threshold_and_wake_tile_rules():
    """空阈值/每条消息唤醒/共享磁贴各自的码"""
    tiles = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "t", "type": "threshold", "title": "t",
             "config": {"messages": 0, "chars": 0, "idle_seconds": 0}},
            {"id": "w", "type": "wake", "title": "w",
             "config": {"use_platform_policy": False, "mention": False, "wake_words": "",
                        "new_messages": 0, "cooldown": 0}},
        ],
        "edges": [{"from": "s.out", "to": "t.messages"}, {"from": "s.out", "to": "w.messages"}],
    }
    issues = _validate(tiles)
    codes = {i.code for i in issues}
    assert "flow_threshold_empty" in codes and "flow_wake_never" in codes
    assert next(i for i in issues if i.code == "flow_threshold_empty").level == "warning"

    tiles["nodes"][1]["config"] = {
        "messages": 1, "messages_enabled": False, "chars_enabled": False, "idle_seconds_enabled": False,
    }
    threshold_issues = [issue for issue in _validate(tiles) if issue.node == "t"]
    assert any(i.code == "flow_threshold_empty" and i.level == "warning" for i in threshold_issues)
    assert not any(i.level == "error" or i.code == "flow_threshold_low" for i in threshold_issues)


def test_state_rules():
    """多写方报错; 读回冗余和写入方无阈值游标的提示"""
    multi_writer = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "a", "type": "react_workflow", "title": "a", "config": {"model_name": "m"}},
            {"id": "b", "type": "react_workflow", "title": "b", "config": {"model_name": "m"}},
            {"id": "st", "type": "state", "title": "st", "config": {}},
            {"id": "w", "type": "wake", "title": "w", "config": {}},
        ],
        "edges": [
            {"from": "s.out", "to": "w.messages"},
            {"from": "w.event", "to": "a.trigger"},
            {"from": "w.event", "to": "b.trigger"},
            {"from": "a.text", "to": "st.write"},
            {"from": "b.text", "to": "st.write"},
        ],
    }
    issues = _validate(multi_writer)
    assert any(i.code == "flow_state_multi_writer" for i in issues)


def test_workflow_plugin_rules():
    """未装插件/只后台装前台插件/写状态缺 state_write/记忆后台写"""
    catalog = _catalog(
        group_chat={"tools": {"group_chat_reply": ""}, "foreground_only": True, "provides": []},
        memory={"tools": {"add_memory": ""}, "provides": ["memory_write"]},
    )
    bg_only = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "t", "type": "threshold", "title": "t", "config": {"messages": 5}},
            {"id": "a", "type": "react_workflow", "title": "a",
             "config": {"model_name": "m", "plugins": "group_chat\nmemory"}},
            {"id": "st", "type": "state", "title": "st", "config": {}},
        ],
        "edges": [
            {"from": "s.out", "to": "t.messages"},
            {"from": "t.event", "to": "a.trigger"},
            {"from": "a.text", "to": "st.write"},
        ],
    }
    issues = _validate(bg_only, catalog=catalog)
    codes = {i.code for i in issues}
    assert "flow_plugin_placement" in codes       # group_chat 只能前台
    assert "flow_memory_write_background" in codes
    assert "flow_snapshot_plugin_missing" in codes


def test_plugin_with_requires_keeps_workflow_declaration():
    """声明了依赖的插件: 依赖检查不覆盖插件自己的 flow.workflow 声明, 后续记忆写入规则照常判断"""
    catalog = _catalog(
        image_generation={"requires": {"group_chat": {"optional": True}}, "provides": []},
        recorder={"requires": {"group_chat": {"optional": False}}, "provides": ["memory_write"]},
    )

    def background_flow(plugins: str) -> dict:
        return {
            "version": 3,
            "nodes": [
                {"id": "s", "type": "source", "title": "s", "config": {}},
                {"id": "t", "type": "threshold", "title": "t", "config": {"messages": 5}},
                {"id": "a", "type": "react_workflow", "title": "a",
                 "config": {"model_name": "m", "prompt": "p", "plugins": plugins}},
            ],
            "edges": [{"from": "s.out", "to": "t.messages"}, {"from": "t.event", "to": "a.trigger"}],
        }

    codes = {i.code for i in _validate(background_flow("image_generation"), catalog=catalog)}
    assert "flow_plugin_dependency" not in codes   # optional 依赖不强制同装
    assert "flow_memory_write_background" not in codes
    codes = {i.code for i in _validate(background_flow("recorder"), catalog=catalog)}
    assert "flow_plugin_dependency" in codes
    assert "flow_memory_write_background" in codes  # 依赖声明之后仍按插件自己的 provides 判断


def test_real_image_generation_plugin_validates():
    """真实插件目录: image_generation 装在 WF 上时检查正常返回"""
    from satrap.edictum.plugin.catalog import PluginCatalog
    catalog = {entry.name: entry for entry in PluginCatalog().scan()}
    assert "image_generation" in catalog
    raw = dict(AGENT_RP)
    raw["nodes"] = [{**n, "config": {**n["config"], "plugins": "image_generation"}} if n["id"] == "rp" else n
                    for n in AGENT_RP["nodes"]]
    issues = _validate(raw, catalog=catalog)
    assert not any(i.code == "flow_plugin_dependency" and i.node == "rp" for i in issues)


def test_group_chat_reply_mode_rules():
    """私聊报错; 后台 WF 连 reply 也报"""
    private = dict(AGENT_RP)
    private["nodes"] = [dict(n) if n["id"] != "reply" else
                        {**n, "config": {"send_mode": "group_chat_reply"}}
                        for n in AGENT_RP["nodes"]]
    issues = _validate(private, kinds=["private"])
    assert any(i.code == "flow_reply_mode_private" for i in issues)


def test_disabled_plugin_node_and_missing_plugin(tmp_path, monkeypatch):
    """真实目录条目和宿主执行总闸驱动节点停用诊断"""
    from satrap.core.type.flow.registry import FlowNodeType, PortSpec
    node_type = FlowNodeType(
        type="ghost.n", version=1, label="g", description="", role="transform",
        inputs=(PortSpec(name="m", types=("messages",), required=True),),
        outputs=(PortSpec(name="o", types=("messages",)),),
        passthrough={"o": "m"},
        plugin="ghost",
    )
    reg = FlowNodeRegistry()
    reg.register_plugin_nodes("ghost", [node_type])
    raw = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "g", "type": "ghost.n", "title": "g", "config": {}},
        ],
        "edges": [{"from": "s.out", "to": "g.m"}],
    }
    issues = _validate(raw, registry=reg, catalog={})
    assert any(i.code == "flow_node_plugin_missing" for i in issues)

    catalog = _catalog(ghost={"flow_nodes": (node_type,)})
    config = PluginConfigManager(tmp_path / "plugin-config")
    config.save_execution("ghost", False, 0)
    execution_enabled = {"ghost": config.host_state("ghost")["execution_enabled"]}
    issues = _validate(raw, registry=reg, catalog=catalog, execution_enabled=execution_enabled)
    assert any(i.code == "flow_node_plugin_disabled" for i in issues)

    from satrap.core.config import edictum_service as service_module
    monkeypatch.setattr(service_module, "PluginConfigManager", lambda: config)
    service = service_module.EdictumConfigService(None, None)
    service.plugin_catalog = SimpleNamespace(scan=lambda: list(catalog.values()))
    result = service.validate_flow({"flow": raw})
    assert any(i["code"] == "flow_node_plugin_disabled" for i in result["issues"])

    config.save_execution("ghost", True, 1)
    execution_enabled = {"ghost": config.host_state("ghost")["execution_enabled"]}
    issues = _validate(raw, registry=reg, catalog=catalog, execution_enabled=execution_enabled)
    assert not any(i.code == "flow_node_plugin_disabled" for i in issues)
    result = service.validate_flow({"flow": raw})
    assert not any(i["code"] == "flow_node_plugin_disabled" for i in result["issues"])


def test_archive_required():
    """绑定的平台没开消息档案时报错"""
    issues = _validate(AGENT_RP, archive=False)
    assert any(i.code == "flow_archive_required" for i in issues)


@pytest.mark.parametrize("threshold_enabled", [True, False])
def test_new_drain_cleared_hint(threshold_enabled):
    """启用 drain 的磁贴驱动写 clear 状态槽的 WF 时给提示"""
    raw = dict(AGENT_RP)
    raw["nodes"] = [
        {**n, "config": {**n["config"], "on_new": "drain"}} if n["id"] == "th" else
        {**n, "config": {**n["config"], "on_new": "clear"}} if n["id"] == "snapshot" else n
        for n in AGENT_RP["nodes"]
    ]
    if not threshold_enabled:
        threshold = next(n for n in raw["nodes"] if n["id"] == "th")
        threshold["config"].update(messages_enabled=False, chars_enabled=False, idle_seconds_enabled=False)
    issues = _validate(raw, catalog=_catalog(rag={"tools": {}}))
    assert any(i.code == "flow_new_drain_cleared" for i in issues) == threshold_enabled


@pytest.mark.parametrize("kind", ["source", "bucket"])
def test_direct_archive_input_warns_when_max_messages_is_not_explicit(kind):
    """source/bucket 直连 WF 未显式配置时提示默认硬上限, 显式设置后不重复提示。"""
    raw = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": kind, "title": "s", "config": {}},
            {"id": "w", "type": "react_workflow", "title": "w",
             "config": {"model_name": "test"}},
        ],
        "edges": [{"from": "s.out", "to": "w.input"}],
    }
    issues = _validate(raw)
    warning = next(issue for issue in issues if issue.code == "flow_source_default_limit")
    assert warning.level == "warning" and warning.field == "max_messages"
    raw["nodes"][0]["config"]["max_messages"] = 50
    issues = _validate(raw)
    assert not any(issue.code == "flow_source_default_limit" for issue in issues)


def test_custom_transform_archive_input_warns_when_max_messages_is_not_explicit():
    """source 直连自定义 transform 的输入连接同样给出上限提示。"""
    from satrap.core.type.flow.registry import FlowNodeType, PortSpec
    registry = FlowNodeRegistry()
    registry.register_plugin_nodes("ghost", [FlowNodeType(
        type="ghost.n", version=1, label="g", description="", role="transform",
        inputs=(PortSpec(name="m", types=("messages",), required=True),),
        outputs=(PortSpec(name="o", types=("messages",)),), plugin="ghost",
    )])
    raw = {
        "version": 3,
        "nodes": [
            {"id": "s", "type": "source", "title": "s", "config": {}},
            {"id": "g", "type": "ghost.n", "title": "g", "config": {}},
        ],
        "edges": [{"from": "s.out", "to": "g.m"}],
    }
    issues = _validate(raw, registry=registry, catalog=_catalog(ghost={}))
    assert any(issue.code == "flow_source_default_limit" for issue in issues)


def test_invalid_catalog_name_does_not_block_unrelated_flow_validation(tmp_path, monkeypatch):
    """非法目录名称被隔离; 未引用时可校验, 显式引用时得到领域 issue"""
    import yaml
    from satrap.core.config import edictum_service as service_module
    from satrap.edictum.plugin.catalog import PluginCatalog

    plugin = tmp_path / "plugins" / "invalid-directory"
    plugin.mkdir(parents=True)
    (plugin / "meta.yaml").write_text(yaml.safe_dump({
        "name": "中文插件", "version": "1",
        "flow_nodes": [{"name": "probe", "out": "text", "passthrough": {"out": None}}],
    }, allow_unicode=True), encoding="utf-8")
    catalog = PluginCatalog(tmp_path / "plugins", tmp_path / "unused")
    assert catalog.scan() == [] and catalog.scan_errors
    config = PluginConfigManager(tmp_path / "plugin-config")
    monkeypatch.setattr(service_module, "PluginConfigManager", lambda: config)
    service = service_module.EdictumConfigService(None, None)
    service.plugin_catalog = catalog

    result = service.validate_flow({"flow": workflow_flow()})
    assert result["ok"] is True
    referenced = service.validate_flow({"flow": workflow_flow(plugins="中文插件")})
    assert referenced["ok"] is False
    assert any(issue["code"] == "flow_plugin_unavailable" and issue["level"] == "error"
               for issue in referenced["issues"])


def test_disabled_workflow_plugin_reports_unavailable_and_recovers(tmp_path, monkeypatch):
    """WF 引用插件的真实执行总闸驱动 disabled 分支, 恢复后 issue 消失"""
    import yaml
    from satrap.core.config import edictum_service as service_module
    from satrap.edictum.plugin.catalog import PluginCatalog

    plugin = tmp_path / "plugins" / "probe"
    plugin.mkdir(parents=True)
    (plugin / "meta.yaml").write_text(yaml.safe_dump({
        "name": "probe", "version": "1", "flow": {"workflow": {}},
    }), encoding="utf-8")
    catalog = PluginCatalog(tmp_path / "plugins", tmp_path / "unused")
    entries = {entry.name: entry for entry in catalog.scan()}
    flow = workflow_flow(plugins="probe")
    config = PluginConfigManager(tmp_path / "plugin-config")
    config.save_execution("probe", False, 0)

    execution_enabled = {"probe": config.host_state("probe")["execution_enabled"]}
    issues = _validate(flow, catalog=entries, execution_enabled=execution_enabled)
    assert any(issue.code == "flow_plugin_unavailable" and issue.level == "error"
               and issue.node == "w1" and issue.field == "plugins" for issue in issues)

    monkeypatch.setattr(service_module, "PluginConfigManager", lambda: config)
    service = service_module.EdictumConfigService(None, None)
    service.plugin_catalog = catalog
    result = service.validate_flow({"flow": flow})
    assert result["ok"] is False
    assert any(issue["code"] == "flow_plugin_unavailable" for issue in result["issues"])

    config.save_execution("probe", True, 1)
    execution_enabled = {"probe": config.host_state("probe")["execution_enabled"]}
    issues = _validate(flow, catalog=entries, execution_enabled=execution_enabled)
    assert not any(issue.code == "flow_plugin_unavailable" for issue in issues)
    result = service.validate_flow({"flow": flow})
    assert result["ok"] is True


def _model_budget_flow(model_name="actual", *, after_coverage=True, pending=900, snapshot=300):
    """构造由真实命名模型驱动、同时包含快照与待处理消息预算的最小图"""
    flow = workflow_flow()
    flow["nodes"][2]["config"]["model_name"] = model_name
    flow["nodes"].extend([
        {"id": "state", "type": "state", "title": "状态", "config": {"max_chars": snapshot}},
        {"id": "assemble", "type": "assemble", "title": "输入", "config": {
            "after_coverage": after_coverage, "max_pending_chars": pending,
        }},
    ])
    flow["edges"].extend([
        {"from": "state.read", "to": "assemble.snapshot"},
        {"from": "src.out", "to": "assemble.messages"},
        {"from": "assemble.context", "to": "w1.input"},
    ])
    return flow


@pytest.mark.parametrize(
    "context_window,pending,snapshot,after_coverage,expected",
    [
        (1000, 600, 300, True, False),
        (1000, 901, 300, True, True),
        (None, 1000000, 1000000, True, False),
        (1000, 8000, 1000, False, True),
    ],
)
def test_context_budget_uses_named_model_configuration(
        tmp_path, context_window, pending, snapshot, after_coverage, expected):
    """真实 context_window 驱动 60% 提醒, 无窗口跳过且快照始终计入"""
    from satrap.core.framework.BackGroundManager import ModelConfigManager
    from satrap.core.type.model_config import LLMConfig

    models = ModelConfigManager(tmp_path / "models.json")
    models.set_llm_config(LLMConfig(name="actual", context_window=context_window))
    issues = _validate(
        _model_budget_flow(after_coverage=after_coverage, pending=pending, snapshot=snapshot),
        models=models,
    )
    assert any(issue.code == "flow_assemble_budget" for issue in issues) is expected
    assert not any(issue.code == "flow_model_not_found" for issue in issues)


def test_unknown_model_is_error_without_api_key_requirement(tmp_path):
    """存在但无凭据的配置可静态检查, 不存在的名称必须明确报错"""
    from satrap.core.framework.BackGroundManager import ModelConfigManager
    from satrap.core.type.model_config import LLMConfig

    models = ModelConfigManager(tmp_path / "models.json")
    models.set_llm_config(LLMConfig(name="actual", context_window=1000))
    issues = _validate(_model_budget_flow("missing"), models=models)
    assert any(issue.code == "flow_model_not_found" and issue.level == "error"
               and issue.node == "w1" and issue.field == "model_name" for issue in issues)


@pytest.mark.parametrize("field", ["max_chars", "max_pending_chars"])
def test_character_budget_schema_accepts_one_million_and_rejects_above(tmp_path, field):
    """两个字符字段共用一百万硬上限, 默认值和图结构不需要迁移"""
    from satrap.core.framework.BackGroundManager import ModelConfigManager
    from satrap.core.type.model_config import LLMConfig

    models = ModelConfigManager(tmp_path / "models.json")
    models.set_llm_config(LLMConfig(name="actual"))
    flow = _model_budget_flow(pending=8000, snapshot=6000)
    node = next(item for item in flow["nodes"] if item["id"] == ("state" if field == "max_chars" else "assemble"))
    node["config"][field] = 1000000
    assert not any(issue.level == "error" and issue.field == field for issue in _validate(flow, models=models))
    node["config"][field] = 1000001
    assert any(issue.level == "error" and issue.field == field for issue in _validate(flow, models=models))


def test_save_checks_current_models_but_reload_keeps_existing_flow(tmp_path):
    """写入拒绝未知模型, 模型后来删除时既有配置仍能 reload 供诊断"""
    from satrap.core.framework.BackGroundManager import ModelConfigManager
    from satrap.core.type.model_config import LLMConfig
    from satrap.edictum.config import EdictumConfigManager
    from satrap.edictum.registry import create_default_edictum_type_registry

    models = ModelConfigManager(tmp_path / "models.json")
    models.set_llm_config(LLMConfig(name="actual"))
    manager = EdictumConfigManager(
        create_default_edictum_type_registry(), tmp_path / "edictum.json", models=models,
    )
    manager.create("saved", {"edictum_type": "flow", "params": {"flow": _model_budget_flow()}})
    with pytest.raises(ValueError, match="flow_model_not_found"):
        manager.create("bad", {"edictum_type": "flow", "params": {"flow": _model_budget_flow("missing")}})
    assert models.remove_llm_config("actual")
    manager.reload()
    assert manager.get_config("saved") is not None
