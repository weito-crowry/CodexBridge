from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from codex_bridge.workflows.contracts import (
    compile_contract,
    normalize_input,
)
from codex_bridge.workflows.interpreter import (
    _validate_workflow_for_d6,
    evaluate_jq,
    parse_workflow_text,
)
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.structured_loops import (
    compile_structured_loop_plan,
    normalize_structured_loop_validation_view,
)

_ROOT = Path(__file__).resolve().parents[1]
_RECIPE = _ROOT / "docs/workflow-design/phases/d7-i4-multi-issue-git-recipe"
_CHILD_ID = "00000000-0000-4000-8000-000000000002"


def _json(name: str) -> dict[str, Any]:
    return json.loads((_RECIPE / name).read_text(encoding="utf-8"))


def _source(name: str, *, child_id: str | None = None) -> str:
    value = (_RECIPE / name).read_text(encoding="utf-8")
    return value.replace("__D7_CHILD_DEFINITION_ID__", child_id) if child_id else value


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

    result = walk(definition.get("do"))
    assert result is not None, name
    return result


def test_i4_contract_examples_and_d6_graph_validate(tmp_path: Path) -> None:
    root_contract = _json("root-contract.json")
    child_contract = _json("child-contract.json")
    for contract in (root_contract, child_contract):
        Draft202012Validator.check_schema(contract["input_schema"])
        Draft202012Validator.check_schema(contract["output_schema"])
    root_compiled = compile_contract(root_contract)
    child_compiled = compile_contract(child_contract)
    examples = (
        _json("input-all-accepted.example.json"),
        _json("input-unauthorized-stop.example.json"),
        _json("input-duplicate-id.example.json"),
    )
    for value in examples:
        normalize_input(root_compiled, value)
    invalid_branch = copy.deepcopy(examples[0])
    invalid_branch["expected_branch_ref"] = "main"

    root = parse_workflow_text(_source("root.yaml", child_id=_CHILD_ID))
    child = parse_workflow_text(_source("child.yaml"))
    _validate_workflow_for_d6(root, max_live_codex_jobs=1, strict_contract=root_compiled)
    _validate_workflow_for_d6(child, max_live_codex_jobs=1, strict_contract=child_compiled)
    plan = compile_structured_loop_plan(child, strict_contract=child_compiled)
    normalize_structured_loop_validation_view(child, plan, child_compiled)
    invalid_branch_result = evaluate_jq(
        _task_spec(root, "validate-batch-input")["set"],
        invalid_branch,
        strict_contract=root_compiled,
    )
    assert invalid_branch_result["valid"] is False
    assert "branch_ref_invalid" in invalid_branch_result["input_errors"]

    repository = StrictWorkflowDefinitionRepository(tmp_path / "d7-i4-contract-probe")
    assert (
        repository.validate_d6(
            _source("root.yaml", child_id=_CHILD_ID), 1, contract=root_contract
        ).definition
        == root
    )
    assert (
        repository.validate_d6(_source("child.yaml"), 1, contract=child_contract).definition
        == child
    )

    all_calls: list[dict[str, Any]] = []

    def collect(tasks: object) -> None:
        if not isinstance(tasks, list):
            return
        for item in tasks:
            if not isinstance(item, dict):
                continue
            spec = next(iter(item.values()))
            if not isinstance(spec, dict):
                continue
            if spec.get("call") == "codexbridge-git":
                all_calls.append(spec["with"])
            collect(spec.get("do"))

    collect(root.get("do"))
    collect(child.get("do"))
    assert {call["operation"] for call in all_calls} >= {
        "observe",
        "inspect_index",
        "stage_paths",
        "commit_staged",
        "push_commit",
    }
    assert all("repo_path" not in call and "command" not in call for call in all_calls)
    repair_prompt = _task_spec(child, "repair_fixture")["with"]["prompt"]
    assert (
        "Do not use Git mutation: do not stage, commit, push, merge, branch, reset, or clean"
        in repair_prompt
    )
    assert "TEST_EXIT_NONZERO" in _task_spec(child, "evaluate_machine")["set"]


