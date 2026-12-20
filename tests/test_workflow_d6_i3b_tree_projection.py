from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
from codex_bridge.workflows.d6_execution_evidence import _D6AgentEvidenceCollector
from codex_bridge.workflows.d6_native_executor import _root_execution_identity
from codex_bridge.workflows.d6_tree_projection import (
    D6RootWorkerObservationV1,
    _agent_execution_state,
    _execution_occupied,
    project_d6_tree_status,
)
from codex_bridge.workflows.d6_variable_runtime import (
    D6VariableRuntimeError,
    open_d6_root_variable_runtime,
)
from codex_bridge.workflows.strict_variable_runtime import StrictVariableRuntimeError
from tests.test_workflow_d6_i3a_native_child_execution import (
    _make_fixture,
    _prepare_root_child,
    _reopen_snapshot_and_ledger,
    _run_worker,
)


def test_d6_tree_projection_uses_portable_workflow_outputs(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    database = root / "dbos.sqlite"
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    ledger_before = hashlib.sha256((root / "child-invocations.sqlite").read_bytes()).hexdigest()
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        database,
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
    )
    assert projection.status == "succeeded"
    assert projection.reason_code is None
    assert projection.result == {"accepted": True, "seen": 4}
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert (
        hashlib.sha256((root / "child-invocations.sqlite").read_bytes()).hexdigest()
        == ledger_before
    )
    revision = snapshot.revision(
        snapshot.context.manifest.definition_id,
        snapshot.context.manifest.definition_revision,
    )
    checkpoint_identity = _root_execution_identity(revision, snapshot.context.manifest)
    assert (
        open_d6_root_variable_runtime(
            snapshot, revision, checkpoint_identity
        ).runtime_adapter.checkpoint_identity
        == checkpoint_identity
    )
    wrong_graph_identity = dict(checkpoint_identity)
    wrong_graph_identity["graph_sha256"] = "0" * 64
    with pytest.raises(D6VariableRuntimeError):
        open_d6_root_variable_runtime(snapshot, revision, wrong_graph_identity)


def test_d6_root_variable_runtime_does_not_initialize_a_missing_store(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    snapshot, _ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    manifest = snapshot.context.manifest
    revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
    variable_database = root / "variables.sqlite"
    variable_database.unlink()
    assert not variable_database.exists()
    with pytest.raises(D6VariableRuntimeError):
        open_d6_root_variable_runtime(
            snapshot, revision, _root_execution_identity(revision, manifest)
        )
    assert not variable_database.exists()


def test_d6_durable_mutation_verification_rejects_tampered_history(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    snapshot, _ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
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
        node_id="/isolated/initialize_count",
        iteration_vector=(),
    )
    assert adapter.apply_prepared(prepared) == {"present": True, "value": 0}
    execution_key = adapter.serialize_prepared_mutation(prepared)["execution_key"]
    database = root / "variables.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE variable_mutations SET after_digest=? WHERE execution_key=?",
            ("0" * 64, execution_key),
        )
    with pytest.raises(StrictVariableRuntimeError):
        adapter.verify_historical_prepared_readonly(prepared)


def test_d6_tree_projection_rejects_prepared_child_without_root_row(
    tmp_path: Path,
) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(tmp_path / "run")
    root = Path(root_text)
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    assert prepared.directory.is_dir()
    initialized = _run_worker(root_text, bootstrap_text, "initialize-only")
    assert initialized.returncode == 0, initialized.stdout + initialized.stderr
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    assert ledger.read_tree_snapshot().records
    database = root / "dbos.sqlite"
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM workflow_status").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM operation_outputs").fetchone()[0] == 0
    before_db = hashlib.sha256(database.read_bytes()).hexdigest()
    before_ledger = hashlib.sha256((root / "child-invocations.sqlite").read_bytes()).hexdigest()
    live = D6RootWorkerObservationV1(ownership_verified=True, alive=True)
    stopped = D6RootWorkerObservationV1(ownership_verified=True, alive=False)
    assert project_d6_tree_status(snapshot, ledger, database, live).status == "needs_reconciliation"
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before_db
    assert (
        hashlib.sha256((root / "child-invocations.sqlite").read_bytes()).hexdigest()
        == before_ledger
    )


