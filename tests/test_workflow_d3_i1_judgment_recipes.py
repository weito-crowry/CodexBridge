from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    compile_contract,
    normalize_input,
)
from codex_bridge.workflows.definitions import DefinitionInvalid
from codex_bridge.workflows.interpreter import (
    evaluate_jq,
    parse_workflow_text,
    validate_workflow,
)
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.strict_variable_runtime import (
    StrictWorkflowVariableRuntimeAdapter,
)

_RECIPE_DIR = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d3-i1-judgment-recipes"
)
_PREDICATE_SITE = "limit(2; (.record.quality_ok))"
_UNSET = object()


def _read_recipe(name: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    source = (_RECIPE_DIR / f"{name}.yaml").read_text(encoding="utf-8")
    contract_name = "combined" if name == "unknown-first" else name
    contract = json.loads(
        (_RECIPE_DIR / f"{contract_name}.contract.json").read_text(encoding="utf-8")
    )
    definition = parse_workflow_text(source)
    validate_workflow(definition, strict_contract=compile_contract(contract))
    return source, definition, contract


def _result(verdict: str) -> dict[str, Any]:
    return {
        "version": 1,
        "verdict": verdict,
        "reason": f"fixture result {verdict}",
        "findings": [],
    }


def _machine_expression(
    predicate_expression: str | object = _UNSET,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    source, definition, contract = _read_recipe("machine")
    if predicate_expression is not _UNSET:
        assert isinstance(predicate_expression, str)
        assert source.count(_PREDICATE_SITE) == 1
        source = source.replace(
            _PREDICATE_SITE,
            f"limit(2; ({predicate_expression}))",
            1,
        )
        definition = parse_workflow_text(source)
        validate_workflow(definition, strict_contract=compile_contract(contract))
    expression = definition["do"][0]["evaluate_machine"]["set"]
    assert isinstance(expression, str)
    return expression, contract, definition


def _combined_expression(name: str) -> tuple[str, dict[str, Any]]:
    _source, definition, contract = _read_recipe(name)
    task_name = "evaluate_combined" if name == "combined" else "evaluate_unknown_first"
    expression = definition["do"][0][task_name]["set"]
    assert isinstance(expression, str)
    return expression, contract


def _evaluate_saved_expression(
    expression: str,
    contract: dict[str, Any],
    input_data: object,
) -> dict[str, Any]:
    result = evaluate_jq(expression, input_data, strict_contract=compile_contract(contract))
    assert isinstance(result, dict)
    return result


def _assert_object_schemas_explicit(schema: object) -> None:
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            assert "additionalProperties" in schema
        for value in schema.values():
            _assert_object_schemas_explicit(value)
    elif isinstance(schema, list):
        for value in schema:
            _assert_object_schemas_explicit(value)


@pytest.mark.parametrize(
    ("definition_name", "contract_name", "input_name"),
    [
        ("machine", "machine", "machine-input.example.json"),
        ("combined", "combined", "combined-input.example.json"),
        ("unknown-first", "combined", "unknown-first-input.example.json"),
    ],
)
def test_saved_recipes_validate_compile_and_normalize_as_strict_definitions(
    tmp_path: Path,
    definition_name: str,
    contract_name: str,
    input_name: str,
) -> None:
    source, definition, _ = _read_recipe(definition_name)
    contract = json.loads(
        (_RECIPE_DIR / f"{contract_name}.contract.json").read_text(encoding="utf-8")
    )
    assert set(contract) == {"contract_version", "input_schema", "output_schema", "variables"}
    assert contract["contract_version"] == 1
    compiled = compile_contract(contract)
    assert compiled.contract_version == 1
    assert contract["input_schema"]["$schema"] == DRAFT_2020_12
    assert contract["output_schema"]["$schema"] == DRAFT_2020_12
    Draft202012Validator.check_schema(contract["input_schema"])
    Draft202012Validator.check_schema(contract["output_schema"])
    _assert_object_schemas_explicit(contract["input_schema"])
    _assert_object_schemas_explicit(contract["output_schema"])
    _assert_object_schemas_explicit(contract["variables"])

    repository = StrictWorkflowDefinitionRepository(tmp_path)
    validation = repository.validate(source, 1, contract=contract)
    assert validation.definition == definition
    assert validation.contract_version == 1
    assert validation.contract_sha256 == compiled.contract_sha256
    input_data = json.loads((_RECIPE_DIR / input_name).read_text(encoding="utf-8"))
    assert normalize_input(compiled, input_data) == input_data


@pytest.mark.parametrize(
    "input_data",
    [
        {},
        {"record": None},
        {"record": []},
        {"record": "not a record"},
        {"record": {"quality_ok": None}},
        {"record": {"quality_ok": 7}},
    ],
)
def test_machine_contract_admits_missing_null_and_wrong_record_values(
    input_data: dict[str, Any],
) -> None:
    _source, _definition, contract = _read_recipe("machine")
    assert normalize_input(compile_contract(contract), input_data) == input_data


@pytest.mark.parametrize(
    "input_data",
    [
        {},
        {"judgments": None},
        {"judgments": "not an array"},
        {"judgments": {}},
        {"judgments": []},
        {"judgments": [_result("NG"), {"verdict": "UNKNOWN"}]},
    ],
)
def test_combined_contract_admits_malformed_judgment_inputs_for_unknown(
    input_data: dict[str, Any],
) -> None:
    _source, _definition, contract = _read_recipe("combined")
    assert normalize_input(compile_contract(contract), input_data) == input_data


@pytest.mark.parametrize(
    ("input_data", "verdict", "reason"),
    [
        ({}, "UNKNOWN", "record is missing"),
        ({"record": None}, "UNKNOWN", "record is null"),
        ({"record": []}, "UNKNOWN", "record is not an object"),
        ({"record": {}}, "UNKNOWN", "record.quality_ok is missing"),
        ({"record": {"quality_ok": None}}, "UNKNOWN", "record.quality_ok is null"),
        (
            {"record": {"quality_ok": "true"}},
            "UNKNOWN",
            "record.quality_ok is not boolean",
        ),
        ({"record": {"quality_ok": True}}, "OK", "predicate is true"),
        ({"record": {"quality_ok": False}}, "NG", "predicate is false"),
    ],
)
def test_machine_saved_expression_distinguishes_missing_null_type_and_boolean(
    input_data: dict[str, Any],
    verdict: str,
    reason: str,
) -> None:
    expression, contract, _definition = _machine_expression()
    result = _evaluate_saved_expression(expression, contract, input_data)

    assert result["version"] == 1
    assert result["verdict"] == verdict
    assert result["reason"] == reason
    assert isinstance(result["findings"], list)
    for finding in result["findings"]:
        assert set(finding) == {"code", "message", "evidence_ref"}


@pytest.mark.parametrize("input_data", [None, [], "not an object", 9])
def test_machine_saved_expression_checks_top_level_input_type(input_data: object) -> None:
    expression, contract, _definition = _machine_expression()
    result = _evaluate_saved_expression(expression, contract, input_data)

    assert result["verdict"] == "UNKNOWN"
    assert result["reason"] == "input is not an object"
    assert result["findings"][0]["evidence_ref"] == "input"


@pytest.mark.parametrize(
    ("predicate_expression", "verdict", "reason"),
    [
        ("empty", "UNKNOWN", "predicate produced no values"),
        ("true, false", "UNKNOWN", "predicate produced multiple values"),
        ("true", "OK", "predicate is true"),
        ("false", "NG", "predicate is false"),
        ("null", "UNKNOWN", "predicate result is not boolean"),
        ("[true, false]", "UNKNOWN", "predicate result is not boolean"),
        ('error("predicate failure")', "UNKNOWN", "predicate evaluation failed"),
    ],
)
def test_machine_predicate_wrapper_handles_jq_cardinality_and_local_errors(
    predicate_expression: str,
    verdict: str,
    reason: str,
) -> None:
    expression, contract, _definition = _machine_expression(predicate_expression)
    result = _evaluate_saved_expression(
        expression,
        contract,
        {"record": {"quality_ok": True}},
    )

    assert result["verdict"] == verdict
    assert result["reason"] == reason


def test_machine_predicate_syntax_error_is_definition_validation_error(tmp_path: Path) -> None:
    source, _definition, contract = _read_recipe("machine")
    assert source.count(_PREDICATE_SITE) == 1
    invalid_source = source.replace(
        _PREDICATE_SITE,
        "limit(2; (.record.quality_ok + ))",
        1,
    )

    with pytest.raises(DefinitionInvalid):
        StrictWorkflowDefinitionRepository(tmp_path).validate(
            invalid_source,
            1,
            contract=contract,
        )


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("OK", "OK", "OK"),
        ("OK", "NG", "NG"),
        ("OK", "UNKNOWN", "UNKNOWN"),
        ("NG", "OK", "NG"),
        ("NG", "NG", "NG"),
        ("NG", "UNKNOWN", "NG"),
        ("UNKNOWN", "OK", "UNKNOWN"),
        ("UNKNOWN", "NG", "NG"),
        ("UNKNOWN", "UNKNOWN", "UNKNOWN"),
    ],
)
def test_combined_saved_expression_implements_all_two_result_pairs(
    left: str,
    right: str,
    expected: str,
) -> None:
    expression, contract = _combined_expression("combined")
    result = _evaluate_saved_expression(
        expression,
        contract,
        {"judgments": [_result(left), _result(right)]},
    )

    assert result["verdict"] == expected


