from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
from codex_bridge.workflows.interpreter import OwsError, validate_workflow
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.structured_loops import (
    compile_structured_loop_plan,
    normalize_structured_loop_validation_view,
    rewrite_agent_operation_expressions,
)


def _contract_value() -> dict[str, Any]:
    return {
        "contract_version": 1,
        "input_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "additionalProperties": True,
        },
        "output_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "additionalProperties": True,
        },
        "variables": [
            {
                "declaration_id": "root-value",
                "name": "root-value",
                "owner_scope": "workflow",
                "value_schema": {"$schema": DRAFT_2020_12, "type": "integer"},
                "sensitivity": "public",
            },
            {
                "declaration_id": "local-value",
                "name": "local-value",
                "owner_scope": "/do/0/issues/do",
                "value_schema": {"$schema": DRAFT_2020_12, "type": "integer"},
                "sensitivity": "public",
            },
        ],
    }


def _contract() -> Any:
    return compile_contract(_contract_value())


def _definition() -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i4a-agent-expressions",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "issues": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ .issues }", "each": "issue", "at": "index"},
                    "do": [
                        {
                            "agent": {
                                "call": "codexbridge-agent",
                                "with": {},
                            }
                        }
                    ],
                }
            }
        ],
    }


def _agent_wire() -> dict[str, Any]:
    local_reference = '$cbvars.scopes["/do/0/issues/do"]["local-value"]'
    return {
        "operation": "invoke",
        "provider": "codex",
        "target": "default",
        "session": {"mode": "new"},
        "prompt": f"Literal ${{ {local_reference} }} {{{{issue}}}}",
        "bindings": {
            "issue": {
                "from": f"${{ {local_reference} }}",
                "format": "json",
            }
        },
        "options": {},
        "response": {
            "format": "json",
            "schema": {"const": f"${{ {local_reference} }}"},
        },
        "wait": False,
    }


def test_d5_agent_rewrite_only_touches_declared_expression_positions() -> None:
    contract = _contract()
    plan = compile_structured_loop_plan(_definition(), strict_contract=contract)
    pointer = "/do/0/issues/do/0/agent"
    wire = {
        "operation": "invoke",
        "provider": "codex",
        "target": "default",
        "session": {"mode": "continue", "thread_id": "${ .thread_id }"},
        "prompt": 'Literal ${ $cbvars.workflow["root-value"] } {{issue}}',
        "bindings": {
            "issue": {
                "from": (
                    "${ {issue: $issue.id, index: $index, "
                    'root: $cbvars.workflow["root-value"], '
                    'local: $cbvars.scopes["/do/0/issues/do"]["local-value"]} }'
                ),
                "format": "json",
            }
        },
        "options": {"model": "${ .model }"},
        "response": {
            "format": "json",
            "schema": {
                "type": "object",
                "description": '${ $cbvars.workflow["root-value"] }',
            },
        },
        "wait": "${ true }",
        "timeout_seconds": 30,
    }

    rewritten = rewrite_agent_operation_expressions(plan, contract, pointer, wire)

    assert rewritten["bindings"]["issue"]["from"] != wire["bindings"]["issue"]["from"]
    assert '"/do/0/issues/do"' in rewritten["bindings"]["issue"]["from"]
    assert rewritten["session"]["thread_id"] != wire["session"]["thread_id"]
    assert rewritten["options"]["model"] != wire["options"]["model"]
    assert rewritten["wait"] != wire["wait"]
    assert rewritten["prompt"] == wire["prompt"]
    assert rewritten["response"]["schema"] == wire["response"]["schema"]
    assert rewritten["timeout_seconds"] == 30
    assert wire["bindings"]["issue"]["from"].startswith("${")

    wait_wire = {
        "operation": "wait",
        "provider": "codex",
        "target": "default",
        "handle": "${ .handle }",
        "timeout_seconds": "${ .timeout }",
        "response": {"format": "text"},
    }
    rewritten_wait = rewrite_agent_operation_expressions(
        plan,
        contract,
        pointer,
        wait_wire,
    )
    assert rewritten_wait["handle"] != wait_wire["handle"]
    assert rewritten_wait["timeout_seconds"] != wait_wire["timeout_seconds"]


