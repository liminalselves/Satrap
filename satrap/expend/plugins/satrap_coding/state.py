"""
satrap_coding 插件级共享状态: 工具/命令/处理器共享同一实例

关键: /plan 设置的计划模式必须作用于工具审批引擎, /goal 注入必须与命令写入的目标一致,
因此 tools.py / commands.py / handlers.py 通过本模块获取同一份状态 (按会话隔离)

注: 长期记忆已移交 memory 插件, 本插件不再持有 MemoryStore
"""
from __future__ import annotations

import asyncio
from threading import RLock
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, cast
import json
import uuid

from satrap.expend.plugins.satrap_coding.core.goal_state import GoalState
from satrap.core.plugin_interop.environment import environment_snapshot
from satrap.core.approval.state import session_approval
from satrap.core.utils.paths import get_project_root
from satrap.core.storage import storage_key
from satrap.core.utils.attributes import safe_getattr

from satrap.core.log import logger



if TYPE_CHECKING:
    from satrap.edictum import AsyncSimpleSession, SimpleSession
    from .tools.subagent_jobs import SubagentJobs
    from .tools.shell_jobs import ShellJobs

    SessionType = SimpleSession | AsyncSimpleSession
    """插件支持的会话类型"""


_FALLBACK_LOCK = RLock()   # 独立构造工具的轻量嵌入会话可能尚未初始化处理器锁
_TODO_FILE_LOCK = RLock()
VALID_TODO_STATUSES = ("pending", "in_progress", "done", "failed", "skipped")


def resolve_coding_data_root(session_root: Path | None) -> Path | None:
    """根据宿主 session_root 解析 satrap_coding 的持久化缓存目录"""
    if session_root is None:
        return None
    return Path(str(session_root)) / "cache" / "satrap_coding"


def normalize_todo_item(raw: object, *, fallback_id: str = "") -> dict[str, Any] | None:
    """将任意待办字典规范化为含 id, text, done, status 的统一条目"""
    if not isinstance(raw, dict):
        return None
    item_map = cast(dict[str, Any], raw)
    text = str(item_map.get("text") or item_map.get("title") or "").strip()
    if not text:
        return None
    raw_status = str(item_map.get("status") or "").strip().lower()
    if raw_status in VALID_TODO_STATUSES:
        status = raw_status
    else:
        status = "done" if bool(item_map.get("done")) else "pending"
    item_id = str(item_map.get("id") or fallback_id or f"todo-{uuid.uuid4().hex[:8]}").strip()
    return {
        "id": item_id,
        "text": text,
        "done": status == "done",
        "status": status,
    }


def load_todos(path: Path | None) -> list[dict[str, Any]]:
    """从 todos.json 读取并规范化任务列表, 文件缺失时返回空列表"""
    if path is None or not path.exists():
        return []
    with _TODO_FILE_LOCK:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as error:
            logger.warning(f"[satrap_coding] 读取 todos.json 失败 ({path}): {error}")
            return []
    raw_items: object = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(raw_items, list):
        return []
    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(cast(list[object], raw_items), 1):
        normalized = normalize_todo_item(entry, fallback_id=f"todo-{idx}")
        if normalized is not None:
            items.append(normalized)
    return items


def save_todos(path: Path | None, items: list[dict[str, Any]]) -> None:
    """原子持久化任务列表到 todos.json"""
    if path is None:
        return
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(items, 1):
        item = normalize_todo_item(entry, fallback_id=f"todo-{idx}")
        if item is not None:
            normalized.append(item)
    with _TODO_FILE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"items": normalized}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


def _build_state(session: SessionType, data_root: Path) -> dict[str, Any]:
    """
    构建一份插件状态 (权限引擎 / 目标状态 / 任务清单)

    参数:
    - session: 会话
    - data_root: 插件数据目录

    返回:
    - dict[str, Any]: 构建一份插件状态 (权限引擎 / 目标状态 / 任务清单)
    """
    engine = session_approval(session, legacy_root=data_root)
    goals = GoalState(file_path=data_root / "goal.json")
    todos_path = data_root / "todos.json"
    return {
        "engine": engine,
        "goals": goals,
        "todos": {"items": load_todos(todos_path)},
        "todos_path": todos_path,
        "_data_root": str(data_root),
    }


def get_plugin_state(
    session: SessionType,
    data_root: Path | None = None,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    获取实际会话对象持有的 coding 状态, 不受模块导入别名影响

    参数:
    - session: 会话
    - data_root: 显式数据根, 仅供独立调用使用
    - config: 合成后的插件配置, 宿主缓存根优先于其中的 data_root

    已初始化的状态不允许改绑目录, 避免工具和命令捕获不同引擎; 改配须先卸载

    返回:
    - dict[str, Any]: 当前会话的共享状态; 显式请求不同数据根时抛出 ValueError
    """
    session_root = environment_snapshot(session).session_root
    session_cache = session_root / "cache" if session_root is not None else None
    session_context = safe_getattr(session, "session_ctx")
    context_database = safe_getattr(session_context, "db_path")
    if session_cache:
        default_root = Path(str(session_cache)) / "satrap_coding"
    elif context_database:
        default_root = (
            Path(str(context_database)).resolve().parent
            / "sessions"
            / storage_key(session.session_id, fallback="session")
            / "cache"
            / "satrap_coding"
        )
    else:
        default_root = get_project_root() / ".satrap" / "data" / "unscoped" / storage_key(
            session.session_id,
            fallback="session",
        )
    configured_root = (config or {}).get("data_root")
    selected_root = default_root
    if configured_root and not session_cache:
        selected_root = Path(str(configured_root))
    resolved_data_root = (data_root or selected_root).resolve()
    with getattr(session, "_registry_lock", _FALLBACK_LOCK):
        state = getattr(session, "_coding_plugin_state", None)
        if state is None:
            state = _build_state(session, resolved_data_root)
            setattr(session, "_coding_plugin_state", state)
        elif (data_root is not None or config is not None) and state.get("_data_root") != str(resolved_data_root):
            raise ValueError("插件数据目录已绑定, 更改配置前请先卸载 satrap_coding")
    return state


def reset_plugin_state(session: SessionType) -> None:
    """
    卸载插件时重置会话状态 (下次安装重建)

    参数:
    - session: 会话
    """
    _detach_plugin_state(session)


def _detach_plugin_state(session: SessionType) -> list[SubagentJobs | ShellJobs]:
    """
    停止后台任务并断开插件状态, 返回待回收的异步任务表

    参数:
    - session: 正在清理编程插件的会话
    """
    with getattr(session, "_registry_lock", _FALLBACK_LOCK):
        state = getattr(session, "_coding_plugin_state", None)
        if state is None:
            return []
        jobs = [cast("SubagentJobs | ShellJobs", state[key]) for key in ("subagent_jobs", "shell_jobs") if key in state]
        for registry in jobs:
            registry.close()
        servers = state.get("language_servers")
        if servers is not None:
            servers.close()
        delattr(session, "_coding_plugin_state")
        session_approval(session).set_plan_mode(False)   # 只解除 coding 计划限制, 保留宿主审批模式
        return jobs


def cleanup(session: SessionType) -> Awaitable[object] | None:
    """
    插件卸载回调, 异步宿主等待现有探索和命令退出后再释放资源

    参数:
    - session: 正在卸载编程插件的会话
    """
    jobs = _detach_plugin_state(session)
    return asyncio.gather(*(registry.drain() for registry in jobs)) if jobs else None
