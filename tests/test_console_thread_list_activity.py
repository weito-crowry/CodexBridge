from __future__ import annotations

from collections.abc import Mapping

from codex_bridge.console.common.thread_list_activity import (
    ThreadListActivityCoordinator,
    ThreadListProjection,
)
from codex_bridge.console.common.thread_session import ThreadSession
from codex_bridge.console.thread_state_observations import (
    observe_runtime_thread_status,
)


class FakeClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, object] | None]] = []
        self.started_streams: list[int] = []
        self.stopped_streams = 0

    def get_json(self, path: str, *, key: str, query: dict[str, object] | None = None) -> bool:
        self.requests.append((key, path, query))
        return True

    def start_global_stream(self, generation: int) -> None:
        self.started_streams.append(generation)

    def stop_global_stream(self) -> None:
        self.stopped_streams += 1


class CoordinatorHarness:
    def __init__(self) -> None:
        self.client = FakeClient()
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
            render_thread_list=self.rendered.append,
            render_external_running_threads=self.rendered_external.append,
            update_thread_activity=lambda thread_id, status: self.status_updates.append(
                (thread_id, status)
            ),
            notify_activity=self.notifications.append,
            observe_thread_status=observe_runtime_thread_status,
            read_project_names=lambda: self.project_names,
            can_render_thread_list=lambda: self.visible,
            retry_count_changed=self.retry_counts.append,
        )

    def _stop_retry(self) -> None:
        self.retry_stops += 1


def test_thread_list_request_uses_existing_endpoint_and_limit() -> None:
    harness = CoordinatorHarness()

    harness.coordinator.request_threads()

    assert harness.client.requests == [("threads", "/ui-api/threads", {"limit": 100})]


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
