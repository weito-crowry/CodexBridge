from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QObject, QProcess, QTimer, QUrl, Signal
from PySide6.QtNetwork import (
    QHostAddress,
    QNetworkAccessManager,
    QNetworkRequest,
    QTcpServer,
)

from ..observability import get_observer
from .i18n import tr

_DOCTOR_TIMEOUT_MS = 10_000
_MAX_DOCTOR_OUTPUT = 8 * 1024
_STOP_TIMEOUT_MS = 2_000
_STARTUP_INTERVAL_MS = 350
_STEADY_INTERVAL_MS = 5_000
_STARTUP_TIMEOUT_SECONDS = 10.0
_TUNNEL_RECOVERY_DELAYS_MS = (1_000, 3_000, 10_000, 30_000)
_TUNNEL_RECOVERY_FALLBACK_MS = 60_000
_HEALTH_HOST = "127.0.0.1"
MIN_SUPPORTED_TUNNEL_VERSION = "0.0.14"
_TUNNEL_VERSION_PATTERN = re.compile(
    r"^\s*[^\d]*(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)"
)
_SEMVER_PATTERN = re.compile(
    r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)

_STATE_LABELS = {
    "unavailable": "Tunnel: unavailable",
    "checking": "Tunnel: checking",
    "ready_to_start": "Tunnel: ready to start",
    "starting": "Tunnel: starting",
    "running": "Tunnel: running",
    "ready": "Tunnel: ready",
    "not_ready": "Tunnel: not ready",
    "stopping": "Tunnel: stopping",
    "stopped": "Tunnel: stopped",
    "failed": "Tunnel: failed",
}


@dataclass(frozen=True, slots=True)
class TunnelActionState:
    start_enabled: bool
    stop_enabled: bool
    restart_enabled: bool


ProcessFactory = Callable[[QObject], Any]
HealthPortProvider = Callable[[], int]


@dataclass(frozen=True, slots=True)
class TunnelProcessHandoff:
    pid: int
    creation_time_100ns: int
    image_path: str | None
    health_port: int
    supervisor_id: str
    attempt_id: int
    attempt_reason: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "creation_time_100ns": self.creation_time_100ns,
            "image_path": self.image_path,
            "health_port": self.health_port,
            "supervisor_id": self.supervisor_id,
            "attempt_id": self.attempt_id,
            "attempt_reason": self.attempt_reason,
        }

    @classmethod
    def from_dict(cls, value: object) -> TunnelProcessHandoff:
        if not isinstance(value, dict):
            raise ValueError("Console restart Tunnel ownership is invalid")
        pid = value.get("pid")
        creation_time = value.get("creation_time_100ns")
        health_port = value.get("health_port")
        supervisor_id = value.get("supervisor_id")
        attempt_id = value.get("attempt_id")
        image_path = value.get("image_path")
        attempt_reason = value.get("attempt_reason")
        if (
            isinstance(pid, bool)
            or not isinstance(pid, int)
            or pid < 1
            or isinstance(creation_time, bool)
            or not isinstance(creation_time, int)
            or creation_time < 0
            or isinstance(health_port, bool)
            or not isinstance(health_port, int)
            or not 1 <= health_port <= 65_535
            or not isinstance(supervisor_id, str)
            or not supervisor_id
            or isinstance(attempt_id, bool)
            or not isinstance(attempt_id, int)
            or attempt_id < 1
            or (image_path is not None and not isinstance(image_path, str))
            or (attempt_reason is not None and not isinstance(attempt_reason, str))
        ):
            raise ValueError("Console restart Tunnel ownership is invalid")
        return cls(
            pid,
            creation_time,
            image_path,
            health_port,
            supervisor_id,
            attempt_id,
            attempt_reason,
        )


ProcessIdentityReader = Callable[..., dict[str, int | str | bool | None] | None]
ProcessTerminator = Callable[..., bool]


