"""异步模型调用入口"""
from __future__ import annotations

import asyncio
from importlib import import_module
import inspect
import sys
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Dict,
    List,
    Literal,
    Optional,
    Union,
    cast,
)

if TYPE_CHECKING:
    from openai import APIError, AsyncOpenAI

from satrap.core.type.model import LLMCallResponse, LLMCallStreamEvent
from satrap.core.utils.attributes import safe_getattr_str

from .base import _LLMBase, _default_ssl_context
from .errors import is_openai_api_error
from .utils import (
    _stream_usage_option_unsupported,
    prepare_structured_messages,
)

from satrap.core.log import logger

_OPENAI_EXPORTS = frozenset({"AsyncOpenAI", "APIError"})


def __getattr__(name: str) -> Any:
    """按需导出 OpenAI SDK 异步类型, 兼容 monkeypatch 与类型延迟加载。"""
    if name in _OPENAI_EXPORTS:
        value = getattr(import_module("openai"), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """返回完整导出成员。"""
    return sorted({*globals(), *_OPENAI_EXPORTS})


class AsyncLLM(_LLMBase["AsyncOpenAI"]):
    def _create_client(self, api_key: str, timeout: float) -> AsyncOpenAI:
        client_cls = globals().get("AsyncOpenAI") or __getattr__("AsyncOpenAI")
        openai_mod = sys.modules.get("openai")
        if openai_mod is not None and client_cls is openai_mod.AsyncOpenAI:
            return cast(
                "AsyncOpenAI",
                client_cls(
                    api_key=api_key,
                    base_url=self.base_url,
                    timeout=timeout,
                    http_client=openai_mod.DefaultAsyncHttpxClient(verify=_default_ssl_context()),
                ),
            )
        return cast("AsyncOpenAI", client_cls(api_key=api_key, base_url=self.base_url, timeout=timeout))

    async def _complete(self, **request: Any) -> Any:
        """
        观察最终异步 SDK 请求, 不保存认证字段

        参数:
        - request: 已准备的 SDK 参数

        返回:
        - SDK 响应或相同迭代协议的观察流
        """
        from .observation import current_observers

        create = self.client.responses.create if self.api_type == "responses" else self.client.chat.completions.create
        observers = current_observers()
        if observers is None:
            return await create(**request)
        return await observers.complete_async(create, request, self.network_timeout,
            provider=str(self.base_url or ""), model_config=self.model_config_name, context_window=self.model_context_window)

    async def chat(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        thinking: str = "default",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Union[str, Literal[False]]:
        """
        调用 LLM 进行对话生成

        参数:
        - messages: 对话历史列表, 格式如 [{"role": "user", "content": "..."}]
        - model: 临时覆盖初始化时的模型名称
        - thinking: 是否启用思考
        - temperature: 覆盖初始化时的温度参数
        - top_p: 覆盖初始化时的 top_p 参数
        - max_tokens: 覆盖初始化时的最大生成 token 数

        返回:
        - 助手回复的文本内容; 如果出错且 return_false 为 True, 则返回 False
        """
        parameters = self._generation_parameters(model, temperature, top_p, max_tokens)

        if not messages:
            logger.warning("对话输入 messages 为空")
            return "" if not self.return_false else False

        try:
            response = await self._complete(
                **self._build_request(parameters, messages, thinking=thinking)
            )  # 发起网络请求并等待结果

            return self._parse_text_response(response, model)

        except Exception as e:
            self._report_error(e)
            return False if self.return_false else ""

    async def stream_chat(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        thinking: str = "default",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ):
        """
        异步流式发送对话请求 (异步生成器)

        参数:
        - messages: 消息列表, 格式 [{"role": "user", "content": "..."}]
        - model: 可选参数, 用于覆盖默认模型
        - thinking: 是否启用思考
        - temperature: 可选参数, 用于覆盖默认温度
        - top_p: 可选参数, 用于覆盖默认 top_p
        - max_tokens: 可选参数, 用于覆盖默认最大 token 数

        返回:
        - 异步生成器, 每次 yield 一个文本片段; 如果出错, 根据配置返回空字符串或 False
        """
        if self.api_type == "responses":
            stream = self.stream_call(messages, model=model, thinking=thinking, temperature=temperature, top_p=top_p, max_tokens=max_tokens)
            async for event in stream:
                if event.kind == "content_delta":
                    yield event.delta
                elif event.kind == "error":
                    yield False if self.return_false else ""
            return

        parameters = self._generation_parameters(model, temperature, top_p, max_tokens)

        if not messages:
            logger.warning("对话输入 messages 为空")
            yield "" if not self.return_false else False
            return

        try:
            stream = cast(
                Any,
                await self._complete(
                    **self._build_request(
                        parameters, messages, thinking=thinking, stream=True
                    )
                ),
            )  # 发起异步流式网络请求

            async for chunk in stream:
                if chunk.choices and len(chunk.choices) > 0:
                    delta = chunk.choices[0].delta
                    content = safe_getattr_str(delta, "content")
                    if content:
                        yield content

        except Exception as e:
            self._report_error(e)
            yield False if self.return_false else ""

    async def structured_output(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
        format: Optional[dict[str, Any]] = None,
    ) -> Union[str, Literal[False]]:
        """
        异步调用 LLM 并要求结构化输出

        参数:
        - messages: 消息列表, 格式 [{"role": "user", "content": "..."}]
        - model: 可选参数, 用于覆盖默认模型
        - temperature: 可选参数, 用于覆盖默认温度
        - top_p: 可选参数, 用于覆盖默认 top_p
        - max_tokens: 可选参数, 用于覆盖默认最大 token 数
        - format: 用于指定输出格式的字典提示, 示例如下:

        {
            "a": "str | 对参数的描述",
            "x": "int",
            "y": "float",
            "z": "bool",
            "m": {
                "k": "str",
                "v": "int"
            },   # object 类型
            "n": "enum"
        }

        返回:
        - 模型回复的字符串内容; 如果出错, 根据配置返回空字符串或 False
        """
        parameters = self._generation_parameters(model, temperature, top_p, max_tokens)

        if not messages:
            logger.warning("对话输入 messages 为空")
            return "" if not self.return_false else False

        processed_messages = prepare_structured_messages(messages, format)

        try:
            response = await self._complete(
                **self._build_request(parameters, processed_messages, structured=True)
            )  # 使用注入了格式提示的消息列表发起请求

            return self._parse_text_response(response, model)

        except Exception as e:
            self._report_error(e)
            return False if self.return_false else ""

    async def call(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        thinking: str = "default",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: str = "auto",
        img_urls: Optional[List[str]] = None,
        *, video_urls: Optional[List[str]] = None,
    ) -> LLMCallResponse | Literal[False]:
        """
        异步调用 LLM 并返回响应

        参数:
        - messages: 消息列表, 格式 [{"role": "user", "content": "..."}]
        - model: 可选参数, 用于覆盖默认模型
        - thinking: 是否要求模型进行思考, 默认为 False
        - temperature: 可选参数, 用于覆盖默认温度
        - top_p: 可选参数, 用于覆盖默认 top_p
        - max_tokens: 可选参数, 用于覆盖默认最大 token 数
        - tools: 可选参数, 工具定义列表, 用于 Function Calling
        - tool_choice: 工具选择策略, 可选 "auto", "none", 或 {"type": "function", "function": {"name": "工具名"}}
        - img_urls: 可选参数, 图片 URL 列表, 支持本地文件路径和远程 URL

        - video_urls: 视频来源列表, 默认 None, 要求启用视觉输入

        返回:
        - 包含响应类型 (message 或 tools_call), 文本回答与函数调用参数 (字典格式); 如果出错, 根据配置返回空字符串或 False
        """
        parameters = self._generation_parameters(model, temperature, top_p, max_tokens)

        if not messages:
            logger.warning("对话输入 messages 为空")
            return (
                LLMCallResponse(
                    type="message",
                    content="对话输入 messages 为空，请在后台日志中查看详细信息",
                )
                if not self.return_false
                else False
            )

        processed_messages = await asyncio.to_thread(self._prepare_messages, messages, img_urls, video_urls)

        try:
            response = await self._complete(
                **self._build_request(
                    parameters,
                    processed_messages,
                    thinking=thinking,
                    tools=tools,
                    tool_choice=tool_choice,
                )
            )

            parsed = self._parse_response(response, model)
            return False if parsed.error_info is not None and self.return_false else parsed

        except Exception as e:
            info = self._report_error(e)
            return False if self.return_false else LLMCallResponse(type="error", content=info.text, error_info=info)

    async def stream_call(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        thinking: str = "default",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: str = "auto",
        img_urls: Optional[List[str]] = None,
        *, video_urls: Optional[List[str]] = None,
    ) -> AsyncIterator[LLMCallStreamEvent]:
        """
        异步流式调用 LLM 并返回结构化增量事件

        参数:
        - messages: 消息列表, 格式 [{"role": "user", "content": "..."}]
        - model: 可选参数, 用于覆盖默认模型
        - thinking: 是否要求模型进行思考, 默认为 False
        - temperature: 可选参数, 用于覆盖默认温度
        - top_p: 可选参数, 用于覆盖默认 top_p
        - max_tokens: 可选参数, 用于覆盖默认最大 token 数
        - tools: 可选参数, 工具定义列表, 用于 Function Calling
        - tool_choice: 工具选择策略, 可选 "auto", "none", 或 {"type": "function", "function": {"name": "工具名"}}
        - img_urls: 可选参数, 图片 URL 列表, 支持本地文件路径和远程 URL

        - video_urls: 视频来源列表, 默认 None, 要求启用视觉输入

        返回:
        - 异步生成器, 生成增量事件
        """
        parameters = self._generation_parameters(model, temperature, top_p, max_tokens)

        if not messages:
            logger.warning("对话输入 messages 为空")
            response: LLMCallResponse | bool = (
                False
                if self.return_false
                else LLMCallResponse(
                    type="message",
                    content="对话输入 messages 为空，请在后台日志中查看详细信息",
                )
            )
            yield LLMCallStreamEvent(
                kind="done", response=response, finish_reason="error"
            )
            return

        processed_messages = await asyncio.to_thread(self._prepare_messages, messages, img_urls, video_urls)
        request_params = self._build_request(
            parameters,
            processed_messages,
            thinking=thinking,
            tools=tools,
            tool_choice=tool_choice,
            stream=True,
            include_usage=True,
        )

        try:
            while True:
                accumulator = self.protocol.new_stream_decoder()
                received_chunk = False
                try:
                    stream = cast(
                        Any, await self._complete(**request_params)
                    )
                    try:
                        async for chunk in stream:
                            received_chunk = True
                            for event in accumulator.consume(chunk):
                                yield event
                    finally:
                        close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
                        if callable(close):
                            try:
                                closed = close()
                                if inspect.isawaitable(closed):
                                    await closed
                            except Exception as error:
                                logger.warning(f"[AsyncLLM] 关闭响应流失败: {type(error).__name__}")
                    break
                except Exception as error:
                    if (
                        is_openai_api_error(error)
                        and not received_chunk
                        and "stream_options" in request_params
                        and _stream_usage_option_unsupported(cast("APIError", error))
                    ):
                        request_params.pop("stream_options", None)
                        logger.warning(
                            "[AsyncLLM] 当前供应商不支持流式 usage, 已降级为普通流式请求"
                        )
                        continue
                    raise

            response = self._normalize_response(accumulator.response(self.suppress_error), model)
            if response.error_info is not None:
                yield LLMCallStreamEvent(kind="error", error=response.content, error_info=response.error_info, response=False if self.return_false else response)
                if self.return_false:
                    response = False
            yield LLMCallStreamEvent(
                kind="done",
                response=response,
                finish_reason=accumulator.finish_reason,
            )

        except Exception as e:
            info = self._report_error(e)
            response = False if self.return_false else LLMCallResponse(type="error", content=info.text, error_info=info)
            yield LLMCallStreamEvent(kind="error", error=info.text, error_info=info, response=response)
            yield LLMCallStreamEvent(kind="done", response=response, finish_reason="error")
