from __future__ import annotations

import os
import sys
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    from PySide6.QtCore import QTimer

from PySide6.QtCore import QProcess, QSettings, QTimer, QUrl
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QFont,
    QIcon,
    QPalette,
)
from PySide6.QtGui import (
    QDesktopServices as QDesktopServices,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDialog,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStyle,
    QSystemTrayIcon,
    QWidget,
)
from PySide6.QtWidgets import QMessageBox as QMessageBox

from .account_auth_controller import (
    AccountAuthClientPort,
    AccountAuthController,
    AccountAuthPorts,
    AccountAuthPresentation,
)
from .api_client import ApiClient
from .api_error_presentation import format_api_error
from .api_result_dispatcher import ApiResultDispatcher
from .appearance import AppearanceController, install_appearance
from .bridge_lifecycle_actions import BridgeLifecycleController
from .bridge_managed_retry import BridgeManagedRetryCoordinator
from .bridge_process_recovery import (
    BridgeRuntimeConfig,
    EndpointListenerObservation,
    ManagedBridgeIdentity,
)
from .bridge_readiness import BridgeReadinessCoordinator
from .bridge_runtime_observer import BridgeRuntimeObserver
from .bridge_stop_confirmation import BridgeStopConfirmationCoordinator
from .bridge_transition import BridgeTransitionCoordinator
from .bulk_thread_naming import BulkThreadNamingController, BulkThreadNamingPorts
from .codex_links import open_codex_uri
from .codex_probe_controller import CodexProbeController
from .codex_resolver import (
    CodexResolution,
    CodexVersionProbe,
)
from .codex_update_controller import (
    CodexUpdateController,
    CodexUpdatePorts,
    CodexUpdatePresentation,
)
from .codex_updates import CodexUpdateInfo, CodexUpdateProbe
from .common.activity_state import ActivityState
from .common.approval_binding import ApprovalControlBinding
from .common.approval_controller import ApprovalContext, ApprovalController
from .common.runtime import (
    RuntimeController,
    RuntimeControllerAlias,
    RuntimeExitCallbacks,
    RuntimeSessionAlias,
    RuntimeTimerAlias,
    RuntimeViewCallbacks,
)
from .common.runtime_binding import RuntimeBinding, bind_runtime_services
from .common.thread_list_activity import (
    ThreadListActivityCoordinator,
    ThreadListProjection,
)
from .common.thread_session import ThreadSession
from .common.ui_version import UIVersion, install_ui_version_menu
from .composer_adapter import create_composer_view_adapter
from .config import ConsoleConfig
from .configuration_error_presentation import format_configuration_error
from .control_token_dialog import ControlTokenDialog
from .diagnostics import DiagnosticsReader
from .diagnostics_panel import (
    DiagnosticsPanelController,
    DiagnosticsPanelPorts,
    DiagnosticsTimerPort,
    QtDiagnosticsPanelView,
)
from .external_running_threads import ExternalThreadMonitor
from .history_requests import (
    HistoryRequestContext,
    HistoryRequestCoordinator,
)
from .history_results import SelectionResultController
from .history_stream import (
    HistoryStreamContext,
    HistoryStreamCoordinator,
)
from .history_timeline import HistoryTimelineState
from .i18n import initialize_language, install_language_menu, tr
from .main_window_control_events import (
    apply_control_failure,
    apply_control_success,
    connect_client,
    connect_runtime,
    resolve_approval,
)
from .main_window_layout import build_main_window_ui
from .notification_controller import NotificationController, NotificationSettingsDialog
from .project_folder_actions import (
    ProjectFolderActionsController,
    ProjectFolderActionsPorts,
)
from .project_names import read_local_project_names
from .runtime_ui import _RUNTIME_LABELS, RuntimeUiPresenter
from .selection_read_binding import SelectionReadBinding
from .settings_actions import SettingsActionController, SettingsActionState
from .thread_interactions import ThreadInteractionController
from .thread_state_observations import (
    classify_activity_thread_status as classify_activity_thread_status,
)
from .thread_state_observations import (
    observe_runtime_thread_status as _runtime_thread_status_observation,
)
from .timer_bootstrap import build_console_timers
from .tray_controller import TrayController, TrayControllerPorts, TrayState
from .tunnel_supervisor import TunnelSupervisor, tunnel_state_label
from .usage import (
    CodexUsage,
    CodexUsageSnapshot,
)
from .usage_history import (
    default_usage_history_path,
    record_usage_sample,
)
from .usage_history_window import UsageHistoryWindow
from .usage_presentation import (
    UsageHistoryWindowPort,
    UsagePresentation,
    UsagePresentationController,
    UsagePresentationPorts,
)
from .usage_requests import UsageRequestCoordinator, UsageRequestPorts, UsageTimerPort
from .usage_shortcut_label import UsageShortcutLabel
from .usage_snapshots import UsageSnapshotPorts, UsageSnapshotStore, UsageSnapshotTimerPort
from .widgets import (
    ActivityPane,
    HistoryPane,
    ThreadListPane,
    TimelineEntry,
    copy_to_clipboard,
)
from .workflow_management_v1_adapter import WorkflowManagementV1Adapter

_EXIT_TIMEOUT_SECONDS = 12.0