def test_d6_tree_projection_rejects_child_rows_with_missing_parent(tmp_path: Path) -> None:
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    database = root / "dbos.sqlite"
    tree = ledger.read_tree_snapshot()
    root_run_id = snapshot.context.manifest.run_id
    parent_record = next(
        record for record in tree.records if record.binding.parent_execution_id == root_run_id
    )
    assert any(
        record.binding.parent_execution_id == parent_record.binding.child_execution_id
        for record in tree.records
    )
    parent_workflow_id = parent_record.binding.child_workflow_id

    connection = sqlite3.connect(database)
    try:
        connection.row_factory = sqlite3.Row
        status_columns = tuple(
            row[1] for row in connection.execute("PRAGMA table_info(workflow_status)")
        )
        output_columns = tuple(
            row[1] for row in connection.execute("PRAGMA table_info(workflow_output)")
        )
        operation_columns = tuple(
            row[1] for row in connection.execute("PRAGMA table_info(operation_outputs)")
        )
        root_id = snapshot.context.manifest.workflow_id
        root_status = tuple(
            connection.execute(
                "SELECT * FROM workflow_status WHERE workflow_uuid=?", (root_id,)
            ).fetchone()
        )
        root_output = tuple(
            connection.execute(
                "SELECT * FROM workflow_output WHERE workflow_uuid=?", (root_id,)
            ).fetchone()
        )
        parent_status = tuple(
            connection.execute(
                "SELECT * FROM workflow_status WHERE workflow_uuid=?",
                (parent_workflow_id,),
            ).fetchone()
        )
        parent_output = tuple(
            connection.execute(
                "SELECT * FROM workflow_output WHERE workflow_uuid=?",
                (parent_workflow_id,),
            ).fetchone()
        )
        parent_operations = tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM operation_outputs WHERE child_workflow_id=?",
                (parent_workflow_id,),
            ).fetchall()
        )
        assert root_output and parent_output and parent_operations
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (root_id,),
        )
        connection.execute("DELETE FROM workflow_output WHERE workflow_uuid=?", (root_id,))
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid=?", (parent_workflow_id,)
        )
        connection.execute(
            "DELETE FROM workflow_status WHERE workflow_uuid=?", (parent_workflow_id,)
        )
        connection.execute(
            "DELETE FROM operation_outputs WHERE child_workflow_id=?", (parent_workflow_id,)
        )
        connection.commit()
    finally:
        connection.close()

    child_database = root / "child-invocations.sqlite"
    connection = sqlite3.connect(child_database)
    try:
        receipt = tuple(
            connection.execute(
                "SELECT * FROM child_receipts WHERE invocation_sha256=?",
                (parent_record.binding.invocation_sha256,),
            ).fetchone()
        )
        delete_trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='child_receipts_immutable_delete'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER child_receipts_immutable_delete")
        connection.execute(
            "DELETE FROM child_receipts WHERE invocation_sha256=?",
            (parent_record.binding.invocation_sha256,),
        )
        connection.execute(delete_trigger)
        connection.commit()
    finally:
        connection.close()

    live = D6RootWorkerObservationV1(ownership_verified=True, alive=True)
    assert project_d6_tree_status(snapshot, ledger, database, live).status == "needs_reconciliation"

    connection = sqlite3.connect(database)
    try:
        for table, columns, row in (
            ("workflow_status", status_columns, parent_status),
            ("workflow_output", output_columns, parent_output),
            ("operation_outputs", operation_columns, parent_operations[0]),
        ):
            placeholders = ",".join("?" for _ in columns)
            column_list = ",".join(columns)
            connection.execute(f"INSERT INTO {table} ({column_list}) VALUES ({placeholders})", row)
        for operation in parent_operations[1:]:
            placeholders = ",".join("?" for _ in operation_columns)
            connection.execute(
                f"INSERT INTO operation_outputs ({','.join(operation_columns)}) "
                f"VALUES ({placeholders})",
                operation,
            )
        connection.execute(
            "UPDATE workflow_status SET status=?,completed_at=? WHERE workflow_uuid=?",
            (
                root_status[status_columns.index("status")],
                root_status[status_columns.index("completed_at")],
                root_id,
            ),
        )
        connection.execute(
            f"INSERT INTO workflow_output ({','.join(output_columns)}) "
            f"VALUES ({','.join('?' for _ in output_columns)})",
            root_output,
        )
        connection.commit()
    finally:
        connection.close()
    connection = sqlite3.connect(child_database)
    try:
        placeholders = ",".join("?" for _ in receipt)
        connection.execute(f"INSERT INTO child_receipts VALUES ({placeholders})", receipt)
        connection.commit()
    finally:
        connection.close()
    assert project_d6_tree_status(snapshot, ledger, database, live).status == "succeeded"


