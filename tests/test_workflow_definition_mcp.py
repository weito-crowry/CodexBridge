from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import anyio
import httpx2 as httpx
import pytest
from mcp import ClientSession

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.definitions import WorkflowDefinitionRepository
from tests.test_workflows_api import _workflow_yaml

_DEFINITION_READ_TOOLS = {
    "workflow_definitions_list",
    "workflow_definition_get",
    "workflow_graph_get",
}
_DEFINITION_WRITE_TOOLS = {
    "workflow_definition_validate",
    "workflow_definition_validate_start",
    "workflow_definition_create",
    "workflow_definition_update",
}
_WORKFLOW_RUN_TOOLS = {
    "workflow_runs_list",
    "workflow_run_get",
    "workflow_run_status",
    "workflow_run_result",
}
_HTTP_BASE = "/ui-api/control/workflow-definitions"
_TOKEN = "definition-mcp-test-token"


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


class FakeRuntime:
    def __init__(
        self,
        repository: WorkflowDefinitionRepository | None = None,
        native_task_registry=None,
    ) -> None:
        self.bridge = SimpleNamespace()
        if repository is not None:
            self.workflow_definitions = repository
        if native_task_registry is not None:
            self.native_task_registry = native_task_registry
        self.start_count = 0
        self.shutdown_count = 0

    async def start(self) -> None:
        self.start_count += 1
        native_tasks = getattr(self, "native_task_registry", None)
        if native_tasks is not None:
            native_tasks.initialize()

    async def shutdown(self) -> None:
        self.shutdown_count += 1
        native_tasks = getattr(self, "native_task_registry", None)
        if native_tasks is not None:
            await native_tasks.close()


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


def _source(name: str, prompt: str) -> str:
    return _workflow_yaml(prompt).replace("fixed-codex-job", name)


def _http_transport(app):
    return httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))


@pytest.mark.asyncio
async def test_async_validation_returns_codex_monitor_ids_and_invalid_result(
    tmp_path, monkeypatch
) -> None:
    from codex_bridge.native_tasks import NativeTaskRegistry
    from codex_bridge.workflows import definition_mcp
    from codex_bridge.workflows.definitions import DefinitionInvalid

    registry = NativeTaskRegistry(tmp_path / "state" / "native-tasks.sqlite")
    runtime = FakeRuntime(WorkflowDefinitionRepository(tmp_path / "state"), registry)
    app = create_app(_config(tmp_path, ("write",)), runtime_factory=lambda _: runtime)

    def invalid_validation(*_args, **_kwargs):
        raise DefinitionInvalid("PRIVATE-VALIDATION-DETAIL")

    monkeypatch.setattr(definition_mcp, "_validate_definition_revision", invalid_validation)

    async with _mcp_client(app) as client:
        accepted = await client.call_tool(
            "workflow_definition_validate_start",
            {"source_yaml": _source("async-invalid", "private validation prompt")},
        )
        assert accepted.structured_content["status"] in {"queued", "in_progress"}
        assert accepted.structured_content["task_kind"] == "workflow_definition_validation"
        status = await client.call_tool(
            "codex_status",
            {"thread_id": accepted.structured_content["thread_id"]},
        )
        waited = await client.call_tool(
            "codex_wait",
            {
                "thread_id": accepted.structured_content["thread_id"],
                "turn_id": accepted.structured_content["turn_id"],
                "timeout_seconds": 2,
            },
        )

    assert status.structured_content["thread_id"] == accepted.structured_content["thread_id"]
    assert waited.structured_content["state"] == "completed"
    assert waited.structured_content["native_task"]["result"] == {
        "valid": False,
        "validation_error": "workflow_definition_invalid",
    }
    assert "PRIVATE-VALIDATION-DETAIL" not in str(waited.structured_content)
    assert "private validation prompt" not in str(waited.structured_content)


@pytest.mark.parametrize(
    ("permissions", "expected_definitions", "expected_runs"),
    [
        ((), set(), set()),
        (("execute",), set(), set()),
        (("read",), _DEFINITION_READ_TOOLS, _WORKFLOW_RUN_TOOLS),
        (("write",), _DEFINITION_WRITE_TOOLS, set()),
        (
            ("read", "write", "execute"),
            _DEFINITION_READ_TOOLS | _DEFINITION_WRITE_TOOLS,
            _WORKFLOW_RUN_TOOLS,
        ),
    ],
)
def test_definition_tools_catalog_respects_read_and_write_permissions(
    tmp_path, permissions, expected_definitions, expected_runs
) -> None:
    app = create_app(
        _config(tmp_path, permissions),
        runtime_factory=lambda _: FakeRuntime(),
    )
    names = {tool.name for tool in app.state.mcp_server._tool_manager.list_tools()}

    assert names & (_DEFINITION_READ_TOOLS | _DEFINITION_WRITE_TOOLS) == expected_definitions
    assert names & _WORKFLOW_RUN_TOOLS == expected_runs


