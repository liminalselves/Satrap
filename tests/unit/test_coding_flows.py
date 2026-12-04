"""业务链路场景与集中边界契约"""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from satrap.core.plugin_interop.environment import bind_environment, environment_snapshot
from satrap.core.type.approval import ApprovalRequest, ApprovalResult

from pathlib import Path
from contextlib import closing
import pytest
from typing import Any
from satrap.expend.plugins.satrap_coding.core.command_gate import classify_command
from satrap.expend.plugins.satrap_coding.core.goal_state import GoalState
from satrap.core.approval.policy import PermissionDecision, PermissionEngine, RiskLevel
from satrap.core.memory.store import MemoryStore
import re
import tracemalloc
from typing import Iterator, Callable, cast
from satrap.expend.plugins.satrap_coding.tools import get_tools
from satrap.expend.plugins.satrap_coding import tools as tools_mod
from satrap.core.APICall.LLMCall import AsyncLLM, LLM
from satrap.core.type import LLMCallResponse, LLMCallStreamEvent
from satrap.edictum import AsyncSimpleSession, SimpleSession
from unittest.mock import AsyncMock, Mock, patch
from satrap.expend.plugins.satrap_coding.tools import async_interaction, async_write, sync_interaction, sync_write, write_core
from satrap.core.utils.TCBuilder import AsyncTool, Tool
from satrap.expend.plugins.satrap_coding.tools.file_snapshot import read_file_page
from satrap.expend.plugins.satrap_coding.tools.async_read import AsyncReadFileTool
from satrap.expend.plugins.satrap_coding.tools.sync_read import ReadFileTool
import json
import os
import shutil
import subprocess

def _read_version(page: str) -> str:
    """提取 read_file 首页首行的真实版本号"""
    token = re.search(r"read_version=([a-f0-9]+)\)$", page.split("\n", 1)[0])
    assert token is not None, page
    return token[1]


def test_coding_contract_and_validation_preserve_behavior():
    from satrap.core.approval import ApprovalRequest as PublicApprovalRequest
    from satrap.expend.plugins.satrap_coding.tools.validation import require_bound_session

    assert PublicApprovalRequest is ApprovalRequest
    with pytest.raises(RuntimeError, match="工具 未绑定会话"):
        require_bound_session(None, "工具")


class TestClassifyCommand:
    def test_empty_and_read(self):
        """空串与只读命令: READ 且非越界, 引号包裹与大小写归一"""
        assert classify_command("") == (RiskLevel.READ, False)
        assert classify_command("   ") == (RiskLevel.READ, False)
        assert classify_command("ls -la") == (RiskLevel.READ, False)
        assert classify_command("git status") == (RiskLevel.READ, False)
        assert classify_command("Get-ChildItem") == (RiskLevel.READ, False)
        assert classify_command('"Git" status') == (RiskLevel.READ, False)

    def test_write_and_high(self):
        """常规写, 高危, 未知保守归 WRITE 与重定向升级"""
        assert classify_command("mkdir newdir") == (RiskLevel.WRITE, False)
        assert classify_command("git commit -m x") == (RiskLevel.WRITE, False)
        assert classify_command("mycustomtool do-thing") == (RiskLevel.WRITE, False)
        assert classify_command("echo hi > f.txt")[0] == RiskLevel.WRITE
        assert classify_command("type a.txt >> b.txt")[0] == RiskLevel.WRITE
        assert classify_command("rm file.txt") == (RiskLevel.HIGH, False)
        assert classify_command("git push") == (RiskLevel.HIGH, False)
        assert classify_command("git reset HEAD~1") == (RiskLevel.HIGH, False)
        assert classify_command("git clean -fd") == (RiskLevel.FORBIDDEN, False)   # clean -f 命中黑名单

    def test_forbidden_patterns(self):
        """黑名单模式: 系统根删除 / 格式化 / git 破坏性操作"""
        assert classify_command("rm -rf /tmp/x") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("del /s C:\\windows") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("format C:") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("git reset --hard HEAD") == (RiskLevel.FORBIDDEN, False)

    def test_env_modify_is_escape(self):
        """环境修改命令 (pip/npm install 等): 高危 + 越界"""
        assert classify_command("pip install requests") == (RiskLevel.HIGH, True)
        assert classify_command("pip3 install requests") == (RiskLevel.HIGH, True)
        assert classify_command("npm i lodash") == (RiskLevel.HIGH, True)
        assert classify_command("npm install -g vite") == (RiskLevel.HIGH, True)
        assert classify_command("uv add pytest") == (RiskLevel.HIGH, True)
        assert classify_command("pip list") == (RiskLevel.WRITE, False)   # 无子命令不越界
        assert classify_command("pip -V") == (RiskLevel.WRITE, False)

    def test_segment_join_bypass_blocked(self):
        """H1: 拼接命令逐段分类, 只读首词 + 破坏性尾段不再放行"""
        assert classify_command("dir && del /f /q C:\\temp\\*")[0] >= RiskLevel.HIGH
        assert classify_command("cd /d D:\\ && rmdir /s /q D:\\data")[0] >= RiskLevel.HIGH
        assert classify_command("Get-Content C:\\x | Out-File y")[0] >= RiskLevel.WRITE
        assert classify_command("echo hi ; format C:")[0] == RiskLevel.FORBIDDEN
        assert classify_command("ls || rm -rf /tmp/x")[0] >= RiskLevel.HIGH
        # 引号内分隔符不切分
        assert classify_command('echo "a;b"')[0] == RiskLevel.READ

    def test_drive_root_deletion_forbidden(self):
        """L1: 盘根删除与 Remove-Item 参数顺序均补入黑名单"""
        assert classify_command("rm -rf C:\\") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("rm -rf D:\\x") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("del /f /s /q C:\\windows") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("rd /s /q D:\\data") == (RiskLevel.FORBIDDEN, False)
        assert classify_command("Remove-Item -Recurse -Force E:\\") == (RiskLevel.FORBIDDEN, False)
        assert classify_command(r"Remove-Item -Path C:\temp\x -Recurse -Force")[0] == RiskLevel.FORBIDDEN
        assert classify_command(r"Remove-Item -Recurse -Path C:\temp\x -Force")[0] == RiskLevel.FORBIDDEN

    def test_git_fine_grained(self):
        """git 子命令细粒度: config 写值/branch 删除/tag 创建为写"""
        assert classify_command("git config --list")[0] == RiskLevel.READ
        assert classify_command("git config user.email")[0] == RiskLevel.READ
        assert classify_command("git config user.email x@y.com")[0] == RiskLevel.WRITE
        assert classify_command("git stash")[0] == RiskLevel.WRITE
        assert classify_command("git stash push -m x")[0] == RiskLevel.WRITE
        assert classify_command("git branch")[0] == RiskLevel.READ
        assert classify_command("git branch -d old")[0] == RiskLevel.WRITE
        assert classify_command("git tag")[0] == RiskLevel.READ
        assert classify_command("git tag v1.0")[0] == RiskLevel.WRITE
        assert classify_command("git remote add origin x")[0] == RiskLevel.WRITE
        assert classify_command("sc query")[0] == RiskLevel.READ
        assert classify_command("sc stop svc")[0] == RiskLevel.HIGH

    def test_reg_fine_grained(self):
        """reg 仅允许 query 作为只读操作"""
        assert classify_command(r"reg query HKCU\Software")[0] == RiskLevel.READ
        assert classify_command(r"reg add HKCU\Software\Satrap /v x /d y")[0] == RiskLevel.HIGH
        assert classify_command(r"reg delete HKCU\Software\Satrap /f")[0] == RiskLevel.HIGH

    def test_nested_shell_and_encoded_command(self):
        """包装器递归分类并拒绝不可审计的编码 PowerShell 载荷"""
        assert classify_command(r"cmd /c reg add HKCU\Software\Satrap /v x /d y")[0] == RiskLevel.HIGH
        assert classify_command(
            r'powershell -NoProfile -Command "reg add HKCU\Software\Satrap /v x /d y"'
        )[0] == RiskLevel.HIGH
        assert classify_command("powershell -EncodedCommand ZQBjAGgAbwAgAGgAaQA=")[0] == RiskLevel.FORBIDDEN
        assert classify_command("pwsh -enc ZQBjAGgAbwAgAGgAaQA=")[0] == RiskLevel.FORBIDDEN
        assert classify_command("powershell -e ZQBjAGgAbwAgAGgAaQA=")[0] == RiskLevel.FORBIDDEN
        assert classify_command("/bin/bash -c 'rm -rf /'", posix=True)[0] == RiskLevel.FORBIDDEN
        assert classify_command("sh -c 'pip install example'", posix=True) == (RiskLevel.HIGH, True)
        assert classify_command("echo safe\n/bin/rm -rf /", posix=True)[0] == RiskLevel.FORBIDDEN
        assert classify_command("echo $(touch marker)", posix=True)[0] >= RiskLevel.HIGH
        assert classify_command("echo 'a;b'", posix=True)[0] == RiskLevel.READ
        assert classify_command(r"echo a\;b", posix=True)[0] == RiskLevel.READ

@pytest.fixture
def engine(tmp_path: Path) -> PermissionEngine:
    return PermissionEngine(
        rules_file=tmp_path / "permissions.json",
        log_file=tmp_path / "approval_log.jsonl",
    )

class TestPermissionEngine:
    @pytest.mark.parametrize("mode", ["user", "auto", "full-access"])
    def test_mode_policy_plan_persistence(self, tmp_path, mode, monkeypatch):
        engine = PermissionEngine(rules_file=tmp_path / "permissions.json", log_file=tmp_path / "log.jsonl")
        engine.set_mode(mode)
        for operation, risk in (("file_write", RiskLevel.WRITE), ("shell", RiskLevel.READ)):
            assert engine.evaluate(operation, risk) == (PermissionDecision.ALLOW if mode == "full-access" else PermissionDecision.ASK)
        assert engine.evaluate("read", RiskLevel.READ) == PermissionDecision.ALLOW
        assert engine.evaluate("shell", RiskLevel.FORBIDDEN) == PermissionDecision.DENY
        engine.set_plan_mode(True)
        assert engine.evaluate("file_write", RiskLevel.WRITE) == PermissionDecision.DENY
        assert engine.evaluate("shell", RiskLevel.READ) == PermissionDecision.DENY
        assert engine.evaluate("read", RiskLevel.READ) == PermissionDecision.ALLOW
        reloaded = PermissionEngine(rules_file=engine.rules_file, log_file=engine.log_file)
        assert reloaded.mode == mode and not reloaded.plan_mode
        original, revision = engine.rules_file.read_bytes(), engine.revision
        monkeypatch.setattr(engine, "_save", Mock(side_effect=OSError("写入失败")))
        with pytest.raises(OSError):
            engine.set_mode("user" if mode != "user" else "full-access")
        assert engine.mode == mode and engine.revision == revision
        assert engine.rules_file.read_bytes() == original

    @pytest.mark.parametrize("legacy", ["user", "auto-agent", "full"])
    def test_legacy_state_backup_without_escalation(self, tmp_path, legacy):
        path = tmp_path / "permissions.json"
        original = json.dumps({"mode": legacy, "rules": {"file_write": 2, "shell": 2}}, ensure_ascii=False, indent=2).replace("\n", "\r\n").encode("utf-8")
        path.write_bytes(original)
        engine = PermissionEngine(rules_file=path, log_file=tmp_path / "log.jsonl")
        assert engine.mode == "user" and engine.migration_notice
        assert path.with_suffix(".legacy-v1.json").read_bytes() == original
        assert json.loads(path.read_text(encoding="utf-8")) == {"version": 2, "mode": "user"}
        assert engine.evaluate("file_write", RiskLevel.WRITE) == PermissionDecision.ASK
        for old in ("auto-agent", "full", "root"):
            with pytest.raises(ValueError):
                engine.set_mode(old)
        path.write_text("{ broken", encoding="utf-8")
        assert PermissionEngine(rules_file=path).mode == "user"

@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(db_path=tmp_path / "memory.db", scope="u1")

class TestMemoryStore:
    def test_crud_lifecycle(self, store: MemoryStore):
        """add/get/update/list/delete 完整流转"""
        added = store.add("约定", "使用 pytest", ["code"], 2)
        assert added["ok"] is True
        memory_id = str(added["memory_id"])

        got = store.get(memory_id)
        assert got["title"] == "约定" and got["content"] == "使用 pytest"
        assert got["tags"] == ["code"] and got["importance"] == 2

        updated = store.update(memory_id, content="改用 pytest-asyncio")
        assert updated["ok"] is True and updated["content"] == "改用 pytest-asyncio"

        assert [item["id"] for item in store.list_all()] == [memory_id]
        assert store.delete(memory_id)["ok"] is True
        assert store.list_all() == []

    def test_prefix_resolution(self, store: MemoryStore, tmp_path: Path):
        """唯一前缀可定位, 多匹配返回错误"""
        a = str(store.add("a", "x")["memory_id"])
        b = str(store.add("b", "y")["memory_id"])
        assert store.get(a[:8])["ok"] is True
        # 强制两条记忆共享 8 位前缀, 触发多匹配
        import sqlite3

        shared = a[:8]
        with sqlite3.connect(tmp_path / "memory.db") as conn:
            conn.execute("UPDATE memories SET id=? WHERE id=?", (shared + "0" * 16, a))
            conn.execute("UPDATE memories SET id=? WHERE id=?", (shared + "1" * 16, b))
        assert store.get(shared)["ok"] is False
        assert store.delete(shared)["ok"] is False

    def test_scope_isolation(self, tmp_path: Path):
        """不同作用域记忆互相隔离"""
        s1 = MemoryStore(db_path=tmp_path / "m.db", scope="u1")
        s2 = MemoryStore(db_path=tmp_path / "m.db", scope="u2")
        s1.add("秘密", "u1 的数据")
        assert [item["title"] for item in s1.list_all()] == ["秘密"] and s2.list_all() == []
        assert s2.get(s1.list_all()[0]["id"])["ok"] is False
        assert s2.clear() == 0

    def test_modes(self, store: MemoryStore):
        """disabled/base/full 模式行为"""
        store.add("m", "c")
        store.set_mode("base")
        assert store.can_write() is False
        assert store.add("m2", "c2")["ok"] is False
        assert store.delete(store.list_all()[0]["id"])["ok"] is False
        assert store.clear() == 0
        assert store.to_context_block() != ""   # base 只读仍注入
        store.set_mode("disabled")
        assert store.to_context_block() == ""
        with pytest.raises(ValueError):
            store.set_mode("evil")

    def test_context_block_ordering_and_limit(self, tmp_path: Path):
        """注入块: importance 降序 + max_entries 截断"""
        store = MemoryStore(db_path=tmp_path / "m.db", scope="u1", max_entries=2)
        store.add("低", "low", importance=1)
        store.add("高", "high", importance=5)
        store.add("中", "mid", importance=3)
        block = store.to_context_block()
        assert "high" in block and "mid" in block and "low" not in block   # max_entries=2 截断
        assert block.index("high") < block.index("mid")
        assert block.count("<long-term-memory>") == 1
        other = MemoryStore(db_path=tmp_path / "m.db", scope="nobody")
        assert other.to_context_block() == ""

    def test_context_block_sql_limit_matches_full_slice(self, tmp_path: Path):
        """SQL 侧 LIMIT 截断与逐行切片在重要度和时间相同时保持同一结果"""
        store = MemoryStore(db_path=tmp_path / "m.db", scope="u1", max_entries=3)
        for index in range(5):
            store.add(f"标题{index}", f"正文{index}", importance=2)
        with closing(store._connect()) as conn, conn:
            conn.execute("UPDATE memories SET updated_at='2026-01-01T00:00:00'")
        # 参照实现即改动前的 list_all() 切片, 用于对照 SQL LIMIT 的取行与顺序
        assert store.to_context_block() == store._render_block(store.list_all()[:3])

    def test_empty_content_rejected(self, store: MemoryStore):
        """空 title/content 拒绝添加"""
        assert store.add("", "x")["ok"] is False
        assert store.add("x", "")["ok"] is False

