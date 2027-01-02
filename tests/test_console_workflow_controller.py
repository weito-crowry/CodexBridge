from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from codex_bridge.console.i18n import tr
from codex_bridge.console.workflow_controller import WorkflowRunSummary
from codex_bridge.console.workflow_management_v1_adapter import (
    WorkflowManagementV1Adapter as WorkflowManagementController,
)


class Signal:
    def __init__(self) -> None:
        self._slots: list[Any] = []

    def connect(self, slot: Any) -> None:
        self._slots.append(slot)

    def emit(self, *args: Any) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class FakeWorkflowClient:
    def __init__(self) -> None:
        self.workflow_succeeded = Signal()
        self.workflow_failed = Signal()
        self.calls: list[tuple[str, str, str, object | None]] = []
        self.aborted: list[str] = []
        self.projection_versions: dict[str, int] = {}

    def get_control_workflows(self, token: str, *, key: str) -> bool:
        self.calls.append(("list", key, token, None))
        return True

    def get_control_workflow_detail(self, workflow_id: str, token: str, *, key: str) -> bool:
        self.calls.append(("detail", key, token, workflow_id))
        return True

    def get_control_workflow_result(self, workflow_id: str, token: str, *, key: str) -> bool:
        self.calls.append(("result", key, token, workflow_id))
        return True

    def get_control_workflow_tasks(
        self,
        workflow_id: str,
        token: str,
        *,
        key: str,
        projection_version: int = 1,
    ) -> bool:
        self.calls.append(("tasks", key, token, workflow_id))
        self.projection_versions[key] = projection_version
        return True

    def get_control_workflow_task_events(
        self,
        workflow_id: str,
        token: str,
        after_id: int = 0,
        limit: int = 100,
        *,
        key: str,
        projection_version: int = 1,
    ) -> bool:
        self.calls.append(("task_events", key, token, (workflow_id, after_id, limit)))
        self.projection_versions[key] = projection_version
        return True

    def get_control_workflow_definition_graph(
        self, definition_id: str, revision: int, token: str, *, key: str
    ) -> bool:
        kind = "root_graph" if ":root_graph:" in key else "child_graph"
        self.calls.append((kind, key, token, (definition_id, revision)))
        return True

    def post_control_workflow(self, token: str, payload: object, *, key: str) -> bool:
        self.calls.append(("start", key, token, payload))
        return True

    def get_control_workflow_definitions(
        self, token: str, *, key: str, cursor: str | None = None, limit: int = 50
    ) -> bool:
        self.calls.append(("definitions_list", key, token, {"cursor": cursor, "limit": limit}))
        return True

    def get_control_workflow_definition(
        self, definition_id: str, token: str, *, key: str, revision: int | None = None
    ) -> bool:
        self.calls.append(("definition_detail", key, token, (definition_id, revision)))
        return True

    def get_control_workflow_definition_layout(
        self, definition_id: str, revision: int, token: str, *, key: str
    ) -> bool:
        self.calls.append(("definition_layout", key, token, (definition_id, revision)))
        return True

    def get_control_workflow_definition_layout_revision(
        self,
        definition_id: str,
        revision: int,
        layout_revision: int,
        token: str,
        *,
        key: str,
    ) -> bool:
        self.calls.append(
            (
                "definition_layout_revision",
                key,
                token,
                (definition_id, revision, layout_revision),
            )
        )
        return True

    def get_control_workflow_definition_flow_direction(
        self, definition_id: str, token: str, *, key: str
    ) -> bool:
        self.calls.append(("definition_flow_direction", key, token, definition_id))
        return True

    def validate_control_workflow_definition(
        self, token: str, payload: object, *, key: str
    ) -> bool:
        self.calls.append(("definition_validate", key, token, payload))
        return True

    def create_control_workflow_definition(self, token: str, payload: object, *, key: str) -> bool:
        self.calls.append(("definition_create", key, token, payload))
        return True

    def update_control_workflow_definition(
        self,
        definition_id: str,
        token: str,
        payload: object,
        *,
        etag: str,
        key: str,
    ) -> bool:
        self.calls.append(("definition_update", key, token, (definition_id, payload, etag)))
        return True

    def post_control_saved_workflow(
        self, definition_id: str, token: str, payload: object, *, key: str
    ) -> bool:
        self.calls.append(("saved_start", key, token, (definition_id, payload)))
        return True

    def abort_workflow_request(self, key: str) -> None:
        self.aborted.append(key)

    def succeed(
        self, call: tuple[str, str, str, object | None], status: int, payload: object
    ) -> None:
        self.workflow_succeeded.emit(call[1], status, payload)

    def fail(self, call: tuple[str, str, str, object | None], status: int, code: str) -> None:
        self.workflow_failed.emit(call[1], status, code)


class FakeWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._control_token: str | None = "token-one"
        self._ready = True

    def _can_display_control_token(self) -> bool:
        return self._ready and isinstance(self._control_token, str) and bool(self._control_token)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _controller() -> tuple[FakeWindow, FakeWorkflowClient, WorkflowManagementController]:
    _app()
    window = FakeWindow()
    client = FakeWorkflowClient()
    controller = WorkflowManagementController(window, client, ())
    controller.show()
    return window, client, controller


ControllerFactory = Callable[
    [], tuple[FakeWindow, FakeWorkflowClient, WorkflowManagementController]
]


@pytest.fixture
def managed_controller() -> Iterator[ControllerFactory]:
    app = _app()
    created: list[tuple[FakeWindow, WorkflowManagementController]] = []

    def create() -> tuple[FakeWindow, FakeWorkflowClient, WorkflowManagementController]:
        result = _controller()
        created.append((result[0], result[2]))
        return result

    yield create

    try:
        for _window, controller in reversed(created):
            controller.shutdown()
    finally:
        for window, _controller_instance in reversed(created):
            window.close()
            window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        created.clear()


def _list_payload(*workflow_ids: str) -> dict[str, object]:
    return {
        "workflows": [
            {
                "workflow_id": workflow_id,
                "status": "running",
                "created_at": "created",
                "updated_at": "updated",
            }
            for workflow_id in workflow_ids
        ],
        "limit": 50,
        "truncated": False,
    }


def _detail(workflow_id: str, status: str = "running") -> dict[str, object]:
    return {
        "workflow_id": workflow_id,
        "run_id": "run-1",
        "status": status,
        "created_at": "created",
        "updated_at": "updated",
        "worker_state": status,
        "terminal": status in {"succeeded", "failed", "failed_to_start"},
        "job_id": "job-1",
        "thread_id": "thread-1",
    }


def test_workflow_summary_distinguishes_legacy_missing_verification_from_false() -> None:
    legacy = WorkflowRunSummary.from_payload({"workflow_id": "workflow-one", "status": "running"})
    unverified = WorkflowRunSummary.from_payload(
        {"workflow_id": "workflow-two", "status": "unknown", "status_verified": False}
    )

    assert legacy.status_verified is None
    assert unverified.status_verified is False


def _graph_snapshot(
    workflow_id: str = "workflow-one", run_id: str = "run-one", version: str = "1"
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "workflow_status": "running",
        "coverage": "unavailable",
        "coverage_reason": "journal_missing",
        "latest_event_id": 2,
        "snapshot_version": "sha256:" + version * 64,
        "truncated": False,
        "counts": {"nodes": 0, "edges": 0, "executions": 0},
        "nodes": [],
        "edges": [],
    }


def _graph_events(
    workflow_id: str = "workflow-one", run_id: str = "run-one", after_id: int = 0
) -> dict[str, object]:
    event_rows: list[dict[str, object]] = []
    if after_id < 2:
        event_id = after_id + 1
        event_rows = [
            {
                "event_id": event_id,
                "event_type": "workflow_completed",
                "node_id": None,
                "task_identity": None,
                "execution_id": None,
                "occurred_at": "2026-11-17T00:00:00Z",
                "source": "interpreter",
                "metadata": {},
            }
        ]
    return {
        "schema_version": 1,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "events": event_rows,
        "next_after_id": event_rows[-1]["event_id"] if event_rows else after_id,
        "has_more": bool(event_rows and event_rows[-1]["event_id"] < 2),
        "truncated": False,
        "coverage": "unavailable",
        "coverage_reason": "journal_missing",
        "latest_event_id": 2,
    }