def test_d5_agent_validation_normalization_preserves_prompt_and_schema_literals() -> None:
    definition = _definition()
    wire = _agent_wire()
    definition["do"][0]["issues"]["do"][0]["agent"]["with"] = wire
    contract = _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)

    validation_view, _validation_contract = normalize_structured_loop_validation_view(
        definition,
        plan,
        contract,
    )

    normalized_wire = validation_view["do"][0]["issues"]["do"][0]["agent"]["with"]
    assert normalized_wire["prompt"] == wire["prompt"]
    assert normalized_wire["response"]["schema"] == wire["response"]["schema"]
    assert "$cbvars.scopes" not in normalized_wire["bindings"]["issue"]["from"]
    assert '$cbvars.workflow["local-value"]' in normalized_wire["bindings"]["issue"]["from"]


def test_d5_agent_validation_is_pointer_scoped_and_public_validator_stays_closed() -> None:
    from codex_bridge.workflows.interpreter import _validate_d5_agent_validation_view

    definition = _definition()
    definition["do"][0]["issues"]["do"][0]["agent"]["with"] = _agent_wire()
    contract = _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    validation_view, validation_contract = normalize_structured_loop_validation_view(
        definition,
        plan,
        contract,
    )

    with pytest.raises(OwsError, match="may not be nested under for"):
        validate_workflow(validation_view, strict_contract=validation_contract)

    _validate_d5_agent_validation_view(
        definition,
        plan,
        validation_view,
        contract,
        validation_contract,
    )

    changed_pointer = deepcopy(validation_view)
    call = changed_pointer["do"][0]["issues"]["do"][0].pop("agent")
    changed_pointer["do"][0]["issues"]["do"][0]["renamed-agent"] = call
    with pytest.raises(OwsError, match="D5 Agent validation view mismatch"):
        _validate_d5_agent_validation_view(
            definition,
            plan,
            changed_pointer,
            contract,
            validation_contract,
        )


@pytest.mark.parametrize("operation", ["break", "continue"])
def test_d5_agent_validation_allows_only_planned_loop_control_calls(operation: str) -> None:
    from codex_bridge.workflows.interpreter import _validate_d5_agent_validation_view

    definition = _definition()
    definition["do"][0]["issues"]["do"][0]["agent"]["with"] = _agent_wire()
    definition["do"][0]["issues"]["do"].append(
        {
            "control": {
                "call": "codexbridge-loop-control",
                "with": {"operation": operation},
            }
        }
    )
    contract = _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    validation_view, validation_contract = normalize_structured_loop_validation_view(
        definition,
        plan,
        contract,
    )

    _validate_d5_agent_validation_view(
        definition,
        plan,
        validation_view,
        contract,
        validation_contract,
    )

    residual_control = deepcopy(validation_view)
    residual_control["do"][0]["issues"]["do"][1]["control"] = {
        "call": "codexbridge-loop-control",
        "with": {"operation": operation},
    }
    with pytest.raises(OwsError, match="D5 Agent validation view mismatch"):
        _validate_d5_agent_validation_view(
            definition,
            plan,
            residual_control,
            contract,
            validation_contract,
        )

    unknown_call = deepcopy(validation_view)
    unknown_call["do"][0]["issues"]["do"][1]["control"] = {
        "call": "unknown-task-target",
        "with": {},
    }
    with pytest.raises(OwsError, match="D5 Agent validation view mismatch"):
        _validate_d5_agent_validation_view(
            definition,
            plan,
            unknown_call,
            contract,
            validation_contract,
        )


