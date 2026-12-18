from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol, cast
from uuid import UUID

from .service import WorkflowResultSnapshot, WorkflowSnapshot

WORKFLOW_THREAD_PREFIX = "codexbridge-workflow-run:v1:"
WORKFLOW_TURN_PREFIX = "codexbridge-workflow-turn:v1:"
_MAX_PROJECTED_ROWS = 20
_MAX_FAILURE_ROWS = 5
_FAILURE_PHASES = frozenset({"input", "operation", "output", "export"})
_BUSINESS_STATUSES = frozenset(
    {
        "ACCEPTED",
        "BLOCKED",
        "COMPLETED",
        "FAILED",
        "FAIL",
        "IN_PROGRESS",
        "INTERRUPTED",
        "NOT_PROMISING",
        "PASS",
        "REJECTED",
        "READY_FOR_REVIEW",
        "SUCCEEDED",
        "TIMED_OUT",
        "UNKNOWN",
    }
)
_BUSINESS_FAILURES = frozenset({"BLOCKED", "FAILED", "FAIL", "INTERRUPTED", "REJECTED", "UNKNOWN"})
_TERMINAL_STATES = frozenset({"completed", "failed", "interrupted", "succeeded", "timed_out"})
_TERMINAL_MESSAGE_EVALUATION_REASONS = frozenset(
    {
        "invalid_context",
        "invalid_definition",
        "invalid_expression",
        "invalid_format",
        "invalid_prompt",
        "invalid_unicode",
        "message_too_large",
        "text_binding_type",
        "value_too_large",
        "evaluation_failed",
    }
)
_VERIFIED_TERMINAL_LIFECYCLES = frozenset({"succeeded", "failed", "interrupted", "timed_out"})
_VERIFIED_RUN_ID = re.compile(r"run-[0-9a-f]{32}\Z", re.ASCII)
_TERMINAL_EVIDENCE_SOURCE = "persisted_workflow_run"


class WorkflowMonitoringService(Protocol):
    async def get_workflow(self, workflow_id: str) -> WorkflowSnapshot: ...

    async def get_workflow_tasks(
        self, workflow_id: str, *, projection_version: int = 1
    ) -> dict[str, Any]: ...

    async def get_result(self, workflow_id: str) -> WorkflowResultSnapshot: ...


async def build_workflow_lifecycle_status(
    service: WorkflowMonitoringService,
    workflow_id: str,
    *,
    snapshot: WorkflowSnapshot | None = None,
) -> dict[str, Any]:
    """Build the lightweight Codex-compatible observation used by short polls."""
    current = snapshot or await service.get_workflow(workflow_id)
    if current.workflow_id != workflow_id:
        raise ValueError("workflow status identity does not match")
    lifecycle = current.status
    business_status = _business_status({"business_status": current.business_status})
    state = _codex_state(lifecycle, business_status)
    terminal_message = getattr(current, "terminal_message", None)
    if not isinstance(terminal_message, str) or not terminal_message:
        terminal_message = default_workflow_terminal_message(lifecycle, business_status)
    evidence_identity = getattr(current, "_terminal_evidence_identity", None)
    terminal_evidence = _terminal_evidence_fields(
        workflow_id=current.workflow_id,
        run_id=current.run_id,
        lifecycle=current.status,
        terminal=current.terminal,
        thread_id=workflow_thread_id(current.workflow_id),
        turn_id=workflow_turn_id(current.run_id),
        evidence_identity=evidence_identity,
        evidence_source=(_TERMINAL_EVIDENCE_SOURCE if evidence_identity is not None else None),
        jobs=current.jobs,
    )
    needs_attention = (
        lifecycle
        in {
            "failed",
            "failed_to_start",
            "needs_reconciliation",
            "unknown",
            "timed_out",
        }
        or business_status in _BUSINESS_FAILURES
    )
    return {
        "workflow_id": current.workflow_id,
        "run_id": current.run_id,
        "thread_id": workflow_thread_id(current.workflow_id),
        "turn_id": workflow_turn_id(current.run_id),
        "task_kind": "workflow_root",
        "lifecycle_status": lifecycle,
        "business_status": business_status,
        "status": state,
        "latest_agent_message": terminal_message,
        "observed_at": current.updated_at if current.terminal else _utc_now(),
        "needs_attention": needs_attention,
        **terminal_evidence,
        "include_workflow_run": False,
    }


