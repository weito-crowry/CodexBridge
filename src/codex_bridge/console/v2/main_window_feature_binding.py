from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QWidget

from ..account_auth_controller import AccountAuthClientPort, AccountAuthController, AccountAuthPorts
from ..account_auth_widget import AccountAuthDialog
from ..common.runtime import RuntimeExitCallbacks, RuntimeViewCallbacks
from ..settings_actions import SettingsActionController, SettingsActionState
from ..settings_view_binding import AccountAuthView, SettingsViewBinding
from ..tray_controller import TrayController, TrayControllerPorts
from .runtime_feature import V2RuntimeFeature

if TYPE_CHECKING:
    from .main_window import MainWindow


def install_v2_settings_menu(
    window: MainWindow,
    *,
    runtime_feature_factory: type[V2RuntimeFeature] = V2RuntimeFeature,
) -> None:
    window._runtime_feature = runtime_feature_factory(
        parent=window,
        config=window._config,
        runtime=window._runtime_controller,
        status_button=window._connection_status_label,
        request_health=window._request_health,
        synchronize_bridge_generation=window._selection_read_binding.synchronize_bridge_generation,
        set_bottom_status=window._runtime_controller._set_bottom_status,
    )
    window._runtime_feature.install_settings_menu(
        settings=window._appearance_settings,
        appearance_menu=window._appearance_menu,
        settings_button=window._settings_button,
        current_version=window._ui_version,
        ask_restart=lambda: window._confirm_ui_version_restart(),
        request_restart=window._request_ui_version_restart,
        show_save_error=window._show_ui_version_save_error,
        begin_exit=window._runtime_controller._begin_exit,
        open_account=window._settings_view_binding.show_status,
        open_usage=window._open_usage_history_window,
        open_diagnostics=lambda: window._diagnostics_feature.open(),
        open_codex_update=lambda: window._codex_update_feature.open(),
        populate_settings_menu=window._settings_view_binding.populate_v2_settings_menu,
        refresh_all=window._shell.refresh_requested.emit,
    )
    window.screen_version_menu = window._runtime_feature.screen_version_menu
    window._settings_menu = window._runtime_feature.settings_menu
    window._settings_detail_menu = window._runtime_feature.settings_detail_menu


def bind_v2_account_settings(
    window: MainWindow,
    *,
    settings_controller_factory: type[SettingsActionController] = SettingsActionController,
    account_dialog_factory: type[AccountAuthDialog] = AccountAuthDialog,
    auth_controller_factory: type[AccountAuthController] = AccountAuthController,
    message_dialog_factory: Callable[[], Any],
) -> None:
    window._settings_action_state = SettingsActionState(
        active_config=window._config,
        explicit_overrides=dict(window._config.explicit_overrides),
    )
    window._settings_controller = settings_controller_factory(window._settings_action_state)
    dialog = account_dialog_factory(window)
    panel = dialog.panel
    window.account_auth_dialog = dialog
    window.account_auth_panel = panel
    window._account_auth_panel = panel
    window._account_auth_view = AccountAuthView(
        dialog,
        panel.status_label,
        panel.refresh_button,
        panel.login_button,
        panel.device_button,
        panel.cancel_button,
    )
    window.account_auth_view = window._account_auth_view
    window._settings_view_binding = SettingsViewBinding(
        window,
        None,
        window._appearance_settings,
        window._appearance_menu,
        window._ui_version,
        window._settings_controller,
        window._bottom_status_label,
        window._bottom_status_label,
        window._account_auth_view,
        can_display_control_token=window._can_display_control_token,
        control_token=lambda: window._runtime_controller._control_token,
        request_restart=lambda arguments: window._runtime_binding.request_restart(arguments),
        control_token_identity=window._account_auth_token_identity,
        allowed_roots_client=window._client,
    )
    window._account_auth_controller = auth_controller_factory(
        AccountAuthPorts(
            client=cast(AccountAuthClientPort, window._client),
            parent=window,
            can_control=window._can_display_control_token,
            control_token=lambda: window._runtime_controller._control_token,
            status_active=dialog.isVisible,
            request_usage=lambda force: window._request_usage(force=force),
            render_status=window._settings_view_binding.render_account_auth,
            create_message_dialog=message_dialog_factory,
        )
    )
    window._settings_view_binding.bind_account_auth_controller(window._account_auth_controller)


