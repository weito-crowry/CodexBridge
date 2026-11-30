from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
from codex_bridge.workflows.definitions import DefinitionValidation, _utc_now
from codex_bridge.workflows.interpreter import Interpreter, validate_workflow
from codex_bridge.workflows.strict_binding import (
    StrictWorkflowBindingVerifier,
)
from codex_bridge.workflows.strict_definitions import (
    DefinitionRepositoryUnavailable,
    StrictWorkflowDefinitionStore,
    _contract_binding,
    _strict_etag,
    _strict_mutation_digest,
)
from codex_bridge.workflows.strict_executor import _execute_d5_isolated_ows_workflow
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotWriter
from codex_bridge.workflows.strict_reader_gate import _reserve_d5_isolated_prepared_strict_run
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.strict_variable_mutations import StrictWorkflowVariableMutationStore
from codex_bridge.workflows.strict_variable_runtime import (
    StrictVariableRuntimeError,
    StrictWorkflowVariableRuntimeAdapter,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
)
from codex_bridge.workflows.structured_loops import compile_structured_loop_plan

_CREATED_AT = datetime(2026, 11, 30, 3, 4, 5, 123456, tzinfo=UTC)


def _schema(value_type: str, **extra: Any) -> dict[str, Any]:
    return {
        "$schema": DRAFT_2020_12,
        "type": value_type,
        "additionalProperties": False,
        **extra,
    }


def _contract(
    variables: list[dict[str, Any]] | None = None,
    *,
    output_schema: dict[str, Any] | None = None,
) -> Any:
    return compile_contract(
        {
            "contract_version": 1,
            "input_schema": _schema("object"),
            "output_schema": output_schema or _schema("object"),
            "variables": variables or [],
        }
    )


def _raw_contract(variables: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "contract_version": 1,
        "input_schema": _schema("object"),
        "output_schema": _schema(
            "object",
            properties={
                "values": {"type": "array", "items": {"type": "integer"}},
                "loop": {
                    "type": "object",
                    "properties": {
                        "iterations": {"type": "integer"},
                        "termination": {"type": "string"},
                        "last": {"type": "integer"},
                    },
                    "required": ["iterations", "termination", "last"],
                    "additionalProperties": False,
                },
                "root": {"type": "integer"},
            },
            required=["values", "loop", "root"],
        ),
        "variables": variables
        if variables is not None
        else [
            {
                "declaration_id": "root-count",
                "name": "root-count",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
            },
            {
                "declaration_id": "loop-count",
                "name": "loop-count",
                "owner_scope": "/do/2/count-loop",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            },
        ],
    }


def _marker(mode: str, **fields: Any) -> dict[str, Any]:
    return {"version": 1, "mode": mode, **fields}


def _definition() -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i3b",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "outer": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [1] }", "each": "outer_item", "at": "outer_index"},
                    "do": [
                        {
                            "inner": {
                                "metadata": {
                                    "codexbridge-loop": _marker(
                                        "while",
                                        condition="${ $inner_index < 1 }",
                                        max_iterations=2,
                                        at="inner_index",
                                    )
                                },
                                "do": [{"pass": {"set": "${ . }"}}],
                            }
                        }
                    ],
                }
            }
        ],
    }


def _runtime(
    tmp_path: Path,
    definition: dict[str, Any],
    contract: Any | None = None,
) -> tuple[StrictWorkflowVariableRuntimeAdapter, Any]:
    contract = contract or _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    binding = StrictWorkflowRunBindingInput(
        run_id="run-0123456789abcdef0123456789abcdef",
        workflow_id="12345678-1234-4234-8234-1234567890ab",
        definition_id="abcdef01-2345-4678-89ab-cdef01234567",
        definition_revision=3,
        contract_sha256=contract.contract_sha256,
        binding_digest="a" * 64,
        normalized_input_sha256="b" * 64,
        created_at=_CREATED_AT,
    )
    tmp_path.mkdir(parents=True, exist_ok=True)
    StrictWorkflowVariableStore(tmp_path).initialize_new_database(binding)
    store = StrictWorkflowVariableMutationStore(tmp_path, binding, contract)
    adapter = StrictWorkflowVariableRuntimeAdapter(
        tmp_path,
        contract,
        store,
        pinned_definition=definition,
        scope_plan=plan,
    )
    return adapter, plan


