from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows.contracts import DRAFT_2020_12, CompiledContract, compile_contract
from codex_bridge.workflows.strict_manifest import StrictWorkflowManifestV2
from codex_bridge.workflows.strict_variable_mutations import (
    MutationContext,
    StrictWorkflowVariableMutationStore,
)
from codex_bridge.workflows.strict_variable_runtime import (
    StrictVariableRuntimeError,
    StrictWorkflowVariableRuntimeAdapter,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableInvalidMetadata,
    StrictWorkflowVariableStore,
)
from codex_bridge.workflows.structured_loops import (
    StructuredLoopError,
    compile_structured_loop_plan,
)

_CREATED_AT = datetime(2026, 11, 30, 3, 4, 5, 123456, tzinfo=UTC)
_LATER = datetime(2026, 11, 30, 3, 5, 6, 654321, tzinfo=UTC)
_HASH_A = "a" * 64
_HASH_B = "b" * 64


def _schema(value_type: str, **extra: Any) -> dict[str, Any]:
    return {
        "$schema": DRAFT_2020_12,
        "type": value_type,
        "additionalProperties": False,
        **extra,
    }


def _contract(variables: list[dict[str, Any]]) -> CompiledContract:
    return compile_contract(
        {
            "contract_version": 1,
            "input_schema": _schema("object"),
            "output_schema": _schema("object"),
            "variables": variables,
        }
    )


def _variable(
    declaration_id: str,
    name: str,
    owner_scope: str,
    value_type: Any = "integer",
    *,
    initial: Any = 0,
) -> dict[str, Any]:
    return {
        "declaration_id": declaration_id,
        "name": name,
        "owner_scope": owner_scope,
        "value_schema": {"type": value_type},
        "sensitivity": "public",
        "initial": initial,
    }


def _marker(mode: str, **fields: Any) -> dict[str, Any]:
    return {"version": 1, "mode": mode, **fields}


def _definition(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "document": {"dsl": "1.0.3", "namespace": "codexbridge", "name": "d5", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": tasks,
    }


def _runtime_fixture(
    run_directory: Path,
    *,
    iteration_initials: bool = True,
) -> tuple[StrictWorkflowVariableRuntimeAdapter, CompiledContract, Any]:
    loop_path = "/do/0/batches"
    iteration_path = f"{loop_path}/do"
    block_path = f"{iteration_path}/0/block/do"
    tasks = [
        {
            "batches": {
                "metadata": {"codexbridge-loop": _marker("for")},
                "for": {"in": '${ $cbvars.workflow["items"] }'},
                "do": [
                    {
                        "block": {
                            "do": [
                                {"read": {"set": "${ . }"}},
                                {"read-again": {"set": "${ . }"}},
                            ]
                        }
                    }
                ],
            }
        }
    ]
    definition = _definition(tasks)
    variables: list[dict[str, Any]] = [
        _variable("items", "items", "workflow", "array", initial=[]),
        _variable("root-count", "root_count", "workflow", initial=100),
        _variable("shared-count", "count", loop_path),
    ]
    if iteration_initials:
        variables.extend(
            [
                _variable(
                    "iteration-count", "count", iteration_path, ["integer", "null"], initial=None
                ),
                {
                    "declaration_id": "iteration-missing",
                    "name": "missing",
                    "owner_scope": iteration_path,
                    "value_schema": {"type": "integer"},
                    "sensitivity": "public",
                },
            ]
        )
    else:
        variables.extend(
            [
                _variable("partial-first", "first", iteration_path, initial=4),
                _variable("partial-second", "second", iteration_path, initial=9),
            ]
        )
    variables.append(_variable("nested-count", "count", block_path, initial=7))
    contract = _contract(variables)
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    binding = StrictWorkflowRunBindingInput(
        run_id="run-0123456789abcdef0123456789abcdef",
        workflow_id="12345678-1234-4234-8234-1234567890ab",
        definition_id="abcdef01-2345-4678-89ab-cdef01234567",
        definition_revision=3,
        contract_sha256=contract.contract_sha256,
        binding_digest=_HASH_A,
        normalized_input_sha256=_HASH_B,
        created_at=_CREATED_AT,
    )
    run_directory.mkdir(parents=True, exist_ok=True)
    StrictWorkflowVariableStore(run_directory).initialize_new_database(binding)
    store = StrictWorkflowVariableMutationStore(run_directory, binding, contract)
    adapter = StrictWorkflowVariableRuntimeAdapter(
        run_directory,
        contract,
        store,
        scope_plan=plan,
    )
    adapter._verified_manifest = StrictWorkflowManifestV2(
        run_format_version=2,
        workflow_id=binding.workflow_id,
        run_id=binding.run_id,
        workflow_source="{}",
        mode="strict",
        workspace_root="C:\\workflow",
        max_live_codex_jobs=1,
        max_tasks=100,
        created_at=_CREATED_AT.isoformat().replace("+00:00", "Z"),
        request_digest=_HASH_A,
        definition_id=binding.definition_id,
        definition_revision=binding.definition_revision,
        definition_sha256=_HASH_B,
        source_sha256=_HASH_A,
        contract_version=1,
        contract_sha256=contract.contract_sha256,
        binding_digest=binding.binding_digest,
        input_sha256=_HASH_A,
        normalized_input_sha256=binding.normalized_input_sha256,
        variable_store_filename="variables.sqlite",
        variable_store_schema_version=binding.store_schema_version,
    )
    return adapter, contract, plan


def test_mixed_scoped_and_root_references_are_rewritten_with_presence_guards() -> None:
    loop_path = "/do/0/outer"
    iteration_path = f"{loop_path}/do"
    condition = (
        '${ $cbvars.scopes["/do/0/outer/do"]["local-count"] > $cbvars.workflow["root-count"] }'
    )
    definition = _definition(
        [
            {
                "outer": {
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "inner": {
                                "metadata": {
                                    "codexbridge-loop": _marker(
                                        "while", condition=condition, max_iterations=3
                                    )
                                },
                                "do": [{"pass": {"set": "${ . }"}}],
                            }
                        }
                    ],
                }
            }
        ]
    )
    contract = _contract(
        [
            _variable("items", "items", "workflow", "array", initial=[]),
            _variable("root-count", "root_count", "workflow"),
            _variable("local-count", "local_count", iteration_path),
        ]
    )

    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    rewritten = plan.loops[1].rewritten_condition

    assert rewritten is not None
    assert '($cbvars.scopes | has("/do/0/outer/do"))' in rewritten
    assert '($cbvars.scopes["/do/0/outer/do"] | has("local-count"))' in rewritten
    assert '($cbvars.workflow | has("root-count"))' in rewritten


