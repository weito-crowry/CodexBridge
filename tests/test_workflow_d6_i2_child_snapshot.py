from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from codex_bridge.workflows.child_workflow_graph import validate_d6_definition
from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    normalize_input,
    sha256_json,
)
from codex_bridge.workflows.d6_child_bindings import (
    D6RootReservationAnchorV1,
    create_d6_root_manifest_v3,
    make_child_invocation_binding_v1,
    verify_d6_root_context,
)
from codex_bridge.workflows.d6_child_ledger import (
    ChildInvocationLedgerV1,
    D6ChildLedgerConflict,
)
from codex_bridge.workflows.strict_definitions import (
    StrictDefinitionRevision,
    _contract_binding,
)
from codex_bridge.workflows.strict_manifest import (
    StrictWorkflowManifestV2,
    strict_request_digest_v2,
)

ROOT_ID = "11111111-1111-4111-8111-11111111111a"
CHILD_ID = "22222222-2222-4222-8222-22222222222a"
ROOT_RUN = "run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
ROOT_WORKFLOW = "55555555-5555-4555-8555-55555555555d"
CREATED_AT = "2026-12-03T00:00:00.000000Z"
CALL_POINTER = "/do/0/for_items/do/0/child"


def _definition(tasks: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": name,
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": tasks,
    }


def _contract(*, child: bool) -> dict[str, Any]:
    object_schema: dict[str, Any] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    if child:
        object_schema = {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {
                "item": {"type": "string"},
                "optional": {"type": "string", "default": "default"},
                "nullable": {"type": ["string", "null"]},
            },
            "required": ["item"],
            "additionalProperties": False,
        }
    output_schema: dict[str, Any] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {"accepted": {"type": "boolean"}},
        "required": ["accepted"],
        "additionalProperties": False,
    }
    return {
        "contract_version": 1,
        "input_schema": object_schema,
        "output_schema": output_schema,
        "variables": [
            {
                "declaration_id": "counter",
                "name": "counter",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            }
        ]
        if child
        else [],
    }


def _revision(
    definition_id: str, definition: dict[str, Any], *, child: bool
) -> StrictDefinitionRevision:
    source_yaml = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    source_sha256 = hashlib.sha256(source_yaml.encode("utf-8")).hexdigest()
    canonical_sha256 = hashlib.sha256(
        (canonical_json(definition) + "\n").encode("utf-8")
    ).hexdigest()
    contract = compile_contract(_contract(child=child))
    contract_sha256, binding_digest = _contract_binding(
        definition_id,
        1,
        source_sha256,
        canonical_sha256,
        1,
        contract,
    )
    return StrictDefinitionRevision(
        definition_id=definition_id,
        revision=1,
        source_yaml=source_yaml,
        source_sha256=source_sha256,
        canonical_sha256=canonical_sha256,
        max_live_codex_jobs=1,
        created_at=CREATED_AT,
        etag='"d6-i2-isolated"',
        definition=definition,
        contract=contract,
        contract_json_canonical=contract.contract_json_canonical,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
    )