def _reserved_d5_run(
    tmp_path: Path,
    *,
    definition: dict[str, Any] | None = None,
    contract_value: dict[str, Any] | None = None,
) -> tuple[Path, str, str, tuple[str, ...]]:
    from codex_bridge.workflows.definition_contract import compile_definition_contract
    from codex_bridge.workflows.definitions import _canonical_json, _validate_source_fields
    from codex_bridge.workflows.structured_loops import (
        compile_structured_loop_plan,
        normalize_structured_loop_validation_view,
    )

    definition = definition or {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i3b-db-os",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "seed-root": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "assign",
                        "declaration_id": "root-count",
                        "scope": "workflow",
                        "value": 7,
                    },
                    "export": {"as": "${ {root: $output.value} }"},
                }
            },
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [2, 4] }", "each": "item", "at": "index"},
                    "do": [{"double": {"set": "${ $item * 2 }"}}],
                    "export": {"as": "${ $context + {values: $output} }"},
                }
            },
            {
                "count-loop": {
                    "metadata": {
                        "codexbridge-loop": _marker(
                            "while",
                            condition='${ $cbvars.scopes["/do/2/count-loop"]["loop-count"] < 2 }',
                            max_iterations=3,
                        )
                    },
                    "do": [
                        {
                            "increment-local": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "increment",
                                    "declaration_id": "loop-count",
                                    "scope": "/do/2/count-loop",
                                    "by": 1,
                                },
                            }
                        },
                        {
                            "read-local": {
                                "set": '${ $cbvars.scopes["/do/2/count-loop"]["loop-count"] }'
                            }
                        },
                    ],
                    "export": {"as": "${ $context + {loop: $output} }"},
                }
            },
            {
                "final": {
                    "set": "${ . }",
                    "export": {"as": '${ $context + {root: $cbvars.workflow["root-count"]} }'},
                }
            },
        ],
        "output": {"as": "${ $context }"},
    }
    raw_contract = contract_value or _raw_contract()
    compiled_contract = compile_definition_contract(raw_contract)
    plan = compile_structured_loop_plan(definition, strict_contract=compiled_contract)
    assert plan.is_d5_revision
    validation_view, validation_contract = normalize_structured_loop_validation_view(
        definition,
        plan,
        compiled_contract,
    )
    validate_workflow(validation_view, strict_contract=validation_contract)

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir(parents=True)
    workspace.mkdir()
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()

    source_yaml = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    source_bytes = _validate_source_fields(source_yaml, 1)
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    canonical_sha256 = hashlib.sha256((_canonical_json(definition) + "\n").encode()).hexdigest()
    validated = DefinitionValidation(
        source_yaml=source_yaml,
        definition=definition,
        source_sha256=source_sha256,
        canonical_sha256=canonical_sha256,
        max_live_codex_jobs=1,
        contract_version=1,
        contract_sha256=compiled_contract.contract_sha256,
    )
    definition_id = str(uuid4())
    workflow_id = str(uuid4())
    run_id = "run-" + uuid4().hex
    created_at = _utc_now()
    contract_sha256, binding_digest = _contract_binding(
        definition_id,
        1,
        source_sha256,
        canonical_sha256,
        1,
        compiled_contract,
    )
    etag = _strict_etag(
        definition_id,
        1,
        source_sha256,
        canonical_sha256,
        1,
        contract_sha256,
        binding_digest,
    )
    request_digest = _strict_mutation_digest(
        operation="create",
        definition_id=None,
        expected_revision=None,
        source_yaml=source_yaml,
        max_live_codex_jobs=1,
        contract=compiled_contract,
    )
    with store._write_transaction() as connection:
        connection.execute(
            "INSERT INTO workflow_definitions VALUES (?, 1, ?, ?)",
            (definition_id, created_at, created_at),
        )
        store._insert_revision(connection, definition_id, 1, validated, created_at)
        store._insert_contract(
            connection,
            definition_id,
            1,
            compiled_contract,
            contract_sha256,
            binding_digest,
            created_at,
        )
        store._insert_mutation(
            connection,
            f"d5-i3b-{uuid4().hex}",
            "create",
            request_digest,
            definition_id,
            1,
            etag,
            created_at,
        )

    normalization = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        definition_id,
        1,
        {},
        _d5_isolated=True,
    )
    run_directory = state_root / run_id
    run_directory.mkdir()
    binding = StrictWorkflowRunBindingInput(
        run_id=run_id,
        workflow_id=workflow_id,
        definition_id=definition_id,
        definition_revision=1,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
        normalized_input_sha256=normalization.normalized_input_sha256,
        created_at=_CREATED_AT,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, allowed_roots).prepare_snapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        definition_id=definition_id,
        definition_revision=1,
        workspace_root=allowed_roots[0],
        normalized_input=normalization,
        created_at=_CREATED_AT,
        _d5_isolated=True,
    )
    _reserve_d5_isolated_prepared_strict_run(
        state_root,
        run_id,
        client_request_id=f"d5-i3b-{uuid4().hex}",
        allowed_roots=allowed_roots,
    )
    assert manifest.workflow_id == workflow_id
    with pytest.raises(DefinitionRepositoryUnavailable):
        store.get(definition_id, 1)
    with pytest.raises(StrictVariableRuntimeError):
        StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
            state_root,
            run_id,
            allowed_roots=allowed_roots,
        )
    return state_root, run_id, workflow_id, allowed_roots


