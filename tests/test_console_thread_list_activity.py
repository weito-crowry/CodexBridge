from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

import codex_bridge.console.common.thread_list_activity as activity_module
import codex_bridge.console.thread_list_pane as pane_module
from codex_bridge.console.common.thread_list_activity import (
    ThreadListActivityCoordinator,
    ThreadListProjection,
)
from codex_bridge.console.common.thread_session import ThreadSession
from codex_bridge.console.thread_list_pane import ThreadListPane
from codex_bridge.console.thread_state_observations import (
    observe_runtime_thread_status,
)


class FakeClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, object] | None]] = []
        self.diagnostic_request_ids: dict[str, str] = {}
        self.started_streams: list[int] = []
        self.stopped_streams = 0

    def get_json(
        self,
        path: str,
        *,
        key: str,
        query: dict[str, object] | None = None,
        diagnostic_request_id: str | None = None,
    ) -> bool:
        self.requests.append((key, path, query))
        if diagnostic_request_id is not None:
            self.diagnostic_request_ids[key] = diagnostic_request_id
        return True

    def start_global_stream(self, generation: int) -> None:
        self.started_streams.append(generation)

    def stop_global_stream(self) -> None:
        self.stopped_streams += 1


class CoordinatorHarness:
    def __init__(self, thread_pane: ThreadListPane | None = None) -> None:
        self.client = FakeClient()
        self.thread_pane = thread_pane
        self.session = ThreadSession()
        self.closing = False
        self.generation = 7
        self.has_local_monitor = False
        self.visible = True
        self.retry_delays: list[int] = []
        self.retry_stops = 0
        self.retry_counts: list[int] = []
        self.rendered: list[ThreadListProjection] = []
        self.rendered_external: list[Mapping[str, Mapping[str, object]]] = []
        self.status_updates: list[tuple[str, str]] = []
        self.notifications: list[object] = []
        self.project_names = {"c:/work": "Work"}
        self.coordinator = ThreadListActivityCoordinator(
            self.client,
            self.session,
            is_closing=lambda: self.closing,
            stream_generation=lambda: self.generation,
            has_external_thread_monitor=lambda: self.has_local_monitor,
            start_retry_timer=self.retry_delays.append,
            stop_retry_timer=self._stop_retry,
            render_thread_list=self._render_thread_list,
            render_external_running_threads=self._render_external_running_threads,
            update_thread_activity=self._record_thread_activity,
            notify_activity=self.notifications.append,
            observe_thread_status=observe_runtime_thread_status,
            read_project_names=lambda: self.project_names,
            can_render_thread_list=lambda: self.visible,
            retry_count_changed=self.retry_counts.append,
        )

    def _render_thread_list(self, projection: ThreadListProjection) -> None:
        self.rendered.append(projection)
        if self.thread_pane is not None:
            self.thread_pane.set_threads(
                list(projection.threads),
                thread_statuses=projection.session.thread_turn_statuses,
                project_names=projection.project_names,
                normal_request_id=projection.normal_request_id,
                active_request_id=projection.active_request_id,
            )

    def _render_external_running_threads(self, threads: Mapping[str, Mapping[str, object]]) -> None:
        self.rendered_external.append(threads)
        if self.thread_pane is not None:
            self.thread_pane.set_external_running_threads(threads)

    def _stop_retry(self) -> None:
        self.retry_stops += 1

    def _record_thread_activity(self, thread_id: str, status: str) -> None:
        self.status_updates.append((thread_id, status))
        self.session.update_thread_activity(thread_id, status)


def test_thread_list_request_uses_existing_endpoint_and_limit() -> None:
    harness = CoordinatorHarness()

    harness.coordinator.request_threads()

    assert harness.client.requests == [
        ("threads", "/ui-api/threads", {"limit": 100}),
        (
            "active-threads",
            "/ui-api/threads",
            {"limit": 100, "running_only": True},
        ),
    ]


def test_thread_list_diagnostics_are_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BRIDGE_CONSOLE_ACTIVE_LIST_DIAGNOSTICS", raising=False)
    events: list[tuple[str, dict[str, object]]] = []

    def record(phase: str, *, observer: object = None, **fields: object) -> None:
        events.append((phase, fields))

    monkeypatch.setattr(activity_module, "log_thread_list_diagnostic", record)
    harness = CoordinatorHarness()

    assert harness.coordinator.request_threads()

    assert harness.client.diagnostic_request_ids == {}
    assert events == []


