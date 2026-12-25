from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.definition_contract import compiled_contract_for_revision
from codex_bridge.workflows.graph import project_workflow_graph
from codex_bridge.workflows.interpreter import OwsError
from codex_bridge.workflows.layout_types import workflow_edge_selection_identities
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore

_TOKEN = "d6-i6-graph-test-token"
_BASE = "/ui-api/control/workflow-definitions"
_RECIPE = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d6-i6-acceptance-recipe"
)


class _ReadyBridge:
    app_server_ready = True
    app_server_os_pid = 12345


def _app(
    tmp_path: Path,
    repository: StrictWorkflowDefinitionRepository,
    *,
    enable_d6: bool,
    enable_runtime: bool = True,
):
    config = replace(
        BridgeConfig.from_sources(
            explicit_allowed_roots=(str(tmp_path),),
            environ={},
            config_data={},
        ),
        ui_port=18001,
        control_token=_TOKEN,
        workflow_strict_runtime_enabled=enable_runtime,
        workflow_strict_child_workflows_enabled=enable_d6 and enable_runtime,
    )
    if enable_d6 and not enable_runtime:
        # BridgeConfig rejects this pair; exercise the HTTP route's conjunction directly.
        object.__setattr__(config, "workflow_strict_child_workflows_enabled", True)
    return create_ui_app(
        _ReadyBridge(),
        ActivityStore(),
        config,
        workflow_definitions=repository,
    )


def _recipe_source(variant: str, filename: str, *, child_id: str | None = None) -> str:
    source = (_RECIPE / variant / filename).read_text(encoding="utf-8")
    if child_id is not None:
        source = source.replace("__CHILD_DEFINITION_ID__", child_id)
    return source


def _recipe_contract(variant: str, filename: str) -> dict[str, Any]:
    return json.loads((_RECIPE / variant / filename).read_text(encoding="utf-8"))


def _auth() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


def _definition_row_counts(state_root: Path) -> tuple[int, ...]:
    database = state_root / "definitions.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        return tuple(
            int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            for table in (
                "workflow_definitions",
                "workflow_definition_revisions",
                "workflow_definition_contracts",
                "workflow_definition_mutations",
            )
        )


def _definition_row_snapshot(state_root: Path) -> tuple[tuple[tuple[object, ...], ...], ...]:
    database = state_root / "definitions.sqlite"
    queries = (
        "SELECT * FROM workflow_definitions ORDER BY definition_id",
        "SELECT * FROM workflow_definition_revisions ORDER BY definition_id, revision",
        "SELECT * FROM workflow_definition_contracts ORDER BY definition_id, revision",
        "SELECT * FROM workflow_definition_mutations ORDER BY mutation_request_id",
    )
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        return tuple(
            tuple(tuple(row) for row in connection.execute(query).fetchall()) for query in queries
        )


@pytest.mark.asyncio
async def test_authenticated_d6_graph_routes_project_saved_i6_recipes(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    app = _app(tmp_path, repository, enable_d6=True)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 2345))

    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        pure_child = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "d6-i6-graph-pure-child",
                "source_yaml": _recipe_source("pure", "child.yaml"),
                "max_live_codex_jobs": 1,
                "contract": _recipe_contract("pure", "child-contract.json"),
            },
        )
        assert pure_child.status_code == 201, pure_child.text
        pure_root = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "d6-i6-graph-pure-root",
                "source_yaml": _recipe_source(
                    "pure", "root.yaml", child_id=pure_child.json()["definition_id"]
                ),
                "max_live_codex_jobs": 1,
                "contract": _recipe_contract("pure", "root-contract.json"),
            },
        )
        assert pure_root.status_code == 201, pure_root.text

        agent_child = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "d6-i6-graph-agent-child",
                "source_yaml": _recipe_source("agent", "repair-child.yaml"),
                "max_live_codex_jobs": 1,
                "contract": _recipe_contract("agent", "repair-child-contract.json"),
            },
        )
        assert agent_child.status_code == 201, agent_child.text
        agent_root = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "d6-i6-graph-agent-root",
                "source_yaml": _recipe_source(
                    "agent", "root.yaml", child_id=agent_child.json()["definition_id"]
                ),
                "max_live_codex_jobs": 1,
                "contract": _recipe_contract("agent", "root-contract.json"),
            },
        )
        assert agent_root.status_code == 201, agent_root.text
        counts_before_projection = _definition_row_counts(state_root)

        pure_id = pure_root.json()["definition_id"]
        saved_pure = repository.get_d6(pure_id, 1)
        with pytest.raises(OwsError):
            project_workflow_graph(
                saved_pure.definition,
                strict_contract=compiled_contract_for_revision(saved_pure),
            )
        pure_exact = await client.get(f"{_BASE}/{pure_id}/graph?revision=1", headers=_auth())
        pure_latest = await client.get(f"{_BASE}/{pure_id}/graph", headers=_auth())
        agent_id = agent_root.json()["definition_id"]
        agent_exact = await client.get(f"{_BASE}/{agent_id}/graph?revision=1", headers=_auth())
        unauthorized = await client.get(f"{_BASE}/{pure_id}/graph?revision=1")

    assert pure_exact.status_code == pure_latest.status_code == agent_exact.status_code == 200
    assert unauthorized.status_code == 403
    for response in (pure_exact, pure_latest, agent_exact):
        payload = response.json()
        assert payload["revision"] == 1
        assert response.headers["etag"] == payload["etag"]
        graph = payload["graph"]
        assert graph["schema_version"] == 1
        assert graph["static_task_count"] == len(graph["nodes"])
        json.dumps(graph, ensure_ascii=False, allow_nan=False)

    pure_payload = pure_exact.json()
    pure_graph = pure_payload["graph"]
    call = next(
        node
        for node in pure_graph["nodes"]
        if node["operation"] == "call" and node["attributes"].get("call") == "codexbridge-workflow"
    )
    assert pure_payload["definition_id"] == pure_id
    assert call["node_id"] == "/do/2/repair-loop/do/1/repair-child"
    assert call["attributes"]["with"] == {
        "definition_id": pure_child.json()["definition_id"],
        "revision": 1,
        "input": {
            "item": (
                '${ if $cbvars.scopes["/do/2/repair-loop"]["attempt"] == 1 '
                "then .items[0] else .items[1] end }"
            ),
            "attempt": '${ $cbvars.scopes["/do/2/repair-loop"]["attempt"] }',
        },
    }
    assert any(scope["scope_pointer"] == "/do/2/repair-loop/do" for scope in pure_graph["scopes"])
    loop_node = next(node for node in pure_graph["nodes"] if node["task_name"] == "repair-loop")
    assert loop_node["operation"] == "do"
    assert loop_node["attributes"]["metadata"]["codexbridge-loop"]["mode"] == "while"
    assert any(
        edge["source"] == loop_node["node_id"] and edge["kind"] == "scope_entry"
        for edge in pure_graph["edges"]
    )

    agent_calls = [
        node
        for node in agent_exact.json()["graph"]["nodes"]
        if node["operation"] == "call" and node["attributes"].get("call") == "codexbridge-workflow"
    ]
    assert len(agent_calls) == 1
    assert agent_calls[0]["node_id"] == "/do/3/repair-loop/do/2/repair-child"
    assert (
        agent_calls[0]["attributes"]["with"]["definition_id"] == agent_child.json()["definition_id"]
    )
    assert agent_calls[0]["attributes"]["with"]["revision"] == 1
    assert not (state_root / "requests.sqlite").exists()
    assert not [path for path in state_root.iterdir() if path.name.startswith("run-")]
    assert _definition_row_counts(state_root) == counts_before_projection

    disabled_app = _app(tmp_path, repository, enable_d6=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=disabled_app, client=("127.0.0.1", 2345)),
        base_url="http://localhost",
    ) as disabled_client:
        disabled = await disabled_client.get(f"{_BASE}/{pure_id}/graph?revision=1", headers=_auth())
    assert disabled.status_code == 503

    runtime_disabled_app = _app(tmp_path, repository, enable_d6=True, enable_runtime=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runtime_disabled_app, client=("127.0.0.1", 2345)),
        base_url="http://localhost",
    ) as runtime_disabled_client:
        runtime_disabled = await runtime_disabled_client.get(
            f"{_BASE}/{pure_id}/graph?revision=1", headers=_auth()
        )
    assert runtime_disabled.status_code == 503


