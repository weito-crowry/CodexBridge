from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import anyio
import httpx2 as httpx
import pytest
from mcp import ClientSession

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.monitoring import (
    build_workflow_lifecycle_status,
    build_workflow_status,
    workflow_status_to_codex,
    workflow_thread_summary,
)
from codex_bridge.workflows.service import (
    WorkflowJobSnapshot,
    WorkflowNotFoundError,
    WorkflowResultSnapshot,
    WorkflowService,
    WorkflowServiceUnavailable,
    WorkflowSnapshot,
    _StrictRunMetadata,
)
from tests.test_workflows_api import FakeWorkerManager, _workflow_yaml

_WORKFLOW_TOOLS = {
    "workflow_runs_list",
    "workflow_run_get",
    "workflow_run_status",
    "workflow_run_result",
}
_WORKFLOW_ID = "03cdbf21-70e2-49f6-8894-161f326297f1"
_OTHER_WORKFLOW_ID = "c260f751-2e4a-4d01-92a5-3d7ff7dd41ba"
_TOKEN = "workflow-monitor-test-token"


def _config(tmp_path, permissions: tuple[str, ...] = ()) -> BridgeConfig:
    return replace(
        BridgeConfig.from_sources(
            explicit_allowed_roots=(str(tmp_path),),
            environ={},
            config_data={},
        ),
        workflow_mcp_permissions=permissions,
        ui_port=18001,
        control_token=_TOKEN,
    )


def _snapshot(
    workflow_id: str,
    status: str = "running",
    *,
    max_live_codex_jobs: int = 1,
) -> WorkflowSnapshot:
    jobs = (
        (
            WorkflowJobSnapshot("job-one", "nodes.first", "SUCCEEDED", "thread-one", "turn-one"),
            WorkflowJobSnapshot("job-two", "nodes.second", "RUNNING", "thread-two", None),
        )
        if max_live_codex_jobs > 1
        else ()
    )
    return WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id="run-0123456789abcdef0123456789abcdef",
        status=status,
        created_at="2026-11-15T00:00:00Z",
        updated_at="2026-11-15T00:01:00Z",
        worker_state="running",
        terminal=status in {"succeeded", "failed", "failed_to_start"},
        job_id="job-one",
        thread_id="thread-one",
        max_live_codex_jobs=max_live_codex_jobs,
        jobs=jobs,
    )


class FakeWorkflowService:
    def __init__(
        self,
        snapshots: tuple[WorkflowSnapshot, ...] = (),
        results: dict[str, dict[str, Any] | None] | None = None,
    ) -> None:
        self.snapshots = {snapshot.workflow_id: snapshot for snapshot in snapshots}
        self.results = results or {}
        self.list_limits: list[int] = []
        self.get_ids: list[str] = []
        self.result_ids: list[str] = []
        self.task_calls: list[str] = []
        self.failure: Exception | None = None

    async def list_workflows(self, *, limit: int = 50) -> list[WorkflowSnapshot]:
        self.list_limits.append(limit)
        if self.failure is not None:
            raise self.failure
        return list(self.snapshots.values())[:limit]

    async def get_workflow(self, workflow_id: str) -> WorkflowSnapshot:
        self.get_ids.append(workflow_id)
        if self.failure is not None:
            raise self.failure
        if not _valid_workflow_id(workflow_id):
            raise ValueError("invalid workflow id")
        try:
            return self.snapshots[workflow_id]
        except KeyError as exc:
            raise WorkflowNotFoundError("missing") from exc

    async def get_result(self, workflow_id: str) -> WorkflowResultSnapshot:
        self.result_ids.append(workflow_id)
        if self.failure is not None:
            raise self.failure
        if not _valid_workflow_id(workflow_id):
            raise ValueError("invalid workflow id")
        try:
            snapshot = self.snapshots[workflow_id]
        except KeyError as exc:
            raise WorkflowNotFoundError("missing") from exc
        result = self.results.get(workflow_id)
        if result is not None and snapshot.status != "succeeded":
            snapshot = replace(snapshot, status="succeeded", terminal=True)
        return WorkflowResultSnapshot(snapshot, result)

    async def get_workflow_tasks(
        self, workflow_id: str, *, projection_version: int = 1
    ) -> dict[str, Any]:
        self.task_calls.append(workflow_id)
        assert workflow_id in self.snapshots
        assert projection_version == 2
        return {
            "workflow_id": workflow_id,
            "run_id": self.snapshots[workflow_id].run_id,
            "coverage": "complete",
            "execution_coverage": "complete",
            "counts": {"nodes": 0},
            "record_counts": {"node_executions": {"total": 0, "truncated": False}},
            "truncated": False,
            "nodes": [],
            "node_executions": [],
            "agent_invocations": [],
            "execution_scopes": [],
            "diagnostics": [],
        }


def _valid_workflow_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return str(parsed) == value.lower()


