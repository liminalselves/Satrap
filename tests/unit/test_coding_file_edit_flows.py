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
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from satrap.core.APICall.LLMCall import AsyncLLM, LLM
from satrap.core.call_context import bind_tool_workflow
from satrap.core.type.approval import ApprovalResult
from satrap.edictum import AsyncSimpleSession, SimpleSession
from satrap.expend.plugins.satrap_coding.state import reset_plugin_state
from satrap.expend.plugins.satrap_coding.tools import get_tools
from satrap.expend.plugins.satrap_coding.tools import file_io
from satrap.expend.plugins.satrap_coding.tools.file_snapshot import path_key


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
