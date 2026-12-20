from __future__ import annotations

from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Literal

from .common.runtime import RuntimeExitCallbacks, RuntimeViewCallbacks
from .common.runtime_binding import bind_runtime_services
from .runtime_ui import RuntimeUiPresenter
from .tray_controller import TrayController, TrayControllerPorts

if TYPE_CHECKING:
    from .main_window import MainWindow


def bind_v1_runtime_services(
    window: MainWindow,
    *,
    generate_control_token: Callable[[], str],
    clock: Callable[[], float] = monotonic,
) -> None:
    window._runtime_binding = bind_runtime_services(
        window._runtime_controller,
        sync_codex_update_controls=window._sync_codex_update_controls,
        generate_control_token=generate_control_token,
        clock=clock,
    )


def bind_v1_tray_and_runtime_view(window: MainWindow) -> None:
    window._tray_controller = TrayController(
        TrayControllerPorts(
            parent=window,
            state=window._tray_state,
            tray_available=window._tray_available,
            window_icon=window._window_icon,
            tray_factory=window._tray_factory,
            is_closing=lambda: window._closing,
            begin_exit=window._begin_exit,
            action_callbacks=(
                ("Start Bridge", window._start_bridge),
                ("Stop Bridge", window._stop_bridge),
                ("Restart Bridge", window._restart_bridge),
                ("Start Tunnel", window._start_tunnel),
                ("Stop Tunnel", window._stop_tunnel),
                ("Restart Tunnel", window._restart_tunnel),
            ),
            message_clicked=window._on_tray_message_clicked,
            restart_console=window._runtime_controller.request_console_restart,
        )
    )
    window._build_tray()
    window._runtime_ui = RuntimeUiPresenter(window)
    window._runtime_controller.bind_view(
        RuntimeViewCallbacks(
            present_snapshot=window._runtime_ui.apply_runtime_snapshot,
            runtime_state_changed=window._present_runtime_state,
            notify_workflow_readiness=window._notify_workflow_readiness,
            sync_composer_ownership=window._composer_controller.sync_bridge_ownership,
            sync_approval_controls=window._sync_approval_controls,
            begin_usage_sequence=window._begin_usage_sequence,
            invalidate_usage_sequence=window._invalidate_usage_sequence,
            auth_connection_changed=window._account_auth_controller.on_connection_changed,
            schedule_codex_update_auto_check=window._schedule_codex_update_auto_check,
            apply_codex_resolution=window._present_codex_resolution,
            apply_codex_probe_failure=window._apply_codex_probe_error,
            set_bottom_status=window.bottom_status_label.setText,
            set_bridge_status=window.bridge_status_label.setText,
            set_app_server_status=window.app_server_status_label.setText,
            set_codex_status=window._present_codex_status,
            apply_launch_health=window._apply_launch_health,
            apply_launch_status=window._apply_launch_status,
            sync_empty_state=window._sync_empty_state,
            request_health=window._request_health,
            refresh_auth_controls=window._account_auth_controller.refresh_controls,
        )
    )
    window._runtime_controller.bind_exit_callbacks(
        RuntimeExitCallbacks(
            close_auth=window._account_auth_controller.close,
            notify_workflow_readiness=window._notify_workflow_readiness,
            shutdown_workflows=window._workflow_management_controller.shutdown,
            stop_external_thread_monitor=window._stop_external_thread_monitor,
            abort_codex_update_probe=window._abort_codex_update_probe,
            invalidate_usage_sequence=window._invalidate_usage_sequence,
            disable_composer_controls=lambda: window._composer_controller.set_control_available(
                False
            ),
            reset_history_requests=window._history_requests.reset,
            cleanup_view_resources=window._cleanup_view_resources,
            show_restart_failure=window._show_restart_failure,
            show_console_restart_failure=window._show_console_restart_failure,
            quit_application=window._quit_application,
        )
    )


def sync_overall_status(window: MainWindow) -> None:
    window._runtime_controller._sync_overall_status()


def update_start_button(window: MainWindow) -> None:
    window._runtime_controller._update_start_button()


def update_lifecycle_controls(window: MainWindow) -> None:
    window._runtime_ui._update_lifecycle_controls()


def can_start_bridge(window: MainWindow) -> bool:
    return window._bridge_lifecycle_controller.can_start_bridge()


def maybe_auto_start_bridge(window: MainWindow) -> None:
    window._bridge_managed_retry_coordinator.maybe_auto_start_bridge()


def retry_now(window: MainWindow) -> None:
    window._codex_probe_controller.retry_now(window._bridge_lifecycle_controller.retry_now)


def restart_codexbridge(window: MainWindow) -> None:
    window._restart_bridge()


def schedule_managed_bridge_retry(window: MainWindow) -> None:
    window._bridge_managed_retry_coordinator.schedule_retry()


def on_bridge_start_retry_timeout(window: MainWindow) -> None:
    window._bridge_managed_retry_coordinator.on_retry_timeout()