def test_i4_actual_jq_gates_stop_before_agent_or_mutation() -> None:
    root = parse_workflow_text(_source("root.yaml", child_id=_CHILD_ID))
    child = parse_workflow_text(_source("child.yaml"))
    root_contract = compile_contract(_json("root-contract.json"))
    duplicate = _json("input-duplicate-id.example.json")
    duplicate_result = evaluate_jq(
        _task_spec(root, "validate-batch-input")["set"],
        duplicate,
        strict_contract=root_contract,
    )
    assert duplicate_result["valid"] is False
    assert duplicate_result["duplicate_issue_ids"] == ["issue-a"]
    assert duplicate_result["input_errors"] == ["duplicate_issue_id"]

    valid_observation = {
        "version": 1,
        "ok": True,
        "error": None,
        "head": "a" * 40,
        "branch": "main",
        "base_commit": "a" * 40,
        "base_is_ancestor": True,
        "staged_paths": [],
        "unstaged_paths": [],
        "untracked_paths": [],
        "conflicted_paths": [],
        "base_to_head_paths": [],
        "base_to_worktree_paths": [],
        "clean": True,
        "observation_digest": "b" * 64,
    }
    clean_index = {
        "version": 1,
        "ok": True,
        "error": None,
        "branch_ref": "refs/heads/main",
        "head": "a" * 40,
        "index_fingerprint": "c" * 64,
        "staged_paths": [],
        "unstaged_paths": [],
    }
    initial_input = {
        "observation": valid_observation,
        "index": clean_index,
        "branch_ref": "refs/heads/main",
        "expected_head": "a" * 40,
    }
    initial_gate = _task_spec(root, "evaluate-initial-git-gate")["set"]
    root_variables = {
        "cbvars": {
            "workflow": {
                "initial_observation": valid_observation,
                "initial_index": clean_index,
                "input_snapshot": {
                    "expected_initial_head": "a" * 40,
                    "expected_branch_ref": "refs/heads/main",
                },
            }
        }
    }
    assert (
        evaluate_jq(
            initial_gate,
            initial_input,
            root_variables,
        )["valid"]
        is True
    )
    dirty_observation = {**valid_observation, "clean": False, "untracked_paths": ["scratch.tmp"]}
    dirty_gate = evaluate_jq(
        initial_gate,
        {**initial_input, "observation": dirty_observation},
        {
            "cbvars": {
                "workflow": {
                    **root_variables["cbvars"]["workflow"],
                    "initial_observation": dirty_observation,
                }
            }
        },
    )
    assert dirty_gate["valid"] is False

    repair_gate = _task_spec(child, "evaluate-after-repair-git-gate")["set"]
    child_scope = "/do/10/repair_loop/do"
    repair_observation = {
        **valid_observation,
        "clean": False,
        "unstaged_paths": ["src/issue-a.txt"],
        "base_to_worktree_paths": ["src/issue-a.txt"],
    }
    child_variables = {
        "cbvars": {
            "workflow": {
                "input_snapshot": {
                    "expected_head": "a" * 40,
                    "expected_branch_ref": "refs/heads/main",
                    "issue": {"allowed_changed_files": ["src/issue-a.txt"]},
                }
            },
            "scopes": {
                child_scope: {
                    "repair_gate": {"accepted": True, "report": {"version": 1}},
                    "after_observation": repair_observation,
                    "after_index": clean_index,
                }
            },
        }
    }
    after_repair = evaluate_jq(
        repair_gate,
        {},
        child_variables,
    )
    assert after_repair["valid"] is True
    unauthorized = evaluate_jq(
        repair_gate,
        {},
        {
            "cbvars": {
                "workflow": child_variables["cbvars"]["workflow"],
                "scopes": {
                    child_scope: {
                        "repair_gate": {"accepted": True, "report": {"version": 1}},
                        "after_observation": {
                            **repair_observation,
                            "unstaged_paths": ["src/unauthorized.txt"],
                            "base_to_worktree_paths": ["src/unauthorized.txt"],
                        },
                        "after_index": clean_index,
                    }
                },
            }
        },
    )
    assert unauthorized["valid"] is False

    stage_gate = _task_spec(child, "evaluate-post-stage-git-gate")["set"]
    stage_failure = evaluate_jq(
        stage_gate,
        {},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                    }
                },
                "scopes": {child_scope: {"stage_result": {"ok": False, "error": "index_changed"}}},
            }
        },
    )
    assert stage_failure["valid"] is False

    mutation_gate = _task_spec(child, "evaluate-issue-finalization")["set"]
    candidate_oid = "d" * 40
    commit_failure = evaluate_jq(
        mutation_gate,
        {},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                    }
                },
                "scopes": {
                    child_scope: {
                        "post_stage_git": {"valid": True},
                        "commit_result": {
                            "ok": False,
                            "status": "unknown",
                            "error": "git_timeout",
                            "candidate_oid": candidate_oid,
                        },
                        "final_observation": {"ok": False, "observation_digest": None},
                        "final_index": {"ok": False},
                        "after_repair_git": {"actual_paths": ["src/issue_a.py"]},
                    }
                },
            }
        },
    )
    assert commit_failure["business_status"] == "UNKNOWN"
    assert commit_failure["commit_sha"] == candidate_oid
    assert commit_failure["commit_status"] == "unknown"

    push_gate = _task_spec(root, "summarize-batch")["set"]
    skipped = evaluate_jq(
        push_gate,
        {},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {
                        "issues": [],
                        "push_enabled": False,
                        "expected_branch_ref": "refs/heads/main",
                    },
                    "issue_results": [],
                    "next_issue_index": 0,
                    "push_result": {
                        "status": "NOT_REQUESTED",
                        "error": None,
                        "candidate_oid": None,
                        "branch_ref": None,
                    },
                    "batch_validation": {
                        "valid": True,
                        "input_errors": [],
                        "duplicate_issue_ids": [],
                    },
                    "initial_git_state": {"valid": True},
                    "batch_business_status": "ACCEPTED",
                    "stop_issue_id": None,
                    "stop_reason": "all_accepted",
                }
            }
        },
    )
    assert skipped["business_status"] == "ACCEPTED"
    assert skipped["push"]["status"] == "NOT_REQUESTED"


