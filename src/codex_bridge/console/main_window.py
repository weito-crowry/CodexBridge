from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic, time
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from PySide6.QtCore import QTimer

from PySide6.QtCore import QProcess as QProcess
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QIcon,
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

from . import main_window_runtime_binding as runtime_callbacks
from . import main_window_usage_access as usage_access
from . import main_window_view_callbacks as view_callbacks
from .account_auth_controller import (
    AccountAuthClientPort as AccountAuthClientPort,
)
from .account_auth_controller import (
    AccountAuthController,
    AccountAuthPresentation,
)
from .account_auth_controller import (
    AccountAuthPorts as AccountAuthPorts,
)
from .account_auth_widget import AccountAuthPanel
from .api_client import ApiClient
from .api_error_presentation import format_api_error as format_api_error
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
from .bulk_thread_naming import (
    BulkThreadNamingController,
)
from .bulk_thread_naming import (
    BulkThreadNamingPorts as BulkThreadNamingPorts,
)
from .codex_links import open_codex_uri
from .codex_probe_controller import CodexProbeController
from .codex_resolver import (
    CodexResolution,
    CodexVersionProbe,
)
from .codex_update_controller import (
    CodexUpdateController,
)
from .codex_update_controller import (
    CodexUpdatePorts as CodexUpdatePorts,
)
from .codex_update_controller import (
    CodexUpdatePresentation as CodexUpdatePresentation,
)
from .codex_updates import CodexUpdateInfo as CodexUpdateInfo
from .codex_updates import CodexUpdateProbe
from .common.activity_state import ActivityState
from .common.approval_binding import ApprovalControlBinding
from .common.approval_controller import ApprovalContext, ApprovalController
from .common.runtime import (
    RuntimeController,
    RuntimeControllerAlias,
    RuntimeSessionAlias,
    RuntimeTimerAlias,
    can_display_control_token,
)
from .common.runtime import (
    RuntimeExitCallbacks as RuntimeExitCallbacks,
)
from .common.runtime import (
    RuntimeViewCallbacks as RuntimeViewCallbacks,
)
from .common.runtime_binding import (
    RuntimeBinding,
)
from .common.runtime_binding import (
    bind_runtime_services as bind_runtime_services,
)
from .common.thread_list_activity import (
    ThreadListActivityCoordinator,
)
from .common.thread_list_activity import (
    ThreadListProjection as ThreadListProjection,
)
from .common.thread_session import ThreadSession
from .common.ui_version import UIVersion
from .composer_adapter import create_composer_view_adapter as create_composer_view_adapter
from .config import ConsoleConfig
from .control_token_dialog import ControlTokenDialog
from .diagnostics import DiagnosticsReader
from .diagnostics_panel import (
    DiagnosticsPanelController,
)
from .diagnostics_panel import (
    DiagnosticsPanelPorts as DiagnosticsPanelPorts,
)
from .diagnostics_panel import (
    DiagnosticsTimerPort as DiagnosticsTimerPort,
)
from .diagnostics_panel import (
    QtDiagnosticsPanelView as QtDiagnosticsPanelView,
)
from .external_running_threads import ExternalThreadMonitor as ExternalThreadMonitor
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
from .i18n import initialize_language, tr
from .main_window_control_events import (
    apply_control_failure,
    apply_control_success,
    connect_client,
    connect_runtime,
    resolve_approval,
)
from .main_window_feature_binding import (
    bind_v1_diagnostics_panel,
    bind_v1_settings_features,
    bind_v1_usage_services,
    bind_v1_usage_view,
    bind_v1_workflow_and_update,
)
from .main_window_history_binding import (
    bind_v1_history_pipeline,
    bind_v1_selection_state,
    bind_v1_thread_services,
)
from .main_window_layout import build_main_window_ui
from .notification_controller import NotificationController
from .project_folder_actions import (
    ProjectFolderActionsController,
    open_project_folder_location,
    open_project_terminal_location,
)
from .project_folder_actions import (
    ProjectFolderActionsPorts as ProjectFolderActionsPorts,
)
from .project_names import read_local_project_names
from .runtime_ui import RuntimeUiPresenter
from .runtime_ui import runtime_state_display as runtime_state_display
from .selection_read_binding import SelectionReadBinding
from .settings_actions import SettingsActionController, SettingsActionState
from .settings_view_binding import AccountAuthView as AccountAuthView
from .settings_view_binding import SettingsViewBinding
from .thread_interactions import ThreadInteractionController
from .thread_state_observations import (
    classify_activity_thread_status as classify_activity_thread_status,
)
from .thread_state_observations import (
    observe_runtime_thread_status as _runtime_thread_status_observation,
)
from .timer_bootstrap import build_console_timers
from .tray_controller import (
    TrayController,
    TrayState,
)
from .tray_controller import (
    TrayControllerPorts as TrayControllerPorts,
)
from .tunnel_supervisor import TunnelSupervisor, tunnel_state_label
from .usage_history import (
    default_usage_history_path,
    record_usage_sample,
)
from .usage_history_window import UsageHistoryWindow
from .usage_presentation import (
    UsageHistoryWindowPort as UsageHistoryWindowPort,
)
from .usage_presentation import (
    UsagePresentation as UsagePresentation,
)
from .usage_presentation import (
    UsagePresentationController,
)
from .usage_presentation import (
    UsagePresentationPorts as UsagePresentationPorts,
)
from .usage_requests import (
    UsageRequestCoordinator,
)
from .usage_requests import (
    UsageRequestPorts as UsageRequestPorts,
)
from .usage_requests import (
    UsageTimerPort as UsageTimerPort,
)
from .usage_shortcut_label import UsageShortcutLabel
from .usage_snapshots import (
    UsageSnapshotPorts as UsageSnapshotPorts,
)
from .usage_snapshots import (
    UsageSnapshotStore,
)
from .usage_snapshots import (
    UsageSnapshotTimerPort as UsageSnapshotTimerPort,
)
from .usage_view_binding import UsagePresentationViewBinding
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
    account_auth_panel: AccountAuthPanel
    account_auth_login_button: QPushButton
    account_auth_device_button: QPushButton
    account_auth_cancel_button: QPushButton
    account_auth_refresh_button: QPushButton
    status_dialog: QDialog
    _appearance_menu: QMenu
    _appearance_actions: dict[str, QAction]
    _appearance_controller: AppearanceController
    _appearance_settings: QSettings
    _workflow_management_controller: WorkflowManagementV1Adapter
    _settings_controller: SettingsActionController
    _settings_action_state: SettingsActionState
    _settings_view_binding: SettingsViewBinding
    _account_auth_controller: AccountAuthController
    _notification_controller: NotificationController
    _diagnostics_panel: DiagnosticsPanelController
    _codex_update_controller: CodexUpdateController
    _runtime_binding: RuntimeBinding
    _runtime_ui: RuntimeUiPresenter
    _tray_controller: TrayController
    _usage_presentation: UsagePresentationController
    _usage_snapshot_store: UsageSnapshotStore
    _usage_requests: UsageRequestCoordinator
    _usage_view_binding: UsagePresentationViewBinding
    _selection_read_binding: SelectionReadBinding
    _history_timeline: HistoryTimelineState
    _activity_state: ActivityState
    _approval_controller: ApprovalController
    _approval_binding: ApprovalControlBinding
    _external_running_threads: dict[str, dict[str, object]]
    _external_thread_monitor: Any | None
    _thread_list_activity: ThreadListActivityCoordinator
    _thread_interactions: ThreadInteractionController
    _api_result_dispatcher: ApiResultDispatcher
    _bulk_thread_naming: BulkThreadNamingController
    _history_requests: HistoryRequestCoordinator
    _history_stream: HistoryStreamCoordinator
    _selection_result_controller: SelectionResultController
    _composer_adapter: Any
    _composer_controller: Any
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
        bind_v1_selection_state(self)
        bind_v1_usage_services(self)
        self.setWindowTitle("CodexBridge Console")
        self._build_ui()
        self.thread_pane.set_thread_statuses(self._thread_session.snapshot().thread_turn_statuses)
        bind_v1_usage_view(self)
        install_appearance(self, appearance_settings, appearance_system_scheme_getter)
        bind_v1_settings_features(
            self,
            create_message_dialog=lambda: QMessageBox(self),
        )
        self._global_stream_generation = 1
        self._global_stream_retries = 0
        self._global_stream_retry_initial_ms = 1_500
        self._global_stream_retry_max_ms = 30_000
        self._set_initial_size()
        self._restore_window_geometry()
        self._build_timers()
        runtime_callbacks.bind_v1_runtime_services(
            self,
            generate_control_token=lambda: token_urlsafe(32),
            clock=monotonic,
        )
        bind_v1_thread_services(
            self,
            enable_external_thread_monitor=enable_external_thread_monitor,
            external_thread_monitor=external_thread_monitor,
            read_project_names=lambda: read_local_project_names(),
            observe_thread_status=_runtime_thread_status_observation,
            open_folder=open_project_folder_location,
            open_terminal=open_project_terminal_location,
        )
        bind_v1_diagnostics_panel(self)
        self._connect_client()
        bind_v1_workflow_and_update(self)
        bind_v1_history_pipeline(self)
        self._connect_runtime()
        runtime_callbacks.bind_v1_tray_and_runtime_view(self)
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
    def _settings_actions(self) -> dict[str, QAction]:
        return cast(dict[str, QAction], self._settings_view_binding.actions)

    @property
    def _apply_pending_settings_action(self) -> QAction | None:
        return cast(QAction | None, self._settings_view_binding.apply_pending_action)

    @property
    def _control_token_dialog(self) -> ControlTokenDialog | None:
        return self._settings_view_binding.control_token_dialog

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

    def _restore_window_geometry(self) -> None:
        geometry = self._appearance_settings.value("console/v1/geometry")
        if geometry is not None:
            try:
                self.restoreGeometry(geometry)
            except (RuntimeError, TypeError):
                pass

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
        self._settings_view_binding.show_status()

    def _render_account_auth_presentation(self, presentation: AccountAuthPresentation) -> None:
        self._settings_view_binding.render_account_auth(presentation)

    def _show_workflow_management_dialog(self) -> None:
        self._workflow_management_controller.show()

    def _notify_workflow_readiness(self) -> None:
        controller = getattr(self, "_workflow_management_controller", None)
        if controller is not None:
            controller.notify_readiness_changed()

    def _show_notification_settings(self) -> None:
        self._settings_view_binding.show_notification_settings()

    def _can_display_control_token(self) -> bool:
        return can_display_control_token(
            runtime_state=self._runtime_state,
            bridge_ready=self._bridge_ready,
            app_server_ready=self._app_server_ready,
            managed_launch=self._detached_launch_started,
            token=self._control_token,
            transitioning=self._bridge_transition,
            closing=self._closing,
        )

    def _is_control_token_current(self, token: str) -> bool:
        return self._settings_view_binding.control_token_is_current(token)

    def _update_control_token_action(self) -> None:
        self._settings_view_binding.update_control_token_action()

    def _show_control_token_dialog(self) -> None:
        self._settings_view_binding.show_control_token_dialog()

    def _forget_control_token_dialog(self, dialog: ControlTokenDialog) -> None:
        self._settings_view_binding.forget_control_token_dialog(dialog)

    def _install_settings_menu(self) -> None:
        self._settings_view_binding.install_menu()

    def _active_config_path(self) -> Path | None:
        return self._settings_view_binding.active_config_path()

    def _open_settings_file(self) -> None:
        self._settings_view_binding.open_settings_file()

    def _open_settings_folder(self) -> None:
        self._settings_view_binding.open_settings_folder()

    def _settings_change_names(self, candidate: ConsoleConfig) -> tuple[str, ...]:
        return self._settings_view_binding.settings_change_names(candidate)

    def _reload_configuration(self) -> None:
        self._settings_view_binding.reload_configuration()

    def _apply_pending_configuration(self) -> None:
        self._settings_view_binding.apply_pending_configuration()

    def _confirm_pending_configuration(self, candidate: ConsoleConfig) -> bool:
        return self._settings_view_binding.confirm_pending_configuration(candidate)

    def _request_settings_restart(self, _candidate: ConsoleConfig) -> None:
        self._settings_view_binding.request_settings_restart()

    def _confirm_ui_version_restart(self) -> bool:
        return self._settings_view_binding.confirm_ui_version_restart()

    def _show_ui_version_save_error(self) -> None:
        self._settings_view_binding.show_ui_version_save_error()

    def _request_ui_version_restart(self, arguments: list[str]) -> None:
        self._settings_view_binding.request_ui_version_restart(arguments)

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

    _update_bridge_controls = runtime_callbacks.update_bridge_controls
    _sync_bridge_controls = runtime_callbacks.sync_bridge_controls
    _sync_tunnel_controls = runtime_callbacks.sync_tunnel_controls
    _start_tunnel = runtime_callbacks.start_tunnel
    _stop_tunnel = runtime_callbacks.stop_tunnel
    _restart_tunnel = runtime_callbacks.restart_tunnel
    _sync_empty_state = runtime_callbacks.sync_empty_state
    _set_unavailable_state = runtime_callbacks.set_unavailable_state

    def refresh(self) -> None:
        self._request_health()
        self._request_threads()
        if self._selected_thread_id is not None:
            self._request_snapshot(self._selection_generation)

    def _apply_codex_resolution(self, resolution: CodexResolution) -> None:
        self._runtime_controller._apply_codex_resolution(resolution)

    _present_codex_resolution = view_callbacks.present_codex_resolution

    _present_codex_status = view_callbacks.present_codex_status

    def _apply_codex_probe_error(self, _message: str) -> None:
        self._codex_probe_controller.apply_failure()

    _render_codex_update_presentation = view_callbacks.render_codex_update_presentation

    _confirm_codex_update_install = view_callbacks.confirm_codex_update_install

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

    _present_runtime_state = view_callbacks.present_runtime_state

    _request_usage = usage_access.request_usage
    _usage_ready = usage_access.usage_ready_property
    _usage = usage_access.usage_property
    _usage_refresh_error = usage_access.usage_refresh_error_property
    _usage_sequence_active = usage_access.usage_sequence_active_property
    _usage_attempts = usage_access.usage_attempts_property
    _usage_request_in_flight = usage_access.usage_request_in_flight_property
    _usage_request_mode = usage_access.usage_request_mode_property
    _usage_snapshots = usage_access.usage_snapshots_property
    _pending_usage_snapshot_turns = usage_access.pending_usage_snapshot_turns_property
    _usage_snapshot_request_turns = usage_access.usage_snapshot_request_turns_property
    _begin_usage_sequence = usage_access.begin_usage_sequence
    _invalidate_usage_sequence = usage_access.invalidate_usage_sequence
    _start_usage_request = usage_access.start_usage_request
    _on_usage_initial_timeout = usage_access.on_usage_initial_timeout
    _on_usage_retry_timeout = usage_access.on_usage_retry_timeout
    _on_usage_poll_timeout = usage_access.on_usage_poll_timeout
    _start_usage_snapshot_timer = usage_access.start_usage_snapshot_timer
    _schedule_turn_usage_snapshot = usage_access.schedule_turn_usage_snapshot
    _on_turn_usage_snapshot_timeout = usage_access.on_turn_usage_snapshot_timeout
    _finish_turn_usage_snapshot = usage_access.finish_turn_usage_snapshot
    _apply_usage = usage_access.apply_usage
    _apply_usage_failure = usage_access.apply_usage_failure

    _render_usage_presentation = view_callbacks.render_usage_presentation

    _render_usage_status = view_callbacks.render_usage_status

    def _record_usage_history(self) -> None:
        self._usage_presentation.record_usage_history(
            captured_at_epoch=time(),
            record_sample=record_usage_sample,
        )

    _sync_overall_status = runtime_callbacks.sync_overall_status
    _update_start_button = runtime_callbacks.update_start_button
    _update_lifecycle_controls = runtime_callbacks.update_lifecycle_controls
    _can_start_bridge = runtime_callbacks.can_start_bridge
    _maybe_auto_start_bridge = runtime_callbacks.maybe_auto_start_bridge
    _retry_now = runtime_callbacks.retry_now
    _restart_codexbridge = runtime_callbacks.restart_codexbridge
    _schedule_managed_bridge_retry = runtime_callbacks.schedule_managed_bridge_retry
    _on_bridge_start_retry_timeout = runtime_callbacks.on_bridge_start_retry_timeout
    _start_bridge = runtime_callbacks.start_bridge
    _launch_bridge = runtime_callbacks.launch_bridge
    _request_launch_readiness = runtime_callbacks.request_launch_readiness
    _on_readiness_tick = runtime_callbacks.on_readiness_tick
    _apply_launch_health = runtime_callbacks.apply_launch_health
    _apply_launch_status = runtime_callbacks.apply_launch_status
    _on_launch_readiness_timeout = runtime_callbacks.on_launch_readiness_timeout
    _finish_launch_if_ready = runtime_callbacks.finish_launch_if_ready
    _restore_restarted_tunnel = runtime_callbacks.restore_restarted_tunnel
    _bridge_control_allowed = runtime_callbacks.bridge_control_allowed
    _tunnel_owned_running = runtime_callbacks.tunnel_owned_running
    _stop_bridge = runtime_callbacks.stop_bridge
    _restart_bridge = runtime_callbacks.restart_bridge
    _begin_bridge_transition = runtime_callbacks.begin_bridge_transition
    _on_bridge_transition_started = runtime_callbacks.on_bridge_transition_started
    _on_tunnel_stopped_for_bridge = runtime_callbacks.on_tunnel_stopped_for_bridge
    _request_bridge_shutdown = runtime_callbacks.request_bridge_shutdown

    def _apply_control_success(self, key: str) -> None:
        apply_control_success(self, key)

    def _apply_control_failure(self, key: str, message: str) -> None:
        apply_control_failure(self, key, message)

    _maybe_finish_stop_confirmation = runtime_callbacks.maybe_finish_stop_confirmation
    _begin_stop_confirmation = runtime_callbacks.begin_stop_confirmation
    _on_stop_confirmation_tick = runtime_callbacks.on_stop_confirmation_tick
    _on_stop_confirmation_confirmed = runtime_callbacks.on_stop_confirmation_confirmed
    _on_stop_confirmation_timed_out = runtime_callbacks.on_stop_confirmation_timed_out
    _confirm_bridge_stopped = runtime_callbacks.confirm_bridge_stopped
    _apply_runtime_observation = runtime_callbacks.apply_runtime_observation
    _record_bridge_status_observation = runtime_callbacks.record_bridge_status_observation
    _recover_bridge_after_loss = runtime_callbacks.recover_bridge_after_loss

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

    _render_external_running_threads = view_callbacks.render_external_running_threads

    _render_thread_list_projection = view_callbacks.render_thread_list_projection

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
        return open_project_folder_location(folder)

    @staticmethod
    def _open_project_terminal_location(folder: str) -> bool:
        return open_project_terminal_location(folder)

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

    _apply_items = view_callbacks.apply_items

    _render_timeline = view_callbacks.render_timeline

    _apply_status = view_callbacks.apply_status

    def _set_thread_active(self, thread_id: str, active: bool) -> None:
        self._thread_session.set_thread_active(thread_id, active)

    _update_thread_activity = view_callbacks.update_thread_activity

    load_older = view_callbacks.load_older

    _apply_json_error = view_callbacks.apply_json_error

    _apply_activity = view_callbacks.apply_activity

    def _sync_approval_controls(self) -> None:
        self.activity_pane.set_control_available(self._approval_context().control_available)

    _observe_approval_resolved_activity = view_callbacks.observe_approval_resolved_activity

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
        try:
            self._appearance_settings.setValue("console/v1/geometry", self.saveGeometry())
            self._appearance_settings.sync()
        except (RuntimeError, TypeError):
            pass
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

    def _show_console_restart_failure(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.warning(
            self,
            tr("Restart Console"),
            tr("Console could not restart. The current Console is still running."),
        )
