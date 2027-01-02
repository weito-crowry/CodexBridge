from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx2 as httpx
import pytest
from mcp import ClientSession

from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app
from codex_bridge.workflows.debug_control_service import (
    DebugControlError,
    DebugRunContext,
    WorkflowDebugControlService,
)
from codex_bridge.workflows.debug_session_store import DebugSessionStore
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointRunBinding
from tests.test_workflow_debug_control_http import (
    _TARGET_WORKFLOW_ID,
    _TOKEN,
    _binding,
    _create_paused_run,
    _headers,
)
from tests.test_workflow_debug_control_http import (
    _app as _http_app,
)

_READ_TOOLS = {
    "workflow_debug_state_get",
    "workflow_debug_inspect",
    "workflow_debug_preview",
}
_WRITE_TOOLS = {
    "workflow_debug_breakpoint_add",
    "workflow_debug_breakpoint_remove",
    "workflow_debug_breakpoint_set_enabled",
}
_EXECUTE_TOOLS = {"workflow_debug_command_send"}


class _Runtime:
    def __init__(self, service: WorkflowDebugControlService | None = None) -> None:
        self.bridge = SimpleNamespace(app_server_ready=True)
        self.workflow_service = SimpleNamespace(debug_control=service) if service else None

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


def _config(tmp_path: Path, permissions: tuple[str, ...]) -> BridgeConfig:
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


def _mcp_app(
    tmp_path: Path,
    service: WorkflowDebugControlService | None,
    permissions: tuple[str, ...] = ("read", "write", "execute"),
):
    runtime = _Runtime(service)
    return create_app(_config(tmp_path, permissions), runtime_factory=lambda _settings: runtime)


def _service_for_contexts(
    root: DebugRunContext,
    children: dict[str, DebugRunContext] | None = None,
) -> WorkflowDebugControlService:
    child_contexts = children or {}

    def resolve(run_id: str, execution_id: str | None) -> DebugRunContext:
        if run_id != root.run_id:
            raise DebugControlError("debug_not_found")
        if execution_id is None or execution_id == root.execution_id:
            return root
        context = child_contexts.get(execution_id)
        if context is None:
            raise DebugControlError("debug_not_found")
        return context

    return WorkflowDebugControlService(resolve)


@pytest.mark.asyncio
async def test_debug_mcp_tool_discovery_permissions_and_target_schema(tmp_path: Path) -> None:
    expected_by_permission = {
        ("read",): _READ_TOOLS,
        ("write",): _WRITE_TOOLS,
        ("execute",): _EXECUTE_TOOLS,
        ("read", "write", "execute"): _READ_TOOLS | _WRITE_TOOLS | _EXECUTE_TOOLS,
    }

    for permissions, expected in expected_by_permission.items():
        app = _mcp_app(tmp_path, None, permissions)
        names = {tool.name for tool in app.state.mcp_server._tool_manager.list_tools()}
        assert names & (_READ_TOOLS | _WRITE_TOOLS | _EXECUTE_TOOLS) == expected

    app = _mcp_app(tmp_path, None)
    async with _mcp_client(app) as client:
        catalog = await client.list_tools()
    schemas = {
        tool.name: tool.input_schema
        for tool in catalog.tools
        if tool.name in _READ_TOOLS | _WRITE_TOOLS | _EXECUTE_TOOLS
    }
    for schema in schemas.values():
        properties = schema["properties"]
        assert "run_id" in properties
        assert "target_workflow_id" not in properties
        assert "path" not in properties
        assert "run_directory" not in properties
    assert schemas["workflow_debug_command_send"]["properties"]["command"]["enum"] == [
        "STEP",
        "CONTINUE",
    ]