class FakeRuntime:
    def __init__(self, service: FakeWorkflowService | None = None) -> None:
        async def threads(
            _thread_id=None,
            *,
            include_history=False,
            limit=20,
            cursor=None,
            running_only=False,
        ):
            assert running_only is True
            return {
                "threads": [],
                "external_threads": [],
                "limit": limit,
                "next_cursor": None,
                "backwards_cursor": None,
            }

        self.bridge = SimpleNamespace(threads=threads)
        if service is not None:
            self.workflow_service = service
        self.start_count = 0
        self.shutdown_count = 0

    async def start(self) -> None:
        self.start_count += 1

    async def shutdown(self) -> None:
        self.shutdown_count += 1


@asynccontextmanager
async def _mcp_client(app) -> AsyncIterator[ClientSession]:
    async with app.router.lifespan_context(app):
        lowlevel = app.state.mcp_lowlevel_server
        client_send, client_receive = anyio.create_memory_object_stream(0)
        server_send, server_receive = anyio.create_memory_object_stream(0)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                lowlevel.run,
                client_receive,
                server_send,
                lowlevel.create_initialization_options(),
            )
            try:
                async with ClientSession(server_receive, client_send) as client:
                    await client.initialize()
                    yield client
            finally:
                task_group.cancel_scope.cancel()


@pytest.mark.parametrize(
    ("permissions", "expected"),
    [
        ((), set()),
        (("write",), set()),
        (("execute",), set()),
        (("read",), _WORKFLOW_TOOLS),
        (("read", "write", "execute"), _WORKFLOW_TOOLS),
    ],
)
def test_workflow_tools_are_cataloged_only_with_read_permission(tmp_path, permissions, expected):
    settings = _config(tmp_path, permissions)
    app = create_app(settings, runtime_factory=lambda _: FakeRuntime())

    names = {tool.name for tool in app.state.mcp_server._tool_manager.list_tools()}

    assert names & _WORKFLOW_TOOLS == expected
    assert settings.mcp_token is None


