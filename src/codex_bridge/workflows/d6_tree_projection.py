"""Read-only private D6 root/child status projection for the isolated I3-B slice."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .contracts import (
    CompiledContract,
    canonical_json,
    parse_strict_json,
    sha256_json,
    validate_output,
)
from .d6_child_ledger import (
    ChildInvocationLedgerV1,
    ChildInvocationReceiptV1,
    ChildInvocationRecordV1,
    ChildInvocationTreeSnapshotV1,
)
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1
from .d6_execution_evidence import (
    D6ExecutionEvidenceV1,
    _D6AgentEvidenceCollector,
    project_d6_execution_evidence_v1,
    starting_d6_execution_evidence_v1,
)
from .strict_variables import _is_symlink_or_junction

_ROOT_WORKFLOW_NAME = "d6.native.root.v1"
_CHILD_WORKFLOW_NAME = "d6.native.child.v1"
_GET_RESULT_NAME = "DBOS.getResult"
_DBOS_GET_RESULT_SERIALIZATION = "py_pickle"
_WORKFLOW_STATUS_COLUMNS = frozenset(
    {"workflow_uuid", "status", "name", "parent_workflow_id", "serialization"}
)
_WORKFLOW_OUTPUT_COLUMNS = frozenset({"workflow_uuid", "output", "error"})
_OPERATION_OUTPUT_COLUMNS = frozenset(
    {
        "workflow_uuid",
        "function_id",
        "function_name",
        "output",
        "error",
        "child_workflow_id",
        "serialization",
    }
)
_ACTIVE_STATUSES = frozenset({"PENDING", "ENQUEUED", "RUNNING"})
_FAILED_STATUSES = frozenset({"ERROR", "CANCELLED"})
_AGENT_LIVE_STATES = frozenset({"in_progress", "needs_approval", "needs_input"})
_AGENT_TERMINAL_STATES = frozenset({"completed", "failed", "interrupted", "timed_out"})


class D6TreeProjectionError(RuntimeError):
    """Value-free rejection of a D6 execution tree that cannot be projected."""

    def __init__(self) -> None:
        super().__init__("D6 execution tree is inconsistent or unavailable")


class _D6DbosNotInitialized(D6TreeProjectionError):
    """DBOS has not yet published its SQLite system schema for this root."""


@dataclass(frozen=True, slots=True, repr=False)
class D6RootWorkerObservationV1:
    ownership_verified: bool = field(repr=False)
    alive: bool | None = field(repr=False)

    def __repr__(self) -> str:
        return "D6RootWorkerObservationV1(<observed>)"


@dataclass(frozen=True, slots=True, repr=False)
class D6TreeStatusProjectionV1:
    status: str = field(repr=False)
    result: dict[str, Any] | None = field(repr=False)
    reason_code: str | None = field(repr=False)
    agent_invocations: tuple[Any, ...] | None = field(default=None, repr=False, compare=False)
    _execution_evidence: D6ExecutionEvidenceV1 | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    _execution_occupied: bool = field(default=True, repr=False, compare=False)

    def __repr__(self) -> str:
        return f"D6TreeStatusProjectionV1(status={self.status!r})"


@dataclass(frozen=True, slots=True, repr=False)
class _WorkflowRow:
    workflow_id: str = field(repr=False)
    status: str = field(repr=False)
    name: str = field(repr=False)
    output: str | None = field(repr=False)
    error: str | None = field(repr=False)
    parent_workflow_id: str | None = field(repr=False)
    serialization: str | None = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _OperationRow:
    workflow_id: str = field(repr=False)
    function_id: int = field(repr=False)
    function_name: str = field(repr=False)
    output: str | None = field(repr=False)
    error: str | None = field(repr=False)
    child_workflow_id: str | None = field(repr=False)
    serialization: str | None = field(repr=False)


def project_d6_tree_status(
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV1,
    dbos_database: Path,
    worker: D6RootWorkerObservationV1,
    *,
    agent_authority_json: str | None = None,
    historical_readonly: bool = False,
    include_execution_evidence: bool = False,
) -> D6TreeStatusProjectionV1:
    """Project one verified D6 root tree without writing or dispatching work."""
    try:
        if (
            type(worker) is not D6RootWorkerObservationV1
            or type(worker.ownership_verified) is not bool
            or type(include_execution_evidence) is not bool
        ):
            raise D6TreeProjectionError()
        try:
            tree, workflow_rows, operation_rows = _read_tree(snapshot, ledger, dbos_database)
        except _D6DbosNotInitialized:
            return _project_pre_dbos_start(
                snapshot,
                ledger,
                worker,
                agent_authority_json,
                historical_readonly=historical_readonly,
                include_execution_evidence=include_execution_evidence,
            )
        manifest = snapshot.context.manifest
        row_by_id = {row.workflow_id: row for row in workflow_rows}
        root_row = row_by_id.get(manifest.workflow_id)
        if root_row is None:
            if (
                _has_child_dbos_evidence(workflow_rows, operation_rows)
                or tree.records
                or tree.receipts
            ):
                raise D6TreeProjectionError()
            if _worker_live(worker) and _root_variable_is_initial(snapshot):
                return D6TreeStatusProjectionV1(
                    "starting",
                    None,
                    None,
                    _execution_evidence=(
                        starting_d6_execution_evidence_v1(
                            snapshot,
                            agent_ledger_absent=(
                                not (
                                    snapshot.directory.parent / "agent_invocations.sqlite"
                                ).exists()
                            ),
                        )
                        if include_execution_evidence
                        else None
                    ),
                )
            return D6TreeStatusProjectionV1(
                "needs_reconciliation", None, "strict_execution_uncertain"
            )

        if root_row.name != _ROOT_WORKFLOW_NAME or root_row.parent_workflow_id not in (None, ""):
            raise D6TreeProjectionError()
        if _is_live_child_publication_candidate(
            snapshot, tree, workflow_rows, operation_rows
        ) and _worker_live(worker):
            tree, workflow_rows, operation_rows = _read_tree(snapshot, ledger, dbos_database)
            row_by_id = {row.workflow_id: row for row in workflow_rows}
            root_row = row_by_id.get(manifest.workflow_id)
            if (
                root_row is None
                or root_row.name != _ROOT_WORKFLOW_NAME
                or root_row.parent_workflow_id not in (None, "")
                or root_row.status not in _ACTIVE_STATUSES | {"SUCCESS"}
            ):
                raise D6TreeProjectionError()
        children = _validate_child_evidence(snapshot, tree, workflow_rows, operation_rows)
        agent_collector = _new_agent_evidence_collector(
            snapshot, include_execution_evidence=include_execution_evidence
        )
        agent_invocations = _verify_agent_evidence(
            snapshot,
            ledger,
            agent_authority_json,
            tree,
            workflow_rows,
            worker,
            historical_readonly=historical_readonly,
            evidence_collector=agent_collector,
        )
        agent_state = _agent_execution_state(snapshot, agent_invocations, agent_collector)
        execution_occupied = _execution_occupied(children, agent_state, worker)
        if root_row.status in _FAILED_STATUSES:
            if (
                execution_occupied
                or agent_state != "stopped"
                or _failed_root_has_unverified_child(children, workflow_rows)
            ):
                return D6TreeStatusProjectionV1(
                    "needs_reconciliation",
                    None,
                    "strict_execution_uncertain",
                    agent_invocations,
                    _execution_occupied=execution_occupied,
                )
            return D6TreeStatusProjectionV1(
                "failed",
                None,
                "strict_execution_failed",
                agent_invocations,
                _optional_execution_evidence(
                    snapshot,
                    tree,
                    workflow_rows,
                    operation_rows,
                    children,
                    root_row.status,
                    agent_invocations,
                    agent_collector,
                    include_execution_evidence=include_execution_evidence,
                ),
                _execution_occupied=False,
            )
        if root_row.status in _ACTIVE_STATUSES:
            if _worker_live(worker):
                return D6TreeStatusProjectionV1(
                    "running",
                    None,
                    None,
                    agent_invocations,
                    _optional_execution_evidence(
                        snapshot,
                        tree,
                        workflow_rows,
                        operation_rows,
                        children,
                        root_row.status,
                        agent_invocations,
                        agent_collector,
                        include_execution_evidence=include_execution_evidence,
                    ),
                    _execution_occupied=True,
                )
            return D6TreeStatusProjectionV1(
                "needs_reconciliation",
                None,
                "strict_execution_uncertain",
                _execution_occupied=execution_occupied,
            )
        if root_row.status != "SUCCESS":
            raise D6TreeProjectionError()
        if not all(item.complete for item in children):
            # A terminal DBOS read can race the ledger commit by one snapshot.
            # Re-read once at this terminal boundary before classifying it.
            tree, workflow_rows, operation_rows = _read_tree(snapshot, ledger, dbos_database)
            row_by_id = {row.workflow_id: row for row in workflow_rows}
            root_row = row_by_id.get(manifest.workflow_id)
            if (
                root_row is None
                or root_row.name != _ROOT_WORKFLOW_NAME
                or root_row.parent_workflow_id not in (None, "")
                or root_row.status != "SUCCESS"
            ):
                raise D6TreeProjectionError()
            children = _validate_child_evidence(snapshot, tree, workflow_rows, operation_rows)
            agent_collector = _new_agent_evidence_collector(
                snapshot, include_execution_evidence=include_execution_evidence
            )
            agent_invocations = _verify_agent_evidence(
                snapshot,
                ledger,
                agent_authority_json,
                tree,
                workflow_rows,
                worker,
                historical_readonly=historical_readonly,
                evidence_collector=agent_collector,
            )
            agent_state = _agent_execution_state(snapshot, agent_invocations, agent_collector)
            execution_occupied = _execution_occupied(children, agent_state, worker)
            if not all(item.complete for item in children):
                return D6TreeStatusProjectionV1(
                    "needs_reconciliation",
                    None,
                    "strict_execution_uncertain",
                    agent_invocations,
                    _execution_occupied=execution_occupied,
                )
        if agent_state != "stopped":
            return D6TreeStatusProjectionV1(
                "needs_reconciliation",
                None,
                "strict_execution_uncertain",
                agent_invocations,
                _execution_occupied=execution_occupied,
            )
        if root_row.error is not None:
            raise D6TreeProjectionError()
        root_revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
        contract = root_revision.contract
        if type(contract) is not CompiledContract:
            raise D6TreeProjectionError()
        result = _decode_portable_output(root_row.output, root_row.serialization)
        if type(result) is not dict or canonical_json(
            validate_output(contract, result)
        ) != canonical_json(result):
            raise D6TreeProjectionError()
        return D6TreeStatusProjectionV1(
            "succeeded",
            result,
            None,
            agent_invocations,
            _optional_execution_evidence(
                snapshot,
                tree,
                workflow_rows,
                operation_rows,
                children,
                root_row.status,
                agent_invocations,
                agent_collector,
                include_execution_evidence=include_execution_evidence,
            ),
            _execution_occupied=execution_occupied,
        )
    except D6TreeProjectionError:
        return D6TreeStatusProjectionV1("needs_reconciliation", None, "strict_execution_uncertain")
    except Exception:
        return D6TreeStatusProjectionV1("needs_reconciliation", None, "strict_execution_uncertain")


def require_d6_children_complete_for_root(
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV1,
    dbos_database: Path,
    *,
    agent_authority_json: str | None = None,
) -> None:
    """Refuse root success unless every issued child has a verified result receipt."""
    try:
        tree, workflow_rows, operation_rows = _read_tree(snapshot, ledger, dbos_database)
        manifest = snapshot.context.manifest
        rows = {row.workflow_id: row for row in workflow_rows}
        root_row = rows.get(manifest.workflow_id)
        if (
            root_row is None
            or root_row.name != _ROOT_WORKFLOW_NAME
            or root_row.parent_workflow_id not in (None, "")
            or root_row.status not in _ACTIVE_STATUSES
            or root_row.output is not None
            or root_row.error is not None
        ):
            raise D6TreeProjectionError()
        children = _validate_child_evidence(snapshot, tree, workflow_rows, operation_rows)
        if not all(item.complete for item in children):
            raise D6TreeProjectionError()
        _verify_agent_evidence(
            snapshot,
            ledger,
            agent_authority_json,
            tree,
            workflow_rows,
            D6RootWorkerObservationV1(ownership_verified=True, alive=True),
            require_all=True,
        )
    except D6TreeProjectionError:
        raise
    except Exception:
        raise D6TreeProjectionError() from None


@dataclass(frozen=True, slots=True)
class _ChildEvidence:
    record: ChildInvocationRecordV1
    receipt: ChildInvocationReceiptV1 | None
    complete: bool
    active: bool
    native_result: str | None = field(default=None, repr=False, compare=False)


def _read_tree(
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV1,
    database: Path,
) -> tuple[ChildInvocationTreeSnapshotV1, tuple[_WorkflowRow, ...], tuple[_OperationRow, ...]]:
    root_directory = snapshot.directory.parent.resolve(strict=True)
    candidate = Path(database)
    if (
        _is_symlink_or_junction(root_directory)
        or _is_symlink_or_junction(candidate)
        or candidate != root_directory / "dbos.sqlite"
        or (candidate.exists() and not candidate.is_file())
        or (candidate.exists() and candidate.resolve(strict=True).parent != root_directory)
    ):
        raise D6TreeProjectionError()
    tree = ledger.read_tree_snapshot()
    if not candidate.exists():
        raise _D6DbosNotInitialized()
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            candidate.resolve(strict=True).as_uri() + "?mode=ro",
            uri=True,
            timeout=5.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN")
        user_objects = connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        user_version = connection.execute("PRAGMA user_version").fetchone()
        if user_objects is None and user_version is not None and user_version[0] == 0:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise D6TreeProjectionError()
            connection.execute("ROLLBACK")
            raise _D6DbosNotInitialized()
        if not _WORKFLOW_STATUS_COLUMNS.issubset(_table_columns(connection, "workflow_status")):
            raise D6TreeProjectionError()
        if not _WORKFLOW_OUTPUT_COLUMNS.issubset(_table_columns(connection, "workflow_output")):
            raise D6TreeProjectionError()
        if not _OPERATION_OUTPUT_COLUMNS.issubset(_table_columns(connection, "operation_outputs")):
            raise D6TreeProjectionError()
        workflow_values = connection.execute(
            """SELECT s.workflow_uuid, s.status, s.name, o.output, o.error,
                      s.parent_workflow_id, s.serialization
               FROM workflow_status AS s
               LEFT JOIN workflow_output AS o ON o.workflow_uuid = s.workflow_uuid
               ORDER BY s.workflow_uuid"""
        ).fetchall()
        orphan_outputs = connection.execute(
            """SELECT o.workflow_uuid FROM workflow_output AS o
               LEFT JOIN workflow_status AS s ON s.workflow_uuid = o.workflow_uuid
               WHERE s.workflow_uuid IS NULL LIMIT 1"""
        ).fetchone()
        if orphan_outputs is not None:
            raise D6TreeProjectionError()
        operation_values = connection.execute(
            """SELECT workflow_uuid, function_id, function_name, output, error,
                      child_workflow_id, serialization
               FROM operation_outputs ORDER BY workflow_uuid, function_id"""
        ).fetchall()
        workflows = tuple(_workflow_row(row) for row in workflow_values)
        operations = tuple(_operation_row(row) for row in operation_values)
        connection.execute("COMMIT")
        return tree, workflows, operations
    except D6TreeProjectionError:
        if connection is not None:
            _rollback(connection)
        raise
    except Exception:
        if connection is not None:
            _rollback(connection)
        raise D6TreeProjectionError() from None
    finally:
        if connection is not None:
            connection.close()


def _project_pre_dbos_start(
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV1,
    worker: D6RootWorkerObservationV1,
    agent_authority_json: str | None,
    *,
    historical_readonly: bool = False,
    include_execution_evidence: bool = False,
) -> D6TreeStatusProjectionV1:
    try:
        from .d6_agent_runtime import verify_d6_agent_authority_v1

        verify_d6_agent_authority_v1(
            snapshot,
            agent_authority_json,
            historical_readonly=historical_readonly,
        )
        if (snapshot.directory.parent / "agent_invocations.sqlite").exists():
            raise D6TreeProjectionError()
        if not _worker_live(worker):
            raise D6TreeProjectionError()
        tree = ledger.read_tree_snapshot()
        if tree.records or tree.receipts:
            raise D6TreeProjectionError()
        if not _root_variable_is_initial(snapshot):
            raise D6TreeProjectionError()
        return D6TreeStatusProjectionV1(
            "starting",
            None,
            None,
            _execution_evidence=(
                starting_d6_execution_evidence_v1(snapshot, agent_ledger_absent=True)
                if include_execution_evidence
                else None
            ),
        )
    except Exception:
        return D6TreeStatusProjectionV1("needs_reconciliation", None, "strict_execution_uncertain")


def _verify_agent_evidence(
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV1,
    authority_json: str | None,
    tree: ChildInvocationTreeSnapshotV1,
    workflow_rows: tuple[_WorkflowRow, ...],
    worker: D6RootWorkerObservationV1,
    *,
    require_all: bool = False,
    historical_readonly: bool = False,
    evidence_collector: _D6AgentEvidenceCollector | None = None,
) -> tuple[Any, ...] | None:
    from .d6_agent_runtime import read_d6_agent_invocations_v1

    active = frozenset(row.workflow_id for row in workflow_rows if row.status in _ACTIVE_STATUSES)
    if not require_all and _worker_live(worker):
        present = {row.workflow_id for row in workflow_rows}
        active = active | frozenset(
            record.binding.child_workflow_id
            for record in tree.records
            if record.binding.child_workflow_id not in present
        )
    allow_workflow_ids = frozenset() if require_all or not _worker_live(worker) else active
    if evidence_collector is None:
        available, records = read_d6_agent_invocations_v1(
            snapshot,
            ledger,
            authority_json,
            allow_missing_workflow_ids=allow_workflow_ids,
            allow_active_workflow_ids=allow_workflow_ids,
            tree_snapshot=tree,
            historical_readonly=historical_readonly,
        )
    else:
        available, records = read_d6_agent_invocations_v1(
            snapshot,
            ledger,
            authority_json,
            allow_missing_workflow_ids=allow_workflow_ids,
            allow_active_workflow_ids=allow_workflow_ids,
            tree_snapshot=tree,
            historical_readonly=historical_readonly,
            _evidence_collector=evidence_collector,
        )
    return records if available else None


def _new_agent_evidence_collector(
    snapshot: D6VerifiedPinnedSnapshotV1,
    *,
    include_execution_evidence: bool,
) -> _D6AgentEvidenceCollector | None:
    if not include_execution_evidence and not snapshot.context.graph_plan.requires_agent:
        return None
    try:
        return _D6AgentEvidenceCollector(snapshot.context.manifest.run_id)
    except Exception:
        return None


def _agent_execution_state(
    snapshot: D6VerifiedPinnedSnapshotV1,
    invocations: tuple[Any, ...] | None,
    collector: _D6AgentEvidenceCollector | None,
) -> str:
    if not snapshot.context.graph_plan.requires_agent:
        return "stopped"
    if (
        invocations is None
        or type(collector) is not _D6AgentEvidenceCollector
        or collector.available is not True
        or len(collector.values()) != len(invocations)
    ):
        return "unknown"
    for invocation in collector.values():
        if invocation.dispatch_state == "MAYBE_SENT":
            return "unknown"
        if invocation.operation != "invoke" or invocation.dispatch_state != "ACCEPTED":
            continue
        if invocation.agent_state in _AGENT_TERMINAL_STATES:
            continue
        if invocation.agent_state in _AGENT_LIVE_STATES:
            return "live"
        return "unknown"
    return "stopped"


def _execution_occupied(
    children: tuple[_ChildEvidence, ...],
    agent_state: str,
    worker: D6RootWorkerObservationV1,
) -> bool:
    return (
        worker.ownership_verified is not True
        or worker.alive is not False
        or any(item.active for item in children)
        or agent_state != "stopped"
    )


def _failed_root_has_unverified_child(
    children: tuple[_ChildEvidence, ...],
    workflow_rows: tuple[_WorkflowRow, ...],
) -> bool:
    workflow_by_id = {item.workflow_id: item for item in workflow_rows}
    for child in children:
        if child.complete:
            continue
        workflow = workflow_by_id.get(child.record.binding.child_workflow_id)
        # A failed child has no result receipt by design. A missing DBOS row or a
        # successful child without its receipt cannot establish a terminal tree.
        if workflow is None or workflow.status not in _FAILED_STATUSES:
            return True
    return False


def _optional_execution_evidence(
    snapshot: D6VerifiedPinnedSnapshotV1,
    tree: ChildInvocationTreeSnapshotV1,
    workflow_rows: tuple[_WorkflowRow, ...],
    operation_rows: tuple[_OperationRow, ...],
    children: tuple[_ChildEvidence, ...],
    native_root_status: str,
    agent_invocations: tuple[Any, ...] | None,
    agent_collector: _D6AgentEvidenceCollector | None,
    *,
    include_execution_evidence: bool,
) -> D6ExecutionEvidenceV1 | None:
    if not include_execution_evidence:
        return None
    if agent_collector is None:
        return None
    return project_d6_execution_evidence_v1(
        snapshot,
        tree,
        workflow_rows,
        operation_rows,
        children,
        native_root_status,
        agent_invocations,
        agent_collector,
    )


def _root_variable_is_initial(snapshot: D6VerifiedPinnedSnapshotV1) -> bool:
    try:
        from .d6_native_executor import _root_execution_identity
        from .d6_variable_runtime import open_d6_root_variable_runtime

        manifest = snapshot.context.manifest
        revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
        runtime = open_d6_root_variable_runtime(
            snapshot,
            revision,
            _root_execution_identity(revision, manifest),
        )
        state = runtime.runtime_adapter._store.inspect_ledger()
        return state.frame_count == 1 and state.state_count == 0 and state.mutation_count == 0
    except Exception:
        return False


def _is_live_child_publication_candidate(
    snapshot: D6VerifiedPinnedSnapshotV1,
    tree: ChildInvocationTreeSnapshotV1,
    workflows: tuple[_WorkflowRow, ...],
    operations: tuple[_OperationRow, ...],
) -> bool:
    """Recognize only native start rows that may have appeared after the ledger read."""
    manifest = snapshot.context.manifest
    by_id = {row.workflow_id: row for row in workflows}
    root = by_id.get(manifest.workflow_id)
    if (
        root is None
        or root.name != _ROOT_WORKFLOW_NAME
        or root.status not in _ACTIVE_STATUSES | {"SUCCESS"}
    ):
        return False
    expected = {manifest.workflow_id}
    expected.update(record.binding.child_workflow_id for record in tree.records)
    unknown = set(by_id) - expected
    if not unknown:
        return False
    if any(
        row.name != _CHILD_WORKFLOW_NAME or row.parent_workflow_id not in expected | unknown
        for workflow_id, row in by_id.items()
        if workflow_id in unknown
    ):
        return False
    starts: dict[str, list[_OperationRow]] = {workflow_id: [] for workflow_id in unknown}
    joins: dict[str, list[_OperationRow]] = {workflow_id: [] for workflow_id in unknown}
    for operation in operations:
        if operation.workflow_id not in expected | unknown:
            return False
        child_id = operation.child_workflow_id
        if child_id is None:
            continue
        if child_id in unknown:
            if operation.workflow_id != by_id[child_id].parent_workflow_id:
                return False
            if operation.function_name == _CHILD_WORKFLOW_NAME:
                starts[child_id].append(operation)
            elif operation.function_name == _GET_RESULT_NAME:
                joins[child_id].append(operation)
            else:
                return False
        elif child_id not in expected:
            return False
    for workflow_id, start_rows in starts.items():
        join_rows = joins[workflow_id]
        if (
            len(start_rows) != 1
            or len(join_rows) > 1
            or start_rows[0].output is not None
            or start_rows[0].error is not None
            or start_rows[0].serialization is not None
            or (
                join_rows
                and (
                    start_rows[0].function_id >= join_rows[0].function_id
                    or join_rows[0].serialization != _DBOS_GET_RESULT_SERIALIZATION
                    or join_rows[0].error is not None
                )
            )
        ):
            return False
    return True


def _table_columns(connection: sqlite3.Connection, table: str) -> frozenset[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return frozenset(row["name"] for row in rows if type(row["name"]) is str)


def _workflow_row(row: sqlite3.Row) -> _WorkflowRow:
    workflow_id = row["workflow_uuid"]
    status = row["status"]
    name = row["name"]
    output = row["output"]
    error = row["error"]
    parent = row["parent_workflow_id"]
    serialization = row["serialization"]
    if (
        type(workflow_id) is not str
        or type(status) is not str
        or type(name) is not str
        or (output is not None and type(output) is not str)
        or (error is not None and type(error) is not str)
        or (parent is not None and type(parent) is not str)
        or (serialization is not None and type(serialization) is not str)
    ):
        raise D6TreeProjectionError()
    return _WorkflowRow(workflow_id, status, name, output, error, parent, serialization)


def _operation_row(row: sqlite3.Row) -> _OperationRow:
    workflow_id = row["workflow_uuid"]
    function_id = row["function_id"]
    function_name = row["function_name"]
    output = row["output"]
    error = row["error"]
    child_id = row["child_workflow_id"]
    serialization = row["serialization"]
    if (
        type(workflow_id) is not str
        or type(function_id) is not int
        or function_id < 0
        or type(function_name) is not str
        or (output is not None and type(output) is not str)
        or (error is not None and type(error) is not str)
        or (child_id is not None and type(child_id) is not str)
        or (serialization is not None and type(serialization) is not str)
    ):
        raise D6TreeProjectionError()
    return _OperationRow(
        workflow_id, function_id, function_name, output, error, child_id, serialization
    )


def _validate_child_evidence(
    snapshot: D6VerifiedPinnedSnapshotV1,
    tree: ChildInvocationTreeSnapshotV1,
    workflow_rows: tuple[_WorkflowRow, ...],
    operation_rows: tuple[_OperationRow, ...],
) -> tuple[_ChildEvidence, ...]:
    manifest = snapshot.context.manifest
    records = tree.records
    binding_by_workflow = {record.binding.child_workflow_id: record for record in records}
    if len(binding_by_workflow) != len(records):
        raise D6TreeProjectionError()
    workflow_by_id = {row.workflow_id: row for row in workflow_rows}
    expected_ids = {manifest.workflow_id} | set(binding_by_workflow)
    if len(workflow_by_id) != len(workflow_rows) or set(workflow_by_id) - expected_ids:
        raise D6TreeProjectionError()
    if any(operation.workflow_id not in workflow_by_id for operation in operation_rows):
        raise D6TreeProjectionError()
    for workflow_id, row in workflow_by_id.items():
        if workflow_id == manifest.workflow_id:
            if row.parent_workflow_id not in (None, ""):
                raise D6TreeProjectionError()
            continue
        record = binding_by_workflow.get(workflow_id)
        if record is None:
            raise D6TreeProjectionError()
        binding = record.binding
        if (
            row.name != _CHILD_WORKFLOW_NAME
            or row.parent_workflow_id != binding.parent_workflow_id
            or binding.parent_workflow_id not in workflow_by_id
        ):
            raise D6TreeProjectionError()

    starts: dict[str, list[_OperationRow]] = {key: [] for key in binding_by_workflow}
    joins: dict[str, list[_OperationRow]] = {key: [] for key in binding_by_workflow}
    for operation in operation_rows:
        if operation.workflow_id not in expected_ids:
            raise D6TreeProjectionError()
        child_id = operation.child_workflow_id
        if child_id is None:
            continue
        record = binding_by_workflow.get(child_id)
        if record is None or operation.workflow_id != record.binding.parent_workflow_id:
            raise D6TreeProjectionError()
        if operation.function_name == _CHILD_WORKFLOW_NAME:
            starts[child_id].append(operation)
        elif operation.function_name == _GET_RESULT_NAME:
            joins[child_id].append(operation)
        else:
            raise D6TreeProjectionError()
    receipts = {receipt.invocation_sha256: receipt for receipt in tree.receipts}
    if len(receipts) != len(tree.receipts):
        raise D6TreeProjectionError()
    evidence: list[_ChildEvidence] = []
    for record in records:
        binding = record.binding
        workflow = workflow_by_id.get(binding.child_workflow_id)
        start_rows = starts[binding.child_workflow_id]
        join_rows = joins[binding.child_workflow_id]
        receipt = receipts.get(binding.invocation_sha256)
        if len(start_rows) > 1 or len(join_rows) > 1:
            raise D6TreeProjectionError()
        if workflow is None:
            if start_rows or join_rows or receipt is not None:
                raise D6TreeProjectionError()
            evidence.append(_ChildEvidence(record, None, False, False))
            continue
        if len(start_rows) != 1:
            raise D6TreeProjectionError()
        if (
            start_rows[0].output is not None
            or start_rows[0].error is not None
            or start_rows[0].serialization is not None
        ):
            raise D6TreeProjectionError()
        if join_rows and start_rows[0].function_id >= join_rows[0].function_id:
            raise D6TreeProjectionError()
        if workflow.status in _FAILED_STATUSES:
            if receipt is not None:
                raise D6TreeProjectionError()
            evidence.append(_ChildEvidence(record, None, False, False))
            continue
        if workflow.status in _ACTIVE_STATUSES:
            if (
                receipt is not None
                or workflow.output is not None
                or workflow.error is not None
                or join_rows
            ):
                raise D6TreeProjectionError()
            evidence.append(_ChildEvidence(record, None, False, True))
            continue
        if workflow.status != "SUCCESS":
            raise D6TreeProjectionError()
        if workflow.error is not None:
            raise D6TreeProjectionError()
        output = _decode_portable_output(workflow.output, workflow.serialization)
        if type(output) is not str:
            raise D6TreeProjectionError()
        envelope = parse_strict_json(output)
        expected_fields = {
            "version",
            "workflow_id",
            "parent_workflow_id",
            "invocation_sha256",
            "binding_sha256",
            "result_json",
            "result_sha256",
        }
        if (
            type(envelope) is not dict
            or set(envelope) != expected_fields
            or canonical_json(envelope) != output
            or type(envelope["version"]) is not int
            or envelope["version"] != 1
            or envelope["workflow_id"] != binding.child_workflow_id
            or envelope["parent_workflow_id"] != binding.parent_workflow_id
            or envelope["invocation_sha256"] != binding.invocation_sha256
            or envelope["binding_sha256"] != binding.binding_sha256
            or type(envelope["result_json"]) is not str
        ):
            raise D6TreeProjectionError()
        revision = snapshot.revision(binding.child_definition_id, binding.child_definition_revision)
        contract = revision.contract
        result = parse_strict_json(envelope["result_json"])
        if type(contract) is not CompiledContract:
            raise D6TreeProjectionError()
        validated = validate_output(contract, result)
        if (
            type(validated) is not dict
            or canonical_json(validated) != envelope["result_json"]
            or envelope["result_sha256"] != sha256_json(validated)
        ):
            raise D6TreeProjectionError()
        if not join_rows:
            if receipt is not None:
                raise D6TreeProjectionError()
            evidence.append(_ChildEvidence(record, None, False, False))
            continue
        # DBOS 3.4 records getResult with its default pickle serializer. Do not
        # deserialize that opaque operation payload in a read-only projection;
        # the portable child result and immutable receipt are checked below.
        if (
            type(join_rows[0].output) is not str
            or join_rows[0].serialization != _DBOS_GET_RESULT_SERIALIZATION
            or join_rows[0].error is not None
        ):
            raise D6TreeProjectionError()
        if receipt is None:
            evidence.append(_ChildEvidence(record, None, False, False, output))
            continue
        if (
            receipt.binding_sha256 != binding.binding_sha256
            or receipt.result_json != envelope["result_json"]
            or receipt.result_sha256 != envelope["result_sha256"]
        ):
            raise D6TreeProjectionError()
        receipt_value = validate_output(contract, parse_strict_json(receipt.result_json))
        if canonical_json(receipt_value) != receipt.result_json:
            raise D6TreeProjectionError()
        evidence.append(_ChildEvidence(record, receipt, True, False, output))
    return tuple(evidence)


def read_verified_d6_child_native_result_digests(
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV1,
    dbos_database: Path,
) -> dict[str, str]:
    """Read C2 native-result digests from verified portable child workflow outputs."""
    try:
        tree, workflow_rows, operation_rows = _read_tree(snapshot, ledger, dbos_database)
        children = _validate_child_evidence(snapshot, tree, workflow_rows, operation_rows)
        return {
            item.record.binding.child_workflow_id: sha256_json(item.native_result)
            for item in children
            if item.native_result is not None
        }
    except D6TreeProjectionError:
        raise
    except Exception:
        raise D6TreeProjectionError() from None


def _decode_portable_output(output: str | None, serialization: str | None) -> Any:
    if type(output) is not str or serialization != "portable_json":
        raise D6TreeProjectionError()
    try:
        return json.loads(output)
    except Exception:
        raise D6TreeProjectionError() from None


def _has_child_dbos_evidence(
    workflows: tuple[_WorkflowRow, ...], operations: tuple[_OperationRow, ...]
) -> bool:
    return bool(workflows or operations)


def _worker_live(worker: D6RootWorkerObservationV1) -> bool:
    return worker.ownership_verified is True and worker.alive is True


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection is not None and connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


__all__ = [
    "D6RootWorkerObservationV1",
    "D6TreeProjectionError",
    "D6TreeStatusProjectionV1",
    "project_d6_tree_status",
    "read_verified_d6_child_native_result_digests",
    "require_d6_children_complete_for_root",
]
