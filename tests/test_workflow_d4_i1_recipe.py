from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from dbos import DBOS, SetWorkflowID
from jsonschema import Draft202012Validator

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
from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotWriter
from codex_bridge.workflows.strict_reader_gate import _reserve_prepared_strict_run
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.strict_variable_runtime import (
    StrictWorkflowVariableRuntimeAdapter,
    checkpoint_identity_from_manifest,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
)

_RECIPE_DIR = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d4-i1-single-repair-recipe"
)
_FIXTURE_SEED = _RECIPE_DIR / "fixture-seed"
_ALLOWED_FILES = ["src/bounds.py"]
_COMMAND_ID = "python-unittest-bounds"
_COMMAND = "python -m unittest discover -s tests -v"


def _read_recipe() -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    source = (_RECIPE_DIR / "definition.yaml").read_text(encoding="utf-8")
    definition = parse_workflow_text(source)
    contract = json.loads((_RECIPE_DIR / "contract.json").read_text(encoding="utf-8"))
    input_example = json.loads((_RECIPE_DIR / "input.example.json").read_text(encoding="utf-8"))
    return source, definition, contract, input_example


def _task_spec(definition: dict[str, Any], name: str) -> dict[str, Any]:
    for item in definition["do"]:
        if name in item:
            return cast(dict[str, Any], item[name])
    raise AssertionError(f"task {name!r} was not found")


def _task_expression(definition: dict[str, Any], name: str) -> str:
    expression = _task_spec(definition, name)["set"]
    assert isinstance(expression, str)
    return expression


def _assert_object_schemas_are_explicit(schema: object) -> None:
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            assert "additionalProperties" in schema
        for value in schema.values():
            _assert_object_schemas_are_explicit(value)
    elif isinstance(schema, list):
        for value in schema:
            _assert_object_schemas_are_explicit(value)


def _judgment(verdict: str, *, reason: str | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "verdict": verdict,
        "reason": reason or f"fixture review {verdict}",
        "findings": [],
    }


def _repair_report(*, changed_files: list[str] | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "summary": "Changed the inclusive boundary comparison.",
        "changed_files": ["src/bounds.py"] if changed_files is None else changed_files,
        "test_files_changed": False,
    }


def _verification_report(
    *,
    exit_code: int | None = 0,
    executed: bool = True,
    command_id: str = _COMMAND_ID,
    command: str = _COMMAND,
    evidence_ref: str = "agent-report:unittest",
    unverifiable_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "executed": executed,
        "command_id": command_id,
        "command": command,
        "exit_code": exit_code,
        "summary": "unittest reported the fixture result",
        "evidence_ref": evidence_ref,
        "unverifiable_reason": unverifiable_reason,
    }


def _evaluate(expression: str, value: object, contract: dict[str, Any]) -> Any:
    return evaluate_jq(expression, value, strict_contract=compile_contract(contract))


def test_review_prompt_requires_diff_execution_and_safe_unknown_failure() -> None:
    _, definition, _, _ = _read_recipe()
    raw_prompt = _task_spec(definition, "review_fixture")["with"]["prompt"]

    assert isinstance(raw_prompt, str)
    prompt = " ".join(raw_prompt.split())
    assert "Before returning any judgment" in prompt
    assert "MUST actually execute" in prompt
    assert "exact read-only shell/tool command" in prompt
    assert "`git diff -- src/bounds.py tests/test_bounds.py`" in prompt
    assert "current target fixture working directory" in prompt
    assert "inspect its output" in prompt
    assert (
        "Do not simply state that the diff is unverified without attempting the command" in prompt
    )
    assert "Independently compare the actual diff" in prompt
    assert "do not rely only on prior agent reports" in prompt
    assert (
        "If the command is attempted but fails or the evidence cannot be obtained, return UNKNOWN"
        in prompt
    )
    assert "attempted command and a safe failure reason" in prompt
    assert "Read only the target fixture Git diff and files needed to assess the repair" in prompt
    assert (
        "Do not modify files, run tests, stage, commit, push, merge, or access a network" in prompt
    )
    assert "Return exactly one JSON object with version, verdict, reason, findings" in prompt
    assert "version must be integer 1; verdict exactly OK, NG, or UNKNOWN" in prompt


