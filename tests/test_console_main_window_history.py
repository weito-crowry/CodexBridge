from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QTextBrowser,
)

from codex_bridge.console.main_window import MainWindow
from tests.console_main_window_test_support import (
    FakeClient,
    _activity,
    _application,
    _complete_history_snapshot,
    _config,
    _history_activity,
    _history_items,
    _item,
    _usage_window,
    _wait_for_qt_timer,
)


def _entry(model: str, effort: str) -> dict[str, object]:
    return {
        "model_candidates": [{"model": model, "reasoning_effort": effort}],
        "model_resolution_status": "resolved",
    }


def test_main_window_requests_snapshot_and_applies_connected_status() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)

    window.select_thread("thread-a")
    keys = {key for key, _, _ in client.requests}
    assert any(key.endswith(":detail") for key in keys)
    assert any(key.endswith(":turns") for key in keys)
    assert any(key.endswith(":items") for key in keys)
    status_key = next(key for key in keys if key.endswith(":status"))
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})
    client.result(status_key, {"state": "completed", "recent_activities": []})

    assert "connected" in window.bridge_status_label.text().casefold()
    assert "ready" in window.app_server_status_label.text().casefold()
    assert client.streams == [("thread-a", 1)]
    window.close()


def test_selected_thread_turn_status_snapshots_keep_running_and_waiting_distinct() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    client.result("threads", {"threads": [{"id": "thread-a", "name": "A"}]})
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))

    def thread_item():
        return next(
            item
            for group_index in range(window.thread_pane.list_widget.topLevelItemCount())
            for group in [window.thread_pane.list_widget.topLevelItem(group_index)]
            for child_index in range(group.childCount())
            for item in [group.child(child_index)]
            if item.data(0, Qt.ItemDataRole.UserRole) == "thread-a"
        )

    for state, expected_prefix in (
        ("in_progress", None),
        ("needs_approval", "\u23f8 "),
        ("needs_input", "\u270e "),
        ("needs_user_input", "\u270e "),
    ):
        client.result(
            status_key,
            {"thread_id": "thread-a", "state": state, "recent_activities": []},
        )
        assert window._thread_turn_statuses["thread-a"] == state
        item = thread_item()
        if expected_prefix is None:
            assert item.text(0) == "A"
            assert not item.icon(0).isNull()
        else:
            assert item.text(0).startswith(expected_prefix)
            assert item.icon(0).isNull()

    for state in ("locked", "stopping", "completed"):
        client.result(
            status_key,
            {"thread_id": "thread-a", "state": state, "recent_activities": []},
        )
        assert "thread-a" not in window._thread_turn_statuses
        assert thread_item().text(0) == "A"
    window.close()


def test_thread_list_runtime_flags_show_waiting_without_calling_it_running() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    client.result(
        "threads",
        {
            "threads": [
                {
                    "id": "running",
                    "name": "Running",
                    "runtime_status": {"type": "active", "active_flags": []},
                },
                {
                    "id": "approval",
                    "name": "Approval",
                    "runtime_status": {
                        "type": "active",
                        "active_flags": ["waitingOnApproval"],
                    },
                },
                {
                    "id": "input",
                    "name": "Input",
                    "runtime_status": {
                        "type": "active",
                        "active_flags": ["waitingOnUserInput"],
                    },
                },
                {"id": "idle", "name": "Idle", "runtime_status": {"type": "idle"}},
                {"id": "invalid", "name": "Invalid", "runtime_status": {"type": "active"}},
            ]
        },
    )

    def thread_item(thread_id: str):
        return next(
            item
            for group_index in range(window.thread_pane.list_widget.topLevelItemCount())
            for group in [window.thread_pane.list_widget.topLevelItem(group_index)]
            for child_index in range(group.childCount())
            for item in [group.child(child_index)]
            if item.data(0, Qt.ItemDataRole.UserRole) == thread_id
        )

    assert thread_item("running").text(0) == "Running"
    assert not thread_item("running").icon(0).isNull()
    assert thread_item("approval").text(0) == "\u23f8 Approval"
    assert thread_item("input").text(0) == "\u270e Input"
    assert thread_item("idle").text(0) == "Idle"
    assert thread_item("invalid").text(0) == "Invalid"
    assert window.thread_pane.thread_count == 5
    window.close()


def test_non_turn_activity_does_not_replace_observed_turn_status() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    client.result("threads", {"threads": [{"id": "thread-a", "name": "A"}]})
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    client.result(
        status_key,
        {"thread_id": "thread-a", "state": "needs_approval", "recent_activities": []},
    )
    activity = {
        "activity_id": "command-started",
        "thread_id": "thread-a",
        "turn_id": "turn-a",
        "type": "command_started",
        "status": "in_progress",
        "summary": "Command started",
        "details": {},
    }

    client.activity(window._selection_generation, activity)

    assert window._thread_turn_statuses["thread-a"] == "needs_approval"
    window.close()


def test_thread_list_keeps_selected_status_fallback_when_runtime_status_is_missing() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    client.result("threads", {"threads": [{"id": "thread-a", "name": "A"}]})
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    client.result(
        status_key,
        {"thread_id": "thread-a", "state": "needs_approval", "recent_activities": []},
    )

    client.result("threads", {"threads": [{"id": "thread-a", "name": "A"}]})

    assert window._thread_turn_statuses["thread-a"] == "needs_approval"
    assert window.thread_pane._thread_for_id("thread-a") is not None
    window.close()


def test_turn_history_status_is_projected_into_thread_list() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    client.result("threads", {"threads": [{"id": "thread-a", "name": "A"}]})
    window.select_thread("thread-a")
    turns_key = f"selection:{window._selection_generation}:turns"

    client.result(turns_key, {"turns": [{"id": "turn-a", "status": "needs_input"}]})

    assert window._thread_turn_statuses["thread-a"] == "needs_input"
    assert window.thread_pane._thread_for_id("thread-a") is not None
    window.close()


