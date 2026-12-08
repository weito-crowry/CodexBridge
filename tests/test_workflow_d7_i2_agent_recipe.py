from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from jsonschema import Draft202012Validator

from codex_bridge.workflows.contracts import (
    ContractInputInvalid,
    compile_contract,
    normalize_input,
)
from codex_bridge.workflows.interpreter import (
    _validate_workflow_for_d6,
    evaluate_jq,
    parse_workflow_text,
    validate_workflow,
)
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.structured_loops import (
    compile_structured_loop_plan,
    normalize_structured_loop_validation_view,
)

_ROOT = Path(__file__).resolve().parents[1]
_RECIPE = _ROOT / "docs/workflow-design/phases/d7-i2-multi-issue-agent-recipe"
_D5_RECIPE = _ROOT / "docs/workflow-design/phases/d5-i5-repair-loop-recipe"
_CHILD_ID = "00000000-0000-4000-8000-000000000002"


def _json(name: str) -> dict[str, Any]:
    return json.loads((_RECIPE / name).read_text(encoding="utf-8"))


def _recipe_source(name: str, *, child_id: str | None = None) -> str:
    source = (_RECIPE / name).read_text(encoding="utf-8")
    if child_id is not None:
        source = source.replace("__D7_CHILD_DEFINITION_ID__", child_id)
    return source


def _task_spec(definition: dict[str, Any], name: str) -> dict[str, Any]:
    def walk(tasks: object) -> dict[str, Any] | None:
        if not isinstance(tasks, list):
            return None
        for item in tasks:
            if not isinstance(item, dict) or len(item) != 1:
                continue
            task_name, spec = next(iter(item.items()))
            if task_name == name and isinstance(spec, dict):
                return spec
            if isinstance(spec, dict):
                found = walk(spec.get("do"))
                if found is not None:
                    return found
        return None

    found = walk(definition.get("do"))
    assert found is not None, name
    return found


def _decision_input(
    *,
    machine: str,
    review: str,
    combined: str,
    attempt: int = 1,
    max_attempts: int = 2,
    repair_accepted: bool = True,
    review_status: str = "SUCCEEDED",
) -> dict[str, Any]:
    finding = {
        "code": "CHECK_FAILED",
        "message": "Synthetic finding",
        "evidence_ref": "fake-provider:verification",
    }
    return {
        "repair_state": {"status": "SUCCEEDED", "error": None, "report": {"version": 1}},
        "repair_gate": {
            "accepted": repair_accepted,
            "reason": "fixture decision input",
            "report": {"version": 1},
        },
        "verification_state": {
            "status": "SUCCEEDED",
            "error": None,
            "report": {
                "version": 1,
                "executed": True,
                "command_id": "verify-fixture",
                "command": "python -m pytest -q",
                "exit_code": 1 if machine == "NG" else 0,
                "summary": "Synthetic provider report",
                "evidence_ref": "fake-provider:verification",
                "unverifiable_reason": None,
            },
            "skipped": False,
            "skip_reason": None,
        },
        "machine_result": {
            "version": 1,
            "verdict": machine,
            "reason": "fixture machine verdict",
            "findings": [finding] if machine == "NG" else [],
        },
        "review_state": {
            "status": review_status,
            "error": None,
            "report": {"version": 1},
            "judgment": {
                "version": 1,
                "verdict": review,
                "reason": "fixture review verdict",
                "findings": [finding] if review == "NG" else [],
            },
            "skipped": False,
            "skip_reason": None,
        },
        "combined_result": {
            "version": 1,
            "verdict": combined,
            "reason": "fixture combined verdict",
            "findings": [finding] if combined == "NG" else [],
        },
        "attempt_number": attempt,
        "max_attempts": max_attempts,
    }


