"""编程工具的固定 Shell 参数, 授权说明与子进程执行"""
from __future__ import annotations
from dataclasses import dataclass
import subprocess
from pathlib import Path
import shutil
import os
import signal
import sys
import threading
import time
from typing import Callable, IO, Literal

from satrap.expend.plugins.satrap_coding.core.command_gate import classify_command
from satrap.core.approval.policy import RiskLevel
from satrap.core.utils.proc_env import sanitized_child_env


def _resolve_shell_executable(shell: str) -> str:
    """
    按平台解析允许的 Shell 绝对路径, 解释器不存在时明确拒绝

    参数:
    - shell: Shell 类型

    System32 不在 PATH 的环境 (部分 Git Bash / 服务进程) 下裸文件名会 WinError 2

    返回:
    - 可执行文件绝对路径; 系统组合不支持或解释器缺失时抛出 ValueError
    """
    if shell in {"bash", "sh"}:
        if os.name == "nt":
            raise ValueError("Windows 请使用 powershell 或 cmd; bash/sh 需要 POSIX 运行环境")
        found = shutil.which(shell)
        if found is None:
            raise ValueError(f"未找到 Shell 解释器: {shell}")
        return str(Path(found).absolute())
    if shell not in {"powershell", "cmd"} or os.name != "nt":
        raise ValueError("powershell/cmd 仅支持 Windows, POSIX 请使用 bash 或 sh")
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    name = "powershell.exe" if shell == "powershell" else "cmd.exe"
    fallback = system_root / "System32"
    if shell == "powershell":
        fallback = fallback / "WindowsPowerShell" / "v1.0"
    executable = Path(shutil.which(name) or fallback / name).absolute()
    if not executable.is_file():
        raise ValueError(f"未找到 Shell 解释器: {shell}")
    return str(executable)


def _prepare_shell(
    command: str, shell: str, root: Path, workdir: Path
) -> tuple[list[str], RiskLevel, str]:
    """
    固定命令参数与审查材料, 由工具按三档模式决定是否审批

    参数:
    - command: 用户要求执行的完整命令
    - shell: auto, powershell, cmd, bash 或 sh, auto 按当前系统选择
    - root: 当前工具工作区
    - workdir: 已解析的实际工作目录

    返回:
    - 固定 argv, 风险提示和完整说明; 无效参数或命中硬黑名单时抛出 ValueError
    """
    if shell == "auto":
        shell = "powershell" if os.name == "nt" else ("bash" if shutil.which("bash") else "sh")
    if shell not in {"powershell", "cmd", "bash", "sh"}:
        raise ValueError("shell 必须为 auto、powershell、cmd、bash 或 sh")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command 必须为非空字符串")
    risk, _ = classify_command(command, posix=shell in {"bash", "sh"})
    if risk == RiskLevel.FORBIDDEN:
        raise ValueError(f"命令被拒绝 (黑名单): {command}")
    executable = _resolve_shell_executable(shell)
    if shell == "powershell":
        prefix = (
            "[Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false); "
            "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
            "$OutputEncoding=[Console]::OutputEncoding; "
            "$env:PYTHONUTF8='1'; $env:PYTHONIOENCODING='utf-8'; chcp 65001 > $null;\n"
        )
        args = [
            executable,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            prefix + command + "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }",
        ]
    elif shell == "cmd":
        args = [executable, "/D", "/S", "/C", command]
    elif shell == "bash":
        args = [executable, "--noprofile", "--norc", "-c", command]
    else:
        args = [executable, "-c", command]
    description = (
        f"本机执行 (可访问当前进程资源): {command}\n"
        f"Shell: {shell} ({executable})\n工作区: {root}\n工作目录: {workdir}"
    )
    return args, max(risk, RiskLevel.HIGH), description


_OUTPUT_BYTES = 80_000
_OUTPUT_CHARS = 20_000

_CMD_BOOTSTRAP = (
    "import ctypes,subprocess,sys; "
    "kernel=ctypes.WinDLL('kernel32',use_last_error=True); "
    "assert kernel.SetConsoleCP(65001) and kernel.SetConsoleOutputCP(65001), ctypes.get_last_error(); "
    "command=subprocess.list2cmdline(sys.argv[1:-1])+' \"'+sys.argv[-1]+'\"'; "
    "sys.exit(subprocess.call(command))"
)
# 独立隐藏控制台先设置 UTF-8, 再启动单层 cmd, 避免第二次命令解析改变引号语义


class _OutputTail:
    """持续排空输出管道, 每路只保留固定大小的尾部"""

    def __init__(self, stream: IO[bytes]) -> None:
        """
        初始化单路输出读取器

        参数:
        - stream: 子进程 stdout 或 stderr 的二进制管道
        """
        self.stream = stream
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.truncated = False
        self.thread = threading.Thread(target=self._drain, name="coding-shell-output", daemon=True)
        self.thread.start()

    def _drain(self) -> None:
        """持续读取有界块, 避免进程管道堵塞或完整输出占满内存"""
        read = getattr(self.stream, "read1", self.stream.read)
        while block := read(8192):
            with self.lock:
                self.buffer.extend(block)
                if len(self.buffer) > _OUTPUT_BYTES:
                    del self.buffer[:-_OUTPUT_BYTES]
                    self.truncated = True

    def snapshot(self) -> str:
        """读取已收集的 UTF-8 输出尾部, 不等待管道关闭"""
        with self.lock:
            data, truncated = bytes(self.buffer), self.truncated
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        return ("(输出已截断, 仅保留末尾)\n" if truncated or len(text) > _OUTPUT_CHARS else "") + text[-_OUTPUT_CHARS:]

    def finish(self) -> str:
        """
        等待管道排空并解码固定大小的输出尾部

        返回:
        - UTF-8 输出及必要的截断提示
        """
        self.thread.join(timeout=3)
        if self.thread.is_alive():
            return "(输出管道未关闭, 后代进程可能保留了管道)"
        self.stream.close()
        return self.snapshot()


