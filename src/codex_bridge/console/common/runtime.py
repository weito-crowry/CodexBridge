from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast, overload

from PySide6.QtCore import QObject, QProcess, QTimer

from ...tunnel_profile import generate_tunnel_profile
from ..api_error_presentation import format_api_error
from ..bridge_process_recovery import (
    BridgeRuntimeConfig,
    EndpointListenerObservation,
    ManagedBridgeIdentity,
)
from ..codex_resolver import (
    CodexResolution,
    CodexResolutionError,
    CodexVersionProbe,
    enumerate_candidates,
)
from ..config import ConsoleConfig
from ..console_restart import (
    ConsoleRestartHandoff,
    ConsoleRestartLauncher,
    current_process_creation_time_100ns,
)
from ..i18n import tr
from ..runtime_launcher import BridgeRuntimeLauncher
from ..tunnel_resolver import TunnelResolutionError
from ..tunnel_resolver import enumerate_candidates as enumerate_tunnel
from ..tunnel_supervisor import TunnelActionState, TunnelSupervisor

if TYPE_CHECKING:
    from ..bridge_lifecycle_actions import BridgeLifecycleController
    from ..bridge_managed_retry import BridgeManagedRetryCoordinator
    from ..bridge_readiness import BridgeReadinessCoordinator
    from ..bridge_runtime_observer import BridgeRuntimeObserver
    from ..bridge_stop_confirmation import BridgeStopConfirmationCoordinator
    from ..bridge_transition import BridgeTransitionCoordinator
    from ..codex_probe_controller import CodexProbeController

_T = TypeVar("_T")


def can_display_control_token(
    *,
    runtime_state: str,
    bridge_ready: bool,
    app_server_ready: bool,
    managed_launch: bool,
    token: object,
    transitioning: bool,
    closing: bool,
) -> bool:
    return (
        not closing
        and runtime_state == "console_started"
        and bridge_ready
        and app_server_ready
        and managed_launch
        and isinstance(token, str)
        and bool(token.strip())
        and not transitioning
    )


@dataclass(slots=True, repr=False)
class RuntimeSession:
    """The single in-memory owner of Bridge and Tunnel session state."""

    _config: ConsoleConfig = field(repr=False)
    _restart_after_settings_apply: bool = False
    _restart_arguments: tuple[str, ...] | None = field(default=None, repr=False)
    _console_restart_requested: bool = False
    _tunnel_resolution_error: str | None = None
    _tunnel_resolution_status: str = "not_run"
    _tunnel_profile_status: str = "not_run"
    _tunnel_profile_skip_reason: str = field(
        default_factory=lambda: tr("Managed profile is not configured")
    )
    _bridge_generation: int = 0
    _managed_tunnel_profile: (
        tuple[Mapping[str, object], Path, str, str, Callable[..., object]] | None
    ) = field(default=None, repr=False)
    _managed_tunnel_profile_attempted_generation: int | None = None
    _closing: bool = False
    _exit_finished: bool = False
    _runtime_state: str = "unavailable"
    _codex_resolution: CodexResolution | None = None
    _bridge_seen_ready: bool = False
    _health_observed: bool = False
    _status_observed: bool = False
    _health_ok: bool = False
    _bridge_ready: bool = False
    _app_server_ready: bool = False
    _launch_in_progress: bool = False
    _detached_launch_started: bool = False
    _detached_pid: int | None = None
    _detached_process_creation_time_100ns: int | None = None
    _managed_bridge_identity: ManagedBridgeIdentity | None = None
    _managed_bridge_runtime_config: BridgeRuntimeConfig | None = None
    _bridge_lifecycle_state: str | None = None
    _last_bridge_listener_observations: tuple[EndpointListenerObservation, ...] = ()
    _stop_termination_requested: bool = False
    _bridge_recovery_failure_state: str | None = None
    _control_token: str | None = field(default=None, repr=False)
    _launch_generation: int = 0
    _bridge_transition: bool = False
    _stop_outcome_uncertain: bool = False
    _exit_shutdown_pending: bool = False
    _exit_deadline: float = 0.0
    _sigint_requested: bool = False
    _tunnel_state: str = "unavailable"
    _runtime_status_label: str | None = field(default=None, repr=False)
    _bridge_status_text: str | None = field(default=None, repr=False)
    _app_server_status_text: str | None = field(default=None, repr=False)
    _codex_status_text: str | None = field(default=None, repr=False)
    _codex_status_tooltip: str = field(default="", repr=False)

    @property
    def runtime_state(self) -> str:
        return self._runtime_state

    @runtime_state.setter
    def runtime_state(self, value: str) -> None:
        self._runtime_state = value


class RuntimeSessionAlias(Generic[_T]):
    """Explicit compatibility property backed by RuntimeSession."""

    def __init__(self, field_name: str) -> None:
        self._field_name = field_name

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> RuntimeSessionAlias[_T]: ...

    @overload
    def __get__(self, instance: object, owner: type[Any]) -> _T: ...

    def __get__(self, instance: object | None, owner: type[Any]) -> _T | RuntimeSessionAlias[_T]:
        if instance is None:
            return self
        runtime = cast(Any, getattr(instance, "_runtime_controller", instance))
        session = cast(RuntimeSession, runtime.session)
        return cast(_T, getattr(session, self._field_name))

    def __set__(self, instance: object, value: _T) -> None:
        runtime = cast(Any, getattr(instance, "_runtime_controller", instance))
        session = cast(RuntimeSession, runtime.session)
        setattr(session, self._field_name, value)


class RuntimeControllerAlias(Generic[_T]):
    """Explicit MainWindow compatibility alias for a RuntimeController member."""

    def __init__(self, member_name: str) -> None:
        self._member_name = member_name

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> RuntimeControllerAlias[_T]: ...

    @overload
    def __get__(self, instance: object, owner: type[Any]) -> _T: ...

    def __get__(self, instance: object | None, owner: type[Any]) -> _T | RuntimeControllerAlias[_T]:
        if instance is None:
            return self
        runtime = cast(Any, instance)._runtime_controller
        return cast(_T, getattr(runtime, self._member_name))

    def __set__(self, instance: object, value: _T) -> None:
        runtime = cast(Any, instance)._runtime_controller
        setattr(runtime, self._member_name, value)