@pytest.fixture
def goals(tmp_path: Path) -> GoalState:
    return GoalState(file_path=tmp_path / "goal.json")

class TestGoalState:
    def test_goal_lifecycle(self, goals: GoalState):
        """set/get/complete/clear 完整流转"""
        goal = goals.set_goal("s1", "写一个插件")
        assert goal["status"] == "active"
        assert goals.is_active("s1") is True
        assert goals.complete_goal("s1") is True
        assert goals.is_active("s1") is False
        done = goals.get_goal("s1")
        assert done is not None and done["status"] == "done"
        assert goals.clear_goal("s1") is True
        assert goals.clear_goal("s1") is False
        assert goals.complete_goal("s1") is False

    def test_empty_goal_rejected(self, goals: GoalState):
        with pytest.raises(ValueError):
            goals.set_goal("s1", "   ")

    def test_todo_lifecycle(self, goals: GoalState):
        """子任务添加/完成/边界"""
        goals.set_goal("s1", "写插件")
        assert goals.add_todo("s1", "写权限引擎") is True
        assert goals.add_todo("s1", "   ") is False
        assert goals.complete_todo("s1", 0) is True
        assert goals.complete_todo("s1", 5) is False
        assert goals.complete_todo("nobody", 0) is False
        goals.complete_goal("s1")
        assert goals.add_todo("s1", "完成后的子任务") is False

    def test_session_isolation(self, tmp_path: Path):
        """不同会话目标互相隔离"""
        g = GoalState(file_path=tmp_path / "g.json")
        g.set_goal("s1", "A")
        g.set_goal("s2", "B")
        a = g.get_goal("s1")
        b = g.get_goal("s2")
        assert a is not None and a["text"] == "A"
        assert b is not None and b["text"] == "B"
        g.clear_goal("s1")
        assert g.get_goal("s1") is None and g.get_goal("s2") is not None

    def test_context_and_status_format(self, goals: GoalState):
        """注入块与状态文本"""
        assert goals.to_context_block("s1") == ""
        goals.set_goal("s1", "目标A")
        block = goals.to_context_block("s1")
        assert "<active-goal>目标A</active-goal>" in block
        assert "每次回复都应围绕该目标推进" in block

        goals.add_todo("s1", "任务1")
        assert "[ ] 任务1" in goals.to_context_block("s1")
        status = goals.format_status("s1")
        assert "目标: 目标A" in status and "active" in status
        assert "当前没有设置目标" in goals.format_status("nobody")

    def test_persistence_reload(self, tmp_path: Path):
        """状态落盘后新实例重载"""
        file_path = tmp_path / "g.json"
        GoalState(file_path=file_path).set_goal("s1", "持久目标")
        reloaded = GoalState(file_path=file_path)
        goal = reloaded.get_goal("s1")
        assert goal is not None and goal["text"] == "持久目标"
        file_path.write_text("{ broken", encoding="utf-8")
        assert GoalState(file_path=file_path).get_goal("s1") is None

    def test_multi_instance_merge(self, tmp_path: Path):
        """M5: 多实例交错设置目标不互相覆盖"""
        file_path = tmp_path / "g.json"
        a = GoalState(file_path=file_path)
        b = GoalState(file_path=file_path)
        a.set_goal("s1", "目标A")
        b.set_goal("s2", "目标B")
        a.set_goal("s3", "目标C")
        a1 = a.get_goal("s1")
        b2 = b.get_goal("s2")
        a3 = a.get_goal("s3")
        assert a1 is not None and a1["text"] == "目标A"
        assert b2 is not None and b2["text"] == "目标B"
        assert a3 is not None and a3["text"] == "目标C"
        b.clear_goal("s2")
        # 磁盘为准: 新实例看不到已删除的 s2, s1/s3 保留
        reloaded = GoalState(file_path=file_path)
        s1 = reloaded.get_goal("s1")
        s3 = reloaded.get_goal("s3")
        assert reloaded.get_goal("s2") is None
        assert s1 is not None and s1["text"] == "目标A"
        assert s3 is not None and s3["text"] == "目标C"

def _reply(value: str) -> Callable[[str], str]:
    """创建忽略提示文本并返回固定答案的输入函数"""
    def answer(_: str) -> str:
        """返回固定答案"""
        return value

    return answer

class _FakeAsyncLLM(AsyncLLM):
    """记录调用参数的异步 fake LLM"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def call(
        self, messages: list[dict[str, Any]], model: str | None = None,
        thinking: str = "off", temperature: float | None = None,
        top_p: float | None = None, max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto", img_urls: list[str] | None = None,
    ) -> LLMCallResponse:
        self.calls.append({"messages": messages, "tools": tools})
        return LLMCallResponse(type="answer", content="异步回复")

    async def stream_call(
        self, messages: list[dict[str, Any]], model: str | None = None,
        thinking: str = "off", temperature: float | None = None,
        top_p: float | None = None, max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto", img_urls: list[str] | None = None,
    ) -> Any:
        self.calls.append({"messages": messages, "tools": tools})
        yield LLMCallStreamEvent(kind="content_delta", delta="流")

@pytest.fixture
def workspace(tmp_path: Any, monkeypatch: Any) -> Any:
    """把工作区根与插件数据目录重定向到临时目录, 使文件工具/数据落盘隔离"""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(tools_mod, "WORKSPACE_ROOT", root)
    return root

class _FakeLLM(LLM):
    """记录调用参数的同步 fake LLM"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def call(
        self, messages: list[dict[str, Any]], model: str | None = None,
        thinking: str = "off", temperature: float | None = None,
        top_p: float | None = None, max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto", img_urls: list[str] | None = None,
    ) -> LLMCallResponse:
        self.calls.append({"messages": messages, "tools": tools})
        return LLMCallResponse(type="answer", content="回复")

    def stream_call(
        self, messages: list[dict[str, Any]], model: str | None = None,
        thinking: str = "off", temperature: float | None = None,
        top_p: float | None = None, max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto", img_urls: list[str] | None = None,
    ) -> Iterator[LLMCallStreamEvent]:
        self.calls.append({"messages": messages, "tools": tools})
        yield LLMCallStreamEvent(kind="content_delta", delta="流")

def _make_session(tmp_path: Any) -> SimpleSession:
    return SimpleSession(
        "conv-1", _FakeLLM(), db_path=str(tmp_path / "chat.db"), enable_checkpoint=True,
    )

def _install_tools(session: SimpleSession) -> dict[str, Any]:
    """安装全部工具并返回名称 -> 实例映射"""
    tools = get_tools(session)
    names: set[str] = set()
    for tool in tools:
        name = tool.get_tool_name()
        assert name not in names, f"工具重名: {name}"
        names.add(name)
        session.add_tool(tool)
    return {t.get_tool_name(): t for t in tools}

@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_factory_tool_set(tmp_path: Any, asynchronous: bool):
    """同步会话注册基础工具, 异步会话还注册后台任务控制工具"""
    expected = {
        "ask_user", "shell", "subagent", "read_file", "write_file",
        "edit_file", "search_replace", "todo_write", "list_dir", "glob_files", "grep_files",
        "workspace_diff", "workspace_undo", "code_nav", "apply_patch",
    }
    expected.add("subagent_control")
    if asynchronous:
        expected.add("shell_control")
        session = AsyncSimpleSession(
            "conv-a", _FakeAsyncLLM(), db_path=str(tmp_path / "chat.db"), enable_checkpoint=True,
        )
        await session.initialize()
        tools = get_tools(session)
        assert all(isinstance(tool, AsyncTool) for tool in tools)
        names = {tool.get_tool_name() for tool in tools}
    else:
        session = _make_session(tmp_path)
        tools = _install_tools(session)
        assert set(session.list_tools()) == expected
        names = set(tools)
    assert names == expected

def test_file_tools_read_list_glob_grep(tmp_path: Any, workspace: Any):
    """只读文件工具: 读/列表/glob/grep"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)
    target = workspace / "src" / "demo.py"
    target.parent.mkdir(parents=True)
    target.write_text("line1\nline2 demo\n", encoding="utf-8")

    out = tools["read_file"].execute(str(target))
    assert "line2 demo" in out
    out = tools["read_file"].execute(str(target), offset=1, limit=1)
    assert "line2 demo" in out and "line1" not in out

    out = tools["list_dir"].execute(str(workspace))
    assert "src" in out

    out = tools["glob_files"].execute("**/*.py")
    assert "src/demo.py" in out

    out = tools["grep_files"].execute("demo", path=str(workspace))
    assert "demo.py:2:" in out

@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"offset": "bad"}, "offset 必须是整数"),
        ({"offset": -1}, "offset 必须在"),
        ({"limit": 0}, "limit 必须在"),
        ({"limit": 2001}, "limit 必须在"),
    ],
)
def test_read_file_rejects_invalid_pagination(
    tmp_path: Path,
    workspace: Path,
    kwargs: dict[str, object],
    expected: str,
):
    """read_file 对错误类型和越界分页参数返回稳定错误"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)
    target = workspace / "page.txt"
    target.write_text("line\n", encoding="utf-8")

    execute = cast(Callable[..., str], tools["read_file"].execute)
    out = execute(str(target), **kwargs)

    assert expected in out

def test_glob_cannot_escape_workspace(tmp_path: Any, workspace: Any):
    """L3: glob 的 ../ 模式不能枚举工作区外文件"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)
    outside = workspace.parent / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    (workspace / "inside.txt").write_text("y", encoding="utf-8")

    out = tools["glob_files"].execute("../*.txt")
    assert "outside.txt" not in out   # ../ 越界结果被过滤
    out = tools["glob_files"].execute("*.txt")
    assert "inside.txt" in out   # 工作区内正常匹配

@pytest.mark.asyncio
async def test_grep_does_not_follow_symlink_outside_workspace(tmp_path: Path, workspace: Path):
    """同步和异步 grep 均不得读取工作区外的符号链接目标"""
    outside = workspace.parent / "outside-secret.txt"
    outside.write_text("external-secret", encoding="utf-8")
    link = workspace / "linked-secret.txt"
    try:
        link.symlink_to(outside)
    except OSError as error:
        pytest.skip(f"当前环境无法创建文件符号链接: {error}")

    sync_session = _make_session(tmp_path)
    sync_tools = _install_tools(sync_session)
    assert "external-secret" not in sync_tools["grep_files"].execute("external-secret")

    async_session = await _make_async_session(tmp_path)
    async_tools = await _async_tools(async_session)
    assert "external-secret" not in await async_tools["grep_files"].execute("external-secret")

def test_file_tools_path_boundary_and_protection(tmp_path: Any, workspace: Any):
    """文件工具: 外部读取需要审批, 受保护路径拒绝"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)

    outside = workspace.parent / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    out = tools["read_file"].execute(str(outside))
    assert "approval_required" in out

    out = tools["read_file"].execute("no-such-file-xyz.txt")
    assert "不存在" in out

    (workspace / ".satrap").mkdir()
    out = tools["write_file"].execute(".satrap/secret.txt", "x")
    assert "受保护" in out["error"]
    out = tools["read_file"].execute(".satrap/config.yaml")
    assert "受保护" in out or "拒绝" in out
    out = tools["read_file"].execute("api-token")
    assert "受保护" in out or "不存在" in out

