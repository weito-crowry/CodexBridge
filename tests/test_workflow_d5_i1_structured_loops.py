from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from typing import Any

import pytest

from codex_bridge.workflows.contracts import DRAFT_2020_12, CompiledContract, compile_contract
from codex_bridge.workflows.graph import project_workflow_graph
from codex_bridge.workflows.interpreter import OwsError, validate_official_schema, validate_workflow

_LOOP_MARKER = "codexbridge-loop"
_LOOP_CONTROL = "codexbridge-loop-control"


def _api() -> tuple[type[Exception], Callable[..., Any]]:
    try:
        module = import_module("codex_bridge.workflows.structured_loops")
    except ModuleNotFoundError:
        pytest.fail("structured loop compiler is not implemented yet", pytrace=False)
    return module.StructuredLoopError, module.compile_structured_loop_plan


def _compile(definition: object, contract: CompiledContract | None = None) -> tuple[Exception, Any]:
    error_type, compiler = _api()
    return error_type, compiler(definition, strict_contract=contract)


def _definition(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-structured-loops",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": tasks,
    }


def _contract(owners: tuple[tuple[str, str, str], ...] = ()) -> CompiledContract:
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    return compile_contract(
        {
            "contract_version": 1,
            "input_schema": object_schema,
            "output_schema": object_schema,
            "variables": [
                {
                    "declaration_id": declaration_id,
                    "name": name,
                    "owner_scope": owner_scope,
                    "value_schema": {"type": "integer"},
                    "sensitivity": "public",
                    "initial": 0,
                }
                for declaration_id, name, owner_scope in owners
            ],
        }
    )


def _marker(mode: str, **fields: object) -> dict[str, object]:
    return {"version": 1, "mode": mode, **fields}


def _control(operation: str = "break", **extra: object) -> dict[str, Any]:
    spec: dict[str, Any] = {"call": _LOOP_CONTROL, "with": {"operation": operation}}
    spec.update(extra)
    return {"stop": spec}


def _agent_task(name: str = "agent") -> dict[str, Any]:
    return {
        name: {
            "call": "codexbridge-agent",
            "with": {
                "provider": "codex",
                "target": "default",
                "session": {"mode": "new"},
                "prompt": "Summarize {{source}}",
                "bindings": {"source": {"from": "${ .source }", "format": "text"}},
                "response": {
                    "format": "json",
                    "schema": {
                        "type": "object",
                        "properties": {"result": {"type": "string"}},
                        "required": ["result"],
                        "additionalProperties": False,
                    },
                },
                "wait": False,
            },
        }
    }