def start_bridge(window: MainWindow, *, managed: bool = False) -> None:
    window._bridge_lifecycle_controller.start_bridge(managed=managed)


def launch_bridge(window: MainWindow, codex_executable: str) -> None:
    window._bridge_lifecycle_controller.launch_bridge(codex_executable)


def request_launch_readiness(window: MainWindow) -> None:
    window._bridge_readiness.request()


def on_readiness_tick(window: MainWindow) -> None:
    window._runtime_controller._on_readiness_tick()


def apply_launch_health(window: MainWindow, payload: object) -> None:
    window._runtime_controller._apply_launch_health(payload)


def apply_launch_status(window: MainWindow, payload: object) -> None:
    window._runtime_controller._apply_launch_status(payload)


def on_launch_readiness_timeout(window: MainWindow) -> None:
    window._runtime_controller._on_launch_readiness_timeout()


def finish_launch_if_ready(window: MainWindow) -> None:
    window._runtime_controller._finish_launch_if_ready()


def restore_restarted_tunnel(window: MainWindow) -> None:
    if window._bridge_transition_coordinator.consume_restart_tunnel_flag():
        window._tunnel.start()


def bridge_control_allowed(window: MainWindow) -> bool:
    return window._bridge_lifecycle_controller.bridge_control_allowed()


def tunnel_owned_running(window: MainWindow) -> bool:
    return window._bridge_lifecycle_controller.tunnel_owned_running()


def stop_bridge(window: MainWindow) -> None:
    if not bridge_control_allowed(window):
        return
    begin_bridge_transition(window, "stop", tunnel_running=tunnel_owned_running(window))


def restart_bridge(window: MainWindow) -> None:
    if not bridge_control_allowed(window):
        return
    begin_bridge_transition(window, "restart", tunnel_running=tunnel_owned_running(window))


def begin_bridge_transition(
    window: MainWindow,
    action: Literal["stop", "restart"],
    *,
    tunnel_running: bool,
) -> None:
    window._bridge_transition_coordinator.begin_transition(action, tunnel_running=tunnel_running)


def on_bridge_transition_started(window: MainWindow, action: str) -> None:
    window._runtime_controller._on_bridge_transition_started(action)


def on_tunnel_stopped_for_bridge(window: MainWindow) -> None:
    window._bridge_transition_coordinator.on_tunnel_stopped()


def request_bridge_shutdown(window: MainWindow, *, allow_closing: bool = False) -> None:
    window._bridge_transition_coordinator.request_shutdown(allow_closing=allow_closing)


def maybe_finish_stop_confirmation(window: MainWindow) -> None:
    window._runtime_controller._maybe_finish_stop_confirmation()


def begin_stop_confirmation(
    window: MainWindow,
    *,
    reason: str = "control_shutdown_acknowledged",
) -> None:
    window._runtime_controller._begin_stop_confirmation(reason=reason)


def on_stop_confirmation_tick(window: MainWindow) -> None:
    window._runtime_controller._on_stop_confirmation_tick()


def on_stop_confirmation_confirmed(window: MainWindow) -> None:
    window._runtime_controller._on_stop_confirmation_confirmed()


def on_stop_confirmation_timed_out(window: MainWindow) -> None:
    window._runtime_controller._on_stop_confirmation_timed_out()


def confirm_bridge_stopped(window: MainWindow) -> None:
    window._runtime_controller._confirm_bridge_stopped()


def apply_runtime_observation(window: MainWindow) -> None:
    window._bridge_runtime_observer.apply_runtime_observation()
    window._notify_workflow_readiness()


def record_bridge_status_observation(
    window: MainWindow,
    available: bool,
    *,
    reason: str = "bridge_unavailable",
) -> None:
    window._bridge_runtime_observer.record_bridge_status_observation(
        available,
        reason=reason,
    )


def recover_bridge_after_loss(window: MainWindow) -> None:
    window._bridge_runtime_observer.recover_bridge_after_loss()


def update_bridge_controls(window: MainWindow) -> None:
    window._runtime_controller._update_bridge_controls()


def sync_bridge_controls(window: MainWindow) -> None:
    window._runtime_controller._update_start_button()
    window._runtime_controller._update_bridge_controls()


def sync_tunnel_controls(window: MainWindow) -> None:
    window._runtime_controller._sync_tunnel_controls()


def start_tunnel(window: MainWindow) -> None:
    window._tunnel.start()


def stop_tunnel(window: MainWindow) -> None:
    window._tunnel.stop()


def restart_tunnel(window: MainWindow) -> None:
    window._tunnel.restart()


def sync_empty_state(window: MainWindow) -> None:
    window._runtime_ui._sync_empty_state()


def set_unavailable_state(window: MainWindow) -> None:
    window._bridge_ready = False
    sync_overall_status(window)
    sync_empty_state(window)