def _fixture(
    tmp_path: Path,
    *,
    child_definition: dict[str, Any] | None = None,
) -> tuple[
    Any, StrictDefinitionRevision, dict[tuple[str, int], StrictDefinitionRevision], dict[str, Any]
]:
    (tmp_path / "run").mkdir()
    root_definition = _definition(
        [
            {
                "for_items": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [
                        {
                            "child": {
                                "call": "codexbridge-workflow",
                                "with": {
                                    "definition_id": CHILD_ID,
                                    "revision": 1,
                                    "input": {
                                        "item": "${ $item }",
                                        "nullable": None,
                                    },
                                },
                            }
                        }
                    ],
                }
            }
        ],
        "root",
    )
    child_definition = child_definition or _definition(
        [{"done": {"set": {"accepted": True}}}],
        "child",
    )
    root = _revision(ROOT_ID, root_definition, child=False)
    child = _revision(CHILD_ID, child_definition, child=True)
    revisions = {(CHILD_ID, 1): child}

    def resolve(definition_id: str, revision: int) -> StrictDefinitionRevision:
        return revisions[(definition_id, revision)]

    plan = validate_d6_definition(root, resolve)
    raw_input = {"items": ["alpha"]}
    normalized_input_sha256 = sha256_json(raw_input)
    workspace = str((tmp_path / "workspace").resolve())
    request_digest_v2 = strict_request_digest_v2(
        workflow=root.definition,
        workspace_root=workspace,
        max_live_codex_jobs=1,
        definition_id=ROOT_ID,
        definition_revision=1,
        source_sha256=root.source_sha256,
        contract_version=1,
        contract_sha256=root.contract_sha256,
        binding_digest=root.binding_digest,
        normalized_input_sha256=normalized_input_sha256,
    )
    manifest_v2 = StrictWorkflowManifestV2(
        run_format_version=2,
        workflow_id=ROOT_WORKFLOW,
        run_id=ROOT_RUN,
        workflow_source="ui-api",
        mode="codex-job-live",
        workspace_root=workspace,
        max_live_codex_jobs=1,
        max_tasks=10_000,
        created_at=CREATED_AT,
        request_digest=request_digest_v2,
        definition_id=ROOT_ID,
        definition_revision=1,
        definition_sha256=root.source_sha256,
        source_sha256=root.source_sha256,
        contract_version=1,
        contract_sha256=root.contract_sha256,
        binding_digest=root.binding_digest,
        input_sha256=hashlib.sha256(canonical_json(raw_input).encode("utf-8")).hexdigest(),
        normalized_input_sha256=normalized_input_sha256,
        variable_store_filename="variables.sqlite",
        variable_store_schema_version=1,
    )
    manifest = create_d6_root_manifest_v3(manifest_v2, plan, root, resolve)
    anchor = D6RootReservationAnchorV1(
        version=1,
        client_request_id="d6-i2-root-reservation-0001",
        workflow_id=manifest.workflow_id,
        run_id=manifest.run_id,
        request_digest=manifest.request_digest,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        run_format_version=3,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
        created_at=manifest.created_at,
        graph_sha256=manifest.graph_sha256,
    )
    context = verify_d6_root_context(manifest, anchor, plan, root, resolve)
    return context, root, revisions, raw_input


@pytest.mark.parametrize(
    ("relative_path", "replacement"),
    [
        (
            Path("pinned-revisions") / CHILD_ID / "1" / "workflow.yaml",
            b"{}",
        ),
        (
            Path("pinned-revisions") / CHILD_ID / "1" / "contract.json",
            b"{}",
        ),
        (Path("child-workflow-graph.json"), b"{}"),
        (Path("input.json"), b'{"items":["tampered"]}'),
    ],
)
def test_pinned_revision_snapshot_rejects_file_change(
    tmp_path: Path,
    relative_path: Path,
    replacement: bytes,
) -> None:
    from codex_bridge.workflows.d6_child_snapshot import (
        D6PinnedRevisionSnapshot,
        D6PinnedSnapshotError,
    )

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context)
    snapshot.materialize({(ROOT_ID, 1): root, **revisions}, raw_input)
    reopened = snapshot.open_verified(raw_input)
    assert reopened.context.graph_plan.graph_sha256 == context.graph_plan.graph_sha256
    assert reopened.revision(ROOT_ID, 1).source_yaml == root.source_yaml
    assert (
        reopened.revision(CHILD_ID, 1).contract.contract_sha256
        == revisions[(CHILD_ID, 1)].contract.contract_sha256
    )

    changed = tmp_path / "run" / "d6-pinned-snapshot-v1" / relative_path
    changed.write_bytes(replacement)
    with pytest.raises(D6PinnedSnapshotError):
        snapshot.open_verified(raw_input)


