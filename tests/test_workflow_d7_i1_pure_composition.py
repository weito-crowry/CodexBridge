from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from jsonschema import Draft202012Validator

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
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
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.structured_loops import (
    compile_structured_loop_plan,
    normalize_structured_loop_validation_view,
)

_ROOT = Path(__file__).resolve().parents[1]
_RECIPE = _ROOT / "docs/workflow-design/phases/d7-i1-multi-issue-pure-recipe"
_TOKEN = "d7-i1-isolated-test-token"
_DEFINITIONS = "/ui-api/control/workflow-definitions"
_WORKFLOWS = "/ui-api/control/workflows"
_CHILD_ID = "00000000-0000-4000-8000-000000000001"


class _ReadyBridge:
    app_server_ready = True
    app_server_os_pid = 12345


def _read_json(name: str) -> dict[str, Any]:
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


def _config(tmp_path: Path) -> BridgeConfig:
    config = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),),
        environ={},
        config_data={},
    )
    return replace(
        config,
        ui_port=18001,
        control_token=_TOKEN,
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )


def _authorized() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


def _read_variables(database: Path, run_id: str) -> dict[str, Any]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT declaration_id, value_json FROM variable_states "
            "WHERE run_id=? AND frame_id='workflow-root' ORDER BY declaration_id",
            (run_id,),
        ).fetchall()
    return {name: json.loads(value) for name, value in rows}


def test_recipe_contract_preflight_and_pure_branch_definitions(tmp_path: Path) -> None:
    root_contract = _read_json("root-contract.json")
    child_contract = _read_json("child-contract.json")
    Draft202012Validator.check_schema(root_contract["input_schema"])
    Draft202012Validator.check_schema(root_contract["output_schema"])
    Draft202012Validator.check_schema(child_contract["input_schema"])
    Draft202012Validator.check_schema(child_contract["output_schema"])

    root_compiled = compile_contract(root_contract)
    child_compiled = compile_contract(child_contract)
    valid_inputs = [
        _read_json("input.all-accepted.example.json"),
        _read_json("input-rejected-stop.example.json"),
        _read_json("input-unknown-stop.example.json"),
        _read_json("input-duplicate-id.example.json"),
        _read_json("input-short-fixture.example.json"),
    ]
    for value in valid_inputs:
        normalize_input(root_compiled, value)

    for invalid in (
        {"issues": [], "max_attempts": 2},
        {"issues": valid_inputs[0]["issues"]},
        {"issues": valid_inputs[0]["issues"], "max_attempts": 0},
    ):
        with pytest.raises(ContractInputInvalid):
            normalize_input(root_compiled, invalid)

    root = parse_workflow_text(_recipe_source("root.yaml", child_id=_CHILD_ID))
    child = parse_workflow_text(_recipe_source("child.yaml"))
    _validate_workflow_for_d6(
        root,
        max_live_codex_jobs=1,
        strict_contract=root_compiled,
    )
    child_plan = compile_structured_loop_plan(child, strict_contract=child_compiled)
    normalize_structured_loop_validation_view(child, child_plan, child_compiled)
    validate_workflow(child, strict_contract=child_compiled, max_live_codex_jobs=1)
    repository = StrictWorkflowDefinitionRepository(tmp_path)
    root_validation = repository.validate_d6(
        _recipe_source("root.yaml", child_id=_CHILD_ID),
        1,
        contract=root_contract,
    )
    child_validation = repository.validate(
        _recipe_source("child.yaml"),
        1,
        contract=child_contract,
    )
    assert root_validation.definition == root
    assert child_validation.definition == child

    preflight = _task_spec(root, "validate-batch-input")["set"]
    duplicate = evaluate_jq(
        preflight,
        _read_json("input-duplicate-id.example.json"),
        strict_contract=root_compiled,
    )
    assert duplicate == {
        "duplicate_issue_ids": ["duplicate-id"],
        "fixture_attempts_too_short": False,
        "valid": False,
    }
    short_fixture = evaluate_jq(
        preflight,
        _read_json("input-short-fixture.example.json"),
        strict_contract=root_compiled,
    )
    assert short_fixture["valid"] is False
    assert short_fixture["fixture_attempts_too_short"] is True

    root_call = _task_spec(root, "invoke-repair-child")["with"]
    assert root_call["definition_id"] == _CHILD_ID
    assert root_call["revision"] == 1
    assert _task_spec(root, "process-issues")["metadata"]["codexbridge-loop"] == {
        "version": 1,
        "mode": "for",
    }
    assert _task_spec(child, "attempt-loop")["metadata"]["codexbridge-loop"]["mode"] == (
        "repeat-until"
    )


