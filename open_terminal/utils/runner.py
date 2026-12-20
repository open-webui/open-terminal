import asyncio
import contextlib
import ctypes
import ctypes.wintypes
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping

from open_terminal.env import sanitized_environ

try:
    import fcntl
    import pty
    import struct
    import termios

    _PTY_AVAILABLE = True
except ImportError:
    _PTY_AVAILABLE = False  # Windows

try:
    from winpty import PTY, PtyProcess as WinPtyProcess

    _WINPTY_AVAILABLE = True
except ImportError:
    _WINPTY_AVAILABLE = False


async def read_pty(fd: int) -> bytes:
    """Wait for descriptor readiness without occupying a worker thread."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            return os.read(fd, 4096)
        except BlockingIOError:
            ready = loop.create_future()
            def readable():
                if not ready.done():
                    ready.set_result(None)
            loop.add_reader(fd, readable)
            try:
                await ready
            finally:
                loop.remove_reader(fd)
        except OSError:
            return b""


async def write_pty(fd: int, data: bytes):
    loop = asyncio.get_running_loop()
    remaining = memoryview(data)
    while remaining:
        try:
            written = os.write(fd, remaining)
            remaining = remaining[written:]
        except BlockingIOError:
            ready = loop.create_future()
            def writable():
                if not ready.done():
                    ready.set_result(None)
            loop.add_writer(fd, writable)
            try:
                await ready
            finally:
                loop.remove_writer(fd)


class ProcessRunner(ABC):
    """Unified interface for running a subprocess via PTY or pipes."""

    @abstractmethod
    async def read_output(self, log_file) -> None:
        """Read output from the process and write entries to *log_file*."""

    @abstractmethod
    def write_input(self, data: bytes) -> None:
        """Send *data* to the process's stdin / PTY."""

    @abstractmethod
    async def kill(self, force: bool = False) -> None:
        """Terminate (SIGTERM) or kill (SIGKILL) the process."""

    @abstractmethod
    async def wait(self) -> int:
        """Wait for the process to exit and return the exit code."""

    @abstractmethod
    def close(self) -> None:
        """Release file descriptors and other resources."""

    @property
    @abstractmethod
    def pid(self) -> int:
        """PID of the child process."""


class PtyRunner(ProcessRunner):
    """Spawn a command under a pseudo-terminal (Unix)."""

    def __init__(self, command: str, cwd: str | None, env: dict | None, run_as_user: str | None = None):
        self._run_as_user = run_as_user
        if run_as_user:
            # Build the inner command: optionally cd first, then run the command.
            inner = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
            # Apply explicit overrides after sudo resets the target user's environment.
            command = shlex.join([
                "sudo", "-u", run_as_user, "--", "env", "--",
                *(f"{key}={value}" for key, value in (env or {}).items()),
                "bash", "-c", inner,
            ])
            cwd = None  # Popen runs as parent user — can't chdir into chmod 700 dirs
        master_fd, slave_fd = pty.openpty()
        try:
            # Set a reasonable default window size (80x24).
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            self._process = subprocess.Popen(
                command,
                shell=True,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=cwd,
                env=sanitized_environ(env),
                start_new_session=True,
            )
        except Exception:
            os.close(slave_fd)
            os.close(master_fd)
            raise
        os.close(slave_fd)
        self._master_fd = master_fd
        os.set_blocking(master_fd, False)

    async def read_output(self, log_file) -> None:
        while True:
            try:
                data = await read_pty(self._master_fd)
                if not data:
                    break
            except OSError:
                break  # EIO when child exits
            if log_file:
                await log_file.write(
                    json.dumps(
                        {
                            "type": "output",
                            "data": data.decode(errors="replace"),
                            "ts": time.time(),
                        }
                    )
                    + "\n"
                )

    def write_input(self, data: bytes) -> None:
        os.write(self._master_fd, data)

    def _signal_group(self, sig: int) -> None:
        """Send *sig* to the child's entire process group.

        Falls back to signalling just the leader if the group is already gone.
        """
        try:
            os.killpg(self._process.pid, sig)
        except (ProcessLookupError, PermissionError):
            try:
                self._process.send_signal(sig)
            except ProcessLookupError:
                pass

    async def kill(self, force: bool = False) -> None:
        if force and self._run_as_user and os.geteuid() != 0:
            # sudo cannot forward SIGKILL. Signal the workspace members of the
            # group as their owner before killing the server-owned wrapper.
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    ["sudo", "-n", "-u", self._run_as_user, "--", "/bin/kill", "-KILL", "--", f"-{self.pid}"],
                    stderr=subprocess.DEVNULL, timeout=2,
                )
            except subprocess.TimeoutExpired:
                pass  # Still stop the wrapper; the caller checks for actual exit.
            if self._process.returncode is not None:
                return  # The logger already reaped the wrapper while sudo was running.
        self._signal_group(signal.SIGKILL if force else signal.SIGTERM)

    async def wait(self) -> int:
        while self._process.poll() is None:
            await asyncio.sleep(0.05)
        return self._process.returncode

    def close(self) -> None:
        if self._master_fd is not None:
            fd, self._master_fd = self._master_fd, None
            try:
                os.close(fd)
            except OSError:
                pass

    @property
    def pid(self) -> int:
        return self._process.pid