def _schema2_graph_snapshot() -> dict[str, object]:
    root_definition = "00000000-0000-4000-8000-000000000011"
    child_definition = "00000000-0000-4000-8000-000000000012"
    digest = "a" * 64
    root_identity = {
        "root_run_id": "run-one",
        "execution_id": "run-one",
        "workflow_id": "workflow-one",
        "definition_id": root_definition,
        "definition_revision": 2,
    }
    child_identity = {
        "root_run_id": "run-one",
        "execution_id": "child-one",
        "workflow_id": "child-workflow",
        "definition_id": child_definition,
        "definition_revision": 4,
    }
    empty_count = {"total": 0, "returned": 0, "truncated": False}
    return {
        "schema_version": 2,
        "workflow_id": "workflow-one",
        "run_id": "run-one",
        "snapshot_version": "sha256:" + digest,
        "workflow_status": "running",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "execution_coverage": "partial",
        "execution_coverage_reason": "workflow_not_confirmed",
        "latest_event_id": 0,
        "root_definition_id": root_definition,
        "root_definition_revision": 2,
        "run_format_version": 3,
        "contract_version": 1,
        "contract_sha256": digest,
        "binding_digest": digest,
        "reason_code": "workflow_not_confirmed",
        "truncated": False,
        "nodes": [
            {
                "node_id": "/do/0/child",
                "operation": "call",
                "parent_scope": "/do",
                "order": 0,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
        ],
        "edges": [],
        "counts": {"nodes": 1, "edges": 0, "executions": 0},
        "execution_scopes": [
            {**root_identity, "kind": "root", "state": None, "native_status": "RUNNING"},
            {
                **child_identity,
                "kind": "child",
                "state": "receipt_verified",
                "created_at": "2026-12-01T00:00:00Z",
                "receipt_created_at": "2026-12-01T00:00:01Z",
                "parent": {
                    "execution_id": "run-one",
                    "workflow_id": "workflow-one",
                    "definition_id": root_definition,
                    "definition_revision": 2,
                    "node_pointer": "/do/0/child",
                    "iteration_vector": [],
                    "invocation_sha256": digest,
                },
            },
        ],
        "attempts": [],
        "node_executions": [],
        "agent_invocations": [],
        "checkpoint_operations": [],
        "journal_summary": {
            "schema_version": 2,
            "coverage": "partial",
            "reason_codes": ["workflow_not_confirmed"],
            "observed_attempt_count": 0,
            "accepted_attempt_count": 0,
            "excluded_attempt_count": 0,
            "observed_event_count": 0,
            "accepted_event_count": 0,
            "excluded_event_count": 0,
            "open_attempt_count": 0,
            "latest_event_id": 0,
            "retry_from_event_id": None,
        },
        "record_counts": {
            "execution_scopes": {"total": 2, "returned": 2, "truncated": False},
            "attempts": empty_count,
            "node_executions": empty_count,
            "agent_invocations": empty_count,
            "checkpoint_operations": empty_count,
            "nodes": {"total": 1, "returned": 1, "truncated": False},
            "edges": empty_count,
        },
    }


def _schema2_empty_events() -> dict[str, object]:
    return {
        "schema_version": 2,
        "workflow_id": "workflow-one",
        "run_id": "run-one",
        "events": [],
        "next_after_id": 0,
        "latest_event_id": 0,
        "has_more": False,
        "truncated": False,
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "journal_summary": {
            "schema_version": 2,
            "coverage": "partial",
            "reason_codes": ["workflow_not_confirmed"],
            "observed_attempt_count": 0,
            "accepted_attempt_count": 0,
            "excluded_attempt_count": 0,
            "observed_event_count": 0,
            "accepted_event_count": 0,
            "excluded_event_count": 0,
            "open_attempt_count": 0,
            "latest_event_id": 0,
            "retry_from_event_id": None,
        },
        "retry_pending": False,
        "reset_required": False,
        "retry_after_id": None,
    }


def _layout_response(definition_id: str, revision: int) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "definition_revision": revision,
        "layout_revision": 0,
        "schema_version": 1,
        "layout": {"schema_version": 1, "scopes": {}},
    }


def _last_workflow_call(
    client: FakeWorkflowClient, kind: str
) -> tuple[str, str, str, object | None]:
    return next(call for call in reversed(client.calls) if call[0] == kind)


def test_workflow_controller_loads_list_detail_and_result_in_order(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    assert [call[0] for call in client.calls] == ["list"]
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    assert [call[0] for call in client.calls] == ["list", "detail"]
    client.succeed(client.calls[-1], 200, _detail("workflow-one", "succeeded"))
    assert [call[0] for call in client.calls] == ["list", "detail", "result"]
    client.succeed(
        client.calls[-1],
        200,
        {"result": {"result": {"final_text": "workflow complete"}}},
    )

    assert "workflow complete" in controller.dialog.final_text_view.toPlainText()
    assert controller.dialog.result_json.toPlainText().startswith("{")
    controller.shutdown()


def test_saved_definition_dialog_pauses_run_polling_and_excludes_new_run(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    run_list = client.calls[-1]
    assert run_list[0] == "list"
    assert controller.timer.isActive()

    controller.dialog.saved_definitions_button.click()

    assert client.aborted == [run_list[1]]
    assert controller._definitions_controller.is_open
    assert not controller.timer.isActive()
    assert not controller.dialog.start_button.isEnabled()
    assert client.calls[-1][0] == "definitions_list"
    calls_during_definitions = len(client.calls)
    assert not controller._can_request()
    controller.refresh()
    assert len(client.calls) == calls_during_definitions
    controller._start_new_workflow()
    assert controller._active_start_dialog is None

    controller._definitions_controller.close(force=True)
    assert not controller._definitions_controller.is_open
    assert controller.timer.isActive()


def test_parent_close_cannot_discard_dirty_saved_definition_without_confirmation(
    managed_controller: ControllerFactory, monkeypatch
) -> None:
    _window, client, controller = managed_controller()
    controller.dialog.saved_definitions_button.click()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    definitions_dialog = controller._definitions_controller.dialog
    definitions_dialog.begin_new_draft()
    source = "document:\n  name: keep this draft\n"
    definitions_dialog.yaml_editor.setPlainText(source)
    monkeypatch.setattr(definitions_dialog, "confirm_discard", lambda _action: False)

    controller.dialog.close_button.click()

    assert controller.dialog.isVisible()
    assert definitions_dialog.isVisible()
    assert definitions_dialog.yaml_editor.toPlainText() == source
    assert controller._definitions_controller.is_open

    monkeypatch.setattr(definitions_dialog, "confirm_discard", lambda _action: True)
    definitions_dialog.close()

    assert not definitions_dialog.isVisible()
    assert controller.dialog.isVisible()


def test_workflow_controller_polls_graph_only_when_visible_and_pages_one_event_batch_per_tick(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    assert not any(call[0] in {"tasks", "task_events"} for call in client.calls)

    controller.dialog.result_tabs.setCurrentIndex(1)
    tasks_call = client.calls[-1]
    assert tasks_call[0] == "tasks"
    assert client.projection_versions[tasks_call[1]] == 2
    client.succeed(tasks_call, 200, _graph_snapshot())
    first_events_call = client.calls[-1]
    assert first_events_call[0] == "task_events"
    assert client.projection_versions[first_events_call[1]] == 1
    assert first_events_call[3] == ("workflow-one", 0, 100)
    first_events = _graph_events()
    client.succeed(first_events_call, 200, first_events)
    assert controller.dialog.graph_widget.event_cursor == 1
    assert client.calls[-1] == first_events_call

    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, _list_payload("workflow-one"))
    tasks_call = client.calls[-1]
    assert tasks_call[0] == "tasks"
    client.succeed(tasks_call, 200, _graph_snapshot(version="2"))
    second_events_call = client.calls[-1]
    assert second_events_call[0] == "task_events"
    assert client.projection_versions[second_events_call[1]] == 1
    assert second_events_call[3] == ("workflow-one", 1, 100)
    client.succeed(second_events_call, 200, _graph_events(after_id=1))
    assert controller.dialog.graph_widget.event_cursor == 2

    controller._refresh_if_ready()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    pending_graph = client.calls[-1]
    assert pending_graph[0] == "tasks"
    controller.dialog.refresh_button.click()
    assert pending_graph[1] in client.aborted
    assert client.calls[-1][0] == "list"
    refreshed_list = client.calls[-1]
    client.succeed(refreshed_list, 200, _list_payload("workflow-one"))
    assert client.calls[-1][0] == "detail"
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    assert client.calls[-1][0] == "tasks"
    controller.shutdown()


def test_workflow_controller_negotiates_v2_and_requests_exact_child_revision_graph(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    task_call = client.calls[-1]
    assert task_call[0] == "tasks"
    assert client.projection_versions[task_call[1]] == 2
    client.succeed(task_call, 200, _schema2_graph_snapshot())

    event_call = _last_workflow_call(client, "task_events")
    assert event_call[0] == "task_events"
    assert client.projection_versions[event_call[1]] == 2
    child_item = controller.dialog.graph_v2_widget.scope_tree.topLevelItem(0).child(0).child(0)
    controller.dialog.graph_v2_widget.scope_tree.setCurrentItem(child_item)
    client.succeed(event_call, 200, _schema2_empty_events())

    child_graph_call = client.calls[-1]
    assert child_graph_call[0] == "child_graph"
    assert child_graph_call[3] == ("00000000-0000-4000-8000-000000000012", 4)
    child_graph_payload = {
        "definition_id": "00000000-0000-4000-8000-000000000012",
        "revision": 4,
        "etag": '"immutable"',
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/child-work",
                    "operation": "call",
                    "order": 0,
                    "parent_scope": "/do",
                    "attributes": {"prompt": "never display"},
                }
            ],
            "edges": [],
        },
    }
    client.succeed(child_graph_call, 200, child_graph_payload)

    assert controller.dialog.graph_stack.currentIndex() == 1
    assert "/do/0/child-work" in controller.dialog.graph_v2_widget.graph_widget.node_items
    assert (
        "never display"
        not in controller.dialog.graph_v2_widget.graph_widget.node_items[
            "/do/0/child-work"
        ].toolTip()
    )
    controller.shutdown()