class RuntimeTimerAlias(Generic[_T]):
    """Read a named compatibility timer from the common timer collection."""

    def __init__(self, timer_name: str) -> None:
        self._timer_name = timer_name

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> RuntimeTimerAlias[_T]: ...

    @overload
    def __get__(self, instance: object, owner: type[Any]) -> _T: ...

    def __get__(self, instance: object | None, owner: type[Any]) -> _T | RuntimeTimerAlias[_T]:
        if instance is None:
            return self
        runtime = cast(Any, instance)._runtime_controller
        timers = runtime.timers
        if timers is None:
            raise AttributeError(f"runtime timer collection is not initialized: {self._timer_name}")
        return cast(_T, getattr(timers, self._timer_name))


@dataclass(slots=True)
class RuntimeTimerCollection:
    health_timer: QTimer
    thread_timer: QTimer
    external_thread_timer: QTimer
    selected_status_timer: QTimer
    history_refresh_timer: QTimer
    readiness_timer: QTimer
    bridge_start_retry_timer: QTimer
    usage_initial_timer: QTimer
    usage_retry_timer: QTimer
    usage_poll_timer: QTimer
    turn_usage_snapshot_timer: QTimer
    codex_update_auto_timer: QTimer
    stop_confirmation_timer: QTimer
    diagnostics_timer: QTimer
    exit_timer: QTimer
    signal_timer: QTimer
    global_stream_retry_timer: QTimer
    selected_stream_retry_timer: QTimer


@dataclass(frozen=True, slots=True)
class RuntimeUiSnapshot:
    runtime_state: str
    bridge_generation: int
    health_observed: bool
    status_observed: bool
    health_ok: bool
    bridge_ready: bool
    app_server_ready: bool
    launch_in_progress: bool
    managed_launch: bool
    bridge_transition: bool
    closing: bool
    tunnel_state: str
    tunnel_transitioning: bool
    managed_start_active: bool
    bridge_start_retry_exhausted: bool
    stop_confirmation_active: bool
    control_token_available: bool
    start_available: bool
    control_available: bool
    tunnel_actions: TunnelActionState
    runtime_status_label: str | None
    bridge_status_text: str | None
    app_server_status_text: str | None
    codex_status_text: str | None
    codex_status_tooltip: str
    tunnel_resolution_error: str | None
    tunnel_resolution_status: str
    tunnel_profile_status: str
    tunnel_profile_skip_reason: str
    tunnel_validation_status: str
    tunnel_validation_detail: str | None
    tunnel_client_version: str | None
    tunnel_resolution_source: str
    tunnel_executable: str | None


@dataclass(frozen=True, slots=True)
class RuntimeViewCallbacks:
    present_snapshot: Callable[[RuntimeUiSnapshot], None]
    runtime_state_changed: Callable[[str, str | None], None]
    notify_workflow_readiness: Callable[[], None]
    sync_composer_ownership: Callable[[], None]
    sync_approval_controls: Callable[[], None]
    begin_usage_sequence: Callable[[], None]
    invalidate_usage_sequence: Callable[[], None]
    auth_connection_changed: Callable[[bool], None]
    schedule_codex_update_auto_check: Callable[[], None]
    apply_codex_resolution: Callable[[CodexResolution], None]
    apply_codex_probe_failure: Callable[[str], None]
    set_bottom_status: Callable[[str], None]
    set_bridge_status: Callable[[str], None]
    set_app_server_status: Callable[[str], None]
    set_codex_status: Callable[[str, str], None]
    apply_launch_health: Callable[[object], None]
    apply_launch_status: Callable[[object], None]
    sync_empty_state: Callable[[], None]
    request_health: Callable[[], None]
    refresh_auth_controls: Callable[[], None]


@dataclass(frozen=True, slots=True)
class RuntimeExitCallbacks:
    close_auth: Callable[[], None]
    notify_workflow_readiness: Callable[[], None]
    shutdown_workflows: Callable[[], None]
    stop_external_thread_monitor: Callable[[], None]
    abort_codex_update_probe: Callable[[], None]
    invalidate_usage_sequence: Callable[[], None]
    disable_composer_controls: Callable[[], None]
    reset_history_requests: Callable[[], None]
    cleanup_view_resources: Callable[[], None]
    show_restart_failure: Callable[[], None]
    show_console_restart_failure: Callable[[], None]
    quit_application: Callable[[], None]
    prepare_exit: Callable[[], bool] | None = None


