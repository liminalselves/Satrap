"""
satrap_coding 插件声明式前端数据与交互回调

读取当前对话的 todos.json 与 goal.json 并响应侧栏/停靠栏动作
"""
from __future__ import annotations

from typing import Any

from satrap.expend.plugins.satrap_coding.state import load_todos, resolve_coding_data_root, save_todos
from satrap.expend.plugins.satrap_coding.core.goal_state import GoalState
from satrap.core.type.plugin.frontend import FrontendActionResult, FrontendViewContext
from satrap.core.plugin_interop.capabilities import PluginHost, StandalonePluginHost


def _empty_view_data() -> dict[str, Any]:
    """返回无持久化数据或尚未绑定对话时的安全默认视图字典"""
    return {
        "todos": [],
        "total_count": 0,
        "done_count": 0,
        "in_progress_count": 0,
        "has_todos": False,
        "badge_text": "",
        "dock_title": "任务清单",
        "has_goal": False,
        "goal_text": "",
        "goal_status": "",
        "goal_status_label": "",
        "goal_done": 0,
        "goal_total": 0,
        "goal_summary": "",
        "has_goal_subtasks": False,
    }


def _goal_status_text(status: str) -> str:
    """将 /goal 内部状态值映射为简洁中文状态文案"""
    if status == "done":
        return "已完成"
    if status == "active":
        return "进行中"
    return status


def get_frontend_data(
    context: FrontendViewContext,
    config: dict[str, Any],
    *,
    plugin_host: PluginHost | StandalonePluginHost,
) -> dict[str, Any]:
    """
    构建 satrap_coding 的侧栏与停靠栏前端渲染数据

    参数:
    - context: 当前请求的前端视图上下文
    - config: 插件全局生效配置
    - plugin_host: 受控宿主接口

    返回:
    - 包含任务列表, 完成统计与持续目标状态的纯 JSON 字典
    """
    del config
    data_root = resolve_coding_data_root(plugin_host.environment_snapshot().session_root)
    if data_root is None:
        return _empty_view_data()

    todos_raw = load_todos(data_root / "todos.json")
    todos = [
        {
            "id": str(item.get("id") or f"todo-{index}"),
            "index": index,
            "title": str(item.get("text") or ""),
            "status": str(item.get("status") or "pending"),
            "done": bool(item.get("done")),
        }
        for index, item in enumerate(todos_raw, 1)
    ]
    total_count = len(todos)
    done_count = sum(1 for item in todos if item["status"] == "done")
    in_progress_count = sum(1 for item in todos if item["status"] == "in_progress")

    goal: dict[str, Any] | None = None
    if context.conversation_id:
        goal = GoalState(file_path=data_root / "goal.json").get_goal(context.conversation_id)
    has_goal = isinstance(goal, dict) and bool(str(goal.get("text") or "").strip())
    raw_goal_todos = goal.get("todos") if isinstance(goal, dict) else None
    goal_todos: list[Any] = raw_goal_todos if isinstance(raw_goal_todos, list) else []
    goal_total = len(goal_todos)
    goal_done = sum(1 for entry in goal_todos if isinstance(entry, dict) and bool(entry.get("done")))
    goal_status = str(goal.get("status") or "") if isinstance(goal, dict) and has_goal else ""
    goal_status_label = _goal_status_text(goal_status)
    goal_summary = f"{goal_done}/{goal_total} 子任务" if goal_total > 0 else goal_status_label

    return {
        "todos": todos,
        "total_count": total_count,
        "done_count": done_count,
        "in_progress_count": in_progress_count,
        "has_todos": total_count > 0,
        "badge_text": f"{done_count}/{total_count}" if total_count > 0 else "",
        "dock_title": f"{done_count}/{total_count} steps" if total_count > 0 else "任务清单",
        "has_goal": has_goal,
        "goal_text": str(goal.get("text") or "").strip() if isinstance(goal, dict) and has_goal else "",
        "goal_status": goal_status,
        "goal_status_label": goal_status_label,
        "goal_done": goal_done,
        "goal_total": goal_total,
        "goal_summary": goal_summary,
        "has_goal_subtasks": has_goal and goal_total > 0,
    }


def invoke_frontend_action(
    action: str,
    params: dict[str, Any],
    context: FrontendViewContext,
    config: dict[str, Any],
    *,
    plugin_host: PluginHost | StandalonePluginHost,
) -> FrontendActionResult:
    """
    执行 satrap_coding 白名单声明的前端动作并通知挂载点刷新

    参数:
    - action: 动作名称 (toggle_todo / clear_todos)
    - params: 经 schema 校验后的动作参数
    - context: 前端视图上下文
    - config: 插件全局生效配置
    - plugin_host: 受控宿主接口

    返回:
    - 动作执行结果回执
    """
    del context, config
    data_root = resolve_coding_data_root(plugin_host.environment_snapshot().session_root)
    if data_root is None:
        return FrontendActionResult(ok=False, message="当前对话尚未绑定工作区存储")
    todos_path = data_root / "todos.json"

    if action == "toggle_todo":
        index = int(params["index"])
        items = load_todos(todos_path)
        if index < 1 or index > len(items):
            return FrontendActionResult(ok=False, message=f"任务序号无效: {index}")
        target = items[index - 1]
        next_done = target.get("status") != "done"
        target["status"] = "done" if next_done else "pending"
        target["done"] = next_done
        save_todos(todos_path, items)
        plugin_host.ui.notify("chat-sidebar", "chat-dock")
        return FrontendActionResult(ok=True, message=f"任务 {index} {'已完成' if next_done else '已恢复待办'}")

    if action == "clear_todos":
        items = load_todos(todos_path)
        count = len(items)
        save_todos(todos_path, [])
        plugin_host.ui.notify("chat-sidebar", "chat-dock")
        return FrontendActionResult(ok=True, message=f"任务清单已清空 ({count} 项)")

    return FrontendActionResult(ok=False, message=f"未知动作: {action}")