@pytest.mark.asyncio
async def test_debug_mcp_state_inspect_preview_match_http_and_reject_stale_targets(
    tmp_path: Path,
) -> None:
    service, visit_key, revision = _create_paused_run(tmp_path)
    binding = _binding()
    app = _mcp_app(tmp_path, service)
    http_app = _http_app(service)
    path = f"/ui-api/control/workflow-runs/{binding.run_id}/debug"

    async with _mcp_client(app) as mcp_client:
        state = await mcp_client.call_tool("workflow_debug_state_get", {"run_id": binding.run_id})
        inspected = await mcp_client.call_tool(
            "workflow_debug_inspect",
            {"run_id": binding.run_id, "visit_key": visit_key, "expected_revision": revision},
        )
        preview = await mcp_client.call_tool(
            "workflow_debug_preview",
            {
                "run_id": binding.run_id,
                "visit_key": visit_key,
                "expected_revision": revision,
                "expression": ".value",
            },
        )
        stale_visit = await mcp_client.call_tool(
            "workflow_debug_inspect",
            {"run_id": binding.run_id, "visit_key": "0" * 64, "expected_revision": revision},
        )
        stale_revision = await mcp_client.call_tool(
            "workflow_debug_inspect",
            {"run_id": binding.run_id, "visit_key": visit_key, "expected_revision": revision - 1},
        )
        wrong_run = await mcp_client.call_tool(
            "workflow_debug_state_get", {"run_id": "run-" + "b" * 32}
        )
        forged_target = await mcp_client.call_tool(
            "workflow_debug_state_get",
            {"run_id": binding.run_id, "target_workflow_id": "forged-target"},
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=http_app, client=("127.0.0.1", 1234)),
        base_url="http://localhost:18001",
    ) as http_client:
        http_state = await http_client.get(path, headers=_headers())
        http_inspected = await http_client.post(
            path + "/inspect",
            headers=_headers(),
            json={"visit_key": visit_key, "expected_revision": revision},
        )
        http_preview = await http_client.post(
            path + "/preview",
            headers=_headers(),
            json={"visit_key": visit_key, "expected_revision": revision, "expression": ".value"},
        )

    assert state.structured_content == http_state.json()
    assert inspected.structured_content == http_inspected.json()
    assert preview.structured_content == http_preview.json()
    assert preview.structured_content["outputs"] == [2]
    assert stale_visit.structured_content == {"error": "debug_preview_stale"}
    assert stale_revision.structured_content == {"error": "debug_preview_stale"}
    assert wrong_run.structured_content == {"error": "debug_not_found"}
    assert forged_target.structured_content == {"error": "debug_invalid"}


@pytest.mark.asyncio
async def test_debug_mcp_breakpoint_cas_and_binding_mismatch(tmp_path: Path) -> None:
    service, _visit_key, revision = _create_paused_run(tmp_path)
    binding = _binding()
    app = _mcp_app(tmp_path, service)

    async with _mcp_client(app) as client:
        added = await client.call_tool(
            "workflow_debug_breakpoint_add",
            {
                "run_id": binding.run_id,
                "node_pointer": "/do/1/agent",
                "scope": "do",
                "expected_revision": revision,
            },
        )
        assert "breakpoint_id" in added.structured_content, added.structured_content
        stale = await client.call_tool(
            "workflow_debug_breakpoint_set_enabled",
            {
                "run_id": binding.run_id,
                "breakpoint_id": added.structured_content["breakpoint_id"],
                "enabled": False,
                "expected_revision": revision,
            },
        )
        disabled = await client.call_tool(
            "workflow_debug_breakpoint_set_enabled",
            {
                "run_id": binding.run_id,
                "breakpoint_id": added.structured_content["breakpoint_id"],
                "enabled": False,
                "expected_revision": revision + 1,
            },
        )
        removed = await client.call_tool(
            "workflow_debug_breakpoint_remove",
            {
                "run_id": binding.run_id,
                "breakpoint_id": added.structured_content["breakpoint_id"],
                "expected_revision": revision + 2,
            },
        )

    wrong_target_context = DebugRunContext(
        run_id=binding.run_id,
        execution_id=binding.run_id,
        run_directory=tmp_path / binding.run_id,
        binding=binding,
        target_workflow_id="55555555-5555-4555-8555-555555555555",
    )
    wrong_target_service = _service_for_contexts(wrong_target_context)
    wrong_target_app = _mcp_app(tmp_path, wrong_target_service)
    async with _mcp_client(wrong_target_app) as client:
        mismatch = await client.call_tool("workflow_debug_state_get", {"run_id": binding.run_id})

    assert added.structured_content["revision"] == revision + 1
    assert stale.structured_content == {"error": "debug_revision_conflict"}
    assert disabled.structured_content["revision"] == revision + 2
    assert removed.structured_content == {
        "breakpoint_id": added.structured_content["breakpoint_id"],
        "revision": revision + 3,
        "changed": True,
        "enabled": None,
    }
    assert mismatch.structured_content == {"error": "debug_binding_mismatch"}