def test_write_file_requires_approval(tmp_path: Any, workspace: Any):
    """文件写入要求单次结构化批准, 普通 y/all 不授予权限"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)
    target = workspace / "out.txt"

    out = tools["write_file"].execute(str(target), "hello")
    assert "approval_required" in out
    assert not target.exists()

    session.user_input_provider = _reply("y")
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "allow", "用户批准", "user")
    # y 仅批准本次: 写入成功, 但下次同类操作仍需询问
    out = tools["write_file"].execute(str(target), "hello")
    assert out["ok"]
    assert target.read_text(encoding="utf-8") == "hello"

    version = _read_version(tools["read_file"].execute(str(target)))
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "deny", "用户拒绝", "user")
    assert "approval_denied" in tools["write_file"].execute(str(target), "again", append=True, read_version=version)
    session.approval_provider = None
    session.user_input_provider = _reply("all")
    assert "approval_required" in tools["write_file"].execute(str(target), "again", append=True, read_version=version)
    assert target.read_text(encoding="utf-8") == "hello"

def test_edit_file_tool(tmp_path: Any, workspace: Any):
    """编辑文件: 精确替换 + 未匹配报错"""
    session = _make_session(tmp_path)
    session.user_input_provider = _reply("y")
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "allow", "用户批准", "user")
    tools = _install_tools(session)
    target = workspace / "edit.txt"
    target.write_text("aaa bbb aaa", encoding="utf-8")

    version = _read_version(tools["read_file"].execute(str(target)))
    out = tools["edit_file"].execute(str(target), "ccc", version, old="bbb")
    assert out["ok"]
    assert target.read_text(encoding="utf-8") == "aaa ccc aaa"

    version = _read_version(tools["read_file"].execute(str(target)))
    out = tools["edit_file"].execute(str(target), "x", version, old="zzz")
    assert out["error_type"] == "no_match"

def test_search_replace_tool(tmp_path: Any, workspace: Any):
    """批量替换: 多对 old->new, replace_all 独立控制, 全量预校验"""
    session = _make_session(tmp_path)
    session.user_input_provider = _reply("y")
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "allow", "用户批准", "user")
    tools = _install_tools(session)
    target = workspace / "sr.txt"
    target.write_text("x a x b x a", encoding="utf-8")

    out = tools["search_replace"].execute(
        str(target),
        [{"old": "x", "new": "X", "replace_all": True}, {"old": "b", "new": "B"}],
        _read_version(tools["read_file"].execute(str(target))),
    )
    assert out["ok"] and out["applied"] == 4
    assert target.read_text(encoding="utf-8") == "X a X B X a"

    version = _read_version(tools["read_file"].execute(str(target)))
    out = tools["search_replace"].execute(
        str(target), [{"old": "B", "new": "Y"}, {"old": "zzz", "new": "y"}], version,
    )
    # 任一 old 不匹配: 全部不执行 (预校验)
    assert out["error_type"] == "no_match" and out["index"] == 2
    assert target.read_text(encoding="utf-8") == "X a X B X a"

    out = tools["search_replace"].execute(str(target), [{"new": "y"}], version)
    assert out["error_type"] == "invalid_arguments" and out["index"] == 1

def test_todo_write_tool(tmp_path: Any):
    """任务清单: add / list / done / clear 全链路 (会话级状态)"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)
    todo = tools["todo_write"]

    out = todo.execute("add", item="第一步")
    assert "任务已添加" in out
    out = todo.execute("add", item="第二步")
    assert "任务已添加 (2)" in out

    out = todo.execute("list")
    assert "1. [ ] 第一步" in out and "2. [ ] 第二步" in out

    out = todo.execute("done", index=1)
    assert "任务 1 已完成" in out
    out = todo.execute("list")
    assert "1. [x] 第一步" in out

    out = todo.execute("done", index=9)
    assert "序号无效" in out
    out = todo.execute("done", index="bad")
    assert "序号无效" in out
    out = todo.execute("clear")
    assert "已清空" in out
    out = todo.execute("list")
    assert "任务清单为空" in out

def test_ask_user_tool(tmp_path: Any):
    """询问用户: 有通道返回回复, 无通道返回提示, 推荐选项编号展示"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)

    out = tools["ask_user"].execute("继续吗?")
    assert "需要用户回复" in out

    session.user_input_provider = _reply("继续")
    out = tools["ask_user"].execute("继续吗?")
    assert "继续" in out

    captured: list[str] = []

    def capture_prompt(prompt: str) -> str:
        """记录用户提示并返回选项"""
        captured.append(prompt)
        return "2"

    session.user_input_provider = capture_prompt
    out = tools["ask_user"].execute("继续吗?", ["方案A", "方案B"])
    assert "1. 方案A" in captured[0] and "2. 方案B" in captured[0]
    assert "用户回复: 2" in out

    structured: list[tuple[str, list[str] | None]] = []

    def structured_provider(question: str, options: list[str] | None = None) -> str:
        structured.append((question, options))
        return "方案B"

    session.user_input_provider = structured_provider
    out = tools["ask_user"].execute("继续吗?", ["方案A", "方案B"])
    assert structured == [("继续吗?", ["方案A", "方案B"])]
    assert "用户回复: 方案B" in out

@pytest.mark.parametrize(
    ("timeout", "expected"),
    [
        ("bad", "timeout 必须是整数"),
        (0, "timeout 必须在"),
        (3601, "timeout 必须在"),
    ],
)
def test_shell_rejects_invalid_timeout(
    tmp_path: Path,
    workspace: Path,
    timeout: int | str,
    expected: str,
) -> None:
    """shell 对错误类型和越界超时返回稳定错误"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)

    output = tools["shell"].execute("echo never-runs", timeout=timeout)

    assert expected in output

