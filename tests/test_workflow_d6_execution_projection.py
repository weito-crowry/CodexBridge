from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

from codex_bridge.workflows import d6_execution_projection
from codex_bridge.workflows.d6_execution_evidence import (
    D6ExecutionEvidenceV1,
    D6ExecutionIdentityV1,
    D6NodeExecutionIdentityV1,
    D6NodeObservationAttemptV1,
    D6NodeObservationEventV1,
    D6NodeObservationJournalEvidenceV1,
    D6NodeObservationJournalSummaryV1,
)
from codex_bridge.workflows.d6_execution_projection import (
    MAX_EVENT_RESPONSE_BYTES,
    MAX_TASK_RESPONSE_BYTES,
    project_d6_events_v2,
    project_d6_tasks_v2,
)


def _identity() -> D6ExecutionIdentityV1:
    return D6ExecutionIdentityV1(
        root_run_id="run-root",
        workflow_id="workflow-root",
        execution_id="run-root",
        definition_id="definition-root",
        definition_revision=3,
    )


def _evidence(*, barrier: int | None = None) -> D6ExecutionEvidenceV1:
    identity = _identity()
    node_identity = D6NodeExecutionIdentityV1(
        root_run_id=identity.root_run_id,
        execution_id=identity.execution_id,
        workflow_id=identity.workflow_id,
        definition_id=identity.definition_id,
        definition_revision=identity.definition_revision,
        node_pointer="/do/0/step",
        iteration_vector=(2,),
    )
    attempt = D6NodeObservationAttemptV1(
        attempt_id="00000000-0000-4000-8000-000000000001",
        identity=identity,
        created_at="2026-12-09T00:00:00+00:00",
        state="observed_returned",
        last_sequence=4,
        event_count=4,
    )
    attempt_id = attempt.attempt_id
    events = (
        D6NodeObservationEventV1(
            event_id=1,
            attempt_id=attempt_id,
            sequence=1,
            kind="attempt_started",
            observed_at="2026-12-09T00:00:00+00:00",
            node_identity=None,
            task_ordinal=None,
            operation=None,
            failure_phase=None,
            branch_class=None,
            case_index=None,
            target_node_pointer=None,
            loop_mode=None,
            control_kind=None,
            target_loop_pointer=None,
            termination=None,
            propagated=None,
        ),
        D6NodeObservationEventV1(
            event_id=2,
            attempt_id=attempt_id,
            sequence=2,
            kind="task_started",
            observed_at="2026-12-09T00:00:01+00:00",
            node_identity=node_identity,
            task_ordinal=4,
            operation="set",
            failure_phase=None,
            branch_class=None,
            case_index=None,
            target_node_pointer=None,
            loop_mode=None,
            control_kind=None,
            target_loop_pointer=None,
            termination=None,
            propagated=None,
        ),
        D6NodeObservationEventV1(
            event_id=3,
            attempt_id=attempt_id,
            sequence=3,
            kind="task_completed",
            observed_at="2026-12-09T00:00:02+00:00",
            node_identity=node_identity,
            task_ordinal=4,
            operation="set",
            failure_phase=None,
            branch_class=None,
            case_index=None,
            target_node_pointer=None,
            loop_mode=None,
            control_kind=None,
            target_loop_pointer=None,
            termination=None,
            propagated=None,
        ),
        D6NodeObservationEventV1(
            event_id=4,
            attempt_id=attempt_id,
            sequence=4,
            kind="attempt_returned",
            observed_at="2026-12-09T00:00:03+00:00",
            node_identity=None,
            task_ordinal=None,
            operation=None,
            failure_phase=None,
            branch_class=None,
            case_index=None,
            target_node_pointer=None,
            loop_mode=None,
            control_kind=None,
            target_loop_pointer=None,
            termination=None,
            propagated=None,
        ),
    )
    summary = D6NodeObservationJournalSummaryV1(
        schema_version=2,
        coverage="partial",
        reason_codes=("unverified_scope",) if barrier is not None else (),
        observed_attempt_count=2 if barrier is not None else 1,
        accepted_attempt_count=1,
        excluded_attempt_count=1 if barrier is not None else 0,
        observed_event_count=5 if barrier is not None else 4,
        accepted_event_count=4,
        excluded_event_count=1 if barrier is not None else 0,
        open_attempt_count=0,
        latest_event_id=5 if barrier is not None else 4,
        retry_from_event_id=barrier,
    )
    journal = D6NodeObservationJournalEvidenceV1(
        summary=summary,
        attempts=(attempt,),
        events=events,
    )
    return D6ExecutionEvidenceV1(
        root=identity,
        native_root_status="SUCCESS",
        children=(),
        agent_invocations=(),
        coverage="partial",
        coverage_reason="node_lifecycle_not_projected",
        node_observations=journal,
    )


