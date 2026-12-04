"""
异步简易会话入口

组合主工作流, 插件与会话边界处理器, 支持可选的任务恢复,
通过显式插件环境约束插件适用范围
"""

from __future__ import annotations

from satrap.core.type.plugin.background import BackgroundJobNotice
from contextlib import nullcontext
from satrap.core.type.model import RequestContextBlock

from satrap.core.utils.context.request import freeze_request_blocks
import asyncio
from typing import Any, Callable, Iterable
import time
from uuid import uuid4
from satrap.core.APICall.LLMCall import AsyncLLM
from satrap.core.utils.TCBuilder import AsyncTool, AsyncToolsManager
from satrap.core.framework.Base import AsyncModelWorkflowFramework, AsyncSession
from satrap.core.utils.skills import SkillsManager
from satrap.core.utils.paths import get_db_path
from satrap.edictum.plugin import Plugin
from satrap.core.type.platform import CommandAction

from satrap.core.log import logger
from .utils import (
    AsyncUserInputProvider,
    AsyncApprovalProvider,
    HandlerResult,
    HandlerAbortError,
    HandlerConfig,
    HandlerContext,
    HANDLER_TIMEOUT,
    SessionHandler,
)
from satrap.core.type.plugin.compatibility import PluginEnvironment
from .base import _SessionFeatures
from . import recovery
from satrap.edictum.settings import normalize_session_settings
from . import async_plugins, async_capabilities


