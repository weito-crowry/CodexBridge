from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows import operator_reconciliation as reconciliation
from codex_bridge.workflows.git_worktree import WorktreeClaim, WorktreeClaimStore

_WORKFLOW_ID = "11111111-1111-4111-8111-111111111111"
_RUN_ID = "run-" + "a" * 32
_DEFINITION_ID = "22222222-2222-4222-8222-222222222222"


def _identity(pointer: str | None = None, *, workflow_id: str = _WORKFLOW_ID) -> Any:
    if pointer is None:
        return SimpleNamespace(
            root_run_id=_RUN_ID,
            workflow_id=workflow_id,
            execution_id=_RUN_ID,
            definition_id=_DEFINITION_ID,
            definition_revision=1,
        )
    return SimpleNamespace(
        root_run_id=_RUN_ID,
        workflow_id=workflow_id,
        execution_id=_RUN_ID,
        definition_id=_DEFINITION_ID,
        definition_revision=1,
        node_pointer=pointer,
        iteration_vector=(),
    )


def _execution_facts() -> dict[str, Any]:
    pointers = ("/do/0/first", "/do/1/second", "/do/2/route")
    task_map = {
        pointers[0]: ("first", "call", {"call": "codexbridge-variable"}),
        pointers[1]: ("second", "set", {"set": {"value": True}}),
        pointers[2]: ("route", "switch", {"switch": []}),
    }
    events: list[Any] = [
        SimpleNamespace(
            event_id=1,
            attempt_id="attempt-1",
            sequence=1,
            kind="attempt_started",
            node_identity=None,
            operation=None,
            failure_phase=None,
            task_ordinal=None,
        )
    ]
    event_id = 2
    sequence = 2
    for ordinal, pointer in enumerate(pointers, start=1):
        operation = task_map[pointer][1]
        events.append(
            SimpleNamespace(
                event_id=event_id,
                attempt_id="attempt-1",
                sequence=sequence,
                kind="task_started",
                node_identity=_identity(pointer),
                operation=operation,
                failure_phase=None,
                task_ordinal=ordinal,
            )
        )
        event_id += 1
        sequence += 1
        events.append(
            SimpleNamespace(
                event_id=event_id,
                attempt_id="attempt-1",
                sequence=sequence,
                kind="task_failed" if pointer == pointers[-1] else "task_completed",
                node_identity=_identity(pointer),
                operation=operation,
                failure_phase="operation" if pointer == pointers[-1] else None,
                task_ordinal=ordinal,
            )
        )
        event_id += 1
        sequence += 1
    events.append(
        SimpleNamespace(
            event_id=event_id,
            attempt_id="attempt-1",
            sequence=sequence,
            kind="attempt_raised",
            node_identity=None,
            operation=None,
            failure_phase=None,
            task_ordinal=None,
        )
    )
    attempt_identity = _identity()
    attempt = SimpleNamespace(
        attempt_id="attempt-1",
        identity=attempt_identity,
        state="observed_raised",
        event_count=len(events),
        last_sequence=len(events),
    )
    summary = SimpleNamespace(
        schema_version=2,
        coverage="partial",
        reason_codes=(),
        observed_attempt_count=1,
        accepted_attempt_count=1,
        excluded_attempt_count=0,
        observed_event_count=len(events),
        accepted_event_count=len(events),
        excluded_event_count=0,
        open_attempt_count=0,
        latest_event_id=events[-1].event_id,
    )
    checkpoints: list[Any] = []
    checkpoint_id = 1
    for ordinal, pointer in enumerate(pointers, start=1):
        kinds = ("PRE",) if pointer == pointers[-1] else ("PRE", "POST")
        for kind in kinds:
            checkpoints.append(
                SimpleNamespace(
                    checkpoint_id=checkpoint_id,
                    invocation=SimpleNamespace(
                        execution_id=_RUN_ID,
                        definition_id=_DEFINITION_ID,
                        definition_revision=1,
                        iteration_vector=(),
                        scope="do",
                        node_pointer=pointer,
                        ordinal=ordinal,
                        invocation_id=f"invocation-{ordinal}",
                    ),
                    kind=kind,
                    input_origin="EXECUTED" if kind == "PRE" else None,
                    output_origin="EXECUTED" if kind == "POST" else None,
                    checkpoint_sha256=f"{checkpoint_id:064x}",
                )
            )
            checkpoint_id += 1
    workflow_row = SimpleNamespace(
        workflow_id=_WORKFLOW_ID,
        status="ERROR",
        name="d6.native.root.v1",
        parent_workflow_id=None,
        error="failed",
        output=None,
    )
    operations = tuple(
        SimpleNamespace(
            workflow_id=_WORKFLOW_ID,
            function_id=index,
            function_name=f"d6-variable-d5-checkpoint-{index:064x}",
            output="stored",
            error=None,
            child_workflow_id=None,
            serialization="py_pickle",
        )
        for index in range(1, 5)
    )
    return {
        "manifest": SimpleNamespace(
            run_id=_RUN_ID,
            workflow_id=_WORKFLOW_ID,
            definition_id=_DEFINITION_ID,
            definition_revision=1,
        ),
        "execution_evidence": SimpleNamespace(
            native_root_status="ERROR",
            root=SimpleNamespace(
                root_run_id=_RUN_ID,
                workflow_id=_WORKFLOW_ID,
                execution_id=_RUN_ID,
                definition_id=_DEFINITION_ID,
                definition_revision=1,
            ),
            children=(),
            agent_invocations=(),
            node_observations=SimpleNamespace(
                summary=summary, attempts=(attempt,), events=tuple(events)
            ),
        ),
        "journal": SimpleNamespace(summary=summary, attempts=(attempt,), events=tuple(events)),
        "task_map": task_map,
        "workflow_rows": (workflow_row,),
        "operation_rows": operations,
        "tree": SimpleNamespace(records=(), receipts=()),
        "dbos_status": "ERROR",
        "agent_invocations": (),
        "store_summary": SimpleNamespace(
            run_id=_RUN_ID,
            workflow_id=_WORKFLOW_ID,
            execution_id=_RUN_ID,
            definition_id=_DEFINITION_ID,
            definition_revision=1,
            schema_version=1,
            invocation_count=3,
            checkpoint_count=len(checkpoints),
            lineage_count=0,
        ),
        "checkpoints": tuple(checkpoints),
        "command_database_present": False,
    }


