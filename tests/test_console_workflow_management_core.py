from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication

from codex_bridge.console.workflow_controller import (
    WorkflowDetailSnapshot,
    WorkflowGraphEvents,
    WorkflowGraphSnapshot,
    WorkflowListUpdate,
    WorkflowManagementController,
    WorkflowStartSession,
)
from codex_bridge.console.workflow_execution_projection import ExecutionIdentity


class Signal:
    def __init__(self) -> None:
        self._slots: list[Callable[..., None]] = []

    def connect(self, slot: Callable[..., None]) -> None:
        self._slots.append(slot)

    def disconnect(self, slot: Callable[..., None]) -> None:
        if slot in self._slots:
            self._slots.remove(slot)

    def emit(self, *args: object) -> None:
        for slot in tuple(self._slots):
            slot(*args)


@dataclass(frozen=True)
class Call:
    kind: str
    key: str
    token: str
    payload: object = None


class FakeClient:
    def __init__(self) -> None:
        self.workflow_succeeded = Signal()
        self.workflow_failed = Signal()
        self.calls: list[Call] = []
        self.aborted: list[str] = []

    def _call(self, kind: str, token: str, key: str, payload: object = None) -> bool:
        self.calls.append(Call(kind, key, token, payload))
        return True

    def get_control_workflows(self, token: str, *, key: str) -> bool:
        return self._call("list", token, key)

    def get_control_workflow_detail(self, workflow_id: str, token: str, *, key: str) -> bool:
        return self._call("detail", token, key, workflow_id)

    def get_control_workflow_result(self, workflow_id: str, token: str, *, key: str) -> bool:
        return self._call("result", token, key, workflow_id)

    def get_control_workflow_tasks(
        self, workflow_id: str, token: str, *, key: str, projection_version: int
    ) -> bool:
        return self._call("tasks", token, key, (workflow_id, projection_version))

    def get_control_workflow_task_events(
        self,
        workflow_id: str,
        token: str,
        *,
        after_id: int,
        limit: int,
        key: str,
        projection_version: int,
    ) -> bool:
        return self._call(
            "events",
            token,
            key,
            (workflow_id, after_id, limit, projection_version),
        )

    def get_control_workflow_definition_graph(
        self,
        definition_id: str,
        revision: int,
        token: str,
        *,
        key: str,
    ) -> bool:
        return self._call("child", token, key, (definition_id, revision))

    def post_control_workflow(self, token: str, payload: object, *, key: str) -> bool:
        return self._call("start", token, key, payload)

    def abort_workflow_request(self, key: str) -> None:
        self.aborted.append(key)

    def succeed(self, call: Call, payload: object, status: int = 200) -> None:
        self.workflow_succeeded.emit(call.key, status, payload)

    def fail(self, call: Call, status: int, code: str) -> None:
        self.workflow_failed.emit(call.key, status, code)


class FakeView:
    def __init__(self) -> None:
        self.ready = False
        self.selected_workflow_id: str | None = None
        self.rows: tuple[Mapping[str, object], ...] = ()
        self.detail: WorkflowDetailSnapshot | None = None
        self.result: object = None
        self.message = ""
        self.start_enabled = False
        self.definitions_enabled = False
        self.definitions_open = False

    def set_bridge_ready(self, ready: bool) -> None:
        self.ready = ready

    def set_message(self, message: str) -> None:
        self.message = message

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None,
    ) -> WorkflowListUpdate:
        previous = self.selected_workflow_id
        old_rows = {row.get("workflow_id"): row for row in self.rows}
        new_rows = tuple(dict(row) for row in rows)
        row_ids = {row.get("workflow_id") for row in new_rows}
        if selected_workflow_id in row_ids:
            selected = selected_workflow_id
        elif previous in row_ids:
            selected = previous
        else:
            first_id = new_rows[0].get("workflow_id") if new_rows else None
            selected = first_id if isinstance(first_id, str) else None
        self.rows = new_rows
        self.selected_workflow_id = selected
        changed = (
            selected == previous
            and selected is not None
            and old_rows.get(selected)
            != next((row for row in new_rows if row.get("workflow_id") == selected), None)
        )
        if previous != selected:
            self.clear_detail()
            self.clear_result()
        return WorkflowListUpdate(selected, changed)

    def clear_detail(self) -> None:
        self.detail = None

    def clear_result(self) -> None:
        self.result = None

    def set_detail(self, detail: WorkflowDetailSnapshot) -> None:
        self.detail = detail

    def set_error_classification(self, code: str) -> None:
        self.message = code

    def set_result(self, payload: object) -> None:
        self.result = payload

    def set_start_enabled(self, enabled: bool) -> None:
        self.start_enabled = enabled

    def set_definitions_enabled(self, enabled: bool) -> None:
        self.definitions_enabled = enabled

    def set_saved_definitions_open(self, opened: bool) -> None:
        self.definitions_open = opened


