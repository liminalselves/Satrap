"""
编程插件工具构造入口

应用插件配置并构造同步或异步工具, 绑定会话权限引擎与工作区,
路径, 默认超时, 环境放行列表和保护目录按实例注入, 不保存为跨会话共享权限
"""

from __future__ import annotations
import subprocess
import asyncio
import inspect
from pathlib import Path
import shutil
from typing import (
    Any,
    Awaitable,
    Callable,
    cast,
)
import uuid
import os
import re

from satrap.expend.plugins.satrap_coding.core.command_gate import classify_command
from satrap.core.approval.policy import (
    PermissionDecision,
    PermissionEngine,
    RiskLevel,
)
from satrap.expend.plugins.satrap_coding.state import get_plugin_state
from satrap.edictum.plugin.resources import PluginResources
from satrap.edictum.simple_session.recovery import store_for_session
from satrap.core.type.plugin.background import BackgroundJobNotice
from satrap.core.utils.config_text import comma_names
from satrap.core.utils.TCBuilder import AsyncTool, Tool
from satrap.core.framework.Base import (
    AsyncModelWorkflowFramework,
    ModelWorkflowFramework,
)
from satrap.core.utils.paths import get_project_root
from .async_interaction import AsyncAskUserTool, AsyncShellTool, AsyncSubAgentTool
from satrap.core.utils.attributes import safe_getattr, safe_getattr_callable

from .sync_interaction import AskUserTool, ShellTool, SubAgentTool
from satrap.edictum import AsyncSimpleSession, SimpleSession, PluginHost
from .async_write import AsyncApplyPatchTool, AsyncWriteFileTool, AsyncEditFileTool, AsyncSearchReplaceTool
from .sync_write import ApplyPatchTool, WriteFileTool, EditFileTool, SearchReplaceTool
from .async_read import (
    AsyncReadFileTool,
    AsyncListDirTool,
    AsyncGlobFilesTool,
    AsyncGrepFilesTool,
    AsyncTodoWriteTool,
)
from .constants import (
    WORKSPACE_ROOT,
    _PROTECTED_DIRS,
    _PROTECTED_FILES,
    _SYSTEM_PROTECTED_ROOT,
    _SUBAGENT_PROMPT,
    DEFAULT_SANDBOX_ROOT,
)
from .sync_read import (
    ReadFileTool,
    ListDirTool,
    GlobFilesTool,
    GrepFilesTool,
    TodoWriteTool,
)
from .approval import (
    _parse_integer_argument,
    _ask_user_sync,
    _ask_user_async,
    _call_user_input_provider,
    _approve_sync,
    _approve_async,
)
from .subagent import DEFAULT_SUBAGENT_CONCURRENCY, MAX_SUBAGENT_CONCURRENCY, _CodingSubAgent, _AsyncCodingSubAgent
from .subagent_jobs import AsyncSubagentControlTool, SubagentJobs
from .subagent_control import DurableSubagents, SubagentControlTool
from .subagent_models import SubagentModels
from .subagent_store import SubagentStore
from .shell_jobs import AsyncShellControlTool, ShellJobs
from .job_store import BackgroundJobStore
from .task_changes import TaskChangeStore
from .workspace_diff import AsyncWorkspaceDiffTool, WorkspaceDiffTool
from .workspace_undo import AsyncWorkspaceUndoTool, WorkspaceUndoTool
from .code_nav import AsyncCodeNavTool, CodeNavTool
from .lsp_transport import LanguageServers, parse_server_command
from .paths import (
    _workspace_root,
    _tool_root,
    _resolve_path,
    _resolve_grep_file,
    _protection_reason,
    _FileProtectionMixin,
    _session_sandbox_root,
    _in_sandbox,
)
from .shell import _resolve_shell_executable, _prepare_shell, _run_shell

from satrap.core.log import logger