@pytest.mark.asyncio
async def test_native_workflow_calls_use_shared_service_and_existing_public_shapes(
    tmp_path,
    monkeypatch,
) -> None:
    from codex_bridge.workflows import monitoring

    monkeypatch.setattr(monitoring, "_utc_now", lambda: "2026-11-15T00:02:00.000Z")
    single = _snapshot(_WORKFLOW_ID)
    multi = _snapshot(_OTHER_WORKFLOW_ID, max_live_codex_jobs=2)
    verified_result = {
        "workflow_id": _WORKFLOW_ID,
        "run_id": single.run_id,
        "status": "succeeded",
        "final_text": "explicit private result",
    }
    service = FakeWorkflowService((single, multi), {_WORKFLOW_ID: verified_result})
    runtime = FakeRuntime(service)
    settings = _config(tmp_path, ("read",))
    app = create_app(settings, runtime_factory=lambda _: runtime)
    ui_app = create_ui_app(
        SimpleNamespace(app_server_ready=True),
        ActivityStore(),
        settings,
        workflow_service=service,
    )

    async with _mcp_client(app) as client:
        listed = await client.list_tools()
        assert _WORKFLOW_TOOLS <= {tool.name for tool in listed.tools}
        listing = await client.call_tool("workflow_runs_list", {"limit": 50})
        one = await client.call_tool("workflow_run_get", {"workflow_id": _WORKFLOW_ID})
        monitored = await client.call_tool("workflow_run_status", {"workflow_id": _WORKFLOW_ID})
        listed_running = await client.call_tool("codex_threads", {"running_only": True})
        codex_status = await client.call_tool(
            "codex_status",
            {
                "thread_id": monitored.structured_content["thread_id"],
                "turn_id": monitored.structured_content["turn_id"],
            },
        )
        codex_wait = await client.call_tool(
            "codex_wait",
            {
                "thread_id": monitored.structured_content["thread_id"],
                "turn_id": monitored.structured_content["turn_id"],
                "timeout_seconds": 0,
            },
        )
        two = await client.call_tool("workflow_run_get", {"workflow_id": _OTHER_WORKFLOW_ID})
        result = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ui_app, client=("127.0.0.1", 1234)),
        base_url="http://localhost",
    ) as client:
        http_status = await client.get(
            f"/ui-api/control/workflows/{_WORKFLOW_ID}/status",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )

    assert listing.structured_content == {
        "workflows": [
            {
                "workflow_id": _WORKFLOW_ID,
                "status": "running",
                "created_at": single.created_at,
                "updated_at": single.updated_at,
                "job_id": "job-one",
                "thread_id": "thread-one",
            },
            {
                "workflow_id": _OTHER_WORKFLOW_ID,
                "status": "running",
                "created_at": multi.created_at,
                "updated_at": multi.updated_at,
                "job_id": "job-one",
                "thread_id": "thread-one",
            },
        ],
        "limit": 50,
        "truncated": False,
    }
    assert set(one.structured_content) == {
        "workflow_id",
        "run_id",
        "status",
        "business_status",
        "created_at",
        "updated_at",
        "worker_state",
        "terminal",
        "job_id",
        "thread_id",
    }
    assert one.structured_content["business_status"] is None
    assert two.structured_content["max_live_codex_jobs"] == 2
    assert two.structured_content["jobs"] == [
        {
            "job_id": "job-one",
            "task_identity": "nodes.first",
            "state": "SUCCEEDED",
            "thread_id": "thread-one",
            "turn_id": "turn-one",
        },
        {
            "job_id": "job-two",
            "task_identity": "nodes.second",
            "state": "RUNNING",
            "thread_id": "thread-two",
            "turn_id": None,
        },
    ]
    assert result.structured_content == verified_result
    assert http_status.status_code == 200
    assert monitored.structured_content == http_status.json()
    assert monitored.structured_content["thread_id"].startswith("codexbridge-workflow-run:v1:")
    assert monitored.structured_content["turn_id"].startswith("codexbridge-workflow-turn:v1:")
    assert monitored.structured_content["thread_id"] in {
        thread["id"] for thread in listed_running.structured_content["threads"]
    }
    root_thread = next(
        thread
        for thread in listed_running.structured_content["threads"]
        if thread["id"] == monitored.structured_content["thread_id"]
    )
    assert root_thread["active_agents"] == []
    assert root_thread["terminal_verified"] is False
    assert root_thread["terminal_evidence_source"] is None
    assert root_thread["current_execution"]["terminal_verified"] is False
    assert root_thread["current_execution"]["terminal_evidence_source"] is None
    assert root_thread["last_turn"]["terminal_verified"] is False
    assert root_thread["last_turn"]["terminal_evidence_source"] is None
    multi_root_thread = next(
        thread
        for thread in listed_running.structured_content["threads"]
        if thread["id"] == "codexbridge-workflow-run:v1:" + _OTHER_WORKFLOW_ID
    )
    assert multi_root_thread["active_agents"] == [
        {"thread_id": "thread-two", "turn_id": None, "state": "RUNNING"}
    ]
    assert codex_status.structured_content["current_execution"]["task_kind"] == "workflow_root"
    assert codex_status.structured_content["current_execution"]["state"] == "in_progress"
    assert codex_status.structured_content["current_execution"]["evidence"] == "live"
    assert codex_status.structured_content["current_execution"]["observed_at"]
    assert (
        codex_status.structured_content["current_execution"]["turn_id"]
        == monitored.structured_content["turn_id"]
    )
    assert codex_status.structured_content["last_turn"]["evidence"] == "live"
    assert codex_status.structured_content["terminal_verified"] is False
    assert codex_status.structured_content["terminal_evidence_source"] is None
    assert codex_status.structured_content["current_execution"]["terminal_verified"] is False
    assert codex_status.structured_content["current_execution"]["terminal_evidence_source"] is None
    assert codex_status.structured_content["last_turn"]["terminal_verified"] is False
    assert codex_status.structured_content["last_turn"]["terminal_evidence_source"] is None
    assert codex_status.structured_content["needs_attention"] is False
    assert "workflow_run" not in codex_status.structured_content
    assert codex_wait.structured_content["current_execution"]["status"] == "running"
    assert codex_wait.structured_content["terminal_verified"] is False
    assert codex_wait.structured_content["terminal_evidence_source"] is None
    assert "workflow_run" not in codex_wait.structured_content
    assert "explicit private result" not in str(listing.structured_content)
    assert "prompt" not in str(listing.structured_content).casefold()
    assert "control_token" not in str(one.structured_content)
    assert "mcp_token" not in str(two.structured_content)
    assert service.list_limits == [50, 100]
    assert service.get_ids == [
        _WORKFLOW_ID,
        _WORKFLOW_ID,
        _WORKFLOW_ID,
        _WORKFLOW_ID,
        _OTHER_WORKFLOW_ID,
        _WORKFLOW_ID,
    ]
    assert service.result_ids == [_WORKFLOW_ID]
    assert service.task_calls == [_WORKFLOW_ID, _WORKFLOW_ID]
    assert runtime.start_count == 1
    assert runtime.shutdown_count == 1


@pytest.mark.parametrize(
    ("lifecycle", "expected_state"),
    [
        ("unknown", "unknown"),
        ("needs_reconciliation", "unknown"),
        ("failed", "failed"),
        ("failed_to_start", "failed"),
        ("succeeded", "completed"),
    ],
)
@pytest.mark.asyncio
async def test_terminal_or_uncertain_workflow_observation_is_not_cpp_live_candidate(
    lifecycle: str, expected_state: str
) -> None:
    snapshot = _snapshot(_WORKFLOW_ID, lifecycle)
    service = FakeWorkflowService((snapshot,))

    status = await build_workflow_lifecycle_status(service, _WORKFLOW_ID, snapshot=snapshot)
    observation = workflow_status_to_codex(status)
    current = observation["current_execution"]
    is_live_candidate = (
        current["state"] in {"in_progress", "running"} and current["evidence"] == "live"
    )

    assert current["state"] == expected_state
    assert current["turn_id"] == observation["turn_id"]
    assert current["observed_at"]
    assert current["needs_attention"] is (
        lifecycle in {"unknown", "needs_reconciliation", "failed", "failed_to_start"}
    )
    assert observation["last_turn"]["evidence"] == "persisted"
    assert observation["terminal_verified"] is False
    assert observation["terminal_evidence_source"] is None
    assert current["terminal_verified"] is False
    assert current["terminal_evidence_source"] is None
    assert observation["last_turn"]["terminal_verified"] is False
    assert observation["last_turn"]["terminal_evidence_source"] is None
    assert observation["needs_attention"] is current["needs_attention"]
    assert is_live_candidate is False
    assert "workflow_run" not in observation