def test_history_activity_refresh_is_debounced_and_does_not_request_status() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    _complete_history_snapshot(client, window._selection_generation)
    client.requests.clear()

    non_target_activity = _history_activity("approval_requested", "approval", "thread-a")
    non_target_activity["status"] = "requested"
    client.activity(window._selection_generation, non_target_activity)
    assert not window._history_refresh_timer.isActive()
    assert any(path.endswith("/status") for _, path, _ in client.requests)
    client.requests.clear()

    for activity_type in ("command_started", "agent_commentary", "file_change_completed"):
        client.activity(
            window._selection_generation,
            _history_activity(activity_type, activity_type, "thread-a"),
        )

    assert window._history_refresh_timer.isActive()
    assert window._history_refresh_timer.isSingleShot()
    assert window._history_refresh_timer.interval() == 250
    assert client.requests == []

    _wait_for_qt_timer(300)

    history_requests = [request for request in client.requests if ":history:" in request[0]]
    assert {key.rsplit(":", 1)[-1] for key, _, _ in history_requests} == {"turns", "items"}
    assert len(history_requests) == 2
    assert all(path.endswith(("/turns", "/items")) for _, path, _ in history_requests)
    assert not any(path.endswith("/status") for _, path, _ in client.requests)
    window.close()


def test_transient_item_events_refresh_history_without_activity_pane_append() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    _complete_history_snapshot(client, window._selection_generation)
    client.requests.clear()
    activity_count = window.activity_pane.activity_list.count()

    client.activity(
        window._selection_generation,
        _history_activity("item_started", "item-start", "thread-a"),
    )
    assert window.activity_pane.activity_list.count() == activity_count
    assert window._history_refresh_timer.isActive()
    assert window._history_refresh_timer.interval() == 250

    client.activity(
        window._selection_generation,
        _history_activity("item_completed", "item-complete", "thread-a"),
    )
    _wait_for_qt_timer(300)
    history_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(history_requests) == 2
    assert {key.rsplit(":", 1)[-1] for key, _, _ in history_requests} == {"turns", "items"}
    assert window.activity_pane.activity_list.count() == activity_count
    window.close()


def test_history_refresh_keeps_one_pending_refresh_while_requests_are_in_flight() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    _complete_history_snapshot(client, window._selection_generation)
    client.requests.clear()
    generation = window._selection_generation

    client.activity(generation, _history_activity("command_started", "first", "thread-a"))
    _wait_for_qt_timer(300)
    first_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(first_requests) == 2

    client.activity(generation, _history_activity("item_completed", "second", "thread-a"))
    _wait_for_qt_timer(300)
    assert len([request for request in client.requests if ":history:" in request[0]]) == 2

    for key, _, _ in first_requests:
        if key.endswith(":turns"):
            client.failure(key, "Bridge unavailable")
        else:
            client.result(key, {"items": []})
    assert window._history_refresh_timer.isActive()

    _wait_for_qt_timer(300)
    all_history_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(all_history_requests) == 4
    second_requests = all_history_requests[2:]
    for key, _, _ in second_requests:
        if key.endswith(":turns"):
            client.result(key, {"turns": []})
        else:
            client.result(key, {"items": []})
    _wait_for_qt_timer(300)
    assert len([request for request in client.requests if ":history:" in request[0]]) == 4
    window.close()


def test_history_refresh_state_and_responses_are_isolated_by_thread_selection() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    _complete_history_snapshot(client, window._selection_generation)
    client.requests.clear()
    first_generation = window._selection_generation

    client.activity(
        first_generation,
        _history_activity("agent_message", "thread-a-event", "thread-a"),
    )
    _wait_for_qt_timer(300)
    first_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(first_requests) == 2
    client.activity(
        first_generation,
        _history_activity("command_completed", "pending-a", "thread-a"),
    )
    _wait_for_qt_timer(300)
    window.select_thread("thread-b")
    assert not window._history_refresh_timer.isActive()
    assert window._history_refresh_pending is False

    _complete_history_snapshot(client, window._selection_generation)

    client.activity(
        first_generation,
        _history_activity("item_started", "stale-item", "thread-a"),
    )
    assert not window._history_refresh_timer.isActive()

    old_items_key = next(key for key, _, _ in first_requests if key.endswith(":items"))
    client.result(
        old_items_key,
        {"items": [{"turn_id": "old", "item": _item("stale", "agentMessage", text="STALE")}]},
    )
    assert window._timeline_entries == []

    client.requests.clear()
    client.activity(
        window._selection_generation,
        _history_activity("command_started", "thread-b-event", "thread-b"),
    )
    _wait_for_qt_timer(300)
    current_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(current_requests) == 2
    assert all(
        key.startswith(f"selection:{window._selection_generation}:history:")
        for key, _, _ in current_requests
    )
    window.close()


