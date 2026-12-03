"""编码执行的受控子进程、时限和独立 Git 工作区。"""

from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time


class ExecutionError(Exception):
    def __init__(self, code, message, *, status="FAILED", retryable=False, exit_code=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.exit_code = exit_code


@dataclass(frozen=True)
class Budget:
    deadline: float
    cancelled: threading.Event

    @classmethod
    def start(cls, seconds, cancelled):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ExecutionError("INVALID_BINDING", "执行时限必须是正数")
        return cls(time.monotonic() + seconds, cancelled)

    def check(self):
        if self.cancelled.is_set():
            raise ExecutionError("WORKSPACE_INTERRUPTED", "执行已取消", status="ABANDONED", retryable=True)
        if time.monotonic() >= self.deadline:
            raise ExecutionError("HOST_TIMEOUT", "执行超过时限", status="TIMED_OUT", retryable=True)


def child_environment():
    """只继承定位工具及用户配置所需的变量，避免将服务端令牌交给工作区。"""
    allowed = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
        "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "TEMP", "TMP", "TMPDIR",
        "USERNAME", "USER", "LANG", "LC_ALL", "CODEX_HOME",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def is_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class _BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobIoCounters(ctypes.Structure):
    _fields_ = [(field, ctypes.c_ulonglong) for field in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount",
        "WriteTransferCount", "OtherTransferCount",
    )]


class _ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicJobLimits), ("IoInfo", _JobIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@contextmanager
def _process_tree(command, **options):
    """Windows 在进程启动前分配 Job，POSIX 用独立进程组回收后代。"""
    if os.name != "nt":
        process = subprocess.Popen(command, start_new_session=True, **options)
        try:
            yield process
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        return

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]
    resume.restype = ctypes.c_long
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())

    process = None
    try:
        limits = _ExtendedJobLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        process = subprocess.Popen(command, creationflags=0x4 | subprocess.CREATE_NO_WINDOW, **options)
        # CREATE_SUSPENDED 保证进程在加入 Job 前无法启动子进程。
        if not kernel.AssignProcessToJobObject(job, process._handle):
            process.kill()
            raise ctypes.WinError(ctypes.get_last_error())
        if resume(process._handle) != 0:
            raise OSError("Could not start the controlled Windows process")
        yield process
    finally:
        kernel.CloseHandle(job)
        if process is not None:
            process.wait()


def _read_pipe(pipe, output, limit, overflow):
    with suppress(OSError):
        while chunk := pipe.read(64 * 1024):
            if len(output) + len(chunk) > limit:
                overflow.set()
                return
            output.extend(chunk)


def _visit_lines(pipe, visitor):
    # 逐行读取输出，跳过过大的事件，保留下一条结构化记录。
    limit = 64 * 1024
    skipping = False
    with suppress(OSError):
        while line := pipe.readline(limit + 1):
            if not skipping and len(line) <= limit:
                visitor(line)
            skipping = not line.endswith(b"\n") and (skipping or len(line) > limit)


def _write_pipe(pipe, payload):
    with suppress(OSError):
        with pipe:
            pipe.write(payload)


