from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from codex_bridge.activity import ActivityStore
from codex_bridge.allowed_roots import AllowedRootsRegistry
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.api import _snapshot_json
from codex_bridge.workflows.interpreter import SAFE_CODEX_JOB_PROMPT
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import (
    WorkflowListSummary,
    WorkflowRequestError,
    WorkflowResultSnapshot,
    WorkflowService,
    WorkflowSnapshot,
    _StrictRunMetadata,
)

_TOKEN = "phase5c-test-bearer-token"
_PATH = "/ui-api/control/workflows"


def test_workflow_detail_projection_includes_validated_business_status() -> None:
    snapshot = WorkflowSnapshot(
        workflow_id=str(uuid.uuid4()),
        run_id=f"run-{uuid.uuid4().hex}",
        status="succeeded",
        created_at="created",
        updated_at="updated",
        worker_state="completed",
        terminal=True,
        business_status="BLOCKED",
    )

    assert _snapshot_json(snapshot).get("business_status") == "BLOCKED"


def test_workflow_detail_projection_drops_unrecognized_business_status() -> None:
    snapshot = WorkflowSnapshot(
        workflow_id=str(uuid.uuid4()),
        run_id=f"run-{uuid.uuid4().hex}",
        status="succeeded",
        created_at="created",
        updated_at="updated",
        worker_state="completed",
        terminal=True,
        business_status="INTERNAL_REASON: private provider payload",
    )

    assert _snapshot_json(snapshot).get("business_status") is None


class FakeBridge:
    app_server_ready = True
    app_server_os_pid = 4567


class FakeWorkerManager:
    def __init__(self, state_root: Path, allowed_root: Path) -> None:
        self.state_root = state_root
        self.allowed_roots = (str(allowed_root),)
        self.start_calls: list[Path] = []

    def create_run_directory(self) -> Path:
        self.state_root.mkdir(parents=True, exist_ok=True)
        run_dir = self.state_root / f"run-{uuid.uuid4().hex}"
        run_dir.mkdir()
        return run_dir

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: str,
        workspace_root: Path | None = None,
    ) -> object:
        assert mode == "start"
        assert workspace_root is not None
        self.start_calls.append(run_dir)
        (run_dir / "worker-entry-status.json").write_text(
            json.dumps({"state": "running", "exit_code": None, "error_code": None}),
            encoding="utf-8",
        )
        return object()


def _settings(tmp_path: Path, *, token: str | None = _TOKEN) -> BridgeConfig:
    return BridgeConfig(
        host="127.0.0.1",
        port=18000,
        ui_port=18001,
        allowed_roots=(str(tmp_path),),
        allowed_hosts=(),
        allowed_origins=(),
        codex_executable="codex",
        wait_default_seconds=18.0,
        wait_max_seconds=30.0,
        shutdown_grace_seconds=3.0,
        control_token=token,
    )


def _workflow_yaml(prompt: Any = SAFE_CODEX_JOB_PROMPT) -> str:
    return "\n".join(
        (
            "document:",
            '  dsl: "1.0.3"',
            "  namespace: codexbridge",
            "  name: fixed-codex-job",
            '  version: "1.0.0"',
            "evaluate:",
            "  language: jq",
            "  mode: strict",
            "do:",
            "  - calculate:",
            "      call: codex-job",
            "      with:",
            "        prompt: " + json.dumps(prompt, ensure_ascii=True),
            "",
        )
    )


def _two_job_workflow_yaml() -> str:
    return "\n".join(
        (
            "document:",
            '  dsl: "1.0.3"',
            "  namespace: codexbridge",
            "  name: two-sequential-jobs",
            '  version: "1.0.0"',
            "evaluate:",
            "  language: jq",
            "  mode: strict",
            "do:",
            "  - first:",
            "      call: codex-job",
            "      with:",
            '        prompt: "first prompt"',
            "  - second:",
            "      call: codex-job",
            "      with:",
            '        prompt: "translate: "',
            "        prompt_from: '${ .result.final_text }'",
            "",
        )
    )


