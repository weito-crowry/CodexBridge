from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from typing import Any

import pytest
import yaml

from codex_bridge.workflows.child_workflow_graph import validate_d6_definition
from codex_bridge.workflows.contracts import DRAFT_2020_12, canonical_json, compile_contract
from codex_bridge.workflows.strict_definitions import (
    StrictDefinitionRevision,
    _contract_binding,
)
from codex_bridge.workflows.strict_manifest import (
    StrictWorkflowManifestV2,
    StrictWorkflowSnapshotError,
    parse_strict_manifest_v2,
    strict_request_digest_v2,
)

ROOT_ID = "11111111-1111-4111-8111-11111111111a"
ALPHA_ID = "22222222-2222-4222-8222-22222222222a"
BETA_ID = "33333333-3333-4333-8333-33333333333b"
GAMMA_ID = "44444444-4444-4444-8444-44444444444c"
ROOT_RUN = "run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
ROOT_WORKFLOW = "55555555-5555-4555-8555-55555555555d"
CREATED_AT = "2026-12-03T00:00:00.000000Z"
ROOT_POINTER = "/do/0/for_alpha/do/0/alpha"


def _contract_raw() -> dict[str, Any]:
    schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    return {"contract_version": 1, "input_schema": schema, "output_schema": schema, "variables": []}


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


def _call(name: str, definition_id: str) -> dict[str, Any]:
    return {
        name: {
            "call": "codexbridge-workflow",
            "with": {"definition_id": definition_id, "revision": 1, "input": {}},
        }
    }


def _revision(definition_id: str, definition: dict[str, Any]) -> StrictDefinitionRevision:
    source_yaml = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    source_sha256 = hashlib.sha256(source_yaml.encode("utf-8")).hexdigest()
    canonical_sha256 = hashlib.sha256(
        (canonical_json(definition) + "\n").encode("utf-8")
    ).hexdigest()
    contract = compile_contract(_contract_raw())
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
        etag='"d6-i1b-isolated"',
        definition=definition,
        contract=contract,
        contract_json_canonical=contract.contract_json_canonical,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
    )


def _revisions() -> tuple[
    StrictDefinitionRevision, dict[tuple[str, int], StrictDefinitionRevision]
]:
    root = _revision(
        ROOT_ID,
        _definition(
            [
                {
                    "for_alpha": {
                        "for": {"in": "${ .items }", "each": "item", "at": "index"},
                        "do": [_call("alpha", ALPHA_ID)],
                    }
                },
                _call("beta", BETA_ID),
            ],
            "root",
        ),
    )
    alpha = _revision(ALPHA_ID, _definition([_call("gamma_a", GAMMA_ID)], "alpha"))
    beta = _revision(BETA_ID, _definition([_call("gamma_b", GAMMA_ID)], "beta"))
    gamma = _revision(GAMMA_ID, _definition([{"done": {"set": {"ok": True}}}], "gamma"))
    return root, {(ALPHA_ID, 1): alpha, (BETA_ID, 1): beta, (GAMMA_ID, 1): gamma}


