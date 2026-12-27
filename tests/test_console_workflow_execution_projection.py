from __future__ import annotations

from copy import deepcopy

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication, QGraphicsEllipseItem, QGraphicsSimpleTextItem

from codex_bridge.console.i18n import tr
from codex_bridge.console.workflow_execution_projection import (
    ExecutionLayoutRequestIdentity,
    normalize_definition_graph,
    normalize_execution_events_page,
    normalize_execution_snapshot,
    project_static_loop_edges,
)
from codex_bridge.console.workflow_execution_v2_widget import WorkflowExecutionV2Widget
from codex_bridge.console.workflow_graph_presentation import (
    workflow_custom_port_anchor,
    workflow_edge_selection_identities,
    workflow_standard_port_anchor,
)

ROOT_DEFINITION_ID = "00000000-0000-4000-8000-000000000001"
CHILD_DEFINITION_ID = "00000000-0000-4000-8000-000000000002"
_SHA = "a" * 64


def _assert_scope_label_follows_marker(widget: WorkflowExecutionV2Widget, virtual_id: str) -> None:
    marker = next(
        item
        for item in widget.graph_widget.graph_scene.items()
        if isinstance(item, QGraphicsEllipseItem) and item.data(0) == virtual_id
    )
    label = next(
        item
        for item in widget.graph_widget.graph_scene.items()
        if isinstance(item, QGraphicsSimpleTextItem) and item.data(0) == virtual_id
    )
    assert label.pos() == QPointF(marker.pos().x() + 18.0, marker.pos().y() + 1.0)


def _identity(
    *, execution_id: str, workflow_id: str, definition_id: str, revision: int = 1
) -> dict[str, object]:
    return {
        "root_run_id": "run-01",
        "execution_id": execution_id,
        "workflow_id": workflow_id,
        "definition_id": definition_id,
        "definition_revision": revision,
    }


def _summary(*, event_count: int = 4) -> dict[str, object]:
    return {
        "schema_version": 2,
        "coverage": "partial",
        "reason_codes": [],
        "observed_attempt_count": 2,
        "accepted_attempt_count": 2,
        "excluded_attempt_count": 0,
        "observed_event_count": event_count,
        "accepted_event_count": event_count,
        "excluded_event_count": 0,
        "open_attempt_count": 0,
        "latest_event_id": event_count,
        "retry_from_event_id": None,
    }


def _snapshot_payload() -> dict[str, object]:
    root = _identity(
        execution_id="run-01",
        workflow_id="workflow-root",
        definition_id=ROOT_DEFINITION_ID,
    )
    child = _identity(
        execution_id="child-01",
        workflow_id="workflow-child",
        definition_id=CHILD_DEFINITION_ID,
    )
    parent = {
        "execution_id": "run-01",
        "workflow_id": "workflow-root",
        "definition_id": ROOT_DEFINITION_ID,
        "definition_revision": 1,
        "node_pointer": "/do/0/child",
        "iteration_vector": [0],
        "invocation_sha256": _SHA,
    }

    scopes = [
        {**root, "kind": "root", "state": None},
        {
            **child,
            "kind": "child",
            "state": "receipt_verified",
            "created_at": "2026-12-01T00:00:00.000Z",
            "receipt_created_at": "2026-12-01T00:00:01.000Z",
            "parent": parent,
        },
    ]
    attempts = [
        {
            "attempt_id": "attempt-root",
            "identity": root,
            "state": "observed_returned",
            "created_at": "2026-12-01T00:00:00.000Z",
            "last_sequence": 4,
            "event_count": 4,
        },
        {
            "attempt_id": "attempt-child",
            "identity": child,
            "state": "observed_returned",
            "created_at": "2026-12-01T00:00:00.500Z",
            "last_sequence": 4,
            "event_count": 4,
        },
    ]
    occurrences = []
    for identity, attempt_id, start_id in (
        (root, "attempt-root", 2),
        (child, "attempt-child", 6),
    ):
        occurrences.append(
            {
                **identity,
                "node_pointer": "/do/0/work",
                "iteration_vector": [0],
                "attempt_id": attempt_id,
                "task_ordinal": 1,
                "observed_started": True,
                "observed_completed": True,
                "observed_failed": False,
                "observed_controlled": False,
                "observed_state": "observed_completed",
                "started_event_id": start_id,
                "started_at": "2026-12-01T00:00:00.100Z",
                "terminal_event_id": start_id + 1,
                "terminal_observed_at": "2026-12-01T00:00:00.200Z",
                "operation": "call",
            }
        )
    return {
        "schema_version": 2,
        "workflow_id": "workflow-root",
        "run_id": "run-01",
        "snapshot_version": f"sha256:{_SHA}",
        "workflow_status": "succeeded",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "execution_coverage": "partial",
        "execution_coverage_reason": "workflow_not_confirmed",
        "latest_event_id": 8,
        "root_definition_id": ROOT_DEFINITION_ID,
        "root_definition_revision": 1,
        "run_format_version": 3,
        "contract_version": 1,
        "contract_sha256": _SHA,
        "binding_digest": _SHA,
        "reason_code": "workflow_not_confirmed",
        "truncated": False,
        "nodes": [
            {
                "node_id": "/do/0/work",
                "operation": "call",
                "task_name": "internal-work",
                "definition_display_name": "rootの固定revision別名",
                "parent_scope": "/do",
                "order": 0,
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
                "attributes": {"prompt": "never display this"},
            }
        ],
        "edges": [{"source": "@scope:/do:entry", "target": "/do/0/work", "kind": "scope_entry"}],
        "counts": {"nodes": 1, "edges": 1, "executions": 0},
        "execution_scopes": scopes,
        "attempts": attempts,
        "node_executions": occurrences,
        "agent_invocations": [
            {
                **root,
                "node_pointer": "/do/0/work",
                "iteration_vector": [0],
                "invocation_id": "agent-root",
                "operation": "invoke",
                "dispatch_state": "ACCEPTED",
                "result_status": "SUCCEEDED",
                "created_ms": 100,
                "agent_thread_id": "thread-00000001",
                "agent_turn_id": "turn-00000001",
                "agent_state": "completed",
                "prompt": "never display this",
            }
        ],
        "checkpoint_operations": [
            {
                **child,
                "node_pointer": "/do/0/work",
                "iteration_vector": [0],
                "source": "dbos_checkpoint",
                "operation_kind": "pure_action",
                "phase": "action",
                "state": "checkpoint_completed",
                "function_id": 3,
                "operation": "set",
                "operation_ok": None,
                "result_json": "never display this",
            }
        ],
        "journal_summary": _summary(event_count=8),
        "checkpoint_summary": {
            "checkpoint_count": 1,
            "completed_count": 1,
            "invalid_count": 0,
            "opaque_count": 0,
            "unsupported_count": 0,
            "duplicate_count": 0,
            "oversized_count": 0,
            "truncated_count": 0,
            "available": True,
        },
        "record_counts": {
            "execution_scopes": {"total": 2, "returned": 2, "truncated": False},
            "attempts": {"total": 2, "returned": 2, "truncated": False},
            "node_executions": {"total": 2, "returned": 2, "truncated": False},
            "agent_invocations": {"total": 1, "returned": 1, "truncated": False},
            "checkpoint_operations": {"total": 1, "returned": 1, "truncated": False},
            "nodes": {"total": 1, "returned": 1, "truncated": False},
            "edges": {"total": 1, "returned": 1, "truncated": False},
        },
    }