def test_compiles_loop_modes_nested_pointers_scope_owners_and_phase_visibility() -> None:
    outer_pointer = "/do/0/a~1b~0c"
    retry_pointer = f"{outer_pointer}/do/0/retry~1loop"
    retry_iteration = f"{retry_pointer}/do"
    definition = _definition(
        [
            {
                "a/b~c": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [
                        {
                            "retry/loop": {
                                "metadata": {
                                    "codexbridge-loop": _marker(
                                        "repeat-until",
                                        condition=(
                                            '${ $cbvars.scopes["'
                                            + outer_pointer
                                            + '/do"]["outer_item"] > 0 }'
                                        ),
                                        max_iterations="${ .limit }",
                                        at="attempt_index",
                                    )
                                },
                                "do": [_control()],
                            }
                        }
                    ],
                }
            },
            {
                "watch": {
                    "metadata": {
                        "display_name": "繰り返し確認",
                        "codexbridge-loop": _marker(
                            "while",
                            condition='${ $cbvars.workflow["workflow_flag"] == 1 }',
                            max_iterations=10,
                        ),
                    },
                    "do": [{"tick": {"set": {"seen": True}}}],
                }
            },
        ]
    )
    contract = _contract(
        (
            ("outer", "outer", outer_pointer),
            ("outer_item", "outer_item", f"{outer_pointer}/do"),
            ("retry", "retry", retry_pointer),
            ("attempt", "attempt", retry_iteration),
            ("workflow_flag", "workflow_flag", "workflow"),
        )
    )

    _, plan = _compile(definition, contract)

    assert plan.is_d5_revision is True
    assert [(loop.node_pointer, loop.mode) for loop in plan.loops] == [
        (outer_pointer, "for"),
        (retry_pointer, "repeat-until"),
        ("/do/1/watch", "while"),
    ]
    retry = plan.loops[1]
    assert retry.enclosing_loop_pointers == (outer_pointer,)
    assert retry.iteration_scope_path == retry_iteration
    assert retry.condition == ('${ $cbvars.scopes["/do/0/a~1b~0c/do"]["outer_item"] > 0 }')
    assert retry.max_iterations == "${ .limit }"
    assert retry.at_name == "attempt_index"

    phases = {phase.phase: phase for phase in retry.phase_visibility}
    assert phases["entry"].visible_scope_paths == ("workflow", outer_pointer, f"{outer_pointer}/do")
    assert phases["condition_post"].visible_scope_paths == (
        "workflow",
        outer_pointer,
        f"{outer_pointer}/do",
        retry_pointer,
    )
    assert phases["body"].visible_scope_paths == (
        "workflow",
        outer_pointer,
        f"{outer_pointer}/do",
        retry_pointer,
        retry_iteration,
    )
    assert phases["output"].visible_scope_paths == phases["entry"].visible_scope_paths
    assert phases["export"].visible_scope_paths == phases["entry"].visible_scope_paths
    assert phases["condition_post"].at_value_phase == "completed_iteration_index"

    declarations = {item.declaration_id: item for item in plan.declarations}
    assert (retry_pointer, "condition_post") in declarations["outer"].visible_in
    assert (retry_pointer, "condition_post") in declarations["outer_item"].visible_in
    assert (retry_pointer, "condition_post") in declarations["retry"].visible_in
    assert (retry_pointer, "condition_post") not in declarations["attempt"].visible_in
    assert (retry_pointer, "body") in declarations["attempt"].visible_in

    assert len(plan.controls) == 1
    assert plan.controls[0].node_pointer == f"{retry_pointer}/do/0/stop"
    assert plan.controls[0].operation == "break"
    assert plan.controls[0].target_loop_pointer == retry_pointer
    assert plan.controls[0].enclosing_loop_pointers == (outer_pointer, retry_pointer)

    while_loop = plan.loops[2]
    assert while_loop.condition == '${ $cbvars.workflow["workflow_flag"] == 1 }'
    while_phases = {phase.phase: phase for phase in while_loop.phase_visibility}
    assert while_loop.at_name == "index"
    assert while_phases["condition_pre"].at_value_phase == "candidate_iteration_index"
    assert "/do/1/watch/do" not in while_phases["condition_pre"].visible_scope_paths
    assert "/do/1/watch/do" in while_phases["body"].visible_scope_paths
    assert [phase.phase for phase in plan.loops[0].phase_visibility] == [
        "entry",
        "body",
        "output",
        "export",
    ]


def test_nested_do_gets_its_own_static_frame_and_parent_output_scope() -> None:
    nested_path = "/do/0/loop/do/0/block/do"
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {
                        "codexbridge-loop": _marker(
                            "while", condition="${ .continue }", max_iterations=2
                        )
                    },
                    "do": [{"block": {"do": [{"set_local": {"set": {"value": 1}}}]}}],
                }
            }
        ]
    )
    contract = _contract((("local", "local", nested_path),))

    _, plan = _compile(definition, contract)

    frame = next(frame for frame in plan.scope_frames if frame.scope_path == nested_path)
    assert frame.frame_kind == "nested_do"
    assert frame.owner_node_pointer == "/do/0/loop/do/0/block"
    assert frame.parent_scope_path == "/do/0/loop/do"
    phases = [
        phase for phase in plan.phase_scopes if phase.node_pointer == frame.owner_node_pointer
    ]
    assert [(phase.phase, phase.visible_scope_paths) for phase in phases] == [
        ("entry", ("workflow", "/do/0/loop", "/do/0/loop/do")),
        ("body", ("workflow", "/do/0/loop", "/do/0/loop/do", nested_path)),
        ("output", ("workflow", "/do/0/loop", "/do/0/loop/do")),
        ("export", ("workflow", "/do/0/loop", "/do/0/loop/do")),
    ]
    assert plan.declarations[0].visible_in == (("/do/0/loop/do/0/block", "body"),)


