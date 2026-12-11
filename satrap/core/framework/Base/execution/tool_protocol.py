"""在 Agent 流式输出边界隔离 DeepSeek 的工具协议帧"""

from __future__ import annotations

from dataclasses import replace
import re

from satrap.core.type.model import LLMCallResponse


_PREFIXES = ("<｜｜DSML｜｜ ", "<||DSML|| ")
_OPENERS = {prefix + tag + end: "</" + prefix[1:] + tag + ">"
            for prefix in _PREFIXES for tag, end in (
                ("calls", ">"), ("function_calls", ">"), ("tool_calls", ">"),
                ("invoke", " "), ("parameter", " "),
            )}
_CLOSERS = tuple(dict.fromkeys(_OPENERS.values()))
_MARKERS = (*_OPENERS, *_CLOSERS)
_RESERVED_HEADS = ("<｜｜DSML", "<||DSML", "</｜｜DSML", "</||DSML")
_DELIMITER = re.compile(r"[`<]")


class ToolProtocolFilter:
    """在 chunk 之间保留未决的边界, 引用代码中的字面标记照常显示"""

    def __init__(self) -> None:
        """初始化一个模型回复的扫描状态"""
        self._pending = ""
        """可能构成跨 chunk 标记的短后缀"""
        self._close = ""
        """当前已拦截帧的结束标记, 搜索期间丢弃帧内容"""
        self._backticks = 0
        """当前 Markdown 引用的反引号长度, 零表示普通正文"""
        self.leaked = False
        """是否遇到正文中的工具协议帧"""

    def feed(self, chunk: str, *, final: bool = False) -> str:
        """
        消费正文增量并返回已经确定安全的文本

        参数:
        - chunk: 尚未处理的模型正文
        - final: 本次输出已结束, 用于冲刷普通后缀和截断边界

        返回:
        - 本次过滤后的正文增量
        """
        pending, self._pending = self._pending + chunk, ""
        output: list[str] = []
        offset = 0
        while offset < len(pending):
            if self._close:
                end = pending.find(self._close, offset)
                if end < 0:
                    if not final:
                        self._pending = pending[max(offset, len(pending) - len(self._close) + 1):]
                    break
                offset, self._close = end + len(self._close), ""
                continue
            marker = _DELIMITER.search(pending, offset)
            if marker is None:
                output.append(pending[offset:])
                break
            at = marker.start()
            output.append(pending[offset:at])
            offset = at + 1
            if pending[at] == "`":
                while offset < len(pending) and pending[offset] == "`":
                    offset += 1
                if offset == len(pending) and not final:
                    self._pending = pending[at:]
                    break
                count = offset - at
                if not self._backticks:
                    self._backticks = count
                elif count == self._backticks:
                    self._backticks = 0
                output.append(pending[at:offset])
                continue
            if pending[at] == "<" and not self._backticks:
                opener = next((start for start in _OPENERS if pending.startswith(start, at)), "")
                if opener:
                    self.leaked, self._close = True, _OPENERS[opener]
                    offset = at + len(opener)
                    continue
                closer = next((end for end in _CLOSERS if pending.startswith(end, at)), "")
                if closer:
                    self.leaked = True
                    offset = at + len(closer)
                    continue
                suffix = pending[at:]
                if not final and any(start.startswith(suffix) for start in _MARKERS):
                    self._pending = suffix
                    break
                if final and suffix.startswith(_RESERVED_HEADS):
                    self.leaked = True
                    break
            output.append(pending[at])
        return "".join(output)


def filter_model_response(response: LLMCallResponse, *, partial_leak: bool = False) -> LLMCallResponse:
    """
    清理可持久化的模型正文, 同时保留执行循环可识别的泄漏状态

    参数:
    - response: 完整模型回复
    - partial_leak: 流式增量是否已经发现正文中的协议帧

    返回:
    - 已清理的模型响应, 结构化工具调用保持可用
    """
    scanner = ToolProtocolFilter()
    content = scanner.feed(response.content or "", final=True)
    if scanner.leaked or partial_leak:
        return replace(response, content=content, tool_protocol_leak=True)
    return response