@pytest.mark.parametrize("failed_suffix", ["items", "turns"])
@pytest.mark.parametrize("mode", ["Conversation", "Details"])
def test_live_history_failure_preserves_timeline_and_scroll_position(
    failed_suffix: str, mode: str
) -> None:
    application = _application()
    client = FakeClient()
    window = _usage_window(client)
    window.history_pane.set_mode(mode)
    window.resize(1_000, 650)
    window.show()
    window.select_thread("thread-a")
    generation = window._selection_generation
    client.result(
        f"selection:{generation}:turns",
        {"turns": [{"id": "turn-a", "status": "completed"}]},
    )
    client.result(f"selection:{generation}:items", _history_items(32))
    _wait_for_qt_timer(50)

    scrollbar = window.history_pane._scroll.verticalScrollBar()
    assert scrollbar.maximum() > 0
    scrollbar.setValue(scrollbar.maximum() // 2)
    for _ in range(4):
        application.processEvents()
    old_value = scrollbar.value()
    old_entries = list(window._timeline_entries)
    window.history_pane._follow_newest = False
    assert not window.history_pane._follow_newest

    client.activity(generation, _history_activity("agent_commentary", "live", "thread-a"))
    _wait_for_qt_timer(300)
    live_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(live_requests) == 2
    failed_key = next(key for key, _, _ in live_requests if key.endswith(failed_suffix))
    client.failure(failed_key, "Temporary live history failure")

    assert window._timeline_entries == old_entries
    display_rows = {
        "historyCard",
        "conversationUser",
        "conversationAgent",
        "conversationCommentary",
        "conversationPlan",
        "conversationEvent",
    }
    assert any(
        widget.objectName() in display_rows
        for widget in window.history_pane._content.findChildren(QFrame)
    )
    assert not window.history_pane._empty_label.isVisible()
    assert scrollbar.value() == old_value
    assert not window.history_pane._follow_newest
    assert "Temporary live history failure" in window.bottom_status_label.text()

    remaining_key = next(key for key, _, _ in live_requests if key != failed_key)
    if remaining_key.endswith(":items"):
        client.result(remaining_key, {"items": []})
    else:
        client.result(remaining_key, {"turns": []})
    window.close()


def test_initial_history_request_is_serialized_before_live_reconciliation() -> None:
    _application()
    client = FakeClient()
    window = _usage_window(client)
    window.select_thread("thread-a")
    generation = window._selection_generation
    initial_items_key = f"selection:{generation}:items"
    initial_turns_key = f"selection:{generation}:turns"

    client.activity(generation, _history_activity("agent_message", "new-message", "thread-a"))
    _wait_for_qt_timer(300)

    assert not any(":history:" in key for key, _, _ in client.requests)
    assert window._history_refresh_pending

    client.result(initial_turns_key, {"turns": [{"id": "turn-a", "status": "in_progress"}]})
    client.result(
        initial_items_key,
        {"items": [{"turn_id": "turn-a", "item": _item("old", "agentMessage", text="old")}]},
    )
    _wait_for_qt_timer(300)
    live_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(live_requests) == 2

    for key, _, _ in live_requests:
        if key.endswith(":turns"):
            client.result(key, {"turns": [{"id": "turn-a", "status": "completed"}]})
        else:
            client.result(
                key,
                {
                    "items": [
                        {"turn_id": "turn-a", "item": _item("new", "agentMessage", text="new")}
                    ]
                },
            )

    assert [entry.item_id for entry in window._timeline_entries] == ["old", "new"]
    assert window._turn_statuses["turn-a"] == "completed"
    window.close()


def test_manual_snapshot_waits_for_active_history_request_and_replaces_it() -> None:
    _application()
    client = FakeClient()
    window = _usage_window(client)
    window.select_thread("thread-a")
    generation = window._selection_generation
    items_key = f"selection:{generation}:items"
    turns_key = f"selection:{generation}:turns"

    window.refresh()
    assert sum(key == items_key for key, _, _ in client.requests) == 1
    assert sum(key == turns_key for key, _, _ in client.requests) == 1

    client.result(turns_key, {"turns": [{"id": "turn-a", "status": "in_progress"}]})
    client.result(
        items_key,
        {"items": [{"turn_id": "turn-a", "item": _item("old", "agentMessage", text="old")}]},
    )
    assert sum(key == items_key for key, _, _ in client.requests) == 2
    assert sum(key == turns_key for key, _, _ in client.requests) == 2

    client.result(turns_key, {"turns": [{"id": "turn-a", "status": "completed"}]})
    client.result(
        items_key,
        {"items": [{"turn_id": "turn-a", "item": _item("new", "agentMessage", text="new")}]},
    )
    assert [entry.item_id for entry in window._timeline_entries] == ["new"]
    window.close()


def test_live_turn_statuses_merge_and_explicit_snapshot_replaces() -> None:
    _application()
    client = FakeClient()
    window = _usage_window(client)
    window.select_thread("thread-a")
    generation = window._selection_generation
    client.result(
        f"selection:{generation}:turns",
        {
            "turns": [
                {"id": "turn-old", "status": "completed"},
                {"id": "turn-latest", "status": "in_progress"},
            ]
        },
    )
    client.result(
        f"selection:{generation}:items",
        {
            "items": [
                {"turn_id": "turn-latest", "item": _item("latest", "agentMessage", text="latest")}
            ],
            "next_cursor": "older-turn",
        },
    )
    window.load_older()
    older_key = next(key for key, _, _ in client.requests if ":older:" in key)
    client.result(
        older_key,
        {
            "items": [
                {"turn_id": "turn-latest", "item": _item("latest", "agentMessage", text="latest")},
                {"turn_id": "turn-old", "item": _item("old", "agentMessage", text="old")},
            ],
            "next_cursor": None,
        },
    )

    client.activity(generation, _history_activity("turn_completed", "completed", "thread-a"))
    _wait_for_qt_timer(300)
    live_requests = [request for request in client.requests if ":history:" in request[0]]
    for key, _, _ in live_requests:
        if key.endswith(":turns"):
            client.result(key, {"turns": [{"id": "turn-latest", "status": "completed"}]})
        else:
            client.result(
                key,
                {
                    "items": [
                        {
                            "turn_id": "turn-latest",
                            "item": _item("latest", "agentMessage", text="latest updated"),
                        }
                    ]
                },
            )

    assert window._turn_statuses == {
        "turn-old": "completed",
        "turn-latest": "completed",
    }
    headers = [label.text() for label in window.history_pane.findChildren(QLabel, "turnSeparator")]
    assert any("completed" in header for header in headers)

    window._request_snapshot(generation)
    client.result(
        f"selection:{generation}:turns",
        {"turns": [{"id": "turn-latest", "status": "failed"}]},
    )
    client.result(
        f"selection:{generation}:items",
        {
            "items": [
                {
                    "turn_id": "turn-latest",
                    "item": _item("latest", "agentMessage", text="latest"),
                }
            ]
        },
    )
    assert window._turn_statuses == {"turn-latest": "failed"}
    window.close()


def test_sse_reconnect_schedules_one_history_reconciliation_after_first_connect() -> None:
    _application()
    client = FakeClient()
    window = _usage_window(client)
    window.select_thread("thread-a")
    generation = window._selection_generation
    _complete_history_snapshot(client, generation)
    status_key = f"selection:{generation}:status"
    client.result(status_key, {"thread_id": "thread-a", "state": "running"})

    client.stream_state_changed.emit(generation, "connected")
    assert not window._history_refresh_timer.isActive()
    assert not any(":history:" in key for key, _, _ in client.requests)

    client.stream_state_changed.emit(generation, "disconnected")
    client.stream_state_changed.emit(generation, "reconnecting")
    client.stream_state_changed.emit(generation, "connected")
    client.stream_state_changed.emit(generation, "connected")
    client.stream_state_changed.emit(generation, "connected")
    assert window._history_refresh_timer.isActive()

    _wait_for_qt_timer(300)
    history_requests = [request for request in client.requests if ":history:" in request[0]]
    assert len(history_requests) == 2
    assert {key.rsplit(":", 1)[-1] for key, _, _ in history_requests} == {"turns", "items"}
    window.close()


def test_main_window_resolves_pending_approval_and_refreshes_on_sse() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    client.result(
        status_key,
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "current_diff": "",
            "pending_request": {
                "request_id": "approval-1",
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
                "summary": "run checks",
            },
            "recent_activities": [],
        },
    )
    window._runtime_state = "console_started"
    window._control_token = "owned-bridge-token"
    window._sync_approval_controls()

    assert window.activity_pane.allow_once_button.isEnabled()
    window.activity_pane.allow_once_button.click()

    assert client.approval_requests[0][:3] == (
        "owned-bridge-token",
        "approval-1",
        "accept",
    )
    approval_key = client.approval_requests[0][3]
    assert approval_key.startswith("control:approval:")
    assert not window.activity_pane.allow_once_button.isEnabled()
    client.control_success(approval_key)
    assert window.activity_pane._approval_feedback.text() == "Approval sent. Refreshing status…"

    before_refresh = len(client.requests)
    client.activity(
        window._selection_generation,
        {
            "activity_id": "approval-resolved",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "request_id": "approval-1",
            "type": "approval_resolved",
            "status": "resolved",
            "summary": "run checks",
            "details": {},
        },
    )
    assert len(client.requests) > before_refresh
    assert not window.activity_pane.allow_once_button.isEnabled()
    window.close()