@pytest.mark.asyncio
async def test_http_and_mcp_share_one_repository_for_create_get_update_history_and_graph(
    tmp_path,
) -> None:
    state_root = tmp_path / "state" / "workflows"
    repository = WorkflowDefinitionRepository(state_root)
    settings = _config(tmp_path, ("read", "write"))
    runtime = FakeRuntime(repository)
    mcp_app = create_app(settings, runtime_factory=lambda _: runtime)
    ui_app = create_ui_app(
        SimpleNamespace(app_server_ready=True),
        ActivityStore(),
        settings,
        workflow_definitions=repository,
    )
    source_one = _source("shared-definition", "private-shared-prompt-one")
    source_two = _source("shared-definition-updated", "private-shared-prompt-two")

    async with httpx.AsyncClient(
        transport=_http_transport(ui_app), base_url="http://localhost"
    ) as client:
        created = await client.post(
            _HTTP_BASE,
            headers={"authorization": f"Bearer {_TOKEN}"},
            json={
                "mutation_request_id": "shared-http-create",
                "source_yaml": source_one,
                "max_live_codex_jobs": 1,
            },
        )
    assert created.status_code == 201
    definition_id = created.json()["definition_id"]
    async with httpx.AsyncClient(
        transport=_http_transport(ui_app), base_url="http://localhost"
    ) as client:
        graph = await client.get(
            f"{_HTTP_BASE}/{definition_id}/graph?revision=1",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        node = graph.json()["graph"]["nodes"][0]
        layout_saved = await client.put(
            f"{_HTTP_BASE}/{definition_id}/revisions/1/layout",
            headers={"authorization": f"Bearer {_TOKEN}"},
            json={
                "expected_layout_revision": 0,
                "layout": {
                    "schema_version": 1,
                    "scopes": {
                        node["parent_scope"]: {
                            node["node_id"]: {"x": 120, "y": 340, "shape": "diamond"}
                        }
                    },
                },
            },
        )
    assert graph.status_code == layout_saved.status_code == 200

    async with _mcp_client(mcp_app) as client:
        catalog = await client.list_tools()
        assert _WORKFLOW_RUN_TOOLS | _DEFINITION_READ_TOOLS | _DEFINITION_WRITE_TOOLS <= {
            tool.name for tool in catalog.tools
        }
        fetched = await client.call_tool(
            "workflow_definition_get", {"definition_id": definition_id}
        )
        listing = await client.call_tool("workflow_definitions_list", {})
        validated = await client.call_tool(
            "workflow_definition_validate",
            {"source_yaml": source_two, "max_live_codex_jobs": 1},
        )
        projected = await client.call_tool(
            "workflow_graph_get", {"definition_id": definition_id, "revision": 1}
        )
        mcp_created = await client.call_tool(
            "workflow_definition_create",
            {
                "mutation_request_id": "shared-mcp-create",
                "source_yaml": _source("created-through-mcp", "private-mcp-create-prompt"),
                "max_live_codex_jobs": 1,
            },
        )
        updated = await client.call_tool(
            "workflow_definition_update",
            {
                "definition_id": definition_id,
                "expected_revision": 1,
                "mutation_request_id": "shared-mcp-update",
                "source_yaml": source_two,
                "max_live_codex_jobs": 1,
            },
        )
        projected_latest = await client.call_tool(
            "workflow_graph_get", {"definition_id": definition_id}
        )
        assert fetched.structured_content["source_yaml"] == source_one
        assert "private-shared-prompt-one" not in str(listing.structured_content)
        assert "source_yaml" not in listing.structured_content["definitions"][0]
        assert validated.structured_content["valid"] is True
        assert "source_yaml" not in validated.structured_content
        assert "private-shared-prompt-two" not in str(validated.structured_content)
        assert "private-shared-prompt-one" in str(projected.structured_content)
        assert mcp_created.structured_content["revision"] == 1
        assert "source_yaml" not in mcp_created.structured_content
        assert "private-mcp-create-prompt" not in str(mcp_created.structured_content)
        assert updated.structured_content["revision"] == 2
        assert "source_yaml" not in updated.structured_content

    async with httpx.AsyncClient(
        transport=_http_transport(ui_app), base_url="http://localhost"
    ) as client:
        history = await client.get(
            f"{_HTTP_BASE}/{definition_id}/revisions/2",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        mcp_created_detail = await client.get(
            f"{_HTTP_BASE}/{mcp_created.structured_content['definition_id']}",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        graph = await client.get(
            f"{_HTTP_BASE}/{definition_id}/graph?revision=2",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        graph_revision_one = await client.get(
            f"{_HTTP_BASE}/{definition_id}/graph?revision=1",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        carried_layout = await client.get(
            f"{_HTTP_BASE}/{definition_id}/revisions/2/layout",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )

    assert (
        history.status_code
        == graph.status_code
        == graph_revision_one.status_code
        == carried_layout.status_code
        == mcp_created_detail.status_code
        == 200
    )
    assert history.json()["source_yaml"] == source_two
    assert mcp_created_detail.json()["revision"] == 1
    assert graph.json()["revision"] == 2
    assert graph.json() == projected_latest.structured_content
    assert graph_revision_one.json() == projected.structured_content
    assert carried_layout.json()["layout_revision"] == 1
    carried_node = graph.json()["graph"]["nodes"][0]
    assert carried_layout.json()["layout"]["scopes"][carried_node["parent_scope"]][
        carried_node["node_id"]
    ] == {"x": 120.0, "y": 340.0, "shape": "diamond"}
    assert graph.headers["etag"] == graph.json()["etag"]
    assert graph_revision_one.headers["etag"] == graph_revision_one.json()["etag"]
    assert "private-shared-prompt-two" in graph.text
    assert not (state_root / "requests.sqlite").exists()
    assert runtime.start_count == runtime.shutdown_count == 1


@pytest.mark.asyncio
async def test_definition_mcp_errors_are_classified_and_handlers_recheck_permissions(
    tmp_path,
) -> None:
    state_root = tmp_path / "state"
    repository = WorkflowDefinitionRepository(state_root)
    settings = _config(tmp_path, ("read", "write"))
    app = create_app(settings, runtime_factory=lambda _: FakeRuntime(repository))
    object.__setattr__(settings, "workflow_mcp_permissions", ("read",))

    async with _mcp_client(app) as client:
        permission_denied = await client.call_tool(
            "workflow_definition_create",
            {
                "mutation_request_id": "permission-denied",
                "source_yaml": _source("permission", "secret"),
                "max_live_codex_jobs": 1,
            },
        )
        invalid = await client.call_tool("workflow_definition_get", {"definition_id": "not-a-uuid"})
        missing = await client.call_tool(
            "workflow_definition_get",
            {"definition_id": "00000000-0000-4000-8000-000000000001"},
        )

    assert permission_denied.structured_content == {"error": "workflow_permission_denied"}
    assert invalid.structured_content == {"error": "workflow_definition_invalid"}
    assert missing.structured_content == {"error": "workflow_definition_not_found"}
    assert not (state_root / "definitions.sqlite").exists()


@pytest.mark.asyncio
async def test_definition_mcp_reports_unavailable_and_enforces_response_limit(
    tmp_path, monkeypatch
) -> None:
    import codex_bridge.workflows.definition_mcp as mcp_module

    unavailable_app = create_app(
        _config(tmp_path, ("read", "write")), runtime_factory=lambda _: FakeRuntime()
    )
    async with _mcp_client(unavailable_app) as client:
        unavailable = await client.call_tool("workflow_definitions_list", {})
    assert unavailable.structured_content == {"error": "workflow_definition_service_unavailable"}

    repository = WorkflowDefinitionRepository(tmp_path / "saved")
    created = repository.create(
        mutation_request_id="mcp-size-create",
        source_yaml=_source("size-check", "bounded-private-prompt"),
        max_live_codex_jobs=1,
    )
    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(repository),
    )
    monkeypatch.setattr(mcp_module, "_MAX_DEFINITION_RESPONSE_BYTES", 1)
    async with _mcp_client(app) as client:
        oversized = await client.call_tool(
            "workflow_definition_get", {"definition_id": created.definition_id}
        )
        oversized_graph = await client.call_tool(
            "workflow_graph_get", {"definition_id": created.definition_id, "revision": 1}
        )
    assert oversized.structured_content == {"error": "response_too_large"}
    assert oversized_graph.structured_content == {"error": "response_too_large"}


@pytest.mark.asyncio
async def test_definition_graph_mcp_matches_http_for_strict_revisions_and_respects_gates(
    tmp_path,
) -> None:
    from codex_bridge.workflows.strict_definition_repository import (
        StrictWorkflowDefinitionRepository,
    )
    from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
    from tests import test_workflow_d6_i6_graph_api as d6_graph

    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    ui_app = d6_graph._app(tmp_path, repository, enable_d6=True)
    async with httpx.AsyncClient(
        transport=_http_transport(ui_app), base_url="http://localhost"
    ) as http:
        pure_child = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "mcp-d6-pure-child",
                "source_yaml": d6_graph._recipe_source("pure", "child.yaml"),
                "max_live_codex_jobs": 1,
                "contract": d6_graph._recipe_contract("pure", "child-contract.json"),
            },
        )
        assert pure_child.status_code == 201, pure_child.text
        pure_source = d6_graph._recipe_source(
            "pure", "root.yaml", child_id=pure_child.json()["definition_id"]
        )
        pure_root = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "mcp-d6-pure-root",
                "source_yaml": pure_source,
                "max_live_codex_jobs": 1,
                "contract": d6_graph._recipe_contract("pure", "root-contract.json"),
            },
        )
        assert pure_root.status_code == 201, pure_root.text
        pure_id = pure_root.json()["definition_id"]
        pure_v2_source = pure_source.replace("name: d6-i6-pure-root-v1", "name: d6-i6-pure-root-v2")
        pure_v2 = repository.update_d6(
            definition_id=pure_id,
            expected_revision=1,
            mutation_request_id="mcp-d6-pure-root-revision-two",
            source_yaml=pure_v2_source,
            max_live_codex_jobs=1,
            contract=d6_graph._recipe_contract("pure", "root-contract.json"),
        )
        assert pure_v2.revision == 2

        agent_child = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "mcp-d6-agent-child",
                "source_yaml": d6_graph._recipe_source("agent", "repair-child.yaml"),
                "max_live_codex_jobs": 1,
                "contract": d6_graph._recipe_contract("agent", "repair-child-contract.json"),
            },
        )
        assert agent_child.status_code == 201, agent_child.text
        agent_source = d6_graph._recipe_source(
            "agent", "root.yaml", child_id=agent_child.json()["definition_id"]
        )
        agent_root = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "mcp-d6-agent-root",
                "source_yaml": agent_source,
                "max_live_codex_jobs": 1,
                "contract": d6_graph._recipe_contract("agent", "root-contract.json"),
            },
        )
        assert agent_root.status_code == 201, agent_root.text
        agent_id = agent_root.json()["definition_id"]

        strict_v2 = repository.create(
            mutation_request_id="mcp-v2-static-definition",
            source_yaml=d6_graph._recipe_source("pure", "child.yaml"),
            max_live_codex_jobs=1,
            contract=d6_graph._recipe_contract("pure", "child-contract.json"),
        )
        before_projection = d6_graph._definition_row_snapshot(state_root)
        http_graphs = {}
        for key, definition_id, revision in (
            ("pure_exact", pure_id, 1),
            ("pure_latest", pure_id, None),
            ("agent_exact", agent_id, 1),
            ("agent_latest", agent_id, None),
            ("v2_exact", strict_v2.definition_id, 1),
            ("v2_latest", strict_v2.definition_id, None),
        ):
            suffix = f"?revision={revision}" if revision is not None else ""
            response = await http.get(
                f"{d6_graph._BASE}/{definition_id}/graph{suffix}",
                headers=d6_graph._auth(),
            )
            assert response.status_code == 200, response.text
            http_graphs[key] = response.json()
            assert response.headers["etag"] == response.json()["etag"]
        missing_http = await http.get(
            f"{d6_graph._BASE}/{pure_id}/graph?revision=99",
            headers=d6_graph._auth(),
        )

    mcp_settings = replace(
        _config(tmp_path, ("read",)),
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )
    mcp_app = create_app(
        mcp_settings,
        runtime_factory=lambda _: FakeRuntime(repository),
    )
    async with _mcp_client(mcp_app) as client:
        mcp_graphs = {}
        for key, definition_id, revision in (
            ("pure_exact", pure_id, 1),
            ("pure_latest", pure_id, None),
            ("agent_exact", agent_id, 1),
            ("agent_latest", agent_id, None),
            ("v2_exact", strict_v2.definition_id, 1),
            ("v2_latest", strict_v2.definition_id, None),
        ):
            arguments = {"definition_id": definition_id}
            if revision is not None:
                arguments["revision"] = revision
            result = await client.call_tool("workflow_graph_get", arguments)
            assert result.structured_content is not None
            mcp_graphs[key] = result.structured_content

        missing = await client.call_tool(
            "workflow_graph_get", {"definition_id": pure_id, "revision": 99}
        )
        extra_argument = await client.call_tool(
            "workflow_graph_get",
            {"definition_id": pure_id, "revision": 1, "unexpected": True},
        )

    assert mcp_graphs == http_graphs
    assert mcp_graphs["pure_exact"]["revision"] == 1
    assert mcp_graphs["pure_latest"]["revision"] == 2
    assert mcp_graphs["agent_exact"]["graph"]["nodes"]
    assert mcp_graphs["v2_exact"]["contract_version"] == 1
    assert missing_http.status_code == 404
    assert missing_http.json() == {"error": "not_found"}
    assert missing.structured_content == {"error": "workflow_definition_not_found"}
    assert extra_argument.structured_content == {"error": "workflow_definition_invalid"}
    assert d6_graph._definition_row_snapshot(state_root) == before_projection
    assert not (state_root / "requests.sqlite").exists()
    assert not [path for path in state_root.iterdir() if path.name.startswith("run-")]

    for runtime_enabled in (True, False):
        if runtime_enabled:
            disabled_settings = replace(
                mcp_settings,
                workflow_strict_runtime_enabled=True,
                workflow_strict_child_workflows_enabled=False,
            )
        else:
            # BridgeConfig rejects child workflows without strict runtime; exercise the
            # MCP conjunction independently after constructing a valid test config.
            disabled_settings = replace(
                mcp_settings,
                workflow_strict_runtime_enabled=False,
                workflow_strict_child_workflows_enabled=False,
            )
            object.__setattr__(disabled_settings, "workflow_strict_child_workflows_enabled", True)
        disabled_app = create_app(
            disabled_settings,
            runtime_factory=lambda _: FakeRuntime(repository),
        )
        async with _mcp_client(disabled_app) as disabled_client:
            denied = await disabled_client.call_tool(
                "workflow_graph_get", {"definition_id": pure_id, "revision": 1}
            )
        assert denied.structured_content == {"error": "workflow_definition_service_unavailable"}

    with sqlite3.connect(state_root / "definitions.sqlite") as connection:
        connection.execute(
            """
            UPDATE workflow_definition_contracts
            SET contract_json_canonical = contract_json_canonical || ' '
            WHERE definition_id = ? AND revision = 1
            """,
            (pure_id,),
        )
    tampered_app = create_app(
        mcp_settings,
        runtime_factory=lambda _: FakeRuntime(repository),
    )
    async with _mcp_client(tampered_app) as client:
        tampered = await client.call_tool(
            "workflow_graph_get", {"definition_id": pure_id, "revision": 1}
        )
    async with httpx.AsyncClient(
        transport=_http_transport(ui_app), base_url="http://localhost"
    ) as http:
        http_tampered = await http.get(
            f"{d6_graph._BASE}/{pure_id}/graph?revision=1",
            headers=d6_graph._auth(),
        )
    assert tampered.structured_content == {"error": "workflow_definition_service_unavailable"}
    assert http_tampered.status_code == 503
    assert http_tampered.json() == {"error": "repository_unavailable"}