def test_snapshot_resolver_never_falls_back_to_latest(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_snapshot import (
        D6PinnedRevisionSnapshot,
        D6PinnedSnapshotError,
    )

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    with pytest.raises(D6PinnedSnapshotError):
        snapshot.resolver(CHILD_ID, 2)


def test_snapshot_missing_or_unknown_files_are_not_repaired(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_snapshot import (
        D6PinnedRevisionSnapshot,
        D6PinnedSnapshotError,
    )

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context)
    snapshot.materialize({(ROOT_ID, 1): root, **revisions}, raw_input)
    graph = tmp_path / "run" / "d6-pinned-snapshot-v1" / "child-workflow-graph.json"
    graph.unlink()
    with pytest.raises(D6PinnedSnapshotError):
        snapshot.open_verified(raw_input)
    assert not graph.exists()

    second_root = tmp_path / "second"
    second_root.mkdir()
    context2, root2, revisions2, raw_input2 = _fixture(second_root)
    snapshot2 = D6PinnedRevisionSnapshot(second_root / "run", context2)
    snapshot2.materialize({(ROOT_ID, 1): root2, **revisions2}, raw_input2)
    unknown = second_root / "run" / "d6-pinned-snapshot-v1" / "unknown.json"
    unknown.write_text("{}", encoding="utf-8")
    with pytest.raises(D6PinnedSnapshotError):
        snapshot2.open_verified(raw_input2)
    assert unknown.is_file()


def test_root_pinned_snapshot_reparse_path_is_rejected(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_snapshot import (
        D6PinnedRevisionSnapshot,
        D6PinnedSnapshotError,
    )

    context, root, revisions, raw_input = _fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = tmp_path / "run" / "d6-pinned-snapshot-v1"
    try:
        target.symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Windows symlink creation unavailable: {type(error).__name__}")
    with pytest.raises(D6PinnedSnapshotError):
        D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
            {(ROOT_ID, 1): root, **revisions}, raw_input
        )


def test_child_preparation_normalizes_defaults_and_binds_input(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_preparation import (
        D6ChildPreparationError,
        D6ChildWorkflowPreparer,
    )
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    preparer = D6ChildWorkflowPreparer(snapshot, ledger)

    first = preparer.prepare_child(
        None,
        CALL_POINTER,
        (0,),
        parent_eval_data={"item": "alpha"},
        jq_variables={"item": "alpha"},
    )
    assert first.normalized_input == {
        "item": "alpha",
        "nullable": None,
        "optional": "default",
    }
    replay = preparer.prepare_child(
        None,
        CALL_POINTER,
        (0,),
        parent_eval_data={"item": "alpha"},
        jq_variables={"item": "alpha"},
    )
    assert replay.binding == first.binding
    assert replay.normalized_input == first.normalized_input
    with pytest.raises(D6ChildPreparationError):
        preparer.prepare_child(
            None,
            CALL_POINTER,
            (0,),
            parent_eval_data={"item": "different"},
            jq_variables={"item": "different"},
        )


def test_child_snapshot_and_verified_output_receipt(tmp_path: Path, monkeypatch) -> None:
    import codex_bridge.workflows.d6_child_ledger as child_ledger_module
    from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    monkeypatch.setattr(
        child_ledger_module,
        "_verified_child_output_for_isolated_test",
        lambda *_args, **_kwargs: pytest.fail("I1-B test-only receipt factory was used"),
    )

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    child = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
        None,
        CALL_POINTER,
        (0,),
        parent_eval_data={"item": "alpha"},
        jq_variables={"item": "alpha"},
    )
    assert child.directory.name == child.binding.child_execution_id
    assert (child.directory / "input.json").is_file()
    assert (child.directory / "variables.sqlite").is_file()
    assert (
        child.variable_runtime.checkpoint_identity["child_execution_id"]
        == child.binding.child_execution_id
    )

    from codex_bridge.workflows.d6_child_preparation import D6ChildPreparationError

    with pytest.raises(D6ChildPreparationError):
        child.variable_runtime.record_child_output({"accepted": "yes"})
    connection = sqlite3.connect(tmp_path / "run" / "child-invocations.sqlite")
    try:
        assert connection.execute("SELECT count(*) FROM child_receipts").fetchone()[0] == 0
    finally:
        connection.close()

    receipt = child.variable_runtime.record_child_output({"accepted": True})
    assert child.variable_runtime.read_child_output() == {"accepted": True}
    assert child.variable_runtime.record_child_output({"accepted": True}) == receipt
    detached_output = child.variable_runtime.read_child_output()
    detached_output["accepted"] = False
    assert child.variable_runtime.read_child_output() == {"accepted": True}

    args = {
        "operation": "initialize",
        "declaration_id": "counter",
        "scope": "workflow",
        "value": 1,
    }
    runtime = child.variable_runtime.runtime_adapter
    prepared = runtime.prepare_mutation(args, node_id="/do/0/done")
    assert runtime.apply_prepared(prepared) == {"present": True, "value": 1}

    sibling = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
        None,
        CALL_POINTER,
        (1,),
        parent_eval_data={"item": "alpha"},
        jq_variables={"item": "alpha"},
    )
    sibling_runtime = sibling.variable_runtime.runtime_adapter
    sibling_prepared = sibling_runtime.prepare_mutation(
        {**args, "value": 2},
        node_id="/do/0/done",
    )
    assert sibling_runtime.apply_prepared(sibling_prepared) == {"present": True, "value": 2}
    assert runtime._store.read_current("workflow-root", "counter").value == 1

    import codex_bridge.workflows.d6_child_preparation as preparation_module
    from codex_bridge.workflows.d6_child_preparation import restore_prepared_child_input_v1

    restored = restore_prepared_child_input_v1(snapshot, child.durable_input.to_json())
    monkeypatch.setattr(
        preparation_module,
        "_evaluate_child_input",
        lambda *_args, **_kwargs: pytest.fail("saved child input was reevaluated"),
    )
    replayed = D6ChildWorkflowPreparer(snapshot, ledger).prepare_from_saved(restored)
    replay_runtime = replayed.variable_runtime.runtime_adapter
    replay_prepared = replay_runtime.prepare_mutation(args, node_id="/do/0/done")
    assert replay_runtime.apply_prepared(replay_prepared) == {"present": True, "value": 1}
    assert replay_runtime._store.read_current("workflow-root", "counter").value == 1
    assert sibling_runtime._store.read_current("workflow-root", "counter").value == 2

    connection = sqlite3.connect(tmp_path / "run" / "child-invocations.sqlite")
    try:
        assert connection.execute("SELECT count(*) FROM child_receipts").fetchone()[0] == 1
    finally:
        connection.close()


