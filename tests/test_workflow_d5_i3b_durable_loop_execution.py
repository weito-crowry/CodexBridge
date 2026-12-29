from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import yaml
from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
from codex_bridge.workflows.interpreter import Interpreter, OwsError, validate_workflow
from codex_bridge.workflows.strict_binding import (
    StrictWorkflowBindingVerifier,
)
from codex_bridge.workflows.strict_definitions import (
    StrictWorkflowDefinitionStore,
)
from codex_bridge.workflows.strict_executor import _execute_d5_isolated_ows_workflow
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotWriter
from codex_bridge.workflows.strict_reader_gate import _reserve_prepared_strict_run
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
    input_data: Any = None,
) -> tuple[Path, str, str, tuple[str, ...]]:
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
    from codex_bridge.workflows.agent_runtime import canonical_agent_target_context
    from codex_bridge.workflows.definition_contract import compile_definition_contract
    from codex_bridge.workflows.strict_variable_runtime import checkpoint_identity_from_manifest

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

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir(parents=True)
    workspace.mkdir()
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()

    source_yaml = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    saved = store.create(
        mutation_request_id=f"d5-i4b-create-{uuid4().hex}",
        source_yaml=source_yaml,
        max_live_codex_jobs=1,
        contract=raw_contract,
    )
    workflow_id = str(uuid4())
    run_id = "run-" + uuid4().hex
    normalization = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        saved.definition_id,
        saved.revision,
        {} if input_data is None else input_data,
    )
    run_directory = state_root / run_id
    run_directory.mkdir()
    binding = StrictWorkflowRunBindingInput(
        run_id=run_id,
        workflow_id=workflow_id,
        definition_id=saved.definition_id,
        definition_revision=saved.revision,
        contract_sha256=saved.contract_sha256,
        binding_digest=saved.binding_digest,
        normalized_input_sha256=normalization.normalized_input_sha256,
        created_at=_CREATED_AT,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, allowed_roots).prepare_snapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        definition_id=saved.definition_id,
        definition_revision=saved.revision,
        workspace_root=allowed_roots[0],
        normalized_input=normalization,
        created_at=_CREATED_AT,
    )
    if plan.agent_calls:
        AgentInvocationLedger.initialize_new_database(
            run_directory,
            checkpoint_identity_from_manifest(manifest),
            canonical_agent_target_context(18001, allowed_roots[0]),
        )
    reserved = _reserve_prepared_strict_run(
        state_root,
        run_id,
        client_request_id=f"d5-i3b-{uuid4().hex}",
        allowed_roots=allowed_roots,
    )
    assert reserved.verification.manifest == manifest
    assert store.get(saved.definition_id, saved.revision) == saved
    adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )
    assert adapter._scope_plan == plan
    return state_root, run_id, workflow_id, allowed_roots


def test_public_strict_validator_accepts_marked_d5_pure_workflow() -> None:
    with pytest.raises(OwsError):
        validate_workflow(_definition())

    validate_workflow(_definition(), strict_contract=_contract(variables=[]))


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

    conflicting_checkpoint = checkpoint(closed)
    conflicting_checkpoint["closed_at"] = None
    with pytest.raises(StrictVariableRuntimeError) as error:
        adapter.verify_scope_frame_checkpoint(
            "frame_close",
            outer_pointer,
            "loop",
            "output",
            (),
            conflicting_checkpoint,
        )
    assert error.value.reason_code == "strict_variable_needs_reconciliation"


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