def test_idless_approval_resolved_event_refreshes_without_resolving_current_request() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    client.result(
        status_key,
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "pending_request": {
                "request_id": "approval-current",
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
            },
        },
    )
    status_count = sum(key.endswith(":status") for key, _, _ in client.requests)

    client.activity(
        client.streams[-1][1],
        {
            "activity_id": "approval-resolved-without-id",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "type": "approval_resolved",
            "status": "resolved",
        },
    )

    assert not window._approval_controller.state.resolved
    assert window._approval_controller.state.request_id == "approval-current"
    assert sum(key.endswith(":status") for key, _, _ in client.requests) == status_count + 1
    window.close()


def test_composer_uses_current_stream_identity_after_bridge_generation_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.thread_pane.thread_selected.emit("thread-a")
    selection_generation = window._selection_generation
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    initial_status = {
        "thread_id": "thread-a",
        "state": "completed",
        "turn_id": "turn-before-restart",
        "recent_activities": [],
    }
    client.result(status_key, initial_status)
    first_stream_generation = client.streams[-1][1]
    assert first_stream_generation == selection_generation

    window._control_token = "owned-token"
    window._detached_launch_started = True
    window._runtime_state = "console_started"
    assert window._bridge_control_allowed()
    window._bridge_generation += 1
    stale_before_restart = {
        "activity_id": "stale-before-restart",
        "thread_id": "thread-a",
        "type": "turn_started",
        "status": "in_progress",
        "turn_id": "stale-turn",
    }
    client.activity(first_stream_generation, stale_before_restart)
    assert window._composer_controller._current_state == (
        "completed",
        "turn-before-restart",
        False,
    )

    window._request_selected_status()
    restarted_status_key = client.requests[-1][0]
    client.result(restarted_status_key, initial_status)
    current_stream_generation = client.streams[-1][1]
    assert current_stream_generation != selection_generation
    monkeypatch.setattr(
        client,
        "get_control_json",
        lambda path, token, *, key: True,
        raising=False,
    )
    window._composer_controller.sync_bridge_ownership()

    client.activity(first_stream_generation, stale_before_restart)
    assert window._composer_controller._current_state == (
        "completed",
        "turn-before-restart",
        False,
    )

    window.composer_widget.input.setPlainText("continue after restart")
    running_activity = {
        "activity_id": "current-turn-started",
        "thread_id": "thread-a",
        "type": "turn_started",
        "status": "in_progress",
        "turn_id": "turn-after-restart",
    }
    client.activity(current_stream_generation, running_activity)
    assert window._composer_controller._current_state == (
        "in_progress",
        "turn-after-restart",
        False,
    )
    assert window.composer_widget.stop_button.isEnabled()
    assert not window.composer_widget.send_button.isEnabled()
    assert (
        sum(row.activity_id == "current-turn-started" for row in window._activity_state.rows) == 1
    )
    assert window._composer_controller.stop()
    stop_path, _stop_payload, _token, stop_key = client.control_json_posts[-1]
    assert stop_path == ("/ui-api/control/threads/thread-a/turns/turn-after-restart/interrupt")
    client.control_json_result(
        stop_key,
        {
            "thread_id": "thread-a",
            "turn_id": "turn-after-restart",
            "state": "in_progress",
        },
    )

    client.activity(
        current_stream_generation,
        {
            "activity_id": "current-turn-completed",
            "thread_id": "thread-a",
            "type": "turn_completed",
            "status": "completed",
            "turn_id": "turn-after-restart",
        },
    )
    assert window._composer_controller._current_state == (
        "completed",
        "turn-after-restart",
        False,
    )
    assert window.composer_widget.stop_button.isHidden()
    assert window.composer_widget.send_button.isEnabled()
    assert window._composer_controller.send()
    assert client.control_json_posts[-1][1]["prompt"] == "continue after restart"

    for activity_id, activity_type, turn_id, expected_state in (
        ("current-approval-requested", "approval_requested", "approval-turn", "needs_approval"),
        ("current-input-requested", "user_input_requested", "input-turn", "needs_input"),
    ):
        client.activity(
            current_stream_generation,
            {
                "activity_id": activity_id,
                "thread_id": "thread-a",
                "type": activity_type,
                "status": "requested",
                "turn_id": turn_id,
            },
        )
        assert window._composer_controller._current_state == (expected_state, turn_id, True)
        assert window.composer_widget.stop_button.isHidden()
    window.close()


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_old_approval_result_does_not_update_new_selection(outcome: str) -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    status_a = next(key for key, _, _ in client.requests if key.endswith(":status"))
    snapshot_a = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": "approval-a",
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "summary": "run A",
        },
        "recent_activities": [],
    }
    client.result(status_a, snapshot_a)
    window._runtime_state = "console_started"
    window._control_token = "owned-token"
    window._sync_approval_controls()
    window.activity_pane.allow_once_button.click()
    request_key = client.approval_requests[-1][-1]

    window.select_thread("thread-b")
    status_b = [key for key, _, _ in client.requests if key.endswith(":status")][-1]
    client.result(
        status_b,
        {
            "thread_id": "thread-b",
            "state": "needs_approval",
            "pending_request": {
                "request_id": "approval-b",
                "method": "item/fileChange/requestApproval",
                "thread_id": "thread-b",
                "turn_id": "turn-b",
                "summary": "change B",
            },
            "recent_activities": [],
        },
    )

    assert not window.activity_pane.allow_once_button.isEnabled()
    if outcome == "success":
        client.control_success(request_key)
    else:
        client.control_failure(request_key, "Approval request failed")

    assert window.activity_pane.approval_request_id == "approval-b"
    assert not window.activity_pane._approval_feedback.text()
    assert window.activity_pane.allow_once_button.isEnabled()
    assert not window._approval_control_pending
    window.close()


