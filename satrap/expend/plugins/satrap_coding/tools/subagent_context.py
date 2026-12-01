"""后台探索工具的执行范围"""

from contextvars import ContextVar


background_exploration = ContextVar("coding_background_exploration", default=False)
"""后台探索没有父轮次审批, 文件访问限于会话已有的可读目录"""