def _replace_snapshot_run_id(value: object, old_id: str, new_id: str) -> None:
    if isinstance(value, dict):
        for key, item in tuple(value.items()):
            if item == old_id:
                value[key] = new_id
            else:
                _replace_snapshot_run_id(item, old_id, new_id)
    elif isinstance(value, list):
        for item in value:
            _replace_snapshot_run_id(item, old_id, new_id)


def _sample_while_r2_static_graph(mode: str = "while") -> dict[str, object]:
    loop_pointer = "/do/1/while-loop"
    loop_scope = f"{loop_pointer}/do"
    loop_metadata = {"version": 1, "mode": mode}
    return {
        "definition_id": ROOT_DEFINITION_ID,
        "revision": 2,
        "graph": {
            "schema_version": 1,
            "metadata": {},
            "nodes": [
                {
                    "node_id": "/do/0/initialize-iteration",
                    "operation": "call",
                    "task_name": "initialize-iteration",
                    "parent_scope": "/do",
                    "order": 0,
                },
                {
                    "node_id": loop_pointer,
                    "operation": "do",
                    "task_name": "while-loop",
                    "parent_scope": "/do",
                    "order": 1,
                    "attributes": {"metadata": {"codexbridge-loop": loop_metadata}},
                },
                {
                    "node_id": f"{loop_scope}/0/increment-iteration",
                    "operation": "call",
                    "task_name": "increment-iteration",
                    "parent_scope": loop_scope,
                    "order": 0,
                },
                {
                    "node_id": "/do/2/result",
                    "operation": "set",
                    "task_name": "result",
                    "parent_scope": "/do",
                    "order": 2,
                },
                {
                    "node_id": "/do/3/preserve-result-after-child",
                    "operation": "call",
                    "task_name": "preserve-result-after-child",
                    "parent_scope": "/do",
                    "order": 3,
                },
            ],
            "edges": [
                {
                    "source": "@scope:/do:entry",
                    "target": "/do/0/initialize-iteration",
                    "kind": "scope_entry",
                },
                {
                    "source": "/do/0/initialize-iteration",
                    "target": loop_pointer,
                    "kind": "sequence",
                },
                {
                    "source": loop_pointer,
                    "target": f"@scope:{loop_scope}:entry",
                    "kind": "scope_entry",
                },
                {
                    "source": f"@scope:{loop_scope}:exit",
                    "target": "/do/2/result",
                    "kind": "scope_return",
                },
                {
                    "source": f"@scope:{loop_scope}:entry",
                    "target": f"{loop_scope}/0/increment-iteration",
                    "kind": "scope_entry",
                },
                {
                    "source": f"{loop_scope}/0/increment-iteration",
                    "target": f"@scope:{loop_scope}:exit",
                    "kind": "scope_exit",
                },
                {
                    "source": "/do/2/result",
                    "target": "/do/3/preserve-result-after-child",
                    "kind": "sequence",
                },
                {
                    "source": "/do/3/preserve-result-after-child",
                    "target": "@scope:/do:exit",
                    "kind": "scope_exit",
                },
            ],
            "scopes": [
                {
                    "scope_pointer": "/do",
                    "parent_scope": None,
                    "owner_node": None,
                    "child_task_ids": [
                        "/do/0/initialize-iteration",
                        loop_pointer,
                        "/do/2/result",
                        "/do/3/preserve-result-after-child",
                    ],
                    "entry_node": "@scope:/do:entry",
                    "exit_node": "@scope:/do:exit",
                },
                {
                    "scope_pointer": loop_scope,
                    "parent_scope": "/do",
                    "owner_node": loop_pointer,
                    "child_task_ids": [f"{loop_scope}/0/increment-iteration"],
                    "entry_node": f"@scope:{loop_scope}:entry",
                    "exit_node": f"@scope:{loop_scope}:exit",
                },
            ],
            "static_task_count": 5,
        },
    }


def _sample_while_r2_execution_snapshot() -> dict[str, object]:
    payload = deepcopy(_snapshot_payload())
    payload["root_definition_revision"] = 2

    def update_root_revision(value: object) -> None:
        if isinstance(value, dict):
            if (
                value.get("execution_id") == "run-01"
                and value.get("definition_id") == ROOT_DEFINITION_ID
            ):
                value["definition_revision"] = 2
            for item in value.values():
                update_root_revision(item)
        elif isinstance(value, list):
            for item in value:
                update_root_revision(item)

    update_root_revision(payload)
    loop_pointer = "/do/1/while-loop"
    loop_scope = f"{loop_pointer}/do"
    pointers = (
        ("/do/0/initialize-iteration", "call", "/do", 0, "initialize-iteration"),
        (loop_pointer, "do", "/do", 1, "while-loop"),
        (f"{loop_scope}/0/increment-iteration", "call", loop_scope, 0, "increment-iteration"),
        ("/do/2/result", "set", "/do", 2, "result"),
        ("/do/3/preserve-result-after-child", "call", "/do", 3, "preserve-result-after-child"),
    )
    payload["nodes"] = [
        {
            "node_id": pointer,
            "operation": operation,
            "task_name": task_name,
            "parent_scope": parent_scope,
            "order": order,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        }
        for pointer, operation, parent_scope, order, task_name in pointers
    ]
    static_payload = _sample_while_r2_static_graph()
    static_graph = static_payload["graph"]
    assert isinstance(static_graph, dict)
    static_edges = static_graph["edges"]
    assert isinstance(static_edges, list)
    payload["edges"] = deepcopy(static_edges)
    payload["counts"] = {"nodes": 5, "edges": 8, "executions": 0}
    payload["snapshot_version"] = "sha256:" + "b" * 64
    record_counts = payload["record_counts"]
    assert isinstance(record_counts, dict)
    record_counts["nodes"] = {"total": 5, "returned": 5, "truncated": False}
    record_counts["edges"] = {"total": 8, "returned": 8, "truncated": False}
    return payload


