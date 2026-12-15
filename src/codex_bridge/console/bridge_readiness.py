from __future__ import annotations

from collections.abc import Callable, Mapping
from time import monotonic
from typing import Protocol

from .i18n import tr

_READINESS_TIMEOUT_SECONDS = 10.0
_PROCESS_STATUS_CHECK_INTERVAL_SECONDS = 5.0


class BridgeReadinessClient(Protocol):
    def get_json(
        self,
        path: str,
        *,
        key: str,
        query: Mapping[str, object] | None = None,
    ) -> bool: ...


class ReadinessTimer(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...


class ReadinessLabel(Protocol):
    def setText(self, text: str) -> None: ...


ReadinessStatusPort = Callable[[str], None] | ReadinessLabel


class BridgeReadinessCoordinator:
    def __init__(
        self,
        timer: ReadinessTimer,
        client: BridgeReadinessClient,
        bridge_status_label: ReadinessStatusPort,
        app_server_status_label: ReadinessStatusPort,
        *,
        is_closing: Callable[[], bool],
        is_launch_in_progress: Callable[[], bool],
        on_ready: Callable[[], None],
        on_timeout: Callable[[], None],
        is_launch_process_active: Callable[[], bool | None] | None = None,
        on_process_exit: Callable[[], None] | None = None,
    ) -> None:
        self._timer = timer
        self._client = client
        self._set_bridge_status = bridge_status_label
        self._set_app_server_status = app_server_status_label
        self._is_closing = is_closing
        self._is_launch_in_progress = is_launch_in_progress
        self._is_launch_process_active = is_launch_process_active or (lambda: None)
        self._on_ready = on_ready
        self._on_timeout = on_timeout
        self._on_process_exit = on_process_exit or (lambda: None)
        self._deadline = 0.0
        self._next_process_check_at = 0.0
        self._generation = 0
        self._soft_timeout_reported = False
        self._health_ok = False
        self._bridge_ready = False
        self._app_server_ready = False

    @property
    def deadline(self) -> float:
        return self._deadline

    @deadline.setter
    def deadline(self, value: float) -> None:
        self._deadline = value
        self._next_process_check_at = min(self._next_process_check_at, value)

    @property
    def soft_timeout_reported(self) -> bool:
        return self._soft_timeout_reported

    def begin(self, generation: int = 0) -> None:
        now = monotonic()
        self._deadline = now + _READINESS_TIMEOUT_SECONDS
        self._next_process_check_at = self._deadline
        self._generation = generation
        self._soft_timeout_reported = False
        self._health_ok = False
        self._bridge_ready = False
        self._app_server_ready = False
        self._timer.start()
        self.request()

    def request(self) -> None:
        if self._is_closing() or not self._is_launch_in_progress():
            return
        self._client.get_json("/healthz", key=f"launch:{self._generation}:health")
        self._client.get_json("/ui-api/status", key=f"launch:{self._generation}:status")

    def tick(self) -> None:
        if self._is_closing() or not self._is_launch_in_progress():
            self._timer.stop()
            return
        now = monotonic()
        if now >= self._next_process_check_at:
            self._next_process_check_at = now + _PROCESS_STATUS_CHECK_INTERVAL_SECONDS
            if self._is_launch_process_active() is False:
                self._timer.stop()
                self._on_process_exit()
                return
        if now >= self._deadline:
            if not self._soft_timeout_reported:
                self._soft_timeout_reported = True
                self._on_timeout()
        self.request()

    def apply_health(self, payload: object) -> None:
        self._health_ok = isinstance(payload, Mapping) and payload.get("status") == "ok"
        self._notify_if_ready()

    def apply_status(self, payload: object) -> None:
        if not isinstance(payload, Mapping):
            return
        bridge = payload.get("bridge")
        app_server = payload.get("app_server")
        self._bridge_ready = bridge in {"ready", "connected"}
        self._app_server_ready = app_server in {"ready", "connected"}
        bridge_status = (
            tr("Bridge: connected") if self._bridge_ready else tr("Bridge: disconnected")
        )
        app_server_status = (
            tr("App Server: ready") if self._app_server_ready else tr("App Server: failed")
        )
        if callable(self._set_bridge_status):
            self._set_bridge_status(bridge_status)
        else:
            self._set_bridge_status.setText(bridge_status)
        if callable(self._set_app_server_status):
            self._set_app_server_status(app_server_status)
        else:
            self._set_app_server_status.setText(app_server_status)
        self._notify_if_ready()

    def fail_health(self) -> None:
        self._health_ok = False

    def fail_status(self) -> None:
        self._bridge_ready = False
        self._app_server_ready = False

    def ready(self) -> bool:
        return (
            self._is_launch_in_progress()
            and self._health_ok
            and self._bridge_ready
            and self._app_server_ready
        )

    def _notify_if_ready(self) -> None:
        if self.ready():
            self._on_ready()
