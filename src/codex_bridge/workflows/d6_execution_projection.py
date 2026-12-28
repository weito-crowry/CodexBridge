"""Allowlisted v2 public projections for verified D6 execution evidence."""

from __future__ import annotations

import json
import re
from typing import Any

from .d6_execution_evidence import (
    D6ExecutionEvidenceV1,
    D6ExecutionIdentityV1,
    D6NodeObservationEventV1,
)

MAX_TASK_RESPONSE_BYTES = 256 * 1024
_TASK_SNAPSHOT_VERSION_RESERVE = 96
MAX_EVENT_RESPONSE_BYTES = 128 * 1024
MAX_STATIC_NODES = 256
MAX_STATIC_EDGES = 1024
MAX_NODE_EXECUTIONS = 512
MAX_SCOPES = 256
MAX_ATTEMPTS = 256
MAX_AGENT_INVOCATIONS = 256
MAX_CHECKPOINT_OPERATIONS = 256
_AGENT_HANDLE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,99}\Z", re.ASCII)
_AGENT_STATES = frozenset(
    {
        "in_progress",
        "needs_approval",
        "needs_input",
        "completed",
        "failed",
        "interrupted",
        "timed_out",
        "unknown",
    }
)

_SAFE_REASONS = frozenset(
    {
        "workflow_not_confirmed",
        "run_integrity_invalid",
        "strict_execution_uncertain",
        "strict_execution_failed",
        "strict_execution_invalid",
        "native_tree_not_started",
        "node_lifecycle_not_projected",
        "journal_missing",
        "unsupported_schema",
        "journal_unsafe",
        "journal_busy",
        "journal_oversized",
        "journal_corrupt",
        "schema_invalid",
        "root_binding_mismatch",
        "scope_unavailable",
        "unverified_scope",
        "invalid_attempt",
        "orphan_event",
        "marker_missing",
        "schema1_loop_coverage_missing",
        "graph_invalid",
        "truncated",
        "evidence_unavailable",
    }
)
_EVENT_KINDS = frozenset(
    {
        "attempt_started",
        "attempt_returned",
        "attempt_raised",
        "task_started",
        "task_completed",
        "task_failed",
        "task_controlled",
        "iteration_started",
        "iteration_completed",
        "iteration_controlled",
        "loop_terminated",
        "branch_selected",
    }
)
_OPERATIONS = frozenset({"call", "do", "for", "set", "switch"})
_FAILURE_PHASES = frozenset(
    {"input", "preparation", "operation", "nested", "frame", "output", "export"}
)
_BRANCH_CLASSES = frozenset({"exit", "continue", "jump"})
_LOOP_MODES = frozenset({"for", "while", "repeat-until"})
_CONTROL_KINDS = frozenset({"break", "continue"})
_TERMINATIONS = frozenset({"exhausted", "break", "condition", "limit", "control_propagated"})