@pytest.mark.parametrize("lifecycle", ["interrupted", "timed_out"])
def test_persisted_interrupted_workflow_terminal_is_verified(lifecycle: str) -> None:
    snapshot = replace(
        _snapshot(_WORKFLOW_ID),
        status=lifecycle,
        worker_state="failed",
        terminal=True,
        _terminal_evidence_identity=(
            _WORKFLOW_ID,
            "run-0123456789abcdef0123456789abcdef",
        ),
    )

    thread = workflow_thread_summary(snapshot)

    assert thread["terminal_verified"] is True
    assert thread["terminal_evidence_source"] == "persisted_workflow_run"
    assert thread["last_turn"]["evidence"] == "persisted"
    assert thread["last_turn"]["terminal_verified"] is True


@pytest.mark.parametrize(
    (
        "lifecycle",
        "business_status",
        "expected_state",
        "expected_reason",
        "expected_summary_reason",
        "expected_attention",
        "expected_message",
        "expected_verified",
    ),
    [
        ("succeeded", None, "completed", None, None, False, "Workflow completed.", True),
        (
            "succeeded",
            "BLOCKED",
            "failed",
            "business_status_blocked",
            "business_status_blocked",
            True,
            "Workflow completed with business status BLOCKED.",
            True,
        ),
        ("failed", None, "failed", None, "failed", True, "Workflow failed.", True),
        (
            "interrupted",
            None,
            "interrupted",
            None,
            None,
            False,
            "Workflow was interrupted.",
            True,
        ),
        (
            "timed_out",
            "BLOCKED",
            "failed",
            "timed_out",
            "timed_out",
            True,
            "Workflow timed out.",
            True,
        ),
        ("stopped", None, "interrupted", None, None, False, "", False),
        (
            "failed_to_start",
            None,
            "failed",
            None,
            "failed_to_start",
            True,
            "Workflow failed to start.",
            False,
        ),
        ("running", None, "in_progress", None, None, False, "", False),
        (
            "needs_reconciliation",
            None,
            "unknown",
            "needs_reconciliation",
            "needs_reconciliation",
            True,
            "",
            False,
        ),
        ("unknown", None, "unknown", None, "unknown", True, "", False),
    ],
)
@pytest.mark.asyncio
async def test_workflow_lifecycle_projection_matrix(
    lifecycle: str,
    business_status: str | None,
    expected_state: str,
    expected_reason: str | None,
    expected_summary_reason: str | None,
    expected_attention: bool,
    expected_message: str,
    expected_verified: bool,
) -> None:
    run_id = "run-0123456789abcdef0123456789abcdef"
    snapshot = replace(
        _snapshot(_WORKFLOW_ID, lifecycle),
        run_id=run_id,
        worker_state=(
            "running"
            if lifecycle == "running"
            else "completed"
            if lifecycle == "succeeded"
            else "failed"
        ),
        terminal=lifecycle != "running",
        business_status=business_status,
        _terminal_evidence_identity=(_WORKFLOW_ID, run_id),
    )
    service = FakeWorkflowService((snapshot,))
    tasks = {
        "execution_coverage": "complete",
        "counts": {"nodes": 0},
        "truncated": False,
        "node_executions": [],
        "agent_invocations": [],
        "execution_scopes": [],
    }

    lightweight = await build_workflow_lifecycle_status(service, _WORKFLOW_ID, snapshot=snapshot)
    full = await build_workflow_status(service, _WORKFLOW_ID, snapshot=snapshot, tasks=tasks)
    summary = workflow_thread_summary(snapshot)
    lightweight_codex = workflow_status_to_codex(lightweight)
    full_codex = workflow_status_to_codex(full)

    for projection in (lightweight, full):
        assert projection["lifecycle_status"] == lifecycle
        assert projection["status"] == expected_state
        assert projection["needs_attention"] is expected_attention
        assert projection["latest_agent_message"] == expected_message
    for observation in (lightweight_codex, full_codex):
        assert observation["state"] == expected_state
        assert observation["current_execution"]["status"] == lifecycle
        assert observation["last_turn"]["reason"] == expected_reason
        assert observation["needs_attention"] is expected_attention
        assert observation["latest_agent_message"] == expected_message
        assert observation["terminal_verified"] is expected_verified
    assert summary["state"] == expected_state
    assert summary["current_execution"]["status"] == lifecycle
    assert summary["last_turn"]["reason"] == expected_summary_reason
    assert summary["needs_attention"] is expected_attention
    assert summary["terminal_verified"] is expected_verified
    assert full["terminal_verified"] is expected_verified


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evidence_case", "expected_verified"),
    [
        ("valid", True),
        ("run_id_mismatch", False),
        ("active_job", False),
        ("active_invocation", False),
    ],
)
async def test_full_projection_reuses_snapshot_terminal_evidence_without_ignoring_active_state(
    evidence_case: str, expected_verified: bool
) -> None:
    run_id = "run-0123456789abcdef0123456789abcdef"
    snapshot = replace(
        _snapshot(_WORKFLOW_ID, "timed_out"),
        run_id=run_id,
        worker_state="failed",
        terminal=True,
        business_status="BLOCKED",
        jobs=(WorkflowJobSnapshot("job-terminal", "nodes.first", "FAILED", "thread", "turn"),),
        _terminal_evidence_identity=(_WORKFLOW_ID, run_id),
    )
    tasks: dict[str, Any] = {
        "execution_coverage": "complete",
        "coverage": "complete",
        "counts": {"nodes": 0},
        "truncated": False,
        "node_executions": [],
        "agent_invocations": [],
        "execution_scopes": [],
    }
    if evidence_case == "run_id_mismatch":
        snapshot = replace(snapshot, run_id="run-ffffffffffffffffffffffffffffffff")
    elif evidence_case == "active_job":
        snapshot = replace(
            snapshot,
            jobs=(WorkflowJobSnapshot("job-active", "nodes.first", "RUNNING", "thread", "turn"),),
        )
    elif evidence_case == "active_invocation":
        tasks["agent_invocations"] = [
            {
                "dispatch_state": "accepted",
                "agent_state": "running",
                "agent_thread_id": "child-thread",
                "agent_turn_id": "child-turn",
                "execution_id": run_id,
                "workflow_id": _WORKFLOW_ID,
                "node_pointer": "nodes.first",
                "invocation_id": "invocation-1",
                "iteration_vector": [],
            }
        ]

    class CombinedSnapshotService:
        def __init__(self) -> None:
            self.snapshot_reads = 0

        async def get_workflow_monitoring_snapshot(
            self, workflow_id: str
        ) -> tuple[WorkflowSnapshot, dict[str, Any]]:
            assert workflow_id == _WORKFLOW_ID
            self.snapshot_reads += 1
            return snapshot, tasks

    service = CombinedSnapshotService()
    full = await build_workflow_status(service, _WORKFLOW_ID)
    projected = workflow_status_to_codex(full)

    assert service.snapshot_reads == 1
    assert full["lifecycle_status"] == "timed_out"
    assert full["status"] == "failed"
    assert full["needs_attention"] is True
    assert full["latest_agent_message"] == "Workflow timed out."
    assert full["terminal_verified"] is expected_verified
    assert full["terminal_evidence_source"] == (
        "persisted_workflow_run" if expected_verified else None
    )
    assert projected["terminal_verified"] is expected_verified
    assert projected["last_turn"]["reason"] == "timed_out"