@pytest.mark.parametrize("agent_mode", [False, True])
def test_d5_strict_task_map_allows_only_controls_in_verified_plan(agent_mode: bool) -> None:
    from codex_bridge.workflows.strict_executor import (
        StrictWorkflowExecutionError,
        _strict_task_map,
    )

    definition = _definition()
    loop_body = definition["do"][0]["issues"]["do"]
    if agent_mode:
        loop_body[0]["agent"]["with"] = _agent_wire()
    else:
        loop_body[0] = {"collect": {"set": "${ $issue.id }"}}
    loop_body.append(
        {
            "control": {
                "call": "codexbridge-loop-control",
                "with": {"operation": "continue"},
            }
        }
    )
    contract = _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    execution_mode = "authorized_agent" if agent_mode else "isolated"

    task_map = _strict_task_map(
        definition,
        execution_mode=execution_mode,
        d5_plan=plan,
        d5_contract=contract,
    )
    control_pointer = "/do/0/issues/do/1/control"
    assert task_map[control_pointer] == (
        "control",
        "call",
        {
            "call": "codexbridge-loop-control",
            "with": {"operation": "continue"},
        },
    )

    with pytest.raises(StrictWorkflowExecutionError) as error:
        _strict_task_map(definition, execution_mode=execution_mode)
    assert error.value.reason_code == "strict_execution_target_unavailable"

    unpinned_definition = deepcopy(definition)
    unpinned_definition["do"][0]["issues"]["do"].pop()
    unpinned_plan = compile_structured_loop_plan(
        unpinned_definition,
        strict_contract=contract,
    )
    with pytest.raises(StrictWorkflowExecutionError):
        _strict_task_map(
            definition,
            execution_mode=execution_mode,
            d5_plan=unpinned_plan,
            d5_contract=contract,
        )


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("operation", "unsupported"),
        ("response.schema", {"type": "unsupported"}),
    ],
)
def test_d5_agent_validation_keeps_operation_and_schema_checks(
    field: str,
    invalid_value: Any,
) -> None:
    from codex_bridge.workflows.agent_contracts import AgentContractError

    definition = _definition()
    wire = _agent_wire()
    if field == "operation":
        wire["operation"] = invalid_value
    else:
        wire["response"]["schema"] = invalid_value
    definition["do"][0]["issues"]["do"][0]["agent"]["with"] = wire
    contract = _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)

    with pytest.raises(AgentContractError):
        normalize_structured_loop_validation_view(definition, plan, contract)


def test_d5_agent_plan_requires_every_enclosing_for_marker_and_tracks_nested_vectors() -> None:
    from codex_bridge.workflows.structured_loops import StructuredLoopError

    contract = _contract()
    definition = _definition()
    definition["do"][0]["issues"]["do"] = [
        {
            "children": {
                "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                "for": {"in": "${ $issue.children }", "each": "child", "at": "child_index"},
                "do": [
                    {
                        "agent": {
                            "call": "codexbridge-agent",
                            "with": _agent_wire(),
                        }
                    }
                ],
            }
        }
    ]
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    agent = plan.agent_calls[0]
    assert agent.eligible_for_future is True
    assert agent.enclosing_for_pointers == (
        "/do/0/issues",
        "/do/0/issues/do/0/children",
    )
    assert next(item for item in plan.task_scopes if item.node_pointer == agent.node_pointer)
    agent_scope = next(item for item in plan.task_scopes if item.node_pointer == agent.node_pointer)
    assert len(agent_scope.enclosing_loop_pointers) == 2

    definition["do"][0]["issues"]["do"][0]["children"].pop("metadata")
    with pytest.raises(StructuredLoopError, match="agent_under_unmarked_for"):
        compile_structured_loop_plan(definition, strict_contract=contract)

    outer_unmarked = deepcopy(definition)
    outer_unmarked["do"][0]["issues"]["do"][0]["children"]["metadata"] = {
        "codexbridge-loop": {"version": 1, "mode": "for"}
    }
    outer_unmarked["do"][0]["issues"].pop("metadata")
    with pytest.raises(StructuredLoopError, match="agent_under_unmarked_for"):
        compile_structured_loop_plan(outer_unmarked, strict_contract=contract)


def test_legacy_d2_agent_remains_rejected_inside_markerless_for() -> None:
    definition = _definition()
    loop = definition["do"][0]["issues"]
    loop.pop("metadata")
    loop["do"][0]["agent"]["with"] = _agent_wire()

    with pytest.raises(OwsError, match="may not be nested under for"):
        validate_workflow(definition, strict_contract=_contract())


def test_public_strict_validator_accepts_marked_d5_agent_under_for() -> None:
    definition = _definition()
    definition["do"][0]["issues"]["do"][0]["agent"]["with"] = _agent_wire()

    validate_workflow(definition, strict_contract=_contract())