def test_same_pending_approval_snapshot_keeps_inflight_busy() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    snapshot = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": 21,
            "method": "item/commandExecution/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
        },
    }
    client.result(status_key, snapshot)
    window._runtime_state = "console_started"
    window._control_token = "owned-token"
    window._sync_approval_controls()
    window.activity_pane.allow_once_button.click()

    client.result(status_key, snapshot)

    assert not window.activity_pane.allow_once_button.isEnabled()
    assert "Resolving" in window.activity_pane._approval_feedback.text()
    window.close()


def test_synchronous_approval_conflict_and_false_return_refresh_only_once() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    client.result(
        status_key,
        {
            "thread_id": "thread-a",
            "state": "needs_approval",
            "pending_request": {
                "request_id": 31,
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-a",
                "turn_id": "turn-a",
            },
        },
    )
    window._runtime_state = "console_started"
    window._control_token = "owned-token"
    window._sync_approval_controls()

    def reject_synchronously(token, *, request_id, decision, key):
        client.control_failure(key, "Approval already resolved")
        return False

    client.post_control_approval = reject_synchronously
    status_requests_before = sum(key.endswith(":status") for key, _, _ in client.requests)
    window.activity_pane.allow_once_button.click()

    status_requests_after = sum(key.endswith(":status") for key, _, _ in client.requests)
    assert status_requests_after == status_requests_before + 1
    assert window._approval_controller.state.resolved
    assert "already resolved" in window.activity_pane._approval_feedback.text().casefold()
    assert not window._approval_control_pending
    window.close()


def test_external_bridge_approval_is_read_only_and_conflict_is_nonfatal() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    pending_snapshot = {
        "thread_id": "thread-a",
        "state": "needs_approval",
        "pending_request": {
            "request_id": 9,
            "method": "item/fileChange/requestApproval",
            "thread_id": "thread-a",
            "turn_id": "turn-a",
            "summary": "change files",
        },
        "recent_activities": [],
    }
    client.result(status_key, pending_snapshot)
    assert not window.activity_pane.allow_once_button.isEnabled()
    assert window.activity_pane.approval_control_message.text().startswith(
        "Resolve from MCP client"
    )
    window.activity_pane.allow_once_button.click()
    assert client.approval_requests == []

    window._runtime_state = "console_started"
    window._control_token = "owned-token"
    window._sync_approval_controls()
    window.activity_pane.allow_once_button.click()
    assert client.approval_requests[0][:3] == ("owned-token", 9, "accept")
    approval_key = client.approval_requests[0][3]
    client.control_failure(approval_key, "Approval already resolved")

    assert window.runtime_state == "console_started"
    assert "already resolved" in window.activity_pane._approval_feedback.text().lower()
    assert any(key.endswith(":status") for key, _, _ in client.requests)
    window.close()


def test_historical_items_render_commentary_and_final_agent_separately() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)

    window.select_thread("thread-a")
    items_key = next(key for key, _, _ in client.requests if key.endswith(":items"))
    client.result(
        items_key,
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": _item(
                        "agent-final", "agentMessage", text="final answer", phase="final_answer"
                    ),
                },
                {
                    "turn_id": "turn-1",
                    "item": _item(
                        "agent-commentary",
                        "agentMessage",
                        text="progress update",
                        phase="commentary",
                    ),
                },
                {
                    "turn_id": "turn-1",
                    "item": _item("plan", "plan", text="planned work"),
                },
                {"turn_id": "turn-1", "item": _item("user", "userMessage", text="question")},
            ]
        },
    )

    assert [entry.title for entry in window._timeline_entries] == [
        "User",
        "Plan",
        "Commentary",
        "Agent",
    ]
    visible_text = [label.text() for label in window.history_pane._content.findChildren(QLabel)]
    assert "Commentary" in visible_text
    assert "Agent" in visible_text
    window.close()