def _event_page(*, cursor: int = 0) -> dict[str, object]:
    root = _identity(
        execution_id="run-01",
        workflow_id="workflow-root",
        definition_id=ROOT_DEFINITION_ID,
    )
    event = {
        "event_id": 1,
        "attempt_id": "attempt-root",
        "sequence": 1,
        "kind": "task_started",
        "observed_at": "2026-12-01T00:00:00.100Z",
        "source": "node_observation",
        "scope": root,
        "node_pointer": "/do/0/work",
        "iteration_vector": [0],
        "task_ordinal": 1,
        "operation": "call",
    }
    return {
        "schema_version": 2,
        "workflow_id": "workflow-root",
        "run_id": "run-01",
        "events": [event] if cursor == 0 else [],
        "next_after_id": 1 if cursor == 0 else cursor,
        "latest_event_id": 8,
        "has_more": True,
        "truncated": False,
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "journal_summary": _summary(event_count=8),
        "retry_pending": False,
        "reset_required": False,
        "retry_after_id": None,
    }


def test_schema2_snapshot_keeps_scope_attempt_and_iteration_identities_separate() -> None:
    snapshot = normalize_execution_snapshot("workflow-root", _snapshot_payload())

    assert snapshot is not None
    assert snapshot.workflow_status == "succeeded"
    assert snapshot.root_definition_id == ROOT_DEFINITION_ID
    assert snapshot.root_definition_revision == 1
    assert len(snapshot.scopes) == 2
    assert len(snapshot.attempts) == 2
    assert [item.identity.execution_id for item in snapshot.occurrences] == [
        "run-01",
        "child-01",
    ]
    assert snapshot.occurrences[0].node_pointer == snapshot.occurrences[1].node_pointer
    assert snapshot.occurrences[0].iteration_vector == snapshot.occurrences[1].iteration_vector
    assert snapshot.agent_invocations[0].agent_thread_id == "thread-00000001"
    assert snapshot.agent_invocations[0].agent_turn_id == "turn-00000001"
    assert snapshot.agent_invocations[0].agent_state == "completed"
    assert "prompt" not in repr(snapshot)
    assert "never display this" not in repr(snapshot)


def test_schema2_diagnostics_are_allowlisted_and_select_the_failed_node() -> None:
    app = QApplication.instance() or QApplication([])
    payload = _snapshot_payload()
    payload.update(
        {
            "diagnostic_coverage": "available",
            "diagnostic_coverage_reason": None,
            "diagnostics_truncated": False,
            "diagnostics": [
                {
                    "stage": "agent_response_validation",
                    "reason_code": "schema_mismatch",
                    "node_pointer": "/do/0/work",
                    "execution_id": "run-01",
                    "workflow_id": "workflow-root",
                    "task_name": "work",
                    "iteration_vector": [0],
                    "source": "agent_response",
                    "validator_keyword": "additionalProperties",
                    "extra_attributes": ["memory_citation"],
                    "occurred_at": "2026-12-01T00:00:00.000Z",
                }
            ],
        }
    )
    widget = WorkflowExecutionV2Widget(presentation_mode="v2")

    assert widget.set_snapshot("workflow-root", payload)
    assert widget.snapshot is not None
    assert widget.snapshot.diagnostics[0].extra_attributes == ("memory_citation",)
    assert "schema_mismatch" in widget.diagnostics_list.item(0).text()
    widget._diagnostic_selected(widget.diagnostics_list.item(0))
    assert widget.graph_widget.selected_node_id == "/do/0/work"

    unsafe = deepcopy(payload)
    unsafe["diagnostics"][0]["final_text"] = "PRIVATE-ANSWER"  # type: ignore[index]
    assert normalize_execution_snapshot("workflow-root", unsafe) is None

    widget.deleteLater()
    app.processEvents()


def test_schema2_snapshot_keeps_partial_diagnostics_and_legacy_agent_defaults() -> None:
    payload = _snapshot_payload()
    payload["agent_invocations"][0].pop("agent_thread_id")  # type: ignore[index]
    payload["agent_invocations"][0].pop("agent_turn_id")  # type: ignore[index]
    payload["agent_invocations"][0].pop("agent_state")  # type: ignore[index]
    payload.update(
        {
            "diagnostic_coverage": "partial",
            "diagnostic_coverage_reason": "truncated",
            "diagnostics_truncated": True,
            "diagnostics": [
                {
                    "stage": "agent_response_validation",
                    "reason_code": "schema_mismatch",
                    "node_pointer": "/do/0/work",
                    "execution_id": "run-01",
                    "workflow_id": "workflow-root",
                }
            ],
        }
    )

    snapshot = normalize_execution_snapshot("workflow-root", payload)

    assert snapshot is not None
    assert snapshot.diagnostic_coverage == "partial"
    assert snapshot.diagnostic_coverage_reason == "truncated"
    assert snapshot.diagnostics_truncated is True
    assert snapshot.agent_invocations[0].agent_thread_id is None
    assert snapshot.agent_invocations[0].agent_turn_id is None
    assert snapshot.agent_invocations[0].agent_state == "unknown"


@pytest.mark.parametrize("run_format_version", [2, 3])
def test_schema2_snapshot_accepts_supported_run_formats(run_format_version: int) -> None:
    payload = {**_snapshot_payload(), "run_format_version": run_format_version}
    snapshot = normalize_execution_snapshot("workflow-root", payload)
    assert snapshot is not None
    assert dict(snapshot.strict_metadata)["run_format_version"] == run_format_version


@pytest.mark.parametrize("run_format_version", [1, 4, True, 2.0, "2", [], {}])
def test_schema2_snapshot_rejects_invalid_run_formats(run_format_version: object) -> None:
    payload = {**_snapshot_payload(), "run_format_version": run_format_version}
    assert normalize_execution_snapshot("workflow-root", payload) is None