def test_saved_recipe_validates_registers_and_binds_three_d2_agents(tmp_path: Path) -> None:
    source, definition, contract, input_example = _read_recipe()
    assert set(contract) == {"contract_version", "input_schema", "output_schema", "variables"}
    assert contract["contract_version"] == 1
    assert contract["input_schema"]["$schema"] == DRAFT_2020_12
    assert contract["output_schema"]["$schema"] == DRAFT_2020_12
    Draft202012Validator.check_schema(contract["input_schema"])
    Draft202012Validator.check_schema(contract["output_schema"])
    _assert_object_schemas_are_explicit(contract["input_schema"])
    _assert_object_schemas_are_explicit(contract["output_schema"])
    for declaration in contract["variables"]:
        Draft202012Validator.check_schema(declaration["value_schema"])
        _assert_object_schemas_are_explicit(declaration["value_schema"])

    compiled = compile_contract(contract)
    assert normalize_input(compiled, input_example) == input_example
    validate_workflow(definition, strict_contract=compiled, max_live_codex_jobs=1)
    repository = StrictWorkflowDefinitionRepository(tmp_path)
    validated = repository.validate(source, 1, contract=contract)
    store = StrictWorkflowDefinitionStore(tmp_path)
    store.initialize_new_database()
    registered = StrictWorkflowDefinitionRepository(tmp_path, store=store).create(
        mutation_request_id="d4-i1-recipe-register-0001",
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

    from codex_bridge.workflows.task_tree import StrictTaskTreeKind, classify_task_tree

    classified = classify_task_tree(definition, strict_contract=True)
    assert classified.kind is StrictTaskTreeKind.STRICT_AGENT
    assert len(classified.agent_calls) == 3
    assert not classified.agent_calls_under_for
    for name in ("repair_fixture", "verify_fixture", "review_fixture"):
        wire = _task_spec(definition, name)["with"]
        assert wire["operation"] == "invoke"
        assert wire["provider"] == "codex"
        assert wire["target"] == "default"
        assert wire["session"] == {"mode": "new"}
        assert wire["wait"] is True
        assert wire["response"]["format"] == "json"
        assert set(wire["response"]["schema"]["required"]) == set(
            wire["response"]["schema"]["properties"]
        )
    for agent_name in ("repair", "verification", "review"):
        wire = _task_spec(
            definition, f"{agent_name if agent_name != 'verification' else 'verify'}_fixture"
        )["with"]
        assert wire["options"]["model"] == f"${{ .agents.{agent_name}.model }}"
        assert wire["options"]["reasoning_effort"] == (
            f"${{ .agents.{agent_name}.reasoning_effort }}"
        )
        assert wire["timeout_seconds"] == f"${{ .agents.{agent_name}.timeout_seconds }}"
    timeout_schema = contract["input_schema"]["$defs"]["agent"]["properties"]["timeout_seconds"]
    assert timeout_schema == {"type": ["integer", "null"], "minimum": 1}
    assert _task_spec(definition, "route_after_repair")["switch"]


def test_d4_saved_recipe_worker_startup_preflight_stops_before_dbos_or_agent_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from codex_bridge.workflows import worker as worker_module
    from codex_bridge.workflows import worker_entry
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
    from codex_bridge.workflows.http_client import CONTROL_TOKEN_ENV

    source, _definition, contract, input_example = _read_recipe()
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "isolated-workspace"
    workspace.mkdir()
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    repository.validate(source, 1, contract=contract)
    revision = repository.create(
        mutation_request_id="d4-i206-startup-preflight-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    adapter, run_dir, workflow_id, target_context = _prepare_saved_run(
        state_root=state_root,
        workspace=workspace,
        allowed_roots=allowed_roots,
        revision=revision,
        input_data=input_example,
        port=18001,
        ordinal=9901,
    )
    StrictWorkflowRequestStore(state_root).update_state(run_dir.name, "starting")
    launch_id = "d4" * 16
    config_path = run_dir / f"worker-config-{launch_id}.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 2,
                "mode": "start",
                "workspace_root": str(workspace.resolve()),
                "allowed_roots": list(allowed_roots),
                "shutdown_file": f"worker-shutdown-{launch_id}.request",
                "strict_runtime": True,
                "execution_mode": "authorized_agent",
                "codex_bridge_port": 18001,
                "strict_agent_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())
    monkeypatch.setenv(CONTROL_TOKEN_ENV, "isolated-preflight-token")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setattr(worker_module, "get_process_identity", lambda _pid: None)

    def fake_runtime(**_kwargs: object) -> tuple[object, object, object]:
        return object(), object(), target_context

    monkeypatch.setattr(worker_entry, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_entry, "validate_pinned_agent_definition", lambda *_args: None)
    monkeypatch.setattr(worker_module, "validate_pinned_agent_definition", lambda *_args: None)

    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "OwsError" in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "OwsError"}
    diagnostic_path = run_dir / f"worker-startup-diagnostic-{launch_id}.json"
    diagnostic = json.loads(diagnostic_path.read_text(encoding="utf-8"))
    assert diagnostic["run_id"] == run_dir.name
    assert diagnostic["failure"]["stage"] == "worker_main_process_identity"
    assert diagnostic["failure"]["exception_class"] == "OwsError"
    assert diagnostic["failure"]["exception_chain"] == []
    stage_events = [
        (group["stage"], event) for group in diagnostic["stages"] for event in group["events"]
    ]
    measured_substages = {event[0] for _stage, event in stage_events if event[0] is not None}
    assert {
        "strict_reader_classify_readonly",
        "strict_reader_reserved_verify",
        "strict_variable_manifest_read",
        "strict_variable_manifest_parse",
        "strict_variable_reserved_verify",
        "strict_snapshot_normalized_input_verify",
        "strict_snapshot_variable_ledger_inspect",
    } <= measured_substages
    measured_outer_stages = {stage for stage, _event in stage_events}
    assert "worker_entry_strict_manifest_revalidation" in measured_outer_stages
    assert "worker_main_strict_manifest_revalidation" in measured_outer_stages
    assert all(type(event[1]) is int for _stage, event in stage_events)
    reservation = StrictWorkflowRequestStore(state_root).read_binding(run_dir.name)
    assert reservation is not None
    assert reservation.state == "starting"
    assert not (run_dir / "dbos.sqlite").exists()
    assert not (run_dir / "start-worker-identity.json").exists()
    assert adapter._store.inspect_ledger().mutation_count == 0
    agent_ledger = AgentInvocationLedger.open_existing(
        run_dir,
        adapter.checkpoint_identity,
        target_context,
    )
    assert agent_ledger.list_invocations() == ()
    assert workflow_id == adapter.checkpoint_identity["workflow_id"]