def test_subagent_tool_constructs(tmp_path: Any):
    """子代理工具: 可构造, 独立 manager 白名单过滤"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)
    sub = tools["subagent"]
    assert sub.llm is session.llm

    from satrap.expend.plugins.satrap_coding.tools import _CodingSubAgent

    agent = _CodingSubAgent(session.llm, session.tools_manager, "你是子代理", ["read_file"])
    assert agent.tools_manager.tools.keys() == {"read_file"}
    assert agent.context_id.startswith("coding_sub_")

@pytest.mark.parametrize(
    ("max_turns", "expected"),
    [
        ("bad", "max_turns 必须是整数"),
        (0, "max_turns 必须在"),
        (101, "max_turns 必须在"),
    ],
)
def test_subagent_rejects_invalid_max_turns(
    tmp_path: Path,
    max_turns: int | str,
    expected: str,
) -> None:
    """子代理对错误类型和越界轮数返回稳定错误"""
    session = _make_session(tmp_path)
    tools = _install_tools(session)

    output = tools["subagent"].execute("never-runs", max_turns=max_turns)

    assert expected in output

async def _make_async_session(tmp_path: Any) -> AsyncSimpleSession:
    """构造异步会话并安装全部异步工具"""
    session = AsyncSimpleSession(
        "conv-a", _FakeAsyncLLM(), db_path=str(tmp_path / "chat.db"), enable_checkpoint=True,
    )
    await session.initialize()
    for tool in get_tools(session):
        session.add_tool(tool)
    return session

async def _async_tools(session: AsyncSimpleSession) -> dict[str, Any]:
    return {t.get_tool_name(): t for t in session.tools_manager.tools.values()}


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_subagent_model_timeout_persists(tmp_path, monkeypatch, asynchronous):
    """模型连接超时在工具返回值和持久状态中保持一致"""
    from satrap.core.type.model import LLMErrorInfo

    timeout = LLMCallResponse(type="error", content="", error_info=LLMErrorInfo("network_timeout", "模型连接超时"))
    if asynchronous:
        session = await _make_async_session(tmp_path)
        monkeypatch.setattr(session.llm, "call", AsyncMock(return_value=timeout))
    else:
        session = _make_session(tmp_path)
        _install_tools(session)
        monkeypatch.setattr(session.llm, "call", Mock(return_value=timeout))
    execute = session.tools_manager.execute_tool
    result = execute("subagent", {"task": "检查模型超时", "role": "explore"})
    result = await result if asynchronous else result
    assert result["status"] == "timed_out" and result["error"] == "子任务执行超时"
    status = execute("subagent_control", {"operation": "status", "agent_id": result["agent_id"]})
    status = await status if asynchronous else status
    assert status["run_id"] == result["run_id"] and status["status"] == "timed_out"


@pytest.mark.asyncio
async def test_background_capacity_rejection_keeps_agent_directory_consistent(tmp_path, monkeypatch):
    """批次占满时允许重放已有委派, 拒绝的新委派不留下排队记录"""
    import asyncio

    from satrap.core.call_context import bind_tool_workflow
    from satrap.expend.plugins.satrap_coding.tools import subagent_jobs

    monkeypatch.setattr(subagent_jobs, "_JOB_LIMIT", 1)
    session = await _make_async_session(tmp_path)
    release = asyncio.Event()

    async def answer(*args, **kwargs):
        await release.wait()
        return LLMCallResponse(type="answer", content="完成")

    monkeypatch.setattr(session.llm, "call", answer)
    execute = session.tools_manager.execute_tool
    request = {"task": "已有批次", "background": True}
    with bind_tool_workflow(session, task_id="parent", step_key="tool:0:0"):
        first = await execute("subagent", request)
        replay = await execute("subagent", request)
        assert replay["job_id"] == first["job_id"]
    try:
        rejected = await execute("subagent", {"task": "新批次", "background": True})
        assert not rejected["ok"] and "会话上限" in rejected["error"]
        listed = await execute("subagent_control", {"operation": "list", "scope": "agents"})
        assert [agent["agent_id"] for agent in listed["agents"]] == [first["results"][0]["agent_id"]]
    finally:
        release.set()
        await execute("subagent_control", {"operation": "wait", "job_id": first["job_id"]})
    admitted = await execute("subagent", {"task": "新批次", "background": True})
    done = await execute("subagent_control", {"operation": "wait", "job_id": admitted["job_id"]})
    assert done["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_grep_files_pages_visible_matches_and_honors_nested_ignores(
    tmp_path: Path, workspace: Path, asynchronous: bool,
) -> None:
    """同步与异步工具在普通目录应用各级忽略规则, 按稳定顺序接续第 101 条"""
    (workspace / ".gitignore").write_text("ignored/\n*.tmp\n!keep.tmp\n", encoding="utf-8")
    for directory in ("src/deep/comments", "ignored", ".git"):
        (workspace / directory).mkdir(parents=True)
    (workspace / "z.txt").write_text("needle last\n", encoding="utf-8")
    (workspace / "a.txt").write_text("needle earlier\n" * 100, encoding="utf-8")
    (workspace / "src" / ".gitignore").write_text("!reopen.tmp\nlocal.txt\n", encoding="utf-8")
    (workspace / "src" / "deep" / ".gitignore").write_text("", encoding="utf-8")
    (workspace / "src" / "deep" / "comments" / ".gitignore").write_text("# 仅包含注释\n\n", encoding="utf-8")
    for name in ("ignored/hidden.txt", ".git/protected.txt", ".env", "src/reopen.tmp",
                 "src/local.txt", "src/deep/found.txt", "keep.tmp", "skip.tmp"):
        (workspace / name).write_text(f"needle {name}\n", encoding="utf-8")
    if asynchronous:
        async_manager = (await _make_async_session(tmp_path)).tools_manager
    else:
        session = _make_session(tmp_path)
        _install_tools(session)
        sync_manager = session.tools_manager

    async def grep(**arguments: Any) -> str:
        """通过实际工具管理器调用搜索, 同时验证新参数的 Schema"""
        if asynchronous:
            result = await async_manager.execute_tool("grep_files", {"pattern": "needle", **arguments})
        else:
            result = sync_manager.execute_tool("grep_files", {"pattern": "needle", **arguments})
        assert isinstance(result, str)
        return result

    first = await grep()
    assert first.splitlines()[0] == "a.txt:1: needle earlier"
    assert first.splitlines()[-2:] == ["a.txt:100: needle earlier", "... 结果截断, next_offset=100"]
    second = await grep(offset=100, limit=4)
    assert [line.split(": needle ", 1)[1] for line in second.splitlines()] == [
        "keep.tmp", "src/deep/found.txt", "src/reopen.tmp", "last",
    ]
    expanded = await grep(offset=100, include_ignored=True)
    assert "ignored/hidden.txt" in expanded and "src/local.txt" in expanded and "skip.tmp" in expanded
    assert ".env" not in expanded and "protected.txt" not in expanded
    assert await grep(path="ignored") == "未找到匹配内容"
    assert "ignored/hidden.txt" in await grep(path="ignored", include_ignored=True)
    assert [line.split(": needle ", 1)[1] for line in (await grep(path="src", glob="**/*.txt")).splitlines()] == [
        "src/deep/found.txt",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_grep_files_searches_one_file_and_reports_path_failures(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch, asynchronous: bool,
) -> None:
    """单文件使用分页及忽略规则, 目标错误与空匹配发送不同的工具状态"""
    directory = workspace / "toolkit"
    directory.mkdir()
    target = directory / "EVALUATION.md"
    target.write_text("needle first\nother line\nneedle second\n", encoding="utf-8")
    (workspace / ".gitignore").write_text("toolkit/ignored/\n", encoding="utf-8")
    (directory / ".gitignore").write_text("local.md\n", encoding="utf-8")
    (directory / "ignored").mkdir()
    for name in ("sibling.md", "local.md", "ignored/report.md", ".env"):
        (directory / name).write_text("needle other file\n", encoding="utf-8")

    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    if isinstance(session, SimpleSession):
        _install_tools(session)
    events: list[dict[str, Any]] = []
    session.tools_manager.tool_call_end = events.append

    async def grep(path: str, **options: Any) -> Any:
        """经过模型工具入口读取返回内容与工具结束状态"""
        call = {"id": "grep", "name": "grep_files", "arguments": {"pattern": "needle", "path": path, **options}}
        if isinstance(session, AsyncSimpleSession):
            _, result = await session.tools_manager.execute_tool_call(call)
        else:
            _, result = session.tools_manager.execute_tool_call(call)
        return result

    path = "toolkit/EVALUATION.md"
    label = str(target.relative_to(workspace))
    assert await grep(path, limit=1) == f"{label}:1: needle first\n... 结果截断, next_offset=1"
    assert await grep(str(target), glob="EVALUATION.md", offset=1) == f"{label}:3: needle second"
    assert await grep(path, glob="sibling.md") == "未找到匹配内容"
    assert await grep(path, pattern="absent") == "未找到匹配内容"
    assert events[-1]["success"] is True
    for ignored in ("toolkit/local.md", "toolkit/ignored/report.md"):
        assert await grep(ignored) == "未找到匹配内容"
        assert "needle other file" in await grep(ignored, include_ignored=True)

    for invalid, code in (("toolkit/missing.md", "not_found"), ("toolkit/.env", "permission_denied"),
                          ("../outside.md", "invalid_path")):
        result = await grep(invalid, include_ignored=True)
        assert result["ok"] is False and result["error_type"] == code
        assert events[-1]["success"] is False

    original_open, original_iterdir = Path.open, Path.iterdir

    def denied_open(file: Path, *args: Any, **kwargs: Any) -> Any:
        """模拟显式文件的读取失败, 保留忽略规则读取"""
        if file == target:
            raise PermissionError("测试文件无法读取")
        return original_open(file, *args, **kwargs)

    def denied_iterdir(folder: Path) -> Iterator[Path]:
        """模拟显式搜索目录无法枚举"""
        if folder == directory:
            raise PermissionError("测试目录无法遍历")
        return original_iterdir(folder)

    monkeypatch.setattr(Path, "open", denied_open)
    monkeypatch.setattr(Path, "iterdir", denied_iterdir)
    for unreadable in (path, "toolkit"):
        result = await grep(unreadable)
        assert result["ok"] is False and result["error_type"] == "read_failed"
        assert events[-1]["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_grep_files_honors_git_ignorecase(tmp_path: Path, workspace: Path, asynchronous: bool) -> None:
    """按所在 Git 工作树的设置解释大小写不同的忽略规则"""
    git = shutil.which("git")
    if git is None:
        pytest.skip("需要 Git")
    subprocess.run([git, "-C", str(workspace), "init", "--quiet"], check=True)
    (workspace / ".gitignore").write_text("CACHE/\n*.TMP\n!KEEP.tmp\n", encoding="utf-8")
    (workspace / "cache").mkdir()
    for name in ("cache/contents.txt", "ignored.tmp", "keep.tmp"):
        (workspace / name).write_text(f"search-marker {name}\n", encoding="utf-8")
    if asynchronous:
        session = await _make_async_session(tmp_path)
        tool = (await _async_tools(session))["grep_files"]
    else:
        tool = _install_tools(_make_session(tmp_path))["grep_files"]

    async def grep(**kwargs: Any) -> str:
        """通过当前同步或异步工具入口获取真实搜索结果"""
        result = tool.execute("search-marker", **kwargs)
        return await result if asynchronous else result

    subprocess.run([git, "-C", str(workspace), "config", "core.ignorecase", "true"], check=True)
    result = await grep()
    assert "cache/contents.txt" not in result and "ignored.tmp" not in result and "keep.tmp" in result
    assert "cache/contents.txt" in await grep(include_ignored=True)
    subprocess.run([git, "-C", str(workspace), "config", "core.ignorecase", "false"], check=True)
    result = await grep()
    assert "cache/contents.txt" in result and "ignored.tmp" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_coding_workspace_instructions_use_original_run_snapshot(
    tmp_path: Path, workspace: Path, asynchronous: bool,
) -> None:
    """安装插件后首个请求读取当前根目录, 临时模型失败后复用旧指令, 下一轮读取新文件"""
    instructions = workspace / "AGENTS.md"
    instructions.write_text("原始中文项目指令", encoding="utf-8-sig")
    (workspace / "sub").mkdir()
    (workspace / "sub" / "AGENTS.md").write_text("嵌套文件不应加载", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("父目录文件不应加载", encoding="utf-8")
    plugin_dir = Path(tools_mod.__file__).resolve().parents[1]
    cfg = {"workspace_root": str(tmp_path), "data_root": str(tmp_path / "state")}
    changed = "更新后的中文项目指令\n".encode("utf-8")
    changed = changed.ljust(33 * 1024, b" ") + "超过旧上限的指令".encode("utf-8")
    oversized = changed.ljust(128 * 1024 - 1, b" ") + "越界尾部".encode("utf-8")
    if asynchronous:
        model = _FakeAsyncLLM()
        async_session = AsyncSimpleSession("project", model, db_path=str(tmp_path / "chat.db"), recoverable=True)
        await async_session.initialize()
        bind_environment(async_session, replace(environment_snapshot(async_session), workspace_root=workspace))
        await async_session.install_plugin(str(plugin_dir), cfg)
        with patch.object(model, "call", side_effect=RuntimeError("临时失败")) as failing:
            with pytest.raises(RuntimeError, match="临时失败"):
                await async_session.run("当前任务")
        original = failing.call_args.kwargs.get("messages", failing.call_args.args)
        instructions.write_bytes(oversized)
        assert await async_session.resume_run((await async_session.list_runs())[0]["id"]) == "异步回复"
        resumed = model.calls[-1]["messages"]
        await async_session.run("新一轮")
        current = model.calls[-1]["messages"]
    else:
        sync_model = _FakeLLM()
        sync_session = SimpleSession("project", sync_model, db_path=str(tmp_path / "chat.db"), recoverable=True)
        bind_environment(sync_session, replace(environment_snapshot(sync_session), workspace_root=workspace))
        sync_session.install_plugin(str(plugin_dir), cfg)
        with patch.object(sync_model, "call", side_effect=RuntimeError("临时失败")) as failing:
            with pytest.raises(RuntimeError, match="临时失败"):
                sync_session.run("当前任务")
        original = failing.call_args.kwargs.get("messages", failing.call_args.args)
        instructions.write_bytes(oversized)
        assert sync_session.resume_run(sync_session.list_runs()[0]["id"]) == "回复"
        resumed = sync_model.calls[-1]["messages"]
        sync_session.run("新一轮")
        current = sync_model.calls[-1]["messages"]
    assert "工作区根目录 AGENTS.md" in str(original)
    assert "原始中文项目指令" in str(original) and "原始中文项目指令" in str(resumed)
    assert "更新后的中文项目指令" not in str(resumed)
    assert "更新后的中文项目指令" in str(current) and "原始中文项目指令" not in str(current)
    assert "超过旧上限的指令" in str(current) and "128 KiB, 已截断" in str(current)
    assert "越界尾部" not in str(current) and "�" not in str(current)
    assert "嵌套文件不应加载" not in str(original) and "父目录文件不应加载" not in str(original)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_file_tools_load_only_the_applicable_directory_instructions(
    tmp_path: Path, workspace: Path, asynchronous: bool,
) -> None:
    """读文件和列目录只加载目标祖先的指令, 保留读取版本和正文字节上限"""
    (workspace / "apps" / "web" / "src").mkdir(parents=True)
    (workspace / "apps" / "api").mkdir()
    (workspace / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_text("工作区外规则", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("单独注入根规则", encoding="utf-8")
    (workspace / "apps" / "AGENTS.md").write_text("应用通用规则", encoding="utf-8-sig")
    web_rules = workspace / "apps" / "web" / "AGENTS.md"
    web_rules.write_text("Web 专属规则", encoding="utf-8")
    (workspace / "apps" / "web" / "src" / "main.py").write_text("first\nsecond\n", encoding="utf-8")
    (workspace / "apps" / "api" / "AGENTS.md").write_text("API 专属规则", encoding="utf-8")
    (workspace / ".git" / "AGENTS.md").write_text("保护目录规则", encoding="utf-8")
    if asynchronous:
        async_manager = (await _make_async_session(tmp_path)).tools_manager
    else:
        session = _make_session(tmp_path)
        _install_tools(session)
        sync_manager = session.tools_manager

    async def execute(name: str, **arguments: Any) -> str:
        """通过实际会话工具管理器执行同步或异步读取"""
        result = (await async_manager.execute_tool(name, arguments) if asynchronous
                  else sync_manager.execute_tool(name, arguments))
        assert isinstance(result, str)
        return result

    page = await execute("read_file", path="apps/web/src/main.py", offset=1, limit=1)
    assert _read_version(page) and "2\tsecond" in page and "first" not in page
    listing = await execute("list_dir", path="apps/web/src")
    for result in (page, listing):
        assert result.index("apps/AGENTS.md") < result.index("apps/web/AGENTS.md")
        assert "应用通用规则" in result and "Web 专属规则" in result
        for unrelated in ("API 专属规则", "工作区外规则", "单独注入根规则"):
            assert unrelated not in result
    assert "Web 专属规则" not in await execute("list_dir", path="apps")
    assert "目录项目指令" not in await execute("list_dir")
    assert "保护目录规则" not in await execute("list_dir", path=".git")
    explicit = await execute("read_file", path="apps/web/AGENTS.md")
    assert explicit.count("Web 专属规则") == 1 and "应用通用规则" in explicit

    leaf = "最具体的规则".encode("utf-8")
    web_rules.write_bytes(leaf.ljust(128 * 1024 - 1, b" ") + "超限".encode("utf-8"))
    capped = await execute("list_dir", path="apps/web")
    assert "最具体的规则" in capped and "128 KiB, 已截断" in capped
    assert "应用通用规则" not in capped and "超限" not in capped and "�" not in capped


def test_directory_instruction_loader_rejects_links_outside_workspace(tmp_path: Path, workspace: Path) -> None:
    """目录指令的自动读取不会跟随指向工作区外的链接"""
    outside = tmp_path / "outside.md"
    outside.write_text("外部文件内容", encoding="utf-8")
    target = workspace / "app"
    target.mkdir()
    try:
        (target / "AGENTS.md").symlink_to(outside)
    except OSError:
        pytest.skip("当前系统无法创建文件符号链接")
    tools = _install_tools(_make_session(tmp_path))
    assert "外部文件内容" not in tools["list_dir"].execute("app")


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_workspace_diff_reports_only_visible_paths_and_runs_no_filters(
    tmp_path: Path, workspace: Path, asynchronous: bool,
) -> None:
    """子目录工作区返回 HEAD 摘要和精确文件补丁, 同时排除保护文件及外部过滤器"""
    git = shutil.which("git")
    if git is None:
        pytest.skip("需要 Git")

    def run_git(*args: str) -> bytes:
        """为工具准备带 HEAD 的临时 Git 工作树"""
        return subprocess.check_output([git, "-C", str(tmp_path), *args])

    run_git("init", "--quiet")
    staged = workspace / "已暂存.txt"
    literal = workspace / "[name].txt"
    hidden = workspace / ".env"
    deleted = workspace / "deleted.txt"
    outside = tmp_path / "outside.txt"
    for target in (staged, literal, hidden, deleted, outside):
        target.write_text("old\n", encoding="utf-8")
    (tmp_path / ".gitattributes").write_text("*.txt filter=probe\n", encoding="utf-8")
    (workspace / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    run_git("add", ".gitattributes", "workspace", "outside.txt")
    run_git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--quiet", "-m", "base")
    staged.write_text("staged\n", encoding="utf-8")
    run_git("add", str(staged))
    literal.write_text("中文修改\n", encoding="utf-8")
    hidden.write_text("secret\n", encoding="utf-8")
    outside.write_text("outside data\n", encoding="utf-8")
    deleted.unlink()
    (workspace / "new.txt").write_text("untracked content\n", encoding="utf-8")
    (workspace / "ignored.txt").write_text("ignored content\n", encoding="utf-8")
    run_git("config", "filter.probe.clean", "echo invoked > filter-called.txt")
    run_git("config", "filter.probe.required", "true")
    index = (tmp_path / ".git" / "index").read_bytes()
    if asynchronous:
        async_manager = (await _make_async_session(tmp_path)).tools_manager
    else:
        session = _make_session(tmp_path)
        _install_tools(session)
        sync_manager = session.tools_manager

    async def diff(**arguments: Any) -> str:
        """用当前会话的实际工具管理器调用只读差异工具"""
        if asynchronous:
            result = await async_manager.execute_tool("workspace_diff", arguments)
        else:
            result = sync_manager.execute_tool("workspace_diff", arguments)
        assert isinstance(result, str)
        return result

    summary = json.loads(await diff())
    assert summary["scope"] == "workspace" and summary["base"] == "HEAD"
    assert summary["changes"] == [
        {"path": "[name].txt", "status": "M"}, {"path": "deleted.txt", "status": "D"},
        {"path": "已暂存.txt", "status": "M"},
    ]
    assert summary["untracked"] == ["new.txt"]
    one = json.loads(await diff(path="[name].txt"))
    assert "-old" in one["diff"] and "+中文修改" in one["diff"] and not one["truncated"]
    assert "-old" in json.loads(await diff(path="deleted.txt"))["diff"]
    if os.name == "nt":
        different_case = workspace / "[NAME].TXT"
        if different_case.exists() and different_case.samefile(literal):
            assert json.loads(await diff(path=different_case.name)) == one
            assert json.loads(await diff(path="DELETED.txt"))["changes"] == [{"path": "deleted.txt", "status": "D"}]
    assert not json.loads(await diff(path="new.txt"))["diff"]
    assert "受保护" in await diff(path=".env")
    assert "越出工作区" in await diff(path="../outside.txt")
    assert not (tmp_path / "filter-called.txt").exists()
    assert not (workspace / "filter-called.txt").exists()
    assert (tmp_path / ".git" / "index").read_bytes() == index

@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_todo_write_appends_batches_in_order(tmp_path: Path, asynchronous: bool) -> None:
    """真实工具管理器接受单条及批量文本, 拒绝无效批次且不留下部分条目"""
    if asynchronous:
        async_session = await _make_async_session(tmp_path)
    else:
        sync_session = _make_session(tmp_path)
        _install_tools(sync_session)

    async def call(**arguments: Any) -> Any:
        """用当前会话的工具管理器执行待办调用"""
        if asynchronous:
            return await async_session.tools_manager.execute_tool("todo_write", arguments)
        return sync_session.tools_manager.execute_tool("todo_write", arguments)

    assert await call(operation="add", item="第一条") == "任务已添加 (1): 第一条"
    assert await call(operation="add", item=[" 第二条 ", "第三条"]) == (
        "任务已添加 (2): 第二条\n任务已添加 (3): 第三条"
    )
    assert await call(operation="done", index=2) == "任务 2 已完成: 第二条"
    assert (await call(operation="add", item=[]))["error_type"] == "invalid_arguments"
    assert (await call(operation="add", item=["第四条", 5]))["error_type"] == "invalid_arguments"
    assert "用法" in await call(operation="add", item=["第四条", " "])
    assert await call(operation="list") == "1. [ ] 第一条\n2. [x] 第二条\n3. [ ] 第三条"


@pytest.mark.asyncio
async def test_async_file_tools(tmp_path: Any, workspace: Any):
    """异步文件工具: 读写/编辑/列表/glob/grep 主路径"""
    session = await _make_async_session(tmp_path)
    session.user_input_provider = _reply("y")
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "allow", "用户批准", "user")
    tools = await _async_tools(session)

    target = workspace / "a.txt"
    out = await tools["write_file"].execute(str(target), "hello")
    assert out["ok"]
    out = await tools["read_file"].execute(str(target))
    assert "hello" in out
    assert "offset 必须是整数" in await tools["read_file"].execute(str(target), offset="bad")
    assert "limit 必须在" in await tools["read_file"].execute(str(target), limit=0)

    version = _read_version(out)
    out = await tools["edit_file"].execute(str(target), "world", version, old="hello")
    assert out["ok"]
    page = await tools["read_file"].execute(str(target))
    assert page.endswith("world")
    out = await tools["edit_file"].execute(str(target), "x", _read_version(page), old="zzz")
    assert out["error_type"] == "no_match"

    out = await tools["list_dir"].execute(str(workspace))
    assert "a.txt" in out
    out = await tools["glob_files"].execute("**/*.txt")
    assert "a.txt" in out
    out = await tools["grep_files"].execute("world", path=str(workspace))
    assert "a.txt:1:" in out

@pytest.mark.asyncio
async def test_async_search_replace_and_todo(tmp_path: Any, workspace: Any):
    """异步 search_replace / todo_write 主路径"""
    session = await _make_async_session(tmp_path)
    session.user_input_provider = _reply("y")
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "allow", "用户批准", "user")
    tools = await _async_tools(session)

    target = workspace / "a.txt"
    target.write_text("x x y", encoding="utf-8")
    out = await tools["search_replace"].execute(
        str(target), [{"old": "x", "new": "X", "replace_all": True}],
        _read_version(await tools["read_file"].execute(str(target))),
    )
    assert out["ok"]
    assert target.read_text(encoding="utf-8") == "X X y"

    out = await tools["todo_write"].execute("add", item="异步任务")
    assert "任务已添加" in out
    out = await tools["todo_write"].execute("list")
    assert "异步任务" in out
    out = await tools["todo_write"].execute("done", index="bad")
    assert "序号无效" in out

@pytest.mark.asyncio
async def test_async_ask_shell(tmp_path: Any, workspace: Any):
    """异步 ask_user / shell 主路径"""
    session = await _make_async_session(tmp_path)
    session.user_input_provider = _reply("y")
    session.approval_provider = lambda request: ApprovalResult.for_request(request, "allow", "用户批准", "user")
    tools = await _async_tools(session)

    out = await tools["ask_user"].execute("继续?")
    assert "用户回复: y" in out

    structured: list[tuple[str, list[str] | None]] = []

    async def structured_provider(question: str, options: list[str] | None = None) -> str:
        structured.append((question, options))
        return "继续"

    session.user_input_provider = structured_provider
    out = await tools["ask_user"].execute("下一步?", ["继续", "停止"])
    assert structured == [("下一步?", ["继续", "停止"])]
    assert "用户回复: 继续" in out

    out = await tools["shell"].execute("echo async-ok")
    assert "async-ok" in out
    out = await tools["shell"].execute("rm -rf /")
    assert "黑名单" in out

    session.user_input_provider = None
    session.approval_provider = None
    out = await tools["shell"].execute("git push")
    assert "approval_required" in out
    out = await tools["shell"].execute("type ../outside.txt")
    assert "approval_required" in out

@pytest.mark.asyncio
async def test_async_shell_and_subagent_reject_invalid_integer_arguments(
    tmp_path: Path,
) -> None:
    """异步 shell 和子代理在执行前拒绝非法整数参数"""
    session = await _make_async_session(tmp_path)
    tools = await _async_tools(session)

    timeout_error = await tools["shell"].execute("echo never-runs", timeout="bad")
    turns_error = await tools["subagent"].execute("never-runs", max_turns="bad")

    assert "timeout 必须是整数" in timeout_error
    assert "max_turns 必须是整数" in turns_error

@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", "\x1c", "\u2028"])
def test_file_page_matches_splitlines(tmp_path, separator):
    path = tmp_path / "text.txt"
    text = ("中文" + separator + separator + "尾行" + separator) * 10000 + "末尾"
    path.write_bytes(text.encode("utf-8"))
    for start in (0, 21845, 30000, 40000):
        lines = text.splitlines()
        page = read_file_page(path, start, 20)
        assert page.total == len(lines)
        assert page.lines == tuple((line, True) for line in lines[start:start + 20])
        if page.lines:
            assert f"行 {start + 1}-{start + len(page.lines)}/{len(lines)}" in page.render(None)

def test_file_page_bounds_long_line_memory(tmp_path):
    path = tmp_path / "long.txt"
    with path.open("wb") as stream:
        for _ in range(512):
            stream.write(b"x" * 65536)
        stream.write(b"\nlast\n")
    tracemalloc.start()
    try:
        result = read_file_page(path, 0, 20).render(None)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024
    assert "已截断" in result and "\n2\tlast\n" in result
    assert "行 1-2/2" in result

@pytest.mark.asyncio
async def test_all_unbound_tools_fail_before_other_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证五对工具在未绑定时优先报告会话错误"""
    engine = PermissionEngine(rules_file=tmp_path / "rules.json", log_file=tmp_path / "log.jsonl")
    calls: list[tuple[Tool, AsyncTool, tuple[object, ...]]] = [
        (sync_write.WriteFileTool(engine), async_write.AsyncWriteFileTool(engine), ("file", "content")),
        (sync_write.EditFileTool(engine), async_write.AsyncEditFileTool(engine), ("file", "old", "new")),
        (sync_write.SearchReplaceTool(engine), async_write.AsyncSearchReplaceTool(engine), ("file", [], "version")),
        (sync_interaction.AskUserTool(), async_interaction.AsyncAskUserTool(), ("question",)),
        (sync_interaction.ShellTool(engine), async_interaction.AsyncShellTool(engine), ("unused",)),
    ]
    for module in (write_core, sync_interaction, async_interaction):
        monkeypatch.setattr(module, "_tool_root", Mock(side_effect=AssertionError("不得访问工作区")))
    for sync, async_tool, args in calls:
        with pytest.raises(RuntimeError, match=f"^{sync.tool_name} 未绑定会话$"):
            sync.execute(*args)
        with pytest.raises(RuntimeError, match=f"^{async_tool.tool_name} 未绑定会话$"):
            await async_tool.execute(*args)