def test_derived_d5_for_stops_after_selected_loop_iteration(tmp_path: Path) -> None:
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-derived-loop",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ [10, 20, 30] }", "each": "item"},
                    "do": [{"work": {"set": "${ $item }"}}],
                }
            }
        ],
    }
    adapter, plan = _runtime(tmp_path / "variables", definition)
    loop_spec = definition["do"][0]["loop"]
    task_spec = loop_spec["do"][0]["work"]
    overlay = {
        ("/do/0/loop", "do", (), 1): loop_spec,
        ("/do/0/loop/do/0/work", "do[0].loop.iteration[0].do", (0,), 2): task_spec,
        ("/do/0/loop/do/0/work", "do[0].loop.iteration[1].do", (1,), 3): task_spec,
    }
    events: list[tuple[str, dict[str, Any]]] = []

    result = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
        _partial_output=True,
        _derived_execution_overlay=overlay,
        _derived_execution_end=("/do/0/loop/do/0/work", "do[0].loop.iteration[1].do", (1,), 3),
        execution_checkpoint_hook=lambda phase, payload: events.append((phase, payload)) or True,
    ).run({})

    assert result == [10, 20]
    assert [
        payload["iteration_vector"]
        for phase, payload in events
        if phase == "PRE" and payload["node_pointer"] == "/do/0/loop/do/0/work"
    ] == [[0], [1]]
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

        from codex_bridge.workflows.strict_executor import _pinned_task_map
        from codex_bridge.workflows.strict_v2_observation import (
            read_strict_v2_node_observation_journal,
            strict_v2_execution_identity,
        )

        assert adapter._verified_manifest is not None
        assert adapter.pinned_definition is not None
        assert adapter._scope_plan is not None
        observation_path = state_root / run_id / "strict-v2-node-observations.sqlite"
        assert observation_path.is_file()
        observations = read_strict_v2_node_observation_journal(
            state_root / run_id,
            execution_identity=strict_v2_execution_identity(adapter._verified_manifest),
            task_map=_pinned_task_map(adapter.pinned_definition),
            loop_plan=adapter._scope_plan,
            max_tasks=adapter.max_tasks,
        )
        assert observations.summary.accepted_attempt_count == 1
        assert observations.summary.accepted_event_count > 0
        assert any(event.kind == "task_completed" for event in observations.events)
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


@pytest.mark.parametrize(
    "checkpoint",
    [
        None,
        {"condition": 1, "iteration_vector": [0, 0]},
        {"condition": True, "iteration_vector": [0]},
        {"condition": True, "iteration_vector": [0, 0, 1]},
    ],
)
def test_durable_condition_checkpoint_requires_bool_and_exact_full_vector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    checkpoint: Any,
) -> None:
    definition = _definition()
    adapter, plan = _runtime(tmp_path / "variables", definition)
    adapter.configure_d5_checkpoint_provider(
        lambda action, *_arguments: checkpoint if action == "condition" else {}
    )
    interpreter = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    )
    monkeypatch.setattr(
        interpreter,
        "_strict_phase_variables",
        lambda variables, *_arguments: variables,
    )
    loop = next(loop for loop in plan.loops if loop.mode == "while")

    with pytest.raises(OwsError):
        interpreter._evaluate_d5_condition(
            loop,
            "condition_pre",
            {},
            {loop.at_name: 0},
            (0, 0),
        )


@pytest.mark.parametrize(
    "fault_action",
    ["loop_entry", "iteration_start", "iteration_end", "loop_exit"],
)
def test_durable_loop_stops_on_missing_checkpoint_instead_of_recomputing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_action: str,
) -> None:
    definition = _definition()
    adapter, plan = _runtime(tmp_path / "variables", definition)
    loop = next(loop for loop in plan.loops if loop.mode == "for")
    loop_spec = definition["do"][0]["outer"]
    actions: list[str] = []

    def checkpoint(action: str, *arguments: Any) -> Any:
        actions.append(action)
        if action == fault_action:
            return None
        if action == "loop_entry":
            return {"collection": [1], "maximum": None}
        if action == "iteration_start":
            return {"iteration_vector": list(arguments[1]), "started": True}
        if action in {"iteration_end", "loop_exit"}:
            return {
                "result": arguments[2],
                "control": arguments[3],
                "target_loop_pointer": arguments[4],
            }
        raise AssertionError(f"unexpected D5 checkpoint action: {action}")

    adapter.configure_d5_checkpoint_provider(checkpoint)
    interpreter = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    )
    monkeypatch.setattr(interpreter, "_enter_d5_frame", lambda *_arguments: None)
    monkeypatch.setattr(interpreter, "_close_d5_frame", lambda *_arguments: None)
    monkeypatch.setattr(
        interpreter,
        "_run_scope",
        lambda *_arguments, **_kwargs: SimpleNamespace(value=4),
    )

    with pytest.raises(OwsError):
        interpreter._run_d5_loop(loop, loop_spec, {}, {}, None, "do", ())