@pytest.mark.parametrize("change_kind", ["state_transition", "immutable_request_field"])
def test_d4_worker_diagnostic_tolerates_lifecycle_change_and_reports_binding_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change_kind: str,
) -> None:
    from codex_bridge.workflows import worker as worker_module
    from codex_bridge.workflows import worker_entry
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
    from codex_bridge.workflows.http_client import CONTROL_TOKEN_ENV
    from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier

    source, _definition, contract, input_example = _read_recipe()
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "isolated-workspace"
    workspace.mkdir()
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    repository.validate(source, 1, contract=contract)
    revision = repository.create(
        mutation_request_id="d4-i206-transition-race-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    adapter, run_dir, _workflow_id, target_context = _prepare_saved_run(
        state_root=state_root,
        workspace=workspace,
        allowed_roots=allowed_roots,
        revision=revision,
        input_data=input_example,
        port=18001,
        ordinal=9902,
    )
    requests = StrictWorkflowRequestStore(state_root)
    requests.update_state(run_dir.name, "starting")
    launch_id = "e4" * 16
    config_path = run_dir / f"worker-config-{launch_id}.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 2,
                "mode": "start",
                "workspace_root": str(workspace.resolve()),
                "allowed_roots": list(allowed_roots),
                "shutdown_file": f"worker-shutdown-{launch_id}.request",
                "strict_runtime": True,
                "execution_mode": "authorized_agent",
                "codex_bridge_port": 18001,
                "strict_agent_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(worker_entry, "missing_workflow_dependencies", lambda: ())
    monkeypatch.setenv(CONTROL_TOKEN_ENV, "isolated-race-token")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setattr(worker_module, "get_process_identity", lambda _pid: None)

    def fake_runtime(**_kwargs: object) -> tuple[object, object, object]:
        return object(), object(), target_context

    monkeypatch.setattr(worker_entry, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_entry, "validate_pinned_agent_definition", lambda *_args: None)
    monkeypatch.setattr(worker_module, "validate_pinned_agent_definition", lambda *_args: None)

    original_confirm = StrictWorkflowBindingVerifier._confirm_stable
    confirmation_count = 0

    def transition_before_stability_check(
        verifier: StrictWorkflowBindingVerifier,
        run_id: str,
        request: Any,
        definition: Any,
        *,
        d5_isolated: bool = False,
    ) -> None:
        nonlocal confirmation_count
        confirmation_count += 1
        if confirmation_count == 3:
            if change_kind == "state_transition":
                requests.update_state(run_id, "needs_reconciliation")
            else:
                with sqlite3.connect(state_root / "requests.sqlite") as connection:
                    connection.execute(
                        "UPDATE workflow_requests SET client_request_id = ? WHERE run_id = ?",
                        ("d4-i206-mutated-client-request-0001", run_id),
                    )
        original_confirm(
            verifier,
            run_id,
            request,
            definition,
            d5_isolated=d5_isolated,
        )

    monkeypatch.setattr(
        StrictWorkflowBindingVerifier,
        "_confirm_stable",
        transition_before_stability_check,
    )
    result = worker_entry.main(
        ["--mode", "start", "--run-dir", str(run_dir), "--config", str(config_path)]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "OwsError" in captured.err
    status = json.loads((run_dir / "worker-entry-status.json").read_text(encoding="utf-8"))
    assert status == {"state": "failed", "exit_code": 1, "error_code": "OwsError"}
    diagnostic_path = run_dir / f"worker-startup-diagnostic-{launch_id}.json"
    raw = diagnostic_path.read_text(encoding="utf-8")
    diagnostic = json.loads(raw)
    failure = diagnostic["failure"]
    assert confirmation_count == 3
    if change_kind == "state_transition":
        assert failure["stage"] == "worker_main_process_identity"
        assert failure["exception_class"] == "OwsError"
        assert failure["exception_chain"] == []
    else:
        assert failure["stage"] == "worker_main_strict_manifest_revalidation"
        assert failure["exception_class"] == "StrictVariableRuntimeError"
        assert failure["reason_code"] == "strict_variable_run_invalid"
        assert [entry["exception_class"] for entry in failure["exception_chain"]] == [
            "StrictReaderGateError",
            "StrictWorkflowSnapshotError",
            "StrictWorkflowBindingError",
        ]
        binding_frames = [
            frame for entry in failure["exception_chain"] for frame in entry.get("frames", [])
        ]
        assert any(
            frame["file"] == "workflows/strict_binding.py"
            and frame["function"] == "_confirm_stable"
            for frame in binding_frames
        )
    assert all("secret" not in key.lower() for key in failure)
    assert str(tmp_path) not in raw
    assert "isolated-race-token" not in raw
    assert len(raw.encode("utf-8")) <= 4096
    reservation = requests.read_binding(run_dir.name)
    assert reservation is not None
    assert reservation.state == (
        "needs_reconciliation" if change_kind == "state_transition" else "starting"
    )
    assert not (run_dir / "dbos.sqlite").exists()
    assert not (run_dir / "start-worker-identity.json").exists()
    assert adapter._store.inspect_ledger().mutation_count == 0
    agent_ledger = AgentInvocationLedger.open_existing(
        run_dir,
        adapter.checkpoint_identity,
        target_context,
    )
    assert agent_ledger.list_invocations() == ()


def test_repair_admission_preserves_report_and_rejects_out_of_scope_self_reports() -> None:
    _source, definition, contract, _input_example = _read_recipe()
    normalize = _task_expression(definition, "normalize_repair_result")
    admission = _task_expression(definition, "evaluate_repair_admission")
    raw = {
        "status": "SUCCEEDED",
        "error": None,
        "data": _repair_report(),
        "final_text": "raw answer stays in the D2 ledger",
    }
    state = _evaluate(normalize, raw, contract)
    assert state == {"status": "SUCCEEDED", "error": None, "report": raw["data"]}
    assert "final_text" not in state
    assert "raw answer stays in the D2 ledger" not in canonical_json(state)

    accepted = _evaluate(
        admission,
        {**state, "allowed_changed_files": _ALLOWED_FILES},
        contract,
    )
    assert accepted["accepted"] is True
    assert accepted["report"] == raw["data"]

    rejected = [
        (
            {**state, "report": {**state["report"], "test_files_changed": True}},
            "test files were reported as changed",
        ),
        (
            {**state, "report": _repair_report(changed_files=["src/other.py"])},
            "changed_files contains a path outside the allowed scope",
        ),
        (
            {**state, "report": {**state["report"], "unexpected": True}},
            "repair report does not match version 1",
        ),
        (
            {**state, "status": "FAILED", "error": {"code": "remote_failed", "message": "failed"}},
            "repair Agent status was not SUCCEEDED",
        ),
        (
            {
                **state,
                "status": "SUCCEEDED",
                "error": {"code": "output_invalid", "message": "invalid"},
            },
            "repair Agent returned an error",
        ),
    ]
    for candidate, expected_reason in rejected:
        result = _evaluate(
            admission,
            {**candidate, "allowed_changed_files": _ALLOWED_FILES},
            contract,
        )
        assert result["accepted"] is False
        assert result["reason"] == expected_reason
        assert result["report"] == candidate["report"]


@pytest.mark.parametrize(
    ("report_overrides", "expected"),
    [
        ({}, "OK"),
        ({"exit_code": 7}, "NG"),
        ({"executed": False}, "UNKNOWN"),
        ({"exit_code": None}, "UNKNOWN"),
        ({"command_id": "other-command"}, "UNKNOWN"),
        ({"command": "python -m unittest discover"}, "UNKNOWN"),
        ({"evidence_ref": ""}, "UNKNOWN"),
        ({"unverifiable_reason": "agent could not confirm"}, "UNKNOWN"),
        ({"summary": 7}, "UNKNOWN"),
        ({"exit_code": 1.5}, "UNKNOWN"),
    ],
)
def test_machine_evaluates_agent_report_without_claiming_os_observation(
    report_overrides: dict[str, Any], expected: str
) -> None:
    _source, definition, contract, _input_example = _read_recipe()
    expression = _task_expression(definition, "evaluate_machine")
    report = {**_verification_report(), **report_overrides}
    result = _evaluate(
        expression,
        {
            "verification_state": {
                "status": "SUCCEEDED",
                "error": None,
                "report": report,
                "skipped": False,
                "skip_reason": None,
            },
            "expected_command_id": _COMMAND_ID,
            "expected_command": _COMMAND,
        },
        contract,
    )
    assert result["version"] == 1
    assert result["verdict"] == expected
    assert isinstance(result["reason"], str)
    assert isinstance(result["findings"], list)


@pytest.mark.parametrize(
    "verification_state",
    [
        {
            "status": "FAILED",
            "error": {"code": "remote_failed", "message": "failed"},
            "report": None,
        },
        {"status": "UNKNOWN", "error": None, "report": _verification_report()},
        {
            "status": "SUCCEEDED",
            "error": {"code": "output_invalid", "message": "invalid"},
            "report": _verification_report(),
        },
        {"status": "SUCCEEDED", "error": None, "report": None},
        {"status": "SUCCEEDED", "error": None, "report": {**_verification_report(), "extra": True}},
        {"status": "SUCCEEDED", "error": None, "report": {"version": 1}},
        None,
    ],
)
def test_machine_maps_status_error_and_malformed_data_to_unknown(
    verification_state: object,
) -> None:
    _source, definition, contract, _input_example = _read_recipe()
    result = _evaluate(
        _task_expression(definition, "evaluate_machine"),
        {
            "verification_state": verification_state,
            "expected_command_id": _COMMAND_ID,
            "expected_command": _COMMAND,
        },
        contract,
    )
    assert result["verdict"] == "UNKNOWN"


@pytest.mark.parametrize(
    ("status", "error", "data", "expected"),
    [
        ("SUCCEEDED", None, _judgment("OK"), "OK"),
        ("FAILED", {"code": "output_invalid", "message": "invalid"}, None, "UNKNOWN"),
        ("TIMED_OUT", {"code": "timeout", "message": "timed out"}, None, "UNKNOWN"),
        ("SUCCEEDED", None, {"version": 1, "verdict": "OK"}, "UNKNOWN"),
    ],
)
def test_review_normalizer_keeps_status_error_and_maps_invalid_report_to_unknown(
    status: str,
    error: dict[str, str] | None,
    data: object,
    expected: str,
) -> None:
    _source, definition, contract, _input_example = _read_recipe()
    result = _evaluate(
        _task_expression(definition, "normalize_review_result"),
        {"status": status, "error": error, "data": data, "final_text": "private raw text"},
        contract,
    )
    assert result["status"] == status
    assert result["error"] == error
    assert result["report"] == (data if isinstance(data, dict) else None)
    assert result["judgment"]["verdict"] == expected
    assert "final_text" not in result


@pytest.mark.parametrize(
    ("judgments", "expected"),
    [
        ([_judgment("OK"), _judgment("OK")], "OK"),
        ([_judgment("NG"), _judgment("OK")], "NG"),
        ([_judgment("UNKNOWN"), _judgment("OK")], "UNKNOWN"),
        ([_judgment("NG"), {"version": 1}], "UNKNOWN"),
        ([], "UNKNOWN"),
    ],
)
def test_combined_copies_d3_i1_malformed_first_ng_priority_expression(
    judgments: list[object], expected: str
) -> None:
    _source, definition, contract, _input_example = _read_recipe()
    result = _evaluate(
        _task_expression(definition, "evaluate_combined"),
        {"judgments": judgments},
        contract,
    )
    assert result["version"] == 1
    assert result["verdict"] == expected


def _run_fixture_unittest(workspace: Path) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=workspace,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(workspace: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *arguments],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(arguments)} failed: {result.stderr}")
    return result