def test_d6_tree_projection_pending_and_integrity_states(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=["alpha"], with_variables=True
    )
    root = Path(root_text)
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    database = root / "dbos.sqlite"
    child_database = root / "child-invocations.sqlite"
    tree = ledger.read_tree_snapshot()
    target = tree.records[0].binding
    target_workflow_id = target.child_workflow_id
    parent_workflow_id = target.parent_workflow_id
    invocation_sha256 = target.invocation_sha256
    live = D6RootWorkerObservationV1(ownership_verified=True, alive=True)
    stopped = D6RootWorkerObservationV1(ownership_verified=True, alive=False)
    assert project_d6_tree_status(snapshot, ledger, database, stopped).status == "succeeded"

    connection = sqlite3.connect(child_database)
    try:
        receipt = connection.execute(
            "SELECT invocation_sha256,binding_sha256,result_json,result_sha256,created_at "
            "FROM child_receipts WHERE invocation_sha256=?",
            (invocation_sha256,),
        ).fetchone()
        assert receipt is not None
        delete_trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='child_receipts_immutable_delete'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER child_receipts_immutable_delete")
        connection.execute(
            "DELETE FROM child_receipts WHERE invocation_sha256=?", (invocation_sha256,)
        )
        connection.execute(delete_trigger)
        connection.commit()
    finally:
        connection.close()

    # A SUCCESS root may not hide a missing child receipt.
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )

    connection = sqlite3.connect(database)
    try:
        connection.row_factory = sqlite3.Row
        root_status = connection.execute(
            "SELECT status,completed_at FROM workflow_status WHERE workflow_uuid=?",
            (root_workflow_id,),
        ).fetchone()
        root_output = connection.execute(
            "SELECT output,error,retention_timestamp FROM workflow_output WHERE workflow_uuid=?",
            (root_workflow_id,),
        ).fetchone()
        child_status = connection.execute(
            "SELECT status,completed_at FROM workflow_status WHERE workflow_uuid=?",
            (target_workflow_id,),
        ).fetchone()
        child_output = connection.execute(
            "SELECT output,error,retention_timestamp FROM workflow_output WHERE workflow_uuid=?",
            (target_workflow_id,),
        ).fetchone()
        operation_columns = tuple(
            row[1] for row in connection.execute("PRAGMA table_info(operation_outputs)")
        )
        join_row = connection.execute(
            "SELECT * FROM operation_outputs WHERE workflow_uuid=? "
            "AND function_name='DBOS.getResult' AND child_workflow_id=?",
            (parent_workflow_id, target_workflow_id),
        ).fetchone()
        assert root_status is not None and root_output is not None
        assert child_status is not None and child_output is not None and join_row is not None
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute("DELETE FROM workflow_output WHERE workflow_uuid=?", (root_workflow_id,))
        connection.commit()
    finally:
        connection.close()

    assert project_d6_tree_status(snapshot, ledger, database, live).status == "running"
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )

    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING',completed_at=NULL WHERE workflow_uuid=?",
            (target_workflow_id,),
        )
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid=?", (target_workflow_id,)
        )
        connection.execute(
            "DELETE FROM operation_outputs WHERE workflow_uuid=? AND function_id=?",
            (join_row["workflow_uuid"], join_row["function_id"]),
        )
        connection.commit()
    finally:
        connection.close()

    # DBOS child PENDING after start, before getResult/receipt, is nonterminal only
    # while the root's manager-owned worker is positively observed alive.
    assert project_d6_tree_status(snapshot, ledger, database, live).status == "running"
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )

    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE workflow_status SET status=?,completed_at=? WHERE workflow_uuid=?",
            (child_status[0], child_status[1], target_workflow_id),
        )
        connection.execute(
            "INSERT INTO workflow_output(workflow_uuid,output,error,retention_timestamp) "
            "VALUES (?,?,?,?)",
            (target_workflow_id, *child_output),
        )
        placeholders = ",".join("?" for _ in operation_columns)
        connection.execute(
            f"INSERT INTO operation_outputs ({','.join(operation_columns)}) "
            f"VALUES ({placeholders})",
            tuple(join_row),
        )
        connection.execute(
            "UPDATE workflow_status SET status=?,completed_at=? WHERE workflow_uuid=?",
            (root_status[0], root_status[1], root_workflow_id),
        )
        connection.execute(
            "INSERT INTO workflow_output(workflow_uuid,output,error,retention_timestamp) "
            "VALUES (?,?,?,?)",
            (root_workflow_id, *root_output),
        )
        connection.commit()
    finally:
        connection.close()

    connection = sqlite3.connect(child_database)
    try:
        connection.execute(
            "INSERT INTO child_receipts "
            "(invocation_sha256,binding_sha256,result_json,result_sha256,created_at) "
            "VALUES (?,?,?,?,?)",
            receipt,
        )
        connection.commit()
    finally:
        connection.close()
    assert project_d6_tree_status(snapshot, ledger, database, stopped).status == "succeeded"

    unknown_workflow_id = str(uuid4())
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "INSERT INTO workflow_status(workflow_uuid,status,name) VALUES (?,?,?)",
            (unknown_workflow_id, "RUNNING", "d6.unexpected"),
        )
        connection.commit()
    finally:
        connection.close()
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "DELETE FROM workflow_status WHERE workflow_uuid=?", (unknown_workflow_id,)
        )
        connection.commit()
    finally:
        connection.close()

    wrong_parent = str(uuid4())
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE workflow_status SET parent_workflow_id=? WHERE workflow_uuid=?",
            (wrong_parent, target_workflow_id),
        )
        connection.commit()
    finally:
        connection.close()
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE workflow_status SET parent_workflow_id=? WHERE workflow_uuid=?",
            (parent_workflow_id, target_workflow_id),
        )
        connection.commit()
    finally:
        connection.close()

    connection = sqlite3.connect(database)
    try:
        duplicate_start = connection.execute(
            "SELECT * FROM operation_outputs WHERE function_name='d6.native.child.v1' "
            "AND child_workflow_id=?",
            (target_workflow_id,),
        ).fetchone()
        assert duplicate_start is not None
        duplicate = list(duplicate_start)
        duplicate[1] = (
            max(
                row[0]
                for row in connection.execute(
                    "SELECT function_id FROM operation_outputs WHERE workflow_uuid=?",
                    (duplicate[0],),
                )
            )
            + 1
        )
        placeholders = ",".join("?" for _ in duplicate)
        connection.execute(
            f"INSERT INTO operation_outputs ({','.join(operation_columns)}) "
            f"VALUES ({placeholders})",
            tuple(duplicate),
        )
        connection.commit()
    finally:
        connection.close()
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "DELETE FROM operation_outputs WHERE workflow_uuid=? AND function_id=?",
            (duplicate[0], duplicate[1]),
        )
        connection.commit()
    finally:
        connection.close()

    assert project_d6_tree_status(snapshot, ledger, database, stopped).status == "succeeded"

    connection = sqlite3.connect(child_database)
    try:
        update_trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='child_receipts_immutable_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER child_receipts_immutable_update")
        connection.execute(
            "UPDATE child_receipts SET result_sha256=? WHERE invocation_sha256=?",
            ("0" * 64, invocation_sha256),
        )
        connection.execute(update_trigger)
        connection.commit()
    finally:
        connection.close()
    assert (
        project_d6_tree_status(snapshot, ledger, database, stopped).status == "needs_reconciliation"
    )
    connection = sqlite3.connect(child_database)
    try:
        connection.execute("DROP TRIGGER child_receipts_immutable_update")
        connection.execute(
            "UPDATE child_receipts SET result_sha256=? WHERE invocation_sha256=?",
            (receipt[3], invocation_sha256),
        )
        connection.execute(update_trigger)
        connection.commit()
    finally:
        connection.close()
    assert project_d6_tree_status(snapshot, ledger, database, stopped).status == "succeeded"