@pytest.mark.parametrize(
    ("input_data", "reason"),
    [
        ({}, "judgments is missing"),
        ({"judgments": None}, "judgments is not an array"),
        ({"judgments": "bad"}, "judgments is not an array"),
        ({"judgments": {}}, "judgments is not an array"),
        ({"judgments": []}, "judgments is empty"),
        (
            {"judgments": [_result("NG"), {"verdict": "UNKNOWN"}]},
            "judgments contains a malformed judgment",
        ),
        (
            {"judgments": [_result("NG"), None]},
            "judgments contains a malformed judgment",
        ),
        (
            {"judgments": [_result("NG"), {**_result("OK"), "extra": True}]},
            "judgments contains a malformed judgment",
        ),
        (
            {"judgments": [_result("NG"), {**_result("UNKNOWN"), "verdict": "MAYBE"}]},
            "judgments contains a malformed judgment",
        ),
        (
            {
                "judgments": [
                    _result("NG"),
                    {**_result("UNKNOWN"), "findings": [{"code": "ONLY_CODE"}]},
                ]
            },
            "judgments contains a malformed judgment",
        ),
    ],
)
def test_combined_malformed_input_precedes_any_ng(
    input_data: dict[str, Any],
    reason: str,
) -> None:
    expression, contract = _combined_expression("combined")
    result = _evaluate_saved_expression(expression, contract, input_data)

    assert result["verdict"] == "UNKNOWN"
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("judgments", "expected"),
    [
        ([_result("OK")], "OK"),
        ([_result("NG")], "NG"),
        ([_result("UNKNOWN")], "UNKNOWN"),
        ([_result("OK"), _result("OK"), _result("OK")], "OK"),
        ([_result("OK"), _result("OK"), _result("NG")], "NG"),
        ([_result("OK"), _result("OK"), _result("UNKNOWN")], "UNKNOWN"),
    ],
)
def test_combined_handles_single_and_three_or_more_judgments(
    judgments: list[dict[str, Any]],
    expected: str,
) -> None:
    expression, contract = _combined_expression("combined")
    result = _evaluate_saved_expression(expression, contract, {"judgments": judgments})

    assert result["verdict"] == expected