@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [{"old": "missing", "new": "x"}, {"old": "", "new": "x"}])
async def test_invalid_later_replacement_never_approves_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: dict[str, Any]
) -> None:
    """验证后续替换项错误不会导致审批或部分写入"""
    path = tmp_path / "file.txt"
    path.write_text("first second", encoding="utf-8")
    engine = PermissionEngine(rules_file=tmp_path / "rules.json", log_file=tmp_path / "log.jsonl")
    sync, async_tool = sync_write.SearchReplaceTool(engine), async_write.AsyncSearchReplaceTool(engine)
    sync._bind(SimpleSession.__new__(SimpleSession))
    bind_environment(sync._session, replace(environment_snapshot(sync._session), workspace_root=Path(tmp_path)))
    async_tool._bind(AsyncSimpleSession.__new__(AsyncSimpleSession))
    bind_environment(async_tool._session, replace(environment_snapshot(async_tool._session), workspace_root=Path(tmp_path)))
    reader, async_reader = ReadFileTool(), AsyncReadFileTool()
    reader._bind(sync._session)
    async_reader._bind(async_tool._session)
    sync_approve, async_approve = Mock(), AsyncMock()
    monkeypatch.setattr(sync_write, "_approve_sync", sync_approve)
    monkeypatch.setattr(async_write, "_approve_async", async_approve)
    replacements = [{"old": "first", "new": "changed"}, invalid]
    result = sync.execute(str(path), replacements, _read_version(reader.execute(str(path))))
    async_version = _read_version(await async_reader.execute(str(path)))
    assert result == await async_tool.execute(str(path), replacements, async_version)
    assert result["index"] == 2
    assert path.read_text(encoding="utf-8") == "first second"
    sync_approve.assert_not_called()
    async_approve.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_replacements_preserve_order_and_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: bool
) -> None:
    """验证已绑定的两版工具保留替换顺序并遵守审批结果"""
    path = tmp_path / "file.txt"
    engine = PermissionEngine(rules_file=tmp_path / "rules.json", log_file=tmp_path / "log.jsonl")
    sync, async_tool = sync_write.SearchReplaceTool(engine), async_write.AsyncSearchReplaceTool(engine)
    sync._bind(SimpleSession.__new__(SimpleSession))
    bind_environment(sync._session, replace(environment_snapshot(sync._session), workspace_root=Path(tmp_path)))
    async_tool._bind(AsyncSimpleSession.__new__(AsyncSimpleSession))
    bind_environment(async_tool._session, replace(environment_snapshot(async_tool._session), workspace_root=Path(tmp_path)))
    reader, async_reader = ReadFileTool(), AsyncReadFileTool()
    reader._bind(sync._session)
    async_reader._bind(async_tool._session)
    monkeypatch.setattr(sync_write, "_approve_sync", Mock(return_value=(allowed, "拒绝")))
    monkeypatch.setattr(async_write, "_approve_async", AsyncMock(return_value=(allowed, "拒绝")))
    replacements = [{"old": "first", "new": "second"}, {"old": "second", "new": "third", "replace_all": True}]
    path.write_text("first second", encoding="utf-8")
    sync_result = sync.execute(str(path), replacements, _read_version(reader.execute(str(path))))
    sync_content = path.read_text(encoding="utf-8")
    path.write_text("first second", encoding="utf-8")
    async_version = _read_version(await async_reader.execute(str(path)))
    async_result = await async_tool.execute(str(path), replacements, async_version)
    assert sync_result == async_result
    assert sync_content == path.read_text(encoding="utf-8") == ("second third" if allowed else "first second")
    if not allowed:
        assert sync_result == "拒绝"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_three_modes_exact_actions_and_separate_user_questions(tmp_path, workspace, monkeypatch, asynchronous):
    """三档模式完整走文件和 Shell, 审批证据包含实际变化, 普通提问不能授权"""
    import inspect
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    from satrap.core.approval import coordinator as approval
    from satrap.core.call_context import bind_tool_workflow
    from types import SimpleNamespace
    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    engine = get_plugin_state(session)["engine"]
    calls, approvals, reviews = [], [], []
    monkeypatch.setattr(tools_mod, "_run_shell", lambda *args, **kwargs: calls.append(args) or "executed")
    def human(request):
        approvals.append(request)
        return ApprovalResult.for_request(request, "allow", "用户批准本次", "user")
    def model(**kwargs):
        reviews.append(kwargs)
        return '{"decision":"allow","reason":"用户已授权本次修改"}'
    async def async_model(**kwargs):
        return model(**kwargs)
    monkeypatch.setattr(session.llm, "chat", async_model if asynchronous else model)
    session.user_input_provider = lambda *args: "all"
    async def execute(name, *args, **kwargs):
        value = tools[name].execute(*args, **kwargs)
        return await value if inspect.isawaitable(value) else value

    assert "approval_required" in await execute("write_file", "blocked.txt", "not approved")
    assert engine.mode == "user" and not (workspace / "blocked.txt").exists()
    monkeypatch.setattr(session._wf.ctx, "get_context", lambda: [{"role": "user", "content": "用户主会话授权-marker"}])
    child = SimpleNamespace(ctx=SimpleNamespace(get_context=lambda: [
        {"role": "user", "content": "子任务不能冒充用户授权"},
        {"role": "assistant", "content": "准备修改", "reasoning_content": "hidden-secret"}]))
    bind_environment(session, replace(environment_snapshot(session), sandbox_root=Path(workspace / "private")))
    for mode in ("user", "auto", "full-access"):
        engine.set_mode(mode, persist=False)
        session.approval_provider = human
        before_human, before_model = len(approvals), len(reviews)
        assert (await execute("write_file", f"private/{mode}.txt", "scratch"))["ok"]
        assert (len(approvals), len(reviews)) == (before_human, before_model)
        with bind_tool_workflow(child):
            path = f"matrix-{mode}.txt"
            assert (await execute("write_file", path, "before"))["ok"]
            version = _read_version(await execute("read_file", path))
            assert (await execute("edit_file", path, "middle", version, old="before"))["ok"]
            version = _read_version(await execute("read_file", path))
            assert (await execute("search_replace", path, [{"old": "middle", "new": "after"}], version))["ok"]
            assert await execute("shell", "echo approved", timeout=13) == "executed"
        assert (workspace / path).read_text(encoding="utf-8") == "after"
        assert len(approvals) - before_human == (4 if mode == "user" else 0)
        assert len(reviews) - before_model == (4 if mode == "auto" else 0)
    change = approvals[1].payload()["action"]
    assert change["before"] == "before" and change["after"] == "middle"
    assert "-before" in change["diff"] and "+middle" in change["diff"]
    shell = approvals[3].payload()["action"]
    assert shell["command"] == "echo approved" and shell["timeout"] == 13
    assert shell["argv"][0] == shell["interpreter"] and shell["cwd"] == str(workspace)
    assert len({request.request_id for request in approvals}) == len(approvals)
    assert all(set(review) == {"messages"} for review in reviews)
    evidence = reviews[0]["messages"][1]["content"]
    assert "main_history" in evidence and "用户主会话授权-marker" in evidence
    assert "executing_history" in evidence and "子任务不能冒充用户授权" in evidence
    assert "hidden-secret" not in evidence and "action_json" not in evidence
    records = [json.loads(line) for line in engine.log_file.read_text(encoding="utf-8").splitlines()]
    assert {"user", "model", "policy"} <= {row["reviewer"] for row in records}
    assert all("before" not in row and "evidence" not in row for row in records)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_auto_decisions_failures_human_fallback_and_timeout(tmp_path, workspace, monkeypatch, asynchronous):
    """模型拒绝不执行, ask 与格式或调用失败转结构化人工, 超时不能迟到授权"""
    import inspect
    import asyncio
    import time
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    from satrap.core.approval import coordinator as approval
    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    engine = get_plugin_state(session)["engine"]
    engine.set_mode("auto", persist=False)
    human_calls = []
    def human(request):
        human_calls.append(request)
        return ApprovalResult.for_request(request, "allow", "人工已批准", "user")
    variants = ['{"decision":"deny","reason":"未获用户授权"}',
                '{"decision":"ask","reason":"需要确认目标"}', "allow",
                '{"decision":"allow","reason":"ok","extra":true}', RuntimeError("模型离线"), "timeout"]
    for index, value in enumerate(variants):
        monkeypatch.setattr(approval, "_REVIEW_TIMEOUT", 0.01 if value == "timeout" else 1.0)
        def model(**kwargs):
            if isinstance(value, Exception):
                raise value
            if value == "timeout":
                time.sleep(0.04)
                return '{"decision":"allow","reason":"迟到结果"}'
            return value
        async def async_model(**kwargs):
            if value == "timeout":
                await asyncio.sleep(0.04)
                return '{"decision":"allow","reason":"迟到结果"}'
            return model(**kwargs)
        monkeypatch.setattr(session.llm, "chat", async_model if asynchronous else model)
        for with_human in (False, True):
            session.approval_provider = human if with_human else None
            target = workspace / f"fallback-{index}-{with_human}.txt"
            previous = len(human_calls)
            result = tools["write_file"].execute(str(target), "payload")
            result = await result if inspect.isawaitable(result) else result
            denied = index == 0
            assert target.exists() == (with_human and not denied)
            assert len(human_calls) - previous == int(with_human and not denied)
            if not target.exists():
                assert ("approval_denied" if denied else "approval_required") in result
                if value == "timeout":
                    assert "超时" in result