def test_active_rows_outside_page_trace_through_callback_merge_and_filter(monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None
    monkeypatch.setenv("CODEX_BRIDGE_CONSOLE_ACTIVE_LIST_DIAGNOSTICS", "1")
    events: list[tuple[str, dict[str, object]]] = []

    def record(phase: str, *, observer: object = None, **fields: object) -> None:
        events.append((phase, fields))

    monkeypatch.setattr(activity_module, "log_thread_list_diagnostic", record)
    monkeypatch.setattr(pane_module, "log_thread_list_diagnostic", record)
    pane = ThreadListPane()
    harness = CoordinatorHarness(pane)
    active_id = "01a2b9a7-7327-7a03-ba04-7e3bebf3e603"
    active_turn_id = "01a2d292-1cf0-7493-b243-567096c9dd41"
    normal_rows = [
        {"id": f"normal-{index:03d}", "name": f"Normal {index}", "cwd": "c:/normal"}
        for index in range(100)
    ]

    assert harness.coordinator.request_threads()
    normal_request_id = harness.client.diagnostic_request_ids["threads"]
    active_request_id = harness.client.diagnostic_request_ids["active-threads"]
    harness.coordinator.note_callback_received("threads")
    assert harness.coordinator.apply_thread_list({"threads": normal_rows})
    harness.coordinator.note_callback_received("active-threads")
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": active_id,
                    "name": "Active outside normal page",
                    "cwd": "c:/active",
                    "current_execution": {
                        "turn_id": active_turn_id,
                        "state": "in_progress",
                        "evidence": "live",
                    },
                }
            ]
        }
    )

    assert pane._thread_for_id(active_id) is not None
    pane.filter_edit.setText("no-loaded-row-matches-this")
    pane_events = [fields for phase, fields in events if phase == "pane.render"]
    filtered = pane_events[-1]
    assert filtered["filter_active"] is True
    assert active_id in filtered["input_thread_ids"]
    assert active_id not in filtered["matched_thread_ids"]
    assert active_id not in filtered["rendered_thread_ids"]
    assert normal_request_id != active_request_id
    active_merge = next(fields for phase, fields in events if phase == "active.merge")
    assert active_id in active_merge["input_thread_ids"]
    assert active_id in active_merge["after_thread_ids"]
    assert any(
        phase == "callback.applied" and fields.get("request_id") == active_request_id
        for phase, fields in events
    )
    assert all("no-loaded-row-matches-this" not in str(fields) for _, fields in events)
    assert any(
        phase == "session.snapshot" and active_id in fields.get("session_active_ids", ())
        for phase, fields in events
    )

    pane.filter_edit.clear()
    assert harness.coordinator.request_threads()
    terminal_request_id = harness.client.diagnostic_request_ids["active-threads"]
    assert harness.coordinator.update_thread_status_from_activity(
        {
            "thread_id": active_id,
            "turn_id": active_turn_id,
            "type": "turn_completed",
            "status": "completed",
        }
    )
    harness.coordinator.note_callback_received("active-threads")
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": active_id,
                    "cwd": "c:/active",
                    "current_execution": {
                        "turn_id": active_turn_id,
                        "state": "in_progress",
                        "evidence": "live",
                    },
                }
            ]
        }
    )
    assert any(
        phase == "active.suppressed"
        and fields.get("request_id") == terminal_request_id
        and fields.get("thread_id") == active_id
        and fields.get("turn_id") == active_turn_id
        and fields.get("reason_code") == "terminal_turn_match"
        for phase, fields in events
    )