def _app(
    tmp_path: Path,
    *,
    token: str | None = _TOKEN,
    app_server_ready: bool = True,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    manager = FakeWorkerManager(tmp_path / "state" / "workflows", tmp_path)
    service = WorkflowService(manager, codex_bridge_port=18001)
    bridge = FakeBridge()
    bridge.app_server_ready = app_server_ready
    app = create_ui_app(
        bridge,
        ActivityStore(),
        _settings(tmp_path, token=token),
        workflow_service=service,
    )
    return app, manager, workspace


def _transport(app):
    return httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))


def _valid_payload(workspace: Path) -> dict[str, Any]:
    return {
        "client_request_id": "phase5c-request-api-01",
        "workflow_yaml": _workflow_yaml(),
        "input": {"value": 4},
        "workspace_root": str(workspace),
    }


def test_workflow_admission_uses_latest_allowed_roots_snapshot(tmp_path: Path) -> None:
    first = tmp_path / "workspaces" / "first"
    second = tmp_path / "workspaces" / "second"
    first.mkdir(parents=True)
    second.mkdir()
    registry = AllowedRootsRegistry((str(first),), source="managed_toml")
    manager = WorkflowWorkerManager(
        state_root=tmp_path / "state",
        allowed_roots=registry,
    )
    service = WorkflowService(manager, codex_bridge_port=18001)
    workflow_yaml = _workflow_yaml()

    with pytest.raises(WorkflowRequestError, match="outside allowed roots"):
        service._prepare_request(
            "issue268-before-add",
            workflow_yaml,
            {"value": 4},
            str(second),
            validate_definition=False,
        )

    registry.add(str(second), source="temporary")
    prepared = service._prepare_request(
        "issue268-after-add",
        workflow_yaml,
        {"value": 4},
        str(second),
        validate_definition=False,
    )

    assert prepared.workspace_root == str(second.resolve())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", _PATH),
        ("GET", _PATH),
        ("GET", _PATH + "/00000000-0000-4000-8000-000000000001"),
        ("GET", _PATH + "/00000000-0000-4000-8000-000000000001/status"),
        ("GET", _PATH + "/00000000-0000-4000-8000-000000000001/result"),
    ],
)
@pytest.mark.parametrize("authorization", [None, "Bearer wrong-token"])
async def test_all_workflow_endpoints_require_bearer_token(
    tmp_path: Path,
    method: str,
    path: str,
    authorization: str | None,
) -> None:
    app, _manager, workspace = _app(tmp_path)
    headers = {} if authorization is None else {"authorization": authorization}
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.request(
            method,
            path,
            headers=headers,
            json=_valid_payload(workspace) if method == "POST" else None,
        )

    assert response.status_code == 403
    assert _TOKEN not in response.text
    assert "wrong-token" not in response.text


@pytest.mark.asyncio
async def test_workflow_routes_are_not_registered_without_control_token(tmp_path: Path) -> None:
    app, _manager, _workspace = _app(tmp_path, token=None)

    paths = {getattr(route, "path", None) for route in app.routes}

    assert _PATH not in paths
    assert _PATH + "/{workflow_id}" not in paths
    assert _PATH + "/{workflow_id}/result" not in paths