def test_marked_d5_agent_uses_common_definition_store_revision_and_etag_paths(
    tmp_path: Path,
) -> None:
    store = StrictWorkflowDefinitionStore(tmp_path / "state")
    store.initialize_new_database()
    first_definition = _definition()
    first_definition["do"][0]["issues"]["do"][0]["agent"]["with"] = _agent_wire()
    first_source = yaml.safe_dump(first_definition, sort_keys=False)
    first = store.create(
        mutation_request_id="d5-i4b-agent-create-0001",
        source_yaml=first_source,
        max_live_codex_jobs=1,
        contract=_contract_value(),
    )

    second_definition = deepcopy(first_definition)
    second_definition["document"]["name"] = "d5-i4b-agent-revision-two"
    second_source = yaml.safe_dump(second_definition, sort_keys=False)
    second = store.update(
        definition_id=first.definition_id,
        expected_revision=1,
        mutation_request_id="d5-i4b-agent-update-0001",
        source_yaml=second_source,
        max_live_codex_jobs=1,
        contract=_contract_value(),
    )

    assert second.revision == 2
    assert store.get(first.definition_id, 1) == first
    assert store.get(first.definition_id, 2) == second
    assert store.revision_for_etag(first.definition_id, first.etag) == 1
    assert store.revision_for_etag(first.definition_id, second.etag) == 2
    listed = store.list().items
    assert len(listed) == 1
    assert listed[0].latest_revision == 2
    assert listed[0].etag == second.etag


def test_d5_isolated_reader_revalidates_pinned_agent_plan(tmp_path: Any) -> None:
    from codex_bridge.workflows.strict_variable_runtime import (
        StrictWorkflowVariableRuntimeAdapter,
    )
    from tests.test_workflow_d5_i3b_durable_loop_execution import _reserved_d5_run

    definition = _definition()
    definition["do"][0]["issues"]["do"][0]["agent"]["with"] = _agent_wire()
    state_root, run_id, _workflow_id, allowed_roots = _reserved_d5_run(
        tmp_path,
        definition=definition,
        contract_value=_contract_value(),
    )

    adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )

    assert adapter._scope_plan is not None
    assert [call.node_pointer for call in adapter._scope_plan.agent_calls] == [
        "/do/0/issues/do/0/agent"
    ]


def test_pure_d5_executor_still_rejects_agent_plan(tmp_path: Any) -> None:
    from codex_bridge.workflows.strict_executor import (
        StrictWorkflowExecutionError,
        _execute_verified_d5_run,
    )
    from codex_bridge.workflows.strict_variable_runtime import (
        StrictWorkflowVariableRuntimeAdapter,
    )
    from tests.test_workflow_d5_i3b_durable_loop_execution import _reserved_d5_run

    state_root, run_id, _workflow_id, allowed_roots = _reserved_d5_run(
        tmp_path,
        definition=_review_definition(),
        contract_value=_review_contract_value(),
        input_data={"tenant": "tenant-a", "issues": [{"id": "alpha"}]},
    )
    adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )

    with pytest.raises(StrictWorkflowExecutionError) as error:
        _execute_verified_d5_run(
            adapter,
            state_root=str(state_root),
            run_id=run_id,
            allowed_roots=list(allowed_roots),
        )

    assert error.value.reason_code == "strict_execution_target_unavailable"


def test_pure_d5_dbos_execution_routes_planned_continue_through_interpreter(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.strict_executor import execute_strict_ows_workflow
    from codex_bridge.workflows.strict_variable_runtime import (
        StrictWorkflowVariableRuntimeAdapter,
    )
    from codex_bridge.workflows.worker import _dbos_config
    from tests.test_workflow_d5_i3b_durable_loop_execution import (
        _raw_contract,
        _reserved_d5_run,
    )

    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-i4a-pure-durable-control",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ [2, 4] }", "each": "item", "at": "index"},
                    "do": [
                        {"double": {"set": "${ $item * 2 }"}},
                        {
                            "continue-loop": {
                                "call": "codexbridge-loop-control",
                                "with": {"operation": "continue"},
                            }
                        },
                    ],
                    "export": {"as": "${ $context + {values: $output} }"},
                }
            }
        ],
        "output": {"as": "${ $context }"},
    }
    contract_value = _raw_contract(variables=[])
    contract_value["output_schema"] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {"values": {"type": "array", "items": {"type": "integer"}}},
        "required": ["values"],
        "additionalProperties": False,
    }
    state_root, run_id, workflow_id, allowed_roots = _reserved_d5_run(
        tmp_path,
        definition=definition,
        contract_value=contract_value,
    )
    DBOS(config=_dbos_config(tmp_path / "dbos.sqlite"))
    try:
        DBOS.launch()
        with SetWorkflowID(workflow_id):
            handle = DBOS.start_workflow(
                execute_strict_ows_workflow,
                run_id,
                str(state_root),
                list(allowed_roots),
                "isolated",
            )
        result = handle.get_result()
        assert result["status"] == "succeeded"
        assert result["result"] == {"values": [4, 8]}
        assert len(DBOS.list_workflow_steps(workflow_id, load_output=False)) >= 15

        adapter = StrictWorkflowVariableRuntimeAdapter.from_d5_isolated_manifest_claim(
            state_root,
            run_id,
            allowed_roots=allowed_roots,
        )
        ledger = adapter._store.inspect_ledger()
        assert ledger.frame_count == 4
        assert ledger.mutation_count == 0
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