def test_agent_execution_liveness_preserves_accepted_uncertainty() -> None:
    snapshot = SimpleNamespace(
        context=SimpleNamespace(graph_plan=SimpleNamespace(requires_agent=True))
    )

    def classify(dispatch_state: str, agent_state: str) -> str:
        invocation = SimpleNamespace(
            dispatch_state=dispatch_state,
            operation="invoke",
            agent_state=agent_state,
        )
        collector = _D6AgentEvidenceCollector("run-test")
        collector.append(
            execution_id="execution-test",
            workflow_id="workflow-test",
            definition_id="definition-test",
            definition_revision=1,
            node_pointer="/do/0",
            iteration_vector=(),
            invocation_id="invocation-test",
            operation="invoke",
            dispatch_state=dispatch_state,
            result_status=None,
            created_ms=1,
            agent_state=agent_state,
        )
        return _agent_execution_state(snapshot, (invocation,), collector)

    assert classify("ACCEPTED", "in_progress") == "live"
    assert classify("ACCEPTED", "unknown") == "unknown"
    assert classify("ACCEPTED", "completed") == "stopped"
    assert classify("MAYBE_SENT", "unknown") == "unknown"
    worker_stopped = D6RootWorkerObservationV1(ownership_verified=True, alive=False)
    assert _execution_occupied((), "live", worker_stopped)
    assert _execution_occupied((), "unknown", worker_stopped)
    assert not _execution_occupied((), "stopped", worker_stopped)