@pytest.mark.asyncio
async def test_timed_out_workflow_list_full_status_status_and_wait_are_consistent(tmp_path) -> None:
    run_id = "run-0123456789abcdef0123456789abcdef"
    snapshot = replace(
        _snapshot(_WORKFLOW_ID, "timed_out"),
        run_id=run_id,
        worker_state="failed",
        terminal=True,
        business_status="BLOCKED",
        jobs=(WorkflowJobSnapshot("job-terminal", "nodes.first", "FAILED", "thread", "turn"),),
        _terminal_evidence_identity=(_WORKFLOW_ID, run_id),
    )
    service = FakeWorkflowService((snapshot,))
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime(service))
    thread_id = "codexbridge-workflow-run:v1:" + _WORKFLOW_ID
    turn_id = "codexbridge-workflow-turn:v1:" + run_id

    async with _mcp_client(app) as client:
        listing = await client.call_tool("workflow_runs_list", {"limit": 50})
        full = await client.call_tool("workflow_run_status", {"workflow_id": _WORKFLOW_ID})
        status = await client.call_tool(
            "codex_status", {"thread_id": thread_id, "turn_id": turn_id}
        )
        waited = await client.call_tool(
            "codex_wait",
            {"thread_id": thread_id, "turn_id": turn_id, "timeout_seconds": 0},
        )

    listed = next(
        item
        for item in listing.structured_content["workflows"]
        if item["workflow_id"] == _WORKFLOW_ID
    )
    assert listed["status"] == "timed_out"
    assert full.structured_content["lifecycle_status"] == "timed_out"
    assert full.structured_content["status"] == "failed"
    assert full.structured_content["needs_attention"] is True
    assert full.structured_content["latest_agent_message"] == "Workflow timed out."
    assert full.structured_content["terminal_verified"] is True
    for observation in (status.structured_content, waited.structured_content):
        assert observation["state"] == "failed"
        assert observation["current_execution"]["status"] == "timed_out"
        assert observation["last_turn"]["reason"] == "timed_out"
        assert observation["needs_attention"] is True
        assert observation["latest_agent_message"] == "Workflow timed out."
        assert observation["terminal_verified"] is True
        assert observation["terminal_evidence_source"] == "persisted_workflow_run"