def test_condition_projection_uses_full_candidate_vector_without_iteration_frame(
    tmp_path: Path,
) -> None:
    definition = _definition()
    adapter, _plan = _runtime(tmp_path / "variables", definition)
    outer = "/do/0/outer"
    inner = f"{outer}/do/0/inner"

    adapter.enter_scope_frame(outer, "loop", "entry", (), _CREATED_AT)
    adapter.enter_scope_frame(outer, "iteration", "body", (3,), _CREATED_AT)
    adapter.enter_scope_frame(inner, "loop", "entry", (3,), _CREATED_AT)

    projection = adapter.scoped_projection_for_phase("condition_pre", inner, (3, 0))

    assert set(projection["scopes"]) == {outer, f"{outer}/do", inner}
    assert f"{inner}/do" not in projection["scopes"]
    assert adapter._scope_phase(inner, "condition_pre", (3, 0))[1] == (3, 0)
    assert adapter._scope_phase(inner, "condition_pre", (3, 1))[1] == (3, 1)


def test_condition_checkpoint_identity_includes_phase_and_full_candidate_vector() -> None:
    from codex_bridge.workflows.strict_executor import _d5_checkpoint_identity

    pre_zero = {
        "phase": "condition_pre",
        "node_id": "/do/0/outer/do/0/inner",
        "iteration_vector": [3, 0],
    }
    pre_one = {**pre_zero, "iteration_vector": [3, 1]}
    post_zero = {**pre_zero, "phase": "condition_post"}

    assert _d5_checkpoint_identity("condition", pre_zero) != _d5_checkpoint_identity(
        "condition", pre_one
    )
    assert _d5_checkpoint_identity("condition", pre_zero) != _d5_checkpoint_identity(
        "condition", post_zero
    )


def test_closed_frame_enter_and_close_replay_are_readonly_and_keep_initial_once(
    tmp_path: Path,
) -> None:
    outer_pointer = "/do/0/outer"
    definition = _definition()
    contract = _contract(
        [
            {
                "declaration_id": "outer-initial",
                "name": "outer-initial",
                "owner_scope": outer_pointer,
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 1,
            }
        ]
    )
    adapter, _plan = _runtime(tmp_path / "variables", definition, contract)
    entered = adapter.enter_scope_frame(
        outer_pointer,
        "loop",
        "entry",
        (),
        _CREATED_AT,
    )
    closed_at = datetime(2026, 11, 30, 3, 5, 6, 654321, tzinfo=UTC)
    closed = adapter.close_scope_frame(
        outer_pointer,
        "loop",
        "output",
        (),
        closed_at,
    )
    replayed_close = adapter.close_scope_frame(
        outer_pointer,
        "loop",
        "output",
        (),
        closed_at,
    )

    def checkpoint(frame: Any) -> dict[str, Any]:
        return {
            "frame_id": frame.frame_id,
            "parent_frame_id": frame.parent_frame_id,
            "scope_path": frame.scope_path,
            "iteration_vector": list(frame.iteration_vector),
            "status": frame.status,
            "created_at": frame.created_at,
            "closed_at": frame.closed_at,
        }

    adapter.verify_scope_frame_checkpoint(
        "frame_enter",
        outer_pointer,
        "loop",
        "entry",
        (),
        checkpoint(entered),
    )
    adapter.verify_scope_frame_checkpoint(
        "frame_close",
        outer_pointer,
        "loop",
        "output",
        (),
        checkpoint(closed),
    )
    assert replayed_close == closed
    assert adapter._store.inspect_ledger().mutation_count == 1