def test_operator_reconciliation_accepts_complete_pure_failure_fixture() -> None:
    facts = _execution_facts()

    summary = reconciliation._verify_execution_facts(**facts)

    assert summary == {
        "pure_nodes_completed": 2,
        "failed_switches": 1,
        "journal_attempts": 1,
        "journal_events": 8,
        "checkpoint_invocations": 3,
        "checkpoints": 5,
        "dbos_operations": 4,
        "child_records": 0,
        "child_receipts": 0,
        "agent_invocations": 0,
    }


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("external_call", "external_execution_unproven"),
        ("unknown_dbos_operation", "external_execution_unproven"),
        ("missing_checkpoint", "execution_checkpoint_unproven"),
        ("child_receipt", "external_execution_unproven"),
        ("command_database", "external_execution_unproven"),
        ("identity_mismatch", "execution_identity_mismatch"),
        ("missing_journal", "execution_evidence_incomplete"),
    ],
)
def test_operator_reconciliation_refuses_incomplete_or_external_fixtures(
    mutation: str,
    reason: str,
) -> None:
    facts = _execution_facts()
    if mutation == "external_call":
        facts["task_map"]["/do/0/first"] = (
            "first",
            "call",
            {"call": "codexbridge-command"},
        )
    elif mutation == "unknown_dbos_operation":
        facts["operation_rows"] += (
            SimpleNamespace(
                workflow_id=_WORKFLOW_ID,
                function_id=99,
                function_name="d6-command-execute",
                output="stored",
                error=None,
                child_workflow_id=None,
                serialization="py_pickle",
            ),
        )
    elif mutation == "missing_checkpoint":
        facts["checkpoints"] = facts["checkpoints"][:-1]
    elif mutation == "child_receipt":
        facts["tree"] = SimpleNamespace(records=(), receipts=(object(),))
    elif mutation == "command_database":
        facts["command_database_present"] = True
    elif mutation == "identity_mismatch":
        journal = facts["journal"]
        events = list(journal.events)
        events[2] = SimpleNamespace(
            event_id=events[2].event_id,
            attempt_id=events[2].attempt_id,
            sequence=events[2].sequence,
            kind=events[2].kind,
            node_identity=_identity(
                "/do/0/first", workflow_id="33333333-3333-4333-8333-333333333333"
            ),
            operation=events[2].operation,
            failure_phase=events[2].failure_phase,
            task_ordinal=events[2].task_ordinal,
        )
        facts["journal"] = SimpleNamespace(
            summary=journal.summary,
            attempts=journal.attempts,
            events=tuple(events),
        )
    elif mutation == "missing_journal":
        facts["journal"] = None
    else:
        raise AssertionError(mutation)

    with pytest.raises(reconciliation.OperatorReconciliationError) as failure:
        reconciliation._verify_execution_facts(**facts)
    assert failure.value.reason_code == reason