def _kill_pid_tree_taskkill(pid: int) -> None:
    """Fallback Windows process-tree kill when Job Object assignment is unavailable."""
    with contextlib.suppress(OSError):
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
            timeout=5,
        )


class _WindowsJobObject:
    """Track and terminate a Windows process and all descendants."""

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _SYNCHRONIZE = 0x00100000

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.wintypes.DWORD),
            ("SchedulingClass", ctypes.wintypes.DWORD),
        ]

    def __init__(self, handle: object):
        self._handle: object | None = handle

    @classmethod
    def assign_pid(cls, pid: int) -> "_WindowsJobObject | None":
        if os.name != "nt":
            return None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        try:
            info = _WIN_JOB_EXTENDED_LIMIT_INFO()
            info.BasicLimitInformation.LimitFlags = cls._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                job,
                cls._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                kernel32.CloseHandle(job)
                return None

            proc_handle = kernel32.OpenProcess(
                cls._PROCESS_SET_QUOTA | cls._PROCESS_TERMINATE | cls._SYNCHRONIZE,
                False,
                pid,
            )
            if not proc_handle:
                kernel32.CloseHandle(job)
                return None
            try:
                if not kernel32.AssignProcessToJobObject(job, proc_handle):
                    kernel32.CloseHandle(job)
                    return None
            finally:
                kernel32.CloseHandle(proc_handle)
            return cls(job)
        except Exception:
            kernel32.CloseHandle(job)
            return None

    def active_pid_count(self) -> int:
        if self._handle is None or os.name != "nt":
            return 0
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        buf = (ctypes.c_ubyte * 4096)()
        ret_len = ctypes.wintypes.DWORD(0)
        ok = kernel32.QueryInformationJobObject(
            self._handle,
            self._JOB_OBJECT_BASIC_PROCESS_ID_LIST,
            ctypes.byref(buf),
            ctypes.sizeof(buf),
            ctypes.byref(ret_len),
        )
        if not ok:
            return 0
        # Header: NumberOfAssignedProcesses (DWORD), NumberOfProcessIdsInList (DWORD)
        return ctypes.c_uint32.from_buffer(buf, 0).value

    def terminate_and_wait(self, timeout: float = 3.0) -> None:
        if self._handle is None or os.name != "nt":
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject(self._handle, 1)
        deadline = time.monotonic() + timeout
        while self.active_pid_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.close()

    def close(self) -> None:
        if self._handle is not None and os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle(self._handle)
            self._handle = None


if os.name == "nt":
    class _WIN_JOB_EXTENDED_LIMIT_INFO(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _WindowsJobObject._JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _WindowsJobObject._IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]
else:
    _WIN_JOB_EXTENDED_LIMIT_INFO = None  # type: ignore[assignment,misc]


