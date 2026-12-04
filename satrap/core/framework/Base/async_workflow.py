"""
异步模型工作流入口

协调模型, 上下文与工具管理器, 提供普通和流式 Agent 调用,
共用固定执行循环并按构造参数选择步骤持久化与任务恢复
"""

from __future__ import annotations
from satrap.core.type.model import RequestContextBlock

import inspect, copy
from typing import Optional, Callable, Any, Awaitable, cast, Literal
from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.core.utils.TCBuilder import AsyncToolsManager
from satrap.core.utils.paths import get_db_path
from satrap.core.type.model import LLMCallResponse, ModelContextTurnStats

from satrap.core.log import logger
from .utils import _WorkflowT

from .base import _WorkflowCore
from .utils import _new_async_context

from .execution.engine import run_async
from .execution.errors import ModelCallError


class AsyncModelWorkflowFramework(_WorkflowCore):
    """异步版模型工作流框架"""

    def __init_subclass__(cls: type, **kwargs: Any):
        super().__init_subclass__(**kwargs)
        forward = cls.__dict__.get("forward")
        if forward is not None and inspect.iscoroutinefunction(forward):

            async def _wrapped_forward(self: Any, *args: Any, **kw: Any):
                await self.initialize()
                return await forward(self, *args, **kw)

            cls.forward = _wrapped_forward

    def __init__(
        self,
        llm: AsyncLLM,
        context_id: str,
        tools_manager: AsyncToolsManager | None = None,
        system_prompt: str | None = None,
        content_callback: Optional[Callable[[str], Awaitable[None]]] = None,
        return_thinking: bool = False,
        thinking_callback: Optional[Callable[[str], Awaitable[None]]] = None,
        *,
        db_path: str | None = None,
        recoverable: bool = False,
        persist_context: bool = True,
        default_agent_prompt_enabled: bool = False,
    ):
        """
        异步模型工作流框架, 负责管理异步模型调用和工作流执行
        这是 Satrap 的核心组件之一, 用于协调单个模型实例调用, 以实现复杂任务处理和自动化流程

        任何异步工作流都应该继承该类, 并实现自己的异步工作流逻辑, 以便被调度和执行;
        工作流应重写 `async forward` 方法, 并在其中完成模型调用与流程控制

        子类初始化时应调用:
        `super().__init__(llm, context_id, tools_manager, system_prompt, content_callback)`

        由于使用异步上下文管理器, 实例创建后需要先初始化上下文:
        - 推荐使用 `await AsyncModelWorkflowFramework.create(...)`
        - 或在调用前显式执行 `await self.initialize()`

        如果设置了 `content_callback`, 可通过 `self._content_callback(content)` 在模型调用过程中回传增量内容

        参数:
        - llm: 异步模型实例 (`AsyncLLM`)
        - context_id: 上下文 ID
        - tools_manager: 工具管理器实例
        - system_prompt: 系统提示词; 若提供, 会在初始化时重置上下文中的系统提示
        - content_callback: 内容回调函数; 用于在复杂调用流程中回传模型内容
        - return_thinking: 是否回传模型思考内容
        - thinking_callback: 思考内容回调函数; 未设置时复用 content_callback
        - db_path: 上下文与执行记录数据库路径, 默认使用 get_db_path() 返回的路径
        - recoverable: 是否启用可恢复 Agent 执行, 默认 False; 为 True 时将模型与工具步骤持久化到 db_path
        - persist_context: 是否保存消息和运行状态, 子代理使用 False
        - default_agent_prompt_enabled: 是否补充内置 Agent 提示, 默认 False

        恢复边界:
        - full_agent 和 stream_full_agent 共用执行循环, recoverable 仅控制步骤记录与恢复
        - full_agent 不再调用可覆写的 agent_executor, 自定义编排应在 forward 中显式调用兼容接口
        - 不自动接管自定义 forward 或 tools_agent 的任意逻辑
        - 中断后可按任务 ID 恢复并复用已完成步骤, 工具结果未知时按恢复策略重试或等待人工确认
        - 恢复时会检查会话历史及模型和工具配置, 不匹配时拒绝继续原任务
        """
        if recoverable and not persist_context:
            logger.warning("纯内存工作流不能启用持久化执行恢复")
            raise ValueError("纯内存工作流不能启用持久化执行恢复")
        if type(default_agent_prompt_enabled) is not bool:
            logger.warning("[工作流] default_agent_prompt_enabled 必须是布尔值")
            raise ValueError("default_agent_prompt_enabled 必须是布尔值")
        self.default_agent_prompt_enabled = default_agent_prompt_enabled
        self.recoverable = recoverable
        self.last_run_id: str | None = None
        self.llm = llm
        self.ctx = _new_async_context(context_id, db_path=db_path or get_db_path(), persistent=persist_context)
        self.tools_manager = tools_manager if tools_manager else AsyncToolsManager()
        # 如果未提供工具管理器, 则创建一个空的工具管理器实例

        self.content_callback = content_callback
        self.return_thinking = return_thinking
        self.thinking_callback = thinking_callback
        self.system_prompt = system_prompt
        self._initialized = False
        self._context_turn_stats = ModelContextTurnStats()

    async def initialize(self):
        """初始化异步上下文与系统提示词"""
        if self._initialized:
            return
        await self.ctx.initialize()
        if self.system_prompt is not None:
            await self.ctx.reset_system_prompt(self.system_prompt)
        self._initialized = True

    @classmethod
    async def create(cls: type[_WorkflowT], *args: Any, **kwargs: Any) -> _WorkflowT:
        """
        创建并初始化实例

        参数:
        - args: 额外位置参数
        - kwargs: 额外关键字参数

        返回:
        - _WorkflowT: 创建并初始化实例
        """
        instance = cls(*args, **kwargs)
        await cast(AsyncModelWorkflowFramework, instance).initialize()
        return instance

    async def _content_callback(self, content: str):
        """
        调用回调返回模型回复内容

        参数:
        - content: 内容
        """
        if self.content_callback and content:
            await self.content_callback(content)

    async def _call_model(
        self,
        *,
        pending_messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        thinking: str = "default",
        img_urls: list[str] | None = None,
    ) -> LLMCallResponse | Literal[False]:
        """准备上下文, 异步调用模型并记录真实 usage"""
        prepared = await self.ctx.prepare_model_context(
            llm=self.llm,
            pending_messages=pending_messages,
            tools=tools,
            img_urls=img_urls,
        )
        call_kwargs: dict[str, Any] = {"tools": tools, "img_urls": img_urls}
        if thinking != "default":
            call_kwargs["thinking"] = thinking
        response = await self.llm.call(prepared.messages, **call_kwargs)
        if isinstance(response, LLMCallResponse):
            self._record_context_request(prepared, response.usage)
            await self.ctx.record_model_usage(prepared, response.usage)
        return response

    @staticmethod
    async def _await_if_needed(value: Awaitable[_WorkflowT] | _WorkflowT) -> _WorkflowT:
        if inspect.isawaitable(value):
            return await cast(Awaitable[_WorkflowT], value)
        return value

    async def agent_executor(
        self, model_response: LLMCallResponse, callback: bool = False,
        max_iterations: int = 10, img_urls: list[str] | None = None,
        *, thinking: str = "default", video_urls: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """
        使用共用循环处理已有模型响应, 保留元组返回接口

        参数:
        - model_response: 已获取的首次模型响应, 用户消息由调用方预先写入上下文
        - callback: 是否回传模型内容, 默认 False
        - max_iterations: 最大工具轮数, 默认 10, 0 表示不限轮数, 负数按 1 处理
        - img_urls: 附加图片地址, 默认 None
        - thinking: 后续模型请求的思考强度, 默认 default 不发送思考参数
        - video_urls: 视频来源列表, 默认 None

        返回:
        - 当前上下文和成功标志, 执行异常返回 False, 取消信号继续向外传播
        """

        try:
            await run_async(
                self, user_input=None, initial_response=model_response,
                recoverable=False, callback=callback, max_iterations=max_iterations,
                img_urls=img_urls, video_urls=video_urls, thinking=thinking,
            )
            return self.ctx.get_context(), True
        except Exception as error:
            logger.error(f"智能体执行器错误: {error}")
            return self.ctx.get_context(), False

    @staticmethod
    def final_response(messages: LLMCallResponse | bool) -> str:
        """
        获取最终回复

        参数:
        - messages: 消息列表

        返回:
        - str: 最终回复
        """
        if isinstance(messages, bool):
            return "模型调用失败, 请查看日志以获得更多信息"
        return messages.content

    async def _restore_context_keep_system(self, system_messages: list[dict[str, Any]]):
        """
        恢复上下文为系统消息

        参数:
        - system_messages: system消息列表
        """
        self.ctx._messages = copy.deepcopy(system_messages)
        self.ctx._mark_dirty()
        await self.ctx._sync()

    async def full_agent(
        self, user_input: str, callback: bool = True, max_iterations: int = 10,
        img_urls: list[str] | None = None, *, thinking: str = "default",
        video_urls: list[str] | None = None,
        request_blocks: tuple[RequestContextBlock, ...] = (),
    ) -> str:
        """
        异步执行完整 Agent 循环, 成功后提交本轮消息

        参数:
        - user_input: 本轮用户输入
        - callback: 是否回传模型内容, 默认 True
        - max_iterations: 最大工具轮数, 默认 10, 0 表示不限轮数, 负数按 1 处理
        - img_urls: 附加图片地址, 默认 None, 保留既有位置参数调用
        - thinking: 模型思考强度, 默认 default 不发送思考参数, 仅可通过关键字传入

        - video_urls: 视频来源列表, 默认 None, 仅可通过关键字传入

        返回:
        - 最终模型回答, 模型或工具执行失败时抛出异常, 不提交半轮消息
        """

        return await run_async(
            self, user_input=user_input, callback=callback,
            max_iterations=max_iterations, img_urls=img_urls, video_urls=video_urls, request_blocks=request_blocks,
            stream=False, thinking=thinking, recoverable=self.recoverable,
        )

    async def _stream_call_response(
        self,
        pending_messages: list[dict[str, Any]] | None,
        tools: list[dict[str, Any]] | None,
        callback: bool,
        thinking: str,
        img_urls: list[str] | None = None,
    ) -> LLMCallResponse | bool:
        """
        消费一次异步流式请求并返回完整响应

        参数:
        - pending_messages: 尚未写入完整历史的本轮临时消息
        - tools: 可选参数, 工具定义列表, 用于 Function Calling
        - callback: 是否回调回复, 默认关闭
        - thinking: 模型思考强度, 默认 default 不发送思考参数
        - img_urls: 随请求发送的图片 URL 列表

        返回:
        - LLMCallResponse | bool: 模型调用响应, 或 False 表示失败
        """
        prepared = await self.ctx.prepare_model_context(
            llm=self.llm,
            pending_messages=pending_messages,
            tools=tools,
            img_urls=img_urls,
        )
        response: Any = None
        async for event in self.llm.stream_call(
            prepared.messages, tools=tools, thinking=thinking, img_urls=img_urls
        ):
            if callback and event.kind == "content_delta":
                await self._content_callback(event.delta)

            elif callback and event.kind == "thinking_delta" and self.return_thinking:
                if self.thinking_callback:
                    await self.thinking_callback(event.delta)
                else:
                    await self._content_callback(event.delta)

            elif event.kind == "error" and event.error:
                logger.error(f"异步流式 LLM 调用失败: {event.error}")

            elif event.kind == "done":
                response = event.response

        if isinstance(response, (LLMCallResponse, bool)):
            if isinstance(response, LLMCallResponse):
                self._record_context_request(prepared, response.usage)
                await self.ctx.record_model_usage(prepared, response.usage)
            return response
        return False

    async def stream_full_agent(
        self, user_input: str, callback: bool = True, max_iterations: int = 10,
        thinking: str = "default", img_urls: list[str] | None = None,
        *, video_urls: list[str] | None = None,
        request_blocks: tuple[RequestContextBlock, ...] = (),
    ) -> str:
        """
        异步流式执行完整 Agent 循环, 成功后提交本轮消息

        参数:
        - user_input: 本轮用户输入
        - callback: 是否回传模型内容, 默认 True
        - max_iterations: 最大工具轮数, 默认 10, 0 表示不限轮数, 负数按 1 处理
        - thinking: 模型思考强度, 默认 default 不发送思考参数
        - img_urls: 附加图片地址, 默认 None

        - video_urls: 视频来源列表, 默认 None, 仅可通过关键字传入

        返回:
        - 最终模型回答, 模型或工具执行失败时抛出异常, 不提交半轮消息
        """

        return await run_async(
            self, user_input=user_input, callback=callback,
            max_iterations=max_iterations, img_urls=img_urls, video_urls=video_urls, request_blocks=request_blocks,
            stream=True, thinking=thinking, recoverable=self.recoverable,
        )

    async def tools_agent(
        self,
        user_input: str,
        callback: bool = True,
        max_iterations: int = 10,
        img_urls: list[str] | None = None,
        *, video_urls: list[str] | None = None,
        request_blocks: tuple[RequestContextBlock, ...] = (),
    ) -> str:
        """
        使用临时上下文完整执行一轮异步 Agent 流程, 返回最终模型输出

        参数:
        - user_input: 用户输入
        - callback: 回调函数
        - max_iterations: 最大迭代次数, 0 表示不限轮数
        - img_urls: 图片 URL 列表
        - video_urls: 视频来源列表, 默认 None

        返回:
        - str: 使用临时上下文完整执行一轮异步 Agent 流程, 返回最终模型输出
        - 模型失败抛出 ModelCallError 并保留错误资料, finally 仍恢复临时上下文
        """
        system_messages = self._get_system_messages(self.ctx.get_context())
        self.reset_context_stats()
        await self._restore_context_keep_system(system_messages)


        try:
            return await run_async(
                self, user_input=user_input, callback=callback, max_iterations=max_iterations,
                img_urls=img_urls, video_urls=video_urls, recoverable=False, request_blocks=request_blocks,
            )
        except ModelCallError:
            raise
        except Exception as error:
            logger.error(f"临时工具会话执行失败: {error}")
            return "执行失败"
        finally:
            await self._restore_context_keep_system(system_messages)

    async def stream_tools_agent(
        self,
        user_input: str,
        callback: bool = True,
        max_iterations: int = 10,
        thinking: str = "default",
        img_urls: list[str] | None = None,
        *, video_urls: list[str] | None = None,
        request_blocks: tuple[RequestContextBlock, ...] = (),
    ) -> str:
        """
        使用临时上下文异步流式执行一轮 Agent 流程, 返回最终模型输出

        参数:
        - user_input: 用户输入
        - callback: 是否回调回复, 默认开启
        - max_iterations: 最大迭代次数, 默认 10, 0 表示不限轮数
        - thinking: 模型思考强度, 默认 default 不发送思考参数
        - img_urls: 随请求发送的图片 URL 列表
        - video_urls: 视频来源列表, 默认 None

        返回:
        - 最终模型输出
        """
        system_messages = self._get_system_messages(self.ctx.get_context())
        await self._restore_context_keep_system(system_messages)

        try:
            return await self.stream_full_agent(
                user_input,
                callback=callback,
                max_iterations=max_iterations,
                thinking=thinking,
                img_urls=img_urls, video_urls=video_urls, request_blocks=request_blocks,
            )
        finally:
            await self._restore_context_keep_system(system_messages)

    def reset_llm(self, llm: AsyncLLM):
        """
        重置会话模型

        参数:
        - llm: 模型实例
        """
        self.llm = llm

    async def forward(self, *input: Any, **kwargs: Any) -> Any:
        """
        执行工作流

        参数:
        - input: 输入
        - kwargs: 额外关键字参数

        返回:
        - Any: 执行工作流
        """
        return None

    async def __call__(self, *input: Any, **kwargs: Any):
        await self.initialize()
        result = await self.forward(*input, **kwargs)
        return result
