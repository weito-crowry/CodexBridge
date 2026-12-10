from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from ..config import MANAGED_CONFIG_ENVIRONMENT_KEYS
from ..observability import bridge_runtime_stderr_log_path, bridge_runtime_stdout_log_path
from ..runtime_mode import INTERNAL_RUNTIME_FLAG


@dataclass(frozen=True, slots=True)
class DetachedLaunchResult:
    started: bool
    pid: int | None


ProcessFactory = Callable[..., Any]
EnvironmentFactory = Callable[[], Mapping[str, str]]
CommandFactory = Callable[[], list[str]]
_RUNTIME_LOG_MAX_BYTES = 2 * 1024 * 1024


def _default_command() -> list[str]:
    frozen = bool(getattr(sys, "frozen", False))
    return (
        [sys.executable, INTERNAL_RUNTIME_FLAG]
        if frozen
        else [
            sys.executable,
            "-m",
            "codex_bridge",
        ]
    )


class BridgeRuntimeLauncher:
    """Start a Bridge detached from the Console without owning its lifetime."""

    def __init__(
        self,
        *,
        process_factory: ProcessFactory | None = None,
        environment_factory: EnvironmentFactory | None = None,
        command_factory: CommandFactory | None = None,
    ) -> None:
        self._process_factory = process_factory or subprocess.Popen
        self._environment_factory = environment_factory or os.environ.copy
        self._command_factory = command_factory or _default_command
        self._process: Any | None = None

    def launch(
        self,
        *,
        codex_executable: str,
        ui_port: int,
        control_token: str,
        allowed_roots: tuple[str, ...] = (),
        managed_config_path: str | None = None,
    ) -> DetachedLaunchResult:
        environment = dict(self._environment_factory())
        if managed_config_path is not None:
            environment.pop("CODEX_BRIDGE_CONFIG", None)
            for variable in MANAGED_CONFIG_ENVIRONMENT_KEYS:
                environment.pop(variable, None)
            environment["CODEX_BRIDGE_CONFIG"] = managed_config_path
        else:
            environment["CODEX_BRIDGE_CODEX_EXECUTABLE"] = codex_executable
            environment["CODEX_BRIDGE_UI_PORT"] = str(ui_port)
            if allowed_roots:
                environment["CODEX_BRIDGE_ALLOWED_ROOTS"] = os.pathsep.join(allowed_roots)
        environment["CODEX_BRIDGE_CONTROL_TOKEN"] = control_token
        if bool(getattr(sys, "frozen", False)):
            environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

        redirects = [
            _open_runtime_log(bridge_runtime_stdout_log_path),
            _open_runtime_log(bridge_runtime_stderr_log_path),
        ]
        options: dict[str, Any] = {
            "env": environment,
            "stdin": subprocess.DEVNULL,
            "stdout": redirects[0],
            "stderr": redirects[1],
            "shell": False,
            "close_fds": True,
        }
        if os.name == "nt":
            options["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            options["start_new_session"] = True

        try:
            process = self._process_factory(self._command_factory(), **options)
        finally:
            for redirect in redirects:
                if redirect is not None:
                    redirect.close()
        self._process = process
        process_id = getattr(process, "pid", None)
        pid = (
            process_id
            if isinstance(process_id, int) and not isinstance(process_id, bool) and process_id > 0
            else None
        )
        return DetachedLaunchResult(True, pid)

    def close(self) -> None:
        """Release Console references without sending any child-process signal."""

        self._process = None


def _open_runtime_log(path_factory: Callable[[], Path]) -> BinaryIO | None:
    try:
        path = path_factory()
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_runtime_log(path)
        return path.open("ab")
    except Exception:
        # Diagnostics setup must never prevent the detached Bridge launch.
        return None


def _rotate_runtime_log(path: Path) -> None:
    try:
        if path.stat().st_size <= _RUNTIME_LOG_MAX_BYTES:
            return
        backup = path.with_name(f"{path.name}.1")
        try:
            backup.unlink(missing_ok=True)
        except OSError:
            return
        path.replace(backup)
    except OSError:
        return