@pytest.mark.asyncio
async def test_d6_layout_routes_use_pinned_definition_revision_and_separate_store(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "d6-layout-state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    child = repository.create_d6(
        mutation_request_id="d6-layout-child",
        source_yaml=_recipe_source("pure", "child.yaml"),
        max_live_codex_jobs=1,
        contract=_recipe_contract("pure", "child-contract.json"),
    )
    root = repository.create_d6(
        mutation_request_id="d6-layout-root",
        source_yaml=_recipe_source("pure", "root.yaml", child_id=child.definition_id),
        max_live_codex_jobs=1,
        contract=_recipe_contract("pure", "root-contract.json"),
    )
    definition_snapshot = _definition_row_snapshot(state_root)
    app = _app(tmp_path, repository, enable_d6=True)
    base = f"{_BASE}/{root.definition_id}/revisions/1"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 2345)),
        base_url="http://localhost",
    ) as client:
        graph = await client.get(f"{_BASE}/{root.definition_id}/graph?revision=1", headers=_auth())
        raw_graph = graph.json()["graph"]
        node_ids = {node["node_id"] for node in raw_graph["nodes"]}
        edge_values = tuple(
            (
                edge["source"],
                edge["target"],
                edge["kind"],
                edge.get("label") or "",
            )
            for edge in raw_graph["edges"]
        )
        edge = next(
            item
            for item in workflow_edge_selection_identities(edge_values)
            if item.source in node_ids
        )
        node = next(item for item in raw_graph["nodes"] if item["node_id"] == edge.source)
        port_id = "33333333-3333-4333-8333-333333333333"
        layout = {
            "schema_version": 2,
            "scopes": {node["parent_scope"]: {node["node_id"]: {"x": 40, "y": -80}}},
            "custom_ports_by_scope": {
                node["parent_scope"]: {node["node_id"]: {port_id: {"u": 0.25, "v": 0.75}}}
            },
            "edge_endpoint_overrides_by_scope": {
                node["parent_scope"]: {
                    edge.canonical_key: {"source": f"custom:{port_id}", "target": "standard:east"}
                }
            },
        }
        saved = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": layout},
        )
        exact = await client.get(base + "/layouts/1", headers=_auth())
        empty = await client.get(base + "/layouts/0", headers=_auth())
        missing_definition_revision = await client.get(
            f"{_BASE}/{root.definition_id}/revisions/2/layout", headers=_auth()
        )

    assert saved.status_code == 200, saved.text
    assert saved.json()["layout_revision"] == 1 and saved.json()["schema_version"] == 2
    assert exact.status_code == 200 and exact.json()["definition_revision"] == 1
    assert exact.json()["layout"] == layout
    assert empty.status_code == 200 and empty.json()["layout_revision"] == 0
    assert missing_definition_revision.status_code == 404
    assert _definition_row_snapshot(state_root) == definition_snapshot
    assert (state_root / "definition_layouts.sqlite").is_file()
