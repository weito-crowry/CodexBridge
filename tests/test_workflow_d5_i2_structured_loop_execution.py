from __future__ import annotations

from importlib import import_module
from typing import Any

import pytest

from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
from codex_bridge.workflows.interpreter import Interpreter, OwsError, validate_workflow
from codex_bridge.workflows.structured_loops import compile_structured_loop_plan

_LOOP_MARKER = "codexbridge-loop"
_LOOP_CONTROL = "codexbridge-loop-control"


def _definition(tasks: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "d5-structured-loop-execution",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": tasks,
        **extra,
    }


def _contract(*owners: tuple[str, str, str]) -> Any:
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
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


def _marker(mode: str, **fields: Any) -> dict[str, Any]:
    return {"version": 1, "mode": mode, **fields}


def _loop(mode: str, body: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    return {
        "metadata": {_LOOP_MARKER: _marker(mode, **fields)},
        "do": body,
    }


def _control(operation: str, *, name: str = "control") -> dict[str, Any]:
    return {
        name: {
            "call": _LOOP_CONTROL,
            "with": {"operation": operation},
        }
    }


def _run(
    definition: dict[str, Any],
    input_data: Any,
    *,
    max_tasks: int = 10_000,
    strict_contract: Any | None = None,
) -> Any:
    runner = getattr(
        import_module("codex_bridge.workflows.interpreter"),
        "_execute_structured_loop_plan_for_tests",
        None,
    )
    assert callable(runner), "the internal D5-I2 execution path is not implemented"
    return runner(
        definition,
        input_data,
        strict_contract=strict_contract or _contract(),
        max_tasks=max_tasks,
    )


def _run_with_d6_observer(
    definition: dict[str, Any],
    input_data: Any,
    *,
    step_runner: Any | None = None,
    events_out: list[Any] | None = None,
) -> tuple[Any, list[Any]]:
    contract = _contract()
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    events = events_out if events_out is not None else []
    result = Interpreter(
        definition,
        _structured_loop_plan=plan,
        _strict_contract_override=contract,
        _d6_observation_enabled=True,
        observer=events.append,
        step_runner=step_runner,
    ).run(input_data)
    return result, events


@pytest.mark.parametrize(
    ("input_data", "body", "expected"),
    [
        (
            {"again": False},
            [{"body": {"set": {"again": False}}}],
            {"iterations": 0, "termination": "condition", "last": None},
        ),
        (
            {"again": True},
            [{"body": {"set": {"again": False}}}],
            {"iterations": 1, "termination": "condition", "last": {"again": False}},
        ),
        (
            {"again": True},
            [{"body": {"set": "${ {again: ($index < 1), n: $index} }"}}],
            {
                "iterations": 2,
                "termination": "condition",
                "last": {"again": False, "n": 1},
            },
        ),
    ],
)
def test_while_zero_one_and_many_iterations(
    input_data: Any, body: list[dict[str, Any]], expected: dict[str, Any]
) -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    body,
                    condition="${ .again }",
                    max_iterations=5,
                )
            }
        ]
    )

    assert _run(definition, input_data) == expected


@pytest.mark.parametrize(
    ("stop_at", "expected_iterations", "expected_termination"),
    [(0, 1, "condition"), (2, 3, "condition")],
)
def test_repeat_until_runs_once_and_until_condition(
    stop_at: int, expected_iterations: int, expected_termination: str
) -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "repeat-until",
                    [{"body": {"set": "${ {done: ($index == $input.stop_at), n: $index} }"}}],
                    condition="${ .done }",
                    max_iterations=4,
                )
            }
        ]
    )

    assert _run(definition, {"stop_at": stop_at}) == {
        "iterations": expected_iterations,
        "termination": expected_termination,
        "last": {"done": True, "n": stop_at},
    }