def test_operator_reconciliation_refuses_live_worker_even_with_failed_exit_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_directory = tmp_path / _RUN_ID
    run_directory.mkdir()
    (run_directory / "worker-entry-status.json").write_text(
        json.dumps({"state": "failed", "exit_code": 1, "error_code": "worker_exit_nonzero"}),
        encoding="utf-8",
    )
    (run_directory / "start-worker.json").write_text(
        json.dumps({"mode": "start", "parent_pid": 101}), encoding="utf-8"
    )
    row = SimpleNamespace(run_id=_RUN_ID, workflow_id=_WORKFLOW_ID)
    status = SimpleNamespace(
        run_id=_RUN_ID,
        workflow_id=_WORKFLOW_ID,
        state="failed",
        returncode=1,
        launch_id="launch-1",
    )
    monkeypatch.setattr(
        reconciliation.service,
        "_d6_persisted_worker_exit_status",
        lambda *_args: status,
    )
    monkeypatch.setattr(
        reconciliation.service,
        "_d6_root_worker_observation",
        lambda *_args: SimpleNamespace(ownership_verified=True, alive=True),
    )

    with pytest.raises(reconciliation.OperatorReconciliationError) as failure:
        reconciliation._verify_worker_failure(tmp_path, row, run_directory)
    assert failure.value.reason_code == "worker_identity_unverified"


def test_operator_reconciliation_requires_manager_failed_exit_not_just_absent_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_directory = tmp_path / _RUN_ID
    run_directory.mkdir()
    (run_directory / "worker-entry-status.json").write_text(
        json.dumps({"state": "failed", "exit_code": 1, "error_code": "worker_exit_nonzero"}),
        encoding="utf-8",
    )
    (run_directory / "start-worker.json").write_text(
        json.dumps({"mode": "start", "parent_pid": 101}), encoding="utf-8"
    )
    row = SimpleNamespace(run_id=_RUN_ID, workflow_id=_WORKFLOW_ID)
    monkeypatch.setattr(
        reconciliation.service,
        "_d6_persisted_worker_exit_status",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        reconciliation.service,
        "_d6_root_worker_observation",
        lambda *_args: SimpleNamespace(ownership_verified=True, alive=False),
    )

    with pytest.raises(reconciliation.OperatorReconciliationError) as failure:
        reconciliation._verify_worker_failure(tmp_path, row, run_directory)
    assert failure.value.reason_code == "worker_failure_unproven"


def test_operator_reconciliation_run_lock_excludes_concurrent_apply(tmp_path: Path) -> None:
    path = tmp_path / ".operator-reconciliation.lock"
    lock = reconciliation._RunLock(path)
    lock.__enter__()
    try:
        with pytest.raises(reconciliation.OperatorReconciliationError) as failure:
            reconciliation._RunLock(path).__enter__()
        assert failure.value.reason_code == "reconciliation_busy"
    finally:
        lock.__exit__()