@pytest.mark.asyncio
async def test_d6_definition_mcp_management_matches_enabled_http_contract(tmp_path) -> None:
    from codex_bridge.workflows.strict_definition_repository import (
        StrictWorkflowDefinitionRepository,
    )
    from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
    from tests import test_workflow_d6_i6_graph_api as d6_graph

    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    ui_app = d6_graph._app(tmp_path, repository, enable_d6=True)
    config = replace(
        _config(tmp_path, ("read", "write")),
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )
    mcp_app = create_app(config, runtime_factory=lambda _: FakeRuntime(repository))
    pure_child_contract = d6_graph._recipe_contract("pure", "child-contract.json")
    pure_child_source = d6_graph._recipe_source("pure", "child.yaml")
    agent_child_contract = d6_graph._recipe_contract("agent", "repair-child-contract.json")
    agent_child_source = d6_graph._recipe_source("agent", "repair-child.yaml")

    async with httpx.AsyncClient(
        transport=_http_transport(ui_app), base_url="http://localhost"
    ) as http:
        pure_child = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "i6-pure-child",
                "source_yaml": pure_child_source,
                "max_live_codex_jobs": 1,
                "contract": pure_child_contract,
            },
        )
        agent_child = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "i6-agent-child",
                "source_yaml": agent_child_source,
                "max_live_codex_jobs": 1,
                "contract": agent_child_contract,
            },
        )
    assert pure_child.status_code == agent_child.status_code == 201
    pure_source = d6_graph._recipe_source(
        "pure", "root.yaml", child_id=pure_child.json()["definition_id"]
    )
    pure_contract = d6_graph._recipe_contract("pure", "root-contract.json")
    agent_source = d6_graph._recipe_source(
        "agent", "root.yaml", child_id=agent_child.json()["definition_id"]
    )
    agent_contract = d6_graph._recipe_contract("agent", "root-contract.json")

    async with (
        httpx.AsyncClient(transport=_http_transport(ui_app), base_url="http://localhost") as http,
        _mcp_client(mcp_app) as mcp,
    ):
        before_validation = d6_graph._definition_row_snapshot(state_root)
        mcp_pure_validation = await mcp.call_tool(
            "workflow_definition_validate",
            {"source_yaml": pure_source, "max_live_codex_jobs": 1, "contract": pure_contract},
        )
        http_pure_validation = await http.post(
            f"{_HTTP_BASE}/validate",
            headers=d6_graph._auth(),
            json={
                "source_yaml": pure_source,
                "max_live_codex_jobs": 1,
                "contract": pure_contract,
            },
        )
        mcp_agent_validation = await mcp.call_tool(
            "workflow_definition_validate",
            {"source_yaml": agent_source, "max_live_codex_jobs": 1, "contract": agent_contract},
        )
        http_agent_validation = await http.post(
            f"{_HTTP_BASE}/validate",
            headers=d6_graph._auth(),
            json={
                "source_yaml": agent_source,
                "max_live_codex_jobs": 1,
                "contract": agent_contract,
            },
        )
        assert d6_graph._definition_row_snapshot(state_root) == before_validation
        pure_mutation = {
            "mutation_request_id": "i6-pure-root-create",
            "source_yaml": pure_source,
            "max_live_codex_jobs": 1,
            "contract": pure_contract,
        }
        mcp_created = await mcp.call_tool("workflow_definition_create", pure_mutation)
        rows_after_mcp_create = d6_graph._definition_row_snapshot(state_root)
        http_replayed_create = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json=pure_mutation,
        )
        assert d6_graph._definition_row_snapshot(state_root) == rows_after_mcp_create
        definition_id = mcp_created.structured_content["definition_id"]

        mcp_list = await mcp.call_tool("workflow_definitions_list", {"limit": 1})
        http_list = await http.get(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            params={"limit": 1},
        )
        mcp_list_next = await mcp.call_tool(
            "workflow_definitions_list",
            {"limit": 1, "cursor": mcp_list.structured_content["next_cursor"]},
        )
        http_list_next = await http.get(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            params={"limit": 1, "cursor": http_list.json()["next_cursor"]},
        )
        mcp_latest = await mcp.call_tool(
            "workflow_definition_get", {"definition_id": definition_id}
        )
        http_latest = await http.get(
            f"{_HTTP_BASE}/{definition_id}",
            headers=d6_graph._auth(),
        )
        mcp_exact = await mcp.call_tool(
            "workflow_definition_get", {"definition_id": definition_id, "revision": 1}
        )
        http_exact = await http.get(
            f"{_HTTP_BASE}/{definition_id}/revisions/1",
            headers=d6_graph._auth(),
        )
        mcp_missing_revision = await mcp.call_tool(
            "workflow_definition_get", {"definition_id": definition_id, "revision": 99}
        )
        http_missing_revision = await http.get(
            f"{_HTTP_BASE}/{definition_id}/revisions/99",
            headers=d6_graph._auth(),
        )

        d6_graph_revision_one = await http.get(
            f"{_HTTP_BASE}/{definition_id}/graph?revision=1",
            headers=d6_graph._auth(),
        )
        d6_node = d6_graph_revision_one.json()["graph"]["nodes"][0]
        d6_layout_saved = await http.put(
            f"{_HTTP_BASE}/{definition_id}/revisions/1/layout",
            headers=d6_graph._auth(),
            json={
                "expected_layout_revision": 0,
                "layout": {
                    "schema_version": 1,
                    "scopes": {
                        d6_node["parent_scope"]: {
                            d6_node["node_id"]: {"x": 210, "y": -90, "shape": "diamond"}
                        }
                    },
                },
            },
        )

        pure_source_v2 = pure_source.replace("name: d6-i6-pure-root-v1", "name: d6-i6-pure-root-v2")
        pure_contract_v2 = d6_graph._recipe_contract("pure", "root-contract.json")
        update_mutation = {
            "definition_id": definition_id,
            "expected_revision": 1,
            "mutation_request_id": "i6-pure-root-update",
            "source_yaml": pure_source_v2,
            "max_live_codex_jobs": 1,
            "contract": pure_contract_v2,
        }
        mcp_updated = await mcp.call_tool("workflow_definition_update", update_mutation)
        rows_after_mcp_update = d6_graph._definition_row_snapshot(state_root)
        http_replayed_update = await http.put(
            f"{_HTTP_BASE}/{definition_id}",
            headers={
                **d6_graph._auth(),
                "if-match": mcp_created.structured_content["etag"],
            },
            json={
                key: value
                for key, value in update_mutation.items()
                if key != "definition_id" and key != "expected_revision"
            },
        )
        assert d6_graph._definition_row_snapshot(state_root) == rows_after_mcp_update
        mcp_latest_v2 = await mcp.call_tool(
            "workflow_definition_get", {"definition_id": definition_id}
        )
        http_latest_v2 = await http.get(
            f"{_HTTP_BASE}/{definition_id}",
            headers=d6_graph._auth(),
        )
        d6_layout_v2 = await http.get(
            f"{_HTTP_BASE}/{definition_id}/revisions/2/layout",
            headers=d6_graph._auth(),
        )
        d6_graph_v2 = await http.get(
            f"{_HTTP_BASE}/{definition_id}/graph?revision=2",
            headers=d6_graph._auth(),
        )

        legacy_source = _source("i6-after-d6-update", "legacy source after D6")
        legacy_update = {
            "definition_id": definition_id,
            "expected_revision": 2,
            "mutation_request_id": "i6-d6-to-v2-update",
            "source_yaml": legacy_source,
            "max_live_codex_jobs": 1,
            "contract": pure_contract_v2,
        }
        mcp_downgraded_source = await mcp.call_tool("workflow_definition_update", legacy_update)
        rows_after_d6_to_legacy = d6_graph._definition_row_snapshot(state_root)
        http_replayed_downgrade = await http.put(
            f"{_HTTP_BASE}/{definition_id}",
            headers={
                **d6_graph._auth(),
                "if-match": mcp_updated.structured_content["etag"],
            },
            json={
                key: value
                for key, value in legacy_update.items()
                if key != "definition_id" and key != "expected_revision"
            },
        )
        stale_mcp = await mcp.call_tool(
            "workflow_definition_update",
            {
                **legacy_update,
                "expected_revision": 1,
                "mutation_request_id": "i6-stale-update",
                "source_yaml": pure_source_v2,
            },
        )
        stale_http = await http.put(
            f"{_HTTP_BASE}/{definition_id}",
            headers={
                **d6_graph._auth(),
                "if-match": mcp_created.structured_content["etag"],
            },
            json={
                "mutation_request_id": "i6-stale-update",
                "source_yaml": pure_source_v2,
                "max_live_codex_jobs": 1,
                "contract": pure_contract_v2,
            },
        )

    assert mcp_pure_validation.structured_content == http_pure_validation.json()
    assert mcp_agent_validation.structured_content == http_agent_validation.json()
    assert mcp_created.structured_content == http_replayed_create.json()
    assert http_replayed_create.status_code == 201
    assert mcp_list.structured_content == http_list.json()
    assert mcp_list_next.structured_content == http_list_next.json()
    assert mcp_latest.structured_content == http_latest.json()
    assert mcp_exact.structured_content == http_exact.json()
    assert mcp_missing_revision.structured_content == {"error": "workflow_definition_not_found"}
    assert http_missing_revision.status_code == 404
    assert http_missing_revision.json() == {"error": "not_found"}
    assert mcp_updated.structured_content == http_replayed_update.json()
    assert http_replayed_update.status_code == 200
    assert mcp_latest_v2.structured_content == http_latest_v2.json()
    assert d6_graph_revision_one.status_code == d6_layout_saved.status_code == 200
    assert d6_layout_v2.status_code == 200 and d6_layout_v2.json()["layout_revision"] == 1
    d6_v2_node = d6_graph_v2.json()["graph"]["nodes"][0]
    assert d6_layout_v2.json()["layout"]["scopes"][d6_v2_node["parent_scope"]][
        d6_v2_node["node_id"]
    ]
    assert mcp_downgraded_source.structured_content == {"error": "workflow_definition_invalid"}
    assert http_replayed_downgrade.status_code == 400
    assert http_replayed_downgrade.json() == {"error": "invalid"}
    assert stale_mcp.structured_content == {"error": "workflow_definition_precondition_failed"}
    assert stale_http.status_code == 412
    assert stale_http.json() == {"error": "precondition_failed"}
    assert d6_graph._definition_row_snapshot(state_root) == rows_after_d6_to_legacy
    assert not (state_root / "requests.sqlite").exists()