def _stop_shell(process: subprocess.Popen[bytes]) -> None:
    """
    回收执行进程, POSIX 同时回收本次执行的整个进程组

    参数:
    - process: 本次执行持有的子进程
    """
    if os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def _start_shell(
    args: list[str], workdir: Path, allow: frozenset[str], *, check: Callable[[], None] | None = None,
) -> subprocess.Popen[bytes]:
    """
    启动使用 UTF-8 的隐藏命令进程, 启动前保留原调用的审批作用域

    参数:
    - args: 已批准的命令参数
    - workdir: 执行目录
    - allow: 当前工具实例显式放行的环境变量名
    - check: 紧邻实际启动时复核权限与取消状态, 默认由调用者完成
    """
    env = sanitized_child_env(allow=allow, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env = {key: value for key, value in env.items()
           if key not in {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS"} and not key.startswith("BASH_FUNC_")}
    if os.name != "nt":
        locale = "C.UTF-8" if sys.platform.startswith("linux") else "en_US.UTF-8"
        env.update(LANG=locale, LC_ALL=locale)
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    launch = args
    if os.name == "nt" and Path(args[0]).name.lower() == "cmd.exe":
        launch = [sys.executable, "-I", "-B", "-X", "utf8", "-c", _CMD_BOOTSTRAP, *args]
    if check is not None:
        check()
    return subprocess.Popen(
        launch, cwd=str(workdir), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=False, env=env, close_fds=True, start_new_session=os.name != "nt", startupinfo=startupinfo,
        creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0,
        # cmd 的 chcp 需要真实控制台, 创建隐藏控制台以隔离代码页并保持 UTF-8
    )


@dataclass(frozen=True)
class ShellResult:
    """命令退出并完成进程与管道收尾后的结构化结果"""

    status: Literal["completed", "failed", "timed_out", "cancelled"]
    """正常退出、执行失败、达到超时或响应取消"""
    exit_code: int | None
    """本机退出码, 进程启动或管理失败时可为空"""
    stdout: str = ""
    """标准输出的有界 UTF-8 尾部"""
    stderr: str = ""
    """标准错误的有界 UTF-8 尾部"""
    error: str = ""
    """异常退出时供调用者使用的说明"""

    def foreground_text(self) -> str:
        """按原有前台 Shell 工具协议渲染结果"""
        if self.error:
            return self.error
        if self.exit_code == 0:
            return self.stdout or "(无输出)"
        return f"退出码 {self.exit_code}:\n{self.stderr or self.stdout}"


def _wait_shell(
    process: subprocess.Popen[bytes], timeout: int, cancelled: threading.Event | None = None,
    *, publish_output: Callable[[Callable[[], tuple[str, str]]], None] | None = None,
    started_at: float | None = None,
) -> ShellResult:
    """
    排空已启动进程的输出, 处理超时和取消后回收进程

    参数:
    - process: 已完成审批和启动的专属子进程
    - timeout: 已批准的执行时限秒数
    - cancelled: 可从另一个线程设置的取消通知
    - publish_output: 接收线程安全的标准输出与错误尾部快照读取器
    - started_at: 命令创建时的单调时钟, 跨线程交接时沿用该起点
    """
    assert process.stdout is not None and process.stderr is not None
    output_reader: _OutputTail | None = None
    error_reader: _OutputTail | None = None
    stop: Literal["cancelled", "timed_out"] | None = None
    finished = False
    try:
        output_reader = _OutputTail(process.stdout)
        error_reader = _OutputTail(process.stderr)
        if publish_output is not None:
            output_snapshot, error_snapshot = output_reader.snapshot, error_reader.snapshot
            publish_output(lambda: (output_snapshot(), error_snapshot()))
        deadline = (time.monotonic() if started_at is None else started_at) + timeout
        while process.poll() is None or output_reader.thread.is_alive() or error_reader.thread.is_alive():
            if cancelled is not None and cancelled.is_set():
                stop = "cancelled"
                break
            if time.monotonic() >= deadline:
                stop = "timed_out"
                break
            time.sleep(0.02)
        finished = True
    finally:
        if not finished or stop is not None:
            _stop_shell(process)
        else:
            process.wait()
        stdout = output_reader.finish() if output_reader is not None else ""
        stderr = error_reader.finish() if error_reader is not None else ""
        if output_reader is None:
            process.stdout.close()
        if error_reader is None:
            process.stderr.close()
    if stop is not None:
        reason = "执行已取消" if stop == "cancelled" else f"执行超时 ({timeout}s)"
        return ShellResult(stop, process.returncode, stdout, stderr, reason)
    return ShellResult("completed" if process.returncode == 0 else "failed", process.returncode, stdout, stderr)


def _run_shell(args: list[str], workdir: Path, timeout: int, allow: frozenset[str] = frozenset(),
               *, cancelled: threading.Event | None = None) -> str:
    """
    同步执行已经批准的固定参数, 前台同步和异步工具共用

    参数:
    - args: 已批准的命令参数
    - workdir: 执行目录
    - timeout: 超时秒数
    - allow: 当前工具实例显式放行的环境变量名
    - cancelled: 异步取消通知, 默认 None 表示只按超时回收
    """
    try:
        if cancelled is not None and cancelled.is_set():
            return "执行已取消"
        return _wait_shell(_start_shell(args, workdir, allow), timeout, cancelled).foreground_text()
    except OSError as error:
        return f"错误: 执行失败: {error}"