def test_repeat_until_limit_and_condition_wins_on_final_iteration() -> None:
    limit_definition = _definition(
        [
            {
                "loop": _loop(
                    "repeat-until",
                    [{"body": {"set": {"done": False}}}],
                    condition="${ .done }",
                    max_iterations=2,
                )
            }
        ]
    )
    condition_definition = _definition(
        [
            {
                "loop": _loop(
                    "repeat-until",
                    [{"body": {"set": {"done": True}}}],
                    condition="${ .done }",
                    max_iterations=1,
                )
            }
        ]
    )

    assert _run(limit_definition, {}) == {
        "iterations": 2,
        "termination": "limit",
        "last": {"done": False},
    }
    assert _run(condition_definition, {}) == {
        "iterations": 1,
        "termination": "condition",
        "last": {"done": True},
    }


def test_while_condition_wins_over_limit_when_final_precondition_is_false() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"again": False}}}],
                    condition="${ .again }",
                    max_iterations=1,
                )
            }
        ]
    )

    assert _run(definition, {"again": True}) == {
        "iterations": 1,
        "termination": "condition",
        "last": {"again": False},
    }


def test_d6_observer_records_structured_while_break_and_verified_iteration_control() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"block": {"do": [_control("break", name="stop")]}}],
                    condition="${ true }",
                    max_iterations=2,
                )
            }
        ]
    )

    _result, events = _run_with_d6_observer(definition, {})

    loop_pointer = "/do/0/loop"
    started = next(event for event in events if event.event_type == "iteration_started")
    controlled = next(event for event in events if event.event_type == "iteration_controlled")
    terminated = next(event for event in events if event.event_type == "loop_terminated")
    control_task = next(event for event in events if event.event_type == "task_controlled")
    assert (started.node_id, started.iteration_vector, started.task_ordinal, started.loop_mode) == (
        loop_pointer,
        (0,),
        1,
        "while",
    )
    assert (controlled.node_id, controlled.iteration_vector) == (loop_pointer, (0,))
    assert (
        controlled.control_kind,
        controlled.target_loop_pointer,
        controlled.propagated,
    ) == ("break", loop_pointer, False)
    assert (terminated.iteration_vector, terminated.task_ordinal) == ((), 1)
    assert (
        terminated.loop_mode,
        terminated.termination,
        terminated.control_kind,
        terminated.target_loop_pointer,
    ) == ("while", "break", "break", loop_pointer)
    assert (control_task.node_id, control_task.control_kind, control_task.propagated) == (
        f"{loop_pointer}/do/0/block/do/0/stop",
        "break",
        False,
    )
    propagated_task = next(
        event
        for event in events
        if event.event_type == "task_controlled" and event.propagated is True
    )
    assert (
        propagated_task.node_id,
        propagated_task.control_kind,
        propagated_task.target_loop_pointer,
    ) == (f"{loop_pointer}/do/0/block", "break", loop_pointer)
    assert not any(event.event_type == "task_failed" for event in events)


def test_d6_observer_records_zero_iteration_structured_loop_termination() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"unused": True}}}],
                    condition="${ false }",
                    max_iterations=2,
                )
            }
        ]
    )

    _result, events = _run_with_d6_observer(definition, {})

    assert not any(event.event_type.startswith("iteration_") for event in events)
    terminated = next(event for event in events if event.event_type == "loop_terminated")
    assert (terminated.node_id, terminated.iteration_vector, terminated.task_ordinal) == (
        "/do/0/loop",
        (),
        1,
    )
    assert (terminated.loop_mode, terminated.termination) == ("while", "condition")