def test_schema2_snapshot_rejects_workflow_id_mismatch() -> None:
    payload = {**_snapshot_payload(), "workflow_id": "another-workflow"}
    assert normalize_execution_snapshot("workflow-root", payload) is None


def test_schema2_snapshot_allows_orphaned_records_when_the_wire_is_truncated() -> None:
    payload = _snapshot_payload()
    payload["execution_scopes"] = payload["execution_scopes"][:1]  # type: ignore[index]
    payload["record_counts"]["execution_scopes"] = {  # type: ignore[index]
        "total": 2,
        "returned": 1,
        "truncated": True,
    }
    payload["truncated"] = True

    snapshot = normalize_execution_snapshot("workflow-root", payload)

    assert snapshot is not None
    assert len(snapshot.occurrences) == 2
    assert snapshot.orphaned_occurrence_count == 1


def test_schema2_snapshot_rejects_mismatched_identity_bool_integer_and_dangling_edge() -> None:
    wrong_identity = deepcopy(_snapshot_payload())
    wrong_identity["execution_scopes"][1]["parent"]["definition_revision"] = True  # type: ignore[index]
    bad_revision = deepcopy(_snapshot_payload())
    bad_revision["root_definition_revision"] = True
    bad_edge = deepcopy(_snapshot_payload())
    bad_edge["edges"][0]["target"] = "/do/0/missing"  # type: ignore[index]
    unhashable_scope_kind = deepcopy(_snapshot_payload())
    unhashable_scope_kind["execution_scopes"][1]["kind"] = []  # type: ignore[index]
    unhashable_agent_state = deepcopy(_snapshot_payload())
    unhashable_agent_state["agent_invocations"][0]["dispatch_state"] = []  # type: ignore[index]
    unhashable_edge_kind = deepcopy(_snapshot_payload())
    unhashable_edge_kind["edges"][0]["kind"] = []  # type: ignore[index]

    assert normalize_execution_snapshot("workflow-root", wrong_identity) is None
    assert normalize_execution_snapshot("workflow-root", bad_revision) is None
    assert normalize_execution_snapshot("workflow-root", bad_edge) is None
    assert normalize_execution_snapshot("workflow-root", unhashable_scope_kind) is None
    assert normalize_execution_snapshot("workflow-root", unhashable_agent_state) is None
    assert normalize_execution_snapshot("workflow-root", unhashable_edge_kind) is None


def test_schema2_snapshot_accepts_reason_only_unavailable_and_rejects_scope_cycle() -> None:
    unavailable = {
        "schema_version": 2,
        "workflow_id": "workflow-root",
        "run_id": "run-01",
        "workflow_status": "needs_reconciliation",
        "coverage": "unavailable",
        "coverage_reason": "run_integrity_invalid",
        "execution_coverage": "unavailable",
        "execution_coverage_reason": "run_integrity_invalid",
        "latest_event_id": 0,
        "truncated": False,
        "journal_summary": {
            **_summary(event_count=0),
            "schema_version": None,
            "coverage": "unavailable",
            "reason_codes": ["run_integrity_invalid"],
            "observed_attempt_count": 0,
            "accepted_attempt_count": 0,
            "observed_event_count": 0,
            "accepted_event_count": 0,
            "latest_event_id": 0,
        },
        "execution_scopes": [],
        "attempts": [],
        "node_executions": [],
        "agent_invocations": [],
        "checkpoint_operations": [],
        "record_counts": {
            name: {"total": 0, "returned": 0, "truncated": False}
            for name in (
                "execution_scopes",
                "attempts",
                "node_executions",
                "agent_invocations",
                "checkpoint_operations",
            )
        },
    }
    snapshot = normalize_execution_snapshot("workflow-root", unavailable)
    assert snapshot is not None
    assert snapshot.snapshot_version is None
    assert snapshot.scopes == ()
    assert snapshot.execution_coverage == "unavailable"

    cycle = deepcopy(_snapshot_payload())
    cycle["execution_scopes"][1]["parent"]["execution_id"] = "child-01"  # type: ignore[index]
    cycle["execution_scopes"][1]["parent"]["workflow_id"] = "workflow-child"  # type: ignore[index]
    cycle["execution_scopes"][1]["parent"]["definition_id"] = CHILD_DEFINITION_ID  # type: ignore[index]
    assert normalize_execution_snapshot("workflow-root", cycle) is None


def test_events_page_validates_cursor_and_retries_without_advancing() -> None:
    snapshot = normalize_execution_snapshot("workflow-root", _snapshot_payload())
    assert snapshot is not None

    page = normalize_execution_events_page(snapshot, 0, _event_page())
    assert page is not None
    assert page.events[0].event_id == 1
    assert page.next_after_id == 1
    assert page.has_more

    retry = _event_page(cursor=1)
    retry["retry_pending"] = True
    retry["has_more"] = False
    retry_page = normalize_execution_events_page(snapshot, 1, retry)
    assert retry_page is not None
    assert retry_page.events == ()
    assert retry_page.next_after_id == 1
    assert retry_page.retry_pending

    reset = _event_page(cursor=8)
    reset.update(
        {
            "next_after_id": 8,
            "latest_event_id": 12,
            "events": [],
            "has_more": False,
            "reset_required": True,
            "retry_pending": True,
            "retry_after_id": 4,
        }
    )
    reset_page = normalize_execution_events_page(snapshot, 8, reset)
    assert reset_page is not None
    assert reset_page.reset_required
    assert reset_page.retry_after_id == 4


def test_events_page_rejects_duplicate_or_future_events_without_moving_cursor() -> None:
    snapshot = normalize_execution_snapshot("workflow-root", _snapshot_payload())
    assert snapshot is not None
    payload = _event_page()
    payload["events"] = [payload["events"][0], payload["events"][0]]  # type: ignore[index]
    assert normalize_execution_events_page(snapshot, 0, payload) is None

    future = _event_page()
    future["next_after_id"] = 0
    assert normalize_execution_events_page(snapshot, 0, future) is None


