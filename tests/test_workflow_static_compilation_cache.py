from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from codex_bridge.workflows import interpreter, structured_loops, workflow_compile_cache
from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract


def _contract(*, root_declaration_id: str | None = None):
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    variables: list[dict[str, Any]] = []
    if root_declaration_id is not None:
        variables.append(
            {
                "declaration_id": root_declaration_id,
                "name": "flag",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            }
        )
    return compile_contract(
        {
            "contract_version": 1,
            "input_schema": object_schema,
            "output_schema": object_schema,
            "variables": variables,
        }
    )


def _definition(expression: str = "${ .items }") -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "static-compile-cache",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "batch": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": expression, "each": "item", "at": "index"},
                    "do": [{"copy": {"set": "${ . }"}}],
                }
            }
        ],
    }


@pytest.fixture(autouse=True)
def clear_static_compile_caches():
    for module, name in (
        (workflow_compile_cache, "_compile_static_jq_cached"),
        (structured_loops, "_compile_structured_loop_plan_cached"),
    ):
        cache = getattr(module, name, None)
        if cache is not None:
            cache.cache_clear()
    yield
    for module, name in (
        (workflow_compile_cache, "_compile_static_jq_cached"),
        (structured_loops, "_compile_structured_loop_plan_cached"),
    ):
        cache = getattr(module, name, None)
        if cache is not None:
            cache.cache_clear()


def test_static_jq_validation_reuses_success_for_same_expression_and_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = interpreter.jq.compile
    calls: list[tuple[str, dict[str, Any]]] = []

    def count_compile(expression: str, **kwargs: Any) -> Any:
        calls.append((expression, kwargs["args"]))
        return original_compile(expression, **kwargs)

    monkeypatch.setattr(interpreter.jq, "compile", count_compile)

    interpreter._compile_jq(".value", "first", frozenset({"input", "context"}))
    interpreter._compile_jq(".value", "second", frozenset({"context", "input"}))

    assert len(calls) == 1
    assert calls[0] == (".value", {"context": None, "input": None})


def test_plan_compiler_reuses_equal_content_from_distinct_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile_expression = structured_loops._compile_expression
    calls = 0

    def count_expression_compile(value: object, variables: frozenset[str]) -> str:
        nonlocal calls
        calls += 1
        return original_compile_expression(value, variables)

    monkeypatch.setattr(structured_loops, "_compile_expression", count_expression_compile)
    first_definition = _definition()
    first_contract = _contract()
    first = structured_loops.compile_structured_loop_plan(
        first_definition,
        strict_contract=first_contract,
    )
    first_call_count = calls

    second = structured_loops.compile_structured_loop_plan(
        deepcopy(first_definition),
        strict_contract=_contract(),
    )

    assert first.is_d5_revision is True
    assert first_call_count > 0
    assert calls == first_call_count
    assert second is first
    assert type(first.loops) is tuple
    with pytest.raises(AttributeError):
        first.loops[0].mode = "while"  # type: ignore[misc]


def test_static_jq_cache_keys_expression_and_complete_sorted_variable_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = interpreter.jq.compile
    calls: list[tuple[str, dict[str, Any]]] = []

    def count_compile(expression: str, **kwargs: Any) -> Any:
        calls.append((expression, kwargs["args"]))
        return original_compile(expression, **kwargs)

    monkeypatch.setattr(interpreter.jq, "compile", count_compile)

    interpreter._compile_jq(".value", "same-a", frozenset({"input", "context"}))
    interpreter._compile_jq(".value", "same-b", frozenset({"context", "input"}))
    interpreter._compile_jq(".other", "different-expression", frozenset({"context", "input"}))
    interpreter._compile_jq(
        ".value",
        "different-variable-set",
        frozenset({"context", "input", "scope"}),
    )

    cache = workflow_compile_cache._compile_static_jq_cached
    assert len(calls) == 3
    assert cache.cache_info().hits == 1
    assert cache.cache_info().misses == 3
    assert calls[0][1] == {"context": None, "input": None}
    assert calls[1][0] == ".other"
    assert calls[2][1] == {"context": None, "input": None, "scope": None}


def test_static_jq_module_reference_candidate_is_compiled_directly_each_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = interpreter.jq.compile
    calls: list[str] = []

    def count_compile(expression: str, **kwargs: Any) -> Any:
        calls.append(expression)
        return original_compile(expression, **kwargs)

    monkeypatch.setattr(interpreter.jq, "compile", count_compile)
    expression = '.value # include "optional-module"'

    workflow_compile_cache.compile_static_jq_expression(expression, ())
    workflow_compile_cache.compile_static_jq_expression(expression, ())

    cache = workflow_compile_cache._compile_static_jq_cached
    assert calls == [expression, expression]
    assert cache.cache_info().hits == 0
    assert cache.cache_info().misses == 0
    assert cache.cache_info().currsize == 0


