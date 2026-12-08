from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
from codex_bridge.workflows.d6_execution_evidence import _child_evidence_state
from codex_bridge.workflows.d6_native_executor import _root_execution_identity
from codex_bridge.workflows.d6_tree_projection import (
    D6RootWorkerObservationV1,
    D6TreeProjectionError,
    _ChildEvidence,
    _read_tree,
    _validate_child_evidence,
    project_d6_tree_status,
    require_d6_children_complete_for_root,
)
from codex_bridge.workflows.d6_variable_runtime import open_d6_root_variable_runtime
from tests.test_workflow_d6_i3a_native_child_execution import (
    _make_fixture,
    _prepare_root_child,
    _reopen_snapshot_and_ledger,
    _run_worker,
)


def _remove_receipt(database: Path, invocation_sha256: str) -> None:
    with sqlite3.connect(database) as connection:
        trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='child_receipts_immutable_delete'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER child_receipts_immutable_delete")
        connection.execute(
            "DELETE FROM child_receipts WHERE invocation_sha256=?", (invocation_sha256,)
        )
        connection.execute(trigger)
        connection.commit()


def _completed_fixture(tmp_path: Path, *, root_items: list[Any] | None = None):
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=root_items, with_variables=True
    )
    root = Path(root_text)
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    return root, root_workflow_id, snapshot, ledger


def test_missing_or_empty_dbos_is_starting_only_for_an_empty_live_root(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    database = root / "dbos.sqlite"
    live = D6RootWorkerObservationV1(ownership_verified=True, alive=True)
    assert not database.exists()
    assert project_d6_tree_status(snapshot, ledger, database, live).status == "starting"
    starting = project_d6_tree_status(
        snapshot,
        ledger,
        database,
        live,
        include_execution_evidence=True,
    )
    assert starting.status == "starting"
    assert starting._execution_evidence is not None
    assert starting._execution_evidence.children == ()
    assert starting._execution_evidence.coverage_reason == "native_tree_not_started"

    with sqlite3.connect(database):
        pass
    assert project_d6_tree_status(snapshot, ledger, database, live).status == "starting"
    assert (
        project_d6_tree_status(
            snapshot,
            ledger,
            database,
            D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        ).status
        == "needs_reconciliation"
    )


def test_missing_dbos_rejects_prepared_child_and_variable_history(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "prepared", with_variables=True
    )
    root = Path(root_text)
    snapshot, _prepared = _prepare_root_child(root_text, bootstrap_text)
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    live = D6RootWorkerObservationV1(ownership_verified=True, alive=True)
    assert (
        project_d6_tree_status(snapshot, ledger, root / "dbos.sqlite", live).status
        == "needs_reconciliation"
    )

    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "mutated", with_variables=True
    )
    root = Path(root_text)
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    manifest = snapshot.context.manifest
    revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
    adapter = open_d6_root_variable_runtime(
        snapshot,
        revision,
        _root_execution_identity(revision, manifest),
    ).runtime_adapter
    prepared = adapter.prepare_mutation(
        {
            "operation": "initialize",
            "declaration_id": "count",
            "scope": "workflow",
            "value": 0,
        },
        node_id="/i4-pre-dbos-history",
        iteration_vector=(),
    )
    adapter.apply_prepared(prepared)
    assert (
        project_d6_tree_status(snapshot, ledger, root / "dbos.sqlite", live).status
        == "needs_reconciliation"
    )


def test_projection_rereads_a_live_cross_database_child_publication_race_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    original = ledger.read_tree_snapshot
    for record in original().records:
        _remove_receipt(root / "child-invocations.sqlite", record.binding.invocation_sha256)
    calls = 0

    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute("UPDATE workflow_status SET status='RUNNING',completed_at=NULL")
        connection.execute("DELETE FROM workflow_output")
        connection.execute("DELETE FROM operation_outputs WHERE function_name='DBOS.getResult'")
        connection.commit()

    def stale_once():
        nonlocal calls
        calls += 1
        tree = original()
        return replace(tree, records=(), receipts=()) if calls == 1 else tree

    monkeypatch.setattr(ledger, "read_tree_snapshot", stale_once)
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
    )
    assert calls == 2
    assert projection.status == "running"