@pytest.mark.parametrize("late", [False, True])
def test_sync_review_checks_deadline_when_result_is_already_queued(monkeypatch, late):
    """等待方延迟调度后, 已入队的迟到批准仍被拒绝, 及时结果仍可返回"""
    from satrap.core.approval import coordinator as approval
    import threading

    clock = [0.0]
    original_thread = threading.Thread

    class FinishedBeforeWait(original_thread):
        def start(self):
            super().start()
            self.join(1)
            assert not self.is_alive()

    def review(**kwargs):
        clock[0] = 0.04 if late else 0.005
        return "approved"

    monkeypatch.setattr(approval, "monotonic", lambda: clock[0])
    monkeypatch.setattr(approval, "_REVIEW_TIMEOUT", 0.01)
    monkeypatch.setattr(approval.threading, "Thread", FinishedBeforeWait)
    if late:
        with pytest.raises(TimeoutError, match="模型审批超时"):
            approval._sync_review(review, [])
    else:
        assert approval._sync_review(review, []) == "approved"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("drift", ["file", "created", "mode", "disabled", "sandbox", "replay", "untyped", "turn"])
async def test_approval_cannot_authorize_changed_actions(tmp_path, workspace, asynchronous, drift):
    """文件变化, 权限版本变化, 禁用或审批回放均不得执行"""
    import inspect
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    engine = get_plugin_state(session)["engine"]
    session.recovery_origin = {"turn_id": 1, "variant_index": 0}
    target = workspace / "drift.txt"
    if drift != "created":
        target.write_text("original", encoding="utf-8")
    tool = tools["write_file"]
    def provider(request):
        if drift in {"file", "created"}:
            target.write_text("external", encoding="utf-8")
        elif drift == "mode":
            engine.set_mode("full-access", persist=False)
            engine.set_mode("user", persist=False)
        elif drift == "disabled":
            tool.disable()
        elif drift == "sandbox":
            bind_environment(session, replace(environment_snapshot(session), sandbox_root=Path(workspace / "other")))
        elif drift == "replay":
            from dataclasses import replace
            return ApprovalResult.for_request(replace(request, request_id="other"), "allow", "重放", "user")
        elif drift == "untyped":
            return "y"
        elif drift == "turn":
            session.recovery_origin = {"turn_id": 2, "variant_index": 0}
        return ApprovalResult.for_request(request, "allow", "本次批准", "user")
    session.approval_provider = provider
    version = None
    if drift != "created":
        page = tools["read_file"].execute(str(target))
        version = _read_version(await page if inspect.isawaitable(page) else page)
    value = tool.execute(str(target), "should-never-write", append=True, read_version=version)
    result = await value if inspect.isawaitable(value) else value
    assert isinstance(result, str) or not result["ok"], result
    assert target.read_text(encoding="utf-8") == ("external" if drift in {"file", "created"} else "original")


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_full_access_outside_workspace_and_plan_override(tmp_path, workspace, asynchronous):
    """full-access 文件工具可显式访问工作区外, 保留硬保护和计划模式"""
    import inspect
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    engine = get_plugin_state(session)["engine"]
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "test.txt"
    async def execute(name, *args):
        value = tools[name].execute(*args)
        return await value if inspect.isawaitable(value) else value
    assert "越出工作区" in (await execute("write_file", str(target), "external-content"))["error"]
    engine.set_mode("full-access", persist=False)
    assert (await execute("write_file", str(target), "external-content"))["ok"]
    assert "external-content" in await execute("read_file", str(target))
    assert "test.txt" in await execute("list_dir", str(outside))
    assert "test.txt" in await execute("glob_files", str(outside / "*.txt"))
    assert "external-content" in await execute("grep_files", "external-content", str(outside))
    assert "受保护" in (await execute("write_file", str(outside / ".env"), "blocked"))["error"]
    engine.set_plan_mode(True)
    assert "计划模式" in (await execute("write_file", str(target), "blocked"))["error"]
    assert target.read_text(encoding="utf-8") == "external-content"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_named_approval_model_uses_host_configuration(tmp_path, workspace, monkeypatch, asynchronous):
    """专用审批模型来自宿主模型表, 不把调用转给主 Agent"""
    from types import SimpleNamespace
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    from satrap.core.approval import coordinator as approval
    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    engine = get_plugin_state(session)["engine"]
    engine.set_mode("auto", persist=False)
    engine.approval_model = "reviewer"
    config, seen = object(), []
    def lookup(name):
        assert name == "reviewer"
        return config
    def chat(**kwargs):
        seen.append(kwargs)
        return '{"decision":"allow","reason":"指定审批模型确认"}'
    async def async_chat(**kwargs):
        return chat(**kwargs)
    session.plugin_model_manager = SimpleNamespace(has_config=lambda target, name: (target, name) == ("llm", "reviewer"), get_llm_config=lookup)
    def build(value, *, async_):
        assert value is config and async_ == asynchronous
        return SimpleNamespace(chat=async_chat if asynchronous else chat)
    monkeypatch.setattr(approval, "build_llm_from_config", build)
    value = tools["write_file"].execute("named.txt", "approved")
    result = await value if asynchronous else value
    assert result["ok"] and len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_real_subagent_inherits_mode_and_supplies_its_own_evidence(tmp_path, workspace, monkeypatch, asynchronous):
    """真实子代理循环共享同一引擎, 独立审查同时看到主用户授权与子任务"""
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    engine = get_plugin_state(session)["engine"]
    seen, results = [], []
    stage = [0]
    def call(messages, **kwargs):
        stage[0] += 1
        if stage[0] in {1, 5}:
            return LLMCallResponse(type="tools_call", content="", tool_calls=[
                {"name": "subagent", "id": f"sub-{stage[0]}", "arguments": {
                    "task": "独立子任务-marker", "tools": ["read_file", "write_file"], "max_turns": 4,
                }}])
        if stage[0] == 6:
            return LLMCallResponse(type="tools_call", content="", tool_calls=[
                {"name": "read_file", "id": "read-child", "arguments": {"path": "child.txt"}}])
        if stage[0] in {2, 7}:
            arguments = {"path": "child.txt", "content": "child-result"}
            if stage[0] == 7:
                arguments["read_version"] = _read_version(messages[-1]["content"])
            return LLMCallResponse(type="tools_call", content="", tool_calls=[
                {"name": "write_file", "id": f"call-{stage[0]}", "arguments": arguments}])
        if stage[0] in {3, 8}:
            results.append(messages[-1]["content"])
            return LLMCallResponse(type="answer", content="子任务结束")
        return LLMCallResponse(type="answer", content="主任务结束")
    def review(**kwargs):
        seen.append(kwargs["messages"][1]["content"])
        return '{"decision":"allow","reason":"主用户已授权"}'
    async def async_call(messages, **kwargs):
        return call(messages, **kwargs)
    async def async_review(**kwargs):
        return review(**kwargs)
    monkeypatch.setattr(session.llm, "call", async_call if asynchronous else call)
    monkeypatch.setattr(session.llm, "chat", async_review if asynchronous else review)
    engine.set_mode("auto", persist=False)
    value = session.run("真实用户授权-marker")
    assert (await value if asynchronous else value) == "主任务结束"
    assert (workspace / "child.txt").read_text(encoding="utf-8") == "child-result"
    assert len(seen) == 1
    assert all(marker in seen[0] for marker in ("main_history", "真实用户授权-marker", "executing_history", "独立子任务-marker")), seen[0]
    engine.set_mode("user", persist=False)
    (workspace / "child.txt").write_text("original", encoding="utf-8")
    value = session.run("真实用户授权-marker")
    assert (await value if asynchronous else value) == "主任务结束"
    assert "approval_required" in str(results[-1])
    assert (workspace / "child.txt").read_text(encoding="utf-8") == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_task_workspace_diff_tracks_real_main_and_worker_writes(tmp_path, workspace, monkeypatch, asynchronous):
    """真实的主代理和执行子代理共用任务 ID, 不纳入外部文件或其他轮次"""
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state

    session = await _make_async_session(tmp_path) if asynchronous else _make_session(tmp_path)
    tools = await _async_tools(session) if asynchronous else _install_tools(session)
    get_plugin_state(session)["engine"].set_mode("full-access", persist=False)
    (workspace / "external.txt").write_text("外部写入", encoding="utf-8")
    queries: list[dict[str, Any]] = []
    writes: list[dict[str, Any]] = []
    replies = iter([
        ("write_file", {"path": "main.txt", "content": "main"}),
        ("subagent", {"role": "worker", "task": "写入子任务文件", "tools": ["write_file"]}),
        ("write_file", {"path": "child.txt", "content": "child"}),
        None,
        ("workspace_diff", {"scope": "task"}),
        None,
        ("workspace_diff", {"scope": "task"}),
        None,
    ])
    calls = 0

    def call(messages, **kwargs):
        """模拟主轮、嵌套执行和另一个新轮次, 捕获工具的真实回执"""
        nonlocal calls
        calls += 1
        if calls in (2, 4):
            writes.append(json.loads(messages[-1]["content"]))
        if calls in (6, 8):
            queries.append(json.loads(messages[-1]["content"]))
        step = next(replies)
        if step is None:
            return LLMCallResponse(type="answer", content="结束")
        name, arguments = step
        return LLMCallResponse(type="tools_call", content="", tool_calls=[
            {"name": name, "id": f"step-{calls}", "arguments": arguments},
        ])

    async def async_call(messages, **kwargs):
        """将同一脚本用于异步工具工作流"""
        return call(messages, **kwargs)

    monkeypatch.setattr(session.llm, "call", async_call if asynchronous else call)
    for message in ("开始任务", "另一个任务"):
        result = session.run(message)
        assert (await result if asynchronous else result) == "结束"
    first, second = queries
    assert first["scope"] == second["scope"] == "task"
    assert first["task_id"] == writes[0]["task_id"] == writes[1]["task_id"]
    assert second["task_id"] != first["task_id"] and second["changes"] == []
    assert [(row["path"], row["actor"], row["after_sha256"]) for row in first["changes"]] == [
        ("main.txt", "main", sha256(b"main").hexdigest()),
        ("child.txt", "subagent", sha256(b"child").hexdigest()),
    ]
    result = tools["workspace_diff"].execute(scope="task", task_id=first["task_id"], path="child.txt")
    history = json.loads(await result if asynchronous else result)
    assert history["changes"] == [first["changes"][1]]
    assert not (workspace / ".git").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_recovered_turn_reuses_task_file_changes_without_replaying_write(tmp_path, workspace, monkeypatch, asynchronous):
    """恢复后的查询沿用原执行 ID, 已完成的写步骤只记录一次"""
    model = _FakeAsyncLLM() if asynchronous else _FakeLLM()
    kind = AsyncSimpleSession if asynchronous else SimpleSession
    session = kind("recover-changes", model, db_path=str(tmp_path / "recovery.db"), recoverable=True)
    if isinstance(session, AsyncSimpleSession):
        await session.initialize()
    for tool in get_tools(session, {"workspace_root": str(workspace), "sandbox_root": str(workspace)}):
        session.add_tool(tool)
    replies = iter([
        ("write_file", {"path": "first.txt", "content": "first"}),
        RuntimeError("临时模型失败"),
        ("workspace_diff", {"scope": "task"}),
        None,
    ])
    observed: list[dict[str, Any]] = []

    def call(messages, **kwargs):
        """写入后让模型暂时失败, 恢复后查询持久任务清单"""
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        if response is None:
            observed.append(json.loads(messages[-1]["content"]))
            return LLMCallResponse(type="answer", content="已恢复")
        name, arguments = response
        return LLMCallResponse(type="tools_call", content="", tool_calls=[
            {"name": name, "id": name, "arguments": arguments},
        ])

    async def async_call(messages, **kwargs):
        """让异步会话复用同一故障脚本"""
        return call(messages, **kwargs)

    monkeypatch.setattr(model, "call", async_call if asynchronous else call)
    with pytest.raises(RuntimeError, match="临时模型失败"):
        if isinstance(session, AsyncSimpleSession):
            await session.run("开始")
        else:
            session.run("开始")
    if isinstance(session, AsyncSimpleSession):
        task_id = (await session.list_runs())[0]["id"]
        assert await session.resume_run(task_id) == "已恢复"
    else:
        task_id = session.list_runs()[0]["id"]
        assert session.resume_run(task_id) == "已恢复"
    assert observed[0]["task_id"] == task_id
    assert [row["path"] for row in observed[0]["changes"]] == ["first.txt"]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_subagent_rechecks_parent_tools_and_restricts_roles(tmp_path: Path, asynchronous: bool) -> None:
    """子代理只公布角色允许的工具, 父会话撤销或替换工具后不能继续使用旧对象"""
    from satrap.expend.tools.agent import AsyncSubAgent, SubAgent

    if asynchronous:
        session = await _make_async_session(tmp_path)
        session.add_tool(AsyncSubAgent(session.llm, session.tools_manager))
        agent_type = tools_mod._AsyncCodingSubAgent
    else:
        session = _make_session(tmp_path)
        _install_tools(session)
        session.add_tool(SubAgent(session.llm, session.tools_manager))
        agent_type = tools_mod._CodingSubAgent
    parent = session.tools_manager
    explorer = agent_type(session.llm, parent, "", role="explore")
    worker = agent_type(session.llm, parent, "")
    assert set(explorer.tools_manager.tools) == {"read_file", "list_dir", "glob_files", "grep_files"}
    assert {"write_file", "shell"} <= worker.tools_manager.tools.keys()
    assert {"subagent", "sub_agent", "subagent_control"}.isdisjoint(worker.tools_manager.tools)
    for arguments in (
        {"task": "检查", "role": "explore", "tools": ["write_file"]},
        {"task": "检查", "tools": ["subagent"]},
        {"task": "检查", "tools": ["sub_agent"]},
        {"task": "检查", "tools": ["missing"]},
        {"task": ["第一项", "第二项"], "role": "worker"},
        {"task": ["第一项", " "]},
    ):
        result = parent.execute_tool("subagent", arguments)
        assert (await result if asynchronous else result)["error_type"] == "invalid_arguments"

    scoped = agent_type(session.llm, parent, "", ["list_dir"], role="explore")
    parent.effectiveness_guard = lambda name: name != "list_dir"
    assert not scoped.tools_manager.get_tools_definitions()
    rejected = scoped.tools_manager.execute_tool("list_dir", {})
    assert (await rejected if asynchronous else rejected)["error_type"] == "disabled"
    result = parent.execute_tool("subagent", {"task": "检查", "tools": ["list_dir"]})
    assert (await result if asynchronous else result)["error_type"] == "invalid_arguments"

    parent.effectiveness_guard = None
    assert scoped.tools_manager.get_tools_definitions()
    parent.tools.pop("list_dir")
    assert not scoped.tools_manager.get_tools_definitions()
    rejected = scoped.tools_manager.execute_tool("list_dir", {})
    assert (await rejected if asynchronous else rejected)["error_type"] == "disabled"