@pytest.mark.asyncio
async def test_d6_definition_mcp_requires_contract_for_validate_create_and_d6_origin_update(
    tmp_path,
) -> None:
    from codex_bridge.workflows.strict_definition_repository import (
        StrictWorkflowDefinitionRepository,
    )
    from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
    from tests import test_workflow_d6_i6_graph_api as d6_graph

    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    ui_app = d6_graph._app(tmp_path, repository, enable_d6=True)
    config = replace(
        _config(tmp_path, ("read", "write")),
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )
    mcp_app = create_app(config, runtime_factory=lambda _: FakeRuntime(repository))
    child = repository.create_d6(
        mutation_request_id="i6-required-child",
        source_yaml=d6_graph._recipe_source("pure", "child.yaml"),
        max_live_codex_jobs=1,
        contract=d6_graph._recipe_contract("pure", "child-contract.json"),
    )
    source = d6_graph._recipe_source("pure", "root.yaml", child_id=child.definition_id)
    contract = d6_graph._recipe_contract("pure", "root-contract.json")
    root = repository.create_d6(
        mutation_request_id="i6-required-root",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    before = d6_graph._definition_row_snapshot(state_root)

    async with (
        httpx.AsyncClient(transport=_http_transport(ui_app), base_url="http://localhost") as http,
        _mcp_client(mcp_app) as mcp,
    ):
        mcp_validate_missing = await mcp.call_tool(
            "workflow_definition_validate", {"source_yaml": source, "max_live_codex_jobs": 1}
        )
        http_validate_missing = await http.post(
            f"{_HTTP_BASE}/validate",
            headers=d6_graph._auth(),
            json={"source_yaml": source, "max_live_codex_jobs": 1},
        )
        mcp_validate_null = await mcp.call_tool(
            "workflow_definition_validate",
            {"source_yaml": source, "max_live_codex_jobs": 1, "contract": None},
        )
        http_validate_null = await http.post(
            f"{_HTTP_BASE}/validate",
            headers=d6_graph._auth(),
            json={"source_yaml": source, "max_live_codex_jobs": 1, "contract": None},
        )
        mcp_create_missing = await mcp.call_tool(
            "workflow_definition_create",
            {
                "mutation_request_id": "i6-missing-contract-create",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
            },
        )
        http_create_missing = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "i6-missing-contract-create",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
            },
        )
        mcp_create_null = await mcp.call_tool(
            "workflow_definition_create",
            {
                "mutation_request_id": "i6-null-contract-create",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
                "contract": None,
            },
        )
        http_create_null = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "i6-null-contract-create",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
                "contract": None,
            },
        )
        update_payload = {
            "definition_id": root.definition_id,
            "expected_revision": 1,
            "mutation_request_id": "i6-missing-contract-update",
            "source_yaml": _source("i6-update-non-d6-source", "legacy update source"),
            "max_live_codex_jobs": 1,
        }
        mcp_update_missing = await mcp.call_tool("workflow_definition_update", update_payload)
        http_update_missing = await http.put(
            f"{_HTTP_BASE}/{root.definition_id}",
            headers={**d6_graph._auth(), "if-match": root.etag},
            json={
                key: value
                for key, value in update_payload.items()
                if key not in {"definition_id", "expected_revision"}
            },
        )
        mcp_update_null = await mcp.call_tool(
            "workflow_definition_update",
            {**update_payload, "mutation_request_id": "i6-null-contract-update", "contract": None},
        )
        http_update_null = await http.put(
            f"{_HTTP_BASE}/{root.definition_id}",
            headers={**d6_graph._auth(), "if-match": root.etag},
            json={
                **{
                    key: value
                    for key, value in update_payload.items()
                    if key not in {"definition_id", "expected_revision"}
                },
                "mutation_request_id": "i6-null-contract-update",
                "contract": None,
            },
        )

    for mcp_result in (
        mcp_validate_missing,
        mcp_validate_null,
        mcp_create_missing,
        mcp_create_null,
        mcp_update_missing,
        mcp_update_null,
    ):
        assert mcp_result.structured_content == {"error": "workflow_contract_required"}
    for response in (
        http_validate_missing,
        http_validate_null,
        http_create_missing,
        http_create_null,
        http_update_missing,
        http_update_null,
    ):
        assert response.status_code == 400
        assert response.json() == {"error": "workflow_contract_required"}
    assert d6_graph._definition_row_snapshot(state_root) == before


