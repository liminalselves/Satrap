"""编程文件工具的已读范围, 原始版本定位与原子提交"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import subprocess
import sys
from codecs import BOM_UTF8
from dataclasses import replace
from errno import ENOTSUP, EXDEV
from pathlib import Path
import stat
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from satrap.core.APICall.LLMCall import AsyncLLM, LLM
from satrap.core.call_context import bind_tool_workflow
from satrap.core.plugin_interop.environment import bind_environment, environment_snapshot
from satrap.core.type.approval import ApprovalResult
from satrap.edictum import AsyncSimpleSession, SimpleSession
from satrap.expend.plugins.satrap_coding.state import reset_plugin_state
from satrap.expend.plugins.satrap_coding.tools import get_tools
from satrap.expend.plugins.satrap_coding.tools import file_io
from satrap.expend.plugins.satrap_coding.tools.file_snapshot import path_key
from satrap.expend.plugins.satrap_coding.tools.task_changes import TaskChangeStore


async def _session(workspace: Path, asynchronous: bool, name: str, *, sandbox: bool = True):
    """创建使用 workspace 的独立会话, asynchronous 控制会话类型, name 用于隔离存储, sandbox 控制审批"""
    kind, llm = (AsyncSimpleSession, AsyncLLM) if asynchronous else (SimpleSession, LLM)
    session = kind(name, MagicMock(spec=llm), db_path=str(workspace / f"{name}.db"))
    if isinstance(session, AsyncSimpleSession):
        await session.initialize()
    config = {"workspace_root": str(workspace), "data_root": str(workspace / f"{name}-data")}
    if sandbox:
        config["sandbox_root"] = str(workspace)
    return session, {tool.tool_name: tool for tool in get_tools(session, config)}


async def _execute(tools, name: str, **arguments):
    """使用 tools 中注册名为 name 的工具执行 arguments"""
    result = tools[name].execute(**arguments)
    return await result if inspect.isawaitable(result) else result


async def _read(tools, path: Path, **pagination) -> str:
    """对 path 执行 read_file, 用 pagination 选择读取范围并提取版本"""
    page = await _execute(tools, "read_file", path=str(path), **pagination)
    assert "read_version=" in page, page
    return page.splitlines()[0].split("read_version=", 1)[1].removesuffix(")")


async def _patch_entry(tools, path: Path, *replacements: dict[str, object]) -> dict[str, object]:
    """用实际已读版本生成 path 对应的批量编辑项, replacements 保持输入顺序"""
    return {"path": str(path), "read_version": await _read(tools, path), "replacements": list(replacements)}


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_task_changes_keep_exact_receipts_and_isolate_session_and_workspace(tmp_path, asynchronous, monkeypatch):
    """任务清单仅记录成功发布的变更, 支持筛选移动路径和按页读取"""
    from importlib import import_module

    diff_module = import_module("satrap.expend.plugins.satrap_coding.tools.workspace_diff")
    monkeypatch.setattr(diff_module, "_SUMMARY_LIMIT", 2)
    session, tools = await _session(tmp_path, asynchronous, "tracked")
    other = SimpleSession("different", MagicMock(spec=LLM), db_path=str(tmp_path / "different.db"))
    other_tools = {tool.tool_name: tool for tool in get_tools(other, {
        "workspace_root": str(tmp_path), "data_root": str(tmp_path / "tracked-data"),
    })}
    task_id = "a" * 32
    original, moved, removed = (tmp_path / name for name in ("file.txt", "moved.txt", "removed.txt"))
    removed.write_bytes(b"remove")

    async def view(active=tools, **kwargs):
        """调用指定会话中的任务清单视图"""
        return json.loads(await _execute(active, "workspace_diff", scope="task", **kwargs))

    try:
        with bind_tool_workflow(SimpleNamespace(), task_id=task_id):
            created = await _execute(tools, "write_file", path=str(original), content="before")
            assert created["task_id"] == task_id
            version = await _read(tools, original)
            noop = await _execute(tools, "edit_file", path=str(original), read_version=version, old="before", new="before")
            assert noop["ok"] and not noop["changed"], noop
            rejected = await _execute(tools, "edit_file", path=str(original), read_version=version, old="missing", new="after")
            assert not rejected["ok"]
            assert (await _execute(tools, "edit_file", path=str(original), read_version=version,
                                   old="before", new="after"))["ok"]
            batch = await _execute(tools, "apply_patch", files=[
                {"path": str(original), "read_version": await _read(tools, original), "new_path": str(moved)},
                {"path": str(removed), "read_version": await _read(tools, removed), "delete": True},
            ])
            assert batch["task_id"] == task_id
            assert (await view())["task_id"] == task_id
        (tmp_path / "external.txt").write_bytes(b"external")
        moved.write_bytes(b"outside overwrite")
        first = await view(task_id=task_id)
        second = await view(task_id=task_id, offset=first["next_offset"])
        changes = first["changes"] + second["changes"]
        old, new = (hashlib.sha256(text).hexdigest() for text in (b"before", b"after"))
        assert [(row["operation"], row["path"], row["before_sha256"], row["after_sha256"]) for row in changes] == [
            ("create", "file.txt", None, old),
            ("modify", "file.txt", old, new),
            ("move", "file.txt", new, new),
            ("delete", "removed.txt", hashlib.sha256(b"remove").hexdigest(), None),
        ]
        assert second["next_offset"] is None
        assert (await view(task_id=task_id, path="moved.txt"))["changes"] == [changes[2]]
        assert (await view(task_id=task_id, path="file.txt", offset=2))["changes"] == [changes[2]]
        assert (await view(other_tools, task_id=task_id))["changes"] == []
        workspace = tmp_path / "another-workspace"
        workspace.mkdir()
        bind_environment(session, replace(environment_snapshot(session), workspace_root=workspace))
        assert (await view(task_id=task_id))["changes"] == []
    finally:
        reset_plugin_state(other)
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_task_journal_failure_does_not_turn_a_published_write_into_a_retry(tmp_path, monkeypatch):
    """记录失败时保留真正的文件提交成功结果, 明确提示清单未记录"""
    session, tools = await _session(tmp_path, True, "tracking-unavailable")

    def fail_record(self, workspace, task_id, changes):
        """模拟会话持久化目录写入失败"""
        raise OSError("模拟清单存储失败")

    monkeypatch.setattr(TaskChangeStore, "append", fail_record)
    try:
        with bind_tool_workflow(object(), task_id="b" * 32):
            result = await _execute(tools, "write_file", path="file.txt", content="已发布")
        assert result["ok"] and result["task_changes_recorded"] is False
        assert (tmp_path / "file.txt").read_text(encoding="utf-8") == "已发布"
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_workspace_undo_restores_net_changes_and_detects_conflicts(tmp_path, asynchronous):
    """撤销净变化, 复核任务发布后的版本并保留原始字节"""
    session, tools = await _session(tmp_path, asynchronous, "undo")
    task_id = "d" * 32
    original = tmp_path / "original.txt"
    moved = tmp_path / "moved.txt"
    original.write_bytes(b"\xef\xbb\xbfold\r\n")
    original_time = original.stat().st_mtime_ns
    try:
        with bind_tool_workflow(SimpleNamespace(), task_id=task_id):
            changed = await _execute(tools, "edit_file", path=str(original), old="old", new="first",
                                     read_version=await _read(tools, original))
            assert changed.get("undo_available"), changed
            assert (await _execute(tools, "apply_patch", files=[
                {"path": str(original), "new_path": str(moved), "read_version": await _read(tools, original)},
                {"path": "new.txt", "content": "new"},
            ]))["undo_available"]
            assert (await _execute(tools, "edit_file", path=str(moved), old="first", new="last",
                                   read_version=await _read(tools, moved)))["undo_available"]
        preview = await _execute(tools, "workspace_undo", task_id=task_id)
        assert preview["status"] == "preview" and len(preview["files"]) == 3, preview
        arguments = {"task_id": task_id, "operation": "apply", "preview_id": preview["preview_id"]}
        result = await _execute(tools, "workspace_undo", **arguments)
        assert result["status"] == "undone", result
        assert await _execute(tools, "workspace_undo", **arguments) == result
        assert original.read_bytes() == b"\xef\xbb\xbfold\r\n"
        assert original.stat().st_mtime_ns == original_time
        assert not moved.exists() and not (tmp_path / "new.txt").exists()
        with bind_tool_workflow(SimpleNamespace(), task_id="e" * 32):
            assert (await _execute(tools, "write_file", path="conflict.txt", content="agent"))["undo_available"]
        preview = await _execute(tools, "workspace_undo", task_id="e" * 32)
        (tmp_path / "conflict.txt").write_text("external", encoding="utf-8")
        result = await _execute(tools, "workspace_undo", task_id="e" * 32, operation="apply",
                                preview_id=preview["preview_id"])
        assert result["error_type"] == "undo_conflict"
        assert (tmp_path / "conflict.txt").read_text(encoding="utf-8") == "external"
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_workspace_undo_rechecks_all_targets_after_approval(tmp_path, asynchronous):
    """审批后任一路径改变时, 整批撤销拒绝覆盖并保留其他文件"""
    session, tools = await _session(tmp_path, asynchronous, "undo-approval", sandbox=False)
    source = tmp_path / "a.txt"
    original = tmp_path / "b.txt"
    source.write_bytes(b"from")
    original.write_bytes(b"from")
    task_id = "f" * 32
    approvals = []

    def approve(request):
        """仅在撤销审批期间模拟另一个编辑者抢先写入文件"""
        if request.tool.rsplit(".", 1)[-1] == "workspace_undo":
            approvals.append(request.payload()["action"])
            original.write_bytes(b"external")
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    session.approval_provider = approve
    try:
        with bind_tool_workflow(SimpleNamespace(), task_id=task_id):
            plan = [await _patch_entry(tools, path, {"old": "from", "new": "agent"}) for path in (source, original)]
            assert (await _execute(tools, "apply_patch", files=plan))["undo_available"]
        preview = await _execute(tools, "workspace_undo", task_id=task_id)
        result = await _execute(tools, "workspace_undo", task_id=task_id, operation="apply",
                                preview_id=preview["preview_id"])
        assert not result["ok"] and result["error_type"] in ("undo_conflict", "stale_file"), result
        assert len(approvals) == 1 and len(approvals[0]["files"]) == 2
        assert source.read_bytes() == b"agent" and original.read_bytes() == b"external"
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_preflights_files_and_requests_one_approval(tmp_path, asynchronous):
    """真实工具入口验证整批参数, 一次审批携带所有逐文件差异"""
    session, tools = await _session(tmp_path, asynchronous, "apply-patch", sandbox=False)
    session.add_tool(tools["apply_patch"])
    source, test = tmp_path / "source.py", tmp_path / "test_source.py"
    source.write_bytes(b"old\n")
    test.write_bytes(b"old\r\n")
    approvals = []

    def approve(request):
        """记录整批差异, 验证审批前还未写入"""
        assert source.read_bytes() == b"old\n" and test.read_bytes() == b"old\r\n"
        approvals.append(request.payload()["action"])
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    async def apply(*entries):
        """通过工具管理器提交多文件列表, 覆盖模型接收的参数 Schema"""
        result = session.tools_manager.execute_tool("apply_patch", {"files": list(entries)})
        return await result if inspect.isawaitable(result) else result

    session.approval_provider = approve
    try:
        first = await _patch_entry(tools, source, {"old": "old", "new": "new"})
        second = await _patch_entry(tools, test, {
            "mode": "lines", "start_line": 1, "end_line": 1, "expected_old": "old", "new": "checked",
        })
        assert (await apply())["error_type"] == "invalid_arguments"
        assert (await apply(first, {**second, "unknown": True}))["error_type"] == "invalid_arguments"
        assert (await apply(first, first))["error_type"] == "duplicate_file"
        rejected = await apply(first, {**second, "read_version": "missing"})
        assert (rejected["error_type"], rejected["file_index"], rejected["path"]) == ("read_required", 2, str(test))
        assert not approvals and source.read_bytes() == b"old\n"

        result = await apply(first, second)
        assert result["ok"] and result["changed"]
        assert [file["path"] for file in result["files"]] == [str(source), str(test)]
        assert source.read_bytes() == b"new\n" and test.read_bytes() == b"checked\r\n"
        assert len(approvals) == 1
        changes = approvals[0]["files"]
        assert [file["path"] for file in changes] == [str(source), str(test)]
        assert "-old\n+new\n" in changes[0]["diff"]
        assert "-old\r\n+checked\r\n" in changes[1]["diff"]
        assert not list(tmp_path.glob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_creates_and_edits_in_one_approved_batch(tmp_path, asynchronous):
    """新建和修改共用审批及模型参数校验, 审批前不会创建目录"""
    session, tools = await _session(tmp_path, asynchronous, "create-and-edit", sandbox=False)
    session.add_tool(tools["apply_patch"])
    source, created, empty = tmp_path / "source.py", tmp_path / "pkg" / "extra.py", tmp_path / "pkg" / "__init__.py"
    source.write_bytes(b"old\n")
    edit = await _patch_entry(tools, source, {"old": "old", "new": "new"})
    create = {"path": "pkg/extra.py", "content": "新增\n"}
    approvals = []

    def approve(request):
        """批准之前只存在原始文件, 同一动作快照包含全部变更"""
        assert source.read_bytes() == b"old\n" and not created.parent.exists()
        approvals.append(request.payload()["action"]["files"])
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    async def apply(*entries):
        """经过模型工具管理器, 验证新建和修改项可以混排"""
        result = session.tools_manager.execute_tool("apply_patch", {"files": list(entries)})
        return await result if inspect.isawaitable(result) else result

    session.approval_provider = approve
    try:
        assert (await apply({**create, "read_version": "unknown"}))["error_type"] == "invalid_arguments"
        existing = await apply(create, {"path": str(source), "content": "不能覆盖"})
        assert (existing["error_type"], existing["file_index"]) == ("file_exists", 2)
        collision = await apply(create, {"path": str(created.parent), "content": "不能兼作目录"})
        assert collision["error_type"] == "path_conflict"
        assert not approvals and not created.parent.exists()

        result = await apply(create, edit, {"path": str(empty), "content": ""})
        assert result["ok"] and [entry["created"] for entry in result["files"]] == [True, False, True]
        assert created.read_bytes() == f"新增{os.linesep}".encode() and empty.read_bytes() == b""
        assert source.read_bytes() == b"new\n"
        assert len(approvals) == 1
        assert [file["existed"] for file in approvals[0]] == [False, True, False]
        assert approvals[0][0]["diff"].startswith("--- /dev/null\n") and approvals[0][2]["diff"] == ""
        assert not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_leaves_file_created_by_another_writer_after_final_check(tmp_path, asynchronous, monkeypatch):
    """有其他写入者在最后复核后抢先新建时保留对方, 并恢复本批已修改文件"""
    session, tools = await _session(tmp_path, asynchronous, "patch-racing-create")
    source, target = tmp_path / "source.py", tmp_path / "nested" / "external.py"
    source.write_bytes(b"old")
    edit = await _patch_entry(tools, source, {"old": "old", "new": "new"})
    publish = "rename" if os.name == "nt" else "link"
    original_publish = getattr(os, publish)

    def create_first(staged, destination):
        """原子新建系统调用之前由另一个写入者占用第二项目标"""
        if destination == target:
            assert source.read_bytes() == b"new"
            target.write_bytes(b"external")
        return original_publish(staged, destination)

    monkeypatch.setattr(file_io.os, publish, create_first)
    try:
        result = await _execute(tools, "apply_patch", files=[edit, {"path": str(target), "content": "mine"}])
        assert (result["error_type"], result["file_index"]) == ("stale_file", 2)
        assert result["rolled_back"] == [str(source)] and not result["rollback_failed"]
        assert source.read_bytes() == b"old" and target.read_bytes() == b"external"
        assert not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("external_write", [False, True], ids=["remove-own", "preserve-external"])
async def test_apply_patch_reverts_its_new_file_and_empty_parents(tmp_path, asynchronous, external_write, monkeypatch):
    """失败时只撤回本批创建且未被修改的文件, 清理仅剩空目录"""
    session, tools = await _session(tmp_path, asynchronous, "patch-create-rollback")
    created = tmp_path / "pkg" / "nested" / "new.txt"
    existing_dir = tmp_path / "keep"
    existing_dir.mkdir()
    other_new = existing_dir / "extra.txt"
    failing = tmp_path / "existing.txt"
    failing.write_bytes(b"old")
    edit = await _patch_entry(tools, failing, {"old": "old", "new": "new"})
    replace = os.replace

    def fail_existing(staged, destination):
        """在新建项都发布后模拟最后一项失败, 可选模拟外部接手新文件"""
        if destination == failing:
            assert created.read_bytes() == b"mine" and other_new.read_bytes() == b"extra"
            if external_write:
                created.write_bytes(b"external")
            raise OSError("模拟替换失败")
        return replace(staged, destination)

    monkeypatch.setattr(file_io.os, "replace", fail_existing)
    try:
        result = await _execute(tools, "apply_patch", files=[
            {"path": str(created), "content": "mine"}, {"path": str(other_new), "content": "extra"}, edit,
        ])
        assert failing.read_bytes() == b"old" and existing_dir.is_dir() and not other_new.exists()
        if external_write:
            assert created.read_bytes() == b"external"
            assert result["error_type"] == "rollback_incomplete"
            assert result["rolled_back"] == [str(other_new)]
            assert result["rollback_failed"][0]["path"] == str(created)
        else:
            assert not (tmp_path / "pkg").exists()
            assert result["error_type"] == "write_failed"
            assert result["rolled_back"] == [str(other_new), str(created)] and not result["rollback_failed"]
        assert not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_moves_and_deletes_in_the_same_approval(tmp_path, asynchronous):
    """四类操作共用一次审批, 移动保留原字节且删除需要同一工作流的已读版本"""
    session, tools = await _session(tmp_path, asynchronous, "move-delete", sandbox=False)
    session.add_tool(tools["apply_patch"])
    source, deleted, edited = (tmp_path / name for name in ("source.txt", "old.txt", "edit.txt"))
    target, created = tmp_path / "pkg" / "moved.txt", tmp_path / "new.txt"
    original = BOM_UTF8 + "中文\r\n尾行".encode("utf-8")
    source.write_bytes(original)
    stamp = source.stat().st_mtime_ns
    deleted.write_bytes(b"remove\n")
    edited.write_bytes(b"old")
    source_version, deleted_version = await _read(tools, source), await _read(tools, deleted)
    move = {"path": str(source), "read_version": source_version, "new_path": "pkg/moved.txt"}
    delete = {"path": str(deleted), "read_version": deleted_version, "delete": True}
    approvals = []

    def approve(request):
        """在原文件和目标尚未变化时保存完整审批信息"""
        assert source.is_file() and deleted.is_file() and not target.parent.exists()
        approvals.append(request.payload()["action"]["files"])
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    async def apply(*entries):
        """从模型工具正常入口执行多文件操作"""
        result = session.tools_manager.execute_tool("apply_patch", {"files": list(entries)})
        return await result if inspect.isawaitable(result) else result

    session.approval_provider = approve
    try:
        assert (await apply({**delete, "delete": False}))["error_type"] == "invalid_arguments"
        assert (await apply({**delete, "read_version": "unknown"}))["error_type"] == "read_required"
        assert (await apply({**move, "new_path": str(deleted)}))["error_type"] == "file_exists"
        conflict = await apply(move, {"path": str(target), "content": "collision"})
        assert conflict["error_type"] == "duplicate_file" and not approvals
        edit = await _patch_entry(tools, edited, {"old": "old", "new": "new"})
        result = await apply(move, delete, {"path": str(created), "content": "new"}, edit)
        assert result["ok"] and len(approvals) == 1
        assert [(item["operation"], item["path"]) for item in result["files"][:2]] == [
            ("move", str(source)), ("delete", str(deleted)),
        ]
        assert result["files"][0]["new_path"] == str(target)
        assert [(item["operation"], item["path"]) for item in approvals[0][:2]] == [
            ("move", str(source)), ("delete", str(deleted)),
        ]
        assert approvals[0][1]["diff"].startswith(f"--- {deleted}\n+++ /dev/null\n")
        assert not source.exists() and not deleted.exists()
        assert target.read_bytes() == original and target.stat().st_mtime_ns == stamp
        assert created.read_bytes() == edited.read_bytes() == b"new"
        assert not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_restores_move_when_destination_is_claimed_during_publish(tmp_path, asynchronous, monkeypatch):
    """目标在最后复核后被抢占时保留对方文件, 原件和此前删除项均恢复"""
    session, tools = await _session(tmp_path, asynchronous, "move-destination-race")
    source, deleted, target = (tmp_path / name for name in ("source.txt", "old.txt", "target.txt"))
    source.write_bytes(b"source")
    deleted.write_bytes(b"old")
    move = {"path": str(source), "read_version": await _read(tools, source), "new_path": str(target)}
    delete = {"path": str(deleted), "read_version": await _read(tools, deleted), "delete": True}
    link = os.link

    def claim_destination(staged, destination):
        """在无覆盖发布系统调用前创建目标"""
        if destination == target:
            assert not source.exists() and not deleted.exists()
            target.write_bytes(b"external")
        return link(staged, destination)

    monkeypatch.setattr(file_io.os, "link", claim_destination)
    try:
        result = await _execute(tools, "apply_patch", files=[delete, move])
        assert (result["error_type"], result["file_index"], result["new_path"]) == ("stale_file", 2, str(target))
        assert result["rolled_back"] == [str(source), str(deleted)] and not result["rollback_failed"]
        assert target.read_bytes() == b"external" and source.read_bytes() == b"source"
        assert deleted.read_bytes() == b"old" and not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["move", "delete"])
async def test_apply_patch_detects_a_stale_source_before_writing_the_batch(tmp_path, operation):
    """等待审批时源文件被改写, 输入顺序更早的文件也不会发布"""
    session, tools = await _session(tmp_path, True, "stale-removal", sandbox=False)
    source, edit, target = (tmp_path / name for name in ("source.txt", "edit.txt", "target.txt"))
    source.write_bytes(b"source")
    edit.write_bytes(b"original")
    edit_entry = await _patch_entry(tools, edit, {"old": "original", "new": "new"})
    removal: dict[str, object] = {"path": str(source), "read_version": await _read(tools, source)}
    removal.update({"new_path": str(target)} if operation == "move" else {"delete": True})

    def approve(request):
        """审批结束前模拟其他执行者更新源文件"""
        source.write_bytes(b"external")
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    session.approval_provider = approve
    try:
        result = await _execute(tools, "apply_patch", files=[edit_entry, removal])
        assert (result["error_type"], result["file_index"], result["path"]) == ("stale_file", 2, str(source))
        assert source.read_bytes() == b"external" and edit.read_bytes() == b"original"
        assert not target.exists() and not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["none", "source", "destination"])
async def test_apply_patch_preserves_original_backup_if_a_move_cannot_be_undone(tmp_path, conflict, monkeypatch):
    """后续失败时反向恢复, 保留冲突文件及无法自动恢复的原件"""
    session, tools = await _session(tmp_path, True, "move-delete-rollback")
    source, deleted, edit = (tmp_path / name for name in ("source.txt", "old.txt", "edit.txt"))
    target = tmp_path / "nested" / "target.txt"
    for path in (source, deleted, edit):
        path.write_bytes(b"original")
    move = {"path": str(source), "read_version": await _read(tools, source), "new_path": str(target)}
    delete = {"path": str(deleted), "read_version": await _read(tools, deleted), "delete": True}
    edit_entry = await _patch_entry(tools, edit, {"old": "original", "new": "changed"})
    replace = os.replace

    def fail_last(staged, destination):
        """在移动和删除发布后注入外部冲突与写入失败"""
        if destination == edit:
            assert target.read_bytes() == b"original" and not deleted.exists()
            if conflict == "source":
                source.write_bytes(b"external source")
                deleted.write_bytes(b"external deleted")
            if conflict == "destination":
                target.write_bytes(b"external destination")  # 原地写入也会改变与目标共享身份的原件
            raise OSError("模拟最后一项失败")
        return replace(staged, destination)

    monkeypatch.setattr(file_io.os, "replace", fail_last)
    try:
        result = await _execute(tools, "apply_patch", files=[move, delete, edit_entry])
        assert edit.read_bytes() == b"original"
        if conflict == "none":
            assert result["error_type"] == "write_failed" and not result["rollback_failed"]
            assert result["rolled_back"] == [str(deleted), str(source)]
            assert source.read_bytes() == deleted.read_bytes() == b"original" and not target.parent.exists()
            assert not list(tmp_path.rglob(".satrap-edit-*"))
        else:
            assert result["error_type"] == "rollback_incomplete" and result["cause"] == "write_failed"
            failures = {failure["path"]: failure for failure in result["rollback_failed"]}
            assert Path(failures[str(source)]["backup_path"]).read_bytes() == b"original"
            if conflict == "source":
                assert source.read_bytes() == b"external source" and target.read_bytes() == b"original"
                assert deleted.read_bytes() == b"external deleted"
                assert Path(failures[str(deleted)]["backup_path"]).read_bytes() == b"original"
            else:
                assert not source.exists() and target.read_bytes() == b"external destination"
                assert deleted.read_bytes() == b"original" and result["rolled_back"] == [str(deleted)]
                assert Path(failures[str(source)]["preserved_path"]).read_bytes() == b"external destination"
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_apply_patch_move_falls_back_to_no_clobber_copy_across_devices(tmp_path, monkeypatch):
    """不支持跨设备硬链接时, 以具备原权限和时间的副本发布"""
    session, tools = await _session(tmp_path, False, "move-cross-device")
    source, target = tmp_path / "old.txt", tmp_path / "mount" / "new.txt"
    source.write_bytes(BOM_UTF8 + b"old\r\n")
    timestamp = source.stat().st_mtime_ns
    move = {"path": str(source), "read_version": await _read(tools, source), "new_path": str(target)}
    original = os.link
    calls = 0

    def across_devices(staged, destination):
        """模拟原件与目标位于不同文件系统, 同目录暂存可正常发布"""
        nonlocal calls
        if destination == target:
            calls += 1
            if calls == 1:
                raise OSError(EXDEV, "跨设备")
        return original(staged, destination)

    monkeypatch.setattr(file_io.os, "link", across_devices)
    try:
        result = await _execute(tools, "apply_patch", files=[move])
        assert result["ok"] and calls >= 1 and not source.exists()
        assert target.read_bytes() == BOM_UTF8 + b"old\r\n" and target.stat().st_mtime_ns == timestamp
        assert not list(tmp_path.rglob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_rejects_stale_batch_before_first_publish(tmp_path, asynchronous):
    """审批期间任何目标变旧, 其他文件也保持原样"""
    session, tools = await _session(tmp_path, asynchronous, "patch-stale", sandbox=False)
    first, second = tmp_path / "z.txt", tmp_path / "a.txt"
    first.write_bytes(b"old")
    second.write_bytes(b"old")
    entries = [await _patch_entry(tools, path, {"old": "old", "new": "new"}) for path in (first, second)]

    def approve(request):
        """模拟审批期间另一个执行者只修改第二个文件"""
        second.write_bytes(b"external")
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    session.approval_provider = approve
    try:
        result = await _execute(tools, "apply_patch", files=entries)
        assert (result["error_type"], result["file_index"], result["path"]) == ("stale_file", 2, str(second))
        assert first.read_bytes() == b"old" and second.read_bytes() == b"external"
        assert not list(tmp_path.glob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("external_write", [False, True], ids=["restore-own", "preserve-external"])
async def test_apply_patch_rolls_back_only_its_own_published_files(tmp_path, asynchronous, external_write, monkeypatch):
    """第二个文件发布失败时回滚第一项, 如发现其他写入则留下该文件并返回原因"""
    session, tools = await _session(tmp_path, asynchronous, "patch-rollback")
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(BOM_UTF8 + b"old\r\n")
    second.write_bytes(b"old")
    entries = [await _patch_entry(tools, path, {"old": "old", "new": "new"}) for path in (first, second)]
    replace = os.replace

    def fail_second(source, destination):
        """确认第一项已经发布, 模拟第二项失败或外部修改第一项"""
        if destination == second:
            assert first.read_bytes() == BOM_UTF8 + b"new\r\n"
            if external_write:
                first.write_bytes(b"external")
            raise OSError("模拟发布失败")
        return replace(source, destination)

    monkeypatch.setattr(file_io.os, "replace", fail_second)
    try:
        result = await _execute(tools, "apply_patch", files=entries)
        assert result["file_index"] == 2 and result["path"] == str(second)
        assert second.read_bytes() == b"old"
        if external_write:
            assert first.read_bytes() == b"external"
            assert result["error_type"] == "rollback_incomplete" and result["cause"] == "write_failed"
            failure, = result["rollback_failed"]
            assert failure["path"] == str(first) and failure["reason"] == "文件已被其他操作修改, 保留当前内容"
            backup = Path(failure["backup_path"])
            assert backup.read_bytes() == BOM_UTF8 + b"old\r\n"
            backup.unlink()
        else:
            assert first.read_bytes() == BOM_UTF8 + b"old\r\n"
            assert result["error_type"] == "write_failed" and result["rolled_back"] == [str(first)]
            assert not result["rollback_failed"]
        assert not list(tmp_path.glob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 文件共享及 NTFS 数据流")
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_rollback_keeps_ntfs_streams_and_hardlinks(tmp_path, asynchronous):
    """第二项被 Windows 文件句柄阻塞时, 首项恢复原文件身份和所有数据流"""
    session, tools = await _session(tmp_path, asynchronous, "ntfs-rollback")
    first, alias, second = (tmp_path / name for name in ("first.txt", "alias.txt", "second.txt"))
    first.write_bytes(b"old")
    second.write_bytes(b"old")
    stream = Path(f"{first}:editor-note")
    try:
        try:
            stream.write_bytes(b"editor state")
            os.link(first, alias)
        except OSError:
            pytest.skip("当前测试盘不支持命名数据流或硬链接")
        entries = [await _patch_entry(tools, path, {"old": "old", "new": "new"}) for path in (first, second)]
        with second.open("rb"):
            result = await _execute(tools, "apply_patch", files=entries)
        assert not result["ok"] and result["file_index"] == 2, result
        assert result["rolled_back"] == [str(first)] and result["rollback_failed"] == []
        assert first.read_bytes() == second.read_bytes() == b"old"
        assert stream.read_bytes() == b"editor state" and os.path.samefile(first, alias)
        assert not list(tmp_path.glob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 的无覆盖 rename 语义")
async def test_apply_patch_restores_original_identity_when_hardlinks_are_unavailable(tmp_path, monkeypatch):
    """Windows 上硬链接不受支持时, 原件通过无覆盖移动恢复"""
    session, tools = await _session(tmp_path, False, "no-hardlinks")
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    for path in (first, second):
        path.write_bytes(b"old")
    identities = [path.stat().st_ino for path in (first, second)]
    entries = [await _patch_entry(tools, path, {"old": "old", "new": "new"}) for path in (first, second)]
    rename = os.rename

    def no_hardlinks(*args, **kwargs):
        """模拟不支持硬链接的文件系统"""
        raise OSError(ENOTSUP, "不支持硬链接")

    def fail_second(source, target):
        """阻止第二项发布新正文, 同时允许原文件移回"""
        if target == second and Path(source).read_bytes() == b"new":
            raise OSError("模拟发布失败")
        rename(source, target)

    monkeypatch.setattr(file_io.os, "link", no_hardlinks)
    monkeypatch.setattr(file_io.os, "rename", fail_second)
    try:
        result = await _execute(tools, "apply_patch", files=entries)
        assert result["rolled_back"] == [str(second), str(first)] and not result["rollback_failed"]
        assert [path.stat().st_ino for path in (first, second)] == identities
        assert first.read_bytes() == second.read_bytes() == b"old"
        assert not list(tmp_path.glob(".satrap-edit-*"))
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 只读属性")
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("move", [False, True], ids=["delete", "move"])
async def test_apply_patch_cleans_readonly_original_without_changing_link_attributes(tmp_path, asynchronous, move):
    """删除或移动只读文件后不留下原文暂存, 保留其他硬链接的只读属性"""
    session, tools = await _session(tmp_path, asynchronous, "readonly-removal")
    source, alias, target = (tmp_path / name for name in ("source.txt", "alias.txt", "target.txt"))
    source.write_bytes(b"original")
    try:
        try:
            os.link(source, alias)
        except OSError:
            pytest.skip("当前测试盘不支持硬链接")
        source.chmod(stat.S_IREAD)
        entry = {"path": str(source), "read_version": await _read(tools, source)}
        result = await _execute(tools, "apply_patch", files=[
            {**entry, "new_path": str(target)} if move else {**entry, "delete": True},
        ])
        assert result["ok"], result
        assert not source.exists() and not list(tmp_path.glob(".satrap-edit-*"))
        assert alias.read_bytes() == b"original"
        assert alias.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
        if move:
            assert os.path.samefile(target, alias)
    finally:
        if alias.exists():
            alias.chmod(stat.S_IWRITE)
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_apply_patch_reports_failed_cleanup_after_publish(tmp_path, monkeypatch):
    """清理被系统拒绝时回执保留已发布状态并明确列出未清理文件"""
    session, tools = await _session(tmp_path, True, "cleanup-failure")
    source = tmp_path / "source.txt"
    source.write_bytes(b"original")
    entry = {"path": str(source), "read_version": await _read(tools, source), "delete": True}

    def refuse_unlink(path, *, missing_ok=False):
        """模拟文件系统暂时拒绝清理两个暂存路径"""
        raise PermissionError("模拟拒绝清理")

    monkeypatch.setattr(file_io, "unlink_file", refuse_unlink)
    try:
        result = await _execute(tools, "apply_patch", files=[entry])
        assert not result["ok"] and result["changed"] and not source.exists()
        assert result["error_type"] == "cleanup_failed" and result["files"][0]["operation"] == "delete"
        assert len(result["cleanup_failed"]) == 2
        assert all(Path(item["path"]).read_bytes() == b"original" for item in result["cleanup_failed"])
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_apply_patch_approval_diff_separates_unterminated_lines(tmp_path, asynchronous):
    """在真实审批回调中检查末行没有换行时仍产生独立的减号和加号行"""
    session, tools = await _session(tmp_path, asynchronous, "eof-diff", sandbox=False)
    source = tmp_path / "source.txt"
    source.write_bytes(b"old")
    entry = await _patch_entry(tools, source, {"old": "old", "new": "new"})
    diffs = []

    def approve(request):
        """读取真正发给审批卡的统一差异"""
        diffs.append(request.payload()["action"]["files"][0]["diff"])
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    session.approval_provider = approve
    try:
        result = await _execute(tools, "apply_patch", files=[entry])
        assert result["ok"] and source.read_bytes() == b"new"
        assert diffs[0].splitlines()[-4:] == [
            "-old", r"\ No newline at end of file", "+new", r"\ No newline at end of file",
        ]
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_apply_patch_cancel_waits_for_partial_publish_to_roll_back(tmp_path, monkeypatch):
    """异步取消等待已发布文件恢复, 后续文件保持原样"""
    session, tools = await _session(tmp_path, True, "patch-cancel")
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    for path in (first, second):
        path.write_bytes(b"old")
    entries = [await _patch_entry(tools, path, {"old": "old", "new": "new"}) for path in (first, second)]
    published, resume = Event(), Event()
    replace = os.replace

    def pause_after_first(source, destination):
        """阻塞第一项发布返回, 让事件循环能在两次发布之间取消"""
        replace(source, destination)
        if destination == first and not published.is_set():
            published.set()
            assert resume.wait(timeout=5)

    monkeypatch.setattr(file_io.os, "replace", pause_after_first)
    task = asyncio.create_task(_execute(tools, "apply_patch", files=entries))
    try:
        assert await asyncio.to_thread(published.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert first.read_bytes() == second.read_bytes() == b"old"
        assert not list(tmp_path.glob(".satrap-edit-*"))
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_apply_patch_concurrent_batches_lock_paths_in_the_same_order(tmp_path):
    """同步和异步批次按相反顺序传入相同文件, 只有一批能以原版本完成"""
    sync, sync_tools = await _session(tmp_path, False, "patch-sync", sandbox=False)
    asynchronous, async_tools = await _session(tmp_path, True, "patch-async", sandbox=False)
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    for path in (first, second):
        path.write_bytes(b"old")
    sync_entries = [await _patch_entry(sync_tools, path, {"old": "old", "new": "sync"}) for path in (first, second)]
    async_entries = [await _patch_entry(async_tools, path, {"old": "old", "new": "async"}) for path in (second, first)]
    barrier = Barrier(2, timeout=5)

    def approve(request):
        """两个批次均在读取原版本后获批, 随后竞争同一组文件锁"""
        barrier.wait()
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    async def approve_async(request):
        """在线程中等待同步批次的审批屏障"""
        return await asyncio.to_thread(approve, request)

    sync.approval_provider = approve
    asynchronous.approval_provider = approve_async
    try:
        sync_result, async_result = await asyncio.gather(
            asyncio.to_thread(sync_tools["apply_patch"].execute, sync_entries),
            _execute(async_tools, "apply_patch", files=async_entries),
        )
        assert {sync_result["ok"], async_result["ok"]} == {True, False}
        assert (async_result if sync_result["ok"] else sync_result)["error_type"] == "stale_file"
        assert first.read_bytes() == second.read_bytes() == (b"sync" if sync_result["ok"] else b"async")
    finally:
        reset_plugin_state(sync)
        reset_plugin_state(asynchronous)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_file_tools_preserve_unicode_separators_in_json(tmp_path, asynchronous):
    """新建, 覆盖, 追加和文本替换保留 JSON 字符串里的 Unicode 分隔符"""
    session, tools = await _session(tmp_path, asynchronous, "json-content")
    target = tmp_path / "content.json"
    original = {"label": "a\u2028b\u2029c\u0085d"}
    document = json.dumps(original, ensure_ascii=False)
    try:
        result = await _execute(tools, "write_file", path=str(target), content=document)
        assert result["ok"]
        assert target.read_bytes() == document.encode("utf-8")
        assert json.loads(target.read_bytes()) == original

        version = await _read(tools, target)
        updated = json.dumps({"label": "x\u2028y"}, ensure_ascii=False)
        result = await _execute(tools, "write_file", path=str(target), content=updated, read_version=version)
        assert result["ok"] and target.read_bytes() == updated.encode("utf-8")

        version = await _read(tools, target)
        result = await _execute(tools, "edit_file", path=str(target), old="x\u2028y", new="z\u2028w",
                                read_version=version)
        assert result["ok"] and json.loads(target.read_bytes()) == {"label": "z\u2028w"}

        version = await _read(tools, target)
        tail = json.dumps({"tail": "e\u2029f"}, ensure_ascii=False)
        result = await _execute(tools, "write_file", path=str(target), content="\n" + tail, append=True,
                                read_version=version)
        assert result["ok"]
        assert target.read_bytes() == ('{"label": "z\u2028w"}' + os.linesep + tail).encode("utf-8")
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_file_version_scope_paging_and_line_edits(tmp_path, asynchronous):
    """不可信版本被拒绝, 同一版本的分页可合并, 修改后必须重新读取"""
    session, tools = await _session(tmp_path, asynchronous, "primary")
    another, other_tools = await _session(tmp_path, asynchronous, "another")
    target = tmp_path / "document.txt"
    target.write_bytes(BOM_UTF8 + b"first\r\nsecond\nthird\rtail")
    primary, child = SimpleNamespace(), SimpleNamespace()

    async def edit(version, **params):
        """以 version 编辑当前目标, params 指定本次操作"""
        return await _execute(tools, "edit_file", path=str(target), read_version=version, **params)

    try:
        with bind_tool_workflow(primary):
            page = await _execute(tools, "read_file", path=str(target), offset=1, limit=1)
            assert "行 2-2/4" in page and page.endswith("2\tsecond")
            version = await _read(tools, target, offset=1, limit=1)
            denied = await edit(version, old="first", new="FIRST")
            assert denied["error_type"] == "unread_range"
            assert denied["read_again"] == {"offset": 0, "limit": 1}
            with bind_tool_workflow(child):
                assert (await edit(version, old="second", new="SECOND"))["error_type"] == "read_required"
                assert await _read(tools, target) != version
            assert await _read(tools, target, offset=2, limit=1) == version
            noop = await edit(version, mode="lines", start_line=2, end_line=3, new="second\nthird")
            assert noop["ok"] and not noop["changed"] and noop["applied"] == 0
            bad = await edit(version, mode="lines", start_line=2, end_line=3, new="changed", expected_old="invalid")
            assert bad["error_type"] == "expected_old_mismatch"
            bad = await edit(version, mode="lines", start_line=3, end_line=2, new="changed")
            assert bad["error_type"] == "invalid_range"
            bad = await edit(version, mode="lines", start_line=2, end_line=2, new="changed", replace_all=False)
            assert bad["error_type"] == "invalid_arguments"

        shared = await _read(tools, target)
        other = await _execute(other_tools, "edit_file", path=str(target), read_version=shared, old="first", new="FIRST")
        assert other["error_type"] == "read_required"
        with bind_tool_workflow(primary):
            changed = await edit(version, mode="lines", start_line=2, end_line=3, new="next", expected_old="second\nthird")
            assert changed["ok"] and changed["changed_ranges"] == [{"start_line": 2, "end_line": 3}]
            assert (await edit(version, mode="lines", start_line=2, end_line=2, new=""))["error_type"] == "stale_file"
            version = await _read(tools, target)
            assert target.read_bytes() == BOM_UTF8 + b"first\r\nnext\rtail"
            assert (await edit(version, mode="lines", start_line=2, end_line=2, new=""))["ok"]
            assert target.read_bytes() == BOM_UTF8 + b"first\r\ntail"
    finally:
        reset_plugin_state(session)
        reset_plugin_state(another)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_batch_replacements_use_original_and_reject_overlaps(tmp_path, asynchronous):
    """混合模式在同一个版本上定位, 非唯一匹配与批量重叠整批失败"""
    session, tools = await _session(tmp_path, asynchronous, "batch", sandbox=False)
    target = tmp_path / "batch.txt"
    target.write_bytes(b"alpha beta\nbeta\nthird\n")
    approvals = []

    def approve(request):
        """保存 request 的原始审批材料并批准"""
        approvals.append(request.payload()["action"])
        return ApprovalResult.for_request(request, "allow", "用户批准", "user")

    session.approval_provider = approve

    async def batch(version, *replacements):
        """对 version 执行全部 replacements"""
        return await _execute(tools, "search_replace", path=str(target), read_version=version,
                              replacements=list(replacements))

    try:
        version = await _read(tools, target, limit=1)
        result = await batch(version, {"old": "beta", "new": "ok"})
        assert result["error_type"] == "ambiguous_match" and result["index"] == 1
        result = await batch(version, {"old": "beta", "new": "ok", "replace_all": True})
        assert result["error_type"] == "unread_range" and result["read_again"] == {"offset": 1, "limit": 1}
        assert await _read(tools, target, offset=1, limit=2) == version
        result = await batch(version, {"old": "alpha", "new": "beta"}, {"old": "missing", "new": "never"})
        assert result["error_type"] == "no_match" and result["index"] == 2
        row_edit = {"mode": "lines", "start_line": 3, "end_line": 3, "new": "last", "expected_old": "third"}
        result = await batch(version, row_edit, {"old": "third", "new": "never"})
        assert result["error_type"] == "overlapping_edits"
        assert (result["conflicting_index"], result["index"]) == (1, 2)
        assert not approvals and target.read_bytes() == b"alpha beta\nbeta\nthird\n"
        result = await batch(version, row_edit, {"old": "alpha", "new": "beta"},
                             {"old": "beta", "new": "B", "replace_all": True})
        assert result["ok"] and result["applied"] == 4
        assert target.read_bytes() == b"beta B\nB\nlast\n"
        assert len(approvals) == 1 and approvals[0]["after"] == "beta B\nB\nlast\n"
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_write_guards_truncated_lossy_full_and_empty_reads(tmp_path):
    """截断或非 UTF-8 行不授权修改, 追加只要求末行, 覆盖要求完整范围"""
    session, tools = await _session(tmp_path, True, "coverage")
    target = tmp_path / "coverage.txt"
    target.write_bytes(b"x" * 17000 + b"\nlossy \xff\r\nlast")

    async def write(version=None, *, append=False):
        """尝试使用 version 覆盖或按 append 追加"""
        return await _execute(tools, "write_file", path=str(target), content="ok", append=append, read_version=version)

    try:
        assert (await write())["error_type"] == "read_required"
        version = await _read(tools, target)
        for first, old in [(1, "xxx"), (2, "lossy")]:
            result = await _execute(tools, "edit_file", path=str(target), new=old, read_version=version,
                                    mode="lines", start_line=first, end_line=first)
            assert result["error_type"] == "unread_range"
        assert (await write(version))["error_type"] == "unread_range"
        assert (await write(version, append=True))["ok"]
        assert target.read_bytes().endswith(b"lossy \xff\r\nlastok")
        target.write_bytes(b"")
        version = await _read(tools, target, offset=1, limit=1)
        assert (await write(version, append=True))["error_type"] == "unread_range"
        assert await _read(tools, target) == version
        assert (await write(version, append=True))["ok"]
        assert target.read_bytes() == b"ok"
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_concurrent_sync_and_async_edits_publish_one_version(tmp_path, monkeypatch):
    """两个会话基于同一个版本审批后竞争, 只允许一次修改生效"""
    sync, sync_tools = await _session(tmp_path, False, "sync-writer", sandbox=False)
    asynchronous, async_tools = await _session(tmp_path, True, "async-writer", sandbox=False)
    target = tmp_path / "concurrent.txt"
    target.write_bytes(b"original")
    barrier = Barrier(2, timeout=5)
    before: list[bytes] = []

    def approve(*args, **kwargs):
        """让两个操作都准备和审批完毕再进入提交"""
        before.append(target.read_bytes())
        barrier.wait()
        return True, ""

    async def approve_async(*args, **kwargs):
        """将异步审批的同步并发屏障放在线程中"""
        return await asyncio.to_thread(approve, *args, **kwargs)

    monkeypatch.setitem(sync_tools["edit_file"]._run.__func__.__globals__, "_approve_sync", approve)
    monkeypatch.setitem(async_tools["edit_file"]._run.__func__.__globals__, "_approve_async", approve_async)
    try:
        versions = await asyncio.gather(_read(sync_tools, target), _read(async_tools, target))
        left, right = await asyncio.gather(
            asyncio.to_thread(sync_tools["edit_file"].execute, str(target), "left", versions[0], old="original"),
            _execute(async_tools, "edit_file", path=str(target), new="right", read_version=versions[1], old="original"),
        )
        assert before == [b"original", b"original"]
        assert sum(result["ok"] is True for result in (left, right)) == 1
        assert (right if left["ok"] else left)["error_type"] == "stale_file"
        assert target.read_bytes() == (b"left" if left["ok"] else b"right")
    finally:
        reset_plugin_state(sync)
        reset_plugin_state(asynchronous)


@pytest.mark.asyncio
async def test_new_file_publish_does_not_replace_racing_creation(tmp_path, monkeypatch):
    """目标在最终复核后被其他写入者创建时, 原子新建保留对方文件"""
    session, tools = await _session(tmp_path, False, "create")
    target = tmp_path / "new.txt"
    publish = "rename" if os.name == "nt" else "link"
    original_publish = getattr(os, publish)

    def create_first(source, destination, *args, **kwargs):
        """在系统调用前抢先创建 destination, 再用 source 尝试发布"""
        Path(destination).write_bytes(b"external")
        return original_publish(source, destination, *args, **kwargs)

    monkeypatch.setattr(file_io.os, publish, create_first)
    try:
        result = await _execute(tools, "write_file", path=str(target), content="new")
        assert result["error_type"] == "stale_file" and target.read_bytes() == b"external"
        assert list(tmp_path.glob(".satrap-edit-*")) == []
    finally:
        reset_plugin_state(session)


@pytest.mark.asyncio
async def test_process_holding_canonical_path_lock_blocks_write(tmp_path, monkeypatch):
    """另一进程持有规范路径锁时返回 write_busy, 释放后同一版本仍可使用"""
    session, tools = await _session(tmp_path, True, "lock")
    target = tmp_path / "locked.txt"
    target.write_bytes(b"original")
    version = await _read(tools, target)
    key = hashlib.sha256(os.fsencode(path_key(target.resolve()))).hexdigest()
    lock_path = tmp_path / "locks" / "file-edits" / f"{key}.lock"
    monkeypatch.setattr(file_io, "get_db_path", lambda: str(tmp_path / "platform.db"))
    script = (
        "from pathlib import Path\n"
        "from sys import argv\n"
        "from satrap.core.storage.file_lock import FileLock\n"
        "with FileLock(Path(argv[1])):\n"
        "    print('locked', flush=True)\n"
        "    input()\n"
    )
    process = subprocess.Popen([sys.executable, "-X", "utf8", "-c", script, str(lock_path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
    arguments = {"path": str(target), "content": "changed", "read_version": version}
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 5) == "locked\n"
        result = await _execute(tools, "write_file", **arguments)
        assert result["error_type"] == "write_busy" and target.read_bytes() == b"original"
        await asyncio.to_thread(process.communicate, "\n", timeout=5)
        assert (await _execute(tools, "write_file", **arguments))["ok"]
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.communicate)
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True], ids=["before-publish", "after-publish"])
async def test_async_cancellation_reports_actual_file_outcome(tmp_path, monkeypatch, published):
    """发布前接受取消, 发布后让调用方拿到实际写入的结果"""
    session, tools = await _session(tmp_path, True, "cancel")
    target = tmp_path / "cancel.txt"
    target.write_bytes(b"original")
    enter, release = Event(), Event()
    function = "replace" if published else "fsync"
    original = getattr(os, function)

    def suspend(*args, **kwargs):
        """真实执行系统调用后阻塞, 用 args 和 kwargs 保留原始调用形状"""
        result = original(*args, **kwargs)
        enter.set()
        assert release.wait(timeout=5)
        return result

    version = await _read(tools, target)
    monkeypatch.setattr(file_io.os, function, suspend)
    task = asyncio.create_task(_execute(
        tools, "edit_file", path=str(target), old="original", new="edited", read_version=version,
    ))
    try:
        assert await asyncio.to_thread(enter.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        if published:
            assert (await task)["changed"]
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        assert target.read_bytes() == (b"edited" if published else b"original")
        assert list(tmp_path.glob(".satrap-edit-*")) == []
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        reset_plugin_state(session)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 文件具备此类访问控制")
async def test_edit_preserves_explicit_windows_dacl(tmp_path):
    """替换文件保留显式访问规则和禁用继承标记"""
    import ctypes
    from ctypes import wintypes

    session, tools = await _session(tmp_path, False, "dacl")
    target = tmp_path / "dacl.txt"
    target.write_bytes(b"original")
    subprocess.run(["icacls", str(target), "/inheritance:d"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    get_security = ctypes.WinDLL("advapi32", use_last_error=True).GetFileSecurityW
    get_security.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    get_security.restype = wintypes.BOOL

    def dacl() -> bytes:
        """读取目标文件的自相对 DACL 安全描述符"""
        needed = wintypes.DWORD()
        get_security(str(target), 4, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        assert get_security(str(target), 4, buffer, needed.value, ctypes.byref(needed))
        return buffer.raw

    try:
        security = dacl()
        assert int.from_bytes(security[2:4], "little") & 0x1000
        version = await _read(tools, target)
        result = await _execute(tools, "edit_file", path=str(target), old="original", new="edited", read_version=version)
        assert result["ok"] and target.read_bytes() == b"edited"
        assert dacl() == security
    finally:
        reset_plugin_state(session)
