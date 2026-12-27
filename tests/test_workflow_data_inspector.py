from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from codex_bridge.workflows.data_inspector import (
    DataInspector,
    InspectionTarget,
    UnsupportedInspectionRun,
)
from codex_bridge.workflows.execution_checkpoints import (
    CheckpointValue,
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointDatabaseMissing,
    ExecutionCheckpointIntegrityError,
    ExecutionCheckpointInvalidMetadata,
    ExecutionCheckpointNotFound,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
)
from tests.test_workflow_d1_i5b2_reader_gate import (
    _RUN_ID,
    _WORKFLOW_ID,
    _make_request_database,
    _write_legacy_manifest,
)
from tests.test_workflow_recovery_analyzer import (
    _logical_snapshot,
    _ped_binding,
    _strict_run,
    _StrictRun,
)


def _reader(run: _StrictRun) -> tuple[DataInspector, InspectionTarget]:
    manifest = run.manifest
    return (
        DataInspector(run.state_root, (str(run.workspace),)),
        InspectionTarget(
            run_id=manifest["run_id"],
            workflow_id=manifest["workflow_id"],
            request_digest=manifest["request_digest"],
            execution_id=manifest["run_id"],
        ),
    )


def _invocation(run: _StrictRun) -> NodeInvocationIdentity:
    binding = _ped_binding(run)
    return NodeInvocationIdentity(
        execution_id=binding.execution_id,
        definition_id=binding.definition_id,
        definition_revision=binding.definition_revision,
        node_pointer="/do/0/first",
        iteration_vector=(),
        invocation_id="first-invocation",
        ordinal=1,
        scope="workflow-root",
    )


def test_inspect_exact_phases_and_recheck_import_source_without_mutating_run(
    tmp_path: Path,
) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    binding = _ped_binding(run)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
    invocation = _invocation(run)
    pre = store.append_pre(
        invocation, effective_input=None, input_origin="REUSED", variables={"counter": 0}
    )
    post = store.append_post(
        invocation,
        effective_output={"result": "private-value"},
        output_origin="PINNED",
        variables={"counter": 1},
    )
    databases = list(run.state_root.rglob("*.sqlite"))
    before = [_logical_snapshot(path) for path in databases]

    assert reader.list_invocations(target) == (invocation,)
    data = reader.inspect(target, invocation)
    assert data.pre.value == CheckpointValue(True, None)
    assert data.pre.origin == "REUSED"
    assert data.pre.variables == CheckpointValue(True, {"counter": 0})
    assert data.post is not None
    assert data.post.value == CheckpointValue(True, {"result": "private-value"})
    assert data.post.origin == "PINNED"
    assert data.post.variables == CheckpointValue(True, {"counter": 1})
    assert data.pre.source.kind == "PRE"
    assert data.pre.source.checkpoint_sha256 == pre.checkpoint_sha256
    source = data.post.source
    assert source.target == target
    assert source.binding == binding
    assert source.invocation == invocation
    assert source.kind == "POST"
    assert source.checkpoint_sha256 == post.checkpoint_sha256
    assert reader.read_source(data.pre.source).value == CheckpointValue(True, None)
    assert "private-value" not in repr(data)
    assert "private-value" not in repr(data.post)
    data.post.value.value["result"] = "edited"
    assert reader.read_source(source).value.value == {"result": "private-value"}
    for changed in (
        replace(source, kind="PRE"),
        replace(source, checkpoint_sha256="f" * 64),
        replace(source, binding=replace(binding, binding_digest="e" * 64)),
        replace(source, target=replace(target, request_digest="a" * 64)),
    ):
        with pytest.raises(ExecutionCheckpointBindingMismatch) as error:
            reader.read_source(changed)
        assert "private-value" not in str(error.value)
    assert before == [_logical_snapshot(path) for path in databases]