def build_v2_tray(
    window: MainWindow,
    tray_factory: Callable[[QWidget], Any] | None,
    *,
    create_tray_icon: Callable[[QIcon, QWidget], Any],
) -> None:
    icon = window.windowIcon()
    window._tray_controller = TrayController(
        TrayControllerPorts(
            parent=window,
            state=window._tray_state,
            tray_available=window._tray_available,
            window_icon=icon,
            tray_factory=tray_factory or (lambda owner: create_tray_icon(icon, owner)),
            is_closing=lambda: window._runtime_controller._closing,
            begin_exit=window._runtime_controller._begin_exit,
            action_callbacks=window._runtime_feature.tray_action_callbacks(),
            before_hide=window._hide_auxiliary_windows_for_tray,
            keep_visible_on_cancelled_exit=True,
            message_clicked=window._handle_notification_message_clicked,
            restart_console=window._runtime_controller.request_console_restart,
        )
    )
    window._tray_controller.build()
    window._runtime_feature.bind_tray_actions(window._tray_state.actions)


def connect_v2_runtime(window: MainWindow) -> None:
    window._client.json_succeeded.connect(window._apply_api_result)
    window._client.json_failed.connect(window._apply_api_error)
    window._client.control_succeeded.connect(window._apply_control_success)
    window._client.control_failed.connect(window._apply_control_failure)
    window._runtime_feature.connect_runtime_signals()


def bind_v2_runtime_view(
    window: MainWindow,
    *,
    ignore_callback: Callable[..., None],
) -> None:
    window._runtime_controller.bind_view(
        RuntimeViewCallbacks(
            present_snapshot=window._present_runtime_snapshot,
            runtime_state_changed=ignore_callback,
            notify_workflow_readiness=window._workflow_feature.notify_readiness_changed,
            sync_composer_ownership=window._composer_controller.sync_bridge_ownership,
            sync_approval_controls=window._sync_approval_controls,
            begin_usage_sequence=window._usage_feature.begin_sequence,
            invalidate_usage_sequence=window._usage_feature.invalidate_sequence,
            auth_connection_changed=window._on_auth_connection_changed,
            schedule_codex_update_auto_check=window._codex_update_feature.schedule_auto_check,
            apply_codex_resolution=window._apply_codex_resolution,
            apply_codex_probe_failure=window._codex_update_feature.apply_probe_failure,
            set_bottom_status=window._bottom_status_label.setText,
            set_bridge_status=ignore_callback,
            set_app_server_status=ignore_callback,
            set_codex_status=ignore_callback,
            apply_launch_health=window._runtime_controller._apply_launch_health,
            apply_launch_status=window._runtime_controller._apply_launch_status,
            sync_empty_state=ignore_callback,
            request_health=window._request_health,
            refresh_auth_controls=window._refresh_auth_controls,
        )
    )


def bind_v2_runtime_exit(window: MainWindow) -> None:
    window._runtime_controller.bind_exit_callbacks(
        RuntimeExitCallbacks(
            close_auth=window._close_auth,
            notify_workflow_readiness=window._workflow_feature.notify_readiness_changed,
            shutdown_workflows=window._workflow_feature.shutdown,
            stop_external_thread_monitor=window._stop_external_monitor,
            abort_codex_update_probe=window._codex_update_feature.abort,
            invalidate_usage_sequence=window._usage_feature.invalidate_sequence,
            disable_composer_controls=window._disable_composer_controls,
            reset_history_requests=window._reset_selected_requests_for_exit,
            cleanup_view_resources=window._cleanup_view_resources,
            show_restart_failure=window._show_restart_failure,
            show_console_restart_failure=window._show_console_restart_failure,
            quit_application=window._quit_application,
            prepare_exit=window._workflow_feature.confirm_exit,
        )
    )


def on_v2_auth_connection_changed(window: MainWindow, connected: bool) -> None:
    window._usage_feature.synchronize_identity()
    connected = connected and not window._runtime_controller._closing
    window._account_auth_controller.on_connection_changed(
        connected,
        connection_identity=window._account_auth_token_identity(),
    )


def refresh_v2_auth_controls(window: MainWindow) -> None:
    window._usage_feature.synchronize_identity()
    window._on_auth_connection_changed(
        window._runtime_controller._bridge_ready and window._runtime_controller._app_server_ready
    )
    window._account_auth_controller.refresh_controls()
    window._settings_view_binding.refresh_auth_controls()


def close_v2_auth(window: MainWindow) -> None:
    window._account_auth_controller.close()
    window._settings_view_binding.close_for_exit()