def test_failed_root_requires_stopped_actors_and_verified_child_receipts(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
    )
    root = Path(root_text)
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    database = root / "dbos.sqlite"
    stopped = D6RootWorkerObservationV1(ownership_verified=True, alive=False)
    unknown = D6RootWorkerObservationV1(ownership_verified=False, alive=None)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workflow_status SET status='ERROR' WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_output SET output=NULL,error='D6NativeExecutionError' "
            "WHERE workflow_uuid=?",
            (root_workflow_id,),
        )

    verified_failure = project_d6_tree_status(snapshot, ledger, database, stopped)
    assert verified_failure.status == "failed"
    assert verified_failure._execution_occupied is False

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING' WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_output SET output=NULL,error=NULL WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
    stopped_active_root = project_d6_tree_status(snapshot, ledger, database, stopped)
    assert stopped_active_root.status == "needs_reconciliation"
    assert stopped_active_root._execution_occupied is False

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workflow_status SET status='ERROR' WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
        connection.execute(
            "UPDATE workflow_output SET output=NULL,error='D6NativeExecutionError' "
            "WHERE workflow_uuid=?",
            (root_workflow_id,),
        )
    old_uncertain = project_d6_tree_status(snapshot, ledger, database, unknown)
    assert old_uncertain.status == "needs_reconciliation"
    assert old_uncertain._execution_occupied is True

    binding = next(
        record.binding
        for record in ledger.read_tree_snapshot().records
        if record.binding.parent_execution_id == snapshot.context.manifest.run_id
    )
    child_database = root / "child-invocations.sqlite"
    with sqlite3.connect(child_database) as connection:
        trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='child_receipts_immutable_delete'"
        ).fetchone()
        assert trigger is not None and type(trigger[0]) is str
        connection.execute("DROP TRIGGER child_receipts_immutable_delete")
        connection.execute(
            "DELETE FROM child_receipts WHERE invocation_sha256=?",
            (binding.invocation_sha256,),
        )
        connection.execute(trigger[0])

    missing_receipt = project_d6_tree_status(snapshot, ledger, database, stopped)
    assert missing_receipt.status == "needs_reconciliation"
    assert missing_receipt._execution_occupied is False

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workflow_status SET status='RUNNING' WHERE workflow_uuid=?",
            (binding.child_workflow_id,),
        )
        connection.execute(
            "DELETE FROM workflow_output WHERE workflow_uuid=?",
            (binding.child_workflow_id,),
        )
        connection.execute(
            "DELETE FROM operation_outputs WHERE workflow_uuid=? "
            "AND function_name='DBOS.getResult' AND child_workflow_id=?",
            (binding.parent_workflow_id, binding.child_workflow_id),
        )

    active_child = project_d6_tree_status(snapshot, ledger, database, stopped)
    assert active_child.status == "needs_reconciliation"
    assert active_child._execution_occupied is True