class _DetachedTunnelProcess(QObject):
    """Track a Tunnel process whose lifetime is independent from the Console process."""

    started = Signal()
    finished = Signal(int, object)
    errorOccurred = Signal(object)

    def __init__(
        self,
        parent: QObject,
        *,
        process_factory: Callable[..., Any] | None = None,
        process_identity_reader: ProcessIdentityReader | None = None,
        process_terminator: ProcessTerminator | None = None,
    ) -> None:
        super().__init__(parent)
        self._process_factory = process_factory or subprocess.Popen
        self._process_identity_reader = process_identity_reader or _read_process_identity
        self._process_terminator = process_terminator or _terminate_process
        self._program: str | None = None
        self._arguments: list[str] = []
        self._process: Any | None = None
        self._pid: int | None = None
        self._expected_creation_time_100ns: int | None = None
        self._expected_image_path: str | None = None
        self._return_code: int | None = None
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(100)
        self._poll_timer.timeout.connect(self._poll_process)

    @classmethod
    def adopt(
        cls,
        parent: QObject,
        handoff: TunnelProcessHandoff,
        *,
        process_identity_reader: ProcessIdentityReader | None = None,
        process_terminator: ProcessTerminator | None = None,
    ) -> _DetachedTunnelProcess:
        process = cls(
            parent,
            process_identity_reader=process_identity_reader,
            process_terminator=process_terminator,
        )
        process._pid = handoff.pid
        process._expected_creation_time_100ns = handoff.creation_time_100ns
        process._expected_image_path = handoff.image_path
        process._poll_timer.start()
        return process

    def setProgram(self, program: str) -> None:
        self._program = program

    def setArguments(self, arguments: list[str]) -> None:
        self._arguments = arguments

    def start(self) -> None:
        if self._program is None:
            raise RuntimeError("Tunnel program is not configured")
        options: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "shell": False,
            "close_fds": True,
        }
        if os.name == "nt":
            options["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            options["start_new_session"] = True
        self._process = self._process_factory([self._program, *self._arguments], **options)
        self._pid = getattr(self._process, "pid", None)
        if isinstance(self._pid, bool) or not isinstance(self._pid, int) or self._pid < 1:
            self._pid = None
        if self._pid is not None:
            try:
                identity = self._read_identity(self._pid)
            except (OSError, RuntimeError):
                identity = None
            if identity is not None:
                self._expected_creation_time_100ns = _identity_creation_time(identity)
                self._expected_image_path = _identity_image_path(identity)
        self._poll_timer.start()
        self.started.emit()

    def processId(self) -> int:
        return 0 if self._pid is None else self._pid

    def exitCode(self) -> int:
        self._poll_process()
        return -1 if self._return_code is None else self._return_code

    def terminate(self) -> None:
        if self._process is not None:
            self._process.terminate()
        elif self._pid is not None and self._expected_creation_time_100ns is not None:
            self._process_terminator(
                self._pid,
                expected_creation_time_100ns=self._expected_creation_time_100ns,
                expected_image_path=self._expected_image_path,
            )

    def kill(self) -> None:
        if self._process is not None:
            self._process.kill()
        elif self._pid is not None and self._expected_creation_time_100ns is not None:
            self._process_terminator(
                self._pid,
                expected_creation_time_100ns=self._expected_creation_time_100ns,
                expected_image_path=self._expected_image_path,
            )

    def detach(self) -> None:
        self._poll_timer.stop()
        self._process = None

    def deleteLater(self) -> None:
        self._poll_timer.stop()
        super().deleteLater()

    def restart_handoff(
        self,
        *,
        supervisor_id: str,
        attempt_id: int | None,
        attempt_reason: str | None,
        health_port: int | None,
    ) -> TunnelProcessHandoff | None:
        if (
            self._pid is None
            or self._expected_creation_time_100ns is None
            or health_port is None
            or isinstance(attempt_id, bool)
            or not isinstance(attempt_id, int)
            or attempt_id < 1
        ):
            return None
        identity = self._read_identity(self._pid)
        if not _matches_identity(
            identity,
            self._expected_creation_time_100ns,
            self._expected_image_path,
        ):
            return None
        return TunnelProcessHandoff(
            self._pid,
            self._expected_creation_time_100ns,
            self._expected_image_path,
            health_port,
            supervisor_id,
            attempt_id,
            attempt_reason,
        )

    def _read_identity(self, process_id: int) -> dict[str, int | str | bool | None] | None:
        return self._process_identity_reader(process_id, include_image_path=True)

    def _poll_process(self) -> None:
        if self._return_code is not None:
            return
        if self._process is not None:
            return_code = self._process.poll()
        elif self._pid is not None:
            try:
                identity = self._read_identity(self._pid)
            except (OSError, RuntimeError):
                return
            if identity is None:
                return_code = -1
            elif self._expected_creation_time_100ns is not None and not _same_process_identity(
                identity,
                self._expected_creation_time_100ns,
                self._expected_image_path,
            ):
                return_code = -1
            elif identity.get("active") is False:
                exit_code = identity.get("exit_code")
                return_code = exit_code if isinstance(exit_code, int) else -1
            else:
                return_code = None
        else:
            return_code = -1
        if return_code is None:
            return
        self._return_code = return_code
        self._poll_timer.stop()
        self.finished.emit(return_code, QProcess.ExitStatus.NormalExit)


def _read_process_identity(
    process_id: int, *, include_image_path: bool
) -> dict[str, int | str | bool | None]:
    from ..workflows.process_identity import get_process_identity

    return get_process_identity(process_id, include_image_path=include_image_path) or {}


def _terminate_process(
    process_id: int,
    *,
    expected_creation_time_100ns: int,
    expected_image_path: str | None,
) -> bool:
    from ..workflows.process_identity import terminate_process_if_identity

    return terminate_process_if_identity(
        process_id,
        expected_creation_time_100ns=expected_creation_time_100ns,
        expected_image_path=expected_image_path,
    )


def _identity_creation_time(identity: dict[str, int | str | bool | None]) -> int | None:
    value = identity.get("creation_time_100ns")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _identity_image_path(identity: dict[str, int | str | bool | None]) -> str | None:
    value = identity.get("image_path")
    return value if isinstance(value, str) else None


def _matches_identity(
    identity: dict[str, int | str | bool | None] | None,
    expected_creation_time_100ns: int,
    expected_image_path: str | None,
) -> bool:
    return (
        identity is not None
        and identity.get("active") is True
        and _same_process_identity(
            identity,
            expected_creation_time_100ns,
            expected_image_path,
        )
    )


def _same_process_identity(
    identity: dict[str, int | str | bool | None],
    expected_creation_time_100ns: int,
    expected_image_path: str | None,
) -> bool:
    if identity.get("creation_time_100ns") != expected_creation_time_100ns:
        return False
    image_path = identity.get("image_path")
    return expected_image_path is None or (
        isinstance(image_path, str)
        and os.path.normcase(image_path) == os.path.normcase(expected_image_path)
    )


def tunnel_state_label(state: str) -> str:
    return tr(_STATE_LABELS.get(state, "Tunnel: unavailable"))


def _version_key(version: str) -> tuple[int, int, int, int]:
    match = _SEMVER_PATTERN.fullmatch(version)
    if match is None:
        raise ValueError(tr("Tunnel version is invalid"))
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        0 if match.group("prerelease") else 1,
    )