def test_condition_cannot_read_iteration_local_from_a_nested_condition_phase() -> None:
    inner_iteration = "/do/0/outer/do/0/inner/do"
    definition = _definition(
        [
            {
                "outer": {
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "inner": {
                                "metadata": {
                                    "codexbridge-loop": _marker(
                                        "while",
                                        condition=(
                                            '${ $cbvars.scopes["/do/0/outer/do"]["local"] > 0 }'
                                        ),
                                        max_iterations=2,
                                    )
                                },
                                "do": [],
                            }
                        }
                    ],
                }
            }
        ]
    )
    contract = _contract(
        [
            _variable("items", "items", "workflow", "array", initial=[]),
            _variable("local", "local", inner_iteration),
        ]
    )

    with pytest.raises(StructuredLoopError):
        compile_structured_loop_plan(definition, strict_contract=contract)


def test_scoped_runtime_keeps_iteration_values_separate_and_outer_writes_keyed_by_vector(
    tmp_path: Path,
) -> None:
    adapter, _contract_value, _plan = _runtime_fixture(tmp_path / "scoped-run")
    loop_pointer = "/do/0/batches"
    loop_path = loop_pointer
    iteration_path = f"{loop_path}/do"
    block_pointer = f"{iteration_path}/0/block"
    leaf_pointer = f"{block_pointer}/do/0/read"
    second_leaf_pointer = f"{block_pointer}/do/1/read-again"

    loop_frame = adapter.enter_scope_frame(loop_pointer, "loop", "entry", (), _CREATED_AT)
    iteration0 = adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _CREATED_AT)
    block0 = adapter.enter_scope_frame(block_pointer, "nested_do", "entry", (0,), _CREATED_AT)
    projected0 = adapter.scoped_projection_for_phase("task", leaf_pointer, (0,))
    assert projected0 == {
        "workflow": {},
        "scopes": {
            loop_path: {"shared-count": 0},
            iteration_path: {"iteration-count": None},
            f"{block_pointer}/do": {"nested-count": 7},
        },
    }
    projected0["scopes"][iteration_path]["iteration-count"] = 999
    assert (
        adapter.scoped_projection_for_phase("task", leaf_pointer, (0,))["scopes"][iteration_path][
            "iteration-count"
        ]
        is None
    )

    shared_arguments = {
        "operation": "increment",
        "declaration_id": "shared-count",
        "scope": loop_path,
        "by": 1,
    }
    shared0 = adapter.prepare_scoped_mutation(
        shared_arguments,
        node_id=leaf_pointer,
        phase="task",
        iteration_vector=(0,),
    )
    with pytest.raises(StrictWorkflowVariableInvalidMetadata):
        adapter._store.apply_scoped(
            MutationContext(
                node_path=leaf_pointer,
                iteration_vector=(1,),
                frame_id=iteration0.frame_id,
                mutation_ordinal=50,
            ),
            iteration_path,
            "iteration-count",
            "assign",
            expected_before_version=0,
            expected_before_digest=None,
            value=44,
        )
    assert adapter.apply_scoped_prepared(shared0) == {"present": True, "value": 1}

    assign0 = adapter.prepare_scoped_mutation(
        {
            "operation": "assign",
            "declaration_id": "iteration-count",
            "scope": iteration_path,
            "value": 11,
        },
        node_id=leaf_pointer,
        phase="task",
        iteration_vector=(0,),
    )
    assert adapter.apply_scoped_prepared(assign0) == {"present": True, "value": 11}
    delete0 = adapter.prepare_scoped_mutation(
        {
            "operation": "variable_delete",
            "declaration_id": "iteration-count",
            "scope": iteration_path,
        },
        node_id=second_leaf_pointer,
        phase="task",
        iteration_vector=(0,),
    )
    assert adapter.apply_scoped_prepared(delete0) == {"present": False}

    # Reentry replays the initial key and must leave the later tombstone intact.
    with pytest.raises(StrictVariableRuntimeError):
        adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _LATER)
    adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _CREATED_AT)
    projected_deleted0 = adapter.scoped_projection_for_phase("task", leaf_pointer, (0,))
    assert "iteration-count" not in projected_deleted0["scopes"][iteration_path]

    adapter.enter_scope_frame(loop_pointer, "iteration", "body", (1,), _CREATED_AT)
    block1 = adapter.enter_scope_frame(block_pointer, "nested_do", "entry", (1,), _CREATED_AT)
    projected1 = adapter.scoped_projection_for_phase("task", leaf_pointer, (1,))
    assert projected1["scopes"][iteration_path] == {"iteration-count": None}
    assert projected1["scopes"][f"{block_pointer}/do"] == {"nested-count": 7}

    shared1 = adapter.prepare_scoped_mutation(
        {**shared_arguments, "by": 2},
        node_id=leaf_pointer,
        phase="task",
        iteration_vector=(1,),
    )
    assert adapter.apply_scoped_prepared(shared1) == {"present": True, "value": 3}
    assign1 = adapter.prepare_scoped_mutation(
        {
            "operation": "assign",
            "declaration_id": "iteration-count",
            "scope": iteration_path,
            "value": 22,
        },
        node_id=leaf_pointer,
        phase="task",
        iteration_vector=(1,),
    )
    assert adapter.apply_scoped_prepared(assign1) == {"present": True, "value": 22}
    missing_historical = adapter.prepare_scoped_mutation(
        {
            "operation": "assign",
            "declaration_id": "iteration-count",
            "scope": iteration_path,
            "value": 33,
        },
        node_id=second_leaf_pointer,
        phase="task",
        iteration_vector=(1,),
    )

    payload0 = adapter.serialize_scoped_prepared_mutation(assign0)
    assert payload0["format_version"] == 2
    assert payload0["frame_id"] == iteration0.frame_id
    assert (
        payload0["execution_key"]
        != adapter.serialize_scoped_prepared_mutation(assign1)["execution_key"]
    )
    wrong_owner = dict(payload0)
    wrong_owner["owner_scope"] = f"{block_pointer}/do"
    with pytest.raises(StrictVariableRuntimeError):
        adapter.restore_scoped_prepared_mutation(
            wrong_owner,
            node_id=leaf_pointer,
            phase="task",
            iteration_vector=(0,),
        )
    wrong_args_digest = dict(payload0)
    wrong_args_digest["evaluated_arguments_sha256"] = "f" * 64
    with pytest.raises(StrictVariableRuntimeError):
        adapter.restore_scoped_prepared_mutation(
            wrong_args_digest,
            node_id=leaf_pointer,
            phase="task",
            iteration_vector=(0,),
        )
    assert adapter._store.execution_key_for(shared0.context) != adapter._store.execution_key_for(
        shared1.context
    )

    adapter.close_scope_frame(block_pointer, "nested_do", "output", (0,), _LATER)
    adapter.close_scope_frame(loop_pointer, "iteration", "body", (0,), _LATER)
    with pytest.raises(StrictVariableRuntimeError):
        adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _LATER)
    restored0 = adapter.restore_scoped_prepared_mutation(
        payload0,
        node_id=leaf_pointer,
        phase="task",
        iteration_vector=(0,),
    )
    assert adapter.verify_scoped_historical_prepared_readonly(restored0) == {
        "present": True,
        "value": 11,
    }
    with pytest.raises(StrictVariableRuntimeError):
        adapter.scoped_projection_for_phase("task", leaf_pointer, (0,))
    with pytest.raises(StrictVariableRuntimeError):
        adapter.prepare_scoped_mutation(
            {
                "operation": "assign",
                "declaration_id": "iteration-count",
                "scope": iteration_path,
                "value": 99,
            },
            node_id=second_leaf_pointer,
            phase="task",
            iteration_vector=(0,),
        )

    adapter.close_scope_frame(block_pointer, "nested_do", "output", (1,), _LATER)
    adapter.close_scope_frame(loop_pointer, "iteration", "body", (1,), _LATER)
    adapter.close_scope_frame(loop_pointer, "loop", "output", (), _LATER)
    with pytest.raises(StrictVariableRuntimeError):
        adapter.verify_scoped_historical_prepared_readonly(missing_historical)
    assert adapter.verify_scoped_historical_prepared_readonly(
        adapter.restore_scoped_prepared_mutation(
            adapter.serialize_scoped_prepared_mutation(shared0),
            node_id=leaf_pointer,
            phase="task",
            iteration_vector=(0,),
        )
    ) == {"present": True, "value": 1}
    assert loop_frame.status == "ACTIVE"
    assert block0.frame_id != block1.frame_id


