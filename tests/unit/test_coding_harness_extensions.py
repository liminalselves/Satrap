"""验证工作树、持久后台作业和只读代码导航的集成边界"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import subprocess
import sys

import pytest

from satrap.core.framework.Base.execution.inbox import TurnInputStore
from satrap.core.framework.Base.execution.store import RunStore
from satrap.core.plugin_interop.environment import (
    EnvironmentSnapshot, acquire_worktree_lease, bind_environment, bind_task_worktree,
    environment_snapshot,
)
from satrap.core.type.plugin.background import BackgroundJobNotice
from satrap.core.type.model import LLMCallResponse
from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.display.service import ChatService
from satrap.display.worktrees import WorktreeStore
from satrap.edictum.simple_session import AsyncSimpleSession
from satrap.expend.plugins.satrap_coding.state import get_plugin_state
from satrap.expend.plugins.satrap_coding.tools import get_tools, job_store
from satrap.expend.plugins.satrap_coding.tools.code_nav import AsyncCodeNavTool, CodeNavTool
from satrap.expend.plugins.satrap_coding.tools.git_read import git_executable
from satrap.expend.plugins.satrap_coding.tools.lsp_transport import LanguageServers, parse_server_command
from satrap.expend.plugins.satrap_coding.tools.shell_jobs import ShellJobs
from satrap.expend.plugins.satrap_coding.tools.subagent_jobs import SubagentJobs


async def test_chat_subagent_controls_rebind_worktree_without_switching_parent(tmp_path):
    """跨轮恢复和追问绑定原工作树, 原目录释放后保留已完成状态"""
    git = git_executable()
    if git is None:
        pytest.skip("需要本机 Git")
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "file.txt").write_text("base", encoding="utf-8")
    for args in (("init", "-q"), ("add", "file.txt"),
                 ("-c", "user.email=fixture@example.test", "-c", "user.name=Fixture", "commit", "-qm", "fixture")):
        subprocess.run((git, "-C", str(repository), *args), check=True, capture_output=True)

    class Model(AsyncLLM):
        """用模型调用观察子会话工作树, 首轮人工构造可恢复失败"""

        model = "worktree-probe"

        def __init__(self):
            self.roots = []
            self.fail = True
            self.waiting = asyncio.Event()
            self.release = asyncio.Event()

        async def call(self, messages, **kwargs):
            self.roots.append(environment_snapshot(session).workspace_root)
            if self.fail:
                self.fail = False
                raise RuntimeError("测试模型临时失败")
            if any(row.get("content") == "等待父请求" for row in messages):
                self.waiting.set()
                await self.release.wait()
            return LLMCallResponse("message", "完成")

    session_root = tmp_path / "session"
    model = Model()
    session = AsyncSimpleSession("cross-turn", model, db_path=str(tmp_path / "chat.db"))
    await session.initialize()
    bind_environment(session, EnvironmentSnapshot(workspace_root=repository, session_root=session_root, project="fixture"))
    store = WorktreeStore(session_root / "cache" / "worktrees", tmp_path / "worktrees")
    record = store.create(repository)
    _, workspace = store.load(record.worktree_id, repository)
    service = object.__new__(ChatService)
    service._worktree_store = lambda _: (store, repository)
    conv = SimpleNamespace(session=session)
    session.bind_subagent_workspace = lambda worktree_id, root: service._bind_subagent_workspace(conv, worktree_id, root)
    for tool in get_tools(session):
        session.add_tool(tool)
    manager = session.tools_manager
    tool_events = []
    manager.tool_call_end = tool_events.append
    _, listing = await manager.execute_tool_call({"id": "missing", "name": "list_dir",
                                                  "arguments": {"path": "absent"}})
    assert listing["ok"] is False and listing["error_type"] == "not_found"
    assert tool_events[-1]["success"] is False

    async def control(operation, **kwargs):
        return await manager.execute_tool("subagent_control", {"operation": operation, **kwargs})

    with bind_task_worktree(session, repository, workspace, record.worktree_id):
        failed = await manager.execute_tool("subagent", {"task": "恢复失败轮次", "role": "explore"})
        job = await manager.execute_tool("subagent", {"task": "等待父请求", "background": True})
    try:
        assert failed["status"] == "failed"
        await asyncio.wait_for(model.waiting.wait(), 5)
        queued = await control("message", job_id=job["job_id"], instructions="跨轮排队")
        assert queued["message"]["status"] == "queued"
        model.release.set()
        await control("wait", job_id=job["job_id"])
        cancelled = await control("cancel", job_id=job["job_id"])
        assert (cancelled["status"], cancelled["cancel_requested"], cancelled["reason"]) == ("completed", False, "already_terminal")
        identity = {"agent_id": failed["agent_id"], "run_id": failed["run_id"]}
        resumed = await control("resume", **identity)
        assert resumed["status"] == "completed" and resumed["run_id"] == failed["run_id"]
        later = await control("message", agent_id=failed["agent_id"], instructions="继续")
        assert later["status"] == "completed" and later["run_id"] != failed["run_id"]
        assert set(model.roots) == {workspace}
        assert environment_snapshot(session).workspace_root == repository
        store.release(record.worktree_id, repository)
        assert (await control("resume", agent_id=failed["agent_id"], run_id=later["run_id"]))["status"] == "completed"
        denied = await control("message", agent_id=failed["agent_id"], instructions="无法接续")
        assert denied["error_type"] == "workspace_unavailable"
        assert (await control("status", agent_id=failed["agent_id"]))["run_id"] == later["run_id"]
    finally:
        model.release.set()
        state = get_plugin_state(session)
        state["subagent_jobs"].close()
        await state["subagent_jobs"].drain()


def test_managed_worktree_isolates_uncommitted_files_and_rechecks_ownership(tmp_path):
    """两个任务从同一提交隔离写入, 只回收无活引用的干净工作树"""
    git = git_executable()
    if git is None:
        pytest.skip("需要本机 Git")
    repository = tmp_path / "repository"
    repository.mkdir()

    def run(*args):
        """用测试仓库执行固定的 Git 初始化操作"""
        subprocess.run([git, "-C", str(repository), *args], check=True, capture_output=True)

    run("init", "--quiet")
    file = repository / "source.txt"
    file.write_bytes(b"base\n")
    run("add", "source.txt")
    run("-c", "user.email=unit@example.test", "-c", "user.name=Unit", "commit", "-qm", "base")
    file.write_bytes(b"user\n")

    session_root = tmp_path / "session"
    managed = tmp_path / "managed"
    directory = session_root / "cache" / "worktrees"
    store = WorktreeStore(directory, managed)
    first = store.create(repository)
    second = store.create(repository, first.base_commit)
    _, first_path = WorktreeStore(directory, managed).load(first.worktree_id, repository)
    _, second_path = store.load(second.worktree_id, repository)
    assert first_path != second_path
    assert (first_path / "source.txt").read_bytes() == b"base\n"
    assert (second_path / "source.txt").read_bytes() == b"base\n"

    session = SimpleNamespace()
    bind_environment(session, EnvironmentSnapshot(workspace_root=repository, session_root=session_root))
    with bind_task_worktree(session, repository, first_path, first.worktree_id):
        assert environment_snapshot(session).workspace_root == first_path
        lease = acquire_worktree_lease()
        assert lease is not None
        with lease, pytest.raises(TimeoutError):
            store.release(first.worktree_id, repository)
    assert environment_snapshot(session).workspace_root == repository

    (first_path / "source.txt").write_bytes(b"task\n")
    (first_path / "new.txt").write_bytes(b"new-file\n")
    diff = store.diff(first.worktree_id, repository)
    assert "+task" in diff["patch"] and "+new-file" in diff["patch"] and diff["untracked"] == ["new.txt"]
    assert file.read_bytes() == b"user\n" and (second_path / "source.txt").read_bytes() == b"base\n"
    with pytest.raises(ValueError, match="有修改"):
        store.release(first.worktree_id, repository)
    with pytest.raises(ValueError, match="找不到"):
        WorktreeStore(tmp_path / "different", managed).load(first.worktree_id, repository)
    store.release(second.worktree_id, repository)
    assert not second_path.exists()


@pytest.mark.asyncio
async def test_background_jobs_resume_queries_without_restarting_execution(tmp_path, monkeypatch):
    """已完成结果、部分子任务与待唤醒通知在新宿主进程中各保留一次"""
    run_store = RunStore(tmp_path / "chat.db", "main")
    previous = job_store.BackgroundJobStore(run_store, wake_chat=True)
    notice = BackgroundJobNotice("old-shell", 1, "shell", "completed", "完整结果")
    previous.save("shell", None, {"ok": True, "job_id": "old-shell", "status": "completed", "stdout": "done"}, notice=notice)
    previous.save("shell", None, {"ok": True, "job_id": "old-shell", "status": "completed", "stdout": "done"}, notice=notice)
    previous.save("subagent", None, {
        "ok": True, "job_id": "old-subagent", "status": "running",
        "results": [{"index": 1, "status": "completed", "summary": "已完成一项"}, {"index": 2, "status": "running"}],
    })
    monkeypatch.setattr(job_store, "_BOOT", "2" * 32)
    observer = job_store.BackgroundJobStore(run_store, wake_chat=True)
    assert observer.get("subagent", None, "old-subagent")["status"] == "running"
    observer.close()
    previous.close()
    reopened = job_store.BackgroundJobStore(run_store, wake_chat=True)
    commands = ShellJobs(lambda _: None, store=reopened)
    agents = SubagentJobs(store=reopened)
    assert (await commands.control("output", "old-shell", 1))["stdout"] == "done"
    assert (await commands.control("list", "", 1))["jobs"][0]["status"] == "completed"
    result = await agents.control("status", "old-subagent", None, 1, "")
    assert result["status"] == "interrupted"
    assert result["results"][0]["summary"] == "已完成一项"
    assert result["results"][1]["status"] == "interrupted"
    with pytest.raises(ValueError, match="没有可接续"):
        await agents.control("message", "old-subagent", 2, 1, "继续")
    inputs = TurnInputStore(run_store).pending(1, 0)
    assert [item.id for item in inputs] == ["job:shell:old-shell:1", "job:subagent:old-subagent:1"]
    assert job_store.BackgroundJobStore(RunStore(tmp_path / "chat.db", "other"), wake_chat=True).recent("shell", None) == []
    reopened.close()


@pytest.mark.asyncio
async def test_shell_job_persists_real_output_and_freezes_worktree_notification(tmp_path):
    """使用真实后台进程验证终态与指定工作树的输入一起落库"""
    root = tmp_path / "workspace"
    root.mkdir()
    run_store = RunStore(tmp_path / "chat.db", "main")
    store = job_store.BackgroundJobStore(run_store, wake_chat=True)
    notices = []
    jobs = ShellJobs(notices.append, store=store)
    session = SimpleNamespace()
    source = tmp_path
    bind_environment(session, EnvironmentSnapshot(workspace_root=source, session_root=tmp_path / "session"))
    try:
        with bind_task_worktree(session, source, root, "5" * 32):
            running = await jobs.start([sys.executable, "-c", "print('后台输出')"], root, 10, frozenset(), lambda: None)
            completed = await jobs.control("wait", running["job_id"], 10)
            assert completed["status"] == "completed" and "后台输出" in completed["stdout"]
            assert TurnInputStore(run_store).pending(1, 0)[0].id == notices[0].input_id
        assert TurnInputStore(run_store).pending(1, 0) == []
        reopened = ShellJobs(notices.append, store=store)
        assert "后台输出" in (await reopened.control("output", running["job_id"], 1))["stdout"]
        assert len(notices) == 1
    finally:
        jobs.close()
        await jobs.drain()
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_code_nav_lsp_wire_encoding_workspace_limits_and_symbols(tmp_path, asynchronous):
    """真实启动 JSON-RPC 子进程, 复用文档并转换 UTF-16 列号"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source.py"
    source.write_text("汉😀x\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("outside", encoding="utf-8")
    fixture = tmp_path / "lsp.py"
    fixture.write_text(r"""
import json, re, sys

reader, writer = sys.stdin.buffer, sys.stdout.buffer
docs = {}
while header := reader.readline():
    length = int(header.split(b':', 1)[1])
    reader.readline()
    message = json.loads(reader.read(length))
    method, params = message['method'], message['params']
    if method == 'initialize':
        result = {'capabilities': {'positionEncoding': 'utf-16'}}
    elif method == 'textDocument/didOpen':
        doc = params['textDocument']
        docs[doc['uri']] = doc['version']
        continue
    elif method == 'textDocument/didChange':
        doc = params['textDocument']
        assert doc['version'] == docs[doc['uri']] + 1
        docs[doc['uri']] = doc['version']
        continue
    elif method in ('textDocument/definition', 'textDocument/references', 'textDocument/documentSymbol'):
        uri = params['textDocument']['uri']
        assert uri in docs
        if 'position' in params:
            assert params['position']['character'] == 3
        span = {'start': {'line': 0, 'character': 3}, 'end': {'line': 0, 'character': 4}}
        encoded_uri = re.sub(r'^(file:///[A-Za-z]):', r'\1%3A', uri)
        result = [{'uri': encoded_uri, 'range': span}, {'uri': sys.argv[1], 'range': span}]
        if method.endswith('documentSymbol'):
            result = [{'name': 'x', 'kind': 13, 'range': span, 'selectionRange': span}]
    else:
        continue
    payload = json.dumps({'jsonrpc':'2.0','id':message['id'],'result':result}).encode()
    writer.write(f'Content-Length: {len(payload)}\r\n\r\n'.encode() + payload)
    writer.flush()
""", encoding="utf-8")
    command = parse_server_command(json.dumps([sys.executable, str(fixture), outside.as_uri()]))
    pool = LanguageServers()
    tool = (AsyncCodeNavTool if asynchronous else CodeNavTool)(pool, {"python": command})
    tool.workspace_root = workspace
    try:
        async def query(operation):
            """通过实际工具入口查询指定导航操作"""
            result = tool.execute(operation, "source.py", column=3)
            return await result if asynchronous else result

        definition = await query("definition")
        assert definition["ok"], definition
        assert definition["locations"] == [{"path": "source.py", "line": 1, "column": 3, "end_line": 1, "end_column": 4}]
        source.write_text("汉😀x\n# 变更", encoding="utf-8")
        references = await query("references")
        assert references["document_sha256"] != definition["document_sha256"]
        symbols = await query("document_symbols")
        assert symbols["locations"][0]["name"] == "x"
    finally:
        pool.close()
