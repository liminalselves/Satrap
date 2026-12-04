"""验证协议帧隔离、预算耗尽后的收尾与工具失败状态"""

from __future__ import annotations

import json
import pytest

from satrap.core.APICall.LLMCall import AsyncLLM, LLM
from satrap.core.framework.Base import AsyncModelWorkflowFramework, ModelWorkflowFramework
from satrap.core.framework.Base.execution.engine import run_async, run_sync
from satrap.core.framework.Base.execution.errors import ModelProtocolError
from satrap.core.framework.Base.execution.store import RunStore
from satrap.core.framework.Base.execution.tool_protocol import ToolProtocolFilter
from satrap.core.type.model import LLMCallResponse, LLMCallStreamEvent
from satrap.core.utils.TCBuilder import AsyncTool, Tool, ToolFailureText


DSML = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="probe">记录</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>'


def test_tool_protocol_filter_handles_every_boundary_and_literal_code():
    """在跨块时隔离调用标记, 保留代码引用和合法的尖括号"""
    for size in range(1, len(DSML) + 1):
        scanner = ToolProtocolFilter()
        source = f"开始 {DSML} 结束 <"
        result = "".join(scanner.feed(source[i:i + size]) for i in range(0, len(source), size))
        assert result + scanner.feed("", final=True) == "开始  结束 <"
        assert scanner.leaked
    for text in (f"`{DSML}`", f"```xml\n{DSML}\n```", "a < b"):
        scanner = ToolProtocolFilter()
        assert "".join(scanner.feed(char) for char in text) + scanner.feed("", final=True) == text
        assert not scanner.leaked
    scanner = ToolProtocolFilter()
    assert scanner.feed("前文</｜｜DSML｜｜ calls>后文", final=True) == "前文后文"
    assert scanner.leaked


class _Responses:
    """先调用一次真实工具, 然后在收尾阶段生成分块协议文本"""

    def __init__(self, repair_success):
        self.repair_success = repair_success
        self.requests = []

    def events(self, messages, kwargs):
        self.requests.append((messages, kwargs))
        count = len(self.requests)
        if count == 1:
            yield LLMCallStreamEvent(kind="done", response=LLMCallResponse(
                "tools_call", "", tool_calls=[{"name": "probe", "id": "one", "arguments": {}}],
            ))
            return
        body = "核对完成" if count == 3 and self.repair_success else "收尾前缀" + DSML
        for char in body:
            yield LLMCallStreamEvent(kind="content_delta", delta=char)
        yield LLMCallStreamEvent(kind="done", response=LLMCallResponse("message", body, finish_reason="stop"))


class _SyncResponses(_Responses, LLM):
    """为同步驱动生成固定的测试流"""

    def stream_call(self, messages, **kwargs):
        yield from self.events(messages, kwargs)


class _AsyncResponses(_Responses, AsyncLLM):
    """为异步驱动生成相同的测试流"""

    async def stream_call(self, messages, **kwargs):
        for event in self.events(messages, kwargs):
            yield event


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("tool_failed,repair_success", [(False, True), (True, True), (False, False)])
async def test_full_agent_shields_tool_protocol_and_bounds_final_retry(tmp_path, asynchronous, tool_failed, repair_success):
    """预算用完后仅重试一次无工具收尾, 成功或失败的原工具均不重放"""
    calls, visible, tool_events = [], [], []

    def execute():
        calls.append("probe")
        return ToolFailureText("目录不存在", {"error_type": "not_found"}) if tool_failed else "已执行"

    async def execute_async():
        return execute()

    async def show(text):
        visible.append(text)

    database = str(tmp_path / "protocol.db")
    if asynchronous:
        model = _AsyncResponses(repair_success)
        workflow = AsyncModelWorkflowFramework(model, context_id="protocol", db_path=database, content_callback=show)
        await workflow.initialize()
        tool = AsyncTool("probe", "测试工具", {})
        tool.execute = execute_async
    else:
        model = _SyncResponses(repair_success)
        workflow = ModelWorkflowFramework(model, context_id="protocol", db_path=database, content_callback=visible.append)
        tool = Tool("probe", "测试工具", {})
        tool.execute = execute
    workflow.tools_manager.register_tool(tool)
    workflow.tools_manager.tool_call_end = tool_events.append

    async def run():
        arguments = {"user_input": "测试", "max_iterations": 1, "stream": True}
        return await run_async(workflow, **arguments) if asynchronous else run_sync(workflow, **arguments)

    if repair_success:
        assert await run() == "核对完成"
        assert visible == ["核对完成"]
    else:
        with pytest.raises(ModelProtocolError) as caught:
            await run()
        assert caught.value.info.code == "model_protocol_error"
        assert not visible
    assert calls == ["probe"] and tool_events[0]["success"] is not tool_failed
    assert len(model.requests) == 3
    assert model.requests[1][1]["tools"] is model.requests[2][1]["tools"] is None
    if tool_failed:
        assert any(json.loads(row["content"])["ok"] is False for row in model.requests[1][0] if row["role"] == "tool")
    store = RunStore(database, workflow.ctx.conversation_id)
    first, _ = store.model_request(workflow.last_run_id, "model:1")
    retry, _ = store.model_request(workflow.last_run_id, "model:2")
    assert first["tools"] is retry["tools"] is None
    assert "DSML" not in str(store.step(workflow.last_run_id, "model:1")["result"])
    assert store.get(workflow.last_run_id)["status"] == ("completed" if repair_success else "failed")


async def test_resume_reuses_the_same_final_repair_checkpoint(tmp_path):
    """恢复一次被打断的收尾请求, 复用同一检查点且不再次调用工具"""
    class InterruptedRepair(_AsyncResponses):
        """在补救模型请求已经落盘时抛出临时错误"""

        interrupted = False

        async def stream_call(self, messages, **kwargs):
            if len(self.requests) == 2 and not self.interrupted:
                self.interrupted = True
                raise RuntimeError("临时连接中断")
            async for event in super().stream_call(messages, **kwargs):
                yield event

    model = InterruptedRepair(repair_success=True)
    database = str(tmp_path / "resume.db")
    workflow = AsyncModelWorkflowFramework(model, context_id="repair", db_path=database)
    await workflow.initialize()
    executed = []

    async def probe():
        executed.append("called")
        return "已经执行"

    tool = AsyncTool("probe", "测试检查点", {})
    tool.execute = probe
    workflow.tools_manager.register_tool(tool)
    with pytest.raises(RuntimeError, match="临时连接中断"):
        await run_async(workflow, user_input="恢复补救请求", max_iterations=1, stream=True)
    run_id = workflow.last_run_id
    store = RunStore(database, workflow.ctx.conversation_id)
    saved, _ = store.model_request(run_id, "model:2")
    assert store.step(run_id, "model:2")["status"] == "running"
    assert await run_async(workflow, run_id=run_id) == "核对完成"
    assert executed == ["called"] and len(model.requests) == 3
    assert store.model_request(run_id, "model:2")[0] == saved