def test_live_activity_rows_render_commentary_and_final_agent_separately() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")

    client.activity(
        1,
        {
            "activity_id": "commentary",
            "thread_id": "thread-a",
            "type": "agent_commentary",
            "status": "completed",
            "summary": "progress update",
        },
    )
    client.activity(
        1,
        {
            "activity_id": "final",
            "thread_id": "thread-a",
            "type": "agent_message",
            "status": "completed",
            "summary": "final answer",
        },
    )

    rows = [window.activity_pane.activity_list.item(index).text() for index in range(2)]
    assert "Commentary" in rows[0]
    assert "Agent" in rows[1]
    window.close()


def test_history_header_includes_turn_model_metadata() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)

    window.select_thread("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    items_key = next(key for key, _, _ in client.requests if key.endswith(":items"))
    client.result(
        status_key,
        {
            "thread_id": "thread-a",
            "thread_metadata": {"model": "gpt-5", "reasoning_effort": "high"},
            "state": "completed",
            "recent_activities": [],
        },
    )
    client.result(
        items_key,
        {
            "items": [
                {
                    "turn_id": "turn-1",
                    "item": {"id": "agent-1", "type": "agentMessage", "text": "answer"},
                }
            ],
            "turn_model_metadata": {
                "turn-1": {
                    "model_candidates": [{"model": "gpt-5", "reasoning_effort": "high"}],
                    "model_resolution_status": "resolved",
                }
            },
        },
    )

    headers = {label.text() for label in window.history_pane._content.findChildren(QLabel)}
    assert "Turn · Model: gpt-5 (high)" in headers
    assert "Agent · Model: gpt-5 · Reasoning: high" not in headers
    window.close()


@pytest.mark.parametrize("status_first", [True, False])
def test_unloaded_thread_composer_uses_loaded_history_in_either_arrival_order(
    status_first: bool,
) -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.thread_pane.thread_selected.emit("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    items_key = next(key for key, _, _ in client.requests if key.endswith(":items"))
    request_count = len(client.requests)
    status = {
        "thread_id": "thread-a",
        "state": "not_loaded",
        "thread_metadata": None,
        "recent_activities": [],
    }
    items = {
        "items": [{"turn_id": "turn-1", "item": _item("agent-1", "agentMessage", text="answer")}],
        "turn_model_metadata": {
            "turn-1": {
                "model_candidates": [{"model": "gpt-5.6-sol", "reasoning_effort": "xhigh"}],
                "model_resolution_status": "resolved",
            }
        },
    }

    if status_first:
        client.result(status_key, status)
        client.result(items_key, items)
    else:
        client.result(items_key, items)
        client.result(status_key, status)

    widget = window.composer_widget
    assert widget.model_combo.itemText(0) == "Model: gpt-5.6-sol"
    assert widget.effort_combo.itemText(0) == "Effort: xhigh"
    assert widget.access_combo.itemText(0) == "Access: Unknown"
    assert "loaded history" in widget.model_combo.toolTip()
    assert "turn-1" in widget.effort_combo.toolTip()
    assert len(client.requests) == request_count
    assert client.json_posts == []
    assert client.control_requests == []
    window.close()


def test_status_failure_does_not_enable_history_fallback_until_not_loaded_is_known() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.thread_pane.thread_selected.emit("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    items_key = next(key for key, _, _ in client.requests if key.endswith(":items"))
    client.failure(status_key, "status unavailable")
    client.result(
        items_key,
        {
            "items": [{"turn_id": "turn-1", "item": _item("agent-1", "agentMessage", text="A")}],
            "turn_model_metadata": {"turn-1": _entry("history-model", "high")},
        },
    )

    widget = window.composer_widget
    assert widget.model_combo.itemText(0) == "Model: Unknown"
    assert widget.effort_combo.itemText(0) == "Effort: Unknown"
    assert widget.access_combo.itemText(0) == "Access: Unknown"
    assert widget.model_combo.toolTip() == ""

    client.result(
        status_key,
        {"thread_id": "thread-a", "state": "not_loaded", "thread_metadata": None},
    )
    assert widget.model_combo.itemText(0) == "Model: history-model"
    window.close()


def test_unavailable_history_page_keeps_unloaded_thread_metadata_unknown() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.thread_pane.thread_selected.emit("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    items_key = next(key for key, _, _ in client.requests if key.endswith(":items"))
    client.result(
        status_key,
        {"thread_id": "thread-a", "state": "not_loaded", "thread_metadata": None},
    )
    client.failure(items_key, "history unavailable")

    widget = window.composer_widget
    assert widget.model_combo.itemText(0) == "Model: Unknown"
    assert widget.effort_combo.itemText(0) == "Effort: Unknown"
    assert widget.access_combo.itemText(0) == "Access: Unknown"
    window.close()


def test_loaded_status_overrides_history_then_unloaded_status_restores_history_summary() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.thread_pane.thread_selected.emit("thread-a")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    items_key = next(key for key, _, _ in client.requests if key.endswith(":items"))
    client.result(
        items_key,
        {
            "items": [
                {"turn_id": "turn-1", "item": _item("agent-1", "agentMessage", text="answer")}
            ],
            "turn_model_metadata": {"turn-1": _entry("history-model", "high")},
        },
    )
    client.result(
        status_key,
        {"thread_id": "thread-a", "state": "not_loaded", "thread_metadata": None},
    )
    widget = window.composer_widget
    assert widget.model_combo.itemText(0) == "Model: history-model"

    client.result(
        status_key,
        {
            "thread_id": "thread-a",
            "state": "completed",
            "thread_metadata": {
                "model": "current-model",
                "reasoning_effort": "low",
                "sandbox_mode": "workspace-write",
            },
        },
    )

    assert widget.model_combo.itemText(0) == "Model: current-model"
    assert widget.effort_combo.itemText(0) == "Effort: low"
    assert widget.access_combo.itemText(0) == "Access: workspace-write"
    assert widget.model_combo.toolTip() == ""
    assert widget.effort_combo.toolTip() == ""

    client.result(
        status_key,
        {"thread_id": "thread-a", "state": "not_loaded", "thread_metadata": None},
    )
    assert widget.model_combo.itemText(0) == "Model: history-model"
    assert widget.access_combo.itemText(0) == "Access: Unknown"
    window.close()


def test_history_metadata_is_cleared_for_each_selection_generation() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.thread_pane.thread_selected.emit("thread-a")
    client.result(
        "selection:1:status",
        {"thread_id": "thread-a", "state": "not_loaded", "thread_metadata": None},
    )
    client.result(
        "selection:1:items",
        {
            "items": [{"turn_id": "a-turn", "item": _item("a-item", "agentMessage", text="A")}],
            "turn_model_metadata": {"a-turn": _entry("model-a", "high")},
        },
    )
    widget = window.composer_widget
    assert widget.model_combo.itemText(0) == "Model: model-a"

    window.thread_pane.thread_selected.emit("thread-b")
    assert widget.model_combo.itemText(0) == "Model: Unknown"
    assert widget.model_combo.toolTip() == ""
    client.result(
        "selection:1:items",
        {
            "items": [{"turn_id": "stale", "item": _item("stale", "agentMessage", text="stale")}],
            "turn_model_metadata": {"stale": _entry("stale-model", "xhigh")},
        },
    )
    client.result(
        "selection:2:status",
        {"thread_id": "thread-b", "state": "not_loaded", "thread_metadata": None},
    )
    assert widget.model_combo.itemText(0) == "Model: Unknown"

    client.result(
        "selection:2:items",
        {
            "items": [{"turn_id": "b-turn", "item": _item("b-item", "agentMessage", text="B")}],
            "turn_model_metadata": {"b-turn": _entry("model-b", "low")},
        },
    )
    assert widget.model_combo.itemText(0) == "Model: model-b"
    client.result(
        "selection:1:status",
        {
            "thread_id": "thread-a",
            "state": "completed",
            "thread_metadata": {
                "model": "late-model-a",
                "reasoning_effort": "xhigh",
                "sandbox_mode": "danger-full-access",
            },
        },
    )
    assert widget.model_combo.itemText(0) == "Model: model-b"

    window.thread_pane.thread_selected.emit("thread-a")
    assert widget.model_combo.itemText(0) == "Model: Unknown"
    assert widget.model_combo.toolTip() == ""
    window.close()


def test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    generation = window._bridge_generation

    client.failure(f"bridge-status:{generation}", "Bridge unavailable")
    assert window.bridge_status_label.text() == "Bridge: disconnected"
    assert window.app_server_status_label.text() == "App Server: failed"

    client.requests.clear()
    window._request_health()

    assert [key for key, _, _ in client.requests] == [
        f"health:{generation}",
        f"bridge-status:{generation}",
    ]
    client.result(
        f"bridge-status:{generation}",
        {"bridge": "ready", "app_server": "ready"},
    )

    assert window.bridge_status_label.text() == "Bridge: connected"
    assert window.app_server_status_label.text() == "App Server: ready"

    window._bridge_generation = generation + 1
    client.result(
        f"bridge-status:{generation}",
        {"bridge": "failed", "app_server": "failed"},
    )
    assert window.bridge_status_label.text() == "Bridge: connected"
    assert window.app_server_status_label.text() == "App Server: ready"
    window.close()


def test_old_selection_json_and_sse_cannot_update_new_selection() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)

    window.select_thread("thread-a")
    client.result(
        "selection:1:items",
        {"items": [{"turn_id": "a", "item": _item("a", "agentMessage", text="A only")}]},
    )
    window.select_thread("thread-b")
    client.result(
        "selection:1:items",
        {"items": [{"turn_id": "a", "item": _item("stale", "agentMessage", text="STALE A")}]},
    )
    client.activity(1, _activity("stale-activity", "thread-a"))
    client.activity(2, _activity("current-activity", "thread-b"))

    history_bodies = [
        body.toPlainText() for body in window.history_pane._content.findChildren(QTextBrowser)
    ]
    assert not {"A only", "STALE A"}.intersection(history_bodies)
    assert window.activity_pane.activity_list.count() == 1
    assert "current-activity" in window.activity_pane.activity_list.item(0).text()
    window.close()


def test_history_pagination_prepends_older_page_and_deduplicates() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    client.result("selection:1:turns", {"turns": []})
    client.result(
        "selection:1:items",
        {
            "items": [{"turn_id": "t2", "item": _item("new", "agentMessage", text="new")}],
            "next_cursor": "older",
            "turn_model_metadata": {
                "t2": {
                    "model_candidates": [{"model": "gpt-5.6-luna", "reasoning_effort": "xhigh"}],
                    "model_resolution_status": "resolved",
                }
            },
        },
    )
    window.history_pane.older_requested.emit()
    older_key = next(key for key, _, _ in client.requests if ":older:" in key)
    client.result(
        older_key,
        {
            "items": [
                {"turn_id": "t2", "item": _item("new", "agentMessage", text="new")},
                {"turn_id": "t1", "item": _item("old", "agentMessage", text="old")},
            ],
            "next_cursor": None,
            "turn_model_metadata": {
                "t2": {
                    "model_candidates": [{"model": "gpt-5.6-luna", "reasoning_effort": "xhigh"}],
                    "model_resolution_status": "resolved",
                },
                "t1": {
                    "model_candidates": [{"model": "gpt-5.6-sol", "reasoning_effort": "high"}],
                    "model_resolution_status": "resolved",
                },
            },
        },
    )

    assert window.history_pane.load_older_button.isVisible() is False
    assert len(window._timeline_entries) == 2
    assert [entry.item_id for entry in window._timeline_entries] == ["old", "new"]
    assert set(window._turn_model_metadata) == {"t1", "t2"}
    window.close()


def test_live_history_refresh_preserves_loaded_older_entries_and_order() -> None:
    _application()
    client = FakeClient()
    window = _usage_window(client)
    window.select_thread("thread-a")
    client.result("selection:1:turns", {"turns": []})
    client.result(
        "selection:1:items",
        {
            "items": [
                {"turn_id": "t2", "item": _item("latest", "agentMessage", text="latest")},
                {"turn_id": "t2", "item": _item("current", "agentMessage", text="current")},
            ],
            "next_cursor": "older-1",
        },
    )
    window.load_older()
    older_key = next(key for key, _, _ in client.requests if ":older:" in key)
    client.result(
        older_key,
        {
            "items": [
                {"turn_id": "t2", "item": _item("latest", "agentMessage", text="latest")},
                {"turn_id": "t2", "item": _item("current", "agentMessage", text="current")},
                {"turn_id": "t1", "item": _item("old", "agentMessage", text="old")},
            ],
            "next_cursor": None,
            "turn_model_metadata": {"t1": {"model_resolution_status": "resolved"}},
        },
    )

    client.requests.clear()
    client.activity(
        window._selection_generation,
        _history_activity("agent_message", "new-message", "thread-a"),
    )
    _wait_for_qt_timer(300)
    history_requests = [request for request in client.requests if ":history:" in request[0]]
    for key, _, _ in history_requests:
        if key.endswith(":turns"):
            client.result(key, {"turns": []})
        else:
            client.result(
                key,
                {
                    "items": [
                        {"turn_id": "t3", "item": _item("newest", "agentMessage", text="newest")},
                        {
                            "turn_id": "t2",
                            "item": _item("latest", "agentMessage", text="latest updated"),
                        },
                        {"turn_id": "t2", "item": _item("current", "agentMessage", text="current")},
                    ],
                    "next_cursor": "newer-page-cursor",
                    "turn_model_metadata": {"t3": {"model_resolution_status": "resolved"}},
                },
            )

    assert [(entry.turn_id, entry.item_id) for entry in window._timeline_entries] == [
        ("t1", "old"),
        ("t2", "current"),
        ("t2", "latest"),
        ("t3", "newest"),
    ]
    assert len({(entry.turn_id, entry.item_id) for entry in window._timeline_entries}) == 4
    assert set(window._turn_model_metadata) == {"t1", "t3"}
    assert window._next_cursor is None
    window.close()


def test_main_window_resets_turn_model_metadata_when_selection_changes() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)

    window.select_thread("thread-a")
    client.result(
        "selection:1:items",
        {
            "items": [],
            "turn_model_metadata": {
                "turn-a": {
                    "model_candidates": [{"model": "gpt-5", "reasoning_effort": None}],
                    "model_resolution_status": "resolved",
                }
            },
        },
    )
    assert "turn-a" in window._turn_model_metadata

    window.select_thread("thread-b")

    assert window._turn_model_metadata == {}
    window.close()


def test_main_window_keeps_history_when_turn_model_metadata_is_unavailable() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.history_pane.set_mode("Details")

    window.select_thread("thread-a")
    client.result(
        "selection:1:items",
        {
            "items": [
                {"turn_id": "turn-1", "item": _item("agent-1", "agentMessage", text="answer")}
            ],
            "turn_model_metadata": {
                "turn-1": {
                    "model_candidates": [],
                    "model_resolution_status": "unavailable",
                }
            },
        },
    )

    cards = [
        card
        for card in window.history_pane._content.findChildren(QFrame)
        if card.objectName() == "historyCard"
    ]
    assert len(cards) == 1
    assert any(body.toPlainText() == "answer" for body in cards[0].findChildren(QTextBrowser))
    assert "Turn · Model: unavailable" in {
        label.text() for label in window.history_pane._content.findChildren(QLabel)
    }
    window.close()


def test_bridge_generation_change_discards_inflight_selected_history_response() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-a")
    selection_generation = window._selection_generation

    window._bridge_generation += 1
    client.result(
        f"selection:{selection_generation}:items",
        {"items": [{"turn_id": "stale-turn", "item": _item("stale", "agentMessage", text="old")}]},
    )

    assert window._selected_thread_id == "thread-a"
    assert window._selection_generation == selection_generation
    assert window._timeline_entries == []
    assert any(
        key == f"selection:{selection_generation}:status"
        for key, _path, _query in client.requests[4:]
    )
    window.close()


def test_activity_is_deduplicated_and_bounded() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-b")
    for index in range(201):
        client.activity(1, _activity(f"activity-{index}"))
    client.activity(1, _activity("activity-200"))

    assert window.activity_pane.activity_list.count() == 200
    assert "activity-0" not in window.activity_pane.activity_list.item(0).text()
    window.close()


def test_periodic_status_snapshot_merges_with_sse_activities_without_loss_or_duplicates() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(_config(), api_client=client, tray_available=False)
    window.select_thread("thread-b")
    status_key = next(key for key, _, _ in client.requests if key.endswith(":status"))
    activity_a = _activity("activity-a")
    activity_b = _activity("activity-b")

    client.result(
        status_key,
        {"thread_id": "thread-b", "state": "running", "recent_activities": [activity_a]},
    )
    client.activity(1, activity_b)
    client.result(
        status_key,
        {"thread_id": "thread-b", "state": "running", "recent_activities": [activity_a]},
    )

    assert window.activity_pane.activity_list.count() == 2
    assert "activity-a" in window.activity_pane.activity_list.item(0).text()
    assert "activity-b" in window.activity_pane.activity_list.item(1).text()

    client.result(
        status_key,
        {
            "thread_id": "thread-b",
            "state": "running",
            "recent_activities": [activity_a, activity_b],
        },
    )

    assert window.activity_pane.activity_list.count() == 2
    window.close()
