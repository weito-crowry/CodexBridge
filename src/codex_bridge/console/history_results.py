from __future__ import annotations

from collections.abc import Callable

from .common.thread_session import ThreadSession
from .history_timeline import ACTIVE_TURN_STATES, HistoryTimelineState


class SelectionResultController:
    """Applies selected-thread results without owning MainWindow or its widgets."""

    def __init__(
        self,
        session: ThreadSession,
        timeline: HistoryTimelineState,
        *,
        apply_items: Callable[[object, bool, bool], None],
        apply_status: Callable[[object], None],
        update_thread_activity: Callable[[str, str], None],
        render_timeline: Callable[[], None],
        finish_request: Callable[[str], None],
        format_error: Callable[[str], str],
        set_bottom_error: Callable[[str], None],
        set_history_error: Callable[[str], None],
        status_request_failed: Callable[[str], None],
        apply_detail: Callable[[object], None] | None = None,
        set_detail_error: Callable[[str], None] | None = None,
        set_live_history_error: Callable[[str], None] | None = None,
        record_read_success: Callable[[str], None] | None = None,
        record_read_error: Callable[[str, str], None] | None = None,
    ) -> None:
        self._session = session
        self._timeline = timeline
        self._apply_items = apply_items
        self._apply_status = apply_status
        self._update_thread_activity = update_thread_activity
        self._render_timeline = render_timeline
        self._finish_request = finish_request
        self._format_error = format_error
        self._set_bottom_error = set_bottom_error
        self._set_history_error = set_history_error
        self._status_request_failed = status_request_failed
        self._apply_detail = apply_detail or (lambda _payload: None)
        self._set_detail_error = set_detail_error or (lambda _message: None)
        self._set_live_history_error = set_live_history_error or (lambda _message: None)
        self._record_read_success = record_read_success
        self._record_read_error = record_read_error

    def apply_success(self, key: str, payload: object) -> None:
        selection = self._session.current_selection(key)
        if selection is None:
            return
        _, suffix = selection
        live_refresh = suffix.startswith("history:")
        if live_refresh:
            suffix = suffix.removeprefix("history:")
        if suffix == "detail":
            self._apply_detail(payload)
            if self._record_read_success is not None:
                self._record_read_success(suffix)
            return
        if suffix == "turns":
            has_active_turn = self._timeline.apply_turns(payload, live_refresh=live_refresh)
            if has_active_turn is not None:
                thread_id = self._session.selected_thread_id
                if thread_id is not None:
                    active_states = [
                        state
                        for state in self._timeline.turn_statuses.values()
                        if state in ACTIVE_TURN_STATES
                    ]
                    self._update_thread_activity(
                        thread_id, active_states[-1] if active_states else "completed"
                    )
                self._render_timeline()
            if self._record_read_success is not None:
                self._record_read_success(suffix)
            self._finish_request(key)
            return
        if suffix == "items":
            self._apply_items(payload, False, live_refresh)
            if self._record_read_success is not None:
                self._record_read_success(suffix)
            self._finish_request(key)
            return
        if suffix == "status":
            self._apply_status(payload)
            if self._record_read_success is not None:
                self._record_read_success(suffix)
            return
        if suffix.startswith("older:"):
            self._apply_items(payload, True, False)
            if self._record_read_success is not None:
                self._record_read_success("older")
            self._finish_request(key)

    def apply_error(self, key: str, message: str) -> None:
        selection = self._session.current_selection(key)
        if selection is None:
            return
        _, suffix = selection
        live_refresh = suffix.startswith("history:")
        if live_refresh:
            suffix = suffix.removeprefix("history:")
        display_message = self._format_error(message)
        self._set_bottom_error(display_message)
        if self._record_read_error is not None:
            read_kind = "older" if suffix.startswith("older:") else suffix
            self._record_read_error(read_kind, display_message)
        else:
            if suffix in {"items", "turns"} or suffix.startswith("older:"):
                if not live_refresh:
                    self._set_history_error(display_message)
                else:
                    self._set_live_history_error(display_message)
            elif suffix == "detail":
                self._set_detail_error(display_message)
        if suffix == "status":
            self._status_request_failed(message)
        self._finish_request(key)
