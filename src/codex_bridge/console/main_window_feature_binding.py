from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from PySide6.QtWidgets import QMessageBox

from .account_auth_controller import AccountAuthClientPort, AccountAuthController, AccountAuthPorts
from .codex_update_controller import CodexUpdateController, CodexUpdatePorts
from .diagnostics_panel import (
    DiagnosticsPanelController,
    DiagnosticsPanelPorts,
    DiagnosticsTimerPort,
    QtDiagnosticsPanelView,
)
from .notification_controller import NotificationController
from .settings_actions import SettingsActionController
from .settings_view_binding import AccountAuthView, SettingsViewBinding
from .usage_presentation import (
    UsageHistoryWindowPort,
    UsagePresentationController,
    UsagePresentationPorts,
)
from .usage_requests import UsageRequestCoordinator, UsageRequestPorts, UsageTimerPort
from .usage_snapshots import UsageSnapshotPorts, UsageSnapshotStore, UsageSnapshotTimerPort
from .usage_view_binding import UsagePresentationViewBinding
from .workflow_management_v1_adapter import WorkflowManagementV1Adapter

if TYPE_CHECKING:
    from .main_window import MainWindow


def bind_v1_usage_services(window: MainWindow) -> None:
    """Assemble V1 usage services around the existing timers and presentation ports."""
    window._usage_presentation = UsagePresentationController(
        UsagePresentationPorts(
            render=window._render_usage_presentation,
            history_database_path=lambda: window._usage_history_path,
            history_window=lambda: cast(
                UsageHistoryWindowPort | None, window._usage_history_window
            ),
        )
    )
    window._usage_snapshot_store = UsageSnapshotStore(
        UsageSnapshotPorts(
            snapshot_timer=lambda: cast(UsageSnapshotTimerPort, window.turn_usage_snapshot_timer),
            is_closing=lambda: window._closing,
            usage_ready=lambda: window._usage_ready,
            request_in_flight=lambda: window._usage_request_in_flight,
            initial_request_pending=lambda: window.usage_initial_timer.isActive(),
            retry_pending=lambda: window.usage_retry_timer.isActive(),
            start_usage_request=window._start_usage_request,
            selected_thread_id=lambda: window._selected_thread_id,
            has_timeline_entry_for_turns=lambda turn_ids: any(
                entry.turn_id in turn_ids for entry in window._timeline_entries
            ),
            render_timeline=window._render_timeline,
        )
    )
    window._usage_requests = UsageRequestCoordinator(
        UsageRequestPorts(
            client=window._client,
            is_closing=lambda: window._closing,
            usage_ready=lambda: window._usage_ready,
            initial_timer=lambda: cast(UsageTimerPort, window.usage_initial_timer),
            retry_timer=lambda: cast(UsageTimerPort, window.usage_retry_timer),
            poll_timer=lambda: cast(UsageTimerPort, window.usage_poll_timer),
            snapshot_timer=lambda: cast(UsageTimerPort, window.turn_usage_snapshot_timer),
            snapshot=window._usage_snapshot_store,
            apply_usage=window._apply_usage,
            apply_failure=window._apply_usage_failure,
            record_usage_history=window._record_usage_history,
        )
    )


def bind_v1_usage_view(window: MainWindow) -> None:
    window._usage_view_binding = UsagePresentationViewBinding(
        window.usage_status_label,
        window.usage_detail_label,
        lambda: getattr(getattr(window, "_appearance_controller", None), "theme", None),
    )


def bind_v1_settings_features(
    window: MainWindow,
    *,
    create_message_dialog: Callable[[], QMessageBox],
) -> None:
    window._settings_controller = SettingsActionController(window._settings_action_state)
    window._settings_view_binding = SettingsViewBinding(
        window,
        window.settings_menu,
        window._appearance_settings,
        window._appearance_menu,
        window._ui_version,
        window._settings_controller,
        window.config_status_label,
        window.bottom_status_label,
        AccountAuthView(
            window.status_dialog,
            window.account_auth_status_label,
            window.account_auth_refresh_button,
            window.account_auth_login_button,
            window.account_auth_device_button,
            window.account_auth_cancel_button,
        ),
        can_display_control_token=lambda: window._can_display_control_token(),
        control_token=lambda: window._control_token,
        request_restart=lambda arguments: window._runtime_binding.request_restart(arguments),
        allowed_roots_client=window._client,
    )
    window._account_auth_controller = AccountAuthController(
        AccountAuthPorts(
            client=cast(AccountAuthClientPort, window._client),
            parent=window,
            can_control=window._can_display_control_token,
            control_token=lambda: window._control_token,
            status_active=window.status_dialog.isVisible,
            request_usage=lambda force: window._request_usage(force=force),
            render_status=window._settings_view_binding.render_account_auth,
            create_message_dialog=create_message_dialog,
        )
    )
    window._settings_view_binding.bind_account_auth_controller(window._account_auth_controller)
    window._install_settings_menu()
    window._notification_controller = NotificationController(
        window._appearance_settings,
        show_message=window._show_notification,
        is_window_active=window.isActiveWindow,
        activate_console=window._show_console,
        play_sound=window._play_notification_sound,
    )


def bind_v1_diagnostics_panel(window: MainWindow) -> None:
    window._diagnostics_panel = DiagnosticsPanelController(
        DiagnosticsPanelPorts(
            reader=window._diagnostics_reader,
            timer=lambda: cast(DiagnosticsTimerPort, window.diagnostics_timer),
            view=QtDiagnosticsPanelView(
                window.diagnostics_pane,
                window.diagnostics_toggle_button,
                window.diagnostics_text,
                warning_foreground=lambda: window.palette().color(window.foregroundRole()),
            ),
            is_closing=lambda: window._closing,
        )
    )


def bind_v1_workflow_and_update(window: MainWindow) -> None:
    window._workflow_management_controller = WorkflowManagementV1Adapter(
        window,
        window._client,
        window._config.allowed_roots,
    )
    window._codex_update_controller = CodexUpdateController(
        CodexUpdatePorts(
            probe=window._codex_update_probe,
            is_closing=lambda: window._closing,
            is_ready=lambda: window._usage_ready,
            resolution=lambda: window._codex_resolution,
            auto_timer=lambda: window.codex_update_auto_timer,
            render=window._render_codex_update_presentation,
            confirm_install=window._confirm_codex_update_install,
        )
    )