def test_recipe_contracts_compile_and_preserve_d5_agent_wire(tmp_path: Path) -> None:
    root_contract = _json("root-contract.json")
    child_contract = _json("child-contract.json")
    for contract in (root_contract, child_contract):
        Draft202012Validator.check_schema(contract["input_schema"])
        Draft202012Validator.check_schema(contract["output_schema"])

    root_compiled = compile_contract(root_contract)
    child_compiled = compile_contract(child_contract)
    examples = (
        _json("input-all-accepted.example.json"),
        _json("input-rejected-stop.example.json"),
        _json("input-unknown-stop.example.json"),
        _json("input-duplicate-id.example.json"),
    )
    for value in examples:
        normalize_input(root_compiled, value)
    for invalid in (
        {"issues": [], "max_attempts": 2, "agents": examples[0]["agents"]},
        {"issues": examples[0]["issues"], "agents": examples[0]["agents"]},
        {"issues": examples[0]["issues"], "max_attempts": 0, "agents": examples[0]["agents"]},
    ):
        with pytest.raises(ContractInputInvalid):
            normalize_input(root_compiled, invalid)

    assert "fixture_attempts" not in root_contract["input_schema"]["$defs"]["issue"]["properties"]
    assert set(root_contract["input_schema"]["properties"]["agents"]["properties"]) == {
        "repair",
        "verification",
        "review",
    }
    Draft202012Validator(root_contract["output_schema"]).validate(
        {
            "business_status": "UNKNOWN",
            "termination": "stopped_on_unknown",
            "stop_issue_id": "issue-a",
            "stop_reason": "unknown",
            "received_issue_count": 2,
            "started_issue_count": 1,
            "accepted_count": 0,
            "rejected_count": 0,
            "unknown_count": 1,
            "not_started_count": 1,
            "input_errors": [],
            "results": [
                {
                    "result_contract_version": "d7-i2.issue-result.v1",
                    "issue_id": "issue-a",
                    "attempt_count": 1,
                    "business_status": "UNKNOWN",
                    "termination": "break",
                    "last_machine_verdict": "UNKNOWN",
                    "last_review_verdict": "UNKNOWN",
                    "last_verdict": "UNKNOWN",
                    "last_findings": [
                        {
                            "code": "UNKNOWN_PRESENT",
                            "message": "Synthetic uncertain result",
                            "evidence_ref": "fake-provider:verification",
                        }
                    ],
                    "command_evidence": {
                        "command_id": "verify-issue-a",
                        "exit_code": None,
                        "evidence_ref": "fake-provider:verification",
                    },
                },
                {
                    "result_contract_version": "d7-i2.issue-result.v1",
                    "issue_id": "issue-b",
                    "attempt_count": 0,
                    "business_status": "NOT_STARTED",
                    "termination": "not_started",
                    "last_machine_verdict": None,
                    "last_review_verdict": None,
                    "last_verdict": None,
                    "last_findings": [],
                    "command_evidence": None,
                },
            ],
        }
    )

    root = parse_workflow_text(_recipe_source("root.yaml", child_id=_CHILD_ID))
    child = parse_workflow_text(_recipe_source("child.yaml"))
    _validate_workflow_for_d6(root, max_live_codex_jobs=1, strict_contract=root_compiled)
    child_plan = compile_structured_loop_plan(child, strict_contract=child_compiled)
    normalize_structured_loop_validation_view(child, child_plan, child_compiled)
    validate_workflow(child, strict_contract=child_compiled, max_live_codex_jobs=1)
    repository = StrictWorkflowDefinitionRepository(tmp_path)
    root_validation = repository.validate_d6(
        _recipe_source("root.yaml", child_id=_CHILD_ID), 1, contract=root_contract
    )
    child_validation = repository.validate(_recipe_source("child.yaml"), 1, contract=child_contract)
    assert root_validation.definition == root
    assert child_validation.definition == child

    d5 = yaml.safe_load((_D5_RECIPE / "definition.yaml").read_text(encoding="utf-8"))
    expected_tasks = [
        next(iter(task)) for task in d5["do"][1]["issues"]["do"][0]["repair_loop"]["do"]
    ]
    child_tasks = [
        next(iter(task))
        for task in cast(list[dict[str, Any]], _task_spec(child, "repair_loop")["do"])
    ]
    assert child_tasks == expected_tasks
    assert _task_spec(child, "repair_fixture")["with"]["session"] == {"mode": "new"}
    assert _task_spec(child, "verify_fixture")["with"]["timeout_seconds"] == (
        "${ .agents.verification.timeout_seconds }"
    )
    assert _task_spec(child, "review_fixture")["with"]["timeout_seconds"] == (
        "${ .agents.review.timeout_seconds }"
    )
    assert (
        "Do not start or delegate to another Agent"
        in _task_spec(child, "repair_fixture")["with"]["prompt"]
    )
    assert (
        "MUST actually execute the exact" in _task_spec(child, "review_fixture")["with"]["prompt"]
    )
    all_yaml = (_RECIPE / "child.yaml").read_text(encoding="utf-8")
    assert "tests_passed" not in all_yaml
    assert ".issue.id" not in all_yaml
    assert "/do/1/issues/do" not in all_yaml
    assert "last_verdict: $last.combined_result.verdict" in all_yaml
    assert _task_spec(child, "project_issue_result")["set"]


