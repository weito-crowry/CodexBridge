from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
import yaml

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.manager import (
    WorkflowManagerError,
    WorkflowWorkerManager,
    WorkflowWorkerStatus,
)
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowService,
)
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore

_TOKEN = "d6-i5c2-test-token"
_DEFINITIONS = "/ui-api/control/workflow-definitions"
_WORKFLOWS = "/ui-api/control/workflows"


class _ReadyBridge:
    app_server_ready = True
    app_server_os_pid = 12345


def _contract(*, child: bool = False) -> dict[str, Any]:
    from codex_bridge.workflows.contracts import DRAFT_2020_12

    if child:
        return {
            "contract_version": 1,
            "input_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "optional": {"type": "string", "default": "default"},
                },
                "required": ["item"],
                "additionalProperties": False,
            },
            "output_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "properties": {
                    "accepted": {"type": "boolean"},
                    "item": {"type": "string"},
                    "optional": {"type": "string"},
                },
                "required": ["accepted", "item", "optional"],
                "additionalProperties": False,
            },
            "variables": [],
        }
    return {
        "contract_version": 1,
        "input_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}}},
            "required": ["items"],
            "additionalProperties": False,
        },
        "output_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"accepted": {"type": "boolean"}, "seen": {"type": "integer"}},
            "required": ["accepted", "seen"],
            "additionalProperties": False,
        },
        "variables": [],
    }


def _yaml(name: str, tasks: list[dict[str, Any]]) -> str:
    return yaml.safe_dump(
        {
            "document": {
                "dsl": "1.0.3",
                "namespace": "codexbridge",
                "name": name,
                "version": "1.0.0",
            },
            "evaluate": {"language": "jq", "mode": "strict"},
            "do": tasks,
        },
        sort_keys=False,
        allow_unicode=True,
    )


def _child_yaml(name: str = "i5c2-child") -> str:
    return _yaml(
        name,
        [
            {
                "result": {
                    "set": {
                        "accepted": True,
                        "item": "${ .item }",
                        "optional": "${ .optional }",
                    }
                }
            }
        ],
    )


def _root_yaml(child_id: str, *, name: str = "i5c2-root") -> str:
    call = {
        "call": "codexbridge-workflow",
        "with": {
            "definition_id": child_id,
            "revision": 1,
            "input": {"item": "${ $item }"},
        },
    }
    return _yaml(
        name,
        [
            {
                "items_loop": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [
                        {"invoke_child": call},
                        {"invoke_child_again": call},
                    ],
                }
            },
            {
                "summarize": {
                    "set": {
                        "accepted": '${ all(.[]; .accepted and .optional == "default") }',
                        "seen": "${ length }",
                    }
                }
            },
        ],
    )


def _config(tmp_path: Path, *, enable_d6: bool) -> BridgeConfig:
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
        workflow_strict_child_workflows_enabled=enable_d6,
    )


def _authorized() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