@pytest.mark.asyncio
@pytest.mark.parametrize("business_status", ["READY_FOR_REVIEW", "BLOCKED"])
async def test_cpp_observation_verifies_persisted_terminal_after_service_recreation(
    tmp_path, business_status: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = FakeWorkerManager(tmp_path / "workflow-state", workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    accepted = await service.start_workflow(
        client_request_id=f"issue295-persisted-{business_status.lower()}",
        workflow_yaml=_workflow_yaml(),
        input_data={"value": 4},
        workspace_root=str(workspace),
    )
    thread_id = "codexbridge-workflow-run:v1:" + accepted.workflow_id
    turn_id = "codexbridge-workflow-turn:v1:" + accepted.run_id

    active_app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(service),
    )
    async with _mcp_client(active_app) as client:
        active_listing = await client.call_tool("codex_threads", {"running_only": True})
    active_thread = next(
        item for item in active_listing.structured_content["threads"] if item["id"] == thread_id
    )
    assert active_thread["terminal_verified"] is False

    run_dir = manager.start_calls[0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (accepted.workflow_id,)
        )
    result = {
        "workflow_id": accepted.workflow_id,
        "run_id": accepted.run_id,
        "status": "succeeded",
        "result": {"business_status": business_status, "final_text": "4"},
        "definition_sha256": manifest["definition_sha256"],
        "input_sha256": manifest["input_sha256"],
    }
    (run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")

    # A new service instance proves the projection reads durable run state, not a cache entry.
    recreated = WorkflowService(
        FakeWorkerManager(manager.state_root, workspace),
        codex_bridge_port=18001,
    )
    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(recreated),
    )
    async with _mcp_client(app) as client:
        thread_view = await client.call_tool("codex_threads", {"thread_id": thread_id})
        status = await client.call_tool(
            "codex_status", {"thread_id": thread_id, "turn_id": turn_id}
        )
        waited = await client.call_tool(
            "codex_wait",
            {"thread_id": thread_id, "turn_id": turn_id, "timeout_seconds": 0},
        )

    thread = thread_view.structured_content["thread"]
    assert thread["current_execution"]["terminal_verified"] is True
    assert thread["current_execution"]["terminal_evidence_source"] == "persisted_workflow_run"
    assert thread["last_turn"]["terminal_verified"] is True
    assert thread["last_turn"]["terminal_evidence_source"] == "persisted_workflow_run"

    terminal_snapshot, terminal_tasks = await recreated.get_workflow_monitoring_snapshot(
        accepted.workflow_id
    )
    terminal_tasks["coverage"] = "partial"
    terminal_tasks["execution_coverage"] = "partial"
    partial_coverage_status = await build_workflow_lifecycle_status(
        recreated,
        accepted.workflow_id,
        snapshot=terminal_snapshot,
    )
    assert terminal_tasks["coverage"] == "partial"
    assert partial_coverage_status["terminal_verified"] is True
    assert workflow_status_to_codex(partial_coverage_status)["terminal_verified"] is True

    for observation in (status.structured_content, waited.structured_content):
        assert observation["terminal_verified"] is True
        assert observation["terminal_evidence_source"] == "persisted_workflow_run"
        assert observation["current_execution"]["terminal_verified"] is True
        assert (
            observation["current_execution"]["terminal_evidence_source"] == "persisted_workflow_run"
        )
        assert observation["last_turn"]["terminal_verified"] is True
        assert observation["last_turn"]["terminal_evidence_source"] == "persisted_workflow_run"
        assert observation["current_execution"]["evidence"] == "persisted"
        assert observation["last_turn"]["evidence"] == "persisted"
        assert observation["current_execution"]["status"] == "succeeded"
        assert observation["current_execution"]["business_status"] == business_status
        assert observation["needs_attention"] is (business_status == "BLOCKED")
    expected_message = f"Workflow completed with business status {business_status}."
    assert status.structured_content["latest_agent_message"] == expected_message
    assert waited.structured_content["latest_agent_message"] == expected_message
    expected_state = "failed" if business_status == "BLOCKED" else "completed"
    assert status.structured_content["state"] == expected_state
    assert waited.structured_content["state"] == expected_state
    assert (await recreated.get_result(accepted.workflow_id)).result == result

    mismatched_run = replace(terminal_snapshot, run_id="run-" + "f" * 32)
    mismatched_status = await build_workflow_lifecycle_status(
        recreated,
        accepted.workflow_id,
        snapshot=mismatched_run,
    )
    assert workflow_status_to_codex(mismatched_status)["terminal_verified"] is False

    stale_turn = await build_workflow_lifecycle_status(
        recreated,
        accepted.workflow_id,
        snapshot=terminal_snapshot,
    )
    stale_turn["turn_id"] = "codexbridge-workflow-turn:v1:run-" + "f" * 32
    assert workflow_status_to_codex(stale_turn)["terminal_verified"] is False

    active_job_snapshot = replace(
        terminal_snapshot,
        jobs=(WorkflowJobSnapshot("job-active", "nodes.first", "RUNNING", "thread", "turn"),),
    )
    active_job_status = await build_workflow_lifecycle_status(
        recreated,
        accepted.workflow_id,
        snapshot=active_job_snapshot,
    )
    assert workflow_status_to_codex(active_job_status)["terminal_verified"] is False


@pytest.mark.asyncio
async def test_workflow_status_wait_and_result_keep_terminal_message_contract(tmp_path) -> None:
    message = "Reviewed PR: READY_FOR_REVIEW"
    snapshot = replace(
        _snapshot(_WORKFLOW_ID, "succeeded"),
        worker_state="succeeded",
        business_status="READY_FOR_REVIEW",
        terminal_message=message,
    )
    result_value = {
        "workflow_id": _WORKFLOW_ID,
        "run_id": snapshot.run_id,
        "result": {"business_status": "READY_FOR_REVIEW", "summary": "reviewed"},
    }
    service = FakeWorkflowService((snapshot,), {_WORKFLOW_ID: result_value})
    runtime = FakeRuntime(service)
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: runtime)

    async with _mcp_client(app) as client:
        status = await client.call_tool("workflow_run_status", {"workflow_id": _WORKFLOW_ID})
        codex_status = await client.call_tool(
            "codex_status",
            {"thread_id": status.structured_content["thread_id"]},
        )
        codex_wait = await client.call_tool(
            "codex_wait",
            {
                "thread_id": status.structured_content["thread_id"],
                "turn_id": status.structured_content["turn_id"],
                "timeout_seconds": 0,
            },
        )
        workflow_result = await client.call_tool(
            "workflow_run_result", {"workflow_id": _WORKFLOW_ID}
        )

    assert status.structured_content["latest_agent_message"] == message
    assert codex_status.structured_content["latest_agent_message"] == message
    assert codex_wait.structured_content["latest_agent_message"] == message
    assert codex_status.structured_content["last_turn"]["evidence"] == "persisted"
    assert codex_wait.structured_content["last_turn"]["evidence"] == "persisted"
    assert workflow_result.structured_content == result_value