def test_scoped_historical_verify_rejects_a_corrupt_payload_digest(tmp_path: Path) -> None:
    run_directory = tmp_path / "corrupt-scoped-run"
    adapter, _contract_value, _plan = _runtime_fixture(run_directory)
    loop_pointer = "/do/0/batches"
    iteration_path = f"{loop_pointer}/do"
    block_pointer = f"{iteration_path}/0/block"
    leaf_pointer = f"{block_pointer}/do/0/read"
    adapter.enter_scope_frame(loop_pointer, "loop", "entry", (), _CREATED_AT)
    adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _CREATED_AT)
    adapter.enter_scope_frame(block_pointer, "nested_do", "entry", (0,), _CREATED_AT)
    prepared = adapter.prepare_scoped_mutation(
        {
            "operation": "assign",
            "declaration_id": "iteration-count",
            "scope": iteration_path,
            "value": 8,
        },
        node_id=leaf_pointer,
        phase="task",
        iteration_vector=(0,),
    )
    adapter.apply_scoped_prepared(prepared)
    key = adapter._store.execution_key_for(prepared.context)
    connection = sqlite3.connect(run_directory / "variables.sqlite")
    try:
        connection.execute(
            "UPDATE variable_mutations SET payload_digest=? WHERE execution_key=?",
            ("f" * 64, key),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(StrictVariableRuntimeError) as error:
        adapter.verify_scoped_historical_prepared_readonly(prepared)
    assert error.value.reason_code == "strict_variable_needs_reconciliation"


def test_scope_entry_resumes_partial_initialization_with_stable_ordinals(tmp_path: Path) -> None:
    adapter, contract, _plan = _runtime_fixture(tmp_path / "partial-run", iteration_initials=False)
    loop_pointer = "/do/0/batches"
    iteration_path = f"{loop_pointer}/do"
    loop = adapter.enter_scope_frame(loop_pointer, "loop", "entry", (), _CREATED_AT)
    mutation_store = adapter._store
    iteration = mutation_store.enter_frame(loop.frame_id, iteration_path, [0], _CREATED_AT)
    first_ordinal = next(
        index
        for index, declaration in enumerate(contract.variables, start=1)
        if declaration["declaration_id"] == "partial-first"
    )
    mutation_store.apply_scoped(
        MutationContext(
            node_path=loop_pointer,
            iteration_vector=(0,),
            frame_id=iteration.frame_id,
            mutation_ordinal=first_ordinal,
        ),
        iteration_path,
        "partial-first",
        "initialize",
        expected_before_version=0,
        expected_before_digest=None,
    )

    replay = adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _CREATED_AT)
    assert replay == iteration
    first = mutation_store.read_current(iteration.frame_id, "partial-first")
    second = mutation_store.read_current(iteration.frame_id, "partial-second")
    assert (first.version, first.value) == (1, 4)
    assert (second.version, second.value) == (1, 9)
    initialized = [
        item
        for item in mutation_store.inspect_ledger().mutations
        if item.frame_id == iteration.frame_id and item.operation == "initialize"
    ]
    assert [item.mutation_ordinal for item in initialized] == [first_ordinal, first_ordinal + 1]