def parse_tunnel_version(output: bytes, *, minimum: str = MIN_SUPPORTED_TUNNEL_VERSION) -> str:
    if len(output) > _MAX_DOCTOR_OUTPUT:
        raise ValueError(tr("Tunnel version output is too large"))
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(tr("Tunnel version output is invalid")) from exc
    match = _TUNNEL_VERSION_PATTERN.match(text)
    if match is None:
        raise ValueError(tr("Tunnel version output is invalid"))
    version = match.group("version")
    if _version_key(version) < _version_key(minimum):
        raise ValueError(
            tr(
                "Tunnel client {p0} is too old; CodexBridge requires >= {p1}",
                p0=version,
                p1=minimum,
            )
        )
    return version


def default_health_port_provider() -> int:
    server = QTcpServer()
    if not server.listen(QHostAddress(_HEALTH_HOST), 0):
        raise RuntimeError(tr("Tunnel health port unavailable"))
    port = int(server.serverPort())
    server.close()
    if not 1 <= port <= 65_535:
        raise RuntimeError(tr("Tunnel health port unavailable"))
    return port


def _process_exit_code(process: Any) -> int | None:
    try:
        value = process.exitCode()
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _process_pid(process: Any) -> int | None:
    try:
        value = process.processId()
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _process_enum_name(value: Any, enum_type: Any) -> str | None:
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    try:
        name = enum_type(value).name
    except (TypeError, ValueError):
        return None
    return name if isinstance(name, str) else None