def test_committed_root_and_local_mutations_replay_without_duplicate_keys(
    tmp_path: Path,
) -> None:
    loop_pointer = "/do/1/loop"
    iteration_path = f"{loop_pointer}/do"
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i3b-mutation-replay",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "root-write": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "assign",
                        "declaration_id": "root-value",
                        "scope": "workflow",
                        "value": 5,
                    },
                }
            },
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [1] }", "each": "item"},
                    "do": [
                        {
                            "local-write": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "assign",
                                    "declaration_id": "local-value",
                                    "scope": iteration_path,
                                    "value": 9,
                                },
                            }
                        }
                    ],
                }
            },
        ],
    }
    contract = _contract(
        [
            {
                "declaration_id": "root-value",
                "name": "root-value",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
            },
            {
                "declaration_id": "local-value",
                "name": "local-value",
                "owner_scope": iteration_path,
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            },
        ]
    )
    adapter, _plan = _runtime(tmp_path / "variables", definition, contract)
    root_prepared = adapter.prepare_scoped_mutation(
        {
            "operation": "assign",
            "declaration_id": "root-value",
            "scope": "workflow",
            "value": 5,
        },
        node_id="/do/0/root-write",
        phase="operation",
        iteration_vector=(),
    )
    assert root_prepared.owner_scope == "workflow"
    root_result = adapter.apply_prepared(root_prepared)
    assert adapter.apply_prepared(root_prepared) == root_result

    adapter.enter_scope_frame(loop_pointer, "loop", "entry", (), _CREATED_AT)
    adapter.enter_scope_frame(loop_pointer, "iteration", "body", (0,), _CREATED_AT)
    local_prepared = adapter.prepare_scoped_mutation(
        {
            "operation": "assign",
            "declaration_id": "local-value",
            "scope": iteration_path,
            "value": 9,
        },
        node_id=f"{iteration_path}/0/local-write",
        phase="operation",
        iteration_vector=(0,),
    )
    assert local_prepared.owner_scope == iteration_path
    local_result = adapter.apply_scoped_prepared(local_prepared)
    assert adapter.apply_scoped_prepared(local_prepared) == local_result
    adapter.close_scope_frame(
        loop_pointer,
        "iteration",
        "body",
        (0,),
        datetime(2026, 11, 30, 3, 6, 7, 765432, tzinfo=UTC),
    )
    adapter.close_scope_frame(
        loop_pointer,
        "loop",
        "output",
        (),
        datetime(2026, 11, 30, 3, 6, 8, 765432, tzinfo=UTC),
    )

    assert adapter.verify_scoped_historical_prepared_readonly(local_prepared) == local_result
    assert adapter.verify_historical_prepared_readonly(root_prepared) == root_result
    ledger = adapter._store.inspect_ledger()
    assert ledger.mutation_count == 3  # local initial plus one root and one local write
    assert len({item.execution_key for item in ledger.mutations}) == ledger.mutation_count


def test_d5_for_runs_through_interpreter_and_persists_scope_frame_lifecycle(
    tmp_path: Path,
) -> None:
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i3b-for",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [2, 4] }", "each": "item", "at": "index"},
                    "do": [{"double": {"set": "${ $item * 2 }"}}],
                }
            }
        ],
    }
    adapter, plan = _runtime(tmp_path / "variables", definition)

    result = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    ).run({})

    assert result == [4, 8]
    assert adapter._store.inspect_ledger().frame_count == 4


def test_d5_interpreter_reads_and_mutates_iteration_owned_variable(
    tmp_path: Path,
) -> None:
    loop_scope = "/do/0/loop/do"
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i3b-scoped-variable",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [1, 2] }", "each": "item", "at": "index"},
                    "do": [
                        {
                            "increment": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "increment",
                                    "declaration_id": "iteration-count",
                                    "scope": loop_scope,
                                    "by": 1,
                                },
                            }
                        },
                        {
                            "read": {
                                "set": '${ $cbvars.scopes["/do/0/loop/do"]["iteration-count"] }'
                            }
                        },
                    ],
                }
            }
        ],
    }
    contract = _contract(
        [
            {
                "declaration_id": "iteration-count",
                "name": "count",
                "owner_scope": loop_scope,
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            }
        ]
    )
    adapter, plan = _runtime(tmp_path / "variables", definition, contract)

    result = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    ).run({})

    assert result == [1, 1]
    assert adapter._store.inspect_ledger().mutation_count == 4