@pytest.mark.asyncio
async def test_native_workflow_tools_read_temp_service_without_http_or_extra_worker_start(
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_root = tmp_path / "state" / "workflows"
    manager = FakeWorkerManager(state_root, tmp_path)
    service = WorkflowService(manager, codex_bridge_port=8001)
    started = await service.start_workflow(
        client_request_id="phaseb1-mcp-read-state",
        workflow_yaml=_workflow_yaml(),
        input_data={"value": "test-only"},
        workspace_root=str(workspace),
    )
    assert len(manager.start_calls) == 1

    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(service),
    )
    async with _mcp_client(app) as client:
        listing = await client.call_tool("workflow_runs_list", {})
        detail = await client.call_tool("workflow_run_get", {"workflow_id": started.workflow_id})
        monitor = await client.call_tool(
            "workflow_run_status", {"workflow_id": started.workflow_id}
        )
        result = await client.call_tool("workflow_run_result", {"workflow_id": started.workflow_id})

    assert [item["workflow_id"] for item in listing.structured_content["workflows"]] == [
        started.workflow_id
    ]
    assert detail.structured_content["status"] == "running"
    assert monitor.structured_content["workflow_id"] == started.workflow_id
    assert monitor.structured_content["run_id"] == started.run_id
    assert monitor.structured_content["thread_id"] == (
        "codexbridge-workflow-run:v1:" + started.workflow_id
    )
    assert monitor.structured_content["turn_id"] == (
        "codexbridge-workflow-turn:v1:" + started.run_id
    )
    assert monitor.structured_content["coverage"] in {"complete", "partial", "unavailable"}
    assert result.structured_content == {
        "error": "workflow_not_completed",
        "workflow_id": started.workflow_id,
        "status": "running",
    }
    assert (state_root / "requests.sqlite").is_file()
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
async def test_workflow_read_errors_are_structured_and_do_not_echo_exceptions(tmp_path) -> None:
    service = FakeWorkflowService((_snapshot(_WORKFLOW_ID),))
    runtime = FakeRuntime(service)
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: runtime)

    async with _mcp_client(app) as client:
        empty = await client.call_tool("workflow_runs_list", {"limit": 1})
        invalid_limit = await client.call_tool("workflow_runs_list", {"limit": 0})
        invalid_id = await client.call_tool(
            "workflow_run_get", {"workflow_id": "z3cdbf21-70e2-49f6-8894-161f326297f1"}
        )
        missing = await client.call_tool("workflow_run_get", {"workflow_id": _OTHER_WORKFLOW_ID})
        service.failure = WorkflowServiceUnavailable("control_token=never-echo-this")
        unavailable = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})
        service.failure = RuntimeError("mcp_token=never-echo-this-either")
        internal = await client.call_tool("workflow_runs_list", {})

    assert empty.structured_content == {
        "workflows": [
            {
                "workflow_id": _WORKFLOW_ID,
                "status": "running",
                "created_at": "2026-11-15T00:00:00Z",
                "updated_at": "2026-11-15T00:01:00Z",
                "job_id": "job-one",
                "thread_id": "thread-one",
            }
        ],
        "limit": 1,
        "truncated": True,
    }
    assert invalid_limit.structured_content == {"error": "invalid_limit"}
    assert invalid_id.structured_content == {"error": "invalid_workflow_id"}
    assert missing.structured_content == {"error": "workflow_not_found"}
    assert unavailable.structured_content == {"error": "workflow_service_unavailable"}
    assert internal.structured_content == {"error": "internal_error"}
    assert "never-echo-this" not in str(unavailable.structured_content)
    assert "never-echo-this-either" not in str(internal.structured_content)