def test_fixture_seed_runs_baseline_and_post_in_tmp_git_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "fixture-worktree"
    shutil.copytree(_FIXTURE_SEED, workspace)
    test_path = workspace / "tests" / "test_bounds.py"
    seed_test = test_path.read_bytes()
    assert (workspace / ".gitignore").read_text(encoding="utf-8") == ("__pycache__/\n*.py[cod]\n")

    _git(workspace, "init", "--quiet")
    _git(workspace, "add", "--all")
    hooks = tmp_path / "disabled-git-hooks"
    hooks.mkdir()
    _git(
        workspace,
        "-c",
        f"core.hooksPath={hooks}",
        "-c",
        "user.name=Fixture Test",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "fixture baseline",
    )
    baseline_commit = _git(workspace, "rev-parse", "HEAD").stdout.strip()
    baseline = _run_fixture_unittest(workspace)
    baseline_output = baseline.stdout + baseline.stderr
    assert baseline.returncode == 1
    assert "Ran 3 tests" in baseline_output
    assert "FAILED (failures=1)" in baseline_output
    assert "ImportError" not in baseline_output
    assert "ModuleNotFoundError" not in baseline_output
    assert test_path.read_bytes() == seed_test

    source_path = workspace / "src" / "bounds.py"
    source = source_path.read_text(encoding="utf-8")
    assert source.count("return value < limit") == 1
    source_path.write_text(
        source.replace("return value < limit", "return value <= limit", 1), encoding="utf-8"
    )
    post = _run_fixture_unittest(workspace)
    post_output = post.stdout + post.stderr
    assert post.returncode == 0
    assert "Ran 3 tests" in post_output
    assert "OK" in post_output
    assert test_path.read_bytes() == seed_test

    changed_paths = _git(workspace, "diff", "--name-only", baseline_commit).stdout.splitlines()
    assert changed_paths == ["src/bounds.py"]
    assert _git(workspace, "diff", "--", "tests/test_bounds.py").stdout == ""
    assert _git(workspace, "diff", "--check").returncode == 0
    assert not list(workspace.rglob("__pycache__"))