def parse_allowed_env_vars(config: dict[str, Any]) -> frozenset[str]:
    """
    解析插件配置中的 shell 环境变量放行列表

    参数:
    - config: 插件配置

    返回:
    - frozenset[str]: 显式放行的环境变量名, 未配置或为空时返回空集合
    """
    return comma_names(config.get("allowed_env_vars"))


def get_tools(
    session: SimpleSession | AsyncSimpleSession, config: dict[str, Any] | None = None,
    resources: PluginResources | None = None, *, plugin_host: PluginHost | None = None,
) -> list[Any]:
    """
    按会话形态构建全部工具 (注入 llm / 权限引擎 / 会话引用 + 应用插件配置)

    参数:
    - session: 会话
    - config: 配置信息
    - resources: 宿主管理的命名模型资源, 未配置独立子代理模型时可省略
    - plugin_host: 可选的受控宿主入口, 独立构造时使用统一会话环境

    注: search/fetch_page 由 base_take 提供, memory 由独立记忆插件提供, 本插件只保留 coding 专属能力

    返回:
    - list[Any]: 按会话形态构建全部工具 (注入 llm / 权限引擎 / 会话引用 + 应用插件配置)
    """
    cfg = config or {}
    workspace_root = Path(str(cfg.get("workspace_root") or WORKSPACE_ROOT)).resolve()
    sandbox_root = Path(str(cfg.get("sandbox_root") or DEFAULT_SANDBOX_ROOT)).resolve()
    shell_timeout, error = _parse_integer_argument(
        cfg.get("shell_timeout", 120), "shell_timeout", minimum=1, maximum=3600
    )
    if error is not None or shell_timeout is None:
        raise ValueError(error or "shell_timeout 无效")
    subagent_concurrency, error = _parse_integer_argument(
        cfg.get("subagent_max_concurrency", DEFAULT_SUBAGENT_CONCURRENCY),
        "subagent_max_concurrency", minimum=1, maximum=MAX_SUBAGENT_CONCURRENCY,
    )
    if error is not None or subagent_concurrency is None:
        raise ValueError(error or "subagent_max_concurrency 无效")
    allowed_env = parse_allowed_env_vars(cfg)
    protected_dirs = frozenset(
        name.strip().lower()
        for name in str(cfg.get("protected_dirs") or "").split(",")
        if name.strip()
    )

    state = get_plugin_state(session, config=cfg)
    engine = cast(PermissionEngine, state["engine"])
    lsp_commands = {language: parse_server_command(cfg.get(f"{language}_lsp_command"))
                    for language in ("python", "typescript")}
    lsp_servers = state.get("language_servers")
    if not isinstance(lsp_servers, LanguageServers):
        lsp_servers = LanguageServers()
        state["language_servers"] = lsp_servers
    data_root = state.get("_data_root")
    task_changes = None
    if isinstance(data_root, (str, Path)) and data_root:
        database = safe_getattr(safe_getattr(session, "session_ctx"), "db_path")
        database_path = Path(database).resolve() if isinstance(database, (str, Path)) and database else ""
        task_changes = TaskChangeStore(Path(data_root) / "task-changes", f"{database_path}\0{session.session_id}")
    todos = cast(dict[str, Any], state["todos"])
    todos_path = cast("Path | None", state.get("todos_path"))
    role_models = SubagentModels(cfg, resources)
    workflow_ctx = safe_getattr(safe_getattr(session, "_wf"), "ctx")
    workflow_db_path = safe_getattr(workflow_ctx, "db_path")
    has_persistent_workflow_db = (
        isinstance(workflow_db_path, (str, Path))
        and bool(str(workflow_db_path))
        and str(workflow_db_path) != ":memory:"
    )
    durable = None
    if has_persistent_workflow_db:
        subagent_store = state.get("subagent_store")
        if not isinstance(subagent_store, SubagentStore):
            subagent_store = SubagentStore(workflow_db_path, session.session_id)
            state["subagent_store"] = subagent_store
        durable = DurableSubagents(session, workspace_root, subagent_store, role_models=role_models)

    if isinstance(session, AsyncSimpleSession):
        job_store = state.get("job_store")
        if not isinstance(job_store, BackgroundJobStore) and has_persistent_workflow_db:
            job_store = BackgroundJobStore(
                store_for_session(session), wake_chat=session.plugin_environment.session_type == "chat",
                subagent_scope=session.session_id,
            )
            state["job_store"] = job_store
        if not isinstance(job_store, BackgroundJobStore):
            job_store = None
        def notify_subagent(job_id: str, status: str) -> None:
            """
            将结束状态转发给当前宿主, 宿主可能在安装完成后绑定回调

            参数:
            - job_id: 已完成委派的会话内标识
            - status: 整批任务汇总后的终态
            """
            notify = session.subagent_job_notifier
            if notify is not None:
                notify(job_id, status)

        def report_job(notice: BackgroundJobNotice) -> None:
            """
            通过当前插件宿主转发结束结果, 独立工具使用所属会话回调

            参数:
            - notice: 已结束的后台工具任务
            """
            if plugin_host is not None:
                plugin_host.report_background_job(notice)
            elif session.background_job_notifier is not None:
                session.background_job_notifier(notice)

        jobs = cast("SubagentJobs | None", state.get("subagent_jobs"))
        if jobs is None:
            jobs = SubagentJobs(notify_subagent, report=report_job, max_concurrency=subagent_concurrency, store=job_store)
            state["subagent_jobs"] = jobs
        shell_jobs = cast("ShellJobs | None", state.get("shell_jobs"))
        if shell_jobs is None:
            shell_jobs = ShellJobs(report_job, store=job_store)
            state["shell_jobs"] = shell_jobs
        tools: list[Any] = [
            AsyncAskUserTool(),
            AsyncShellTool(engine, allowed_env, shell_timeout, jobs=shell_jobs),
            AsyncShellControlTool(shell_jobs),
            AsyncSubAgentTool(session.llm, session.tools_manager, jobs=jobs, durable=durable, role_models=role_models),
            AsyncSubagentControlTool(jobs, durable=durable),
            AsyncReadFileTool(),
            AsyncWriteFileTool(engine, task_changes=task_changes),
            AsyncEditFileTool(engine, task_changes=task_changes),
            AsyncSearchReplaceTool(engine, task_changes=task_changes),
            AsyncApplyPatchTool(engine, task_changes=task_changes),
            AsyncTodoWriteTool(todos, todos_path=todos_path),
            AsyncListDirTool(),
            AsyncGlobFilesTool(),
            AsyncGrepFilesTool(),
            AsyncWorkspaceDiffTool(task_changes=task_changes),
            AsyncWorkspaceUndoTool(engine, task_changes=task_changes),
            AsyncCodeNavTool(lsp_servers, lsp_commands),
        ]
    else:
        tools = [
            AskUserTool(),
            ShellTool(engine, allowed_env, shell_timeout),
            SubAgentTool(session.llm, session.tools_manager, durable=durable, role_models=role_models),
            ReadFileTool(),
            WriteFileTool(engine, task_changes=task_changes),
            EditFileTool(engine, task_changes=task_changes),
            SearchReplaceTool(engine, task_changes=task_changes),
            ApplyPatchTool(engine, task_changes=task_changes),
            TodoWriteTool(todos, todos_path=todos_path),
            ListDirTool(),
            GlobFilesTool(),
            GrepFilesTool(),
            WorkspaceDiffTool(task_changes=task_changes),
            WorkspaceUndoTool(engine, task_changes=task_changes),
            CodeNavTool(lsp_servers, lsp_commands),
        ]
        if durable is not None:
            tools.append(SubagentControlTool(durable))
    for tool in tools:
        tool._plugin_host = plugin_host
        tool.engine = engine
        tool.workspace_root = workspace_root
        tool.sandbox_root = sandbox_root
        if isinstance(tool, _FileProtectionMixin):
            tool.protected_dirs = protected_dirs
        bind = safe_getattr_callable(tool, "_bind")
        if bind is not None:
            bind(session)
    return tools