def test_invalid_static_jq_compilation_is_not_cached_and_keeps_error_boundary() -> None:
    cache = workflow_compile_cache._compile_static_jq_cached

    for path in ("first", "second"):
        with pytest.raises(interpreter.OwsError, match=f"jq compile failed at {path}:"):
            interpreter._compile_jq(".value +", path, frozenset({"input"}))

    assert cache.cache_info().misses == 2
    assert cache.cache_info().currsize == 0


def test_dynamic_jq_values_are_evaluated_with_fresh_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = interpreter.jq.compile
    calls: list[dict[str, Any]] = []

    def count_compile(expression: str, **kwargs: Any) -> Any:
        calls.append(kwargs["args"])
        return original_compile(expression, **kwargs)

    monkeypatch.setattr(interpreter.jq, "compile", count_compile)

    first = interpreter.evaluate_jq("${ $factor + .value }", {"value": 1}, {"factor": 2})
    second = interpreter.evaluate_jq("${ $factor + .value }", {"value": 1}, {"factor": 4})

    assert (first, second) == (3, 5)
    assert calls == [{"factor": 2}, {"factor": 4}]
    assert workflow_compile_cache._compile_static_jq_cached.cache_info().currsize == 0


def test_rewritten_scope_expressions_use_distinct_static_jq_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = interpreter.jq.compile
    compiled_expressions: list[str] = []

    def count_compile(expression: str, **kwargs: Any) -> Any:
        compiled_expressions.append(expression)
        return original_compile(expression, **kwargs)

    monkeypatch.setattr(interpreter.jq, "compile", count_compile)
    definition = _definition()
    rewritten: list[str] = []
    for declaration_id in ("root-one", "root-two"):
        contract = _contract(root_declaration_id=declaration_id)
        plan = structured_loops.compile_structured_loop_plan(
            definition,
            strict_contract=contract,
        )
        rewritten.append(
            structured_loops.rewrite_structured_loop_expression(
                plan,
                contract,
                "/do/0/batch",
                "entry",
                "${ $cbvars.workflow.flag }",
            )
        )

    assert rewritten[0] != rewritten[1]
    assert all(expression in compiled_expressions for expression in rewritten)
    cache = workflow_compile_cache._compile_static_jq_cached
    assert cache.cache_info().misses == 3
    assert cache.cache_info().hits >= 1


def test_plan_cache_preserves_definition_order_and_json_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compiler = structured_loops._compile_structured_loop_plan
    calls = 0

    def count_compiler(definition: object, *, strict_contract: Any) -> Any:
        nonlocal calls
        calls += 1
        return original_compiler(definition, strict_contract=strict_contract)

    monkeypatch.setattr(structured_loops, "_compile_structured_loop_plan", count_compiler)
    original = _definition()
    contract = _contract()
    structured_loops.compile_structured_loop_plan(original, strict_contract=contract)
    structured_loops.compile_structured_loop_plan(
        deepcopy(original),
        strict_contract=_contract(),
    )

    reordered = deepcopy(original)
    reordered = {key: reordered[key] for key in reversed(tuple(reordered))}
    structured_loops.compile_structured_loop_plan(reordered, strict_contract=contract)

    integer_definition = deepcopy(original)
    integer_definition["document"]["version"] = 1
    structured_loops.compile_structured_loop_plan(integer_definition, strict_contract=contract)
    boolean_definition = deepcopy(original)
    boolean_definition["document"]["version"] = True
    structured_loops.compile_structured_loop_plan(boolean_definition, strict_contract=contract)
    changed_expression = _definition("${ .items | length }")
    structured_loops.compile_structured_loop_plan(changed_expression, strict_contract=contract)

    cache = structured_loops._compile_structured_loop_plan_cached
    assert calls == 5
    assert cache.cache_info().hits == 1
    assert cache.cache_info().misses == 5


def test_plan_cache_keys_all_contract_fields_not_only_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compiler = structured_loops._compile_structured_loop_plan
    calls = 0

    def count_compiler(definition: object, *, strict_contract: Any) -> Any:
        nonlocal calls
        calls += 1
        return original_compiler(definition, strict_contract=strict_contract)

    monkeypatch.setattr(structured_loops, "_compile_structured_loop_plan", count_compiler)
    contract = _contract(root_declaration_id="flag-id")
    structured_loops.compile_structured_loop_plan(_definition(), strict_contract=contract)
    structured_loops.compile_structured_loop_plan(
        _definition(),
        strict_contract=_contract(root_declaration_id="flag-id"),
    )
    changed_contract = type(contract)(
        contract.contract_sha256,
        contract.contract_json_canonical,
        '{"type":"array"}',
        contract._output_schema_json,
        contract._variables_json,
    )
    structured_loops.compile_structured_loop_plan(
        _definition(),
        strict_contract=changed_contract,
    )

    cache = structured_loops._compile_structured_loop_plan_cached
    assert contract.contract_sha256 == changed_contract.contract_sha256
    assert contract._input_schema_json != changed_contract._input_schema_json
    assert calls == 2
    assert cache.cache_info().hits == 1
    assert cache.cache_info().misses == 2