@dataclass(frozen=True)
class _ObservationPlan:
    state: str
    final_text: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class _RunCase:
    name: str
    input_data: dict[str, Any]
    plans: tuple[_ObservationPlan, ...]
    expected_dispatches: int
    repair_status: str
    repair_error_code: str | None
    verification_status: str | None
    verification_error_code: str | None
    machine_verdict: str
    review_status: str | None
    review_verdict: str
    combined_verdict: str
    skipped: bool = False


@dataclass(frozen=True)
class _PreparedRun:
    case: _RunCase
    adapter: StrictWorkflowVariableRuntimeAdapter
    run_directory: Path
    workflow_id: str
    target_context: Any


def _completed(value: dict[str, Any]) -> _ObservationPlan:
    return _ObservationPlan("COMPLETED", canonical_json(value))


def _prepare_saved_run(
    *,
    state_root: Path,
    workspace: Path,
    allowed_roots: tuple[str, ...],
    revision: Any,
    input_data: dict[str, Any],
    port: int,
    ordinal: int,
) -> tuple[StrictWorkflowVariableRuntimeAdapter, Path, str, Any]:
    from codex_bridge.workflows.agent_contracts import TargetContext

    normalized = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        revision.definition_id,
        revision.revision,
        input_data,
    )
    run_id = f"run-{uuid4().hex}"
    workflow_id = str(uuid4())
    created_at = datetime.now(UTC)
    run_directory = state_root / run_id
    run_directory.mkdir()
    variable_binding = StrictWorkflowRunBindingInput(
        run_id=run_id,
        workflow_id=workflow_id,
        definition_id=revision.definition_id,
        definition_revision=revision.revision,
        contract_sha256=revision.contract_sha256,
        binding_digest=revision.binding_digest,
        normalized_input_sha256=normalized.normalized_input_sha256,
        created_at=created_at,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(variable_binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, allowed_roots).prepare_snapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        definition_id=revision.definition_id,
        definition_revision=revision.revision,
        workspace_root=str(workspace.resolve()),
        normalized_input=normalized,
        created_at=created_at,
    )
    context = TargetContext(
        "codex",
        "default",
        1,
        endpoint=f"http://127.0.0.1:{port}",
        workspace=str(workspace.resolve()),
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger

    AgentInvocationLedger.initialize_new_database(
        run_directory,
        checkpoint_identity_from_manifest(manifest),
        context,
    )
    reserved = _reserve_prepared_strict_run(
        state_root,
        run_id,
        client_request_id=f"d4-i1-fake-run-{ordinal:04d}",
        allowed_roots=allowed_roots,
    )
    adapter = StrictWorkflowVariableRuntimeAdapter.from_reserved_run(
        state_root,
        run_id,
        expected_workflow_id=workflow_id,
        expected_request_digest=reserved.reservation.request_digest,
        allowed_roots=allowed_roots,
    )
    return adapter, run_directory, workflow_id, context


def test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import strict_executor, worker
    from codex_bridge.workflows.agent_contracts import (
        AgentError,
        DispatchReceipt,
        Observation,
        PreparedProviderRequest,
        ProviderRegistry,
        codex_agent_capabilities,
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger

    source, _definition, contract, input_example = _read_recipe()
    state_root = tmp_path / "state"
    workspace = tmp_path / "fixture-workspace"
    state_root.mkdir()
    shutil.copytree(_FIXTURE_SEED, workspace)
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    repository.validate(source, 1, contract=contract)
    revision = repository.create(
        mutation_request_id="d4-i1-isolated-register-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )

    good_repair = _completed(_repair_report())
    success_cases = [
        _RunCase(
            name="all-success",
            input_data=copy.deepcopy(input_example),
            plans=(
                good_repair,
                _completed(_verification_report()),
                _completed(_judgment("OK")),
            ),
            expected_dispatches=3,
            repair_status="SUCCEEDED",
            repair_error_code=None,
            verification_status="SUCCEEDED",
            verification_error_code=None,
            machine_verdict="OK",
            review_status="SUCCEEDED",
            review_verdict="OK",
            combined_verdict="OK",
        ),
        _RunCase(
            name="test-ng-review-ok",
            input_data=copy.deepcopy(input_example),
            plans=(
                good_repair,
                _completed(_verification_report(exit_code=1)),
                _completed(_judgment("OK")),
            ),
            expected_dispatches=3,
            repair_status="SUCCEEDED",
            repair_error_code=None,
            verification_status="SUCCEEDED",
            verification_error_code=None,
            machine_verdict="NG",
            review_status="SUCCEEDED",
            review_verdict="OK",
            combined_verdict="NG",
        ),
        _RunCase(
            name="verification-json-invalid-review-still-runs",
            input_data=copy.deepcopy(input_example),
            plans=(
                good_repair,
                _ObservationPlan("COMPLETED", "{not json"),
                _completed(_judgment("OK")),
            ),
            expected_dispatches=3,
            repair_status="SUCCEEDED",
            repair_error_code=None,
            verification_status="FAILED",
            verification_error_code="output_invalid",
            machine_verdict="UNKNOWN",
            review_status="SUCCEEDED",
            review_verdict="OK",
            combined_verdict="UNKNOWN",
        ),
        _RunCase(
            name="repair-remote-failure-skips-followups",
            input_data=copy.deepcopy(input_example),
            plans=(_ObservationPlan("FAILED", error_code="remote_failed"),),
            expected_dispatches=1,
            repair_status="FAILED",
            repair_error_code="remote_failed",
            verification_status=None,
            verification_error_code=None,
            machine_verdict="UNKNOWN",
            review_status=None,
            review_verdict="UNKNOWN",
            combined_verdict="UNKNOWN",
            skipped=True,
        ),
    ]
    cases: list[_RunCase] = []
    for ordinal, case in enumerate(success_cases, start=1):
        case.input_data["fixture"]["operator_workspace_id"] = f"isolated-case-{ordinal}"
        case.input_data["agents"] = {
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
        }
        cases.append(case)

    prepared_runs = [
        _PreparedRun(
            case=case,
            adapter=run[0],
            run_directory=run[1],
            workflow_id=run[2],
            target_context=run[3],
        )
        for index, case in enumerate(cases, start=1)
        for run in [
            _prepare_saved_run(
                state_root=state_root,
                workspace=workspace,
                allowed_roots=allowed_roots,
                revision=revision,
                input_data=case.input_data,
                port=18044,
                ordinal=index,
            )
        ]
    ]
    plans = [plan for case in cases for plan in case.plans]

    class FakeProvider:
        def __init__(self) -> None:
            self.plans = list(plans)
            self.pending: dict[str, _ObservationPlan] = {}
            self.dispatch_count = 0
            self.observe_count = 0
            self.requests: list[dict[str, Any]] = []
            self.prompts: list[str] = []

        def capabilities(self, target: str) -> Any:
            assert target == "default"
            return codex_agent_capabilities(prepared_runs[0].target_context)

        def prepare(self, request: Any, target_context: Any) -> PreparedProviderRequest:
            assert request.operation == "invoke"
            assert target_context == prepared_runs[0].target_context
            assert request.provider == "codex"
            assert request.target == "default"
            assert request.session == {"mode": "new"}
            if request.prompt is not None:
                self.prompts.append(request.prompt)
            return PreparedProviderRequest(request, target_context)

        def preflight(self, prepared: Any) -> None:
            assert prepared.operation == "invoke"

        def dispatch(self, prepared: Any, client_request_id: str) -> DispatchReceipt:
            self.dispatch_count += 1
            assert prepared.operation == "invoke"
            assert prepared.wait is True
            assert client_request_id.startswith("cba-")
            self.requests.append(
                {
                    "options": prepared.options,
                    "timeout_seconds": prepared.timeout_seconds,
                    "wait": prepared.wait,
                    "prompt": prepared.prompt,
                }
            )
            plan = self.plans.pop(0)
            suffix = f"{self.dispatch_count:08d}"
            handle = {"thread_id": f"thread_d4_{suffix}", "turn_id": f"turn_d4_{suffix}"}
            self.pending[handle["turn_id"]] = plan
            return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

        def observe(self, observed_handle: object, target_context: Any) -> Observation:
            self.observe_count += 1
            assert isinstance(observed_handle, dict)
            assert target_context == prepared_runs[0].target_context
            plan = self.pending.pop(cast(str, observed_handle["turn_id"]))
            remote_state = {
                "COMPLETED": "completed",
                "FAILED": "failed",
                "UNKNOWN": "unknown",
                "BLOCKED": "needs_input",
                "TIMED_OUT": "timed_out",
                "INTERRUPTED": "interrupted",
                "RUNNING": "in_progress",
            }.get(plan.state)
            error = AgentError(plan.error_code) if plan.error_code is not None else None
            return Observation(
                plan.state,
                handle=observed_handle,
                remote_state=remote_state,
                final_text=plan.final_text,
                error=error,
            )

        def interrupt(self, *_args: Any) -> DispatchReceipt:
            raise AssertionError("D4-I1 recipe does not interrupt Agent calls")

    provider = FakeProvider()
    target_context = prepared_runs[0].target_context
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    monkeypatch.setattr(
        strict_executor,
        "build_codex_agent_runtime",
        lambda **_kwargs: (provider, registry, target_context),
    )

    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18044")
    strict_executor._task_action_step.cache_clear()
    strict_executor._apply_mutation_step.cache_clear()

    dbos_path = state_root / "dbos.sqlite"
    DBOS(config=worker._dbos_config(dbos_path))
    DBOS.launch()
    dispatches_before_case = 0
    try:
        for prepared_run in prepared_runs:
            case = prepared_run.case
            with SetWorkflowID(prepared_run.workflow_id):
                handle = DBOS.start_workflow(
                    strict_executor.execute_strict_ows_workflow,
                    prepared_run.run_directory.name,
                    str(state_root),
                    list(allowed_roots),
                    "authorized_agent",
                )
            workflow_result = handle.get_result()
            assert workflow_result["status"] == "succeeded"
            output = workflow_result["result"]
            Draft202012Validator(contract["output_schema"]).validate(output)
            assert output["repair_state"]["status"] == case.repair_status
            if case.repair_error_code is not None:
                assert output["repair_state"]["error"]["code"] == case.repair_error_code
            else:
                assert output["repair_state"]["error"] is None
            assert output["machine_result"]["verdict"] == case.machine_verdict
            assert output["review_state"]["judgment"]["verdict"] == case.review_verdict
            assert output["combined_result"]["verdict"] == case.combined_verdict
            if case.skipped:
                assert output["repair_gate"]["accepted"] is False
                assert output["verification_state"]["status"] is None
                assert output["verification_state"]["skipped"] is True
                assert output["review_state"]["status"] is None
                assert output["review_state"]["skipped"] is True
                assert output["machine_result"]["verdict"] == "UNKNOWN"
            else:
                assert output["repair_gate"]["accepted"] is True
                assert output["verification_state"]["status"] == case.verification_status
                assert output["verification_state"]["skipped"] is False
                assert output["review_state"]["status"] == case.review_status
                assert output["review_state"]["skipped"] is False
            assert "final_text" not in canonical_json(output)
            assert "prompt" not in canonical_json(output)

            ledger = AgentInvocationLedger.open_existing(
                prepared_run.run_directory,
                prepared_run.adapter.checkpoint_identity,
                prepared_run.target_context,
            )
            records = ledger.list_invocations(limit=10)
            assert len(records) == case.expected_dispatches
            assert all(record.operation == "invoke" for record in records)
            assert all(record.dispatch_state == "ACCEPTED" for record in records)
            assert all(record.result_json is not None for record in records)
            assert provider.dispatch_count - dispatches_before_case == case.expected_dispatches
            dispatches_before_case = provider.dispatch_count

            variables = prepared_run.adapter._store
            assert (
                variables.read_current("workflow-root", "repair_state").value
                == output["repair_state"]
            )
            assert (
                variables.read_current("workflow-root", "repair_gate").value
                == output["repair_gate"]
            )
            assert (
                variables.read_current("workflow-root", "machine_result").value
                == output["machine_result"]
            )
            assert (
                variables.read_current("workflow-root", "combined_result").value
                == output["combined_result"]
            )

        expected_options = [
            {"model": model, "reasoning_effort": effort}
            for _case in cases
            for model, effort in (
                ("repair-model", "high"),
                ("verification-model", "medium"),
                ("review-model", "low"),
            )[: (1 if _case.skipped else 3)]
        ]
        assert [request["options"] for request in provider.requests] == expected_options
        assert all(request["wait"] is True for request in provider.requests)
        assert all(request["timeout_seconds"] is None for request in provider.requests)
        assert all("JSON only" in request["prompt"] for request in provider.requests)
        request_offset = 0
        for case in cases:
            repair_prompt = provider.requests[request_offset]["prompt"]
            assert case.input_data["repair_request"] in repair_prompt
            assert case.input_data["repair_design"] in repair_prompt
            assert canonical_json(case.input_data["acceptance_criteria"]) in repair_prompt
            assert canonical_json(case.input_data["allowed_changed_files"]) in repair_prompt
            request_offset += 1
            if case.skipped:
                continue
            verification_prompt = provider.requests[request_offset]["prompt"]
            assert case.input_data["command_id"] in verification_prompt
            assert case.input_data["command"] in verification_prompt
            review_prompt = provider.requests[request_offset + 1]["prompt"]
            assert case.input_data["repair_design"] in review_prompt
            for binding_label in (
                "Repair status JSON:",
                "Repair error JSON:",
                "Repair report JSON:",
                "Repair admission JSON:",
                "Verification status JSON:",
                "Verification error JSON:",
                "Verification report JSON:",
                "Machine judgment JSON:",
            ):
                assert binding_label in review_prompt
            request_offset += 2
        assert provider.dispatch_count == sum(case.expected_dispatches for case in cases)
        assert provider.observe_count == provider.dispatch_count
        assert provider.plans == []
        assert provider.pending == {}
    finally:
        DBOS.destroy()
        strict_executor._task_action_step.cache_clear()
        strict_executor._apply_mutation_step.cache_clear()