def test_agent_under_for_is_only_marked_as_future_eligible_when_every_for_is_marked() -> None:
    outer = {
        "metadata": {"codexbridge-loop": _marker("for")},
        "for": {"in": "${ .items }"},
        "do": [
            {
                "inner": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [_agent_task()],
                }
            }
        ],
    }

    _, plan = _compile(_definition([{"outer": outer}]), _contract())

    assert len(plan.agent_calls) == 1
    assert plan.agent_calls[0].enclosing_for_pointers == ("/do/0/outer", "/do/0/outer/do/0/inner")
    assert plan.agent_calls[0].eligible_for_future is True


def test_plain_legacy_directives_and_named_jumps_are_not_loop_controls() -> None:
    definition = _definition(
        [
            {"continue_task": {"set": {"value": 1}, "then": "continue"}},
            {"jump_task": {"set": {"value": 2}, "then": "finish"}},
            {"exit_task": {"set": {"value": 3}, "then": "exit"}},
            {"finish": {"set": {"value": 4}}},
        ]
    )

    _, plan = _compile(definition, _contract())

    assert plan.is_d5_revision is False
    assert plan.loops == ()
    assert plan.controls == ()


def test_magic_keys_inside_prompt_schema_and_data_are_not_task_structure() -> None:
    marker_text = {"metadata": {"codexbridge-loop": _marker("while")}}
    definition = _definition(
        [
            {
                "literal": {
                    "set": {
                        "prompt": "codexbridge-loop-control with operation break",
                        "schema": marker_text,
                        "data": {"call": _LOOP_CONTROL, "metadata": marker_text},
                    }
                }
            }
        ]
    )

    _, plan = _compile(definition, _contract())

    assert plan.is_d5_revision is False
    assert plan.loops == ()
    assert plan.controls == ()


@pytest.mark.parametrize(
    "marker",
    [
        _marker("while", condition="${ true }", max_iterations=2, unexpected=True),
        {"version": True, "mode": "while", "condition": "${ true }", "max_iterations": 2},
        {"version": 2, "mode": "while", "condition": "${ true }", "max_iterations": 2},
        {"mode": "while", "condition": "${ true }", "max_iterations": 2},
        _marker("while", max_iterations=2),
        _marker("while", condition="${ true }", max_iterations=0),
        _marker("while", condition="${ true }", max_iterations=True),
        _marker("while", condition="${ true }", max_iterations=None),
        _marker("while", condition="${ true }", max_iterations=2, at="context"),
        _marker("while", condition="${ true }", max_iterations=2, at="input"),
        _marker("while", condition="${ true }", max_iterations=2, at="output"),
        _marker("while", condition="${ true }", max_iterations=2, at="cbvars"),
        _marker("while", condition="${ true }", max_iterations=2, at="bad-name"),
        _marker("while", condition="${ true }", max_iterations=2, at="1index"),
        _marker("while", condition="${ .ready }"),
        _marker("while", condition="${ .ready + }", max_iterations=2),
        _marker("while", condition=".ready", max_iterations=2),
    ],
)
def test_rejects_invalid_closed_marker_fields_and_values(marker: dict[str, object]) -> None:
    definition = _definition([{"loop": {"metadata": {"codexbridge-loop": marker}, "do": []}}])
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition, _contract())


