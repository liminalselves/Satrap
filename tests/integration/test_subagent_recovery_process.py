"""通过真实进程退出验证子会话接续、未知工具状态及后台完成投递"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import asyncio
import json
import os
import subprocess
import sys

import pytest

from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.core.framework.Base.execution.inbox import TurnInputStore
from satrap.core.framework.Base.execution.store import RunStore
from satrap.core.storage.database import delete_session_domain_rows, restore_session_domain, snapshot_session_domain
from satrap.core.type.plugin.compatibility import PluginEnvironment
from satrap.core.type.model import LLMCallResponse
from satrap.core.utils.TCBuilder import AsyncTool
from satrap.edictum.simple_session import AsyncSimpleSession
from satrap.edictum.simple_session.recovery import store_for_session
from satrap.expend.plugins.satrap_coding.tools import get_tools
from satrap.expend.plugins.satrap_coding.tools.job_store import BackgroundJobStore


_SESSION = "restart-test"


class _ProbeTool(AsyncTool):
    """对工作区测试文件追加一行, 用进程退出模拟未保存工具结果"""

    tool_name = "subagent_test_probe"
    """仅用于验收的可计数工具"""
    description = "Append a test marker."
    """对测试模型公布的工具说明"""
    params_dict = {}
    """测试工具不接收参数"""

    root: Path
    """本次 pytest 专用的临时目录"""
    crash: bool
    """在产生副作用后立即退出进程"""

    def __init__(self, root: Path, crash: bool):
        """
        绑定测试副作用计数文件

        参数:
        - root: 测试工作区
        - crash: 是否在完成文件写入后结束进程
        """
        super().__init__()
        self.root, self.crash = root, crash

    async def execute(self) -> str:
        """追加本次工具调用, 根据测试阶段返回或退出"""
        with (self.root / "effects.txt").open("a", encoding="utf-8") as stream:
            stream.write("effect\n")
        if self.crash:
            os._exit(79)
        return "已写入"


class _ProbeModel(AsyncLLM):
    """按任务输入返回固定回复或确定性的工具调用"""

    model = "recovery-fixture"
    """重启前后保持一致的模型身份"""

    def __init__(self, crash_after_tool: bool, hold_message: asyncio.Event | None):
        """
        启动无需真实 API 的测试模型

        参数:
        - crash_after_tool: 收到已提交工具结果时结束进程
        - hold_message: 有值时首条请求等待外部投递消息
        """
        self.crash_after_tool = crash_after_tool
        """是否模拟模型调用前进程退出"""
        self.hold_message = hold_message
        """让首轮模型请求在队列消息写入前保持冻结"""

    async def call(self, messages: list[dict[str, Any]], **options: Any) -> LLMCallResponse:
        """
        生成验收所需的固定模型回复

        参数:
        - messages: 子会话历史与当前输入
        - options: 模型请求参数

        返回:
        - 固定答复或只产生本地测试副作用的工具请求
        """
        contents = [message.get("content") for message in messages if message["role"] in {"user", "assistant"}]
        if "父轮委派测试" in contents:
            if any(message["role"] == "tool" for message in messages):
                return LLMCallResponse(type="answer", content="父轮完成")
            return LLMCallResponse(type="tools_call", content="", tool_calls=[{
                "name": "subagent", "id": "delegate",
                "arguments": {"task": "显式副作用", "tools": ["subagent_test_probe"]},
            }])
        if "检查补充消息" in contents:
            delivered = sum("只有一份的补充消息" in str(item) for item in contents)
            if self.hold_message is not None:
                self.hold_message.set()
                await asyncio.Event().wait()
            if delivered:
                assert delivered == 1
                return LLMCallResponse(type="answer", content="补充消息仅应用一次")
        if any(isinstance(content, str) and content.endswith("先记住方案甲") for content in contents):
            assert "方案甲已记住" in contents
            return LLMCallResponse(type="answer", content="重启后仍记得方案甲")
        if "记住方案甲" in contents:
            return LLMCallResponse(type="answer", content="方案甲已记住")
        if "显式副作用" in contents:
            if not any(message["role"] == "tool" for message in messages):
                return LLMCallResponse(type="tools_call", content="", tool_calls=[
                    {"name": "subagent_test_probe", "id": "probe", "arguments": {}}
                ])
            if self.crash_after_tool:
                os._exit(79)
        return LLMCallResponse(type="answer", content="子代理任务完成")


async def _worker(root: Path, scenario: str, phase: str) -> None:
    """在单独进程内执行一次提交、重启查询或接续"""
    hold = asyncio.Event() if scenario in {"queued-message", "successor"} and phase == "first" else None
    model = _ProbeModel(crash_after_tool=scenario == "checkpoint" and phase == "first", hold_message=hold)
    session = AsyncSimpleSession(_SESSION, model, db_path=str(root / "session.db"), recoverable=True,
                                 plugin_environment=PluginEnvironment(session_type="chat"))
    await session.initialize()
    tools = {tool.get_tool_name(): tool for tool in get_tools(session, {"workspace_root": str(root)})}
    for tool in tools.values():
        session.add_tool(tool)
    session.add_tool(_ProbeTool(root, scenario == "manual" and phase == "first"))
    manager = session.tools_manager
    receipt = root / "receipt.json"
    if phase == "first" and scenario == "followup":
        result = await manager.execute_tool("subagent", {"task": "记住方案甲"})
        assert result["summary"] == "方案甲已记住", result
        receipt.write_text(json.dumps(result), encoding="utf-8")
        return
    if phase == "first" and scenario in {"manual", "checkpoint"}:
        await manager.execute_tool("subagent", {"task": "显式副作用", "tools": ["subagent_test_probe"]})
        raise AssertionError("测试工具没有触发进程退出")
    if phase == "first" and scenario == "parent-replay":
        original_finish = RunStore.finish_step
        parent_scope = store_for_session(session).scope

        def finish(store, run_id, key, result, **options):
            if store.scope == parent_scope and key.startswith("tool:"):
                os._exit(79)
            original_finish(store, run_id, key, result, **options)

        RunStore.finish_step = finish
        await session.run("父轮委派测试")
        raise AssertionError("父工具检查点未触发进程退出")
    if hold is not None:
        release = asyncio.Event()
        if scenario == "successor":
            async def answer(messages, **options):
                if any("只有一份的补充消息" in str(msg.get("content")) for msg in messages):
                    os._exit(79)   # 已开始处理后继轮次, 尚未提交回答
                if any(msg["role"] == "tool" for msg in messages):
                    hold.set()
                    await release.wait()
                    return LLMCallResponse(type="answer", content="第一轮已完成")
                return LLMCallResponse(type="tools_call", content="", tool_calls=[
                    {"name": "list_dir", "id": "list", "arguments": {}}])
            model.call = answer
        started = await manager.execute_tool("subagent", {"task": "检查补充消息", "background": True, "max_turns": 1})
        await asyncio.wait_for(hold.wait(), 5)
        message = await manager.execute_tool("subagent_control", {"operation": "message", "job_id": started["job_id"],
                                                                  "instructions": "只有一份的补充消息"})
        assert message["message"]["status"] == "queued", message
        receipt.write_text(json.dumps({"job_id": started["job_id"], **message["message"]}), encoding="utf-8")
        if scenario == "successor":
            release.set()
            await manager.execute_tool("subagent_control", {"operation": "wait", "job_id": started["job_id"]})
            raise AssertionError("后继轮次未触发进程退出")
        os._exit(79)
    if phase == "first":
        original = RunStore.commit_messages

        def commit(store, run_id, messages, result):
            original(store, run_id, messages, result)
            if store.scope.startswith(f"{_SESSION}_coding_sub_"):
                os._exit(79)

        RunStore.commit_messages = commit
        result = await manager.execute_tool("subagent", {"task": "后台检查", "background": True})
        assert result["ok"], result
        receipt.write_text(json.dumps(result), encoding="utf-8")
        await manager.execute_tool("subagent_control", {"operation": "wait", "job_id": result["job_id"]})
        raise AssertionError("完成检查点后未触发进程退出")

    agents = await manager.execute_tool("subagent_control", {"operation": "list", "scope": "agents"})
    agent = agents["agents"][0]
    identity = {"agent_id": agent["agent_id"], "run_id": agent["run_id"]}
    if scenario == "followup":
        old = json.loads(receipt.read_text(encoding="utf-8"))
        assert old["agent_id"] == agent["agent_id"]
        later = await manager.execute_tool("subagent_control", {
            "operation": "message", "agent_id": agent["agent_id"], "instructions": "先记住方案甲",
        })
        assert later["agent_id"] == old["agent_id"] and later["run_id"] != old["run_id"], later
        assert later["summary"] == "重启后仍记得方案甲", later
    elif scenario == "manual":
        assert agent["status"] == "needs_attention", agent
        blocked = await manager.execute_tool("subagent_control", {"operation": "resume", **identity})
        assert blocked["status"] == "needs_attention"
        assert (root / "effects.txt").read_text(encoding="utf-8").count("effect") == 1
        tools["subagent_control"].authorize_uncertain_step(**identity, step_id=agent["step_id"])
        completed = await manager.execute_tool("subagent_control", {"operation": "resume", **identity})
        assert completed["status"] == "completed" and completed["run_id"] == identity["run_id"], completed
        assert (root / "effects.txt").read_text(encoding="utf-8").count("effect") == 2
    elif scenario == "checkpoint":
        assert agent["status"] == "interrupted", agent
        model.model = "changed-model"
        conflict = await manager.execute_tool("subagent_control", {"operation": "resume", **identity})
        assert conflict["error_type"] == "configuration_changed", conflict
        model.model = _ProbeModel.model
        status = await manager.execute_tool("subagent_control", {"operation": "status", **identity})
        assert status["status"] == "interrupted", status
        requests = [{"operation": "resume", **identity}] * 2
        completed = await asyncio.gather(*(manager.execute_tool("subagent_control", request) for request in requests))
        assert any(result["status"] == "completed" and result["run_id"] == identity["run_id"] for result in completed)
        assert (root / "effects.txt").read_text(encoding="utf-8").count("effect") == 1
    elif scenario == "parent-replay":
        assert agent["status"] == "completed", agent
        parent_run = store_for_session(session).list()[0]["id"]
        assert await session.resume_run(parent_run) == "父轮完成"
        assert (root / "effects.txt").read_text(encoding="utf-8").count("effect") == 1
        current = await manager.execute_tool("subagent_control", {"operation": "list", "scope": "agents"})
        assert [item["agent_id"] for item in current["agents"]] == [agent["agent_id"]]
    elif scenario in {"queued-message", "successor"}:
        old = json.loads(receipt.read_text(encoding="utf-8"))
        assert agent["status"] == "interrupted", agent
        if scenario == "successor":
            job = await manager.execute_tool("subagent_control", {"operation": "status", "job_id": old["job_id"]})
            assert job["status"] == "interrupted" and job["results"][0]["run_id"] == agent["run_id"], job
            notice = TurnInputStore(store_for_session(session)).next_background()
            assert notice is not None and json.loads(notice.text)["status"] == "interrupted"
            assert "第一轮已完成" not in notice.text
        resumed = await manager.execute_tool("subagent_control", {"operation": "resume", **identity})
        assert resumed["job_id"] == old["job_id"], resumed
        done = await manager.execute_tool("subagent_control", {"operation": "wait", "job_id": old["job_id"]})
        assert done["results"][0]["summary"] == "补充消息仅应用一次", done
        final = await manager.execute_tool("subagent_control", {"operation": "status", **identity})
        assert final["messages"] == [{"message_id": old["message_id"], "status": "applied"}]
    else:
        old = json.loads(receipt.read_text(encoding="utf-8"))
        finished = await manager.execute_tool("subagent_control", {"operation": "status", "job_id": old["job_id"]})
        assert finished["status"] == "completed", finished
        assert finished["results"][0]["summary"] == "子代理任务完成"
        jobs = BackgroundJobStore(store_for_session(session), wake_chat=True, subagent_scope=_SESSION)
        assert jobs.get("subagent", None, old["job_id"])["status"] == "completed"
        notice = jobs.inbox.next_background()
        assert notice is not None and notice.id == f"job:subagent:{old['job_id']}:1"
        assert "子代理任务完成" in notice.text
        with jobs.store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM agent_turn_inputs WHERE scope=?", (jobs.store.scope,)).fetchone()[0] == 1


@pytest.mark.integration
@pytest.mark.parametrize("scenario", ["followup", "manual", "checkpoint", "background", "queued-message", "successor", "parent-replay"])
def test_subagent_recovery_across_processes(tmp_path: Path, scenario: str):
    """从全新进程接续子会话并验证副作用边界与会话归档"""
    script = "import asyncio,runpy,sys; from pathlib import Path; worker=runpy.run_path(sys.argv[1])['_worker']; asyncio.run(worker(Path(sys.argv[2]),sys.argv[3],sys.argv[4]))"
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "SATRAP_DATA_ROOT": str(tmp_path / "data")}
    for phase in ("first", "restart"):
        result = subprocess.run([sys.executable, "-c", script, __file__, str(tmp_path), scenario, phase],
                                env=env, timeout=45, capture_output=True, encoding="utf-8")
        assert result.returncode == (79 if phase == "first" and scenario != "followup" else 0), result.stderr
    db = tmp_path / "session.db"
    records = snapshot_session_domain(db, _SESSION)
    assert len(records["coding_subagents"]) == 1
    assert any(row["scope"].startswith(f"{_SESSION}_coding_sub_") for row in records["agent_runs"])
    delete_session_domain_rows(db, _SESSION)
    assert not snapshot_session_domain(db, _SESSION).get("coding_subagents")
    restore_session_domain(db, _SESSION, records)
    restored = snapshot_session_domain(db, _SESSION)
    assert restored["coding_subagents"][0]["id"] == records["coding_subagents"][0]["id"]
    assert len(restored["agent_steps"]) == len(records["agent_steps"])