@pytest.mark.parametrize("execution", ["sync", "async", "background"])
async def test_subagent_accepts_32_tasks_and_three_hour_timeout(tmp_path: Path, execution: str) -> None:
    """通过实际工具管理器验证批量上限, 执行时限和后台任务序号"""
    if execution == "sync":
        sync_session = _make_session(tmp_path)
        _install_tools(sync_session)
    else:
        async_session = await _make_async_session(tmp_path)

    async def submit(arguments: dict[str, Any]) -> dict[str, Any]:
        """用当前会话工具管理器提交委派参数"""
        if execution == "sync":
            return sync_session.tools_manager.execute_tool("subagent", arguments)
        return await async_session.tools_manager.execute_tool("subagent", arguments)

    tasks = [f"调研项 {index}" for index in range(1, 33)]
    arguments = {"task": tasks, "timeout_seconds": 10_800}
    if execution == "background":
        arguments["background"] = True
    assert (await submit({**arguments, "task": [*tasks, "超出批量上限"]}))["error_type"] == "invalid_arguments"
    assert (await submit({**arguments, "timeout_seconds": 10_801}))["error_type"] == "invalid_arguments"

    result = await submit(arguments)
    assert result["ok"], result
    if execution == "background":
        manager = async_session.tools_manager
        job = {"job_id": result["job_id"]}
        last = await manager.execute_tool("subagent_control", {**job, "operation": "status", "index": 32})
        assert last["ok"] and last["results"][0]["index"] == 32
        invalid = await manager.execute_tool("subagent_control", {**job, "operation": "status", "index": 33})
        assert invalid["error_type"] == "invalid_arguments"
        result = await manager.execute_tool("subagent_control", {**job, "operation": "wait"})
    assert result["ok"], result
    assert [(item["index"], item["task"]) for item in result["results"]] == list(enumerate(tasks, 1))
    assert {item["status"] for item in result["results"]} == {"completed"}


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_subagent_role_models_and_advance_worker_exposure(tmp_path: Path, monkeypatch, asynchronous: bool) -> None:
    """从真实插件安装校验三种角色的模型、工具范围和重装后的历史模型"""
    from inspect import isawaitable
    from satrap.core.framework.BackGroundManager import ModelConfigManager
    from satrap.core.type.model_config import LLMConfig

    parent = _FakeAsyncLLM() if asynchronous else _FakeLLM()
    parent.model = "parent"
    kind = AsyncSimpleSession if asynchronous else SimpleSession
    session = kind("role-models", parent, db_path=str(tmp_path / "chat.db"))
    if isinstance(session, AsyncSimpleSession):
        await session.initialize()
    models = ModelConfigManager(tmp_path / "models.json", auto_create=False)
    for name in ("explore", "worker", "advance"):
        models.set_llm_config(LLMConfig(model=f"{name}-llm", api_key="fixture"), name)
    session.plugin_model_manager = models
    clients = {}

    def build_client(model_kind, config, *, async_):
        """记录宿主实际构造的模型客户端并返回离线替身"""
        assert model_kind == "llm" and async_ == asynchronous
        client = _FakeAsyncLLM() if async_ else _FakeLLM()
        client.model = config.model
        clients[config.model] = client
        return client

    monkeypatch.setattr("satrap.edictum.plugin.resources.build_model_client", build_client)
    plugin_dir = Path(__file__).resolve().parents[2] / "satrap" / "expend" / "plugins" / "satrap_coding"
    config = {
        "workspace_root": str(tmp_path), "subagent_explore_model": "explore", "subagent_worker_model": "worker",
        "subagent_advance_worker_model": "advance", "subagent_advance_worker_enabled": True,
    }

    async def finish(value):
        """在同一验收中调用同步与异步的正常工具入口"""
        return await value if isawaitable(value) else value

    def roles():
        """读取主代理实际看到的工具定义"""
        tool = next(row["function"] for row in session.tools_manager.get_tools_definitions()
                    if row["function"]["name"] == "subagent")
        return tool["parameters"]["properties"]["role"]["enum"]

    await finish(session.install_plugin(str(plugin_dir), config))
    assert roles() == ["explore", "worker", "advance_worker"]
    results = {}
    for role, name in (("explore", "explore"), ("worker", "worker"), ("advance_worker", "advance")):
        result = await finish(session.tools_manager.execute_tool("subagent", {"role": role, "task": "检查角色模型"}))
        assert (result["role"], result["model_config"], result["model"]) == (role, name, f"{name}-llm"), result
        results[role] = result
    assert not parent.calls
    role_tools = {name: {row["function"]["name"] for row in client.calls[-1]["tools"]}
                  for name, client in clients.items()}
    assert role_tools["worker-llm"] == role_tools["advance-llm"]
    assert "write_file" in role_tools["worker-llm"] and "write_file" not in role_tools["explore-llm"]
    invalid = await finish(session.tools_manager.execute_tool("subagent", {"role": "advance_worker", "task": ["执行"]}))
    assert invalid["error_type"] == "invalid_arguments"
    if asynchronous:
        invalid = await session.tools_manager.execute_tool("subagent", {
            "role": "advance_worker", "task": "执行", "background": True,
        })
        assert invalid["error_type"] == "invalid_arguments"

    assert await finish(session.uninstall_plugin("satrap_coding"))
    clients.clear()
    assert models.remove_llm_config("advance")
    await finish(session.install_plugin(str(plugin_dir), {
        **config, "subagent_advance_worker_enabled": False,
        "subagent_advance_worker_model": "worker", "subagent_worker_model": "",
    }))
    assert roles() == ["explore", "worker"]
    invalid = await finish(session.tools_manager.execute_tool("subagent", {"role": "advance_worker", "task": "执行"}))
    assert invalid["error_type"] == "invalid_arguments"
    old = results["advance_worker"]
    followup_args = {
        "operation": "message", "agent_id": old["agent_id"], "instructions": "继续这项工作",
    }
    missing = await finish(session.tools_manager.execute_tool("subagent_control", followup_args))
    assert missing["error_type"] == "model_unavailable", missing
    before = await finish(session.tools_manager.execute_tool("subagent_control", {
        "operation": "status", "agent_id": old["agent_id"],
    }))
    assert before["status"] == "completed" and before["run_id"] == old["run_id"]
    models.set_llm_config(LLMConfig(model="advance-llm", api_key="fixture"), "advance")
    followup = await finish(session.tools_manager.execute_tool("subagent_control", followup_args))
    assert followup["model_config"] == "advance" and followup["run_id"] != old["run_id"]
    assert clients["advance-llm"].calls
    await finish(session.tools_manager.execute_tool("subagent", {"role": "worker", "task": "沿用父会话模型"}))
    assert parent.calls
    assert await finish(session.uninstall_plugin("satrap_coding"))


@pytest.mark.parametrize("configured_limit", [None, 2, 4], ids=["default", "lower", "higher"])
async def test_async_subagent_batches_share_slots_and_preserve_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_limit: int | None,
) -> None:
    """异步运行同一会话的多批任务, 共享并发名额并按输入顺序返回"""
    import asyncio

    session = AsyncSimpleSession("conv-a", _FakeAsyncLLM(), db_path=str(tmp_path / "chat.db"), enable_checkpoint=True)
    await session.initialize()
    plugin_dir = Path(__file__).resolve().parents[2] / "satrap" / "expend" / "plugins" / "satrap_coding"
    config: dict[str, Any] = {"workspace_root": str(tmp_path)}
    if configured_limit is not None:
        config["subagent_max_concurrency"] = configured_limit
    await session.install_plugin(str(plugin_dir), config)
    expected_peak = 3 if configured_limit is None else configured_limit
    entered: list[str] = []
    completed: list[str] = []
    saturated = asyncio.Event()
    release = asyncio.Event()
    second_completed = asyncio.Event()
    active = 0
    peak = 0

    async def respond(messages, **kwargs):
        """控制各项完成顺序, 并记录模型看到的工具范围"""
        nonlocal active, peak
        task = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        assert {row["function"]["name"] for row in kwargs["tools"]} == {"read_file", "list_dir", "glob_files", "grep_files"}
        active += 1
        peak = max(peak, active)
        entered.append(task)
        if active == expected_peak:
            saturated.set()
        try:
            await release.wait()
            if task == "第一项":
                await second_completed.wait()
            completed.append(task)
            if task == "第二项":
                second_completed.set()
            return LLMCallResponse(type="answer", content=f"完成{task}")
        finally:
            active -= 1

    monkeypatch.setattr(session.llm, "call", respond)
    manager = session.tools_manager
    batches = asyncio.gather(
        manager.execute_tool("subagent", {"task": ["第一项", "第二项", "第三项"]}),
        manager.execute_tool("subagent", {"task": ["第四项", "第五项"]}),
    )
    try:
        await asyncio.wait_for(saturated.wait(), timeout=3)
        background = await manager.execute_tool("subagent", {"task": ["第六项", "第七项"], "background": True})
        await asyncio.sleep(0)
        assert len(entered) == peak == expected_peak
        cancelled = await manager.execute_tool("subagent_control", {
            "operation": "cancel", "job_id": background["job_id"], "index": 2,
        })
        assert cancelled["status"] == "cancelling"
    finally:
        release.set()
        first, second = await asyncio.wait_for(batches, timeout=3)
    assert completed.index("第二项") < completed.index("第一项") and peak == expected_peak
    background = await manager.execute_tool("subagent_control", {"operation": "wait", "job_id": background["job_id"]})
    assert [item["status"] for item in background["results"]] == ["completed", "cancelled"]
    assert "第六项" in entered and "第七项" not in entered
    for batch, tasks in ((first, ["第一项", "第二项", "第三项"]), (second, ["第四项", "第五项"])):
        assert batch["ok"] is True and batch["role"] == "explore"
        assert [(item["index"], item["task"], item["status"], item["summary"]) for item in batch["results"]] == [
            (index, task, "completed", f"完成{task}")
            for index, task in enumerate(tasks, 1)
        ]
        assert len({item["agent_id"] for item in batch["results"]}) == len(tasks)
        assert len({item["run_id"] for item in batch["results"]}) == len(tasks)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_subagent_explore_timeout_and_failure_are_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asynchronous: bool) -> None:
    """同步在步骤边界检查时限, 异步取消超时任务, 其余条目保留各自结果"""
    import asyncio
    from satrap.core.framework.Base.execution import engine
    from satrap.core.type.model import LLMErrorInfo
    from satrap.expend.plugins.satrap_coding.tools import subagent as subagent_module

    seen: list[str] = []
    ticks = 10.0
    cancelled = False

    def model_response(messages):
        """生成可控的成功、失败和同步超时"""
        nonlocal ticks
        task = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        seen.append(task)
        if task == "超时":
            ticks += 2
            return LLMCallResponse(type="answer", content="过时的结果")
        if task == "失败":
            return LLMCallResponse(type="error", content="", error_info=LLMErrorInfo("model_call_failed", "测试模型失败"))
        return LLMCallResponse(type="answer", content="正常结果")

    async def async_response(messages, **kwargs):
        """在超时时等待框架的任务取消"""
        nonlocal cancelled
        task = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        if task == "超时":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
        return model_response(messages)

    if asynchronous:
        session = await _make_async_session(tmp_path)
        monkeypatch.setattr(session.llm, "call", async_response)
    else:
        session = _make_session(tmp_path)
        _install_tools(session)
        monkeypatch.setattr(session.llm, "call", lambda messages, **kwargs: model_response(messages))
        for module in (engine, subagent_module, sync_interaction):
            monkeypatch.setattr(module, "monotonic", lambda: ticks)
    result = session.tools_manager.execute_tool("subagent", {"task": ["超时", "失败", "成功"], "timeout_seconds": 1})
    batch = await result if asynchronous else result
    assert batch["ok"] is False
    assert [item["status"] for item in batch["results"]] == ["timed_out", "failed", "completed"]
    assert "测试模型失败" in batch["results"][1]["error"]
    assert batch["results"][2]["summary"] == "正常结果"
    if asynchronous:
        assert cancelled
    else:
        assert seen == ["超时", "失败", "成功"]