class PipeRunner(ProcessRunner):
    """Spawn a command with stdin/stdout/stderr pipes (cross-platform fallback)."""

    def __init__(self, command: str, cwd: str | None, env: dict | None):
        self._process: asyncio.subprocess.Process = None  # type: ignore[assignment]
        self._command = command
        self._cwd = cwd
        self._env = sanitized_environ(env)
        self._win_job: _WindowsJobObject | None = None

    async def start(self) -> None:
        self._process = await asyncio.create_subprocess_shell(
            self._command,
            start_new_session=os.name != "nt",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE,
            cwd=self._cwd,
            env=self._env,
        )
        if os.name == "nt":
            self._win_job = _WindowsJobObject.assign_pid(self._process.pid)

    async def read_output(self, log_file) -> None:
        async def read_stream(stream, label):
            async for line in stream:
                if log_file:
                    await log_file.write(
                        json.dumps(
                            {
                                "type": label,
                                "data": line.decode(errors="replace"),
                                "ts": time.time(),
                            }
                        )
                        + "\n"
                    )

        async with asyncio.TaskGroup() as readers:
            readers.create_task(read_stream(self._process.stdout, "stdout"))
            readers.create_task(read_stream(self._process.stderr, "stderr"))

    def write_input(self, data: bytes) -> None:
        self._process.stdin.write(data)

    async def drain_input(self) -> None:
        await self._process.stdin.drain()

    async def kill(self, force: bool = False) -> None:
        if os.name == "nt":
            if self._win_job is not None:
                await asyncio.to_thread(self._win_job.terminate_and_wait, 3.0)
            if self._process.returncode is None:
                await asyncio.to_thread(_kill_pid_tree_taskkill, self._process.pid)
                if self._process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        self._process.kill()
            return
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(self._process.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            # No dedicated process group — fall back to the child directly.
            try:
                self._process.send_signal(sig)
            except ProcessLookupError:
                pass

    async def wait(self) -> int:
        # After a timeout cancels the readers, paused pipe transports can keep
        # wait() pending even after the child is killed. Drain before reaping.
        async def discard(stream):
            while await stream.read(4096):
                pass
        await asyncio.gather(discard(self._process.stdout), discard(self._process.stderr))
        await self._process.wait()
        if self._win_job is not None:
            self._win_job.close()
        return self._process.returncode

    def close(self) -> None:
        if self._process.stdin:
            self._process.stdin.close()

    @property
    def pid(self) -> int:
        return self._process.pid


def windows_command_shell(env: Mapping[str, str]) -> str:
    return env.get("COMSPEC", "cmd.exe")


class WinPtyRunner(ProcessRunner):
    """Spawn a command under a Windows pseudo-terminal (ConPTY via pywinpty)."""

    def __init__(self, command: str, cwd: str | None, env: dict | None):
        spawn_env = sanitized_environ(env)

        shell = windows_command_shell(spawn_env)
        executable = shutil.which(shell, path=spawn_env.get("PATH"))
        if executable is None:
            raise FileNotFoundError(shell)
        # PtyProcess.spawn applies C argv escaping to quotes inside the cmd.exe script.
        backend = os.environ.get("PYWINPTY_BACKEND")
        pty = PTY(80, 24, backend=int(backend) if backend is not None else None)
        env_block = "\0".join(f"{key}={value}" for key, value in spawn_env.items()) + "\0"
        cmdline = f' /s /c "{command}"' if command else None
        pty.spawn(executable, cmdline=cmdline, cwd=cwd or os.getcwd(), env=env_block)
        self._pty = WinPtyProcess(pty)
        self._win_job: _WindowsJobObject | None = _WindowsJobObject.assign_pid(self._pty.pid) if os.name == "nt" else None

    async def read_output(self, log_file) -> None:
        loop = asyncio.get_event_loop()

        def _read_blocking():
            try:
                return self._pty.read(4096)
            except EOFError:
                return ""
            except Exception:
                return ""

        while True:
            data = await loop.run_in_executor(None, _read_blocking)
            if not data:
                if not self._pty.isalive():
                    break
                await asyncio.sleep(0.05)
                continue
            if log_file:
                await log_file.write(
                    json.dumps(
                        {
                            "type": "output",
                            "data": data,
                            "ts": time.time(),
                        }
                    )
                    + "\n"
                )

    def write_input(self, data: bytes) -> None:
        self._pty.write(data.decode(errors="replace"))

    async def kill(self, force: bool = False) -> None:
        if os.name == "nt":
            if self._win_job is not None:
                await asyncio.to_thread(self._win_job.terminate_and_wait, 3.0)
            else:
                await asyncio.to_thread(_kill_pid_tree_taskkill, self._pty.pid)
        self._pty.terminate(force=force)

    async def wait(self) -> int:
        while self._pty.isalive():
            await asyncio.sleep(0.1)
        if self._win_job is not None:
            self._win_job.close()
        return self._pty.exitstatus or 0

    def close(self) -> None:
        if self._pty.isalive():
            self._pty.terminate()

    @property
    def pid(self) -> int:
        return self._pty.pid

    def set_size(self, rows: int, cols: int) -> None:
        """Resize the pseudo-terminal window."""
        self._pty.setwinsize(rows, cols)


async def create_runner(
    command: str,
    cwd: str | None,
    env: dict | None,
    run_as_user: str | None = None,
) -> ProcessRunner:
    """Factory: create a PTY runner on Unix, WinPTY runner on Windows, or pipe fallback."""
    if _PTY_AVAILABLE:
        return PtyRunner(command, cwd, env, run_as_user=run_as_user)
    if _WINPTY_AVAILABLE:
        return WinPtyRunner(command, cwd, env)
    runner = PipeRunner(command, cwd, env)
    await runner.start()
    return runner