class AsyncSimpleSession(AsyncSession, _SessionFeatures):
    """
    异步简易会话: 单 workflow 单主模型, 直接使用 full_agent (React 范式)

    - 支持 MCP 工具注入 (add_mcp / remove_mcp)
    - 插件回调支持同步与异步函数
    - 使用前需 `await session.initialize()` (或直接调用 run, 会自动初始化)
    """

    def __init__(
        self,
        session_id: str,
        llm: AsyncLLM,
        *,
        system_prompt: str | None = None,
        default_agent_prompt_enabled: bool = False,
        thinking: str = "default",
        command_history_enabled: bool = False,
        model_params: dict[str, Any] | None = None,
        max_iterations: int = 10,
        tools: Iterable[AsyncTool] | None = None,
        content_callback: Callable[[str], Any] | None = None,
        db_path: str = get_db_path(),
        enable_checkpoint: bool = True,
        recoverable: bool = False,
        plugin_environment: PluginEnvironment | None = None,
        stream: bool = False,
        return_thinking: bool = False,
        thinking_callback: Callable[[str], Any] | None = None,
    ):
        """
        初始化异步简易会话, 主工作流在 initialize 中构建

        参数:
        - session_id: 会话 ID
        - llm: 主模型实例
        - system_prompt: 系统提示词, 默认 None 保留已有系统提示词, 提供时在初始化阶段重置
        - default_agent_prompt_enabled: 是否补充内置 Agent 提示, 默认 False
        - thinking: 默认思考强度, 默认 default 不发送思考参数; run 可逐次覆盖
        - command_history_enabled: 是否记录命令及回复到模型上下文, 默认 False
        - model_params: temperature/top_p/max_tokens 的会话覆盖, 默认 None 继承模型配置
        - max_iterations: 默认最大工具迭代次数, 默认 10, 0 表示不限轮数; run 可逐次覆盖
        - tools: 初始工具列表, 默认 None 表示不预注册工具
        - content_callback: 内容回调, 用于模型与命令输出, 默认 None 表示不回调
        - db_path: 上下文, 检查点与执行记录数据库路径, 默认使用 get_db_path() 返回的路径
        - enable_checkpoint: 是否启用会话级检查点, 默认 True, 与 recoverable 独立控制
        - recoverable: 是否启用可恢复 Agent 执行, 默认 False; 为 True 时持久化主工作流的模型与工具步骤
        - plugin_environment: 插件适用环境, 默认 None 使用 embedded; Chat 或平台入口应显式提供对应环境
        - stream: 默认是否流式调用模型, 默认 False
        - return_thinking: 是否回传模型思考内容, 默认 False
        - thinking_callback: 思考内容回调, 默认 None 时复用 content_callback

        恢复边界:
        - 中断任务可通过 resume_run(run_id) 恢复, 已完成步骤复用保存结果
        - 恢复不重放会话输入和输出处理器, 工具结果未知时按恢复策略重试或等待人工确认
        - recoverable 不等同于检查点, 也不表示进程启动后自动恢复任务
        """
        if type(command_history_enabled) is not bool:
            raise ValueError("command_history_enabled 必须是布尔值")
        self.command_history_enabled = command_history_enabled
        self.default_agent_prompt_enabled = default_agent_prompt_enabled
        self.recoverable = recoverable
        self.plugin_environment = plugin_environment or PluginEnvironment()
        self.subagent_job_notifier: Callable[[str, str], None] | None = None
        """宿主可接收后台子代理整批终态, 参数依次为任务标识和状态"""
        self.background_job_notifier: Callable[[BackgroundJobNotice], None] | None = None
        """当前宿主接收后台工具结果, 决定是否送入主工作流"""
        super().__init__(
            session_id,
            content_callback,
            db_path=db_path,
            enable_checkpoint=enable_checkpoint,
        )
        self._init_llm = llm
        self._init_system_prompt = system_prompt
        self._init_content_callback = content_callback
        self._init_return_thinking = return_thinking
        self._init_thinking_callback = thinking_callback
        self._init_tools: list[AsyncTool] = list(tools or [])
        self._init_skills: list[str] = []
        settings = normalize_session_settings({"thinking": thinking, "max_iterations": max_iterations,
                                               "model_params": {} if model_params is None else model_params})
        self.default_thinking: str = thinking
        self.default_max_iterations: int = settings["max_iterations"]
        self.configured_max_iterations: int = settings["max_iterations"]
        self._init_model_params: dict[str, Any] = settings["model_params"]
        self._db_path = db_path
        self._wf: AsyncModelWorkflowFramework | None = None
        self._init_handler_registry()
        self._skills_manager: SkillsManager | None = None
        self._mcp_clients: dict[str, tuple[Any, list[Any]]] = {}
        self._init_lock = asyncio.Lock()
        self._run_lock = asyncio.Lock()
        """run 串行化锁: 同一会话不支持并发 run (第二个 run 排队等待)"""
        self.approval_provider: AsyncApprovalProvider | None = None
        """单次编程审批专用回调, 不接受普通用户提问的文本回答"""
        self.user_input_provider: AsyncUserInputProvider | None = None
        """用户输入通道: 仅供 ask_user 获取缺失信息使用 (CLI 或 Web 前端均可注入)"""
        self.stream = stream

    async def _async_init(self):
        """构建主工作流 (AsyncSession.initialize 自动调用, run 前就绪, 并发安全)"""
        if self._wf is not None:
            return
        async with self._init_lock:
            if self._wf is not None:
                return
            wf_id = self.workflow_id_assign("main")
            wf = AsyncModelWorkflowFramework(
                self._init_llm,
                context_id=wf_id,
                tools_manager=AsyncToolsManager(),
                recoverable=self.recoverable,
                system_prompt=self._init_system_prompt,
                default_agent_prompt_enabled=self.default_agent_prompt_enabled,
                content_callback=self._init_content_callback,
                return_thinking=self._init_return_thinking,
                thinking_callback=self._init_thinking_callback,
                db_path=self._db_path,
            )
            await wf.initialize()
            self._track_workflow_context(wf_id, wf.ctx)
            self._wf = wf
            wf.tools_manager.effectiveness_guard = self._tool_effective
            if self._init_model_params:
                wf.llm.set_parameters(**self._init_model_params)
            try:
                for tool in self._init_tools:
                    wf.tools_manager.register_tool(tool)
                for skill_name in self._init_skills:
                    if not await self._get_skills_manager().activate_async(
                        skill_name, wf
                    ):
                        logger.warning(f"[edictum] 初始化时技能 {skill_name} 激活失败")
            finally:
                self._init_tools = []
                self._init_skills = []

    def _require_wf(self) -> AsyncModelWorkflowFramework:
        """
        获取主工作流, 未初始化时抛错

        返回:
        - AsyncModelWorkflowFramework: 主工作流, 未初始化时抛错
        """
        if self._wf is None:
            raise RuntimeError("工作流未初始化, 请先 await session.initialize()")
        return self._wf

    # ---------- 属性代理 ----------

    @property
    def llm(self) -> AsyncLLM:
        """
        主模型实例

        返回:
        - AsyncLLM: 主模型实例
        """
        return self._require_wf().llm

    @llm.setter
    def llm(self, value: AsyncLLM) -> None:
        """
        执行 `llm` 操作

        参数:
        - value: 输入值
        """
        if self._wf is None:
            self._init_llm = value
            return
        self._wf.llm = value

    @property
    def ctx(self):
        """
        主工作流上下文

        返回:
        - 主工作流上下文
        """
        return self._require_wf().ctx

    @property
    def tools_manager(self) -> AsyncToolsManager:
        """
        主工作流工具管理器

        返回:
        - AsyncToolsManager: 主工作流工具管理器
        """
        return self._require_wf().tools_manager

    def get_context_stats(self) -> dict[str, Any] | None:
        """
        返回最近一轮模型调用的上下文统计

        返回:
        - dict[str, Any] | None: 没有模型请求时为 None
        """
        return self._require_wf().get_context_stats()

    # ---------- 调用入口 ----------

    async def run(
        self,
        user_input: str,
        img_urls: list[str] | None = None,
        *,
        thinking: str | None = None,
        max_iterations: int | None = None,
        video_urls: list[str] | None = None,
        request_blocks: tuple[RequestContextBlock, ...] = (),
    ) -> str | CommandAction:
        """
        执行一轮 Agent 流程 (React 范式), 返回最终模型输出

        参数:
        - user_input: 用户输入
        - img_urls: 图片 URL 列表 (多模态)
        - thinking: 模型思考强度, 默认 None 使用会话配置, 流式和非流式均支持
        - max_iterations: 最大工具调用迭代次数, 0 表示不限轮数, 默认 None 使用会话配置
        - video_urls: 视频来源列表, 默认 None

        处理器语义 (与同步版一致): 短路/改写/隔离/超时/finally, 见 SimpleSession.run

        并发: 同一会话的 run 经 _run_lock 串行执行 (不支持并发 run, 第二个 run 排队等待)

        返回:
        - str | CommandAction: 命令结果或最终模型输出
        """
        async with self._run_lock:
            self._require_wf().reset_context_stats()
            history_revision = getattr(self.ctx, "_edit_revision", 0)
            if self._skills_manager is not None:
                await asyncio.to_thread(self._skills_manager.refresh)
            command_result, is_command = await self.cmd_process(user_input)
            if isinstance(command_result, CommandAction) and command_result.action == "run_task":
                user_input = command_result.user_input
                request_blocks = (*request_blocks, *command_result.request_blocks)
                is_command = False
            if is_command:
                if isinstance(command_result, CommandAction):
                    return command_result
                if (self.command_history_enabled and not getattr(self.command_handler, "_execution_failed", False)
                    and history_revision == getattr(self.ctx, "_edit_revision", 0)):
                    messages = [{"role": "user", "content": user_input}]
                    if command_result is not None:
                        messages.append({"role": "assistant", "content": str(command_result)})
                    await self.ctx.add_turn_messages(messages)
                return "" if command_result is None else str(command_result)

            thinking = self.default_thinking if thinking is None else thinking
            max_iterations = self.default_max_iterations if max_iterations is None else max_iterations
            wf = self._require_wf()
            if self._plugin_interop_runtime is not None:
                await self._plugin_interop_runtime.synchronize_skills_async()
            with self._registry_lock:
                self._active_runs += 1
                handlers = self._enabled_handlers()
            try:
                from satrap.core.telemetry.capture import current_scope

                model_config = getattr(self, "model_config", "") or getattr(self.llm, "model_config_name", "") or current_scope().model_config
                model_id = str(getattr(self.llm, "model", "") or "")
                ctx = HandlerContext(
                    config=HandlerConfig(
                        original_input=user_input,
                        img_urls=img_urls,
                        thinking=thinking,
                        max_iterations=max_iterations, video_urls=video_urls,
                        call_id=uuid4().hex,
                        model_config=str(model_config or ""),
                        model_id=model_id,
                    ),
                    text=user_input,
                    request_blocks=list(freeze_request_blocks(request_blocks)),
                )
                text = user_input
                final_override: str | None = None
                for p in handlers:
                    if p.before_user_send is None:
                        continue
                    out = await self._invoke_handler_async(
                        p, "before_user_send", p.before_user_send, text, ctx
                    )
                    if isinstance(out, HandlerResult):
                        if out.action == "continue":
                            text = out.text
                            ctx.text = text
                            continue
                        if out.action == "abort":
                            ctx.outcome = "abort"
                            raise HandlerAbortError(out.text)
                        # respond / reject: 短路, 跳过模型调用
                        final_override = out.text
                        ctx.outcome = out.action
                        logger.info(
                            f"[edictum] 处理器 {p.name}.before_user_send 短路 ({out.action})"
                        )
                        break
                    if isinstance(out, str):
                        text = out
                        ctx.text = text
                    elif out is not None:
                        logger.warning(
                            f"[edictum] 处理器 {p.name}.before_user_send 返回不支持的类型 {type(out).__name__}, 已忽略"
                        )

                if final_override is None:
                    for p in handlers:
                        if p.after_user_send is None:
                            continue
                        await self._invoke_handler_async(
                            p, "after_user_send", p.after_user_send, text, ctx
                        )

                    for p in handlers:
                        if p.before_model_reply is None:
                            continue
                        await self._invoke_handler_async(
                            p, "before_model_reply", p.before_model_reply, ctx
                        )

                if self.recoverable:
                    recovery.prepare_session_recovery(self)

                if final_override is None and self._skills_manager is not None:
                    ctx.request_blocks.extend(self._skills_manager.take_forced(self._require_wf()))
                frozen_blocks = freeze_request_blocks(ctx.request_blocks)
                result: str | None = None
                ctx.error = None
                try:
                    if final_override is not None:
                        result = final_override
                    elif self.stream:
                        result = await wf.stream_full_agent(
                            text,
                            img_urls=img_urls,
                            thinking=thinking,
                            max_iterations=max_iterations, video_urls=video_urls, request_blocks=frozen_blocks,
                        )
                    else:
                        result = await wf.full_agent(
                            text,
                            img_urls=img_urls,
                            thinking=thinking,
                            max_iterations=max_iterations, video_urls=video_urls, request_blocks=frozen_blocks,
                        )
                except BaseException as e:
                    ctx.error = e
                    raise
                finally:
                    for p in handlers:
                        if p.after_model_reply is None:
                            continue
                        out = await self._invoke_handler_async(
                            p, "after_model_reply", p.after_model_reply, result, ctx
                        )
                        if ctx.error is None and isinstance(out, str):
                            result = out

                return result if result is not None else ""
            finally:
                pending: list[SessionHandler] = []
                with self._registry_lock:
                    self._active_runs -= 1
                    if self._active_runs == 0:
                        pending, self._pending_close = self._pending_close, []
                for h in pending:
                    await asyncio.to_thread(self._close_handler, h.name, h)

    async def _invoke_handler_async(
        self,
        handler: SessionHandler,
        stage: str,
        fn: Callable[..., Any],
        *args: Any,
    ) -> Any:
        """
        调用单个处理器回调 (异步): 同步回调投入工作线程 + wait_for 超时, 异常/超时隔离 + 耗时观测

        参数:
        - handler: 处理器
        - stage: 处理阶段
        - fn: 待调用函数
        - args: 额外位置参数

        超时 = "放弃等待"而非"终止执行": 超时后框架不再等结果, 但底层 to_thread
        工作线程仍跑完 -- handler 应避免无限阻塞, 网络调用自设超时

        返回:
        - Any: 调用单个处理器回调 (异步): 同步回调投入工作线程 + wait_for 超时, 异常/超时隔离 + 耗时观测
        """
        t0 = time.perf_counter()
        timeout = HANDLER_TIMEOUT if handler.timeout is None else handler.timeout
        try:
            scope = self._plugin_interop.execution(handler.owner_plugin, "handlers", handler.name) if handler.owner_plugin else nullcontext()
            with scope:
                return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout)
        except HandlerAbortError:
            raise
        except Exception as e:  # 含 asyncio.TimeoutError
            if handler.error_policy == "abort":
                raise HandlerAbortError(
                    f"处理器 {handler.name}.{stage} 异常: {e}"
                ) from e
            logger.error(f"[edictum] 处理器 {handler.name}.{stage} 异常/超时: {e}")
            return None
        finally:
            logger.debug(
                f"[edictum] 处理器 {handler.name}.{stage} 耗时 {time.perf_counter() - t0:.3f}s"
            )

    async def __call__(self, user_input: str, **kwargs: Any) -> str | CommandAction:
        return await self.run(user_input, **kwargs)

    async def resume_run(self, run_id: str) -> str:
        """从保存步骤继续, 不重放 SessionHandler"""
        return await recovery.resume_async(self, run_id)

    async def list_runs(self):
        """查询当前会话任务状态"""
        await self.initialize()
        return recovery.summaries(self)

    async def abort_run(self, run_id: str) -> None:
        """终止未完成的任务"""
        await self.initialize()
        recovery.store_for_session(self).abort(run_id)

    async def retry_uncertain_step(self, run_id: str, step_id: str) -> None:
        """明确授权未知结果工具步骤重试"""
        await self.initialize()
        recovery.store_for_session(self).authorize_retry(run_id, step_id)

    # ---------- 命令管理 ----------

    def add_command(self, name: str, handler: Callable[..., Any], intro: str = "None"):
        """注册命令"""
        return async_capabilities.add_command(self, name, handler, intro)

    def remove_command(self, name: str) -> bool:
        """注销命令"""
        return async_capabilities.remove_command(self, name)

    def enable_command(self, name: str) -> bool:
        """启用命令"""
        return async_capabilities.enable_command(self, name)

    def disable_command(self, name: str) -> bool:
        """停用命令"""
        return async_capabilities.disable_command(self, name)

    def is_command_enabled(self, name: str) -> bool:
        """检查命令是否启用"""
        return async_capabilities.is_command_enabled(self, name)

    def list_commands(self) -> dict[str, str]:
        """列出已注册命令及其简介"""
        return async_capabilities.list_commands(self)

    # ---------- 工具管理 ----------

    def add_tool(self, tool: AsyncTool):
        """注册工具 (初始化前注册会延迟到 initialize 时生效)"""
        return async_capabilities.add_tool(self, tool)

    def add_tools(self, *tools: AsyncTool):
        """批量注册工具"""
        return async_capabilities.add_tools(self, *tools)

    def remove_tool(self, name: str) -> bool:
        """注销工具"""
        return async_capabilities.remove_tool(self, name)

    def enable_tool(self, name: str) -> bool:
        """启用工具"""
        return async_capabilities.enable_tool(self, name)

    def disable_tool(self, name: str) -> bool:
        """停用工具"""
        return async_capabilities.disable_tool(self, name)

    def is_tool_enabled(self, name: str) -> bool:
        """检查工具是否启用"""
        return async_capabilities.is_tool_enabled(self, name)

    def list_tools(self) -> list[str]:
        """列出已注册工具名"""
        return async_capabilities.list_tools(self)

    # ---------- skill 管理 ----------

    async def add_skill(
        self, skill_name: str, skills_manager: SkillsManager | None = None
    ) -> bool:
        """加载并激活技能到主工作流 (初始化前注册会延迟到 initialize 时生效)"""
        return await async_capabilities.add_skill(self, skill_name, skills_manager)

    async def remove_skill(self, skill_name: str) -> bool:
        """从工作流卸载并从管理器移除技能定义"""
        return await async_capabilities.remove_skill(self, skill_name)

    async def enable_skill(self, skill_name: str) -> bool:
        """重新激活技能"""
        return await async_capabilities.enable_skill(self, skill_name)

    async def disable_skill(self, skill_name: str) -> bool:
        """停用技能 (从工作流卸载, 保留注册)"""
        return await async_capabilities.disable_skill(self, skill_name)

    # ---------- MCP 管理 ----------

    async def add_mcp(
        self, name: str, client: Any, name_prefix: str | None = None
    ) -> list[Any]:
        """接入 MCP Server, 将远程工具注册到主工作流"""
        return await async_capabilities.add_mcp(self, name, client, name_prefix)

    async def remove_mcp(self, name: str) -> bool:
        """移除 MCP 连接: 注销其全部工具并断开连接"""
        return await async_capabilities.remove_mcp(self, name)

    def enable_mcp(self, name: str) -> bool:
        """启用 MCP 连接的全部工具"""
        return async_capabilities.enable_mcp(self, name)

    def disable_mcp(self, name: str) -> bool:
        """停用 MCP 连接的全部工具"""
        return async_capabilities.disable_mcp(self, name)

    def list_mcp(self) -> list[str]:
        """列出已接入的 MCP 连接名"""
        return async_capabilities.list_mcp(self)

    # ---------- 处理器管理 (注册表实现在 _HandlerRegistryMixin) ----------

    def _tool_effective(self, tool_name: str) -> bool:
        """工具生效过滤 (执行路径合成): 所属插件缺失或启用时生效"""
        return async_capabilities._tool_effective(self, tool_name)

    # ---------- 插件管理 (目录插件包) ----------

    async def install_plugin(
        self, path: str, config: dict[str, Any] | None = None
    ) -> Plugin:
        """安装目录插件 (异步版支持 mcp.py, 自动接入 MCP 客户端)"""
        return await async_plugins.install_plugin(self, path, config)

    async def uninstall_plugin(self, name: str) -> bool:
        """卸载插件: 回收其全部能力 (含断开 MCP 连接), 不留孤儿"""
        return await async_plugins.uninstall_plugin(self, name)

    async def enable_plugin(self, name: str) -> bool:
        """启用插件 (按独立状态恢复名下能力, 独立停用的保持停用)"""
        return await async_plugins.enable_plugin(self, name)

    async def disable_plugin(self, name: str) -> bool:
        """停用插件 (压制名下全部能力, 不改独立状态; 工具/处理器由执行路径合成压制)"""
        return await async_plugins.disable_plugin(self, name)


    # ---------- 模型与流式 ----------

    def set_llm(self, llm: AsyncLLM):
        """替换主模型 (未初始化时延迟到 initialize 生效)"""
        return async_capabilities.set_llm(self, llm)

    def set_model_parameters(self, **kwargs: Any):
        """调整主模型调用参数 (未初始化时延迟到 initialize 生效)"""
        return async_capabilities.set_model_parameters(self, **kwargs)

    def reload_llm(self, llm: AsyncLLM):
        """重载 LLM 实例 (AsyncSession 兼容接口)"""
        return async_capabilities.reload_llm(self, llm)