def test_thread_list_callback_failure_and_invalid_payload_are_traced(monkeypatch) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_CONSOLE_ACTIVE_LIST_DIAGNOSTICS", "1")
    events: list[tuple[str, dict[str, object]]] = []

    def record(phase: str, *, observer: object = None, **fields: object) -> None:
        events.append((phase, fields))

    monkeypatch.setattr(activity_module, "log_thread_list_diagnostic", record)
    harness = CoordinatorHarness()

    assert harness.coordinator.request_threads()
    failed_request_id = harness.client.diagnostic_request_ids["active-threads"]
    harness.coordinator.note_callback_received("active-threads")
    assert harness.coordinator.mark_active_thread_list_failed()
    assert any(
        phase == "callback.applied"
        and fields.get("request_id") == failed_request_id
        and fields.get("reason_code") == "request_failed"
        for phase, fields in events
    )

    assert harness.coordinator.request_threads()
    invalid_request_id = harness.client.diagnostic_request_ids["threads"]
    harness.coordinator.note_callback_received("threads")
    assert not harness.coordinator.apply_thread_list({"threads": "invalid"})
    assert any(
        phase == "callback.discarded"
        and fields.get("request_id") == invalid_request_id
        and fields.get("reason_code") == "invalid_payload"
        for phase, fields in events
    )


def test_managed_active_rows_merge_with_pages_and_normal_cursor_loads_more() -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None
    pane = ThreadListPane()
    harness = CoordinatorHarness(pane)
    normal_rows = [{"id": f"thread-{index}", "name": f"Thread {index}"} for index in range(100)]
    harness.session.select_thread("active-outside-page")

    assert harness.coordinator.request_threads()
    assert harness.client.requests == [
        ("threads", "/ui-api/threads", {"limit": 100}),
        ("active-threads", "/ui-api/threads", {"limit": 100, "running_only": True}),
    ]
    assert harness.coordinator.apply_thread_list(
        {"threads": normal_rows, "next_cursor": "older-page-1"}
    )
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "thread-0",
                    "name": "Fresh active title",
                    "current_execution": {"state": "in_progress", "evidence": "live"},
                },
                {
                    "id": "active-outside-page",
                    "name": "Selected active thread",
                    "current_execution": {"state": "in_progress", "evidence": "live"},
                },
            ],
            "external_threads": [],
        }
    )

    projection = harness.rendered[-1]
    ids = [row["id"] for row in projection.threads if isinstance(row.get("id"), str)]
    assert len(ids) == len(set(ids)) == 101
    assert projection.threads[0]["name"] == "Fresh active title"
    assert projection.threads[-1]["id"] == "active-outside-page"
    assert projection.has_more_threads is True
    assert projection.session.active_thread_ids == {"thread-0", "active-outside-page"}
    assert harness.coordinator.has_display_thread("active-outside-page")
    assert harness.session.selected_thread_id == "active-outside-page"
    running_section = pane.list_widget.topLevelItem(0)
    assert running_section is not None and running_section.text(0) == "Currently running"
    running_ids: list[str] = []

    def collect_thread_ids(item: QTreeWidgetItem, target: list[str]) -> None:
        thread_id = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(thread_id, str):
            target.append(thread_id)
        for child_index in range(item.childCount()):
            child = item.child(child_index)
            if child is not None:
                collect_thread_ids(child, target)

    collect_thread_ids(running_section, running_ids)
    assert {"thread-0", "active-outside-page"} <= set(running_ids)
    all_thread_ids: list[str] = []
    for index in range(pane.list_widget.topLevelItemCount()):
        item = pane.list_widget.topLevelItem(index)
        if item is not None:
            collect_thread_ids(item, all_thread_ids)
    assert all_thread_ids.count("thread-0") == 2
    assert all_thread_ids.count("active-outside-page") == 2

    assert harness.coordinator.load_more_threads()
    assert harness.client.requests[-1] == (
        "threads-more",
        "/ui-api/threads",
        {"limit": 100, "cursor": "older-page-1"},
    )
    assert harness.coordinator.apply_more_thread_list(
        {
            "threads": [
                {"id": "thread-99", "name": "New page duplicate"},
                {"id": "thread-100", "name": "Thread 100"},
            ],
            "next_cursor": None,
        }
    )

    projection = harness.rendered[-1]
    ids = [row["id"] for row in projection.threads if isinstance(row.get("id"), str)]
    assert len(ids) == len(set(ids)) == 102
    assert projection.threads[0]["name"] == "Fresh active title"
    assert projection.threads[99]["name"] == "New page duplicate"
    assert projection.threads[-2]["id"] == "thread-100"
    assert projection.threads[-1]["id"] == "active-outside-page"
    assert projection.has_more_threads is False
    assert harness.session.selected_thread_id == "active-outside-page"

    assert harness.coordinator.update_thread_status_from_activity(
        {
            "type": "turn_completed",
            "thread_id": "active-outside-page",
            "status": "completed",
        }
    )
    projection = harness.rendered[-1]
    assert harness.session.selected_thread_id == "active-outside-page"
    assert harness.coordinator.has_display_thread("active-outside-page")
    selected = next(row for row in projection.threads if row.get("id") == "active-outside-page")
    assert "runtime_status" not in selected


