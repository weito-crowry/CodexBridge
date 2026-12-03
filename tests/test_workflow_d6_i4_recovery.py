from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from codex_bridge.workflows.contracts import parse_strict_json
from codex_bridge.workflows.d6_child_ledger import (
    ChildInvocationLedgerV1,
    D6ChildLedgerUnavailable,
)
from codex_bridge.workflows.d6_child_preparation import (
    D6ChildPreparationError,
    D6ChildWorkflowPreparer,
    _child_stage_owner_bytes,
    _cleanup_owned_child_stages,
)
from codex_bridge.workflows.d6_variable_runtime import (
    D6VariableRuntimeError,
    _open_step_runtime,
)
from tests.test_workflow_d6_i3a_native_child_execution import (
    _make_fixture,
    _prepare_root_child,
    _read_child_bindings,
    _read_dbos_rows,
    _read_receipts,
    _read_variable_state,
    _reopen_snapshot_and_ledger,
    _run_worker,
)


def test_prepared_input_v2_is_atomic_and_v1_reader_rejects_it(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    edge = next(
        item
        for item in snapshot.context.graph_plan.edges
        if item.caller == snapshot.context.graph_plan.root
    )
    preparer = D6ChildWorkflowPreparer(snapshot, ledger)
    prepared = preparer.prepare_child(
        None,
        edge.node_pointer,
        (0,),
        parent_eval_data={"items": ["alpha", "beta"]},
        jq_variables={"item": "alpha", "index": 0},
    )
    database = root / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        row = connection.execute(
            "SELECT normalized_input_json,parent_eval_sha256,jq_variables_sha256 "
            "FROM child_invocations WHERE invocation_sha256=?",
            (prepared.binding.invocation_sha256,),
        ).fetchone()
    assert json.loads(row[0]) == {"item": "alpha", "optional": "default"}
    assert all(len(value) == 64 for value in row[1:])
    with pytest.raises(D6ChildLedgerUnavailable):
        ChildInvocationLedgerV1(root, snapshot.context).verify_root_binding_readonly()

    with pytest.raises(D6ChildPreparationError):
        preparer.prepare_child(
            None,
            edge.node_pointer,
            (0,),
            parent_eval_data={"items": ["changed"]},
            jq_variables={"item": "alpha", "index": 0},
        )
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT normalized_input_json FROM child_invocations WHERE invocation_sha256=?",
                (prepared.binding.invocation_sha256,),
            ).fetchone()[0]
            == row[0]
        )


def test_prepared_input_is_reused_after_crash_before_child_materialization(
    tmp_path: Path,
) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=["alpha"]
    )
    root = Path(root_text)
    marker = root / "prepared-crash.marker"
    first = _run_worker(
        root_text, bootstrap_text, "start-crash-prepared", prepared_path=str(marker)
    )
    assert first.returncode == 86, first.stdout + first.stderr
    assert marker.read_text(encoding="ascii") == "prepared"
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    records = ledger.read_tree_snapshot().records
    assert len(records) == 1
    prepared = ledger.find_prepared_child(
        parent_execution_id=snapshot.context.manifest.run_id,
        parent_workflow_id=root_workflow_id,
        parent=None,
        node_pointer=records[0].binding.node_pointer,
        iteration_vector=records[0].binding.iteration_vector,
    )
    assert prepared is not None
    assert json.loads(prepared.normalized_input_json) == {
        "item": "prepared-1",
        "optional": "default",
    }
    assert not (root / "children" / prepared.binding.child_execution_id).exists()
    assert len(_read_dbos_rows(root / "dbos.sqlite")) == 1

    recovered = _run_worker(
        root_text, bootstrap_text, "recover-count-prepared", prepared_path=str(marker)
    )
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result = next(
        line.partition("=")[2]
        for line in recovered.stdout.splitlines()
        if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result) == {"accepted": True, "seen": 1}
    assert int(marker.with_name("child-input-evaluation-count.txt").read_text()) == 4
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 4
    assert len({item["child_workflow_id"] for item in bindings}) == 4
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 4
    assert len(_read_dbos_rows(root / "dbos.sqlite")) == 5
    child_directory = root / "children" / prepared.binding.child_execution_id
    assert json.loads((child_directory / "input.json").read_text(encoding="utf-8")) == {
        "item": "prepared-1",
        "optional": "default",
    }


