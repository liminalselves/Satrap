"""同步文件读取, 目录查询和待办入口, 共享宿主边界并保留各自操作范围"""
from __future__ import annotations
from functools import partial

from satrap.core.utils.TCBuilder import Tool
from satrap.edictum import SimpleSession
from .file_core import (
    _ReadFileToolCore,
    _ListDirToolCore,
    _GlobFilesToolCore,
    _GrepFilesToolCore,
    _TodoWriteToolCore,
)


class ReadFileTool(_ReadFileToolCore, Tool):
    def execute(self, path: str, offset: int = 0, limit: int = 200) -> str:
        """
        同步分页读取固定环境中的文件

        参数:
        - path: 文件路径, 相对路径基于当前工作区
        - offset: 起始行偏移, 默认 0
        - limit: 最大返回行数, 默认 200

        返回:
        - 分页读取结果或错误说明; 审批与目录状态变化时取消原操作
        """
        return self._execute(path, offset, limit)

    def _bind(self, session: SimpleSession) -> None:
        """
        绑定文件操作所属会话

        参数:
        - session: 当前宿主会话
        """
        self._session = session


class ListDirTool(_ListDirToolCore, Tool):
    def execute(self, path: str = "") -> str:
        """
        同步列出固定环境中的目录

        参数:
        - path: 目录路径, 默认空字符串使用工作区

        返回:
        - 搜索或读取结果; 目录改绑时拒绝返回旧请求内容
        """
        return self._read_in_environment(partial(self._execute, path))

    def _bind(self, session: SimpleSession) -> None:
        """
        绑定文件操作所属会话

        参数:
        - session: 当前宿主会话
        """
        self._session = session


class GlobFilesTool(_GlobFilesToolCore, Tool):
    def execute(self, pattern: str) -> str:
        """
        同步匹配固定环境中的文件路径

        参数:
        - pattern: 相对工作区的文件名模式

        返回:
        - 搜索或读取结果; 目录改绑时拒绝返回旧请求内容
        """
        return self._read_in_environment(partial(self._execute, pattern))

    def _bind(self, session: SimpleSession) -> None:
        """
        绑定文件操作所属会话

        参数:
        - session: 当前宿主会话
        """
        self._session = session


class GrepFilesTool(_GrepFilesToolCore, Tool):
    """同步会话的分页文本搜索工具"""

    def execute(
        self, pattern: str, path: str = "", glob: str = "",
        offset: int = 0, limit: int = 100, include_ignored: bool = False,
    ) -> str:
        """
        同步搜索固定环境中的文本

        参数:
        - pattern: 文本搜索模式
        - path: 搜索目录或单个文件, 默认空字符串使用工作区
        - glob: 文件过滤模式, 单文件时匹配文件名, 默认空字符串不额外过滤
        - offset: 跳过的匹配行数
        - limit: 本页最多返回的匹配数
        - include_ignored: 是否包含被 .gitignore 排除的文件

        返回:
        - 搜索结果或带结构化状态的路径错误, 目录改绑时拒绝返回旧请求内容
        """
        return self._read_in_environment(partial(self._execute, pattern, path, glob, offset, limit, include_ignored))

    def _bind(self, session: SimpleSession) -> None:
        """
        绑定文件操作所属会话

        参数:
        - session: 当前宿主会话
        """
        self._session = session


class TodoWriteTool(_TodoWriteToolCore, Tool):
    """同步会话的任务清单工具"""

    def execute(self, operation: str, item: str | list[str] = "", index: int = 0) -> str:
        """
        同步执行任务清单操作

        参数:
        - operation: 清单操作, 支持 add, done, list, clear
        - item: add 使用的单条文本或非空文本数组, 按输入顺序追加, 默认空字符串
        - index: done 使用的任务序号, 从 1 开始, 默认 0 表示未提供

        返回:
        - 操作结果或参数错误说明, 批量添加成功时逐行返回任务序号和内容
        """
        return self._execute(operation, item, index)