@pytest.mark.parametrize(
    ("checkpoint_action", "wrong_field"),
    [
        ("iteration_end", "result"),
        ("iteration_end", "control"),
        ("iteration_end", "target_loop_pointer"),
        ("loop_exit", "result"),
        ("loop_exit", "control"),
        ("loop_exit", "target_loop_pointer"),
    ],
)
def test_durable_loop_checkpoint_must_match_result_and_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    checkpoint_action: str,
    wrong_field: str,
) -> None:
    definition = _definition()
    adapter, plan = _runtime(tmp_path / "variables", definition)
    loop = next(loop for loop in plan.loops if loop.mode == "for")
    loop_spec = definition["do"][0]["outer"]

    def checkpoint(action: str, *arguments: Any) -> Any:
        if action == "loop_entry":
            return {"collection": [1], "maximum": None}
        if action == "iteration_start":
            return {"iteration_vector": list(arguments[1]), "started": True}
        if action in {"iteration_end", "loop_exit"}:
            result = arguments[2]
            control = arguments[3]
            target = arguments[4]
            if action == checkpoint_action:
                if wrong_field == "result":
                    result = "different durable result"
                elif wrong_field == "control":
                    control = "break"
                else:
                    target = "/do/unplanned-loop"
            return {"result": result, "control": control, "target_loop_pointer": target}
        raise AssertionError(f"unexpected D5 checkpoint action: {action}")

    adapter.configure_d5_checkpoint_provider(checkpoint)
    interpreter = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    )
    monkeypatch.setattr(interpreter, "_enter_d5_frame", lambda *_arguments: None)
    monkeypatch.setattr(interpreter, "_close_d5_frame", lambda *_arguments: None)
    monkeypatch.setattr(
        interpreter,
        "_run_scope",
        lambda *_arguments, **_kwargs: SimpleNamespace(value=4),
    )

    with pytest.raises(OwsError):
        interpreter._run_d5_loop(loop, loop_spec, {}, {}, None, "do", ())


def test_durable_loop_exit_must_preserve_termination_and_last_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = _definition()
    adapter, plan = _runtime(tmp_path / "variables", definition)
    loop = next(loop for loop in plan.loops if loop.mode == "while")
    loop_spec = definition["do"][0]["outer"]["do"][0]["inner"]
    expected = {"iterations": 2, "termination": "condition", "last": 2}

    def checkpoint(action: str, *arguments: Any) -> Any:
        if action == "loop_entry":
            return {"collection": None, "maximum": 2}
        if action == "loop_exit":
            return {
                "result": {"iterations": 2, "termination": "limit", "last": 1},
                "control": "normal",
                "target_loop_pointer": loop.node_pointer,
            }
        raise AssertionError(f"unexpected D5 checkpoint action: {action}")

    adapter.configure_d5_checkpoint_provider(checkpoint)
    interpreter = Interpreter(
        definition,
        strict_variable_runtime=adapter,
        _structured_loop_plan=plan,
    )
    monkeypatch.setattr(interpreter, "_enter_d5_frame", lambda *_arguments: None)
    monkeypatch.setattr(interpreter, "_close_d5_frame", lambda *_arguments: None)
    monkeypatch.setattr(interpreter, "_run_d5_while", lambda *_arguments: expected)

    with pytest.raises(OwsError):
        interpreter._run_d5_loop(loop, loop_spec, {}, {}, None, "do", ())


@pytest.mark.parametrize("action", ["loop_entry", "loop_exit"])
def test_d5_checkpoint_body_rejects_wrong_outer_loop_vector_length(
    tmp_path: Path,
    action: str,
) -> None:
    from codex_bridge.workflows import strict_executor

    state_root, run_id, _workflow_id, allowed_roots = _reserved_d5_run(tmp_path)
    adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )
    assert adapter._scope_plan is not None
    loop = next(loop for loop in adapter._scope_plan.loops if loop.mode == "for")
    payload: dict[str, Any] = {
        "node_id": loop.node_pointer,
        "iteration_vector": [0],
    }
    if action == "loop_entry":
        payload.update({"input": {}, "variables": {}})
    else:
        payload.update(
            {
                "result": [],
                "control": "normal",
                "target_loop_pointer": loop.node_pointer,
            }
        )
    action_identity = strict_executor._d5_checkpoint_identity(action, payload)

    with pytest.raises(strict_executor.StrictWorkflowExecutionError) as error:
        strict_executor._d5_checkpoint_body(
            str(state_root),
            run_id,
            list(allowed_roots),
            adapter.checkpoint_identity,
            strict_executor._d5_plan_sha256(adapter),
            action,
            action_identity,
            payload,
            strict_executor.sha256_json(payload),
        )

    assert error.value.reason_code == "strict_execution_uncertain"