def test_child_mutation_is_idempotent_after_pending_workflow_crash(tmp_path: Path) -> None:
    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=["alpha"], with_variables=True
    )
    root = Path(root_text)
    marker = root / "mutation-crash.marker"
    first = _run_worker(
        root_text, bootstrap_text, "start-crash-mutation", prepared_path=str(marker)
    )
    assert first.returncode == 86, first.stdout + first.stderr
    assert marker.read_text(encoding="ascii") == "mutation-applied"
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 1
    first_binding = bindings[0]
    assert first_binding["parent_execution_id"] == run_id
    child_directory = root / "children" / first_binding["child_execution_id"]
    assert _read_variable_state(
        child_directory / "variables.sqlite", first_binding["child_execution_id"]
    ) == {"values": {"count": 0}, "mutation_count": 1}
    dbos_before = _read_dbos_rows(root / "dbos.sqlite")
    assert len(dbos_before) == 2
    child_row = next(row for row in dbos_before if row[0] == first_binding["child_workflow_id"])
    assert child_row[1] in {"PENDING", "ENQUEUED", "RUNNING"}
    assert child_row[2] == root_workflow_id

    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    final_bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(final_bindings) == 4
    assert first_binding in final_bindings
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 4
    assert len(_read_dbos_rows(root / "dbos.sqlite")) == 5
    assert all(row[1] == "SUCCESS" for row in _read_dbos_rows(root / "dbos.sqlite"))
    assert (
        _read_variable_state(
            child_directory / "variables.sqlite", first_binding["child_execution_id"]
        )["mutation_count"]
        == 5
    )
    assert _read_variable_state(root / "variables.sqlite", run_id) == {
        "values": {"count": 2, "items": ["alpha", "alpha"]},
        "mutation_count": 7,
    }


def test_child_success_before_receipt_recovers_same_invocation(tmp_path: Path) -> None:
    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=["alpha"]
    )
    root = Path(root_text)
    marker = root / "receipt-crash.marker"
    first = _run_worker(root_text, bootstrap_text, "start-crash-receipt", prepared_path=str(marker))
    assert first.returncode == 86, first.stdout + first.stderr
    assert marker.read_text(encoding="ascii") == "child-result-joined"
    before_bindings = _read_child_bindings(root / "child-invocations.sqlite")
    before_receipts = _read_receipts(root / "child-invocations.sqlite")
    before_dbos = _read_dbos_rows(root / "dbos.sqlite")
    assert len(before_bindings) == 2
    assert len(before_receipts) == 0
    assert len(before_dbos) == 3
    root_child_binding = next(
        item for item in before_bindings if item["parent_execution_id"] == run_id
    )
    grandchild_binding = next(
        item
        for item in before_bindings
        if item["parent_execution_id"] == root_child_binding["child_execution_id"]
    )
    dbos_by_id = {row[0]: row for row in before_dbos}
    assert dbos_by_id[root_workflow_id][1] == "PENDING"
    assert dbos_by_id[root_child_binding["child_workflow_id"]][1] == "PENDING"
    assert dbos_by_id[grandchild_binding["child_workflow_id"]][1] == "SUCCESS"
    assert (
        dbos_by_id[grandchild_binding["child_workflow_id"]][2]
        == root_child_binding["child_workflow_id"]
    )
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        joins = connection.execute(
            "SELECT count(*) FROM operation_outputs WHERE function_name='DBOS.getResult'"
        ).fetchone()[0]
    assert joins >= 1

    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    after_bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(after_bindings) == 4
    assert len({item["child_workflow_id"] for item in after_bindings}) == 4
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 4
    assert len(_read_dbos_rows(root / "dbos.sqlite")) == 5
    assert all(row[1] == "SUCCESS" for row in _read_dbos_rows(root / "dbos.sqlite"))


def test_child_stage_cleanup_requires_matching_invocation_owner(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    children = root / "children"
    owned = children / ".d6-child-stage-owned"
    owned.mkdir()
    (owned / ".d6-child-stage-owner.json").write_bytes(_child_stage_owner_bytes(prepared.binding))
    (owned / "partial-file").write_text("partial", encoding="utf-8")
    other = children / ".d6-child-stage-other"
    other.mkdir()
    (other / ".d6-child-stage-owner.json").write_text(
        '{"binding_sha256":"' + "1" * 64 + '","invocation_sha256":"' + "0" * 64 + '","version":1}',
        encoding="utf-8",
    )
    (other / "partial-file").write_text("unknown", encoding="utf-8")

    _cleanup_owned_child_stages(children, prepared.binding)

    assert not owned.exists()
    assert other.is_dir()
    assert (other / "partial-file").read_text(encoding="utf-8") == "unknown"
    assert snapshot.context.manifest.run_id == prepared.binding.root_run_id


def test_variable_runtime_rejects_reparse_children_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    _snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    checkpoint = parse_strict_json(prepared.variable_runtime.checkpoint_context_json)
    from codex_bridge.workflows import d6_variable_runtime

    original = d6_variable_runtime._is_symlink_or_junction
    children = root / "children"

    def child_ancestor_is_reparse(path: Path) -> bool:
        return Path(path) == children or original(path)

    monkeypatch.setattr(d6_variable_runtime, "_is_symlink_or_junction", child_ancestor_is_reparse)
    with pytest.raises(D6VariableRuntimeError):
        _open_step_runtime(checkpoint)
