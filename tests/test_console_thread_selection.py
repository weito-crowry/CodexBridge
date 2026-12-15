from __future__ import annotations

from codex_bridge.console.common.thread_selection import ThreadSelectionController
from codex_bridge.console.common.thread_session import ThreadSession


def _controller(session: ThreadSession, events: list[object]) -> ThreadSelectionController:
    def record(name: str, *values: object) -> None:
        events.append((name, *values))

    return ThreadSelectionController(
        session,
        reset_history_requests=lambda: record(
            "history_requests_reset", session.selection_generation, session.selected_thread_id
        ),
        reset_history_stream=lambda thread_id: record("history_stream_reset", thread_id),
        reset_history_timeline=lambda: record("timeline_reset"),
        abort_selection_requests=lambda: record("selection_requests_aborted"),
        stop_selected_stream=lambda: record("selected_stream_stopped"),
        stop_status_timer=lambda: record("status_timer_stopped"),
        show_empty_state=lambda: record("empty_state_shown"),
        show_loading_state=lambda: record("loading_state_shown"),
        start_status_timer=lambda: record("status_timer_started"),
        request_snapshot=lambda generation: record("snapshot_requested", generation),
    )


def test_select_thread_keeps_generation_reset_loading_and_snapshot_order() -> None:
    session = ThreadSession()
    events: list[object] = []
    controller = _controller(session, events)

    controller.select_thread("thread-b")

    assert session.selection_generation == 1
    assert session.selected_thread_id == "thread-b"
    assert events == [
        ("history_requests_reset", 1, "thread-b"),
        ("history_stream_reset", "thread-b"),
        ("timeline_reset",),
        ("selection_requests_aborted",),
        ("selected_stream_stopped",),
        ("status_timer_stopped",),
        ("loading_state_shown",),
        ("status_timer_started",),
        ("snapshot_requested", 1),
    ]


def test_clearing_selection_resets_old_stream_and_restores_empty_state() -> None:
    session = ThreadSession()
    session.select_thread("thread-a")
    events: list[object] = []
    controller = _controller(session, events)

    controller.select_thread(None)

    assert session.selection_generation == 2
    assert session.selected_thread_id is None
    assert events == [
        ("history_requests_reset", 2, None),
        ("history_stream_reset", None),
        ("timeline_reset",),
        ("selection_requests_aborted",),
        ("selected_stream_stopped",),
        ("status_timer_stopped",),
        ("empty_state_shown",),
    ]


def test_selecting_the_current_thread_again_does_not_restart_its_history() -> None:
    session = ThreadSession()
    session.select_thread("thread-a")
    events: list[object] = []
    controller = _controller(session, events)

    controller.select_thread("thread-a")

    assert session.selection_generation == 1
    assert session.selected_thread_id == "thread-a"
    assert events == []
