"""
异步文件读取与内存待办工具

复用公共业务规则, 根据操作性质协调会话交互与文件执行
"""

from __future__ import annotations

from functools import partial
from satrap.core.file_access.reads import read_error, run_file_read_in_thread
from satrap.core.utils.TCBuilder import AsyncTool
from satrap.edictum import AsyncSimpleSession
from .file_core import (
    _ReadFileToolCore,
    _ListDirToolCore,
    _GlobFilesToolCore,
    _GrepFilesToolCore,
    _TodoWriteToolCore,
)
from .paths import _tool_environment

class AsyncReadFileTool(_ReadFileToolCore, AsyncTool):
    async def execute(self, path: str, offset: int = 0, limit: int = 200) -> str:
        """
        异步执行共用文件读取或待办操作

        参数:
        - path: 文件路径, 绝对路径或相对工作区路径
        - offset: 起始行偏移, 默认 0
        - limit: 读取行数上限, 默认 200

        返回:
        - 操作结果或输入错误说明, 文件操作还可能返回访问失败说明
        """
        try:
            read, root, start, page_size = self._prepare_read(path, offset, limit)
            page, instructions = await read.read_async(
                lambda target: self._read_scoped_page(target, root, start, page_size),
            )
            return page.render(read.session) + instructions
        except Exception as error:
            return read_error(error)

    def _bind(self, session: AsyncSimpleSession) -> None:
        """
        在工具注册前绑定所属会话

        参数:
        - session: 工具后续执行使用的会话
        """
        self._session = session


class AsyncListDirTool(_ListDirToolCore, AsyncTool):
    async def execute(self, path: str = "") -> str:
        """
        异步执行共用文件读取或待办操作

        参数:
        - path: 文件路径, 绝对路径或相对工作区路径

        返回:
        - 操作结果或输入错误说明, 文件操作还可能返回访问失败说明
        """
        environment = _tool_environment(self)
        return await run_file_read_in_thread(partial(self._read_in_environment, partial(self._execute, path), environment))

    def _bind(self, session: AsyncSimpleSession) -> None:
        """
        在工具注册前绑定所属会话

        参数:
        - session: 工具后续执行使用的会话
        """
        self._session = session


class AsyncGlobFilesTool(_GlobFilesToolCore, AsyncTool):
    async def execute(self, pattern: str) -> str:
        """
        异步执行共用文件读取或待办操作

        参数:
        - pattern: 需要匹配的文件名或文本模式

        返回:
        - 操作结果或输入错误说明, 文件操作还可能返回访问失败说明
        """
        environment = _tool_environment(self)
        return await run_file_read_in_thread(partial(self._read_in_environment, partial(self._execute, pattern), environment))

    def _bind(self, session: AsyncSimpleSession) -> None:
        """
        在工具注册前绑定所属会话

        参数:
        - session: 工具后续执行使用的会话
        """
        self._session = session


class AsyncGrepFilesTool(_GrepFilesToolCore, AsyncTool):
    """异步会话的分页文本搜索工具"""

    async def execute(
        self, pattern: str, path: str = "", glob: str = "",
        offset: int = 0, limit: int = 100, include_ignored: bool = False,
    ) -> str:
        """
        异步搜索固定环境中的文本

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
        environment = _tool_environment(self)
        search = partial(self._execute, pattern, path, glob, offset, limit, include_ignored)
        return await run_file_read_in_thread(partial(self._read_in_environment, search, environment))

    def _bind(self, session: AsyncSimpleSession) -> None:
        """
        在工具注册前绑定所属会话

        参数:
        - session: 工具后续执行使用的会话
        """
        self._session = session


class AsyncTodoWriteTool(_TodoWriteToolCore, AsyncTool):
    """异步会话的任务清单工具"""

    async def execute(self, operation: str, item: str | list[str] = "", index: int = 0) -> str:
        """
        异步执行任务清单操作

        参数:
        - operation: 待办操作, 支持 add, done, list, clear
        - item: add 使用的单条文本或非空文本数组, 按输入顺序追加, 默认空字符串
        - index: 待办序号, 从 1 开始, 默认 0, done 时必填

        返回:
        - 操作结果或参数错误说明, 批量添加成功时逐行返回任务序号和内容
        """
        return self._execute(operation, item, index)
        # 当前仅修改内存待办, 无阻塞 I/O, 保持事件循环内执行
