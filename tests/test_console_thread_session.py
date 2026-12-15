from __future__ import annotations

from collections.abc import Mapping

import pytest

from codex_bridge.console.common.thread_session import ThreadSession


def test_selection_generation_and_thread_id_share_one_session() -> None:
    session = ThreadSession()

    assert session.selected_thread_id is None
    assert session.selection_generation == 0
    assert session.select_thread("thread-a") == 1
    assert session.selected_thread_id == "thread-a"
    assert session.select_thread("thread-b") == 2
    assert session.selected_thread_id == "thread-b"
    assert session.select_thread(None) == 3
    assert session.selected_thread_id is None


def test_thread_list_status_merge_preserves_only_existing_visible_observations() -> None:
    session = ThreadSession()
    session.replace_thread_turn_statuses(
        {"thread-a": "needs_approval", "not-listed": "in_progress"}
    )

    def observe_status(thread: Mapping[str, object]) -> tuple[bool, str | None]:
        thread_id = thread["id"]
        if thread_id == "thread-a":
            return False, None
        if thread_id == "thread-b":
            return True, None
        return True, "in_progress"

    snapshot = session.merge_thread_list_statuses(
        [
            {"id": "thread-a"},
            {"id": "thread-b"},
            {"id": "thread-c"},
        ],
        observe_status,
    )

    assert snapshot.thread_turn_statuses == {
        "thread-a": "needs_approval",
        "thread-c": "in_progress",
    }
    assert snapshot.active_thread_ids == frozenset({"thread-a", "thread-c"})
    assert "not-listed" not in session.thread_turn_statuses


def test_set_active_and_update_activity_keep_their_distinct_meanings() -> None:
    session = ThreadSession()

    session.set_thread_active("thread-a", True)
    assert session.active_thread_ids == {"thread-a"}
    assert session.thread_turn_statuses == {}

    session.update_thread_activity("thread-a", "needs_input")
    assert session.thread_turn_statuses == {"thread-a": "needs_input"}
    assert session.active_thread_ids == {"thread-a"}

    session.set_thread_active("thread-a", False)
    assert session.thread_turn_statuses == {"thread-a": "needs_input"}
    assert session.active_thread_ids == set()

    session.update_thread_activity("thread-a", "completed")
    assert session.thread_turn_statuses == {}
    assert session.active_thread_ids == set()


def test_session_snapshot_does_not_expose_mutable_status_collections() -> None:
    session = ThreadSession()
    session.replace_thread_turn_statuses({"thread-a": "in_progress"})
    session.set_thread_active("thread-a", True)

    snapshot = session.snapshot()

    with pytest.raises(TypeError):
        snapshot.thread_turn_statuses["thread-b"] = "needs_input"  # type: ignore[index]
    assert snapshot.active_thread_ids == frozenset({"thread-a"})