def project_d6_tasks_v2(
    schema1: dict[str, Any],
    *,
    manifest: Any,
    evidence: D6ExecutionEvidenceV1 | None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add bounded, value-only execution evidence to the existing static graph."""
    result = dict(schema1)
    result["schema_version"] = 2
    result.pop("snapshot_version", None)
    result["root_definition_id"] = manifest.definition_id
    result["root_definition_revision"] = manifest.definition_revision
    if diagnostics is not None:
        result.update(
            {
                "diagnostic_coverage": diagnostics["coverage"],
                "diagnostic_coverage_reason": diagnostics["coverage_reason"],
                "diagnostics": list(diagnostics["diagnostics"]),
                "diagnostics_truncated": diagnostics["truncated"],
            }
        )

    root_identity = D6ExecutionIdentityV1(
        root_run_id=manifest.run_id,
        workflow_id=manifest.workflow_id,
        execution_id=manifest.run_id,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
    )
    scopes = [_scope_json(root_identity, kind="root", state=None, created_at=None)]
    attempts: list[dict[str, Any]] = []
    node_executions: list[dict[str, Any]] = []
    agent_invocations: list[dict[str, Any]] = []
    checkpoint_operations: list[dict[str, Any]] = []
    journal_evidence = None if evidence is None else evidence.node_observations

    if evidence is not None:
        scopes[0]["native_status"] = _safe_value(
            evidence.native_root_status,
            {"PENDING", "ENQUEUED", "RUNNING", "SUCCESS", "ERROR", "CANCELLED"},
        )
        for child in sorted(
            evidence.children,
            key=lambda item: (item.created_at, item.identity.execution_id),
            reverse=True,
        ):
            scope = _scope_json(
                child.identity,
                kind="child",
                state=child.state,
                created_at=child.created_at,
            )
            scope["receipt_created_at"] = child.receipt_created_at
            scope["parent"] = {
                "execution_id": child.parent.parent_execution_id,
                "workflow_id": child.parent.parent_workflow_id,
                "definition_id": child.parent.parent_definition_id,
                "definition_revision": child.parent.parent_definition_revision,
                "node_pointer": child.parent.node_pointer,
                "iteration_vector": list(child.parent.iteration_vector),
                "invocation_sha256": child.parent.invocation_sha256,
            }
            scopes.append(scope)

        if journal_evidence is not None:
            attempts = _attempts_json(journal_evidence.attempts)
            node_executions = _node_executions_json(
                journal_evidence.events,
                journal_evidence.attempts,
            )
        agent_invocations = [
            _agent_json(item)
            for item in sorted(
                evidence.agent_invocations,
                key=lambda item: (item.created_ms, item.invocation_id),
                reverse=True,
            )
        ]
        scope_created_at = {
            item.identity.execution_id: item.created_at for item in evidence.children
        }
        scope_created_at[evidence.root.execution_id] = ""
        checkpoint_operations = [
            _checkpoint_json(item)
            for item in sorted(
                evidence.checkpoint_operations,
                key=lambda item: (
                    scope_created_at.get(item.node_identity.execution_id, ""),
                    item.function_id,
                    item.node_identity.node_pointer,
                    item.node_identity.iteration_vector,
                ),
                reverse=True,
            )
        ]

    totals = {
        "execution_scopes": len(scopes),
        "attempts": len(attempts),
        "node_executions": len(node_executions),
        "agent_invocations": len(agent_invocations),
        "checkpoint_operations": len(checkpoint_operations),
        "nodes": int(schema1.get("counts", {}).get("nodes", len(schema1.get("nodes", ())))),
        "edges": int(schema1.get("counts", {}).get("edges", len(schema1.get("edges", ())))),
    }
    result.update(
        {
            "execution_scopes": scopes,
            "attempts": attempts,
            "node_executions": node_executions,
            "agent_invocations": agent_invocations,
            "checkpoint_operations": checkpoint_operations,
            "checkpoint_summary": _checkpoint_summary_json(
                None if evidence is None else evidence.checkpoint_summary
            ),
            "journal_summary": _journal_summary_json(journal_evidence),
            "execution_coverage": "unavailable" if evidence is None else evidence.coverage,
            "execution_coverage_reason": (
                "evidence_unavailable"
                if evidence is None
                else (
                    "journal_missing"
                    if journal_evidence is None
                    else _summary_reason(journal_evidence.summary.reason_codes)
                )
            ),
            "record_counts": {},
            "truncated": bool(schema1.get("truncated"))
            or len(scopes) > MAX_SCOPES
            or len(attempts) > MAX_ATTEMPTS
            or len(node_executions) > MAX_NODE_EXECUTIONS
            or len(agent_invocations) > MAX_AGENT_INVOCATIONS
            or len(checkpoint_operations) > MAX_CHECKPOINT_OPERATIONS,
        }
    )
    if journal_evidence is not None:
        latest = journal_evidence.summary.latest_event_id
        result["latest_event_id"] = 0 if latest is None else latest
    if result.get("diagnostics_truncated") is True:
        result["diagnostic_coverage"] = "partial"
        result["diagnostic_coverage_reason"] = "truncated"
        result["truncated"] = True
        result["coverage"] = "partial"
        result["coverage_reason"] = "truncated"
        result["execution_coverage"] = "partial"
        result["execution_coverage_reason"] = "truncated"
    result["execution_scopes"] = scopes[:MAX_SCOPES]
    result["attempts"] = attempts[:MAX_ATTEMPTS]
    result["node_executions"] = node_executions[:MAX_NODE_EXECUTIONS]
    result["agent_invocations"] = agent_invocations[:MAX_AGENT_INVOCATIONS]
    result["checkpoint_operations"] = checkpoint_operations[:MAX_CHECKPOINT_OPERATIONS]
    _set_record_counts(result, totals)
    _fit_tasks(result, totals)
    return result


def unavailable_d6_tasks_v2(
    base: dict[str, Any], reason: str, *, manifest: Any | None = None
) -> dict[str, Any]:
    result = dict(base)
    result.update(
        {
            "schema_version": 2,
            "coverage": "unavailable",
            "coverage_reason": _reason(reason),
            "execution_coverage": "unavailable",
            "execution_coverage_reason": _reason(reason),
            "execution_scopes": [],
            "attempts": [],
            "node_executions": [],
            "agent_invocations": [],
            "checkpoint_operations": [],
            "checkpoint_summary": None,
            "journal_summary": _empty_journal_summary(reason),
            "record_counts": {},
            "truncated": False,
        }
    )
    result.pop("snapshot_version", None)
    if manifest is not None:
        result["root_definition_id"] = manifest.definition_id
        result["root_definition_revision"] = manifest.definition_revision
    result["record_counts"] = {
        name: {"total": 0, "returned": 0, "truncated": False}
        for name in (
            "execution_scopes",
            "attempts",
            "node_executions",
            "agent_invocations",
            "checkpoint_operations",
        )
    }
    return result


def project_d6_events_v2(
    base: dict[str, Any],
    evidence: D6ExecutionEvidenceV1 | None,
    *,
    after_id: int,
    limit: int,
) -> dict[str, Any]:
    result = dict(base)
    result["schema_version"] = 2
    result["events"] = []
    result["next_after_id"] = after_id
    result["latest_event_id"] = 0
    result["has_more"] = False
    result["truncated"] = False
    result["retry_pending"] = False
    result["reset_required"] = False
    result["retry_after_id"] = None

    journal = None if evidence is None else evidence.node_observations
    summary = None if journal is None else journal.summary
    result["journal_summary"] = _journal_summary_json(journal)
    result["coverage"] = "unavailable" if summary is None else summary.coverage
    result["coverage_reason"] = (
        "evidence_unavailable" if summary is None else _summary_reason(summary.reason_codes)
    )
    latest_event_id = (
        0 if summary is None or summary.latest_event_id is None else summary.latest_event_id
    )
    result["latest_event_id"] = latest_event_id
    barrier = None if summary is None else summary.retry_from_event_id
    if summary is not None and "unverified_scope" in summary.reason_codes:
        result["retry_from_event_id"] = barrier

    attempts_by_id = {} if journal is None else {item.attempt_id: item for item in journal.attempts}
    accepted_events = () if journal is None else journal.events
    if barrier is not None and after_id >= barrier:
        result["reset_required"] = True
        result["retry_pending"] = True
        result["retry_after_id"] = barrier - 1
        return _fit_events(result, after_id)

    candidates = [
        item
        for item in accepted_events
        if item.event_id > after_id and (barrier is None or item.event_id < barrier)
    ]
    page = candidates[:limit]
    result["events"] = [_event_json(item, attempts_by_id.get(item.attempt_id)) for item in page]
    if page:
        result["next_after_id"] = page[-1].event_id
    result["has_more"] = any(item.event_id > result["next_after_id"] for item in candidates)
    result["retry_pending"] = (
        barrier is not None and result["next_after_id"] < barrier and not result["has_more"]
    )
    return _fit_events(result, after_id)


def unavailable_d6_events_v2(base: dict[str, Any], reason: str, *, after_id: int) -> dict[str, Any]:
    result = dict(base)
    result.update(
        {
            "schema_version": 2,
            "events": [],
            "next_after_id": after_id,
            "latest_event_id": 0,
            "has_more": False,
            "truncated": False,
            "coverage": "unavailable",
            "coverage_reason": _reason(reason),
            "journal_summary": _empty_journal_summary(reason),
            "retry_pending": False,
            "reset_required": False,
            "retry_after_id": None,
        }
    )
    return result


def _identity_json(identity: D6ExecutionIdentityV1) -> dict[str, Any]:
    return {
        "root_run_id": identity.root_run_id,
        "workflow_id": identity.workflow_id,
        "execution_id": identity.execution_id,
        "definition_id": identity.definition_id,
        "definition_revision": identity.definition_revision,
    }


def _scope_json(
    identity: D6ExecutionIdentityV1,
    *,
    kind: str,
    state: str | None,
    created_at: str | None,
) -> dict[str, Any]:
    scope = {
        **_identity_json(identity),
        "kind": kind,
        "state": _safe_value(
            state,
            {"prepared", "active", "failed", "awaiting_receipt", "receipt_verified"},
        ),
    }
    if created_at is not None:
        scope["created_at"] = created_at
    return scope


def _attempts_json(attempts: tuple[Any, ...]) -> list[dict[str, Any]]:
    ordered = sorted(attempts, key=lambda item: (item.created_at, item.attempt_id), reverse=True)
    return [
        {
            "attempt_id": item.attempt_id,
            "identity": _identity_json(item.identity),
            "state": _safe_value(item.state, {"observed_returned", "observed_raised", "open"}),
            "created_at": item.created_at,
            "last_sequence": item.last_sequence,
            "event_count": item.event_count,
        }
        for item in ordered
    ]


def _node_executions_json(
    events: tuple[Any, ...], attempts: tuple[Any, ...]
) -> list[dict[str, Any]]:
    order = {item["attempt_id"]: index for index, item in enumerate(_attempts_json(attempts))}
    groups: dict[
        tuple[str, str, str, str, int, str, tuple[int, ...], int],
        list[D6NodeObservationEventV1],
    ] = {}
    for event in events:
        if event.kind not in {"task_started", "task_completed", "task_failed", "task_controlled"}:
            continue
        identity = event.node_identity
        if identity is None or event.task_ordinal is None:
            continue
        key = (
            event.attempt_id,
            identity.execution_id,
            identity.workflow_id,
            identity.definition_id,
            identity.definition_revision,
            identity.node_pointer,
            identity.iteration_vector,
            event.task_ordinal,
        )
        groups.setdefault(key, []).append(event)

    result: list[dict[str, Any]] = []
    for key, rows in groups.items():
        (
            attempt_id,
            execution_id,
            workflow_id,
            definition_id,
            revision,
            pointer,
            vector,
            ordinal,
        ) = key
        rows.sort(key=lambda item: item.event_id)
        started = next((item for item in rows if item.kind == "task_started"), None)
        if started is None:
            continue
        started_identity = started.node_identity
        if started_identity is None:
            continue
        terminal = next(
            (
                item
                for item in rows
                if item.kind in {"task_completed", "task_failed", "task_controlled"}
            ),
            None,
        )
        state = "observed_started"
        if terminal is not None:
            state = {
                "task_completed": "observed_completed",
                "task_failed": "observed_failed",
                "task_controlled": "observed_controlled",
            }[terminal.kind]
        occurrence: dict[str, Any] = {
            "root_run_id": started_identity.root_run_id,
            "execution_id": execution_id,
            "workflow_id": workflow_id,
            "definition_id": definition_id,
            "definition_revision": revision,
            "node_pointer": pointer,
            "iteration_vector": list(vector),
            "attempt_id": attempt_id,
            "task_ordinal": ordinal,
            "observed_started": True,
            "observed_completed": state == "observed_completed",
            "observed_failed": state == "observed_failed",
            "observed_controlled": state == "observed_controlled",
            "observed_state": state,
            "started_event_id": started.event_id,
            "started_at": started.observed_at,
        }
        if terminal is not None:
            occurrence["terminal_event_id"] = terminal.event_id
            occurrence["terminal_observed_at"] = terminal.observed_at
            if terminal.failure_phase in _FAILURE_PHASES:
                occurrence["failure_phase"] = terminal.failure_phase
            if terminal.control_kind in _CONTROL_KINDS:
                occurrence["control_kind"] = terminal.control_kind
            if terminal.target_loop_pointer is not None:
                occurrence["target_loop_pointer"] = terminal.target_loop_pointer
            if type(terminal.propagated) is bool:
                occurrence["propagated"] = terminal.propagated
        operation = next((item.operation for item in rows if item.operation in _OPERATIONS), None)
        if operation is not None:
            occurrence["operation"] = operation
        result.append(occurrence)
    result.sort(
        key=lambda item: (
            order.get(item["attempt_id"], len(order)),
            -item["started_event_id"],
            item["execution_id"],
            item["node_pointer"],
            item["iteration_vector"],
        )
    )
    return result


def _agent_json(item: Any) -> dict[str, Any]:
    identity = item.node_identity
    thread_id = _safe_agent_handle_id(item.agent_thread_id)
    turn_id = _safe_agent_handle_id(item.agent_turn_id)
    if thread_id is None or turn_id is None:
        thread_id = None
        turn_id = None
    return {
        "root_run_id": identity.root_run_id,
        "execution_id": identity.execution_id,
        "workflow_id": identity.workflow_id,
        "definition_id": identity.definition_id,
        "definition_revision": identity.definition_revision,
        "node_pointer": identity.node_pointer,
        "iteration_vector": list(identity.iteration_vector),
        "invocation_id": item.invocation_id,
        "operation": _safe_value(item.operation, {"invoke", "interrupt", "observe", "wait"}),
        "dispatch_state": _safe_value(
            item.dispatch_state,
            {"NONE", "PREPARED", "ACCEPTED", "MAYBE_SENT", "REJECTED"},
        ),
        "result_status": _safe_value(
            item.result_status,
            {
                "ACCEPTED",
                "RUNNING",
                "SUCCEEDED",
                "FAILED",
                "TIMED_OUT",
                "UNKNOWN",
                "BLOCKED",
                "INTERRUPTED",
            },
        ),
        "created_ms": item.created_ms if type(item.created_ms) is int else None,
        "agent_thread_id": thread_id,
        "agent_turn_id": turn_id,
        "agent_state": (
            _safe_value(item.agent_state, _AGENT_STATES) or "unknown"
            if thread_id is not None and turn_id is not None
            else "unknown"
        ),
    }


def _checkpoint_json(item: Any) -> dict[str, Any]:
    identity = item.node_identity
    return {
        "root_run_id": identity.root_run_id,
        "execution_id": identity.execution_id,
        "workflow_id": identity.workflow_id,
        "definition_id": identity.definition_id,
        "definition_revision": identity.definition_revision,
        "node_pointer": identity.node_pointer,
        "iteration_vector": list(identity.iteration_vector),
        "source": "dbos_checkpoint",
        "operation_kind": _safe_value(
            item.operation_kind,
            {
                "pure_action",
                "git_observe",
                "git_fetch",
                "git_branch_inspect",
                "git_branch_create",
                "git_branch_switch",
                "git_worktree_prepare",
                "command_execute",
            },
        ),
        "phase": _safe_value(item.phase, {"action", "observe", "prepare", "apply"}),
        "state": "checkpoint_completed",
        "function_id": item.function_id if type(item.function_id) is int else None,
        "operation": item.operation if item.operation in _OPERATIONS else None,
        "operation_ok": item.operation_ok if type(item.operation_ok) is bool else None,
    }


def _checkpoint_summary_json(summary: Any | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "checkpoint_count": summary.checkpoint_count,
        "completed_count": summary.completed_count,
        "invalid_count": summary.invalid_count,
        "opaque_count": summary.opaque_count,
        "unsupported_count": summary.unsupported_count,
        "duplicate_count": summary.duplicate_count,
        "oversized_count": summary.oversized_count,
        "truncated_count": summary.truncated_count,
        "available": summary.available if type(summary.available) is bool else False,
    }


def _event_json(event: D6NodeObservationEventV1, attempt: Any | None) -> dict[str, Any]:
    identity = None if attempt is None else attempt.identity
    result: dict[str, Any] = {
        "event_id": event.event_id,
        "attempt_id": event.attempt_id,
        "sequence": event.sequence,
        "kind": event.kind if event.kind in _EVENT_KINDS else "unknown",
        "observed_at": event.observed_at,
        "source": "node_observation",
        "scope": None if identity is None else _identity_json(identity),
    }
    if event.node_identity is not None:
        node = event.node_identity
        result.update(
            {
                "node_pointer": node.node_pointer,
                "iteration_vector": list(node.iteration_vector),
                "task_ordinal": event.task_ordinal,
            }
        )
    for name, value, allowed in (
        ("operation", event.operation, _OPERATIONS),
        ("failure_phase", event.failure_phase, _FAILURE_PHASES),
        ("branch_class", event.branch_class, _BRANCH_CLASSES),
        ("loop_mode", event.loop_mode, _LOOP_MODES),
        ("control_kind", event.control_kind, _CONTROL_KINDS),
        ("termination", event.termination, _TERMINATIONS),
    ):
        if value in allowed:
            result[name] = value
    if type(event.case_index) is int and event.case_index >= 0:
        result["case_index"] = event.case_index
    if type(event.target_node_pointer) is str and len(event.target_node_pointer) <= 2048:
        result["target_node_pointer"] = event.target_node_pointer
    if type(event.target_loop_pointer) is str and len(event.target_loop_pointer) <= 2048:
        result["target_loop_pointer"] = event.target_loop_pointer
    if type(event.propagated) is bool:
        result["propagated"] = event.propagated
    return result


def _journal_summary_json(journal: Any | None) -> dict[str, Any]:
    if journal is None:
        return _empty_journal_summary("evidence_unavailable")
    summary = journal.summary
    return {
        "schema_version": summary.schema_version,
        "coverage": _safe_value(summary.coverage, {"partial", "unavailable"}) or "unavailable",
        "reason_codes": [_reason(item) for item in summary.reason_codes],
        "observed_attempt_count": summary.observed_attempt_count,
        "accepted_attempt_count": summary.accepted_attempt_count,
        "excluded_attempt_count": summary.excluded_attempt_count,
        "observed_event_count": summary.observed_event_count,
        "accepted_event_count": summary.accepted_event_count,
        "excluded_event_count": summary.excluded_event_count,
        "open_attempt_count": summary.open_attempt_count,
        "latest_event_id": 0 if summary.latest_event_id is None else summary.latest_event_id,
        "retry_from_event_id": summary.retry_from_event_id,
    }


def _empty_journal_summary(reason: str) -> dict[str, Any]:
    return {
        "schema_version": None,
        "coverage": "unavailable",
        "reason_codes": [_reason(reason)],
        "observed_attempt_count": 0,
        "accepted_attempt_count": 0,
        "excluded_attempt_count": 0,
        "observed_event_count": 0,
        "accepted_event_count": 0,
        "excluded_event_count": 0,
        "open_attempt_count": 0,
        "latest_event_id": 0,
        "retry_from_event_id": None,
    }


def _summary_reason(reasons: tuple[str, ...]) -> str:
    if not reasons:
        return "workflow_not_confirmed"
    return _reason(reasons[0])


def _reason(value: str) -> str:
    return value if value in _SAFE_REASONS else "evidence_unavailable"


def _safe_value(value: Any, allowed: set[str] | frozenset[str]) -> Any:
    return value if type(value) is str and value in allowed else None


def _safe_agent_handle_id(value: Any) -> str | None:
    return value if type(value) is str and _AGENT_HANDLE_ID_RE.fullmatch(value) else None


def _record_count(total: int, returned: int) -> dict[str, Any]:
    return {"total": total, "returned": returned, "truncated": returned < total}


def _set_record_counts(result: dict[str, Any], totals: dict[str, int]) -> None:
    result["record_counts"] = {
        name: _record_count(totals[name], len(result.get(name, ())))
        for name in (
            "execution_scopes",
            "attempts",
            "node_executions",
            "agent_invocations",
            "checkpoint_operations",
        )
    }
    result["record_counts"]["nodes"] = _record_count(totals["nodes"], len(result.get("nodes", ())))
    result["record_counts"]["edges"] = _record_count(totals["edges"], len(result.get("edges", ())))


def _fit_tasks(result: dict[str, Any], totals: dict[str, int]) -> None:
    budget = MAX_TASK_RESPONSE_BYTES - _TASK_SNAPSHOT_VERSION_RESERVE
    arrays = (
        "diagnostics",
        "node_executions",
        "checkpoint_operations",
        "agent_invocations",
        "attempts",
    )
    while _json_size(result) > budget:
        removed = False
        for name in arrays:
            if result.get(name):
                result[name].pop()
                removed = True
                if name == "diagnostics":
                    result["diagnostics_truncated"] = True
                    result["diagnostic_coverage"] = "partial"
                    result["diagnostic_coverage_reason"] = "truncated"
                break
        if not removed and len(result["execution_scopes"]) > 1:
            result["execution_scopes"].pop()
            removed = True
        if not removed and result["edges"]:
            result["edges"].pop()
            removed = True
        if not removed and result["nodes"]:
            result["nodes"].pop()
            visible = {item["node_id"] for item in result["nodes"]}
            result["edges"] = [
                edge
                for edge in result["edges"]
                if (edge["source"] in visible or edge["source"].startswith("@scope:"))
                and (edge["target"] in visible or edge["target"].startswith("@scope:"))
            ]
            removed = True
        if not removed:
            break
        result["truncated"] = True
        result["coverage"] = "partial"
        result["coverage_reason"] = "truncated"
        result["execution_coverage"] = "partial"
        result["execution_coverage_reason"] = "truncated"
        _set_record_counts(result, totals)
    if result["truncated"]:
        result["coverage"] = "partial"
        result["coverage_reason"] = "truncated"
        result["execution_coverage"] = "partial"
        result["execution_coverage_reason"] = "truncated"


def _fit_events(result: dict[str, Any], after_id: int) -> dict[str, Any]:
    removed = False
    if result.get("diagnostics_truncated") is True:
        result["diagnostic_coverage"] = "partial"
        result["diagnostic_coverage_reason"] = "truncated"
        result["truncated"] = True
        result["coverage"] = "partial"
        result["coverage_reason"] = "truncated"
    while _json_size(result) > MAX_EVENT_RESPONSE_BYTES:
        diagnostics = result.get("diagnostics")
        if diagnostics:
            diagnostics.pop()
            result["diagnostics_truncated"] = True
            result["diagnostic_coverage"] = "partial"
            result["diagnostic_coverage_reason"] = "truncated"
            result["truncated"] = True
        elif result["events"]:
            result["events"].pop()
            result["truncated"] = True
            removed = True
        else:
            break
    if result["events"]:
        result["next_after_id"] = result["events"][-1]["event_id"]
    elif removed:
        result["next_after_id"] = after_id
    if removed:
        result["has_more"] = True
        result["retry_pending"] = False
    if result["truncated"]:
        result["coverage"] = "partial"
        result["coverage_reason"] = "truncated"
    return result


def _json_size(value: Any) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
