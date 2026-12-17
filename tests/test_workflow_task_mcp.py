from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from mcp import ClientSession

from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app

_TASK_TOOLS = {"workflow_run_tasks", "workflow_run_events"}


def _near_cap_schema2_task_response(workflow_id: str) -> dict[str, Any]:
    nodes = [
        {
            "node_id": f"/do/{index}/" + ("x" * 860) + f"/{index}",
            "operation": "set",
            "parent_scope": "/do",
            "order": index,
            "state": "unknown",
            "completion_observed": False,
            "executions": [],
        }
        for index in range(250)
    ]
    return {
        "schema_version": 2,
        "workflow_id": workflow_id,
        "run_id": "run-near-cap",
        "snapshot_version": "sha256:" + ("a" * 64),
        "workflow_status": "running",
        "coverage": "partial",
        "coverage_reason": "truncated",
        "execution_coverage": "partial",
        "execution_coverage_reason": "truncated",
        "latest_event_id": 0,
        "truncated": False,
        "nodes": nodes,
        "edges": [],
        "counts": {"nodes": len(nodes), "edges": 0, "executions": 0},
        "execution_scopes": [],
        "attempts": [],
        "node_executions": [],
        "agent_invocations": [],
        "checkpoint_operations": [],
        "diagnostic_coverage": "available",
        "diagnostic_coverage_reason": "observed",
        "diagnostics": [
            {
                "stage": "binding_evaluation",
                "reason_code": "binding_evaluation_failed",
                "node_pointer": "/do/0/失敗",
            }
        ],
        "diagnostics_truncated": False,
        "record_counts": {
            "execution_scopes": {"total": 0, "returned": 0, "truncated": False},
            "attempts": {"total": 0, "returned": 0, "truncated": False},
            "node_executions": {"total": 0, "returned": 0, "truncated": False},
            "agent_invocations": {"total": 0, "returned": 0, "truncated": False},
            "checkpoint_operations": {"total": 0, "returned": 0, "truncated": False},
            "nodes": {"total": len(nodes), "returned": len(nodes), "truncated": False},
            "edges": {"total": 0, "returned": 0, "truncated": False},
        },
    }


def _config(tmp_path, permissions: tuple[str, ...] = ()) -> BridgeConfig:
    return replace(
        BridgeConfig.from_sources(
            explicit_allowed_roots=(str(tmp_path),),
            environ={},
            config_data={},
        ),
        workflow_mcp_permissions=permissions,
    )


class FakeTaskService:
    def __init__(self) -> None:
        self.task_ids: list[str] = []
        self.event_calls: list[tuple[str, int, int]] = []
        self.task_response: dict[str, Any] | None = None

    async def get_workflow_tasks(self, workflow_id: str) -> dict[str, Any]:
        self.task_ids.append(workflow_id)
        if self.task_response is not None:
            return self.task_response
        return {
            "schema_version": 1,
            "workflow_id": workflow_id,
            "run_id": "run-fixture",
            "workflow_status": "running",
            "coverage": "complete",
            "latest_event_id": 0,
            "snapshot_version": "sha256:fixture",
            "truncated": False,
            "nodes": [],
            "edges": [],
        }

    async def get_workflow_task_events(
        self, workflow_id: str, *, after_id: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        self.event_calls.append((workflow_id, after_id, limit))
        return {"workflow_id": workflow_id, "events": [], "next_after_id": after_id}


class VersionedTaskService(FakeTaskService):
    def __init__(self) -> None:
        super().__init__()
        self.projection_versions: list[tuple[str, int]] = []

    async def get_workflow_tasks(
        self, workflow_id: str, *, projection_version: int = 1
    ) -> dict[str, Any]:
        self.projection_versions.append(("tasks", projection_version))
        return await super().get_workflow_tasks(workflow_id)

    async def get_workflow_task_events(
        self,
        workflow_id: str,
        *,
        after_id: int = 0,
        limit: int = 100,
        projection_version: int = 1,
    ) -> dict[str, Any]:
        self.projection_versions.append(("events", projection_version))
        return await super().get_workflow_task_events(workflow_id, after_id=after_id, limit=limit)


class FakeRuntime:
    def __init__(self, service: FakeTaskService | None = None) -> None:
        self.bridge = SimpleNamespace()
        if service is not None:
            self.workflow_service = service

    async def start(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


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
        (("read",), _TASK_TOOLS),
        (("read", "write", "execute"), _TASK_TOOLS),
    ],
)
def test_task_mcp_tools_are_registered_only_with_read_permission(tmp_path, permissions, expected):
    app = create_app(_config(tmp_path, permissions), runtime_factory=lambda _: FakeRuntime())
    names = {tool.name for tool in app.state.mcp_server._tool_manager.list_tools()}

    assert names & _TASK_TOOLS == expected


@pytest.mark.asyncio
async def test_task_mcp_calls_shared_service_without_starting_workflow(tmp_path) -> None:
    service = FakeTaskService()
    runtime = FakeRuntime(service)
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: runtime)

    async with _mcp_client(app) as client:
        tasks = await client.call_tool("workflow_run_tasks", {"workflow_id": "wf-fixture"})
        events = await client.call_tool(
            "workflow_run_events",
            {"workflow_id": "wf-fixture", "after_id": 7, "limit": 3},
        )

    assert tasks.structured_content["workflow_id"] == "wf-fixture"
    assert events.structured_content["next_after_id"] == 7
    assert service.task_ids == ["wf-fixture"]
    assert service.event_calls == [("wf-fixture", 7, 3)]


@pytest.mark.asyncio
async def test_task_mcp_returns_safe_error_when_runtime_service_is_missing(tmp_path) -> None:
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime())

    async with _mcp_client(app) as client:
        result = await client.call_tool("workflow_run_tasks", {"workflow_id": "wf-fixture"})

    assert result.structured_content == {"error": "workflow_service_unavailable"}


@pytest.mark.asyncio
async def test_task_mcp_rejects_oversized_service_response(tmp_path) -> None:
    service = FakeTaskService()
    service.task_response = {"payload": "x" * (256 * 1024 + 1)}
    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(service),
    )

    async with _mcp_client(app) as client:
        result = await client.call_tool("workflow_run_tasks", {"workflow_id": "wf-fixture"})

    assert result.structured_content == {"error": "response_too_large"}


@pytest.mark.asyncio
async def test_task_mcp_negotiates_projection_version_two(tmp_path) -> None:
    service = VersionedTaskService()
    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(service),
    )

    async with _mcp_client(app) as client:
        tasks = await client.call_tool(
            "workflow_run_tasks",
            {"workflow_id": "wf-fixture", "projection_version": 2},
        )
        events = await client.call_tool(
            "workflow_run_events",
            {"workflow_id": "wf-fixture", "after_id": 7, "limit": 3, "projection_version": 2},
        )

    assert tasks.structured_content["workflow_id"] == "wf-fixture"
    assert events.structured_content["next_after_id"] == 7
    assert service.projection_versions == [("tasks", 2), ("events", 2)]


@pytest.mark.asyncio
async def test_task_mcp_returns_near_cap_schema2_utf8_payload(tmp_path) -> None:
    workflow_id = "wf-fixture"
    service = VersionedTaskService()
    service.task_response = _near_cap_schema2_task_response(workflow_id)
    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(service),
    )

    async with _mcp_client(app) as client:
        result = await client.call_tool(
            "workflow_run_tasks",
            {"workflow_id": workflow_id, "projection_version": 2},
        )

    assert result.structured_content == service.task_response
    encoded = json.dumps(
        result.structured_content,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert 240 * 1024 < len(encoded) <= 256 * 1024