class FakeGraph:
    def __init__(self) -> None:
        self.active = False
        self.selected_scope_identity: ExecutionIdentity | None = None
        self.selected_scope_is_child = False
        self.cursors = {1: 0, 2: 0}
        self.child_graphs: set[tuple[str, int]] = set()
        self.unavailable_child_graphs: set[tuple[str, int]] = set()
        self.unavailable_root_graphs: set[tuple[str, int]] = set()
        self.snapshots: list[tuple[str, int]] = []
        self.event_requests: list[tuple[int, int]] = []
        self.applied_child_graphs: list[tuple[str, int]] = []
        self.errors: list[tuple[int, str]] = []
        self.stale: list[tuple[int, str]] = []

    @property
    def root_graph_request_identity(self) -> tuple[str, int, str] | None:
        return None

    def event_cursor(self, projection_version: int) -> int:
        return self.cursors[projection_version]

    def has_child_graph(self, definition_id: str, revision: int) -> bool:
        return (definition_id, revision) in self.child_graphs

    def is_child_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        return (definition_id, revision) in self.unavailable_child_graphs

    def clear_child_graph_unavailable_cache(self) -> None:
        self.unavailable_child_graphs.clear()

    def clear_child_graph_cache(self) -> None:
        self.child_graphs.clear()
        self.unavailable_child_graphs.clear()

    def is_root_graph_unavailable(self, definition_id: str, revision: int) -> bool:
        return (definition_id, revision) in self.unavailable_root_graphs

    def has_root_graph(self, _definition_id: str, _revision: int) -> bool:
        return False

    def set_root_graph_unavailable(self, definition_id: str, revision: int) -> None:
        self.unavailable_root_graphs.add((definition_id, revision))

    def clear_root_graph_unavailable_cache(self) -> None:
        self.unavailable_root_graphs.clear()

    def clear_root_graph_cache(self) -> None:
        self.unavailable_root_graphs.clear()

    def set_snapshot(
        self, workflow_id: str, payload: object, projection_version: int
    ) -> WorkflowGraphSnapshot | None:
        if not isinstance(payload, Mapping) or payload.get("schema_version") != projection_version:
            return None
        run_id = payload.get("run_id")
        if not isinstance(run_id, str):
            return None
        self.snapshots.append((workflow_id, projection_version))
        self.cursors[projection_version] = 0
        status = payload.get("workflow_status")
        return WorkflowGraphSnapshot(run_id, status if isinstance(status, str) else None)

    def set_events(
        self, projection_version: int, after_id: int, payload: object
    ) -> WorkflowGraphEvents | None:
        if not isinstance(payload, Mapping):
            return None
        if payload.get("schema_version") != projection_version:
            return None
        self.event_requests.append((projection_version, after_id))
        cursor = payload.get("next_after_id")
        if type(cursor) is not int or cursor < after_id:
            return None
        self.cursors[projection_version] = cursor
        return WorkflowGraphEvents(
            cursor=cursor,
            coverage=payload.get("coverage") if isinstance(payload.get("coverage"), str) else None,
            has_more=payload.get("has_more") is True,
            retry_pending=payload.get("retry_pending") is True,
            reset_required=payload.get("reset_required") is True,
            truncated=payload.get("truncated") is True,
        )

    def set_child_graph(self, definition_id: str, revision: int, payload: object) -> bool:
        if self.selected_scope_identity is None or not self.selected_scope_is_child:
            return False
        identity = self.selected_scope_identity
        if (identity.definition_id, identity.definition_revision) != (definition_id, revision):
            return False
        self.applied_child_graphs.append((definition_id, revision))
        self.child_graphs.add((definition_id, revision))
        return True

    def set_child_graph_unavailable(self, definition_id: str, revision: int) -> None:
        self.unavailable_child_graphs.add((definition_id, revision))

    def set_stale(self, projection_version: int, message: str) -> None:
        self.stale.append((projection_version, message))

    def set_error(self, projection_version: int, message: str) -> None:
        self.errors.append((projection_version, message))

    def clear_projection(self, projection_version: int) -> None:
        self.cursors[projection_version] = 0

    def clear(self) -> None:
        self.cursors = {1: 0, 2: 0}
        self.child_graphs.clear()
        self.unavailable_child_graphs.clear()
        self.unavailable_root_graphs.clear()

    def show_schema(self, _version: int) -> None:
        pass