@pytest.mark.asyncio
async def test_workflow_tools_report_empty_and_unavailable_runtime(tmp_path) -> None:
    empty_app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(FakeWorkflowService()),
    )
    unavailable_app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(),
    )

    async with _mcp_client(empty_app) as client:
        empty = await client.call_tool("workflow_runs_list", {})
    async with _mcp_client(unavailable_app) as client:
        listing = await client.call_tool("workflow_runs_list", {})
        detail = await client.call_tool("workflow_run_get", {"workflow_id": _WORKFLOW_ID})
        result = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})

    assert empty.structured_content == {"workflows": [], "limit": 50, "truncated": False}
    assert listing.structured_content == {"error": "workflow_service_unavailable"}
    assert detail.structured_content == {"error": "workflow_service_unavailable"}
    assert result.structured_content == {"error": "workflow_service_unavailable"}


@pytest.mark.parametrize(
    ("status", "expected_error"),
    [
        ("queued", "workflow_not_completed"),
        ("running", "workflow_not_completed"),
        ("failed", "workflow_failed"),
        ("failed_to_start", "workflow_failed_to_start"),
        ("needs_reconciliation", "workflow_needs_reconciliation"),
        ("unknown", "workflow_state_unknown"),
    ],
)
@pytest.mark.asyncio
async def test_workflow_result_preserves_non_success_status(
    tmp_path, status: str, expected_error: str
) -> None:
    snapshot = _snapshot(_WORKFLOW_ID, status)
    service = FakeWorkflowService((snapshot,))
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime(service))

    async with _mcp_client(app) as client:
        response = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})

    assert response.structured_content == {
        "error": expected_error,
        "workflow_id": _WORKFLOW_ID,
        "status": status,
    }


@pytest.mark.parametrize(
    ("status", "worker_state", "reason_code", "expected_error"),
    [
        ("running", "running", None, "workflow_not_completed"),
        (
            "needs_reconciliation",
            "running",
            "strict_execution_uncertain",
            "workflow_execution_uncertain",
        ),
        ("failed", "failed", "output_contract_violation", "workflow_output_invalid"),
        ("failed", "failed", "resource_limit_exceeded", "workflow_resource_limit"),
    ],
)
@pytest.mark.asyncio
async def test_strict_workflow_result_uses_allowlisted_metadata_and_safe_errors(
    tmp_path,
    status: str,
    worker_state: str,
    reason_code: str | None,
    expected_error: str,
) -> None:
    snapshot = replace(
        _snapshot(_WORKFLOW_ID, status),
        worker_state=worker_state,
        _strict_metadata=_StrictRunMetadata(
            run_format_version=2,
            contract_version=1,
            contract_sha256="a" * 64,
            binding_digest="b" * 64,
            reason_code=reason_code,
        ),
    )
    service = FakeWorkflowService((snapshot,))
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime(service))

    async with _mcp_client(app) as client:
        response = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})

    payload = response.structured_content
    assert payload["error"] == expected_error
    assert payload["workflow_id"] == _WORKFLOW_ID
    assert payload["run_id"] == snapshot.run_id
    assert payload["status"] == status
    assert payload["run_format_version"] == 2
    assert payload["contract_version"] == 1
    assert payload["contract_sha256"] == "a" * 64
    assert payload["binding_digest"] == "b" * 64


@pytest.mark.asyncio
async def test_workflow_result_enforces_exact_json_utf8_size_limit(tmp_path) -> None:
    snapshot = _snapshot(_WORKFLOW_ID, "succeeded")
    result = {"workflow_id": _WORKFLOW_ID, "status": "succeeded", "final_text": ""}
    fixed_size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    remaining = 64 * 1024 - fixed_size
    result["final_text"] = "あ" * (remaining // len("あ".encode())) + "x" * (
        remaining % len("あ".encode())
    )
    expected_result = dict(result)
    service = FakeWorkflowService(
        (snapshot,),
        {_WORKFLOW_ID: result},
    )
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime(service))

    async with _mcp_client(app) as client:
        exact = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})
        result["final_text"] += "x"
        oversized = await client.call_tool("workflow_run_result", {"workflow_id": _WORKFLOW_ID})

    assert exact.structured_content == expected_result
    assert oversized.structured_content == {"error": "result_too_large"}


@pytest.mark.asyncio
async def test_general_workflow_responses_are_bounded(tmp_path) -> None:
    oversized = replace(_snapshot(_WORKFLOW_ID), workflow_id="w" * (64 * 1024))
    service = FakeWorkflowService((oversized,))
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime(service))

    async with _mcp_client(app) as client:
        response = await client.call_tool("workflow_runs_list", {})

    assert response.structured_content == {"error": "response_too_large"}


@pytest.mark.asyncio
async def test_workflow_permission_is_rechecked_by_each_handler(tmp_path) -> None:
    settings = _config(tmp_path, ("read",))
    service = FakeWorkflowService((_snapshot(_WORKFLOW_ID),))
    app = create_app(settings, runtime_factory=lambda _: FakeRuntime(service))

    async with _mcp_client(app) as client:
        object.__setattr__(settings, "workflow_mcp_permissions", ())
        response = await client.call_tool("workflow_runs_list", {})

    assert response.structured_content == {"error": "workflow_permission_denied"}
    assert service.list_limits == []