def test_batch_duplicate_and_child_business_decisions_are_actual_recipe_jq() -> None:
    root = parse_workflow_text(_recipe_source("root.yaml", child_id=_CHILD_ID))
    child = parse_workflow_text(_recipe_source("child.yaml"))
    root_compiled = compile_contract(_json("root-contract.json"))
    child_compiled = compile_contract(_json("child-contract.json"))

    duplicate = evaluate_jq(
        _task_spec(root, "validate-batch-input")["set"],
        _json("input-duplicate-id.example.json"),
        strict_contract=root_compiled,
    )
    assert duplicate == {"duplicate_issue_ids": ["issue-a"], "valid": False}

    gate_expression = _task_spec(child, "evaluate_repair_admission")["set"]
    failed_gate = evaluate_jq(
        gate_expression,
        {
            "status": "FAILED",
            "error": None,
            "report": None,
            "allowed_changed_files": ["src/issue_a.py"],
        },
        strict_contract=child_compiled,
    )
    assert failed_gate["accepted"] is False
    invalid_report = evaluate_jq(
        gate_expression,
        {
            "status": "SUCCEEDED",
            "error": None,
            "report": {
                "version": 2,
                "summary": "bad",
                "changed_files": [],
                "test_files_changed": False,
            },
            "allowed_changed_files": ["src/issue_a.py"],
        },
        strict_contract=child_compiled,
    )
    assert invalid_report["accepted"] is False

    decision_expression = _task_spec(child, "evaluate_loop_decision")["set"]
    rejected = evaluate_jq(
        decision_expression,
        _decision_input(machine="NG", review="OK", combined="NG", attempt=2),
        strict_contract=child_compiled,
    )
    assert rejected["business_status"] == "REJECTED"

    mixed_uncertainty = _decision_input(
        machine="NG", review="UNKNOWN", combined="NG", review_status="UNKNOWN"
    )
    combined = evaluate_jq(
        _task_spec(child, "evaluate_combined")["set"],
        {
            "judgments": [
                mixed_uncertainty["machine_result"],
                mixed_uncertainty["review_state"]["judgment"],
            ]
        },
        strict_contract=child_compiled,
    )
    assert combined["verdict"] == "NG"
    unknown = evaluate_jq(
        decision_expression,
        mixed_uncertainty,
        strict_contract=child_compiled,
    )
    assert unknown["business_status"] == "UNKNOWN"
    assert unknown["done"] is True

    repair_failure = evaluate_jq(
        decision_expression,
        _decision_input(
            machine="UNKNOWN",
            review="UNKNOWN",
            combined="UNKNOWN",
            repair_accepted=False,
        ),
        strict_contract=child_compiled,
    )
    assert repair_failure["business_status"] == "UNKNOWN"
    assert repair_failure["done"] is True
