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
from codex_bridge.workflows.graph import _project_workflow_graph_for_d6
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
    root_graph = _project_workflow_graph_for_d6(
        root,
        max_live_codex_jobs=1,
        strict_contract=root_compiled,
    )
    child_graph = _project_workflow_graph_for_d6(
        child,
        max_live_codex_jobs=1,
        strict_contract=child_compiled,
    )
    root_calls = {
        node["attributes"].get("call")
        for node in root_graph["nodes"]
        if isinstance(node.get("attributes"), dict)
    }
    child_calls = {
        node["attributes"].get("call")
        for node in child_graph["nodes"]
        if isinstance(node.get("attributes"), dict)
    }
    assert {"codexbridge-git", "codexbridge-workflow"} <= root_calls
    assert {"codexbridge-agent", "codexbridge-git"} <= child_calls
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
    for observation, index in (
        ({**valid_observation, "base_is_ancestor": False}, clean_index),
        (valid_observation, {**clean_index, "head": "e" * 40}),
    ):
        initial_pair = evaluate_jq(
            initial_gate,
            initial_input,
            {
                "cbvars": {
                    "workflow": {
                        **root_variables["cbvars"]["workflow"],
                        "initial_observation": observation,
                        "initial_index": index,
                    }
                }
            },
        )
        assert initial_pair["valid"] is False

    child_initial_gate = _task_spec(child, "evaluate-initial-git-gate")["set"]
    child_initial = evaluate_jq(
        child_initial_gate,
        {},
        {
            "cbvars": {
                "workflow": {
                    "initial_observation": valid_observation,
                    "initial_index": clean_index,
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                    },
                }
            }
        },
    )
    assert child_initial["valid"] is True
    child_initial_mismatch = evaluate_jq(
        child_initial_gate,
        {},
        {
            "cbvars": {
                "workflow": {
                    "initial_observation": valid_observation,
                    "initial_index": {**clean_index, "branch_ref": "refs/heads/other"},
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                    },
                }
            }
        },
    )
    assert child_initial_mismatch["valid"] is False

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
    assert commit_failure["commit_sha"] is None
    assert commit_failure["candidate_oid"] == candidate_oid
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
    assert result["commit_status"] == "not_attempted"
    assert result["commit_sha"] is None
    assert result["candidate_oid"] is None
    assert result["stage_status"] == "not_attempted"
    assert result["git_error"] is None
    assert result["previous_head"] is None
    assert result["command_evidence"] == {
        "command_id": "verify-1",
        "exit_code": None,
        "evidence_ref": None,
    }


def _i4_observation(**updates: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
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
    value.update(updates)
    return value


def _i4_index(**updates: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "version": 1,
        "ok": True,
        "error": None,
        "branch_ref": "refs/heads/main",
        "head": "a" * 40,
        "index_fingerprint": "c" * 64,
        "staged_paths": [],
        "unstaged_paths": [],
    }
    value.update(updates)
    return value


def _evaluate_child_gate(
    child: dict[str, Any],
    gate_name: str,
    values: dict[str, Any],
    *,
    allowed_paths: list[str] | None = None,
    attempt_index: int = 0,
) -> Any:
    return evaluate_jq(
        _task_spec(child, gate_name)["set"],
        {},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                        "issue": {"allowed_changed_files": allowed_paths or ["src/allowed.py"]},
                    }
                },
                "scopes": {"/do/10/repair_loop/do": values},
            },
            "attempt_index": attempt_index,
        },
    )


def test_i4_git_failure_dtos_short_circuit_path_arrays() -> None:
    child = parse_workflow_text(_source("child.yaml"))
    failure = {"version": 1, "ok": False, "error": "observation_unavailable"}
    cases = (
        (
            "evaluate-after-repair-git-gate",
            {
                "repair_gate": {"accepted": True},
                "after_observation": failure,
                "after_index": failure,
            },
        ),
        (
            "evaluate-post-review-git-gate",
            {
                "after_repair_git": {"actual_paths": ["src/allowed.py"]},
                "post_review_observation": failure,
                "post_review_index": failure,
            },
        ),
        (
            "evaluate-pre-stage-git-gate",
            {
                "after_repair_git": {"actual_paths": ["src/allowed.py"]},
                "pre_stage_observation": failure,
                "pre_stage_index": failure,
            },
        ),
    )
    for gate_name, values in cases:
        result = _evaluate_child_gate(child, gate_name, values)
        assert result["valid"] is False