class FakeDefinitions:
    def __init__(self, lifecycle: list[str]) -> None:
        self.lifecycle = lifecycle
        self.is_open = False
        self.readiness_notifications = 0
        self.shutdown_called = False

    def open(self) -> None:
        self.is_open = True

    def close(self, *, force: bool = False) -> None:
        self.is_open = False

    def notify_readiness_changed(self) -> None:
        self.readiness_notifications += 1

    def shutdown(self) -> None:
        self.shutdown_called = True
        self.lifecycle.append("definitions_shutdown")
        self.is_open = False


class FakeStartSession:
    def __init__(
        self,
        on_submit: Callable[[str, object], None],
        on_closed: Callable[[WorkflowStartSession], None],
        lifecycle: list[str],
    ) -> None:
        self._on_submit = on_submit
        self._on_closed = on_closed
        self._lifecycle = lifecycle
        self.request_id: str | None = None
        self.payload: object = None
        self.failures: list[tuple[str, bool, bool]] = []
        self.accepted = False
        self.closed = False
        self.retry_allowed = False

    @property
    def has_unknown_outcome(self) -> bool:
        return bool(self.failures and self.failures[-1][1])

    def present(self) -> None:
        self.closed = False

    def submit(self, request_id: str, payload: object) -> None:
        self.request_id = request_id
        self.payload = payload
        self._on_submit(request_id, payload)

    def retry(self) -> None:
        assert self.request_id is not None
        self.submit(self.request_id, self.payload)

    def set_retry_allowed(self, allowed: bool) -> None:
        self.retry_allowed = allowed

    def show_request_failure(
        self, code: str, *, outcome_unknown: bool, retry_allowed: bool
    ) -> None:
        self.failures.append((code, outcome_unknown, retry_allowed))
        self.retry_allowed = retry_allowed

    def show_request_accepted(self) -> None:
        self.accepted = True
        self.closed = True
        self._on_closed(self)

    def force_close(self) -> None:
        self._lifecycle.append("start_force_close")
        self.closed = True
        self._on_closed(self)


class FakeStartSessions:
    def __init__(self, lifecycle: list[str]) -> None:
        self.lifecycle = lifecycle
        self.session: FakeStartSession | None = None
        self.allowed_roots: tuple[str, ...] = ()

    def open(
        self,
        allowed_roots: Sequence[str],
        on_submit: Callable[[str, object], None],
        on_closed: Callable[[WorkflowStartSession], None],
    ) -> WorkflowStartSession:
        self.allowed_roots = tuple(allowed_roots)
        self.session = FakeStartSession(on_submit, on_closed, self.lifecycle)
        return self.session


class Readiness:
    def __init__(self) -> None:
        self.ready = True
        self.token: str | None = "private-control-token"

    def snapshot(self) -> tuple[bool, str | None]:
        return self.ready, self.token


@pytest.fixture(scope="module", autouse=True)
def _qt_core_application() -> Any:
    app = QCoreApplication.instance() or QCoreApplication([])
    yield app


def _controller() -> tuple[
    WorkflowManagementController,
    FakeClient,
    FakeView,
    FakeGraph,
    FakeStartSessions,
    FakeDefinitions,
    Readiness,
]:
    client = FakeClient()
    view = FakeView()
    graph = FakeGraph()
    lifecycle: list[str] = []
    starts = FakeStartSessions(lifecycle)
    definitions = FakeDefinitions(lifecycle)
    readiness = Readiness()
    controller = WorkflowManagementController(
        client=client,
        allowed_roots=("C:\\work",),
        readiness_provider=readiness.snapshot,
        view=view,
        graph=graph,
        start_sessions=starts,
        definitions=definitions,
    )
    return controller, client, view, graph, starts, definitions, readiness


def _list(*workflow_ids: str) -> dict[str, object]:
    return {
        "workflows": [
            {"workflow_id": workflow_id, "status": "running"} for workflow_id in workflow_ids
        ],
        "truncated": False,
    }


