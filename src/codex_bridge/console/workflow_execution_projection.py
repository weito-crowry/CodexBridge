"""Bounded, allowlisted reader models for Workflow execution graph schema 2."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, cast

MAX_SCOPES = 256
MAX_ATTEMPTS = 256
MAX_NODE_OCCURRENCES = 512
MAX_AGENT_INVOCATIONS = 256
MAX_CHECKPOINT_OPERATIONS = 256
MAX_STATIC_NODES = 256
MAX_STATIC_EDGES = 1024
MAX_EVENT_PAGE = 100
MAX_VECTOR_LENGTH = 64
MAX_POINTER_BYTES = 2048
MAX_ID_LENGTH = 256
MAX_INT = 2**63 - 1

_OPAQUE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$", re.ASCII)
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.ASCII,
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_SNAPSHOT = re.compile(r"^sha256:[0-9a-f]{64}$", re.ASCII)
_NODE_POINTER = re.compile(r"^/(?!/)[^\\?#\x00-\x1f\x7f]+$")
_VIRTUAL_POINTER = re.compile(r"^@scope:/[^\\?#\x00-\x1f\x7f]{0,1024}:(?:entry|exit)$")
_OPERATION = re.compile(r"^[\w.-]{1,64}$", re.UNICODE)

_WORKFLOW_STATUSES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "succeeded",
        "failed",
        "failed_to_start",
        "needs_reconciliation",
        "unknown",
    }
)
_COVERAGE = frozenset({"complete", "partial", "unavailable", "unknown"})
_EXECUTION_COVERAGE = frozenset({"partial", "unavailable"})
_CHILD_STATES = frozenset({"prepared", "active", "failed", "awaiting_receipt", "receipt_verified"})
_ATTEMPT_STATES = frozenset({"observed_returned", "observed_raised", "open"})
_OCCURRENCE_STATES = frozenset(
    {"observed_started", "observed_completed", "observed_failed", "observed_controlled"}
)
_OPERATIONS = frozenset({"call", "do", "for", "set", "switch"})
_AGENT_OPERATIONS = frozenset({"invoke", "interrupt", "observe", "wait"})
_AGENT_DISPATCH = frozenset({"NONE", "PREPARED", "ACCEPTED", "MAYBE_SENT", "REJECTED"})
_AGENT_RESULTS = frozenset(
    {
        "ACCEPTED",
        "RUNNING",
        "SUCCEEDED",
        "FAILED",
        "TIMED_OUT",
        "UNKNOWN",
        "BLOCKED",
        "INTERRUPTED",
    }
)
_CHECKPOINT_KINDS = frozenset(
    {
        "pure_action",
        "git_observe",
        "git_fetch",
        "git_branch_inspect",
        "git_branch_create",
        "git_branch_switch",
        "git_worktree_prepare",
        "command_execute",
    }
)
_CHECKPOINT_PHASES = frozenset({"action", "observe", "prepare", "apply"})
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
_ATTEMPT_MARKERS = frozenset({"attempt_started", "attempt_returned", "attempt_raised"})
_FAILURE_PHASES = frozenset(
    {"input", "preparation", "operation", "nested", "frame", "output", "export"}
)
_BRANCH_CLASSES = frozenset({"exit", "continue", "jump"})
_LOOP_MODES = frozenset({"for", "while", "repeat-until"})
_CONTROL_KINDS = frozenset({"break", "continue"})
_TERMINATIONS = frozenset({"exhausted", "break", "condition", "limit", "control_propagated"})
_DIAGNOSTIC_STAGES = frozenset(
    {
        "request_preparation",
        "provider_preparation",
        "http_preflight",
        "agent_response_validation",
        "workflow_task",
        "workflow_output",
    }
)
_DIAGNOSTIC_REASONS = frozenset(
    {
        "binding_evaluation_failed",
        "text_binding_type",
        "json_binding_type",
        "preflight_failed",
        "unauthorized",
        "invalid_request",
        "unsupported_operation",
        "unsupported_option",
        "unsupported_target",
        "request_too_large",
        "invalid_json",
        "schema_mismatch",
        "output_too_large",
        "strict_operation_invalid",
        "strict_variable_invalid",
        "strict_variable_missing",
        "strict_execution_uncertain",
        "workflow_output_invalid",
        "workflow_task_failed",
        "observation_unavailable",
    }
)
_DIAGNOSTIC_SOURCES = frozenset(
    {"interpreter", "agent_request", "agent_preflight", "agent_response", "workflow_output"}
)
_VALIDATOR_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "const",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "maxItems",
        "maxLength",
        "maxProperties",
        "maximum",
        "minItems",
        "minLength",
        "minProperties",
        "minimum",
        "multipleOf",
        "pattern",
        "propertyNames",
        "required",
        "type",
        "uniqueItems",
    }
)
_JSON_TYPES = frozenset({"null", "boolean", "integer", "number", "string", "array", "object"})
_EDGE_KINDS = frozenset(
    {
        "sequence",
        "branch",
        "jump",
        "loop_body",
        "loop_repeat",
        "loop_exit",
        "scope_entry",
        "scope_exit",
        "scope_return",
        "fallthrough",
        "default",
    }
)
_REASON_CODES = frozenset(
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
        "unknown",
    }
)
_RECORD_NAMES = (
    "execution_scopes",
    "attempts",
    "node_executions",
    "agent_invocations",
    "checkpoint_operations",
    "nodes",
    "edges",
)


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    root_run_id: str
    execution_id: str
    workflow_id: str
    definition_id: str
    definition_revision: int


@dataclass(frozen=True, slots=True)
class ExecutionLayoutPin:
    state: Literal["pinned", "unavailable"]
    layout_revision: int | None = None


@dataclass(frozen=True, slots=True)
class ExecutionLayoutRequestIdentity:
    definition_id: str
    definition_revision: int
    execution_id: str
    source: Literal["pinned", "legacy_latest", "unavailable"]
    layout_revision: int | None = None


@dataclass(frozen=True, slots=True)
class ParentLink:
    execution_id: str
    workflow_id: str
    definition_id: str
    definition_revision: int
    node_pointer: str
    iteration_vector: tuple[int, ...]
    invocation_sha256: str


@dataclass(frozen=True, slots=True)
class StaticNode:
    node_id: str
    operation: str
    parent_scope: str
    order: int
    task_name: str | None = None
    definition_display_name: str | None = None
    loop_mode: str | None = None
    child_scope: str | None = None


@dataclass(frozen=True, slots=True)
class StaticEdge:
    source: str
    target: str
    kind: str
    label: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionScope:
    identity: ExecutionIdentity
    kind: str
    state: str | None
    created_at: str | None
    receipt_created_at: str | None
    parent: ParentLink | None
    native_status: str | None = None
    layout_pin: ExecutionLayoutPin | None = None


@dataclass(frozen=True, slots=True)
class ExecutionAttempt:
    attempt_id: str
    identity: ExecutionIdentity
    state: str
    created_at: str
    last_sequence: int
    event_count: int


@dataclass(frozen=True, slots=True)
class NodeOccurrence:
    identity: ExecutionIdentity
    node_pointer: str
    iteration_vector: tuple[int, ...]
    attempt_id: str
    task_ordinal: int
    state: str
    started_event_id: int
    started_at: str
    terminal_event_id: int | None
    terminal_observed_at: str | None
    operation: str | None
    failure_phase: str | None
    control_kind: str | None
    target_loop_pointer: str | None
    propagated: bool | None


@dataclass(frozen=True, slots=True)
class AgentInvocation:
    identity: ExecutionIdentity
    node_pointer: str
    iteration_vector: tuple[int, ...]
    invocation_id: str
    operation: str
    dispatch_state: str
    result_status: str | None
    created_ms: int | None
    agent_thread_id: str | None = None
    agent_turn_id: str | None = None
    agent_state: str = "unknown"


@dataclass(frozen=True, slots=True)
class CheckpointOperation:
    identity: ExecutionIdentity
    node_pointer: str
    iteration_vector: tuple[int, ...]
    operation_kind: str
    phase: str
    function_id: int
    operation: str | None
    operation_ok: bool | None


@dataclass(frozen=True, slots=True)
class RecordCount:
    total: int
    returned: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class JournalSummary:
    schema_version: int | None
    coverage: str
    reason_codes: tuple[str, ...]
    observed_attempt_count: int
    accepted_attempt_count: int
    excluded_attempt_count: int
    observed_event_count: int
    accepted_event_count: int
    excluded_event_count: int
    open_attempt_count: int
    latest_event_id: int
    retry_from_event_id: int | None


@dataclass(frozen=True, slots=True)
class CheckpointSummary:
    checkpoint_count: int
    completed_count: int
    invalid_count: int
    opaque_count: int
    unsupported_count: int
    duplicate_count: int
    oversized_count: int
    truncated_count: int
    available: bool


@dataclass(frozen=True, slots=True)
class WorkflowDiagnostic:
    stage: str
    reason_code: str
    node_pointer: str | None
    task_name: str | None
    binding_name: str | None
    failure_phase: str | None
    iteration_vector: tuple[int, ...] | None
    attempt_id: str | None
    execution_id: str | None
    workflow_id: str | None
    source: str | None
    agent_thread_id: str | None
    agent_turn_id: str | None
    validator_keyword: str | None
    instance_path: str | None
    schema_path: str | None
    missing_attributes: tuple[str, ...]
    extra_attributes: tuple[str, ...]
    expected_type: str | None
    actual_type: str | None
    occurred_at: str | None


@dataclass(frozen=True, slots=True)
class WorkflowExecutionSnapshot:
    workflow_id: str
    run_id: str
    snapshot_version: str | None
    workflow_status: str
    coverage: str
    coverage_reason: str | None
    execution_coverage: str
    execution_coverage_reason: str | None
    latest_event_id: int
    root_definition_id: str | None
    root_definition_revision: int | None
    strict_metadata: tuple[tuple[str, str | int], ...]
    truncated: bool
    nodes: tuple[StaticNode, ...]
    edges: tuple[StaticEdge, ...]
    scopes: tuple[ExecutionScope, ...]
    attempts: tuple[ExecutionAttempt, ...]
    occurrences: tuple[NodeOccurrence, ...]
    agent_invocations: tuple[AgentInvocation, ...]
    checkpoint_operations: tuple[CheckpointOperation, ...]
    journal_summary: JournalSummary
    checkpoint_summary: CheckpointSummary | None
    diagnostic_coverage: str
    diagnostic_coverage_reason: str | None
    diagnostics: tuple[WorkflowDiagnostic, ...]
    diagnostics_truncated: bool
    record_counts: tuple[tuple[str, RecordCount], ...]
    orphaned_scope_count: int
    orphaned_attempt_count: int
    orphaned_occurrence_count: int

    def count(self, name: str) -> RecordCount:
        for key, count in self.record_counts:
            if key == name:
                return count
        return RecordCount(0, 0, False)


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    event_id: int
    attempt_id: str
    sequence: int
    kind: str
    observed_at: str
    scope: ExecutionIdentity
    node_pointer: str | None
    iteration_vector: tuple[int, ...] | None
    task_ordinal: int | None
    operation: str | None
    failure_phase: str | None
    branch_class: str | None
    case_index: int | None
    target_node_pointer: str | None
    loop_mode: str | None
    control_kind: str | None
    target_loop_pointer: str | None
    termination: str | None
    propagated: bool | None


@dataclass(frozen=True, slots=True)
class ExecutionEventPage:
    events: tuple[ExecutionEvent, ...]
    next_after_id: int
    latest_event_id: int
    has_more: bool
    truncated: bool
    coverage: str
    coverage_reason: str | None
    journal_summary: JournalSummary
    retry_pending: bool
    reset_required: bool
    retry_after_id: int | None
    retry_from_event_id: int | None


@dataclass(frozen=True, slots=True)
class DefinitionStaticGraph:
    definition_id: str
    revision: int
    nodes: tuple[StaticNode, ...]
    edges: tuple[StaticEdge, ...]


def normalize_execution_snapshot(
    workflow_id: str, payload: object
) -> WorkflowExecutionSnapshot | None:
    """Validate schema 2 while retaining only fields the execution UI displays."""
    if not isinstance(payload, Mapping):
        return None
    run_id = payload.get("run_id")
    version = payload.get("snapshot_version")
    workflow_status = payload.get("workflow_status")
    coverage = payload.get("coverage")
    execution_coverage = payload.get("execution_coverage")
    root_definition_id = payload.get("root_definition_id")
    root_revision = payload.get("root_definition_revision")
    if (
        type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 2
        or not _valid_id(workflow_id)
        or payload.get("workflow_id") != workflow_id
        or not _valid_id(run_id)
        or (version is None and coverage != "unavailable")
        or (
            version is not None
            and (not isinstance(version, str) or _SNAPSHOT.fullmatch(version) is None)
        )
        or not isinstance(workflow_status, str)
        or workflow_status not in _WORKFLOW_STATUSES
        or not isinstance(coverage, str)
        or coverage not in _COVERAGE
        or not isinstance(execution_coverage, str)
        or execution_coverage not in _EXECUTION_COVERAGE
        or type(payload.get("latest_event_id")) is not int
        or not 0 <= cast(int, payload.get("latest_event_id")) <= MAX_INT
        or type(payload.get("truncated")) is not bool
        or (
            root_definition_id is not None
            and (
                not _valid_definition_id(root_definition_id)
                or type(root_revision) is not int
                or root_revision < 1
            )
        )
        or (root_definition_id is None and root_revision is not None)
        or (root_definition_id is not None and type(root_revision) is not int)
    ):
        return None
    reason = _optional_reason(payload.get("coverage_reason"))
    execution_reason = _optional_reason(payload.get("execution_coverage_reason"))
    if reason is False or execution_reason is False:
        return None
    strict_metadata = _strict_metadata(payload)
    if strict_metadata is None:
        return None
    if strict_metadata.get("run_format_version") not in {None, 2, 3}:
        return None
    if "contract_version" in strict_metadata and cast(int, strict_metadata["contract_version"]) < 1:
        return None
    diagnostic_coverage = payload.get("diagnostic_coverage", "unavailable")
    diagnostic_reason_value = payload.get("diagnostic_coverage_reason")
    diagnostic_reason = (
        "truncated"
        if diagnostic_reason_value == "truncated"
        else _optional_reason(diagnostic_reason_value)
    )
    diagnostics_truncated = payload.get("diagnostics_truncated", False)
    diagnostics_value = payload.get("diagnostics", [])
    diagnostics = _workflow_diagnostics(diagnostics_value)
    if (
        type(diagnostic_coverage) is not str
        or diagnostic_coverage not in {"available", "partial", "unavailable"}
        or diagnostic_reason is False
        or type(diagnostics_truncated) is not bool
        or diagnostics is None
        or (diagnostic_coverage == "unavailable" and diagnostics)
    ):
        return None

    reason_only = version is None and coverage == "unavailable"
    nodes_value = payload.get("nodes", [] if reason_only else None)
    edges_value = payload.get("edges", [] if reason_only else None)
    if (
        not isinstance(nodes_value, list)
        or len(nodes_value) > MAX_STATIC_NODES
        or not isinstance(edges_value, list)
        or len(edges_value) > MAX_STATIC_EDGES
    ):
        return None
    nodes = _static_nodes(nodes_value)
    if nodes is None:
        return None
    edges = _static_edges(edges_value, {item.node_id for item in nodes})
    if edges is None:
        return None
    counts_value = payload.get("counts")
    if counts_value is None and reason_only:
        counts_value = {
            "nodes": len(nodes_value),
            "edges": len(edges_value),
            "executions": 0,
        }
    if not isinstance(counts_value, Mapping) or any(
        type(counts_value.get(key)) is not int
        or not 0 <= cast(int, counts_value.get(key)) <= MAX_INT
        for key in ("nodes", "edges", "executions")
    ):
        return None

    scopes_value = payload.get("execution_scopes", [] if reason_only else None)
    attempts_value = payload.get("attempts", [] if reason_only else None)
    occurrences_value = payload.get("node_executions", [] if reason_only else None)
    agents_value = payload.get("agent_invocations", [] if reason_only else None)
    checkpoints_value = payload.get("checkpoint_operations", [] if reason_only else None)
    if (
        not isinstance(scopes_value, list)
        or len(scopes_value) > MAX_SCOPES
        or not isinstance(attempts_value, list)
        or len(attempts_value) > MAX_ATTEMPTS
        or not isinstance(occurrences_value, list)
        or len(occurrences_value) > MAX_NODE_OCCURRENCES
        or not isinstance(agents_value, list)
        or len(agents_value) > MAX_AGENT_INVOCATIONS
        or not isinstance(checkpoints_value, list)
        or len(checkpoints_value) > MAX_CHECKPOINT_OPERATIONS
    ):
        return None

    scopes = _execution_scopes(scopes_value, cast(str, run_id), root_definition_id, root_revision)
    if scopes is None:
        return None
    scope_by_execution = {item.identity.execution_id: item for item in scopes}
    if len(scope_by_execution) != len(scopes):
        return None
    if _has_scope_cycle(scope_by_execution):
        return None
    for item in scopes:
        if item.parent is None:
            continue
        known_parent = scope_by_execution.get(item.parent.execution_id)
        if known_parent is not None and (
            known_parent.identity.workflow_id != item.parent.workflow_id
            or known_parent.identity.definition_id != item.parent.definition_id
            or known_parent.identity.definition_revision != item.parent.definition_revision
        ):
            return None
    if scopes:
        roots = [item for item in scopes if item.kind == "root"]
        if len(roots) != 1:
            return None
        root = roots[0]
        if (
            root.identity.execution_id != run_id
            or root.identity.workflow_id != workflow_id
            or (
                root_definition_id is not None
                and (
                    root.identity.definition_id != root_definition_id
                    or root.identity.definition_revision != root_revision
                )
            )
        ):
            return None
    attempts = _execution_attempts(attempts_value, cast(str, run_id), scope_by_execution)
    if attempts is None:
        return None
    attempt_by_id = {item.attempt_id: item for item in attempts}
    if len(attempt_by_id) != len(attempts):
        return None
    attempt_identities = {key: item.identity for key, item in attempt_by_id.items()}
    occurrences = _node_occurrences(
        occurrences_value,
        cast(str, run_id),
        scope_by_execution,
        attempt_identities,
    )
    agents = _agent_invocations(agents_value, cast(str, run_id), scope_by_execution)
    checkpoints = _checkpoint_operations(checkpoints_value, cast(str, run_id), scope_by_execution)
    if occurrences is None or agents is None or checkpoints is None:
        return None

    journal_summary = _journal_summary(payload.get("journal_summary"))
    if journal_summary is None:
        return None
    checkpoint_summary = _checkpoint_summary(payload.get("checkpoint_summary"))
    if payload.get("checkpoint_summary") is not None and checkpoint_summary is None:
        return None
    count_values = payload.get("record_counts")
    if reason_only:
        normalized_counts = dict(count_values) if isinstance(count_values, Mapping) else {}
        for name, total_name, returned_value in (
            ("nodes", "nodes", len(nodes)),
            ("edges", "edges", len(edges)),
        ):
            if name not in normalized_counts:
                total = cast(int, counts_value[total_name])
                normalized_counts[name] = {
                    "total": total,
                    "returned": returned_value,
                    "truncated": returned_value < total,
                }
        count_values = normalized_counts
    record_counts = _record_counts(
        count_values,
        {
            "execution_scopes": len(scopes),
            "attempts": len(attempts),
            "node_executions": len(occurrences),
            "agent_invocations": len(agents),
            "checkpoint_operations": len(checkpoints),
            "nodes": len(nodes),
            "edges": len(edges),
        },
    )
    if record_counts is None:
        return None
    if any(count.truncated for _name, count in record_counts) and not payload["truncated"]:
        return None

    orphaned_scope_count = sum(
        1
        for item in scopes
        if item.parent is not None and item.parent.execution_id not in scope_by_execution
    )
    orphaned_attempt_count = sum(
        item.identity.execution_id not in scope_by_execution for item in attempts
    )
    orphaned_occurrence_count = sum(
        item.identity.execution_id not in scope_by_execution or item.attempt_id not in attempt_by_id
        for item in occurrences
    )

    return WorkflowExecutionSnapshot(
        workflow_id=workflow_id,
        run_id=cast(str, run_id),
        snapshot_version=version,
        workflow_status=workflow_status,
        coverage=coverage,
        coverage_reason=cast(str | None, reason),
        execution_coverage=execution_coverage,
        execution_coverage_reason=cast(str | None, execution_reason),
        latest_event_id=cast(int, payload["latest_event_id"]),
        root_definition_id=cast(str | None, root_definition_id),
        root_definition_revision=cast(int | None, root_revision),
        strict_metadata=tuple(sorted(strict_metadata.items())),
        truncated=cast(bool, payload["truncated"]),
        nodes=nodes,
        edges=edges,
        scopes=scopes,
        attempts=attempts,
        occurrences=occurrences,
        agent_invocations=agents,
        checkpoint_operations=checkpoints,
        journal_summary=journal_summary,
        checkpoint_summary=checkpoint_summary,
        diagnostic_coverage=diagnostic_coverage,
        diagnostic_coverage_reason=cast(str | None, diagnostic_reason),
        diagnostics=diagnostics,
        diagnostics_truncated=diagnostics_truncated,
        record_counts=record_counts,
        orphaned_scope_count=orphaned_scope_count,
        orphaned_attempt_count=orphaned_attempt_count,
        orphaned_occurrence_count=orphaned_occurrence_count,
    )


def normalize_execution_events_page(
    snapshot: WorkflowExecutionSnapshot, after_id: int, payload: object
) -> ExecutionEventPage | None:
    if (
        not isinstance(payload, Mapping)
        or type(after_id) is not int
        or not 0 <= after_id <= MAX_INT
    ):
        return None
    events_value = payload.get("events")
    next_after_id = payload.get("next_after_id")
    latest_event_id = payload.get("latest_event_id")
    has_more = payload.get("has_more")
    truncated = payload.get("truncated")
    retry_pending = payload.get("retry_pending")
    reset_required = payload.get("reset_required")
    retry_after_value = payload.get("retry_after_id")
    if (
        type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 2
        or payload.get("workflow_id") != snapshot.workflow_id
        or payload.get("run_id") != snapshot.run_id
        or not isinstance(events_value, list)
        or len(events_value) > MAX_EVENT_PAGE
        or type(next_after_id) is not int
        or not 0 <= next_after_id <= MAX_INT
        or type(latest_event_id) is not int
        or not 0 <= latest_event_id <= MAX_INT
        or type(has_more) is not bool
        or type(truncated) is not bool
        or type(retry_pending) is not bool
        or type(reset_required) is not bool
        or (retry_after_value is not None and type(retry_after_value) is not int)
    ):
        return None
    coverage = payload.get("coverage")
    if not isinstance(coverage, str) or coverage not in _COVERAGE:
        return None
    reason = _optional_reason(payload.get("coverage_reason"))
    if reason is False:
        return None
    summary = _journal_summary(payload.get("journal_summary"))
    if summary is None:
        return None
    retry_from_value = payload.get("retry_from_event_id")
    retry_from = None
    if retry_from_value is not None:
        if type(retry_from_value) is not int or not 1 <= retry_from_value <= MAX_INT:
            return None
        retry_from = retry_from_value

    reset_after: int | None = None
    if reset_required:
        if (
            type(retry_after_value) is not int
            or not 0 <= retry_after_value < after_id
            or events_value
            or next_after_id != after_id
            or has_more
            or not retry_pending
        ):
            return None
        reset_after = retry_after_value
    elif retry_after_value is not None:
        return None
    elif next_after_id < after_id:
        return None
    if not events_value and next_after_id != after_id:
        return None
    if events_value and next_after_id <= after_id:
        return None
    if coverage != "unavailable" and latest_event_id < next_after_id:
        return None

    scopes = {item.identity.execution_id: item.identity for item in snapshot.scopes}
    attempts = {item.attempt_id: item.identity for item in snapshot.attempts}
    normalized: list[ExecutionEvent] = []
    previous_id = after_id
    for raw in events_value:
        event = _event_record(raw, snapshot.run_id)
        if event is None or event.event_id <= previous_id or event.event_id > next_after_id:
            return None
        previous_id = event.event_id
        known_scope = scopes.get(event.scope.execution_id)
        if known_scope is not None and known_scope != event.scope:
            return None
        known_attempt = attempts.get(event.attempt_id)
        if known_attempt is not None and known_attempt != event.scope:
            return None
        normalized.append(event)
    if normalized and normalized[-1].event_id != next_after_id:
        return None
    if retry_pending and has_more:
        return None
    return ExecutionEventPage(
        events=tuple(normalized),
        next_after_id=next_after_id,
        latest_event_id=latest_event_id,
        has_more=has_more,
        truncated=truncated,
        coverage=coverage,
        coverage_reason=cast(str | None, reason),
        journal_summary=summary,
        retry_pending=retry_pending,
        reset_required=reset_required,
        retry_after_id=reset_after,
        retry_from_event_id=retry_from,
    )


def normalize_definition_graph(
    definition_id: str, revision: int, payload: object
) -> DefinitionStaticGraph | None:
    """Keep allowlisted static fields; discard definition source values."""
    if (
        not _valid_definition_id(definition_id)
        or type(revision) is not int
        or revision < 1
        or not isinstance(payload, Mapping)
        or payload.get("definition_id") != definition_id
        or type(payload.get("revision")) is not int
        or payload.get("revision") != revision
    ):
        return None
    graph = payload.get("graph")
    if not isinstance(graph, Mapping) or type(graph.get("schema_version")) is not int:
        return None
    if graph.get("schema_version") != 1:
        return None
    nodes_value = graph.get("nodes")
    edges_value = graph.get("edges")
    if (
        not isinstance(nodes_value, list)
        or len(nodes_value) > MAX_STATIC_NODES
        or not isinstance(edges_value, list)
        or len(edges_value) > MAX_STATIC_EDGES
    ):
        return None
    nodes = _static_nodes(nodes_value, read_definition_loop_metadata=True)
    if nodes is None:
        return None
    scope_owners = _definition_scope_owners(graph.get("scopes"), {node.node_id for node in nodes})
    nodes = tuple(replace(node, child_scope=scope_owners.get(node.node_id)) for node in nodes)
    edges = _static_edges(edges_value, {item.node_id for item in nodes})
    if edges is None:
        return None
    return DefinitionStaticGraph(definition_id, revision, nodes, edges)


def _execution_scopes(
    value: list[Any],
    run_id: str,
    root_definition_id: object,
    root_revision: object,
) -> tuple[ExecutionScope, ...] | None:
    result: list[ExecutionScope] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        identity = _execution_identity(raw, run_id)
        kind = raw.get("kind")
        state = raw.get("state")
        if identity is None or not isinstance(kind, str) or kind not in {"root", "child"}:
            return None
        layout_pin = _execution_layout_pin(raw)
        if identity.execution_id in seen:
            return None
        seen.add(identity.execution_id)
        if kind == "root":
            native_status = raw.get("native_status")
            if (
                identity.execution_id != run_id
                or state is not None
                or raw.get("parent") is not None
                or (root_definition_id is not None and identity.definition_id != root_definition_id)
                or (root_revision is not None and identity.definition_revision != root_revision)
                or (
                    native_status is not None
                    and (
                        not isinstance(native_status, str)
                        or native_status
                        not in {
                            "PENDING",
                            "ENQUEUED",
                            "RUNNING",
                            "SUCCESS",
                            "ERROR",
                            "CANCELLED",
                        }
                    )
                )
            ):
                return None
        elif not isinstance(state, str) or state not in _CHILD_STATES:
            return None
        else:
            native_status = None
        created_at = _optional_timestamp(raw.get("created_at"))
        receipt_at = _optional_timestamp(raw.get("receipt_created_at"))
        if created_at is False or receipt_at is False:
            return None
        parent = _parent_link(raw.get("parent")) if kind == "child" else None
        if kind == "child" and (parent is None or isinstance(parent, bool)):
            return None
        result.append(
            ExecutionScope(
                identity,
                kind,
                state,
                created_at,
                receipt_at,
                cast(ParentLink | None, parent),
                native_status,
                layout_pin,
            )
        )
    return tuple(result)


def _execution_layout_pin(raw: Mapping[str, Any]) -> ExecutionLayoutPin | None:
    if "layout_pin" not in raw:
        return None
    value = raw.get("layout_pin")
    if (
        isinstance(value, Mapping)
        and value.get("state") == "pinned"
        and set(value) == {"state", "layout_revision"}
        and type(value.get("layout_revision")) is int
        and 0 <= cast(int, value.get("layout_revision")) <= MAX_INT
    ):
        return ExecutionLayoutPin("pinned", cast(int, value.get("layout_revision")))
    if (
        isinstance(value, Mapping)
        and value.get("state") == "unavailable"
        and set(value) == {"state"}
    ):
        return ExecutionLayoutPin("unavailable")
    return ExecutionLayoutPin("unavailable")


def _execution_attempts(
    value: list[Any], run_id: str, scopes: Mapping[str, ExecutionScope]
) -> tuple[ExecutionAttempt, ...] | None:
    result: list[ExecutionAttempt] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        attempt_id = raw.get("attempt_id")
        identity_value = raw.get("identity")
        if not _valid_id(attempt_id) or not isinstance(identity_value, Mapping):
            return None
        identity = _execution_identity(identity_value, run_id)
        state = raw.get("state")
        created = _timestamp(raw.get("created_at"))
        last_sequence = raw.get("last_sequence")
        event_count = raw.get("event_count")
        if (
            identity is None
            or not isinstance(state, str)
            or state not in _ATTEMPT_STATES
            or created is None
            or type(last_sequence) is not int
            or not 0 <= last_sequence <= MAX_INT
            or type(event_count) is not int
            or not 0 <= event_count <= MAX_INT
        ):
            return None
        scope = scopes.get(identity.execution_id)
        if scope is not None and scope.identity != identity:
            return None
        result.append(
            ExecutionAttempt(
                cast(str, attempt_id),
                identity,
                state,
                created,
                last_sequence,
                event_count,
            )
        )
    return tuple(result)


def _node_occurrences(
    value: list[Any],
    run_id: str,
    scopes: Mapping[str, ExecutionScope],
    attempts: Mapping[str, ExecutionIdentity],
) -> tuple[NodeOccurrence, ...] | None:
    result: list[NodeOccurrence] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        identity = _execution_identity(raw, run_id)
        pointer = raw.get("node_pointer")
        vector = _iteration_vector(raw.get("iteration_vector"))
        attempt_id = raw.get("attempt_id")
        ordinal = raw.get("task_ordinal")
        state = raw.get("observed_state")
        started_id = raw.get("started_event_id")
        started_at = _timestamp(raw.get("started_at"))
        if (
            identity is None
            or not _valid_pointer(pointer)
            or vector is None
            or not _valid_id(attempt_id)
            or type(ordinal) is not int
            or not 0 <= ordinal <= MAX_INT
            or not isinstance(state, str)
            or state not in _OCCURRENCE_STATES
            or type(started_id) is not int
            or not 1 <= started_id <= MAX_INT
            or started_at is None
            or any(
                type(raw.get(name)) is not bool
                for name in (
                    "observed_started",
                    "observed_completed",
                    "observed_failed",
                    "observed_controlled",
                )
            )
        ):
            return None
        flags = {
            "observed_started": True,
            "observed_completed": state == "observed_completed",
            "observed_failed": state == "observed_failed",
            "observed_controlled": state == "observed_controlled",
        }
        if any(raw.get(name) is not expected for name, expected in flags.items()):
            return None
        terminal_id = raw.get("terminal_event_id")
        terminal_at_value = raw.get("terminal_observed_at")
        if state == "observed_started":
            if terminal_id is not None or terminal_at_value is not None:
                return None
            terminal_at = None
        else:
            terminal_at = _timestamp(terminal_at_value)
            if (
                type(terminal_id) is not int
                or not started_id <= terminal_id <= MAX_INT
                or terminal_at is None
            ):
                return None
        operation = _optional_enum(raw.get("operation"), _OPERATIONS)
        failure = _optional_enum(raw.get("failure_phase"), _FAILURE_PHASES)
        control = _optional_enum(raw.get("control_kind"), _CONTROL_KINDS)
        target = _optional_pointer(raw.get("target_loop_pointer"))
        propagated = raw.get("propagated")
        if (
            operation is False
            or failure is False
            or control is False
            or target is False
            or (propagated is not None and type(propagated) is not bool)
            or (state == "observed_failed" and failure is None)
            or (state == "observed_controlled" and control is None)
        ):
            return None
        scope = scopes.get(identity.execution_id)
        known_attempt = attempts.get(cast(str, attempt_id))
        if (scope is not None and scope.identity != identity) or (
            known_attempt is not None and known_attempt != identity
        ):
            return None
        result.append(
            NodeOccurrence(
                identity,
                cast(str, pointer),
                vector,
                cast(str, attempt_id),
                ordinal,
                state,
                started_id,
                started_at,
                terminal_id,
                terminal_at,
                cast(str | None, operation),
                cast(str | None, failure),
                cast(str | None, control),
                cast(str | None, target),
                propagated,
            )
        )
    return tuple(result)


def _agent_invocations(
    value: list[Any], run_id: str, scopes: Mapping[str, ExecutionScope]
) -> tuple[AgentInvocation, ...] | None:
    result: list[AgentInvocation] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        identity = _execution_identity(raw, run_id)
        pointer = raw.get("node_pointer")
        vector = _iteration_vector(raw.get("iteration_vector"))
        invocation_id = raw.get("invocation_id")
        operation = raw.get("operation")
        dispatch = raw.get("dispatch_state")
        result_status = raw.get("result_status")
        created_ms = raw.get("created_ms")
        agent_thread_id = raw.get("agent_thread_id")
        agent_turn_id = raw.get("agent_turn_id")
        agent_state = raw.get("agent_state", "unknown")
        if (
            identity is None
            or not _valid_pointer(pointer)
            or vector is None
            or not _valid_id(invocation_id)
            or not isinstance(operation, str)
            or operation not in _AGENT_OPERATIONS
            or not isinstance(dispatch, str)
            or dispatch not in _AGENT_DISPATCH
            or (
                result_status is not None
                and (not isinstance(result_status, str) or result_status not in _AGENT_RESULTS)
            )
            or (created_ms is not None and (type(created_ms) is not int or created_ms < 0))
            or ((agent_thread_id is None) != (agent_turn_id is None))
            or (agent_thread_id is not None and not _valid_id(agent_thread_id))
            or (agent_turn_id is not None and not _valid_id(agent_turn_id))
            or not isinstance(agent_state, str)
            or agent_state
            not in {
                "in_progress",
                "needs_approval",
                "needs_input",
                "completed",
                "failed",
                "interrupted",
                "timed_out",
                "unknown",
            }
        ):
            return None
        scope = scopes.get(identity.execution_id)
        if scope is not None and scope.identity != identity:
            return None
        result.append(
            AgentInvocation(
                identity,
                cast(str, pointer),
                vector,
                cast(str, invocation_id),
                operation,
                dispatch,
                result_status,
                created_ms,
                agent_thread_id,
                agent_turn_id,
                agent_state,
            )
        )
    return tuple(result)


def _checkpoint_operations(
    value: list[Any], run_id: str, scopes: Mapping[str, ExecutionScope]
) -> tuple[CheckpointOperation, ...] | None:
    result: list[CheckpointOperation] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        identity = _execution_identity(raw, run_id)
        pointer = raw.get("node_pointer")
        vector = _iteration_vector(raw.get("iteration_vector"))
        kind = raw.get("operation_kind")
        phase = raw.get("phase")
        function_id = raw.get("function_id")
        operation = raw.get("operation")
        operation_ok = raw.get("operation_ok")
        if (
            identity is None
            or not _valid_pointer(pointer)
            or vector is None
            or raw.get("source") != "dbos_checkpoint"
            or not isinstance(kind, str)
            or kind not in _CHECKPOINT_KINDS
            or not isinstance(phase, str)
            or phase not in _CHECKPOINT_PHASES
            or raw.get("state") != "checkpoint_completed"
            or type(function_id) is not int
            or not 0 <= function_id <= MAX_INT
            or (
                operation is not None
                and (not isinstance(operation, str) or operation not in _OPERATIONS)
            )
            or (operation_ok is not None and type(operation_ok) is not bool)
        ):
            return None
        if (
            (kind == "pure_action" and phase != "action")
            or (kind == "git_observe" and phase != "observe")
            or (kind == "git_branch_inspect" and phase != "observe")
            or (
                kind in {"git_fetch", "git_branch_create", "git_branch_switch"}
                and phase not in {"prepare", "apply"}
            )
            or (kind == "git_worktree_prepare" and phase not in {"prepare", "apply"})
            or (kind == "command_execute" and phase not in {"prepare", "apply"})
        ):
            return None
        scope = scopes.get(identity.execution_id)
        if scope is not None and scope.identity != identity:
            return None
        result.append(
            CheckpointOperation(
                identity,
                cast(str, pointer),
                vector,
                kind,
                phase,
                function_id,
                operation,
                operation_ok,
            )
        )
    return tuple(result)


def _event_record(raw: object, run_id: str) -> ExecutionEvent | None:
    if not isinstance(raw, Mapping):
        return None
    event_id = raw.get("event_id")
    attempt_id = raw.get("attempt_id")
    sequence = raw.get("sequence")
    kind = raw.get("kind")
    observed_at = _timestamp(raw.get("observed_at"))
    scope_value = raw.get("scope")
    if (
        type(event_id) is not int
        or not 1 <= event_id <= MAX_INT
        or not _valid_id(attempt_id)
        or type(sequence) is not int
        or not 1 <= sequence <= MAX_INT
        or not isinstance(kind, str)
        or kind not in _EVENT_KINDS
        or observed_at is None
        or raw.get("source") != "node_observation"
        or not isinstance(scope_value, Mapping)
    ):
        return None
    scope = _execution_identity(scope_value, run_id)
    if scope is None:
        return None
    node_pointer_value = raw.get("node_pointer")
    vector_value = raw.get("iteration_vector")
    ordinal_value = raw.get("task_ordinal")
    if kind in _ATTEMPT_MARKERS:
        if any(key in raw for key in ("node_pointer", "iteration_vector", "task_ordinal")):
            return None
        node_pointer = None
        vector = None
        ordinal = None
    else:
        vector = _iteration_vector(vector_value)
        if (
            not _valid_pointer(node_pointer_value)
            or vector is None
            or type(ordinal_value) is not int
            or not 0 <= ordinal_value <= MAX_INT
        ):
            return None
        node_pointer = cast(str, node_pointer_value)
        ordinal = ordinal_value
    operation = _optional_enum(raw.get("operation"), _OPERATIONS)
    failure = _optional_enum(raw.get("failure_phase"), _FAILURE_PHASES)
    branch = _optional_enum(raw.get("branch_class"), _BRANCH_CLASSES)
    loop_mode = _optional_enum(raw.get("loop_mode"), _LOOP_MODES)
    control = _optional_enum(raw.get("control_kind"), _CONTROL_KINDS)
    termination = _optional_enum(raw.get("termination"), _TERMINATIONS)
    target_node = _optional_pointer(raw.get("target_node_pointer"))
    target_loop = _optional_pointer(raw.get("target_loop_pointer"))
    case_index = raw.get("case_index")
    propagated = raw.get("propagated")
    if (
        operation is False
        or failure is False
        or branch is False
        or loop_mode is False
        or control is False
        or termination is False
        or target_node is False
        or target_loop is False
        or (
            case_index is not None
            and (type(case_index) is not int or not 0 <= case_index <= 10_000)
        )
        or (propagated is not None and type(propagated) is not bool)
        or (kind == "task_failed" and failure is None)
        or (kind == "task_controlled" and control is None)
        or (kind == "branch_selected" and branch is None)
        or (kind == "loop_terminated" and termination is None)
        or (
            kind in {"iteration_started", "iteration_completed", "iteration_controlled"}
            and loop_mode is None
        )
    ):
        return None
    return ExecutionEvent(
        event_id,
        cast(str, attempt_id),
        sequence,
        kind,
        observed_at,
        scope,
        node_pointer,
        vector,
        ordinal,
        cast(str | None, operation),
        cast(str | None, failure),
        cast(str | None, branch),
        case_index,
        cast(str | None, target_node),
        cast(str | None, loop_mode),
        cast(str | None, control),
        cast(str | None, target_loop),
        cast(str | None, termination),
        propagated,
    )


def _static_nodes(
    value: list[Any], *, read_definition_loop_metadata: bool = False
) -> tuple[StaticNode, ...] | None:
    result: list[StaticNode] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        node_id = raw.get("node_id")
        operation = raw.get("operation")
        parent_scope = raw.get("parent_scope")
        order = raw.get("order")
        task_name = raw.get("task_name")
        definition_display_name = raw.get("definition_display_name")
        if (
            not _valid_pointer(node_id)
            or cast(str, node_id).startswith("@scope:")
            or node_id in seen
            or not isinstance(operation, str)
            or _OPERATION.fullmatch(operation) is None
            or not isinstance(parent_scope, str)
            or not _bounded_text(parent_scope, MAX_POINTER_BYTES)
            or type(order) is not int
            or not 0 <= order <= MAX_INT
            or ("task_name" in raw and type(task_name) is not str)
            or ("definition_display_name" in raw and type(definition_display_name) is not str)
        ):
            return None
        seen.add(cast(str, node_id))
        result.append(
            StaticNode(
                cast(str, node_id),
                operation,
                parent_scope,
                order,
                cast(str | None, task_name),
                cast(str | None, definition_display_name),
                _definition_loop_mode(raw) if read_definition_loop_metadata else None,
            )
        )
    return tuple(result)


def _definition_loop_mode(raw: Mapping[str, Any]) -> str | None:
    attributes = raw.get("attributes")
    metadata = attributes.get("metadata") if isinstance(attributes, Mapping) else None
    loop = metadata.get("codexbridge-loop") if isinstance(metadata, Mapping) else None
    mode = loop.get("mode") if isinstance(loop, Mapping) else None
    return mode if isinstance(mode, str) and mode in _LOOP_MODES else None


def _static_edges(value: list[Any], node_ids: set[str]) -> tuple[StaticEdge, ...] | None:
    result: list[StaticEdge] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        source = raw.get("source")
        target = raw.get("target")
        kind = raw.get("kind")
        label = raw.get("label")
        if (
            not _valid_graph_endpoint(source)
            or not _valid_graph_endpoint(target)
            or not isinstance(kind, str)
            or kind not in _EDGE_KINDS
            or (source not in node_ids and not _is_virtual_pointer(source))
            or (target not in node_ids and not _is_virtual_pointer(target))
            or (
                label is not None and (not isinstance(label, str) or not _bounded_text(label, 2048))
            )
        ):
            return None
        result.append(StaticEdge(cast(str, source), cast(str, target), kind, label))
    return tuple(result)


def _definition_scope_owners(value: object, node_ids: set[str]) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    result: dict[str, str] = {}
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        scope_pointer = raw.get("scope_pointer")
        owner_node = raw.get("owner_node")
        if (
            isinstance(scope_pointer, str)
            and _valid_pointer(scope_pointer)
            and isinstance(owner_node, str)
            and owner_node in node_ids
        ):
            result[owner_node] = scope_pointer
    return result


def project_static_loop_edges(
    nodes: Sequence[StaticNode], edges: Sequence[StaticEdge]
) -> tuple[StaticEdge, ...]:
    """Expand the generic static scope edges into the definition graph loop routes."""
    loop_specs: list[tuple[StaticNode, str, str]] = []
    for node in nodes:
        mode = node.loop_mode if node.loop_mode in _LOOP_MODES else node.operation
        if mode not in _LOOP_MODES:
            continue
        child_scope = node.child_scope
        if child_scope is None:
            entry_edge = next(
                (
                    edge
                    for edge in edges
                    if edge.source == node.node_id
                    and edge.kind in {"scope_entry", "loop_body"}
                    and edge.target.startswith("@scope:")
                    and edge.target.endswith(":entry")
                ),
                None,
            )
            if entry_edge is not None:
                child_scope = entry_edge.target.removeprefix("@scope:").removesuffix(":entry")
        if child_scope is not None:
            loop_specs.append((node, mode, child_scope))
    if not loop_specs:
        return tuple(edges)

    loop_by_entry = {
        (node.node_id, f"@scope:{child_scope}:entry"): (node, mode, child_scope)
        for node, mode, child_scope in loop_specs
    }
    loop_by_exit = {
        f"@scope:{child_scope}:exit": (node, mode, child_scope)
        for node, mode, child_scope in loop_specs
    }
    projected: list[StaticEdge] = []
    continuations: dict[str, list[StaticEdge]] = {scope: [] for _, _, scope in loop_specs}
    for edge in edges:
        loop_body = loop_by_entry.get((edge.source, edge.target))
        if loop_body is not None and edge.kind == "scope_entry":
            projected.append(StaticEdge(edge.source, edge.target, "loop_body", edge.label))
            continue
        loop_exit = loop_by_exit.get(edge.source)
        if loop_exit is not None and edge.kind == "scope_return":
            _node, mode, child_scope = loop_exit
            continuations[child_scope].append(edge)
            label = (
                "until condition or limit" if mode == "repeat-until" else edge.label or "continue"
            )
            projected.append(StaticEdge(edge.source, edge.target, "loop_exit", label))
            continue
        projected.append(edge)

    for node, mode, child_scope in loop_specs:
        exit_id = f"@scope:{child_scope}:exit"
        continuation_edges = continuations[child_scope]
        body_nodes = sorted(
            (item for item in nodes if item.parent_scope == child_scope),
            key=lambda item: (item.order, item.node_id),
        )
        if body_nodes:
            first_body = body_nodes[0].node_id
            last_body = body_nodes[-1].node_id
            projected.append(StaticEdge(last_body, first_body, "loop_repeat", "next iteration"))
            projected.append(
                StaticEdge(
                    exit_id,
                    first_body,
                    "loop_repeat",
                    "until condition is false" if mode == "repeat-until" else "repeat",
                )
            )
        for continuation in continuation_edges:
            if mode != "repeat-until":
                projected.append(
                    StaticEdge(node.node_id, continuation.target, "loop_exit", "zero iterations")
                )
    return tuple(projected)


def _record_counts(
    value: object, returned_values: Mapping[str, int]
) -> tuple[tuple[str, RecordCount], ...] | None:
    if not isinstance(value, Mapping):
        return None
    result: list[tuple[str, RecordCount]] = []
    for name in _RECORD_NAMES:
        raw = value.get(name)
        if not isinstance(raw, Mapping):
            return None
        total = raw.get("total")
        returned = raw.get("returned")
        truncated = raw.get("truncated")
        if (
            type(total) is not int
            or not 0 <= total <= MAX_INT
            or type(returned) is not int
            or returned != returned_values[name]
            or not 0 <= returned <= total
            or type(truncated) is not bool
            or truncated is not (returned < total)
        ):
            return None
        result.append((name, RecordCount(total, returned, truncated)))
    return tuple(result)


def _journal_summary(value: object) -> JournalSummary | None:
    if not isinstance(value, Mapping):
        return None
    schema = value.get("schema_version")
    coverage = value.get("coverage")
    reasons = value.get("reason_codes")
    numeric_names = (
        "observed_attempt_count",
        "accepted_attempt_count",
        "excluded_attempt_count",
        "observed_event_count",
        "accepted_event_count",
        "excluded_event_count",
        "open_attempt_count",
        "latest_event_id",
    )
    if (
        (schema is not None and (type(schema) is not int or schema not in {1, 2}))
        or not isinstance(coverage, str)
        or coverage not in _EXECUTION_COVERAGE
        or not isinstance(reasons, list)
        or any(not isinstance(item, str) or item not in _REASON_CODES for item in reasons)
        or any(
            type(value.get(name)) is not int or not 0 <= cast(int, value.get(name)) <= MAX_INT
            for name in numeric_names
        )
    ):
        return None
    retry_from = value.get("retry_from_event_id")
    if retry_from is not None and (type(retry_from) is not int or not 1 <= retry_from <= MAX_INT):
        return None
    if cast(int, value["accepted_attempt_count"]) + cast(
        int, value["excluded_attempt_count"]
    ) > cast(int, value["observed_attempt_count"]):
        return None
    if cast(int, value["accepted_event_count"]) + cast(int, value["excluded_event_count"]) > cast(
        int, value["observed_event_count"]
    ):
        return None
    return JournalSummary(
        schema_version=schema,
        coverage=coverage,
        reason_codes=tuple(reasons),
        observed_attempt_count=value["observed_attempt_count"],
        accepted_attempt_count=value["accepted_attempt_count"],
        excluded_attempt_count=value["excluded_attempt_count"],
        observed_event_count=value["observed_event_count"],
        accepted_event_count=value["accepted_event_count"],
        excluded_event_count=value["excluded_event_count"],
        open_attempt_count=value["open_attempt_count"],
        latest_event_id=value["latest_event_id"],
        retry_from_event_id=retry_from,
    )


def _checkpoint_summary(value: object) -> CheckpointSummary | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return None
    names = (
        "checkpoint_count",
        "completed_count",
        "invalid_count",
        "opaque_count",
        "unsupported_count",
        "duplicate_count",
        "oversized_count",
        "truncated_count",
    )
    if any(
        type(value.get(name)) is not int or not 0 <= cast(int, value.get(name)) <= MAX_INT
        for name in names
    ):
        return None
    if type(value.get("available")) is not bool:
        return None
    return CheckpointSummary(
        checkpoint_count=value["checkpoint_count"],
        completed_count=value["completed_count"],
        invalid_count=value["invalid_count"],
        opaque_count=value["opaque_count"],
        unsupported_count=value["unsupported_count"],
        duplicate_count=value["duplicate_count"],
        oversized_count=value["oversized_count"],
        truncated_count=value["truncated_count"],
        available=value["available"],
    )


def _execution_identity(value: Mapping[str, Any], run_id: str) -> ExecutionIdentity | None:
    root_run_id = value.get("root_run_id")
    execution_id = value.get("execution_id")
    workflow_id = value.get("workflow_id")
    definition_id = value.get("definition_id")
    revision = value.get("definition_revision")
    if (
        root_run_id != run_id
        or not _valid_id(execution_id)
        or not _valid_id(workflow_id)
        or not _valid_definition_id(definition_id)
        or type(revision) is not int
        or not 1 <= revision <= MAX_INT
    ):
        return None
    return ExecutionIdentity(
        run_id, cast(str, execution_id), cast(str, workflow_id), cast(str, definition_id), revision
    )


def _has_scope_cycle(scopes: Mapping[str, ExecutionScope]) -> bool:
    for execution_id in scopes:
        seen: set[str] = set()
        current = execution_id
        while current in scopes:
            if current in seen:
                return True
            seen.add(current)
            parent = scopes[current].parent
            if parent is None:
                break
            current = parent.execution_id
    return False


def _parent_link(value: object) -> ParentLink | None | bool:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return False
    execution_id = value.get("execution_id")
    workflow_id = value.get("workflow_id")
    definition_id = value.get("definition_id")
    revision = value.get("definition_revision")
    pointer = value.get("node_pointer")
    vector = _iteration_vector(value.get("iteration_vector"))
    invocation = value.get("invocation_sha256")
    if (
        not _valid_id(execution_id)
        or not _valid_id(workflow_id)
        or not _valid_definition_id(definition_id)
        or type(revision) is not int
        or not 1 <= revision <= MAX_INT
        or not _valid_pointer(pointer)
        or vector is None
        or not isinstance(invocation, str)
        or _SHA256.fullmatch(invocation) is None
    ):
        return False
    return ParentLink(
        cast(str, execution_id),
        cast(str, workflow_id),
        cast(str, definition_id),
        revision,
        cast(str, pointer),
        vector,
        invocation,
    )


def _strict_metadata(value: Mapping[str, Any]) -> dict[str, str | int] | None:
    allowed = {
        "run_format_version",
        "contract_version",
        "contract_sha256",
        "binding_digest",
        "reason_code",
    }
    result: dict[str, str | int] = {}
    for name in allowed:
        if name not in value or value[name] is None:
            continue
        item = value[name]
        if name in {"run_format_version", "contract_version"}:
            if type(item) is not int or not 1 <= item <= MAX_INT:
                return None
        elif name in {"contract_sha256", "binding_digest"}:
            if not isinstance(item, str) or _SHA256.fullmatch(item) is None:
                return None
        elif not isinstance(item, str) or item not in _REASON_CODES:
            return None
        result[name] = cast(str | int, item)
    return result


def _workflow_diagnostics(value: object) -> tuple[WorkflowDiagnostic, ...] | None:
    if not isinstance(value, list) or len(value) > 20:
        return None
    allowed = {
        "stage",
        "reason_code",
        "node_pointer",
        "execution_id",
        "workflow_id",
        "task_name",
        "binding_name",
        "failure_phase",
        "iteration_vector",
        "attempt_id",
        "source",
        "cause_id",
        "agent_thread_id",
        "agent_turn_id",
        "validator_keyword",
        "instance_path",
        "schema_path",
        "missing_attributes",
        "extra_attributes",
        "expected_type",
        "actual_type",
        "occurred_at",
    }
    name_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$", re.ASCII)

    def optional_identifier(item: Mapping[str, Any], key: str) -> str | None | bool:
        if key not in item or item[key] is None:
            return None
        return cast(str, item[key]) if _valid_id(item[key]) else False

    def optional_name(item: Mapping[str, Any], key: str) -> str | None | bool:
        if key not in item or item[key] is None:
            return None
        if type(item[key]) is not str or name_re.fullmatch(item[key]) is None:
            return False
        return cast(str, item[key])

    def optional_path(item: Mapping[str, Any], key: str) -> str | None | bool:
        if key not in item or item[key] is None:
            return None
        path = item[key]
        if type(path) is not str or len(path) > 512:
            return False
        return path if path == "" or _bounded_text(path, 512) else False

    def attributes(item: Mapping[str, Any], key: str) -> tuple[str, ...] | None | bool:
        if key not in item or item[key] is None:
            return ()
        values = item[key]
        if (
            not isinstance(values, list)
            or len(values) > 32
            or any(type(name) is not str or name_re.fullmatch(name) is None for name in values)
        ):
            return False
        normalized = tuple(sorted(set(values)))
        return normalized if list(normalized) == values else False

    result: list[WorkflowDiagnostic] = []
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) - allowed:
            return None
        stage = raw.get("stage")
        reason = raw.get("reason_code")
        if (
            type(stage) is not str
            or stage not in _DIAGNOSTIC_STAGES
            or type(reason) is not str
            or reason not in _DIAGNOSTIC_REASONS
        ):
            return None
        node = _optional_pointer(raw.get("node_pointer"))
        execution_id = optional_identifier(raw, "execution_id")
        workflow_id = optional_identifier(raw, "workflow_id")
        task_name = optional_name(raw, "task_name")
        binding_name = optional_name(raw, "binding_name")
        failure_phase = _optional_enum(raw.get("failure_phase"), _FAILURE_PHASES)
        vector_value = raw.get("iteration_vector")
        vector = None if vector_value is None else _iteration_vector(vector_value)
        attempt_id = optional_identifier(raw, "attempt_id")
        source = _optional_enum(raw.get("source"), _DIAGNOSTIC_SOURCES)
        thread_id = optional_identifier(raw, "agent_thread_id")
        turn_id = optional_identifier(raw, "agent_turn_id")
        keyword = _optional_enum(raw.get("validator_keyword"), _VALIDATOR_KEYWORDS)
        instance_path = optional_path(raw, "instance_path")
        schema_path = optional_path(raw, "schema_path")
        missing = attributes(raw, "missing_attributes")
        extra = attributes(raw, "extra_attributes")
        expected = raw.get("expected_type")
        actual = raw.get("actual_type")
        occurred = _optional_timestamp(raw.get("occurred_at"))
        cause_id = raw.get("cause_id")
        if (
            ("node_pointer" in raw and node is False)
            or execution_id is False
            or workflow_id is False
            or task_name is False
            or binding_name is False
            or failure_phase is False
            or (vector_value is not None and vector is None)
            or attempt_id is False
            or source is False
            or thread_id is False
            or turn_id is False
            or keyword is False
            or instance_path is False
            or schema_path is False
            or missing is False
            or extra is False
            or (
                expected is not None
                and (
                    type(expected) is not str
                    or any(part not in _JSON_TYPES for part in expected.split("|"))
                    or len(expected.split("|")) > len(_JSON_TYPES)
                )
            )
            or (actual is not None and (type(actual) is not str or actual not in _JSON_TYPES))
            or occurred is False
            or (cause_id is not None and (type(cause_id) is not int or cause_id < 1))
        ):
            return None
        result.append(
            WorkflowDiagnostic(
                stage=stage,
                reason_code=reason,
                node_pointer=cast(str | None, node),
                task_name=cast(str | None, task_name),
                binding_name=cast(str | None, binding_name),
                failure_phase=cast(str | None, failure_phase),
                iteration_vector=vector,
                attempt_id=cast(str | None, attempt_id),
                execution_id=cast(str | None, execution_id),
                workflow_id=cast(str | None, workflow_id),
                source=cast(str | None, source),
                agent_thread_id=cast(str | None, thread_id),
                agent_turn_id=cast(str | None, turn_id),
                validator_keyword=cast(str | None, keyword),
                instance_path=cast(str | None, instance_path),
                schema_path=cast(str | None, schema_path),
                missing_attributes=cast(tuple[str, ...], missing),
                extra_attributes=cast(tuple[str, ...], extra),
                expected_type=expected,
                actual_type=actual,
                occurred_at=occurred,
            )
        )
    return tuple(result)


def _timestamp(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or any(ord(char) < 0x20 for char in value)
    ):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        return None
    return value


def _optional_timestamp(value: object) -> str | None | Literal[False]:
    if value is None:
        return None
    parsed = _timestamp(value)
    return parsed if parsed is not None else False


def _iteration_vector(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, list) or len(value) > MAX_VECTOR_LENGTH:
        return None
    if any(type(item) is not int or not 0 <= item <= MAX_INT for item in value):
        return None
    return tuple(cast(list[int], value))


def _valid_pointer(value: object) -> bool:
    return (
        isinstance(value, str)
        and _NODE_POINTER.fullmatch(value) is not None
        and _bounded_text(value, MAX_POINTER_BYTES)
    )


def _valid_graph_endpoint(value: object) -> bool:
    return _valid_pointer(value) or _is_virtual_pointer(value)


def _is_virtual_pointer(value: object) -> bool:
    return isinstance(value, str) and _VIRTUAL_POINTER.fullmatch(value) is not None


def _optional_pointer(value: object) -> str | None | bool:
    if value is None:
        return None
    return cast(str, value) if _valid_pointer(value) else False


def _valid_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_ID_LENGTH
        and _OPAQUE_ID.fullmatch(value) is not None
    )


def _valid_definition_id(value: object) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _bounded_text(value: str, max_bytes: int) -> bool:
    try:
        return len(value.encode("utf-8", errors="strict")) <= max_bytes and not any(
            ord(char) < 0x20 or ord(char) == 0x7F for char in value
        )
    except UnicodeEncodeError:
        return False


def _optional_reason(value: object) -> str | None | bool:
    if value is None:
        return None
    return value if isinstance(value, str) and value in _REASON_CODES else False


def _optional_enum(value: object, allowed: frozenset[str]) -> str | None | bool:
    if value is None:
        return None
    return value if isinstance(value, str) and value in allowed else False