@pytest.mark.asyncio
async def test_saved_d6_api_runs_native_worker_and_projects_terminal_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.d6_tree_projection import D6RootWorkerObservationV1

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
        _config(tmp_path, enable_d6=True),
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
                    "mutation_request_id": "d6-i5c2-child-create-01",
                    "source_yaml": _child_yaml(),
                    "max_live_codex_jobs": 1,
                    "contract": _contract(child=True),
                },
            )
            assert child_response.status_code == 201, child_response.text
            child_id = child_response.json()["definition_id"]
            root_source = _root_yaml(child_id)
            root_response = await client.post(
                _DEFINITIONS,
                headers=_authorized(),
                json={
                    "mutation_request_id": "d6-i5c2-root-create-01",
                    "source_yaml": root_source,
                    "max_live_codex_jobs": 1,
                    "contract": _contract(),
                },
            )
            assert root_response.status_code == 201, root_response.text
            root = root_response.json()
            root_id = root["definition_id"]

            updated = await client.put(
                f"{_DEFINITIONS}/{root_id}",
                headers={**_authorized(), "if-match": root["etag"]},
                json={
                    "mutation_request_id": "d6-i5c2-root-update-01",
                    "source_yaml": _root_yaml(child_id, name="i5c2-root-v2"),
                    "max_live_codex_jobs": 1,
                    "contract": _contract(),
                },
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["revision"] == 2

            disabled_manager = WorkflowWorkerManager(
                state_root=state_root,
                allowed_roots=(str(tmp_path),),
                enable_isolated_strict_runtime=True,
                enable_strict_child_workflows=False,
            )
            disabled_service = WorkflowService(
                disabled_manager,
                codex_bridge_port=18001,
                enable_isolated_strict_runtime=True,
                enable_strict_child_workflows=False,
            )
            disabled_app = create_ui_app(
                _ReadyBridge(),
                ActivityStore(),
                _config(tmp_path, enable_d6=False),
                workflow_service=disabled_service,
                workflow_definitions=repository,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=disabled_app, client=("127.0.0.1", 2345)),
                base_url="http://localhost",
            ) as disabled_client:
                denied = await disabled_client.post(
                    _DEFINITIONS,
                    headers=_authorized(),
                    json={
                        "mutation_request_id": "d6-i5c2-default-deny",
                        "source_yaml": _root_yaml(child_id, name="disabled-root"),
                        "max_live_codex_jobs": 1,
                        "contract": _contract(),
                    },
                )
                assert denied.status_code == 400
                disabled_start = await disabled_client.post(
                    f"{_DEFINITIONS}/{root_id}/runs",
                    headers=_authorized(),
                    json={
                        "client_request_id": "d6-i5c2-disabled-start-01",
                        "revision": 1,
                        "workspace_root": str(workspace),
                        "input": {"items": ["must-not-run"]},
                    },
                )
                assert disabled_start.status_code == 503, disabled_start.text
                assert StrictWorkflowRequestStore(state_root).inspect().request_count == 0
                assert len([p for p in state_root.iterdir() if p.name.startswith("run-")]) == 0
            await disabled_manager.shutdown()

            listed = await client.get(_DEFINITIONS, headers=_authorized())
            detail = await client.get(f"{_DEFINITIONS}/{root_id}", headers=_authorized())
            exact = await client.get(f"{_DEFINITIONS}/{root_id}/revisions/1", headers=_authorized())
            assert listed.status_code == detail.status_code == exact.status_code == 200
            assert len(listed.json()["definitions"]) == 2
            assert detail.json()["revision"] == 2
            assert exact.json()["revision"] == 1

            started = await client.post(
                f"{_DEFINITIONS}/{root_id}/runs",
                headers=_authorized(),
                json={
                    "client_request_id": "d6-i5c2-native-run-0001",
                    "revision": 1,
                    "workspace_root": str(workspace),
                    "input": {"items": ["alpha", "beta"]},
                },
            )
            assert started.status_code == 202, started.text
            run = started.json()
            workflow_id = run["workflow_id"]
            run_id = run["run_id"]
            result_response = None
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                result_response = await client.get(
                    f"{_WORKFLOWS}/{workflow_id}/result",
                    headers=_authorized(),
                )
                if result_response.status_code != 202:
                    break
                await asyncio.sleep(0.1)
            assert result_response is not None, "result endpoint was not queried"
            assert result_response.status_code == 200, result_response.text
            assert result_response.json()["status"] == "succeeded"
            assert result_response.json()["result"] == {"accepted": True, "seen": 2}

            detail_run = await client.get(f"{_WORKFLOWS}/{workflow_id}", headers=_authorized())
            listed_runs = await client.get(_WORKFLOWS, headers=_authorized())
            replay = await client.post(
                f"{_DEFINITIONS}/{root_id}/runs",
                headers=_authorized(),
                json={
                    "client_request_id": "d6-i5c2-native-run-0001",
                    "revision": 1,
                    "workspace_root": str(workspace),
                    "input": {"items": ["alpha", "beta"]},
                },
            )
            assert detail_run.status_code == 200
            assert detail_run.json()["status"] == "succeeded"
            assert any(
                item["workflow_id"] == workflow_id for item in listed_runs.json()["workflows"]
            )
            assert replay.status_code == 202
            assert replay.json()["run_id"] == run_id
            assert len([p for p in state_root.iterdir() if p.name.startswith("run-")]) == 1

        with sqlite3.connect(state_root / run_id / "dbos.sqlite") as connection:
            rows = connection.execute(
                "SELECT workflow_uuid, status, parent_workflow_id "
                "FROM workflow_status ORDER BY workflow_uuid"
            ).fetchall()
        assert len(rows) == 5
        root_rows = [row for row in rows if row[2] is None]
        assert len(root_rows) == 1 and root_rows[0][1] == "SUCCESS"
        assert all(row[1] == "SUCCESS" for row in rows)
        with sqlite3.connect(state_root / run_id / "child-invocations.sqlite") as connection:
            receipt_count = connection.execute("SELECT COUNT(*) FROM child_receipts").fetchone()[0]
        assert receipt_count == 4

        request_row = service_module._find_request_base(state_root, "d6-i5c2-native-run-0001")
        assert request_row is not None
        run_dir = state_root / run_id
        status_path = run_dir / "worker-entry-status.json"
        completed_status = status_path.read_bytes()
        fake_live_manager_status = WorkflowWorkerStatus(
            run_id=run_id,
            state="running",
            pid=os.getpid(),
            returncode=None,
            workflow_id=workflow_id,
        )

        def no_live_dbos_child(*_args: Any, **_kwargs: Any) -> D6RootWorkerObservationV1:
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)

        try:
            status_path.write_text(
                '{"state":"running","exit_code":null,"error_code":null}\n',
                encoding="utf-8",
            )
            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    no_live_dbos_child,
                )
                publication_window = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=fake_live_manager_status,
                )
        finally:
            status_path.write_bytes(completed_status)
        assert publication_window.status == "running"
        assert publication_window.result is None
    finally:
        await manager.shutdown()