def _complete_list(client: FakeClient, workflow_id: str = "run-one") -> Call:
    call = client.calls[-1]
    assert call.kind == "list"
    client.succeed(call, _list(workflow_id))
    return call


def test_detail_status_is_not_shared_without_matching_summary_version() -> None:
    controller, client, view, _graph, _starts, _definitions, _readiness = _controller()
    controller.activate()
    first_list = client.calls[-1]
    summary = {
        "workflows": [
            {
                "workflow_id": "run-one",
                "run_id": "run-1",
                "status": "unknown",
                "status_verified": False,
                "created_at": "created-1",
                "updated_at": "updated-1",
            },
            {
                "workflow_id": "run-two",
                "run_id": "run-2",
                "status": "unknown",
                "status_verified": False,
                "created_at": "created-2",
                "updated_at": "updated-2",
            },
        ],
        "truncated": False,
    }
    client.succeed(first_list, summary)
    detail_call = client.calls[-1]
    assert detail_call.kind == "detail"
    client.succeed(
        detail_call,
        {
            "workflow_id": "run-one",
            "run_id": "run-1",
            "status": "succeeded",
            "business_status": "BLOCKED",
            "created_at": "created-1",
            "updated_at": "detail-updated-1",
        },
    )

    first_run = controller.snapshot.workflows[0]
    assert first_run.status == "unknown"
    assert first_run.status_verified is False
    assert first_run.business_status is None
    assert view.rows[0]["status"] == "unknown"
    assert len([call for call in client.calls if call.kind == "detail"]) == 1

    controller._request_list()
    unchanged_list = client.calls[-1]
    client.succeed(unchanged_list, summary)
    first_run = controller.snapshot.workflows[0]
    assert first_run.status == "unknown"
    assert first_run.status_verified is False
    assert len([call for call in client.calls if call.kind == "detail"]) == 1

    controller._request_list()
    changed_summary = {**summary, "workflows": [dict(row) for row in summary["workflows"]]}
    changed_summary["workflows"][0]["updated_at"] = "updated-2"
    client.succeed(client.calls[-1], changed_summary)
    first_run = controller.snapshot.workflows[0]
    assert first_run.status_verified is False
    assert client.calls[-1].kind == "detail"
    assert len([call for call in client.calls if call.kind == "detail"]) == 2
    controller.shutdown()


def test_common_controller_reactivation_rejects_old_reads_and_preserves_selection() -> None:
    controller, client, view, _graph, _starts, _definitions, _readiness = _controller()
    controller.activate()
    old_list = client.calls[-1]
    assert old_list.kind == "list"
    controller.deactivate()
    assert old_list.key in client.aborted
    assert not controller.timer.isActive()

    controller.activate()
    new_list = client.calls[-1]
    assert new_list.kind == "list"
    client.succeed(old_list, _list("stale-run"))
    assert view.selected_workflow_id is None
    assert controller.snapshot.in_flight_kind == "list"

    client.succeed(new_list, _list("run-one"))
    assert view.selected_workflow_id == "run-one"
    detail_call = client.calls[-1]
    assert detail_call.kind == "detail"
    controller.deactivate()
    client.succeed(
        detail_call,
        {"workflow_id": "run-one", "run_id": "late-run", "status": "running"},
    )
    assert controller.snapshot.selected_workflow_id == "run-one"
    assert controller.snapshot.detail is None
    controller.activate()
    assert client.calls[-1].kind == "list"
    assert controller.snapshot.selected_workflow_id == "run-one"
    controller.shutdown()


def test_common_controller_close_aborts_start_and_clears_v1_session_state() -> None:
    controller, client, _view, graph, starts, _definitions, _readiness = _controller()
    controller.activate()
    _complete_list(client)
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    controller._start_new_workflow()
    session = starts.session
    assert session is not None
    session.submit("close-id", {"client_request_id": "close-id"})
    post = client.calls[-1]

    controller.close()
    client.succeed(post, {"workflow_id": "must-not-apply"}, status=202)

    assert post.key in client.aborted
    assert session.closed
    assert controller.snapshot.selected_workflow_id is None
    assert controller.snapshot.workflows == ()
    assert controller.snapshot.in_flight_kind is None
    assert controller.snapshot.graph_run_id is None
    assert not controller.timer.isActive()
    assert graph.selected_scope_identity is None
    controller.shutdown()