def test_workflow_controller_loads_pinned_layout_once_and_ignores_late_scope_response(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    tasks_call = client.calls[-1]
    assert tasks_call[0] == "tasks"
    client.succeed(tasks_call, 200, _schema2_graph_snapshot())

    root_events_call = _last_workflow_call(client, "task_events")
    assert root_events_call[0] == "task_events"
    client.succeed(root_events_call, 200, _schema2_empty_events())
    layout_call = _last_workflow_call(client, "definition_layout")
    assert layout_call[0] == "definition_layout"
    assert layout_call[3] == ("00000000-0000-4000-8000-000000000011", 2)

    controller._request_graph_events("workflow-one")
    while_layout_pending_events = client.calls[-1]
    assert while_layout_pending_events[0] == "task_events"
    client.succeed(while_layout_pending_events, 200, _schema2_empty_events())
    assert controller._layout_inflight is not None
    assert controller._layout_inflight.key == layout_call[1]

    scope_tree = controller.dialog.graph_v2_widget.scope_tree
    child_item = scope_tree.topLevelItem(0).child(0).child(0)
    scope_tree.setCurrentItem(child_item)
    assert layout_call[1] in client.aborted
    client.succeed(
        layout_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000011",
            "definition_revision": 2,
            "layout_revision": 8,
            "schema_version": 1,
            "layout": {
                "schema_version": 1,
                "scopes": {"/do": {"/do/0/child": {"x": 400, "y": -80}}},
            },
        },
    )

    child_graph_call = client.calls[-1]
    assert child_graph_call[0] == "child_graph"
    assert child_graph_call[3] == ("00000000-0000-4000-8000-000000000012", 4)
    child_request_start = len(client.calls)
    client.succeed(
        child_graph_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000012",
            "revision": 4,
            "graph": {
                "schema_version": 1,
                "nodes": [
                    {
                        "node_id": "/do/0/child-work",
                        "operation": "call",
                        "order": 0,
                        "parent_scope": "/do",
                    }
                ],
                "edges": [],
            },
        },
    )
    child_request_calls = client.calls[child_request_start:]
    child_events_call = next(call for call in child_request_calls if call[0] == "task_events")
    child_layout_call = next(
        (call for call in child_request_calls if call[0] == "definition_layout"),
        None,
    )
    assert child_layout_call is not None, (
        [call[0] for call in client.calls],
        controller.dialog.graph_v2_widget.layout_request_identity,
        controller._layout_inflight,
    )
    assert child_layout_call[0] == "definition_layout"
    assert child_layout_call[3] == ("00000000-0000-4000-8000-000000000012", 4)
    client.succeed(
        child_layout_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000012",
            "definition_revision": 4,
            "layout_revision": 2,
            "schema_version": 1,
            "layout": {
                "schema_version": 1,
                "scopes": {"/do": {"/do/0/child-work": {"x": -600, "y": 260, "shape": "diamond"}}},
            },
        },
    )
    client.succeed(child_events_call, 200, _schema2_empty_events())
    child_node = controller.dialog.graph_v2_widget.graph_widget.node_items["/do/0/child-work"]
    assert child_node.pos().x() == -600.0 and child_node.pos().y() == 260.0
    assert child_node.visual_shape == "diamond"

    controller.dialog.graph_v2_widget.set_snapshot("workflow-one", _schema2_graph_snapshot())
    assert len([call for call in client.calls if call[0] == "definition_layout"]) == 2

    calls_before_refresh = tuple(client.calls)
    controller.refresh()
    refreshed_list = client.calls[-1]
    assert refreshed_list[0] == "list"
    client.succeed(refreshed_list, 200, _list_payload("workflow-one"))
    refreshed_detail = _last_workflow_call(client, "detail")
    assert refreshed_detail[0] == "detail"
    client.succeed(refreshed_detail, 200, _detail("workflow-one"))
    refreshed_tasks = _last_workflow_call(client, "tasks")
    assert refreshed_tasks[0] == "tasks"
    client.succeed(refreshed_tasks, 200, _schema2_graph_snapshot())
    child_graph_calls = [
        call
        for call in client.calls
        if call[0] == "child_graph" and call not in calls_before_refresh
    ]
    if child_graph_calls:
        client.succeed(
            child_graph_calls[-1],
            200,
            {
                "definition_id": "00000000-0000-4000-8000-000000000012",
                "revision": 4,
                "graph": {
                    "schema_version": 1,
                    "nodes": [
                        {
                            "node_id": "/do/0/child-work",
                            "operation": "call",
                            "order": 0,
                            "parent_scope": "/do",
                        }
                    ],
                    "edges": [],
                },
            },
        )
    refreshed_events = _last_workflow_call(client, "task_events")
    assert refreshed_events[0] == "task_events"
    client.succeed(refreshed_events, 200, _schema2_empty_events())
    refreshed_layout = _last_workflow_call(client, "definition_layout")
    assert refreshed_layout[0] == "definition_layout"
    assert refreshed_layout[3] == ("00000000-0000-4000-8000-000000000012", 4)
    assert len([call for call in client.calls if call[0] == "definition_layout"]) > 2
    controller.shutdown()


def test_workflow_controller_uses_each_execution_exact_layout_pin(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    snapshot = _schema2_graph_snapshot()
    scopes = snapshot["execution_scopes"]
    assert isinstance(scopes, list)
    scopes[0]["layout_pin"] = {"state": "pinned", "layout_revision": 0}
    scopes[1]["layout_pin"] = {"state": "pinned", "layout_revision": 5}
    client.succeed(client.calls[-1], 200, snapshot)
    root_events = _last_workflow_call(client, "task_events")
    client.succeed(root_events, 200, _schema2_empty_events())

    root_layout = _last_workflow_call(client, "definition_layout_revision")
    assert root_layout[3] == ("00000000-0000-4000-8000-000000000011", 2, 0)
    assert not [call for call in client.calls if call[0] == "definition_layout"]
    client.succeed(
        root_layout,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000011",
            "definition_revision": 2,
            "layout_revision": 0,
            "schema_version": 1,
            "layout": {"schema_version": 1, "scopes": {}},
        },
    )

    child_item = controller.dialog.graph_v2_widget.scope_tree.topLevelItem(0).child(0).child(0)
    controller.dialog.graph_v2_widget.scope_tree.setCurrentItem(child_item)
    child_graph_call = _last_workflow_call(client, "child_graph")
    client.succeed(
        child_graph_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000012",
            "revision": 4,
            "graph": {
                "schema_version": 1,
                "nodes": [
                    {
                        "node_id": "/do/0/child-work",
                        "operation": "call",
                        "order": 0,
                        "parent_scope": "/do",
                    }
                ],
                "edges": [],
            },
        },
    )

    child_layout = _last_workflow_call(client, "definition_layout_revision")
    assert child_layout[3] == ("00000000-0000-4000-8000-000000000012", 4, 5)
    assert child_layout[1] != root_layout[1]
    client.succeed(
        child_layout,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000012",
            "definition_revision": 4,
            "layout_revision": 5,
            "schema_version": 1,
            "layout": {
                "schema_version": 1,
                "scopes": {"/do": {"/do/0/child-work": {"x": -500, "y": 250}}},
            },
        },
    )
    child_node = controller.dialog.graph_v2_widget.graph_widget.node_items["/do/0/child-work"]
    assert child_node.pos().x() == -500.0
    assert child_node.pos().y() == 250.0
    controller.shutdown()


def test_workflow_controller_fetches_flow_direction_once_per_v2_execution_scope():
    _window, client, controller = _controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    client.succeed(_last_workflow_call(client, "tasks"), 200, _schema2_graph_snapshot())

    root_flow = _last_workflow_call(client, "definition_flow_direction")
    root_definition_id = "00000000-0000-4000-8000-000000000011"
    assert root_flow[3] == root_definition_id
    assert controller._flow_direction_inflight is not None
    assert controller._request_is_current(controller._flow_direction_inflight)
    client.succeed(
        root_flow,
        200,
        {
            "definition_id": root_definition_id,
            "flow_direction": "left_to_right",
            "version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
        },
    )
    graph = controller.dialog.graph_v2_widget
    assert graph._flow_directions[root_definition_id] == "left_to_right"
    original_count = len([call for call in client.calls if call[0] == "definition_flow_direction"])
    controller._request_selected_execution_flow_direction()
    assert (
        len([call for call in client.calls if call[0] == "definition_flow_direction"])
        == original_count
    )

    controller._flow_direction_request_marker = None
    assert controller._request_selected_execution_flow_direction()
    stale_root_flow = _last_workflow_call(client, "definition_flow_direction")
    child_item = graph.scope_tree.topLevelItem(0).child(0).child(0)
    graph.scope_tree.setCurrentItem(child_item)
    assert stale_root_flow[1] in client.aborted
    child_definition_id = "00000000-0000-4000-8000-000000000012"
    child_flow = _last_workflow_call(client, "definition_flow_direction")
    assert child_flow[3] == child_definition_id
    client.succeed(
        stale_root_flow,
        200,
        {
            "definition_id": root_definition_id,
            "flow_direction": "right_to_left",
            "version": 2,
            "updated_at": "2026-12-25T00:00:01Z",
        },
    )
    assert graph._flow_directions[root_definition_id] == "left_to_right"

    scope_events = _last_workflow_call(client, "task_events")
    client.succeed(scope_events, 200, _schema2_empty_events())
    child_graph = _last_workflow_call(client, "child_graph")
    assert child_graph[3] == (child_definition_id, 4)
    client.succeed(
        child_graph,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000012",
            "revision": 4,
            "graph": {
                "schema_version": 1,
                "nodes": [
                    {
                        "node_id": "/do/0/child-work",
                        "operation": "call",
                        "order": 0,
                        "parent_scope": "/do",
                    }
                ],
                "edges": [],
            },
        },
    )
    assert child_flow[3] == child_definition_id
    client.succeed(
        child_flow,
        200,
        {
            "definition_id": child_definition_id,
            "flow_direction": "right_to_left",
            "version": 4,
            "updated_at": "2026-12-25T00:00:02Z",
        },
    )
    assert graph._flow_directions[child_definition_id] == "right_to_left"
    child_count = len([call for call in client.calls if call[0] == "definition_flow_direction"])
    for _ in range(4):
        controller._request_selected_execution_flow_direction()
    assert (
        len([call for call in client.calls if call[0] == "definition_flow_direction"])
        == child_count
    )
    controller.shutdown()


