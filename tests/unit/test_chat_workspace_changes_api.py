"""Chat 工作区文件变更、按任务安全撤销与 Worktree 路由测试"""
from __future__ import annotations

from collections.abc import AsyncIterator
import json
from pathlib import Path
import subprocess
from typing import Any, cast

import pytest

from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.core.framework.BackGroundManager import ModelConfigManager
from satrap.core.storage import StorageLayout
from satrap.core.type import LLMCallResponse, LLMCallStreamEvent, LLMConfig
import satrap.display.worktrees as worktrees_mod
from satrap.display import service as service_mod
from satrap.display.plugins import ChatPluginRegistry
from satrap.display.server import ChatHTTPServer
from satrap.display.service import ChatService
from satrap.display.settings import ChatSettingsStore


class _FakeModelConfig:
    """最小 ModelConfigManager 替身"""

    def list_llm_configs(self, mask_api_key: bool = False) -> dict[str, Any]:
        return {"default": {}}

    def get_llm_config(self, name: str = "default") -> LLMConfig:
        return LLMConfig(name=name, model="m", api_key="k", base_url="https://x")


def _init_git_repo(repo: Path) -> None:
    """初始化用于测试的最小 Git 仓库并建立首个提交"""
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    for args in (
        ("init",),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test User"),
        ("add", "app.py"),
        ("commit", "-m", "initial"),
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _make_service(tmp_path: Path, monkeypatch: Any, llm: AsyncLLM, workspace_root: Path) -> ChatService:
    """构造允许访问项目仓库的 ChatService"""
    monkeypatch.setattr(service_mod, "build_llm", lambda _cfg: llm)
    monkeypatch.setattr(worktrees_mod.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    reg = ChatPluginRegistry(state_path=tmp_path / "plugins.json")
    return ChatService(
        cast(ModelConfigManager, _FakeModelConfig()),
        reg,
        chat_db_path=str(tmp_path / "chat.db"),
        display_db_path=str(tmp_path / "display.db"),
        storage_layout=StorageLayout(tmp_path / "data"),
        workspace_roots=[workspace_root],
        settings=ChatSettingsStore(tmp_path / "chat_settings.json"),
    )


async def _wait_task(service: ChatService, cid: str) -> None:
    """等待会话当前正在执行的主轮次结束"""
    conv = service.get_conversation(cid)
    assert conv is not None and conv.task is not None
    await conv.task


@pytest.mark.asyncio
async def test_workspace_changes_task_undo_and_worktrees_api(tmp_path: Path, monkeypatch: Any) -> None:
    """Chat 工作区审查接口可返回 Git 差异、按任务变更与安全撤销预览/应用以及 Worktree 生命周期"""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    turn_counter = 0

    class _EditThenWorktreeLLM:
        def __init__(self) -> None:
            self.temperature = 0.7

        async def call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> LLMCallResponse:
            return LLMCallResponse(type="answer", content="ok")

        async def stream_call(self, messages: list[dict[str, Any]], *args: Any, **kw: Any) -> AsyncIterator[LLMCallStreamEvent]:
            nonlocal turn_counter
            turn_counter += 1
            if turn_counter == 1:
                response = LLMCallResponse(
                    type="tools_call",
                    content="",
                    tool_calls=[
                        {"id": "read-1", "name": "read_file", "arguments": {"path": "app.py"}},
                        {"id": "write-1", "name": "write_file", "arguments": {"path": "notes.txt", "content": "created in task"}},
                    ],
                )
            elif turn_counter == 2:
                read_text = str(next(
                    row["content"] for row in reversed(messages)
                    if row.get("role") == "tool" and "read_version=" in str(row.get("content"))
                ))
                read_version = read_text.splitlines()[0].split("read_version=", 1)[1].removesuffix(")")
                response = LLMCallResponse(
                    type="tools_call",
                    content="",
                    tool_calls=[
                        {
                            "id": "edit-1",
                            "name": "edit_file",
                            "arguments": {
                                "path": "app.py",
                                "read_version": read_version,
                                "old": "VALUE = 1",
                                "new": "VALUE = 2",
                            },
                        },
                    ],
                )
            else:
                response = LLMCallResponse(type="answer", content="完成")
            yield LLMCallStreamEvent(kind="done", response=response)

        def set_parameters(self, *args: Any, **kwargs: Any) -> None:
            pass

    service = _make_service(tmp_path, monkeypatch, cast(AsyncLLM, _EditThenWorktreeLLM()), repo)
    server = ChatHTTPServer(service)
    try:
        assert (await service.set_plugin_enabled("satrap_coding", True))["ok"]
        proj = cast(dict[str, Any], service.create_project("demo-repo", str(repo)))
        assert proj["ok"] is True
        project_id = str(proj["project"]["project_id"])
        cid = await service.create_conversation(project_id=project_id)
        from satrap.core.approval.state import session_approval

        conv = service.get_conversation(cid)
        assert conv is not None
        session_approval(conv.session).set_mode("full-access")

        # 第一轮: 在共享项目工作区修改与创建文件
        assert (await service.send(cid, "修改 app.py 并新建 notes.txt"))["ok"]
        await _wait_task(service, cid)
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
        assert (repo / "notes.txt").read_text(encoding="utf-8") == "created in task"

        # 1. GET /api/chat/workspace/changes (workspace)
        ws_code, ws_res = await server._route("GET", f"/api/chat/workspace/changes?conversation={cid}&scope=workspace", b"")
        assert ws_code == 200 and ws_res["ok"] is True
        assert any(item["path"] == "app.py" for item in ws_res["changes"])
        assert "notes.txt" in ws_res["untracked"]

        # 单文件差异
        diff_code, diff_res = await server._route(
            "GET", f"/api/chat/workspace/changes?conversation={cid}&scope=workspace&path=app.py", b"",
        )
        assert diff_code == 200 and diff_res["ok"] is True
        assert "-VALUE = 1" in diff_res["diff"]
        assert "+VALUE = 2" in diff_res["diff"]

        # 2. GET /api/chat/workspace/changes (task)
        task_code, task_res = await server._route("GET", f"/api/chat/workspace/changes?conversation={cid}&scope=task", b"")
        assert task_code == 200 and task_res["ok"] is True
        assert len(task_res["tasks"]) == 1
        task_id = task_res["tasks"][0]["task_id"]
        assert task_res["tasks"][0]["undoable"] is True
        assert task_res["undoable"] is True
        assert len(task_res["changes"]) == 2

        # 3. POST /api/chat/workspace/undo (preview -> stale_preview -> apply)
        prev_code, prev_res = await server._route(
            "POST",
            "/api/chat/workspace/undo",
            json.dumps({"conversation": cid, "task_id": task_id, "operation": "preview"}).encode("utf-8"),
        )
        assert prev_code == 200 and prev_res["ok"] is True
        assert prev_res["status"] == "preview"
        preview_id = prev_res["preview_id"]
        assert preview_id

        stale_code, stale_res = await server._route(
            "POST",
            "/api/chat/workspace/undo",
            json.dumps({
                "conversation": cid,
                "task_id": task_id,
                "operation": "apply",
                "preview_id": "wrong-id",
            }).encode("utf-8"),
        )
        assert stale_code == 409 and stale_res["ok"] is False

        apply_code, apply_res = await server._route(
            "POST",
            "/api/chat/workspace/undo",
            json.dumps({
                "conversation": cid,
                "task_id": task_id,
                "operation": "apply",
                "preview_id": preview_id,
            }).encode("utf-8"),
        )
        assert apply_code == 200 and apply_res["ok"] is True
        assert apply_res["status"] == "undone"
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert not (repo / "notes.txt").exists()

        # 4. Worktree 模式创建、列表查询、补丁审查与回收
        send_res = await service.send(cid, "只读审查一下", workspace_mode="worktree")
        assert send_res["ok"] is True and send_res.get("worktree_id")
        worktree_id = send_res["worktree_id"]
        await _wait_task(service, cid)

        wt_code, wt_list = await server._route("GET", f"/api/chat/worktrees?conversation={cid}", b"")
        assert wt_code == 200 and wt_list["ok"] is True and wt_list["supported"] is True
        assert len(wt_list["worktrees"]) == 1
        assert wt_list["worktrees"][0]["worktree_id"] == worktree_id
        assert wt_list["worktrees"][0]["in_use"] is False
        assert wt_list["worktrees"][0]["dirty"] is False

        wt_diff_code, wt_diff = await server._route(
            "POST",
            "/api/chat/worktree",
            json.dumps({"conversation": cid, "worktree_id": worktree_id, "operation": "diff"}).encode("utf-8"),
        )
        assert wt_diff_code == 200 and wt_diff["ok"] is True

        rel_code, rel_res = await server._route(
            "POST",
            "/api/chat/worktree",
            json.dumps({"conversation": cid, "worktree_id": worktree_id, "operation": "release"}).encode("utf-8"),
        )
        assert rel_code == 200 and rel_res["ok"] is True

        wt_code2, wt_list2 = await server._route("GET", f"/api/chat/worktrees?conversation={cid}", b"")
        assert wt_code2 == 200 and wt_list2["worktrees"] == []
    finally:
        await service.close()
