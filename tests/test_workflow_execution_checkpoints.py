from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from codex_bridge.workflows.contracts import canonical_json
from codex_bridge.workflows.execution_checkpoints import (
    CheckpointValue,
    EvidenceReference,
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointCapacityExceeded,
    ExecutionCheckpointConflict,
    ExecutionCheckpointDatabaseMissing,
    ExecutionCheckpointIntegrityError,
    ExecutionCheckpointInvalidMetadata,
    ExecutionCheckpointNotFound,
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointSchemaError,
    ExecutionCheckpointStorageUnavailable,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    VersionedControlPayload,
    _ExecutionCheckpointLimits,
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _binding(run_id: str = "run-11111111111111111111111111111111") -> ExecutionCheckpointRunBinding:
    return ExecutionCheckpointRunBinding(
        run_id=run_id,
        workflow_id="22222222-2222-4222-8222-222222222222",
        execution_id=run_id,
        definition_id="33333333-3333-4333-8333-333333333333",
        definition_revision=4,
        source_sha256=_digest("workflow source"),
        contract_sha256=_digest("contract"),
        binding_digest=_digest("binding"),
        normalized_input_sha256=_digest("input"),
    )


def _invocation(
    *,
    execution_id: str = "run-11111111111111111111111111111111",
    definition_id: str = "33333333-3333-4333-8333-333333333333",
    iteration_vector: tuple[int, ...] = (0,),
    invocation_id: str = "invocation-1",
    ordinal: int = 0,
    scope: str = "workflow",
    node_pointer: str = "/tasks/0",
) -> NodeInvocationIdentity:
    return NodeInvocationIdentity(
        execution_id=execution_id,
        definition_id=definition_id,
        definition_revision=4,
        node_pointer=node_pointer,
        iteration_vector=iteration_vector,
        invocation_id=invocation_id,
        ordinal=ordinal,
        scope=scope,
    )


def _store(
    run_directory: Path,
    *,
    binding: ExecutionCheckpointRunBinding | None = None,
    limits: _ExecutionCheckpointLimits | None = None,
) -> ExecutionCheckpointStore:
    return ExecutionCheckpointStore.initialize_new_database(
        run_directory, _binding() if binding is None else binding, _limits=limits
    )


def test_pre_post_roundtrip_and_evidence_refs(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    pre = store.append_pre(
        invocation,
        effective_input={"amount": 12},
        variables={"total": 12},
        control=VersionedControlPayload(2, {"position": "/tasks/0"}),
        input_origin="PINNED",
    )
    evidence = EvidenceReference(
        "dbos-step",
        {"workflow_id": invocation.execution_id, "function_id": 3},
        _digest("evidence"),
    )
    post = store.append_post(
        invocation,
        effective_output={"accepted": True},
        variables={"total": 12},
        control=VersionedControlPayload(2, {"position": "/tasks/1"}),
        next_position={"node_pointer": "/tasks/1"},
        output_origin="EXECUTED",
        evidence_refs=(evidence,),
    )

    assert pre.kind == "PRE"
    assert pre.effective_input is not None
    assert pre.effective_input.present and pre.effective_input.value == {"amount": 12}
    assert pre.input_origin == "PINNED"
    assert pre.output_origin is None
    assert pre.control.version == 2
    assert pre.control.state == {"position": "/tasks/0"}
    assert post.kind == "POST"
    assert post.effective_output is not None
    assert post.effective_output.present and post.effective_output.value == {"accepted": True}
    assert post.output_origin == "EXECUTED"
    assert post.input_origin is None
    assert post.next_position is not None
    assert post.next_position.value == {"node_pointer": "/tasks/1"}
    assert post.evidence_refs == (evidence,)

    reopened = ExecutionCheckpointStore.open_read_only(tmp_path, _binding())
    assert reopened.get_checkpoint(invocation, "PRE") == pre
    assert reopened.get_checkpoint(invocation, "POST") == post
    assert [record.kind for record in reopened.list_checkpoints()] == ["PRE", "POST"]


def test_null_and_missing_payloads_are_distinct(tmp_path: Path) -> None:
    store = _store(tmp_path)
    null_invocation = _invocation(invocation_id="null")
    missing_invocation = _invocation(invocation_id="missing")
    store.append_pre(null_invocation, effective_input=None, input_origin="EXECUTED")
    store.append_pre(missing_invocation, input_origin="SKIPPED")

    null_value = store.get_checkpoint(null_invocation, "PRE").effective_input
    missing_value = store.get_checkpoint(missing_invocation, "PRE").effective_input
    assert null_value == CheckpointValue(True, None)
    assert missing_value == CheckpointValue(False, None)


def test_identical_payloads_are_deduplicated_within_run(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    store.append_pre(
        invocation,
        effective_input={"same": [1, 2]},
        variables={"same": [1, 2]},
        input_origin="EXECUTED",
    )
    store.append_post(invocation, effective_output={"same": [1, 2]}, output_origin="REUSED")

    inspection = store.inspect()
    encoded = canonical_json({"same": [1, 2]}).encode("utf-8")
    assert inspection.unique_payload_count == 1
    assert inspection.unique_payload_bytes == len(encoded)


def test_invocation_identity_separates_iterations_and_child_execution(tmp_path: Path) -> None:
    store = _store(tmp_path)
    identities = (
        _invocation(iteration_vector=(0,)),
        _invocation(iteration_vector=(1,)),
        _invocation(ordinal=1),
        _invocation(scope="child"),
        _invocation(
            execution_id="run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            definition_id="44444444-4444-4444-8444-444444444444",
            scope="child",
        ),
    )
    for index, identity in enumerate(identities):
        store.append_pre(identity, effective_input=index, input_origin="EXECUTED")

    records = store.list_checkpoints()
    assert len(records) == 5
    assert {record.invocation.iteration_vector for record in records} == {(0,), (1,)}
    assert {record.invocation.ordinal for record in records} == {0, 1}
    assert {record.invocation.scope for record in records} == {"workflow", "child"}
    assert len({record.invocation.execution_id for record in records}) == 2


def test_post_requires_matching_pre(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ExecutionCheckpointConflict):
        store.append_post(_invocation(), effective_output=1, output_origin="EXECUTED")


def test_same_checkpoint_content_is_idempotent_and_different_content_conflicts(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    first = store.append_pre(invocation, effective_input={"x": 1}, input_origin="EXECUTED")
    same = store.append_pre(invocation, effective_input={"x": 1}, input_origin="EXECUTED")
    assert same.checkpoint_id == first.checkpoint_id
    assert same.checkpoint_sha256 == first.checkpoint_sha256

    with pytest.raises(ExecutionCheckpointConflict):
        store.append_pre(invocation, effective_input={"x": 2}, input_origin="EXECUTED")


def test_post_idempotency_includes_evidence_references(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    store.append_pre(invocation, input_origin="EXECUTED")
    evidence = EvidenceReference("receipt", {"id": "receipt-1"}, _digest("receipt"))
    first = store.append_post(
        invocation, effective_output=None, output_origin="EXECUTED", evidence_refs=(evidence,)
    )
    same = store.append_post(
        invocation, effective_output=None, output_origin="EXECUTED", evidence_refs=(evidence,)
    )
    assert same.checkpoint_id == first.checkpoint_id
    with pytest.raises(ExecutionCheckpointConflict):
        store.append_post(invocation, effective_output=None, output_origin="EXECUTED")


def test_failed_post_transaction_rolls_back_checkpoint_payload_and_evidence(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    store.append_pre(invocation, effective_input={"initial": True}, input_origin="EXECUTED")
    before = store.inspect()
    evidence = EvidenceReference("external", {"request_id": "safe-id"}, _digest("external"))

    def fail(stage: str) -> None:
        if stage == "after_checkpoint":
            raise RuntimeError("sensitive output sentinel")

    with pytest.raises(ExecutionCheckpointStorageUnavailable) as error:
        store.append_post(
            invocation,
            effective_output={"token": "sensitive output sentinel"},
            output_origin="EXECUTED",
            evidence_refs=(evidence,),
            _fault_injector=fail,
        )
    assert "sensitive output sentinel" not in str(error.value)
    after = store.inspect()
    assert after.checkpoint_count == before.checkpoint_count
    assert after.unique_payload_count == before.unique_payload_count
    with pytest.raises(ExecutionCheckpointNotFound):
        store.get_checkpoint(invocation, "POST")


def test_reopen_preserves_binding_and_checkpoint_data(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    record = store.append_pre(invocation, effective_input={"v": 1}, input_origin="REUSED")

    reopened = ExecutionCheckpointStore.open_existing(tmp_path, _binding())
    assert reopened.read_binding() == _binding()
    assert reopened.get_checkpoint(invocation, "PRE") == record


def test_read_only_open_of_missing_store_does_not_create_database(tmp_path: Path) -> None:
    with pytest.raises(ExecutionCheckpointDatabaseMissing):
        ExecutionCheckpointStore.open_read_only(tmp_path, _binding())
    assert not (tmp_path / "execution_checkpoints.sqlite").exists()


def test_schema_version_mismatch_is_rejected(tmp_path: Path) -> None:
    _store(tmp_path)
    database = tmp_path / "execution_checkpoints.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=2")

    with pytest.raises(ExecutionCheckpointSchemaError):
        ExecutionCheckpointStore.open_read_only(tmp_path, _binding())


def test_binding_mismatch_is_rejected(tmp_path: Path) -> None:
    _store(tmp_path)
    wrong_binding = replace(_binding(), binding_digest=_digest("different binding"))
    with pytest.raises(ExecutionCheckpointBindingMismatch):
        ExecutionCheckpointStore.open_read_only(tmp_path, wrong_binding)


def test_payload_hash_damage_is_detected_on_checkpoint_read(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invocation = _invocation()
    record = store.append_pre(invocation, effective_input={"v": 1}, input_origin="EXECUTED")
    assert record.effective_input is not None
    payload_digest = _digest(canonical_json({"v": 1}))
    database = tmp_path / "execution_checkpoints.sqlite"
    with sqlite3.connect(database) as connection:
        trigger = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'immutable_payloads_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER immutable_payloads_update")
        changed_json = canonical_json({"v": 2})
        connection.execute(
            "UPDATE payloads SET payload_json = ?, payload_bytes = ? WHERE payload_sha256 = ?",
            (changed_json, len(changed_json.encode("utf-8")), payload_digest),
        )
        connection.execute(trigger)

    with pytest.raises(ExecutionCheckpointIntegrityError):
        store.get_checkpoint(invocation, "PRE")


def test_payload_and_aggregate_capacity_boundaries(tmp_path: Path) -> None:
    limits = _ExecutionCheckpointLimits(
        max_payload_bytes=8, max_unique_payload_bytes=12, max_checkpoints=10
    )
    store = _store(tmp_path, limits=limits)
    invocation = _invocation()
    store.append_pre(invocation, effective_input="123456", variables=None, input_origin="EXECUTED")
    assert store.inspect().unique_payload_bytes == 12

    with pytest.raises(ExecutionCheckpointCapacityExceeded):
        store.append_pre(
            _invocation(invocation_id="too-large"),
            effective_input="1234567",
            input_origin="EXECUTED",
        )
    with pytest.raises(ExecutionCheckpointCapacityExceeded):
        store.append_pre(
            _invocation(invocation_id="aggregate"),
            effective_input=0,
            input_origin="EXECUTED",
        )
    assert store.inspect().checkpoint_count == 1


def test_checkpoint_count_limit_is_enforced_without_deleting_existing_rows(
    tmp_path: Path,
) -> None:
    store = _store(
        tmp_path,
        limits=_ExecutionCheckpointLimits(
            max_payload_bytes=128, max_unique_payload_bytes=1_024, max_checkpoints=1
        ),
    )
    store.append_pre(_invocation(), effective_input=1, input_origin="EXECUTED")
    with pytest.raises(ExecutionCheckpointCapacityExceeded):
        store.append_pre(
            _invocation(invocation_id="second"), effective_input=2, input_origin="EXECUTED"
        )
    assert store.inspect().checkpoint_count == 1


def test_lineage_records_source_identity_and_digest_without_editing_source(
    tmp_path: Path,
) -> None:
    source_directory = tmp_path / "source"
    source_directory.mkdir()
    target_directory = tmp_path / "target"
    target_directory.mkdir()
    source_binding = _binding()
    source = _store(source_directory, binding=source_binding)
    source_identity = _invocation()
    source_checkpoint = source.append_pre(
        source_identity, effective_input={"old": True}, input_origin="PINNED"
    )
    target_binding = replace(
        _binding("run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
        execution_id="run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    )
    target = _store(target_directory, binding=target_binding)

    lineage = target.append_lineage(
        source_run_id=source_binding.run_id,
        source_binding_digest=source_binding.binding_digest,
        source_checkpoint_identity=source_identity,
        source_checkpoint_kind="PRE",
        source_checkpoint_sha256=source_checkpoint.checkpoint_sha256,
    )
    same = target.append_lineage(
        source_run_id=source_binding.run_id,
        source_binding_digest=source_binding.binding_digest,
        source_checkpoint_identity=source_identity,
        source_checkpoint_kind="PRE",
        source_checkpoint_sha256=source_checkpoint.checkpoint_sha256,
    )
    assert same == lineage
    assert target.list_lineage() == (lineage,)
    assert source.inspect().checkpoint_count == 1
    assert source.inspect().lineage_count == 0


def test_sensitive_json_is_not_exposed_by_repr_or_errors(tmp_path: Path) -> None:
    secret = "private-payload-sentinel"
    store = _store(tmp_path)
    identity = _invocation(invocation_id=secret)
    record = store.append_pre(identity, effective_input={"secret": secret}, input_origin="EXECUTED")
    output = repr(store) + repr(identity) + repr(record) + repr(_binding())
    assert secret not in output
    with pytest.raises(ExecutionCheckpointConflict) as error:
        store.append_pre(identity, effective_input={"secret": "changed"}, input_origin="EXECUTED")
    assert secret not in str(error.value)
    assert secret not in repr(error.value)


def test_concurrent_identical_writes_are_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    invocation = _invocation()

    def append() -> int:
        return store.append_pre(
            invocation, effective_input={"same": True}, input_origin="EXECUTED"
        ).checkpoint_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        checkpoint_ids = list(executor.map(lambda _: append(), range(2)))

    assert checkpoint_ids[0] == checkpoint_ids[1]
    assert store.inspect().checkpoint_count == 1


def test_concurrent_different_writes_have_one_winner_and_one_conflict(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    invocation = _invocation()

    def append(value: int) -> str:
        try:
            store.append_pre(invocation, effective_input=value, input_origin="EXECUTED")
            return "written"
        except ExecutionCheckpointConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(append, (1, 2)))

    assert sorted(outcomes) == ["conflict", "written"]
    assert store.inspect().checkpoint_count == 1


def test_bounded_list_api_rejects_unbounded_page_requests(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ExecutionCheckpointInvalidMetadata):
        store.list_checkpoints(limit=1_001)