def workflow_thread_id(workflow_id: str) -> str:
    return WORKFLOW_THREAD_PREFIX + workflow_id


def workflow_id_from_thread_id(thread_id: str) -> str | None:
    if not thread_id.startswith(WORKFLOW_THREAD_PREFIX):
        return None
    value = thread_id[len(WORKFLOW_THREAD_PREFIX) :]
    if not value or len(value) > 128:
        return None
    return value


def workflow_turn_id(run_id: str) -> str:
    return WORKFLOW_TURN_PREFIX + run_id


def is_workflow_thread_id(thread_id: str) -> bool:
    return thread_id.startswith(WORKFLOW_THREAD_PREFIX)


async def build_workflow_status(
    service: WorkflowMonitoringService,
    workflow_id: str,
    *,
    definition_repository: object | None = None,
    snapshot: WorkflowSnapshot | None = None,
    tasks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded, value-free root-run monitor view from existing projections."""
    combined_projection = False
    if snapshot is None and tasks is None:
        get_monitoring_snapshot = getattr(service, "get_workflow_monitoring_snapshot", None)
        if callable(get_monitoring_snapshot):
            snapshot, tasks = await get_monitoring_snapshot(workflow_id)
            combined_projection = True
    current = snapshot or await service.get_workflow(workflow_id)
    if current.workflow_id != workflow_id:
        raise ValueError("workflow status identity does not match")
    if tasks is None:
        tasks, task_error = await _read_tasks(service, workflow_id)
    else:
        task_error = None

    definition_id = _safe_identifier(
        tasks.get("root_definition_id") or getattr(current, "definition_id", None)
    )
    revision = _positive_integer(
        tasks.get("root_definition_revision") or getattr(current, "definition_revision", None)
    )
    definition_name = await _definition_name(
        definition_repository,
        definition_id,
        revision,
    )

    business_status = _business_status(
        {"business_status": getattr(current, "business_status", None)}
    )
    if (
        current.terminal
        and business_status is None
        and not combined_projection
        and snapshot is None
    ):
        try:
            result_snapshot = await service.get_result(workflow_id)
            if (
                result_snapshot.workflow.workflow_id == current.workflow_id
                and result_snapshot.workflow.run_id == current.run_id
            ):
                business_status = _business_status(
                    result_snapshot.result,
                    workflow_id=current.workflow_id,
                    run_id=current.run_id,
                )
        except Exception:
            business_status = None

    terminal_message = getattr(current, "terminal_message", None)
    if not isinstance(terminal_message, str) or not terminal_message:
        terminal_message = default_workflow_terminal_message(
            current.status,
            business_status,
        )

    active_nodes = _active_nodes(tasks)
    active_agents, uncertain_agents = _active_agents(current, tasks)
    child_runs = _child_runs(current, tasks)
    recent_failures = _recent_failures(tasks)
    coverage = tasks.get("execution_coverage", tasks.get("coverage"))
    if not isinstance(coverage, str) or coverage not in {
        "complete",
        "partial",
        "unavailable",
    }:
        coverage = "unavailable" if task_error else "partial"
    coverage_reason = _safe_code(
        tasks.get("execution_coverage_reason") or tasks.get("coverage_reason")
    )
    if uncertain_agents:
        coverage = "partial"
        coverage_reason = coverage_reason or "agent_state_unconfirmed"
    terminal_active_evidence = current.terminal and bool(active_nodes or active_agents)
    if current.terminal:
        if terminal_active_evidence:
            coverage = "partial"
            coverage_reason = "terminal_root_has_active_evidence"
        active_nodes = []
        active_agents = []
    if task_error and coverage == "unavailable" and coverage_reason is None:
        coverage_reason = "execution_projection_unavailable"

    counts = tasks.get("counts")
    total_nodes = _positive_or_zero(counts.get("nodes")) if isinstance(counts, Mapping) else None
    node_record_counts = tasks.get("record_counts")
    occurrence_total: int | None = None
    if isinstance(node_record_counts, Mapping):
        node_records = node_record_counts.get("node_executions")
        if isinstance(node_records, Mapping) and node_records.get("truncated") is False:
            occurrence_total = _positive_or_zero(node_records.get("total"))
    if occurrence_total is None and tasks.get("truncated") is False:
        rows = tasks.get("node_executions")
        if isinstance(rows, list):
            occurrence_total = len(rows)

    lifecycle = current.status
    state = _codex_state(lifecycle, business_status)
    needs_attention = (
        lifecycle
        in {
            "failed",
            "failed_to_start",
            "needs_reconciliation",
            "unknown",
            "timed_out",
        }
        or (business_status in _BUSINESS_FAILURES)
        or uncertain_agents
        or terminal_active_evidence
    )
    observed_at = _utc_now()
    elapsed_at = current.updated_at if current.terminal else observed_at
    evidence_identity = getattr(current, "_terminal_evidence_identity", None)
    terminal_evidence = _terminal_evidence_fields(
        workflow_id=current.workflow_id,
        run_id=current.run_id,
        lifecycle=current.status,
        terminal=current.terminal and not terminal_active_evidence,
        thread_id=workflow_thread_id(current.workflow_id),
        turn_id=workflow_turn_id(current.run_id),
        evidence_identity=evidence_identity,
        evidence_source=(_TERMINAL_EVIDENCE_SOURCE if evidence_identity is not None else None),
        jobs=current.jobs,
    )
    active_node_count: int | None = len(active_nodes)
    node_record_truncated = (
        isinstance(node_record_counts, Mapping)
        and isinstance(node_record_counts.get("node_executions"), Mapping)
        and node_record_counts["node_executions"].get("truncated") is True
    )
    if (
        tasks.get("truncated") is True
        or node_record_truncated
        or len(active_nodes) >= _MAX_PROJECTED_ROWS
        or coverage != "complete"
    ):
        active_node_count = None
    result: dict[str, Any] = {
        "workflow_id": current.workflow_id,
        "run_id": current.run_id,
        "thread_id": workflow_thread_id(current.workflow_id),
        "turn_id": workflow_turn_id(current.run_id),
        "task_kind": "workflow_root",
        "definition_id": definition_id,
        "definition_name": definition_name,
        "definition_revision": revision,
        "lifecycle_status": lifecycle,
        "business_status": business_status,
        "status": state,
        "latest_agent_message": terminal_message,
        "started_at": current.created_at,
        "elapsed_ms": _elapsed_ms(current.created_at, elapsed_at),
        "active_nodes": active_nodes,
        "active_node_count": active_node_count if coverage != "unavailable" else None,
        "total_node_count": total_nodes,
        "known_node_execution_total": occurrence_total,
        "active_agents": active_agents,
        "child_runs": child_runs,
        "recent_failures": recent_failures,
        "observed_at": observed_at,
        "coverage": coverage,
        "coverage_reason": coverage_reason,
        "needs_attention": needs_attention,
        **terminal_evidence,
    }
    return result


def workflow_status_to_codex(status: Mapping[str, Any]) -> dict[str, Any]:
    thread_id = str(status["thread_id"])
    turn_id = str(status["turn_id"])
    state = str(status["status"])
    lifecycle = str(status["lifecycle_status"])
    reason = None
    if lifecycle == "timed_out":
        reason = "timed_out"
    elif status.get("business_status") in _BUSINESS_FAILURES:
        reason = "business_status_" + str(status["business_status"]).lower()
    elif lifecycle == "needs_reconciliation":
        reason = "needs_reconciliation"
    needs_attention = status.get("needs_attention") is True
    evidence = _observation_evidence(lifecycle)
    latest_agent_message = status.get("latest_agent_message")
    if not isinstance(latest_agent_message, str) or not latest_agent_message:
        latest_agent_message = default_workflow_terminal_message(
            lifecycle,
            status.get("business_status")
            if isinstance(status.get("business_status"), str)
            else None,
        )
    terminal_verified = status.get("terminal_verified") is True
    terminal_evidence = _terminal_evidence_fields(
        workflow_id=status.get("workflow_id"),
        run_id=status.get("run_id"),
        lifecycle=status.get("lifecycle_status"),
        terminal=terminal_verified,
        thread_id=status.get("thread_id"),
        turn_id=status.get("turn_id"),
        evidence_identity=(
            (status.get("workflow_id"), status.get("run_id"))
            if terminal_verified
            and status.get("terminal_evidence_source") == _TERMINAL_EVIDENCE_SOURCE
            else None
        ),
        evidence_source=status.get("terminal_evidence_source"),
    )
    result: dict[str, Any] = {
        "thread_id": thread_id,
        "turn_id": turn_id,
        "thread_metadata": {
            "model_provider": None,
            "model": None,
            "reasoning_effort": None,
            "cli_version": None,
            "sandbox_mode": None,
            "approval_policy": None,
            "approvals_reviewer": None,
        },
        "state": state,
        "latest_agent_message": latest_agent_message,
        "current_diff": "",
        "pending_request": None,
        "error": {"code": reason} if state == "failed" and reason is not None else None,
        "current_execution": {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "status": lifecycle,
            "state": state,
            "evidence": evidence,
            "observed_at": status["observed_at"],
            "task_kind": "workflow_root",
            "workflow_id": status["workflow_id"],
            "run_id": status["run_id"],
            "business_status": status.get("business_status"),
            "needs_attention": needs_attention,
            **terminal_evidence,
        },
        "last_turn": {
            "turn_id": turn_id,
            "status": state,
            "observed_at": status["observed_at"],
            "reason": reason,
            "category": "workflow_root",
            "evidence": evidence,
            "needs_attention": needs_attention,
            **terminal_evidence,
        },
        "latest_activity": None,
        "recent_activities": [],
        "needs_attention": needs_attention,
        **terminal_evidence,
    }
    if status.get("include_workflow_run") is not False:
        result["workflow_run"] = dict(status)
    return result


def workflow_thread_summary(snapshot: WorkflowSnapshot) -> dict[str, Any]:
    business_status = _business_status({"business_status": snapshot.business_status})
    state = _codex_state(snapshot.status, business_status)
    thread_id = workflow_thread_id(snapshot.workflow_id)
    turn_id = workflow_turn_id(snapshot.run_id)
    job_states = [_safe_code(item.state) or "unknown" for item in snapshot.jobs]
    uncertain_jobs = any(item in {"unknown", "maybe_sent"} for item in job_states)
    needs_attention = (
        snapshot.status
        in {"failed", "failed_to_start", "needs_reconciliation", "unknown", "timed_out"}
        or business_status in _BUSINESS_FAILURES
        or uncertain_jobs
    )
    evidence = _observation_evidence(snapshot.status)
    evidence_identity = getattr(snapshot, "_terminal_evidence_identity", None)
    terminal_evidence = _terminal_evidence_fields(
        workflow_id=snapshot.workflow_id,
        run_id=snapshot.run_id,
        lifecycle=snapshot.status,
        terminal=getattr(snapshot, "terminal", False),
        thread_id=thread_id,
        turn_id=turn_id,
        evidence_identity=evidence_identity,
        evidence_source=(_TERMINAL_EVIDENCE_SOURCE if evidence_identity is not None else None),
        jobs=snapshot.jobs,
    )
    reason = (
        "timed_out"
        if snapshot.status == "timed_out"
        else "business_status_" + business_status.lower()
        if business_status in _BUSINESS_FAILURES
        else snapshot.status
        if snapshot.status in {"failed", "failed_to_start", "needs_reconciliation", "unknown"}
        else "agent_state_unconfirmed"
        if uncertain_jobs
        else None
    )
    active_agents = [
        {
            "thread_id": item.thread_id,
            "turn_id": item.turn_id,
            "state": item.state,
        }
        for item, job_state in zip(
            snapshot.jobs[:_MAX_PROJECTED_ROWS], job_states[:_MAX_PROJECTED_ROWS], strict=False
        )
        if job_state in {"accepted", "in_progress", "running"}
    ]
    return {
        "id": thread_id,
        "name": f"Workflow run {snapshot.workflow_id[:8]}",
        "createdAt": snapshot.created_at,
        "updatedAt": snapshot.updated_at,
        "state": state,
        "current_execution": {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "status": snapshot.status,
            "state": state,
            "evidence": evidence,
            "observed_at": snapshot.updated_at,
            "task_kind": "workflow_root",
            "workflow_id": snapshot.workflow_id,
            "run_id": snapshot.run_id,
            "business_status": business_status,
            "needs_attention": needs_attention,
            **terminal_evidence,
        },
        "last_turn": {
            "turn_id": turn_id,
            "status": state,
            "observed_at": snapshot.updated_at,
            "reason": reason,
            "category": "workflow_root",
            "evidence": evidence,
            "needs_attention": needs_attention,
            **terminal_evidence,
        },
        "needs_attention": needs_attention,
        **terminal_evidence,
        "active_agents": active_agents,
        "task_kind": "workflow_root",
    }


def _terminal_evidence_fields(
    *,
    workflow_id: object,
    run_id: object,
    lifecycle: object,
    terminal: object,
    thread_id: object,
    turn_id: object,
    evidence_identity: object,
    evidence_source: object,
    jobs: tuple[Any, ...] = (),
) -> dict[str, Any]:
    try:
        normalized_workflow_id = str(UUID(workflow_id)) if isinstance(workflow_id, str) else ""
    except (ValueError, TypeError, AttributeError):
        normalized_workflow_id = ""
    verified = (
        terminal is True
        and evidence_source == _TERMINAL_EVIDENCE_SOURCE
        and lifecycle in _VERIFIED_TERMINAL_LIFECYCLES
        and normalized_workflow_id == workflow_id
        and isinstance(run_id, str)
        and _VERIFIED_RUN_ID.fullmatch(run_id) is not None
        and evidence_identity == (workflow_id, run_id)
        and isinstance(workflow_id, str)
        and thread_id == workflow_thread_id(workflow_id)
        and turn_id == workflow_turn_id(run_id)
        and all(
            isinstance(getattr(job, "state", None), str)
            and job.state.upper() in {"SUCCEEDED", "FAILED"}
            for job in jobs
        )
    )
    return {
        "terminal_verified": verified,
        "terminal_evidence_source": _TERMINAL_EVIDENCE_SOURCE if verified else None,
    }


async def _read_tasks(
    service: WorkflowMonitoringService, workflow_id: str
) -> tuple[dict[str, Any], bool]:
    try:
        return await service.get_workflow_tasks(workflow_id, projection_version=2), False
    except TypeError:
        try:
            return await service.get_workflow_tasks(workflow_id), False
        except Exception:
            return {}, True
    except Exception:
        return {}, True


async def _definition_name(
    repository: object | None, definition_id: str | None, revision: int | None
) -> str | None:
    if repository is None or definition_id is None or revision is None:
        return None
    getter = getattr(repository, "get", None)
    if not callable(getter):
        getter = getattr(repository, "get_d6_exact", None)
    if not callable(getter):
        return None
    try:
        saved = await asyncio.to_thread(getter, definition_id, revision)
    except Exception:
        return None
    definition = getattr(saved, "definition", None)
    document = definition.get("document") if isinstance(definition, Mapping) else None
    value = document.get("name") if isinstance(document, Mapping) else None
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:128] if value else None


def _active_nodes(tasks: Mapping[str, Any]) -> list[dict[str, Any]]:
    schema_v2 = tasks.get("schema_version") == 2
    candidates: list[object] = []
    node_executions = tasks.get("node_executions")
    if isinstance(node_executions, list):
        candidates.extend(node_executions)
    nodes = tasks.get("nodes")
    if not schema_v2 and isinstance(nodes, list):
        candidates.extend(nodes)
    attempts = tasks.get("attempts")
    attempt_states = (
        {
            _safe_identifier(item.get("attempt_id")): _safe_code(item.get("state"))
            for item in attempts
            if isinstance(item, Mapping) and _safe_identifier(item.get("attempt_id")) is not None
        }
        if isinstance(attempts, list)
        else None
    )
    latest: dict[
        tuple[str | None, str | None, str, tuple[int, ...]], tuple[int, dict[str, Any]]
    ] = {}
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        if schema_v2 and attempt_states is not None:
            attempt_id = _safe_identifier(item.get("attempt_id"))
            if attempt_id is None or attempt_states.get(attempt_id) != "open":
                continue
        state = _safe_code(item.get("observed_state") or item.get("status") or item.get("state"))
        if state is None:
            continue
        if not schema_v2 and state not in {"active", "in_progress", "observed_started", "running"}:
            continue
        pointer = _safe_text(item.get("node_pointer") or item.get("node_id"), 512)
        if pointer is None:
            continue
        vector = _iteration_vector(item.get("iteration_vector"))
        execution_id = _safe_identifier(item.get("execution_id"))
        workflow_id = _safe_identifier(item.get("workflow_id"))
        identity = (execution_id, workflow_id, pointer, vector)
        display = _safe_text(
            item.get("display_name") or item.get("node_name") or item.get("task_name"), 128
        )
        if display is None:
            display = pointer.rsplit("/", 1)[-1][:128]
        projected = {
            "node_pointer": pointer,
            "display_name": display,
            "iteration_vector": list(vector),
            "state": state,
        }
        if execution_id is not None:
            projected["execution_id"] = execution_id
        if workflow_id is not None:
            projected["workflow_id"] = workflow_id
        event_id = _positive_or_zero(item.get("started_event_id"))
        previous = latest.get(identity)
        if previous is None or event_id is None or event_id >= previous[0]:
            latest[identity] = (-1 if event_id is None else event_id, projected)
    return [
        item
        for _event_id, item in list(latest.values())
        if item["state"] in {"active", "in_progress", "observed_started", "running"}
    ][:_MAX_PROJECTED_ROWS]


def _active_agents(
    snapshot: WorkflowSnapshot, tasks: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    projected: list[dict[str, Any]] = []
    seen: set[tuple[str | None, str | None, str | None, tuple[int, ...], str | None]] = set()
    uncertain = False
    for job in snapshot.jobs:
        job_state = _safe_code(job.state) or "unknown"
        if job_state in _TERMINAL_STATES:
            continue
        if job_state in {"unknown", "maybe_sent"}:
            uncertain = True
            continue
        if job_state not in {"accepted", "in_progress", "running"}:
            continue
        job_entry: dict[str, Any] = {
            "thread_id": _safe_identifier(job.thread_id),
            "turn_id": _safe_identifier(job.turn_id),
            "state": job_state,
            "node_pointer": _safe_text(job.task_identity, 512),
            "execution_id": snapshot.run_id,
            "workflow_id": snapshot.workflow_id,
            "iteration_vector": [],
        }
        job_key: tuple[str | None, str | None, str | None, tuple[int, ...], str | None] = (
            snapshot.run_id,
            snapshot.workflow_id,
            cast(str | None, job_entry["node_pointer"]),
            (),
            cast(str | None, job_entry["thread_id"]),
        )
        if job_key not in seen:
            seen.add(job_key)
            projected.append(job_entry)
    records = tasks.get("agent_invocations")
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, Mapping):
                continue
            result_status = _safe_code(record.get("result_status"))
            dispatch_state = _safe_code(record.get("dispatch_state"))
            agent_state = _safe_code(record.get("agent_state")) or "unknown"
            terminal_result = result_status in {
                "succeeded",
                "completed",
                "failed",
                "timed_out",
                "blocked",
                "interrupted",
                "rejected",
            }
            terminal_remote = agent_state in {"completed", "failed", "interrupted", "timed_out"}
            if terminal_result or terminal_remote:
                continue
            if (
                dispatch_state in {"unknown", "maybe_sent"}
                or result_status
                in {
                    "unknown",
                    "maybe_sent",
                }
                or agent_state == "unknown"
            ):
                uncertain = True
            if dispatch_state != "accepted":
                continue
            thread_id = _safe_identifier(record.get("agent_thread_id"))
            turn_id = _safe_identifier(record.get("agent_turn_id"))
            if thread_id is None or turn_id is None:
                uncertain = True
                continue
            if agent_state not in {"in_progress", "running", "needs_approval", "needs_input"}:
                continue
            execution_id = _safe_identifier(record.get("execution_id")) or snapshot.run_id
            workflow_id = _safe_identifier(record.get("workflow_id")) or snapshot.workflow_id
            vector = _iteration_vector(record.get("iteration_vector"))
            invocation_id = _safe_identifier(record.get("invocation_id"))
            entry: dict[str, Any] = {
                "thread_id": thread_id,
                "turn_id": turn_id,
                "state": agent_state,
                "node_pointer": _safe_text(record.get("node_pointer"), 512),
                "execution_id": execution_id,
                "workflow_id": workflow_id,
                "iteration_vector": list(vector),
                "invocation_id": invocation_id,
            }
            agent_key: tuple[str | None, str | None, str | None, tuple[int, ...], str | None] = (
                execution_id,
                workflow_id,
                cast(str | None, entry["node_pointer"]),
                vector,
                invocation_id,
            )
            if agent_key not in seen:
                seen.add(agent_key)
                projected.append(entry)
            if len(projected) >= _MAX_PROJECTED_ROWS:
                break
    return projected[:_MAX_PROJECTED_ROWS], uncertain


def _child_runs(snapshot: WorkflowSnapshot, tasks: Mapping[str, Any]) -> list[dict[str, Any]]:
    scopes = tasks.get("execution_scopes")
    if not isinstance(scopes, list):
        return []
    projected: list[dict[str, Any]] = []
    for item in scopes:
        if not isinstance(item, Mapping):
            continue
        workflow_id = _safe_identifier(item.get("workflow_id"))
        run_id = _safe_identifier(item.get("execution_id"))
        if run_id == snapshot.run_id and workflow_id == snapshot.workflow_id:
            continue
        if workflow_id is None and run_id is None:
            continue
        projected.append(
            {
                "workflow_id": workflow_id,
                "run_id": run_id,
                "definition_id": _safe_identifier(item.get("definition_id")),
                "definition_revision": _positive_integer(item.get("definition_revision")),
                "status": _safe_code(item.get("native_status") or item.get("state")) or "unknown",
                "coverage": _safe_code(item.get("state")) or "unknown",
            }
        )
        if len(projected) >= _MAX_PROJECTED_ROWS:
            break
    return projected


def _recent_failures(tasks: Mapping[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()

    def add_candidate(candidate: dict[str, Any], identity: object) -> None:
        keys: list[tuple[str, ...]] = []
        execution_id = _safe_identifier(identity)
        if execution_id is not None:
            keys.append(("execution", execution_id))
        node_pointer = _safe_text(candidate.get("node_pointer"), 512)
        occurred_at = _safe_text(candidate.get("occurred_at"), 128)
        phase = candidate.get("failure_phase")
        if node_pointer is not None:
            keys.append(
                (
                    "observation",
                    node_pointer,
                    phase if isinstance(phase, str) else "",
                    occurred_at or "",
                )
            )
        if any(key in seen for key in keys):
            return
        seen.update(keys)
        candidates.append(candidate)

    diagnostics = tasks.get("diagnostics")
    if isinstance(diagnostics, list):
        for item in diagnostics:
            if not isinstance(item, Mapping):
                continue
            reason = _safe_code(item.get("reason_code"))
            stage = _safe_code(item.get("stage"))
            if reason is None:
                continue
            candidate = {"reason_code": reason}
            if stage is not None:
                candidate["stage"] = stage
            for field in ("node_pointer", "occurred_at", "source"):
                value = _safe_text(item.get(field), 512 if field == "node_pointer" else 128)
                if value is not None:
                    candidate[field] = value
            phase = item.get("failure_phase")
            if isinstance(phase, str) and phase in _FAILURE_PHASES:
                candidate["failure_phase"] = phase
            add_candidate(candidate, item.get("execution_id"))
    node_executions = tasks.get("node_executions")
    if isinstance(node_executions, list):
        for item in node_executions:
            if not isinstance(item, Mapping) or item.get("observed_state") != "observed_failed":
                continue
            candidate = {"reason_code": "node_failed"}
            pointer = _safe_text(item.get("node_pointer"), 512)
            occurred_at = _safe_text(item.get("terminal_observed_at"), 128)
            if pointer is not None:
                candidate["node_pointer"] = pointer
            if occurred_at is not None:
                candidate["occurred_at"] = occurred_at
            phase = item.get("failure_phase")
            if isinstance(phase, str) and phase in _FAILURE_PHASES:
                candidate["failure_phase"] = phase
            add_candidate(candidate, item.get("execution_id"))
    nodes = tasks.get("nodes")
    if tasks.get("schema_version") != 2 and isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            node_pointer = _safe_text(node.get("node_id"), 512)
            executions = node.get("executions")
            if node_pointer is None or not isinstance(executions, list):
                continue
            for item in executions:
                if not isinstance(item, Mapping):
                    continue
                phase = item.get("failure_phase")
                explicit_failure = isinstance(phase, str) and phase in _FAILURE_PHASES
                if item.get("state") != "failed" and not (
                    item.get("state") == "needs_reconciliation" and explicit_failure
                ):
                    continue
                candidate = {"reason_code": "node_failed"}
                pointer = _safe_text(item.get("node_pointer") or node_pointer, 512)
                occurred_at = _safe_text(item.get("completed_at"), 128)
                if pointer is not None:
                    candidate["node_pointer"] = pointer
                if occurred_at is not None:
                    candidate["occurred_at"] = occurred_at
                if isinstance(phase, str) and phase in _FAILURE_PHASES:
                    candidate["failure_phase"] = phase
                add_candidate(candidate, item.get("execution_id"))
    candidates.sort(key=lambda item: str(item.get("occurred_at") or ""), reverse=True)
    return candidates[:_MAX_FAILURE_ROWS]


def _business_status(
    result: object,
    *,
    workflow_id: str | None = None,
    run_id: str | None = None,
) -> str | None:
    if not isinstance(result, Mapping):
        return None
    if "result" in result:
        if workflow_id is None or result.get("workflow_id") != workflow_id:
            return None
        if "run_id" in result and result.get("run_id") != run_id:
            return None
        result = result.get("result")
    if not isinstance(result, Mapping):
        return None
    for key in ("business_status", "verdict", "status", "outcome"):
        value = result.get(key)
        if not isinstance(value, str):
            continue
        normalized = value.strip().upper()
        if normalized in _BUSINESS_STATUSES:
            return normalized
    return None


def default_workflow_terminal_message(
    lifecycle_status: str,
    business_status: str | None,
    *,
    failure_reason: str | None = None,
    evaluation_reason: str | None = None,
) -> str:
    """Return a concise, non-misleading message when no persisted template exists."""
    if lifecycle_status == "succeeded":
        if business_status not in _BUSINESS_STATUSES:
            message = "Workflow completed."
        else:
            message = f"Workflow completed with business status {business_status}."
        if evaluation_reason is not None:
            reason = (
                evaluation_reason
                if evaluation_reason in _TERMINAL_MESSAGE_EVALUATION_REASONS
                else "evaluation_failed"
            )
            message += f" (terminal_message_{reason})"
        return message
    if lifecycle_status in {"failed", "failed_to_start"}:
        if lifecycle_status == "failed_to_start":
            return "Workflow failed to start."
        if failure_reason in {
            "timed_out",
            "timeout",
            "worker_timeout",
            "workflow_timed_out",
            "codex_job_timed_out",
        }:
            return "Workflow timed out."
        if failure_reason in {
            "interrupted",
            "workflow_interrupted",
            "worker_interrupted",
            "shutdown_requested",
        }:
            return "Workflow was interrupted."
        return "Workflow failed."
    if lifecycle_status in {"interrupted", "cancelled"}:
        return "Workflow was interrupted."
    if lifecycle_status in {"timed_out", "timeout"}:
        return "Workflow timed out."
    return ""


def _codex_state(lifecycle: str, business_status: str | None) -> str:
    if lifecycle in {"queued", "starting", "running"}:
        return "in_progress"
    if lifecycle == "timed_out":
        return "failed"
    if lifecycle == "succeeded":
        return "failed" if business_status in _BUSINESS_FAILURES else "completed"
    if lifecycle in {"failed", "failed_to_start"}:
        return "failed"
    if lifecycle in {"interrupted", "stopped"}:
        return "interrupted"
    return "unknown"


def _observation_evidence(lifecycle: str) -> str:
    return "live" if lifecycle in {"queued", "starting", "running"} else "persisted"


def _safe_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    if any(ord(character) < 32 for character in value):
        return None
    return value


def _safe_code(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 96:
        return None
    normalized = value.lower()
    if not all(character.isalnum() or character in "_-" for character in normalized):
        return None
    return normalized


def _safe_identifier(value: object) -> str | None:
    return _safe_text(value, 256)


def _iteration_vector(value: object) -> tuple[int, ...]:
    if not isinstance(value, list) or len(value) > 32:
        return ()
    if any(type(item) is not int or item < 0 or item > 2**31 - 1 for item in value):
        return ()
    return tuple(value)


def _positive_integer(value: object) -> int | None:
    return value if type(value) is int and 1 <= value <= 2**31 - 1 else None


def _positive_or_zero(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _elapsed_ms(started_at: str, updated_at: str) -> int | None:
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
