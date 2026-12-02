"""
satrap_coding 插件命令: /goal /plan (同步 + 异步)

约定:
- build_commands(session, config) 工厂返回 (同步命令映射, 异步命令映射)
- 命令共享插件状态 (state.py), 与工具/处理器同实例: /plan 直接影响工具审批引擎

注: /memory 命令已随长期记忆移交 memory 插件
"""
from __future__ import annotations

from typing import Any, Callable

from satrap.expend.plugins.satrap_coding.core.goal_state import GoalState
from satrap.core.approval.policy import PermissionEngine
from satrap.expend.plugins.satrap_coding.state import get_plugin_state
from satrap.edictum import AsyncSimpleSession, SimpleSession


def _parse_args(args: list[str], default: str = "") -> str:
    """
    命令参数列表 -> 单字符串 (保留空格)

    参数:
    - args: 额外位置参数
    - default: 默认值

    返回:
    - str: 命令参数列表 -> 单字符串 (保留空格)
    """
    if not args:
        return default
    return " ".join(str(a) for a in args).strip()


SessionType = SimpleSession | AsyncSimpleSession
"""插件支持的会话类型"""


def _notify_goal_ui(session: SessionType, plugin_host: Any = None) -> None:
    """目标状态变更后非阻塞提示宿主刷新右侧栏"""
    ui = getattr(plugin_host, "ui", None) if plugin_host is not None else None
    if ui is not None:
        ui.notify("chat-sidebar")
        return
    notifier = getattr(session, "plugin_frontend_notifier", None)
    if callable(notifier):
        notifier("satrap_coding", ("chat-sidebar",))


def _cmd_goal_impl(
    state: dict[str, Any],
    session: SessionType,
    args: list[str],
    *,
    plugin_host: Any = None,
) -> str:
    """
    目标命令: 设置 / status / done / clear / todo / todo-done

    参数:
    - state: 状态
    - session: 会话
    - args: 额外位置参数
    - plugin_host: 可选插件宿主能力入口

    返回:
    - str: 目标命令: 设置 / status / done / clear / todo / todo-done
    """
    goals = state["goals"]
    assert isinstance(goals, GoalState)
    sid = session.session_id
    sub = args[0] if args else ""
    if sub in ("status", "show", "查看"):
        return goals.format_status(sid)
    if sub in ("done", "完成"):
        ok = goals.complete_goal(sid)
        if ok:
            _notify_goal_ui(session, plugin_host)
        return "目标已标记完成" if ok else "当前没有目标"
    if sub in ("clear", "清除"):
        ok = goals.clear_goal(sid)
        if ok:
            _notify_goal_ui(session, plugin_host)
        return "目标已清除" if ok else "当前没有目标"
    if sub in ("todo", "子任务"):
        item = _parse_args(args[1:])
        if not item:
            return "用法: /goal todo <子任务内容>"
        ok = goals.add_todo(sid, item)
        if ok:
            _notify_goal_ui(session, plugin_host)
        return "子任务已添加" if ok else "没有 active 目标, 无法添加子任务"
    if sub in ("todo-done", "完成子任务"):
        try:
            index = int(args[1])
        except (IndexError, ValueError):
            return "用法: /goal todo-done <序号>"
        if index < 1:
            return f"子任务序号无效: {index}"
        ok = goals.complete_todo(sid, index - 1)
        if ok:
            _notify_goal_ui(session, plugin_host)
        return f"子任务 {index} 已标记完成" if ok else f"子任务序号无效: {index}"
    text = _parse_args(args)
    if not text:
        return "用法: /goal <目标描述> 设置持续目标; /goal status 查看; /goal done 完成; /goal clear 清除; /goal todo <子任务>"
    goal = goals.set_goal(sid, text)
    _notify_goal_ui(session, plugin_host)
    return (
        f"目标已设置 (active): {goal['text']}\n"
        "目标自动推进已启动: 模型将连续执行直到报告完成, 每轮自动推进; "
        "/goal done 或 /goal clear 可随时停止"
    )


def _cmd_plan_impl(state: dict[str, Any], args: list[str]) -> str:
    """
    切换只读分析与规划模式, 禁止文件修改和本机命令

    参数:
    - state: 状态
    - args: 额外位置参数

    返回:
    - 模式切换结果或用法说明, 不改变当前审批模式
    """
    engine = state["engine"]
    assert isinstance(engine, PermissionEngine)
    sub = args[0] if args else "on"
    if sub in ("on", "进入", "start"):
        engine.set_plan_mode(True)
        return "已进入计划模式: 可以读取文件并分析规划, 禁止修改文件和运行本机命令; 使用 /plan off 恢复执行"
    if sub in ("off", "退出", "end"):
        engine.set_plan_mode(False)
        return "已退出计划模式: 文件修改和本机命令按当前审批模式执行"
    if sub == "approve":
        return "/plan approve 已移除 (与审批语义混淆), 请使用 /plan off 退出计划模式"
    return "用法: /plan on 进入计划模式; /plan off 退出"


def build_commands(
    session: SessionType,
    config: dict[str, Any] | None = None,
    *,
    plugin_host: Any = None,
) -> tuple[dict[str, Callable[..., Any]], dict[str, Callable[..., Any]]]:
    """
    构建插件命令: 返回 (同步命令, 异步命令) 映射

    参数:
    - session: 会话
    - config: 与工具和处理器共用的合成插件配置
    - plugin_host: 可选宿主能力入口

    返回:
    - tuple[dict[str, Callable[..., Any]], dict[str, Callable[..., Any]]]:  (同步命令, 异步命令) 映射
    """
    state = get_plugin_state(session, config=config)

    def cmd_goal(*args: str) -> str:
        """
        同步处理持续目标的设置, 查询与完成

        参数:
        - args: 额外位置参数

        返回:
        - str: 设置/查看/完成持续目标
        """
        return _cmd_goal_impl(state, session, list(args), plugin_host=plugin_host)

    def cmd_plan(*args: str) -> str:
        """
        同步处理计划模式切换

        参数:
        - args: 额外位置参数

        返回:
        - 模式切换结果或用法说明
        """
        return _cmd_plan_impl(state, list(args))

    async def cmd_goal_async(*args: str) -> str:
        """
        异步处理持续目标的设置, 查询与完成

        参数:
        - args: 目标内容或 status, done, clear 等子命令

        返回:
        - 目标状态或操作结果
        """
        return _cmd_goal_impl(state, session, list(args), plugin_host=plugin_host)

    async def cmd_plan_async(*args: str) -> str:
        """
        异步处理计划模式切换

        参数:
        - args: on 开启计划模式, off 恢复执行

        返回:
        - 模式切换结果或用法说明
        """
        return _cmd_plan_impl(state, list(args))

    sync_map: dict[str, Callable[..., Any]] = {
        "goal": cmd_goal,
        "plan": cmd_plan,
    }
    async_map: dict[str, Callable[..., Any]] = {
        "goal": cmd_goal_async,
        "plan": cmd_plan_async,
    }
    return sync_map, async_map