def test_d6_tasks_v2_projects_occurrences_without_claiming_authoritative_node_state() -> None:
    schema1 = {
        "schema_version": 1,
        "workflow_id": "workflow-root",
        "run_id": "run-root",
        "workflow_status": "succeeded",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "nodes": [
            {
                "node_id": "/do/0/step",
                "operation": "set",
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
        ],
        "edges": [],
        "counts": {"nodes": 1, "edges": 0, "executions": 0},
        "truncated": False,
        "latest_event_id": 0,
    }
    manifest = SimpleNamespace(
        run_id="run-root",
        workflow_id="workflow-root",
        definition_id="definition-root",
        definition_revision=3,
    )

    result = project_d6_tasks_v2(schema1, manifest=manifest, evidence=_evidence())

    assert result["schema_version"] == 2
    assert result["execution_coverage_reason"] == "workflow_not_confirmed"
    assert result["nodes"][0]["state"] == "unknown"
    assert result["nodes"][0]["completion_observed"] is False
    assert result["node_executions"] == [
        {
            "root_run_id": "run-root",
            "execution_id": "run-root",
            "workflow_id": "workflow-root",
            "definition_id": "definition-root",
            "definition_revision": 3,
            "node_pointer": "/do/0/step",
            "iteration_vector": [2],
            "attempt_id": "00000000-0000-4000-8000-000000000001",
            "task_ordinal": 4,
            "observed_started": True,
            "observed_completed": True,
            "observed_failed": False,
            "observed_controlled": False,
            "observed_state": "observed_completed",
            "started_event_id": 2,
            "started_at": "2026-12-09T00:00:01+00:00",
            "terminal_event_id": 3,
            "terminal_observed_at": "2026-12-09T00:00:02+00:00",
            "operation": "set",
        }
    ]
    assert result["record_counts"]["node_executions"] == {
        "total": 1,
        "returned": 1,
        "truncated": False,
    }
    assert "prompt" not in str(result).casefold()


def test_d6_events_v2_stops_at_unverified_scope_barrier_and_requests_retry() -> None:
    base = {"workflow_id": "workflow-root", "run_id": "run-root"}
    evidence = _evidence(barrier=5)

    page = project_d6_events_v2(base, evidence, after_id=0, limit=10)
    reset = project_d6_events_v2(base, evidence, after_id=5, limit=10)

    assert [item["event_id"] for item in page["events"]] == [1, 2, 3, 4]
    assert page["next_after_id"] == 4
    assert page["latest_event_id"] == 5
    assert page["has_more"] is False
    assert page["retry_pending"] is True
    assert page["retry_from_event_id"] == 5
    assert page["events"][0]["scope"]["execution_id"] == "run-root"
    assert reset["events"] == []
    assert reset["next_after_id"] == 5
    assert reset["reset_required"] is True
    assert reset["retry_after_id"] == 4

    first_page = project_d6_events_v2(base, evidence, after_id=0, limit=2)
    assert first_page["has_more"] is True
    assert first_page["retry_pending"] is False

    journal = evidence.node_observations
    assert journal is not None
    child_identity = D6ExecutionIdentityV1(
        root_run_id="run-root",
        workflow_id="workflow-child",
        execution_id="child-execution",
        definition_id="definition-child",
        definition_revision=1,
    )
    child_attempt = D6NodeObservationAttemptV1(
        attempt_id="00000000-0000-4000-8000-000000000002",
        identity=child_identity,
        created_at="2026-12-09T00:00:04+00:00",
        state="open",
        last_sequence=1,
        event_count=1,
    )
    newly_verified_event = replace(
        journal.events[-1],
        event_id=5,
        attempt_id=child_attempt.attempt_id,
        sequence=1,
        kind="attempt_started",
        observed_at="2026-12-09T00:00:04+00:00",
        node_identity=None,
        task_ordinal=None,
    )
    revalidated = replace(
        evidence,
        node_observations=replace(
            journal,
            summary=replace(
                journal.summary,
                reason_codes=(),
                observed_attempt_count=2,
                accepted_attempt_count=2,
                excluded_attempt_count=0,
                observed_event_count=5,
                accepted_event_count=5,
                excluded_event_count=0,
                open_attempt_count=1,
                latest_event_id=5,
                retry_from_event_id=None,
            ),
            attempts=(*journal.attempts, child_attempt),
            events=(*journal.events, newly_verified_event),
        ),
    )
    resumed_page = project_d6_events_v2(base, revalidated, after_id=4, limit=10)
    assert [item["event_id"] for item in resumed_page["events"]] == [5]
    assert resumed_page["events"][0]["scope"]["execution_id"] == "child-execution"
    assert resumed_page["next_after_id"] == 5
    assert resumed_page["retry_pending"] is False


def test_d6_events_v2_byte_cap_clears_barrier_retry_pending(monkeypatch) -> None:
    monkeypatch.setattr(d6_execution_projection, "MAX_EVENT_RESPONSE_BYTES", 1)

    page = project_d6_events_v2(
        {"workflow_id": "workflow-root", "run_id": "run-root"},
        _evidence(barrier=5),
        after_id=0,
        limit=10,
    )

    assert page["events"] == []
    assert page["truncated"] is True
    assert page["has_more"] is True
    assert page["retry_pending"] is False


def test_d6_tasks_v2_snapshot_version_is_stable_and_tracks_evidence_changes() -> None:
    from codex_bridge.workflows.task_projection import _attach_snapshot_version

    schema1 = {
        "schema_version": 1,
        "workflow_id": "workflow-root",
        "run_id": "run-root",
        "workflow_status": "running",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "nodes": [],
        "edges": [],
        "counts": {"nodes": 0, "edges": 0, "executions": 0},
        "truncated": False,
        "latest_event_id": 0,
    }
    manifest = SimpleNamespace(
        run_id="run-root",
        workflow_id="workflow-root",
        definition_id="definition-root",
        definition_revision=3,
    )
    snapshot = SimpleNamespace(status="running", worker_state="running")
    evidence = _evidence()

    def version(current_evidence: D6ExecutionEvidenceV1) -> str:
        projection = project_d6_tasks_v2(
            schema1,
            manifest=manifest,
            evidence=current_evidence,
        )
        return _attach_snapshot_version(projection, snapshot, None, ())["snapshot_version"]

    assert version(evidence) == version(evidence)
    assert version(evidence) != version(replace(evidence, native_root_status="RUNNING"))


def test_d6_tasks_v2_fits_payload_and_keeps_graph_edges_dangling_free() -> None:
    schema1 = {
        "schema_version": 1,
        "workflow_id": "workflow-root",
        "run_id": "run-root",
        "workflow_status": "succeeded",
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "nodes": [
            {
                "node_id": f"/do/{index}/" + ("x" * 1_200),
                "operation": "set",
                "state": "unknown",
                "completion_observed": False,
                "executions": [],
            }
            for index in range(256)
        ],
        "edges": [],
        "counts": {"nodes": 256, "edges": 0, "executions": 0},
        "truncated": False,
        "latest_event_id": 0,
    }
    manifest = SimpleNamespace(
        run_id="run-root",
        workflow_id="workflow-root",
        definition_id="definition-root",
        definition_revision=3,
    )

    result = project_d6_tasks_v2(schema1, manifest=manifest, evidence=_evidence())

    assert (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        <= MAX_TASK_RESPONSE_BYTES
    )
    assert result["truncated"] is True
    node_ids = {item["node_id"] for item in result["nodes"]}
    assert all(
        edge["source"] in node_ids or edge["source"].startswith("@scope:")
        for edge in result["edges"]
    )
    assert all(
        edge["target"] in node_ids or edge["target"].startswith("@scope:")
        for edge in result["edges"]
    )


def test_d6_events_v2_fits_byte_cap_and_keeps_a_resumable_cursor() -> None:
    evidence = _evidence()
    journal = evidence.node_observations
    assert journal is not None
    attempt = journal.attempts[0]
    marker = journal.events[0]
    task_event = journal.events[1]
    assert task_event.node_identity is not None
    long_node = replace(
        task_event.node_identity,
        node_pointer="/" + ("p" * 1_700),
    )
    events = [marker]
    events.extend(
        replace(
            task_event,
            event_id=index + 2,
            sequence=index + 2,
            observed_at=f"2026-12-09T00:00:{index % 60:02d}+00:00",
            node_identity=long_node,
            task_ordinal=index + 1,
        )
        for index in range(100)
    )
    open_attempt = replace(attempt, state="open", last_sequence=101, event_count=101)
    summary = replace(
        journal.summary,
        reason_codes=("marker_missing",),
        observed_event_count=101,
        accepted_event_count=101,
        latest_event_id=101,
        open_attempt_count=1,
    )
    capped_evidence = replace(
        evidence,
        node_observations=replace(
            journal,
            summary=summary,
            attempts=(open_attempt,),
            events=tuple(events),
        ),
    )

    page = project_d6_events_v2(
        {"workflow_id": "workflow-root", "run_id": "run-root"},
        capped_evidence,
        after_id=0,
        limit=100,
    )

    encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= MAX_EVENT_RESPONSE_BYTES
    assert page["truncated"] is True
    assert page["events"]
    assert page["next_after_id"] == page["events"][-1]["event_id"]
    assert page["has_more"] is True
