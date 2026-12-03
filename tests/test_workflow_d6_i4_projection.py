from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
from codex_bridge.workflows.d6_native_executor import _root_execution_identity
from codex_bridge.workflows.d6_tree_projection import (
    D6RootWorkerObservationV1,
    D6TreeProjectionError,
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
    )
    assert calls == 2
    assert projection.status == "succeeded"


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
    )
    assert calls == 2
    assert projection.status == "needs_reconciliation"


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
    )
    assert projection.status == "needs_reconciliation"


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
    )
    assert calls == 2
    assert projection.status == "needs_reconciliation"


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
