"""Bounded local process execution for the strict Workflow command node."""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
from ctypes import wintypes
from typing import Any, BinaryIO

MAX_COMMAND_ARGV_COUNT = 128
MAX_COMMAND_ARGV_BYTES = 4096
MAX_COMMAND_CWD_BYTES = 1024
DEFAULT_COMMAND_TIMEOUT_SECONDS = 60
MAX_COMMAND_TIMEOUT_SECONDS = 3600
DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES = 4096
MAX_COMMAND_OUTPUT_LIMIT_BYTES = 8192

_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_THREAD_SUSPEND_RESUME = 0x0002
_TH32CS_SNAPTHREAD = 0x00000004
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WAIT_INFINITE = 0xFFFFFFFF


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


class _WindowsProcessJob:
    """Own a suspended process and its descendants in a kill-on-close Job Object."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Windows Job Objects are unavailable")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.INT,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
        kernel32.Thread32First.restype = wintypes.BOOL
        kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
        kernel32.Thread32Next.restype = wintypes.BOOL
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel32.ResumeThread.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32: Any = kernel32
        self._handle: Any = kernel32.CreateJobObjectW(None, None)
        self.assigned = False
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limit = _JobObjectExtendedLimitInformation()
        limit.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            self._handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limit),
            ctypes.sizeof(limit),
        ):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def assign_and_resume(self, process: subprocess.Popen[bytes]) -> None:
        process_handle = self._kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE,
            False,
            process.pid,
        )
        if not process_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self._kernel32.AssignProcessToJobObject(self._handle, process_handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.assigned = True
        finally:
            self._kernel32.CloseHandle(process_handle)

        thread_id = self._suspended_thread_id(process.pid)
        thread_handle = self._kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, thread_id)
        if not thread_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if self._kernel32.ResumeThread(thread_handle) == _WAIT_INFINITE:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self._kernel32.CloseHandle(thread_handle)

    def _suspended_thread_id(self, process_id: int) -> int:
        snapshot = self._kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        invalid_handle = ctypes.c_void_p(-1).value
        if not snapshot or snapshot == invalid_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = _ThreadEntry32()
            entry.dwSize = ctypes.sizeof(entry)
            thread_ids: list[int] = []
            has_entry = self._kernel32.Thread32First(snapshot, ctypes.byref(entry))
            while has_entry:
                if int(entry.th32OwnerProcessID) == process_id:
                    thread_ids.append(int(entry.th32ThreadID))
                has_entry = self._kernel32.Thread32Next(snapshot, ctypes.byref(entry))
            if len(thread_ids) != 1:
                raise OSError("suspended command process does not have exactly one primary thread")
            return thread_ids[0]
        finally:
            self._kernel32.CloseHandle(snapshot)

    def terminate_and_wait(self) -> bool:
        if not self._handle:
            return True
        state = int(self._kernel32.WaitForSingleObject(self._handle, 0))
        if state == _WAIT_OBJECT_0:
            return True
        if state != _WAIT_TIMEOUT:
            return False
        if not self._kernel32.TerminateJobObject(self._handle, 1):
            if int(self._kernel32.WaitForSingleObject(self._handle, 0)) != _WAIT_OBJECT_0:
                return False
            return True
        return int(self._kernel32.WaitForSingleObject(self._handle, 5000)) == _WAIT_OBJECT_0

    def close(self) -> None:
        if self._handle:
            handle = self._handle
            self._handle = None
            self._kernel32.CloseHandle(handle)


def valid_command_arguments(value: object) -> bool:
    if type(value) is not dict or value.get("operation") != "execute":
        return False
    allowed = {"operation", "argv", "cwd", "timeout_seconds", "output_limit_bytes"}
    if not set(value) <= allowed or not {"operation", "argv"} <= set(value):
        return False
    argv = value["argv"]
    if type(argv) is not list or not 1 <= len(argv) <= MAX_COMMAND_ARGV_COUNT:
        return False
    total_bytes = 0
    for index, argument in enumerate(argv):
        if type(argument) is not str or (index == 0 and not argument) or "\x00" in argument:
            return False
        try:
            total_bytes += len(argument.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            return False
    if total_bytes > MAX_COMMAND_ARGV_BYTES:
        return False
    cwd = value.get("cwd")
    if cwd is not None:
        if type(cwd) is not str or not cwd or "\x00" in cwd:
            return False
        try:
            if len(cwd.encode("utf-8", errors="strict")) > MAX_COMMAND_CWD_BYTES:
                return False
        except UnicodeEncodeError:
            return False
    timeout = value.get("timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS)
    if type(timeout) is not int or not 1 <= timeout <= MAX_COMMAND_TIMEOUT_SECONDS:
        return False
    output_limit = value.get("output_limit_bytes", DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES)
    return type(output_limit) is int and 1 <= output_limit <= MAX_COMMAND_OUTPUT_LIMIT_BYTES


class _OutputCapture:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.data = bytearray()
        self.truncated = False
        self.failed = False
        self._lock = threading.Lock()

    def drain(self, stream: BinaryIO) -> None:
        try:
            while chunk := stream.read(4096):
                with self._lock:
                    remaining = self.limit - len(self.data)
                    if remaining > 0:
                        self.data.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        self.truncated = True
        except (OSError, ValueError):
            with self._lock:
                self.failed = True

    def mark_incomplete(self) -> None:
        with self._lock:
            self.failed = True
            self.truncated = True

    def snapshot(self) -> tuple[bytes, bool, bool]:
        with self._lock:
            return bytes(self.data), self.truncated, self.failed


def _stop_process(process: subprocess.Popen[bytes], job: _WindowsProcessJob | None) -> bool:
    tree_stopped = True
    if job is not None and job.assigned:
        try:
            tree_stopped = job.terminate_and_wait()
        except (KeyboardInterrupt, Exception):
            tree_stopped = False
        if not tree_stopped:
            try:
                process.kill()
            except (KeyboardInterrupt, OSError):
                pass
    else:
        try:
            process.kill()
        except (KeyboardInterrupt, OSError):
            pass
    try:
        process.wait(timeout=5)
    except (KeyboardInterrupt, OSError, subprocess.TimeoutExpired):
        tree_stopped = False
    return tree_stopped


def _safe_output(raw: bytes, limit: int) -> tuple[str, bool]:
    text = raw.decode("utf-8", errors="replace")
    text = "".join(
        character
        if character in "\t\r\n" or ord(character) >= 32 and ord(character) != 127
        else "\ufffd"
        for character in text
    )
    encoded = text.encode("utf-8", errors="strict")
    if len(encoded) <= limit:
        return text, False
    clipped = encoded[:limit].decode("utf-8", errors="ignore")
    return clipped, True


def run_local_command(
    argv: list[str], *, cwd: str, timeout_seconds: int, output_limit_bytes: int
) -> dict[str, Any]:
    started_ns = time.monotonic_ns()
    stdout_capture = _OutputCapture(output_limit_bytes)
    stderr_capture = _OutputCapture(output_limit_bytes)
    process: subprocess.Popen[bytes] | None = None
    status = "completed"
    error: str | None = None
    returncode: int | None = None
    stdout_reader: threading.Thread | None = None
    stderr_reader: threading.Thread | None = None
    job: _WindowsProcessJob | None = None
    process_started = False
    try:
        if os.name == "nt":
            job = _WindowsProcessJob()
        # Keep user code suspended until its process is assigned to the job.
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            creationflags=_CREATE_SUSPENDED if job is not None else 0,
        )
        if job is not None:
            job.assign_and_resume(process)
        process_started = True
        assert process is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_reader = threading.Thread(
            target=stdout_capture.drain, args=(process.stdout,), daemon=True
        )
        stderr_reader = threading.Thread(
            target=stderr_capture.drain, args=(process.stderr,), daemon=True
        )
        stdout_reader.start()
        stderr_reader.start()
        try:
            returncode = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            if _stop_process(process, job):
                status = "timeout"
                error = "timeout"
            else:
                status = "unknown"
                error = "process_tree_cleanup_failed"
            returncode = None
        else:
            if job is not None and not job.terminate_and_wait():
                status = "unknown"
                error = "process_tree_cleanup_failed"
                returncode = None
        stdout_reader.join(timeout=2)
        stderr_reader.join(timeout=2)
        if stdout_reader.is_alive():
            stdout_capture.mark_incomplete()
        if stderr_reader.is_alive():
            stderr_capture.mark_incomplete()
        if stdout_capture.snapshot()[2] or stderr_capture.snapshot()[2]:
            status = "unknown"
            if error != "process_tree_cleanup_failed":
                error = "output_read_failed"
            returncode = None
    except KeyboardInterrupt:
        cleanup_ok = process is None or _stop_process(process, job)
        if cleanup_ok:
            status = "interrupted"
            error = "interrupted"
        else:
            status = "unknown"
            error = "process_tree_cleanup_failed"
        returncode = None
    except Exception:
        cleanup_ok = process is None or _stop_process(process, job)
        if process_started:
            status = "unknown"
            error = "process_tree_cleanup_failed" if not cleanup_ok else "output_read_failed"
        elif cleanup_ok:
            status = "launch_failed"
            error = "launch_failed"
        else:
            status = "unknown"
            error = "process_tree_cleanup_failed"
        returncode = None
    finally:
        if job is not None:
            job.close()
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
        for reader in (stdout_reader, stderr_reader):
            if reader is not None and reader.is_alive():
                reader.join(timeout=0.2)

    stdout_raw, stdout_truncated, _stdout_failed = stdout_capture.snapshot()
    stderr_raw, stderr_truncated, _stderr_failed = stderr_capture.snapshot()
    stdout, stdout_trimmed = _safe_output(stdout_raw, output_limit_bytes)
    stderr, stderr_trimmed = _safe_output(stderr_raw, output_limit_bytes)
    duration_ms = max(0, (time.monotonic_ns() - started_ns) // 1_000_000)
    if status == "completed" and returncode is None:
        status = "unknown"
        error = "process_exit_unavailable"
    return {
        "version": 1,
        "ok": status == "completed" and returncode == 0,
        "status": status,
        "exit_code": returncode,
        "stdout": stdout,
        "stderr": stderr,
        "duration_ms": duration_ms,
        "stdout_truncated": stdout_truncated or stdout_trimmed,
        "stderr_truncated": stderr_truncated or stderr_trimmed,
        "error": error,
    }


__all__ = [
    "DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES",
    "DEFAULT_COMMAND_TIMEOUT_SECONDS",
    "MAX_COMMAND_ARGV_BYTES",
    "MAX_COMMAND_ARGV_COUNT",
    "MAX_COMMAND_CWD_BYTES",
    "MAX_COMMAND_OUTPUT_LIMIT_BYTES",
    "MAX_COMMAND_TIMEOUT_SECONDS",
    "run_local_command",
    "valid_command_arguments",
]