class MainWindow(QMainWindow):
    """Read-only desktop view over the existing localhost UI API."""

    health_timer = RuntimeTimerAlias[QTimer]("health_timer")
    thread_timer = RuntimeTimerAlias[QTimer]("thread_timer")
    external_thread_timer = RuntimeTimerAlias[QTimer]("external_thread_timer")
    selected_status_timer = RuntimeTimerAlias[QTimer]("selected_status_timer")
    _history_refresh_timer = RuntimeTimerAlias[QTimer]("history_refresh_timer")
    readiness_timer = RuntimeTimerAlias[QTimer]("readiness_timer")
    bridge_start_retry_timer = RuntimeTimerAlias[QTimer]("bridge_start_retry_timer")
    usage_initial_timer = RuntimeTimerAlias[QTimer]("usage_initial_timer")
    usage_retry_timer = RuntimeTimerAlias[QTimer]("usage_retry_timer")
    usage_poll_timer = RuntimeTimerAlias[QTimer]("usage_poll_timer")
    turn_usage_snapshot_timer = RuntimeTimerAlias[QTimer]("turn_usage_snapshot_timer")
    codex_update_auto_timer = RuntimeTimerAlias[QTimer]("codex_update_auto_timer")
    stop_confirmation_timer = RuntimeTimerAlias[QTimer]("stop_confirmation_timer")
    diagnostics_timer = RuntimeTimerAlias[QTimer]("diagnostics_timer")
    exit_timer = RuntimeTimerAlias[QTimer]("exit_timer")
    signal_timer = RuntimeTimerAlias[QTimer]("signal_timer")
    _global_stream_retry_timer = RuntimeTimerAlias[QTimer]("global_stream_retry_timer")
    _history_stream_retry_timer = RuntimeTimerAlias[QTimer]("selected_stream_retry_timer")
    _thread_session: ThreadSession

    bridge_status_label: QLabel
    app_server_status_label: QLabel
    stream_status_label: QLabel
    codex_status_label: QLabel
    runtime_status_label: QLabel
    tunnel_status_label: QLabel
    tunnel_client_status_label: QLabel
    tunnel_init_diagnostics_label: QLabel
    config_status_label: QLabel
    overall_status_label: QLabel
    overall_detail_label: QLabel
    usage_status_label: UsageShortcutLabel
    codex_update_banner_label: QLabel
    status_button: QPushButton
    file_menu: QMenu
    view_menu: QMenu
    settings_menu: QMenu
    workflow_management_action: QAction
    diagnostics_toggle_button: QPushButton
    diagnostics_clear_button: QPushButton
    diagnostics_filter_buttons: dict[str, QPushButton]
    diagnostics_filter_group: QButtonGroup
    retry_now_button: QPushButton
    restart_codexbridge_button: QPushButton
    advanced_toggle_button: QPushButton
    start_bridge_button: QPushButton
    stop_bridge_button: QPushButton
    restart_bridge_button: QPushButton
    start_tunnel_button: QPushButton
    stop_tunnel_button: QPushButton
    restart_tunnel_button: QPushButton
    usage_detail_label: QLabel
    usage_history_button: QPushButton
    codex_latest_label: QLabel
    codex_update_status_label: QLabel
    codex_update_message_label: QLabel
    codex_update_check_button: QPushButton
    codex_update_button: QPushButton
    status_refresh_button: QPushButton
    status_close_button: QPushButton
    account_auth_status_label: QLabel
    account_auth_login_button: QPushButton
    account_auth_device_button: QPushButton
    account_auth_cancel_button: QPushButton
    account_auth_refresh_button: QPushButton
    status_dialog: QDialog
    _appearance_menu: QMenu
    _settings_actions: dict[str, QAction]
    _apply_pending_settings_action: QAction
    _appearance_actions: dict[str, QAction]
    _appearance_controller: AppearanceController
    _appearance_settings: QSettings
    _workflow_management_controller: WorkflowManagementV1Adapter
    _settings_controller: SettingsActionController
    _settings_action_state: SettingsActionState
    _account_auth_controller: AccountAuthController
    _bridge_lifecycle_controller = RuntimeControllerAlias[BridgeLifecycleController](
        "_bridge_lifecycle_controller"
    )
    _bridge_runtime_observer = RuntimeControllerAlias[BridgeRuntimeObserver](
        "_bridge_runtime_observer"
    )
    _bridge_managed_retry_coordinator = RuntimeControllerAlias[BridgeManagedRetryCoordinator](
        "_bridge_managed_retry_coordinator"
    )
    _bridge_stop_confirmation = RuntimeControllerAlias[BridgeStopConfirmationCoordinator](
        "_bridge_stop_confirmation"
    )
    _bridge_transition_coordinator = RuntimeControllerAlias[BridgeTransitionCoordinator](
        "_bridge_transition_coordinator"
    )
    _bridge_readiness = RuntimeControllerAlias[BridgeReadinessCoordinator]("_bridge_readiness")
    _codex_probe_controller = RuntimeControllerAlias[CodexProbeController](
        "_codex_probe_controller"
    )
    _runtime_controller: RuntimeController
    _config = RuntimeSessionAlias[ConsoleConfig]("_config")
    _restart_after_settings_apply = RuntimeSessionAlias[bool]("_restart_after_settings_apply")
    _tunnel_resolution_error = RuntimeSessionAlias[str | None]("_tunnel_resolution_error")
    _tunnel_resolution_status = RuntimeSessionAlias[str]("_tunnel_resolution_status")
    _tunnel_profile_status = RuntimeSessionAlias[str]("_tunnel_profile_status")
    _tunnel_profile_skip_reason = RuntimeSessionAlias[str]("_tunnel_profile_skip_reason")
    _bridge_generation = RuntimeSessionAlias[int]("_bridge_generation")
    _managed_tunnel_profile = RuntimeSessionAlias[Any]("_managed_tunnel_profile")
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
    _client = RuntimeControllerAlias[ApiClient]("api_client")
    _codex_probe = RuntimeControllerAlias[Any]("_codex_probe")
    _launcher = RuntimeControllerAlias[Any]("_launcher")
    _tunnel = RuntimeControllerAlias[Any]("_tunnel")
    _tray_state: TrayState
    _project_folder_actions_controller: ProjectFolderActionsController
    advanced_controls: QWidget
    thread_pane: ThreadListPane
    history_pane: HistoryPane
    composer_widget: QWidget
    activity_pane: ActivityPane
    splitter: QSplitter
    diagnostics_pane: QWidget
    diagnostics_title_label: QLabel
    diagnostics_text: QPlainTextEdit
    bottom_status_label: QLabel

    def __init__(
        self,
        config: ConsoleConfig,
        parent: QWidget | None = None,
        *,
        api_client: Any | None = None,
        codex_probe: Any | None = None,
        codex_update_probe: Any | None = None,
        runtime_launcher: Any | None = None,
        diagnostics_reader: Any | None = None,
        tunnel_supervisor: Any | None = None,
        tray_factory: Callable[[QWidget], Any] | None = None,
        tray_available: bool | None = None,
        quit_application: Callable[[], None] | None = None,
        codex_uri_opener: Callable[[str], bool] | None = None,
        usage_history_path: Path | None = None,
        appearance_settings: QSettings | None = None,
        appearance_system_scheme_getter: Callable[[], object] | None = None,
        enable_external_thread_monitor: bool = False,
        external_thread_monitor: Any | None = None,
        runtime_controller: RuntimeController | None = None,
        ui_version: UIVersion = "v1",
    ) -> None:
        super().__init__(parent)
        appearance_settings = (
            appearance_settings
            if appearance_settings is not None
            else QSettings("CodexBridge", "Console")
        )
        initialize_language(appearance_settings)
        if api_client is not None:
            client = api_client
        elif runtime_controller is not None:
            client = runtime_controller.api_client
        else:
            client = ApiClient(config.base_url, self)
        self._runtime_controller = runtime_controller or RuntimeController(
            config,
            client,
            parent=self,
            codex_probe=codex_probe,
            runtime_launcher=runtime_launcher,
            tunnel_supervisor=tunnel_supervisor,
        )
        if api_client is not None and self._runtime_controller.api_client is not api_client:
            raise ValueError("MainWindow and RuntimeController must share one ApiClient")
        self._config = config
        self._ui_version = ui_version
        self._settings_action_state = SettingsActionState(
            active_config=config,
            explicit_overrides=dict(config.explicit_overrides),
        )
        self._restart_after_settings_apply = False
        self._usage_history_path = (
            default_usage_history_path() if usage_history_path is None else usage_history_path
        )
        self._usage_history_window: UsageHistoryWindow | None = None
        self._client = client
        self._codex_probe = self._runtime_controller.codex_probe
        self._codex_update_probe = (
            codex_update_probe if codex_update_probe is not None else CodexUpdateProbe(parent=self)
        )
        self._launcher = self._runtime_controller.launcher
        self._diagnostics_reader = (
            diagnostics_reader if diagnostics_reader is not None else DiagnosticsReader()
        )
        self._tunnel = self._runtime_controller.tunnel
        self._tray_available = (
            QSystemTrayIcon.isSystemTrayAvailable() if tray_available is None else tray_available
        )
        self._window_icon = self._standard_icon()
        self.setWindowIcon(self._window_icon)
        self._tray_factory = tray_factory or (
            lambda owner: QSystemTrayIcon(self._window_icon, owner)
        )
        self._quit_application = quit_application or self._quit_qapplication
        self._codex_uri_opener = codex_uri_opener or open_codex_uri
        self._tray_state = TrayState()
        self._thread_session = ThreadSession()
        self._selection_read_binding = SelectionReadBinding(
            self._client,
            self._thread_session,
            bridge_generation=lambda: self._bridge_generation,
            is_closing=lambda: self._closing,
        )
        self._history_timeline = HistoryTimelineState()
        self._activity_state = ActivityState()
        self._approval_controller = ApprovalController()
        self._approval_binding = ApprovalControlBinding(
            controller=self._approval_controller,
            context_provider=self._approval_context,
            token_provider=lambda: self._control_token,
            post_approval=lambda token, request_id, decision, key: (
                self._client.post_control_approval(
                    token,
                    request_id=request_id,
                    decision=decision,
                    key=key,
                )
            ),
            refresh_controls=lambda: self.activity_pane.refresh_approval_state(),
            request_status=self._request_selected_status,
        )
        self._external_running_threads: dict[str, dict[str, object]] = {}
        self._external_thread_monitor = external_thread_monitor
        self._usage_presentation = UsagePresentationController(
            UsagePresentationPorts(
                render=self._render_usage_presentation,
                history_database_path=lambda: self._usage_history_path,
                history_window=lambda: cast(
                    UsageHistoryWindowPort | None, self._usage_history_window
                ),
            )
        )
        self._usage_snapshot_store = UsageSnapshotStore(
            UsageSnapshotPorts(
                snapshot_timer=lambda: cast(UsageSnapshotTimerPort, self.turn_usage_snapshot_timer),
                is_closing=lambda: self._closing,
                usage_ready=lambda: self._usage_ready,
                request_in_flight=lambda: self._usage_request_in_flight,
                initial_request_pending=lambda: self.usage_initial_timer.isActive(),
                retry_pending=lambda: self.usage_retry_timer.isActive(),
                start_usage_request=self._start_usage_request,
                selected_thread_id=lambda: self._selected_thread_id,
                has_timeline_entry_for_turns=lambda turn_ids: any(
                    entry.turn_id in turn_ids for entry in self._timeline_entries
                ),
                render_timeline=self._render_timeline,
            )
        )
        self._usage_requests = UsageRequestCoordinator(
            UsageRequestPorts(
                client=self._client,
                is_closing=lambda: self._closing,
                usage_ready=lambda: self._usage_ready,
                initial_timer=lambda: cast(UsageTimerPort, self.usage_initial_timer),
                retry_timer=lambda: cast(UsageTimerPort, self.usage_retry_timer),
                poll_timer=lambda: cast(UsageTimerPort, self.usage_poll_timer),
                snapshot_timer=lambda: cast(UsageTimerPort, self.turn_usage_snapshot_timer),
                snapshot=self._usage_snapshot_store,
                apply_usage=self._apply_usage,
                apply_failure=self._apply_usage_failure,
                record_usage_history=self._record_usage_history,
            )
        )
        self._control_token_dialog: ControlTokenDialog | None = None

        self.setWindowTitle("CodexBridge Console")
        self._build_ui()
        self.thread_pane.set_thread_statuses(self._thread_session.snapshot().thread_turn_statuses)
        install_appearance(self, appearance_settings, appearance_system_scheme_getter)
        self._account_auth_controller = AccountAuthController(
            AccountAuthPorts(
                client=cast(AccountAuthClientPort, self._client),
                parent=self,
                can_control=self._can_display_control_token,
                control_token=lambda: self._control_token,
                status_active=self.status_dialog.isVisible,
                request_usage=lambda force: self._request_usage(force=force),
                render_status=self._render_account_auth_presentation,
                create_message_dialog=lambda: QMessageBox(self),
            )
        )
        self.status_dialog.finished.connect(
            lambda _result: self._account_auth_controller.on_status_closed()
        )
        self.account_auth_refresh_button.clicked.connect(self._account_auth_controller.refresh)
        self.account_auth_login_button.clicked.connect(
            self._account_auth_controller.start_chatgpt_login
        )
        self.account_auth_device_button.clicked.connect(
            self._account_auth_controller.start_device_code_login
        )
        self.account_auth_cancel_button.clicked.connect(self._account_auth_controller.cancel_login)
        self._settings_controller = SettingsActionController(self._settings_action_state)
        self._install_settings_menu()
        self._notification_controller = NotificationController(
            self._appearance_settings,
            show_message=self._show_notification,
            is_window_active=self.isActiveWindow,
            activate_console=self._show_console,
            play_sound=self._play_notification_sound,
        )
        self._global_stream_generation = 1
        self._global_stream_retries = 0
        self._global_stream_retry_initial_ms = 1_500
        self._global_stream_retry_max_ms = 30_000
        self._set_initial_size()
        self._build_timers()
        self._runtime_binding: RuntimeBinding = bind_runtime_services(
            self._runtime_controller,
            sync_codex_update_controls=self._sync_codex_update_controls,
            clock=monotonic,
        )
        self._thread_list_activity = ThreadListActivityCoordinator(
            self._client,
            self._thread_session,
            is_closing=lambda: self._closing,
            stream_generation=lambda: self._global_stream_generation,
            has_external_thread_monitor=lambda: self._external_thread_monitor is not None,
            start_retry_timer=lambda delay_ms: self._global_stream_retry_timer.start(delay_ms),
            stop_retry_timer=self._global_stream_retry_timer.stop,
            render_thread_list=self._render_thread_list_projection,
            render_external_running_threads=self._render_external_running_threads,
            update_thread_activity=self._update_thread_activity,
            notify_activity=self._notification_controller.handle_activity,
            observe_thread_status=_runtime_thread_status_observation,
            read_project_names=lambda: read_local_project_names(),
            retry_count_changed=lambda count: setattr(self, "_global_stream_retries", count),
        )
        if enable_external_thread_monitor and self._external_thread_monitor is None:
            self._external_thread_monitor = ExternalThreadMonitor(
                allowed_roots=config.allowed_roots,
                parent=self,
            )
        if self._external_thread_monitor is not None:
            self._external_thread_monitor.updated.connect(self._apply_external_running_threads)
            self._request_external_thread_scan()
        self._thread_interactions = ThreadInteractionController(self)
        self._api_result_dispatcher = ApiResultDispatcher(
            self,
            read_project_names=lambda: read_local_project_names(),
            observe_thread_status=lambda thread: _runtime_thread_status_observation(thread),
            thread_list_activity=self._thread_list_activity,
        )
        self._project_folder_actions_controller = ProjectFolderActionsController(
            ProjectFolderActionsPorts(
                validate_folder=self.thread_pane._openable_cwd,
                new_thread_for_folder=self._create_new_thread_draft_for_folder,
                open_folder=self._open_project_folder_location,
                open_terminal=self._open_project_terminal_location,
                report_status=self.bottom_status_label.setText,
            )
        )
        self._bulk_thread_naming = BulkThreadNamingController(
            BulkThreadNamingPorts(
                client=self._client,
                parent=self,
                load_untitled_threads=self.thread_pane.loaded_untitled_threads,
                request_threads=self._request_threads,
            )
        )
        self.thread_pane.bulk_thread_naming_requested.connect(self._bulk_thread_naming.open_preview)
        self._diagnostics_panel = DiagnosticsPanelController(
            DiagnosticsPanelPorts(
                reader=self._diagnostics_reader,
                timer=lambda: cast(DiagnosticsTimerPort, self.diagnostics_timer),
                view=QtDiagnosticsPanelView(
                    self.diagnostics_pane,
                    self.diagnostics_toggle_button,
                    self.diagnostics_text,
                    warning_foreground=lambda: self.palette().color(self.foregroundRole()),
                ),
            )
        )
        self._connect_client()
        self._workflow_management_controller = WorkflowManagementV1Adapter(
            self,
            self._client,
            config.allowed_roots,
        )
        self._codex_update_controller = CodexUpdateController(
            CodexUpdatePorts(
                probe=self._codex_update_probe,
                is_closing=lambda: self._closing,
                is_ready=lambda: self._usage_ready,
                resolution=lambda: self._codex_resolution,
                auto_timer=lambda: self.codex_update_auto_timer,
                render=self._render_codex_update_presentation,
                confirm_install=self._confirm_codex_update_install,
            )
        )
        self._history_requests = HistoryRequestCoordinator(
            self._selection_read_binding,
            self._history_refresh_timer,
        )
        self._history_stream = HistoryStreamCoordinator(
            context_provider=self._history_stream_context,
            apply_status_snapshot=self.activity_pane.set_snapshot,
            accept_activity=self._activity_state.accept_activity,
            set_error=self.activity_pane.set_error,
            observe_approval_resolved=self._observe_approval_resolved_activity,
            set_stream_status=self.stream_status_label.setText,
            set_bottom_status=self.bottom_status_label.setText,
            request_selected_status=self._request_selected_status,
            schedule_selected_history_refresh=self._schedule_selected_history_refresh,
            set_thread_active=self._set_thread_active,
            update_thread_activity=self._update_thread_activity,
            schedule_turn_usage_snapshot=self._schedule_turn_usage_snapshot,
            sync_approval_controls=self._sync_approval_controls,
            start_stream=self._client.start_stream,
            reconnect_timer=self._history_stream_retry_timer,
        )
        self._selection_result_controller = SelectionResultController(
            self._thread_session,
            self._history_timeline,
            apply_items=lambda payload, prepend, live_refresh: self._apply_items(
                payload, prepend=prepend, live_refresh=live_refresh
            ),
            apply_status=self._apply_status,
            update_thread_activity=self._update_thread_activity,
            render_timeline=self._render_timeline,
            finish_request=self._finish_selected_history_request,
            format_error=format_api_error,
            set_bottom_error=self.bottom_status_label.setText,
            set_history_error=self.history_pane.set_error,
            status_request_failed=self._history_stream.status_request_failed,
        )
        self._selection_read_binding.set_bridge_generation_changed_handler(
            self._thread_interactions.on_bridge_generation_changed
        )
        self._start_global_stream()
        self._composer_adapter = create_composer_view_adapter(
            self,
            self._client,
            activity_is_current=self._history_stream.is_current_activity,
        )
        self._composer_controller = self._composer_adapter.controller
        self._connect_runtime()
        self._tray_controller = TrayController(
            TrayControllerPorts(
                parent=self,
                state=self._tray_state,
                tray_available=self._tray_available,
                window_icon=self._window_icon,
                tray_factory=self._tray_factory,
                is_closing=lambda: self._closing,
                begin_exit=self._begin_exit,
                action_callbacks=(
                    ("Start Bridge", self._start_bridge),
                    ("Stop Bridge", self._stop_bridge),
                    ("Restart Bridge", self._restart_bridge),
                    ("Start Tunnel", self._start_tunnel),
                    ("Stop Tunnel", self._stop_tunnel),
                    ("Restart Tunnel", self._restart_tunnel),
                ),
                message_clicked=self._on_tray_message_clicked,
            )
        )
        self._build_tray()
        self._runtime_ui = RuntimeUiPresenter(self)
        self._runtime_controller.bind_view(
            RuntimeViewCallbacks(
                present_snapshot=self._runtime_ui.apply_runtime_snapshot,
                runtime_state_changed=self._present_runtime_state,
                notify_workflow_readiness=self._notify_workflow_readiness,
                sync_composer_ownership=self._composer_controller.sync_bridge_ownership,
                sync_approval_controls=self._sync_approval_controls,
                begin_usage_sequence=self._begin_usage_sequence,
                invalidate_usage_sequence=self._invalidate_usage_sequence,
                auth_connection_changed=self._account_auth_controller.on_connection_changed,
                schedule_codex_update_auto_check=self._schedule_codex_update_auto_check,
                apply_codex_resolution=self._present_codex_resolution,
                apply_codex_probe_failure=self._apply_codex_probe_error,
                set_bottom_status=self.bottom_status_label.setText,
                set_bridge_status=self.bridge_status_label.setText,
                set_app_server_status=self.app_server_status_label.setText,
                set_codex_status=self._present_codex_status,
                apply_launch_health=self._apply_launch_health,
                apply_launch_status=self._apply_launch_status,
                sync_empty_state=self._sync_empty_state,
                request_health=self._request_health,
                refresh_auth_controls=self._account_auth_controller.refresh_controls,
            )
        )
        self._runtime_controller.bind_exit_callbacks(
            RuntimeExitCallbacks(
                close_auth=self._account_auth_controller.close,
                notify_workflow_readiness=self._notify_workflow_readiness,
                shutdown_workflows=self._workflow_management_controller.shutdown,
                stop_external_thread_monitor=self._stop_external_thread_monitor,
                abort_codex_update_probe=self._abort_codex_update_probe,
                invalidate_usage_sequence=self._invalidate_usage_sequence,
                disable_composer_controls=lambda: self._composer_controller.set_control_available(
                    False
                ),
                reset_history_requests=self._history_requests.reset,
                cleanup_view_resources=self._cleanup_view_resources,
                show_restart_failure=self._show_restart_failure,
                quit_application=self._quit_application,
            )
        )
        self._update_tunnel_client_status()
        self._sync_tunnel_controls()
        self._sync_bridge_controls()
        self._set_unavailable_state()
        self._codex_probe.start()
        self.refresh()

    @property
    def runtime_state(self) -> str:
        return self._runtime_state

    @property
    def _pending_config(self) -> ConsoleConfig | None:
        return self._settings_action_state.pending_config

    @_pending_config.setter
    def _pending_config(self, value: ConsoleConfig | None) -> None:
        self._settings_action_state.pending_config = value

    @property
    def tray_icon(self) -> Any | None:
        return self._tray_state.tray_icon

    @tray_icon.setter
    def tray_icon(self, value: Any | None) -> None:
        self._tray_state.tray_icon = value

    @property
    def tray_menu(self) -> QMenu | None:
        return self._tray_state.tray_menu

    @tray_menu.setter
    def tray_menu(self, value: QMenu | None) -> None:
        self._tray_state.tray_menu = value

    @property
    def _tray_actions(self) -> dict[str, QAction]:
        return self._tray_state.actions

    @_tray_actions.setter
    def _tray_actions(self, value: dict[str, QAction]) -> None:
        self._tray_state.actions = value

    @property
    def _tray_usable(self) -> bool:
        return self._tray_state.usable

    @_tray_usable.setter
    def _tray_usable(self, value: bool) -> None:
        self._tray_state.usable = value

    @property
    def _tray_notified(self) -> bool:
        return self._tray_state.notified

    @_tray_notified.setter
    def _tray_notified(self, value: bool) -> None:
        self._tray_state.notified = value

    @property
    def _selection_generation(self) -> int:
        return self._thread_session.selection_generation

    @_selection_generation.setter
    def _selection_generation(self, value: int) -> None:
        self._thread_session.selection_generation = value

    @property
    def _approval_control_pending(self) -> bool:
        return self._approval_controller.in_flight is not None

    def _approval_context(self) -> ApprovalContext:
        managed_control_available = self._runtime_state == "console_started"
        control_token_available = isinstance(self._control_token, str) and bool(self._control_token)
        return ApprovalContext(
            selected_thread_id=self._selected_thread_id,
            selection_generation=self._selection_generation,
            bridge_generation=self._bridge_generation,
            control_available=(
                managed_control_available and control_token_available and not self._closing
            ),
            closing=self._closing,
            managed_control_available=managed_control_available,
            control_token_available=control_token_available,
        )

    @property
    def _selected_thread_id(self) -> str | None:
        return self._thread_session.selected_thread_id

    @_selected_thread_id.setter
    def _selected_thread_id(self, value: str | None) -> None:
        self._thread_session.selected_thread_id = value

    @property
    def _active_thread_ids(self) -> set[str]:
        return self._thread_session.active_thread_ids

    @_active_thread_ids.setter
    def _active_thread_ids(self, value: set[str]) -> None:
        self._thread_session.replace_active_thread_ids(value)

    @property
    def _thread_turn_statuses(self) -> dict[str, str]:
        return self._thread_session.thread_turn_statuses

    @_thread_turn_statuses.setter
    def _thread_turn_statuses(self, value: Mapping[str, str]) -> None:
        self._thread_session.replace_thread_turn_statuses(value)

    @property
    def _pending_rename_names(self) -> dict[str, str]:
        return self._thread_interactions._pending_rename_names

    @property
    def _thread_copy_sequence(self) -> int:
        return self._thread_interactions._thread_copy_sequence

    @property
    def _pending_thread_copies(self) -> dict[str, tuple[str, list[TimelineEntry]]]:
        return self._thread_interactions._pending_thread_copies

    @property
    def _managed_start_active(self) -> bool:
        return self._bridge_managed_retry_coordinator.managed_active

    @property
    def _bridge_start_retry_index(self) -> int:
        return self._bridge_managed_retry_coordinator.retry_index

    @property
    def _bridge_start_retry_exhausted(self) -> bool:
        return self._bridge_managed_retry_coordinator.retry_exhausted

    @property
    def _bridge_loss_count(self) -> int:
        return self._bridge_runtime_observer.loss_count

    @property
    def _stop_confirmation_active(self) -> bool:
        return self._bridge_stop_confirmation.active

    @property
    def _stop_confirmation_deadline(self) -> float:
        return self._bridge_stop_confirmation.deadline

    @_stop_confirmation_deadline.setter
    def _stop_confirmation_deadline(self, value: float) -> None:
        self._bridge_stop_confirmation.deadline = value

    @property
    def _readiness_deadline(self) -> float:
        return self._bridge_readiness.deadline

    @_readiness_deadline.setter
    def _readiness_deadline(self, value: float) -> None:
        self._bridge_readiness.deadline = value

    @property
    def _history_refresh_pending(self) -> bool:
        return self._history_requests.pending_live

    def _history_request_context(self) -> HistoryRequestContext:
        return HistoryRequestContext(
            generation=self._selection_generation,
            selected_thread_id=self._selected_thread_id,
            next_cursor=self._next_cursor,
            closing=self._closing,
        )

    def _history_stream_context(self) -> HistoryStreamContext:
        return HistoryStreamContext(
            generation=self._selection_generation,
            thread_id=self._selected_thread_id,
            closing=self._closing,
            bridge_generation=self._bridge_generation,
        )

    def _new_codex_probe(self) -> CodexVersionProbe:
        return self._runtime_controller._new_codex_probe()

    def _new_tunnel_supervisor(self) -> TunnelSupervisor:
        return self._runtime_controller._new_tunnel_supervisor()

    def _standard_icon(self) -> QIcon:
        application = QApplication.instance()
        if isinstance(application, QApplication):
            application_icon = application.windowIcon()
            if not application_icon.isNull():
                return application_icon
            icon = application.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
            if not icon.isNull():
                return icon
        return QIcon()

    def _build_ui(self) -> None:
        build_main_window_ui(self)

    def _set_initial_size(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        available_width = available.width()
        available_height = available.height()
        width = min(1_400, available_width, max(480, available_width - 32))
        height = min(850, available_height, max(480, available_height - 64))
        self.setMinimumSize(0, 0)
        self.resize(width, height)

    @staticmethod
    def _quit_qapplication() -> None:
        application = QApplication.instance()
        if isinstance(application, QApplication):
            application.quit()

    def _connect_client(self) -> None:
        connect_client(self)

    def _connect_runtime(self) -> None:
        connect_runtime(self)

    def _show_status(self) -> None:
        self.status_dialog.show()
        self.status_dialog.raise_()
        self.status_dialog.activateWindow()
        self._account_auth_controller.on_status_opened()

    def _render_account_auth_presentation(self, presentation: AccountAuthPresentation) -> None:
        self.account_auth_status_label.setText(presentation.text)
        self.account_auth_refresh_button.setEnabled(presentation.refresh_enabled)
        self.account_auth_login_button.setEnabled(presentation.login_enabled)
        self.account_auth_device_button.setEnabled(presentation.login_enabled)
        self.account_auth_cancel_button.setEnabled(presentation.cancel_enabled)
        if presentation.control_tooltip is not None:
            for button in (
                self.account_auth_refresh_button,
                self.account_auth_login_button,
                self.account_auth_device_button,
                self.account_auth_cancel_button,
            ):
                button.setToolTip(presentation.control_tooltip)
        settings_actions = getattr(self, "_settings_actions", {})
        for action_name in ("Sign in / Re-sign in", "Sign in with device code"):
            action = settings_actions.get(action_name)
            if action is not None:
                action.setEnabled(presentation.login_enabled)

    def _show_workflow_management_dialog(self) -> None:
        self._workflow_management_controller.show()

    def _notify_workflow_readiness(self) -> None:
        controller = getattr(self, "_workflow_management_controller", None)
        if controller is not None:
            controller.notify_readiness_changed()

    def _show_notification_settings(self) -> None:
        dialog = NotificationSettingsDialog(self._appearance_settings, self)
        dialog.exec()

    def _can_display_control_token(self) -> bool:
        token = self._control_token
        return (
            not self._closing
            and self._runtime_state == "console_started"
            and self._bridge_ready
            and self._app_server_ready
            and not self._bridge_transition
            and self._detached_launch_started
            and isinstance(token, str)
            and bool(token.strip())
        )

    def _is_control_token_current(self, token: str) -> bool:
        return self._can_display_control_token() and self._control_token == token

    def _update_control_token_action(self) -> None:
        action = self._settings_actions.get("Control API token…")
        if action is not None:
            action.setEnabled(self._can_display_control_token())

    def _show_control_token_dialog(self) -> None:
        if not self._can_display_control_token():
            self._update_control_token_action()
            return
        active_dialog = self._control_token_dialog
        if active_dialog is not None and active_dialog.isVisible():
            active_dialog.raise_()
            active_dialog.activateWindow()
            return

        token = self._control_token
        if not isinstance(token, str):
            return
        dialog = ControlTokenDialog(token, self._is_control_token_current, self)
        self._control_token_dialog = dialog
        dialog.finished.connect(
            lambda _result, finished_dialog=dialog: self._forget_control_token_dialog(
                finished_dialog
            )
        )
        dialog.open()

    def _forget_control_token_dialog(self, dialog: ControlTokenDialog) -> None:
        if self._control_token_dialog is dialog:
            self._control_token_dialog = None

    def _install_settings_menu(self) -> None:
        menu = self.settings_menu
        pending_action = getattr(self, "_apply_pending_settings_action", None)
        pending_enabled = pending_action.isEnabled() if pending_action is not None else False
        menu.clear()
        self._settings_actions = {
            "Open settings file": menu.addAction(
                tr("Open settings file"), self._open_settings_file
            ),
            "Reload settings": menu.addAction(tr("Reload settings"), self._reload_configuration),
            "Open settings folder": menu.addAction(
                tr("Open settings folder"), self._open_settings_folder
            ),
        }
        install_language_menu(menu, self._appearance_settings)
        menu.addSeparator()
        appearance_menu_item = menu.addMenu(tr("Appearance"))
        appearance_menu_item.addActions(self._appearance_menu.actions())
        menu.addSeparator()
        self._apply_pending_settings_action = menu.addAction(
            tr("Restart Console to apply pending settings…"),
            self._apply_pending_configuration,
        )
        self._apply_pending_settings_action.setEnabled(pending_enabled)
        install_ui_version_menu(
            menu,
            self._appearance_settings,
            current_version=self._ui_version,
            ask_restart=lambda: self._confirm_ui_version_restart(),
            request_restart=self._request_ui_version_restart,
            show_save_error=self._show_ui_version_save_error,
        )
        menu.addAction(tr("Notification settings"), self._show_notification_settings)
        account_menu = menu.addMenu(tr("Codex account"))
        self._settings_actions["Sign in / Re-sign in"] = account_menu.addAction(
            tr("Sign in / Re-sign in"), self._account_auth_controller.start_chatgpt_login
        )
        self._settings_actions["Sign in with device code"] = account_menu.addAction(
            tr("Sign in with device code"),
            self._account_auth_controller.start_device_code_login,
        )
        developer_menu = menu.addMenu(tr("Developer"))
        self._settings_actions["Control API token…"] = developer_menu.addAction(
            tr("Control API token…"), self._show_control_token_dialog
        )
        developer_menu.aboutToShow.connect(self._update_control_token_action)
        self._update_control_token_action()

    def _active_config_path(self) -> Path | None:
        return self._settings_controller.active_config_path()

    def _open_settings_file(self) -> None:
        path = self._active_config_path()
        if path is None:
            QMessageBox.warning(
                self, tr("Settings"), tr("The active configuration file is unavailable.")
            )
            return
        try:
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(os.fspath(path)))
        except Exception:
            opened = False
        if not opened:
            QMessageBox.warning(
                self, tr("Settings"), tr("Could not open the active configuration file.")
            )

    def _open_settings_folder(self) -> None:
        path = self._active_config_path()
        if path is None:
            QMessageBox.warning(
                self, tr("Settings"), tr("The active configuration folder is unavailable.")
            )
            return
        try:
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(os.fspath(path.parent)))
        except Exception:
            opened = False
        if not opened:
            QMessageBox.warning(
                self, tr("Settings"), tr("Could not open the active configuration folder.")
            )

    def _settings_change_names(self, candidate: ConsoleConfig) -> tuple[str, ...]:
        return self._settings_controller.settings_change_names(candidate)

    def _reload_configuration(self) -> None:
        result = self._settings_controller.reload_configuration()
        if result.error is not None:
            QMessageBox.warning(self, tr("Settings"), format_configuration_error(result.error))
            self.bottom_status_label.setText(
                tr("Settings reload failed; current settings remain active")
            )
            return
        candidate = result.candidate
        if candidate is None:
            return
        changed = result.changed_names
        self._apply_pending_settings_action.setEnabled(bool(changed))
        if changed:
            changed_text = ", ".join(changed)
            self.config_status_label.setText(
                tr("Config: {p0} · {p1} pending restart", p0=candidate.config_mode, p1=len(changed))
            )
            self.config_status_label.setToolTip(
                tr("Validated pending changes: {p0}. Restart Console to apply.", p0=changed_text)
            )
            message = tr(
                "Settings reloaded and validated. Pending changes: {p0}. Restart Console "
                "to apply them. Bridge and Tunnel were not restarted.",
                p0=changed_text,
            )
            self.bottom_status_label.setText(
                tr("Settings reloaded; restart required to apply changes")
            )
        else:
            self.config_status_label.setText(
                tr("Config: {p0} · roots {p1}", p0=candidate.config_mode, p1=candidate.roots_count)
            )
            self.config_status_label.setToolTip(
                format_configuration_error(candidate.roots_error or "")
                or tr("Allowed roots are ready; settings are current")
            )
            message = tr("Settings reloaded and validated. No restart is required.")
            self.bottom_status_label.setText(tr("Settings reloaded"))
        QMessageBox.information(self, tr("Settings reloaded"), message)

    def _apply_pending_configuration(self) -> None:
        self._settings_controller.apply_pending_configuration(
            confirm=self._confirm_pending_configuration,
            request_restart=self._request_settings_restart,
        )

    def _confirm_pending_configuration(self, _candidate: ConsoleConfig) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Restart Console to apply settings"),
            tr(
                "This closes Console and stops its managed Bridge and Tunnel so the "
                "validated settings can load. Active Codex work may be interrupted. "
                "Continue?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _request_settings_restart(self, _candidate: ConsoleConfig) -> None:
        self.bottom_status_label.setText(tr("Applying settings and restarting Console…"))
        self._runtime_binding.request_restart(tuple(sys.argv[1:]))

    def _confirm_ui_version_restart(self) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Screen version"),
            tr("Restart Console in the selected screen version?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _show_ui_version_save_error(self) -> None:
        QMessageBox.warning(
            self,
            tr("Screen version"),
            tr("Could not save the selected screen version."),
        )

    def _request_ui_version_restart(self, arguments: list[str]) -> None:
        self.bottom_status_label.setText(tr("Restarting Console in the selected screen version…"))
        self._runtime_binding.request_restart(tuple(arguments))

    def _show_notification(self, title: str, body: str) -> None:
        controller = getattr(self, "_tray_controller", None)
        if controller is not None:
            controller.show_notification(title, body)

    @staticmethod
    def _play_notification_sound() -> None:
        if sys.platform != "win32":
            QApplication.beep()

    def _start_global_stream(self) -> None:
        self._thread_list_activity.start_global_stream()

    def _apply_global_activity(self, generation: int, payload: object) -> None:
        self._thread_list_activity.apply_global_activity(generation, payload)

    def _update_thread_status_from_activity(self, payload: object) -> None:
        self._thread_list_activity.update_thread_status_from_activity(payload)

    def _apply_global_stream_state(self, generation: int, state: str) -> None:
        self._thread_list_activity.apply_global_stream_state(generation, state)

    def _retry_global_stream(self) -> None:
        self._thread_list_activity.retry_global_stream()

    def _create_or_show_usage_history_window(self) -> None:
        if self._usage_history_window is None:
            self._usage_history_window = UsageHistoryWindow(
                self._usage_history_path,
                usage_provider=lambda: self._usage,
                appearance=self._appearance_controller.theme,
                settings=self._appearance_settings,
                parent=self,
            )
        else:
            self._usage_history_window.refresh(rolling=True)
        self._usage_history_window.show()
        self._usage_history_window.raise_()
        self._usage_history_window.activateWindow()

    def _refresh_status(self) -> None:
        self._request_usage(force=True)
        self.refresh()

    def _build_tray(self) -> None:
        self._tray_controller.build()

    def _on_tray_message_clicked(self) -> None:
        self._notification_controller.handle_message_clicked()

    def _show_console(self) -> None:
        self._tray_controller.show_console()

    def _hide_console(self) -> None:
        self._tray_controller.hide_console()

    def _on_tray_activated(self, reason: object) -> None:
        self._tray_controller.on_activated(reason)

    def _build_timers(self) -> None:
        build_console_timers(self, exit_timeout_seconds=_EXIT_TIMEOUT_SECONDS)

    def toggle_diagnostics(self) -> None:
        self._diagnostics_panel.toggle_diagnostics()

    def _set_diagnostics_visible(self, visible: bool) -> None:
        self._diagnostics_panel._set_diagnostics_visible(visible)

    def _on_diagnostics_timeout(self) -> None:
        self._diagnostics_panel._on_diagnostics_timeout()

    def _append_diagnostics_lines(self, lines: list[str]) -> None:
        self._diagnostics_panel._append_diagnostics_lines(lines)

    def request_sigint(self) -> None:
        self._runtime_controller.request_sigint()

    def _on_signal_tick(self) -> None:
        self._runtime_controller._on_signal_tick()

    def _apply_tunnel_state(self, state: str) -> None:
        self._tunnel_state = state
        if not self._closing:
            self.tunnel_status_label.setText(tunnel_state_label(state))
            self._update_tunnel_client_status()
            self._update_bridge_controls()
            self._sync_overall_status()
        self._runtime_controller.publish_snapshot()

    def _update_tunnel_client_status(self) -> None:
        self._runtime_controller._update_tunnel_client_status()

    def _apply_tunnel_message(self, message: str) -> None:
        if not self._closing:
            self._runtime_controller._set_bottom_status(message)

    def _apply_tunnel_controls(self, start: bool, stop: bool, restart: bool) -> None:
        if self._bridge_transition:
            start = stop = restart = False
        self.start_tunnel_button.setEnabled(start)
        self.stop_tunnel_button.setEnabled(stop)
        self.restart_tunnel_button.setEnabled(restart)
        for name, enabled in (
            ("Start Tunnel", start),
            ("Stop Tunnel", stop),
            ("Restart Tunnel", restart),
        ):
            action = self._tray_actions.get(name)
            if action is not None:
                action.setEnabled(enabled)

    def _tunnel_is_transitioning(self) -> bool:
        return getattr(self._tunnel, "state", "unavailable") in {
            "checking",
            "starting",
            "stopping",
        }

    def _update_bridge_controls(self) -> None:
        self._runtime_controller._update_bridge_controls()

    def _sync_bridge_controls(self) -> None:
        self._runtime_controller._update_start_button()
        self._runtime_controller._update_bridge_controls()

    def _sync_tunnel_controls(self) -> None:
        self._runtime_controller._sync_tunnel_controls()

    def _start_tunnel(self) -> None:
        self._tunnel.start()

    def _stop_tunnel(self) -> None:
        self._tunnel.stop()

    def _restart_tunnel(self) -> None:
        self._tunnel.restart()

    def _sync_empty_state(self) -> None:
        self._runtime_ui._sync_empty_state()

    def _set_unavailable_state(self) -> None:
        self._bridge_ready = False
        self._sync_overall_status()
        self._sync_empty_state()

    def refresh(self) -> None:
        self._request_health()
        self._request_threads()
        if self._selected_thread_id is not None:
            self._request_snapshot(self._selection_generation)

    def _apply_codex_resolution(self, resolution: CodexResolution) -> None:
        self._runtime_controller._apply_codex_resolution(resolution)

    def _present_codex_resolution(self, resolution: CodexResolution) -> None:
        if self._closing:
            return
        self.codex_status_label.setText(
            tr("Codex: {p0} · {p1}", p0=resolution.version, p1=resolution.source)
        )
        self.codex_status_label.setToolTip("")
        self._update_start_button()
        self._sync_codex_update_controls()
        self._schedule_codex_update_auto_check()
        self._maybe_auto_start_bridge()

    def _present_codex_status(self, message: str, tooltip: str) -> None:
        self.codex_status_label.setText(message)
        self.codex_status_label.setToolTip(tooltip)

    def _apply_codex_probe_error(self, _message: str) -> None:
        self._codex_probe_controller.apply_failure()

    def _render_codex_update_presentation(self, presentation: CodexUpdatePresentation) -> None:
        self.codex_latest_label.setText(presentation.latest_version)
        self.codex_update_status_label.setText(presentation.status_text)
        self.codex_update_message_label.setText(presentation.message)
        self.codex_update_banner_label.setText(presentation.banner_text)
        self.codex_update_banner_label.setVisible(presentation.banner_visible)
        self.codex_update_check_button.setEnabled(presentation.check_enabled)
        self.codex_update_button.setEnabled(presentation.update_enabled)

    def _confirm_codex_update_install(
        self, _info: CodexUpdateInfo, _resolution: CodexResolution
    ) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Update Codex"),
            tr("Install the available Codex update now?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _sync_codex_update_controls(self) -> None:
        self._codex_update_controller.sync_codex_update_controls()

    def _schedule_codex_update_auto_check(self) -> None:
        self._codex_update_controller.schedule_codex_update_auto_check()

    def _on_codex_update_auto_timeout(self) -> None:
        self._codex_update_controller.on_codex_update_auto_timeout()

    def _apply_codex_update_busy(self, busy: bool) -> None:
        self._codex_update_controller.apply_codex_update_busy(busy)

    def _check_codex_updates(self) -> None:
        self._codex_update_controller.check_codex_updates()

    def _apply_codex_update_check(self, payload: object) -> None:
        self._codex_update_controller.apply_codex_update_check(payload)

    def _apply_codex_update_check_error(self, message: str) -> None:
        self._codex_update_controller.apply_codex_update_check_error(message)

    def _update_codex(self) -> None:
        self._codex_update_controller.update_codex()

    def _apply_codex_update_success(self) -> None:
        self._codex_update_controller.apply_codex_update_success()

    def _apply_codex_update_failure(self, message: str) -> None:
        self._codex_update_controller.apply_codex_update_failure(message)

    @property
    def _codex_update_auto_check_started(self) -> bool:
        return self._codex_update_controller.auto_check_started

    def _set_runtime_state(self, state: str, *, label: str | None = None) -> None:
        self._runtime_controller._set_runtime_state(state, label=label)

    def _present_runtime_state(self, state: str, label: str | None = None) -> None:
        self.runtime_status_label.setText(
            label
            or (
                tr(_RUNTIME_LABELS[state])
                if state in _RUNTIME_LABELS
                else tr("Runtime: {p0}", p0=state)
            )
        )

    def _request_usage(self, *, force: bool = False) -> None:
        self._usage_requests.request_usage(force=force)

    @property
    def _usage_ready(self) -> bool:
        return self._bridge_ready and self._app_server_ready

    @property
    def _usage(self) -> CodexUsage:
        return self._usage_presentation.usage

    @property
    def _usage_refresh_error(self) -> str | None:
        return self._usage_presentation.refresh_error

    @property
    def _usage_sequence_active(self) -> bool:
        return self._usage_requests.sequence_active

    @_usage_sequence_active.setter
    def _usage_sequence_active(self, value: bool) -> None:
        self._usage_requests.sequence_active = value

    @property
    def _usage_attempts(self) -> int:
        return self._usage_requests.attempts

    @_usage_attempts.setter
    def _usage_attempts(self, value: int) -> None:
        self._usage_requests.attempts = value

    @property
    def _usage_request_in_flight(self) -> bool:
        return self._usage_requests.request_in_flight

    @_usage_request_in_flight.setter
    def _usage_request_in_flight(self, value: bool) -> None:
        self._usage_requests.request_in_flight = value

    @property
    def _usage_request_mode(self) -> str | None:
        return self._usage_requests.request_mode

    @_usage_request_mode.setter
    def _usage_request_mode(self, value: str | None) -> None:
        self._usage_requests.request_mode = value

    @property
    def _usage_snapshots(self) -> OrderedDict[tuple[str, str], CodexUsageSnapshot | None]:
        return self._usage_snapshot_store.usage_snapshots

    @property
    def _pending_usage_snapshot_turns(self) -> set[tuple[str, str]]:
        return self._usage_snapshot_store.pending_turns

    @property
    def _usage_snapshot_request_turns(self) -> set[tuple[str, str]]:
        return self._usage_snapshot_store.request_turns

    def _begin_usage_sequence(self) -> None:
        self._usage_requests.begin_sequence()

    def _invalidate_usage_sequence(self) -> None:
        self._usage_requests.invalidate_sequence()

    def _start_usage_request(self, mode: str) -> bool:
        return self._usage_requests.start_request(mode)

    def _on_usage_initial_timeout(self) -> None:
        self._usage_requests.initial_timeout()

    def _on_usage_retry_timeout(self) -> None:
        self._usage_requests.retry_timeout()

    def _on_usage_poll_timeout(self) -> None:
        self._usage_requests.poll_timeout()

    def _start_usage_snapshot_timer(self) -> None:
        self._usage_snapshot_store.start_timer()

    def _schedule_turn_usage_snapshot(self, thread_id: str, turn_id: str) -> None:
        self._usage_snapshot_store.schedule_turn(thread_id, turn_id)

    def _on_turn_usage_snapshot_timeout(self) -> None:
        self._usage_snapshot_store.on_timeout()

    def _finish_turn_usage_snapshot(
        self,
        candidates: set[tuple[str, str]],
        usage: CodexUsage,
    ) -> None:
        self._usage_snapshot_store.finish(candidates, usage)

    def _apply_usage(self, payload: object) -> None:
        self._usage_presentation.apply_usage(payload)

    def _apply_usage_failure(self, message: str) -> None:
        self._usage_presentation.apply_usage_failure(message)

    def _render_usage_presentation(self, presentation: UsagePresentation) -> None:
        status_label = self.usage_status_label
        status_label.setText(presentation.status_text)
        status_label.setToolTip(presentation.tooltip)
        self.usage_detail_label.setText(presentation.detail)
        font = status_label.font()
        font.setBold(presentation.level != "normal")
        font.setWeight(
            {
                "normal": QFont.Weight.Normal,
                "warning": QFont.Weight.DemiBold,
                "error": QFont.Weight.Bold,
            }[presentation.level]
        )
        status_label.setFont(font)
        palette = status_label.palette()
        appearance_controller = getattr(self, "_appearance_controller", None)
        theme = getattr(appearance_controller, "theme", None)
        if theme is None:
            role = {
                "normal": QPalette.ColorRole.Text,
                "warning": QPalette.ColorRole.Link,
                "error": QPalette.ColorRole.BrightText,
            }[presentation.level]
            status_color = palette.color(role)
        else:
            status_color = {
                "normal": theme.tokens.text,
                "warning": theme.tokens.warning,
                "error": theme.tokens.error,
            }[presentation.level]
        palette.setColor(QPalette.ColorRole.WindowText, status_color)
        status_label.setPalette(palette)

    def _render_usage_status(self) -> None:
        self._usage_presentation.render_usage_status()

    def _record_usage_history(self) -> None:
        self._usage_presentation.record_usage_history(
            captured_at_epoch=time(),
            record_sample=record_usage_sample,
        )

    def _sync_overall_status(self) -> None:
        self._runtime_controller._sync_overall_status()

    def _update_start_button(self) -> None:
        self._runtime_controller._update_start_button()

    def _update_lifecycle_controls(self) -> None:
        self._runtime_ui._update_lifecycle_controls()

    def _can_start_bridge(self) -> bool:
        return self._bridge_lifecycle_controller.can_start_bridge()

    def _maybe_auto_start_bridge(self) -> None:
        self._bridge_managed_retry_coordinator.maybe_auto_start_bridge()

    def _retry_now(self) -> None:
        self._codex_probe_controller.retry_now(self._bridge_lifecycle_controller.retry_now)

    def _restart_codexbridge(self) -> None:
        self._restart_bridge()

    def _schedule_managed_bridge_retry(self) -> None:
        self._bridge_managed_retry_coordinator.schedule_retry()

    def _on_bridge_start_retry_timeout(self) -> None:
        self._bridge_managed_retry_coordinator.on_retry_timeout()

    def _start_bridge(self, *, managed: bool = False) -> None:
        self._bridge_lifecycle_controller.start_bridge(managed=managed)

    def _launch_bridge(self, codex_executable: str) -> None:
        self._bridge_lifecycle_controller.launch_bridge(codex_executable)

    def _request_launch_readiness(self) -> None:
        self._bridge_readiness.request()

    def _on_readiness_tick(self) -> None:
        self._runtime_controller._on_readiness_tick()

    def _apply_launch_health(self, payload: object) -> None:
        self._runtime_controller._apply_launch_health(payload)

    def _apply_launch_status(self, payload: object) -> None:
        self._runtime_controller._apply_launch_status(payload)

    def _on_launch_readiness_timeout(self) -> None:
        self._runtime_controller._on_launch_readiness_timeout()

    def _finish_launch_if_ready(self) -> None:
        self._runtime_controller._finish_launch_if_ready()

    def _restore_restarted_tunnel(self) -> None:
        if self._bridge_transition_coordinator.consume_restart_tunnel_flag():
            self._tunnel.start()

    def _bridge_control_allowed(self) -> bool:
        return self._bridge_lifecycle_controller.bridge_control_allowed()

    def _tunnel_owned_running(self) -> bool:
        return self._bridge_lifecycle_controller.tunnel_owned_running()

    def _stop_bridge(self) -> None:
        if not self._bridge_control_allowed():
            return
        self._begin_bridge_transition("stop", tunnel_running=self._tunnel_owned_running())

    def _restart_bridge(self) -> None:
        if not self._bridge_control_allowed():
            return
        self._begin_bridge_transition("restart", tunnel_running=self._tunnel_owned_running())

    def _begin_bridge_transition(
        self, action: Literal["stop", "restart"], *, tunnel_running: bool
    ) -> None:
        self._bridge_transition_coordinator.begin_transition(action, tunnel_running=tunnel_running)

    def _on_bridge_transition_started(self, action: str) -> None:
        self._runtime_controller._on_bridge_transition_started(action)

    def _on_tunnel_stopped_for_bridge(self) -> None:
        self._bridge_transition_coordinator.on_tunnel_stopped()

    def _request_bridge_shutdown(self, *, allow_closing: bool = False) -> None:
        self._bridge_transition_coordinator.request_shutdown(allow_closing=allow_closing)

    def _apply_control_success(self, key: str) -> None:
        apply_control_success(self, key)

    def _apply_control_failure(self, key: str, message: str) -> None:
        apply_control_failure(self, key, message)

    def _maybe_finish_stop_confirmation(self) -> None:
        self._runtime_controller._maybe_finish_stop_confirmation()

    def _begin_stop_confirmation(self, *, reason: str = "control_shutdown_acknowledged") -> None:
        self._runtime_controller._begin_stop_confirmation(reason=reason)

    def _on_stop_confirmation_tick(self) -> None:
        self._runtime_controller._on_stop_confirmation_tick()

    def _on_stop_confirmation_confirmed(self) -> None:
        self._runtime_controller._on_stop_confirmation_confirmed()

    def _on_stop_confirmation_timed_out(self) -> None:
        self._runtime_controller._on_stop_confirmation_timed_out()

    def _confirm_bridge_stopped(self) -> None:
        self._runtime_controller._confirm_bridge_stopped()

    def _apply_runtime_observation(self) -> None:
        self._bridge_runtime_observer.apply_runtime_observation()
        self._notify_workflow_readiness()

    def _record_bridge_status_observation(
        self,
        available: bool,
        *,
        reason: str = "bridge_unavailable",
    ) -> None:
        self._bridge_runtime_observer.record_bridge_status_observation(
            available,
            reason=reason,
        )

    def _recover_bridge_after_loss(self) -> None:
        self._bridge_runtime_observer.recover_bridge_after_loss()

    def _request_health(self) -> None:
        if self._launch_in_progress and not self._bridge_stop_confirmation.active:
            return
        self._client.get_json("/healthz", key=f"health:{self._bridge_generation}")
        self._request_bridge_status()

    def _request_bridge_status(self) -> None:
        if self._launch_in_progress and not self._bridge_stop_confirmation.active:
            return
        self._client.get_json("/ui-api/status", key=f"bridge-status:{self._bridge_generation}")

    def _request_threads(self) -> None:
        self._thread_list_activity.request_threads()

    def _request_external_thread_scan(self) -> None:
        if self._closing or self._external_thread_monitor is None:
            return
        self._external_thread_monitor.request_scan()

    def _apply_external_running_threads(self, payload: object) -> None:
        self._thread_list_activity.apply_external_running_threads(payload)

    def _render_external_running_threads(self, threads: Mapping[str, Mapping[str, object]]) -> None:
        normalized = {thread_id: dict(thread) for thread_id, thread in threads.items()}
        self._external_running_threads = normalized
        self.thread_pane.set_external_running_threads(normalized)
        self.thread_pane.restore_selected_thread(self._thread_session.selected_thread_id)

    def _render_thread_list_projection(self, projection: ThreadListProjection) -> None:
        threads = [dict(thread) for thread in projection.threads]
        self.thread_pane.set_threads(
            threads,
            thread_statuses=projection.session.thread_turn_statuses,
            project_names=projection.project_names,
        )
        self.thread_pane.restore_selected_thread(projection.session.selected_thread_id)
        if not threads and self.thread_pane.thread_count == 0:
            self.thread_pane.set_empty_state(tr("No threads found."))
        self._sync_empty_state()

    def _stop_external_thread_monitor(self) -> None:
        thread_timer = getattr(self, "thread_timer", None)
        if thread_timer is not None:
            thread_timer.stop()
        timer = getattr(self, "external_thread_timer", None)
        if timer is not None:
            timer.stop()
        monitor = getattr(self, "_external_thread_monitor", None)
        if monitor is not None:
            monitor.stop()
        coordinator = getattr(self, "_thread_list_activity", None)
        if coordinator is not None:
            coordinator.stop_global_stream()

    def _rename_thread(self, thread_id: str) -> None:
        self._thread_interactions._rename_thread(thread_id, get_text=QInputDialog.getText)

    def _open_thread_in_codex(self, thread_id: str) -> None:
        self._thread_interactions._open_thread_in_codex(thread_id)

    def _copy_thread_content(self, thread_id: str) -> None:
        self._thread_interactions._copy_thread_content(thread_id)

    def _validated_project_folder(self, cwd: str) -> str | None:
        return self._project_folder_actions_controller.validated_project_folder(cwd)

    def _new_thread_for_folder(self, cwd: str) -> None:
        self._project_folder_actions_controller.new_thread_for_folder(cwd)

    def _create_new_thread_draft_for_folder(self, folder: str) -> None:
        self._composer_controller.open_new_thread_draft(folder)

    def _open_project_folder(self, cwd: str) -> None:
        self._project_folder_actions_controller.open_project_folder(cwd)

    def _open_project_terminal(self, cwd: str) -> None:
        self._project_folder_actions_controller.open_project_terminal(cwd)

    @staticmethod
    def _open_project_folder_location(folder: str) -> bool:
        try:
            return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
        except Exception:
            return False

    @staticmethod
    def _open_project_terminal_location(folder: str) -> bool:
        if sys.platform == "win32":
            commands: tuple[tuple[str, list[str]], ...] = (
                ("wt.exe", ["-d", folder]),
                ("cmd.exe", []),
            )
        elif sys.platform == "darwin":
            commands = (("open", ["-a", "Terminal"]),)
        else:
            commands = (("x-terminal-emulator", []),)
        for program, arguments in commands:
            try:
                result = QProcess.startDetached(program, arguments, folder)
            except Exception:
                continue
            started = bool(result[0]) if isinstance(result, tuple) and result else bool(result)
            if started:
                return True
        return False

    def _request_thread_copy_page(
        self, key: str, thread_id: str, cursor: str | None = None
    ) -> bool:
        return self._thread_interactions._request_thread_copy_page(key, thread_id, cursor)

    def _apply_thread_copy_page(self, key: str, payload: object) -> None:
        self._thread_interactions._apply_thread_copy_page(
            key, payload, copy_to_clipboard=copy_to_clipboard
        )

    def _thread_path(self, suffix: str = "") -> str:
        return self._thread_interactions._thread_path(suffix)

    def _request_snapshot(self, generation: int) -> None:
        self._thread_interactions._request_snapshot(generation)

    def _request_history_snapshot(self, generation: int) -> None:
        self._history_requests.request_snapshot(generation, self._history_request_context())

    def _request_selected_status(self) -> None:
        self._thread_interactions._request_selected_status()

    def _schedule_selected_history_refresh(self) -> None:
        self._history_requests.schedule_selected_history_refresh(self._history_request_context())

    def _request_selected_history(self) -> None:
        self._history_requests.request_selected_history(self._history_request_context())

    def _finish_selected_history_request(self, key: str) -> None:
        self._history_requests.finish_request(key, self._history_request_context())

    @property
    def _timeline_entries(self) -> list[TimelineEntry]:
        return list(self._history_timeline.entries)

    @_timeline_entries.setter
    def _timeline_entries(self, value: list[TimelineEntry]) -> None:
        self._history_timeline.entries = value

    @property
    def _turn_model_metadata(self) -> dict[str, Mapping[str, object]]:
        return self._history_timeline.turn_model_metadata

    @property
    def _turn_statuses(self) -> dict[str, str]:
        return self._history_timeline.turn_statuses

    @property
    def _next_cursor(self) -> str | None:
        return self._history_timeline.next_cursor

    def select_thread(self, thread_id: str | None) -> None:
        self._thread_interactions.select_thread(thread_id)

    @staticmethod
    def _selection_key(key: str) -> tuple[int, str] | None:
        return ThreadInteractionController._selection_key(key)

    def _is_current_selection(self, key: str) -> tuple[int, str] | None:
        return self._thread_interactions._is_current_selection(key)

    def apply_json_result(self, key: str, payload: object) -> None:
        self._api_result_dispatcher.apply_result(key, payload)

    def _apply_items(self, payload: object, *, prepend: bool, live_refresh: bool = False) -> None:
        if self._history_timeline.apply_items(payload, prepend=prepend, live_refresh=live_refresh):
            self._render_timeline(prepend=prepend)
            thread_id = self._selected_thread_id
            generation = self._selection_generation
            if thread_id is not None:
                self._composer_controller.apply_history_model_metadata(
                    thread_id,
                    generation,
                    tuple(
                        entry.turn_id
                        for entry in self._history_timeline.entries
                        if isinstance(entry.turn_id, str)
                    ),
                    self._history_timeline.turn_model_metadata,
                    turn_access_metadata=self._history_timeline.turn_access_metadata,
                )

    def _render_timeline(self, *, prepend: bool = False) -> None:
        snapshot = self._history_timeline.render(
            selected_thread_id=self._selected_thread_id,
            usage_snapshots=self._usage_snapshots,
        )
        self.history_pane.set_timeline(
            snapshot.entries,
            has_older=snapshot.has_older,
            turn_statuses=snapshot.turn_statuses,
            turn_model_metadata=snapshot.turn_model_metadata,
            turn_usage_snapshots=snapshot.turn_usage_snapshots,
            prepend=prepend,
        )

    def _apply_status(self, payload: object) -> None:
        self._history_stream.apply_status(payload)
        if isinstance(payload, Mapping) and isinstance(last := payload.get("last_turn"), Mapping):
            if isinstance(thread_id := payload.get("thread_id"), str):
                self.thread_pane.set_last_turn(thread_id, last)

    def _set_thread_active(self, thread_id: str, active: bool) -> None:
        self._thread_session.set_thread_active(thread_id, active)

    def _update_thread_activity(self, thread_id: str, state: str) -> None:
        self._thread_session.update_thread_activity(thread_id, state)
        self.thread_pane.set_thread_statuses(self._thread_session.snapshot().thread_turn_statuses)

    def load_older(self) -> None:
        if self._selected_thread_id is None or self._next_cursor is None:
            return
        self._history_requests.request_older(self._history_request_context())

    def _apply_json_error(self, key: str, message: str) -> None:
        self._api_result_dispatcher.apply_error(key, message)

    def _apply_activity(self, generation: int, payload: object) -> None:
        if not self._history_stream.apply_activity(generation, payload):
            return
        assert isinstance(payload, Mapping)
        thread_id = payload.get("thread_id")
        if not isinstance(thread_id, str):
            return
        self._notification_controller.handle_activity(payload)
        self._update_thread_status_from_activity(payload)

    def _sync_approval_controls(self) -> None:
        self.activity_pane.set_control_available(self._approval_context().control_available)

    def _observe_approval_resolved_activity(self, payload: Mapping[str, object]) -> bool:
        resolved = self._approval_controller.observe_resolved_activity(payload)
        self.activity_pane.refresh_approval_state()
        return resolved

    def _resolve_approval(self, request_id: object, decision: str) -> None:
        resolve_approval(self, request_id, decision)

    def _apply_stream_state(self, generation: int, state: str) -> None:
        self._history_stream.apply_stream_state(generation, state)

    def _schedule_reconnect(self, generation: int) -> None:
        self._history_stream.schedule_reconnect(generation)

    def _reconnect(self, generation: int) -> None:
        self._history_stream.reconnect(generation)

    def _on_history_stream_retry(self) -> None:
        self._history_stream.on_reconnect_timeout()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._tray_controller.handle_close_event(event)

    def _begin_exit(self) -> None:
        self._runtime_controller._begin_exit()

    def _on_exit_tunnel_stopped(self) -> None:
        self._runtime_controller._on_exit_tunnel_stopped()

    def _on_exit_timeout(self) -> None:
        self._runtime_controller._on_exit_timeout()

    def _finish_exit(self) -> None:
        self._runtime_controller._finish_exit()

    def _abort_codex_update_probe(self) -> None:
        abort_update = getattr(self._codex_update_probe, "abort", None)
        if callable(abort_update):
            abort_update()

    def _cleanup_view_resources(self) -> None:
        if self._usage_history_window is not None:
            self._usage_history_window.close()
        if self.tray_icon is not None:
            try:
                self.tray_icon.hide()
                delete_later = getattr(self.tray_icon, "deleteLater", None)
                if callable(delete_later):
                    delete_later()
            except Exception:
                pass

    def _show_restart_failure(self) -> None:
        QMessageBox.warning(
            self,
            tr("Settings"),
            tr("Console could not restart. Launch it again to apply the validated settings."),
        )