@pytest.mark.parametrize(
    ("judgments", "expected"),
    [
        ([_result("NG"), _result("UNKNOWN")], "UNKNOWN"),
        ([_result("OK"), _result("OK")], "OK"),
        ([_result("NG")], "NG"),
        ([_result("UNKNOWN")], "UNKNOWN"),
        ([_result("OK"), _result("NG"), _result("UNKNOWN")], "UNKNOWN"),
        ([_result("NG"), {"version": 1}], "UNKNOWN"),
    ],
)
def test_unknown_first_recipe_keeps_its_own_aggregation_rule(
    judgments: list[dict[str, Any]],
    expected: str,
) -> None:
    expression, contract = _combined_expression("unknown-first")
    result = _evaluate_saved_expression(expression, contract, {"judgments": judgments})

    assert result["verdict"] == expected


@pytest.mark.asyncio
async def test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)

    prepared: dict[str, tuple[Any, dict[str, Any]]] = {}
    for name, contract_name in (
        ("machine", "machine"),
        ("combined", "combined"),
        ("unknown-first", "combined"),
    ):
        source = (_RECIPE_DIR / f"{name}.yaml").read_text(encoding="utf-8")
        contract = json.loads(
            (_RECIPE_DIR / f"{contract_name}.contract.json").read_text(encoding="utf-8")
        )
        validation = repository.validate(source, 1, contract=contract)
        assert validation.contract_version == 1
        revision = repository.create(
            mutation_request_id=f"d3-i1-save-{name}-0001",
            source_yaml=source,
            max_live_codex_jobs=1,
            contract=contract,
        )
        prepared[name] = (revision, contract)

    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()),),
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    cases = [
        (
            "machine",
            "machine_result",
            {"record": {"quality_ok": True}},
            {
                "version": 1,
                "verdict": "OK",
                "reason": "predicate is true",
                "findings": [],
            },
        ),
        (
            "machine",
            "machine_result",
            {"record": {"quality_ok": False}},
            {
                "version": 1,
                "verdict": "NG",
                "reason": "predicate is false",
                "findings": [
                    {
                        "code": "QUALITY_FLAG_FALSE",
                        "message": "record.quality_ok is false",
                        "evidence_ref": "input:record.quality_ok",
                    }
                ],
            },
        ),
        (
            "machine",
            "machine_result",
            {},
            {
                "version": 1,
                "verdict": "UNKNOWN",
                "reason": "record is missing",
                "findings": [
                    {
                        "code": "RECORD_MISSING",
                        "message": "record is missing",
                        "evidence_ref": "input:record",
                    }
                ],
            },
        ),
        (
            "combined",
            "combined_result",
            {"judgments": [_result("OK"), _result("NG")]},
            {
                "individual_results": [_result("OK"), _result("NG")],
                "combined_result": {
                    "version": 1,
                    "verdict": "NG",
                    "reason": "one or more judgments are NG",
                    "findings": [
                        {
                            "code": "NG_PRESENT",
                            "message": "one or more judgments are NG",
                            "evidence_ref": "input:judgments",
                        }
                    ],
                },
            },
        ),
        (
            "unknown-first",
            "combined_result",
            {"judgments": [_result("NG"), _result("UNKNOWN")]},
            {
                "individual_results": [_result("NG"), _result("UNKNOWN")],
                "combined_result": {
                    "version": 1,
                    "verdict": "UNKNOWN",
                    "reason": "one or more judgments are UNKNOWN",
                    "findings": [
                        {
                            "code": "UNKNOWN_PRESENT",
                            "message": "one or more judgments are UNKNOWN",
                            "evidence_ref": "input:judgments",
                        }
                    ],
                },
            },
        ),
    ]

    try:
        for index, (name, variable_id, input_data, expected_output) in enumerate(cases, start=1):
            revision, _contract = prepared[name]
            started = await service.start_saved_workflow(
                repository=repository,
                definition_id=revision.definition_id,
                revision=revision.revision,
                client_request_id=f"d3-i1-runtime-request-{index:04d}",
                input_data=input_data,
                workspace_root=str(workspace.resolve()),
            )
            current = None
            for _ in range(200):
                current = await service.get_workflow(started.workflow_id)
                if current.terminal:
                    break
                await asyncio.sleep(0.05)
            assert current is not None
            assert current.status == "succeeded"
            assert current.worker_state == "completed"
            result_snapshot = await service.get_result(started.workflow_id)
            assert result_snapshot.result is not None
            assert isinstance(expected_output, dict)
            assert result_snapshot.result["result"] == expected_output

            adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
                state_root,
                started.run_id,
                allowed_roots=(str(workspace.resolve()),),
            )
            assert adapter._store.read_current("workflow-root", variable_id).value == (
                expected_output if name == "machine" else expected_output["combined_result"]
            )

            with sqlite3.connect(state_root / started.run_id / "dbos.sqlite") as connection:
                table_names = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                assert "operation_outputs" in table_names
                step_names = [
                    row[0]
                    for row in connection.execute(
                        "SELECT function_name FROM operation_outputs WHERE workflow_uuid = ?",
                        (started.workflow_id,),
                    )
                ]
            assert any(step_name.startswith("ows7c1_") for step_name in step_names)
    finally:
        await manager.shutdown()
