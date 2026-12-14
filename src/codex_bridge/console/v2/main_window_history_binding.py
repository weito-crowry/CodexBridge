from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ..api_error_presentation import format_api_error
from ..bulk_thread_naming import BulkThreadNamingController, BulkThreadNamingPorts
from ..common.activity_state import ActivityState
from ..common.approval_binding import ApprovalControlBinding
from ..common.approval_controller import ApprovalController
from ..common.thread_selection import ThreadSelectionController
from ..common.thread_session import ThreadSession
from ..composer_adapter import ask_full_access, create_composer_widget_binding
from ..composer_controller import ComposerController
from ..history_requests import HistoryRequestCoordinator
from ..history_results import SelectionResultController
from ..history_stream import HistoryStreamCoordinator
from ..history_timeline import HistoryTimelineState
from ..selection_read_binding import SelectionReadBinding
from ..thread_interactions import ThreadInteractionOperations, ThreadInteractionPorts
from .selected_read_presentation import SelectedReadPresentation

if TYPE_CHECKING:
    from .main_window import MainWindow


def initialize_v2_thread_state(window: MainWindow) -> None:
    window._thread_session = ThreadSession()
    window._global_stream_generation = 1
    window._global_stream_retries = 0
    window._last_selected_thread_name_id = None
    window._last_selected_thread_name = ""
    window._selected_detail_name_id = None
    window._selected_detail_name = ""
    window._renamed_thread_names = {}
    window._thread_context_cwd = ""
    window._history_timeline = HistoryTimelineState()
    window._activity_state = ActivityState()
    window._approval_controller = ApprovalController()
    window._latest_activity_snapshot = None
    window._selected_status_usable = False
    window._selection_read_binding = SelectionReadBinding(
        window._client,
        window._thread_session,
        bridge_generation=lambda: window._runtime_controller._bridge_generation,
        is_closing=lambda: window._runtime_controller._closing,
        allow_untracked_responses=False,
    )


def bind_v2_selected_read_view(window: MainWindow) -> None:
    window._selected_read_presentation = SelectedReadPresentation(
        window._thread_session,
        window._history_timeline,
        window._history_pane,
        window._history_status_label,
        is_closing=lambda: window._runtime_controller._closing,
    )
    window._approval_binding = ApprovalControlBinding(
        controller=window._approval_controller,
        context_provider=window._approval_context,
        token_provider=lambda: window._runtime_controller._control_token,
        post_approval=lambda token, request_id, decision, key: window._client.post_control_approval(
            token,
            request_id=request_id,
            decision=decision,
            key=key,
        ),
        refresh_controls=window._sync_approval_controls,
        request_status=window._request_selected_status,
    )