@pytest.mark.asyncio
@pytest.mark.parametrize("command_kind", ["STEP", "CONTINUE"])
async def test_debug_mcp_command_send_failure_and_same_key_retry_match_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_kind: str,
) -> None:
    from codex_bridge.workflows import debug_runtime as debug_runtime_module

    (tmp_path / "mcp").mkdir()
    (tmp_path / "http").mkdir()
    mcp_service, visit_key, revision = _create_paused_run(tmp_path / "mcp")
    http_service, http_visit_key, http_revision = _create_paused_run(tmp_path / "http")
    assert (visit_key, revision) == (http_visit_key, http_revision)
    binding = _binding()
    app = _mcp_app(tmp_path, mcp_service)
    http_app = _http_app(http_service)
    path = f"/ui-api/control/workflow-runs/{binding.run_id}/debug/commands"
    command = {
        "command": command_kind,
        "visit_key": visit_key,
        "expected_revision": revision,
        "idempotency_key": "mcp-http-same-key-001",
    }

    def failed_send(*_args, **_kwargs) -> None:
        raise OSError("private transport detail")

    monkeypatch.setattr(debug_runtime_module.DBOS, "send", failed_send)
    async with _mcp_client(app) as client:
        mcp_failed = await client.call_tool(
            "workflow_debug_command_send", {"run_id": binding.run_id, **command}
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app, client=("127.0.0.1", 1234)),
            base_url="http://localhost:18001",
        ) as http_client:
            http_failed = await http_client.post(path, headers=_headers(), json=command)

        sent: list[tuple[str, str]] = []

        def accepted_send(target, _payload, *, topic, idempotency_key) -> None:
            assert topic
            sent.append((target, idempotency_key))

        monkeypatch.setattr(debug_runtime_module.DBOS, "send", accepted_send)
        mcp_retry = await client.call_tool(
            "workflow_debug_command_send", {"run_id": binding.run_id, **command}
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app, client=("127.0.0.1", 1234)),
            base_url="http://localhost:18001",
        ) as http_client:
            http_retry = await http_client.post(path, headers=_headers(), json=command)

    expected_failure = {
        "error": "debug_send_failed",
        "command_state": "PERMIT_RECORDED",
        "recorded_revision": revision + 1,
        "retryable_with_same_idempotency_key": True,
    }
    assert mcp_failed.structured_content == expected_failure
    assert http_failed.status_code == 503
    assert http_failed.json() == expected_failure
    assert "private transport detail" not in str(mcp_failed.structured_content)
    assert "private transport detail" not in http_failed.text
    assert mcp_retry.structured_content == http_retry.json()
    assert mcp_retry.structured_content["command_state"] == "PERMIT_RECORDED"
    assert mcp_retry.structured_content["send_status"] == "accepted"
    assert len(sent) == 2
    assert all(target == _TARGET_WORKFLOW_ID for target, _idempotency_key in sent)


@pytest.mark.asyncio
async def test_debug_mcp_child_execution_id_is_the_only_child_selector(tmp_path: Path) -> None:
    root_binding = _binding()
    root_dir = tmp_path / root_binding.run_id
    root_dir.mkdir()
    DebugSessionStore.initialize_new_database(
        root_dir,
        root_binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
    )
    root_context = DebugRunContext(
        run_id=root_binding.run_id,
        execution_id=root_binding.run_id,
        run_directory=root_dir,
        binding=root_binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
    )

    child_id = "run-" + "c" * 32
    child_target = "77777777-7777-4777-8777-777777777777"
    child_binding = ExecutionCheckpointRunBinding(
        run_id=root_binding.run_id,
        workflow_id=child_target,
        execution_id=child_id,
        definition_id=root_binding.definition_id,
        definition_revision=root_binding.definition_revision,
        source_sha256=root_binding.source_sha256,
        contract_sha256=root_binding.contract_sha256,
        binding_digest=root_binding.binding_digest,
        normalized_input_sha256=root_binding.normalized_input_sha256,
    )
    child_dir = root_dir / "children" / child_id
    child_dir.mkdir(parents=True)
    DebugSessionStore.initialize_new_database(
        child_dir,
        child_binding,
        target_workflow_id=child_target,
    )
    child_context = DebugRunContext(
        run_id=root_binding.run_id,
        execution_id=child_id,
        run_directory=child_dir,
        binding=child_binding,
        target_workflow_id=child_target,
    )
    service = _service_for_contexts(root_context, {child_id: child_context})
    app = _mcp_app(tmp_path, service)

    async with _mcp_client(app) as client:
        child_state = await client.call_tool(
            "workflow_debug_state_get",
            {"run_id": root_binding.run_id, "execution_id": child_id},
        )
        wrong_child = await client.call_tool(
            "workflow_debug_state_get",
            {"run_id": root_binding.run_id, "execution_id": "run-" + "d" * 32},
        )

    assert child_state.structured_content["execution_id"] == child_id
    assert child_state.structured_content["target_workflow_id"] == child_target
    assert wrong_child.structured_content == {"error": "debug_not_found"}


@pytest.mark.asyncio
async def test_debug_mcp_uses_existing_response_size_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import mcp as mcp_module

    service, _visit_key, _revision = _create_paused_run(tmp_path)
    app = _mcp_app(tmp_path, service)
    monkeypatch.setattr(mcp_module, "MAX_MCP_RESPONSE_BYTES", 1)
    async with _mcp_client(app) as client:
        result = await client.call_tool("workflow_debug_state_get", {"run_id": _binding().run_id})
    assert result.structured_content == {"error": "response_too_large"}