def test_d6_observer_records_structured_for_and_repeat_until_boundaries() -> None:
    for_definition = _definition(
        [
            {
                "loop": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }", "each": "item"},
                    "do": [{"copy": {"set": "${ $item }"}}],
                }
            }
        ]
    )
    _for_result, for_events = _run_with_d6_observer(for_definition, {"items": ["a", "b"]})
    for_loop_events = [event for event in for_events if event.node_id == "/do/0/loop"]
    assert [
        event.iteration_vector
        for event in for_loop_events
        if event.event_type == "iteration_started"
    ] == [
        (0,),
        (1,),
    ]
    assert [
        event.iteration_vector
        for event in for_loop_events
        if event.event_type == "iteration_completed"
    ] == [
        (0,),
        (1,),
    ]
    for_termination = next(
        event for event in for_loop_events if event.event_type == "loop_terminated"
    )
    assert (for_termination.loop_mode, for_termination.termination) == ("for", "exhausted")

    repeat_definition = _definition(
        [
            {
                "loop": _loop(
                    "repeat-until",
                    [{"body": {"set": {"done": True}}}],
                    condition="${ .done }",
                    max_iterations=1,
                )
            }
        ]
    )
    _repeat_result, repeat_events = _run_with_d6_observer(repeat_definition, {})
    repeat_loop_events = [event for event in repeat_events if event.node_id == "/do/0/loop"]
    assert [
        event.iteration_vector
        for event in repeat_loop_events
        if event.event_type == "iteration_started"
    ] == [
        (0,),
    ]
    assert [
        event.iteration_vector
        for event in repeat_loop_events
        if event.event_type == "iteration_completed"
    ] == [
        (0,),
    ]
    repeat_termination = next(
        event for event in repeat_loop_events if event.event_type == "loop_terminated"
    )
    assert (repeat_termination.loop_mode, repeat_termination.termination) == (
        "repeat-until",
        "condition",
    )


def test_d6_observer_does_not_complete_failed_structured_iteration() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"fail": {"set": {"ok": True}}}],
                    condition="${ true }",
                    max_iterations=1,
                )
            }
        ]
    )

    def fail_operation(*_arguments: Any) -> Any:
        raise RuntimeError("PRIVATE-LOOP-FAILURE")

    events: list[Any] = []
    with pytest.raises(RuntimeError, match="PRIVATE-LOOP-FAILURE"):
        _run_with_d6_observer(definition, {}, step_runner=fail_operation, events_out=events)

    loop_events = [event for event in events if event.node_id == "/do/0/loop"]
    assert any(event.event_type == "iteration_started" for event in loop_events)
    assert not any(event.event_type == "iteration_completed" for event in loop_events)
    assert any(
        event.event_type == "task_failed" and event.failure_phase == "operation"
        for event in loop_events
    )


def test_while_limit_applies_when_final_precondition_is_still_true() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"again": True}}}],
                    condition="${ .again }",
                    max_iterations=1,
                )
            }
        ]
    )

    assert _run(definition, {"again": True}) == {
        "iterations": 1,
        "termination": "limit",
        "last": {"again": True},
    }


@pytest.mark.parametrize("operation", ["break", "continue"])
def test_for_control_keeps_executed_value_in_output_array(operation: str) -> None:
    control = _control(operation, name="stop")
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }", "each": "value", "at": "position"},
                    "do": [
                        {"copy": {"set": "${ {value: $value, position: $position} }"}},
                        control,
                    ],
                }
            }
        ]
    )

    result = _run(definition, {"items": ["a", "b", "c"]})
    assert result[0] == {"value": "a", "position": 0}
    if operation == "break":
        assert result == [{"value": "a", "position": 0}]
    else:
        assert result == [
            {"value": "a", "position": 0},
            {"value": "b", "position": 1},
            {"value": "c", "position": 2},
        ]


def test_while_continue_evaluates_next_precondition_with_completed_value() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [
                        {"body": {"set": "${ {again: ($index < 1), n: $index} }"}},
                        _control("continue"),
                    ],
                    condition="${ .again }",
                    max_iterations=4,
                )
            }
        ]
    )

    assert _run(definition, {"again": True}) == {
        "iterations": 2,
        "termination": "condition",
        "last": {"again": False, "n": 1},
    }


def test_repeat_until_continue_evaluates_postcondition() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "repeat-until",
                    [
                        {"body": {"set": "${ {done: ($index == 1), n: $index} }"}},
                        _control("continue"),
                    ],
                    condition="${ .done }",
                    max_iterations=3,
                )
            }
        ]
    )

    assert _run(definition, {}) == {
        "iterations": 2,
        "termination": "condition",
        "last": {"done": True, "n": 1},
    }


