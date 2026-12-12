from __future__ import annotations

from collections.abc import Callable

from .thread_session import ThreadSession


class ThreadSelectionController:
    """Runs the V1 selection reset sequence through explicit UI callbacks."""

    def __init__(
        self,
        session: ThreadSession,
        *,
        reset_history_requests: Callable[[], None],
        reset_history_stream: Callable[[str | None], None],
        reset_history_timeline: Callable[[], None],
        abort_selection_requests: Callable[[], None],
        stop_selected_stream: Callable[[], None],
        stop_status_timer: Callable[[], None],
        show_empty_state: Callable[[], None],
        show_loading_state: Callable[[], None],
        start_status_timer: Callable[[], None],
        request_snapshot: Callable[[int], None],
    ) -> None:
        self._session = session
        self._reset_history_requests = reset_history_requests
        self._reset_history_stream = reset_history_stream
        self._reset_history_timeline = reset_history_timeline
        self._abort_selection_requests = abort_selection_requests
        self._stop_selected_stream = stop_selected_stream
        self._stop_status_timer = stop_status_timer
        self._show_empty_state = show_empty_state
        self._show_loading_state = show_loading_state
        self._start_status_timer = start_status_timer
        self._request_snapshot = request_snapshot

    def select_thread(self, thread_id: str | None) -> None:
        if thread_id == self._session.selected_thread_id:
            return
        generation = self._session.select_thread(thread_id)
        self._reset_history_requests()
        self._reset_history_stream(thread_id)
        self._reset_history_timeline()
        self._abort_selection_requests()
        self._stop_selected_stream()
        self._stop_status_timer()
        if thread_id is None:
            self._show_empty_state()
            return
        self._show_loading_state()
        self._start_status_timer()
        self._request_snapshot(generation)
