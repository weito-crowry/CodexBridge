from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from ..observability import get_observer
from ..tunnel_profile import TunnelProfileError
from .i18n import tr
from .tunnel_profile_job import TunnelProfileJob

if TYPE_CHECKING:
    from .common.runtime import RuntimeController

_BRIDGE_LOSS_THRESHOLD = 2

_SAFE_TUNNEL_PROFILE_ERRORS = frozenset(
    {
        "Tunnel MCP extra_headers must be a mapping of safe strings",
        "Tunnel MCP extra_headers must map valid HTTP header names to safe strings",
        "Tunnel MCP credential headers must use env: or file: references",
        "Tunnel profile mapping keys must be strings",
        "Tunnel profile contains an unsupported value type",
        "Tunnel secret fields must use env: or file: references",
        "Tunnel profile YAML is empty or invalid",
        "Tunnel profile must use config_version 1",
        "Tunnel profile must provide an API key reference",
        "Tunnel profile mapping cannot be rendered",
        "Tunnel profile must be a mapping or rendered YAML string",
        "Tunnel profile exceeds the maximum supported size",
        "Tunnel profile name is invalid",
        "Tunnel client executable is required",
        "Tunnel client could not validate the staged profile",
        "Tunnel client rejected the staged profile",
        "Tunnel profile could not be atomically installed",
        "Tunnel profile could not be written",
    }
)


def _safe_tunnel_profile_error(error: TunnelProfileError) -> str:
    message = str(error)
    if message in _SAFE_TUNNEL_PROFILE_ERRORS:
        return tr(message)
    prefix = "Tunnel client rejected the staged profile (exit code "
    if message.startswith(prefix) and message.endswith(")"):
        exit_code = message[len(prefix) : -1]
        if exit_code.isdecimal():
            return tr("Tunnel client rejected the staged profile (exit code {p0})", p0=exit_code)
    return tr("Managed Tunnel profile generation or doctor validation failed")


class TunnelProfileInstallGate:
    def __init__(self, generation: int) -> None:
        self._generation = generation
        self._lock = threading.Lock()
        self._closed = False

    def advance_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def install_if_current(self, generation: int, staged_path: Path, target_path: Path) -> bool:
        with self._lock:
            if self._closed or generation != self._generation:
                return False
            os.replace(staged_path, target_path)
            return True


def advance_bridge_generation(window: RuntimeController) -> None:
    window._bridge_generation = window._bridge_runtime_observer.advance_generation()
    if window._managed_tunnel_profile is None:
        return
    window._managed_tunnel_profile_attempted_generation = None
    window._tunnel_profile_status = "not_run"
    window._tunnel_profile_skip_reason = tr("Waiting for Bridge and App Server readiness")
    if window._tunnel_resolution_status == "passed":
        window._tunnel_resolution_error = None
    window._update_tunnel_client_status()


def set_tunnel_bridge_ready(window: RuntimeController, ready: bool) -> None:
    if not ready:
        window._tunnel.set_bridge_ready(False)
        return

    profile_request = window._managed_tunnel_profile
    if profile_request is None:
        window._tunnel.set_bridge_ready(True)
        return

    if window._managed_tunnel_profile_attempted_generation != window._bridge_generation:
        window._managed_tunnel_profile_attempted_generation = window._bridge_generation
        window._tunnel_profile_status = "running"
        window._tunnel_profile_skip_reason = ""
        if window._tunnel_resolution_status == "passed":
            window._tunnel_resolution_error = None
        window._update_tunnel_client_status()
        profile_settings, profile_dir, profile_name, executable, generate_profile = profile_request
        generation = window._bridge_generation
        install_gate = window._bridge_runtime_observer

        def install_if_current(staged: Path, target: Path) -> bool:
            return install_gate.install_profile_if_current(generation, staged, target)

        def generate() -> object:
            return generate_profile(
                profile_settings,
                profile_dir=profile_dir,
                profile_name=profile_name,
                client_executable=executable,
                install_if_current=install_if_current,
            )

        def completed(error: TunnelProfileError | None) -> None:
            if window._closing or generation != window._bridge_generation:
                return
            window._tunnel_profile_status = "failed" if error is not None else "passed"
            window._tunnel_profile_skip_reason = ""
            if error is not None:
                window._tunnel_resolution_error = _safe_tunnel_profile_error(error)
            window._update_tunnel_client_status()
            ready = (
                window._health_ok
                and window._bridge_ready
                and window._app_server_ready
                and not window._bridge_transition
                and not window._bridge_stop_confirmation.active
            )
            window._tunnel.set_bridge_ready(ready and error is None)

        TunnelProfileJob(generate, completed, parent=window).start()

    window._tunnel.set_bridge_ready(window._tunnel_profile_status == "passed")