@pytest.mark.parametrize("operation", ["break", "continue"])
def test_nested_control_closes_d5_frames_and_skips_nested_do_outputs(
    tmp_path: Path,
    operation: str,
) -> None:
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": f"d5-i3b-nested-{operation}",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "outer": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [1] }", "each": "outer_item"},
                    "do": [
                        {
                            "inner": {
                                "metadata": {"codexbridge-loop": _marker("for")},
                                "for": {"in": "${ [10, 20] }", "each": "inner_item"},
                                "do": [
                                    {
                                        "block": {
                                            "do": [
                                                {"before-control": {"set": "${ 7 }"}},
                                                {
                                                    "control": {
                                                        "call": "codexbridge-loop-control",
                                                        "with": {"operation": operation},
                                                    }
                                                },
                                            ],
                                            "output": {
                                                "as": '${ error("skipped nested output ran") }'
                                            },
                                            "export": {
                                                "as": '${ error("skipped nested export ran") }'
                                            },
                                        }
                                    },
                                    {
                                        "skipped-inner-task": {
                                            "set": '${ error("skipped inner task ran") }'
                                        }
                                    },
                                ],
                            }
                        },
                        {"after-inner": {"set": "${ $outer_item }"}},
                    ],
                }
            }
        ],
    }
    adapter, plan = _runtime(tmp_path / "variables", definition)

    result = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    ).run({})

    assert result == [1]
    expected_frames = 6 if operation == "break" else 8
    assert adapter._store.inspect_ledger().frame_count == expected_frames
    connection = sqlite3.connect(
        f"file:{tmp_path / 'variables' / 'variables.sqlite'}?mode=ro",
        uri=True,
    )
    try:
        statuses = connection.execute("SELECT scope_path, status FROM scope_frames").fetchall()
    finally:
        connection.close()
    assert len(statuses) == expected_frames
    assert all(
        status == ("ACTIVE" if scope_path == "workflow" else "CLOSED")
        for scope_path, status in statuses
    )


def test_reserved_d5_loop_with_root_and_local_mutations_runs_in_common_interpreter(
    tmp_path: Path,
) -> None:
    state_root, run_id, _workflow_id, allowed_roots = _reserved_d5_run(tmp_path)
    adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )
    assert adapter.pinned_definition is not None
    assert adapter._scope_plan is not None

    result = Interpreter(
        adapter.pinned_definition,
        max_tasks=adapter.max_tasks,
        max_live_codex_jobs=adapter.max_live_codex_jobs,
        strict_variable_runtime=adapter,
        _structured_loop_plan=adapter._scope_plan,
    ).run(adapter.normalized_input())

    assert result == {
        "values": [4, 8],
        "loop": {"iterations": 2, "termination": "condition", "last": 2},
        "root": 7,
    }
    ledger = adapter._store.inspect_ledger()
    assert ledger.frame_count == 7
    assert ledger.mutation_count == 4


def test_pure_d5_run_uses_real_dbos_sqlite_checkpoints_and_can_be_retrieved(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.worker import _dbos_config

    state_root, run_id, workflow_id, allowed_roots = _reserved_d5_run(tmp_path)
    database_path = tmp_path / "dbos.sqlite"
    DBOS(config=_dbos_config(database_path))
    try:
        DBOS.launch()
        with SetWorkflowID(workflow_id):
            handle = DBOS.start_workflow(
                _execute_d5_isolated_ows_workflow,
                run_id,
                str(state_root),
                list(allowed_roots),
            )
        assert handle.workflow_id == workflow_id
        result = handle.get_result()
        assert result["status"] == "succeeded"
        assert result["result"] == {
            "values": [4, 8],
            "loop": {"iterations": 2, "termination": "condition", "last": 2},
            "root": 7,
        }
        assert result["binding"]["run_id"] == run_id
        assert len(DBOS.list_workflow_steps(workflow_id, load_output=False)) >= 30

        adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
            state_root,
            run_id,
            allowed_roots=allowed_roots,
        )
        ledger = adapter._store.inspect_ledger()
        assert ledger.frame_count == 7
        assert ledger.mutation_count == 4
        execution_keys = [item.execution_key for item in ledger.mutations]
        assert len(execution_keys) == len(set(execution_keys))
        assert database_path.is_file()
        assert DBOS.retrieve_workflow(workflow_id).get_result() == result
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)
