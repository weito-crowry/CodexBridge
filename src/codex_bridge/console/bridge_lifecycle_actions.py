from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from ..observability import get_observer
from ..shutdown_budget import console_stop_confirmation_budget, workflow_manager_shutdown_budget
from ..workflows.process_identity import get_process_identity, terminate_process_if_identity
from .bridge_process_recovery import (
    BridgeRuntimeConfig,
    EndpointListenerObservation,
    ListenerState,
    ManagedBridgeIdentity,
    ManagedProcessTarget,
    ProcessState,
    observe_endpoint_listeners,
    observe_managed_listener_child,
    observe_managed_process,
    resolve_bridge_runtime_config,
)
from .bridge_runtime_observer import advance_bridge_generation, set_tunnel_bridge_ready
from .i18n import tr

if TYPE_CHECKING:
    from .main_window import MainWindow

_DEFAULT_SHUTDOWN_GRACE_SECONDS = 3.0


class BridgeLifecycleController:
    def __init__(
        self,
        window: MainWindow,
        generate_control_token: Callable[[], str],
    ) -> None:
        self._window = window
        self._generate_control_token = generate_control_token

    def can_start_bridge(self) -> bool:
        window = self._window
        return (
            not window._closing
            and window._config.roots_ready
            and window._codex_resolution is not None
            and window._health_observed
            and window._status_observed
            and not window._health_ok
            and not window._bridge_ready
            and not window._app_server_ready
            and not window._bridge_seen_ready
            and not window._launch_in_progress
            and not window._detached_launch_started
            and not window._bridge_transition
            and not window._tunnel_is_transitioning()
            and not window.bridge_start_retry_timer.isActive()
            and not window._bridge_start_retry_exhausted
            and window._runtime_state
            in {"unavailable", "stopped", "launch_failed", "port_conflict", "recovery_failed"}
        )

    def retry_now(self) -> None:
        window = self._window
        if window._closing or window._launch_in_progress or window._bridge_transition:
            return
        bridge_ready = window._health_ok and window._bridge_ready and window._app_server_ready
        if (
            bridge_ready
            and window._managed_tunnel_profile is not None
            and window._tunnel_profile_status == "failed"
        ):
            window._managed_tunnel_profile_attempted_generation = None
            set_tunnel_bridge_ready(window, True)
            return
        if bridge_ready and window._tunnel_state != "ready":
            retry_now = getattr(window._tunnel, "retry_now", None)
            if callable(retry_now):
                retry_now()
            return
        if window._detached_launch_started and window._control_token is not None:
            window._bridge_managed_retry_coordinator.reset_for_retry_now()
            window._begin_bridge_transition(
                "restart", tunnel_running=window._tunnel_owned_running()
            )
            return
        window._bridge_managed_retry_coordinator.reset_for_retry_now()
        if window._can_start_bridge():
            window._start_bridge(managed=True)

    def start_bridge(self, *, managed: bool = False) -> None:
        window = self._window
        resolution = window._codex_resolution
        if resolution is None or not window._can_start_bridge():
            return
        if managed:
            window._bridge_managed_retry_coordinator.activate()
        window._bridge_transition_coordinator.reset_for_launch()
        window._bridge_transition = True
        window._sync_tunnel_controls()
        window._launch_bridge(resolution.path)

    def launch_bridge(self, codex_executable: str) -> None:
        window = self._window
        try:
            runtime_config = resolve_bridge_runtime_config(window._config)
            listeners = observe_endpoint_listeners(runtime_config.endpoints, managed_pid=None)
        except Exception as error:
            self._fail_launch_preflight("configuration_unavailable", type(error).__name__, ())
            return
        if any(item.state is ListenerState.FOREIGN for item in listeners):
            self._fail_launch_preflight("port_not_free", "port_conflict", listeners)
            return
        if any(item.state is ListenerState.UNKNOWN for item in listeners):
            self._fail_launch_preflight("port_observation_unknown", "unknown", listeners)
            return
        window._launch_generation += 1
        advance_bridge_generation(window)
        window._managed_bridge_runtime_config = runtime_config
        control_token = self._generate_control_token()
        window._control_token = control_token
        window._launch_in_progress = True
        window._set_runtime_state("launching")
        try:
            if window._config.config_mode == "managed" and window._config.config_path is not None:
                result = window._launcher.launch(
                    codex_executable=codex_executable,
                    ui_port=window._config.port,
                    control_token=control_token,
                    allowed_roots=window._config.allowed_roots,
                    managed_config_path=window._config.config_path,
                )
            else:
                result = window._launcher.launch(
                    codex_executable=codex_executable,
                    ui_port=window._config.port,
                    control_token=control_token,
                    allowed_roots=window._config.allowed_roots,
                )
        except Exception:
            window._launch_in_progress = False
            window._control_token = None
            window._detached_process_creation_time_100ns = None
            window._managed_bridge_identity = None
            window._managed_bridge_runtime_config = None
            window._bridge_transition = False
            window._set_runtime_state("launch_failed")
            window.bottom_status_label.setText(tr("Bridge launch failed"))
            window._schedule_managed_bridge_retry()
            return
        if not result.started:
            window._launch_in_progress = False
            window._control_token = None
            window._detached_process_creation_time_100ns = None
            window._managed_bridge_identity = None
            window._managed_bridge_runtime_config = None
            window._bridge_transition = False
            window._set_runtime_state("launch_failed")
            window.bottom_status_label.setText(tr("Bridge launch failed"))
            window._schedule_managed_bridge_retry()
            return
        window._detached_launch_started = True
        window._detached_pid = result.pid
        process_identity = self._read_launch_identity(result.pid)
        creation_time = self._identity_creation_time(process_identity)
        image_path = self._identity_image_path(process_identity)
        window._detached_process_creation_time_100ns = creation_time
        window._managed_bridge_identity = (
            ManagedBridgeIdentity(
                pid=result.pid,
                creation_time_100ns=creation_time,
                image_path=image_path,
                generation=window._launch_generation,
                runtime_config=runtime_config,
            )
            if result.pid is not None
            else None
        )
        window._bridge_runtime_observer.record_launch_observation(
            "bridge.launch.started",
            reason="console_launch",
            launch_generation=window._launch_generation,
        )
        self._record_recovery(
            "bridge.launch.identity_recorded",
            reason="console_launch",
            identity=window._managed_bridge_identity,
            runtime_config=runtime_config,
            launch_generation=window._launch_generation,
            recovery_state=(
                "managed"
                if window._managed_bridge_identity is not None and creation_time is not None
                else "identity_unknown"
            ),
            error_category=(None if creation_time is not None else "process_identity_unavailable"),
            relaunch_result="started",
        )
        window._bridge_readiness.begin(window._launch_generation)

    def on_launch_readiness_timeout(self) -> None:
        window = self._window
        if not window._launch_in_progress:
            return
        window._set_runtime_state("launching")
        window.bottom_status_label.setText(tr("Bridge launch timed out; it may still be starting"))
        window._bridge_runtime_observer.record_launch_observation(
            "bridge.launch.readiness_soft_timeout",
            reason="readiness_timeout",
            launch_generation=window._launch_generation,
        )

    def launch_process_active(self) -> bool | None:
        window = self._window
        process_id = window._detached_pid
        expected_creation_time = window._detached_process_creation_time_100ns
        if process_id is None:
            return None
        try:
            identity = get_process_identity(process_id, include_image_path=False)
        except (OSError, RuntimeError):
            return None
        if identity is None:
            return False
        creation_time = identity.get("creation_time_100ns")
        if (
            expected_creation_time is None
            or isinstance(creation_time, bool)
            or not isinstance(creation_time, int)
        ):
            return None
        if creation_time != expected_creation_time:
            return False
        active = identity.get("active")
        return active if isinstance(active, bool) else None

    def on_launch_process_exited(self) -> None:
        window = self._window
        if not window._launch_in_progress or not window._detached_launch_started:
            return
        window._bridge_runtime_observer.record_launch_observation(
            "bridge.launch.exited_before_ready",
            reason="child_exit",
            launch_generation=window._launch_generation,
        )
        window._launch_in_progress = False
        window._bridge_transition = False
        window._health_ok = False
        window._bridge_ready = False
        window._app_server_ready = False
        window._bridge_seen_ready = False
        window._detached_launch_started = False
        window._detached_pid = None
        window._detached_process_creation_time_100ns = None
        window._managed_bridge_identity = None
        window._managed_bridge_runtime_config = None
        window._control_token = None
        window._bridge_runtime_observer.reset_loss_count()
        window.bridge_status_label.setText(tr("Bridge: disconnected"))
        window.app_server_status_label.setText(tr("App Server: failed"))
        window._set_runtime_state("launch_failed")
        window.bottom_status_label.setText(tr("Bridge launch failed"))
        set_tunnel_bridge_ready(window, False)
        window._sync_tunnel_controls()
        window._schedule_managed_bridge_retry()

    def finish_launch_if_ready(self) -> None:
        window = self._window
        if not window._bridge_readiness.ready():
            return
        if window._bridge_readiness.soft_timeout_reported:
            window._bridge_runtime_observer.record_launch_observation(
                "bridge.launch.late_ready",
                reason="late_ready",
                launch_generation=window._launch_generation,
            )
        window.readiness_timer.stop()
        window._launch_in_progress = False
        window._health_ok = True
        window._bridge_ready = True
        window._app_server_ready = True
        window._bridge_seen_ready = True
        window._bridge_runtime_observer.reset_loss_count()
        window._bridge_managed_retry_coordinator.reset_after_ready()
        window._bridge_transition = False
        window._set_runtime_state("console_started", label=tr("Runtime: started by Console"))
        account_auth = getattr(window, "_account_auth_controller", None)
        if account_auth is not None:
            account_auth.refresh_controls()
        window.bottom_status_label.setText(tr("Bridge started by Console"))
        set_tunnel_bridge_ready(window, True)
        window._begin_usage_sequence()
        window._restore_restarted_tunnel()

    def bridge_control_allowed(self) -> bool:
        window = self._window
        managed_state = window._runtime_state in {
            "console_started",
            "console_started_unreachable",
            "control_failed",
            "stop_timed_out",
            "recovery_failed",
            "port_conflict",
        }
        return (
            window._detached_launch_started
            and managed_state
            and window._control_token is not None
            and not window._bridge_transition
            and not window._tunnel_is_transitioning()
            and not window._closing
        )

    def tunnel_owned_running(self) -> bool:
        window = self._window
        actions = getattr(window._tunnel, "action_state", None)
        return bool(getattr(actions, "stop_enabled", False)) and getattr(
            window._tunnel, "state", "running"
        ) in {"running", "ready", "not_ready"}

    def on_stop_confirmation_timed_out(self) -> None:
        window = self._window
        failure_state = getattr(window, "_bridge_recovery_failure_state", None)
        if failure_state is None:
            failure_state = (
                "recovery_failed" if window._stop_termination_requested else "stop_timed_out"
            )
        self._record_recovery(
            "bridge.recovery.failed",
            reason="shutdown_timeout",
            identity=window._managed_bridge_identity,
            runtime_config=window._managed_bridge_runtime_config,
            launch_generation=window._launch_generation,
            listeners=window._last_bridge_listener_observations,
            recovery_state=failure_state,
            kill_result=("requested" if window._stop_termination_requested else None),
        )
        if window._exit_shutdown_pending:
            window._finish_exit()
            return
        window._bridge_transition = False
        window._stop_outcome_uncertain = True
        window._health_observed = False
        window._status_observed = False
        window._health_ok = False
        window._bridge_ready = False
        window._app_server_ready = False
        window._set_runtime_state(failure_state)
        if failure_state == "port_conflict":
            window.bottom_status_label.setText(
                tr(
                    "Bridge port conflict: {p0}",
                    p0=self._listener_summary(window._last_bridge_listener_observations),
                )
            )
        else:
            window.bottom_status_label.setText(
                tr("Bridge recovery failed")
                if failure_state == "recovery_failed"
                else tr("Bridge stop timed out")
            )
        window._update_bridge_controls()

    def stop_confirmation_timeout(self) -> float:
        identity = self._window._managed_bridge_identity
        runtime_config = (
            identity.runtime_config
            if identity is not None
            else self._window._managed_bridge_runtime_config
        )
        grace_seconds = (
            _DEFAULT_SHUTDOWN_GRACE_SECONDS
            if runtime_config is None
            else runtime_config.shutdown_grace_seconds
        )
        manager_budget = workflow_manager_shutdown_budget(grace_seconds)
        return console_stop_confirmation_budget(
            grace_seconds,
            manager_budget_seconds=manager_budget.total_seconds,
        )

    def poll_managed_stop(self, deadline_reached: bool) -> bool:
        window = self._window
        identity = window._managed_bridge_identity
        if identity is None:
            runtime_config = window._managed_bridge_runtime_config
            if runtime_config is None:
                return False
            listeners = observe_endpoint_listeners(runtime_config.endpoints, managed_pid=None)
            window._last_bridge_listener_observations = listeners
            if not deadline_reached:
                return False
            ports_free = all(item.state is ListenerState.FREE for item in listeners)
            recovery_state = "recovery_failed" if ports_free else "port_conflict"
            window._bridge_recovery_failure_state = recovery_state
            self._record_recovery(
                "bridge.recovery.failed" if ports_free else "bridge.recovery.port_conflict",
                reason=(
                    "identity_unavailable_ports_free"
                    if ports_free
                    else "identity_unavailable_listener_present"
                ),
                runtime_config=runtime_config,
                launch_generation=window._launch_generation,
                listeners=listeners,
                recovery_state=recovery_state,
                port_release=ports_free,
            )
            return False
        process_state = observe_managed_process(identity, process_reader=get_process_identity)
        managed_pid = identity.pid if process_state is ProcessState.ACTIVE else None
        listeners = observe_endpoint_listeners(
            identity.runtime_config.endpoints, managed_pid=managed_pid
        )
        child_target = observe_managed_listener_child(
            identity, listeners, process_reader=get_process_identity
        )
        if child_target is not None:
            listeners = observe_endpoint_listeners(
                identity.runtime_config.endpoints,
                managed_pid=managed_pid,
                managed_pids={child_target.pid},
            )
        window._last_bridge_listener_observations = listeners
        if process_state in {ProcessState.EXITED, ProcessState.REUSED} and all(
            item.state is ListenerState.FREE for item in listeners
        ):
            self._record_recovery(
                "bridge.recovery.stopped",
                reason="process_exit_and_ports_free",
                identity=identity,
                listeners=listeners,
                recovery_state="stopped",
                port_release=True,
            )
            if window._bridge_stop_confirmation.active:
                window._bridge_stop_confirmation.confirm_process_and_ports_stopped()
            elif window._stop_outcome_uncertain:
                self.confirm_bridge_stopped()
            return False
        if not deadline_reached:
            return False
        self._record_recovery(
            "bridge.recovery.grace_expired",
            reason="shutdown_grace_expired",
            identity=identity,
            listeners=listeners,
            recovery_state=process_state.value,
        )
        if window._stop_termination_requested:
            window._bridge_recovery_failure_state = "recovery_failed"
            self._record_recovery(
                "bridge.recovery.failed",
                reason="terminated_process_not_released",
                identity=identity,
                listeners=listeners,
                recovery_state="recovery_failed",
                kill_result="exit_or_port_release_timeout",
            )
            return False
        if process_state is ProcessState.UNKNOWN:
            window._bridge_recovery_failure_state = "recovery_failed"
            self._record_recovery(
                "bridge.recovery.failed",
                reason="process_identity_unavailable",
                identity=identity,
                runtime_config=identity.runtime_config,
                launch_generation=identity.generation,
                listeners=listeners,
                recovery_state="recovery_failed",
                port_release=all(item.state is ListenerState.FREE for item in listeners),
            )
            return False
        if any(item.state not in {ListenerState.FREE, ListenerState.OWNED} for item in listeners):
            window._bridge_recovery_failure_state = "port_conflict"
            self._record_recovery(
                "bridge.recovery.port_conflict",
                reason="listener_not_owned_or_free",
                identity=identity,
                listeners=listeners,
                recovery_state="port_conflict",
            )
            return False
        if (
            process_state in {ProcessState.REUSED, ProcessState.IDENTITY_MISMATCH}
            or not window._bridge_stop_confirmation.health_observed
            or not window._bridge_stop_confirmation.status_observed
            or window._bridge_stop_confirmation.health_ready
            or window._bridge_stop_confirmation.status_ready
        ):
            window._bridge_recovery_failure_state = "stop_timed_out"
            return False
        if identity.creation_time_100ns is None:
            window._bridge_recovery_failure_state = "recovery_failed"
            self._record_recovery(
                "bridge.recovery.failed",
                reason="process_identity_unavailable",
                identity=identity,
                runtime_config=identity.runtime_config,
                launch_generation=identity.generation,
                listeners=listeners,
                recovery_state="recovery_failed",
            )
            return False
        owner_pids = {pid for item in listeners for pid in item.owner_pids}
        termination_target: ManagedProcessTarget | None = None
        if process_state is ProcessState.ACTIVE and owner_pids.issubset({identity.pid}):
            termination_target = ManagedProcessTarget(
                pid=identity.pid,
                creation_time_100ns=identity.creation_time_100ns,
                image_path=identity.image_path,
            )
        elif (
            child_target is not None
            and process_state in {ProcessState.ACTIVE, ProcessState.EXITED}
            and owner_pids == {child_target.pid}
        ):
            termination_target = child_target
        elif not owner_pids and process_state is ProcessState.ACTIVE:
            termination_target = ManagedProcessTarget(
                pid=identity.pid,
                creation_time_100ns=identity.creation_time_100ns,
                image_path=identity.image_path,
            )
        if termination_target is None:
            window._bridge_recovery_failure_state = "port_conflict"
            self._record_recovery(
                "bridge.recovery.port_conflict",
                reason="listener_not_owned_or_free",
                identity=identity,
                listeners=listeners,
                recovery_state="port_conflict",
            )
            return False
        try:
            terminated = terminate_process_if_identity(
                termination_target.pid,
                expected_creation_time_100ns=termination_target.creation_time_100ns,
                expected_image_path=termination_target.image_path,
                expected_parent_pid=termination_target.parent_pid,
                expected_parent_creation_time_100ns=(termination_target.parent_creation_time_100ns),
            )
        except (OSError, RuntimeError, ValueError) as error:
            window._bridge_recovery_failure_state = "recovery_failed"
            self._record_recovery(
                "bridge.recovery.terminate_failed",
                reason="termination_failed",
                identity=identity,
                listeners=listeners,
                recovery_state="recovery_failed",
                error_category=type(error).__name__,
                kill_result="failed",
            )
            return False
        if not terminated:
            # The process can exit between the read-only observation and OpenProcess.
            process_state = observe_managed_process(identity, process_reader=get_process_identity)
            managed_pid = identity.pid if process_state is ProcessState.ACTIVE else None
            listeners = observe_endpoint_listeners(
                identity.runtime_config.endpoints, managed_pid=managed_pid
            )
            window._last_bridge_listener_observations = listeners
            if process_state in {ProcessState.EXITED, ProcessState.REUSED} and all(
                item.state is ListenerState.FREE for item in listeners
            ):
                window._bridge_stop_confirmation.confirm_process_and_ports_stopped()
            else:
                window._bridge_recovery_failure_state = "recovery_failed"
            return False
        window._bridge_recovery_failure_state = None
        window._stop_termination_requested = True
        window._set_runtime_state("recovering")
        window.bottom_status_label.setText(tr("Bridge recovery stopping managed process"))
        self._record_recovery(
            "bridge.recovery.terminate_requested",
            reason="managed_process_unresponsive",
            identity=identity,
            listeners=listeners,
            recovery_state="recovering",
            kill_result="requested",
        )
        return True

    def confirm_bridge_stopped(self) -> None:
        window = self._window
        action = window._bridge_transition_coordinator.pending_action
        identity = window._managed_bridge_identity
        listeners = window._last_bridge_listener_observations
        self._record_recovery(
            "bridge.recovery.relaunch_result",
            reason="stop_confirmed",
            identity=identity,
            listeners=listeners,
            recovery_state="relaunching" if action == "restart" else "stopped",
            port_release=True,
            relaunch_result="requested" if action == "restart" else "not_requested",
        )
        window._bridge_stop_confirmation.complete()
        window._stop_outcome_uncertain = False
        window._bridge_ready = False
        window._app_server_ready = False
        window._health_ok = False
        window._control_token = None
        window._detached_pid = None
        window._detached_process_creation_time_100ns = None
        window._managed_bridge_identity = None
        window._managed_bridge_runtime_config = None
        window._last_bridge_listener_observations = ()
        window._stop_termination_requested = False
        window._bridge_recovery_failure_state = None
        window._detached_launch_started = False
        window._bridge_seen_ready = False
        window._bridge_runtime_observer.reset_loss_count()
        window._launch_in_progress = False
        window._tunnel.set_bridge_ready(False)
        account_auth = getattr(window, "_account_auth_controller", None)
        if account_auth is not None:
            account_auth.on_connection_changed(False)
        window._bridge_transition_coordinator.clear_pending_action()
        if action == "restart":
            resolution = window._codex_resolution
            if resolution is None:
                window._bridge_transition = False
                window._bridge_transition_coordinator.clear_restart_flag()
                window._set_runtime_state("launch_failed")
                window.bottom_status_label.setText(tr("Bridge relaunch failed"))
                return
            window._launch_bridge(resolution.path)
            return
        window._bridge_transition_coordinator.clear_restart_flag()
        window._bridge_transition = False
        window._sync_tunnel_controls()
        window.bridge_status_label.setText(tr("Bridge: disconnected"))
        window.app_server_status_label.setText(tr("App Server: failed"))
        window._set_runtime_state("stopped")
        window.bottom_status_label.setText(tr("Bridge stopped"))

    def _fail_launch_preflight(
        self,
        reason: str,
        error_category: str,
        listeners: tuple[EndpointListenerObservation, ...],
    ) -> None:
        window = self._window
        window._launch_in_progress = False
        window._bridge_transition = False
        window._control_token = None
        window._detached_launch_started = False
        window._detached_pid = None
        window._detached_process_creation_time_100ns = None
        window._managed_bridge_identity = None
        window._managed_bridge_runtime_config = None
        window._bridge_recovery_failure_state = (
            "port_conflict" if reason == "port_not_free" else "recovery_failed"
        )
        state = window._bridge_recovery_failure_state
        window._set_runtime_state(state)
        if reason == "port_not_free":
            window.bottom_status_label.setText(
                tr("Bridge port conflict: {p0}", p0=self._listener_summary(listeners))
            )
        else:
            window.bottom_status_label.setText(tr("Bridge endpoint observation failed"))
        if window._bridge_managed_retry_coordinator.managed_active:
            window._bridge_managed_retry_coordinator.schedule_retry()
        self._record_recovery(
            "bridge.launch.port_conflict",
            reason=(
                "port_not_free"
                if reason == "port_not_free"
                else "port_observation_unknown"
                if reason == "port_observation_unknown"
                else "configuration_unavailable"
            ),
            listeners=listeners,
            recovery_state=state,
            error_category=error_category,
            relaunch_result="blocked",
        )
        window._bridge_transition_coordinator.clear_pending_action()
        window._bridge_transition_coordinator.clear_restart_flag()
        window._update_bridge_controls()
        window._update_start_button()

    def begin_stop_confirmation(self, *, reason: str = "control_shutdown_acknowledged") -> float:
        window = self._window
        timeout = self.stop_confirmation_timeout()
        window._stop_termination_requested = False
        window._bridge_recovery_failure_state = None
        identity = window._managed_bridge_identity
        self._record_recovery(
            "bridge.recovery.stop_waiting",
            reason=reason,
            identity=identity,
            recovery_state="stopping",
            error_category="control_request_failed" if reason == "control_request_failed" else None,
        )
        return timeout

    @staticmethod
    def _listener_summary(listeners: tuple[EndpointListenerObservation, ...]) -> str:
        parts: list[str] = []
        for item in listeners:
            if item.state is ListenerState.FREE:
                continue
            owners = ",".join(str(pid) for pid in item.owner_pids) or "unknown"
            parts.append(f"{item.endpoint.host}:{item.endpoint.port} ({owners})")
        return "; ".join(parts) if parts else tr("unknown endpoint owner")

    @staticmethod
    def _read_launch_identity(process_id: int | None) -> Mapping[str, object] | None:
        if process_id is None or isinstance(process_id, bool):
            return None
        try:
            identity = get_process_identity(process_id, include_image_path=True)
        except (OSError, RuntimeError):
            try:
                identity = get_process_identity(process_id, include_image_path=False)
            except (OSError, RuntimeError):
                return None
        return identity

    @staticmethod
    def _identity_creation_time(identity: Mapping[str, object] | None) -> int | None:
        if identity is None:
            return None
        value = identity.get("creation_time_100ns")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @staticmethod
    def _identity_image_path(identity: Mapping[str, object] | None) -> str | None:
        if identity is None:
            return None
        value = identity.get("image_path")
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _record_recovery(
        event: str,
        *,
        reason: str,
        identity: ManagedBridgeIdentity | None = None,
        runtime_config: BridgeRuntimeConfig | None = None,
        launch_generation: int | None = None,
        listeners: tuple[EndpointListenerObservation, ...] = (),
        recovery_state: str,
        error_category: str | None = None,
        kill_result: str | None = None,
        port_release: bool | None = None,
        relaunch_result: str | None = None,
    ) -> None:
        try:
            record = getattr(get_observer(), "bridge_recovery_observation", None)
            if not callable(record):
                return
            runtime_config = identity.runtime_config if identity is not None else runtime_config
            mcp = next((item for item in listeners if item.endpoint.name == "mcp"), None)
            ui = next((item for item in listeners if item.endpoint.name == "ui"), None)
            record(
                event,
                reason=reason,
                bridge_pid=None if identity is None else identity.pid,
                creation_time_100ns=None if identity is None else identity.creation_time_100ns,
                launch_generation=(
                    identity.generation if identity is not None else launch_generation
                ),
                mcp_host=None if runtime_config is None else runtime_config.endpoints[0].host,
                mcp_port=None if runtime_config is None else runtime_config.endpoints[0].port,
                ui_host=None if runtime_config is None else runtime_config.endpoints[1].host,
                ui_port=None if runtime_config is None else runtime_config.endpoints[1].port,
                mcp_listener_state=None if mcp is None else mcp.state.value,
                ui_listener_state=None if ui is None else ui.state.value,
                mcp_listener_pid=(
                    None if mcp is None or len(mcp.owner_pids) != 1 else mcp.owner_pids[0]
                ),
                ui_listener_pid=(
                    None if ui is None or len(ui.owner_pids) != 1 else ui.owner_pids[0]
                ),
                recovery_state=recovery_state,
                error_category=error_category,
                grace_seconds=(
                    None if runtime_config is None else runtime_config.shutdown_grace_seconds
                ),
                kill_result=kill_result,
                port_release=port_release,
                relaunch_result=relaunch_result,
            )
        except Exception:
            return

    @staticmethod
    def _process_creation_time(process_id: int | None) -> int | None:
        if process_id is None or isinstance(process_id, bool):
            return None
        try:
            identity = get_process_identity(process_id, include_image_path=False)
        except (OSError, RuntimeError):
            return None
        if identity is None:
            return None
        creation_time = identity.get("creation_time_100ns")
        if isinstance(creation_time, bool) or not isinstance(creation_time, int):
            return None
        return creation_time