def test_terminal_activity_wins_over_an_older_active_list_response() -> None:
    harness = CoordinatorHarness()
    harness.session.select_thread("active-thread")
    assert harness.coordinator.apply_thread_list({"threads": []})
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Active thread",
                    "runtime_status": {"type": "active", "active_flags": []},
                }
            ],
            "external_threads": [],
        }
    )

    assert harness.coordinator.request_threads()
    assert harness.coordinator.update_thread_status_from_activity(
        {
            "type": "turn_completed",
            "thread_id": "active-thread",
            "status": "completed",
        }
    )
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Stale active response",
                    "runtime_status": {"type": "active", "active_flags": []},
                }
            ],
            "external_threads": [],
        }
    )

    projection = harness.rendered[-1]
    selected = next(row for row in projection.threads if row.get("id") == "active-thread")
    assert selected["name"] == "Active thread"
    assert "runtime_status" not in selected
    assert "active-thread" not in projection.session.active_thread_ids
    assert harness.session.selected_thread_id == "active-thread"


def test_old_terminal_turn_does_not_drop_a_new_live_turn_from_active_response() -> None:
    harness = CoordinatorHarness()
    harness.coordinator.apply_thread_list(
        {"threads": [{"id": "active-thread", "name": "Stored thread"}]}
    )
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Previous live turn",
                    "current_execution": {
                        "state": "in_progress",
                        "evidence": "live",
                        "turn_id": "turn-new",
                    },
                }
            ],
            "external_threads": [],
        }
    )

    assert harness.coordinator.request_threads()
    assert harness.coordinator.apply_global_activity(
        7,
        {
            "type": "turn_completed",
            "thread_id": "active-thread",
            "turn_id": "turn-old",
            "status": "completed",
        },
    )
    assert harness.status_updates == []
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Fresh live turn",
                    "current_execution": {
                        "state": "in_progress",
                        "evidence": "live",
                        "turn_id": "turn-new",
                    },
                }
            ],
            "external_threads": [],
        }
    )

    projection = harness.rendered[-1]
    active = next(row for row in projection.threads if row.get("id") == "active-thread")
    assert active["name"] == "Fresh live turn"
    assert active["current_execution"]["turn_id"] == "turn-new"
    assert projection.session.active_thread_ids == {"active-thread"}


def test_same_turn_terminal_activity_suppresses_its_delayed_live_response() -> None:
    harness = CoordinatorHarness()
    harness.coordinator.apply_thread_list(
        {"threads": [{"id": "active-thread", "name": "Stored thread"}]}
    )
    assert harness.coordinator.request_threads()
    assert harness.coordinator.apply_global_activity(
        7,
        {
            "type": "turn_completed",
            "thread_id": "active-thread",
            "turn_id": "turn-same",
            "status": "completed",
        },
    )
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Delayed response for ended turn",
                    "current_execution": {
                        "state": "in_progress",
                        "evidence": "live",
                        "turn_id": "turn-same",
                    },
                }
            ],
            "external_threads": [],
        }
    )

    projection = harness.rendered[-1]
    active = next(row for row in projection.threads if row.get("id") == "active-thread")
    assert active["name"] == "Stored thread"
    assert "current_execution" not in active
    assert "active-thread" not in projection.session.active_thread_ids


def test_fresh_live_turn_id_supersedes_terminal_activity_without_a_turn_id() -> None:
    harness = CoordinatorHarness()
    assert harness.coordinator.request_threads()
    assert harness.coordinator.apply_global_activity(
        7,
        {
            "type": "turn_completed",
            "thread_id": "active-thread",
            "status": "completed",
        },
    )
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Fresh identified turn",
                    "current_execution": {
                        "state": "in_progress",
                        "evidence": "live",
                        "turn_id": "turn-fresh",
                    },
                }
            ],
            "external_threads": [],
        }
    )

    projection = harness.rendered[-1]
    active = next(row for row in projection.threads if row.get("id") == "active-thread")
    assert active["name"] == "Fresh identified turn"
    assert projection.session.active_thread_ids == {"active-thread"}


