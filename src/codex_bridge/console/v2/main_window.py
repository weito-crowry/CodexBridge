from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QSettings
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QSystemTrayIcon,
    QToolButton,
    QWidget,
)

from .. import usage_history
from ..account_auth_controller import (
    AccountAuthClientPort,
    AccountAuthController,
    AccountAuthPorts,
)
from ..account_auth_widget import AccountAuthDialog, AccountAuthPanel
from ..activity_pane import ActivityPane
from ..api_client import ApiClient
from ..api_error_presentation import format_api_error
from ..appearance import install_appearance
from ..bulk_thread_naming import BulkThreadNamingController, BulkThreadNamingPorts
from ..codex_links import open_codex_uri
from ..codex_resolver import CodexResolution
from ..codex_updates import CodexUpdateProbe
from ..common.activity_state import ActivityState
from ..common.approval_binding import ApprovalControlBinding
from ..common.approval_controller import ApprovalContext, ApprovalController
from ..common.runtime import (
    RuntimeController,
    RuntimeExitCallbacks,
    RuntimeViewCallbacks,
    can_display_control_token,
)
from ..common.runtime_binding import bind_runtime_services
from ..common.thread_list_activity import (
    ThreadListActivityCoordinator,
    ThreadListProjection,
)
from ..common.thread_selection import ThreadSelectionController
from ..common.thread_session import ThreadSession
from ..common.ui_version import UIVersion
from ..composer_adapter import (
    ask_full_access,
    create_composer_widget_binding,
    find_thread_item,
)
from ..composer_controller import (
    ComposerController,
    ComposerState,
    ControlContext,
    SelectionContext,
)
from ..composer_widget import ComposerWidget
from ..config import ConsoleConfig
from ..diagnostics import DiagnosticsReader
from ..diagnostics_panel import DiagnosticsReaderPort, DiagnosticsTimerPort
from ..history_requests import HistoryRequestContext, HistoryRequestCoordinator
from ..history_results import SelectionResultController
from ..history_stream import HistoryStreamContext, HistoryStreamCoordinator
from ..history_timeline import HistoryTimelineState
from ..i18n import initialize_language, tr
from ..notification_controller import NotificationController
from ..project_folder_actions import (
    ProjectFolderActionsController,
    ProjectFolderActionsPorts,
    open_project_folder_location,
    open_project_terminal_location,
)
from ..project_names import read_local_project_names
from ..selection_read_binding import SelectionReadBinding
from ..settings_actions import SettingsActionController, SettingsActionState
from ..settings_view_binding import AccountAuthView, SettingsViewBinding
from ..thread_interactions import ThreadInteractionOperations, ThreadInteractionPorts
from ..thread_list_pane import ThreadListPane
from ..thread_state_observations import observe_runtime_thread_status
from ..timer_bootstrap import RuntimeTimerCallbacks, build_runtime_timers
from ..tray_controller import TrayController, TrayControllerPorts, TrayState
from ..widget_helpers import copy_to_clipboard
from ..widgets import HistoryPane
from .codex_update_feature import V2CodexUpdateFeature
from .diagnostics_feature import V2DiagnosticsFeature
from .pending_approval import ExecutionDetailsDialog, PendingApprovalWidget
from .runtime_feature import V2RuntimeFeature
from .selected_read_presentation import SelectedReadPresentation
from .shell import ConsoleV2Shell
from .usage_feature import V2UsageFeature
from .workflow_management import WorkflowV2Feature

_EXIT_TIMEOUT_SECONDS = 12.0
_LOGGER = logging.getLogger(__name__)


def _ignore_runtime_callback(*_args: object) -> None:
    return