def bind_v2_thread_workspace(
    window: MainWindow,
    *,
    open_uri: Callable[[str], bool],
    copy_clipboard: Callable[[str], object],
) -> None:
    window._history_requests = HistoryRequestCoordinator(
        window._selection_read_binding,
        window._timers.history_refresh_timer,
    )
    window._history_stream = HistoryStreamCoordinator(
        context_provider=window._history_stream_context,
        apply_status_snapshot=window._apply_activity_snapshot,
        accept_activity=window._accept_selected_activity,
        set_error=window._set_history_bottom_error,
        observe_approval_resolved=window._observe_approval_resolved_activity,
        set_stream_status=window._history_stream_status_label.setText,
        set_bottom_status=window._bottom_status_label.setText,
        request_selected_status=window._request_selected_status,
        schedule_selected_history_refresh=window._schedule_selected_history_refresh,
        set_thread_active=window._set_thread_active,
        update_thread_activity=window._update_thread_activity,
        schedule_turn_usage_snapshot=window._usage_feature.schedule_turn_snapshot,
        sync_approval_controls=window._sync_approval_controls,
        start_stream=window._client.start_stream,
        reconnect_timer=window._timers.selected_stream_retry_timer,
    )
    window._selection_result_controller = SelectionResultController(
        window._thread_session,
        window._history_timeline,
        apply_items=lambda payload, prepend, live_refresh: window._apply_items(
            payload, prepend=prepend, live_refresh=live_refresh
        ),
        apply_status=window._apply_selected_status,
        update_thread_activity=window._update_thread_activity,
        render_timeline=window._render_timeline,
        finish_request=window._finish_history_request,
        format_error=format_api_error,
        set_bottom_error=window._bottom_status_label.setText,
        set_history_error=window._set_initial_history_error,
        status_request_failed=window._on_selected_status_failed,
        apply_detail=window._apply_selected_detail,
        set_detail_error=window._set_detail_error,
        set_live_history_error=window._set_live_history_error,
        record_read_success=window._record_selected_read_success,
        record_read_error=window._record_selected_read_error,
    )
    window._thread_selection_controller = ThreadSelectionController(
        window._thread_session,
        reset_history_requests=window._history_requests.reset,
        reset_history_stream=window._history_stream.reset_selection,
        reset_history_timeline=window._reset_history_timeline,
        abort_selection_requests=window._selection_read_binding.abort_selection_requests,
        stop_selected_stream=window._client.stop_stream,
        stop_status_timer=window._timers.selected_status_timer.stop,
        show_empty_state=window._show_empty_selection,
        show_loading_state=window._show_loading_selection,
        start_status_timer=window._timers.selected_status_timer.start,
        request_snapshot=window._request_snapshot,
        selection_committed=window._on_selection_committed,
    )
    window._selection_read_binding.set_bridge_generation_changed_handler(
        window._on_selection_bridge_generation_changed
    )
    window._connect_selected_history_stream()
    window._connect_global_activity()
    window._composer_controller = ComposerController(
        window._client,
        allowed_roots=window._config.allowed_roots,
        selection_context=window._composer_selection_context,
        control_context=window._composer_control_context,
        thread_lookup=window._thread_pane._thread_for_id,
        refresh_threads=window._request_threads,
        refresh_selected_status=window._request_selected_status,
        request_thread_selection=window._request_thread_selection,
        full_access_confirmation=lambda: ask_full_access(window._composer_widget),
        activity_is_current=window._history_stream.is_current_activity,
        process_selected_status_signals=False,
        parent=window,
    )
    window._composer_binding = create_composer_widget_binding(
        window._composer_widget,
        window._composer_controller,
        parent=window,
    )
    window._composer_controller.state_changed.connect(window._sync_composer_workspace)
    window._sync_composer_workspace(window._composer_controller.state)
    window._thread_page.new_thread_requested.connect(
        window._composer_controller.start_new_thread_from_selection
    )
    window._shell.new_action_requested.connect(window._route_new_action)
    window._thread_interaction_operations = ThreadInteractionOperations(
        ThreadInteractionPorts(
            client=window._client,
            parent=window,
            thread_name=window._thread_pane.thread_name,
            update_thread_name=window._update_thread_name,
            open_uri=open_uri,
            report_status=window._bottom_status_label.setText,
            copy_to_clipboard=copy_clipboard,
        )
    )
    window._bulk_thread_naming = BulkThreadNamingController(
        BulkThreadNamingPorts(
            client=window._client,
            parent=window,
            load_untitled_threads=window._thread_pane.loaded_untitled_threads,
            request_threads=window._request_threads,
        )
    )
    window._thread_pane.thread_rename_requested.connect(
        window._thread_interaction_operations.rename_thread
    )
    window._thread_pane.thread_open_requested.connect(
        window._thread_interaction_operations.open_thread_in_codex
    )
    window._thread_pane.thread_copy_requested.connect(
        window._thread_interaction_operations.copy_thread_content
    )
    window._thread_pane.bulk_thread_naming_requested.connect(
        window._bulk_thread_naming.open_preview
    )