def test_operator_reconciliation_claim_readback_is_query_only(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    repository = tmp_path / "repository"
    worktree = tmp_path / "worktree"
    repository.mkdir()
    worktree.mkdir()
    store = WorktreeClaimStore(state_root)
    claim = store.claim(
        run_id=_RUN_ID,
        workflow_id=_WORKFLOW_ID,
        repository_common_dir=str(repository),
        worktree_path=str(worktree),
        branch_ref="refs/heads/task-1",
        base_ref="refs/remotes/origin/dev",
        base_oid="a" * 40,
        request_digest="9" * 64,
    )
    database = state_root / "worktree-claims.sqlite3"
    before = hashlib.sha256(database.read_bytes()).hexdigest()

    assert store.find_run_readonly(_RUN_ID) == claim
    after = hashlib.sha256(database.read_bytes()).hexdigest()
    assert after == before


def test_operator_reconciliation_apply_resumes_after_claim_release_failure_and_is_scoped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    run_directory = state_root / _RUN_ID
    run_directory.mkdir(parents=True)
    terminal_path = run_directory / "d6-terminal.json"
    old_terminal = {"status": "needs_reconciliation", "reason_code": "strict_execution_uncertain"}
    terminal_path.write_text(json.dumps(old_terminal), encoding="utf-8")
    target_terminal = {"status": "failed", "reason_code": "strict_execution_failed"}
    row = SimpleNamespace(workflow_id=_WORKFLOW_ID, run_id=_RUN_ID, state="running")
    reservation = SimpleNamespace(
        request_digest="1" * 64,
        binding_digest="2" * 64,
        contract_sha256="3" * 64,
        graph_sha256="4" * 64,
    )
    claim = WorktreeClaim(
        run_id=_RUN_ID,
        workflow_id=_WORKFLOW_ID,
        repository_common_dir=str(tmp_path / "repo"),
        worktree_path=str(tmp_path / "repo-worktree"),
        branch_ref="refs/heads/task-1",
        base_ref="refs/remotes/origin/dev",
        base_oid="a" * 40,
        request_digest="5" * 64,
        state="claimed",
        head_oid=None,
    )
    other_claim = WorktreeClaim(
        run_id="run-" + "b" * 32,
        workflow_id="44444444-4444-4444-8444-444444444444",
        repository_common_dir=str(tmp_path / "other-repo"),
        worktree_path=str(tmp_path / "other-worktree"),
        branch_ref="refs/heads/other",
        base_ref="refs/remotes/origin/dev",
        base_oid="b" * 40,
        request_digest="6" * 64,
        state="claimed",
        head_oid=None,
    )
    claims: dict[str, WorktreeClaim] = {_RUN_ID: claim, other_claim.run_id: other_claim}
    claim_identity_sha256 = "7" * 64

    def evaluation() -> reconciliation._RunEvaluation:
        terminal_bytes = terminal_path.read_bytes()
        terminal = json.loads(terminal_bytes.decode("utf-8"))
        inspection = SimpleNamespace(
            status="failed" if terminal.get("status") == "failed" else "needs_reconciliation"
        )
        return reconciliation._RunEvaluation(
            row=row,
            reservation=reservation,
            reserved=SimpleNamespace(),
            inspection=inspection,
            run_directory=run_directory,
            terminal=terminal,
            terminal_bytes=terminal_bytes,
            target_terminal=target_terminal,
            worker_status=SimpleNamespace(),
            claim=claims.get(_RUN_ID),
            claim_identity_sha256=(claim_identity_sha256 if _RUN_ID in claims else None),
            proof_sha256="8" * 64,
            proof_summary={"pure_nodes_completed": 2, "failed_switches": 1},
        )

    monkeypatch.setattr(
        reconciliation,
        "_evaluate_run",
        lambda *_args, **_kwargs: evaluation(),
    )
    monkeypatch.setattr(
        reconciliation.service,
        "_verified_terminal_evidence_identity",
        lambda current_row, inspection: (
            (current_row.workflow_id, current_row.run_id) if inspection.status == "failed" else None
        ),
    )
    monkeypatch.setattr(
        reconciliation,
        "_promote_request_terminal",
        lambda _root, current: setattr(current.row, "state", "failed"),
    )

    release_succeeds = False

    class FakeClaimStore:
        def __init__(self, _state_root: Path) -> None:
            pass

        def find_run_readonly(self, run_id: str) -> WorktreeClaim | None:
            return claims.get(run_id)

    def release(_state_root: Path, identity: tuple[str, str] | None) -> bool:
        assert identity == (_WORKFLOW_ID, _RUN_ID)
        if not release_succeeds:
            return False
        claims.pop(_RUN_ID, None)
        return True

    monkeypatch.setattr(reconciliation, "WorktreeClaimStore", FakeClaimStore)
    monkeypatch.setattr(reconciliation, "release_worktree_claims_after_terminal", release)

    with pytest.raises(reconciliation.OperatorReconciliationError) as failure:
        reconciliation._apply_reconciliation(state_root, evaluation(), None)
    assert failure.value.reason_code == "workspace_claim_release_failed"
    audit_path = run_directory / reconciliation._AUDIT_FILENAME
    audit = reconciliation._read_audit(audit_path)
    assert audit is not None and audit["phase"] == "prepared"
    assert json.loads(terminal_path.read_text(encoding="utf-8"))["status"] == "failed"
    assert row.state == "failed"
    assert claims[_RUN_ID] == claim

    release_succeeds = True
    result = reconciliation._apply_reconciliation(state_root, evaluation(), audit)
    assert result["status"] == "completed"
    assert _RUN_ID not in claims
    assert claims[other_claim.run_id] == other_claim

    completed = reconciliation._read_audit(audit_path)
    assert completed is not None and completed["phase"] == "completed"
    rerun = reconciliation._apply_reconciliation(state_root, evaluation(), completed)
    assert rerun["status"] == "already_completed"
    assert claims[other_claim.run_id] == other_claim