def test_child_graph_normalization_uses_only_allowlisted_static_fields() -> None:
    payload = {
        "definition_id": CHILD_DEFINITION_ID,
        "revision": 3,
        "etag": '"workflow-definition-v2-' + _SHA + '"',
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/child-node",
                    "operation": "call",
                    "task_name": "internal_child",
                    "definition_display_name": "子workflowを呼び出す 🌾",
                    "order": 0,
                    "parent_scope": "/do",
                    "attributes": {
                        "with": {"prompt": "do not retain"},
                        "metadata": {
                            "codexbridge-loop": {
                                "version": 1,
                                "mode": "while",
                                "condition": "do not retain",
                            }
                        },
                    },
                }
            ],
            "edges": [],
        },
    }

    graph = normalize_definition_graph(CHILD_DEFINITION_ID, 3, payload)

    assert graph is not None
    assert graph.nodes[0].node_id == "/do/0/child-node"
    assert graph.nodes[0].operation == "call"
    assert graph.nodes[0].task_name == "internal_child"
    assert graph.nodes[0].definition_display_name == "子workflowを呼び出す 🌾"
    assert graph.nodes[0].loop_mode == "while"
    assert "do not retain" not in repr(graph)
    assert normalize_definition_graph(CHILD_DEFINITION_ID, 2, payload) is None


@pytest.mark.parametrize("mode", ["for", "while", "repeat-until"])
def test_static_loop_projection_matches_loop_mode_routes(mode: str) -> None:
    payload = _sample_while_r2_static_graph(mode)
    graph = normalize_definition_graph(ROOT_DEFINITION_ID, 2, payload)

    assert graph is not None
    loop_pointer = "/do/1/while-loop"
    loop_scope = f"{loop_pointer}/do"
    increment_pointer = f"{loop_scope}/0/increment-iteration"
    loop_node = next(node for node in graph.nodes if node.node_id == loop_pointer)
    assert loop_node.loop_mode == mode
    assert loop_node.child_scope == loop_scope

    projected = project_static_loop_edges(graph.nodes, graph.edges)
    edge_rows = {(edge.source, edge.target, edge.kind, edge.label) for edge in projected}
    assert (
        loop_pointer,
        f"@scope:{loop_scope}:entry",
        "loop_body",
        None,
    ) in edge_rows
    assert (
        increment_pointer,
        increment_pointer,
        "loop_repeat",
        "next iteration",
    ) in edge_rows
    assert (
        f"@scope:{loop_scope}:exit",
        f"{loop_scope}/0/increment-iteration",
        "loop_repeat",
        "until condition is false" if mode == "repeat-until" else "repeat",
    ) in edge_rows
    assert (
        f"@scope:{loop_scope}:exit",
        "/do/2/result",
        "loop_exit",
        "until condition or limit" if mode == "repeat-until" else "continue",
    ) in edge_rows
    zero_iteration_edge = (
        loop_pointer,
        "/do/2/result",
        "loop_exit",
        "zero iterations",
    )
    assert (zero_iteration_edge in edge_rows) is (mode != "repeat-until")
    assert not any(
        edge.source == loop_pointer
        and edge.target == f"@scope:{loop_scope}:entry"
        and edge.kind == "scope_entry"
        for edge in projected
    )


def test_execution_widget_uses_exact_pinned_root_loop_projection_and_layout() -> None:
    app = QApplication.instance() or QApplication([])
    widget = WorkflowExecutionV2Widget()
    snapshot = _sample_while_r2_execution_snapshot()
    assert widget.set_snapshot("workflow-root", snapshot)

    loop_pointer = "/do/1/while-loop"
    loop_scope = f"{loop_pointer}/do"
    increment_pointer = f"{loop_scope}/0/increment-iteration"
    loop_item = widget.graph_widget.node_items[loop_pointer]
    assert loop_item.loop_mode is None
    assert not widget.graph_widget._loop_end_items

    layout = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                f"@loop:{loop_pointer}:start": {
                    "x": -600,
                    "y": 80,
                    "shape": "loop_start",
                },
                f"@loop:{loop_pointer}:end": {
                    "x": -560,
                    "y": 720,
                    "shape": "loop_end",
                },
                increment_pointer: {"x": -180, "y": 420, "shape": "diamond"},
            }
        },
    }
    layout_identity = widget.layout_request_identity
    assert layout_identity is not None
    assert widget.set_execution_layout(layout_identity, 4, layout)
    assert widget.set_root_graph(ROOT_DEFINITION_ID, 2, _sample_while_r2_static_graph("while"))

    start_item = widget.graph_widget.node_items[loop_pointer]
    end_item = widget.graph_widget._loop_end_items[loop_pointer]
    assert start_item.loop_mode == "while"
    assert start_item.visual_shape == "loop_start"
    assert start_item.pos() == QPointF(-600.0, 80.0)
    assert end_item.visual_shape == "loop_end"
    assert end_item.pos() == QPointF(-560.0, 720.0)
    widget.graph_widget._toggle_loop(loop_pointer)
    assert increment_pointer in widget.graph_widget.node_items
    increment_item = widget.graph_widget.node_items[increment_pointer]
    assert increment_item.visual_shape == "diamond"
    assert increment_item.pos() == QPointF(-180.0, 420.0)
    widget.graph_widget.set_observation_states({increment_pointer: "observed_completed"})
    assert increment_item.observation_state == "observed_completed"
    edge_kinds = {item.data(0) for item in widget.graph_widget.edge_items}
    assert {"loop_body", "loop_repeat", "loop_exit"} <= edge_kinds

    widget.deleteLater()
    app.processEvents()


def test_definition_graph_alias_fields_are_optional_but_type_checked() -> None:
    payload = {
        "definition_id": CHILD_DEFINITION_ID,
        "revision": 1,
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/task",
                    "operation": "set",
                    "order": 0,
                    "parent_scope": "/do",
                }
            ],
            "edges": [],
        },
    }

    legacy = normalize_definition_graph(CHILD_DEFINITION_ID, 1, payload)
    assert legacy is not None
    assert legacy.nodes[0].task_name is None
    assert legacy.nodes[0].definition_display_name is None

    invalid = deepcopy(payload)
    invalid["graph"]["nodes"][0]["definition_display_name"] = 42  # type: ignore[index]
    assert normalize_definition_graph(CHILD_DEFINITION_ID, 1, invalid) is None