def test_projection_can_accept_success_after_fresh_race_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import d6_tree_projection

    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    original = d6_tree_projection._read_tree
    calls = 0

    def stale_once(*args: Any):
        nonlocal calls
        calls += 1
        tree, workflows, operations = original(*args)
        if calls == 1:
            return replace(tree, records=(), receipts=()), workflows, operations
        return tree, workflows, operations

    monkeypatch.setattr(d6_tree_projection, "_read_tree", stale_once)
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
        include_execution_evidence=True,
    )
    assert calls == 2
    assert projection.status == "succeeded"
    assert projection._execution_evidence is not None
    assert len(projection._execution_evidence.children) == len(ledger.read_tree_snapshot().records)


def test_projection_can_return_structured_child_evidence_without_changing_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import d6_execution_evidence

    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    worker = D6RootWorkerObservationV1(ownership_verified=True, alive=False)
    before = project_d6_tree_status(snapshot, ledger, root / "dbos.sqlite", worker)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        row_counts_before = tuple(
            connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("workflow_status", "workflow_output", "operation_outputs")
        )

    projected = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        worker,
        include_execution_evidence=True,
    )

    assert before._execution_evidence is None
    assert projected.status == before.status == "succeeded"
    assert projected.result == before.result
    assert projected.agent_invocations == before.agent_invocations
    evidence = projected._execution_evidence
    assert evidence is not None
    assert evidence.root.workflow_id == snapshot.context.manifest.workflow_id
    assert evidence.root.execution_id == snapshot.context.manifest.run_id
    assert evidence.native_root_status == "SUCCESS"
    assert evidence.coverage == "partial"
    assert evidence.coverage_reason == "node_lifecycle_not_projected"
    assert evidence.children
    assert all(item.state == "receipt_verified" for item in evidence.children)
    assert all(item.receipt_created_at is not None for item in evidence.children)

    root_children = [
        item
        for item in evidence.children
        if item.parent.parent_execution_id == snapshot.context.manifest.run_id
    ]
    binding_by_workflow = {
        record.binding.child_workflow_id: record.binding
        for record in ledger.read_tree_snapshot().records
    }
    by_pointer: dict[str, list[Any]] = {}
    for item in root_children:
        by_pointer.setdefault(item.parent.node_pointer, []).append(item)
        binding = binding_by_workflow[item.identity.workflow_id]
        assert item.identity.execution_id == binding.child_execution_id
        assert item.identity.definition_id == binding.child_definition_id
        assert item.identity.definition_revision == binding.child_definition_revision
        assert item.parent.iteration_vector == binding.iteration_vector
        assert item.created_at
    assert len(by_pointer) == 2
    for repeated in by_pointer.values():
        assert {item.parent.iteration_vector for item in repeated} == {(0,), (1,)}
        assert len({item.identity.execution_id for item in repeated}) == 2

    for item in evidence.children:
        if item.parent.parent_execution_id != snapshot.context.manifest.run_id:
            parent = next(
                candidate
                for candidate in evidence.children
                if candidate.identity.execution_id == item.parent.parent_execution_id
            )
            assert item.parent.parent_workflow_id == parent.identity.workflow_id
            assert item.parent.parent_definition_id == parent.identity.definition_id
            assert item.parent.parent_definition_revision == parent.identity.definition_revision

    with sqlite3.connect(root / "dbos.sqlite") as connection:
        row_counts_after = tuple(
            connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("workflow_status", "workflow_output", "operation_outputs")
        )
    assert row_counts_after == row_counts_before

    def fail_optional_builder(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("private evidence construction failure")

    monkeypatch.setattr(d6_execution_evidence, "_child_evidence_state", fail_optional_builder)
    optional_failure = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        worker,
        include_execution_evidence=True,
    )
    assert optional_failure.status == before.status
    assert optional_failure.result == before.result
    assert optional_failure._execution_evidence is None


def test_verified_child_state_mapping_keeps_all_native_boundaries_distinct(
    tmp_path: Path,
) -> None:
    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    tree, workflows, operations = _read_tree(snapshot, ledger, root / "dbos.sqlite")
    children = _validate_child_evidence(snapshot, tree, workflows, operations)
    verified = children[0]
    rows = {row.workflow_id: row for row in workflows}
    workflow = rows[verified.record.binding.child_workflow_id]

    assert _child_evidence_state(verified, rows) == "receipt_verified"
    assert (
        _child_evidence_state(
            _ChildEvidence(verified.record, None, False, False),
            {key: value for key, value in rows.items() if key != workflow.workflow_id},
        )
        == "prepared"
    )
    assert (
        _child_evidence_state(
            _ChildEvidence(verified.record, None, False, True),
            {**rows, workflow.workflow_id: replace(workflow, status="RUNNING", output=None)},
        )
        == "active"
    )
    assert (
        _child_evidence_state(
            _ChildEvidence(verified.record, None, False, False),
            {**rows, workflow.workflow_id: replace(workflow, status="ERROR")},
        )
        == "failed"
    )
    assert (
        _child_evidence_state(
            _ChildEvidence(verified.record, None, False, False),
            rows,
        )
        == "awaiting_receipt"
    )