@pytest.mark.parametrize("bad_limit", [0, -1, True, None, 2.5, "2", "${ .limit + }"])
def test_rejects_invalid_max_iterations_literal_or_expression(bad_limit: object) -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {
                        "codexbridge-loop": _marker(
                            "repeat-until", condition="${ .done }", max_iterations=bad_limit
                        )
                    },
                    "do": [],
                }
            }
        ]
    )
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition, _contract())


def test_condition_root_variable_uses_existing_strict_jq_declaration_checks() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {
                        "codexbridge-loop": _marker(
                            "while",
                            condition='${ $cbvars.workflow["missing"] == true }',
                            max_iterations=2,
                        )
                    },
                    "do": [],
                }
            }
        ]
    )
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition, _contract())


def test_requires_strict_contract_and_rejects_nonroot_owner_without_marker() -> None:
    marked = _definition(
        [
            {
                "loop": {
                    "metadata": {
                        "codexbridge-loop": _marker(
                            "while", condition="${ true }", max_iterations=1
                        )
                    },
                    "do": [],
                }
            }
        ]
    )
    error_type, _ = _api()
    with pytest.raises(error_type):
        _compile(marked)

    markerless = _definition([{"scope": {"do": [{"noop": {"set": {"ok": True}}}]}}])
    unknown_contract = _contract((("local", "local", "/do/0/scope/do"),))
    with pytest.raises(error_type):
        _compile(markerless, unknown_contract)


def test_rejects_unknown_owner_scope_in_marked_revision() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [],
                }
            }
        ]
    )
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition, _contract((("unknown", "unknown", "/do/8/future/do"),)))


def test_rejects_legacy_marker_without_strict_contract() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [],
                }
            }
        ]
    )
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition)


@pytest.mark.parametrize(
    "task_spec",
    [
        {"metadata": {"codexbridge-loop": _marker("for")}, "do": []},
        {"metadata": {"codexbridge-loop": _marker("for")}, "set": {"value": 1}},
        {
            "metadata": {
                "codexbridge-loop": _marker("while", condition="${ true }", max_iterations=2)
            },
            "for": {"in": "${ .items }"},
            "do": [],
        },
    ],
)
def test_rejects_marker_and_task_shape_mismatch(task_spec: dict[str, object]) -> None:
    error_type, _ = _api()
    with pytest.raises(error_type):
        _compile(_definition([{"wrong_shape": task_spec}]), _contract())


def test_rejects_control_outside_loop_and_control_targeting_innermost_unmarked_for() -> None:
    error_type, _ = _api()
    outside = _definition([_control()])
    with pytest.raises(error_type):
        _compile(outside, _contract())

    nested_unmarked = _definition(
        [
            {
                "outer": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "inner": {
                                "for": {"in": "${ .items }"},
                                "do": [_control("continue")],
                            }
                        }
                    ],
                }
            }
        ]
    )
    with pytest.raises(error_type):
        _compile(nested_unmarked, _contract())


def test_rejects_agent_under_for_when_any_enclosing_for_is_unmarked() -> None:
    definition = _definition(
        [
            {
                "outer": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "inner": {
                                "for": {"in": "${ .items }"},
                                "do": [_agent_task()],
                            }
                        }
                    ],
                }
            }
        ]
    )
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition, _contract())


@pytest.mark.parametrize(
    "extra",
    [
        {"input": {"from": "${ .value }"}},
        {"output": {"as": "${ .value }"}},
        {"export": {"as": "${ .value }"}},
        {"then": "continue"},
        {"metadata": {}},
    ],
)
def test_rejects_control_call_with_unpermitted_task_attributes(extra: dict[str, object]) -> None:
    marked_loop = {
        "metadata": {"codexbridge-loop": _marker("while", condition="${ true }", max_iterations=1)},
        "do": [_control(**extra)],
    }
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(_definition([{"loop": marked_loop}]), _contract())