def test_execution_widget_drills_into_pinned_child_scope_and_keeps_pointer_identity() -> None:
    app = QApplication.instance() or QApplication([])
    payload = _snapshot_payload()
    payload["execution_scopes"][0]["native_status"] = "SUCCESS"  # type: ignore[index]
    payload["node_executions"][1].update(  # type: ignore[index,union-attr]
        {
            "observed_completed": False,
            "observed_failed": True,
            "observed_state": "observed_failed",
            "failure_phase": "operation",
        }
    )
    widget = WorkflowExecutionV2Widget()
    child_requests: list[tuple[str, int]] = []
    widget.child_graph_requested.connect(lambda *args: child_requests.append(args))

    assert widget.set_snapshot("workflow-root", payload)
    assert widget.snapshot is not None
    assert widget.status_label.text().endswith("succeeded")
    assert widget.graph_widget.node_items["/do/0/work"].observation_state == "observed_completed"
    assert (
        widget.graph_widget.node_items["/do/0/work"].definition_display_name
        == "rootの固定revision別名"
    )
    assert widget.attempt_selector.currentData() == "attempt-root"
    assert widget.occurrence_table.rowCount() == 1

    page = widget.set_events(0, _event_page())
    assert page is not None
    assert widget.event_cursor == 1
    assert widget.event_list.count() == 1

    child_scope = widget.scope_tree.topLevelItem(0).child(0).child(0)
    assert "/do/0/child" in child_scope.text(0)
    assert "[0]" in child_scope.text(0)
    widget.scope_tree.setCurrentItem(child_scope)
    assert child_requests == [(CHILD_DEFINITION_ID, 1)]
    assert "operation" in widget.occurrence_table.item(0, 7).text()

    payload_graph = {
        "definition_id": CHILD_DEFINITION_ID,
        "revision": 1,
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/work",
                    "operation": "call",
                    "task_name": "internal-work",
                    "definition_display_name": "固定revisionの日本語alias",
                    "order": 0,
                    "parent_scope": "/do",
                    "attributes": {"prompt": "never display this"},
                }
            ],
            "edges": [],
        },
    }
    assert widget.set_child_graph(CHILD_DEFINITION_ID, 1, payload_graph)
    assert widget.graph_widget.node_items["/do/0/work"].observation_state == "observed_failed"
    child_item = widget.graph_widget.node_items["/do/0/work"]
    assert child_item.task_name == "internal-work"
    assert child_item.definition_display_name == "固定revisionの日本語alias"
    assert "固定revisionの日本語alias" in child_item.toolTip()
    widget.graph_widget.select_node("/do/0/work")
    assert "internal-work" in widget.graph_widget.detail_view.toPlainText()
    assert "固定revisionの日本語alias" in widget.graph_widget.detail_view.toPlainText()
    evidence_text = "\n".join(
        widget.evidence_list.item(index).text() for index in range(widget.evidence_list.count())
    )
    assert "never display this" not in evidence_text

    widget.deleteLater()
    app.processEvents()


def test_execution_widget_applies_layout_only_to_exact_root_or_selected_child_graph() -> None:
    app = QApplication.instance() or QApplication([])
    widget = WorkflowExecutionV2Widget()
    assert widget.set_snapshot("workflow-root", _snapshot_payload())
    root_identity = ExecutionLayoutRequestIdentity(ROOT_DEFINITION_ID, 1, "run-01", "legacy_latest")
    assert widget.layout_request_identity == root_identity
    widget.graph_widget.set_observation_states({"/do/0/work": "observed_completed"})
    root_layout = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                "/do/0/work": {"x": -210.0, "y": 330.0, "shape": "diamond"},
                "@scope:/do:entry": {"x": -480.0, "y": 250.0},
            }
        },
    }

    assert widget.set_execution_layout(root_identity, 7, root_layout)
    assert widget.graph_widget.graph_status_label.text() == tr(
        "No saved layout revision is available for this execution; the latest layout may be "
        "shown, not the historical layout."
    )
    root_node = widget.graph_widget.node_items["/do/0/work"]
    assert root_node.pos().x() == -210.0 and root_node.pos().y() == 330.0
    assert root_node.visual_shape == "diamond"
    assert root_node.observation_state == "observed_completed"
    _assert_scope_label_follows_marker(widget, "@scope:/do:entry")

    child_item = widget.scope_tree.topLevelItem(0).child(0).child(0)
    widget.scope_tree.setCurrentItem(child_item)
    assert widget.layout_request_identity is None
    child_graph = {
        "definition_id": CHILD_DEFINITION_ID,
        "revision": 1,
        "graph": {
            "schema_version": 1,
            "nodes": [
                {
                    "node_id": "/do/0/work",
                    "operation": "call",
                    "order": 0,
                    "parent_scope": "/do",
                }
            ],
            "edges": [
                {
                    "source": "@scope:/do:entry",
                    "target": "/do/0/work",
                    "kind": "scope_entry",
                },
                {
                    "source": "/do/0/work",
                    "target": "@scope:/do:exit",
                    "kind": "scope_exit",
                },
            ],
        },
    }
    assert widget.set_child_graph(CHILD_DEFINITION_ID, 1, child_graph)
    child_identity = ExecutionLayoutRequestIdentity(
        CHILD_DEFINITION_ID, 1, "child-01", "legacy_latest"
    )
    assert widget.layout_request_identity == child_identity
    child_layout = {
        "schema_version": 2,
        "scopes": {
            "/do": {
                "/do/0/work": {"x": 510.0, "y": -120.0, "shape": "hexagon"},
                "@scope:/do:entry": {"x": -720.0, "y": 140.0},
                "@scope:/do:exit": {"x": 990.0, "y": 380.0},
            }
        },
        "custom_ports_by_scope": {
            "/do": {"/do/0/work": {"88888888-8888-4888-8888-888888888888": {"u": 0.2, "v": 0.8}}}
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                workflow_edge_selection_identities(
                    (
                        ("@scope:/do:entry", "/do/0/work", "scope_entry", ""),
                        ("/do/0/work", "@scope:/do:exit", "scope_exit", ""),
                    )
                )[1].canonical_key: {
                    "source": "custom:88888888-8888-4888-8888-888888888888",
                    "target": "standard:north",
                }
            }
        },
    }
    assert widget.set_execution_layout(child_identity, 3, child_layout)
    child_node = widget.graph_widget.node_items["/do/0/work"]
    assert child_node.pos().x() == 510.0 and child_node.pos().y() == -120.0
    assert child_node.visual_shape == "hexagon"
    _assert_scope_label_follows_marker(widget, "@scope:/do:entry")
    _assert_scope_label_follows_marker(widget, "@scope:/do:exit")
    entry_marker = widget.graph_widget.virtual_node_items["@scope:/do:entry"]
    exit_marker = widget.graph_widget.virtual_node_items["@scope:/do:exit"]
    entry_edge = next(
        item for item in widget.graph_widget.edge_items if item.data(1) == "@scope:/do:entry"
    )
    exit_edge = next(
        item for item in widget.graph_widget.edge_items if item.data(2) == "@scope:/do:exit"
    )
    child_node = widget.graph_widget.node_items["/do/0/work"]
    child_source_anchor = workflow_custom_port_anchor(
        child_node.shape(), child_node.sceneBoundingRect(), 0.2, 0.8
    )
    exit_anchor = workflow_standard_port_anchor(
        widget.graph_widget._item_path(exit_marker),
        exit_marker.sceneBoundingRect(),
        "ellipse",
        "standard:north",
    )
    assert child_source_anchor is not None and exit_anchor is not None
    assert exit_edge.data(4) == child_source_anchor.point
    assert exit_edge.data(5) == exit_anchor.point
    assert entry_marker.sceneBoundingRect().contains(entry_edge.data(4))
    assert exit_marker.sceneBoundingRect().contains(exit_edge.data(5))

    widget.scope_tree.setCurrentItem(widget.scope_tree.topLevelItem(0))
    assert widget.graph_widget.virtual_node_items["@scope:/do:entry"].pos() == QPointF(
        -480.0, 250.0
    )
    _assert_scope_label_follows_marker(widget, "@scope:/do:entry")
    widget.scope_tree.setCurrentItem(child_item)
    assert widget.graph_widget.virtual_node_items["@scope:/do:entry"].pos() == QPointF(
        -720.0, 140.0
    )
    _assert_scope_label_follows_marker(widget, "@scope:/do:entry")

    widget.deleteLater()
    app.processEvents()