def _review_contract_value() -> dict[str, Any]:
    contract = _contract_value()
    contract["input_schema"] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "tenant": {"type": "string"},
            "issues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                    "additionalProperties": True,
                },
            },
        },
        "required": ["tenant", "issues"],
        "additionalProperties": True,
    }
    contract["output_schema"] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "reviews": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "issue": {"type": "string"},
                        "index": {"type": "integer"},
                        "review": {
                            "type": "object",
                            "properties": {
                                "verdict": {"type": "string"},
                                "attempt": {"type": "integer"},
                                "issue": {"type": "string"},
                            },
                            "required": ["verdict", "attempt", "issue"],
                            "additionalProperties": False,
                        },
                    },
                    "required": ["issue", "index", "review"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["reviews"],
        "additionalProperties": False,
    }
    contract["variables"] = [
        {
            "declaration_id": "root-value",
            "name": "root-value",
            "owner_scope": "workflow",
            "value_schema": {"$schema": DRAFT_2020_12, "type": "integer"},
            "sensitivity": "public",
            "initial": 7,
        },
        {
            "declaration_id": "review",
            "name": "review",
            "owner_scope": "/do/1/issues/do",
            "value_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "properties": {
                    "verdict": {"type": "string"},
                    "attempt": {"type": "integer"},
                    "issue": {"type": "string"},
                },
                "required": ["verdict", "attempt", "issue"],
                "additionalProperties": False,
            },
            "sensitivity": "public",
            "initial": {"verdict": "PENDING", "attempt": 0, "issue": ""},
        },
    ]
    return contract


def _review_definition() -> dict[str, Any]:
    definition = _definition()
    definition["document"]["name"] = "d5-i4a-agent-repeat-review"
    issue_scope = "/do/1/issues/do"
    definition["do"].insert(
        0,
        {
            "seed-root": {
                "call": "codexbridge-variable",
                "with": {
                    "operation": "assign",
                    "declaration_id": "root-value",
                    "scope": "workflow",
                    "value": 7,
                },
            }
        },
    )
    response_schema = {
        "type": "object",
        "properties": {
            "verdict": {"type": "string"},
            "attempt": {"type": "integer"},
            "issue": {"type": "string"},
        },
        "required": ["verdict", "attempt", "issue"],
        "additionalProperties": False,
    }
    definition["do"][1]["issues"]["do"] = [
        {
            "retry": {
                "metadata": {
                    "codexbridge-loop": {
                        "version": 1,
                        "mode": "repeat-until",
                        "condition": (
                            f'${{ $cbvars.scopes["{issue_scope}"]["review"]["verdict"] == "OK" }}'
                        ),
                        "max_iterations": 3,
                        "at": "attempt_index",
                    }
                },
                "do": [
                    {
                        "agent-review": {
                            "call": "codexbridge-agent",
                            "with": {
                                "operation": "invoke",
                                "provider": "codex",
                                "target": "default",
                                "session": {"mode": "new"},
                                "prompt": (
                                    "issue={{issue}};attempt={{attempt}};input={{input_source}};"
                                    "context={{context_tenant}};root={{root}};previous={{previous}}"
                                ),
                                "bindings": {
                                    "issue": {"from": "${ $issue.id }", "format": "json"},
                                    "attempt": {
                                        "from": "${ $attempt_index + 1 }",
                                        "format": "json",
                                    },
                                    "input_source": {
                                        "from": "${ $input.source }",
                                        "format": "json",
                                    },
                                    "context_tenant": {
                                        "from": "${ $context.tenant }",
                                        "format": "json",
                                    },
                                    "root": {
                                        "from": '${ $cbvars.workflow["root-value"] }',
                                        "format": "json",
                                    },
                                    "previous": {
                                        "from": (
                                            f'${{ $cbvars.scopes["{issue_scope}"]'
                                            '["review"]["verdict"] // "MISSING" }'
                                        ),
                                        "format": "json",
                                    },
                                },
                                "options": {},
                                "response": {"format": "json", "schema": response_schema},
                                "wait": True,
                            },
                        }
                    },
                    {
                        "save-review": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "assign",
                                "declaration_id": "review",
                                "scope": issue_scope,
                                "value": "${ .data }",
                            },
                        }
                    },
                ],
            }
        },
        {
            "collect-review": {
                "set": (
                    "${ {issue: $issue.id, index: $issue_index, "
                    f'review: $cbvars.scopes["{issue_scope}"]["review"]}} }}'
                )
            }
        },
        {
            "select-control": {
                "switch": [
                    {
                        "first-item": {
                            "when": "${ $issue_index == 0 }",
                            "then": "continue-outer",
                        }
                    },
                    {"default": {"then": "break-outer"}},
                ]
            }
        },
        {
            "continue-outer": {
                "call": "codexbridge-loop-control",
                "with": {"operation": "continue"},
            }
        },
        {
            "break-outer": {
                "call": "codexbridge-loop-control",
                "with": {"operation": "break"},
            }
        },
    ]
    definition["do"][1]["issues"]["for"] = {
        "in": "${ $context.issues }",
        "each": "issue",
        "at": "issue_index",
    }
    definition["do"][1]["issues"]["input"] = {
        "from": '${ {tenant: $context.tenant, source: "task-input"} }'
    }
    definition["do"].append({"collect-output": {"set": "${ {reviews: .} }"}})
    return definition