def test_i4_before_and_after_repair_require_allowed_and_matching_git_identity() -> None:
    child = parse_workflow_text(_source("child.yaml"))
    allowed = "src/allowed.py"
    unauthorized = "src/other.py"
    before = _evaluate_child_gate(
        child,
        "evaluate-before-repair-git-gate",
        {
            "before_observation": _i4_observation(
                clean=False,
                base_to_worktree_paths=[unauthorized],
                unstaged_paths=[unauthorized],
            ),
            "before_index": _i4_index(),
        },
        allowed_paths=[allowed],
        attempt_index=1,
    )
    assert before["valid"] is False
    first_attempt_dirty = _evaluate_child_gate(
        child,
        "evaluate-before-repair-git-gate",
        {
            "before_observation": _i4_observation(
                clean=False,
                base_to_worktree_paths=[allowed],
                unstaged_paths=[allowed],
            ),
            "before_index": _i4_index(),
        },
        allowed_paths=[allowed],
        attempt_index=0,
    )
    assert first_attempt_dirty["valid"] is False
    next_attempt_allowed = _evaluate_child_gate(
        child,
        "evaluate-before-repair-git-gate",
        {
            "before_observation": _i4_observation(
                clean=False,
                base_to_worktree_paths=[allowed],
                unstaged_paths=[allowed],
            ),
            "before_index": _i4_index(),
        },
        allowed_paths=[allowed],
        attempt_index=1,
    )
    assert next_attempt_allowed["valid"] is True

    after_values = {
        "repair_gate": {"accepted": True, "report": {"version": 1}},
        "after_observation": _i4_observation(
            clean=False,
            base_to_worktree_paths=[allowed],
            unstaged_paths=[allowed],
        ),
        "after_index": _i4_index(),
    }
    for observation, index in (
        (_i4_observation(branch="other"), _i4_index()),
        (_i4_observation(), _i4_index(branch_ref="refs/heads/other")),
        (_i4_observation(), _i4_index(head="e" * 40)),
        (_i4_observation(base_is_ancestor=False), _i4_index()),
    ):
        result = _evaluate_child_gate(
            child,
            "evaluate-after-repair-git-gate",
            {**after_values, "after_observation": observation, "after_index": index},
        )
        assert result["valid"] is False

    for gate_name, observation_key, index_key in (
        (
            "evaluate-post-review-git-gate",
            "post_review_observation",
            "post_review_index",
        ),
        ("evaluate-pre-stage-git-gate", "pre_stage_observation", "pre_stage_index"),
    ):
        for observation, index in (
            (_i4_observation(branch="other"), _i4_index()),
            (_i4_observation(), _i4_index(branch_ref="refs/heads/other")),
            (_i4_observation(), _i4_index(head="e" * 40)),
            (_i4_observation(base_is_ancestor=False), _i4_index()),
        ):
            result = _evaluate_child_gate(
                child,
                gate_name,
                {
                    "after_repair_git": {"actual_paths": [allowed]},
                    observation_key: observation,
                    index_key: index,
                },
            )
            assert result["valid"] is False


def test_i4_stage_fingerprint_and_final_index_must_match() -> None:
    child = parse_workflow_text(_source("child.yaml"))
    path = "src/allowed.py"
    stage_result = {
        "version": 1,
        "ok": True,
        "status": "applied",
        "error": None,
        "branch_ref": "refs/heads/main",
        "head": "a" * 40,
        "index_fingerprint": "d" * 64,
        "staged_paths": [path],
    }
    values = {
        "after_repair_git": {"actual_paths": [path]},
        "stage_result": stage_result,
        "post_stage_observation": _i4_observation(
            clean=False,
            staged_paths=[path],
            base_to_worktree_paths=[path],
        ),
        "stage_index": _i4_index(
            index_fingerprint="e" * 64,
            staged_paths=[path],
        ),
    }
    assert _evaluate_child_gate(child, "evaluate-post-stage-git-gate", values)["valid"] is False
    values["stage_index"] = _i4_index(
        index_fingerprint="d" * 64,
        staged_paths=[path],
    )
    assert _evaluate_child_gate(child, "evaluate-post-stage-git-gate", values)["valid"] is True
    commit_wire = _task_spec(child, "commit-issue-staged-paths")["with"]
    assert "stage_result" in commit_wire["index_fingerprint"]
    assert "stage_index" not in commit_wire["index_fingerprint"]

    candidate = "f" * 40
    finalization = _task_spec(child, "evaluate-issue-finalization")["set"]
    final_context = {
        "cbvars": {
            "workflow": {
                "input_snapshot": {
                    "expected_head": "a" * 40,
                    "expected_branch_ref": "refs/heads/main",
                }
            },
            "scopes": {
                "/do/10/repair_loop/do": {
                    "post_stage_git": {"valid": True},
                    "stage_result": stage_result,
                    "commit_result": {
                        "ok": True,
                        "status": "applied",
                        "error": None,
                        "candidate_oid": candidate,
                    },
                    "final_observation": _i4_observation(
                        head=candidate,
                        base_commit="a" * 40,
                        base_to_head_paths=[path],
                        base_to_worktree_paths=[path],
                        clean=True,
                    ),
                    "final_index": _i4_index(head="a" * 40, staged_paths=[]),
                    "after_repair_git": {"actual_paths": [path]},
                }
            },
        }
    }
    result = evaluate_jq(finalization, {}, final_context)
    assert result["business_status"] == "UNKNOWN"
    assert result["commit_sha"] is None
    assert result["candidate_oid"] == candidate