@pytest.mark.asyncio
async def test_workflow_start_requires_ready_app_server(tmp_path: Path) -> None:
    app, manager, workspace = _app(tmp_path, app_server_ready=False)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=_valid_payload(workspace),
        )

    assert response.status_code == 503
    assert response.json() == {"error": "bridge_not_ready"}
    assert manager.start_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", _PATH),
        ("GET", _PATH),
        ("GET", _PATH + "/00000000-0000-4000-8000-000000000001"),
        ("GET", _PATH + "/00000000-0000-4000-8000-000000000001/result"),
    ],
)
async def test_all_workflow_endpoints_reject_mismatched_localhost_origin(
    tmp_path: Path,
    method: str,
    path: str,
) -> None:
    app, _manager, workspace = _app(tmp_path)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.request(
            method,
            path,
            headers={"authorization": f"Bearer {_TOKEN}", "origin": "http://localhost:18002"},
            json=_valid_payload(workspace) if method == "POST" else None,
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_workflow_post_returns_durable_run_and_status_is_redacted(tmp_path: Path) -> None:
    app, manager, workspace = _app(tmp_path)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        accepted = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=_valid_payload(workspace),
        )
        assert accepted.status_code == 202
        started = accepted.json()
        detail = await client.get(
            _PATH + "/" + started["workflow_id"],
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        monitor = await client.get(
            _PATH + "/" + started["workflow_id"] + "/status",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        listing = await client.get(_PATH, headers={"authorization": f"Bearer {_TOKEN}"})

    assert started["status"] == "running"
    assert started["monitor_thread_id"] == ("codexbridge-workflow-run:v1:" + started["workflow_id"])
    assert started["monitor_turn_id"] == "codexbridge-workflow-turn:v1:" + started["run_id"]
    assert started["task_kind"] == "workflow_root"
    assert detail.status_code == 200
    assert detail.json()["status"] == "running"
    assert monitor.status_code == 200
    assert monitor.json()["thread_id"] == started["monitor_thread_id"]
    assert monitor.json()["turn_id"] == started["monitor_turn_id"]
    assert monitor.json()["lifecycle_status"] == "running"
    assert listing.status_code == 200
    assert len(listing.json()["workflows"]) == 1
    assert set(listing.json()["workflows"][0]) == {
        "workflow_id",
        "status",
        "created_at",
        "updated_at",
    }
    assert len(manager.start_calls) == 1
    for response in (accepted, detail, monitor, listing):
        assert _TOKEN not in response.text
        assert str(workspace) not in response.text
        assert _workflow_yaml() not in response.text


@pytest.mark.asyncio
async def test_running_workflow_candidates_include_old_active_run_beyond_terminal_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state" / "workflows"
    state_root.mkdir(parents=True)
    database = state_root / "requests.sqlite"
    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for index in range(105):
        rows.append(
            (
                f"completed-history-{index:03d}",
                str(uuid.uuid4()),
                "run-" + f"{index:032x}",
                "a" * 64,
                "succeeded",
                f"2026-12-17T00:{index // 60:02d}:{index % 60:02d}.000Z",
                f"2026-12-17T00:{index // 60:02d}:{index % 60:02d}.000Z",
            )
        )
    active_workflow_id = "00000000-0000-4000-8000-000000000264"
    active_run_id = "run-" + "f" * 32
    rows.append(
        (
            "old-active-request-264",
            active_workflow_id,
            active_run_id,
            "b" * 64,
            "running",
            "2026-01-01T00:00:00.000Z",
            "2026-01-01T00:00:00.000Z",
        )
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE workflow_requests (client_request_id TEXT, workflow_id TEXT, "
            "run_id TEXT, request_digest TEXT, state TEXT, created_at TEXT, updated_at TEXT)"
        )
        connection.executemany("INSERT INTO workflow_requests VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    manager = FakeWorkerManager(state_root, tmp_path)
    service = WorkflowService(manager, codex_bridge_port=18001)
    inspected: list[str] = []

    def fake_snapshot(_root, row, **_kwargs):
        inspected.append(row.run_id)
        return WorkflowSnapshot(
            workflow_id=row.workflow_id,
            run_id=row.run_id,
            status=row.state,
            created_at=row.created_at,
            updated_at=row.updated_at,
            worker_state="running",
            terminal=row.state in {"succeeded", "failed", "failed_to_start"},
        )

    monkeypatch.setattr("codex_bridge.workflows.service._snapshot", fake_snapshot)
    active = await service.list_running_workflows(limit=101)

    assert [item.workflow_id for item in active] == [active_workflow_id]
    assert inspected == [active_run_id]


@pytest.mark.parametrize("history_rows", [1, 10_000])
@pytest.mark.asyncio
async def test_monitoring_snapshot_cache_reuses_projection_until_evidence_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    history_rows: int,
) -> None:
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows import task_projection, workflow_child_origins

    state_root = tmp_path / "state" / "workflows"
    state_root.mkdir(parents=True)
    run_id = "run-" + "c" * 32
    workflow_id = "00000000-0000-4000-8000-000000000265"
    run_directory = state_root / run_id
    run_directory.mkdir()
    evidence_database = run_directory / "d6-node-observations.sqlite"
    with sqlite3.connect(evidence_database) as connection:
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
        connection.executemany(
            "INSERT INTO events(payload) VALUES (?)",
            ((b"evidence-row" * 8,) for _ in range(history_rows)),
        )
    ledger = state_root / "requests.sqlite"
    with sqlite3.connect(ledger) as connection:
        connection.execute(
            "CREATE TABLE workflow_requests (client_request_id TEXT, workflow_id TEXT, "
            "run_id TEXT, request_digest TEXT, state TEXT, created_at TEXT, updated_at TEXT)"
        )
        connection.execute(
            "INSERT INTO workflow_requests VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "monitor-cache-request-01",
                workflow_id,
                run_id,
                "c" * 64,
                "running",
                "2026-12-17T00:00:00.000Z",
                "2026-12-17T00:00:00.000Z",
            ),
        )
    manager = FakeWorkerManager(state_root, tmp_path)
    service = WorkflowService(manager, codex_bridge_port=18001)
    inspection_calls: list[str] = []
    projection_calls: list[str] = []
    writer_transactions: list[str] = []
    child_turn_id = "child-turn-first"

    connect_write = workflow_child_origins._connect_write

    def tracked_connect_write(database: Path) -> sqlite3.Connection:
        connection = connect_write(database)
        connection.set_trace_callback(
            lambda statement: (
                writer_transactions.append(statement)
                if statement.strip().upper() == "BEGIN IMMEDIATE"
                else None
            )
        )
        return connection

    monkeypatch.setattr(workflow_child_origins, "_connect_write", tracked_connect_write)

    def fake_inspect(_root, row, **_kwargs):
        inspection_calls.append(row.run_id)
        return object()

    def fake_snapshot(
        row,
        _inspection,
        *,
        state_root: Path | None = None,
    ):
        assert state_root == service._state_root
        return WorkflowSnapshot(
            workflow_id=row.workflow_id,
            run_id=row.run_id,
            status="running",
            created_at=row.created_at,
            updated_at=row.updated_at,
            worker_state="running",
            terminal=False,
            jobs=(
                service_module.WorkflowJobSnapshot(
                    job_id="job-monitor-cache",
                    task_identity="do[0].child",
                    state="SUCCEEDED",
                    thread_id="child-thread-monitor-cache",
                    turn_id=child_turn_id,
                ),
            ),
        )

    def fake_project(_root, row, _inspection, **_kwargs):
        projection_calls.append(row.run_id)
        return {"schema_version": 2, "workflow_id": row.workflow_id, "run_id": row.run_id}

    monkeypatch.setattr(service_module, "_inspect_run", fake_inspect)
    monkeypatch.setattr(service_module, "_snapshot_from_inspection", fake_snapshot)
    monkeypatch.setattr(task_projection, "project_workflow_tasks", fake_project)

    started = time.perf_counter()
    await service.get_workflow_monitoring_snapshot(workflow_id)
    cold_ms = (time.perf_counter() - started) * 1000
    started = time.perf_counter()
    await service.get_workflow_monitoring_snapshot(workflow_id)
    warm_ms = (time.perf_counter() - started) * 1000
    assert inspection_calls == [run_id]
    assert projection_calls == [run_id]

    evidence_database.touch()
    await service.get_workflow_monitoring_snapshot(workflow_id)

    child_turn_id = "child-turn-changed"
    evidence_database.touch()
    await service.get_workflow_monitoring_snapshot(workflow_id)

    assert inspection_calls == [run_id, run_id, run_id]
    assert projection_calls == [run_id, run_id, run_id]
    assert writer_transactions == ["BEGIN IMMEDIATE", "BEGIN IMMEDIATE"]
    origins = workflow_child_origins.lookup_workflow_child_origins(
        state_root,
        (
            ("child-thread-monitor-cache", "child-turn-first"),
            ("child-thread-monitor-cache", "child-turn-changed"),
        ),
    )
    assert origins == {
        ("child-thread-monitor-cache", "child-turn-first"): (workflow_id, run_id),
        ("child-thread-monitor-cache", "child-turn-changed"): (workflow_id, run_id),
    }
    print(
        "MONITORING_CACHE_PERF "
        f"history_rows={history_rows} cold_ms={cold_ms:.3f} warm_ms={warm_ms:.3f} "
        "four_polls=3_inspections/3_projections index_writes=2"
    )


@pytest.mark.asyncio
async def test_gui_workflow_summary_is_read_only_and_does_not_inspect_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _manager, workspace = _app(tmp_path)
    headers = {"authorization": f"Bearer {_TOKEN}"}
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        accepted = await client.post(_PATH, headers=headers, json=_valid_payload(workspace))
        assert accepted.status_code == 202
        full_list = await client.get(_PATH, headers=headers)
        assert full_list.status_code == 200

        from codex_bridge.workflows import service as service_module

        def unexpected_inspection(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("summary list must not inspect mutable run state")

        monkeypatch.setattr(service_module, "_inspect_run", unexpected_inspection)
        summary = await client.get(_PATH + "-summary?limit=1", headers=headers)
        unauthorized = await client.get(_PATH + "-summary?limit=1")

    assert summary.status_code == 200
    assert summary.json()["projection"] == "workflow_summary"
    assert len(summary.json()["workflows"]) == 1
    row = summary.json()["workflows"][0]
    assert row["workflow_id"] == accepted.json()["workflow_id"]
    assert row["run_id"] == accepted.json()["run_id"]
    assert row["status"] == "unknown"
    assert row["status_verified"] is False
    assert unauthorized.status_code == 403
    for response in (summary, unauthorized):
        assert _TOKEN not in response.text
        assert str(workspace) not in response.text
        assert _workflow_yaml() not in response.text


@pytest.mark.asyncio
async def test_gui_workflow_summary_exposes_only_allowlisted_business_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_id = str(uuid.uuid4())
    summary_row = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id="run-summary-api",
        status="succeeded",
        created_at="created",
        updated_at="ledger-version",
        status_verified=True,
        business_status="PRIVATE_PROVIDER_RESULT",
        status_version="evidence-ledger-version",
    )

    async def current_summary(_service: WorkflowService, *, limit: int = 50):
        assert limit == 50
        return [summary_row]

    monkeypatch.setattr(WorkflowService, "list_workflow_summaries", current_summary)
    app, _manager, _workspace = _app(tmp_path)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.get(
            _PATH + "-summary?limit=50",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )

    assert response.status_code == 200
    row = response.json()["workflows"][0]
    assert row["status"] == "succeeded"
    assert row["status_verified"] is True
    assert row["business_status"] is None
    assert row["status_version"] == "evidence-ledger-version"


@pytest.mark.asyncio
async def test_workflow_http_api_accepts_two_runs_and_returns_409_for_third(
    tmp_path: Path,
) -> None:
    app, manager, workspace_a = _app(tmp_path)
    workspace_b = tmp_path / "workspace-b"
    workspace_c = tmp_path / "workspace-c"
    workspace_b.mkdir()
    workspace_c.mkdir()
    headers = {"authorization": f"Bearer {_TOKEN}"}
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        first_payload = _valid_payload(workspace_a)
        first_payload["client_request_id"] = "phase5f4-api-workflow-a"
        second_payload = _valid_payload(workspace_b)
        second_payload["client_request_id"] = "phase5f4-api-workflow-b"
        third_payload = _valid_payload(workspace_c)
        third_payload["client_request_id"] = "phase5f4-api-workflow-c"

        first = await client.post(_PATH, headers=headers, json=first_payload)
        second = await client.post(_PATH, headers=headers, json=second_payload)
        third = await client.post(_PATH, headers=headers, json=third_payload)
        first_id = first.json()["workflow_id"]
        second_id = second.json()["workflow_id"]
        details = [
            await client.get(_PATH + "/" + workflow_id, headers=headers)
            for workflow_id in (first_id, second_id)
        ]
        results = [
            await client.get(_PATH + "/" + workflow_id + "/result", headers=headers)
            for workflow_id in (first_id, second_id)
        ]
        listing = await client.get(_PATH, headers=headers)

    assert first.status_code == second.status_code == 202
    assert third.status_code == 409
    assert third.json() == {"error": "workflow_capacity_reached"}
    assert first_id != second_id
    assert [response.status_code for response in details] == [200, 200]
    assert [response.json()["workflow_id"] for response in details] == [first_id, second_id]
    assert [response.status_code for response in results] == [202, 202]
    assert [response.json()["workflow_id"] for response in results] == [first_id, second_id]
    assert listing.status_code == 200
    assert {item["workflow_id"] for item in listing.json()["workflows"]} == {
        first_id,
        second_id,
    }
    assert len(manager.start_calls) == 2
    for response in (first, second, third, *details, *results, listing):
        assert _TOKEN not in response.text


@pytest.mark.asyncio
async def test_result_route_covers_running_reconciliation_success_and_missing(
    tmp_path: Path,
) -> None:
    app, manager, workspace = _app(tmp_path)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        accepted = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=_valid_payload(workspace),
        )
        workflow_id = accepted.json()["workflow_id"]
        result_path = _PATH + "/" + workflow_id + "/result"
        headers = {"authorization": f"Bearer {_TOKEN}"}
        running = await client.get(result_path, headers=headers)
        missing = await client.get(
            _PATH + "/00000000-0000-4000-8000-000000000002/result",
            headers=headers,
        )

        run_dir = manager.start_calls[0]
        connection = sqlite3.connect(run_dir / "codex_jobs.sqlite")
        try:
            connection.execute(
                "CREATE TABLE jobs (job_id TEXT, workflow_id TEXT, state TEXT, "
                "thread_id TEXT, turn_id TEXT)"
            )
            connection.execute(
                "INSERT INTO jobs VALUES ('job-1', ?, 'MAYBE_SENT', NULL, NULL)",
                (workflow_id,),
            )
            connection.commit()
        finally:
            connection.close()
        reconciliation = await client.get(result_path, headers=headers)

        (run_dir / "codex_jobs.sqlite").unlink()
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        (run_dir / "worker-entry-status.json").write_text(
            json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
            encoding="utf-8",
        )
        connection = sqlite3.connect(run_dir / "dbos.sqlite")
        try:
            connection.execute(
                "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, "
                "status TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (workflow_id,))
            connection.commit()
        finally:
            connection.close()
        stored_result = {
            "workflow_id": workflow_id,
            "result": {"final_text": "4"},
            "definition_sha256": manifest["definition_sha256"],
            "input_sha256": manifest["input_sha256"],
        }
        (run_dir / "result.json").write_text(json.dumps(stored_result), encoding="utf-8")
        succeeded = await client.get(result_path, headers=headers)

    assert accepted.status_code == 202
    assert running.status_code == 202
    assert missing.status_code == 404
    assert reconciliation.status_code == 409
    assert reconciliation.json() == {"error": "workflow_needs_reconciliation"}
    assert succeeded.status_code == 200
    assert succeeded.json() == stored_result
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "worker_state", "reason_code", "http_status", "error_code"),
    [
        ("running", "running", None, 202, None),
        ("succeeded", "completed", None, 200, None),
        (
            "needs_reconciliation",
            "running",
            "strict_execution_uncertain",
            409,
            "workflow_execution_uncertain",
        ),
        ("failed", "failed", "output_contract_violation", 409, "workflow_output_invalid"),
    ],
)
async def test_strict_result_route_projects_bound_metadata_and_safe_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    worker_state: str,
    reason_code: str | None,
    http_status: int,
    error_code: str | None,
) -> None:
    workflow_id = "00000000-0000-4000-8000-000000000001"
    run_id = "run-0123456789abcdef0123456789abcdef"
    snapshot = WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        status=status,
        created_at="2026-11-26T00:00:00Z",
        updated_at="2026-11-26T00:00:01Z",
        worker_state=worker_state,
        terminal=status in {"failed", "succeeded"},
        _strict_metadata=_StrictRunMetadata(
            run_format_version=2,
            contract_version=1,
            contract_sha256="a" * 64,
            binding_digest="b" * 64,
            reason_code=reason_code,
        ),
    )
    strict_result = {
        "workflow_id": workflow_id,
        "run_id": run_id,
        "status": "succeeded",
        "result": {},
        "run_format_version": 2,
        "contract_version": 1,
        "contract_sha256": "a" * 64,
        "binding_digest": "b" * 64,
    }

    async def get_result(_service: WorkflowService, requested_id: str) -> WorkflowResultSnapshot:
        assert requested_id == workflow_id
        return WorkflowResultSnapshot(
            snapshot,
            strict_result if status == "succeeded" else None,
        )

    monkeypatch.setattr(WorkflowService, "get_result", get_result)
    app, _manager, _workspace = _app(tmp_path)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.get(
            f"{_PATH}/{workflow_id}/result",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )

    assert response.status_code == http_status
    payload = response.json()
    if error_code is not None:
        assert payload["error"] == error_code
        assert payload["workflow_id"] == workflow_id
        assert payload["run_id"] == run_id
        assert payload["status"] == status
    else:
        assert payload["run_format_version"] == 2
        assert payload["contract_sha256"] == "a" * 64
        assert payload["binding_digest"] == "b" * 64