def test_hidden_start_success_is_applied_and_list_waits_for_activation() -> None:
    controller, client, view, _graph, starts, _definitions, _readiness = _controller()
    controller.activate()
    _complete_list(client)
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    controller._start_new_workflow()
    session = starts.session
    assert session is not None
    payload = {"client_request_id": "same-request-id", "workflow_yaml": "name: A"}
    session.submit("same-request-id", payload)
    post = client.calls[-1]
    assert post.kind == "start"

    controller.deactivate()
    assert post.key not in client.aborted
    before_response = len(client.calls)
    client.succeed(post, {"workflow_id": "run-new", "status": "queued"}, status=202)
    assert session.accepted
    assert controller.snapshot.pending_selected_workflow_id == "run-new"
    assert len(client.calls) == before_response

    controller.activate()
    refreshed_list = client.calls[-1]
    assert refreshed_list.kind == "list"
    client.succeed(refreshed_list, _list("run-new"))
    assert view.selected_workflow_id == "run-new"
    assert client.calls[-1].kind == "detail"
    controller.shutdown()


def test_hidden_start_timeout_can_retry_same_payload_after_reactivation() -> None:
    controller, client, _view, _graph, starts, _definitions, _readiness = _controller()
    controller.activate()
    _complete_list(client)
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    controller._start_new_workflow()
    session = starts.session
    assert session is not None
    payload = {"client_request_id": "retry-id", "workflow_yaml": "name: A"}
    session.submit("retry-id", payload)
    first_post = client.calls[-1]
    controller.deactivate()
    client.fail(first_post, 0, "timeout")
    assert controller.snapshot.start_outcome == "unknown"
    assert session.failures[-1] == ("timeout", True, True)

    controller.activate()
    client.succeed(client.calls[-1], _list("run-one"))
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    session.retry()
    second_post = client.calls[-1]
    assert second_post.kind == "start"
    assert second_post.payload == first_post.payload == payload
    assert second_post.key != first_post.key
    controller.deactivate()
    client.fail(second_post, 400, "invalid_workflow_request")
    assert controller.snapshot.start_outcome == "failed"
    assert session.failures[-1] == ("invalid_workflow_request", False, True)
    controller.shutdown()


@pytest.mark.parametrize(
    ("status", "code", "expected_outcome", "retry_allowed"),
    [
        (0, "timeout", "unknown", True),
        (0, "network_error", "unknown", True),
        (400, "invalid_response", "unknown", True),
        (503, "http_error", "unknown", True),
        (403, "forbidden", "failed", False),
        (400, "invalid_workflow_request", "failed", True),
    ],
)
def test_start_failure_classification_is_preserved(
    status: int,
    code: str,
    expected_outcome: str,
    retry_allowed: bool,
) -> None:
    controller, client, _view, _graph, starts, _definitions, _readiness = _controller()
    controller.activate()
    _complete_list(client)
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    controller._start_new_workflow()
    session = starts.session
    assert session is not None
    session.submit("classified-id", {"client_request_id": "classified-id"})
    client.fail(client.calls[-1], status, code)
    assert controller.snapshot.start_outcome == expected_outcome
    assert controller.snapshot.start_retry_available is retry_allowed
    assert session.failures[-1] == (code, expected_outcome == "unknown", retry_allowed)
    assert controller.snapshot.authentication_blocked is (status == 403)
    controller.shutdown()


def test_definitions_session_pauses_polling_and_resumes_selected_detail() -> None:
    controller, client, view, _graph, starts, definitions, _readiness = _controller()
    controller.activate()
    _complete_list(client)
    detail_call = client.calls[-1]
    assert detail_call.kind == "detail"

    definitions.open()
    controller.definitions_opened()
    assert detail_call.key in client.aborted
    assert not controller.timer.isActive()
    controller._start_new_workflow()
    assert starts.session is None

    definitions.close()
    controller.definitions_closed()
    resumed_list = client.calls[-1]
    assert resumed_list.kind == "list"
    client.succeed(resumed_list, _list("run-one"))
    assert client.calls[-1].kind == "detail"
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    assert view.detail is not None
    controller.shutdown()