def test_terminal_activity_suppresses_live_response_when_response_turn_id_is_missing() -> None:
    harness = CoordinatorHarness()
    harness.coordinator.apply_thread_list(
        {"threads": [{"id": "active-thread", "name": "Stored thread"}]}
    )
    assert harness.coordinator.request_threads()
    assert harness.coordinator.apply_global_activity(
        7,
        {
            "type": "turn_completed",
            "thread_id": "active-thread",
            "turn_id": "turn-ended",
            "status": "completed",
        },
    )
    assert harness.coordinator.apply_active_thread_list(
        {
            "threads": [
                {
                    "id": "active-thread",
                    "name": "Response without turn identity",
                    "current_execution": {"state": "in_progress", "evidence": "live"},
                }
            ],
            "external_threads": [],
        }
    )

    projection = harness.rendered[-1]
    active = next(row for row in projection.threads if row.get("id") == "active-thread")
    assert active["name"] == "Stored thread"
    assert "active-thread" not in projection.session.active_thread_ids


def test_thread_list_result_merges_observed_status_and_valid_external_candidates() -> None:
    harness = CoordinatorHarness()
    payload = {
        "threads": [
            {
                "id": "server-thread",
                "name": "Observed",
                "runtime_status": {"type": "active", "active_flags": []},
            },
            {"id": "unknown-thread", "name": "Unknown"},
            {"name": "invalid-row"},
        ],
        "external_threads": [
            {"id": "external-thread", "cwd": "C:/work", "originator": "codex"},
            {"id": "missing-cwd"},
        ],
    }

    applied = harness.coordinator.apply_thread_list(payload)

    assert applied
    assert harness.session.thread_turn_statuses == {"server-thread": "in_progress"}
    assert harness.session.active_thread_ids == {"server-thread"}
    assert len(harness.rendered) == 1
    projection = harness.rendered[0]
    threads, snapshot = projection.threads, projection.session
    assert [row["id"] for row in threads if "id" in row] == [
        "server-thread",
        "unknown-thread",
    ]
    assert snapshot.thread_turn_statuses == {"server-thread": "in_progress"}
    assert harness.rendered_external[-1] == {
        "external-thread": {"id": "external-thread", "cwd": "C:/work", "originator": "codex"}
    }


def test_invalid_thread_list_does_not_render_as_success() -> None:
    harness = CoordinatorHarness()

    assert not harness.coordinator.apply_thread_list({"threads": "not-a-list"})
    assert harness.rendered == []
    assert harness.session.thread_turn_statuses == {}
    assert harness.coordinator.load_state.last_request_failed


def test_malformed_thread_row_preserves_last_successful_snapshot() -> None:
    harness = CoordinatorHarness()
    assert harness.coordinator.apply_thread_list(
        {"threads": [{"id": "server-thread", "name": "Observed"}]}
    )

    assert not harness.coordinator.apply_thread_list({"threads": [{"id": "partial"}, None]})

    assert harness.coordinator.load_state.has_successful_snapshot
    assert harness.coordinator.load_state.last_request_failed
    assert len(harness.rendered) == 1
    assert [row.get("id") for row in harness.rendered[0].threads] == ["server-thread"]


def test_list_and_external_candidate_changes_do_not_clear_selection_or_observed_status() -> None:
    harness = CoordinatorHarness()
    harness.session.select_thread("external")
    harness.session.update_thread_activity("external", "needs_approval")
    harness.coordinator.apply_external_running_threads(
        {"external": {"id": "external", "cwd": "C:/work", "name": "External"}}
    )
    generation = harness.session.selection_generation

    harness.coordinator.apply_thread_list({"threads": []})
    assert harness.session.selected_thread_id == "external"
    assert harness.session.selection_generation == generation
    assert harness.session.thread_turn_statuses["external"] == "needs_approval"
    assert harness.coordinator.has_display_thread("external")

    harness.coordinator.apply_external_running_threads({})

    assert harness.session.selected_thread_id == "external"
    assert harness.session.selection_generation == generation
    assert harness.session.thread_turn_statuses["external"] == "needs_approval"
    assert not harness.coordinator.has_display_thread("external")
    assert "external" not in harness.coordinator.external_running_threads