def _build_context(tmp_path) -> tuple[Any, Any, Any, Any, Any]:
    from codex_bridge.workflows.d6_child_bindings import (
        D6RootReservationAnchorV1,
        create_d6_root_manifest_v3,
        verify_d6_root_context,
    )

    root, revisions = _revisions()
    resolver_calls: list[tuple[str, int]] = []

    def resolve(definition_id: str, revision: int) -> StrictDefinitionRevision:
        resolver_calls.append((definition_id, revision))
        return revisions[(definition_id, revision)]

    plan = validate_d6_definition(root, resolve)
    workspace = str((tmp_path / "workspace").resolve())
    input_sha256 = "a" * 64
    v2_request_digest = strict_request_digest_v2(
        workflow=root.definition,
        workspace_root=workspace,
        max_live_codex_jobs=1,
        definition_id=ROOT_ID,
        definition_revision=1,
        source_sha256=root.source_sha256,
        contract_version=1,
        contract_sha256=root.contract_sha256,
        binding_digest=root.binding_digest,
        normalized_input_sha256=input_sha256,
    )
    base_v2 = StrictWorkflowManifestV2(
        run_format_version=2,
        workflow_id=ROOT_WORKFLOW,
        run_id=ROOT_RUN,
        workflow_source="ui-api",
        mode="codex-job-live",
        workspace_root=workspace,
        max_live_codex_jobs=1,
        max_tasks=10_000,
        created_at=CREATED_AT,
        request_digest=v2_request_digest,
        definition_id=ROOT_ID,
        definition_revision=1,
        definition_sha256=root.source_sha256,
        source_sha256=root.source_sha256,
        contract_version=1,
        contract_sha256=root.contract_sha256,
        binding_digest=root.binding_digest,
        input_sha256=input_sha256,
        normalized_input_sha256=input_sha256,
        variable_store_filename="variables.sqlite",
        variable_store_schema_version=1,
    )
    manifest = create_d6_root_manifest_v3(base_v2, plan, root, resolve)
    anchor = D6RootReservationAnchorV1(
        version=1,
        client_request_id="d6-i1b-root-reservation-0001",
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
    return context, root, revisions, plan, resolver_calls


def test_v3_digest_roundtrip_and_existing_v2_parser_rejects_v3(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_bindings import (
        parse_d6_root_manifest_v3,
        serialize_d6_root_manifest_v3,
        strict_request_digest_v3,
    )

    context, root, _revisions_by_key, _plan, _calls = _build_context(tmp_path)
    manifest = context.manifest
    assert manifest.run_format_version == 3
    assert manifest.graph_filename == "child-workflow-graph.json"
    assert manifest.graph_sha256 == context.graph_plan.graph_sha256

    payload = serialize_d6_root_manifest_v3(manifest)
    assert parse_d6_root_manifest_v3(payload) == manifest
    with pytest.raises(StrictWorkflowSnapshotError):
        parse_strict_manifest_v2(payload)

    digest = strict_request_digest_v3(
        workflow=root.definition,
        workspace_root=manifest.workspace_root,
        max_live_codex_jobs=manifest.max_live_codex_jobs,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
        graph_sha256=manifest.graph_sha256,
    )
    assert digest == manifest.request_digest
    assert digest != strict_request_digest_v2(
        workflow=root.definition,
        workspace_root=manifest.workspace_root,
        max_live_codex_jobs=manifest.max_live_codex_jobs,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
    )
    changed_graph_digest = strict_request_digest_v3(
        workflow=root.definition,
        workspace_root=manifest.workspace_root,
        max_live_codex_jobs=manifest.max_live_codex_jobs,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
        graph_sha256="f" * 64,
    )
    assert changed_graph_digest != digest


def test_v3_exact_fields_and_graph_plan_are_revalidated(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_bindings import (
        D6BindingError,
        parse_d6_root_manifest_v3,
        serialize_d6_root_manifest_v3,
        verify_d6_root_context,
    )

    context, root, _revisions_by_key, plan, _calls = _build_context(tmp_path)
    value = context.manifest.to_dict()
    value["unexpected"] = True
    with pytest.raises(D6BindingError):
        serialize_d6_root_manifest_v3(replace(context.manifest, graph_filename="other.json"))
    with pytest.raises(ValueError):
        parse_d6_root_manifest_v3(canonical_json(value).encode("utf-8"))
    invalid_version = context.manifest.to_dict()
    invalid_version["run_format_version"] = True
    with pytest.raises(ValueError):
        parse_d6_root_manifest_v3(canonical_json(invalid_version).encode("utf-8"))
    missing_graph = context.manifest.to_dict()
    del missing_graph["graph_sha256"]
    with pytest.raises(ValueError):
        parse_d6_root_manifest_v3(canonical_json(missing_graph).encode("utf-8"))

    tampered_plan = replace(plan, graph_sha256="f" * 64)
    with pytest.raises(D6BindingError):
        verify_d6_root_context(
            context.manifest,
            context.root_anchor,
            tampered_plan,
            root,
            lambda definition_id, revision: _revisions()[1][(definition_id, revision)],
        )
    tampered_anchor = replace(context.root_anchor, graph_sha256="f" * 64)
    with pytest.raises(D6BindingError):
        verify_d6_root_context(
            context.manifest,
            tampered_anchor,
            plan,
            root,
            lambda definition_id, revision: _revisions()[1][(definition_id, revision)],
        )
    root_node = next(
        node
        for node in plan.nodes
        if (node.definition_id, node.revision) == (plan.root.definition_id, plan.root.revision)
    )
    tampered_nodes = tuple(
        replace(node, source_sha256="f" * 64) if node == root_node else node for node in plan.nodes
    )
    with pytest.raises(D6BindingError):
        verify_d6_root_context(
            context.manifest,
            context.root_anchor,
            replace(plan, nodes=tampered_nodes),
            root,
            lambda definition_id, revision: _revisions()[1][(definition_id, revision)],
        )


def test_child_identity_and_binding_are_pinned_to_parent_pointer_and_vector(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_bindings import (
        D6BindingError,
        derive_child_invocation_identity_v1,
        make_child_invocation_binding_v1,
        verify_child_invocation_binding_v1,
    )

    context, _root, _revisions_by_key, _plan, _calls = _build_context(tmp_path)
    alpha = make_child_invocation_binding_v1(
        context,
        None,
        ROOT_POINTER,
        (0,),
        "b" * 64,
    )
    replay = make_child_invocation_binding_v1(
        context,
        None,
        ROOT_POINTER,
        (0,),
        "b" * 64,
    )
    changed_input = make_child_invocation_binding_v1(
        context,
        None,
        ROOT_POINTER,
        (0,),
        "c" * 64,
    )
    next_iteration = make_child_invocation_binding_v1(
        context,
        None,
        ROOT_POINTER,
        (1,),
        "b" * 64,
    )
    beta = make_child_invocation_binding_v1(
        context,
        None,
        "/do/1/beta",
        (),
        "b" * 64,
    )
    gamma_from_alpha = make_child_invocation_binding_v1(
        context,
        alpha,
        "/do/0/gamma_a",
        (),
        "d" * 64,
    )
    gamma_from_beta = make_child_invocation_binding_v1(
        context,
        beta,
        "/do/0/gamma_b",
        (),
        "d" * 64,
    )

    assert replay == alpha
    assert alpha.invocation_sha256 == changed_input.invocation_sha256
    assert alpha.binding_sha256 != changed_input.binding_sha256
    assert alpha.invocation_sha256 != next_iteration.invocation_sha256
    assert gamma_from_alpha.invocation_sha256 != gamma_from_beta.invocation_sha256
    assert alpha.child_execution_id == "run-" + alpha.invocation_sha256[:32]
    assert verify_child_invocation_binding_v1(alpha, context, None) == alpha
    with pytest.raises(D6BindingError):
        verify_child_invocation_binding_v1(
            replace(alpha, child_definition_revision=2), context, None
        )
    with pytest.raises(D6BindingError):
        verify_child_invocation_binding_v1(gamma_from_alpha, context, beta)

    golden = derive_child_invocation_identity_v1(
        root_run_id="run-" + "a" * 32,
        root_workflow_id="11111111-1111-4111-8111-11111111111a",
        root_request_digest="b" * 64,
        graph_sha256="c" * 64,
        parent_execution_id="run-" + "a" * 32,
        parent_workflow_id="11111111-1111-4111-8111-11111111111a",
        node_pointer="/do/0/child",
        iteration_vector=(2, 7),
    )
    assert (
        golden.invocation_sha256
        == "9266124be287b9824afdc46791713b9858408c67e5a66cf4987213e3c04bfc1c"
    )
    assert golden.child_execution_id == "run-9266124be287b9824afdc46791713b98"
    assert golden.child_workflow_id == "91f8ae1b-34d7-5021-800a-8b0497cebdaa"

    with pytest.raises(D6BindingError):
        derive_child_invocation_identity_v1(
            root_run_id="run-" + "a" * 32,
            root_workflow_id=ROOT_WORKFLOW,
            root_request_digest="b" * 64,
            graph_sha256="c" * 64,
            parent_execution_id="run-" + "a" * 32,
            parent_workflow_id=ROOT_WORKFLOW,
            node_pointer="/do/0/child",
            iteration_vector=(True,),
        )
    with pytest.raises(D6BindingError):
        derive_child_invocation_identity_v1(
            root_run_id="run-" + "a" * 32,
            root_workflow_id=ROOT_WORKFLOW,
            root_request_digest="b" * 64,
            graph_sha256="c" * 64,
            parent_execution_id="run-" + "a" * 32,
            parent_workflow_id=ROOT_WORKFLOW,
            node_pointer="/do/~2child",
            iteration_vector=(),
        )


def test_child_workflow_uuid_collision_with_root_is_rejected(monkeypatch) -> None:
    import uuid

    import codex_bridge.workflows.d6_child_bindings as bindings

    monkeypatch.setattr(bindings.uuid, "uuid5", lambda *_args: uuid.UUID(ROOT_WORKFLOW))
    with pytest.raises(bindings.D6BindingError):
        bindings.derive_child_invocation_identity_v1(
            root_run_id="run-" + "a" * 32,
            root_workflow_id=ROOT_WORKFLOW,
            root_request_digest="b" * 64,
            graph_sha256="c" * 64,
            parent_execution_id="run-" + "a" * 32,
            parent_workflow_id=ROOT_WORKFLOW,
            node_pointer="/do/0/child",
            iteration_vector=(),
        )


def test_root_anchor_and_graph_mutations_are_not_accepted(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_bindings import D6BindingError, verify_d6_root_context

    context, root, _revisions_by_key, plan, _calls = _build_context(tmp_path)
    with pytest.raises(D6BindingError):
        verify_d6_root_context(
            replace(context.manifest, graph_sha256="f" * 64),
            context.root_anchor,
            plan,
            root,
            lambda definition_id, revision: _revisions()[1][(definition_id, revision)],
        )
    with pytest.raises(D6BindingError):
        verify_d6_root_context(
            context.manifest,
            context.root_anchor,
            replace(plan, edges=()),
            root,
            lambda definition_id, revision: _revisions()[1][(definition_id, revision)],
        )


def test_graph_file_is_canonical_utf8_without_newline(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_bindings import (
        D6BindingError,
        D6VerifiedRootContextV1,
        serialize_d6_child_graph_plan_v1,
    )

    context, *_ = _build_context(tmp_path)
    payload = serialize_d6_child_graph_plan_v1(context)
    assert payload == context.graph_plan.canonical_json.encode("utf-8")
    assert not payload.endswith(b"\n")
    assert hashlib.sha256(payload).hexdigest() != context.graph_plan.graph_sha256
    unverified = D6VerifiedRootContextV1(
        context.manifest,
        context.root_anchor,
        context.graph_plan,
    )
    with pytest.raises(D6BindingError):
        serialize_d6_child_graph_plan_v1(unverified)


def _root_child(context):
    return _make_child_binding(context, None, ROOT_POINTER, (0,), "b" * 64)


def _make_child_binding(context, parent, pointer, vector, input_digest):
    from codex_bridge.workflows.d6_child_bindings import make_child_invocation_binding_v1

    return make_child_invocation_binding_v1(context, parent, pointer, vector, input_digest)


def test_private_ledger_initializes_and_reuses_same_prepared_binding(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import ChildInvocationLedgerV1

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)

    assert ledger.prepare_child(binding) == binding
    reopened = ChildInvocationLedgerV1(tmp_path, context)
    assert reopened.read_child(binding.invocation_sha256) == binding
    assert reopened.prepare_child(binding) == binding


def test_changed_input_conflicts_instead_of_allocating_a_second_identity(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerConflict,
    )

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)
    changed = _make_child_binding(context, None, ROOT_POINTER, (0,), "c" * 64)
    ledger.prepare_child(binding)

    with pytest.raises(D6ChildLedgerConflict):
        ledger.prepare_child(changed)
    assert ledger.read_child(binding.invocation_sha256) == binding


def test_child_requires_an_already_prepared_parent_row(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerConflict,
    )

    context, *_ = _build_context(tmp_path)
    parent = _root_child(context)
    child = _make_child_binding(context, parent, "/do/0/gamma_a", (), "d" * 64)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()

    with pytest.raises(D6ChildLedgerConflict):
        ledger.prepare_child(child, parent=parent)
    with pytest.raises(D6ChildLedgerConflict):
        ledger.read_child(child.invocation_sha256)

    ledger.prepare_child(parent)
    assert ledger.prepare_child(child, parent=parent) == child


def test_verified_receipt_is_immutable_and_idempotent(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerConflict,
        _verified_child_output_for_isolated_test,
    )

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)
    ledger.prepare_child(binding)
    output = _verified_child_output_for_isolated_test(binding, {"accepted": True})

    first = ledger.record_verified_receipt(binding, output)
    assert ledger.record_verified_receipt(binding, output) == first
    assert ledger.read_receipt(binding.invocation_sha256) == first
    with pytest.raises(D6ChildLedgerConflict):
        ledger.record_verified_receipt(
            binding,
            _verified_child_output_for_isolated_test(binding, {"accepted": False}),
        )
    assert ledger.read_receipt(binding.invocation_sha256) == first
    with pytest.raises(D6ChildLedgerConflict):
        ledger.record_verified_receipt(binding, {"accepted": True})
    database = tmp_path / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE child_receipts SET result_sha256 = ? WHERE invocation_sha256 = ?",
                ("f" * 64, binding.invocation_sha256),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "DELETE FROM child_receipts WHERE invocation_sha256 = ?",
                (binding.invocation_sha256,),
            )
    assert ledger.read_receipt(binding.invocation_sha256) == first


def test_receipt_requires_prepared_row_and_invalid_output_leaves_no_receipt(tmp_path) -> None:
    from codex_bridge.workflows.contracts import MAX_OUTPUT_BYTES
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerConflict,
        _verified_child_output_for_isolated_test,
    )

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)
    output = _verified_child_output_for_isolated_test(binding, {"accepted": True})
    with pytest.raises(D6ChildLedgerConflict):
        ledger.record_verified_receipt(binding, output)

    ledger.prepare_child(binding)
    with pytest.raises(D6ChildLedgerConflict):
        _verified_child_output_for_isolated_test(binding, {"bad": object()})
    with pytest.raises(D6ChildLedgerConflict):
        _verified_child_output_for_isolated_test(binding, "x" * MAX_OUTPUT_BYTES)
    too_deep: object = None
    for _ in range(34):
        too_deep = [too_deep]
    with pytest.raises(D6ChildLedgerConflict):
        _verified_child_output_for_isolated_test(binding, too_deep)
    assert ledger.read_receipt(binding.invocation_sha256) is None


def test_existing_database_is_never_overwritten(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerConflict,
    )

    context, *_ = _build_context(tmp_path)
    database = tmp_path / "child-invocations.sqlite"
    sentinel = b"existing fixture bytes"
    database.write_bytes(sentinel)

    with pytest.raises(D6ChildLedgerConflict):
        ChildInvocationLedgerV1(tmp_path, context).initialize_new_database()
    assert database.read_bytes() == sentinel


def test_unknown_schema_version_is_rejected_read_only(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerUnavailable,
    )

    context, *_ = _build_context(tmp_path)
    database = tmp_path / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=99")

    with pytest.raises(D6ChildLedgerUnavailable):
        ChildInvocationLedgerV1(tmp_path, context).read_child("a" * 64)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 99


def test_unexpected_schema_object_is_rejected_without_repair(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerUnavailable,
    )

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    database = tmp_path / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unexpected(value TEXT)")
    with pytest.raises(D6ChildLedgerUnavailable):
        ledger.read_child("a" * 64)
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute("SELECT 1 FROM sqlite_master WHERE name='unexpected'").fetchone()
            is not None
        )