class BridgeRuntimeObserver:
    def __init__(self, window: RuntimeController) -> None:
        self._window = window
        self._bridge_loss_count = 0
        self._bridge_loss_reason = "bridge_unavailable"
        self._profile_install_gate = TunnelProfileInstallGate(window._bridge_generation)

    def advance_generation(self) -> int:
        return self._profile_install_gate.advance_generation()

    def close(self) -> None:
        self._profile_install_gate.close()

    def install_profile_if_current(
        self, generation: int, staged_path: Path, target_path: Path
    ) -> bool:
        return self._profile_install_gate.install_if_current(generation, staged_path, target_path)

    @property
    def loss_count(self) -> int:
        return self._bridge_loss_count

    def reset_loss_count(self) -> None:
        self._bridge_loss_count = 0

    def _log_status_event(
        self,
        event: str,
        *,
        reason: str,
        consecutive_failures: int,
    ) -> None:
        window = self._window
        get_observer().bridge_status_observation(
            event,
            reason=reason,
            consecutive_failures=consecutive_failures,
            health_ok=bool(window._health_ok),
            bridge_ready=bool(window._bridge_ready),
            app_server_ready=bool(window._app_server_ready),
            managed=bool(window._detached_launch_started),
            bridge_pid=(
                getattr(window, "_detached_pid", None) if window._detached_launch_started else None
            ),
        )

    def record_launch_observation(
        self,
        event: str,
        *,
        reason: str,
        launch_generation: int,
    ) -> None:
        window = self._window
        get_observer().bridge_launch_observation(
            event,
            reason=reason,
            launch_generation=launch_generation,
            bridge_pid=(
                getattr(window, "_detached_pid", None) if window._detached_launch_started else None
            ),
        )

    def apply_runtime_observation(self) -> None:
        window = self._window
        ready = window._health_ok and window._bridge_ready and window._app_server_ready
        if window._bridge_transition or window._bridge_stop_confirmation.active:
            set_tunnel_bridge_ready(window, False)
            return
        if window._stop_outcome_uncertain:
            fresh_observations = window._health_observed and window._status_observed
            transition_coordinator = getattr(window, "_bridge_transition_coordinator", None)
            shutdown_acknowledged = bool(
                getattr(transition_coordinator, "shutdown_acknowledged", False)
            )
            lifecycle_state = getattr(window, "_bridge_lifecycle_state", None)
            lifecycle_stopping = lifecycle_state in {"stopping", "failed", "stopped"}
            if (
                fresh_observations
                and ready
                and not shutdown_acknowledged
                and lifecycle_state in {None, "ready"}
            ):
                window._stop_outcome_uncertain = False
                window._bridge_transition_coordinator.clear_pending_action()
            elif fresh_observations and (
                shutdown_acknowledged
                or lifecycle_stopping
                or (
                    not window._health_ok
                    and not window._bridge_ready
                    and not window._app_server_ready
                )
            ):
                # Readiness and HTTP reachability are separate. Keep an acknowledged stop pending
                # and use process/listener evidence even if an HTTP endpoint still answers.
                set_tunnel_bridge_ready(window, False)
                controller = getattr(window, "_bridge_lifecycle_controller", None)
                poll_managed_stop = getattr(controller, "poll_managed_stop", None)
                if callable(poll_managed_stop):
                    poll_managed_stop(False)
                return
            else:
                set_tunnel_bridge_ready(window, False)
                return
        set_tunnel_bridge_ready(window, ready)
        if ready:
            window._bridge_recovery_failure_state = None
            window._bridge_managed_retry_coordinator.reset_after_ready()
            window._bridge_seen_ready = True
            if window._detached_launch_started:
                window._launch_in_progress = False
                window.readiness_timer.stop()
                window._set_runtime_state(
                    "console_started", label=tr("Runtime: started by Console")
                )
                window._restore_restarted_tunnel()
            else:
                window._set_runtime_state("external")
            return
        if getattr(window, "_bridge_recovery_failure_state", None) in {
            "port_conflict",
            "recovery_failed",
            "stop_timed_out",
        }:
            set_tunnel_bridge_ready(window, False)
            return
        if window._detached_launch_started:
            if not window._launch_in_progress and window._runtime_state != "launch_timed_out":
                window._set_runtime_state(
                    "console_started_unreachable",
                    label=tr("Runtime: started by Console (not reachable)"),
                )
        elif window._bridge_seen_ready:
            window._set_runtime_state(
                "external_unreachable",
                label=tr("Runtime: external (not reachable)"),
            )
        else:
            window._set_runtime_state("unavailable")
        window._maybe_auto_start_bridge()

    def record_bridge_status_observation(
        self,
        available: bool,
        *,
        reason: str = "bridge_unavailable",
    ) -> None:
        if available:
            if self._bridge_loss_count:
                self._log_status_event(
                    "bridge.status.recovered",
                    reason="status_recovered",
                    consecutive_failures=self._bridge_loss_count,
                )
            self.reset_loss_count()
            self._bridge_loss_reason = "bridge_unavailable"
            return
        self._bridge_loss_count += 1
        self._bridge_loss_reason = reason
        if self._bridge_loss_count == 1:
            self._log_status_event(
                "bridge.status.unavailable",
                reason=reason,
                consecutive_failures=self._bridge_loss_count,
            )
        elif self._bridge_loss_count == _BRIDGE_LOSS_THRESHOLD:
            self._log_status_event(
                "bridge.status.threshold_reached",
                reason=reason,
                consecutive_failures=self._bridge_loss_count,
            )
        window = self._window
        if (
            self._bridge_loss_count < _BRIDGE_LOSS_THRESHOLD
            or window._closing
            or window._bridge_transition
            or window._launch_in_progress
        ):
            return
        self.recover_bridge_after_loss()

    def recover_bridge_after_loss(self) -> None:
        window = self._window
        self._bridge_loss_count = _BRIDGE_LOSS_THRESHOLD
        if window._closing or window._bridge_transition or window._launch_in_progress:
            return
        if window._stop_outcome_uncertain:
            controller = getattr(window, "_bridge_lifecycle_controller", None)
            poll_managed_stop = getattr(controller, "poll_managed_stop", None)
            if callable(poll_managed_stop):
                poll_managed_stop(False)
            return
        if getattr(window, "_bridge_recovery_failure_state", None) in {
            "port_conflict",
            "recovery_failed",
            "stop_timed_out",
        }:
            return
        if window._detached_launch_started and window._control_token is not None:
            window._bridge_managed_retry_coordinator.activate()
            self._log_status_event(
                "bridge.restart.requested",
                reason=self._bridge_loss_reason,
                consecutive_failures=self._bridge_loss_count,
            )
            window._begin_bridge_transition(
                "restart", tunnel_running=window._tunnel_owned_running()
            )
            return
        if window._bridge_seen_ready:
            advance_bridge_generation(window)
        window._bridge_seen_ready = False
        window._runtime_state = "unavailable"
        window._update_start_button()
        window._maybe_auto_start_bridge()