def test_hidden_thread_list_defers_render_until_the_thread_page_is_shown() -> None:
    harness = CoordinatorHarness()
    harness.visible = False

    harness.coordinator.apply_external_running_threads(
        {"external": {"id": "external", "cwd": "C:/work"}}
    )
    harness.coordinator.apply_thread_list({"threads": [{"id": "server"}]})

    assert harness.rendered == []
    assert harness.rendered_external == []
    harness.visible = True
    assert harness.coordinator.render_current_thread_list()
    assert len(harness.rendered) == 1
    assert harness.rendered_external[-1] == {"external": {"id": "external", "cwd": "C:/work"}}


def test_global_activity_rejects_stale_and_closing_generations() -> None:
    harness = CoordinatorHarness()
    activity = {
        "type": "turn_completed",
        "thread_id": "thread-a",
        "turn_id": "turn-a",
        "status": "completed",
        "details": {},
    }

    assert not harness.coordinator.apply_global_activity(6, activity)
    assert harness.status_updates == []
    assert harness.notifications == []

    harness.closing = True
    assert not harness.coordinator.apply_global_activity(7, activity)
    assert harness.status_updates == []
    assert harness.notifications == []


def test_global_activity_updates_session_port_and_notifies_once_per_event_delivery() -> None:
    harness = CoordinatorHarness()
    activity = {
        "type": "turn_started",
        "thread_id": "thread-a",
        "turn_id": "turn-a",
        "status": "in_progress",
        "details": {},
    }

    assert harness.coordinator.apply_global_activity(7, activity)
    assert harness.coordinator.apply_global_activity(7, activity)

    assert harness.status_updates == [("thread-a", "in_progress")] * 2
    assert harness.notifications == [activity, activity]


def test_disconnect_clears_server_external_candidates_and_retries_with_capped_backoff() -> None:
    harness = CoordinatorHarness()
    harness.coordinator.apply_external_running_threads(
        {"external": {"id": "external", "cwd": "C:/work"}}
    )

    harness.coordinator.apply_global_stream_state(7, "disconnected")

    assert harness.retry_delays == [1_500]
    assert harness.rendered_external[-1] == {}
    harness.coordinator.retry_global_stream()
    harness.coordinator.apply_global_stream_state(7, "disconnected")
    assert harness.retry_delays[-1] == 3_000
    assert harness.client.started_streams == [7]

    for _ in range(6):
        harness.coordinator.retry_global_stream()
    harness.coordinator.apply_global_stream_state(7, "disconnected")
    assert harness.retry_delays[-1] == 30_000

    harness.coordinator.apply_global_stream_state(7, "connected")
    assert harness.retry_stops == 1
    assert harness.retry_counts[-1] == 0


def test_disconnect_keeps_external_candidates_when_local_monitor_owns_them() -> None:
    harness = CoordinatorHarness()
    harness.has_local_monitor = True
    external = {"external": {"id": "external", "cwd": "C:/work"}}
    harness.coordinator.apply_external_running_threads(external)

    harness.coordinator.apply_global_stream_state(7, "disconnected")

    assert harness.rendered_external[-1] == external


def test_invalid_external_running_payload_preserves_previous_candidates() -> None:
    harness = CoordinatorHarness()
    external = {"external": {"id": "external", "cwd": "C:/work"}}
    harness.coordinator.apply_external_running_threads(external)

    assert not harness.coordinator.apply_external_running_threads(["invalid"])
    assert harness.coordinator.external_running_threads == external
    assert harness.rendered_external[-1] == external


def test_stop_global_stream_stops_retry_and_discards_responses_after_close() -> None:
    harness = CoordinatorHarness()
    harness.coordinator.start_global_stream()
    harness.coordinator.stop_global_stream()
    harness.closing = True

    assert harness.client.started_streams == [7]
    assert harness.client.stopped_streams == 1
    assert harness.retry_stops == 1
    assert not harness.coordinator.apply_global_stream_state(7, "connected")
    assert harness.retry_stops == 1