def test_prepared_rows_cannot_be_updated_or_deleted(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import ChildInvocationLedgerV1

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)
    ledger.prepare_child(binding)
    database = tmp_path / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE child_invocations SET binding_sha256 = ? WHERE invocation_sha256 = ?",
                ("f" * 64, binding.invocation_sha256),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "DELETE FROM child_invocations WHERE invocation_sha256 = ?",
                (binding.invocation_sha256,),
            )
    assert ledger.read_child(binding.invocation_sha256) == binding


def test_symlinked_run_root_is_rejected_when_platform_allows_symlinks(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerUnavailable,
    )

    context, *_ = _build_context(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "linked-run"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Windows symlink creation unavailable: {type(error).__name__}")

    with pytest.raises(D6ChildLedgerUnavailable):
        ChildInvocationLedgerV1(link, context).initialize_new_database()


def test_reopened_database_rejects_copied_root_binding_without_repair(tmp_path) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerUnavailable,
    )

    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    first_context, *_ = _build_context(first_root)
    second_context, *_ = _build_context(second_root)
    first = ChildInvocationLedgerV1(first_root, first_context)
    first.initialize_new_database()
    database = first_root / "child-invocations.sqlite"
    copied = second_root / "child-invocations.sqlite"
    copied.write_bytes(database.read_bytes())
    before = copied.read_bytes()

    with pytest.raises(D6ChildLedgerUnavailable):
        ChildInvocationLedgerV1(second_root, second_context).read_child("a" * 64)
    assert copied.read_bytes() == before