def test_workflow_controller_does_not_latest_fallback_for_unavailable_execution_pin(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    snapshot = _schema2_graph_snapshot()
    scopes = snapshot["execution_scopes"]
    assert isinstance(scopes, list)
    scopes[0]["layout_pin"] = {"state": "unavailable"}
    client.succeed(client.calls[-1], 200, snapshot)
    root_events = _last_workflow_call(client, "task_events")
    client.succeed(root_events, 200, _schema2_empty_events())

    assert not [
        call
        for call in client.calls
        if call[0] in {"definition_layout", "definition_layout_revision"}
    ]
    assert controller.dialog.graph_v2_widget.graph_widget.graph_status_label.text() == tr(
        "Layout revision was unavailable when this execution started; automatic layout is shown."
    )
    controller.shutdown()


@pytest.mark.parametrize("malformed", [False, True])
def test_workflow_controller_layout_failure_or_invalid_response_keeps_graph_available(
    managed_controller: ControllerFactory, malformed: bool
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    client.succeed(client.calls[-1], 200, _schema2_graph_snapshot())
    events_call = _last_workflow_call(client, "task_events")
    assert events_call[0] == "task_events"
    client.succeed(events_call, 200, _schema2_empty_events())
    layout_call = _last_workflow_call(client, "definition_layout")
    assert layout_call[0] == "definition_layout"

    if malformed:
        client.succeed(
            layout_call,
            200,
            {
                "definition_id": "00000000-0000-4000-8000-000000000099",
                "definition_revision": 2,
                "layout_revision": 3,
                "schema_version": 1,
                "layout": {
                    "schema_version": 1,
                    "scopes": {"/do": {"/do/0/child": {"x": 9000, "y": 8000}}},
                },
            },
        )
    else:
        client.fail(layout_call, 503, "workflow_service_unavailable")

    graph = controller.dialog.graph_v2_widget.graph_widget
    assert graph.graph_status_label.text()
    assert graph.node_items["/do/0/child"].pos() != QPointF(9000.0, 8000.0)
    controller._request_graph_tasks()
    next_tasks = client.calls[-1]
    assert next_tasks[0] == "tasks"
    client.succeed(next_tasks, 200, _schema2_graph_snapshot())
    events_call = _last_workflow_call(client, "task_events")
    assert events_call[0] == "task_events"
    client.succeed(events_call, 200, _schema2_empty_events())
    controller.shutdown()


def test_workflow_controller_ignores_layout_response_from_previous_run(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    client.succeed(client.calls[-1], 200, _schema2_graph_snapshot())
    old_layout_call = _last_workflow_call(client, "definition_layout")
    assert old_layout_call[3] == ("00000000-0000-4000-8000-000000000011", 2)

    next_snapshot = _schema2_graph_snapshot()
    next_snapshot["run_id"] = "run-two"
    scopes = next_snapshot["execution_scopes"]
    assert isinstance(scopes, list)
    root_scope, child_scope = scopes
    assert isinstance(root_scope, dict) and isinstance(child_scope, dict)
    root_scope["root_run_id"] = "run-two"
    root_scope["execution_id"] = "run-two"
    child_scope["root_run_id"] = "run-two"
    parent = child_scope["parent"]
    assert isinstance(parent, dict)
    parent["execution_id"] = "run-two"
    controller.dialog.graph_v2_widget.set_snapshot("workflow-one", next_snapshot)

    current_layout_call = _last_workflow_call(client, "definition_layout")
    assert current_layout_call != old_layout_call
    assert old_layout_call[1] in client.aborted
    assert controller._layout_inflight is not None
    assert controller._layout_inflight.execution_id == "run-two"
    client.succeed(
        old_layout_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000011",
            "definition_revision": 2,
            "layout_revision": 99,
            "schema_version": 1,
            "layout": {
                "schema_version": 1,
                "scopes": {"/do": {"/do/0/child": {"x": 999, "y": 999}}},
            },
        },
    )
    node = controller.dialog.graph_v2_widget.graph_widget.node_items["/do/0/child"]
    assert node.pos() != QPointF(999.0, 999.0)
    controller.shutdown()


def test_workflow_controller_cancels_pending_layout_on_auth_change(
    managed_controller: ControllerFactory,
) -> None:
    window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    client.succeed(client.calls[-1], 200, _schema2_graph_snapshot())
    layout_call = _last_workflow_call(client, "definition_layout")

    window._control_token = "token-two"
    controller.notify_readiness_changed()
    assert layout_call[1] in client.aborted
    assert controller._layout_inflight is None
    assert client.calls[-1][0] == "list"
    assert client.calls[-1][2] == "token-two"
    client.succeed(
        layout_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000011",
            "definition_revision": 2,
            "layout_revision": 99,
            "schema_version": 1,
            "layout": {
                "schema_version": 1,
                "scopes": {"/do": {"/do/0/child": {"x": 999, "y": 999}}},
            },
        },
    )
    assert controller._layout_inflight is None
    controller.shutdown()


def test_workflow_controller_result_request_does_not_cancel_parallel_layout_get(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    client.succeed(client.calls[-1], 200, _schema2_graph_snapshot())
    event_call = _last_workflow_call(client, "task_events")
    layout_call = _last_workflow_call(client, "definition_layout")

    controller._request_result("workflow-one")
    result_call = client.calls[-1]
    assert result_call[0] == "result"
    assert event_call[1] in client.aborted
    assert layout_call[1] not in client.aborted
    assert controller._layout_inflight is not None
    assert controller._layout_inflight.key == layout_call[1]

    client.succeed(
        layout_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000011",
            "definition_revision": 2,
            "layout_revision": 5,
            "schema_version": 1,
            "layout": {
                "schema_version": 1,
                "scopes": {"/do": {"/do/0/child": {"x": -420.0, "y": 280.0}}},
            },
        },
    )
    node = controller.dialog.graph_v2_widget.graph_widget.node_items["/do/0/child"]
    assert node.pos() == QPointF(-420.0, 280.0)
    controller.shutdown()


def test_workflow_controller_requests_the_exact_pinned_root_definition_graph(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    tasks_call = client.calls[-1]
    assert tasks_call[0] == "tasks"
    root_snapshot = _schema2_graph_snapshot()
    root_nodes = root_snapshot["nodes"]
    assert isinstance(root_nodes, list) and isinstance(root_nodes[0], dict)
    root_nodes[0]["operation"] = "do"
    client.succeed(tasks_call, 200, root_snapshot)

    events_call = _last_workflow_call(client, "task_events")
    assert events_call[0] == "task_events"
    client.succeed(events_call, 200, _schema2_empty_events())

    layout_call = _last_workflow_call(client, "definition_layout")
    client.succeed(
        layout_call,
        200,
        _layout_response("00000000-0000-4000-8000-000000000011", 2),
    )

    root_graph_call = _last_workflow_call(client, "root_graph")
    assert root_graph_call[3] == ("00000000-0000-4000-8000-000000000011", 2)
    client.succeed(
        root_graph_call,
        200,
        {
            "definition_id": "00000000-0000-4000-8000-000000000011",
            "revision": 2,
            "graph": {
                "schema_version": 1,
                "nodes": [
                    {
                        "node_id": "/do/0/child",
                        "operation": "call",
                        "order": 0,
                        "parent_scope": "/do",
                    }
                ],
                "edges": [],
            },
        },
    )
    assert "/do/0/child" in controller.dialog.graph_v2_widget.graph_widget.node_items
    assert not any(call[0] == "child_graph" for call in client.calls)
    controller.shutdown()


def test_workflow_controller_negative_caches_child_graph_and_retries_after_scope_change(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    tasks_call = client.calls[-1]
    client.succeed(tasks_call, 200, _schema2_graph_snapshot())
    events_call = _last_workflow_call(client, "task_events")
    assert events_call[0] == "task_events"

    scope_tree = controller.dialog.graph_v2_widget.scope_tree
    root_item = scope_tree.topLevelItem(0).child(0)
    child_item = root_item.child(0)
    scope_tree.setCurrentItem(child_item)
    client.succeed(events_call, 200, _schema2_empty_events())
    failed_graph_call = client.calls[-1]
    assert failed_graph_call[0] == "child_graph"
    client.fail(failed_graph_call, 503, "workflow_service_unavailable")

    retry_events_call = _last_workflow_call(client, "task_events")
    assert retry_events_call[0] == "task_events"
    client.succeed(retry_events_call, 200, _schema2_empty_events())
    assert [call for call in client.calls if call[0] == "child_graph"] == [failed_graph_call]

    scope_tree.setCurrentItem(root_item)
    scope_tree.setCurrentItem(child_item)
    child_graph_retry = _last_workflow_call(client, "child_graph")
    assert child_graph_retry[0] == "child_graph"
    child_graph_calls = [call for call in client.calls if call[0] == "child_graph"]
    assert child_graph_retry not in client.aborted
    assert child_graph_retry == child_graph_calls[-1]
    controller.shutdown()


def test_workflow_controller_only_falls_back_for_explicit_unknown_projection_query(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    first_tasks = client.calls[-1]
    client.fail(first_tasks, 400, "invalid_query")

    fallback_tasks = client.calls[-1]
    assert fallback_tasks[0] == "tasks"
    assert client.projection_versions[fallback_tasks[1]] == 1
    client.succeed(fallback_tasks, 200, _graph_snapshot())
    assert client.calls[-1][0] == "task_events"
    assert client.projection_versions[client.calls[-1][1]] == 1
    controller.shutdown()


def test_v1_readiness_change_clears_graph_and_renegotiates_schema2(
    managed_controller: ControllerFactory,
) -> None:
    window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)

    schema2_tasks = client.calls[-1]
    assert schema2_tasks[0] == "tasks"
    assert client.projection_versions[schema2_tasks[1]] == 2
    client.fail(schema2_tasks, 400, "invalid_query")
    schema1_tasks = client.calls[-1]
    assert client.projection_versions[schema1_tasks[1]] == 1
    client.succeed(schema1_tasks, 200, _graph_snapshot())
    schema1_events = client.calls[-1]
    assert schema1_events[0] == "task_events"
    client.succeed(schema1_events, 200, _graph_events())
    assert controller.dialog.graph_widget.snapshot_identity is not None

    window._ready = False
    controller.notify_readiness_changed()

    assert controller.dialog.graph_widget.snapshot_identity is None
    assert controller.snapshot.graph_projection_version == 2
    assert client.calls[-1][0] != "list"

    window._ready = True
    window._control_token = "token-two"
    controller.notify_readiness_changed()
    refreshed_list = client.calls[-1]
    assert refreshed_list[0] == "list"
    assert refreshed_list[2] == "token-two"
    client.succeed(refreshed_list, 200, _list_payload("workflow-one"))
    refreshed_tasks = client.calls[-1]
    assert refreshed_tasks[0] == "tasks"
    assert client.projection_versions[refreshed_tasks[1]] == 2
    controller.shutdown()


@pytest.mark.parametrize(
    ("status", "code"),
    [(403, "forbidden"), (0, "timeout")],
)
def test_workflow_controller_does_not_fallback_for_authorization_or_timeout(
    managed_controller: ControllerFactory, status: int, code: str
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    tasks_call = client.calls[-1]
    assert tasks_call[0] == "tasks"
    client.fail(tasks_call, status, code)

    assert not any(
        client.projection_versions.get(call[1]) == 1
        for call in client.calls
        if call[0] in {"tasks", "task_events"}
    )
    controller.shutdown()


def test_workflow_controller_graph_errors_do_not_change_workflow_state_and_start_has_priority(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    graph_call = client.calls[-1]
    client.fail(graph_call, 503, "workflow_service_unavailable")

    assert controller.dialog.detail_labels["status"].text() == "Workflow status: running"
    assert (
        "Workflow service is unavailable"
        in controller.dialog.graph_v2_widget.freshness_label.text()
    )
    assert controller.timer.isActive()

    controller._refresh_if_ready()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    graph_call = client.calls[-1]
    assert graph_call[0] == "tasks"
    controller.dialog.start_button.click()
    assert graph_call[1] in client.aborted
    assert controller._active_start_dialog is not None
    assert not any(call[0] == "start" for call in client.calls)
    controller.shutdown()


def test_workflow_controller_result_request_preempts_graph_poll(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one", "succeeded"))
    assert client.calls[-1][0] == "result"
    client.succeed(client.calls[-1], 200, {"result": {"final_text": "done"}})
    controller.dialog.result_tabs.setCurrentIndex(1)
    graph_call = client.calls[-1]
    assert graph_call[0] == "tasks"

    controller.dialog.result_button.click()

    assert graph_call[1] in client.aborted
    assert client.calls[-1][0] == "result"
    controller.shutdown()


def test_workflow_controller_periodic_list_poll_waits_for_slow_graph_get(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    slow_graph = client.calls[-1]
    assert slow_graph[0] == "tasks"

    controller._refresh_if_ready()

    assert slow_graph[1] not in client.aborted
    assert client.calls[-1] == slow_graph
    controller.shutdown()


def test_terminal_graph_refreshes_after_detail_reports_a_new_run_id(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    pending_graph = client.calls[-1]
    assert pending_graph[0] == "tasks"
    client.fail(pending_graph, 503, "workflow_service_unavailable")

    controller._graph_run_id = "run-old"
    controller._graph_terminal_run_id = "run-old"
    controller._graph_terminal_complete = True
    controller._request_detail("workflow-one")
    detail_request = client.calls[-1]
    client.succeed(
        detail_request,
        200,
        {**_detail("workflow-one", "starting"), "run_id": "run-new"},
    )

    assert client.calls[-1][0] == "tasks"
    assert client.projection_versions[client.calls[-1][1]] == 2
    assert not controller._graph_terminal_complete
    controller.shutdown()


def test_workflow_controller_aborts_stale_graph_requests_on_selection_token_and_close(
    managed_controller: ControllerFactory,
) -> None:
    window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one", "workflow-two"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    stale_tasks = client.calls[-1]
    assert stale_tasks[0] == "tasks"

    controller.dialog.workflow_list.setCurrentRow(1)
    assert stale_tasks[1] in client.aborted
    assert controller.dialog.selected_workflow_id == "workflow-two"
    client.succeed(stale_tasks, 200, _graph_snapshot())
    assert controller.dialog.graph_widget.snapshot_identity is None
    client.succeed(client.calls[-1], 200, _detail("workflow-two"))
    active_tasks = client.calls[-1]
    assert active_tasks[0] == "tasks"

    window._control_token = "token-two"
    controller.notify_readiness_changed()
    assert active_tasks[1] in client.aborted
    list_call = client.calls[-1]
    assert list_call[0] == "list" and list_call[2] == "token-two"
    client.succeed(active_tasks, 200, _graph_snapshot("workflow-two"))
    assert controller.dialog.graph_widget.snapshot_identity is None
    controller.dialog.close()
    assert list_call[1] in client.aborted
    controller.shutdown()


def test_workflow_controller_graph_403_blocks_auth_and_rejects_wrong_workflow_dto(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one"))
    controller.dialog.result_tabs.setCurrentIndex(1)
    graph_call = client.calls[-1]
    wrong_workflow = _graph_snapshot(workflow_id="workflow-two")
    client.succeed(graph_call, 200, wrong_workflow)

    assert "invalid" in controller.dialog.graph_widget.graph_status_label.text().lower()
    assert controller.dialog.detail_labels["status"].text() == "Workflow status: running"
    assert not any(call[0] == "task_events" for call in client.calls)

    controller._refresh_if_ready()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    graph_call = client.calls[-1]
    assert graph_call[0] == "tasks"
    client.fail(graph_call, 403, "forbidden")
    assert controller._auth_blocked_token == "token-one"
    assert not controller.timer.isActive()
    assert "not authorized" in controller.dialog.graph_v2_widget.freshness_label.text().lower()
    controller.shutdown()


def test_workflow_controller_repeated_identical_polls_preserve_display_and_avoid_extra_gets(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    dialog = controller.dialog
    dialog.workflow_list.setMaximumHeight(120)
    rows = [
        {
            "workflow_id": f"workflow-{index}",
            "status": "succeeded" if index == 0 else "running",
            "created_at": "created",
            "updated_at": "updated",
        }
        for index in range(50)
    ]
    payload = {"workflows": rows, "truncated": False}
    selected: list[str] = []
    dialog.workflow_selected.connect(selected.append)

    client.succeed(client.calls[-1], 200, payload)
    detail = _detail("workflow-0", "succeeded")
    detail["max_live_codex_jobs"] = 2
    detail["jobs"] = [
        {
            "job_id": "job-1",
            "task_identity": "do[0].first",
            "state": "SUCCEEDED",
            "thread_id": "thread-1",
            "turn_id": "turn-1",
        }
    ]
    client.succeed(client.calls[-1], 200, detail)
    client.succeed(
        client.calls[-1],
        200,
        {"result": {"result": {"final_text": "workflow complete"}}, "value": "stable"},
    )
    QApplication.instance().processEvents()
    dialog.workflow_list.scrollToItem(dialog.workflow_list.item(49))
    scrollbar = dialog.workflow_list.verticalScrollBar()
    scroll_value = scrollbar.value()
    assert scrollbar.maximum() > 0
    assert scroll_value > 0

    original_items = [dialog.workflow_list.item(index) for index in range(50)]
    detail_labels = {key: label.text() for key, label in dialog.detail_labels.items()}
    job_item = dialog.job_list.item(0)
    job_text = job_item.text()
    final_text = dialog.final_text_view.toPlainText()
    result_json = dialog.result_json.toPlainText()
    request_counts = {
        kind: sum(call[0] == kind for call in client.calls) for kind in ("detail", "result")
    }

    for _ in range(2):
        controller._refresh_if_ready()
        list_call = client.calls[-1]
        assert list_call[0] == "list"
        client.succeed(list_call, 200, payload)

        assert dialog.selected_workflow_id == "workflow-0"
        assert all(dialog.workflow_list.item(index) is original_items[index] for index in range(50))
        assert scrollbar.value() == scroll_value
        assert {key: label.text() for key, label in dialog.detail_labels.items()} == detail_labels
        assert dialog.job_list.item(0) is job_item
        assert dialog.job_list.item(0).text() == job_text
        assert dialog.final_text_view.toPlainText() == final_text
        assert dialog.result_json.toPlainText() == result_json
        assert dialog.copy_button.isEnabled()
        assert dialog.result_button.isEnabled()
        assert selected == ["workflow-0"]
        assert sum(call[0] == "detail" for call in client.calls) == request_counts["detail"]
        assert sum(call[0] == "result" for call in client.calls) == request_counts["result"]
    controller.shutdown()


def test_workflow_controller_refreshes_only_changed_selected_row_and_keeps_visible_result(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    rows = [
        {
            "workflow_id": "workflow-one",
            "status": "running",
            "status_verified": True,
            "status_version": "ledger-evidence-v1",
            "created_at": "created",
            "updated_at": "updated",
        },
        {
            "workflow_id": "workflow-two",
            "status": "queued",
            "status_verified": True,
            "status_version": "ledger-evidence-v1-two",
            "created_at": "created",
            "updated_at": "updated",
        },
    ]
    payload = {"workflows": rows, "truncated": False}
    selected: list[str] = []
    controller.dialog.workflow_selected.connect(selected.append)
    client.succeed(client.calls[-1], 200, payload)
    initial_detail = _detail("workflow-one")
    initial_detail["status_version"] = "ledger-evidence-v1"
    initial_detail["max_live_codex_jobs"] = 2
    initial_detail["jobs"] = [
        {"job_id": "job-one", "task_identity": "do[0].first", "state": "RUNNING"}
    ]
    client.succeed(client.calls[-1], 200, initial_detail)
    controller.dialog.set_result({"result": {"final_text": "previous visible result"}})
    items = [controller.dialog.workflow_list.item(index) for index in range(2)]
    unchanged_row_text = items[1].text()

    changed_rows = [dict(row) for row in rows]
    changed_rows[0]["status"] = "succeeded"
    changed_rows[0]["business_status"] = "SUCCEEDED"
    changed_rows[0]["status_verified"] = True
    changed_rows[0]["status_version"] = "ledger-evidence-v2"
    changed_rows[0]["updated_at"] = "updated later"
    changed_payload = {"workflows": changed_rows, "truncated": False}
    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, changed_payload)

    assert client.calls[-1][0] == "detail"
    changed_detail_call = client.calls[-1]
    assert changed_detail_call[3] == "workflow-one"
    assert controller.dialog.workflow_list.item(0) is items[0]
    assert controller.dialog.workflow_list.item(1) is items[1]
    assert "Success" in items[0].text()
    assert items[1].text() == unchanged_row_text
    assert controller.dialog.selected_workflow_id == "workflow-one"
    assert selected == ["workflow-one"]
    assert controller.dialog.detail_labels["status"].text() == "Workflow status: running"
    assert controller.dialog.job_list.count() == 1
    assert controller.dialog.final_text_view.toPlainText() == "previous visible result"

    changed_detail = _detail("workflow-one", "succeeded")
    changed_detail["business_status"] = "SUCCEEDED"
    changed_detail["status_version"] = "ledger-evidence-v2"
    client.succeed(changed_detail_call, 200, changed_detail)
    assert client.calls[-1][0] == "result"
    result_call = client.calls[-1]
    assert result_call[3] == "workflow-one"
    assert controller.dialog.final_text_view.toPlainText() == "previous visible result"
    client.succeed(result_call, 200, {"result": {"final_text": "new result"}})
    assert controller.dialog.final_text_view.toPlainText() == "new result"

    nonselected_rows = [dict(row) for row in changed_rows]
    nonselected_rows[1]["updated_at"] = "non-selected update"
    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, {"workflows": nonselected_rows, "truncated": False})

    assert controller.dialog.workflow_list.item(0) is items[0]
    assert controller.dialog.workflow_list.item(1) is items[1]
    assert controller.dialog.selected_workflow_id == "workflow-one"
    assert selected == ["workflow-one"]
    assert sum(call[0] == "detail" for call in client.calls) == 2
    assert sum(call[0] == "result" for call in client.calls) == 1
    controller.shutdown()


def test_workflow_controller_rejects_stale_version_but_accepts_matching_unversioned_run(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    rows = [
        {
            "workflow_id": "workflow-one",
            "run_id": "run-1",
            "status": "succeeded",
            "business_status": "SUCCEEDED",
            "status_verified": True,
            "status_version": "ledger-evidence-v2",
            "created_at": "created",
            "updated_at": "ledger-v2",
        }
    ]
    client.succeed(client.calls[-1], 200, {"workflows": rows, "truncated": False})
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    stale_detail = _detail("workflow-one", "failed")
    stale_detail["run_id"] = "run-1"
    stale_detail["status_version"] = "ledger-evidence-v1"
    client.succeed(detail_call, 200, stale_detail)

    assert "Success" in controller.dialog.workflow_list.item(0).text()
    assert "failed" not in controller.dialog.detail_labels["status"].text().lower()
    assert controller._pending_detail_workflow_id == "workflow-one"

    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, {"workflows": rows, "truncated": False})
    missing_version_call = client.calls[-1]
    assert missing_version_call[0] == "detail"
    mismatched_run_detail = _detail("workflow-one", "failed")
    mismatched_run_detail["run_id"] = "run-old"
    client.succeed(missing_version_call, 200, mismatched_run_detail)
    assert controller._detail is None
    assert controller._pending_detail_workflow_id == "workflow-one"

    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, {"workflows": rows, "truncated": False})
    missing_version_call = client.calls[-1]
    assert missing_version_call[0] == "detail"
    client.succeed(missing_version_call, 200, _detail("workflow-one", "failed"))
    assert controller._detail is not None
    assert controller._detail.status == "failed"
    assert "Abnormal termination" in controller.dialog.detail_labels["status"].text()
    assert "Abnormal termination" in controller.dialog.workflow_list.item(0).text()
    assert controller._pending_detail_workflow_id is None
    controller.shutdown()


def test_workflow_controller_accepts_unversioned_detail_for_matching_terminal_run(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    workflow_id = "2d022c9e-f12f-49fc-bebb-71458ffa7a1f"
    run_id = "run-a36683fb47ad47d790df48248840cbe3"
    rows = [
        {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "status": "unknown",
            "status_verified": False,
            "status_version": "summary-evidence-v1",
            "created_at": "created",
            "updated_at": "updated",
        }
    ]
    client.succeed(client.calls[-1], 200, {"workflows": rows, "truncated": False})
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(
        detail_call,
        200,
        {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "status": "succeeded",
            "created_at": "created",
            "updated_at": "updated",
            "worker_state": "completed",
            "terminal": True,
        },
    )

    assert controller._detail is not None
    assert controller._detail.run_id == run_id
    assert (
        controller.dialog.detail_labels["status"].text()
        == "Workflow completed (business status not set)"
    )
    assert controller.dialog.detail_labels["business_status"].text() == "Business status: not set"
    assert (
        "Workflow completed (business status not set)"
        in controller.dialog.workflow_list.item(0).text()
    )
    assert controller._pending_detail_workflow_id is None
    assert client.calls[-1][0] == "result"
    result_call = client.calls[-1]
    client.succeed(result_call, 200, {"result": {"branch": "enabled", "result": 14}})
    assert "enabled" in controller.dialog.result_json.toPlainText()
    assert "14" in controller.dialog.result_json.toPlainText()
    controller.shutdown()


def test_workflow_controller_reuses_items_and_clears_state_when_selection_disappears(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    dialog = controller.dialog
    dialog.workflow_list.setMaximumHeight(120)
    rows = [
        {
            "workflow_id": f"workflow-{index}",
            "status": "running",
            "created_at": "created",
            "updated_at": "updated",
        }
        for index in range(50)
    ]
    payload = {"workflows": rows, "truncated": False}
    selected: list[str] = []
    cleared: list[bool] = []
    dialog.workflow_selected.connect(selected.append)
    dialog.selection_cleared.connect(lambda: cleared.append(True))
    client.succeed(client.calls[-1], 200, payload)
    client.succeed(client.calls[-1], 200, _detail("workflow-0"))
    dialog.workflow_list.setCurrentRow(1)
    selected_detail = _detail("workflow-1", "succeeded")
    selected_detail["max_live_codex_jobs"] = 2
    selected_detail["jobs"] = [
        {
            "job_id": "job-selected",
            "task_identity": "do[0].selected",
            "state": "SUCCEEDED",
        }
    ]
    client.succeed(client.calls[-1], 200, selected_detail)
    client.succeed(client.calls[-1], 200, {"result": {"final_text": "selected result"}})
    job_item = dialog.job_list.item(0)
    QApplication.instance().processEvents()
    dialog.workflow_list.scrollToItem(dialog.workflow_list.item(35))
    scrollbar = dialog.workflow_list.verticalScrollBar()
    scroll_value = scrollbar.value()
    assert scroll_value > 0
    original_items = {
        dialog.workflow_list.item(index).data(Qt.ItemDataRole.UserRole): dialog.workflow_list.item(
            index
        )
        for index in range(dialog.workflow_list.count())
    }

    reordered_rows = [
        dict(rows[0]),
        {
            "workflow_id": "workflow-new",
            "status": "queued",
            "created_at": "created",
            "updated_at": "updated",
        },
        dict(rows[1]),
        *[dict(row) for row in rows[3:]],
    ]
    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, {"workflows": reordered_rows, "truncated": False})

    item_by_id = {
        dialog.workflow_list.item(index).data(Qt.ItemDataRole.UserRole): dialog.workflow_list.item(
            index
        )
        for index in range(dialog.workflow_list.count())
    }
    assert dialog.selected_workflow_id == "workflow-1"
    assert selected == ["workflow-0", "workflow-1"]
    assert item_by_id["workflow-0"] is original_items["workflow-0"]
    assert item_by_id["workflow-1"] is original_items["workflow-1"]
    assert "workflow-new" not in original_items
    assert scrollbar.value() == scroll_value
    assert dialog.detail_labels["workflow_id"].text() == "workflow-1"
    assert dialog.job_list.item(0) is job_item
    assert dialog.final_text_view.toPlainText() == "selected result"

    removed_rows = [dict(row) for row in reordered_rows if row["workflow_id"] != "workflow-1"]
    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, {"workflows": removed_rows, "truncated": False})

    assert dialog.selected_workflow_id == "workflow-0"
    assert controller._selected_workflow_id == "workflow-0"
    assert controller._result_loaded_for is None
    assert selected == ["workflow-0", "workflow-1", "workflow-0"]
    assert dialog.detail_labels["workflow_id"].text() == "Not available"
    assert dialog.job_list.count() == 0
    assert dialog.final_text_view.toPlainText() == ""
    fallback_detail = client.calls[-1]
    assert fallback_detail[0] == "detail" and fallback_detail[3] == "workflow-0"
    client.succeed(fallback_detail, 200, _detail("workflow-0"))

    controller._pending_selected_workflow_id = "workflow-stale"
    controller._refresh_if_ready()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, {"workflows": [], "truncated": False})

    assert dialog.workflow_list.count() == 0
    assert dialog.selected_workflow_id is None
    assert controller._selected_workflow_id is None
    assert controller._result_loaded_for is None
    assert controller._pending_selected_workflow_id is None
    assert dialog.detail_labels["workflow_id"].text() == "Not available"
    assert dialog.final_text_view.toPlainText() == ""
    assert selected == ["workflow-0", "workflow-1", "workflow-0"]
    assert cleared == [True]
    controller.shutdown()


def test_workflow_controller_manual_refresh_reloads_detail_without_clearing_result(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    payload = _list_payload("workflow-one")
    client.succeed(client.calls[-1], 200, payload)
    client.succeed(client.calls[-1], 200, _detail("workflow-one", "succeeded"))
    client.succeed(client.calls[-1], 200, {"result": {"final_text": "persisted result"}})
    old_result = controller.dialog.final_text_view.toPlainText()
    detail_count = sum(call[0] == "detail" for call in client.calls)
    result_count = sum(call[0] == "result" for call in client.calls)

    controller.refresh()
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(list_call, 200, payload)

    assert client.calls[-1][0] == "detail"
    detail_call = client.calls[-1]
    assert controller.dialog.final_text_view.toPlainText() == old_result
    assert sum(call[0] == "detail" for call in client.calls) == detail_count + 1
    client.succeed(detail_call, 200, _detail("workflow-one", "succeeded"))

    assert controller.dialog.final_text_view.toPlainText() == old_result
    assert sum(call[0] == "result" for call in client.calls) == result_count
    controller.shutdown()


def test_workflow_controller_ignores_old_detail_after_selection_changes(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one", "workflow-two"))
    old_detail = client.calls[-1]
    assert old_detail[0] == "detail" and old_detail[3] == "workflow-one"

    controller.dialog.workflow_list.setCurrentRow(1)
    new_detail = client.calls[-1]
    assert new_detail[0] == "detail" and new_detail[3] == "workflow-two"
    assert old_detail[1] in client.aborted
    client.succeed(old_detail, 200, _detail("workflow-one", "failed"))
    assert controller.dialog.detail_labels["workflow_id"].text() == "Not available"

    client.succeed(new_detail, 200, _detail("workflow-two"))
    assert controller.dialog.detail_labels["workflow_id"].text() == "workflow-two"
    controller.shutdown()


def test_workflow_controller_ignores_old_result_after_selection_changes(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one", "workflow-two"))
    client.succeed(client.calls[-1], 200, _detail("workflow-one", "succeeded"))
    stale_result = client.calls[-1]
    assert stale_result[0] == "result"

    controller.dialog.workflow_list.setCurrentRow(1)
    new_detail = client.calls[-1]
    assert new_detail[0] == "detail" and new_detail[3] == "workflow-two"
    assert stale_result[1] in client.aborted
    client.succeed(stale_result, 200, {"result": {"final_text": "stale result"}})

    assert controller.dialog.final_text_view.toPlainText() == ""
    assert controller.dialog.result_json.toPlainText() == ""
    client.succeed(new_detail, 200, _detail("workflow-two"))
    assert controller.dialog.final_text_view.toPlainText() == ""
    controller.shutdown()


def test_workflow_controller_clears_jobs_when_selection_changes(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one", "workflow-two"))
    first_detail = client.calls[-1]
    first = _detail("workflow-one")
    first["max_live_codex_jobs"] = 2
    first["jobs"] = [
        {
            "job_id": "first-job-id",
            "task_identity": "do[0].first",
            "state": "SUCCEEDED",
            "thread_id": "first-thread-id",
            "turn_id": "first-turn-id",
        }
    ]
    client.succeed(first_detail, 200, first)
    assert controller.dialog.job_list.count() == 1

    controller.dialog.workflow_list.setCurrentRow(1)

    assert controller.dialog.job_list.count() == 0
    assert controller.dialog.jobs_group.isHidden()
    second_detail = client.calls[-1]
    client.succeed(second_detail, 200, _detail("workflow-two"))
    assert controller.dialog.job_list.count() == 0
    controller.shutdown()


def test_workflow_controller_keeps_communication_failures_separate_from_run_state(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload("workflow-one"))
    detail_call = client.calls[-1]
    client.fail(detail_call, 503, "workflow_service_unavailable")

    assert controller.dialog.detail_labels["status"].text() in {
        "Not available",
        "利用できません",
    }
    assert "unknown" not in controller.dialog.detail_labels["status"].text().lower()
    assert controller.dialog.status_label.text() in {
        "Workflow service is unavailable",
        "ワークフローサービスを利用できません",
    }
    controller.shutdown()


def test_workflow_controller_aborts_requests_on_readiness_change_and_close(
    managed_controller: ControllerFactory,
) -> None:
    window, client, controller = managed_controller()
    old_list = client.calls[-1]
    window._ready = False
    controller.notify_readiness_changed()

    assert old_list[1] in client.aborted
    assert not controller.has_inflight_request
    assert controller.dialog.bridge_state_label.text() == "Bridge unavailable"
    assert not controller.timer.isActive()
    count = len(client.calls)
    controller._refresh_if_ready()
    assert len(client.calls) == count

    window._ready = True
    window._control_token = "token-two"
    controller.notify_readiness_changed()
    assert client.calls[-1][0] == "list"
    assert client.calls[-1][2] == "token-two"
    assert controller.timer.isActive()
    new_list = client.calls[-1]
    controller.dialog.close()
    assert new_list[1] in client.aborted
    assert not controller.timer.isActive()
    controller.shutdown()


def test_workflow_controller_suppresses_overlapping_poll_and_retries_same_start_id(
    managed_controller: ControllerFactory,
    tmp_path: Path,
) -> None:
    _window, client, controller = managed_controller()
    controller._refresh_if_ready()
    assert len(client.calls) == 1
    client.succeed(client.calls[-1], 200, _list_payload())
    controller.dialog.start_button.click()
    start_dialog = controller._active_start_dialog
    assert start_dialog is not None
    yaml_file = tmp_path / "workflow.yaml"
    yaml_file.write_bytes(b"name: fixed\n")
    start_dialog.yaml_path_edit.setText(str(yaml_file))
    start_dialog.workspace_path_edit.setText(str(tmp_path))
    start_dialog.submit_button.click()

    first_post = client.calls[-1]
    assert first_post[0] == "start"
    start_dialog.submit_button.click()
    assert sum(call[0] == "start" for call in client.calls) == 1
    request_id = first_post[3]["client_request_id"]
    client.fail(first_post, 0, "timeout")
    assert start_dialog.retry_button.isHidden() is False
    before_poll = sum(call[0] == "start" for call in client.calls)
    controller._refresh_if_ready()
    assert sum(call[0] == "start" for call in client.calls) == before_poll
    poll_call = client.calls[-1]
    assert poll_call[0] == "list"
    client.succeed(poll_call, 200, _list_payload())
    start_dialog.retry_button.click()

    second_post = client.calls[-1]
    assert second_post[0] == "start"
    assert second_post[3] == first_post[3]
    assert second_post[3]["client_request_id"] == request_id
    client.succeed(second_post, 202, {"workflow_id": "workflow-new", "status": "queued"})
    assert client.calls[-1][0] == "list"
    client.succeed(client.calls[-1], 200, _list_payload("workflow-new"))
    assert controller.dialog.selected_workflow_id == "workflow-new"
    assert client.calls[-1][0] == "detail"
    controller.shutdown()


def test_workflow_controller_deactivation_keeps_start_response_for_reactivation(
    managed_controller: ControllerFactory,
    tmp_path: Path,
) -> None:
    _window, client, controller = managed_controller()
    initial_list = client.calls[-1]
    controller.deactivate()
    assert initial_list[1] in client.aborted
    assert not controller.timer.isActive()

    controller.activate()
    reactivated_list = client.calls[-1]
    assert reactivated_list[0] == "list"
    client.succeed(reactivated_list, 200, _list_payload())
    controller.dialog.start_button.click()
    start_dialog = controller._active_start_dialog
    assert start_dialog is not None
    yaml_file = tmp_path / "workflow.yaml"
    yaml_file.write_bytes(b"name: hidden-start\n")
    start_dialog.yaml_path_edit.setText(str(yaml_file))
    start_dialog.workspace_path_edit.setText(str(tmp_path))
    start_dialog.submit_button.click()
    start_request = client.calls[-1]
    assert start_request[0] == "start"

    controller.deactivate()
    assert start_request[1] not in client.aborted
    calls_before_response = len(client.calls)
    client.succeed(start_request, 202, {"workflow_id": "workflow-hidden", "status": "queued"})
    assert controller._pending_selected_workflow_id == "workflow-hidden"
    assert len(client.calls) == calls_before_response

    controller.activate()
    assert client.calls[-1][0] == "list"
    client.succeed(client.calls[-1], 200, _list_payload("workflow-hidden"))
    assert controller.dialog.selected_workflow_id == "workflow-hidden"
    assert client.calls[-1][0] == "detail"
    controller.shutdown()


def test_workflow_controller_does_not_auto_retry_authentication_failure(
    managed_controller: ControllerFactory,
) -> None:
    _window, client, controller = managed_controller()
    first_list = client.calls[-1]
    client.fail(first_list, 403, "forbidden")
    assert controller.dialog.start_button.isEnabled() is False
    assert not controller.timer.isActive()
    count = len(client.calls)
    controller._refresh_if_ready()
    assert len(client.calls) == count

    controller.refresh()
    assert len(client.calls) == count + 1
    assert controller.timer.isActive()
    controller.shutdown()


def test_workflow_controller_preserves_unknown_start_across_bridge_transition(
    managed_controller: ControllerFactory,
    tmp_path: Path,
) -> None:
    window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload())
    controller.dialog.start_button.click()
    start_dialog = controller._active_start_dialog
    assert start_dialog is not None
    yaml_file = tmp_path / "workflow.yml"
    yaml_file.write_bytes(b"name: fixed\n")
    start_dialog.yaml_path_edit.setText(str(yaml_file))
    start_dialog.workspace_path_edit.setText(str(tmp_path))
    start_dialog.job_count_combo.setCurrentIndex(start_dialog.job_count_combo.findData(2))
    start_dialog.submit_button.click()
    post_call = client.calls[-1]
    assert post_call[0] == "start"
    first_payload = post_call[3]
    assert isinstance(first_payload, dict)
    assert first_payload["max_live_codex_jobs"] == 2

    window._ready = False
    controller.notify_readiness_changed()
    assert post_call[1] in client.aborted
    assert start_dialog.has_unknown_outcome
    assert start_dialog.retry_button.isHidden()
    assert sum(call[0] == "start" for call in client.calls) == 1

    window._ready = True
    window._control_token = "token-rotated"
    controller.notify_readiness_changed()
    assert not start_dialog.retry_button.isHidden()
    assert sum(call[0] == "start" for call in client.calls) == 1
    updated_list = client.calls[-1]
    assert updated_list[0] == "list"
    assert updated_list[2] == "token-rotated"
    client.succeed(updated_list, 200, _list_payload())
    start_dialog.retry_button.click()
    retry_call = client.calls[-1]
    assert retry_call[0] == "start"
    assert retry_call[2] == "token-rotated"
    assert retry_call[3] == first_payload
    assert retry_call[3]["client_request_id"] == post_call[3]["client_request_id"]
    assert sum(call[0] == "start" for call in client.calls) == 2
    controller.shutdown()


def test_workflow_controller_can_close_unknown_start_without_posting_again(
    managed_controller: ControllerFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, _list_payload())
    controller.dialog.start_button.click()
    start_dialog = controller._active_start_dialog
    assert start_dialog is not None
    yaml_file = tmp_path / "workflow.yaml"
    yaml_file.write_text("name: fixed\n", encoding="utf-8")
    start_dialog.yaml_path_edit.setText(str(yaml_file))
    start_dialog.workspace_path_edit.setText(str(tmp_path))
    start_dialog.submit_button.click()
    post_call = client.calls[-1]
    client.fail(post_call, 0, "timeout")

    assert start_dialog.has_unknown_outcome
    assert start_dialog.cancel_button.isEnabled()
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    start_dialog.cancel_button.click()

    assert controller._active_start_dialog is None
    assert sum(call[0] == "start" for call in client.calls) == 1
    controller.refresh()
    assert client.calls[-1][0] == "list"
    assert sum(call[0] == "start" for call in client.calls) == 1
    controller.shutdown()


def test_saved_run_acceptance_closes_definitions_and_selects_the_new_workflow(
    managed_controller: ControllerFactory, tmp_path: Path
) -> None:
    _window, client, controller = managed_controller()
    assert client.calls[-1][0] == "list"
    controller._open_saved_definitions()
    definitions_list = client.calls[-1]
    assert definitions_list[0] == "definitions_list"
    definition_id = "00000000-0000-4000-8000-000000000021"
    client.succeed(
        definitions_list,
        200,
        {
            "definitions": [
                {
                    "definition_id": definition_id,
                    "latest_revision": 1,
                    "document_name": "Saved recipe",
                    "source_sha256": "a" * 64,
                    "canonical_sha256": "b" * 64,
                    "max_live_codex_jobs": 1,
                    "created_at": "2026-12-01T00:00:00+00:00",
                    "updated_at": "2026-12-02T00:00:00+00:00",
                    "etag": '"workflow-definition-v2-' + "c" * 64 + '"',
                }
            ],
            "next_cursor": None,
        },
    )
    detail_call = client.calls[-1]
    assert detail_call[0] == "definition_detail"
    client.succeed(
        detail_call,
        200,
        {
            "definition_id": definition_id,
            "revision": 1,
            "etag": '"workflow-definition-v2-' + "d" * 64 + '"',
            "source_yaml": "document:\n  name: Saved recipe\n",
            "max_live_codex_jobs": 1,
            "document_name": "Saved recipe",
            "created_at": "2026-12-01T00:00:00+00:00",
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
        },
    )
    layout_call = client.calls[-1]
    assert layout_call[0] == "definition_layout"
    assert layout_call[3] == (definition_id, 1)
    client.succeed(
        layout_call,
        200,
        {
            "definition_id": definition_id,
            "definition_revision": 1,
            "layout_revision": 0,
            "schema_version": 1,
            "layout": {"schema_version": 1, "scopes": {}},
        },
    )
    definitions = controller._definitions_controller
    definitions.dialog.run_saved_revision_button.click()
    run_dialog = definitions._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.input_editor.setPlainText("{}")
    default_payload, default_error = run_dialog.collect_input()
    assert default_error is None
    assert default_payload is not None and "debug" not in default_payload
    run_dialog.debug_enabled.setChecked(True)
    run_dialog.initial_breakpoints_editor.setPlainText(
        '[{"node_pointer":"/do/0/agent","scope":"do"}]'
    )
    run_dialog.start_button.click()
    saved_start = client.calls[-1]
    assert saved_start[0] == "saved_start"
    saved_payload = saved_start[3][1]
    assert isinstance(saved_payload, dict)
    assert saved_payload["debug"] == {
        "enabled": True,
        "initial_breakpoints": [{"node_pointer": "/do/0/agent", "scope": "do", "enabled": True}],
    }
    workflow_id = "00000000-0000-4000-8000-000000000022"
    client.succeed(
        saved_start,
        202,
        {
            "definition_id": definition_id,
            "revision": 1,
            "workflow_id": workflow_id,
            "run_id": "run-" + "e" * 32,
            "status": "starting",
        },
    )

    run_list = client.calls[-1]
    assert run_list[0] == "list"
    assert controller._pending_selected_workflow_id == workflow_id
    assert not definitions.is_open
    client.succeed(run_list, 200, _list_payload(workflow_id))
    assert controller.dialog.selected_workflow_id == workflow_id
    assert client.calls[-1][0] == "detail"
