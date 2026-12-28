"""Private value-only structures for verified D6 child and Agent evidence."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from .d6_child_ledger import (
    ChildInvocationReceiptV1,
    ChildInvocationRecordV1,
    ChildInvocationTreeSnapshotV1,
)
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1

ChildEvidenceState = Literal[
    "prepared",
    "active",
    "failed",
    "awaiting_receipt",
    "receipt_verified",
]
CheckpointOperationKind = Literal[
    "pure_action",
    "git_observe",
    "git_fetch",
    "git_branch_inspect",
    "git_branch_create",
    "git_branch_switch",
    "git_worktree_prepare",
    "command_execute",
]
CheckpointPhase = Literal["action", "observe", "prepare", "apply"]
NodeObservationCoverage = Literal["partial", "unavailable"]
NodeObservationAttemptState = Literal["observed_returned", "observed_raised", "open"]
NodeObservationReason = Literal[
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
]


@dataclass(frozen=True, slots=True, repr=False)
class D6CheckpointOperationEvidenceV1:
    node_identity: D6NodeExecutionIdentityV1 = field(repr=False)
    source: Literal["dbos_checkpoint"] = field(repr=False)
    operation_kind: CheckpointOperationKind = field(repr=False)
    phase: CheckpointPhase = field(repr=False)
    state: Literal["checkpoint_completed"] = field(repr=False)
    function_id: int = field(repr=False)
    operation: str = field(repr=False)
    operation_ok: bool | None = field(repr=False)

    def __repr__(self) -> str:
        return f"D6CheckpointOperationEvidenceV1(kind={self.operation_kind!r})"


@dataclass(frozen=True, slots=True, repr=False)
class D6CheckpointEvidenceSummaryV1:
    checkpoint_count: int = field(repr=False)
    completed_count: int = field(repr=False)
    invalid_count: int = field(repr=False)
    opaque_count: int = field(repr=False)
    unsupported_count: int = field(repr=False)
    duplicate_count: int = field(repr=False)
    oversized_count: int = field(repr=False)
    truncated_count: int = field(repr=False)
    available: bool = field(default=True, repr=False)

    def __repr__(self) -> str:
        return (
            "D6CheckpointEvidenceSummaryV1("
            f"completed={self.completed_count}, invalid={self.invalid_count}, "
            f"opaque={self.opaque_count}, truncated={self.truncated_count})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class D6NodeObservationAttemptV1:
    attempt_id: str = field(repr=False)
    identity: D6ExecutionIdentityV1 = field(repr=False)
    created_at: str = field(repr=False)
    state: NodeObservationAttemptState = field(repr=False)
    last_sequence: int = field(repr=False)
    event_count: int = field(repr=False)

    def __repr__(self) -> str:
        return f"D6NodeObservationAttemptV1(state={self.state!r})"


@dataclass(frozen=True, slots=True, repr=False)
class D6NodeObservationEventV1:
    event_id: int = field(repr=False)
    attempt_id: str = field(repr=False)
    sequence: int = field(repr=False)
    kind: str = field(repr=False)
    observed_at: str = field(repr=False)
    node_identity: D6NodeExecutionIdentityV1 | None = field(repr=False)
    task_ordinal: int | None = field(repr=False)
    operation: str | None = field(repr=False)
    failure_phase: str | None = field(repr=False)
    branch_class: str | None = field(repr=False)
    case_index: int | None = field(repr=False)
    target_node_pointer: str | None = field(repr=False)
    loop_mode: str | None = field(repr=False)
    control_kind: str | None = field(repr=False)
    target_loop_pointer: str | None = field(repr=False)
    termination: str | None = field(repr=False)
    propagated: bool | None = field(repr=False)

    def __repr__(self) -> str:
        return f"D6NodeObservationEventV1(kind={self.kind!r}, event_id={self.event_id})"


@dataclass(frozen=True, slots=True, repr=False)
class D6NodeObservationJournalSummaryV1:
    schema_version: int | None = field(repr=False)
    coverage: NodeObservationCoverage = field(repr=False)
    reason_codes: tuple[NodeObservationReason, ...] = field(repr=False)
    observed_attempt_count: int = field(repr=False)
    accepted_attempt_count: int = field(repr=False)
    excluded_attempt_count: int = field(repr=False)
    observed_event_count: int = field(repr=False)
    accepted_event_count: int = field(repr=False)
    excluded_event_count: int = field(repr=False)
    open_attempt_count: int = field(repr=False)
    latest_event_id: int | None = field(repr=False)
    retry_from_event_id: int | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        return (
            "D6NodeObservationJournalSummaryV1("
            f"schema={self.schema_version!r}, coverage={self.coverage!r}, "
            f"accepted={self.accepted_event_count}, excluded={self.excluded_event_count})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class D6NodeObservationJournalEvidenceV1:
    summary: D6NodeObservationJournalSummaryV1 = field(repr=False)
    attempts: tuple[D6NodeObservationAttemptV1, ...] = field(repr=False)
    events: tuple[D6NodeObservationEventV1, ...] = field(repr=False)

    def __repr__(self) -> str:
        return (
            "D6NodeObservationJournalEvidenceV1("
            f"attempts={len(self.attempts)}, events={len(self.events)}, "
            f"coverage={self.summary.coverage!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class D6ExecutionIdentityV1:
    root_run_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    execution_id: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)

    def __repr__(self) -> str:
        return "D6ExecutionIdentityV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6NodeExecutionIdentityV1:
    root_run_id: str = field(repr=False)
    execution_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    node_pointer: str = field(repr=False)
    iteration_vector: tuple[int, ...] = field(repr=False)

    def __repr__(self) -> str:
        return "D6NodeExecutionIdentityV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6ChildParentLinkV1:
    parent_execution_id: str = field(repr=False)
    parent_workflow_id: str = field(repr=False)
    parent_definition_id: str = field(repr=False)
    parent_definition_revision: int = field(repr=False)
    node_pointer: str = field(repr=False)
    iteration_vector: tuple[int, ...] = field(repr=False)
    invocation_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "D6ChildParentLinkV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6ChildExecutionEvidenceV1:
    identity: D6ExecutionIdentityV1 = field(repr=False)
    parent: D6ChildParentLinkV1 = field(repr=False)
    state: ChildEvidenceState = field(repr=False)
    created_at: str = field(repr=False)
    receipt_created_at: str | None = field(repr=False)

    def __repr__(self) -> str:
        return f"D6ChildExecutionEvidenceV1(state={self.state!r})"


@dataclass(frozen=True, slots=True, repr=False)
class D6AgentInvocationEvidenceV1:
    node_identity: D6NodeExecutionIdentityV1 = field(repr=False)
    invocation_id: str = field(repr=False)
    operation: str = field(repr=False)
    dispatch_state: str = field(repr=False)
    result_status: str | None = field(repr=False)
    created_ms: int = field(repr=False)
    agent_thread_id: str | None = field(default=None, repr=False)
    agent_turn_id: str | None = field(default=None, repr=False)
    agent_state: str = field(default="unknown", repr=False)

    def __repr__(self) -> str:
        return "D6AgentInvocationEvidenceV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6ExecutionEvidenceV1:
    root: D6ExecutionIdentityV1 = field(repr=False)
    native_root_status: str | None = field(repr=False)
    children: tuple[D6ChildExecutionEvidenceV1, ...] = field(repr=False)
    agent_invocations: tuple[D6AgentInvocationEvidenceV1, ...] = field(repr=False)
    coverage: Literal["partial"] = field(repr=False)
    coverage_reason: str = field(repr=False)
    checkpoint_operations: tuple[D6CheckpointOperationEvidenceV1, ...] = field(
        default=(), repr=False
    )
    checkpoint_summary: D6CheckpointEvidenceSummaryV1 | None = field(default=None, repr=False)
    node_observations: D6NodeObservationJournalEvidenceV1 | None = field(
        default=None,
        repr=False,
    )

    def __repr__(self) -> str:
        return (
            "D6ExecutionEvidenceV1("
            f"children={len(self.children)}, agents={len(self.agent_invocations)}, "
            f"checkpoints={len(self.checkpoint_operations)}, "
            f"coverage={self.coverage!r})"
        )


@dataclass(slots=True, repr=False)
class _D6AgentEvidenceCollector:
    root_run_id: str = field(repr=False)
    _records: list[D6AgentInvocationEvidenceV1] = field(default_factory=list, repr=False)
    available: bool = True

    def append(
        self,
        *,
        execution_id: str,
        workflow_id: str,
        definition_id: str,
        definition_revision: int,
        node_pointer: str,
        iteration_vector: tuple[int, ...],
        invocation_id: str,
        operation: str,
        dispatch_state: str,
        result_status: str | None,
        created_ms: int,
        agent_thread_id: str | None = None,
        agent_turn_id: str | None = None,
        agent_state: str = "unknown",
    ) -> None:
        if not self.available:
            return
        try:
            self._records.append(
                D6AgentInvocationEvidenceV1(
                    node_identity=D6NodeExecutionIdentityV1(
                        root_run_id=self.root_run_id,
                        execution_id=execution_id,
                        workflow_id=workflow_id,
                        definition_id=definition_id,
                        definition_revision=definition_revision,
                        node_pointer=node_pointer,
                        iteration_vector=iteration_vector,
                    ),
                    invocation_id=invocation_id,
                    operation=operation,
                    dispatch_state=dispatch_state,
                    result_status=result_status,
                    created_ms=created_ms,
                    agent_thread_id=agent_thread_id,
                    agent_turn_id=agent_turn_id,
                    agent_state=agent_state,
                )
            )
        except Exception:
            self.invalidate()

    def invalidate(self) -> None:
        self._records.clear()
        self.available = False

    def values(self) -> tuple[D6AgentInvocationEvidenceV1, ...]:
        return tuple(
            sorted(
                self._records,
                key=lambda item: (item.created_ms, item.invocation_id),
            )
        )


class _WorkflowEvidenceRow(Protocol):
    @property
    def workflow_id(self) -> str: ...

    @property
    def status(self) -> str: ...


class _ValidatedChildEvidence(Protocol):
    @property
    def record(self) -> ChildInvocationRecordV1: ...

    @property
    def receipt(self) -> ChildInvocationReceiptV1 | None: ...

    @property
    def complete(self) -> bool: ...

    @property
    def active(self) -> bool: ...


class _OperationEvidenceRow(Protocol):
    @property
    def workflow_id(self) -> str: ...

    @property
    def function_id(self) -> int: ...

    @property
    def function_name(self) -> str: ...

    @property
    def output(self) -> str | None: ...

    @property
    def error(self) -> str | None: ...

    @property
    def child_workflow_id(self) -> str | None: ...

    @property
    def serialization(self) -> str | None: ...


def starting_d6_execution_evidence_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    *,
    agent_ledger_absent: bool,
) -> D6ExecutionEvidenceV1 | None:
    """Return verified empty evidence only before any native/Agent journal exists."""
    if not agent_ledger_absent:
        return None
    try:
        manifest = snapshot.context.manifest
        return D6ExecutionEvidenceV1(
            root=D6ExecutionIdentityV1(
                root_run_id=manifest.run_id,
                workflow_id=manifest.workflow_id,
                execution_id=manifest.run_id,
                definition_id=manifest.definition_id,
                definition_revision=manifest.definition_revision,
            ),
            native_root_status=None,
            children=(),
            agent_invocations=(),
            coverage="partial",
            coverage_reason="native_tree_not_started",
            checkpoint_summary=D6CheckpointEvidenceSummaryV1(
                checkpoint_count=0,
                completed_count=0,
                invalid_count=0,
                opaque_count=0,
                unsupported_count=0,
                duplicate_count=0,
                oversized_count=0,
                truncated_count=0,
            ),
            node_observations=D6NodeObservationJournalEvidenceV1(
                summary=D6NodeObservationJournalSummaryV1(
                    schema_version=None,
                    coverage="partial",
                    reason_codes=("journal_missing",),
                    observed_attempt_count=0,
                    accepted_attempt_count=0,
                    excluded_attempt_count=0,
                    observed_event_count=0,
                    accepted_event_count=0,
                    excluded_event_count=0,
                    open_attempt_count=0,
                    latest_event_id=None,
                ),
                attempts=(),
                events=(),
            ),
        )
    except Exception:
        return None


def project_d6_execution_evidence_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    tree: ChildInvocationTreeSnapshotV1,
    workflow_rows: Sequence[_WorkflowEvidenceRow],
    operation_rows: Sequence[_OperationEvidenceRow],
    children: Sequence[_ValidatedChildEvidence],
    native_root_status: str,
    flat_agent_invocations: tuple[object, ...] | None,
    agent_collector: _D6AgentEvidenceCollector,
) -> D6ExecutionEvidenceV1 | None:
    """Build private evidence from the exact verified tree and Agent observation."""
    try:
        if not snapshot.context.graph_plan.requires_agent:
            agent_evidence: tuple[D6AgentInvocationEvidenceV1, ...] = ()
        elif flat_agent_invocations is None or not agent_collector.available:
            return None
        else:
            agent_evidence = agent_collector.values()
        manifest = snapshot.context.manifest
        checkpoint_operations: tuple[D6CheckpointOperationEvidenceV1, ...] = ()
        node_observations: D6NodeObservationJournalEvidenceV1 | None = None
        try:
            from .d6_checkpoint_evidence import project_d6_checkpoint_evidence_v1

            checkpoint_operations, checkpoint_summary = project_d6_checkpoint_evidence_v1(
                snapshot,
                children,
                operation_rows,
            )
        except Exception:
            checkpoint_summary = D6CheckpointEvidenceSummaryV1(
                checkpoint_count=0,
                completed_count=0,
                invalid_count=0,
                opaque_count=0,
                unsupported_count=0,
                duplicate_count=0,
                oversized_count=0,
                truncated_count=0,
                available=False,
            )
        try:
            from .d6_node_observation_reader import read_d6_node_observation_journal_v1

            node_observations = read_d6_node_observation_journal_v1(snapshot, children)
        except Exception:
            node_observations = _unavailable_node_observations("schema_invalid")
        workflow_by_id = {row.workflow_id: row for row in workflow_rows}
        if len(workflow_by_id) != len(workflow_rows):
            return None
        records_by_execution = {
            record.binding.child_execution_id: record for record in tree.records
        }
        if len(records_by_execution) != len(tree.records):
            return None
        projected_children: list[D6ChildExecutionEvidenceV1] = []
        for item in children:
            binding = item.record.binding
            if (
                binding.root_run_id != manifest.run_id
                or binding.root_workflow_id != manifest.workflow_id
            ):
                return None
            if binding.parent_execution_id == manifest.run_id:
                parent_workflow_id = manifest.workflow_id
                parent_definition_id = manifest.definition_id
                parent_definition_revision = manifest.definition_revision
            else:
                parent_record = records_by_execution.get(binding.parent_execution_id)
                if parent_record is None:
                    return None
                parent_binding = parent_record.binding
                parent_workflow_id = parent_binding.child_workflow_id
                parent_definition_id = parent_binding.child_definition_id
                parent_definition_revision = parent_binding.child_definition_revision
            if (
                binding.parent_workflow_id != parent_workflow_id
                or binding.parent_definition_id != parent_definition_id
                or binding.parent_definition_revision != parent_definition_revision
            ):
                return None
            projected_children.append(
                D6ChildExecutionEvidenceV1(
                    identity=D6ExecutionIdentityV1(
                        root_run_id=manifest.run_id,
                        workflow_id=binding.child_workflow_id,
                        execution_id=binding.child_execution_id,
                        definition_id=binding.child_definition_id,
                        definition_revision=binding.child_definition_revision,
                    ),
                    parent=D6ChildParentLinkV1(
                        parent_execution_id=binding.parent_execution_id,
                        parent_workflow_id=binding.parent_workflow_id,
                        parent_definition_id=binding.parent_definition_id,
                        parent_definition_revision=binding.parent_definition_revision,
                        node_pointer=binding.node_pointer,
                        iteration_vector=binding.iteration_vector,
                        invocation_sha256=binding.invocation_sha256,
                    ),
                    state=_child_evidence_state(item, workflow_by_id),
                    created_at=item.record.created_at,
                    receipt_created_at=(None if item.receipt is None else item.receipt.created_at),
                )
            )
        return D6ExecutionEvidenceV1(
            root=D6ExecutionIdentityV1(
                root_run_id=manifest.run_id,
                workflow_id=manifest.workflow_id,
                execution_id=manifest.run_id,
                definition_id=manifest.definition_id,
                definition_revision=manifest.definition_revision,
            ),
            native_root_status=native_root_status,
            children=tuple(projected_children),
            agent_invocations=agent_evidence,
            coverage="partial",
            coverage_reason="node_lifecycle_not_projected",
            checkpoint_operations=checkpoint_operations,
            checkpoint_summary=checkpoint_summary,
            node_observations=node_observations,
        )
    except Exception:
        return None


def _child_evidence_state(
    item: _ValidatedChildEvidence,
    workflow_by_id: dict[str, _WorkflowEvidenceRow],
) -> ChildEvidenceState:
    workflow = workflow_by_id.get(item.record.binding.child_workflow_id)
    if workflow is None:
        if item.receipt is None and not item.complete and not item.active:
            return "prepared"
        raise ValueError("validated child has no matching native workflow row")
    if workflow.status in {"PENDING", "ENQUEUED", "RUNNING"}:
        if item.active and item.receipt is None and not item.complete:
            return "active"
        raise ValueError("validated child active state is inconsistent")
    if workflow.status in {"ERROR", "CANCELLED"}:
        if item.receipt is None and not item.complete and not item.active:
            return "failed"
        raise ValueError("validated child failure state is inconsistent")
    if workflow.status == "SUCCESS":
        if item.complete and item.receipt is not None:
            return "receipt_verified"
        if not item.complete and item.receipt is None and not item.active:
            return "awaiting_receipt"
    raise ValueError("validated child status is inconsistent")


def _unavailable_node_observations(
    reason: NodeObservationReason,
) -> D6NodeObservationJournalEvidenceV1:
    return D6NodeObservationJournalEvidenceV1(
        summary=D6NodeObservationJournalSummaryV1(
            schema_version=None,
            coverage="unavailable",
            reason_codes=(reason,),
            observed_attempt_count=0,
            accepted_attempt_count=0,
            excluded_attempt_count=0,
            observed_event_count=0,
            accepted_event_count=0,
            excluded_event_count=0,
            open_attempt_count=0,
            latest_event_id=None,
        ),
        attempts=(),
        events=(),
    )