def test_execution_widget_does_not_reuse_layout_across_execution_identities() -> None:
    app = QApplication.instance() or QApplication([])
    widget = WorkflowExecutionV2Widget()
    first = _snapshot_payload()
    assert widget.set_snapshot("workflow-root", first)
    layout = {
        "schema_version": 1,
        "scopes": {"/do": {"/do/0/work": {"x": 765.0, "y": -345.0}}},
    }
    first_identity = widget.layout_request_identity
    assert first_identity is not None
    assert widget.set_execution_layout(first_identity, 4, layout)
    assert widget.graph_widget.node_items["/do/0/work"].pos().x() == 765.0

    second = deepcopy(first)

    def replace_run_id(value: object) -> None:
        if isinstance(value, dict):
            for key, item in tuple(value.items()):
                if item == "run-01":
                    value[key] = "run-02"
                else:
                    replace_run_id(item)
        elif isinstance(value, list):
            for item in value:
                replace_run_id(item)

    replace_run_id(second)
    assert widget.set_snapshot("workflow-root", second)
    second_identity = ExecutionLayoutRequestIdentity(
        ROOT_DEFINITION_ID, 1, "run-02", "legacy_latest"
    )
    assert widget.layout_request_identity == second_identity
    assert widget.graph_widget.node_items["/do/0/work"].pos() != QPointF(765.0, -345.0)

    widget.deleteLater()
    app.processEvents()


def test_execution_widget_separates_same_definition_runs_with_different_layout_pins() -> None:
    app = QApplication.instance() or QApplication([])
    first = _snapshot_payload()
    first["edges"] = [
        {"source": "@scope:/do:entry", "target": "/do/0/work", "kind": "scope_entry"},
        {"source": "/do/0/work", "target": "@scope:/do:exit", "kind": "scope_exit"},
    ]
    counts = first["counts"]
    assert isinstance(counts, dict)
    counts["edges"] = 2
    record_counts = first["record_counts"]
    assert isinstance(record_counts, dict)
    edge_counts = record_counts["edges"]
    assert isinstance(edge_counts, dict)
    edge_counts["total"] = 2
    edge_counts["returned"] = 2
    first_scopes = first["execution_scopes"]
    assert isinstance(first_scopes, list)
    first_scopes[0]["layout_pin"] = {"state": "pinned", "layout_revision": 4}
    widget = WorkflowExecutionV2Widget()
    assert widget.set_snapshot("workflow-root", first)
    first_identity = ExecutionLayoutRequestIdentity(ROOT_DEFINITION_ID, 1, "run-01", "pinned", 4)
    entry_edge_key = workflow_edge_selection_identities(
        (("@scope:/do:entry", "/do/0/work", "scope_entry", ""),)
    )[0].canonical_key
    exit_edge_key = workflow_edge_selection_identities(
        (("/do/0/work", "@scope:/do:exit", "scope_exit", ""),)
    )[0].canonical_key
    entry_port_id = "11111111-1111-4111-8111-111111111111"
    work_port_id = "99999999-9999-4999-8999-999999999999"
    exit_port_id = "22222222-2222-4222-8222-222222222222"
    first_layout = {
        "schema_version": 2,
        "scopes": {"/do": {"/do/0/work": {"x": 765, "y": -345, "shape": "diamond"}}},
        "custom_ports_by_scope": {
            "/do": {
                "@scope:/do:entry": {entry_port_id: {"u": 0.2, "v": 0.8}},
                "/do/0/work": {work_port_id: {"u": 0.2, "v": 0.8}},
                "@scope:/do:exit": {exit_port_id: {"u": 0.8, "v": 0.2}},
            }
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                entry_edge_key: {
                    "source": f"custom:{entry_port_id}",
                    "target": f"custom:{work_port_id}",
                },
                exit_edge_key: {"target": f"custom:{exit_port_id}"},
            }
        },
    }
    assert widget.set_execution_layout(first_identity, 4, first_layout)
    assert widget.graph_widget.node_items["/do/0/work"].pos() == QPointF(765.0, -345.0)
    entry_edge = next(
        item for item in widget.graph_widget.edge_items if item.data(1) == "@scope:/do:entry"
    )
    entry_marker = widget.graph_widget.virtual_node_items["@scope:/do:entry"]
    work_node = widget.graph_widget.node_items["/do/0/work"]
    expected_work = workflow_custom_port_anchor(
        work_node.shape(), work_node.sceneBoundingRect(), 0.2, 0.8
    )
    assert expected_work is not None
    assert entry_edge.data(5) == expected_work.point

    entry_custom_anchor = workflow_custom_port_anchor(
        widget.graph_widget._item_path(entry_marker),
        entry_marker.sceneBoundingRect(),
        0.2,
        0.8,
    )
    assert entry_custom_anchor is not None
    assert entry_edge.data(4) == entry_custom_anchor.point
    exit_edge = next(
        item for item in widget.graph_widget.edge_items if item.data(2) == "@scope:/do:exit"
    )
    exit_marker = widget.graph_widget.virtual_node_items["@scope:/do:exit"]
    expected_exit = workflow_custom_port_anchor(
        widget.graph_widget._item_path(exit_marker),
        exit_marker.sceneBoundingRect(),
        0.8,
        0.2,
    )
    assert expected_exit is not None
    assert exit_edge.data(5) == expected_exit.point

    second = deepcopy(first)
    _replace_snapshot_run_id(second, "run-01", "run-02")
    second_scopes = second["execution_scopes"]
    assert isinstance(second_scopes, list)
    second_scopes[0]["layout_pin"] = {"state": "pinned", "layout_revision": 5}
    assert widget.set_snapshot("workflow-root", second)
    second_identity = ExecutionLayoutRequestIdentity(ROOT_DEFINITION_ID, 1, "run-02", "pinned", 5)
    assert widget.layout_request_identity == second_identity
    assert widget.graph_widget.node_items["/do/0/work"].pos() != QPointF(765.0, -345.0)
    assert widget.set_execution_layout(
        second_identity,
        5,
        {
            "schema_version": 2,
            "scopes": {"/do": {"/do/0/work": {"x": -100, "y": 260, "shape": "ellipse"}}},
            "custom_ports_by_scope": {},
            "edge_endpoint_overrides_by_scope": {
                "/do": {entry_edge_key: {"target": "standard:west"}}
            },
        },
    )
    assert widget.graph_widget.node_items["/do/0/work"].pos() == QPointF(-100.0, 260.0)
    second_edge = next(
        item for item in widget.graph_widget.edge_items if item.data(1) == "@scope:/do:entry"
    )
    second_node = widget.graph_widget.node_items["/do/0/work"]
    expected_second_target = workflow_standard_port_anchor(
        second_node.shape(), second_node.sceneBoundingRect(), "ellipse", "standard:west"
    )
    assert expected_second_target is not None
    assert second_edge.data(5) == expected_second_target.point

    widget.deleteLater()
    app.processEvents()