def test_graph_cursor_schema_fallback_terminal_coverage_and_scope_staleness() -> None:
    controller, client, _view, graph, _starts, _definitions, _readiness = _controller()
    controller.activate()
    _complete_list(client)
    graph.active = True
    client.succeed(
        client.calls[-1],
        {"workflow_id": "run-one", "run_id": "run-1", "status": "running"},
    )
    tasks_v2 = client.calls[-1]
    assert tasks_v2.kind == "tasks"
    assert tasks_v2.payload == ("run-one", 2)
    client.succeed(
        tasks_v2,
        {
            "schema_version": 2,
            "run_id": "run-1",
            "workflow_status": "succeeded",
        },
    )
    events_v2 = client.calls[-1]
    assert events_v2.kind == "events"
    assert events_v2.payload == ("run-one", 0, 100, 2)
    client.succeed(
        events_v2,
        {
            "schema_version": 2,
            "next_after_id": 3,
            "coverage": "complete",
            "has_more": False,
            "retry_pending": False,
            "reset_required": False,
            "truncated": False,
        },
    )
    assert graph.cursors[2] == 3
    assert controller._graph_terminal_complete

    graph.selected_scope_identity = ExecutionIdentity(
        "run-1", "child-execution", "child-workflow", "child-def", 7
    )
    graph.selected_scope_is_child = True
    controller._on_execution_scope_changed(graph.selected_scope_identity)
    controller._request_child_graph("child-def", 7)
    child_request = client.calls[-1]
    assert child_request.kind == "child"
    assert child_request.payload == ("child-def", 7)

    graph.selected_scope_identity = ExecutionIdentity(
        "run-1", "other-execution", "other-workflow", "other-def", 2
    )
    controller._on_execution_scope_changed(graph.selected_scope_identity)
    assert child_request.key in client.aborted
    client.succeed(
        child_request,
        {"definition_id": "child-def", "revision": 7},
    )
    assert graph.applied_child_graphs == []

    current_child_request = client.calls[-1]
    assert current_child_request.kind == "child"
    assert current_child_request.payload == ("other-def", 2)
    controller._cancel_inflight()

    controller._graph_terminal_complete = False
    controller._request_graph_tasks()
    second_tasks_v2 = client.calls[-1]
    assert second_tasks_v2.kind == "tasks"
    assert second_tasks_v2.payload == ("run-one", 2)
    client.succeed(
        second_tasks_v2,
        {"schema_version": 2, "run_id": "run-1", "workflow_status": "running"},
    )
    second_events_v2 = client.calls[-1]
    assert second_events_v2.kind == "events"
    client.succeed(second_events_v2, {"schema_version": 1})
    legacy_tasks = client.calls[-1]
    assert legacy_tasks.kind == "tasks"
    assert legacy_tasks.payload == ("run-one", 1)
    client.succeed(legacy_tasks, {"schema_version": 1, "run_id": "run-1"})
    legacy_events = client.calls[-1]
    assert legacy_events.kind == "events"
    assert legacy_events.payload == ("run-one", 0, 100, 1)
    client.succeed(
        legacy_events,
        {"schema_version": 1, "next_after_id": 5},
    )
    assert graph.cursors[1] == 5
    controller.shutdown()


def test_readiness_auth_and_double_request_state_do_not_expose_control_token() -> None:
    controller, client, _view, _graph, starts, definitions, readiness = _controller()
    controller.activate()
    first_list = client.calls[-1]
    controller._refresh_if_ready()
    assert len([call for call in client.calls if call.kind == "list"]) == 1
    client.fail(first_list, 403, "forbidden")
    assert controller.snapshot.authentication_blocked
    assert not controller.timer.isActive()
    call_count = len(client.calls)
    controller._refresh_if_ready()
    assert len(client.calls) == call_count
    assert "private-control-token" not in repr(controller.snapshot)

    controller.refresh()
    assert client.calls[-1].kind == "list"
    client.succeed(client.calls[-1], _list())
    controller._start_new_workflow()
    session = starts.session
    assert session is not None
    calls_before_start = len(client.calls)
    controller._refresh_if_ready()
    assert len(client.calls) == calls_before_start
    session.submit("double-id", {"client_request_id": "double-id"})
    post = client.calls[-1]
    session.submit("double-id", {"client_request_id": "double-id"})
    assert len([call for call in client.calls if call.kind == "start"]) == 1
    assert post.key not in client.aborted
    assert controller.snapshot.start_outcome == "sending"

    controller._open_saved_definitions()
    assert definitions.is_open is False
    assert controller.snapshot.start_session_open
    readiness.ready = False
    controller.notify_readiness_changed()
    assert post.key in client.aborted
    assert controller.snapshot.start_outcome == "unknown"
    assert definitions.readiness_notifications > 0
    controller.shutdown()
    assert definitions.shutdown_called
    assert starts.lifecycle[-2:] == ["definitions_shutdown", "start_force_close"]
