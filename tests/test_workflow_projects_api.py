from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import httpx2 as httpx
import pytest

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.observability import ObservabilityLogger
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.definitions import WorkflowDefinitionRepository
from codex_bridge.workflows.service import WorkflowService
from tests.test_workflow_saved_api import FakeBridge, _transport
from tests.test_workflows_api import _workflow_yaml
from tests.test_workflows_service import FakeWorkerManager

_TOKEN = "workflow-projects-api-token"
_BASE = "/ui-api/control/workflow-definitions"
_WORKSPACE = "project-workspace"


def _headers() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


def _app(
    tmp_path: Path,
    *,
    project_path: Path | None = None,
    allowed_root: Path | None = None,
    observer: ObservabilityLogger | None = None,
):
    workspace = project_path or tmp_path / _WORKSPACE
    workspace.mkdir(parents=True, exist_ok=True)
    (tmp_path / "legacy-workspace").mkdir(exist_ok=True)
    root = allowed_root or tmp_path
    state_root = tmp_path / "state" / "workflows"
    repository = WorkflowDefinitionRepository(state_root)
    manager = FakeWorkerManager(state_root, workspace, allowed_roots=(root,))
    service = WorkflowService(manager, codex_bridge_port=18001)
    config = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(root),),
        environ={},
        config_data={
            "projects": {
                "project-key": {
                    "name": "Project display name",
                    "workspaces": {
                        "workspace-key": {
                            "name": "Primary workspace",
                            "path": str(workspace),
                        }
                    },
                }
            }
        },
    )
    settings = replace(config, ui_port=18001, control_token=_TOKEN)
    app = create_ui_app(
        FakeBridge(),
        ActivityStore(),
        settings,
        workflow_service=service,
        workflow_definitions=repository,
        observability=observer,
    )
    return app, repository, manager, workspace


@pytest.mark.asyncio
async def test_workflow_ui_server_logs_correlated_safe_request_observations(tmp_path: Path) -> None:
    log_path = tmp_path / "bridge-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    app, _repository, _manager, _workspace_path = _app(tmp_path, observer=observer)
    request_id = "b" * 32

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        success = await client.get(
            "/ui-api/control/workflow-projects",
            headers={**_headers(), "X-CodexBridge-Request-ID": request_id},
        )
        assert success.status_code == 200
        summary = await client.get(
            "/ui-api/control/workflow-definitions-summary?limit=1&project_id=private-query-value",
            headers={**_headers(), "X-CodexBridge-Request-ID": "private-invalid-request-id"},
        )
        assert summary.status_code == 200
        detail = await client.get(
            "/ui-api/control/workflow-definitions/private-definition-path-value",
            headers=_headers(),
        )
        assert detail.status_code == 400
        validation = await client.post(
            "/ui-api/control/workflow-definitions/validate",
            headers={**_headers(), "X-CodexBridge-Request-ID": "c" * 32},
            json={
                "source_yaml": "private-server-payload-value",
                "max_live_codex_jobs": 1,
            },
        )
        assert 100 <= validation.status_code <= 599

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    request_records = [
        record for record in records if record["event"] == "workflow.ui.server.request"
    ]
    assert len(request_records) == 4
    assert request_records[0]["request_id"] == request_id
    assert request_records[0]["route_template"] == "/ui-api/control/workflow-projects"
    assert request_records[0]["method"] == "GET"
    assert request_records[0]["status"] == 200
    assert request_records[0]["elapsed_ms"] >= 0
    assert request_records[1]["route_template"] == "/ui-api/control/workflow-definitions-summary"
    assert request_records[1]["request_id"] != "private-invalid-request-id"
    assert len(request_records[1]["request_id"]) == 32
    assert (
        request_records[2]["route_template"]
        == "/ui-api/control/workflow-definitions/{definition_id}"
    )
    assert request_records[2]["status"] == 400
    assert request_records[2]["error_kind"] == "http_error"
    assert request_records[3]["request_id"] == "c" * 32
    assert request_records[3]["route_template"] == "/ui-api/control/workflow-definitions/validate"
    assert request_records[3]["method"] == "POST"
    stage_records = [record for record in records if record["event"] == "workflow.ui.server.stage"]
    assert len(stage_records) == 1
    assert stage_records[0]["stage"] == "definition.revision_read"
    assert stage_records[0]["error_kind"] == "worker_error"

    log_text = log_path.read_text(encoding="utf-8")
    for secret in (
        _TOKEN,
        "private-query-value",
        "private-invalid-request-id",
        "private-definition-path-value",
        "private-server-payload-value",
    ):
        assert secret not in log_text


