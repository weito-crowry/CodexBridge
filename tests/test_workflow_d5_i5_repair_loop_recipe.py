from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from dbos import DBOS, SetWorkflowID
from jsonschema import Draft202012Validator

from codex_bridge.workflows.agent_contracts import (
    AgentError,
    DispatchReceipt,
    Observation,
    PreparedProviderRequest,
    ProviderCapabilities,
    ProviderRegistry,
    codex_agent_capabilities,
)
from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    normalize_input,
)
from codex_bridge.workflows.interpreter import (
    evaluate_jq,
    parse_workflow_text,
    validate_workflow,
)
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore

_ROOT = Path(__file__).resolve().parents[1]
_RECIPE = _ROOT / "docs/workflow-design/phases/d5-i5-repair-loop-recipe"
_FIXTURE_SEED = _RECIPE / "fixture-seed"
_ISSUE_IDS = (
    "range-repair",
    "range-initial-ok",
    "range-limit",
    "range-review-unknown",
    "range-repair-unknown",
)
_INTEGRATED_ISSUE_IDS = ("range-repair", "range-initial-ok")


def _read_recipe() -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    source = (_RECIPE / "definition.yaml").read_text(encoding="utf-8")
    definition = parse_workflow_text(source)
    contract = json.loads((_RECIPE / "contract.json").read_text(encoding="utf-8"))
    input_example = json.loads((_RECIPE / "input.example.json").read_text(encoding="utf-8"))
    return source, definition, contract, input_example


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


def _run_recipe_command(workspace: Path, command: str) -> subprocess.CompletedProcess[str]:
    words = command.split()
    assert words and words[0] == "python"
    assert all(not any(token in word for token in (";", "|", ">", "<")) for word in words)
    return subprocess.run(
        [sys.executable, *words[1:]],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
    )


def _run_diff_command(workspace: Path, command: str) -> subprocess.CompletedProcess[str]:
    words = command.split()
    assert words[:3] == ["git", "diff", "--"]
    return subprocess.run(
        words,
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
    )