@pytest.mark.parametrize(
    ("column", "value"),
    (
        ("parent_workflow_id", "66666666-6666-4666-8666-666666666666"),
        ("binding_sha256", "f" * 64),
        ("binding_json", "{}"),
    ),
)
def test_prepared_row_tampering_is_rejected(tmp_path, column, value) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerUnavailable,
    )

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)
    ledger.prepare_child(binding)
    database = tmp_path / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TRIGGER child_invocations_immutable_update")
        connection.execute(
            f"UPDATE child_invocations SET {column} = ? WHERE invocation_sha256 = ?",
            (value, binding.invocation_sha256),
        )

    with pytest.raises(D6ChildLedgerUnavailable):
        ledger.read_child(binding.invocation_sha256)


@pytest.mark.parametrize(
    ("column", "value"),
    (
        ("result_sha256", "f" * 64),
        ("result_json", "not-json"),
        ("binding_sha256", "f" * 64),
    ),
)
def test_receipt_tampering_is_rejected(tmp_path, column, value) -> None:
    from codex_bridge.workflows.d6_child_ledger import (
        ChildInvocationLedgerV1,
        D6ChildLedgerUnavailable,
        _verified_child_output_for_isolated_test,
    )

    context, *_ = _build_context(tmp_path)
    ledger = ChildInvocationLedgerV1(tmp_path, context)
    ledger.initialize_new_database()
    binding = _root_child(context)
    ledger.prepare_child(binding)
    output = _verified_child_output_for_isolated_test(binding, {"accepted": True})
    ledger.record_verified_receipt(binding, output)
    database = tmp_path / "child-invocations.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TRIGGER child_receipts_immutable_update")
        connection.execute(
            f"UPDATE child_receipts SET {column} = ? WHERE invocation_sha256 = ?",
            (value, binding.invocation_sha256),
        )

    with pytest.raises(D6ChildLedgerUnavailable):
        ledger.read_receipt(binding.invocation_sha256)
