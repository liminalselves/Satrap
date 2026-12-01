"""异步 Shell 进程启动交接、后台回收与查询工具"""

from __future__ import annotations

import asyncio
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from pathlib import Path
import subprocess
from threading import Event
from time import monotonic
import traceback
from typing import Any, Callable
from uuid import uuid4

from satrap.core.framework.Base.execution.inbox import collect_background_result
from satrap.core.log import logger
from satrap.core.type.plugin.background import BackgroundJobNotice
from satrap.core.utils.TCBuilder import AsyncTool, tool_error

from .approval import _parse_integer_argument
from .background import BackgroundOwner, background_owner
from .shell import ShellResult, _start_shell, _wait_shell


@dataclass
class _ShellJob:
    """由插件拥有并等待真实进程收尾的单项命令"""

    id: str
    """控制工具使用的会话内任务标识"""
    owner: BackgroundOwner
    """保持到后续轮次的发起者身份"""
    started: asyncio.Future[str | None]
    """启动屏障, 成功值为 None, 失败值为安全的工具错误文本"""
    stop: Event = field(default_factory=Event)
    """向实际等待进程的线程发出取消请求"""
    future: asyncio.Task[None] | None = None
    """负责启动和回收的独立协程"""
    preview: Callable[[], tuple[str, str]] | None = None
    """运行中读取两路有界输出尾部的线程安全快照"""
    result: ShellResult | None = None
    """已确认进程退出后的终态与输出"""

    @property
    def status(self) -> str:
        """取消请求保持为 cancelling, 直到等待线程确定终态"""
        if self.result is not None:
            return self.result.status
        return "cancelling" if self.stop.is_set() else "running" if self.started.done() else "starting"

    def snapshot(self, *, output: bool = False) -> dict[str, object]:
        """
        返回任务状态和可用的输出尾部

        参数:
        - output: 是否包含两路输出, 状态查询不读取输出
        """
        data: dict[str, object] = {"ok": True, "job_id": self.id, "status": self.status}
        if self.result is not None:
            data["exit_code"] = self.result.exit_code
            if self.result.error:
                data["error"] = self.result.error
        if output:
            if self.result is not None:
                data.update(stdout=self.result.stdout, stderr=self.result.stderr)
            else:
                stdout, stderr = self.preview() if self.preview is not None else ("", "")
                data.update(stdout=stdout, stderr=stderr)
        return data

    def notice(self) -> BackgroundJobNotice:
        """生成带退出状态和简短输出的完成投递, 完整尾部可另行查询"""
        result = self.result
        assert result is not None
        summary = f"退出码: {result.exit_code}\n{result.error}\nSTDOUT:\n{result.stdout[-1500:]}\nSTDERR:\n{result.stderr[-1500:]}"
        return BackgroundJobNotice(self.id, 1, "shell", result.status, summary.strip(), wake=not self.stop.is_set())