class _LoopFakeAgentProvider:
    def __init__(self, context: Any) -> None:
        self.context = context
        self.posts: list[dict[str, Any]] = []
        self._responses: dict[str, dict[str, Any]] = {}

    def capabilities(self, target: str) -> Any:
        from codex_bridge.workflows.agent_contracts import ProviderCapabilities

        assert target == "default"
        return ProviderCapabilities(
            provider="codex",
            target="default",
            operations=("invoke", "observe", "wait", "interrupt"),
            session_modes=("new", "continue"),
            endpoint=self.context.endpoint,
            workspace=self.context.workspace,
        )

    def prepare(self, request: Any, target_context: Any) -> Any:
        from codex_bridge.workflows.agent_contracts import PreparedProviderRequest

        assert target_context == self.context
        return PreparedProviderRequest(request, target_context)

    def preflight(self, _prepared: Any) -> None:
        return None

    def dispatch(self, prepared: Any, _client_request_id: str) -> Any:
        from codex_bridge.workflows.agent_contracts import DispatchReceipt

        assert prepared.prompt is not None
        fields = dict(part.split("=", 1) for part in prepared.prompt.split(";"))
        issue = json.loads(fields["issue"])
        attempt = int(fields["attempt"])
        index = len(self.posts) + 1
        handle = {"thread_id": f"thread_{index:08d}", "turn_id": f"turn_{index:08d}"}
        self.posts.append(
            {
                "issue": issue,
                "attempt": attempt,
                "input_source": json.loads(fields["input"]),
                "context_tenant": json.loads(fields["context"]),
                "root": int(fields["root"]),
                "previous": json.loads(fields["previous"]),
                "prompt": prepared.prompt,
                "handle": handle,
            }
        )
        self._responses[handle["turn_id"]] = {
            "verdict": "OK" if attempt == 2 else "NG",
            "attempt": attempt,
            "issue": issue,
        }
        return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

    def observe(self, handle: Any, target_context: Any) -> Any:
        from codex_bridge.workflows.agent_contracts import Observation

        assert target_context == self.context
        return Observation(
            "COMPLETED",
            handle=handle,
            remote_state="completed",
            final_text=json.dumps(self._responses[handle["turn_id"]]),
        )

    def interrupt(self, handle: Any, target_context: Any, _client_request_id: str) -> Any:
        from codex_bridge.workflows.agent_contracts import DispatchReceipt

        assert target_context == self.context
        return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")