def test_running_root_reports_active_and_awaiting_receipt_child_states(
    tmp_path: Path,
) -> None:
    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path, root_items=["alpha"])
    root_run_id = snapshot.context.manifest.run_id
    root_children = [
        record
        for record in ledger.read_tree_snapshot().records
        if record.binding.parent_execution_id == root_run_id
    ]
    assert len(root_children) == 2
    active_binding = root_children[0].binding
    awaiting_binding = root_children[1].binding
    for binding in (active_binding, awaiting_binding):
        _remove_receipt(root / "child-invocations.sqlite", binding.invocation_sha256)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (snapshot.context.manifest.workflow_id,),
        )
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid=?",
            (snapshot.context.manifest.workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (active_binding.child_workflow_id,),
        )
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid=?",
            (active_binding.child_workflow_id,),
        )
        connection.execute(
            "DELETE FROM operation_outputs WHERE workflow_uuid=? "
            "AND function_name='DBOS.getResult' AND child_workflow_id=?",
            (active_binding.parent_workflow_id, active_binding.child_workflow_id),
        )
        connection.commit()

    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
        include_execution_evidence=True,
    )
    assert projection.status == "running"
    assert projection._execution_evidence is not None
    states = {
        item.identity.execution_id: item.state for item in projection._execution_evidence.children
    }
    assert states[active_binding.child_execution_id] == "active"
    assert states[awaiting_binding.child_execution_id] == "awaiting_receipt"


def test_failed_root_keeps_failed_child_evidence_separate_from_root_status(
    tmp_path: Path,
) -> None:
    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path, root_items=["alpha"])
    root_run_id = snapshot.context.manifest.run_id
    failed_binding = next(
        record.binding
        for record in ledger.read_tree_snapshot().records
        if record.binding.parent_execution_id == root_run_id
    )
    _remove_receipt(root / "child-invocations.sqlite", failed_binding.invocation_sha256)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_status SET status='ERROR',completed_at=NULL "
            "WHERE workflow_uuid IN (?,?)",
            (snapshot.context.manifest.workflow_id, failed_binding.child_workflow_id),
        )
        connection.commit()
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        include_execution_evidence=True,
    )
    assert projection.status == "failed"
    assert projection._execution_evidence is not None
    failed = next(
        item
        for item in projection._execution_evidence.children
        if item.identity.execution_id == failed_binding.child_execution_id
    )
    assert failed.state == "failed"
    assert projection._execution_evidence.native_root_status == "ERROR"


def test_persistent_unmatched_child_after_single_reread_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import d6_tree_projection

    root, root_workflow_id, snapshot, ledger = _completed_fixture(tmp_path, root_items=["alpha"])
    unknown_id = str(uuid4())
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute(
            "INSERT INTO workflow_status(workflow_uuid,status,name,parent_workflow_id) "
            "VALUES (?, 'RUNNING', 'd6.native.child.v1', ?)",
            (unknown_id, root_workflow_id),
        )
        start = connection.execute(
            "SELECT * FROM operation_outputs WHERE workflow_uuid=? "
            "AND function_name='d6.native.child.v1' LIMIT 1",
            (root_workflow_id,),
        ).fetchone()
        assert start is not None
        values = list(start)
        values[1] = connection.execute(
            "SELECT max(function_id) + 1 FROM operation_outputs WHERE workflow_uuid=?",
            (root_workflow_id,),
        ).fetchone()[0]
        values[5] = unknown_id
        columns = [row[1] for row in connection.execute("PRAGMA table_info(operation_outputs)")]
        connection.execute(
            f"INSERT INTO operation_outputs ({','.join(columns)}) "
            f"VALUES ({','.join('?' for _ in columns)})",
            tuple(values),
        )
        connection.commit()

    original = d6_tree_projection._read_tree
    calls = 0

    def count_reads(*args: Any):
        nonlocal calls
        calls += 1
        return original(*args)

    monkeypatch.setattr(d6_tree_projection, "_read_tree", count_reads)
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
        include_execution_evidence=True,
    )
    assert calls == 2
    assert projection.status == "needs_reconciliation"
    assert projection._execution_evidence is None