@pytest.mark.parametrize("mode", ["for", "while", "repeat-until"])
def test_break_skips_loop_condition_and_wins_termination(mode: str) -> None:
    body = [{"body": {"set": {"done": False}}}, _control("break")]
    if mode == "for":
        loop = {
            "metadata": {_LOOP_MARKER: _marker("for")},
            "for": {"in": "${ .items }"},
            "do": body,
        }
        input_data: Any = {"items": [1, 2]}
    else:
        loop = _loop(
            mode,
            body,
            condition="${ .done }",
            max_iterations=2,
        )
        input_data = {"done": True} if mode == "while" else {}
    definition = _definition([{"loop": loop}])

    result = _run(definition, input_data)
    if mode == "for":
        assert result == [{"done": False}]
    else:
        assert result == {
            "iterations": 1,
            "termination": "break",
            "last": {"done": False},
        }


def test_nested_do_propagates_control_without_running_skipped_transforms() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "block": {
                                "do": [{"before": {"set": {"value": 7}}}, _control("break")],
                                "output": {"as": '${ error("block output ran") }'},
                                "export": {"as": '${ error("block export ran") }'},
                            }
                        },
                        {
                            "after": {
                                "set": {"unreachable": True},
                                "output": {"as": '${ error("skipped output ran") }'},
                            }
                        },
                    ],
                }
            }
        ]
    )

    assert _run(definition, {"items": [1, 2]}) == [{"value": 7}]


def test_inner_break_is_consumed_by_inner_loop_and_outer_body_continues() -> None:
    definition = _definition(
        [
            {
                "outer": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }", "each": "outer_item", "at": "outer_i"},
                    "do": [
                        {
                            "inner": _loop(
                                "repeat-until",
                                [{"inner_value": {"set": "${ $outer_item }"}}, _control("break")],
                                condition="${ false }",
                                max_iterations=2,
                            )
                        },
                        {"keep-going": {"set": "${ {item: $outer_item, index: $outer_i} }"}},
                    ],
                }
            }
        ]
    )

    assert _run(definition, {"items": ["a", "b"]}) == [
        {"item": "a", "index": 0},
        {"item": "b", "index": 1},
    ]


def test_for_collection_and_item_output_are_preserved_and_nested_index_is_restored() -> None:
    definition = _definition(
        [
            {
                "outer": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }", "each": "outer_item", "at": "index"},
                    "do": [
                        {
                            "inner": {
                                "for": {"in": "${ [10, 20] }", "each": "inner_item", "at": "index"},
                                "do": [
                                    {"copy": {"set": "${ {item: $inner_item, index: $index} }"}}
                                ],
                                "export": {"as": "${ {inner: .} }"},
                            }
                        },
                        {
                            "outer-value": {
                                "set": (
                                    "${ {item: $outer_item, index: $index, inner: $context.inner} }"
                                )
                            }
                        },
                    ],
                }
            }
        ]
    )

    assert _run(definition, {"items": ["a", "b"]}) == [
        {"item": "a", "index": 0, "inner": [{"item": 10, "index": 0}, {"item": 20, "index": 1}]},
        {"item": "b", "index": 1, "inner": [{"item": 10, "index": 0}, {"item": 20, "index": 1}]},
    ]


def test_for_collection_is_evaluated_once_at_loop_entry() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ $context.items }", "each": "item"},
                    "do": [
                        {
                            "body": {
                                "set": "${ $item }",
                                "export": {"as": "${ {items: []} }"},
                            }
                        }
                    ],
                }
            }
        ]
    )

    assert _run(definition, {"items": [1, 2, 3]}) == [1, 2, 3]


def test_max_iterations_is_pinned_once_at_loop_entry() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [
                        {
                            "body": {
                                "set": "${ {again: true, index: $index} }",
                                "export": {"as": "${ {limit: 0} }"},
                            }
                        }
                    ],
                    condition="${ .again }",
                    max_iterations="${ $context.limit }",
                )
            }
        ]
    )

    assert _run(definition, {"again": True, "limit": 2}) == {
        "iterations": 2,
        "termination": "limit",
        "last": {"again": True, "index": 1},
    }