def run_process(command, *, cwd, budget, payload=None, output_limit=0, line_visitor=None, env=None):
    """Git 输出按上限捕获，模型输出仅通过流式访问器处理，验证输出直接丢弃。"""
    budget.check()
    overflow = threading.Event()
    output = bytearray()
    readers = []
    process = None
    try:
        with _process_tree(
            command, cwd=cwd, env=env if env is not None else child_environment(),
            stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE if output_limit or line_visitor is not None else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            if process.stdout is not None:
                if line_visitor is not None:
                    reader = threading.Thread(target=_visit_lines, args=(process.stdout, line_visitor), daemon=True)
                else:
                    reader = threading.Thread(target=_read_pipe, args=(process.stdout, output, output_limit, overflow), daemon=True)
                reader.start()
                readers.append(reader)
            if process.stdin is not None:
                writer = threading.Thread(target=_write_pipe, args=(process.stdin, payload), daemon=True)
                writer.start()
                readers.append(writer)
            while process.poll() is None:
                budget.check()
                if overflow.is_set():
                    raise ExecutionError("PATCH_TOO_LARGE", "Git 输出超过大小限制")
                budget.cancelled.wait(0.01)
    finally:
        for thread in readers:
            thread.join()
        if process is not None:
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    pipe.close()
    budget.check()
    if overflow.is_set():
        raise ExecutionError("PATCH_TOO_LARGE", "Git 输出超过大小限制")
    return process.returncode, bytes(output)


def git_command(cwd, budget, *arguments, payload=None, output_limit=4 * 1024 * 1024, index=None, objects=None, error=None):
    env = child_environment()
    env["GIT_LITERAL_PATHSPECS"] = "1"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if objects is not None:
        local, source = objects
        env["GIT_OBJECT_DIRECTORY"] = str(local)
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = json.dumps(str(source), ensure_ascii=False)
    executable = shutil.which("git.exe" if os.name == "nt" else "git")
    if executable is None:
        raise ExecutionError("EXECUTOR_UNAVAILABLE", "找不到 Git 可执行程序", retryable=True)
    code, output = run_process(
        [str(Path(executable).resolve()), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", "-c", "core.splitIndex=false",
         "-c", "core.sparseCheckout=false", *arguments],
        cwd=cwd, payload=payload, output_limit=output_limit, env=env, budget=budget,
    )
    if code != 0:
        raise error or ExecutionError("WORKSPACE_INTERRUPTED", "Git 工作区操作失败", retryable=True, exit_code=code)
    return output


def _verify_slot(root, slot, checkout):
    if root.resolve(strict=True) != root or slot.resolve(strict=True) != slot or slot.parent != root:
        raise ExecutionError("WORKSPACE_INTERRUPTED", "工作区父目录已被替换", retryable=True)
    if checkout.parent != slot or checkout.resolve() != checkout:
        raise ExecutionError("WORKSPACE_INTERRUPTED", "工作区路径发生变化", retryable=True)
    if checkout.exists() and is_reparse(checkout.lstat()):
        raise ExecutionError("WORKSPACE_INTERRUPTED", "工作区路径发生变化", retryable=True)


def _remove_readonly_file(operation, filename, error):
    """Git 在 Windows 将松散对象记为只读。仅对临时区中的单链接普通文件重试。"""
    if os.name != "nt" or operation is not os.unlink or not isinstance(error[1], PermissionError):
        raise error[1]
    path = Path(filename)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or is_reparse(info) or info.st_nlink != 1:
        raise error[1]
    path.chmod(stat.S_IWRITE | stat.S_IREAD)
    path.unlink()


@contextmanager
def detached_workspace(repo, root, base, budget):
    """从固定提交创建独立 checkout，通过目录身份检查后再递归回收。"""
    root.mkdir(parents=True, exist_ok=True)
    slot = Path(tempfile.mkdtemp(prefix="coding-", dir=root))
    checkout = slot / "checkout"
    try:
        git_command(repo, budget, "worktree", "add", "--detach", "--", str(checkout), base)
        _verify_slot(root, slot, checkout)
        yield checkout, slot
    finally:
        _verify_slot(root, slot, checkout)
        cleanup = Budget.start(10.0, threading.Event())
        listing = git_command(repo, cleanup, "worktree", "list", "--porcelain", "-z")
        paths = [Path(os.fsdecode(entry[9:])) for entry in listing.split(b"\0") if entry.startswith(b"worktree ")]
        # Windows 的 Git 可能沿目录联接递归。先用 Python 回收工作目录，再移除 Git 登记。
        shutil.rmtree(slot, onerror=_remove_readonly_file)
        if checkout in paths:
            git_command(repo, cleanup, "worktree", "remove", "--force", "--force", "--", str(checkout))