@pytest.mark.asyncio
async def test_native_d7_composition_stops_and_replays_child_receipts(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    app = create_ui_app(
        _ReadyBridge(),
        ActivityStore(),
        _config(tmp_path),
        workflow_service=service,
        workflow_definitions=repository,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 2345))
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://localhost",
        ) as client:
            child_response = await client.post(
                _DEFINITIONS,
                headers=_authorized(),
                json={
                    "mutation_request_id": "d7-i1-child-create-01",
                    "source_yaml": _recipe_source("child.yaml"),
                    "max_live_codex_jobs": 1,
                    "contract": _read_json("child-contract.json"),
                },
            )
            assert child_response.status_code == 201, child_response.text
            child_id = child_response.json()["definition_id"]
            root_response = await client.post(
                _DEFINITIONS,
                headers=_authorized(),
                json={
                    "mutation_request_id": "d7-i1-root-create-01",
                    "source_yaml": _recipe_source("root.yaml", child_id=child_id),
                    "max_live_codex_jobs": 1,
                    "contract": _read_json("root-contract.json"),
                },
            )
            assert root_response.status_code == 201, root_response.text
            root_id = root_response.json()["definition_id"]

            async def run_case(
                client_request_id: str,
                filename: str,
            ) -> tuple[str, str, dict[str, Any]]:
                started = await client.post(
                    f"{_DEFINITIONS}/{root_id}/runs",
                    headers=_authorized(),
                    json={
                        "client_request_id": client_request_id,
                        "revision": 1,
                        "workspace_root": str(workspace),
                        "input": _read_json(filename),
                    },
                )
                assert started.status_code == 202, started.text
                run = started.json()
                run_id = run["run_id"]
                workflow_id = run["workflow_id"]
                result_response = None
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    result_response = await client.get(
                        f"{_WORKFLOWS}/{workflow_id}/result",
                        headers=_authorized(),
                    )
                    if result_response.status_code != 202:
                        break
                    await asyncio.sleep(0.1)
                assert result_response is not None
                assert result_response.status_code == 200, result_response.text
                assert result_response.json()["status"] == "succeeded"

                record = manager._records[run_id]
                assert record.exit_task is not None
                await asyncio.wait_for(asyncio.shield(record.exit_task), timeout=20)
                pending_sync = [task for task in manager._lifecycle_sync_tasks if not task.done()]
                if pending_sync:
                    await asyncio.wait_for(
                        asyncio.gather(*pending_sync),
                        timeout=30,
                    )
                return run_id, workflow_id, result_response.json()["result"]

            invalid_empty = await client.post(
                f"{_DEFINITIONS}/{root_id}/runs",
                headers=_authorized(),
                json={
                    "client_request_id": "d7-i1-empty-input-0001",
                    "revision": 1,
                    "workspace_root": str(workspace),
                    "input": {"issues": [], "max_attempts": 2},
                },
            )
            assert invalid_empty.status_code in {400, 422}
            assert StrictWorkflowRequestStore(state_root).inspect().request_count == 0

            run_id, workflow_id, accepted = await run_case(
                "d7-i1-native-accepted-0001",
                "input.all-accepted.example.json",
            )
            assert accepted == {
                "business_status": "ACCEPTED",
                "termination": "all_accepted",
                "stop_issue_id": None,
                "stop_reason": "all_accepted",
                "received_issue_count": 2,
                "started_issue_count": 2,
                "accepted_count": 2,
                "rejected_count": 0,
                "unknown_count": 0,
                "not_started_count": 0,
                "input_errors": [],
                "results": [
                    {
                        "issue_id": "sample-issue-a",
                        "attempt_count": 2,
                        "business_status": "ACCEPTED",
                        "termination": "condition",
                        "last_verdict": "OK",
                        "last_findings": [],
                        "ng_attempt_findings": [
                            {
                                "attempt_number": 1,
                                "findings": ["sample-a-first-attempt"],
                            }
                        ],
                    },
                    {
                        "issue_id": "sample-issue-b",
                        "attempt_count": 1,
                        "business_status": "ACCEPTED",
                        "termination": "condition",
                        "last_verdict": "OK",
                        "last_findings": [],
                        "ng_attempt_findings": [],
                    },
                ],
            }
            run_directory = state_root / run_id
            root_values = _read_variables(run_directory / "variables.sqlite", run_id)
            assert root_values["issue_results"] == accepted["results"]
            with sqlite3.connect(run_directory / "dbos.sqlite") as connection:
                dbos_rows = connection.execute(
                    "SELECT workflow_uuid, status, parent_workflow_id "
                    "FROM workflow_status ORDER BY workflow_uuid"
                ).fetchall()
            assert len(dbos_rows) == 3
            assert all(row[1] == "SUCCESS" for row in dbos_rows)
            assert sum(row[2] is None for row in dbos_rows) == 1
            receipt_database = run_directory / "child-invocations.sqlite"
            with sqlite3.connect(receipt_database) as connection:
                receipt_count = connection.execute(
                    "SELECT COUNT(*) FROM child_receipts"
                ).fetchone()[0]
                child_bindings = connection.execute(
                    "SELECT binding_json FROM child_invocations "
                    "ORDER BY created_at, invocation_sha256"
                ).fetchall()
            assert receipt_count == 2
            child_states = []
            for (binding_json,) in child_bindings:
                child_id_value = json.loads(binding_json)["child_execution_id"]
                child_states.append(
                    _read_variables(
                        run_directory / "children" / child_id_value / "variables.sqlite",
                        child_id_value,
                    )
                )
            assert [state["ng_attempt_findings"] for state in child_states] == [
                [{"attempt_number": 1, "findings": ["sample-a-first-attempt"]}],
                [],
            ]

            replay = await client.post(
                f"{_DEFINITIONS}/{root_id}/runs",
                headers=_authorized(),
                json={
                    "client_request_id": "d7-i1-native-accepted-0001",
                    "revision": 1,
                    "workspace_root": str(workspace),
                    "input": _read_json("input.all-accepted.example.json"),
                },
            )
            assert replay.status_code == 202
            assert replay.json()["run_id"] == run_id
            assert len([path for path in state_root.iterdir() if path.name.startswith("run-")]) == 1

            recovered = await manager.start_worker(
                run_directory,
                mode="recover",
                workspace_root=workspace,
                max_live_codex_jobs=1,
                strict_runtime=True,
                strict_child_workflows=True,
            )
            recovered_status = await recovered.wait(timeout_seconds=30)
            assert recovered_status.state == "completed"
            assert recovered_status.returncode == 0
            pending_sync = [task for task in manager._lifecycle_sync_tasks if not task.done()]
            if pending_sync:
                await asyncio.wait_for(asyncio.gather(*pending_sync), timeout=30)
            assert _read_variables(run_directory / "variables.sqlite", run_id) == root_values
            with sqlite3.connect(receipt_database) as connection:
                assert (
                    connection.execute("SELECT COUNT(*) FROM child_receipts").fetchone()[0]
                    == receipt_count
                )
            assert workflow_id in {row[0] for row in dbos_rows if row[2] is None}

            _reject_run_id, _reject_workflow_id, rejected = await run_case(
                "d7-i1-native-rejected-0001",
                "input-rejected-stop.example.json",
            )
            assert rejected["business_status"] == "REJECTED"
            assert rejected["termination"] == "stopped_on_rejection"
            assert rejected["started_issue_count"] == 1
            assert rejected["rejected_count"] == 1
            assert rejected["not_started_count"] == 1
            assert rejected["results"][0]["attempt_count"] == 2
            assert rejected["results"][1]["business_status"] == "NOT_STARTED"
            assert rejected["results"][1]["attempt_count"] == 0
            assert rejected["stop_issue_id"] == "sample-rejected-issue"

            _unknown_run_id, _unknown_workflow_id, unknown = await run_case(
                "d7-i1-native-unknown-0001",
                "input-unknown-stop.example.json",
            )
            assert unknown["business_status"] == "UNKNOWN"
            assert unknown["termination"] == "stopped_on_unknown"
            assert unknown["started_issue_count"] == 1
            assert unknown["unknown_count"] == 1
            assert unknown["not_started_count"] == 1
            assert unknown["results"][0]["attempt_count"] == 1
            assert unknown["results"][0]["last_verdict"] == "UNKNOWN"
            assert unknown["results"][1]["business_status"] == "NOT_STARTED"
            assert unknown["results"][1]["attempt_count"] == 0
            assert unknown["stop_issue_id"] == "sample-unknown-issue"

            _duplicate_run_id, _duplicate_workflow_id, duplicate = await run_case(
                "d7-i1-native-duplicate-0001",
                "input-duplicate-id.example.json",
            )
            assert duplicate["business_status"] == "INVALID_INPUT"
            assert duplicate["termination"] == "invalid_input"
            assert duplicate["started_issue_count"] == 0
            assert duplicate["input_errors"] == ["duplicate_issue_id"]
            assert duplicate["results"] == []

            _short_run_id, _short_workflow_id, short_fixture = await run_case(
                "d7-i1-native-short-fixture-0001",
                "input-short-fixture.example.json",
            )
            assert short_fixture["business_status"] == "INVALID_INPUT"
            assert short_fixture["input_errors"] == ["fixture_attempts_shorter_than_max_attempts"]
            assert short_fixture["started_issue_count"] == 0
            assert short_fixture["results"] == []
    finally:
        await manager.shutdown()