@pytest.mark.parametrize(
    "arguments",
    [
        {"operation": "stop"},
        {"operation": "break", "label": "outer"},
        {},
        None,
    ],
)
def test_rejects_control_call_with_invalid_or_open_operation_shape(arguments: object) -> None:
    control = {"stop": {"call": _LOOP_CONTROL, "with": arguments}}
    loop = {
        "metadata": {"codexbridge-loop": _marker("while", condition="${ true }", max_iterations=2)},
        "do": [control],
    }
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(_definition([{"loop": loop}]), _contract())


@pytest.mark.parametrize("target", ["codex-job", "mock-job"])
def test_rejects_legacy_job_call_in_d5_revision(target: str) -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [],
                }
            },
            {"legacy": {"call": target, "with": {}}},
        ]
    )
    error_type, _ = _api()

    with pytest.raises(error_type):
        _compile(definition, _contract())


def test_official_schema_and_public_strict_validator_accept_d5_wire() -> None:
    definition = _definition(
        [
            {
                "repeat": {
                    "metadata": {
                        "display_name": "繰り返し確認",
                        "codexbridge-loop": _marker(
                            "repeat-until", condition="${ .done }", max_iterations=3
                        ),
                    },
                    "do": [_control("continue")],
                }
            }
        ]
    )

    validate_official_schema(definition)
    with pytest.raises(OwsError):
        validate_workflow(definition)
    validate_workflow(definition, strict_contract=_contract())

    graph = project_workflow_graph(definition, strict_contract=_contract())
    assert graph["nodes"][0]["definition_display_name"] == "繰り返し確認"


def test_d5_for_display_names_survive_loop_metadata_normalization() -> None:
    contract = _contract()
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {
                        "display_name": "外側の反復",
                        "codexbridge-loop": _marker("for"),
                    },
                    "for": {"in": "${ [1, 2] }", "each": "item", "at": "index"},
                    "do": [
                        {
                            "nested": {
                                "metadata": {"display_name": "内側のscope"},
                                "do": [
                                    {
                                        "record": {
                                            "metadata": {"display_name": "値を記録"},
                                            "set": {"value": "${ $item }"},
                                        }
                                    }
                                ],
                            }
                        }
                    ],
                }
            }
        ]
    )

    validate_workflow(definition, strict_contract=contract)

    invalid = _definition(
        [
            {
                "loop": {
                    "metadata": {
                        "display_name": "外側の反復",
                        "codexbridge-loop": _marker("for"),
                        "unhandled": True,
                    },
                    "for": {"in": "${ [1] }", "each": "item"},
                    "do": [{"record": {"set": {"value": "${ $item }"}}}],
                }
            }
        ]
    )
    with pytest.raises(OwsError, match="unsupported task metadata key 'unhandled'"):
        validate_workflow(invalid, strict_contract=contract)


def test_existing_validator_keeps_d1_d2_for_and_legacy_paths_unchanged() -> None:
    contract = _contract((("counter", "counter", "workflow"),))
    d1 = _definition(
        [
            {
                "update": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "assign",
                        "declaration_id": "counter",
                        "scope": "workflow",
                        "value": 2,
                    },
                }
            }
        ]
    )
    validate_workflow(d1, strict_contract=contract)

    d2 = _definition([_agent_task()])
    validate_workflow(d2, strict_contract=contract)

    marked_agent_for = _definition(
        [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [_agent_task()],
                }
            }
        ]
    )
    validate_workflow(marked_agent_for, strict_contract=contract)

    markerless_agent_for = _definition(
        [
            {
                "loop": {
                    "for": {"in": "${ .items }"},
                    "do": [_agent_task()],
                }
            }
        ]
    )
    with pytest.raises(OwsError, match="may not be nested under for"):
        validate_workflow(markerless_agent_for, strict_contract=contract)

    old_for = _definition(
        [
            {
                "iterate": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [{"set_item": {"set": {"value": "${ $item }"}}}],
                }
            }
        ]
    )
    validate_workflow(old_for, strict_contract=contract)

    old_job = _definition([{"job": {"call": "codex-job", "with": {"prompt": "Return only 1."}}}])
    validate_workflow(old_job, codex_job_live=True)