@pytest.mark.asyncio
async def test_success_transition_keeps_api_running_until_worker_entry_completes(
    tmp_path: Path,
) -> None:
    app, manager, workspace = _app(tmp_path)
    headers = {"authorization": f"Bearer {_TOKEN}"}
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        accepted = await client.post(_PATH, headers=headers, json=_valid_payload(workspace))
        workflow_id = accepted.json()["workflow_id"]
        detail_path = _PATH + "/" + workflow_id
        result_path = detail_path + "/result"
        initial_detail = await client.get(detail_path, headers=headers)
        initial_listing = await client.get(_PATH, headers=headers)
        initial_result = await client.get(result_path, headers=headers)

        run_dir = manager.start_calls[0]
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
            connection.execute(
                "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, "
                "status TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (workflow_id,))
        dbos_success_result = await client.get(result_path, headers=headers)

        stored_result = {
            "workflow_id": workflow_id,
            "result": {"final_text": "4"},
            "definition_sha256": manifest["definition_sha256"],
            "input_sha256": manifest["input_sha256"],
        }
        (run_dir / "result.json").write_text(json.dumps(stored_result), encoding="utf-8")
        result_saved_detail = await client.get(detail_path, headers=headers)
        result_saved_listing = await client.get(_PATH, headers=headers)
        result_saved = await client.get(result_path, headers=headers)

        (run_dir / "worker-entry-status.json").write_text(
            json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
            encoding="utf-8",
        )
        completed_detail = await client.get(detail_path, headers=headers)
        completed_listing = await client.get(_PATH, headers=headers)
        completed_result = await client.get(result_path, headers=headers)

    assert accepted.status_code == 202
    assert initial_detail.status_code == 200
    assert initial_detail.json()["status"] == "running"
    assert initial_listing.status_code == 200
    assert initial_listing.json()["workflows"][0]["status"] == "running"
    assert initial_result.status_code == 202
    assert dbos_success_result.status_code == 202
    assert result_saved_detail.status_code == 200
    assert result_saved_detail.json()["status"] == "running"
    assert result_saved_listing.status_code == 200
    assert result_saved_listing.json()["workflows"][0]["status"] == "running"
    assert result_saved.status_code == 202
    assert completed_detail.status_code == 200
    assert completed_detail.json()["status"] == "succeeded"
    assert completed_listing.status_code == 200
    assert completed_listing.json()["workflows"][0]["status"] == "succeeded"
    assert completed_result.status_code == 200
    assert completed_result.json() == stored_result
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"content-type": "text/plain"}, b"{}"),
        ({"content-type": "application/json"}, b'{"client_request_id":"abcdefgh","input":NaN}'),
        ({"content-type": "application/json"}, b"{" + b" " * (128 * 1024) + b"}"),
    ],
    ids=["wrong_content_type", "non_json_constant", "oversized_body"],
)
async def test_workflow_post_rejects_content_type_non_json_and_oversized_body(
    tmp_path: Path,
    headers: dict[str, str],
    body: bytes,
) -> None:
    app, manager, _workspace = _app(tmp_path)
    request_headers = {"authorization": f"Bearer {_TOKEN}", **headers}
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(_PATH, headers=request_headers, content=body)

    assert response.status_code == 400
    assert len(manager.start_calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    [
        "extra_key",
        "max_live_codex_jobs",
        "codex_job_max_jobs",
        "missing_workspace",
        "invalid_request_id",
        "invalid_prompt",
        "outside_root",
        "path_traversal",
        "yaml_too_large",
    ],
)
async def test_workflow_post_rejects_invalid_shape_and_workspace(
    tmp_path: Path,
    mutation: str,
) -> None:
    app, manager, workspace = _app(tmp_path)
    payload = _valid_payload(workspace)
    if mutation == "extra_key":
        payload["unexpected"] = True
    elif mutation == "max_live_codex_jobs":
        payload["max_live_codex_jobs"] = 2
    elif mutation == "codex_job_max_jobs":
        payload["codex_job_max_jobs"] = 2
    elif mutation == "missing_workspace":
        payload.pop("workspace_root")
    elif mutation == "invalid_request_id":
        payload["client_request_id"] = "short"
    elif mutation == "invalid_prompt":
        payload["workflow_yaml"] = _workflow_yaml(" \n\t")
    elif mutation == "outside_root":
        payload["workspace_root"] = str(tmp_path.parent)
    elif mutation == "path_traversal":
        payload["workspace_root"] = str(workspace / ".." / "outside")
    elif mutation == "yaml_too_large":
        payload["workflow_yaml"] += "#" * (64 * 1024)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=payload,
        )

    assert response.status_code == 400
    assert len(manager.start_calls) == 0


