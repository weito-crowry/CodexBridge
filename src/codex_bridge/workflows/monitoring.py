from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from .service import WorkflowResultSnapshot, WorkflowSnapshot

WORKFLOW_THREAD_PREFIX = "codexbridge-workflow-run:v1:"
WORKFLOW_TURN_PREFIX = "codexbridge-workflow-turn:v1:"
_MAX_PROJECTED_ROWS = 20
_MAX_FAILURE_ROWS = 5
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
        "SUCCEEDED",
        "TIMED_OUT",
        "UNKNOWN",
    }
)
_BUSINESS_FAILURES = frozenset({"BLOCKED", "FAILED", "FAIL", "INTERRUPTED", "REJECTED", "UNKNOWN"})
_ACTIVE_STATES = frozenset({"ACCEPTED", "IN_PROGRESS", "MAYBE_SENT", "RUNNING", "UNKNOWN"})
_TERMINAL_STATES = frozenset({"completed", "failed", "interrupted", "succeeded", "timed_out"})


class WorkflowMonitoringService(Protocol):
    async def get_workflow(self, workflow_id: str) -> WorkflowSnapshot: ...

    async def get_workflow_tasks(
        self, workflow_id: str, *, projection_version: int = 1
    ) -> dict[str, Any]: ...

    async def get_result(self, workflow_id: str) -> WorkflowResultSnapshot: ...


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
            if result_snapshot.workflow.run_id == current.run_id:
                business_status = _business_status(result_snapshot.result)
        except Exception:
            business_status = None

    active_nodes = _active_nodes(tasks)
    active_agents = _active_agents(current, tasks)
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
    needs_attention = lifecycle in {
        "failed",
        "failed_to_start",
        "needs_reconciliation",
        "unknown",
    } or (business_status in _BUSINESS_FAILURES)
    observed_at = _utc_now()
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
    ):
        active_node_count = None
    return {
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
        "started_at": current.created_at,
        "elapsed_ms": _elapsed_ms(current.created_at, observed_at),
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
    }


def workflow_status_to_codex(status: Mapping[str, Any]) -> dict[str, Any]:
    thread_id = str(status["thread_id"])
    turn_id = str(status["turn_id"])
    state = str(status["status"])
    lifecycle = str(status["lifecycle_status"])
    reason = None
    if status.get("business_status") in _BUSINESS_FAILURES:
        reason = "business_status_" + str(status["business_status"]).lower()
    elif lifecycle == "needs_reconciliation":
        reason = "needs_reconciliation"
    needs_attention = status.get("needs_attention") is True
    return {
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
        "latest_agent_message": "",
        "current_diff": "",
        "pending_request": None,
        "error": {"code": reason} if state == "failed" and reason is not None else None,
        "current_execution": {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "status": lifecycle,
            "task_kind": "workflow_root",
            "workflow_id": status["workflow_id"],
            "run_id": status["run_id"],
            "business_status": status.get("business_status"),
            "needs_attention": needs_attention,
        },
        "last_turn": {
            "turn_id": turn_id,
            "status": state,
            "observed_at": status["observed_at"],
            "reason": reason,
            "category": "workflow_root",
            "evidence": "persisted",
            "needs_attention": needs_attention,
        },
        "latest_activity": None,
        "recent_activities": [],
        "workflow_run": dict(status),
    }