def test_plan_cache_bypasses_non_json_definition_and_contract_subclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compiler = structured_loops._compile_structured_loop_plan
    calls = 0

    def count_compiler(definition: object, *, strict_contract: Any) -> Any:
        nonlocal calls
        calls += 1
        return original_compiler(definition, strict_contract=strict_contract)

    monkeypatch.setattr(structured_loops, "_compile_structured_loop_plan", count_compiler)
    definition = _definition()
    definition["document"]["note"] = ("uncacheable",)
    contract = _contract()
    structured_loops.compile_structured_loop_plan(definition, strict_contract=contract)
    structured_loops.compile_structured_loop_plan(definition, strict_contract=contract)

    class ContractSubclass(type(contract)):
        pass

    subclass_contract = ContractSubclass(
        contract.contract_sha256,
        contract.contract_json_canonical,
        contract._input_schema_json,
        contract._output_schema_json,
        contract._variables_json,
    )
    structured_loops.compile_structured_loop_plan(_definition(), strict_contract=subclass_contract)
    structured_loops.compile_structured_loop_plan(_definition(), strict_contract=subclass_contract)

    cache = structured_loops._compile_structured_loop_plan_cached
    assert calls == 4
    assert cache.cache_info().currsize == 0


def test_plan_cache_does_not_cache_module_reference_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compiler = structured_loops._compile_structured_loop_plan
    calls = 0

    def count_compiler(definition: object, *, strict_contract: Any) -> Any:
        nonlocal calls
        calls += 1
        return original_compiler(definition, strict_contract=strict_contract)

    monkeypatch.setattr(structured_loops, "_compile_structured_loop_plan", count_compiler)
    definition = _definition('${ .items # include "external-module" }')

    first = structured_loops.compile_structured_loop_plan(definition, strict_contract=_contract())
    second = structured_loops.compile_structured_loop_plan(
        deepcopy(definition),
        strict_contract=_contract(),
    )

    assert first.is_d5_revision and second.is_d5_revision
    assert calls == 2
    assert structured_loops._compile_structured_loop_plan_cached.cache_info().currsize == 0


def test_plan_cache_ignores_module_words_in_non_expression_text() -> None:
    definition = _definition()
    definition["document"]["description"] = "include optional guidance"

    first = structured_loops.compile_structured_loop_plan(definition, strict_contract=_contract())
    second = structured_loops.compile_structured_loop_plan(
        deepcopy(definition),
        strict_contract=_contract(),
    )

    cache = structured_loops._compile_structured_loop_plan_cached
    assert second is first
    assert cache.cache_info().hits == 1
    assert cache.cache_info().misses == 1


def test_invalid_loop_plan_compilation_is_not_cached() -> None:
    cache = structured_loops._compile_structured_loop_plan_cached
    invalid = _definition("${ .items + }")

    for _ in range(2):
        with pytest.raises(structured_loops.StructuredLoopError) as error:
            structured_loops.compile_structured_loop_plan(invalid, strict_contract=_contract())
        assert error.value.code == "jq_expression_invalid"

    assert cache.cache_info().misses == 2
    assert cache.cache_info().currsize == 0


def test_plan_cache_is_bounded_and_evicts_least_recently_used_entry() -> None:
    cache = structured_loops._compile_structured_loop_plan_cached
    first = _definition()
    for version in range(17):
        definition = deepcopy(first)
        definition["document"]["version"] = f"1.0.{version}"
        structured_loops.compile_structured_loop_plan(definition, strict_contract=_contract())

    assert cache.cache_info().maxsize == 16
    assert cache.cache_info().currsize == 16
    misses = cache.cache_info().misses

    structured_loops.compile_structured_loop_plan(first, strict_contract=_contract())

    assert cache.cache_info().misses == misses + 1


def test_static_jq_cache_is_bounded_and_evicts_least_recently_used_entry() -> None:
    cache = workflow_compile_cache._compile_static_jq_cached
    first_expression = ".value | . + 0"
    for value in range(1025):
        workflow_compile_cache.compile_static_jq_expression(f".value | . + {value}", ())

    assert cache.cache_info().maxsize == 1024
    assert cache.cache_info().currsize == 1024
    misses = cache.cache_info().misses

    workflow_compile_cache.compile_static_jq_expression(first_expression, ())

    assert cache.cache_info().misses == misses + 1