@pytest.mark.asyncio
async def test_public_api_keeps_two_job_workflow_rejected(tmp_path: Path) -> None:
    app, manager, workspace = _app(tmp_path)
    payload = _valid_payload(workspace)
    payload["workflow_yaml"] = _two_job_workflow_yaml()

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=payload,
        )

    assert response.status_code == 400
    assert response.json() == {"error": "invalid_workflow_request"}
    assert manager.start_calls == []


@pytest.mark.asyncio
async def test_workflow_post_accepts_literal_japanese_prompt_and_replays_once(
    tmp_path: Path,
) -> None:
    app, manager, workspace = _app(tmp_path)
    prompt = "日本の首都を一語で答えて"
    payload = _valid_payload(workspace)
    payload["workflow_yaml"] = _workflow_yaml(prompt)
    headers = {"authorization": f"Bearer {_TOKEN}"}

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        accepted = await client.post(_PATH, headers=headers, json=payload)
        replayed = await client.post(_PATH, headers=headers, json=payload)
        changed = {**payload, "workflow_yaml": _workflow_yaml("異なるprompt")}
        conflict = await client.post(_PATH, headers=headers, json=changed)

    assert accepted.status_code == 202
    assert replayed.status_code == 202
    assert replayed.json()["workflow_id"] == accepted.json()["workflow_id"]
    assert replayed.json()["run_id"] == accepted.json()["run_id"]
    assert conflict.status_code == 409
    assert len(manager.start_calls) == 1
    for response in (accepted, replayed, conflict):
        assert prompt not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt",
    [
        "",
        " \n\t",
        True,
        1,
        [],
        {},
        None,
        "private-marker\u0001prompt",
        "private-marker\u007fprompt",
        "private-marker\u0085prompt",
        "private-marker\ud800prompt",
        "x" * (16 * 1024 + 1),
    ],
)
async def test_workflow_post_rejects_invalid_prompt_without_worker_or_prompt_echo(
    tmp_path: Path,
    prompt: object,
) -> None:
    app, manager, workspace = _app(tmp_path)
    payload = _valid_payload(workspace)
    payload["workflow_yaml"] = _workflow_yaml(prompt)

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=payload,
        )

    assert response.status_code == 400
    assert len(manager.start_calls) == 0
    assert "private-marker" not in response.text


@pytest.mark.asyncio
async def test_workflow_post_accepts_prompt_at_exact_utf8_byte_limit(tmp_path: Path) -> None:
    app, manager, workspace = _app(tmp_path)
    prompt = "あ" * 5461 + "x"
    assert len(prompt.encode("utf-8")) == 16 * 1024
    payload = _valid_payload(workspace)
    payload["workflow_yaml"] = _workflow_yaml(prompt)

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=payload,
        )

    assert response.status_code == 202
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
async def test_workflow_post_rejects_symlink_escape(tmp_path: Path) -> None:
    app, manager, _workspace = _app(tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    escaped = tmp_path.parent / f"{tmp_path.name}-outside"
    escaped.mkdir()
    link = allowed / "escape"
    try:
        link.symlink_to(escaped, target_is_directory=True)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"directory symlink unavailable: {error}")
    payload = _valid_payload(allowed)
    payload["workspace_root"] = str(link)
    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        response = await client.post(
            _PATH,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=payload,
        )

    assert response.status_code == 400
    assert len(manager.start_calls) == 0