def _read_d5_recovery_ledger(
    database_path: Path,
    run_id: str,
) -> tuple[tuple[tuple[Any, ...], ...], tuple[tuple[Any, ...], ...]]:
    connection = sqlite3.connect(
        f"file:{database_path.as_posix()}?mode=ro",
        uri=True,
    )
    try:
        frames = tuple(
            connection.execute(
                """
                SELECT frame_id, parent_frame_id, scope_path, iteration_vector_json,
                       status, created_at, closed_at
                FROM scope_frames WHERE run_id=?
                ORDER BY scope_path, iteration_vector_json, frame_id
                """,
                (run_id,),
            ).fetchall()
        )
        mutations = tuple(
            connection.execute(
                """
                SELECT execution_key, frame_id, declaration_id, mutation_ordinal,
                       after_version, committed_at, operation
                FROM variable_mutations WHERE run_id=?
                ORDER BY frame_id, declaration_id, after_version
                """,
                (run_id,),
            ).fetchall()
        )
        return frames, mutations
    finally:
        connection.close()


def test_d5_dbos_process_kill_replays_same_run_and_run_local_ledger(
    tmp_path: Path,
) -> None:
    state_root, run_id, workflow_id, allowed_roots = _reserved_d5_run(tmp_path)
    adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )
    assert adapter._scope_plan is not None
    condition_loop = next(loop for loop in adapter._scope_plan.loops if loop.mode == "while")
    assert condition_loop.rewritten_condition is not None
    database_path = tmp_path / "dbos.sqlite"
    variables_path = state_root / run_id / "variables.sqlite"
    worker_script = Path(__file__).with_name("d5_i3c_recovery_worker.py")
    repository_root = Path(__file__).resolve().parents[1]
    child_environment = os.environ.copy()
    python_paths = [str(Path(sys.prefix) / "Lib" / "site-packages"), str(repository_root / "src")]
    inherited_python_path = child_environment.get("PYTHONPATH")
    if inherited_python_path:
        python_paths.append(inherited_python_path)
    child_environment["PYTHONPATH"] = os.pathsep.join(python_paths)
    python_executable = str(sys._base_executable)
    roots_json = json.dumps(list(allowed_roots), separators=(",", ":"))
    boundaries = ["frame_enter_initial", "condition", "scoped_mutation", "frame_close"]
    snapshots: list[
        tuple[
            str,
            dict[str, Any],
            tuple[tuple[Any, ...], ...],
            tuple[tuple[Any, ...], ...],
        ]
    ] = []
    recovery_report: dict[str, Any] | None = None
    recovered: dict[str, Any] | None = None
    for phase_index, fault in enumerate([*boundaries, "none"]):
        mode = "start" if phase_index == 0 else "recover"
        marker_path = tmp_path / f"{phase_index}-{fault}.ready.json"
        log_path = tmp_path / f"{phase_index}-{fault}-worker.log"
        arguments = [
            python_executable,
            str(worker_script),
            mode,
            fault,
            str(state_root),
            run_id,
            workflow_id,
            roots_json,
            str(database_path),
            str(marker_path),
            condition_loop.node_pointer,
            condition_loop.rewritten_condition,
            condition_loop.at_name,
        ]
        fault_reached = fault == "none"
        timed_out = False
        process: subprocess.Popen[str]
        with log_path.open("w", encoding="utf-8") as child_output:
            process = subprocess.Popen(
                arguments,
                cwd=repository_root,
                env=child_environment,
                stdout=child_output,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                if fault == "none":
                    try:
                        process.wait(timeout=240)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        process.kill()
                        process.wait(timeout=10)
                else:
                    deadline = time.monotonic() + 240
                    while (
                        not marker_path.exists()
                        and process.poll() is None
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.05)
                    fault_reached = marker_path.exists()
                    if fault_reached:
                        marker = json.loads(marker_path.read_text(encoding="utf-8"))
                        assert marker["fault"] == fault
                        assert marker["commit_boundary_reached"] is True
                        assert marker["pid"] == process.pid
                        frames_before, mutations_before = _read_d5_recovery_ledger(
                            variables_path,
                            run_id,
                        )
                        if fault in {"frame_enter_initial", "condition"}:
                            assert any(
                                row[2] == condition_loop.node_pointer and row[4] == "ACTIVE"
                                for row in frames_before
                            )
                            assert any(
                                row[2] == "loop-count" and row[6] == "initialize"
                                for row in mutations_before
                            )
                            if fault == "condition":
                                assert not any(row[6] == "increment" for row in mutations_before)
                        elif fault == "scoped_mutation":
                            assert any(row[6] == "increment" for row in mutations_before)
                        elif fault == "frame_close":
                            assert any(
                                row[2] == condition_loop.node_pointer and row[4] == "CLOSED"
                                for row in frames_before
                            )
                            assert sum(row[6] == "increment" for row in mutations_before) == 2
                        snapshots.append((fault, marker, frames_before, mutations_before))
                        process.kill()
                        process.wait(timeout=10)
                    elif process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
        output = log_path.read_text(encoding="utf-8")
        if timed_out:
            pytest.fail(f"D5 {fault} timed out; output={output[-3000:]}")
        if fault != "none":
            if not fault_reached:
                pytest.fail(
                    f"D5 {fault} fault hook was not reached; exit={process.returncode}; "
                    f"output={output[-3000:]}"
                )
            assert "D5_I3C_RESULT=" not in output
            recovery_report = {
                "fault": fault,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "killed_worker_pid": snapshots[-1][1]["pid"],
                "frames_at_boundary": len(snapshots[-1][2]),
                "mutations_at_boundary": len(snapshots[-1][3]),
            }
            print(
                "D5_I3C_BOUNDARY=" + json.dumps(recovery_report, separators=(",", ":")),
                flush=True,
            )
            continue
        assert process.returncode == 0, output[-3000:]
        result_line = next(
            (line for line in output.splitlines() if line.startswith("D5_I3C_RESULT=")),
            None,
        )
        assert result_line is not None, output[-3000:]
        recovered = json.loads(result_line.partition("=")[2])

    assert recovered is not None
    assert recovery_report is not None
    workflow_result = recovered["result"]
    assert workflow_result["status"] == "succeeded"
    assert workflow_result["workflow_id"] == workflow_id
    assert workflow_result["binding"]["run_id"] == run_id
    assert workflow_result["result"] == {
        "values": [4, 8],
        "loop": {"iterations": 2, "termination": "condition", "last": 2},
        "root": 7,
    }
    assert recovered["step_count"] >= 30

    frames_after, mutations_after = _read_d5_recovery_ledger(variables_path, run_id)
    assert len(frames_after) == 7
    assert len(mutations_after) == 4
    frame_ids = [row[0] for row in frames_after]
    assert len(frame_ids) == len(set(frame_ids))
    frame_identities = [row[1:4] for row in frames_after if row[1] is not None]
    assert len(frame_identities) == len(set(frame_identities))
    frame_map = {row[0]: row for row in frames_after}
    frame_vectors = {row[0]: tuple(json.loads(row[3])) for row in frames_after}
    for frame in frames_after:
        assert frame[5]
        assert frame[4] == ("ACTIVE" if frame[2] == "workflow" else "CLOSED")
        if frame[4] == "CLOSED":
            assert frame[6]
        if frame[1] is not None:
            assert frame[1] in frame_map
            parent_vector = frame_vectors[frame[1]]
            assert frame_vectors[frame[0]][: len(parent_vector)] == parent_vector
    for _fault, _marker, previous_frames, _previous_mutations in snapshots:
        for previous in previous_frames:
            current = frame_map[previous[0]]
            assert current[1:4] == previous[1:4]
            assert current[5] == previous[5]
            if previous[4] == "CLOSED":
                assert current == previous
            else:
                assert current[4] in {"ACTIVE", "CLOSED"}

    mutation_keys = [row[0] for row in mutations_after]
    mutation_ordinals = [(row[0], row[3]) for row in mutations_after]
    after_versions = [(row[1], row[2], row[4]) for row in mutations_after]
    assert len(mutation_keys) == len(set(mutation_keys))
    assert len(mutation_ordinals) == len(set(mutation_ordinals))
    assert len(after_versions) == len(set(after_versions))
    for _fault, _marker, _previous_frames, previous_mutations in snapshots:
        assert set(previous_mutations).issubset(set(mutations_after))

    print(
        "D5_I3C_ACCEPTED="
        + json.dumps(
            {
                "workflow_id": workflow_id,
                "run_id": run_id,
                "boundaries": [
                    {
                        "fault": fault,
                        "worker_pid": marker["pid"],
                        "frames": len(frames),
                        "mutations": len(mutations),
                    }
                    for fault, marker, frames, mutations in snapshots
                ],
                "recovery": "DBOS.launch pending workflow recovery",
                "result": "succeeded",
                "frames": len(frames_after),
                "mutations": len(mutations_after),
                "dbos_steps": recovered["step_count"],
            },
            separators=(",", ":"),
        ),
        flush=True,
    )