def test_request_v2_migration_command_requires_explicit_stopped_confirmation(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "requests"
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    backup = tmp_path / "requests-v1.backup"
    script = Path(__file__).resolve().parents[1] / "scripts" / "migrate_workflow_requests_v2.py"
    common = [
        sys.executable,
        str(script),
        "--state-root",
        str(state_root),
        "--backup-path",
        str(backup),
    ]

    denied = subprocess.run(common, capture_output=True, text=True, check=False)
    assert denied.returncode == 2
    assert StrictWorkflowRequestStore(state_root).inspect().user_version == 1

    migrated = subprocess.run(
        [*common, "--workers-stopped"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert migrated.returncode == 0, migrated.stderr
    assert backup.is_file()
    assert StrictWorkflowRequestStore(state_root).inspect().user_version == 2


@pytest.mark.asyncio
async def test_d6_manager_flag_and_root_admission_keep_workspace_and_capacity_gates(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    workspaces = [tmp_path / f"workspace-{index}" for index in range(1, 4)]
    for workspace in workspaces:
        workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child = repository.create(
        mutation_request_id="d6-i5c2-cap-child-01",
        source_yaml=_child_yaml("capacity-child"),
        max_live_codex_jobs=1,
        contract=_contract(child=True),
    )
    root = repository.create_d6(
        mutation_request_id="d6-i5c2-cap-root-01",
        source_yaml=_root_yaml(child.definition_id, name="capacity-root"),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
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
    try:
        first = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-i5c2-cap-request-01",
            input_data={"items": ["one"]},
            workspace_root=str(workspaces[0]),
        )
        disabled_manager = WorkflowWorkerManager(
            state_root=state_root,
            allowed_roots=(str(tmp_path),),
            enable_isolated_strict_runtime=True,
            enable_strict_child_workflows=False,
        )
        with pytest.raises(WorkflowManagerError):
            await disabled_manager.start_worker(
                first.run_directory,
                mode="start",
                workspace_root=workspaces[0],
                max_live_codex_jobs=1,
                strict_runtime=True,
                strict_child_workflows=True,
            )
        assert disabled_manager._records == {}
        await disabled_manager.shutdown()

        with pytest.raises(WorkflowConcurrencyConflict):
            await service.start_saved_workflow(
                repository=repository,
                definition_id=root.definition_id,
                revision=1,
                client_request_id="d6-i5c2-cap-overlap-01",
                input_data={"items": ["one"]},
                workspace_root=str(workspaces[0]),
            )

        service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-i5c2-cap-request-02",
            input_data={"items": ["two"]},
            workspace_root=str(workspaces[1]),
        )
        with pytest.raises(WorkflowConcurrencyConflict):
            await service.start_saved_workflow(
                repository=repository,
                definition_id=root.definition_id,
                revision=1,
                client_request_id="d6-i5c2-cap-full-01",
                input_data={"items": ["three"]},
                workspace_root=str(workspaces[2]),
            )

        assert StrictWorkflowRequestStore(state_root).inspect().request_count == 2
        assert len([path for path in state_root.iterdir() if path.name.startswith("run-")]) == 2
        assert manager._records == {}
        shutdown_report = await manager.shutdown()
        assert shutdown_report.ownership_complete is True
        assert shutdown_report.owned_turns == frozenset()
    finally:
        await manager.shutdown()