def test_prepared_child_input_roundtrip_is_detached_and_rejects_tampering(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_preparation import (
        D6ChildPreparationError,
        D6ChildWorkflowPreparer,
        restore_prepared_child_input_v1,
    )
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    prepared = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
        None,
        CALL_POINTER,
        (0,),
        parent_eval_data={"item": "alpha"},
        jq_variables={"item": "alpha"},
    )
    value = prepared.durable_input.normalized_input
    value["item"] = "detached"
    restored = restore_prepared_child_input_v1(snapshot, prepared.durable_input.to_json())
    assert restored.normalized_input == {
        "item": "alpha",
        "nullable": None,
        "optional": "default",
    }

    tampered = prepared.durable_input.to_json().replace("alpha", "bravo")
    with pytest.raises(D6ChildPreparationError):
        restore_prepared_child_input_v1(snapshot, tampered)


def test_whole_jq_input_requires_exactly_one_object_result(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_preparation import _evaluate_child_input
    from codex_bridge.workflows.interpreter import OwsError

    context, root, _revisions, _raw_input = _fixture(tmp_path)
    result = _evaluate_child_input(
        "${ {item: $item} }",
        {"unused": True},
        {"item": "whole"},
        root.contract,
    )
    assert result == {"item": "whole"}
    with pytest.raises(OwsError):
        _evaluate_child_input("${ (1, 2) }", {}, {}, root.contract)


def test_child_free_d5_revision_attaches_its_existing_scope_plan(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    d5_definition = _definition(
        [
            {
                "watch": {
                    "metadata": {
                        "codexbridge-loop": {
                            "version": 1,
                            "mode": "while",
                            "condition": "${ true }",
                            "max_iterations": 2,
                        }
                    },
                    "do": [{"tick": {"set": {"seen": True}}}],
                }
            }
        ],
        "d5-child",
    )
    context, root, revisions, raw_input = _fixture(
        tmp_path,
        child_definition=d5_definition,
    )
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    child = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
        None,
        CALL_POINTER,
        (0,),
        parent_eval_data={"item": "alpha"},
        jq_variables={"item": "alpha"},
    )
    plan = child.variable_runtime.runtime_adapter._scope_plan
    assert plan is not None and plan.is_d5_revision is True


def test_i1b_reservation_request_id_uses_existing_request_grammar(tmp_path: Path) -> None:
    from dataclasses import replace

    from codex_bridge.workflows.d6_child_bindings import D6BindingError

    context, root, revisions, _raw_input = _fixture(tmp_path)
    with pytest.raises(D6BindingError):
        verify_d6_root_context(
            context.manifest,
            replace(context.root_anchor, client_request_id="short"),
            context.graph_plan,
            root,
            lambda definition_id, revision: revisions[(definition_id, revision)],
        )


def test_invalid_child_input_does_not_create_prepared_row_or_directory(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_preparation import (
        D6ChildPreparationError,
        D6ChildWorkflowPreparer,
    )
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    preparer = D6ChildWorkflowPreparer(snapshot, ledger)
    with pytest.raises(D6ChildPreparationError):
        preparer.prepare_child(
            None,
            CALL_POINTER,
            (0,),
            parent_eval_data={"item": ["not", "a", "string"]},
            jq_variables={"item": ["not", "a", "string"]},
        )
    assert not (tmp_path / "run" / "children").exists()
    connection = sqlite3.connect(tmp_path / "run" / "child-invocations.sqlite")
    try:
        assert connection.execute("SELECT count(*) FROM child_invocations").fetchone()[0] == 0
    finally:
        connection.close()
    with pytest.raises(D6ChildLedgerConflict):
        ledger.read_child("0" * 64)


def test_prepared_only_ledger_row_can_materialize_without_reevaluation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from codex_bridge.workflows.d6_child_preparation import (
        D6ChildPreparationError,
        D6ChildWorkflowPreparer,
        restore_prepared_child_input_v1,
    )
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    preparer = D6ChildWorkflowPreparer(snapshot, ledger)
    prepared_payload: dict[str, str] = {}
    original = D6ChildWorkflowPreparer.prepare_from_saved

    def stop_after_prepare(self, prepared_input):
        prepared_payload["json"] = prepared_input.to_json()
        raise D6ChildPreparationError()

    monkeypatch.setattr(D6ChildWorkflowPreparer, "prepare_from_saved", stop_after_prepare)
    with pytest.raises(D6ChildPreparationError):
        preparer.prepare_child(
            None,
            CALL_POINTER,
            (0,),
            parent_eval_data={"item": "alpha"},
            jq_variables={"item": "alpha"},
        )
    assert not (tmp_path / "run" / "children").exists()

    monkeypatch.setattr(D6ChildWorkflowPreparer, "prepare_from_saved", original)
    restored = restore_prepared_child_input_v1(snapshot, prepared_payload["json"])
    child = preparer.prepare_from_saved(restored)
    assert child.directory.is_dir()


def test_partial_child_directory_is_rejected_without_cleanup(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_preparation import (
        D6ChildPreparationError,
        D6ChildWorkflowPreparer,
    )
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot

    context, root, revisions, raw_input = _fixture(tmp_path)
    snapshot = D6PinnedRevisionSnapshot(tmp_path / "run", context).materialize(
        {(ROOT_ID, 1): root, **revisions}, raw_input
    )
    ledger = ChildInvocationLedgerV1(tmp_path / "run", snapshot.context)
    ledger.initialize_new_database()
    child_revision = revisions[(CHILD_ID, 1)]
    normalized = normalize_input(
        child_revision.contract,
        {"item": "alpha", "nullable": None},
    )
    binding = make_child_invocation_binding_v1(
        snapshot.context,
        None,
        CALL_POINTER,
        (0,),
        sha256_json(normalized),
    )
    ledger.prepare_child(binding)
    child_directory = tmp_path / "run" / "children" / binding.child_execution_id
    child_directory.mkdir(parents=True)
    marker = child_directory / "partial.marker"
    marker.write_text("keep", encoding="utf-8")

    with pytest.raises(D6ChildPreparationError):
        D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
            None,
            CALL_POINTER,
            (0,),
            parent_eval_data={"item": "alpha"},
            jq_variables={"item": "alpha"},
        )
    assert marker.read_text(encoding="utf-8") == "keep"
    assert set(path.name for path in child_directory.iterdir()) == {"partial.marker"}