class RuntimeController(QObject):
    """Own runtime services and state independently from the V1 MainWindow."""

    _bridge_lifecycle_controller: BridgeLifecycleController
    _bridge_managed_retry_coordinator: BridgeManagedRetryCoordinator
    _bridge_readiness: BridgeReadinessCoordinator
    _bridge_runtime_observer: BridgeRuntimeObserver
    _bridge_stop_confirmation: BridgeStopConfirmationCoordinator
    _bridge_transition_coordinator: BridgeTransitionCoordinator
    _codex_probe_controller: CodexProbeController

    _restart_after_settings_apply = RuntimeSessionAlias[bool]("_restart_after_settings_apply")
    _restart_arguments = RuntimeSessionAlias[tuple[str, ...] | None]("_restart_arguments")
    _console_restart_requested = RuntimeSessionAlias[bool]("_console_restart_requested")
    _tunnel_resolution_error = RuntimeSessionAlias[str | None]("_tunnel_resolution_error")
    _tunnel_resolution_status = RuntimeSessionAlias[str]("_tunnel_resolution_status")
    _tunnel_profile_status = RuntimeSessionAlias[str]("_tunnel_profile_status")
    _tunnel_profile_skip_reason = RuntimeSessionAlias[str]("_tunnel_profile_skip_reason")
    _bridge_generation = RuntimeSessionAlias[int]("_bridge_generation")
    _managed_tunnel_profile = RuntimeSessionAlias[
        tuple[Mapping[str, object], Path, str, str, Callable[..., object]] | None
    ]("_managed_tunnel_profile")
    _managed_tunnel_profile_attempted_generation = RuntimeSessionAlias[int | None](
        "_managed_tunnel_profile_attempted_generation"
    )
    _closing = RuntimeSessionAlias[bool]("_closing")
    _exit_finished = RuntimeSessionAlias[bool]("_exit_finished")
    _runtime_state = RuntimeSessionAlias[str]("_runtime_state")
    _codex_resolution = RuntimeSessionAlias[CodexResolution | None]("_codex_resolution")
    _bridge_seen_ready = RuntimeSessionAlias[bool]("_bridge_seen_ready")
    _health_observed = RuntimeSessionAlias[bool]("_health_observed")
    _status_observed = RuntimeSessionAlias[bool]("_status_observed")
    _health_ok = RuntimeSessionAlias[bool]("_health_ok")
    _bridge_ready = RuntimeSessionAlias[bool]("_bridge_ready")
    _app_server_ready = RuntimeSessionAlias[bool]("_app_server_ready")
    _launch_in_progress = RuntimeSessionAlias[bool]("_launch_in_progress")
    _detached_launch_started = RuntimeSessionAlias[bool]("_detached_launch_started")
    _detached_pid = RuntimeSessionAlias[int | None]("_detached_pid")
    _detached_process_creation_time_100ns = RuntimeSessionAlias[int | None](
        "_detached_process_creation_time_100ns"
    )
    _managed_bridge_identity = RuntimeSessionAlias[ManagedBridgeIdentity | None](
        "_managed_bridge_identity"
    )
    _managed_bridge_runtime_config = RuntimeSessionAlias[BridgeRuntimeConfig | None](
        "_managed_bridge_runtime_config"
    )
    _bridge_lifecycle_state = RuntimeSessionAlias[str | None]("_bridge_lifecycle_state")
    _last_bridge_listener_observations = RuntimeSessionAlias[
        tuple[EndpointListenerObservation, ...]
    ]("_last_bridge_listener_observations")
    _stop_termination_requested = RuntimeSessionAlias[bool]("_stop_termination_requested")
    _bridge_recovery_failure_state = RuntimeSessionAlias[str | None](
        "_bridge_recovery_failure_state"
    )
    _control_token = RuntimeSessionAlias[str | None]("_control_token")
    _launch_generation = RuntimeSessionAlias[int]("_launch_generation")
    _bridge_transition = RuntimeSessionAlias[bool]("_bridge_transition")
    _stop_outcome_uncertain = RuntimeSessionAlias[bool]("_stop_outcome_uncertain")
    _exit_shutdown_pending = RuntimeSessionAlias[bool]("_exit_shutdown_pending")
    _exit_deadline = RuntimeSessionAlias[float]("_exit_deadline")
    _sigint_requested = RuntimeSessionAlias[bool]("_sigint_requested")
    _tunnel_state = RuntimeSessionAlias[str]("_tunnel_state")

    def __init__(
        self,
        config: ConsoleConfig,
        api_client: Any,
        *,
        parent: QObject | None = None,
        codex_probe: Any | None = None,
        runtime_launcher: Any | None = None,
        console_restart_launcher: Any | None = None,
        tunnel_supervisor: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self.session = RuntimeSession(config)
        self.api_client = api_client
        self._codex_probe = codex_probe if codex_probe is not None else self._new_codex_probe()
        self._launcher = (
            runtime_launcher if runtime_launcher is not None else BridgeRuntimeLauncher()
        )
        self._console_restart_launcher = (
            console_restart_launcher
            if console_restart_launcher is not None
            else ConsoleRestartLauncher()
        )
        self._tunnel = (
            tunnel_supervisor if tunnel_supervisor is not None else self._new_tunnel_supervisor()
        )
        self._tunnel_state = getattr(self._tunnel, "state", "unavailable")
        self.timers: RuntimeTimerCollection | None = None
        self._view_callbacks: RuntimeViewCallbacks | None = None
        self._exit_callbacks: RuntimeExitCallbacks | None = None

    @property
    def config(self) -> ConsoleConfig:
        return self.session._config

    @property
    def _config(self) -> ConsoleConfig:
        return self.session._config

    @property
    def codex_probe(self) -> Any:
        return self._codex_probe

    @codex_probe.setter
    def codex_probe(self, value: Any) -> None:
        self._codex_probe = value

    @property
    def launcher(self) -> Any:
        return self._launcher

    @launcher.setter
    def launcher(self, value: Any) -> None:
        self._launcher = value

    @property
    def tunnel(self) -> Any:
        return self._tunnel

    @tunnel.setter
    def tunnel(self, value: Any) -> None:
        self._tunnel = value

    def install_timers(self, timers: RuntimeTimerCollection) -> RuntimeTimerCollection:
        if self.timers is not None:
            return self.timers
        self.timers = timers
        return timers

    @property
    def readiness_timer(self) -> QTimer:
        if self.timers is None:
            raise RuntimeError("runtime timers are not initialized")
        return self.timers.readiness_timer

    @property
    def bridge_start_retry_timer(self) -> QTimer:
        if self.timers is None:
            raise RuntimeError("runtime timers are not initialized")
        return self.timers.bridge_start_retry_timer

    @property
    def stop_confirmation_timer(self) -> QTimer:
        if self.timers is None:
            raise RuntimeError("runtime timers are not initialized")
        return self.timers.stop_confirmation_timer

    @property
    def exit_timer(self) -> QTimer:
        if self.timers is None:
            raise RuntimeError("runtime timers are not initialized")
        return self.timers.exit_timer

    @property
    def _managed_start_active(self) -> bool:
        coordinator = getattr(self, "_bridge_managed_retry_coordinator", None)
        return bool(getattr(coordinator, "managed_active", False))

    @property
    def _bridge_start_retry_exhausted(self) -> bool:
        coordinator = getattr(self, "_bridge_managed_retry_coordinator", None)
        return bool(getattr(coordinator, "retry_exhausted", False))

    @property
    def _bridge_loss_count(self) -> int:
        observer = getattr(self, "_bridge_runtime_observer", None)
        return int(getattr(observer, "loss_count", 0))

    @property
    def _stop_confirmation_active(self) -> bool:
        confirmation = getattr(self, "_bridge_stop_confirmation", None)
        return bool(getattr(confirmation, "active", False))

    @property
    def _stop_confirmation_deadline(self) -> float:
        confirmation = getattr(self, "_bridge_stop_confirmation", None)
        return float(getattr(confirmation, "deadline", 0.0))

    @property
    def _readiness_deadline(self) -> float:
        readiness = getattr(self, "_bridge_readiness", None)
        return float(getattr(readiness, "deadline", 0.0))

    def bind_view(self, callbacks: RuntimeViewCallbacks) -> None:
        self._view_callbacks = callbacks
        self.publish_snapshot()

    def bind_exit_callbacks(self, callbacks: RuntimeExitCallbacks) -> None:
        self._exit_callbacks = callbacks

    def request_sigint(self) -> None:
        self._sigint_requested = True

    def request_restart(self, arguments: Sequence[str] | None = None) -> None:
        self._restart_after_settings_apply = True
        self._restart_arguments = None if arguments is None else tuple(arguments)

    def request_console_restart(self) -> None:
        if self._closing or self._exit_finished or self._console_restart_requested:
            return
        self._console_restart_requested = True
        self._begin_exit()

    def restore_console_restart_handoff(self, handoff: ConsoleRestartHandoff) -> None:
        self._control_token = handoff.control_token
        self._detached_launch_started = handoff.managed_launch
        self._detached_pid = handoff.detached_pid
        self._detached_process_creation_time_100ns = handoff.detached_process_creation_time_100ns
        self._managed_bridge_identity = handoff.managed_bridge_identity
        self._managed_bridge_runtime_config = handoff.managed_bridge_runtime_config
        self._launch_generation = handoff.launch_generation
        if handoff.tunnel is not None:
            adopt_tunnel = getattr(self._tunnel, "adopt_console_restart", None)
            if callable(adopt_tunnel):
                adopt_tunnel(handoff.tunnel)

    def _request_sigint(self) -> None:
        self.request_sigint()

    def _on_signal_tick(self) -> None:
        if self._sigint_requested:
            self._sigint_requested = False
            self._begin_exit()

    def _begin_exit(self) -> None:
        if self._closing:
            return
        callbacks = self._exit_callbacks
        if callbacks is None:
            return
        if callbacks.prepare_exit is not None and not callbacks.prepare_exit():
            self._restart_after_settings_apply = False
            self._restart_arguments = None
            self._console_restart_requested = False
            return
        console_restart = self._console_restart_requested
        if console_restart and not self._launch_console_restart():
            self._console_restart_requested = False
            callbacks.show_console_restart_failure()
            return
        callbacks.close_auth()
        self._closing = True
        if not console_restart:
            callbacks.notify_workflow_readiness()
            callbacks.shutdown_workflows()
        observer = getattr(self, "_bridge_runtime_observer", None)
        if observer is not None:
            observer.close()
        if self.timers is not None:
            self.timers.global_stream_retry_timer.stop()
            self.timers.selected_stream_retry_timer.stop()
            self.timers.signal_timer.stop()
            self.timers.codex_update_auto_timer.stop()
        callbacks.invalidate_usage_sequence()
        callbacks.abort_codex_update_probe()
        callbacks.stop_external_thread_monitor()
        callbacks.disable_composer_controls()
        if self.timers is not None:
            self.timers.health_timer.stop()
            self.timers.thread_timer.stop()
            self.timers.selected_status_timer.stop()
            self.timers.diagnostics_timer.stop()
            self.timers.readiness_timer.stop()
            self.timers.bridge_start_retry_timer.stop()
            self.timers.stop_confirmation_timer.stop()
        callbacks.reset_history_requests()
        self._codex_probe.abort()
        if console_restart:
            self._restart_after_settings_apply = False
            self._restart_arguments = None
            self._finish_exit()
            return
        timeout_seconds = 12.0 if self.timers is None else self.timers.exit_timer.interval() / 1_000
        self._exit_deadline = monotonic() + timeout_seconds
        self.exit_timer.start()
        self._tunnel.close(on_finished=self._on_exit_tunnel_stopped)

    def _launch_console_restart(self) -> bool:
        tunnel_handoff = None
        create_tunnel_handoff = getattr(self._tunnel, "console_restart_handoff", None)
        if callable(create_tunnel_handoff):
            tunnel_handoff = create_tunnel_handoff()
        tunnel_actions = getattr(self._tunnel, "action_state", None)
        if bool(getattr(tunnel_actions, "stop_enabled", False)) and tunnel_handoff is None:
            return False
        handoff = ConsoleRestartHandoff(
            parent_pid=os.getpid(),
            parent_creation_time_100ns=current_process_creation_time_100ns(),
            managed_launch=self._detached_launch_started,
            control_token=self._control_token,
            detached_pid=self._detached_pid,
            detached_process_creation_time_100ns=self._detached_process_creation_time_100ns,
            managed_bridge_identity=self._managed_bridge_identity,
            managed_bridge_runtime_config=self._managed_bridge_runtime_config,
            launch_generation=self._launch_generation,
            tunnel=tunnel_handoff,
        )
        try:
            result = self._console_restart_launcher.launch(handoff)
        except (OSError, RuntimeError, TypeError, ValueError):
            return False
        if not result.started:
            return False
        detach_tunnel = getattr(self._tunnel, "detach_for_console_restart", None)
        if callable(detach_tunnel) and not detach_tunnel(tunnel_handoff):
            # The replacement is waiting for this process to exit; a lost tunnel handoff
            # would otherwise stop the still-owned process during Console teardown.
            cancel_restart = getattr(self._console_restart_launcher, "cancel", None)
            if callable(cancel_restart):
                cancel_restart(result.pid)
            return False
        self._restart_after_settings_apply = False
        self._restart_arguments = None
        return True

    def _on_exit_tunnel_stopped(self) -> None:
        if self._exit_finished or self._exit_shutdown_pending:
            return
        if self._detached_launch_started and self._control_token is not None:
            self._exit_shutdown_pending = True
            if self._managed_bridge_identity is not None:
                lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
                if lifecycle is not None:
                    timeout = lifecycle.stop_confirmation_timeout()
                    self._exit_deadline = monotonic() + timeout + 1.0
                    self.exit_timer.start(max(1, int((timeout + 1.0) * 1_000)))
            self._request_bridge_shutdown(allow_closing=True)
            return
        self._finish_exit()

    def _on_exit_timeout(self) -> None:
        if self._bridge_stop_confirmation is not None and self._stop_confirmation_active:
            self._exit_deadline = self._stop_confirmation_deadline + 1.0
            self.exit_timer.start(max(1, int((self._exit_deadline - monotonic()) * 1_000)))
            return
        self._finish_exit()

    def _finish_exit(self) -> None:
        if self._exit_finished:
            return
        self._exit_finished = True
        callbacks = self._exit_callbacks
        if callbacks is not None:
            callbacks.stop_external_thread_monitor()
        if self.timers is not None:
            self.timers.exit_timer.stop()
            self.timers.diagnostics_timer.stop()
            self.timers.stop_confirmation_timer.stop()
        self.api_client.abort_all()
        self._launcher.close()
        if callbacks is not None:
            callbacks.cleanup_view_resources()
        if self._restart_after_settings_apply:
            try:
                arguments = (
                    list(sys.argv[1:])
                    if self._restart_arguments is None
                    else list(self._restart_arguments)
                )
                result = QProcess.startDetached(sys.argv[0], arguments)
                restarted = (
                    bool(result[0]) if isinstance(result, tuple) and result else bool(result)
                )
            except Exception:
                restarted = False
            self._restart_after_settings_apply = False
            self._restart_arguments = None
            if not restarted and callbacks is not None:
                callbacks.show_restart_failure()
        if callbacks is not None:
            callbacks.quit_application()

    def _request_bridge_shutdown(self, *, allow_closing: bool = False) -> None:
        coordinator = getattr(self, "_bridge_transition_coordinator", None)
        if coordinator is not None:
            coordinator.request_shutdown(allow_closing=allow_closing)

    def _begin_stop_confirmation(self, *, reason: str = "control_shutdown_acknowledged") -> None:
        if self._stop_confirmation_active:
            return
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        confirmation = getattr(self, "_bridge_stop_confirmation", None)
        if lifecycle is None or confirmation is None:
            return
        timeout = lifecycle.begin_stop_confirmation(reason=reason)
        confirmation.begin(timeout_seconds=timeout)
        if self._exit_shutdown_pending:
            self._exit_deadline = monotonic() + timeout + 1.0
            self.exit_timer.start(max(1, int((timeout + 1.0) * 1_000)))

    def _maybe_finish_stop_confirmation(self) -> None:
        confirmation = getattr(self, "_bridge_stop_confirmation", None)
        if confirmation is not None:
            confirmation.maybe_finish()

    def _on_stop_confirmation_tick(self) -> None:
        confirmation = getattr(self, "_bridge_stop_confirmation", None)
        if confirmation is None:
            return
        confirmation.tick()
        if self._exit_shutdown_pending and confirmation.active:
            deadline = confirmation.deadline + 1.0
            if deadline > self._exit_deadline:
                self._exit_deadline = deadline
                self.exit_timer.start(max(1, int((deadline - monotonic()) * 1_000)))

    def _on_stop_confirmation_confirmed(self) -> None:
        if self._exit_shutdown_pending:
            self._finish_exit()
            return
        self._confirm_bridge_stopped()

    def _on_stop_confirmation_timed_out(self) -> None:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        if lifecycle is not None:
            lifecycle.on_stop_confirmation_timed_out()

    def _confirm_bridge_stopped(self) -> None:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        if lifecycle is not None:
            lifecycle.confirm_bridge_stopped()

    def _apply_runtime_observation(self) -> None:
        observer = getattr(self, "_bridge_runtime_observer", None)
        if observer is not None:
            observer.apply_runtime_observation()
        self._notify_workflow_readiness()

    def _record_bridge_status_observation(
        self,
        available: bool,
        *,
        reason: str = "bridge_unavailable",
    ) -> None:
        observer = getattr(self, "_bridge_runtime_observer", None)
        if observer is not None:
            observer.record_bridge_status_observation(available, reason=reason)

    def current_generation_key(self, key: str) -> str | None:
        if key.startswith("launch:"):
            parts = key.split(":")
            if (
                len(parts) != 3
                or not parts[1].isdecimal()
                or int(parts[1]) != self._launch_generation
                or not self._launch_in_progress
                or parts[2] not in {"health", "status"}
            ):
                return None
            return f"launch:{parts[2]}"

        for request_name in ("health", "bridge-status"):
            if key == request_name:
                if self._bridge_generation != 0 or self._launch_in_progress:
                    return None
                return key
            prefix = f"{request_name}:"
            if key.startswith(prefix):
                generation = key.removeprefix(prefix)
                if (
                    not generation.isdecimal()
                    or int(generation) != self._bridge_generation
                    or (self._launch_in_progress and not self._stop_confirmation_active)
                ):
                    return None
                return request_name
        return key

    @staticmethod
    def _is_runtime_api_key(key: str) -> bool:
        return key in {"health", "bridge-status"} or key.startswith(
            ("health:", "bridge-status:", "launch:")
        )

    def apply_api_result(self, request_key: str, payload: object) -> bool:
        if not self._is_runtime_api_key(request_key):
            return False
        key = self.current_generation_key(request_key)
        if key is None:
            return True
        if key.startswith("launch:"):
            readiness = getattr(self, "_bridge_readiness", None)
            if readiness is not None:
                if key == "launch:health":
                    readiness.apply_health(payload)
                else:
                    readiness.apply_status(payload)
            return True

        lifecycle = (
            self._observe_lifecycle(payload)
            if key == "health" or isinstance(payload, Mapping)
            else self._bridge_lifecycle_state
        )
        if self._stop_confirmation_active:
            confirmation = self._bridge_stop_confirmation
            if key == "health":
                self._health_observed = True
                self._health_ok = (
                    isinstance(payload, Mapping)
                    and payload.get("status") == "ok"
                    and lifecycle in {None, "ready"}
                )
                confirmation.observe_health(True, ready=self._health_ok)
            elif isinstance(payload, Mapping):
                lifecycle_ready = lifecycle in {None, "ready"}
                self._status_observed = True
                self._bridge_ready = lifecycle_ready and payload.get("bridge") in {
                    "ready",
                    "connected",
                }
                self._app_server_ready = lifecycle_ready and payload.get("app_server") in {
                    "ready",
                    "connected",
                }
                confirmation.observe_status(
                    True, ready=self._bridge_ready and self._app_server_ready
                )
                self._notify_auth_connection_changed(self._bridge_ready and self._app_server_ready)
            self._maybe_finish_stop_confirmation()
            return True

        if key == "health":
            self._health_observed = True
            self._health_ok = (
                isinstance(payload, Mapping)
                and payload.get("status") == "ok"
                and lifecycle in {None, "ready"}
            )
            if self._health_ok:
                self._set_bottom_status(tr("Bridge reachable"))
            self._apply_runtime_observation()
            self._sync_overall_status()
            if self._view_callbacks is not None:
                self._view_callbacks.sync_empty_state()
            return True

        was_ready = self._bridge_ready and self._app_server_ready
        self._status_observed = True
        if isinstance(payload, Mapping):
            lifecycle_ready = lifecycle in {None, "ready"}
            self._bridge_ready = lifecycle_ready and payload.get("bridge") in {
                "ready",
                "connected",
            }
            self._app_server_ready = lifecycle_ready and payload.get("app_server") in {
                "ready",
                "connected",
            }
        else:
            self._bridge_ready = False
            self._app_server_ready = False
        self._set_bridge_status(
            tr("Bridge: connected") if self._bridge_ready else tr("Bridge: disconnected")
        )
        self._set_app_server_status(
            tr("App Server: ready") if self._app_server_ready else tr("App Server: failed")
        )
        self._apply_runtime_observation()
        self._record_bridge_status_observation(
            self._bridge_ready and self._app_server_ready,
            reason=("bridge_unavailable" if not self._bridge_ready else "app_server_unavailable"),
        )
        ready = self._bridge_ready and self._app_server_ready
        self._notify_auth_connection_changed(ready)
        if ready and not was_ready:
            self._begin_usage_sequence()
            self._schedule_codex_update_auto_check()
        elif not ready:
            self._invalidate_usage_sequence()
        self._sync_overall_status()
        if self._view_callbacks is not None:
            self._view_callbacks.sync_empty_state()
        return True

    def apply_api_error(self, request_key: str, message: str) -> bool:
        if not self._is_runtime_api_key(request_key):
            return False
        key = self.current_generation_key(request_key)
        if key is None:
            return True
        if key.startswith("launch:"):
            readiness = getattr(self, "_bridge_readiness", None)
            if readiness is not None:
                if key == "launch:health":
                    readiness.fail_health()
                else:
                    readiness.fail_status()
            return True
        if self._stop_confirmation_active:
            confirmation = self._bridge_stop_confirmation
            if key == "health":
                self._health_observed = True
                self._health_ok = False
                self._set_bridge_status(tr("Bridge: disconnected"))
                confirmation.observe_health(False)
            else:
                self._status_observed = True
                self._bridge_ready = False
                self._app_server_ready = False
                self._set_app_server_status(tr("App Server: failed"))
                confirmation.observe_status(False)
                self._notify_auth_connection_changed(False)
            self._maybe_finish_stop_confirmation()
            return True

        if key == "health":
            self._health_observed = True
            self._health_ok = False
        else:
            self._status_observed = True
            self._bridge_ready = False
            self._app_server_ready = False
            self._invalidate_usage_sequence()
            self._notify_auth_connection_changed(False)
        self._set_bridge_status(tr("Bridge: disconnected"))
        self._set_app_server_status(tr("App Server: failed"))
        self._set_bottom_status(format_api_error(message))
        self._apply_runtime_observation()
        if key == "bridge-status":
            self._record_bridge_status_observation(False, reason="status_request_failed")
        self._sync_overall_status()
        if self._view_callbacks is not None:
            self._view_callbacks.sync_empty_state()
        return True

    def _observe_lifecycle(self, payload: object) -> str | None:
        value = payload.get("lifecycle") if isinstance(payload, Mapping) else None
        state = (
            value
            if isinstance(value, str)
            and value in {"starting", "ready", "stopping", "failed", "stopped"}
            else None
        )
        self._bridge_lifecycle_state = state
        return state

    def apply_control_success(self, key: str) -> bool:
        if key != "control:shutdown":
            return False
        transition = getattr(self, "_bridge_transition_coordinator", None)
        if transition is None or not transition.acknowledge_shutdown_success():
            return True
        self._begin_stop_confirmation()
        self._set_bottom_status(tr("Bridge shutdown requested"))
        if self._view_callbacks is not None:
            self._view_callbacks.request_health()
        return True

    def apply_control_failure(self, key: str, message: str) -> bool:
        del message
        if key != "control:shutdown":
            return False
        transition = getattr(self, "_bridge_transition_coordinator", None)
        if transition is None or not transition.mark_shutdown_failed():
            return True
        if self._detached_launch_started and self._managed_bridge_runtime_config is not None:
            self._bridge_transition = True
            self._set_runtime_state("recovering")
            self._set_bottom_status(tr("Bridge control request failed; checking managed process"))
            self._begin_stop_confirmation(reason="control_request_failed")
            if self._view_callbacks is not None:
                self._view_callbacks.request_health()
            return True
        confirmation = getattr(self, "_bridge_stop_confirmation", None)
        if confirmation is not None:
            confirmation.cancel()
        if self._exit_shutdown_pending:
            self._finish_exit()
            return True
        self._bridge_transition = False
        self._set_runtime_state("control_failed")
        self._set_bottom_status(tr("Bridge control request failed"))
        return True

    def snapshot(self) -> RuntimeUiSnapshot:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        managed_retry = getattr(self, "_bridge_managed_retry_coordinator", None)
        actions = getattr(self._tunnel, "action_state", None)
        if not isinstance(actions, TunnelActionState):
            actions = TunnelActionState(False, False, False)
        return RuntimeUiSnapshot(
            runtime_state=self._runtime_state,
            bridge_generation=self._bridge_generation,
            health_observed=self._health_observed,
            status_observed=self._status_observed,
            health_ok=self._health_ok,
            bridge_ready=self._bridge_ready,
            app_server_ready=self._app_server_ready,
            launch_in_progress=self._launch_in_progress,
            managed_launch=self._detached_launch_started,
            bridge_transition=self._bridge_transition,
            closing=self._closing,
            tunnel_state=getattr(self._tunnel, "state", self._tunnel_state),
            tunnel_transitioning=self._tunnel_is_transitioning(),
            managed_start_active=bool(getattr(managed_retry, "managed_active", False)),
            bridge_start_retry_exhausted=bool(getattr(managed_retry, "retry_exhausted", False)),
            stop_confirmation_active=self._stop_confirmation_active,
            control_token_available=self._control_token is not None,
            start_available=(
                bool(lifecycle.can_start_bridge()) if lifecycle is not None else False
            ),
            control_available=(
                bool(lifecycle.bridge_control_allowed()) if lifecycle is not None else False
            ),
            tunnel_actions=actions,
            runtime_status_label=self.session._runtime_status_label,
            bridge_status_text=self.session._bridge_status_text,
            app_server_status_text=self.session._app_server_status_text,
            codex_status_text=self.session._codex_status_text,
            codex_status_tooltip=self.session._codex_status_tooltip,
            tunnel_resolution_error=self._tunnel_resolution_error,
            tunnel_resolution_status=self._tunnel_resolution_status,
            tunnel_profile_status=self._tunnel_profile_status,
            tunnel_profile_skip_reason=self._tunnel_profile_skip_reason,
            tunnel_validation_status=getattr(self._tunnel, "validation_status", "not_run"),
            tunnel_validation_detail=getattr(self._tunnel, "validation_detail", None),
            tunnel_client_version=getattr(self._tunnel, "client_version", None),
            tunnel_resolution_source=getattr(self._tunnel, "resolution_source", "unavailable"),
            tunnel_executable=getattr(self._tunnel, "executable", None),
        )

    def publish_snapshot(self) -> None:
        callbacks = self._view_callbacks
        if callbacks is not None:
            callbacks.present_snapshot(self.snapshot())

    def _set_runtime_state(self, state: str, *, label: str | None = None) -> None:
        self._runtime_state = state
        self.session._runtime_status_label = label
        callbacks = self._view_callbacks
        if callbacks is not None:
            callbacks.runtime_state_changed(state, label)
            callbacks.sync_composer_ownership()
            callbacks.sync_approval_controls()
        self.publish_snapshot()
        if callbacks is not None:
            callbacks.notify_workflow_readiness()

    def _set_bottom_status(self, message: str) -> None:
        callbacks = self._view_callbacks
        if callbacks is not None:
            callbacks.set_bottom_status(message)

    def _set_bridge_status(self, message: str) -> None:
        self.session._bridge_status_text = message
        callbacks = self._view_callbacks
        if callbacks is not None:
            callbacks.set_bridge_status(message)
        self.publish_snapshot()

    def _set_app_server_status(self, message: str) -> None:
        self.session._app_server_status_text = message
        callbacks = self._view_callbacks
        if callbacks is not None:
            callbacks.set_app_server_status(message)
        self.publish_snapshot()

    def _set_codex_status(self, message: str, tooltip: str = "") -> None:
        self.session._codex_status_text = message
        self.session._codex_status_tooltip = tooltip
        callbacks = self._view_callbacks
        if callbacks is not None:
            callbacks.set_codex_status(message, tooltip)
        self.publish_snapshot()

    def _notify_workflow_readiness(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.notify_workflow_readiness()

    def _sync_composer_ownership(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.sync_composer_ownership()

    def _sync_approval_controls(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.sync_approval_controls()

    def _begin_usage_sequence(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.begin_usage_sequence()

    def _invalidate_usage_sequence(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.invalidate_usage_sequence()

    def _notify_auth_connection_changed(self, ready: bool) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.auth_connection_changed(ready)

    def _refresh_auth_controls(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.refresh_auth_controls()

    def _schedule_codex_update_auto_check(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.schedule_codex_update_auto_check()

    def _apply_codex_resolution(self, resolution: CodexResolution) -> None:
        self._codex_resolution = resolution
        self.session._codex_status_text = tr(
            "Codex: {p0} · {p1}", p0=resolution.version, p1=resolution.source
        )
        self.session._codex_status_tooltip = ""
        if self._view_callbacks is not None:
            self._view_callbacks.apply_codex_resolution(resolution)
        self.publish_snapshot()

    def _apply_codex_probe_error(self, message: str) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.apply_codex_probe_failure(message)

    def _update_bridge_controls(self) -> None:
        self.publish_snapshot()

    def _update_start_button(self) -> None:
        self.publish_snapshot()

    def _sync_tunnel_controls(self) -> None:
        self.publish_snapshot()

    def _request_health(self) -> None:
        if self._view_callbacks is not None:
            self._view_callbacks.request_health()

    def _on_bridge_transition_started(self, action: str) -> None:
        self._bridge_transition = True
        self._refresh_auth_controls()
        self._sync_tunnel_controls()
        self._set_runtime_state("restarting" if action == "restart" else "stopping")

    def _sync_overall_status(self) -> None:
        self.publish_snapshot()

    def _update_tunnel_client_status(self) -> None:
        self.publish_snapshot()

    def _tunnel_is_transitioning(self) -> bool:
        return getattr(self._tunnel, "state", "unavailable") in {
            "checking",
            "starting",
            "stopping",
        }

    def _can_start_bridge(self) -> bool:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        return bool(lifecycle is not None and lifecycle.can_start_bridge())

    def _bridge_control_allowed(self) -> bool:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        return bool(lifecycle is not None and lifecycle.bridge_control_allowed())

    def _tunnel_owned_running(self) -> bool:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        return bool(lifecycle is not None and lifecycle.tunnel_owned_running())

    def _start_bridge(self, *, managed: bool = False) -> None:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        if lifecycle is not None:
            lifecycle.start_bridge(managed=managed)

    def _launch_bridge(self, codex_executable: str) -> None:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        if lifecycle is not None:
            lifecycle.launch_bridge(codex_executable)

    def _request_launch_readiness(self) -> None:
        readiness = getattr(self, "_bridge_readiness", None)
        if readiness is not None:
            readiness.request()

    def _on_readiness_tick(self) -> None:
        readiness = getattr(self, "_bridge_readiness", None)
        if readiness is not None:
            readiness.tick()

    def _apply_launch_health(self, payload: object) -> None:
        readiness = getattr(self, "_bridge_readiness", None)
        if readiness is not None:
            readiness.apply_health(payload)

    def _apply_launch_status(self, payload: object) -> None:
        readiness = getattr(self, "_bridge_readiness", None)
        if readiness is not None:
            readiness.apply_status(payload)

    def _on_launch_readiness_timeout(self) -> None:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        if lifecycle is not None:
            lifecycle.on_launch_readiness_timeout()

    def _finish_launch_if_ready(self) -> None:
        lifecycle = getattr(self, "_bridge_lifecycle_controller", None)
        if lifecycle is not None:
            lifecycle.finish_launch_if_ready()

    def _maybe_auto_start_bridge(self) -> None:
        coordinator = getattr(self, "_bridge_managed_retry_coordinator", None)
        if coordinator is not None:
            coordinator.maybe_auto_start_bridge()

    def _schedule_managed_bridge_retry(self) -> None:
        coordinator = getattr(self, "_bridge_managed_retry_coordinator", None)
        if coordinator is not None:
            coordinator.schedule_retry()

    def _begin_bridge_transition(self, action: str, *, tunnel_running: bool) -> None:
        coordinator = getattr(self, "_bridge_transition_coordinator", None)
        if coordinator is not None:
            coordinator.begin_transition(action, tunnel_running=tunnel_running)

    def _restore_restarted_tunnel(self) -> None:
        coordinator = getattr(self, "_bridge_transition_coordinator", None)
        if coordinator is not None and coordinator.consume_restart_tunnel_flag():
            self._tunnel.start()

    def _new_codex_probe(self) -> CodexVersionProbe:
        environ = dict(os.environ)
        explicit_executable = None
        config_executable = None
        if self.config.codex_executable_source == "explicit":
            explicit_executable = self.config.codex_executable
        elif self.config.codex_executable_source == "environment":
            if self.config.codex_executable is not None:
                environ["CODEX_BRIDGE_CODEX_EXECUTABLE"] = self.config.codex_executable
        elif self.config.codex_executable_source == "config":
            config_executable = self.config.codex_executable
        try:
            candidates = enumerate_candidates(
                environ,
                explicit_executable=explicit_executable,
                config_executable=config_executable,
            )
        except CodexResolutionError:
            candidates = ()
        return CodexVersionProbe(candidates, parent=self)

    def _new_tunnel_supervisor(self) -> TunnelSupervisor:
        environ: dict[str, str] = {}
        config_executable = None
        if self.config.tunnel_executable_source in {"explicit", "environment"}:
            if self.config.tunnel_executable is not None:
                environ["CODEX_BRIDGE_TUNNEL_EXECUTABLE"] = self.config.tunnel_executable
        elif self.config.tunnel_executable_source == "config":
            config_executable = self.config.tunnel_executable
        try:
            candidates = enumerate_tunnel(
                environ=environ,
                config_executable=config_executable,
            )
        except TunnelResolutionError as exc:
            candidates = ()
            self._tunnel_resolution_status = "failed"
            self._tunnel_resolution_error = (
                tr("Configured Tunnel executable was not found")
                if str(exc) == "Configured Tunnel executable was not found"
                else tr("Configured Tunnel executable could not be resolved")
            )
        else:
            self._tunnel_resolution_status = "passed" if candidates else "failed"
            if not candidates:
                self._tunnel_resolution_error = tr("Tunnel executable was not found")
        executable = candidates[0].path if candidates else None
        profile_file: str | None = None
        profile_settings = self.config.tunnel_profile_settings
        has_managed_tunnel_profile = any(key != "config_version" for key in profile_settings)
        if (
            executable is not None
            and self.config.tunnel_profile_file is not None
            and has_managed_tunnel_profile
        ):
            configured_profile_path = Path(self.config.tunnel_profile_file)
            profile_name = configured_profile_path.stem
            self._managed_tunnel_profile = (
                profile_settings,
                configured_profile_path.parent,
                profile_name,
                executable,
                generate_tunnel_profile,
            )
            profile_file = os.fspath(configured_profile_path.parent / f"{profile_name}.yaml")
            self._tunnel_profile_skip_reason = tr("Waiting for Bridge and App Server readiness")
        elif executable is None:
            self._tunnel_profile_skip_reason = tr("Executable resolution failed")
        return TunnelSupervisor(
            executable=executable,
            profile=self.config.tunnel_profile,
            profile_file=profile_file,
            resolution_source=candidates[0].source if candidates else "unavailable",
            validate_version=True,
            parent=self,
        )