class ShellJobs:
    """会话内已经过原轮次审批的后台 Shell 注册表"""

    def __init__(self, report: Callable[[BackgroundJobNotice], None]) -> None:
        """
        创建当前插件实例的任务表

        参数:
        - report: 任务结束后接收结果的宿主接口
        """
        self._jobs: dict[str, _ShellJob] = {}
        self._report = report
        self._closed = False

    async def start(
        self, args: list[str], workdir: Path, timeout: int, allow: frozenset[str], check: Callable[[], None],
    ) -> dict[str, object]:
        """
        在原工具作用域确认实际启动, 成功后把进程移交后台管理

        参数:
        - args: 完整批准的命令参数
        - workdir: 批准的执行目录
        - timeout: 命令实际执行时限秒数
        - allow: 审批时固定的环境变量放行集合
        - check: 启动前执行的原轮次权限与路径核验
        """
        if self._closed:
            raise ValueError("会话的后台 Shell 已关闭")
        if sum(job.result is None for job in self._jobs.values()) >= 2:
            raise ValueError("当前会话已有 2 个未结束的后台命令")
        if len(self._jobs) >= 32:
            expired = next(job for job in self._jobs.values() if job.result is not None)
            del self._jobs[expired.id]

        loop = asyncio.get_running_loop()
        job = _ShellJob(uuid4().hex, background_owner(), loop.create_future())
        self._jobs[job.id] = job
        future = asyncio.create_task(self._run(job, args, workdir, timeout, allow, check, copy_context()), context=Context())
        job.future = future
        try:
            error = await asyncio.shield(job.started)
            if error is not None:
                await asyncio.shield(future)
                self._jobs.pop(job.id, None)
                raise ValueError(error)
            return job.snapshot()
        except asyncio.CancelledError:
            job.stop.set()   # 启动结果还没有移交工具调用者, 取消应回收本次进程
            try:
                while not future.done():
                    try:
                        await asyncio.shield(future)
                    except asyncio.CancelledError:
                        continue
            finally:
                self._jobs.pop(job.id, None)
            raise

    async def _run(
        self, job: _ShellJob, args: list[str], workdir: Path, timeout: int, allow: frozenset[str],
        check: Callable[[], None], launch_context: Context,
    ) -> None:
        """
        仅启动阶段使用原调用作用域, 后续等待和通知脱离工具轮次

        参数:
        - job: 需要交接与回收的后台命令
        - args: 已批准的命令参数
        - workdir: 已批准的执行目录
        - timeout: 命令时限秒数
        - allow: 已批准的环境变量放行范围
        - check: 原工具步骤中的最后权限复核
        - launch_context: 仅由实际启动线程使用的原步骤上下文
        """
        def check_launch() -> None:
            """在本机启动之前再次确认用户授权与取消状态"""
            if job.stop.is_set():
                raise PermissionError("启动申请已取消")
            check()

        def launch() -> tuple[subprocess.Popen[bytes], float]:
            """固定真实进程的启动时间, 等待线程不可重置其审批时限"""
            process = _start_shell(args, workdir, allow, check=check_launch)
            return process, monotonic()

        try:
            process, started_at = await asyncio.to_thread(launch_context.run, launch)
        except (OSError, ValueError) as error:
            logger.warning(f"[编程插件] 后台 Shell 启动失败, job_id={job.id}, 类型={type(error).__name__}")
            job.result = ShellResult("failed", None, error="后台命令启动失败或启动许可已失效")
            job.started.set_result(job.result.error)
            return
        except Exception:
            logger.error(f"[编程插件] 后台 Shell 启动异常, job_id={job.id}\n{traceback.format_exc()}")
            job.result = ShellResult("failed", None, error="后台命令启动失败, 请查看诊断日志")
            job.started.set_result(job.result.error)
            return
        del launch_context, launch, check_launch, check

        loop = asyncio.get_running_loop()

        def publish_output(read: Callable[[], tuple[str, str]]) -> None:
            """
            将线程安全的输出快照交给会话任务表

            参数:
            - read: 读取两路有界输出尾部的函数
            """
            loop.call_soon_threadsafe(setattr, job, "preview", read)

        job.started.set_result("后台命令启动已取消" if job.stop.is_set() else None)
        try:
            job.result = await asyncio.to_thread(_wait_shell, process, timeout, job.stop, publish_output=publish_output, started_at=started_at)
        except Exception:
            logger.error(f"[编程插件] 后台 Shell 收尾异常, job_id={job.id}\n{traceback.format_exc()}")
            job.result = ShellResult("failed", process.returncode, error="后台命令收尾失败, 请查看诊断日志")
        job.preview = None
        if not self._closed and job.started.result() is None:
            try:
                self._report(job.notice())
            except Exception:
                logger.error(f"[编程插件] 后台 Shell 完成通知失败, job_id={job.id}\n{traceback.format_exc()}")

    async def control(
        self, operation: str, job_id: str, timeout_seconds: int,
    ) -> dict[str, object]:
        """
        查询或控制由同一调用者启动的后台命令

        参数:
        - operation: 查询状态、读取尾部、等待结果或请求取消
        - job_id: 启动工具分配的任务标识
        - timeout_seconds: wait 的最大等待秒数
        """
        job = self._jobs.get(job_id)
        if self._closed or job is None or job.owner != background_owner():
            raise ValueError("当前调用方的后台命令不存在或会话已关闭")
        if operation == "cancel" and job.result is None:
            job.stop.set()
        elif operation == "wait":
            if job.future is not None and job.result is None:
                try:
                    async with asyncio.timeout(timeout_seconds):
                        await asyncio.shield(job.future)
                except TimeoutError:
                    return {**job.snapshot(output=True), "wait_timed_out": True}
            if job.result is not None:
                collect_background_result(job.notice().input_id)
        elif operation not in ("status", "output", "cancel"):
            raise ValueError("operation 必须是 status、output、wait 或 cancel")
        return job.snapshot(output=operation in ("output", "wait"))

    def close(self) -> None:
        """关闭注册表并要求未结束的命令回收其进程"""
        self._closed = True
        for job in self._jobs.values():
            if job.result is None:
                job.stop.set()

    async def drain(self) -> None:
        """等候命令和输出管道收尾后清除插件记录"""
        pending = [job.future for job in self._jobs.values() if job.future is not None]
        if pending:
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
        self._jobs.clear()


class AsyncShellControlTool(AsyncTool):
    """供异步 Shell 调用者检查和控制后台进程"""

    tool_name = "shell_control"
    description = "查询后台命令状态、读取输出尾部，或者等待、取消后台命令。"
    params_dict: dict[str, Any] = {
        "operation": {"type": "string", "enum": ["status", "output", "wait", "cancel"],
                      "description": "查询、读输出、等待或取消后台命令"},
        "job_id": {"type": "string", "minLength": 1, "description": "shell 后台执行返回的任务标识"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 60, "default": 30,
                            "description": "wait 最长等待秒数, 超时保留命令运行"},
    }

    def __init__(self, jobs: ShellJobs) -> None:
        """
        绑定当前会话中的 Shell 任务表

        参数:
        - jobs: 与当前 shell 工具共享的后台命令注册表
        """
        super().__init__()
        self._jobs = jobs

    async def execute(self, operation: str, job_id: str, *, timeout_seconds: int = 30) -> dict[str, object]:
        """
        解析控制参数并调用注册表

        参数:
        - operation: status、output、wait 或 cancel
        - job_id: 当前会话内的后台命令标识
        - timeout_seconds: wait 超时秒数, 默认 30
        """
        try:
            if not isinstance(job_id, str) or not job_id.strip():
                raise ValueError("job_id 必须是非空文本")
            duration, error = _parse_integer_argument(timeout_seconds, "timeout_seconds", minimum=1, maximum=60)
            if error is not None or duration is None:
                raise ValueError(error or "timeout_seconds 无效")
            return await self._jobs.control(operation, job_id, duration)
        except ValueError as error:
            return tool_error(self.get_tool_name(), str(error), "invalid_arguments")