def test_condition_uses_original_input_last_dot_current_context_and_at() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [
                        {
                            "body": {
                                "set": "${ {ready: false, source: .seed, original: $input.seed, "
                                "token: $context.token, at: $index} }",
                                "export": {"as": '${ {seed: $context.seed, token: "updated"} }'},
                            }
                        }
                    ],
                    condition=(
                        "${ if $index == 0 then (.ready and $input.seed == 7 and "
                        "$context.seed == 7) else if $index == 1 then "
                        '(.ready == false and $context.token == "updated" and '
                        "$input.seed == 7 and .original == 7) else false end end }"
                    ),
                    max_iterations="${ $input.limit }",
                )
            }
        ]
    )

    assert _run(definition, {"seed": 7, "ready": True, "limit": 3}) == {
        "iterations": 2,
        "termination": "condition",
        "last": {"ready": False, "source": 7, "original": 7, "token": "updated", "at": 1},
    }


def test_loop_output_export_and_then_run_once_after_normal_termination() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    **_loop(
                        "repeat-until",
                        [{"body": {"set": {"done": True}}}],
                        condition="${ .done }",
                        max_iterations=2,
                    ),
                    "output": {"as": "${ {result: .termination, loops: .iterations} }"},
                    "export": {"as": "${ {exported: .result, count: .loops} }"},
                    "then": "finish",
                }
            },
            {"skipped": {"set": {"bad": True}}},
            {
                "finish": {
                    "set": "${ {result: ., context: $context} }",
                    "then": "exit",
                }
            },
        ]
    )

    assert _run(definition, {}) == {
        "result": {"result": "condition", "loops": 1},
        "context": {"exported": "condition", "count": 1},
    }


@pytest.mark.parametrize(
    "condition", ["${ 1 }", '${ "true" }', "${ null }", "${ empty }", "${ true, false }"]
)
def test_condition_requires_exactly_one_boolean(condition: str) -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"ok": True}}}],
                    condition=condition,
                    max_iterations=2,
                )
            }
        ]
    )

    with pytest.raises(OwsError, match="structured loop condition"):
        _run(definition, {})


@pytest.mark.parametrize(
    "limit_expression",
    ["${ true }", "${ null }", "${ 1.5 }", "${ 0 }", "${ -1 }", "${ empty }", "${ 1, 2 }"],
)
def test_expression_max_iterations_requires_one_positive_integer(limit_expression: str) -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"ok": True}}}],
                    condition="${ false }",
                    max_iterations=limit_expression,
                )
            }
        ]
    )

    with pytest.raises(OwsError, match="max_iterations"):
        _run(definition, {})


def test_for_user_json_magic_key_does_not_become_loop_control() -> None:
    definition = _definition(
        [
            {
                "outer": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [
                        {
                            "data": {
                                "set": '${ {__ows_control__: "break", value: 1, input: $input} }'
                            }
                        }
                    ],
                }
            }
        ]
    )

    assert _run(definition, {"items": ["a", "b"]}) == [
        {"__ows_control__": "break", "value": 1, "input": {"items": ["a", "b"]}},
        {"__ows_control__": "break", "value": 1, "input": {"items": ["a", "b"]}},
    ]


def test_jq_string_literal_named_cbvars_is_not_a_variable_projection() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": '${ "$cbvars" }'}}],
                    condition="${ true }",
                    max_iterations=1,
                )
            }
        ]
    )

    assert _run(definition, {}) == {
        "iterations": 1,
        "termination": "limit",
        "last": "$cbvars",
    }


def test_existing_task_count_guard_applies_to_structured_loops() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "metadata": {_LOOP_MARKER: _marker("for")},
                    "for": {"in": "${ .items }"},
                    "do": [{"body": {"set": "${ . }"}}],
                }
            }
        ]
    )

    with pytest.raises(OwsError, match="maximum task execution count 2 exceeded"):
        _run(definition, {"items": [1, 2]}, max_tasks=2)