def _git(workspace: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *arguments],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _combined_output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_saved_recipe_validates_normalizes_and_registers_through_strict_store(
    tmp_path: Path,
) -> None:
    source, definition, contract, input_example = _read_recipe()
    assert set(contract) == {"contract_version", "input_schema", "output_schema", "variables"}
    assert contract["contract_version"] == 1
    assert contract["input_schema"]["$schema"] == DRAFT_2020_12
    assert contract["output_schema"]["$schema"] == DRAFT_2020_12
    Draft202012Validator.check_schema(contract["input_schema"])
    Draft202012Validator.check_schema(contract["output_schema"])
    for declaration in contract["variables"]:
        Draft202012Validator.check_schema(declaration["value_schema"])

    compiled = compile_contract(contract)
    assert normalize_input(compiled, input_example) == input_example
    validate_workflow(definition, strict_contract=compiled, max_live_codex_jobs=1)
    repository = StrictWorkflowDefinitionRepository(tmp_path)
    validated = repository.validate(source, 1, contract=contract)
    store = StrictWorkflowDefinitionStore(tmp_path)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(tmp_path, store=store)
    registered = repository.create(
        mutation_request_id="d5-i5-recipe-register-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    assert validated.definition == definition
    assert registered.contract_sha256 == compiled.contract_sha256
    assert (
        StrictWorkflowBindingVerifier(tmp_path)
        .normalize_for_definition(
            registered.definition_id,
            registered.revision,
            input_example,
        )
        .normalized_input
        == input_example
    )

    outer = _task_spec(definition, "issues")
    inner = _task_spec(definition, "repair_loop")
    marker = "codexbridge-loop"
    assert outer["metadata"][marker] == {"version": 1, "mode": "for"}
    assert inner["metadata"][marker]["mode"] == "repeat-until"
    assert inner["metadata"][marker]["max_iterations"] == "$" + "{ .max_attempts }"
    assert _task_spec(definition, "route_after_repair")["switch"]
    assert _task_spec(definition, "break_loop")["with"]["operation"] == "break"
    assert _task_spec(definition, "continue_loop")["with"]["operation"] == "continue"
    assert _task_spec(definition, "review_fixture")["with"]["session"] == {"mode": "new"}
    assert (
        "Do not start or delegate to another Agent"
        in _task_spec(definition, "repair_fixture")["with"]["prompt"]
    )
    assert (
        "Do not start or delegate to another Agent"
        in _task_spec(definition, "verify_fixture")["with"]["prompt"]
    )
    review_prompt = _task_spec(definition, "review_fixture")["with"]["prompt"]
    assert "MUST actually execute the exact" in review_prompt
    assert "D2 wire does not enforce a review-only" in review_prompt


def test_loop_decision_stops_unknown_before_retry_and_rejects_at_limit() -> None:
    _source, definition, contract, _input = _read_recipe()
    expression = _task_spec(definition, "evaluate_loop_decision")["set"]
    compiled = compile_contract(contract)

    def judge(
        machine: str,
        review: str,
        combined: str,
        *,
        attempt_number: int = 1,
        repair_accepted: bool = True,
        review_status: str = "SUCCEEDED",
    ) -> dict[str, Any]:
        finding = {"code": "F", "message": "finding", "evidence_ref": "fixture"}
        value = {
            "repair_state": {"status": "SUCCEEDED", "error": None, "report": {}},
            "repair_gate": {
                "accepted": repair_accepted,
                "reason": "checked",
                "report": {},
            },
            "verification_state": {
                "status": "SUCCEEDED",
                "error": None,
                "report": {},
                "skipped": False,
                "skip_reason": None,
            },
            "machine_result": {
                "version": 1,
                "verdict": machine,
                "reason": "machine",
                "findings": [finding] if machine == "NG" else [],
            },
            "review_state": {
                "status": review_status,
                "error": None,
                "report": {},
                "judgment": {
                    "version": 1,
                    "verdict": review,
                    "reason": "review",
                    "findings": [finding] if review == "NG" else [],
                },
                "skipped": False,
                "skip_reason": None,
            },
            "combined_result": {
                "version": 1,
                "verdict": combined,
                "reason": "combined",
                "findings": [finding] if combined == "NG" else [],
            },
            "attempt_number": attempt_number,
            "max_attempts": 2,
        }
        return evaluate_jq(expression, value, strict_contract=compiled)

    retry = judge("NG", "OK", "NG")
    assert retry["business_status"] == "REPAIRING"
    assert retry["done"] is False
    assert retry["carry_findings"]["combined"]

    at_limit = judge("NG", "OK", "NG", attempt_number=2)
    assert at_limit["business_status"] == "REJECTED"
    assert at_limit["done"] is False

    accepted = judge("OK", "OK", "OK")
    assert accepted["business_status"] == "ACCEPTED"
    assert accepted["done"] is True

    review_unknown = judge("NG", "UNKNOWN", "NG")
    assert review_unknown["business_status"] == "UNKNOWN"
    assert review_unknown["done"] is True

    machine_unknown = judge("UNKNOWN", "NG", "NG")
    assert machine_unknown["business_status"] == "UNKNOWN"
    assert machine_unknown["done"] is True

    repair_unknown = judge("UNKNOWN", "UNKNOWN", "UNKNOWN", repair_accepted=False)
    assert repair_unknown["business_status"] == "UNKNOWN"
    assert repair_unknown["done"] is True


def test_staged_fixture_runs_baseline_partial_and_final_tests_and_real_git_diff(
    tmp_path: Path,
) -> None:
    _source, _definition, _contract, input_example = _read_recipe()
    issue = input_example["issues"][0]
    workspace = tmp_path / "fixture"
    shutil.copytree(_FIXTURE_SEED, workspace)
    test_file = workspace / "tests/test_bounds.py"
    source_file = workspace / "src/bounds.py"
    original_test_hash = _sha256(test_file)

    baseline = _run_recipe_command(workspace, issue["command"])
    assert baseline.returncode == 1
    baseline_output = _combined_output(baseline)
    assert "test_value_at_lower_bound_is_accepted" in baseline_output
    assert "test_value_at_upper_bound_is_accepted" in baseline_output
    assert "FAILED (failures=2)" in baseline_output

    _git(workspace, "init", "-q")
    _git(
        workspace,
        "-c",
        "user.name=D5-I5 fixture",
        "-c",
        "user.email=d5-i5-fixture@example.invalid",
        "add",
        "--",
        ".gitignore",
        "src/__init__.py",
        "src/bounds.py",
        "tests/test_bounds.py",
    )
    _git(
        workspace,
        "-c",
        "user.name=D5-I5 fixture",
        "-c",
        "user.email=d5-i5-fixture@example.invalid",
        "commit",
        "-m",
        "fixture baseline",
    )
    baseline_commit = _git(workspace, "rev-parse", "HEAD").stdout.strip()

    before = source_file.read_text(encoding="utf-8")
    assert before.count("return value > lower and value < upper") == 1
    source_file.write_text(
        before.replace(
            "return value > lower and value < upper",
            "return value >= lower and value < upper",
        ),
        encoding="utf-8",
    )
    partial = _run_recipe_command(workspace, issue["command"])
    assert partial.returncode == 1
    partial_output = _combined_output(partial)
    assert re.search(
        r"test_value_at_lower_bound_is_accepted \(.*\) \.\.\. ok",
        partial_output,
    )
    assert re.search(
        r"test_value_at_upper_bound_is_accepted \(.*\) \.\.\. FAIL",
        partial_output,
    )
    diff_command = _run_diff_command(workspace, issue["diff_command"])
    assert diff_command.returncode == 0
    assert "return value >= lower and value < upper" in diff_command.stdout
    assert "tests/test_bounds.py" not in diff_command.stdout

    before = source_file.read_text(encoding="utf-8")
    source_file.write_text(
        before.replace("value < upper", "value <= upper"),
        encoding="utf-8",
    )
    final = _run_recipe_command(workspace, issue["command"])
    assert final.returncode == 0
    assert "Ran 5 tests" in _combined_output(final)
    final_diff = _run_diff_command(workspace, issue["diff_command"])
    assert final_diff.returncode == 0
    assert "return value >= lower and value <= upper" in final_diff.stdout
    assert _sha256(test_file) == original_test_hash
    assert _git(workspace, "diff", "--name-only").stdout.splitlines() == ["src/bounds.py"]
    assert _git(workspace, "status", "--short").stdout.rstrip() == " M src/bounds.py"
    assert len(baseline_commit) == 40


def _make_issue(
    workspace: Path,
    issue_id: str,
    *,
    workspace_id: str,
    initially_correct: bool = False,
) -> dict[str, Any]:
    slug = issue_id.replace("-", "_")
    target = Path("targets") / slug
    source_rel = target / "src/bounds.py"
    test_rel = target / "tests/test_bounds.py"
    (workspace / target / "src").mkdir(parents=True)
    (workspace / target / "tests").mkdir(parents=True)
    (workspace / "targets/__init__.py").touch()
    (workspace / target / "__init__.py").touch()
    (workspace / target / "src/__init__.py").touch()
    source = (
        "def is_within_range(value: int, lower: int, upper: int) -> bool:\n"
        "    return value >= lower and value <= upper\n"
        if initially_correct
        else "def is_within_range(value: int, lower: int, upper: int) -> bool:\n"
        "    return value > lower and value < upper\n"
    )
    (workspace / source_rel).write_text(source, encoding="utf-8")
    import_name = f"targets.{slug}.src.bounds"
    test_source = f"""import unittest

from {import_name} import is_within_range


class BoundsTests(unittest.TestCase):
    def test_value_at_lower_bound_is_accepted(self) -> None:
        self.assertTrue(is_within_range(0, 0, 10))

    def test_value_between_bounds_is_accepted(self) -> None:
        self.assertTrue(is_within_range(5, 0, 10))

    def test_value_at_upper_bound_is_accepted(self) -> None:
        self.assertTrue(is_within_range(10, 0, 10))

    def test_value_below_lower_bound_is_rejected(self) -> None:
        self.assertFalse(is_within_range(-1, 0, 10))

    def test_value_above_upper_bound_is_rejected(self) -> None:
        self.assertFalse(is_within_range(11, 0, 10))
"""
    (workspace / test_rel).write_text(test_source, encoding="utf-8")
    return {
        "id": issue_id,
        "repair_request": "Include both endpoints in the accepted range.",
        "repair_design": (
            f"Change {source_rel.as_posix()} only. Fix the lower comparison first; "
            "use findings from a later attempt to fix the upper comparison."
        ),
        "acceptance_criteria": [
            "The lower endpoint is accepted.",
            "Values between the endpoints are accepted.",
            "The upper endpoint is accepted.",
            "Values outside the endpoints are rejected.",
        ],
        "expected_change": (
            f"Only {source_rel.as_posix()} may change. Do not edit {test_rel.as_posix()}."
        ),
        "fixture": {
            "fixture_id": issue_id,
            "operator_workspace_id": workspace_id,
            "seed_path": "docs/workflow-design/phases/d5-i5-repair-loop-recipe/fixture-seed",
        },
        "allowed_changed_files": [source_rel.as_posix()],
        "command_id": f"unittest-{slug}",
        "command": (
            f"python -m unittest discover -s {(target / 'tests').as_posix()} -p test_bounds.py -v"
        ),
        "diff_command": (f"git diff -- {source_rel.as_posix()} {test_rel.as_posix()}"),
    }


def _prepare_integrated_workspace(
    workspace: Path,
    issue_ids: tuple[str, ...] = _ISSUE_IDS,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    shutil.copytree(_FIXTURE_SEED, workspace)
    workspace_id = str(workspace.resolve())
    issues = [
        _make_issue(
            workspace,
            issue_id,
            workspace_id=workspace_id,
            initially_correct=issue_id == "range-initial-ok",
        )
        for issue_id in issue_ids
    ]
    command_by_issue = {issue["id"]: issue["command"] for issue in issues}
    for issue in issues:
        result = _run_recipe_command(workspace, issue["command"])
        if issue["id"] == "range-initial-ok":
            assert result.returncode == 0
        else:
            assert result.returncode == 1
            assert "failures=2" in _combined_output(result)
    _git(workspace, "init", "-q")
    _git(workspace, "add", "--", ".gitignore", "src", "tests", "targets")
    _git(
        workspace,
        "-c",
        "user.name=D5-I5 fake fixture",
        "-c",
        "user.email=d5-i5-fake@example.invalid",
        "commit",
        "-m",
        "fixture baseline",
    )
    return issues, command_by_issue


class _FakeRecipeAgentProvider:
    def __init__(
        self,
        context: Any,
        workspace: Path,
        command_by_issue: dict[str, str],
    ) -> None:
        self.context = context
        self.workspace = workspace
        self.command_by_issue = command_by_issue
        self.posts: list[dict[str, Any]] = []
        self.pending: dict[str, tuple[str, str | None, AgentError | None]] = {}
        self.test_exit_codes: dict[tuple[str, int], int] = {}
        self.test_runs: list[dict[str, Any]] = []
        self.diff_runs: list[dict[str, Any]] = []
        self.dispatch_count = 0
        self.observe_count = 0
        self.observed_states: list[str] = []
        self._next_id = 0

    def capabilities(self, target: str) -> ProviderCapabilities:
        assert target == "default"
        return codex_agent_capabilities(self.context)

    def prepare(self, request: Any, target_context: Any) -> PreparedProviderRequest:
        assert target_context == self.context
        return PreparedProviderRequest(request, target_context)

    def preflight(self, _prepared: Any) -> None:
        return None

    def dispatch(
        self,
        prepared: PreparedProviderRequest,
        _client_request_id: str,
    ) -> DispatchReceipt:
        self.dispatch_count += 1
        prompt = prepared.prompt
        assert prompt is not None
        operation = re.search(r"^Operation: (repair|verification|review)$", prompt, re.MULTILINE)
        issue_match = re.search(r"^Issue ID: ([a-z0-9-]+)$", prompt, re.MULTILINE)
        attempt_match = re.search(r"^Attempt number: ([0-9]+)$", prompt, re.MULTILINE)
        assert operation is not None and issue_match is not None and attempt_match is not None
        role = operation.group(1)
        issue_id = issue_match.group(1)
        attempt = int(attempt_match.group(1))
        assert prepared.operation == "invoke"
        assert prepared.session == {"mode": "new"}

        self._next_id += 1
        handle = {
            "thread_id": f"thread_d5_i5_{self._next_id:04d}",
            "turn_id": f"turn_d5_i5_{self._next_id:04d}",
        }
        self.posts.append(
            {
                "role": role,
                "issue_id": issue_id,
                "attempt": attempt,
                "prompt": prompt,
                "options": prepared.options,
                "handle": handle,
            }
        )
        final_text: str | None
        error: AgentError | None = None

        if role == "repair" and issue_id == "range-repair-unknown":
            state = "UNKNOWN"
            final_text = None
        elif role == "repair":
            state = "COMPLETED"
            source_path = self._source_path(issue_id)
            source = source_path.read_text(encoding="utf-8")
            changed_files: list[str] = []
            if (
                issue_id
                in {
                    "range-repair",
                    "range-limit",
                    "range-review-unknown",
                }
                and attempt == 1
            ):
                old = "return value > lower and value < upper"
                new = "return value >= lower and value < upper"
                assert source.count(old) == 1
                source_path.write_text(source.replace(old, new), encoding="utf-8")
                changed_files = [source_path.relative_to(self.workspace).as_posix()]
            elif issue_id == "range-repair" and attempt == 2:
                assert "UPPER_BOUND_NOT_FIXED" in prompt
                old = "value < upper"
                assert source.count(old) == 1
                source_path.write_text(
                    source.replace(old, "value <= upper"),
                    encoding="utf-8",
                )
                changed_files = [source_path.relative_to(self.workspace).as_posix()]
            report = {
                "version": 1,
                "summary": "Applied the requested repair step in the isolated fixture.",
                "changed_files": changed_files,
                "test_files_changed": False,
            }
            final_text = json.dumps(report)
        elif role == "verification":
            command_match = re.search(r"^Exact command: (.+)$", prompt, re.MULTILINE)
            assert command_match is not None
            command = command_match.group(1)
            assert command == self.command_by_issue[issue_id]
            result = _run_recipe_command(self.workspace, command)
            self.test_exit_codes[(issue_id, attempt)] = result.returncode
            self.test_runs.append(
                {
                    "issue_id": issue_id,
                    "attempt": attempt,
                    "command": command,
                    "exit_code": result.returncode,
                    "summary": _combined_output(result).strip().splitlines()[-1],
                }
            )
            state = "COMPLETED"
            final_text = json.dumps(
                {
                    "version": 1,
                    "executed": True,
                    "command_id": f"unittest-{issue_id.replace('-', '_')}",
                    "command": command,
                    "exit_code": result.returncode,
                    "summary": "Ran the exact isolated fixture unittest command.",
                    "evidence_ref": f"isolated-test:{issue_id}:attempt:{attempt}",
                    "unverifiable_reason": None,
                }
            )
        else:
            command_match = re.search(r"^Exact read-only command: (.+)$", prompt, re.MULTILINE)
            assert command_match is not None
            command = command_match.group(1)
            result = _run_diff_command(self.workspace, command)
            assert result.returncode == 0
            self.diff_runs.append(
                {
                    "issue_id": issue_id,
                    "attempt": attempt,
                    "command": command,
                    "output": result.stdout,
                }
            )
            if issue_id == "range-review-unknown":
                verdict = "UNKNOWN"
                findings = [
                    {
                        "code": "REVIEW_UNCERTAIN",
                        "message": "The independent diff review could not be completed.",
                        "evidence_ref": f"git-diff:{issue_id}:attempt:{attempt}",
                    }
                ]
            elif self.test_exit_codes[(issue_id, attempt)] == 0:
                verdict = "OK"
                findings = []
            else:
                verdict = "NG"
                findings = [
                    {
                        "code": "UPPER_BOUND_NOT_FIXED",
                        "message": "The upper endpoint remains excluded.",
                        "evidence_ref": f"git-diff:{issue_id}:attempt:{attempt}",
                    }
                ]
            state = "COMPLETED"
            final_text = json.dumps(
                {
                    "version": 1,
                    "verdict": verdict,
                    "reason": "Reviewed the actual target-file Git diff.",
                    "findings": findings,
                }
            )

        self.pending[handle["turn_id"]] = (state, final_text, error)
        print(
            f"D5_I5_FAKE_AGENT event=dispatch call={self.dispatch_count} "
            f"role={role} issue={issue_id} attempt={attempt} receipt=accepted",
            flush=True,
        )
        return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

    def observe(self, handle: object, target_context: Any) -> Observation:
        self.observe_count += 1
        assert target_context == self.context
        assert isinstance(handle, dict)
        state, final_text, error = self.pending.pop(handle["turn_id"])
        self.observed_states.append(state)
        remote_state = "unknown" if state == "UNKNOWN" else "completed"
        print(
            f"D5_I5_FAKE_AGENT event=observe call={self.observe_count} "
            f"state={state} remote_state={remote_state}",
            flush=True,
        )
        return Observation(
            state,
            handle=handle,
            remote_state=remote_state,
            final_text=final_text,
            error=error,
        )

    def interrupt(
        self,
        _handle: object,
        _target_context: Any,
        _client_request_id: str,
    ) -> DispatchReceipt:
        raise AssertionError("The D5-I5 recipe does not interrupt Agent calls")

    def _source_path(self, issue_id: str) -> Path:
        return self.workspace / "targets" / issue_id.replace("-", "_") / "src/bounds.py"


@pytest.mark.asyncio
async def test_saved_recipe_runs_repair_and_initial_ok_through_standard_dbos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import manager as manager_module
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows import strict_executor
    from codex_bridge.workflows import worker as worker_module
    from codex_bridge.workflows.agent_runtime import (
        canonical_agent_target_context,
        open_agent_ledger_for_manifest,
    )
    from codex_bridge.workflows.strict_executor import execute_strict_ows_workflow
    from codex_bridge.workflows.worker import _dbos_config

    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    issues, command_by_issue = _prepare_integrated_workspace(
        workspace,
        _INTEGRATED_ISSUE_IDS,
    )
    baseline_test_hashes = {
        issue["id"]: _sha256(
            workspace / "targets" / issue["id"].replace("-", "_") / "tests/test_bounds.py"
        )
        for issue in issues
    }
    input_data = {
        "issues": issues,
        "max_attempts": 2,
        "agents": {
            "repair": {
                "model": "repair-model",
                "reasoning_effort": "high",
                "timeout_seconds": None,
            },
            "verification": {
                "model": "verification-model",
                "reasoning_effort": "medium",
                "timeout_seconds": None,
            },
            "review": {
                "model": "review-model",
                "reasoning_effort": "low",
                "timeout_seconds": None,
            },
        },
    }
    source, _definition, contract, _example = _read_recipe()
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    revision = repository.create(
        mutation_request_id="d5-i5-integrated-definition-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()),),
        control_token="test-control-token",
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    context = canonical_agent_target_context(18001, str(workspace.resolve()))
    provider = _FakeRecipeAgentProvider(context, workspace, command_by_issue)
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})

    def fake_runtime(**kwargs: Any) -> tuple[Any, Any, Any]:
        assert kwargs["port"] == 18001
        assert Path(kwargs["workspace_root"]).resolve() == workspace.resolve()
        return provider, registry, context

    monkeypatch.setattr(service_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(manager_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(strict_executor, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setenv(worker_module.CONTROL_TOKEN_ENV, "test-control-token")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")

    process_calls: list[dict[str, Any]] = []

    class FakeWorkerProcess:
        pid = 100_005
        returncode: int | None = None

        def __init__(self) -> None:
            self._finished = asyncio.Event()

        async def wait(self) -> int:
            await self._finished.wait()
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self._finished.set()

    async def fake_create_subprocess_exec(
        *command: str,
        **kwargs: Any,
    ) -> FakeWorkerProcess:
        process_calls.append({"command": command, **kwargs})
        return FakeWorkerProcess()

    async def inspect_starting_run(row: Any, **_kwargs: Any) -> Any:
        return service_module._RunInspection(
            "starting",
            "not_started",
            None,
            None,
            None,
            row.updated_at,
            max_live_codex_jobs=1,
            _strict_verified=True,
            _strict_candidate=True,
        )

    monkeypatch.setattr(service, "_wait_for_worker_start", inspect_starting_run)
    dbos_started = False
    try:
        arguments = {
            "repository": StrictWorkflowDefinitionRepository(state_root),
            "definition_id": revision.definition_id,
            "revision": revision.revision,
            "client_request_id": "d5-i5-integrated-run-0001",
            "input_data": input_data,
            "workspace_root": str(workspace.resolve()),
        }
        with monkeypatch.context() as spawn_patch:
            spawn_patch.setattr(
                asyncio,
                "create_subprocess_exec",
                fake_create_subprocess_exec,
            )
            started = await service.start_saved_workflow(**arguments)
        assert started.status == "starting"
        assert len(process_calls) == 1

        run_dir = state_root / started.run_id
        config_paths = tuple(run_dir.glob("worker-config-*.json"))
        assert len(config_paths) == 1
        worker_config = json.loads(config_paths[0].read_text(encoding="utf-8"))
        assert worker_config["strict_runtime"] is True
        assert worker_config["execution_mode"] == "authorized_agent"
        assert worker_config["strict_agent_enabled"] is True
        worker_args = argparse.Namespace(
            strict_runtime_mode="authorized_agent",
            allowed_root=[str(workspace.resolve())],
            workspace_root=workspace,
            codex_bridge_port=18001,
        )
        verified_adapter = worker_module._strict_worker_adapter(worker_args, run_dir)
        assert verified_adapter._scope_plan is not None

        DBOS(config=_dbos_config(tmp_path / "d5-i5-dbos.sqlite"))
        DBOS.launch()
        dbos_started = True
        with SetWorkflowID(started.workflow_id):
            handle = DBOS.start_workflow(
                execute_strict_ows_workflow,
                started.run_id,
                str(state_root),
                list(manager.allowed_roots),
                "authorized_agent",
            )
        outcome = handle.get_result()
        assert outcome["status"] == "succeeded"
        output = outcome["result"]
        Draft202012Validator(contract["output_schema"]).validate(output)
        assert [item["issue_id"] for item in output["issues"]] == list(_INTEGRATED_ISSUE_IDS)

        by_id = {item["issue_id"]: item for item in output["issues"]}
        assert (
            by_id["range-repair"]["attempt_count"],
            by_id["range-repair"]["business_status"],
            by_id["range-repair"]["termination"],
            by_id["range-repair"]["combined_result"]["verdict"],
        ) == (2, "ACCEPTED", "break", "OK")
        assert (
            by_id["range-initial-ok"]["attempt_count"],
            by_id["range-initial-ok"]["business_status"],
            by_id["range-initial-ok"]["termination"],
        ) == (1, "ACCEPTED", "break")
        assert len(provider.posts) == 9
        assert len(provider.test_runs) == 3
        assert len(provider.diff_runs) == 3
        assert provider._source_path("range-repair") != provider._source_path("range-initial-ok")
        assert len({post["handle"]["turn_id"] for post in provider.posts}) == 9
        assert {
            issue_id: _sha256(
                workspace / "targets" / issue_id.replace("-", "_") / "tests/test_bounds.py"
            )
            for issue_id in _INTEGRATED_ISSUE_IDS
        } == baseline_test_hashes
        assert _git(workspace, "diff", "--name-only").stdout.splitlines() == [
            "targets/range_repair/src/bounds.py",
        ]
        assert {
            issue_id: [
                run["exit_code"] for run in provider.test_runs if run["issue_id"] == issue_id
            ]
            for issue_id in _INTEGRATED_ISSUE_IDS
        } == {
            "range-repair": [1, 0],
            "range-initial-ok": [0],
        }
        by_invocation = {
            (post["issue_id"], post["attempt"], post["role"]): post for post in provider.posts
        }
        assert "UPPER_BOUND_NOT_FIXED" in by_invocation[("range-repair", 2, "repair")]["prompt"]
        assert (
            "UPPER_BOUND_NOT_FIXED"
            not in by_invocation[("range-initial-ok", 1, "repair")]["prompt"]
        )

        manifest = verified_adapter._verified_manifest
        assert manifest is not None
        ledger = open_agent_ledger_for_manifest(
            run_dir,
            manifest,
            expected_port=18001,
        )
        records = ledger.list_invocations(limit=100)
        expected_vector_order = [
            [0, 0],
            [0, 0],
            [0, 0],
            [0, 1],
            [0, 1],
            [0, 1],
            [1, 0],
            [1, 0],
            [1, 0],
        ]
        vectors = [record.iteration_vector for record in records]
        assert vectors == expected_vector_order
        assert len({record.invocation_id for record in records}) == 9
        assert len(records) == len(provider.posts) == 9
        assert provider.dispatch_count == provider.observe_count == 9
        assert provider.observed_states == ["COMPLETED"] * 9
        assert all(record.dispatch_state == "ACCEPTED" for record in records)
        assert all(post["options"]["model"] == f"{post['role']}-model" for post in provider.posts)
        assert "final_text" not in canonical_json(output)
        assert "prompt" not in canonical_json(output)

        print(
            "D5_I5_RECIPE_EVIDENCE "
            f"workflow_id={started.workflow_id} run_id={started.run_id} "
            "entry=WorkflowService.start_saved_workflow>authorized_agent>"
            "DBOS.start_workflow(execute_strict_ows_workflow) "
            f"issues={len(output['issues'])} invocations={len(records)} "
            f"posts={len(provider.posts)} "
            f"dispatches={provider.dispatch_count} observes={provider.observe_count} "
            f"agent_states={provider.observed_states} "
            f"ledger_states={[record.dispatch_state for record in records]} "
            f"invocation_ids={[record.invocation_id for record in records]} "
            f"turn_ids={[post['handle']['turn_id'] for post in provider.posts]} "
            f"vectors={vectors} test_runs={len(provider.test_runs)} "
            f"test_exit_codes={[run['exit_code'] for run in provider.test_runs]} "
            f"diff_runs={len(provider.diff_runs)} "
            f"diff_files={_git(workspace, 'diff', '--name-only').stdout.splitlines()} "
            f"dbos={outcome['status']}"
        )
    finally:
        if dbos_started:
            DBOS.destroy(workflow_completion_timeout_sec=5)
        await manager.shutdown()