def workflow_thread_summary(snapshot: WorkflowSnapshot) -> dict[str, Any]:
    state = _codex_state(snapshot.status, None)
    thread_id = workflow_thread_id(snapshot.workflow_id)
    turn_id = workflow_turn_id(snapshot.run_id)
    needs_attention = snapshot.status in {"needs_reconciliation", "unknown"}
    active_agents = [
        {
            "thread_id": item.thread_id,
            "turn_id": item.turn_id,
            "state": item.state,
        }
        for item in snapshot.jobs[:_MAX_PROJECTED_ROWS]
        if item.state.lower() not in _TERMINAL_STATES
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
            "task_kind": "workflow_root",
            "workflow_id": snapshot.workflow_id,
            "run_id": snapshot.run_id,
            "needs_attention": needs_attention,
        },
        "last_turn": {
            "turn_id": turn_id,
            "status": state,
            "observed_at": snapshot.updated_at,
            "reason": "needs_reconciliation" if needs_attention else None,
            "category": "workflow_root",
            "evidence": "persisted",
            "needs_attention": needs_attention,
        },
        "needs_attention": needs_attention,
        "active_agents": active_agents,
        "task_kind": "workflow_root",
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
    candidates: list[object] = []
    node_executions = tasks.get("node_executions")
    if isinstance(node_executions, list):
        candidates.extend(node_executions)
    nodes = tasks.get("nodes")
    if isinstance(nodes, list):
        candidates.extend(nodes)
    projected: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[int, ...]]] = set()
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        state = _safe_code(item.get("observed_state") or item.get("status") or item.get("state"))
        if state is None or state.lower() not in {
            "active",
            "in_progress",
            "observed_started",
            "running",
        }:
            continue
        pointer = _safe_text(item.get("node_pointer") or item.get("node_id"), 512)
        if pointer is None:
            continue
        vector = _iteration_vector(item.get("iteration_vector"))
        identity = (pointer, vector)
        if identity in seen:
            continue
        seen.add(identity)
        display = _safe_text(
            item.get("display_name") or item.get("node_name") or item.get("task_name"), 128
        )
        if display is None:
            display = pointer.rsplit("/", 1)[-1][:128]
        projected.append(
            {
                "node_pointer": pointer,
                "display_name": display,
                "iteration_vector": list(vector),
                "state": state,
            }
        )
        if len(projected) >= _MAX_PROJECTED_ROWS:
            break
    return projected


def _active_agents(snapshot: WorkflowSnapshot, tasks: Mapping[str, Any]) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    seen: set[tuple[str | None, str | None, str | None]] = set()
    for job in snapshot.jobs:
        if job.state.lower() in _TERMINAL_STATES:
            continue
        item = {
            "thread_id": _safe_identifier(job.thread_id),
            "turn_id": _safe_identifier(job.turn_id),
            "state": _safe_code(job.state) or "unknown",
            "node_pointer": _safe_text(job.task_identity, 512),
        }
        key = (item["thread_id"], item["turn_id"], item["node_pointer"])
        if key not in seen:
            seen.add(key)
            projected.append(item)
    records = tasks.get("agent_invocations")
    if isinstance(records, list):
        for item in records:
            if not isinstance(item, Mapping):
                continue
            result_status = _safe_code(item.get("result_status"))
            dispatch_state = _safe_code(item.get("dispatch_state"))
            if result_status not in _ACTIVE_STATES and dispatch_state not in _ACTIVE_STATES:
                continue
            entry = {
                "thread_id": _safe_identifier(item.get("agent_thread_id") or item.get("thread_id")),
                "turn_id": _safe_identifier(item.get("agent_turn_id") or item.get("turn_id")),
                "state": result_status or dispatch_state or "UNKNOWN",
                "node_pointer": _safe_text(item.get("node_pointer"), 512),
            }
            key = (entry["thread_id"], entry["turn_id"], entry["node_pointer"])
            if key not in seen:
                seen.add(key)
                projected.append(entry)
            if len(projected) >= _MAX_PROJECTED_ROWS:
                break
    return projected[:_MAX_PROJECTED_ROWS]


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
                "status": _safe_code(item.get("status")) or "unknown",
                "coverage": _safe_code(item.get("scope_state")) or "unknown",
            }
        )
        if len(projected) >= _MAX_PROJECTED_ROWS:
            break
    return projected


def _recent_failures(tasks: Mapping[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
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
            candidates.append(candidate)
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
            candidates.append(candidate)
    candidates.sort(key=lambda item: str(item.get("occurred_at") or ""), reverse=True)
    return candidates[:_MAX_FAILURE_ROWS]


def _business_status(result: object) -> str | None:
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


def _codex_state(lifecycle: str, business_status: str | None) -> str:
    if lifecycle in {"queued", "starting", "running"}:
        return "in_progress"
    if lifecycle == "succeeded":
        return "failed" if business_status in _BUSINESS_FAILURES else "completed"
    if lifecycle in {"failed", "failed_to_start"}:
        return "failed"
    if lifecycle in {"interrupted", "stopped"}:
        return "interrupted"
    return "unknown"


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
