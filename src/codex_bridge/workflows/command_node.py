"""Bounded local process execution for the strict Workflow command node."""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any, BinaryIO

MAX_COMMAND_ARGV_COUNT = 128
MAX_COMMAND_ARGV_BYTES = 4096
MAX_COMMAND_CWD_BYTES = 1024
DEFAULT_COMMAND_TIMEOUT_SECONDS = 60
MAX_COMMAND_TIMEOUT_SECONDS = 3600
DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES = 4096
MAX_COMMAND_OUTPUT_LIMIT_BYTES = 8192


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
        except OSError:
            with self._lock:
                self.failed = True

    def mark_incomplete(self) -> None:
        with self._lock:
            self.failed = True
            self.truncated = True

    def snapshot(self) -> tuple[bytes, bool, bool]:
        with self._lock:
            return bytes(self.data), self.truncated, self.failed


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait()
    except OSError:
        pass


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
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
        )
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
            status = "timeout"
            error = "timeout"
            _stop_process(process)
            returncode = None
        except KeyboardInterrupt:
            status = "interrupted"
            error = "interrupted"
            _stop_process(process)
            returncode = None
        stdout_reader.join(timeout=2)
        stderr_reader.join(timeout=2)
        if stdout_reader.is_alive():
            stdout_capture.mark_incomplete()
        if stderr_reader.is_alive():
            stderr_capture.mark_incomplete()
        if stdout_capture.snapshot()[2] or stderr_capture.snapshot()[2]:
            status = "unknown"
            error = "output_read_failed"
            returncode = None
    except OSError:
        status = "launch_failed"
        error = "launch_failed"
        returncode = None
    finally:
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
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
