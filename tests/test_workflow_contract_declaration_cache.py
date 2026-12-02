from __future__ import annotations

from copy import deepcopy
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from codex_bridge.workflows import contracts, strict_variable_logic
from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    MAX_CONTRACT_BYTES,
    CompiledContract,
    ContractInvalid,
    ContractResourceLimit,
    canonical_json,
    compile_contract,
)
from codex_bridge.workflows.strict_variable_logic import (
    MISSING,
    StrictVariableLogicInvalid,
    calculate_variable_candidate,
    resolve_variable_declarations,
)


def _root_schema(**extra: Any) -> dict[str, Any]:
    return {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
        **extra,
    }


def _raw_contract(
    *,
    title: str = "same",
    default: Any = 0,
    initial: Any = 1,
) -> dict[str, Any]:
    value_schema: dict[str, Any]
    if type(initial) is dict or type(default) is dict:
        value_schema = {
            "type": "object",
            "default": default,
            "properties": {"value": {"type": "number"}},
            "additionalProperties": False,
        }
    else:
        value_schema = {"type": "number", "default": default}
    return {
        "contract_version": 1,
        "input_schema": _root_schema(title=title),
        "output_schema": _root_schema(),
        "variables": [
            {
                "declaration_id": "score-id",
                "name": "score",
                "owner_scope": "workflow",
                "sensitivity": "public",
                "value_schema": value_schema,
                "initial": initial,
            }
        ],
    }


def _reverse_mapping_order(value: Any) -> Any:
    if type(value) is dict:
        return {key: _reverse_mapping_order(value[key]) for key in reversed(tuple(value))}
    if type(value) is list:
        return [_reverse_mapping_order(item) for item in value]
    return value


def _clone_contract(contract: CompiledContract, **overrides: str) -> CompiledContract:
    values = {
        "contract_sha256": contract.contract_sha256,
        "contract_json_canonical": contract.contract_json_canonical,
        "_input_schema_json": contract._input_schema_json,
        "_output_schema_json": contract._output_schema_json,
        "_variables_json": contract._variables_json,
    }
    values.update(overrides)
    return CompiledContract(**values)


@pytest.fixture(autouse=True)
def clear_contract_and_declaration_caches():
    for cache in (
        contracts._compile_contract_cached,
        strict_variable_logic._resolve_variable_declarations_cached,
    ):
        cache.cache_clear()
    yield
    for cache in (
        contracts._compile_contract_cached,
        strict_variable_logic._resolve_variable_declarations_cached,
    ):
        cache.cache_clear()


def test_compile_contract_reuses_canonical_content_and_returns_detached_immutable_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = contracts._compile_contract_from_canonical
    calls = 0

    def count_compile(canonical: str) -> CompiledContract:
        nonlocal calls
        calls += 1
        return original_compile(canonical)

    monkeypatch.setattr(contracts, "_compile_contract_from_canonical", count_compile)
    raw = _raw_contract()
    first = compile_contract(raw)
    second = compile_contract(deepcopy(raw))
    reordered = compile_contract(_reverse_mapping_order(raw))

    cache = contracts._compile_contract_cached
    assert calls == 1
    assert first is second is reordered
    assert cache.cache_info().misses == 1
    assert cache.cache_info().hits == 2
    assert first.contract_json_canonical == canonical_json(raw)

    detached_schema = first.input_schema
    detached_schema["title"] = "changed outside"
    detached_variables = first.variables
    detached_variables[0]["initial"] = -1
    assert first.input_schema["title"] == "same"
    assert first.variables[0]["initial"] == 1
    with pytest.raises(FrozenInstanceError):
        first.contract_sha256 = "0" * 64  # type: ignore[misc]


def test_compile_contract_cache_key_tracks_schema_defaults_initials_and_json_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = contracts._compile_contract_from_canonical
    calls = 0

    def count_compile(canonical: str) -> CompiledContract:
        nonlocal calls
        calls += 1
        return original_compile(canonical)

    monkeypatch.setattr(contracts, "_compile_contract_from_canonical", count_compile)
    compile_contract(_raw_contract())
    compile_contract(_raw_contract(title="changed"))
    compile_contract(_raw_contract(default=2))
    compile_contract(_raw_contract(initial=2))
    compile_contract(_raw_contract(initial=1.0))

    cache = contracts._compile_contract_cached
    assert calls == 5
    assert cache.cache_info().misses == 5
    assert cache.cache_info().hits == 0
    assert cache.cache_info().currsize == 5


def test_invalid_contracts_keep_errors_and_are_not_cached() -> None:
    cache = contracts._compile_contract_cached
    invalid = _raw_contract()
    invalid["input_schema"]["unsupported"] = True

    for _ in range(2):
        with pytest.raises(ContractInvalid):
            compile_contract(invalid)

    too_large = _raw_contract(title="x" * MAX_CONTRACT_BYTES)
    with pytest.raises(ContractResourceLimit):
        compile_contract(too_large)

    assert cache.cache_info().currsize == 0
    assert cache.cache_info().misses == 2


def test_non_json_and_cyclic_contracts_keep_existing_rejection_and_bypass_cache() -> None:
    cache = contracts._compile_contract_cached
    non_json = _raw_contract()
    non_json["input_schema"]["title"] = ("not-json",)
    with pytest.raises(ContractInvalid):
        compile_contract(non_json)

    cyclic = _raw_contract()
    cyclic["input_schema"]["cycle"] = cyclic
    with pytest.raises(ContractInvalid):
        compile_contract(cyclic)

    assert cache.cache_info().misses == 0
    assert cache.cache_info().currsize == 0