@pytest.mark.parametrize(
    "tasks",
    [
        [{"loop": _loop("while", [], condition="${ false }", max_iterations=1)}],
        [
            {
                "loop": _loop(
                    "while",
                    [{"same": {"set": 1}}, {"same": {"set": 2}}],
                    condition="${ false }",
                    max_iterations=1,
                )
            }
        ],
        [
            {
                "loop": {
                    **_loop(
                        "while",
                        [{"body": {"set": {"ok": True}}}],
                        condition="${ false }",
                        max_iterations=1,
                    ),
                    "if": "${ true }",
                }
            }
        ],
        [
            {
                "loop": {
                    **_loop(
                        "while",
                        [{"body": {"set": {"ok": True}}}],
                        condition="${ false }",
                        max_iterations=1,
                    ),
                    "metadata": {
                        _LOOP_MARKER: _marker("while", condition="${ false }", max_iterations=1),
                        "extra": True,
                    },
                }
            }
        ],
        [
            {
                "loop": {
                    **_loop(
                        "while",
                        [{"body": {"set": {"ok": True}}}],
                        condition="${ false }",
                        max_iterations=1,
                    ),
                    "metadata": {"other-namespace": {"enabled": True}},
                }
            }
        ],
        [
            {
                "loop": {
                    "metadata": {
                        _LOOP_MARKER: _marker("while", condition="${ false }", max_iterations=1)
                    },
                    "do": [
                        {"first": {"set": {"ok": True}, "then": "second"}},
                        {"second": {"set": {"ok": False}, "then": "first"}},
                    ],
                }
            }
        ],
    ],
)
def test_internal_path_runs_normal_task_validation(tasks: list[dict[str, Any]]) -> None:
    with pytest.raises(OwsError):
        _run(_definition(tasks), {})


def test_internal_path_refuses_agent_variable_and_non_control_calls() -> None:
    for call in (
        {"call": "codexbridge-agent", "with": {}},
        {"call": "codexbridge-variable", "with": {}},
        {"call": "codex-job", "with": {"prompt": "no"}},
    ):
        definition = _definition(
            [
                {
                    "loop": _loop(
                        "while",
                        [{"call-task": call}],
                        condition="${ false }",
                        max_iterations=1,
                    )
                }
            ]
        )
        with pytest.raises(OwsError, match="D5-I2 pure execution"):
            _run(definition, {})


def test_internal_path_refuses_local_variable_frames_and_cbvars_projection() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"ok": True}}}],
                    condition="${ false }",
                    max_iterations=1,
                )
            }
        ]
    )
    local_contract = _contract(("local", "local", "/do/0/loop"))
    with pytest.raises(OwsError, match="scoped variables"):
        _run(definition, {}, strict_contract=local_contract)

    root_contract = _contract(("flag", "flag", "workflow"))
    variable_definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"ok": True}}}],
                    condition='${ $cbvars.workflow["flag"] == true }',
                    max_iterations=1,
                )
            }
        ]
    )
    with pytest.raises(OwsError, match="variable projections"):
        _run(variable_definition, {}, strict_contract=root_contract)


def test_normal_workflow_validator_requires_strict_contract_for_d5_definition() -> None:
    definition = _definition(
        [
            {
                "loop": _loop(
                    "while",
                    [{"body": {"set": {"ok": True}}}],
                    condition="${ false }",
                    max_iterations=1,
                )
            }
        ]
    )

    with pytest.raises(OwsError):
        validate_workflow(definition)
    validate_workflow(definition, strict_contract=_contract())


def test_legacy_interpreter_for_and_named_directives_keep_existing_behavior() -> None:
    definition = _definition(
        [
            {
                "loop": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [{"copy": {"set": "${ {item: $item, index: $index} }"}}],
                    "then": "finish",
                }
            },
            {"skip": {"set": {"wrong": True}}},
            {"finish": {"set": "${ {loops: ., context: $context} }", "then": "exit"}},
        ]
    )

    assert Interpreter(definition).run({"items": ["x", "y"]}) == {
        "loops": [
            {"item": "x", "index": 0},
            {"item": "y", "index": 1},
        ],
        "context": {"items": ["x", "y"]},
    }