def test_execution_widget_does_not_apply_layout_without_exact_root_identity() -> None:
    app = QApplication.instance() or QApplication([])
    payload = _snapshot_payload()
    payload["root_definition_id"] = None
    payload["root_definition_revision"] = None
    widget = WorkflowExecutionV2Widget()
    assert widget.set_snapshot("workflow-root", payload)
    assert widget.layout_request_identity is None
    automatic_position = widget.graph_widget.node_items["/do/0/work"].pos()

    assert widget.set_execution_layout(
        ExecutionLayoutRequestIdentity(ROOT_DEFINITION_ID, 1, "run-01", "legacy_latest"),
        4,
        {"schema_version": 1, "scopes": {"/do": {"/do/0/work": {"x": 9000, "y": 8000}}}},
    )

    assert widget.graph_widget.node_items["/do/0/work"].pos() == automatic_position
    widget.deleteLater()
    app.processEvents()


def test_execution_layout_pin_states_distinguish_zero_legacy_and_unavailable() -> None:
    app = QApplication.instance() or QApplication([])
    pinned_payload = _snapshot_payload()
    pinned_scopes = pinned_payload["execution_scopes"]
    assert isinstance(pinned_scopes, list)
    pinned_scopes[0]["layout_pin"] = {"state": "pinned", "layout_revision": 0}
    widget = WorkflowExecutionV2Widget()
    assert widget.set_snapshot("workflow-root", pinned_payload)
    pinned_identity = ExecutionLayoutRequestIdentity(ROOT_DEFINITION_ID, 1, "run-01", "pinned", 0)
    assert widget.layout_request_identity == pinned_identity
    assert not widget.set_execution_layout(
        pinned_identity,
        1,
        {"schema_version": 1, "scopes": {}},
    )
    assert widget.set_execution_layout(
        pinned_identity,
        0,
        {"schema_version": 1, "scopes": {}},
    )

    unavailable_payload = _snapshot_payload()
    unavailable_scopes = unavailable_payload["execution_scopes"]
    assert isinstance(unavailable_scopes, list)
    unavailable_scopes[0]["layout_pin"] = {"state": "unavailable"}
    assert widget.set_snapshot("workflow-root", unavailable_payload)
    unavailable_identity = ExecutionLayoutRequestIdentity(
        ROOT_DEFINITION_ID, 1, "run-01", "unavailable"
    )
    assert widget.layout_request_identity == unavailable_identity
    widget.set_execution_layout_unavailable(unavailable_identity)
    assert widget.graph_widget.graph_status_label.text() == tr(
        "Layout revision was unavailable when this execution started; automatic layout is shown."
    )

    legacy_payload = _snapshot_payload()
    assert widget.set_snapshot("workflow-root", legacy_payload)
    assert widget.layout_request_identity == ExecutionLayoutRequestIdentity(
        ROOT_DEFINITION_ID, 1, "run-01", "legacy_latest"
    )

    widget.deleteLater()
    app.processEvents()


def test_execution_widget_defaults_to_latest_attempt_in_wire_order() -> None:
    app = QApplication.instance() or QApplication([])
    payload = _snapshot_payload()
    attempts = payload["attempts"]
    assert isinstance(attempts, list)
    latest = {
        "attempt_id": "attempt-root-latest",
        "identity": _identity(
            execution_id="run-01",
            workflow_id="workflow-root",
            definition_id=ROOT_DEFINITION_ID,
        ),
        "state": "open",
        "created_at": "2026-12-01T00:00:02.000Z",
        "last_sequence": 1,
        "event_count": 1,
    }
    payload["attempts"] = [latest, attempts[1], attempts[0]]
    record_counts = payload["record_counts"]
    assert isinstance(record_counts, dict)
    record_counts["attempts"] = {"total": 3, "returned": 3, "truncated": False}
    summary = payload["journal_summary"]
    assert isinstance(summary, dict)
    summary["observed_attempt_count"] = 3
    summary["accepted_attempt_count"] = 3
    widget = WorkflowExecutionV2Widget()

    assert widget.set_snapshot("workflow-root", payload)
    assert widget.attempt_selector.currentData() == "attempt-root-latest"

    widget.deleteLater()
    app.processEvents()