def test_i4_rejected_unknown_and_batch_push_failure_stay_distinct() -> None:
    child = parse_workflow_text(_source("child.yaml"))
    loop_decision = _task_spec(child, "evaluate_loop_decision")["set"]
    common_attempt = {
        "repair_state": {"status": "SUCCEEDED", "error": None},
        "repair_gate": {"accepted": True, "report": {"version": 1}},
        "verification_state": {"status": "SUCCEEDED", "error": None, "report": {"version": 1}},
        "machine_result": {"verdict": "NG", "findings": []},
        "review_state": {
            "status": "SUCCEEDED",
            "error": None,
            "judgment": {"verdict": "NG", "findings": []},
        },
        "combined_result": {"verdict": "NG", "findings": []},
        "git_finalization": {"business_status": "ACCEPTED"},
        "attempt_number": 2,
        "max_attempts": 2,
    }
    rejected = evaluate_jq(loop_decision, common_attempt)
    assert rejected["business_status"] == "REJECTED"

    mixed_uncertainty = {
        **common_attempt,
        "review_state": {
            "status": "SUCCEEDED",
            "error": None,
            "judgment": {"verdict": "UNKNOWN", "findings": []},
        },
    }
    unknown = evaluate_jq(loop_decision, mixed_uncertainty)
    assert unknown["business_status"] == "UNKNOWN"
    assert unknown["done"] is True

    root = parse_workflow_text(_source("root.yaml", child_id=_CHILD_ID))
    summarize = _task_spec(root, "summarize-batch")["set"]
    accepted_result = {
        "result_contract_version": "d7-i4.issue-result.v1",
        "issue_id": "issue-a",
        "attempt_count": 1,
        "business_status": "ACCEPTED",
        "termination": "break",
        "last_machine_verdict": "OK",
        "last_review_verdict": "OK",
        "last_verdict": "OK",
        "last_findings": [],
        "command_evidence": None,
        "previous_head": "a" * 40,
        "commit_sha": "b" * 40,
        "branch_ref": "refs/heads/main",
        "path_evidence_digest": "c" * 64,
        "commit_status": "applied",
    }
    for push_status, error, termination in (
        ("unknown", "remote_unavailable", "push_unknown"),
        ("precondition_failed", "remote_head_changed", "push_failed"),
    ):
        summary = evaluate_jq(
            summarize,
            {},
            {
                "cbvars": {
                    "workflow": {
                        "input_snapshot": {
                            "issues": [{"issue_id": "issue-a"}],
                            "push_enabled": True,
                            "expected_branch_ref": "refs/heads/main",
                        },
                        "issue_results": [accepted_result],
                        "next_issue_index": 1,
                        "push_result": {
                            "status": push_status,
                            "error": error,
                            "candidate_oid": "b" * 40,
                            "branch_ref": "refs/heads/main",
                        },
                        "batch_validation": {"valid": True, "input_errors": []},
                        "initial_git_state": {"valid": True},
                        "batch_business_status": "ACCEPTED",
                        "stop_issue_id": None,
                        "stop_reason": "all_accepted",
                    }
                }
            },
        )
        assert (summary["business_status"], summary["termination"]) == ("UNKNOWN", termination)
        assert (summary["accepted_count"], summary["unknown_count"], summary["stop_issue_id"]) == (
            1,
            0,
            None,
        )
        assert summary["push"]["error"] == error


def test_i4_unknown_child_projection_has_initialized_commit_evidence() -> None:
    child = parse_workflow_text(_source("child.yaml"))
    contract_doc = _json("child-contract.json")
    contract = compile_contract(contract_doc)
    initializer = _task_spec(child, "initialize-commit-evidence")["with"]
    assert initializer["operation"] == "initialize"
    assert initializer["declaration_id"] == "commit_evidence"

    initial_commit_evidence = next(
        variable["initial"]
        for variable in contract_doc["variables"]
        if variable["declaration_id"] == "commit_evidence"
    )
    variables = {
        "cbvars": {
            "workflow": {
                "commit_evidence": initial_commit_evidence,
                "input_snapshot": {
                    "issue": {"issue_id": "issue-unknown", "command_id": "verify-1"}
                },
                "latest_result": {
                    "attempt_count": 1,
                    "business_status": "UNKNOWN",
                    "machine_result": {"verdict": "UNKNOWN"},
                    "review_state": {"judgment": {"verdict": "UNKNOWN"}},
                    "combined_result": {"verdict": "UNKNOWN", "findings": []},
                    "verification_state": {"report": None},
                },
            },
            "scopes": {},
        }
    }
    result = evaluate_jq(
        _task_spec(child, "project_issue_result")["set"],
        {"iterations": 1, "termination": "break"},
        variables,
        strict_contract=contract,
    )
    assert result["business_status"] == "UNKNOWN"
    assert result["commit_status"] is None
    assert result["commit_sha"] is None
    assert result["previous_head"] is None
    assert result["command_evidence"] == {
        "command_id": "verify-1",
        "exit_code": None,
        "evidence_ref": None,
    }