def test_scope_plan_must_match_pinned_definition_when_both_are_supplied(tmp_path: Path) -> None:
    adapter, contract, plan = _runtime_fixture(tmp_path / "plan-binding")
    with pytest.raises(StrictVariableRuntimeError):
        StrictWorkflowVariableRuntimeAdapter(
            Path("."),
            contract,
            adapter._store,
            pinned_definition=_definition([{"other": {"set": 1}}]),
            scope_plan=plan,
        )


def test_scoped_jq_supports_json_escaped_path_interpolation_and_ignores_text_and_comments() -> None:
    task_name = 'a"/b~c'
    loop_path = '/do/0/a"~1b~0c'
    iteration_path = f"{loop_path}/do"
    expression = (
        '${ "\\($cbvars.scopes[' + json.dumps(iteration_path) + ']["local-value"] )" == "0" and '
        '("$cbvars.workflow[\\"literal-only\\"]" | length) > 0 and '
        '$cbvars.workflow["root-value"] > 0 '
        '# $cbvars.workflow["comment-only"] }'
    )
    definition = _definition(
        [
            {
                task_name: {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "again": {
                                "metadata": {
                                    "codexbridge-loop": _marker(
                                        "while", condition=expression, max_iterations=2
                                    )
                                },
                                "do": [],
                            }
                        }
                    ],
                }
            }
        ]
    )
    contract = _contract(
        [
            _variable("items", "items", "workflow", "array", initial=[]),
            _variable("root-value", "root_value", "workflow"),
            _variable("local-value", "local_value", iteration_path),
        ]
    )

    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    rewritten = plan.loops[1].rewritten_condition

    assert rewritten is not None
    assert "local-value" in rewritten
    assert '($cbvars.workflow | has("root-value"))' in rewritten
    assert 'has("literal-only")' not in rewritten
    assert 'has("comment-only")' not in rewritten