async def test_background_subagent_outlives_parent_and_controls_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """主轮次完成后仍能管理后台任务, 等待超时与取消只影响指定操作和子任务"""
    import asyncio
    from satrap.core.call_context import bind_call_origin, current_call_origin, current_tool_workflow
    from satrap.core.type.conversation import CallOrigin

    session = await _make_async_session(tmp_path)
    manager = session.tools_manager
    origin = CallOrigin("adapter", "bot", "group", "room", "author", "message-1", "turn-1")
    entered: asyncio.Queue[str] = asyncio.Queue()
    release = asyncio.Event()
    cancelling = asyncio.Event()
    finish_cancel = asyncio.Event()
    events: list[tuple[str, str]] = []
    session.subagent_job_notifier = lambda job_id, status: events.append((job_id, status))
    job_id = ""

    async def respond(messages, **kwargs):
        """模拟主代理继续回答与后台探索分别执行"""
        nonlocal job_id
        task = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        if task == "发起后台调研":
            if messages[-1]["role"] != "tool":
                return LLMCallResponse(type="tools_call", content="", tool_calls=[{
                    "name": "subagent", "id": "background", "arguments": {"task": ["保留", "取消"], "background": True},
                }])
            result = json.loads(messages[-1]["content"])
            assert result["status"] == "queued"
            job_id = result["job_id"]
            return LLMCallResponse(type="answer", content="主代理已继续")
        assert current_call_origin() is None and current_tool_workflow() is None
        entered.put_nowait(task)
        try:
            await release.wait()
            return LLMCallResponse(type="answer", content="调研结果")
        except asyncio.CancelledError:
            cancelling.set()
            await finish_cancel.wait()
            raise

    monkeypatch.setattr(session.llm, "call", respond)
    with bind_call_origin(origin):
        assert await asyncio.wait_for(session.run("发起后台调研"), 5) == "主代理已继续"
    assert {await asyncio.wait_for(entered.get(), 5) for _ in range(2)} == {"保留", "取消"}
    with bind_call_origin(replace(origin, actor_id="other")):
        unavailable = await manager.execute_tool("subagent_control", {"operation": "status", "job_id": job_id})
        assert unavailable["ok"] is False

    async def control(operation: str, **options: Any) -> dict[str, Any]:
        """从同一发起者的后续轮次调用控制工具"""
        with bind_call_origin(replace(origin, source_message_id="message-2", request_id="turn-2")):
            return await manager.execute_tool("subagent_control", {"operation": operation, "job_id": job_id, **options})

    waited = await control("wait", timeout_seconds=1)
    assert waited["wait_timed_out"] is True and waited["status"] == "running"
    requested = await control("cancel", index=2)
    assert requested["status"] == "cancelling" and requested["cancel_requested"] is True
    await asyncio.wait_for(cancelling.wait(), 5)
    repeated = await control("cancel", index=2)
    assert repeated["cancel_requested"] is False and repeated["reason"] == "already_cancelling"
    assert (await control("status", index=2))["status"] == "cancelling"
    release.set()
    assert (await control("wait", index=1))["results"][0]["summary"] == "调研结果"
    assert events == []
    finish_cancel.set()
    result = await control("wait")
    assert result["status"] == "partial"
    assert [item["status"] for item in result["results"]] == ["completed", "cancelled"]
    assert events == [(job_id, "partial")]


async def test_background_subagent_applies_followups_at_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """模型轮次之间读取补充指令, 最终回答期间收到的指令和后续接续均保留历史"""
    import asyncio

    session = await _make_async_session(tmp_path)
    manager = session.tools_manager
    entered: asyncio.Queue[int] = asyncio.Queue()
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    history: list[list[dict[str, Any]]] = []

    async def respond(messages, **kwargs):
        """在第一个工具步骤与首次最终回答之前留下投递时间窗"""
        history.append(messages)
        step = len(history)
        entered.put_nowait(step)
        if step == 1:
            await release_first.wait()
            return LLMCallResponse(type="tools_call", content="", tool_calls=[{
                "name": "list_dir", "id": "read-dir", "arguments": {},
            }])
        if step == 2:
            await release_second.wait()
        return LLMCallResponse(type="answer", content=f"回答-{step}")

    monkeypatch.setattr(session.llm, "call", respond)
    job = await manager.execute_tool("subagent", {"task": "原任务", "background": True})

    async def control(operation: str, **options: Any) -> dict[str, Any]:
        """操作同一个后台子会话"""
        return await manager.execute_tool("subagent_control", {"operation": operation, "job_id": job["job_id"], **options})

    assert await asyncio.wait_for(entered.get(), 5) == 1
    queued = await control("message", instructions="补充甲")
    assert queued["status"] == "running" and queued["message"]["status"] == "queued"
    assert (await control("message", instructions="补充乙"))["status"] == "running"
    release_first.set()
    assert await asyncio.wait_for(entered.get(), 5) == 2
    assert (await control("status"))["results"][0]["messages"][0] == {
        "message_id": queued["message"]["message_id"], "status": "applied",
    }
    assert [message["role"] for message in history[1][-3:]] == ["tool", "user", "user"]
    assert [message["content"].splitlines()[-1] for message in history[1][-2:]] == ["补充甲", "补充乙"]
    await control("message", instructions="模型返回前补充")
    release_second.set()
    assert (await control("wait"))["results"][0]["summary"] == "回答-3"
    assert await asyncio.wait_for(entered.get(), 5) == 3
    assert any(message.get("content") == "回答-2" for message in history[2])
    assert "模型返回前补充" in history[2][-1]["content"]
    assert (await control("message", instructions="收尾后继续"))["status"] == "queued"
    assert (await control("wait"))["results"][0]["summary"] == "回答-4"
    assert await asyncio.wait_for(entered.get(), 5) == 4
    assert any(message.get("content") == "回答-3" for message in history[3])
    assert "收尾后继续" in history[3][-1]["content"]


async def test_uninstall_coding_waits_for_background_file_operation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """通过目录安装的插件卸载时等待已开始的工作线程, 且关闭后不发布终态"""
    import asyncio
    from threading import Event

    session = AsyncSimpleSession("unload", _FakeAsyncLLM(), db_path=str(tmp_path / "chat.db"))
    await session.initialize()
    plugin_dir = Path(tools_mod.__file__).resolve().parents[1]
    await session.install_plugin(str(plugin_dir), {"workspace_root": str(tmp_path)})
    manager = session.tools_manager
    control = manager.tools["subagent_control"]
    entered = asyncio.Event()
    release = Event()
    events: list[tuple[str, str]] = []
    session.subagent_job_notifier = lambda job_id, status: events.append((job_id, status))
    loop = asyncio.get_running_loop()

    def search(*args: Any) -> str:
        """在另一个线程中等待测试释放工作区操作"""
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return "搜索结束"

    async def respond(messages, **kwargs):
        """触发会在线程内执行的目录搜索"""
        return LLMCallResponse(type="tools_call", content="", tool_calls=[{
            "name": "list_dir", "id": "unload-search", "arguments": {},
        }])

    monkeypatch.setattr(manager.tools["list_dir"], "_execute", search)
    monkeypatch.setattr(session.llm, "call", respond)
    job = await manager.execute_tool("subagent", {"task": "扫描工作区", "background": True})
    await asyncio.wait_for(entered.wait(), 5)
    try:
        uninstall = asyncio.create_task(session.uninstall_plugin("satrap_coding"))
        await asyncio.sleep(0)
        assert "subagent" not in manager.tools
        assert not uninstall.done()
    finally:
        release.set()
    assert await asyncio.wait_for(uninstall, 5)
    assert events == [] and not hasattr(session, "_coding_plugin_state")
    assert (await control.execute("status", job["job_id"]))["ok"] is False


async def test_background_subagent_cannot_use_parent_external_file_access(tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """后台读取在宿主全权限模式中仍限制到会话目录, 并且不发起父轮次审批"""
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state

    session = await _make_async_session(tmp_path)
    manager = session.tools_manager
    engine = get_plugin_state(session)["engine"]
    engine.set_mode("full-access", persist=False)
    approval = AsyncMock()
    session.approval_provider = approval
    outside = tmp_path / "outside.txt"
    outside.write_text("external-marker", encoding="utf-8")
    (workspace / "inside.txt").write_text("workspace-marker", encoding="utf-8")
    seen: list[str] = []

    async def respond(messages, **kwargs):
        """尝试读取会话内外文件, 并尝试列举外部目录"""
        if messages[-1]["role"] != "tool":
            return LLMCallResponse(type="tools_call", content="", tool_calls=[
                {"name": "read_file", "id": "inside", "arguments": {"path": "inside.txt"}},
                {"name": "read_file", "id": "outside", "arguments": {"path": str(outside)}},
                {"name": "list_dir", "id": "external-dir", "arguments": {"path": str(tmp_path)}},
            ])
        seen.extend(message["content"] for message in messages if message["role"] == "tool")
        return LLMCallResponse(type="answer", content="调研结束")

    monkeypatch.setattr(session.llm, "call", respond)
    job = await manager.execute_tool("subagent", {"task": "检查文件", "background": True})
    result = await manager.execute_tool("subagent_control", {"operation": "wait", "job_id": job["job_id"]})
    assert result["status"] == "completed"
    assert len(seen) == 3 and "workspace-marker" in seen[0]
    assert "后台探索只能读取" in seen[1] and "external-marker" not in seen[1]
    assert "错误" in seen[2] and "outside.txt" not in seen[2]
    approval.assert_not_called()


@pytest.mark.parametrize("should_cancel", [False, True])
async def test_background_shell_launches_after_approval_and_reports_on_exit(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch, should_cancel: bool,
) -> None:
    """通过真实进程验证审批、活跃输出、显式等待和取消后的终态通知"""
    import asyncio
    import sys
    from satrap.core.type.plugin.background import BackgroundJobNotice

    async def wait_for_live_output(job_id: str) -> dict[str, Any]:
        """
        等到后台命令已输出首行但还未退出

        参数:
        - job_id: 要查询的真实后台命令
        """
        async with asyncio.timeout(5):
            while True:
                live = await control("output", job_id)
                if "正在运行" in live["stdout"]:
                    return live
                await asyncio.sleep(0.01)

    session = await _make_async_session(tmp_path)
    manager = session.tools_manager
    approved = asyncio.Event()
    approval_started = asyncio.Event()
    release = workspace / "release"
    started = workspace / "started"
    notices: list[BackgroundJobNotice] = []
    session.background_job_notifier = notices.append
    code = (
        "from pathlib import Path\nimport sys, time\n"
        "Path(sys.argv[1]).touch()\nprint('正在运行', flush=True)\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(0.01)\nprint('执行结束', flush=True)\n"
    )
    argv = [sys.executable, "-I", "-u", "-X", "utf8", "-c", code, str(started), str(release)]
    monkeypatch.setattr(async_interaction, "_prepare_shell", lambda *args: (argv, RiskLevel.WRITE, "测试后台命令"))

    async def approve(request: ApprovalRequest) -> ApprovalResult:
        """
        等待测试允许启动并回填原审批请求

        参数:
        - request: 发起轮次的精确审批请求
        """
        assert "后台运行" in request.description
        approval_started.set()
        await approved.wait()
        return ApprovalResult.for_request(request, "allow", "测试批准", "user")

    async def control(operation: str, job_id: str) -> dict[str, Any]:
        """
        调用会话控制工具

        参数:
        - operation: 任务控制操作
        - job_id: 后台任务标识
        """
        return await manager.execute_tool("shell_control", {"operation": operation, "job_id": job_id})

    session.approval_provider = approve
    launch = asyncio.create_task(manager.execute_tool("shell", {"command": "test", "background": True, "timeout": 10}))
    try:
        await asyncio.wait_for(approval_started.wait(), 5)
        assert not started.exists() and not launch.done()
        approved.set()
        result = await asyncio.wait_for(launch, 5)
        assert result["ok"] is True and result["status"] == "running"
        live = await wait_for_live_output(result["job_id"])
        assert live["status"] == "running" and notices == []
        if should_cancel:
            assert (await control("cancel", result["job_id"]))["status"] == "cancelling"
        else:
            release.touch()
        final = await asyncio.wait_for(control("wait", result["job_id"]), 5)
        assert final["status"] == ("cancelled" if should_cancel else "completed")
        assert len(notices) == 1 and notices[0].wake is (not should_cancel)
        assert "正在运行" in final["stdout"]
        if not should_cancel:
            assert final["exit_code"] == 0 and "执行结束" in final["stdout"]
    finally:
        approved.set()
        release.touch()
        from satrap.expend.plugins.satrap_coding.state import cleanup
        pending = cleanup(session)
        if pending is not None:
            await pending


async def test_background_shell_start_failure_has_no_completion_wake(tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """实际启动失败直接返回工具错误, 不把失败启动交给后台通知"""
    from satrap.expend.plugins.satrap_coding.state import get_plugin_state
    from satrap.expend.plugins.satrap_coding.tools import shell_jobs

    session = await _make_async_session(tmp_path)
    get_plugin_state(session)["engine"].set_mode("full-access", persist=False)
    notices: list[Any] = []
    session.background_job_notifier = notices.append
    monkeypatch.setattr(async_interaction, "_prepare_shell", lambda *args: (["test-shell"], RiskLevel.READ, "测试启动失败"))
    launcher = Mock(side_effect=FileNotFoundError("测试解释器不存在"))
    monkeypatch.setattr(shell_jobs, "_start_shell", launcher)
    result = await session.tools_manager.execute_tool("shell", {"command": "test", "background": True})
    assert result["ok"] is False and result["error_type"] == "background_start_failed"
    assert "job_id" not in result and notices == []
    launcher.assert_called_once()