def _save(repository: WorkflowDefinitionRepository, name: str):
    return repository.create(
        mutation_request_id=f"project-api-create-{name}",
        source_yaml=_workflow_yaml(name).replace("fixed-codex-job", name),
        max_live_codex_jobs=1,
    )


@pytest.mark.asyncio
async def test_workflow_detail_and_history_stage_timings_are_correlated_and_safe(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "workflow-stage-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    app, repository, _manager, _workspace = _app(tmp_path, observer=observer)
    saved = _save(repository, "workflow-stage-observation")
    detail_request_id = "d" * 32
    history_request_id = "e" * 32

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        detail = await client.get(
            f"{_BASE}/{saved.definition_id}",
            headers={**_headers(), "X-CodexBridge-Request-ID": detail_request_id},
        )
        history = await client.get(
            f"/ui-api/control/workflows-summary?limit=50&definition_id={saved.definition_id}&revision=1",
            headers={**_headers(), "X-CodexBridge-Request-ID": history_request_id},
        )

    assert detail.status_code == 200
    assert detail.json()["revision"] == 1
    assert history.status_code == 200
    assert history.json()["workflows"] == []

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    detail_stages = {
        record["stage"]: record
        for record in records
        if record.get("event") == "workflow.ui.server.stage"
        and record.get("request_id") == detail_request_id
    }
    history_stages = {
        record["stage"]: record
        for record in records
        if record.get("event") == "workflow.ui.server.stage"
        and record.get("request_id") == history_request_id
    }
    assert set(detail_stages) == {
        "definition.revision_read",
        "definition.response_projection",
    }
    assert set(history_stages) == {
        "history.ledger_read_initial",
        "history.evidence_signature",
        "history.ledger_read_recheck",
        "history.cache_projection",
        "history.response_projection",
    }
    for stage in (
        "definition.revision_read",
        "history.ledger_read_initial",
        "history.evidence_signature",
        "history.ledger_read_recheck",
    ):
        event = detail_stages.get(stage) or history_stages[stage]
        assert event["executor_wait_ms"] >= 0
        assert event["worker_elapsed_ms"] >= 0
        assert event["stage_elapsed_ms"] >= event["worker_elapsed_ms"]
    for stage in (
        "definition.response_projection",
        "history.cache_projection",
        "history.response_projection",
    ):
        event = detail_stages.get(stage) or history_stages[stage]
        assert event["stage_elapsed_ms"] >= 0

    log_text = log_path.read_text(encoding="utf-8")
    for private_value in (_TOKEN, saved.definition_id, "workflow-stage-observation"):
        assert private_value not in log_text


@pytest.mark.asyncio
async def test_workflow_ui_stage_ids_remain_separate_for_four_concurrent_requests(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "workflow-stage-parallel.jsonl"
    observer = ObservabilityLogger(log_path)
    app, repository, _manager, _workspace = _app(tmp_path, observer=observer)
    saved = _save(repository, "workflow-stage-parallel")
    requests = (
        ("detail", f"{_BASE}/{saved.definition_id}", "1" * 32),
        ("detail", f"{_BASE}/{saved.definition_id}", "2" * 32),
        ("history", "/ui-api/control/workflows-summary?limit=50", "3" * 32),
        ("history", "/ui-api/control/workflows-summary?limit=50", "4" * 32),
    )

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        responses = await asyncio.gather(
            *(
                client.get(
                    path,
                    headers={**_headers(), "X-CodexBridge-Request-ID": request_id},
                )
                for _kind, path, request_id in requests
            )
        )

    assert [response.status_code for response in responses] == [200, 200, 200, 200]
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    request_ids = {request_id for _kind, _path, request_id in requests}
    server_requests = [
        record for record in records if record.get("event") == "workflow.ui.server.request"
    ]
    stages = [record for record in records if record.get("event") == "workflow.ui.server.stage"]
    assert len(server_requests) == 4
    assert {record["request_id"] for record in server_requests} == request_ids
    for request_kind, _path, request_id in requests:
        request_stages = {
            record["stage"] for record in stages if record["request_id"] == request_id
        }
        expected = (
            {"definition.revision_read", "definition.response_projection"}
            if request_kind == "detail"
            else {
                "history.ledger_read_initial",
                "history.evidence_signature",
                "history.ledger_read_recheck",
                "history.cache_projection",
                "history.response_projection",
            }
        )
        assert request_stages == expected
    assert saved.definition_id not in log_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_projects_metadata_workspace_run_and_revision_history_are_consistent(
    tmp_path: Path, monkeypatch
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    app, repository, manager, workspace = _app(tmp_path)
    first = _save(repository, "project-run-first")
    second = _save(repository, "project-run-second")
    mismatched = _save(repository, "project-run-mismatched")
    repository.update_metadata(
        mismatched.definition_id,
        project_id="different-project",
        title=None,
        expected_version=0,
    )
    unassigned = _save(repository, "project-run-unassigned")

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        projects = await client.get("/ui-api/control/workflow-projects", headers=_headers())
        assert projects.status_code == 200
        assert projects.json()["projects"] == [
            {
                "id": "project-key",
                "name": "Project display name",
                "workspaces": [
                    {
                        "id": "workspace-key",
                        "name": "Primary workspace",
                        "path": str(workspace),
                    }
                ],
            }
        ]

        initial = await client.get(f"{_BASE}/{first.definition_id}/metadata", headers=_headers())
        assert initial.status_code == 200
        assert initial.json()["version"] == 0

        saved_metadata = await client.patch(
            f"{_BASE}/{first.definition_id}/metadata",
            headers=_headers(),
            json={"project_id": "project-key", "title": "Project workflow", "expected_version": 0},
        )
        assert saved_metadata.status_code == 200
        assert saved_metadata.json()["version"] == 1
        assert repository.get(first.definition_id) == first

        project_list = await client.get(
            f"{_BASE}-summary?project_id=project-key", headers=_headers()
        )
        assert project_list.status_code == 200
        assert [row["definition_id"] for row in project_list.json()["definitions"]] == [
            first.definition_id
        ]
        assert project_list.json()["definitions"][0]["title"] == "Project workflow"

        stale_update = await client.patch(
            f"{_BASE}/{first.definition_id}/metadata",
            headers=_headers(),
            json={"project_id": None, "title": None, "expected_version": 0},
        )
        assert stale_update.status_code == 409
        assert stale_update.json()["error"] == "metadata_conflict"

        first_run = await client.post(
            f"{_BASE}/{first.definition_id}/runs",
            headers=_headers(),
            json={
                "client_request_id": "project-api-first-run",
                "revision": 1,
                "project_id": "project-key",
                "workspace_id": "workspace-key",
                "input": {},
            },
        )
        assert first_run.status_code == 202
        assert manager.start_calls[-1][1] == workspace

        dispatched_runs = len(manager.start_calls)
        for saved, request_id in (
            (mismatched, "project-api-mismatched-run"),
            (unassigned, "project-api-unassigned-run"),
        ):
            rejected_run = await client.post(
                f"{_BASE}/{saved.definition_id}/runs",
                headers=_headers(),
                json={
                    "client_request_id": request_id,
                    "revision": 1,
                    "project_id": "project-key",
                    "workspace_id": "workspace-key",
                    "input": {},
                },
            )
            assert rejected_run.status_code == 400
            assert len(manager.start_calls) == dispatched_runs

        second_workspace = tmp_path / "legacy-workspace"
        second_run = await client.post(
            f"{_BASE}/{second.definition_id}/runs",
            headers=_headers(),
            json={
                "client_request_id": "project-api-second-run",
                "revision": 1,
                "workspace_root": str(second_workspace),
                "input": {},
            },
        )
        assert second_run.status_code == 202

        exact_history = await client.get(
            f"/ui-api/control/workflows-summary?limit=1&definition_id={first.definition_id}&revision=1",
            headers=_headers(),
        )
        assert exact_history.status_code == 200
        assert [row["workflow_id"] for row in exact_history.json()["workflows"]] == [
            first_run.json()["workflow_id"]
        ]

        with sqlite3.connect(tmp_path / "state" / "workflows" / "requests.sqlite") as database:
            database.execute(
                "DELETE FROM workflow_request_sources WHERE run_id = ?",
                (second_run.json()["run_id"],),
            )
        unassigned_history = await client.get(
            "/ui-api/control/workflows-summary?limit=1&unassigned=true",
            headers=_headers(),
        )
        assert unassigned_history.status_code == 200
        assert [row["workflow_id"] for row in unassigned_history.json()["workflows"]] == [
            second_run.json()["workflow_id"]
        ]


@pytest.mark.asyncio
async def test_registered_workspace_does_not_grant_access_outside_allowed_roots(
    tmp_path: Path, monkeypatch
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    approved_root = tmp_path / "approved"
    approved_root.mkdir()
    external_workspace = tmp_path / "outside-allowed-root"
    external_workspace.mkdir()
    app, repository, manager, _workspace = _app(
        tmp_path,
        project_path=external_workspace,
        allowed_root=approved_root,
    )
    saved = _save(repository, "project-outside-run")

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            f"{_BASE}/{saved.definition_id}/runs",
            headers=_headers(),
            json={
                "client_request_id": "project-outside-run-request",
                "revision": 1,
                "project_id": "project-key",
                "workspace_id": "workspace-key",
                "input": {},
            },
        )

    assert response.status_code == 400
    assert manager.start_calls == []