def test_missing_payload_and_absent_post_are_distinct_from_null(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    invocation = _invocation(run)
    store.append_pre(invocation, input_origin="EXECUTED")
    data = reader.inspect(target, invocation)
    assert data.pre.value == CheckpointValue(False, None)
    assert data.post is None
    with pytest.raises(ExecutionCheckpointNotFound):
        reader.read_source(data.pre.source)

    store.append_post(invocation, effective_output=None, output_origin="EXECUTED")
    completed = reader.inspect(target, invocation)
    assert completed.post is not None
    assert completed.post.value == CheckpointValue(True, None)
    assert reader.read_source(completed.post.source) == completed.post


def test_page_filters_before_limit_and_keeps_exact_scope_iteration_and_ordinal(
    tmp_path: Path,
) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    first = _invocation(run)
    second = replace(first, iteration_vector=(1, 0))
    third = replace(second, ordinal=2)
    fourth = replace(third, scope="nested")
    other = replace(first, node_pointer="/do/1/other")
    for index, identity in enumerate((first, other, second, third, fourth)):
        store.append_pre(identity, effective_input=index, input_origin="EXECUTED")
    store.append_post(first, output_origin="EXECUTED")
    assert reader.list_invocations(target, limit=2) == (first, other)
    assert reader.list_invocations(target, node_pointer=first.node_pointer, limit=2, offset=1) == (
        second,
        third,
    )
    assert reader.list_invocations(target, offset=4) == (fourth,)
    assert reader.list_invocations(target, offset=5) == ()
    assert reader.list_invocations(target, node_pointer="/absent") == ()
    assert reader.inspect(target, third).pre.value.value == 3
    assert reader.inspect(target, fourth).pre.value.value == 4
    for missing in (replace(first, ordinal=9), replace(first, invocation_id="another")):
        with pytest.raises(ExecutionCheckpointNotFound):
            reader.inspect(target, missing)
    with pytest.raises(ExecutionCheckpointInvalidMetadata):
        reader.list_invocations(target, limit=1001)
    with pytest.raises(ExecutionCheckpointInvalidMetadata):
        reader.list_invocations(target, offset=-1)


@pytest.mark.parametrize("version", [0, 1])
def test_legacy_reservation_does_not_imply_inspectable_values(tmp_path: Path, version: int) -> None:
    target = InspectionTarget(_RUN_ID, _WORKFLOW_ID, "b" * 64, _RUN_ID)
    directory = tmp_path / target.run_id
    _make_request_database(
        tmp_path,
        run_id=target.run_id,
        workflow_id=target.workflow_id,
        request_digest=target.request_digest,
        version=version,
    )
    directory.mkdir()
    _write_legacy_manifest(
        directory,
        workflow_id=target.workflow_id,
        run_id=target.run_id,
        request_digest=target.request_digest,
        live=False,
    )
    with pytest.raises(UnsupportedInspectionRun):
        DataInspector(tmp_path, (str(tmp_path),)).list_invocations(target)
    assert not (directory / "execution_checkpoints.sqlite").exists()


def test_old_run_is_never_backfilled_and_wrong_binding_is_rejected(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    with pytest.raises(ExecutionCheckpointDatabaseMissing):
        reader.list_invocations(target)
    assert not (run.run_directory / "execution_checkpoints.sqlite").exists()
    binding = _ped_binding(run)
    ExecutionCheckpointStore.initialize_new_database(
        run.run_directory, replace(binding, normalized_input_sha256="a" * 64)
    )
    with pytest.raises(ExecutionCheckpointBindingMismatch):
        reader.list_invocations(target)


def test_never_falls_back_to_another_execution_or_revision(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    invocation = _invocation(run)
    store.append_pre(invocation, effective_input=123, input_origin="EXECUTED")
    for wrong in (
        replace(target, workflow_id="other"),
        replace(target, request_digest="0" * 64),
        replace(target, execution_id="other"),
    ):
        with pytest.raises(ExecutionCheckpointBindingMismatch):
            reader.list_invocations(wrong)
    for wrong_node in (
        replace(invocation, execution_id="other"),
        replace(invocation, definition_id="other"),
        replace(invocation, definition_revision=2),
    ):
        with pytest.raises(ExecutionCheckpointBindingMismatch):
            reader.inspect(target, wrong_node)
    # The low-level store accepts a caller-supplied identity, even if it belongs elsewhere.
    foreign = replace(invocation, definition_revision=2)
    store.append_pre(foreign, input_origin="EXECUTED")
    with pytest.raises(ExecutionCheckpointBindingMismatch):
        reader.list_invocations(target)


def test_listing_does_not_expand_payloads_and_value_read_detects_damage(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    invocation = _invocation(run)
    store.append_pre(invocation, effective_input="secret", input_origin="EXECUTED")
    source = reader.inspect(target, invocation).pre.source
    with sqlite3.connect(run.run_directory / "execution_checkpoints.sqlite") as connection:
        trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'immutable_payloads_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER immutable_payloads_update")
        connection.execute("""UPDATE payloads SET payload_json = '"broken"'""")
        connection.execute(trigger)

    assert reader.list_invocations(target) == (invocation,)
    with pytest.raises(ExecutionCheckpointIntegrityError) as error:
        reader.read_source(source)
    assert "broken" not in str(error.value)
    with pytest.raises(ExecutionCheckpointIntegrityError):
        reader.inspect(target, invocation)