def test_projection_rejects_a_child_join_while_the_child_is_active(tmp_path: Path) -> None:
    root, root_workflow_id, snapshot, ledger = _completed_fixture(tmp_path, root_items=["alpha"])
    binding = next(
        record.binding
        for record in ledger.read_tree_snapshot().records
        if record.binding.parent_execution_id == snapshot.context.manifest.run_id
    )
    _remove_receipt(root / "child-invocations.sqlite", binding.invocation_sha256)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL "
            "WHERE workflow_uuid IN (?,?)",
            (root_workflow_id, binding.child_workflow_id),
        )
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid IN (?,?)",
            (root_workflow_id, binding.child_workflow_id),
        )
        connection.commit()
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
        include_execution_evidence=True,
    )
    assert projection.status == "needs_reconciliation"
    assert projection._execution_evidence is None


def test_projection_validates_child_success_output_before_join(tmp_path: Path) -> None:
    root, root_workflow_id, snapshot, ledger = _completed_fixture(tmp_path, root_items=["alpha"])
    binding = next(
        record.binding
        for record in ledger.read_tree_snapshot().records
        if record.binding.parent_execution_id == snapshot.context.manifest.run_id
    )
    _remove_receipt(root / "child-invocations.sqlite", binding.invocation_sha256)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        join = connection.execute(
            "SELECT workflow_uuid,function_id FROM operation_outputs "
            "WHERE workflow_uuid=? AND function_name='DBOS.getResult' "
            "AND child_workflow_id=?",
            (binding.parent_workflow_id, binding.child_workflow_id),
        ).fetchone()
        assert join is not None
        connection.execute(
            "DELETE FROM operation_outputs WHERE workflow_uuid=? AND function_id=?",
            tuple(join),
        )
        connection.execute(
            "UPDATE workflow_output SET output='{}' WHERE workflow_uuid=?",
            (binding.child_workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute("DELETE FROM workflow_output WHERE workflow_uuid=?", (root_workflow_id,))
        connection.commit()
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
    )
    assert projection.status == "needs_reconciliation"


def test_projection_revalidates_root_identity_after_terminal_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import d6_tree_projection

    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    original = d6_tree_projection._read_tree
    calls = 0

    def stale_then_wrong_root(*args):
        nonlocal calls
        calls += 1
        tree, workflows, operations = original(*args)
        if calls == 1:
            return replace(tree, receipts=tree.receipts[:-1]), workflows, operations
        root_id = snapshot.context.manifest.workflow_id
        wrong = tuple(
            replace(row, name="d6.unexpected.root") if row.workflow_id == root_id else row
            for row in workflows
        )
        return tree, wrong, operations

    monkeypatch.setattr(d6_tree_projection, "_read_tree", stale_then_wrong_root)
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        include_execution_evidence=True,
    )
    assert calls == 2
    assert projection.status == "needs_reconciliation"
    assert projection._execution_evidence is None


def test_root_completion_gate_checks_entry_name_and_active_state(tmp_path: Path) -> None:
    root, root_workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_status SET status='PENDING',completed_at=NULL WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_status SET name='d6.unexpected.root' WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.commit()
    with pytest.raises(D6TreeProjectionError):
        require_d6_children_complete_for_root(snapshot, ledger, root / "dbos.sqlite")


def test_root_completion_gate_rejects_an_already_terminal_root(tmp_path: Path) -> None:
    root, _workflow_id, snapshot, ledger = _completed_fixture(tmp_path)
    with pytest.raises(D6TreeProjectionError):
        require_d6_children_complete_for_root(snapshot, ledger, root / "dbos.sqlite")


def test_failed_root_with_an_active_child_remains_unresolved(tmp_path: Path) -> None:
    root, root_workflow_id, snapshot, ledger = _completed_fixture(tmp_path, root_items=["alpha"])
    binding = next(
        record.binding
        for record in ledger.read_tree_snapshot().records
        if record.binding.parent_execution_id == snapshot.context.manifest.run_id
    )
    _remove_receipt(root / "child-invocations.sqlite", binding.invocation_sha256)
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_status SET status='ERROR',completed_at=NULL WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (binding.child_workflow_id,),
        )
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid=?",
            (binding.child_workflow_id,),
        )
        connection.commit()
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
    )
    assert projection.status == "needs_reconciliation"