class TunnelSupervisor(QObject):
    """Own and supervise exactly one Console-launched Tunnel process."""

    state_changed = Signal(str)
    message_changed = Signal(str)
    controls_changed = Signal(bool, bool, bool)

    def __init__(
        self,
        *,
        executable: str | None,
        profile: str,
        profile_file: str | None = None,
        process_factory: ProcessFactory | None = None,
        run_process_factory: ProcessFactory | None = None,
        process_identity_reader: ProcessIdentityReader | None = None,
        process_terminator: ProcessTerminator | None = None,
        network_manager: Any | None = None,
        health_port_provider: HealthPortProvider | None = None,
        clock: Callable[[], float] = monotonic,
        resolution_source: str = "path",
        validate_version: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._executable = executable
        self._resolution_source = resolution_source
        self._validate_version = validate_version
        self._client_version: str | None = None
        self._validation_status = "not_run"
        self._validation_detail = (
            tr("Waiting for Bridge readiness")
            if executable is not None
            else tr("Executable unavailable")
        )
        self._profile = profile
        if profile_file is not None and not profile_file.strip():
            raise ValueError(tr("Tunnel profile file must not be empty"))
        self._profile_file = profile_file
        self._process_factory = process_factory or (lambda owner: QProcess(owner))
        self._run_process_factory = run_process_factory or (
            self._process_factory
            if process_factory is not None
            else lambda owner: _DetachedTunnelProcess(
                owner,
                process_identity_reader=process_identity_reader,
                process_terminator=process_terminator,
            )
        )
        self._process_identity_reader = process_identity_reader or _read_process_identity
        self._process_terminator = process_terminator or _terminate_process
        self._network_manager = network_manager or QNetworkAccessManager(self)
        self._health_port_provider = health_port_provider or default_health_port_provider
        self._clock = clock
        self._state = "unavailable"
        self._bridge_ready = False
        self._doctor_started = False
        self._doctor_passed = False
        self._doctor_process: Any | None = None
        self._doctor_output_size = 0
        self._process: Any | None = None
        self._health_port: int | None = None
        self._health_reply: Any | None = None
        self._ready_reply: Any | None = None
        self._health_ok = False
        self._startup_deadline = 0.0
        self._restart_requested = False
        self._closed = False
        self._stop_callbacks: list[Callable[[], None]] = []
        self._version_process: Any | None = None
        self._version_output = bytearray()
        self._version_checked = False
        self._recovery_index = 0
        self._supervisor_id = uuid4().hex
        self._attempt_id = 0
        self._active_attempt_id: int | None = None
        self._active_attempt_reason: str | None = None
        self._active_tunnel_pid: int | None = None
        self._process_error: str | None = None
        self._stop_reason = "explicit_stop"

        self._doctor_timer = QTimer(self)
        self._doctor_timer.setSingleShot(True)
        self._doctor_timer.setInterval(_DOCTOR_TIMEOUT_MS)
        self._doctor_timer.timeout.connect(self._on_doctor_timeout)

        self._stop_timer = QTimer(self)
        self._stop_timer.setSingleShot(True)
        self._stop_timer.setInterval(_STOP_TIMEOUT_MS)
        self._stop_timer.timeout.connect(self._on_stop_timeout)

        self._health_timer = QTimer(self)
        self._health_timer.setInterval(_STARTUP_INTERVAL_MS)
        self._health_timer.timeout.connect(self._on_health_poll_tick)

        self._recovery_timer = QTimer(self)
        self._recovery_timer.setSingleShot(True)
        self._recovery_timer.timeout.connect(self._on_recovery_timeout)

    @property
    def state(self) -> str:
        return self._state

    @property
    def executable(self) -> str | None:
        return self._executable

    @property
    def resolution_source(self) -> str:
        return self._resolution_source

    @property
    def client_version(self) -> str | None:
        return self._client_version

    @property
    def validation_status(self) -> str:
        return self._validation_status

    @property
    def validation_detail(self) -> str:
        return self._validation_detail

    @property
    def recovery_timer(self) -> QTimer:
        return self._recovery_timer

    @property
    def action_state(self) -> TunnelActionState:
        transition = {"checking", "starting", "stopping"}
        process_running = self._process is not None
        start_enabled = (
            not self._closed
            and self._bridge_ready
            and self._executable is not None
            and self._doctor_passed
            and not process_running
            and self._state not in transition | {"running", "ready", "not_ready"}
        )
        owned_running = process_running and self._state in {"running", "ready", "not_ready"}
        recovery_pending = (
            self._recovery_timer.isActive() and self._bridge_ready and self._doctor_passed
        )
        return TunnelActionState(
            start_enabled=start_enabled,
            stop_enabled=not self._closed and owned_running,
            restart_enabled=not self._closed and (owned_running or recovery_pending),
        )

    def set_bridge_ready(self, ready: bool) -> None:
        if self._closed:
            return
        self._bridge_ready = ready
        if not ready:
            self._cancel_recovery()
        elif self._doctor_passed:
            self._maybe_start_process(reason="readiness")
        elif ready:
            if self._validate_version:
                self._start_version_once()
            else:
                self._start_doctor_once()
        self._emit_controls()

    def start(self) -> bool:
        if not self.action_state.start_enabled:
            return False
        self._cancel_recovery()
        return self._start_process(reason="explicit_start")

    def stop(self, *, on_finished: Callable[[], None] | None = None) -> bool:
        self._cancel_recovery()
        if self._process is None:
            if on_finished is not None:
                on_finished()
            return False
        if self._state == "stopping":
            if on_finished is not None:
                self._stop_callbacks.append(on_finished)
            return False
        if on_finished is not None:
            self._stop_callbacks.append(on_finished)
        self._stop_reason = "restart" if self._restart_requested else "explicit_stop"
        self._begin_stop()
        return True

    def restart(self) -> bool:
        if not self.action_state.restart_enabled:
            return False
        if self._process is None:
            self._cancel_recovery()
            return self._start_process(reason="restart")
        self._restart_requested = True
        return self.stop()

    def console_restart_handoff(self) -> TunnelProcessHandoff | None:
        process = self._process
        if process is None:
            return None
        create_handoff = getattr(process, "restart_handoff", None)
        if not callable(create_handoff):
            return None
        try:
            handoff = create_handoff(
                supervisor_id=self._supervisor_id,
                attempt_id=self._active_attempt_id,
                attempt_reason=self._active_attempt_reason,
                health_port=self._health_port,
            )
            return handoff if isinstance(handoff, TunnelProcessHandoff) else None
        except (OSError, RuntimeError, TypeError, ValueError):
            return None

    def detach_for_console_restart(self, handoff: TunnelProcessHandoff | None) -> bool:
        if handoff is None:
            return self._process is None
        process = self._process
        if process is None or _process_pid(process) != handoff.pid:
            return False
        detach = getattr(process, "detach", None)
        if not callable(detach):
            return False
        self._closed = True
        self._doctor_timer.stop()
        self._cancel_recovery()
        self._stop_health_poll()
        detach()
        self._process = None
        self._stop_callbacks.clear()
        process.deleteLater()
        self._emit_controls()
        return True

    def adopt_console_restart(self, handoff: TunnelProcessHandoff) -> bool:
        if self._closed or self._process is not None:
            return False
        try:
            identity = self._process_identity_reader(handoff.pid, include_image_path=True)
        except (OSError, RuntimeError):
            identity = None
            identity_unknown = True
        else:
            identity_unknown = False
        if not identity_unknown and not _matches_identity(
            identity, handoff.creation_time_100ns, handoff.image_path
        ):
            return False
        process = _DetachedTunnelProcess.adopt(
            self,
            handoff,
            process_identity_reader=self._process_identity_reader,
            process_terminator=self._process_terminator,
        )
        self._process = process
        process.finished.connect(
            lambda exit_code, exit_status, process=process: self._on_process_finished(
                process,
                exit_code,
                exit_status,
            )
        )
        process.errorOccurred.connect(
            lambda process_error, process=process: self._on_process_error(process, process_error)
        )
        self._health_port = handoff.health_port
        self._supervisor_id = handoff.supervisor_id
        self._attempt_id = handoff.attempt_id
        self._active_attempt_id = handoff.attempt_id
        self._active_attempt_reason = handoff.attempt_reason
        self._active_tunnel_pid = handoff.pid
        self._doctor_started = True
        self._doctor_passed = True
        self._version_checked = True
        self._validation_status = "passed"
        self._validation_detail = tr("Version and doctor checks passed")
        self._startup_deadline = self._clock() + _STARTUP_TIMEOUT_SECONDS
        self._health_ok = False
        self._set_state("running")
        self._health_timer.setInterval(_STARTUP_INTERVAL_MS)
        self._health_timer.start()
        self._poll_health()
        return True

    def close(self, *, on_finished: Callable[[], None] | None = None) -> None:
        if self._closed:
            if on_finished is not None:
                on_finished()
            return
        self._closed = True
        self._doctor_timer.stop()
        self._cancel_recovery()
        version_process, self._version_process = self._version_process, None
        if version_process is not None:
            version_process.kill()
            version_process.deleteLater()
        doctor_process, self._doctor_process = self._doctor_process, None
        if doctor_process is not None:
            doctor_process.kill()
            doctor_process.deleteLater()
        self._stop_health_poll()
        if self._process is None:
            if on_finished is not None:
                on_finished()
            self._emit_controls()
            return
        self._restart_requested = False
        self._stop_reason = "close"
        if on_finished is not None:
            self._stop_callbacks.append(on_finished)
        if self._state != "stopping":
            self._begin_stop()

    def _emit_controls(self) -> None:
        actions = self.action_state
        self.controls_changed.emit(
            actions.start_enabled,
            actions.stop_enabled,
            actions.restart_enabled,
        )

    def _cancel_recovery(self) -> None:
        self._recovery_timer.stop()
        self._recovery_index = 0

    def _schedule_recovery(self, *, reason: str) -> None:
        if (
            self._closed
            or not self._bridge_ready
            or not self._doctor_passed
            or self._process is not None
        ):
            return
        if self._recovery_index < len(_TUNNEL_RECOVERY_DELAYS_MS):
            interval = _TUNNEL_RECOVERY_DELAYS_MS[self._recovery_index]
            self._recovery_index += 1
        else:
            interval = _TUNNEL_RECOVERY_FALLBACK_MS
        self._recovery_timer.start(interval)
        get_observer().tunnel_recovery(
            supervisor_id=self._supervisor_id,
            attempt_id=self._active_attempt_id,
            reason=reason,
            recovery_delay_ms=interval,
        )
        self._emit_controls()

    def _on_recovery_timeout(self) -> None:
        if (
            self._closed
            or not self._bridge_ready
            or not self._doctor_passed
            or self._process is not None
        ):
            return
        self._start_process(reason="recovery_timeout")

    def _maybe_start_process(self, *, reason: str) -> bool:
        if (
            self._closed
            or not self._bridge_ready
            or not self._doctor_passed
            or self._process is not None
            or self._recovery_timer.isActive()
        ):
            return False
        return self._start_process(reason=reason)

    def retry_now(self) -> bool:
        if self._closed:
            return False
        self._cancel_recovery()
        if (
            self._process is not None
            or self._doctor_process is not None
            or self._version_process is not None
            or not self._bridge_ready
        ):
            return False
        if self._doctor_passed:
            return self._start_process(reason="retry_now")
        self._doctor_passed = False
        if self._validate_version:
            self._version_checked = False
            self._doctor_started = False
            self._start_version_once()
            return self._version_process is not None
        self._doctor_started = False
        self._start_doctor_once()
        return self._doctor_process is not None

    def _start_version_once(self) -> None:
        if (
            self._version_checked
            or self._version_process is not None
            or self._doctor_started
            or self._closed
        ):
            return
        if self._executable is None:
            self._set_state("unavailable")
            return
        self._version_checked = True
        self._validation_status = "running"
        self._validation_detail = tr("Version check in progress")
        process: Any | None = None
        try:
            process = self._process_factory(self)
            self._version_process = process
            self._version_output.clear()
            process.finished.connect(
                lambda *_args, process=process: self._on_version_finished(process)
            )
            process.errorOccurred.connect(
                lambda *_args, process=process: self._on_version_error(process)
            )
            process.readyReadStandardOutput.connect(
                lambda process=process: self._read_version_output(process, standard_error=False)
            )
            process.readyReadStandardError.connect(
                lambda process=process: self._read_version_output(process, standard_error=True)
            )
            process.setProgram(self._executable)
            process.setArguments(["--version"])
            process.start()
            self._set_state("checking", message=tr("Tunnel: checking version"))
            self._doctor_timer.start()
        except Exception:
            self._fail_version(process)

    def _read_version_output(self, process: Any, *, standard_error: bool) -> None:
        if process is not self._version_process:
            return
        active_process: Any = process
        reader = (
            active_process.readAllStandardError
            if standard_error
            else active_process.readAllStandardOutput
        )
        try:
            chunk = bytes(reader())
        except RuntimeError:
            self._fail_version(process)
            return
        if not standard_error:
            self._version_output.extend(chunk)
        if len(self._version_output) > _MAX_DOCTOR_OUTPUT:
            self._fail_version(process)

    def _on_version_finished(self, process: Any) -> None:
        if process is not self._version_process:
            return
        self._read_version_output(process, standard_error=False)
        self._read_version_output(process, standard_error=True)
        if process is not self._version_process:
            return
        self._doctor_timer.stop()
        self._version_process = None
        active_process: Any = process
        active_process.deleteLater()
        try:
            exit_code = active_process.exitCode()
        except RuntimeError:
            self._fail_version(None)
            return
        if exit_code != 0:
            self._fail_version(None)
            return
        try:
            self._client_version = parse_tunnel_version(bytes(self._version_output))
        except ValueError as exc:
            self._fail_version(None, message=str(exc))
            return
        self._start_doctor_once()

    def _on_version_error(self, process: Any) -> None:
        if process is self._version_process:
            self._fail_version(process)

    def _fail_version(self, process: Any | None, *, message: str | None = None) -> None:
        self._doctor_timer.stop()
        if process is not None and process is self._version_process:
            active_process: Any = process
            self._version_process = None
            active_process.kill()
            active_process.deleteLater()
        self._client_version = None
        self._validation_status = "failed"
        self._validation_detail = tr("Tunnel version check failed")
        self._set_state("failed", message=message or tr("Tunnel: version check failed"))

    def _set_state(self, state: str, *, message: str | None = None) -> None:
        self._state = state
        self.state_changed.emit(state)
        self.message_changed.emit(message or tunnel_state_label(state))
        self._emit_controls()

    def _start_doctor_once(self) -> None:
        if self._doctor_started or self._closed:
            return
        if self._executable is None:
            self._set_state("unavailable")
            return
        self._doctor_started = True
        self._validation_status = "running"
        self._validation_detail = tr("Supervisor doctor check in progress")
        self._set_state("checking")
        process: Any | None = None
        try:
            process = self._process_factory(self)
            self._doctor_process = process
            self._doctor_output_size = 0
            process.finished.connect(
                lambda *_args, process=process: self._on_doctor_finished(process)
            )
            process.errorOccurred.connect(
                lambda *_args, process=process: self._on_doctor_error(process)
            )
            process.readyReadStandardOutput.connect(
                lambda process=process: self._read_doctor_output(process, standard_error=False)
            )
            process.readyReadStandardError.connect(
                lambda process=process: self._read_doctor_output(process, standard_error=True)
            )
            process.setProgram(self._executable)
            profile_arguments = (
                ["--profile-file", self._profile_file]
                if self._profile_file is not None
                else ["--profile", self._profile]
            )
            process.setArguments(
                [
                    "doctor",
                    *profile_arguments,
                    "--explain",
                    "--health.listen-addr",
                    "127.0.0.1:0",
                ]
            )
            process.start()
            self._doctor_timer.start()
        except Exception:
            self._fail_doctor(process)

    def _read_doctor_output(self, process: Any, *, standard_error: bool) -> None:
        if process is not self._doctor_process:
            return
        active_process: Any = process
        reader = (
            active_process.readAllStandardError
            if standard_error
            else active_process.readAllStandardOutput
        )
        try:
            self._doctor_output_size += len(bytes(reader()))
        except RuntimeError:
            self._fail_doctor(process)
            return
        if self._doctor_output_size > _MAX_DOCTOR_OUTPUT:
            self._fail_doctor(process)

    def _on_doctor_finished(self, process: Any) -> None:
        if process is not self._doctor_process:
            return
        self._read_doctor_output(process, standard_error=False)
        self._read_doctor_output(process, standard_error=True)
        if process is not self._doctor_process:
            return
        self._doctor_timer.stop()
        self._doctor_process = None
        process.deleteLater()
        try:
            exit_code = process.exitCode()
        except RuntimeError:
            self._fail_doctor(None)
            return
        if exit_code == 0:
            self._doctor_passed = True
            self._validation_status = "passed"
            self._validation_detail = (
                tr("Version and doctor checks passed")
                if self._validate_version
                else tr("Doctor check passed")
            )
            if self._bridge_ready:
                self._maybe_start_process(reason="readiness")
            else:
                self._set_state("unavailable")
        else:
            self._fail_doctor(None)

    def _on_doctor_error(self, process: Any) -> None:
        if process is self._doctor_process:
            self._fail_doctor(process)

    def _on_doctor_timeout(self) -> None:
        if self._version_process is not None:
            self._fail_version(self._version_process)
        else:
            self._fail_doctor(self._doctor_process)

    def _fail_doctor(self, process: Any | None) -> None:
        self._doctor_timer.stop()
        if process is not None and process is self._doctor_process:
            active_process: Any = process
            self._doctor_process = None
            active_process.kill()
            active_process.deleteLater()
        self._doctor_passed = False
        self._validation_status = "failed"
        self._validation_detail = tr("Supervisor doctor check failed")
        self._set_state("failed", message=tr("Tunnel: configuration check failed"))

    def _start_process(self, *, reason: str) -> bool:
        executable = self._executable
        if executable is None:
            return False
        self._attempt_id += 1
        self._active_attempt_id = self._attempt_id
        self._active_attempt_reason = reason
        self._active_tunnel_pid = None
        self._process_error = None
        process: Any | None = None
        try:
            port = self._health_port_provider()
            if isinstance(port, bool) or not 1 <= port <= 65_535:
                raise ValueError("invalid health port")
            process = self._run_process_factory(self)
            self._process = process
            self._health_port = port
            self._restart_requested = False
            self._set_state("starting")
            process.started.connect(lambda process=process: self._on_process_started(process))
            process.finished.connect(
                lambda exit_code, exit_status, process=process: self._on_process_finished(
                    process,
                    exit_code,
                    exit_status,
                )
            )
            process.errorOccurred.connect(
                lambda process_error, process=process: self._on_process_error(
                    process,
                    process_error,
                )
            )
            process.setProgram(executable)
            profile_arguments = (
                ["--profile-file", self._profile_file]
                if self._profile_file is not None
                else ["--profile", self._profile]
            )
            process.setArguments(
                [
                    "run",
                    *profile_arguments,
                    "--health.listen-addr",
                    f"{_HEALTH_HOST}:{port}",
                ]
            )
            get_observer().tunnel_start(
                supervisor_id=self._supervisor_id,
                attempt_id=self._active_attempt_id,
                reason=reason,
            )
            process.start()
            return process is self._process
        except Exception as exc:
            if process is not None and process is not self._process:
                return False
            self._process = None
            if process is not None:
                process.deleteLater()
            self._log_tunnel_exit(
                process,
                reason="start_failed",
                process_error=type(exc).__name__,
            )
            self._set_state("failed")
            self._schedule_recovery(reason="start_failed")
            return False

    def _on_process_started(self, process: Any) -> None:
        if process is not self._process or self._closed:
            return
        self._startup_deadline = self._clock() + _STARTUP_TIMEOUT_SECONDS
        self._health_ok = False
        self._active_tunnel_pid = _process_pid(process)
        get_observer().tunnel_started(
            supervisor_id=self._supervisor_id,
            attempt_id=self._active_attempt_id,
            reason=self._active_attempt_reason,
            tunnel_pid=self._active_tunnel_pid,
        )
        self._set_state("running")
        self._health_timer.setInterval(_STARTUP_INTERVAL_MS)
        self._health_timer.start()
        self._poll_health()

    def _on_process_error(self, process: Any, process_error: Any) -> None:
        if process is not self._process:
            return
        error_name = _process_enum_name(process_error, QProcess.ProcessError)
        if self._state == "stopping":
            self._process_error = error_name
            return
        self._finish_unexpected_exit(process, reason="process_error", process_error=error_name)

    def _on_process_finished(
        self,
        process: Any,
        exit_code: Any = None,
        exit_status: Any = None,
    ) -> None:
        if process is not self._process:
            return
        code = (
            exit_code
            if isinstance(exit_code, int) and not isinstance(exit_code, bool)
            else _process_exit_code(process)
        )
        status = _process_enum_name(exit_status, QProcess.ExitStatus)
        if self._state == "stopping":
            self._finish_stop(process, exit_code=code, exit_status=status)
        else:
            self._finish_unexpected_exit(
                process,
                reason="unexpected_exit",
                exit_code=code,
                exit_status=status,
            )

    def _begin_stop(self) -> None:
        process = self._process
        if process is None:
            return
        self._set_state("stopping")
        self._stop_health_poll()
        try:
            process.terminate()
        except Exception:
            self._on_stop_timeout()
            return
        self._stop_timer.start()

    def _on_stop_timeout(self) -> None:
        process = self._process
        if process is None or self._state != "stopping":
            return
        try:
            process.kill()
        except Exception:
            self._finish_stop(process)

    def _finish_stop(
        self,
        process: Any,
        *,
        exit_code: int | None = None,
        exit_status: str | None = None,
    ) -> None:
        if process is not self._process:
            return
        self._stop_timer.stop()
        self._stop_health_poll()
        self._process = None
        self._log_tunnel_exit(
            process,
            reason=self._stop_reason,
            exit_code=exit_code,
            process_error=self._process_error,
            exit_status=exit_status,
        )
        self._process_error = None
        active_process: Any = process
        active_process.deleteLater()
        callbacks = self._stop_callbacks
        self._stop_callbacks = []
        restart = self._restart_requested and not self._closed
        self._restart_requested = False
        self._set_state("stopped")
        for callback in callbacks:
            callback()
        if restart:
            self._start_process(reason="restart")

    def _finish_unexpected_exit(
        self,
        process: Any,
        *,
        reason: str,
        process_error: str | None = None,
        exit_code: int | None = None,
        exit_status: str | None = None,
    ) -> None:
        if process is not self._process:
            return
        self._stop_timer.stop()
        self._stop_health_poll()
        self._process = None
        self._log_tunnel_exit(
            process,
            reason=reason,
            exit_code=exit_code,
            process_error=process_error,
            exit_status=exit_status,
        )
        self._process_error = None
        active_process: Any = process
        active_process.deleteLater()
        self._set_state("failed")
        self._schedule_recovery(reason=reason)

    def _log_tunnel_exit(
        self,
        process: Any | None,
        *,
        reason: str,
        exit_code: int | None = None,
        process_error: str | None = None,
        exit_status: str | None = None,
    ) -> None:
        tunnel_pid = self._active_tunnel_pid
        if tunnel_pid is None and process is not None:
            tunnel_pid = _process_pid(process)
        get_observer().tunnel_exit(
            _process_exit_code(process) if exit_code is None and process is not None else exit_code,
            supervisor_id=self._supervisor_id,
            attempt_id=self._active_attempt_id,
            reason=reason,
            tunnel_pid=tunnel_pid,
            process_error=process_error,
            exit_status=exit_status,
        )

    def _on_health_poll_tick(self) -> None:
        if self._process is None or self._closed:
            self._health_timer.stop()
            return
        if self._state not in {"ready", "not_ready"} and self._clock() >= self._startup_deadline:
            self._health_timer.setInterval(_STEADY_INTERVAL_MS)
            self._set_state("not_ready")
        self._poll_health()

    def _poll_health(self) -> None:
        if self._process is None or self._closed:
            return
        if self._health_reply is None:
            reply = self._get_health_reply("healthz")
            if reply is not None:
                self._health_reply = reply
                reply.finished.connect(lambda reply=reply: self._on_health_finished(reply))
        if self._health_ok:
            self._ensure_ready_reply()

    def _get_health_reply(self, endpoint: str) -> Any | None:
        if self._health_port is None:
            return None
        try:
            url = QUrl(f"http://{_HEALTH_HOST}:{self._health_port}/{endpoint}")
            return self._network_manager.get(QNetworkRequest(url))
        except Exception:
            return None

    @staticmethod
    def _reply_status(reply: Any) -> int:
        try:
            value = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            return int(value) if isinstance(value, int) else 0
        except (AttributeError, TypeError, ValueError):
            return 0

    @staticmethod
    def _discard_reply(reply: Any) -> None:
        try:
            reply.readAll()
        finally:
            reply.deleteLater()

    def _on_health_finished(self, reply: Any) -> None:
        if reply is not self._health_reply:
            return
        self._health_reply = None
        status = self._reply_status(reply)
        self._discard_reply(reply)
        if self._process is None or self._closed:
            return
        self._health_ok = 200 <= status <= 299
        if not self._health_ok:
            self._abort_ready_reply()
            if self._state == "ready":
                self._health_timer.setInterval(_STEADY_INTERVAL_MS)
                self._set_state("not_ready")
            return
        self._ensure_ready_reply()

    def _ensure_ready_reply(self) -> None:
        if self._ready_reply is not None or self._process is None:
            return
        reply = self._get_health_reply("readyz")
        if reply is not None:
            self._ready_reply = reply
            reply.finished.connect(lambda reply=reply: self._on_ready_finished(reply))

    def _on_ready_finished(self, reply: Any) -> None:
        if reply is not self._ready_reply:
            return
        self._ready_reply = None
        status = self._reply_status(reply)
        self._discard_reply(reply)
        if self._process is None or self._closed:
            return
        if 200 <= status <= 299:
            self._cancel_recovery()
            self._health_timer.setInterval(_STEADY_INTERVAL_MS)
            self._set_state("ready")
        elif self._state == "ready":
            self._set_state("not_ready")

    def _abort_ready_reply(self) -> None:
        reply, self._ready_reply = self._ready_reply, None
        if reply is not None:
            reply.abort()
            reply.deleteLater()

    def _stop_health_poll(self) -> None:
        self._health_timer.stop()
        for attribute in ("_health_reply", "_ready_reply"):
            reply = getattr(self, attribute)
            setattr(self, attribute, None)
            if reply is not None:
                reply.abort()
                reply.deleteLater()
        self._health_ok = False
