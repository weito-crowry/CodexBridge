from __future__ import annotations

from collections.abc import Callable

from codex_bridge.console.common.thread_session import ThreadSession
from codex_bridge.console.history_results import SelectionResultController
from codex_bridge.console.history_timeline import HistoryTimelineState


def _controller(
    session: ThreadSession,
    events: list[object],
    update_thread_activity: Callable[[str, str], None] | None = None,
) -> SelectionResultController:
    return SelectionResultController(
        session,
        HistoryTimelineState(),
        apply_items=lambda payload, prepend, live_refresh: events.append(
            ("items", payload, prepend, live_refresh)
        ),
        apply_status=lambda payload: events.append(("status", payload)),
        update_thread_activity=update_thread_activity
        or (lambda thread_id, state: events.append(("activity", thread_id, state))),
        render_timeline=lambda: events.append(("render",)),
        finish_request=lambda key: events.append(("finish", key)),
        format_error=lambda message: message,
        set_bottom_error=lambda message: events.append(("bottom_error", message)),
        set_history_error=lambda message: events.append(("history_error", message)),
        status_request_failed=lambda message: events.append(("status_error", message)),
    )


def test_live_turn_result_updates_session_then_renders_and_finishes() -> None:
    session = ThreadSession()
    generation = session.select_thread("thread-a")
    events: list[object] = []

    def update_thread_activity(thread_id: str, state: str) -> None:
        session.update_thread_activity(thread_id, state)
        events.append(("activity", thread_id, state))

    controller = _controller(session, events, update_thread_activity)
    key = f"selection:{generation}:history:turns"

    controller.apply_success(key, {"turns": [{"id": "turn-a", "status": "in_progress"}]})

    assert session.thread_turn_statuses == {"thread-a": "in_progress"}
    assert events == [
        ("activity", "thread-a", "in_progress"),
        ("render",),
        ("finish", key),
    ]


def test_items_status_and_older_routes_keep_prefix_and_finish_behavior() -> None:
    session = ThreadSession()
    generation = session.select_thread("thread/a")
    events: list[object] = []
    controller = _controller(session, events)

    live_key = f"selection:{generation}:history:items"
    controller.apply_success(live_key, {"items": []})
    status_key = f"selection:{generation}:status"
    controller.apply_success(status_key, {"thread_id": "thread/a"})
    older_key = f"selection:{generation}:older:cursor/one"
    controller.apply_success(older_key, {"items": []})

    assert events == [
        ("items", {"items": []}, False, True),
        ("finish", live_key),
        ("status", {"thread_id": "thread/a"}),
        ("items", {"items": []}, True, False),
        ("finish", older_key),
    ]


def test_stale_success_and_error_are_ignored_and_current_error_order_is_kept() -> None:
    session = ThreadSession()
    stale_generation = session.select_thread("thread-a")
    current_generation = session.select_thread("thread-b")
    events: list[object] = []
    controller = _controller(session, events)

    controller.apply_success(f"selection:{stale_generation}:items", {"items": [{"id": "old"}]})
    controller.apply_error(f"selection:{stale_generation}:items", "stale error")
    assert events == []

    key = f"selection:{current_generation}:items"
    controller.apply_error(key, "request failed")
    controller.apply_error(f"selection:{current_generation}:history:items", "live failed")
    controller.apply_error(f"selection:{current_generation}:status", "status failed")

    assert events == [
        ("bottom_error", "request failed"),
        ("history_error", "request failed"),
        ("finish", key),
        ("bottom_error", "live failed"),
        ("finish", f"selection:{current_generation}:history:items"),
        ("bottom_error", "status failed"),
        ("status_error", "status failed"),
        ("finish", f"selection:{current_generation}:status"),
    ]