class MainWindow(QMainWindow):
    """V2 shell over the shared Console runtime and thread-list services."""

    _appearance_menu: QMenu
    _account_auth_controller: AccountAuthController
    _account_auth_panel: AccountAuthPanel
    _account_auth_view: AccountAuthView
    _codex_update_probe: CodexUpdateProbe
    _diagnostics_reader: DiagnosticsReaderPort
    _settings_controller: SettingsActionController
    _settings_view_binding: SettingsViewBinding

    def __init__(
        self,
        config: ConsoleConfig,
        parent: QWidget | None = None,
        *,
        api_client: Any | None = None,
        runtime_controller: RuntimeController | None = None,
        appearance_settings: QSettings | None = None,
        appearance_system_scheme_getter: Callable[[], object] | None = None,
        ui_version: UIVersion = "v2",
        enable_external_thread_monitor: bool = False,
        tray_factory: Callable[[QWidget], Any] | None = None,
        tray_available: bool | None = None,
        quit_application: Callable[[], None] | None = None,
        usage_history_path: Path | None = None,
        diagnostics_reader: DiagnosticsReaderPort | None = None,
        codex_update_probe: CodexUpdateProbe | None = None,
    ) -> None:
        super().__init__(parent)
        del enable_external_thread_monitor
        settings = (
            appearance_settings
            if appearance_settings is not None
            else QSettings("CodexBridge", "Console")
        )
        initialize_language(settings)
        if runtime_controller is not None:
            client = api_client if api_client is not None else runtime_controller.api_client
            if client is not runtime_controller.api_client:
                raise ValueError("V2 MainWindow and RuntimeController must share one ApiClient")
        else:
            client = api_client if api_client is not None else ApiClient(config.base_url, self)
            runtime_controller = RuntimeController(config, client, parent=self)

        self._config = config
        self._appearance_settings = settings
        self._runtime_controller = runtime_controller
        self._client = client
        self._ui_version = ui_version
        self._diagnostics_reader = diagnostics_reader or DiagnosticsReader()
        self._codex_update_probe = (
            codex_update_probe if codex_update_probe is not None else CodexUpdateProbe(parent=self)
        )
        self._usage_history_path = (
            usage_history.default_usage_history_path()
            if usage_history_path is None
            else usage_history_path
        )
        self._settings_action_state = SettingsActionState(
            active_config=config,
            explicit_overrides=dict(config.explicit_overrides),
        )
        self._tray_available = (
            QSystemTrayIcon.isSystemTrayAvailable() if tray_available is None else tray_available
        )
        self._quit_application = quit_application or self._quit_qapplication
        self._tray_state = TrayState()
        self._thread_session = ThreadSession()
        self._global_stream_generation = 1
        self._global_stream_retries = 0
        self._last_selected_thread_name_id: str | None = None
        self._last_selected_thread_name = ""
        self._selected_detail_name_id: str | None = None
        self._selected_detail_name = ""
        self._renamed_thread_names: dict[str, str] = {}
        self._thread_context_cwd = ""
        self._history_timeline = HistoryTimelineState()
        self._activity_state = ActivityState()
        self._approval_controller = ApprovalController()
        self._latest_activity_snapshot: Mapping[str, object] | None = None
        self._selected_status_usable = False
        self._selection_read_binding = SelectionReadBinding(
            self._client,
            self._thread_session,
            bridge_generation=lambda: self._runtime_controller._bridge_generation,
            is_closing=lambda: self._runtime_controller._closing,
            allow_untracked_responses=False,
        )
        application = QApplication.instance()
        if isinstance(application, QApplication):
            self.setWindowIcon(application.windowIcon())

        self.setWindowTitle("CodexBridge Console")
        self.setMinimumSize(360, 320)
        self._build_ui()
        self._selected_read_presentation = SelectedReadPresentation(
            self._thread_session,
            self._history_timeline,
            self._history_pane,
            self._history_status_label,
            is_closing=lambda: self._runtime_controller._closing,
        )
        self._approval_binding = ApprovalControlBinding(
            controller=self._approval_controller,
            context_provider=self._approval_context,
            token_provider=lambda: self._runtime_controller._control_token,
            post_approval=lambda token, request_id, decision, key: (
                self._client.post_control_approval(
                    token,
                    request_id=request_id,
                    decision=decision,
                    key=key,
                )
            ),
            refresh_controls=self._sync_approval_controls,
            request_status=self._request_selected_status,
        )
        install_appearance(self, settings, appearance_system_scheme_getter)
        self._create_account_settings_binding()
        self._install_settings_menu()
        self._restore_window_state()
        self._restore_navigation_state()

        build_runtime_timers(
            self._runtime_controller,
            RuntimeTimerCallbacks(
                request_health=self._request_health,
                request_threads=self._request_threads,
                request_selected_status=self._request_selected_status,
                request_selected_history=self._request_selected_history,
                global_stream_retry=self._retry_global_stream,
                selected_stream_retry=self._on_history_stream_retry,
                readiness_tick=self._runtime_controller._on_readiness_tick,
                bridge_start_retry_timeout=self._on_bridge_start_retry_timeout,
                usage_initial_timeout=self._on_usage_initial_timeout,
                usage_retry_timeout=self._on_usage_retry_timeout,
                usage_poll_timeout=self._on_usage_poll_timeout,
                turn_usage_snapshot_timeout=self._on_turn_usage_snapshot_timeout,
                codex_update_auto_timeout=self._on_codex_update_auto_timeout,
                diagnostics_timeout=self._on_diagnostics_timeout,
                stop_confirmation_tick=self._runtime_controller._on_stop_confirmation_tick,
                exit_timeout=self._runtime_controller._on_exit_timeout,
                signal_tick=self._runtime_controller._on_signal_tick,
            ),
            exit_timeout_seconds=_EXIT_TIMEOUT_SECONDS,
            start_background_polling=False,
        )
        timers = self._runtime_controller.timers
        if timers is None:
            raise RuntimeError("V2 RuntimeTimerCollection was not initialized")
        self._timers = timers
        self._diagnostics_feature = V2DiagnosticsFeature(
            self,
            reader=self._diagnostics_reader,
            timer=cast(DiagnosticsTimerPort, self._timers.diagnostics_timer),
            is_closing=lambda: self._runtime_controller._closing,
        )
        self._codex_update_feature = V2CodexUpdateFeature(
            self,
            probe=self._codex_update_probe,
            runtime=self._runtime_controller,
            auto_timer=self._timers.codex_update_auto_timer,
            confirm_parent=self,
        )
        self._usage_feature = V2UsageFeature(
            parent=self,
            client=self._client,
            runtime=self._runtime_controller,
            timers=self._timers,
            history_database_path=self._usage_history_path,
            settings=self._appearance_settings,
            appearance=lambda: getattr(
                getattr(self, "_appearance_controller", None), "theme", None
            ),
            status_label=self._shell.header.usage_status_label,
            detail_label=self._shell.header.usage_detail_label,
            selected_thread_id=lambda: self._thread_session.selected_thread_id,
            has_timeline_entry_for_turns=lambda turn_ids: any(
                entry.turn_id in turn_ids for entry in self._history_timeline.entries
            ),
            render_timeline=self._render_timeline,
        )
        self._usage_presentation = self._usage_feature.presentation_controller
        self._runtime_binding = bind_runtime_services(
            self._runtime_controller,
            apply_codex_probe_failure=self._runtime_controller._apply_codex_probe_error,
        )
        self._thread_list_activity = ThreadListActivityCoordinator(
            self._client,
            self._thread_session,
            is_closing=lambda: self._runtime_controller._closing,
            stream_generation=lambda: self._global_stream_generation,
            has_external_thread_monitor=lambda: False,
            start_retry_timer=lambda delay_ms: self._timers.global_stream_retry_timer.start(
                delay_ms
            ),
            stop_retry_timer=self._timers.global_stream_retry_timer.stop,
            render_thread_list=self._render_thread_list_projection,
            render_external_running_threads=self._render_external_running_threads,
            update_thread_activity=self._update_thread_activity,
            notify_activity=lambda activity: self._notification_controller.handle_activity(
                activity
            ),
            observe_thread_status=self._observe_thread_status,
            read_project_names=lambda: read_local_project_names(),
            can_render_thread_list=lambda: self._page_stack.currentIndex() == 0,
            retry_count_changed=lambda count: setattr(self, "_global_stream_retries", count),
        )
        self._connect_runtime()
        self._build_tray(tray_factory)
        self._notification_controller = NotificationController(
            self._appearance_settings,
            show_message=self._show_notification,
            is_window_active=self.isActiveWindow,
            activate_console=self._tray_controller.show_console,
            play_sound=self._play_notification_sound,
        )
        self._history_requests = HistoryRequestCoordinator(
            self._selection_read_binding,
            self._timers.history_refresh_timer,
        )
        self._history_stream = HistoryStreamCoordinator(
            context_provider=self._history_stream_context,
            apply_status_snapshot=self._apply_activity_snapshot,
            accept_activity=self._accept_selected_activity,
            set_error=self._set_history_bottom_error,
            observe_approval_resolved=self._observe_approval_resolved_activity,
            set_stream_status=self._history_stream_status_label.setText,
            set_bottom_status=self._bottom_status_label.setText,
            request_selected_status=self._request_selected_status,
            schedule_selected_history_refresh=self._schedule_selected_history_refresh,
            set_thread_active=self._set_thread_active,
            update_thread_activity=self._update_thread_activity,
            schedule_turn_usage_snapshot=self._usage_feature.schedule_turn_snapshot,
            sync_approval_controls=self._sync_approval_controls,
            start_stream=self._client.start_stream,
            reconnect_timer=self._timers.selected_stream_retry_timer,
        )
        self._selection_result_controller = SelectionResultController(
            self._thread_session,
            self._history_timeline,
            apply_items=lambda payload, prepend, live_refresh: self._apply_items(
                payload, prepend=prepend, live_refresh=live_refresh
            ),
            apply_status=self._apply_selected_status,
            update_thread_activity=self._update_thread_activity,
            render_timeline=self._render_timeline,
            finish_request=self._finish_history_request,
            format_error=format_api_error,
            set_bottom_error=self._bottom_status_label.setText,
            set_history_error=self._set_initial_history_error,
            status_request_failed=self._on_selected_status_failed,
            apply_detail=self._apply_selected_detail,
            set_detail_error=self._set_detail_error,
            set_live_history_error=self._set_live_history_error,
            record_read_success=self._record_selected_read_success,
            record_read_error=self._record_selected_read_error,
        )
        self._thread_selection_controller = ThreadSelectionController(
            self._thread_session,
            reset_history_requests=self._history_requests.reset,
            reset_history_stream=self._history_stream.reset_selection,
            reset_history_timeline=self._reset_history_timeline,
            abort_selection_requests=self._selection_read_binding.abort_selection_requests,
            stop_selected_stream=self._client.stop_stream,
            stop_status_timer=self._timers.selected_status_timer.stop,
            show_empty_state=self._show_empty_selection,
            show_loading_state=self._show_loading_selection,
            start_status_timer=self._timers.selected_status_timer.start,
            request_snapshot=self._request_snapshot,
            selection_committed=self._on_selection_committed,
        )
        self._selection_read_binding.set_bridge_generation_changed_handler(
            self._on_selection_bridge_generation_changed
        )
        self._connect_selected_history_stream()
        self._connect_global_activity()
        self._composer_controller = ComposerController(
            self._client,
            allowed_roots=self._config.allowed_roots,
            selection_context=self._composer_selection_context,
            control_context=self._composer_control_context,
            thread_lookup=self._thread_pane._thread_for_id,
            refresh_threads=self._request_threads,
            refresh_selected_status=self._request_selected_status,
            request_thread_selection=self._request_thread_selection,
            full_access_confirmation=lambda: ask_full_access(self._composer_widget),
            activity_is_current=self._history_stream.is_current_activity,
            process_selected_status_signals=False,
            parent=self,
        )
        self._composer_binding = create_composer_widget_binding(
            self._composer_widget, self._composer_controller, parent=self
        )
        self._composer_controller.state_changed.connect(self._sync_composer_workspace)
        self._sync_composer_workspace(self._composer_controller.state)
        self._thread_page.new_thread_requested.connect(
            self._composer_controller.start_new_thread_from_selection
        )
        self._shell.new_action_requested.connect(self._route_new_action)
        self._thread_interaction_operations = ThreadInteractionOperations(
            ThreadInteractionPorts(
                client=self._client,
                parent=self,
                thread_name=self._thread_pane.thread_name,
                update_thread_name=self._update_thread_name,
                open_uri=open_codex_uri,
                report_status=self._bottom_status_label.setText,
                copy_to_clipboard=copy_to_clipboard,
            )
        )
        self._bulk_thread_naming = BulkThreadNamingController(
            BulkThreadNamingPorts(
                client=self._client,
                parent=self,
                load_untitled_threads=self._thread_pane.loaded_untitled_threads,
                request_threads=self._request_threads,
            )
        )
        self._thread_pane.thread_rename_requested.connect(
            self._thread_interaction_operations.rename_thread
        )
        self._thread_pane.thread_open_requested.connect(
            self._thread_interaction_operations.open_thread_in_codex
        )
        self._thread_pane.thread_copy_requested.connect(
            self._thread_interaction_operations.copy_thread_content
        )
        self._thread_pane.bulk_thread_naming_requested.connect(
            self._bulk_thread_naming.open_preview
        )
        self._bind_runtime_view()
        self._bind_runtime_exit()
        self._composer_controller.sync_bridge_ownership()
        self._runtime_controller._codex_probe_controller.attach(
            self._runtime_controller.codex_probe
        )
        self._runtime_controller.codex_probe.start()
        self._request_health()
        self._timers.thread_timer.start()
        self._request_threads()
        self._thread_list_activity.start_global_stream()

    @property
    def page_stack(self) -> QStackedWidget:
        return self._page_stack

    @property
    def _workflow_page(self) -> QWidget:
        return self._shell.workflow_page

    @property
    def thread_button(self) -> QPushButton:
        return self._thread_button

    @property
    def workflow_button(self) -> QPushButton:
        return self._workflow_button

    @property
    def connection_status_label(self) -> QToolButton:
        return self._connection_status_label

    @property
    def history_status_label(self) -> QLabel:
        return self._history_status_label

    @property
    def _usage_history_window(self) -> Any | None:
        usage_feature = getattr(self, "_usage_feature", None)
        return usage_feature.history_window if usage_feature is not None else None

    @property
    def navigation_splitter(self) -> QSplitter:
        return self._navigation_splitter

    @property
    def navigation_stack(self) -> QStackedWidget:
        return self._navigation_stack

    @property
    def navigation_toggle_button(self) -> QToolButton:
        return self._navigation_toggle_button

    @property
    def new_action_button(self) -> QPushButton:
        return self._new_action_button

    @property
    def thread_pane(self) -> ThreadListPane:
        return self._thread_pane

    @property
    def thread_title_label(self) -> QLabel:
        return self._thread_title_label

    @property
    def thread_status_label(self) -> QLabel:
        return self._thread_status_label

    @property
    def thread_presence_label(self) -> QLabel:
        return self._thread_presence_label

    @property
    def thread_load_status_label(self) -> QLabel:
        return self._thread_load_status_label

    @property
    def thread_session(self) -> ThreadSession:
        return self._thread_session

    @property
    def _selected_read_errors(self) -> dict[str, str]:
        return self._selected_read_presentation.errors

    @property
    def thread_list_activity(self) -> ThreadListActivityCoordinator:
        return self._thread_list_activity

    @property
    def history_pane(self) -> HistoryPane:
        return self._history_pane

    @property
    def activity_pane(self) -> ActivityPane:
        return self._activity_pane

    @property
    def pending_approval_widget(self) -> PendingApprovalWidget:
        return self._pending_approval_widget

    @property
    def execution_details_button(self) -> QPushButton:
        return self._execution_details_button

    @property
    def execution_details_dialog(self) -> ExecutionDetailsDialog:
        return self._execution_details_dialog

    @property
    def composer_widget(self) -> ComposerWidget:
        return self._composer_widget

    @property
    def composer_controller(self) -> ComposerController:
        return self._composer_controller

    def _build_ui(self) -> None:
        self._shell = ConsoleV2Shell(
            self._config,
            self._activity_state,
            self._approval_controller,
            self._approval_context,
            self._appearance_settings,
            self,
        )
        self._workflow_feature = WorkflowV2Feature(
            self,
            self._shell,
            self._client,
            self._runtime_controller,
            self._config.allowed_roots,
        )
        self._workflow_management_controller = self._workflow_feature.controller
        self.setCentralWidget(self._shell)
        self._header_layout = self._shell.header.layout_grid
        self._right_header = self._shell.header.right_header
        self._page_group = self._shell.header.page_group
        self._thread_button = self._shell.header.thread_button
        self._workflow_button = self._shell.header.workflow_button
        self._new_action_button = self._shell.header.new_action_button
        self._connection_status_label = self._shell.header.connection_status_label
        self._refresh_button = self._shell.header.refresh_button
        self._settings_button = self._shell.header.settings_button
        self._navigation_toggle_button = self._shell.header.navigation_toggle_button
        self._page_stack = self._shell.page_stack
        self._thread_page = self._shell.thread_workspace
        self._navigation_stack = self._shell.navigation_stack
        self._navigation_splitter = self._shell.navigation_splitter
        self._thread_pane = self._shell.thread_navigation.thread_pane
        self._thread_load_status_label = self._shell.thread_navigation.load_status_label
        self._thread_title_label = self._thread_page.thread_title_label
        self._thread_status_label = self._thread_page.thread_status_label
        self._thread_presence_label = self._thread_page.thread_presence_label
        self._history_stream_status_label = self._thread_page.history_stream_status_label
        self._execution_details_button = self._thread_page.execution_details_button
        self._pending_approval_widget = self._thread_page.pending_approval_widget
        self._thread_context_label = self._thread_page.thread_context_label
        self._history_status_label = self._thread_page.history_status_label
        self._history_pane = self._thread_page.history_pane
        self._activity_pane = self._thread_page.activity_pane
        self._execution_details_dialog = self._thread_page.execution_details_dialog
        self._draft_workspace_label = self._thread_page.draft_workspace_label
        self._composer_widget = self._thread_page.composer_widget
        self._bottom_status_label = self._shell.bottom_status_label

        self._thread_page.older_requested.connect(self._request_older_history)
        self._thread_page.approval_decision_requested.connect(self._resolve_approval)
        self._thread_page.execution_details_requested.connect(self._show_execution_details)
        self._shell.thread_navigation.thread_selected.connect(self._on_thread_selected)
        self._shell.thread_navigation.refresh_requested.connect(self._request_threads)
        self._shell.refresh_requested.connect(self._refresh_runtime_and_threads)
        self._shell.mode_changed.connect(self._on_mode_changed)
        self._shell.navigation_state_changed.connect(self._save_window_state)
        self._project_folder_actions = ProjectFolderActionsController(
            ProjectFolderActionsPorts(
                validate_folder=self._thread_pane._openable_cwd,
                new_thread_for_folder=lambda folder: (
                    self._composer_controller.open_new_thread_draft(folder)
                ),
                open_folder=open_project_folder_location,
                open_terminal=open_project_terminal_location,
                report_status=self._bottom_status_label.setText,
            )
        )
        self._thread_pane.folder_explorer_requested.connect(
            self._project_folder_actions.open_project_folder
        )
        self._thread_pane.folder_terminal_requested.connect(
            self._project_folder_actions.open_project_terminal
        )
        self._thread_pane.new_thread_for_folder_requested.connect(
            self._project_folder_actions.new_thread_for_folder
        )
        self._shell.select_page(0)
        self._shell.resize_for_width(self.width())

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_shell"):
            self._shell.resize_for_width(self.width())

    def _layout_header_for_width(self, width: int) -> None:
        self._shell.layout_for_width(width)

    def _select_page(self, page_index: int) -> None:
        self._shell.select_page(page_index)

    def _on_mode_changed(self, index: int) -> None:
        if index == 0:
            coordinator = getattr(self, "_thread_list_activity", None)
            if coordinator is not None:
                coordinator.render_current_thread_list()
        self._sync_approval_controls()

    def _route_new_action(self) -> None:
        self._workflow_feature.route_new_action(
            self._composer_controller.start_new_thread_from_selection
        )

    def _set_navigation_open(self, opened: bool, *, persist: bool = True) -> None:
        self._shell.set_navigation_open(opened, persist=persist)

    def _apply_navigation_width(self) -> None:
        self._shell.apply_navigation_width()

    def _remember_navigation_width(self, position: int, index: int) -> None:
        self._shell.remember_navigation_width(position, index)

    def _restore_navigation_state(self) -> None:
        self._shell.restore_navigation_state()

    def _refresh_runtime_and_threads(self) -> None:
        if self._workflow_feature.refresh_current():
            return
        self._usage_feature.request_usage(force=True)
        self._request_health()
        self._request_threads()
        thread_id = self._thread_session.selected_thread_id
        if thread_id is not None:
            self._selection_read_binding.request_refresh(
                self._thread_session.selection_generation,
                self._request_selected_history,
            )

    def _request_threads(self) -> None:
        if self._thread_list_activity.request_threads():
            self._render_thread_list_load_status()

    def _apply_api_result(self, key: str, payload: object) -> None:
        if self._runtime_binding.apply_result(key, payload):
            return
        if self._runtime_controller._closing:
            self._cancel_non_runtime_operations()
            return
        if key == "usage":
            self._usage_feature.apply_result(payload)
            return
        if key in self._thread_interaction_operations._pending_thread_copies:
            self._thread_interaction_operations.apply_thread_copy_page(key, payload)
            return
        if self._bulk_thread_naming.handle_result(key, payload):
            return
        if key.startswith("rename:"):
            self._thread_interaction_operations.apply_rename_success(key)
            return
        if key == "threads":
            if not self._thread_list_activity.apply_thread_list(payload):
                self._render_thread_list_load_status()
            return
        if key.startswith("selection:"):
            if not self._selection_read_binding.is_current_response(key):
                return
            selection = self._thread_session.current_selection(key)
            self._selection_read_binding.finish_response(key)
            payload_error = self._selected_payload_error(key, payload)
            if payload_error is not None:
                self._selection_result_controller.apply_error(key, payload_error)
                self._handoff_selected_status_error(selection)
                return
            self._selection_result_controller.apply_success(key, payload)
            if (
                selection is not None
                and selection[1] == "status"
                and isinstance(self._thread_session.selected_thread_id, str)
            ):
                self._composer_controller.apply_selected_status_response(
                    selection[0], self._thread_session.selected_thread_id, payload
                )

    def _apply_api_error(self, key: str, message: str) -> None:
        if self._runtime_binding.apply_error(key, message):
            return
        if self._runtime_controller._closing:
            self._cancel_non_runtime_operations()
            return
        if key == "usage":
            self._usage_feature.apply_error(message)
            return
        if key in self._thread_interaction_operations._pending_thread_copies:
            self._thread_interaction_operations.discard_copy(key)
            return
        if self._bulk_thread_naming.handle_error(key, message):
            return
        if key.startswith("rename:"):
            self._thread_interaction_operations.discard_rename(key)
            return
        if key == "threads":
            self._set_thread_list_error()
            return
        if key.startswith("selection:"):
            if not self._selection_read_binding.is_current_response(key):
                return
            selection = self._thread_session.current_selection(key)
            self._selection_read_binding.finish_response(key)
            self._selection_result_controller.apply_error(key, message)
            self._handoff_selected_status_error(selection)

    def _handoff_selected_status_error(self, selection: tuple[int, str] | None) -> None:
        thread_id = self._thread_session.selected_thread_id
        if selection is not None and selection[1] == "status" and isinstance(thread_id, str):
            self._composer_controller.apply_selected_status_error(selection[0], thread_id)

    def _apply_history_metadata_to_composer(self, thread_id: str) -> None:
        self._composer_controller.apply_history_model_metadata(
            thread_id,
            self._thread_session.selection_generation,
            tuple(
                entry.turn_id
                for entry in self._history_timeline.entries
                if isinstance(entry.turn_id, str)
            ),
            self._history_timeline.turn_model_metadata,
            turn_access_metadata=self._history_timeline.turn_access_metadata,
        )

    def _history_request_context(self) -> HistoryRequestContext:
        return HistoryRequestContext(
            generation=self._thread_session.selection_generation,
            selected_thread_id=self._thread_session.selected_thread_id,
            next_cursor=self._history_timeline.next_cursor,
            closing=self._runtime_controller._closing,
        )

    def _history_stream_context(self) -> HistoryStreamContext:
        return HistoryStreamContext(
            generation=self._thread_session.selection_generation,
            thread_id=self._thread_session.selected_thread_id,
            closing=self._runtime_controller._closing,
            bridge_generation=self._runtime_controller._bridge_generation,
        )

    def _approval_context(self) -> ApprovalContext:
        runtime = self._runtime_controller
        selected_thread_id = self._thread_session.selected_thread_id
        token = runtime._control_token
        managed_control_available = bool(runtime._bridge_control_allowed())
        control_token_available = isinstance(token, str) and bool(token)
        composer = getattr(self, "_composer_controller", None)
        composer_state = getattr(composer, "state", None)
        is_new_draft = bool(getattr(composer_state, "is_new_draft", False))
        thread_mode = not hasattr(self, "_page_stack") or self._page_stack.currentIndex() == 0
        control_available = bool(
            selected_thread_id is not None
            and self._selected_status_usable
            and managed_control_available
            and control_token_available
            and not is_new_draft
            and thread_mode
            and not runtime._closing
        )
        return ApprovalContext(
            selected_thread_id=selected_thread_id,
            selection_generation=self._thread_session.selection_generation,
            bridge_generation=runtime._bridge_generation,
            control_available=control_available,
            closing=runtime._closing,
            managed_control_available=managed_control_available,
            control_token_available=control_token_available,
        )

    def _selected_activity_thread_label(self) -> str:
        thread_id = self._thread_session.selected_thread_id
        if thread_id is None:
            return ""
        name = (
            self._selected_detail_name
            if self._selected_detail_name_id == thread_id
            else self._last_selected_thread_name
            if self._last_selected_thread_name_id == thread_id
            else self._thread_pane.thread_name(thread_id)
        )
        return f"{name} ({thread_id})" if name and name != thread_id else thread_id

    def _sync_approval_controls(self) -> None:
        context = self._approval_context()
        self._approval_controller.set_control_available(context.control_available)
        self._activity_pane.refresh_approval_state()
        composer = getattr(self, "_composer_controller", None)
        composer_state = getattr(composer, "state", None)
        is_new_draft = bool(getattr(composer_state, "is_new_draft", False))
        can_present = bool(
            context.selected_thread_id is not None
            and not is_new_draft
            and self._page_stack.currentIndex() == 0
            and self._latest_activity_snapshot is not None
            and not self._runtime_controller._closing
        )
        self._pending_approval_widget.set_snapshot(
            self._latest_activity_snapshot if can_present else None,
            self._selected_activity_thread_label(),
        )
        self._execution_details_button.setEnabled(can_present)

    def _show_execution_details(self) -> None:
        if not self._execution_details_button.isEnabled():
            return
        self._execution_details_dialog.show()
        self._execution_details_dialog.raise_()
        self._execution_details_dialog.activateWindow()

    def _composer_selection_context(self) -> SelectionContext:
        return SelectionContext(
            self._thread_session.selected_thread_id,
            self._thread_session.selection_generation,
        )

    def _composer_control_context(self) -> ControlContext:
        runtime = self._runtime_controller
        token = runtime._control_token
        available = bool(
            runtime._bridge_control_allowed()
            and isinstance(token, str)
            and token
            and not runtime._closing
        )
        return ControlContext(available, token, runtime._bridge_generation)

    def _request_thread_selection(self, thread_id: str) -> bool:
        item = find_thread_item(self._thread_pane.list_widget, thread_id)
        if item is None:
            return False
        generation = self._thread_session.selection_generation
        is_new_draft = self._composer_controller.state.is_new_draft
        self._thread_pane.list_widget.setCurrentItem(item)
        if self._thread_session.selected_thread_id != thread_id or (
            is_new_draft and self._thread_session.selection_generation == generation
        ):
            self._thread_pane.thread_selected.emit(thread_id)
        return self._thread_session.selected_thread_id == thread_id

    def _on_selection_committed(self, thread_id: str | None, _generation: int) -> None:
        composer = getattr(self, "_composer_controller", None)
        if composer is not None:
            composer.select_thread(thread_id)
        self._sync_approval_controls()

    def _sync_composer_workspace(self, state: ComposerState) -> None:
        if state.is_new_draft:
            self._thread_title_label.setText(state.target)
            self._thread_status_label.clear()
            self._thread_presence_label.clear()
            self._thread_presence_label.hide()
            self._thread_context_label.setText(state.cwd or "")
            self._thread_context_label.setVisible(bool(state.cwd))
            self._draft_workspace_label.setText(state.target)
            self._draft_workspace_label.show()
            self._history_pane.hide()
            self._execution_details_dialog.hide()
            self._sync_approval_controls()
            return
        self._draft_workspace_label.hide()
        self._history_pane.show()
        self._thread_context_label.setText(self._thread_context_cwd)
        self._thread_context_label.setVisible(bool(self._thread_context_cwd))
        self._present_selected_thread()
        self._sync_approval_controls()

    def _request_snapshot(self, generation: int) -> None:
        self._selection_read_binding.request_snapshot(
            generation,
            self._request_history_snapshot,
        )

    def _request_history_snapshot(self, generation: int) -> None:
        self._history_requests.request_snapshot(generation, self._history_request_context())

    def _request_selected_status(self) -> None:
        self._selection_read_binding.request_selected_status()

    def _request_selected_history(self) -> None:
        self._history_requests.request_selected_history(self._history_request_context())

    def _schedule_selected_history_refresh(self) -> None:
        self._history_requests.schedule_selected_history_refresh(self._history_request_context())

    def _finish_history_request(self, key: str) -> None:
        self._history_requests.finish_request(key, self._history_request_context())

    def _request_older_history(self) -> None:
        self._history_requests.request_older(self._history_request_context())

    def _on_history_stream_retry(self) -> None:
        self._history_stream.on_reconnect_timeout()

    def _connect_selected_history_stream(self) -> None:
        activity_received = getattr(self._client, "activity_received", None)
        if activity_received is not None:
            activity_received.connect(self._receive_selected_activity)
        stream_state_changed = getattr(self._client, "stream_state_changed", None)
        if stream_state_changed is not None:
            stream_state_changed.connect(self._history_stream.apply_stream_state)

    def _receive_selected_activity(self, generation: int, payload: object) -> bool:
        if not self._history_stream.apply_activity(generation, payload):
            return False
        if self._runtime_controller._closing or not isinstance(payload, Mapping):
            return False
        self._thread_list_activity.update_thread_status_from_activity(payload)
        self._notification_controller.handle_activity(payload)
        return True

    def _on_selection_bridge_generation_changed(self, _previous: int, _current: int) -> None:
        if self._runtime_controller._closing:
            return
        self._composer_controller.sync_bridge_ownership()
        self._clear_selected_activity(release_inflight=True)
        self._history_requests.reset()
        self._history_stream.reset_selection(self._thread_session.selected_thread_id)
        self._timers.selected_stream_retry_timer.stop()
        self._client.stop_stream()
        if self._thread_session.selected_thread_id is not None:
            self._selection_read_binding.request_refresh(
                self._thread_session.selection_generation,
                self._request_selected_history,
            )

    def _reset_history_timeline(self) -> None:
        self._history_timeline.reset()
        self._selected_read_presentation.reset()
        self._clear_selected_activity()
        self._selected_detail_name_id = None
        self._selected_detail_name = ""
        self._thread_context_cwd = ""
        self._thread_context_label.clear()
        self._thread_context_label.hide()

    def _clear_selected_activity(self, *, release_inflight: bool = False) -> None:
        self._selected_status_usable = False
        self._latest_activity_snapshot = None
        self._activity_pane.set_empty_state(
            tr("Select a thread to view history."), release_inflight=release_inflight
        )
        self._sync_approval_controls()

    def _show_empty_selection(self) -> None:
        self._selected_read_presentation.set_feedback("")
        self._history_stream_status_label.setText(tr("Stream: idle"))
        self._history_pane.set_empty_state(tr("Select a thread to view history."))

    def _show_loading_selection(self) -> None:
        self._selected_read_presentation.show_loading()

    def _set_history_feedback(self, message: str) -> None:
        self._selected_read_presentation.set_feedback(message)

    def _record_selected_read_error(self, read_kind: str, message: str) -> None:
        self._selected_read_presentation.record_error(read_kind, message)

    def _record_selected_read_success(self, read_kind: str) -> None:
        self._selected_read_presentation.record_success(read_kind)

    def _render_selected_read_feedback(self) -> None:
        self._selected_read_presentation.render_feedback()

    def _set_initial_history_error(self, message: str) -> None:
        self._record_selected_read_error("items", message)

    def _set_live_history_error(self, message: str) -> None:
        self._record_selected_read_error("items", message)

    def _set_detail_error(self, message: str) -> None:
        self._record_selected_read_error("detail", message)

    def _set_history_bottom_error(self, message: str) -> None:
        self._bottom_status_label.setText(message)
        self._record_selected_read_error("status", message)

    def _selected_payload_error(self, key: str, payload: object) -> str | None:
        return self._selected_read_presentation.validate_payload(key, payload)

    def _apply_selected_detail(self, payload: object) -> None:
        thread_id = self._thread_session.selected_thread_id
        if thread_id is None or not isinstance(payload, Mapping):
            return
        detail: Mapping[str, object] = payload
        nested = payload.get("thread")
        if isinstance(nested, Mapping):
            detail = nested
        response_id = detail.get("id")
        if isinstance(response_id, str) and response_id != thread_id:
            return
        name = detail.get("name")
        if isinstance(name, str) and name.strip():
            name = self._renamed_thread_names.get(thread_id, name.strip())
            self._selected_detail_name_id = thread_id
            self._selected_detail_name = name.strip()
            self._last_selected_thread_name_id = thread_id
            self._last_selected_thread_name = name.strip()
        cwd = detail.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            self._thread_context_cwd = cwd.strip()
            self._thread_context_label.setText(self._thread_context_cwd)
            self._thread_context_label.show()
        self._present_selected_thread()

    def _accept_selected_activity(self, activity: Mapping[str, object]) -> object:
        return self._activity_state.accept_activity(activity)

    def _apply_activity_snapshot(self, snapshot: Mapping[str, object]) -> None:
        self._selected_status_usable = True
        self._latest_activity_snapshot = dict(snapshot)
        self._activity_pane.set_snapshot(snapshot)

    def _on_selected_status_failed(self, message: str) -> None:
        if not self._runtime_controller._closing:
            self._selected_status_usable = False
            self._approval_controller.set_control_available(False)
            self._activity_pane.refresh_approval_state()
            self._sync_approval_controls()
        self._history_stream.status_request_failed(message)

    def _observe_approval_resolved_activity(self, activity: Mapping[str, object]) -> bool:
        resolved = self._approval_controller.observe_resolved_activity(activity)
        if resolved:
            self._activity_pane.refresh_approval_state()
            self._sync_approval_controls()
        return resolved

    def _apply_selected_status(self, payload: object) -> None:
        self._history_stream.apply_status(payload)
        if isinstance(payload, Mapping) and isinstance(last := payload.get("last_turn"), Mapping):
            thread_id = payload.get("thread_id")
            if isinstance(thread_id, str):
                self._thread_pane.set_last_turn(thread_id, last)

    def _apply_items(self, payload: object, *, prepend: bool, live_refresh: bool = False) -> None:
        if not self._history_timeline.apply_items(
            payload, prepend=prepend, live_refresh=live_refresh
        ):
            return
        self._render_timeline(prepend=prepend)
        thread_id = self._thread_session.selected_thread_id
        if thread_id is not None:
            self._apply_history_metadata_to_composer(thread_id)

    def _render_timeline(self, *, prepend: bool = False) -> None:
        snapshot = self._history_timeline.render(
            selected_thread_id=self._thread_session.selected_thread_id,
            usage_snapshots=self._usage_feature.usage_snapshots,
        )
        self._history_pane.set_timeline(
            snapshot.entries,
            has_older=snapshot.has_older,
            turn_statuses=snapshot.turn_statuses,
            turn_model_metadata=snapshot.turn_model_metadata,
            turn_usage_snapshots=snapshot.turn_usage_snapshots,
            prepend=prepend,
        )

    def _set_thread_active(self, thread_id: str, active: bool) -> None:
        self._thread_session.set_thread_active(thread_id, active)

    def _set_thread_list_error(self) -> None:
        if not self._thread_list_activity.mark_thread_list_failed():
            return
        self._render_thread_list_load_status()

    def _render_thread_list_load_status(self) -> None:
        if self._runtime_controller._closing:
            return
        state = self._thread_list_activity.load_state
        if state.last_request_failed:
            message = (
                tr("Could not refresh thread list. Showing the last successful list.")
                if state.has_successful_snapshot
                else tr("Could not load thread list.")
            )
        elif state.request_pending:
            message = (
                tr("Refreshing thread list…")
                if state.has_successful_snapshot
                else tr("Loading thread list…")
            )
        elif not state.has_successful_snapshot:
            message = tr("Thread list has not been loaded.")
        else:
            message = ""
        self._thread_load_status_label.setText(message)
        self._thread_load_status_label.setVisible(bool(message))

    @staticmethod
    def _observe_thread_status(thread: Mapping[str, object]) -> tuple[bool, str | None]:
        return observe_runtime_thread_status(thread)

    def _render_thread_list_projection(self, projection: ThreadListProjection) -> None:
        selected_thread_id = projection.session.selected_thread_id
        self._remember_selected_thread_name(selected_thread_id)
        previous_selected_name = (
            self._thread_pane.thread_name(selected_thread_id)
            if isinstance(selected_thread_id, str)
            else None
        )
        threads = [dict(thread) for thread in projection.threads]
        for thread in threads:
            thread_id = thread.get("id")
            if not isinstance(thread_id, str):
                continue
            renamed = self._renamed_thread_names.get(thread_id)
            if renamed is None:
                continue
            if thread.get("name") == renamed:
                self._renamed_thread_names.pop(thread_id, None)
            else:
                thread["name"] = renamed
        selected_list_name = next(
            (
                name.strip()
                for thread in threads
                if thread.get("id") == selected_thread_id
                and isinstance((name := thread.get("name")), str)
                and name.strip()
            ),
            None,
        )
        self._thread_pane.set_threads(
            threads,
            thread_statuses=projection.session.thread_turn_statuses,
            project_names=projection.project_names,
        )
        self._thread_pane.restore_selected_thread(projection.session.selected_thread_id)
        if (
            isinstance(selected_thread_id, str)
            and selected_list_name is not None
            and selected_list_name != previous_selected_name
        ):
            self._selected_detail_name_id = selected_thread_id
            self._selected_detail_name = selected_list_name
            self._last_selected_thread_name_id = selected_thread_id
            self._last_selected_thread_name = selected_list_name
            self._composer_controller.thread_updated(selected_thread_id)
        if (
            self._thread_list_activity.load_state.has_successful_snapshot
            and not threads
            and self._thread_pane.thread_count == 0
        ):
            self._thread_pane.set_empty_state(tr("No threads found."))
        self._remember_selected_thread_name(projection.session.selected_thread_id)
        self._render_thread_list_load_status()
        self._present_selected_thread()

    def _render_external_running_threads(self, threads: Mapping[str, Mapping[str, object]]) -> None:
        selected_thread_id = self._thread_session.selected_thread_id
        self._remember_selected_thread_name(selected_thread_id)
        self._thread_pane.set_external_running_threads(threads)
        self._thread_pane.restore_selected_thread(selected_thread_id)
        self._remember_selected_thread_name(selected_thread_id)
        self._present_selected_thread()

    def _on_thread_selected(self, thread_id: str) -> None:
        changed = self._thread_selection_controller.select_thread(thread_id)
        if not changed and self._composer_controller.state.is_new_draft:
            if self._composer_controller.restore_thread_from_new_draft(thread_id):
                self._apply_history_metadata_to_composer(thread_id)
                self._request_selected_status()
        self._present_selected_thread()

    def _update_thread_activity(self, thread_id: str, status: str) -> None:
        self._thread_session.update_thread_activity(thread_id, status)
        if self._page_stack.currentIndex() == 0:
            self._thread_pane.set_thread_statuses(
                self._thread_session.snapshot().thread_turn_statuses
            )
        self._present_selected_thread()

    def _present_selected_thread(self) -> None:
        composer = getattr(self, "_composer_controller", None)
        if composer is not None and composer.state.is_new_draft:
            self._sync_composer_workspace(composer.state)
            return
        thread_id = self._thread_session.selected_thread_id
        if thread_id is None:
            self._thread_title_label.setText(tr("No thread selected."))
            self._thread_status_label.setText(tr("Unknown"))
            self._thread_presence_label.clear()
            self._thread_presence_label.hide()
            self._thread_context_label.clear()
            self._thread_context_label.hide()
            return
        self._remember_selected_thread_name(thread_id)
        name = (
            self._selected_detail_name
            if self._selected_detail_name_id == thread_id
            else self._last_selected_thread_name
            if self._last_selected_thread_name_id == thread_id
            else ""
        )
        self._thread_title_label.setText(name or thread_id)
        if self._thread_list_activity.has_display_thread(thread_id):
            self._thread_presence_label.clear()
            self._thread_presence_label.hide()
        else:
            self._thread_presence_label.setText(tr("Not in thread list"))
            self._thread_presence_label.show()
        status = self._thread_session.snapshot().thread_turn_statuses.get(thread_id)
        status_label = {
            "in_progress": tr("Running"),
            "needs_approval": tr("Waiting for approval"),
            "needs_input": tr("Waiting for input"),
            "needs_user_input": tr("Waiting for input"),
            "waiting": tr("Waiting"),
        }.get(status or "", tr("Unknown"))
        self._thread_status_label.setText(status_label)

    def _remember_selected_thread_name(self, thread_id: str | None) -> None:
        if thread_id is None:
            return
        name = self._thread_pane.thread_name(thread_id)
        if name.strip():
            self._last_selected_thread_name_id = thread_id
            self._last_selected_thread_name = name

    def _update_thread_name(self, thread_id: str, name: str) -> None:
        self._renamed_thread_names[thread_id] = name
        self._thread_pane.update_thread_name(thread_id, name)
        if self._last_selected_thread_name_id == thread_id:
            self._last_selected_thread_name = name
        if self._selected_detail_name_id == thread_id:
            self._selected_detail_name = name
        self._composer_controller.thread_updated(thread_id)
        if self._thread_session.selected_thread_id == thread_id:
            self._present_selected_thread()

    def _apply_global_activity(self, generation: int, payload: object) -> None:
        self._thread_list_activity.apply_global_activity(generation, payload)

    def _apply_global_stream_state(self, generation: int, state: str) -> None:
        self._thread_list_activity.apply_global_stream_state(generation, state)

    def _start_global_stream(self) -> None:
        self._thread_list_activity.start_global_stream()

    def _retry_global_stream(self) -> None:
        self._thread_list_activity.retry_global_stream()

    def _connect_global_activity(self) -> None:
        activity_received = getattr(self._client, "global_activity_received", None)
        if activity_received is not None:
            activity_received.connect(self._apply_global_activity)
        stream_state_changed = getattr(self._client, "global_stream_state_changed", None)
        if stream_state_changed is not None:
            stream_state_changed.connect(self._apply_global_stream_state)

    def _show_notification(self, title: str, body: str) -> None:
        self._tray_controller.show_notification(title, body)

    def _handle_notification_message_clicked(self) -> None:
        self._notification_controller.handle_message_clicked()

    def _open_usage_history_window(self) -> None:
        self._usage_feature.open_history_window()

    def _request_usage(self, *, force: bool = False) -> None:
        self._usage_feature.request_usage(force=force)

    def _on_usage_initial_timeout(self) -> None:
        self._usage_feature.initial_timeout()

    def _on_usage_retry_timeout(self) -> None:
        self._usage_feature.retry_timeout()

    def _on_usage_poll_timeout(self) -> None:
        self._usage_feature.poll_timeout()

    def _on_turn_usage_snapshot_timeout(self) -> None:
        self._usage_feature.snapshot_timeout()

    def _on_diagnostics_timeout(self) -> None:
        self._diagnostics_feature.on_timeout()

    def _on_codex_update_auto_timeout(self) -> None:
        self._codex_update_feature.auto_check_timeout()

    def _hide_auxiliary_windows_for_tray(self) -> None:
        if not self._runtime_controller._closing:
            self._save_window_state()
        self._execution_details_dialog.hide()
        self._runtime_feature.hide_for_tray()
        self._diagnostics_feature.hide_for_tray()
        self._codex_update_feature.hide_for_tray()
        self._settings_view_binding.hide_for_tray()
        self._usage_feature.hide_for_tray()

    @staticmethod
    def _play_notification_sound() -> None:
        import sys

        if sys.platform != "win32":
            QApplication.beep()

    @staticmethod
    def _open_project_folder_location(folder: str) -> bool:
        return open_project_folder_location(folder)

    @staticmethod
    def _open_project_terminal_location(folder: str) -> bool:
        return open_project_terminal_location(folder)

    def _install_settings_menu(self) -> None:
        self._runtime_feature = V2RuntimeFeature(
            parent=self,
            config=self._config,
            runtime=self._runtime_controller,
            status_button=self._connection_status_label,
            request_health=self._request_health,
            synchronize_bridge_generation=(
                self._selection_read_binding.synchronize_bridge_generation
            ),
            set_bottom_status=self._runtime_controller._set_bottom_status,
        )
        self._runtime_feature.install_settings_menu(
            settings=self._appearance_settings,
            appearance_menu=self._appearance_menu,
            settings_button=self._settings_button,
            current_version=self._ui_version,
            ask_restart=lambda: self._confirm_ui_version_restart(),
            request_restart=self._request_ui_version_restart,
            show_save_error=self._show_ui_version_save_error,
            begin_exit=self._runtime_controller._begin_exit,
            open_account=self._settings_view_binding.show_status,
            open_usage=self._open_usage_history_window,
            open_diagnostics=lambda: self._diagnostics_feature.open(),
            open_codex_update=lambda: self._codex_update_feature.open(),
            populate_settings_menu=self._settings_view_binding.populate_v2_settings_menu,
        )
        self.screen_version_menu = self._runtime_feature.screen_version_menu
        self._settings_menu = self._runtime_feature.settings_menu
        self._settings_detail_menu = self._runtime_feature.settings_detail_menu

    def _create_account_settings_binding(self) -> None:
        self._settings_controller = SettingsActionController(self._settings_action_state)
        dialog = AccountAuthDialog(self)
        panel = dialog.panel
        self.account_auth_dialog = dialog
        self.account_auth_panel = panel
        self._account_auth_panel = panel
        self._account_auth_view = AccountAuthView(
            dialog,
            panel.status_label,
            panel.refresh_button,
            panel.login_button,
            panel.device_button,
            panel.cancel_button,
        )
        self.account_auth_view = self._account_auth_view
        self._settings_view_binding = SettingsViewBinding(
            self,
            None,
            self._appearance_settings,
            self._appearance_menu,
            self._ui_version,
            self._settings_controller,
            self._bottom_status_label,
            self._bottom_status_label,
            self._account_auth_view,
            can_display_control_token=self._can_display_control_token,
            control_token=lambda: self._runtime_controller._control_token,
            request_restart=lambda arguments: self._runtime_binding.request_restart(arguments),
            control_token_identity=self._account_auth_token_identity,
        )
        self._account_auth_controller = AccountAuthController(
            AccountAuthPorts(
                client=cast(AccountAuthClientPort, self._client),
                parent=self,
                can_control=self._can_display_control_token,
                control_token=lambda: self._runtime_controller._control_token,
                status_active=dialog.isVisible,
                request_usage=lambda force: self._request_usage(force=force),
                render_status=self._settings_view_binding.render_account_auth,
                create_message_dialog=lambda: QMessageBox(self),
            )
        )
        self._settings_view_binding.bind_account_auth_controller(self._account_auth_controller)

    def _can_display_control_token(self) -> bool:
        runtime = self._runtime_controller
        return can_display_control_token(
            runtime_state=runtime._runtime_state,
            bridge_ready=runtime._bridge_ready,
            app_server_ready=runtime._app_server_ready,
            managed_launch=runtime._detached_launch_started,
            token=runtime._control_token,
            transitioning=runtime._bridge_transition,
            closing=runtime._closing,
        )

    def _account_auth_token_identity(self) -> tuple[int, int | None]:
        runtime = self._runtime_controller
        token = runtime._control_token
        return runtime._bridge_generation, id(token) if isinstance(token, str) else None

    def _on_auth_connection_changed(self, connected: bool) -> None:
        self._usage_feature.synchronize_identity()
        connected = connected and not self._runtime_controller._closing
        self._account_auth_controller.on_connection_changed(
            connected,
            connection_identity=self._account_auth_token_identity(),
        )

    def _refresh_auth_controls(self) -> None:
        self._usage_feature.synchronize_identity()
        self._on_auth_connection_changed(
            self._runtime_controller._bridge_ready and self._runtime_controller._app_server_ready
        )
        self._account_auth_controller.refresh_controls()
        self._settings_view_binding.refresh_auth_controls()

    def _close_auth(self) -> None:
        self._account_auth_controller.close()
        self._settings_view_binding.close_for_exit()

    def _build_tray(self, tray_factory: Callable[[QWidget], Any] | None) -> None:
        icon = self.windowIcon()
        self._tray_controller = TrayController(
            TrayControllerPorts(
                parent=self,
                state=self._tray_state,
                tray_available=self._tray_available,
                window_icon=icon,
                tray_factory=tray_factory or (lambda owner: QSystemTrayIcon(icon, owner)),
                is_closing=lambda: self._runtime_controller._closing,
                begin_exit=self._runtime_controller._begin_exit,
                action_callbacks=self._runtime_feature.tray_action_callbacks(),
                before_hide=self._hide_auxiliary_windows_for_tray,
                keep_visible_on_cancelled_exit=True,
                message_clicked=self._handle_notification_message_clicked,
            )
        )
        self._tray_controller.build()
        self._runtime_feature.bind_tray_actions(self._tray_state.actions)

    def _connect_runtime(self) -> None:
        self._client.json_succeeded.connect(self._apply_api_result)
        self._client.json_failed.connect(self._apply_api_error)
        self._client.control_succeeded.connect(self._apply_control_success)
        self._client.control_failed.connect(self._apply_control_failure)
        self._runtime_feature.connect_runtime_signals()

    def _apply_control_success(self, key: str) -> bool:
        if self._runtime_binding.apply_control_success(key):
            return True
        return self._approval_binding.apply_control_success(key)

    def _apply_control_failure(self, key: str, message: str) -> bool:
        if self._runtime_binding.apply_control_failure(key, message):
            return True
        return self._approval_binding.apply_control_failure(key, message)

    def _resolve_approval(self, request_id: object, decision: str) -> None:
        self._approval_binding.resolve(request_id, decision)

    def _bind_runtime_view(self) -> None:
        self._runtime_controller.bind_view(
            RuntimeViewCallbacks(
                present_snapshot=self._present_runtime_snapshot,
                runtime_state_changed=_ignore_runtime_callback,
                notify_workflow_readiness=self._workflow_feature.notify_readiness_changed,
                sync_composer_ownership=self._composer_controller.sync_bridge_ownership,
                sync_approval_controls=self._sync_approval_controls,
                begin_usage_sequence=self._usage_feature.begin_sequence,
                invalidate_usage_sequence=self._usage_feature.invalidate_sequence,
                auth_connection_changed=self._on_auth_connection_changed,
                schedule_codex_update_auto_check=(self._codex_update_feature.schedule_auto_check),
                apply_codex_resolution=self._apply_codex_resolution,
                apply_codex_probe_failure=self._codex_update_feature.apply_probe_failure,
                set_bottom_status=self._bottom_status_label.setText,
                set_bridge_status=_ignore_runtime_callback,
                set_app_server_status=_ignore_runtime_callback,
                set_codex_status=_ignore_runtime_callback,
                apply_launch_health=self._runtime_controller._apply_launch_health,
                apply_launch_status=self._runtime_controller._apply_launch_status,
                sync_empty_state=_ignore_runtime_callback,
                request_health=self._request_health,
                refresh_auth_controls=self._refresh_auth_controls,
            )
        )

    def _bind_runtime_exit(self) -> None:
        self._runtime_controller.bind_exit_callbacks(
            RuntimeExitCallbacks(
                close_auth=self._close_auth,
                notify_workflow_readiness=self._workflow_feature.notify_readiness_changed,
                shutdown_workflows=self._workflow_feature.shutdown,
                stop_external_thread_monitor=self._stop_external_monitor,
                abort_codex_update_probe=self._codex_update_feature.abort,
                invalidate_usage_sequence=self._usage_feature.invalidate_sequence,
                disable_composer_controls=self._disable_composer_controls,
                reset_history_requests=self._reset_selected_requests_for_exit,
                cleanup_view_resources=self._cleanup_view_resources,
                show_restart_failure=self._show_restart_failure,
                quit_application=self._quit_application,
                prepare_exit=self._workflow_feature.confirm_exit,
            )
        )

    def _disable_composer_controls(self) -> None:
        self._composer_controller.set_control_available(False)
        self._sync_approval_controls()
        self._cancel_non_runtime_operations()

    def _cancel_non_runtime_operations(self) -> None:
        self._thread_interaction_operations.cancel_pending_copies()
        self._bulk_thread_naming.shutdown()

    def _request_health(self) -> None:
        runtime = self._runtime_controller
        if runtime._launch_in_progress and not runtime._stop_confirmation_active:
            return
        self._client.get_json("/healthz", key=f"health:{runtime._bridge_generation}")
        self._client.get_json("/ui-api/status", key=f"bridge-status:{runtime._bridge_generation}")

    def _on_bridge_start_retry_timeout(self) -> None:
        self._runtime_controller._bridge_managed_retry_coordinator.on_retry_timeout()

    def _present_runtime_snapshot(self, snapshot: Any) -> None:
        self._runtime_feature.present_snapshot(snapshot)
        self._usage_feature.synchronize_identity()
        self._on_auth_connection_changed(snapshot.bridge_ready and snapshot.app_server_ready)

    def _apply_codex_resolution(self, resolution: CodexResolution) -> None:
        self._codex_update_feature.apply_resolution(resolution)
        self._codex_update_feature.schedule_auto_check()
        self._runtime_controller._maybe_auto_start_bridge()

    def _confirm_ui_version_restart(self) -> bool:
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            self,
            tr("Screen version"),
            tr("Restart Console in the selected screen version?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _show_ui_version_save_error(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.warning(
            self,
            tr("Screen version"),
            tr("Could not save the selected screen version."),
        )

    def _request_ui_version_restart(self, arguments: list[str]) -> None:
        self._runtime_binding.request_restart(tuple(arguments))

    def _restore_window_state(self) -> None:
        geometry = self._appearance_settings.value("console/v2/geometry")
        if geometry is not None:
            try:
                self.restoreGeometry(geometry)
            except (RuntimeError, TypeError):
                pass
        self._restore_maximized = bool(
            self._appearance_settings.value("console/v2/maximized", False)
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._workflow_feature.set_window_visible(True)
        if self._restore_maximized:
            self._restore_maximized = False
            self.showMaximized()
        self._layout_header_for_width(self.width())
        self._apply_navigation_width()

    def hideEvent(self, event: Any) -> None:
        self._workflow_feature.set_window_visible(False)
        super().hideEvent(event)

    def _save_window_state(self) -> bool:
        try:
            self._appearance_settings.setValue("console/v2/geometry", self.saveGeometry())
            self._appearance_settings.setValue("console/v2/maximized", self.isMaximized())
            navigation_width, navigation_collapsed = self._shell.navigation_state_for_save()
            self._appearance_settings.setValue("console/v2/navigation_width", navigation_width)
            self._appearance_settings.setValue(
                "console/v2/navigation_collapsed", navigation_collapsed
            )
            self._appearance_settings.sync()
            status = self._appearance_settings.status()
        except Exception:
            _LOGGER.exception("Failed to save V2 window state")
            return False
        if status != QSettings.Status.NoError:
            _LOGGER.error("Failed to save V2 window state: QSettings status %s", status)
            return False
        return True

    def _stop_external_monitor(self) -> None:
        self._timers.thread_timer.stop()
        self._timers.external_thread_timer.stop()
        self._thread_list_activity.stop_global_stream()

    def _reset_selected_requests_for_exit(self) -> None:
        self._history_requests.reset()
        self._selection_read_binding.abort_selection_requests()
        self._history_stream.reset_selection(None)
        self._client.stop_stream()

    def _cleanup_view_resources(self) -> None:
        self._execution_details_dialog.hide()
        self._runtime_feature.cleanup()
        self._diagnostics_feature.cleanup()
        self._codex_update_feature.cleanup()
        self._settings_view_binding.close_for_exit()
        self._usage_feature.cleanup()
        self._activity_pane.process_monitor.shutdown()
        self._save_window_state()
        icon = self._tray_state.tray_icon
        if icon is not None:
            hide = getattr(icon, "hide", None)
            if callable(hide):
                hide()

    def _show_restart_failure(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.warning(
            self,
            tr("Settings"),
            tr("Console could not restart. Launch it again to apply the validated settings."),
        )

    def _quit_qapplication(self) -> None:
        application = QApplication.instance()
        if isinstance(application, QApplication):
            application.quit()

    def request_sigint(self) -> None:
        self._runtime_controller.request_sigint()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._tray_controller.handle_close_event(event)