def test_i4_unknown_git_operation_survives_finalization_save_and_projection() -> None:
    child = parse_workflow_text(_source("child.yaml"))
    contract_doc = _json("child-contract.json")
    contract = compile_contract(contract_doc)
    candidate = "f" * 40
    scope = "/do/10/repair_loop/do"
    unknown_commit = {
        "post_stage_git": {"valid": True},
        "stage_result": {"ok": True, "status": "applied", "error": None},
        "commit_result": {
            "ok": False,
            "status": "unknown",
            "error": "git_timeout",
            "candidate_oid": candidate,
        },
        "final_observation": {"ok": False, "error": "repo_unavailable"},
        "final_index": {"ok": False, "error": "repo_unavailable"},
        "after_repair_git": {"actual_paths": ["src/allowed.py"]},
    }
    result = evaluate_jq(
        _task_spec(child, "evaluate-issue-finalization")["set"],
        {},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                    }
                },
                "scopes": {scope: unknown_commit},
            }
        },
    )
    assert result["business_status"] == "UNKNOWN"
    assert result["commit_sha"] is None
    assert result["candidate_oid"] == candidate
    assert result["commit_status"] == "unknown"

    route = _task_spec(child, "route-finalization-result")["switch"]
    assert {next(iter(case.values()))["then"] for case in route} == {"save-commit-evidence"}
    assert _task_spec(child, "save-commit-evidence")["with"]["scope"] == "workflow"
    assert _task_spec(child, "save-finalization-failure")["then"] == "save-commit-evidence"

    latest = {
        "business_status": "UNKNOWN",
        "machine_result": {"verdict": "UNKNOWN"},
        "review_state": {"judgment": {"verdict": "UNKNOWN"}},
        "combined_result": {"verdict": "UNKNOWN", "findings": []},
        "verification_state": {"report": None},
    }
    projected = evaluate_jq(
        _task_spec(child, "project_issue_result")["set"],
        {"iterations": 1, "termination": "break"},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {"issue": {"issue_id": "issue-a", "command_id": "verify-1"}},
                    "latest_result": latest,
                    "commit_evidence": result,
                },
                "scopes": {},
            }
        },
        strict_contract=contract,
    )
    assert projected["commit_sha"] is None
    assert projected["candidate_oid"] == candidate
    assert projected["commit_status"] == "unknown"
    assert projected["stage_status"] == "applied"
    assert projected["git_error"] == "git_timeout"
    root_contract = _json("root-contract.json")
    issue_results_schema = next(
        item["value_schema"]
        for item in root_contract["variables"]
        if item["declaration_id"] == "issue_results"
    )
    Draft202012Validator(issue_results_schema["items"]).validate(projected)

    stage_failure = evaluate_jq(
        _task_spec(child, "record-finalization-failure")["set"],
        {"ok": False, "status": "unknown", "error": "git_timeout"},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {
                        "expected_head": "a" * 40,
                        "expected_branch_ref": "refs/heads/main",
                    }
                },
                "scopes": {
                    scope: {
                        "stage_result": {"ok": False, "status": "unknown", "error": "git_timeout"}
                    }
                },
            }
        },
    )
    assert stage_failure["business_status"] == "UNKNOWN"
    assert stage_failure["stage_status"] == "unknown"
    assert stage_failure["commit_status"] == "not_attempted"
    assert stage_failure["git_error"] == "git_timeout"
    projected_stage_failure = evaluate_jq(
        _task_spec(child, "project_issue_result")["set"],
        {"iterations": 1, "termination": "break"},
        {
            "cbvars": {
                "workflow": {
                    "input_snapshot": {"issue": {"issue_id": "issue-a", "command_id": "verify-1"}},
                    "latest_result": latest,
                    "commit_evidence": stage_failure,
                },
                "scopes": {},
            }
        },
        strict_contract=contract,
    )
    assert projected_stage_failure["stage_status"] == "unknown"
    assert projected_stage_failure["commit_status"] == "not_attempted"
    assert projected_stage_failure["commit_sha"] is None
    assert projected_stage_failure["git_error"] == "git_timeout"


def test_i4_root_requires_lowercase_oids_and_matching_child_issue_id() -> None:
    root = parse_workflow_text(_source("root.yaml", child_id=_CHILD_ID))
    contract = compile_contract(_json("root-contract.json"))
    invalid = _json("input-all-accepted.example.json")
    invalid["expected_initial_head"] = "A" + "a" * 39
    validation = evaluate_jq(
        _task_spec(root, "validate-batch-input")["set"],
        invalid,
        strict_contract=contract,
    )
    assert validation["valid"] is False
    assert "initial_head_invalid" in validation["input_errors"]

    accepted = {
        "result_contract_version": "d7-i4.issue-result.v1",
        "issue_id": "wrong-issue",
        "business_status": "ACCEPTED",
        "previous_head": "a" * 40,
        "commit_sha": "b" * 40,
        "branch_ref": "refs/heads/main",
    }
    chain = evaluate_jq(
        _task_spec(root, "validate-child-commit-chain")["set"],
        accepted,
        {
            "cbvars": {
                "workflow": {
                    "expected_next_head": "a" * 40,
                    "input_snapshot": {"expected_branch_ref": "refs/heads/main"},
                }
            },
            "issue": {"issue_id": "issue-a"},
        },
    )
    assert chain["chain_valid"] is False
    assert chain["result"]["business_status"] == "UNKNOWN"