def test_contract_cache_is_bounded_and_evicts_least_recently_used_entry() -> None:
    cache = contracts._compile_contract_cached
    first = _raw_contract(initial=0)
    for value in range(33):
        compile_contract(_raw_contract(initial=value))

    assert cache.cache_info().maxsize == 32
    assert cache.cache_info().currsize == 32
    misses = cache.cache_info().misses

    compile_contract(first)

    assert cache.cache_info().misses == misses + 1


def test_variable_declarations_reuse_same_full_contract_and_detached_properties(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_resolve = strict_variable_logic._resolve_variable_declarations_uncached
    calls = 0

    def count_resolve(contract: CompiledContract) -> tuple[Any, ...]:
        nonlocal calls
        calls += 1
        return original_resolve(contract)

    monkeypatch.setattr(
        strict_variable_logic,
        "_resolve_variable_declarations_uncached",
        count_resolve,
    )
    contract = compile_contract(_raw_contract(default={"value": 0}, initial={"value": 1}))
    clone = _clone_contract(contract)
    first = resolve_variable_declarations(contract)
    second = resolve_variable_declarations(clone)

    cache = strict_variable_logic._resolve_variable_declarations_cached
    assert clone is not contract
    assert calls == 1
    assert first is second
    assert cache.cache_info().misses == 1
    assert cache.cache_info().hits == 1
    assert type(first) is tuple
    with pytest.raises(FrozenInstanceError):
        first[0].name = "outside"  # type: ignore[misc]

    schema = first[0].value_schema
    schema["properties"]["value"]["type"] = "string"
    initial = first[0].initial
    initial_copy = dict(initial)
    initial_copy["value"] = -1
    assert second[0].value_schema["properties"]["value"]["type"] == "number"
    assert second[0].initial == {"value": 1}


def test_declaration_cache_uses_all_contract_fields_not_digest_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_resolve = strict_variable_logic._resolve_variable_declarations_uncached
    calls = 0

    def count_resolve(contract: CompiledContract) -> tuple[Any, ...]:
        nonlocal calls
        calls += 1
        return original_resolve(contract)

    monkeypatch.setattr(
        strict_variable_logic,
        "_resolve_variable_declarations_uncached",
        count_resolve,
    )
    contract = compile_contract(_raw_contract())
    first = resolve_variable_declarations(contract)
    changed_field = _clone_contract(
        contract,
        _input_schema_json=contract._input_schema_json + " ",
    )
    second = resolve_variable_declarations(changed_field)

    cache = strict_variable_logic._resolve_variable_declarations_cached
    assert contract.contract_sha256 == changed_field.contract_sha256
    assert calls == 2
    assert first is not second
    assert cache.cache_info().misses == 2
    assert cache.cache_info().hits == 0


def test_hand_constructed_contract_hash_and_canonical_mismatches_are_rejected_uncached() -> None:
    cache = strict_variable_logic._resolve_variable_declarations_cached
    valid = compile_contract(_raw_contract())
    corrupt_hash = _clone_contract(valid, contract_sha256="0" * 64)
    corrupt_canonical = _clone_contract(
        valid,
        contract_json_canonical=valid.contract_json_canonical.replace('"same"', '"other"'),
    )

    for contract in (corrupt_hash, corrupt_canonical):
        for _ in range(2):
            with pytest.raises(StrictVariableLogicInvalid):
                resolve_variable_declarations(contract)

    assert cache.cache_info().misses == 4
    assert cache.cache_info().currsize == 0


def test_contract_subclass_keeps_uncached_legacy_resolution() -> None:
    valid = compile_contract(_raw_contract())

    class ContractSubclass(CompiledContract):
        pass

    subclass = ContractSubclass(
        valid.contract_sha256,
        valid.contract_json_canonical,
        valid._input_schema_json,
        valid._output_schema_json,
        valid._variables_json,
    )
    first = resolve_variable_declarations(subclass)
    second = resolve_variable_declarations(subclass)

    cache = strict_variable_logic._resolve_variable_declarations_cached
    assert first == second
    assert first is not second
    assert cache.cache_info().misses == 0
    assert cache.cache_info().currsize == 0


def test_declaration_cache_is_bounded_and_evicts_old_entries() -> None:
    cache = strict_variable_logic._resolve_variable_declarations_cached
    first_contract = compile_contract(_raw_contract(initial=0))
    for value in range(33):
        contract = compile_contract(_raw_contract(initial=value))
        resolve_variable_declarations(contract)

    assert cache.cache_info().maxsize == 32
    assert cache.cache_info().currsize == 32
    misses = cache.cache_info().misses

    resolve_variable_declarations(first_contract)

    assert cache.cache_info().misses == misses + 1


def test_dynamic_variable_values_are_validated_after_declaration_cache_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = compile_contract(_raw_contract(initial=1))
    resolve_variable_declarations(contract)
    original_accepts = strict_variable_logic._contracts._validator_accepts
    validation_count = 0

    def count_validation(schema: dict[str, Any], value: Any) -> bool:
        nonlocal validation_count
        validation_count += 1
        return original_accepts(schema, value)

    monkeypatch.setattr(
        strict_variable_logic._contracts,
        "_validator_accepts",
        count_validation,
    )
    valid = calculate_variable_candidate(
        contract,
        "score-id",
        "workflow",
        "assign",
        previous_exists=False,
        previous_present=False,
        previous_value=MISSING,
        value=2,
    )
    assert valid.value == 2

    with pytest.raises(StrictVariableLogicInvalid):
        calculate_variable_candidate(
            contract,
            "score-id",
            "workflow",
            "assign",
            previous_exists=False,
            previous_present=False,
            previous_value=MISSING,
            value="not-a-number",
        )

    assert validation_count == 2
    assert strict_variable_logic._resolve_variable_declarations_cached.cache_info().hits == 2
