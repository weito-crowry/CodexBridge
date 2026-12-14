from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .api_error_presentation import format_api_error
from .api_result_dispatcher import ApiResultDispatcher
from .bulk_thread_naming import BulkThreadNamingController, BulkThreadNamingPorts
from .common.activity_state import ActivityState
from .common.approval_binding import ApprovalControlBinding
from .common.approval_controller import ApprovalController
from .common.thread_list_activity import ThreadListActivityCoordinator
from .common.thread_session import ThreadSession
from .composer_adapter import create_composer_view_adapter
from .external_running_threads import ExternalThreadMonitor
from .history_requests import HistoryRequestCoordinator
from .history_results import SelectionResultController
from .history_stream import HistoryStreamCoordinator
from .history_timeline import HistoryTimelineState
from .project_folder_actions import ProjectFolderActionsController, ProjectFolderActionsPorts
from .selection_read_binding import SelectionReadBinding
from .thread_interactions import ThreadInteractionController

if TYPE_CHECKING:
    from .main_window import MainWindow


def bind_v1_selection_state(window: MainWindow) -> None:
    window._thread_session = ThreadSession()
    window._selection_read_binding = SelectionReadBinding(
        window._client,
        window._thread_session,
        bridge_generation=lambda: window._bridge_generation,
        is_closing=lambda: window._closing,
    )
    window._history_timeline = HistoryTimelineState()
    window._activity_state = ActivityState()
    window._approval_controller = ApprovalController()
    window._approval_binding = ApprovalControlBinding(
        controller=window._approval_controller,
        context_provider=window._approval_context,
        token_provider=lambda: window._control_token,
        post_approval=lambda token, request_id, decision, key: window._client.post_control_approval(
            token,
            request_id=request_id,
            decision=decision,
            key=key,
        ),
        refresh_controls=lambda: window.activity_pane.refresh_approval_state(),
        request_status=window._request_selected_status,
    )
    window._external_running_threads = {}


def bind_v1_thread_services(
    window: MainWindow,
    *,
    enable_external_thread_monitor: bool,
    external_thread_monitor: Any | None,
    read_project_names: Callable[[], Any],
    observe_thread_status: Any,
    open_folder: Callable[[str], bool],
    open_terminal: Callable[[str], bool],
) -> None:
    window._external_thread_monitor = external_thread_monitor
    window._thread_list_activity = ThreadListActivityCoordinator(
        window._client,
        window._thread_session,
        is_closing=lambda: window._closing,
        stream_generation=lambda: window._global_stream_generation,
        has_external_thread_monitor=lambda: window._external_thread_monitor is not None,
        start_retry_timer=lambda delay_ms: window._global_stream_retry_timer.start(delay_ms),
        stop_retry_timer=window._global_stream_retry_timer.stop,
        render_thread_list=window._render_thread_list_projection,
        render_external_running_threads=window._render_external_running_threads,
        update_thread_activity=window._update_thread_activity,
        notify_activity=window._notification_controller.handle_activity,
        observe_thread_status=observe_thread_status,
        read_project_names=read_project_names,
        retry_count_changed=lambda count: setattr(window, "_global_stream_retries", count),
    )
    if enable_external_thread_monitor and window._external_thread_monitor is None:
        window._external_thread_monitor = ExternalThreadMonitor(
            allowed_roots=window._config.allowed_roots,
            parent=window,
        )
    if window._external_thread_monitor is not None:
        window._external_thread_monitor.updated.connect(window._apply_external_running_threads)
        window._request_external_thread_scan()

    window._thread_interactions = ThreadInteractionController(window)
    window._api_result_dispatcher = ApiResultDispatcher(
        window,
        read_project_names=read_project_names,
        observe_thread_status=observe_thread_status,
        thread_list_activity=window._thread_list_activity,
    )
    window._project_folder_actions_controller = ProjectFolderActionsController(
        ProjectFolderActionsPorts(
            validate_folder=window.thread_pane._openable_cwd,
            new_thread_for_folder=window._create_new_thread_draft_for_folder,
            open_folder=open_folder,
            open_terminal=open_terminal,
            report_status=window.bottom_status_label.setText,
        )
    )
    window._bulk_thread_naming = BulkThreadNamingController(
        BulkThreadNamingPorts(
            client=window._client,
            parent=window,
            load_untitled_threads=window.thread_pane.loaded_untitled_threads,
            request_threads=window._request_threads,
        )
    )
    window.thread_pane.bulk_thread_naming_requested.connect(window._bulk_thread_naming.open_preview)


def bind_v1_history_pipeline(window: MainWindow) -> None:
    window._history_requests = HistoryRequestCoordinator(
        window._selection_read_binding,
        window._history_refresh_timer,
    )
    window._history_stream = HistoryStreamCoordinator(
        context_provider=window._history_stream_context,
        apply_status_snapshot=window.activity_pane.set_snapshot,
        accept_activity=window._activity_state.accept_activity,
        set_error=window.activity_pane.set_error,
        observe_approval_resolved=window._observe_approval_resolved_activity,
        set_stream_status=window.stream_status_label.setText,
        set_bottom_status=window.bottom_status_label.setText,
        request_selected_status=window._request_selected_status,
        schedule_selected_history_refresh=window._schedule_selected_history_refresh,
        set_thread_active=window._set_thread_active,
        update_thread_activity=window._update_thread_activity,
        schedule_turn_usage_snapshot=window._schedule_turn_usage_snapshot,
        sync_approval_controls=window._sync_approval_controls,
        start_stream=window._client.start_stream,
        reconnect_timer=window._history_stream_retry_timer,
    )
    window._selection_result_controller = SelectionResultController(
        window._thread_session,
        window._history_timeline,
        apply_items=lambda payload, prepend, live_refresh: window._apply_items(
            payload, prepend=prepend, live_refresh=live_refresh
        ),
        apply_status=window._apply_status,
        update_thread_activity=window._update_thread_activity,
        render_timeline=window._render_timeline,
        finish_request=window._finish_selected_history_request,
        format_error=format_api_error,
        set_bottom_error=window.bottom_status_label.setText,
        set_history_error=window.history_pane.set_error,
        status_request_failed=window._history_stream.status_request_failed,
    )
    window._selection_read_binding.set_bridge_generation_changed_handler(
        window._thread_interactions.on_bridge_generation_changed
    )
    window._start_global_stream()
    window._composer_adapter = create_composer_view_adapter(
        window,
        window._client,
        activity_is_current=window._history_stream.is_current_activity,
    )
    window._composer_controller = window._composer_adapter.controller