@pytest.mark.parametrize(
    "selector",
    [
        '$cbvars.scopes["/do/1/sibling"]["local"]',
        '$cbvars.scopes["/do/0/outer/do"]["unknown"]',
        '$cbvars.scopes[.scope]["local"]',
        "$cbvars.scopes",
    ],
)
def test_scoped_jq_rejects_sibling_unknown_dynamic_and_bare_selectors(selector: str) -> None:
    outer = "/do/0/outer"
    condition = f"${{ {selector} == 0 }}"
    definition = _definition(
        [
            {
                "outer": {
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "inner": {
                                "metadata": {
                                    "codexbridge-loop": _marker(
                                        "while", condition=condition, max_iterations=2
                                    )
                                },
                                "do": [],
                            }
                        }
                    ],
                }
            },
            {
                "sibling": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [],
                }
            },
        ]
    )
    contract = _contract(
        [
            _variable("items", "items", "workflow", "array", initial=[]),
            _variable("local", "local", f"{outer}/do"),
            _variable("sibling", "sibling", "/do/1/sibling"),
        ]
    )

    with pytest.raises(StructuredLoopError):
        compile_structured_loop_plan(definition, strict_contract=contract)


def test_scoped_mutation_owner_uses_leaf_task_visibility_and_rejects_sibling_scope() -> None:
    from codex_bridge.workflows.structured_loops import validate_scoped_variable_owner

    first_loop = "/do/0/first"
    sibling_loop = "/do/1/sibling"
    definition = _definition(
        [
            {
                "first": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [{"read": {"set": "${ . }"}}],
                }
            },
            {
                "sibling": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [],
                }
            },
        ]
    )
    contract = _contract(
        [
            _variable("items", "items", "workflow", "array", initial=[]),
            _variable("first-value", "first_value", first_loop),
            _variable("sibling-value", "sibling_value", sibling_loop),
        ]
    )
    plan = compile_structured_loop_plan(definition, strict_contract=contract)

    resolved = validate_scoped_variable_owner(
        plan, f"{first_loop}/do/0/read", "task", first_loop, "first-value"
    )
    assert resolved.owner_scope == first_loop
    with pytest.raises(StructuredLoopError):
        validate_scoped_variable_owner(
            plan, f"{first_loop}/do/0/read", "task", sibling_loop, "sibling-value"
        )
    with pytest.raises(StructuredLoopError):
        validate_scoped_variable_owner(
            plan, f"{first_loop}/do/0/read", "task", first_loop, "unknown"
        )