@pytest.mark.asyncio
async def test_d6_definition_mcp_gate_and_missing_capability_match_http(tmp_path) -> None:
    from codex_bridge.workflows.strict_definition_repository import (
        StrictWorkflowDefinitionRepository,
    )
    from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
    from tests import test_workflow_d6_i6_graph_api as d6_graph

    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    child = repository.create_d6(
        mutation_request_id="i6-gate-child",
        source_yaml=d6_graph._recipe_source("pure", "child.yaml"),
        max_live_codex_jobs=1,
        contract=d6_graph._recipe_contract("pure", "child-contract.json"),
    )
    source = d6_graph._recipe_source("pure", "root.yaml", child_id=child.definition_id)
    contract = d6_graph._recipe_contract("pure", "root-contract.json")
    saved = repository.create_d6(
        mutation_request_id="i6-gate-definition",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )

    for runtime_enabled, child_enabled in ((True, False), (False, True)):
        config = replace(
            _config(tmp_path, ("read", "write")),
            workflow_strict_runtime_enabled=runtime_enabled,
            workflow_strict_child_workflows_enabled=runtime_enabled and child_enabled,
        )
        if child_enabled and not runtime_enabled:
            object.__setattr__(config, "workflow_strict_child_workflows_enabled", True)
        disabled_http = d6_graph._app(
            tmp_path,
            repository,
            enable_d6=child_enabled,
            enable_runtime=runtime_enabled,
        )
        disabled_mcp = create_app(config, runtime_factory=lambda _: FakeRuntime(repository))
        async with (
            httpx.AsyncClient(
                transport=_http_transport(disabled_http), base_url="http://localhost"
            ) as http,
            _mcp_client(disabled_mcp) as mcp,
        ):
            mcp_validate = await mcp.call_tool(
                "workflow_definition_validate",
                {"source_yaml": source, "max_live_codex_jobs": 1, "contract": contract},
            )
            http_validate = await http.post(
                f"{_HTTP_BASE}/validate",
                headers=d6_graph._auth(),
                json={"source_yaml": source, "max_live_codex_jobs": 1, "contract": contract},
            )
            mcp_get = await mcp.call_tool(
                "workflow_definition_get", {"definition_id": saved.definition_id, "revision": 1}
            )
            http_get = await http.get(
                f"{_HTTP_BASE}/{saved.definition_id}/revisions/1",
                headers=d6_graph._auth(),
            )
        assert mcp_validate.structured_content == {"error": "workflow_definition_invalid"}
        assert http_validate.status_code == 400 and http_validate.json() == {"error": "invalid"}
        assert mcp_get.structured_content == {"error": "workflow_definition_service_unavailable"}
        assert http_get.status_code == 503
        assert http_get.json() == {"error": "repository_unavailable"}

    class NoD6Repository(StrictWorkflowDefinitionRepository):
        supports_d6 = False

    no_d6_repository = NoD6Repository(state_root, store=store)
    capable_http = d6_graph._app(tmp_path, no_d6_repository, enable_d6=True)
    capable_mcp_config = replace(
        _config(tmp_path, ("read", "write")),
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )
    capable_mcp = create_app(
        capable_mcp_config,
        runtime_factory=lambda _: FakeRuntime(no_d6_repository),
    )
    async with (
        httpx.AsyncClient(
            transport=_http_transport(capable_http), base_url="http://localhost"
        ) as http,
        _mcp_client(capable_mcp) as mcp,
    ):
        before = d6_graph._definition_row_snapshot(state_root)
        mcp_validate = await mcp.call_tool(
            "workflow_definition_validate",
            {"source_yaml": source, "max_live_codex_jobs": 1, "contract": contract},
        )
        http_validate = await http.post(
            f"{_HTTP_BASE}/validate",
            headers=d6_graph._auth(),
            json={"source_yaml": source, "max_live_codex_jobs": 1, "contract": contract},
        )
        mcp_create = await mcp.call_tool(
            "workflow_definition_create",
            {
                "mutation_request_id": "i6-no-d6-capability",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
        http_create = await http.post(
            _HTTP_BASE,
            headers=d6_graph._auth(),
            json={
                "mutation_request_id": "i6-no-d6-capability",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
    assert mcp_validate.structured_content == {"error": "workflow_contract_unavailable"}
    assert http_validate.status_code == 503
    assert http_validate.json() == {"error": "workflow_contract_unavailable"}
    assert mcp_create.structured_content == {"error": "workflow_contract_unavailable"}
    assert http_create.status_code == 503
    assert http_create.json() == {"error": "workflow_contract_unavailable"}
    assert d6_graph._definition_row_snapshot(state_root) == before


@pytest.mark.asyncio
async def test_definition_mcp_read_only_database_corruption_is_safe(tmp_path) -> None:
    root = tmp_path / "corrupt"
    root.mkdir()
    database = root / "definitions.sqlite"
    database.write_bytes(b"not sqlite")
    app = create_app(
        _config(tmp_path, ("read",)),
        runtime_factory=lambda _: FakeRuntime(WorkflowDefinitionRepository(root)),
    )
    async with _mcp_client(app) as client:
        result = await client.call_tool("workflow_definitions_list", {})

    assert result.structured_content == {"error": "workflow_definition_service_unavailable"}
    assert database.read_bytes() == b"not sqlite"
