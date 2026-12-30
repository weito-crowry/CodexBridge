"""Explicit operator reconciliation for one proven failed native D6 root."""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import threading
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from . import service
from .contracts import canonical_json
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_reservation import D6RootReservationCoordinator
from .d6_tree_projection import _read_tree, project_d6_tree_status
from .execution_checkpoints import ExecutionCheckpointRecord, ExecutionCheckpointStore
from .git_worktree import WorktreeClaim, WorktreeClaimStore, release_worktree_claims_after_terminal
from .strict_executor import _d6_execution_checkpoint_binding, _pinned_task_map
from .strict_requests import StrictWorkflowRequestStore
from .strict_variables import _is_symlink_or_junction
from .worker import _d6_terminal_envelope, _write_d6_terminal
from .worktree_admission import prepare_worktree_admission, verify_admission_claim

_AUDIT_FILENAME = "operator-reconciliation.json"
_LOCK_FILENAME = ".operator-reconciliation.lock"
_COMMAND_DATABASE_FILENAME = "d6-command-operations.sqlite3"
_VARIABLE_OPERATION_PREFIX = "d6-variable-d5-checkpoint-"
_PURE_CALL_NAME = "codexbridge-variable"
_MAX_AUDIT_BYTES = 256 * 1024
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


class OperatorReconciliationError(RuntimeError):
    """Value-free refusal or partial failure from the operator reconciliation CLI."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


@dataclass(frozen=True, slots=True, repr=False)
class _RunEvaluation:
    row: Any = field(repr=False)
    reservation: Any = field(repr=False)
    reserved: Any = field(repr=False)
    inspection: Any = field(repr=False)
    run_directory: Path = field(repr=False)
    terminal: dict[str, Any] = field(repr=False)
    terminal_bytes: bytes = field(repr=False)
    target_terminal: dict[str, Any] = field(repr=False)
    worker_status: Any = field(repr=False)
    claim: WorktreeClaim | None = field(repr=False)
    claim_identity_sha256: str | None = field(repr=False)
    proof_sha256: str = field(repr=False)
    proof_summary: dict[str, int] = field(repr=False)

    @property
    def workflow_id(self) -> str:
        return cast(str, self.row.workflow_id)

    @property
    def run_id(self) -> str:
        return cast(str, self.row.run_id)


@dataclass(frozen=True, slots=True)
class _RunLock:
    path: Path
    _file: Any = field(default=None, init=False, repr=False, compare=False)
    _thread_lock: threading.Lock | None = field(default=None, init=False, repr=False, compare=False)

    def __enter__(self) -> _RunLock:
        key = os.path.normcase(os.fspath(self.path.resolve(strict=False)))
        with _PROCESS_LOCKS_GUARD:
            thread_lock = _PROCESS_LOCKS.setdefault(key, threading.Lock())
        if not thread_lock.acquire(blocking=False):
            raise OperatorReconciliationError("reconciliation_busy")
        object.__setattr__(self, "_thread_lock", thread_lock)
        if _is_symlink_or_junction(self.path):
            thread_lock.release()
            object.__setattr__(self, "_thread_lock", None)
            raise OperatorReconciliationError("run_lock_unavailable")
        try:
            handle = self.path.open("a+b")
            if _is_symlink_or_junction(self.path):
                handle.close()
                raise OperatorReconciliationError("run_lock_unavailable")
            if os.name == "nt":
                import msvcrt

                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                    os.fsync(handle.fileno())
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    handle.close()
                    raise OperatorReconciliationError("reconciliation_busy") from None
            else:
                handle.close()
                raise OperatorReconciliationError("windows_lock_required")
            object.__setattr__(self, "_file", handle)
            return self
        except OperatorReconciliationError:
            thread_lock.release()
            object.__setattr__(self, "_thread_lock", None)
            raise
        except Exception:
            thread_lock.release()
            object.__setattr__(self, "_thread_lock", None)
            raise OperatorReconciliationError("run_lock_unavailable") from None

    def __exit__(self, *_: object) -> None:
        handle = self._file
        if handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                handle.close()
                object.__setattr__(self, "_file", None)
                thread_lock = self._thread_lock
                if thread_lock is not None:
                    thread_lock.release()
                    object.__setattr__(self, "_thread_lock", None)


def reconcile_run(
    state_root: Path,
    *,
    workflow_id: str,
    run_id: str,
    apply: bool = False,
) -> dict[str, object]:
    """Dry-run by default; apply only the exact explicitly named D6 run."""
    _validate_ids(workflow_id, run_id)
    run_directory = state_root / run_id
    audit_path = run_directory / _AUDIT_FILENAME
    if not apply:
        audit = _read_audit(audit_path)
        evaluation = _evaluate_run(
            state_root,
            workflow_id,
            run_id,
            allow_missing_claim=audit is not None,
        )
        return _dry_run_report(evaluation, audit)

    lock_path = run_directory / _LOCK_FILENAME
    with _RunLock(lock_path):
        audit = _read_audit(audit_path)
        evaluation = _evaluate_run(
            state_root,
            workflow_id,
            run_id,
            allow_missing_claim=audit is not None,
        )
        return _apply_reconciliation(state_root, evaluation, audit)


def _apply_reconciliation(
    state_root: Path,
    evaluation: _RunEvaluation,
    audit: dict[str, Any] | None,
) -> dict[str, object]:
    audit_path = evaluation.run_directory / _AUDIT_FILENAME
    if audit is None:
        _require_initial_state(evaluation)
        if evaluation.claim is None or evaluation.claim_identity_sha256 is None:
            raise OperatorReconciliationError("workspace_claim_unverified")
        audit = _new_audit(evaluation)
        _write_audit(audit_path, audit, replace_existing=False)
    else:
        _validate_saved_audit(audit, evaluation)
        if audit["phase"] == "completed":
            _require_completed_state(evaluation)
            return _report(evaluation, mode="apply", status="already_completed")

    _validate_resume_state(evaluation, audit)
    _audit_original_terminal_bytes(audit)
    expected_original_sha = str(audit["original_terminal_sha256"])
    if evaluation.terminal.get("status") == "needs_reconciliation":
        fresh = _evaluate_run(state_root, evaluation.workflow_id, evaluation.run_id)
        _validate_same_proof(audit, fresh)
        _validate_resume_state(fresh, audit)
        if hashlib.sha256(fresh.terminal_bytes).hexdigest() != expected_original_sha:
            raise OperatorReconciliationError("terminal_evidence_changed")
        temporary_terminal = fresh.run_directory / "d6-terminal.json.tmp"
        if _is_symlink_or_junction(temporary_terminal) or temporary_terminal.exists():
            raise OperatorReconciliationError("terminal_writer_state_conflict")
        _write_failed_terminal(fresh, expected_original_sha)

    fresh = _evaluate_run(
        state_root,
        evaluation.workflow_id,
        evaluation.run_id,
        allow_missing_claim=True,
    )
    _validate_same_proof(audit, fresh)
    _require_failed_terminal(fresh)
    if fresh.row.state == audit["original_request_state"]:
        _promote_request_terminal(state_root, fresh)
    elif fresh.row.state != "failed":
        raise OperatorReconciliationError("request_state_conflict")

    fresh = _evaluate_run(
        state_root,
        evaluation.workflow_id,
        evaluation.run_id,
        allow_missing_claim=True,
    )
    _validate_same_proof(audit, fresh)
    _require_failed_terminal(fresh)
    if fresh.row.state != "failed":
        raise OperatorReconciliationError("request_terminal_unverified")
    terminal_identity = service._verified_terminal_evidence_identity(fresh.row, fresh.inspection)
    if terminal_identity != (fresh.workflow_id, fresh.run_id):
        raise OperatorReconciliationError("terminal_evidence_unverified")

    if fresh.claim is not None:
        if fresh.claim_identity_sha256 != audit["claim_identity_sha256"]:
            raise OperatorReconciliationError("workspace_claim_changed")
        if fresh.claim.state not in {"claimed", "prepared"}:
            raise OperatorReconciliationError("workspace_claim_not_releasable")
        final_check = _evaluate_run(state_root, fresh.workflow_id, fresh.run_id)
        _validate_same_proof(audit, final_check)
        _require_failed_terminal(final_check)
        final_identity = service._verified_terminal_evidence_identity(
            final_check.row, final_check.inspection
        )
        if final_identity != (final_check.workflow_id, final_check.run_id):
            raise OperatorReconciliationError("terminal_evidence_unverified")
        if final_check.claim_identity_sha256 != audit["claim_identity_sha256"]:
            raise OperatorReconciliationError("workspace_claim_changed")
        if not release_worktree_claims_after_terminal(
            state_root, (final_check.workflow_id, final_check.run_id)
        ):
            remaining = WorktreeClaimStore(state_root).find_run_readonly(final_check.run_id)
            if remaining is not None:
                raise OperatorReconciliationError("workspace_claim_release_failed")
        if WorktreeClaimStore(state_root).find_run_readonly(final_check.run_id) is not None:
            raise OperatorReconciliationError("workspace_claim_release_failed")
    elif audit.get("phase") != "prepared":
        raise OperatorReconciliationError("workspace_claim_unverified")

    completed = dict(audit)
    completed["phase"] = "completed"
    completed["completed_at"] = _timestamp()
    _write_audit(audit_path, completed, replace_existing=True)
    final = _evaluate_run(
        state_root,
        evaluation.workflow_id,
        evaluation.run_id,
        allow_missing_claim=True,
    )
    _validate_same_proof(completed, final)
    _require_completed_state(final)
    return _report(final, mode="apply", status="completed")


def _evaluate_run(
    state_root: Path,
    workflow_id: str,
    run_id: str,
    *,
    allow_missing_claim: bool = False,
) -> _RunEvaluation:
    try:
        row = service._find_workflow(state_root, workflow_id)
        if row is None or row.run_id != run_id:
            raise OperatorReconciliationError("run_identity_mismatch")
        reservation = StrictWorkflowRequestStore(state_root).read_binding(run_id)
        if (
            reservation is None
            or reservation.run_format_version != 3
            or reservation.workflow_id != workflow_id
            or reservation.run_id != run_id
            or reservation.request_digest != row.request_digest
        ):
            raise OperatorReconciliationError("request_binding_mismatch")
        reserved = D6RootReservationCoordinator(state_root, ()).verify_reserved_d6(
            run_id,
            historical_readonly=True,
        )
        manifest = reserved.context.manifest
        if (
            reserved.reservation != reservation
            or manifest.workflow_id != workflow_id
            or manifest.run_id != run_id
            or manifest.request_digest != row.request_digest
            or manifest.contract_sha256 != reservation.contract_sha256
            or manifest.binding_digest != reservation.binding_digest
            or manifest.graph_sha256 != reservation.graph_sha256
        ):
            raise OperatorReconciliationError("request_binding_mismatch")
        run_directory = reserved.run_directory
        inspection = service._inspect_run(
            state_root,
            row,
            include_execution_evidence=True,
            release_terminal_claims=False,
        )
        metadata = inspection._strict_metadata
        if (
            not inspection._strict_verified
            or not inspection._strict_candidate
            or metadata is None
            or metadata.run_format_version != 3
            or inspection.status not in {"needs_reconciliation", "failed"}
            or inspection._execution_occupied is not False
        ):
            raise OperatorReconciliationError("run_not_eligible")

        terminal_path = run_directory / "d6-terminal.json"
        if _is_symlink_or_junction(terminal_path):
            raise OperatorReconciliationError("terminal_evidence_unavailable")
        terminal_bytes = service._read_regular_file(terminal_path, limit=256 * 1024)
        terminal_value = service._strict_json(terminal_bytes)
        if type(terminal_value) is not dict:
            raise OperatorReconciliationError("terminal_evidence_unavailable")
        if terminal_value.get("status") == "needs_reconciliation":
            if (
                inspection.status != "needs_reconciliation"
                or terminal_value.get("reason_code") != "strict_execution_uncertain"
            ):
                raise OperatorReconciliationError("run_not_eligible")
        elif terminal_value.get("status") == "failed":
            if (
                inspection.status != "failed"
                or terminal_value.get("reason_code") != "strict_execution_failed"
                or service._verified_terminal_evidence_identity(row, inspection)
                != (workflow_id, run_id)
            ):
                raise OperatorReconciliationError("terminal_evidence_unverified")
        else:
            raise OperatorReconciliationError("run_not_eligible")

        worker_status = _verify_worker_failure(state_root, row, run_directory)
        authority_path = run_directory / "agent-authority.json"
        if _is_symlink_or_junction(authority_path):
            raise OperatorReconciliationError("execution_evidence_incomplete")
        authority_json = (
            service._read_regular_file(authority_path, limit=16 * 1024).decode(
                "utf-8", errors="strict"
            )
            if authority_path.exists()
            else None
        )
        ledger = ChildInvocationLedgerV2(run_directory, reserved.context)
        projection = project_d6_tree_status(
            reserved.snapshot,
            ledger,
            run_directory / "dbos.sqlite",
            service._d6_root_worker_observation(run_directory, row, worker_status),
            agent_authority_json=authority_json,
            historical_readonly=True,
            include_execution_evidence=True,
        )
        if (
            projection.status != "failed"
            or projection.reason_code != "strict_execution_failed"
            or projection._execution_occupied is not False
            or projection.agent_invocations is None
        ):
            raise OperatorReconciliationError("dbos_terminal_unproven")
        dbos_status = service._read_dbos_status(
            run_directory / "dbos.sqlite",
            workflow_id,
            reject_incomplete_schema=True,
        )
        tree, workflow_rows, operation_rows = _read_tree(
            reserved.snapshot,
            ledger,
            run_directory / "dbos.sqlite",
        )
        execution_evidence = projection._execution_evidence
        if execution_evidence is None:
            raise OperatorReconciliationError("execution_evidence_incomplete")
        if dbos_status != "ERROR":
            raise OperatorReconciliationError("dbos_terminal_unproven")
        proof_summary = _verify_execution_evidence(
            reserved=reserved,
            execution_evidence=execution_evidence,
            workflow_rows=workflow_rows,
            operation_rows=operation_rows,
            tree=tree,
            dbos_status=dbos_status,
            agent_invocations=projection.agent_invocations,
            run_directory=run_directory,
        )

        target_terminal = _d6_terminal_envelope(
            reserved,
            status="failed",
            reason_code="strict_execution_failed",
        )
        claim, claim_identity_sha256 = _verify_workspace_claim(
            state_root,
            reserved,
            allow_missing=allow_missing_claim,
        )
        proof_sha256 = _proof_digest(
            reserved,
            worker_status,
            run_directory,
            dbos_status,
            workflow_rows,
            operation_rows,
            execution_evidence,
        )
        return _RunEvaluation(
            row=row,
            reservation=reservation,
            reserved=reserved,
            inspection=inspection,
            run_directory=run_directory,
            terminal=terminal_value,
            terminal_bytes=terminal_bytes,
            target_terminal=target_terminal,
            worker_status=worker_status,
            claim=claim,
            claim_identity_sha256=claim_identity_sha256,
            proof_sha256=proof_sha256,
            proof_summary=proof_summary,
        )
    except OperatorReconciliationError:
        raise
    except Exception:
        raise OperatorReconciliationError("evidence_unavailable_or_inconsistent") from None


def _verified_operator_failed_terminal(
    state_root: Path,
    row: Any,
    reserved: Any,
) -> bool:
    """Verify a CLI-written failed terminal against its prepared proof and audit."""
    try:
        manifest = reserved.context.manifest
        run_directory = reserved.run_directory
        reservation = StrictWorkflowRequestStore(state_root).read_binding(row.run_id)
        if (
            reservation is None
            or reservation.run_format_version != 3
            or reservation.workflow_id != row.workflow_id
            or reservation.run_id != row.run_id
            or reservation.request_digest != row.request_digest
            or reserved.reservation != reservation
            or manifest.workflow_id != row.workflow_id
            or manifest.run_id != row.run_id
            or manifest.request_digest != row.request_digest
            or manifest.contract_sha256 != reservation.contract_sha256
            or manifest.binding_digest != reservation.binding_digest
            or manifest.graph_sha256 != reservation.graph_sha256
        ):
            return False

        audit = _read_audit(run_directory / _AUDIT_FILENAME)
        if audit is None:
            return False
        if (
            audit.get("workflow_id") != row.workflow_id
            or audit.get("run_id") != row.run_id
            or audit.get("request_digest") != reservation.request_digest
            or audit.get("binding_digest") != reservation.binding_digest
            or audit.get("contract_sha256") != reservation.contract_sha256
            or audit.get("graph_sha256") != reservation.graph_sha256
            or audit.get("original_request_state")
            not in {"starting", "running", "needs_reconciliation"}
            or row.state not in {audit.get("original_request_state"), "failed"}
        ):
            return False

        target_terminal = _d6_terminal_envelope(
            reserved,
            status="failed",
            reason_code="strict_execution_failed",
        )
        target_path = run_directory / "d6-terminal.json"
        target_bytes = service._read_regular_file(target_path, limit=256 * 1024)
        target_value = service._strict_json(target_bytes)
        if (
            type(target_value) is not dict
            or canonical_json(target_value) != canonical_json(target_terminal)
            or audit.get("target_terminal_sha256") != _json_sha256(target_terminal)
        ):
            return False

        original_bytes = _audit_original_terminal_bytes(audit)
        original_value = service._strict_json(original_bytes)
        expected_original = _d6_terminal_envelope(
            reserved,
            status="needs_reconciliation",
            reason_code="strict_execution_uncertain",
        )
        if type(original_value) is not dict or canonical_json(original_value) != canonical_json(
            expected_original
        ):
            return False

        worker_status = _verify_worker_failure(state_root, row, run_directory)
        authority_path = run_directory / "agent-authority.json"
        if _is_symlink_or_junction(authority_path):
            return False
        authority_json = (
            service._read_regular_file(authority_path, limit=16 * 1024).decode(
                "utf-8", errors="strict"
            )
            if authority_path.exists()
            else None
        )
        ledger = ChildInvocationLedgerV2(run_directory, reserved.context)
        projection = project_d6_tree_status(
            reserved.snapshot,
            ledger,
            run_directory / "dbos.sqlite",
            service._d6_root_worker_observation(run_directory, row, worker_status),
            agent_authority_json=authority_json,
            historical_readonly=True,
            include_execution_evidence=True,
        )
        if (
            projection.status != "failed"
            or projection.reason_code != "strict_execution_failed"
            or projection._execution_occupied is not False
            or projection.agent_invocations is None
        ):
            return False
        dbos_status = service._read_dbos_status(
            run_directory / "dbos.sqlite",
            row.workflow_id,
            reject_incomplete_schema=True,
        )
        tree, workflow_rows, operation_rows = _read_tree(
            reserved.snapshot,
            ledger,
            run_directory / "dbos.sqlite",
        )
        execution_evidence = projection._execution_evidence
        if execution_evidence is None:
            return False
        if dbos_status != "ERROR":
            return False
        proof_summary = _verify_execution_evidence(
            reserved=reserved,
            execution_evidence=execution_evidence,
            workflow_rows=workflow_rows,
            operation_rows=operation_rows,
            tree=tree,
            dbos_status=dbos_status,
            agent_invocations=projection.agent_invocations,
            run_directory=run_directory,
        )
        proof_sha256 = _proof_digest(
            reserved,
            worker_status,
            run_directory,
            dbos_status,
            workflow_rows,
            operation_rows,
            execution_evidence,
        )
        saved_summary = audit.get("proof_summary")
        if (
            audit.get("proof_sha256") != proof_sha256
            or type(saved_summary) is not dict
            or canonical_json(saved_summary) != canonical_json(proof_summary)
            or type(audit.get("claim_identity_sha256")) is not str
        ):
            return False
        claim, claim_identity_sha256 = _verify_workspace_claim(
            state_root,
            reserved,
            allow_missing=True,
        )
        return claim is None or claim_identity_sha256 == audit["claim_identity_sha256"]
    except Exception:
        return False


def _verify_worker_failure(state_root: Path, row: Any, run_directory: Path) -> Any:
    status_path = run_directory / "worker-entry-status.json"
    try:
        status_value = service._strict_json(service._read_regular_file(status_path, limit=4096))
    except Exception:
        raise OperatorReconciliationError("worker_failure_unproven") from None
    if (
        type(status_value) is not dict
        or set(status_value) != {"state", "exit_code", "error_code"}
        or status_value.get("state") != "failed"
        or status_value.get("exit_code") != 1
        or status_value.get("error_code") != "worker_exit_nonzero"
    ):
        raise OperatorReconciliationError("worker_failure_unproven")

    identities: list[tuple[int, dict[str, Any]]] = []
    for name, expected_mode in (
        ("start-worker.json", "start"),
        ("recovery-worker.json", "recover"),
    ):
        path = run_directory / name
        if _is_symlink_or_junction(path):
            raise OperatorReconciliationError("worker_identity_unverified")
        if not path.exists():
            continue
        try:
            identity = service._strict_json(service._read_regular_file(path, limit=32 * 1024))
        except Exception:
            raise OperatorReconciliationError("worker_identity_unverified") from None
        if type(identity) is not dict or identity.get("mode") != expected_mode:
            raise OperatorReconciliationError("worker_identity_unverified")
        identities.append((path.stat().st_mtime_ns, identity))
    if not identities:
        raise OperatorReconciliationError("worker_identity_unverified")
    identity = max(identities, key=lambda item: item[0])[1]
    worker_status = service._d6_persisted_worker_exit_status(
        run_directory,
        row,
        {"mode": identity.get("mode"), "parent_pid": identity.get("parent_pid")},
    )
    if (
        worker_status is None
        or worker_status.run_id != row.run_id
        or worker_status.workflow_id != row.workflow_id
        or worker_status.state != "failed"
        or type(worker_status.returncode) is not int
        or worker_status.returncode == 0
    ):
        raise OperatorReconciliationError("worker_failure_unproven")
    observation = service._d6_root_worker_observation(run_directory, row, worker_status)
    if observation.ownership_verified is not True or observation.alive is not False:
        raise OperatorReconciliationError("worker_identity_unverified")
    return worker_status


def _verify_workspace_claim(
    state_root: Path,
    reserved: Any,
    *,
    allow_missing: bool,
) -> tuple[WorktreeClaim | None, str | None]:
    manifest = reserved.context.manifest
    revision = reserved.snapshot.revision(manifest.definition_id, manifest.definition_revision)
    contract = revision.contract
    if contract is None or contract.worktree_admission is None:
        raise OperatorReconciliationError("workspace_claim_unverified")
    admission = prepare_worktree_admission(
        contract.worktree_admission,
        revision.definition,
        reserved.snapshot.root_input,
        manifest.workspace_root,
        (manifest.workspace_root,),
    )
    store = WorktreeClaimStore(state_root)
    claim = store.find_run_readonly(manifest.run_id)
    if claim is None:
        if allow_missing:
            return None, None
        raise OperatorReconciliationError("workspace_claim_missing")
    try:
        verified = verify_admission_claim(
            state_root,
            admission,
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            read_only=True,
        )
    except Exception:
        raise OperatorReconciliationError("workspace_claim_unverified") from None
    if verified != claim or claim.state not in {"claimed", "prepared"}:
        raise OperatorReconciliationError("workspace_claim_unverified")
    claim_identity = {
        "run_id": claim.run_id,
        "workflow_id": claim.workflow_id,
        "request_digest": claim.request_digest,
        "repository_common_dir": claim.repository_common_dir,
        "worktree_path": claim.worktree_path,
        "branch_ref": claim.branch_ref,
        "base_ref": claim.base_ref,
        "base_oid": claim.base_oid,
    }
    digest = hashlib.sha256(_canonical_json(claim_identity).encode("utf-8")).hexdigest()
    return claim, digest


def _verify_execution_evidence(
    *,
    reserved: Any,
    execution_evidence: Any,
    workflow_rows: Sequence[Any],
    operation_rows: Sequence[Any],
    tree: Any,
    dbos_status: str | None,
    agent_invocations: tuple[Any, ...] | None,
    run_directory: Path,
) -> dict[str, int]:
    manifest = reserved.context.manifest
    task_map = _pinned_task_map(
        reserved.snapshot.revision(manifest.definition_id, manifest.definition_revision).definition
    )
    journal = execution_evidence.node_observations
    if journal is None:
        raise OperatorReconciliationError("execution_evidence_incomplete")
    binding = _d6_execution_checkpoint_binding(manifest)
    checkpoint_store = ExecutionCheckpointStore.open_read_only(run_directory, binding)
    store_summary = checkpoint_store.inspect()
    checkpoints = _read_all_checkpoints(checkpoint_store, store_summary.checkpoint_count)
    command_database = run_directory / _COMMAND_DATABASE_FILENAME
    return _verify_execution_facts(
        manifest=manifest,
        execution_evidence=execution_evidence,
        journal=journal,
        task_map=task_map,
        workflow_rows=workflow_rows,
        operation_rows=operation_rows,
        tree=tree,
        dbos_status=dbos_status,
        agent_invocations=agent_invocations,
        store_summary=store_summary,
        checkpoints=checkpoints,
        command_database_present=(
            _is_symlink_or_junction(command_database) or command_database.exists()
        ),
    )


def _verify_execution_facts(
    *,
    manifest: Any,
    execution_evidence: Any,
    journal: Any,
    task_map: Mapping[str, tuple[str, str, dict[str, Any]]],
    workflow_rows: Sequence[Any],
    operation_rows: Sequence[Any],
    tree: Any,
    dbos_status: str | None,
    agent_invocations: tuple[Any, ...] | None,
    store_summary: Any,
    checkpoints: Sequence[ExecutionCheckpointRecord],
    command_database_present: bool,
) -> dict[str, int]:
    if journal is None:
        raise OperatorReconciliationError("execution_evidence_incomplete")
    if (
        dbos_status != "ERROR"
        or len(workflow_rows) != 1
        or workflow_rows[0].workflow_id != manifest.workflow_id
        or workflow_rows[0].status != "ERROR"
        or workflow_rows[0].name != "d6.native.root.v1"
        or workflow_rows[0].parent_workflow_id not in (None, "")
        or type(workflow_rows[0].error) is not str
        or not workflow_rows[0].error
        or workflow_rows[0].output is not None
    ):
        raise OperatorReconciliationError("dbos_terminal_unproven")
    if (
        tree.records
        or tree.receipts
        or execution_evidence.native_root_status != "ERROR"
        or execution_evidence.root.root_run_id != manifest.run_id
        or execution_evidence.root.workflow_id != manifest.workflow_id
        or execution_evidence.root.execution_id != manifest.run_id
        or execution_evidence.root.definition_id != manifest.definition_id
        or execution_evidence.root.definition_revision != manifest.definition_revision
        or execution_evidence.children
        or execution_evidence.agent_invocations != ()
        or agent_invocations != ()
    ):
        raise OperatorReconciliationError("external_execution_unproven")
    if command_database_present:
        raise OperatorReconciliationError("external_execution_unproven")
    completed_nodes, failed_switch = _verify_journal(journal, task_map, manifest)
    if (
        store_summary.run_id != manifest.run_id
        or store_summary.workflow_id != manifest.workflow_id
        or store_summary.execution_id != manifest.run_id
        or store_summary.definition_id != manifest.definition_id
        or store_summary.definition_revision != manifest.definition_revision
        or store_summary.lineage_count != 0
    ):
        raise OperatorReconciliationError("execution_checkpoint_unproven")
    _verify_checkpoints(checkpoints, completed_nodes, failed_switch, manifest)

    if not operation_rows:
        raise OperatorReconciliationError("dbos_operations_incomplete")
    for operation in operation_rows:
        if (
            operation.workflow_id != manifest.workflow_id
            or type(operation.function_id) is not int
            or operation.function_id < 0
            or type(operation.function_name) is not str
            or not operation.function_name.startswith(_VARIABLE_OPERATION_PREFIX)
            or operation.output is None
            or operation.error is not None
            or operation.child_workflow_id is not None
            or operation.serialization != "py_pickle"
        ):
            raise OperatorReconciliationError("external_execution_unproven")
    return {
        "pure_nodes_completed": len(completed_nodes),
        "failed_switches": 1,
        "journal_attempts": len(journal.attempts),
        "journal_events": len(journal.events),
        "checkpoint_invocations": store_summary.invocation_count,
        "checkpoints": len(checkpoints),
        "dbos_operations": len(operation_rows),
        "child_records": len(tree.records),
        "child_receipts": len(tree.receipts),
        "agent_invocations": len(agent_invocations),
    }


def _verify_journal(
    journal: Any,
    task_map: Mapping[str, tuple[str, str, dict[str, Any]]],
    manifest: Any,
) -> tuple[tuple[tuple[str, int], ...], tuple[str, int]]:
    summary = journal.summary
    events = journal.events
    attempts = journal.attempts
    if (
        summary.schema_version != 2
        or summary.coverage != "partial"
        or summary.reason_codes
        or summary.observed_attempt_count != 1
        or summary.accepted_attempt_count != 1
        or summary.excluded_attempt_count != 0
        or summary.observed_event_count != len(events)
        or summary.accepted_event_count != len(events)
        or summary.excluded_event_count != 0
        or summary.open_attempt_count != 0
        or len(attempts) != 1
        or not events
    ):
        raise OperatorReconciliationError("execution_journal_incomplete")
    attempt = attempts[0]
    if (
        attempt.state != "observed_raised"
        or attempt.event_count != len(events)
        or attempt.last_sequence != len(events)
        or summary.latest_event_id != events[-1].event_id
        or events[0].kind != "attempt_started"
        or events[-1].kind != "attempt_raised"
    ):
        raise OperatorReconciliationError("execution_journal_incomplete")
    _verify_execution_identity(attempt.identity, manifest)
    completed: list[tuple[str, int]] = []
    failed: tuple[str, int] | None = None
    cursor = 1
    expected_ordinal = 1
    while cursor < len(events) - 1:
        if cursor + 1 >= len(events) - 1:
            raise OperatorReconciliationError("execution_journal_incomplete")
        started, finished = events[cursor], events[cursor + 1]
        if (
            started.kind != "task_started"
            or started.attempt_id != attempt.attempt_id
            or finished.attempt_id != attempt.attempt_id
            or finished.kind not in {"task_completed", "task_failed"}
            or started.sequence != cursor + 1
            or finished.sequence != cursor + 2
            or started.event_id >= finished.event_id
        ):
            raise OperatorReconciliationError("execution_journal_incomplete")
        node = started.node_identity
        finished_node = finished.node_identity
        if node is None or finished_node is None:
            raise OperatorReconciliationError("execution_journal_incomplete")
        _verify_node_identity(node, manifest)
        _verify_node_identity(finished_node, manifest)
        pointer = node.node_pointer
        task = task_map.get(pointer)
        if (
            task is None
            or finished_node != node
            or started.task_ordinal != expected_ordinal
            or finished.task_ordinal != expected_ordinal
            or started.operation != task[1]
            or finished.operation != task[1]
        ):
            raise OperatorReconciliationError("execution_identity_mismatch")
        operation = task[1]
        task_spec = task[2]
        if finished.kind == "task_completed":
            if not _pure_task(task[0], operation, task_spec):
                raise OperatorReconciliationError("external_execution_unproven")
            if finished.failure_phase is not None:
                raise OperatorReconciliationError("execution_journal_incomplete")
            completed.append((pointer, expected_ordinal))
        else:
            if (
                failed is not None
                or operation != "switch"
                or type(task_spec.get("switch")) not in {dict, list}
                or finished.failure_phase != "operation"
                or cursor + 3 != len(events)
            ):
                raise OperatorReconciliationError("external_execution_unproven")
            failed = (pointer, expected_ordinal)
        cursor += 2
        expected_ordinal += 1
    if cursor != len(events) - 1 or failed is None or not completed:
        raise OperatorReconciliationError("execution_journal_incomplete")
    return tuple(completed), failed


def _pure_task(task_name: str, operation: str, task_spec: dict[str, Any]) -> bool:
    if operation == "set":
        return True
    return operation == "call" and task_spec.get("call") == _PURE_CALL_NAME


def _verify_checkpoints(
    checkpoints: Sequence[ExecutionCheckpointRecord],
    completed_nodes: tuple[tuple[str, int], ...],
    failed_switch: tuple[str, int],
    manifest: Any,
) -> None:
    expected: dict[str, tuple[int, set[str]]] = {
        pointer: (ordinal, {"PRE", "POST"}) for pointer, ordinal in completed_nodes
    }
    expected[failed_switch[0]] = (failed_switch[1], {"PRE"})
    records_by_pointer: dict[str, list[ExecutionCheckpointRecord]] = defaultdict(list)
    for record in checkpoints:
        identity = record.invocation
        if (
            identity.execution_id != manifest.run_id
            or identity.definition_id != manifest.definition_id
            or identity.definition_revision != manifest.definition_revision
            or identity.iteration_vector != ()
            or identity.scope != "do"
            or identity.node_pointer not in expected
            or identity.ordinal != expected[identity.node_pointer][0]
        ):
            raise OperatorReconciliationError("execution_checkpoint_unproven")
        records_by_pointer[identity.node_pointer].append(record)
    if set(records_by_pointer) != set(expected):
        raise OperatorReconciliationError("execution_checkpoint_unproven")
    for pointer, (_ordinal, expected_kinds) in expected.items():
        records = records_by_pointer[pointer]
        kinds = {record.kind for record in records}
        if len(records) != len(expected_kinds) or kinds != expected_kinds:
            raise OperatorReconciliationError("execution_checkpoint_unproven")
        if len({record.invocation.invocation_id for record in records}) != 1:
            raise OperatorReconciliationError("execution_checkpoint_unproven")
        for record in records:
            if record.kind == "PRE":
                if record.input_origin != "EXECUTED" or record.output_origin is not None:
                    raise OperatorReconciliationError("execution_checkpoint_unproven")
            elif record.kind == "POST":
                if record.input_origin is not None or record.output_origin != "EXECUTED":
                    raise OperatorReconciliationError("execution_checkpoint_unproven")


def _read_all_checkpoints(
    store: ExecutionCheckpointStore,
    expected_count: int,
) -> tuple[ExecutionCheckpointRecord, ...]:
    records: list[ExecutionCheckpointRecord] = []
    offset = 0
    while offset < expected_count:
        page = store.list_checkpoints(limit=512, offset=offset)
        if not page:
            raise OperatorReconciliationError("execution_checkpoint_unproven")
        records.extend(page)
        offset += len(page)
    if len(records) != expected_count:
        raise OperatorReconciliationError("execution_checkpoint_unproven")
    return tuple(records)


def _verify_execution_identity(identity: Any, manifest: Any) -> None:
    if (
        identity.root_run_id != manifest.run_id
        or identity.workflow_id != manifest.workflow_id
        or identity.execution_id != manifest.run_id
        or identity.definition_id != manifest.definition_id
        or identity.definition_revision != manifest.definition_revision
    ):
        raise OperatorReconciliationError("execution_identity_mismatch")


def _verify_node_identity(identity: Any, manifest: Any) -> None:
    _verify_execution_identity(identity, manifest)
    if identity.iteration_vector != ():
        raise OperatorReconciliationError("execution_identity_mismatch")


def _proof_digest(
    reserved: Any,
    worker_status: Any,
    run_directory: Path,
    dbos_status: str | None,
    workflow_rows: Sequence[Any],
    operation_rows: Sequence[Any],
    evidence: Any,
) -> str:
    manifest = reserved.context.manifest
    worker_files = {}
    for name in (
        "worker-entry-status.json",
        "worker-lifecycle.jsonl",
        "start-worker.json",
        "recovery-worker.json",
    ):
        path = run_directory / name
        if not _is_symlink_or_junction(path) and path.is_file():
            worker_files[name] = _file_sha256(path)
    journal = evidence.node_observations
    checkpoint_store = ExecutionCheckpointStore.open_read_only(
        run_directory,
        _d6_execution_checkpoint_binding(manifest),
    )
    store_summary = checkpoint_store.inspect()
    checkpoints = _read_all_checkpoints(checkpoint_store, store_summary.checkpoint_count)
    value = {
        "workflow_id": manifest.workflow_id,
        "run_id": manifest.run_id,
        "request_digest": manifest.request_digest,
        "definition_id": manifest.definition_id,
        "definition_revision": manifest.definition_revision,
        "source_sha256": manifest.source_sha256,
        "contract_sha256": manifest.contract_sha256,
        "binding_digest": manifest.binding_digest,
        "graph_sha256": manifest.graph_sha256,
        "worker_state": worker_status.state,
        "worker_returncode": worker_status.returncode,
        "worker_launch_id": worker_status.launch_id,
        "worker_files": worker_files,
        "dbos_status": dbos_status,
        "workflows": [
            {
                "workflow_id": row.workflow_id,
                "status": row.status,
                "name": row.name,
                "parent_workflow_id": row.parent_workflow_id,
                "has_output": row.output is not None,
                "has_error": row.error is not None,
            }
            for row in workflow_rows
        ],
        "operations": [
            {
                "workflow_id": row.workflow_id,
                "function_id": row.function_id,
                "function_name": row.function_name,
                "has_output": row.output is not None,
                "has_error": row.error is not None,
                "has_child": row.child_workflow_id is not None,
                "serialization": row.serialization,
            }
            for row in operation_rows
        ],
        "journal": {
            "summary": _journal_summary_value(journal.summary),
            "attempts": [
                {
                    "attempt_id": item.attempt_id,
                    "state": item.state,
                    "last_sequence": item.last_sequence,
                    "event_count": item.event_count,
                }
                for item in journal.attempts
            ],
            "events": [
                {
                    "event_id": item.event_id,
                    "attempt_id": item.attempt_id,
                    "sequence": item.sequence,
                    "kind": item.kind,
                    "node_pointer": (
                        None if item.node_identity is None else item.node_identity.node_pointer
                    ),
                    "operation": item.operation,
                    "failure_phase": item.failure_phase,
                    "task_ordinal": item.task_ordinal,
                }
                for item in journal.events
            ],
        },
        "checkpoints": [
            {
                "checkpoint_id": record.checkpoint_id,
                "node_pointer": record.invocation.node_pointer,
                "ordinal": record.invocation.ordinal,
                "invocation_id": record.invocation.invocation_id,
                "kind": record.kind,
                "checkpoint_sha256": record.checkpoint_sha256,
                "input_origin": record.input_origin,
                "output_origin": record.output_origin,
            }
            for record in checkpoints
        ],
        "child_records": 0,
        "child_receipts": 0,
        "agent_invocations": 0,
    }
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _journal_summary_value(summary: Any) -> dict[str, Any]:
    return {
        "schema_version": summary.schema_version,
        "coverage": summary.coverage,
        "reason_codes": list(summary.reason_codes),
        "observed_attempt_count": summary.observed_attempt_count,
        "accepted_attempt_count": summary.accepted_attempt_count,
        "excluded_attempt_count": summary.excluded_attempt_count,
        "observed_event_count": summary.observed_event_count,
        "accepted_event_count": summary.accepted_event_count,
        "excluded_event_count": summary.excluded_event_count,
        "open_attempt_count": summary.open_attempt_count,
        "latest_event_id": summary.latest_event_id,
    }


def _write_failed_terminal(evaluation: _RunEvaluation, expected_sha256: str) -> None:
    try:
        _write_d6_terminal(
            evaluation.run_directory,
            evaluation.target_terminal,
            expected_existing_sha256=expected_sha256,
        )
    except Exception:
        raise OperatorReconciliationError("terminal_write_failed") from None


def _promote_request_terminal(state_root: Path, evaluation: _RunEvaluation) -> None:
    try:
        expected_version = StrictWorkflowRequestStore(state_root).inspect().user_version
        if not service._promote_inspected_terminal_state(
            state_root,
            evaluation.row,
            evaluation.inspection,
            expected_user_version=expected_version,
        ):
            row = service._find_workflow(state_root, evaluation.workflow_id)
            if row is None or row.state != "failed":
                raise OperatorReconciliationError("request_promotion_failed")
    except OperatorReconciliationError:
        raise
    except Exception:
        raise OperatorReconciliationError("request_promotion_failed") from None


def _new_audit(evaluation: _RunEvaluation) -> dict[str, Any]:
    if evaluation.claim_identity_sha256 is None:
        raise OperatorReconciliationError("workspace_claim_unverified")
    return {
        "format_version": 1,
        "action": "reconcile_failed_d6_native_run",
        "phase": "prepared",
        "operator": getpass.getuser(),
        "workflow_id": evaluation.workflow_id,
        "run_id": evaluation.run_id,
        "request_digest": evaluation.reservation.request_digest,
        "binding_digest": evaluation.reservation.binding_digest,
        "contract_sha256": evaluation.reservation.contract_sha256,
        "graph_sha256": evaluation.reservation.graph_sha256,
        "original_request_state": evaluation.row.state,
        "original_terminal_base64": base64.b64encode(evaluation.terminal_bytes).decode("ascii"),
        "original_terminal_sha256": hashlib.sha256(evaluation.terminal_bytes).hexdigest(),
        "target_terminal_sha256": _json_sha256(evaluation.target_terminal),
        "claim_identity_sha256": evaluation.claim_identity_sha256,
        "proof_sha256": evaluation.proof_sha256,
        "proof_summary": dict(evaluation.proof_summary),
        "prepared_at": _timestamp(),
        "completed_at": None,
    }


_AUDIT_KEYS = frozenset(
    {
        "format_version",
        "action",
        "phase",
        "operator",
        "workflow_id",
        "run_id",
        "request_digest",
        "binding_digest",
        "contract_sha256",
        "graph_sha256",
        "original_request_state",
        "original_terminal_base64",
        "original_terminal_sha256",
        "target_terminal_sha256",
        "claim_identity_sha256",
        "proof_sha256",
        "proof_summary",
        "prepared_at",
        "completed_at",
    }
)


def _read_audit(path: Path) -> dict[str, Any] | None:
    if _is_symlink_or_junction(path):
        raise OperatorReconciliationError("audit_record_unavailable")
    if not path.exists():
        return None
    try:
        value = service._strict_json(service._read_regular_file(path, limit=_MAX_AUDIT_BYTES))
    except Exception:
        raise OperatorReconciliationError("audit_record_unavailable") from None
    if type(value) is not dict or set(value) != _AUDIT_KEYS:
        raise OperatorReconciliationError("audit_record_unavailable")
    if (
        value.get("format_version") != 1
        or value.get("action") != "reconcile_failed_d6_native_run"
        or value.get("phase") not in {"prepared", "completed"}
    ):
        raise OperatorReconciliationError("audit_record_unavailable")
    return value


def _validate_saved_audit(audit: dict[str, Any], evaluation: _RunEvaluation) -> None:
    reservation = evaluation.reservation
    if (
        audit.get("workflow_id") != evaluation.workflow_id
        or audit.get("run_id") != evaluation.run_id
        or audit.get("request_digest") != reservation.request_digest
        or audit.get("binding_digest") != reservation.binding_digest
        or audit.get("contract_sha256") != reservation.contract_sha256
        or audit.get("graph_sha256") != reservation.graph_sha256
        or audit.get("target_terminal_sha256") != _json_sha256(evaluation.target_terminal)
        or type(audit.get("original_request_state")) is not str
        or type(audit.get("proof_sha256")) is not str
        or type(audit.get("claim_identity_sha256")) is not str
    ):
        raise OperatorReconciliationError("audit_record_conflict")
    _audit_original_terminal_bytes(audit)
    if evaluation.claim_identity_sha256 is not None and (
        audit["claim_identity_sha256"] != evaluation.claim_identity_sha256
    ):
        raise OperatorReconciliationError("workspace_claim_changed")
    _validate_same_proof(audit, evaluation)


def _audit_original_terminal_bytes(audit: Mapping[str, Any]) -> bytes:
    encoded = audit.get("original_terminal_base64")
    expected = audit.get("original_terminal_sha256")
    if type(encoded) is not str or type(expected) is not str:
        raise OperatorReconciliationError("audit_record_unavailable")
    try:
        value = base64.b64decode(encoded, validate=True)
    except Exception:
        raise OperatorReconciliationError("audit_record_unavailable") from None
    if hashlib.sha256(value).hexdigest() != expected:
        raise OperatorReconciliationError("audit_record_unavailable")
    terminal = service._strict_json(value)
    if type(terminal) is not dict or terminal.get("status") != "needs_reconciliation":
        raise OperatorReconciliationError("audit_record_unavailable")
    return value


def _validate_same_proof(audit: Mapping[str, Any], evaluation: _RunEvaluation) -> None:
    if audit.get("proof_sha256") != evaluation.proof_sha256:
        raise OperatorReconciliationError("execution_evidence_changed")


def _validate_resume_state(evaluation: _RunEvaluation, audit: Mapping[str, Any]) -> None:
    if evaluation.row.state not in {audit.get("original_request_state"), "failed"}:
        raise OperatorReconciliationError("request_state_conflict")
    if evaluation.terminal.get("status") == "needs_reconciliation":
        if evaluation.row.state == "failed":
            raise OperatorReconciliationError("resume_state_conflict")
        original = _audit_original_terminal_bytes(audit)
        if hashlib.sha256(evaluation.terminal_bytes).digest() != hashlib.sha256(original).digest():
            raise OperatorReconciliationError("terminal_evidence_changed")
    elif evaluation.terminal.get("status") == "failed":
        if evaluation.row.state not in {audit.get("original_request_state"), "failed"}:
            raise OperatorReconciliationError("resume_state_conflict")
    else:
        raise OperatorReconciliationError("resume_state_conflict")


def _require_initial_state(evaluation: _RunEvaluation) -> None:
    if (
        evaluation.inspection.status != "needs_reconciliation"
        or evaluation.terminal.get("status") != "needs_reconciliation"
        or evaluation.row.state not in {"starting", "running", "needs_reconciliation"}
    ):
        raise OperatorReconciliationError("run_not_needs_reconciliation")


def _require_failed_terminal(evaluation: _RunEvaluation) -> None:
    if (
        evaluation.inspection.status != "failed"
        or evaluation.terminal.get("status") != "failed"
        or evaluation.terminal.get("reason_code") != "strict_execution_failed"
        or service._verified_terminal_evidence_identity(evaluation.row, evaluation.inspection)
        != (evaluation.workflow_id, evaluation.run_id)
    ):
        raise OperatorReconciliationError("terminal_evidence_unverified")


def _require_completed_state(evaluation: _RunEvaluation) -> None:
    _require_failed_terminal(evaluation)
    if evaluation.row.state != "failed" or evaluation.claim is not None:
        raise OperatorReconciliationError("completion_state_unverified")


def _write_audit(path: Path, value: dict[str, Any], *, replace_existing: bool) -> None:
    if _is_symlink_or_junction(path):
        raise OperatorReconciliationError("audit_record_unavailable")
    if path.exists() != replace_existing:
        raise OperatorReconciliationError("audit_record_conflict")
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    payload = (_canonical_json(value) + "\n").encode("utf-8")
    try:
        with temp_path.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if _is_symlink_or_junction(path):
            raise OperatorReconciliationError("audit_record_conflict")
        os.replace(temp_path, path)
    except OperatorReconciliationError:
        if temp_path.exists():
            temp_path.unlink()
        raise
    except Exception:
        if temp_path.exists():
            temp_path.unlink()
        raise OperatorReconciliationError("audit_write_failed") from None


def _dry_run_report(evaluation: _RunEvaluation, audit: dict[str, Any] | None) -> dict[str, object]:
    if audit is None:
        _require_initial_state(evaluation)
        status = "eligible"
    else:
        _validate_saved_audit(audit, evaluation)
        if audit["phase"] == "completed":
            _require_completed_state(evaluation)
            status = "already_completed"
        else:
            _validate_resume_state(evaluation, audit)
            status = "resumable"
    return _report(evaluation, mode="dry-run", status=status)


def _report(
    evaluation: _RunEvaluation,
    *,
    mode: str,
    status: str,
) -> dict[str, object]:
    return {
        "mode": mode,
        "status": status,
        "workflow_id": evaluation.workflow_id,
        "run_id": evaluation.run_id,
        "projection": evaluation.inspection.status,
        "worker": "failed_and_stopped",
        "dbos": "ERROR",
        "external_dispatch": "none_proven",
        "claim": "verified" if evaluation.claim is not None else "already_released",
        "proof_sha256": evaluation.proof_sha256,
        "evidence": dict(evaluation.proof_summary),
        "planned_actions": [
            "write D6 failed terminal evidence",
            "promote this request to failed through the existing CAS writer",
            "release only this workflow/run claim after terminal verification",
        ],
    }


def _validate_ids(workflow_id: str, run_id: str) -> None:
    try:
        if service._normalize_workflow_id(workflow_id) != workflow_id:
            raise ValueError
        if service._RUN_ID.fullmatch(run_id) is None:
            raise ValueError
    except Exception:
        raise OperatorReconciliationError("run_identity_invalid") from None


def _canonical_json(value: Any) -> str:
    return canonical_json(value)


def _json_sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(128 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-bridge-workflow-reconcile",
        description="Reconcile one explicitly named, proven failed native D6 Workflow run",
    )
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--workflow-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--apply", action="store_true", help="persist the verified reconciliation")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = _parser().parse_args(None if argv is None else list(argv))
    try:
        if args.state_root is None:
            from .manager import default_workflow_state_root

            state_root = default_workflow_state_root()
        else:
            state_root = args.state_root
        report = reconcile_run(
            state_root,
            workflow_id=args.workflow_id,
            run_id=args.run_id,
            apply=args.apply,
        )
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0
    except OperatorReconciliationError as error:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry-run",
                    "status": "rejected",
                    "reason": error.reason_code,
                    "workflow_id": args.workflow_id,
                    "run_id": args.run_id,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2
    except Exception:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry-run",
                    "status": "error",
                    "reason": "reconciliation_state_unavailable",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
