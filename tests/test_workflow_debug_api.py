from __future__ import annotations

from pathlib import Path

import httpx2 as httpx
import pytest

from codex_bridge.activity import ActivityStore
from codex_bridge.server import create_app
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
from codex_bridge.workflows.service import WorkflowService
from tests.test_workflow_data_inspector import _invocation
from tests.test_workflow_debug_profiles import _pin
from tests.test_workflow_mcp import _TOKEN, FakeRuntime, _config, _mcp_client
from tests.test_workflow_recovery_analyzer import _ped_binding, _strict_run
from tests.test_workflows_api import FakeBridge, FakeWorkerManager

_BASE = "/ui-api/control/workflow-debug/"
_AUTH = {"authorization": f"Bearer {_TOKEN}"}


async def test_debug_http_and_mcp_share_values_and_profile_history(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    manager = FakeWorkerManager(run.state_root, run.workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    config = _config(tmp_path, ("read", "write"))
    ui = create_ui_app(FakeBridge(), ActivityStore(), config, workflow_service=service)
    runtime = FakeRuntime(service)
    app = create_app(config, runtime_factory=lambda _: runtime)
    binding = _ped_binding(run)
    request = {"run_id": binding.run_id, "workflow_id": binding.workflow_id}
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui, client=("127.0.0.1", 4567)),
            base_url="http://localhost",
        ) as http,
        _mcp_client(app) as mcp,
    ):
        assert (await http.post(_BASE + "invocations", json=request)).status_code == 403
        assert (
            await http.post(
                _BASE + "invocations",
                headers={**_AUTH, "origin": "https://example.com"},
                json=request,
            )
        ).status_code == 403
        http.headers.update(_AUTH)
        assert (await http.post(_BASE + "invocations", json=request)).status_code == 404
        ped = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
        node = _invocation(run)
        ped.append_pre(node, effective_input=None, variables={"count": 1}, input_origin="EXECUTED")
        ped.append_post(node, effective_output={"ok": True}, output_origin="EXECUTED")
        listing = await http.post(_BASE + "invocations", json=request)
        assert listing.status_code == 200
        assert listing.headers["cache-control"] == "no-store"
        result = await mcp.call_tool("workflow_invocations_list", request)
        assert result.structured_content == listing.json()
        detail = dict(request, invocation=listing.json()["items"][0])
        response = await http.post(_BASE + "inspect", json=detail)
        assert response.status_code == 200
        assert response.json()["pre"]["present"]
        assert response.json()["pre"]["value"] is None
        assert "variables" not in response.json()["pre"]
        result = await mcp.call_tool("workflow_invocation_get", detail)
        assert result.structured_content == response.json()
        with_vars = await mcp.call_tool(
            "workflow_invocation_get", dict(detail, include_variables=True)
        )
        assert with_vars.structured_content["pre"]["variables"]["value"] == {"count": 1}
        profile = {"definition_id": node.definition_id, "profile_id": "main"}
        save = dict(
            profile,
            definition_revision=1,
            expected_revision=0,
            mutation_id="save-001",
            change={"action": "import", "source": response.json()["post"]["source"]},
        )
        created = await mcp.call_tool("workflow_debug_profile_save", save)
        assert created.structured_content["revision"] == 1
        assert "pins" not in created.structured_content
        assert (await http.post(_BASE + "save", json=save)).json() == created.structured_content
        conflict = await http.post(_BASE + "save", json=dict(save, mutation_id="another"))
        assert conflict.status_code == 409
        history = await mcp.call_tool("workflow_debug_profiles_list", profile)
        assert history.structured_content == {"items": [created.structured_content]}
        fetched = await http.post(_BASE + "profile", json=profile)
        assert next(iter(fetched.json()["pins"].values()))["value"] == {"ok": True}
        assert (
            await mcp.call_tool("workflow_debug_profile_get", profile)
        ).structured_content == fetched.json()
        mismatch = await http.post(_BASE + "invocations", json=dict(request, workflow_id="other"))
        assert mismatch.status_code == 409
        invalid = await http.post(
            _BASE + "save", json=dict(save, change={"action": "bad", "value": "private"})
        )
        assert invalid.status_code == 409
        assert "private" not in invalid.text
        assert (
            await http.post(
                _BASE + "save",
                content='{"a":1,"a":2}',
                headers={"content-type": "application/json"},
            )
        ).status_code == 400
        object.__setattr__(config, "workflow_mcp_permissions", ())
        for tool, args in (
            ("workflow_invocation_get", detail),
            ("workflow_debug_profile_save", save),
        ):
            denied = await mcp.call_tool(tool, args)
            assert denied.structured_content == {"error": "workflow_permission_denied"}
        assert manager.start_calls == []


@pytest.mark.parametrize("permissions", [(), ("read",), ("write",), ("execute",)])
def test_catalog_respects_separate_permissions(
    tmp_path: Path, permissions: tuple[str, ...]
) -> None:
    app = create_app(_config(tmp_path, permissions), runtime_factory=lambda _: FakeRuntime())
    names = {t.name for t in app.state.mcp_server._tool_manager.list_tools()}
    for name in (
        "workflow_invocations_list",
        "workflow_invocation_get",
        "workflow_debug_profiles_list",
        "workflow_debug_profile_get",
    ):
        assert (name in names) == ("read" in permissions)
    assert ("workflow_debug_profile_save" in names) == ("write" in permissions)


async def test_debug_oversize_and_invalid_payloads_do_not_echo_values(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    manager = FakeWorkerManager(run.state_root, run.workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    profile = {"definition_id": _invocation(run).definition_id, "profile_id": "main"}
    value = "private" * 11000
    save = dict(
        profile, definition_revision=1, expected_revision=0, mutation_id="id", change=_pin(value)
    )
    result = await service.workflow_debug("save", save)
    assert result["revision"] == 1
    app = create_app(_config(tmp_path, ("read",)), runtime_factory=lambda _: FakeRuntime(service))
    async with _mcp_client(app) as client:
        reply = await client.call_tool("workflow_debug_profile_get", profile)
        assert reply.structured_content == {"error": "response_too_large"}
        assert "private" not in str(reply.content)
    assert await service.workflow_debug(
        "save", dict(save, mutation_id="new", change=_pin(value * 2))
    ) == {"error": "debug_invalid"}
    assert manager.start_calls == []