def test_isolated_dbos_agent_repeat_until_runs_vectors_and_recovers_without_repost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import strict_executor
    from codex_bridge.workflows.agent_contracts import ProviderRegistry
    from codex_bridge.workflows.agent_executor import AgentInvocationExecutor
    from codex_bridge.workflows.agent_runtime import (
        canonical_agent_target_context,
        open_agent_ledger_for_manifest,
    )
    from codex_bridge.workflows.strict_executor import (
        StrictWorkflowExecutionError,
        execute_strict_ows_workflow,
    )
    from codex_bridge.workflows.strict_variable_runtime import (
        StrictWorkflowVariableRuntimeAdapter,
    )
    from codex_bridge.workflows.worker import _dbos_config
    from tests.test_workflow_d5_i3b_durable_loop_execution import _reserved_d5_run

    issue_data = {"tenant": "tenant-a", "issues": [{"id": "alpha"}, {"id": "beta"}]}
    state_root, run_id, workflow_id, allowed_roots = _reserved_d5_run(
        tmp_path,
        definition=_review_definition(),
        contract_value=_review_contract_value(),
        input_data=issue_data,
    )
    adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
        state_root,
        run_id,
        allowed_roots=allowed_roots,
    )
    assert adapter._verified_manifest is not None
    context = canonical_agent_target_context(18001, adapter._verified_manifest.workspace_root)
    provider = _LoopFakeAgentProvider(context)
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    monkeypatch.setattr(
        strict_executor,
        "build_codex_agent_runtime",
        lambda **_kwargs: (provider, registry, context),
    )
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")
    open_agent_ledger_for_manifest(
        state_root / run_id,
        adapter._verified_manifest,
        expected_port=18001,
    )

    original_executor = AgentInvocationExecutor
    crashed = False

    def fail_once_after_receipt(point: str) -> None:
        nonlocal crashed
        if point == "after_receipt_before_dispatch_checkpoint" and not crashed:
            crashed = True
            raise RuntimeError("simulated dispatch checkpoint crash")

    monkeypatch.setattr(
        strict_executor,
        "AgentInvocationExecutor",
        lambda ledger, injected_provider, **executor_options: original_executor(
            ledger,
            injected_provider,
            fault_injector=fail_once_after_receipt,
            **executor_options,
        ),
    )
    DBOS(config=_dbos_config(tmp_path / "dbos.sqlite"))
    try:
        DBOS.launch()
        with SetWorkflowID(workflow_id):
            handle = DBOS.start_workflow(
                execute_strict_ows_workflow,
                run_id,
                str(state_root),
                list(allowed_roots),
                "authorized_agent",
            )
        with pytest.raises(StrictWorkflowExecutionError) as failed:
            handle.get_result()
        assert failed.value.reason_code == "strict_execution_uncertain"
        assert crashed is True

        failed_steps = [
            step for step in DBOS.list_workflow_steps(workflow_id) if step["error"] is not None
        ]
        assert failed_steps
        assert failed_steps[-1]["function_name"].startswith("agent_i3_dispatch_")
        recovered = DBOS.rewind_workflow(
            workflow_id,
            start_step=failed_steps[-1]["function_id"],
        )
        result = recovered.get_result()
        assert result["status"] == "succeeded"
        assert result["result"] == {
            "reviews": [
                {
                    "issue": "alpha",
                    "index": 0,
                    "review": {"verdict": "OK", "attempt": 2, "issue": "alpha"},
                },
                {
                    "issue": "beta",
                    "index": 1,
                    "review": {"verdict": "OK", "attempt": 2, "issue": "beta"},
                },
            ]
        }
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)

    manifest = adapter._verified_manifest
    assert manifest is not None
    ledger = open_agent_ledger_for_manifest(
        state_root / run_id,
        manifest,
        expected_port=18001,
    )
    records = ledger.list_invocations(limit=20)
    assert [record.iteration_vector for record in records] == [
        [0, 0],
        [0, 1],
        [1, 0],
        [1, 1],
    ]
    assert len({record.invocation_id for record in records}) == 4
    assert len(provider.posts) == 4
    assert [(post["issue"], post["attempt"]) for post in provider.posts] == [
        ("alpha", 1),
        ("alpha", 2),
        ("beta", 1),
        ("beta", 2),
    ]
    assert all(
        post["input_source"] == "task-input"
        and post["context_tenant"] == "tenant-a"
        and post["root"] == 7
        for post in provider.posts
    )
    assert [post["previous"] for post in provider.posts] == [
        "PENDING",
        "NG",
        "PENDING",
        "NG",
    ]
    assert [post["previous"] for post in provider.posts] == [
        "PENDING",
        "NG",
        "PENDING",
        "NG",
    ]
