from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import httpx2 as httpx
import pytest
from starlette.applications import Starlette

import codex_bridge.workflows.definition_layouts as layout_module
from codex_bridge.workflows.definition_api import create_workflow_definition_routes
from codex_bridge.workflows.definition_layouts import WorkflowDefinitionLayoutStore
from codex_bridge.workflows.definitions import (
    DefinitionInvalid,
    DefinitionLayoutConflict,
    DefinitionNotFound,
    DefinitionRepositoryUnavailable,
    WorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from tests.test_workflows_api import _workflow_yaml

_TOKEN = "definition-layout-test-token"
_DEFINITION_ID = "00000000-0000-4000-8000-000000000101"
_OTHER_ID = "00000000-0000-4000-8000-000000000102"
_VALID_NODES = {
    "/do": {"/do/0/first", "/do/1/second"},
    "/do/0/first/do": {"/do/0/first/do/0/child"},
}


def _layout(x: int | float = 20, y: int | float = -40) -> dict[str, object]:
    return {
        "schema_version": 1,
        "scopes": {"/do": {"/do/0/first": {"x": x, "y": y}}},
    }


def _routes(repository: WorkflowDefinitionRepository) -> Starlette:
    return Starlette(
        routes=create_workflow_definition_routes(
            repository,
            token=_TOKEN,
            ui_port=18001,
            authorize=lambda request, token: (
                request.headers.get("authorization") == f"Bearer {token}"
            ),
        )
    )


def _auth() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


def _create_definition(repository: WorkflowDefinitionRepository, name: str):
    return repository.create(
        mutation_request_id=f"layout-create-{name}",
        source_yaml=_workflow_yaml().replace("fixed-codex-job", name),
        max_live_codex_jobs=1,
    )


def test_layout_read_does_not_create_database_and_revision_zero_is_empty(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    store = WorkflowDefinitionLayoutStore(state_root)

    latest = store.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)
    explicit_zero = store.get(
        _DEFINITION_ID, 1, layout_revision=0, valid_nodes_by_scope=_VALID_NODES
    )
    history = store.list_history(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)

    assert latest.layout_revision == explicit_zero.layout_revision == 0
    assert latest.created_at is None
    assert latest.layout == {"schema_version": 1, "scopes": {}}
    assert history.items == ()
    assert not state_root.exists()


def test_layout_snapshots_are_immutable_independent_and_survive_reopen(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    store = WorkflowDefinitionLayoutStore(state_root)
    first = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=0,
        layout=_layout(),
        valid_nodes_by_scope=_VALID_NODES,
    )
    second = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=1,
        layout=_layout(80, 100),
        valid_nodes_by_scope=_VALID_NODES,
    )
    other_definition_revision = store.save(
        _DEFINITION_ID,
        2,
        expected_layout_revision=0,
        layout=_layout(200, 220),
        valid_nodes_by_scope=_VALID_NODES,
    )
    other_definition = store.save(
        _OTHER_ID,
        1,
        expected_layout_revision=0,
        layout=_layout(300, 320),
        valid_nodes_by_scope=_VALID_NODES,
    )

    reopened = WorkflowDefinitionLayoutStore(state_root)
    assert (
        reopened.get(_DEFINITION_ID, 1, layout_revision=1, valid_nodes_by_scope=_VALID_NODES)
        == first
    )
    assert reopened.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES) == second
    assert other_definition_revision.layout_revision == other_definition.layout_revision == 1
    assert (
        reopened.get(_DEFINITION_ID, 2, valid_nodes_by_scope=_VALID_NODES)
        == other_definition_revision
    )
    assert reopened.get(_OTHER_ID, 1, valid_nodes_by_scope=_VALID_NODES) == other_definition
    with sqlite3.connect(state_root / "definition_layouts.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute(
            "SELECT definition_id, definition_revision, layout_revision, schema_version "
            "FROM workflow_definition_layout_revisions "
            "ORDER BY definition_id, definition_revision, layout_revision"
        ).fetchall() == [
            (_DEFINITION_ID, 1, 1, 1),
            (_DEFINITION_ID, 1, 2, 1),
            (_DEFINITION_ID, 2, 1, 1),
            (_OTHER_ID, 1, 1, 1),
        ]


def test_layout_cas_allows_one_concurrent_writer_and_noop_still_checks_revision(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    store = WorkflowDefinitionLayoutStore(state_root)
    barrier = Barrier(2)

    def save(x: int) -> str:
        barrier.wait()
        try:
            result = store.save(
                _DEFINITION_ID,
                1,
                expected_layout_revision=0,
                layout=_layout(x, x),
                valid_nodes_by_scope=_VALID_NODES,
            )
            return f"saved:{result.layout_revision}"
        except DefinitionLayoutConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, (20, 40)))

    assert sum(result.startswith("saved:") for result in results) == 1
    assert results.count("conflict") == 1
    current = store.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)
    same = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=current.layout_revision,
        layout=current.layout,
        valid_nodes_by_scope=_VALID_NODES,
    )
    assert same == current
    with pytest.raises(DefinitionLayoutConflict):
        store.save(
            _DEFINITION_ID,
            1,
            expected_layout_revision=0,
            layout=current.layout,
            valid_nodes_by_scope=_VALID_NODES,
        )
    assert len(store.list_history(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES).items) == 1


@pytest.mark.parametrize(
    "invalid_layout",
    [
        {"schema_version": 1, "scopes": {"/not-a-scope": {}}},
        {"schema_version": 1, "scopes": {"/do": {"/not-a-node": {"x": 1, "y": 2}}}},
        {"schema_version": 1, "scopes": {"/do": {"@scope:/do:entry": {"x": 1, "y": 2}}}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": 1, "y": 2, "extra": 1}}}},
        {
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/first": {"x": 1, "y": 2, "shape": "triangle"}}},
        },
        {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": True, "y": 2}}}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": float("nan"), "y": 2}}}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": float("inf"), "y": 2}}}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": 10_000_001, "y": 2}}}},
        {
            "schema_version": 1,
            "scopes": {
                "/do": {"/do/0/first": {"x": 1, "y": 2, "shape": "rectangle", "id": "extra"}}
            },
        },
        {"schema_version": True, "scopes": {}},
        {"schema_version": 1, "scopes": {}, "extra": True},
    ],
)
def test_layout_rejects_invalid_pointers_fields_shapes_and_coordinates(
    tmp_path: Path, invalid_layout: object
) -> None:
    store = WorkflowDefinitionLayoutStore(tmp_path / "workflow-state")

    with pytest.raises(DefinitionInvalid):
        store.save(
            _DEFINITION_ID,
            1,
            expected_layout_revision=0,
            layout=invalid_layout,
            valid_nodes_by_scope=_VALID_NODES,
        )
    assert not (tmp_path / "workflow-state" / "definition_layouts.sqlite").exists()


def test_layout_history_pages_and_missing_explicit_revisions_are_stable(tmp_path: Path) -> None:
    store = WorkflowDefinitionLayoutStore(tmp_path / "workflow-state")
    for expected in range(0, 3):
        store.save(
            _DEFINITION_ID,
            1,
            expected_layout_revision=expected,
            layout=_layout(20 + expected * 20, -expected * 20),
            valid_nodes_by_scope=_VALID_NODES,
        )

    first = store.list_history(_DEFINITION_ID, 1, limit=2, valid_nodes_by_scope=_VALID_NODES)
    second = store.list_history(
        _DEFINITION_ID,
        1,
        limit=2,
        cursor=first.next_cursor,
        valid_nodes_by_scope=_VALID_NODES,
    )
    assert [item.layout_revision for item in first.items] == [3, 2]
    assert first.next_cursor == 2
    assert [item.layout_revision for item in second.items] == [1]
    assert second.next_cursor is None
    with pytest.raises(DefinitionNotFound):
        store.get(_DEFINITION_ID, 1, layout_revision=4, valid_nodes_by_scope=_VALID_NODES)


def test_layout_put_replaces_the_complete_scope_snapshot(tmp_path: Path) -> None:
    store = WorkflowDefinitionLayoutStore(tmp_path / "workflow-state")
    store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=0,
        layout=_layout(),
        valid_nodes_by_scope=_VALID_NODES,
    )
    replacement = {
        "schema_version": 1,
        "scopes": {"/do/0/first/do": {"/do/0/first/do/0/child": {"x": -100, "y": 200}}},
    }

    saved = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=1,
        layout=replacement,
        valid_nodes_by_scope=_VALID_NODES,
    )

    assert saved.layout == replacement | {
        "scopes": {"/do/0/first/do": {"/do/0/first/do/0/child": {"x": -100.0, "y": 200.0}}}
    }
    assert "/do" not in saved.layout["scopes"]
    assert (
        store.get(_DEFINITION_ID, 1, layout_revision=1, valid_nodes_by_scope=_VALID_NODES).layout
        == _layout()
    )


def test_unknown_layout_database_schema_fails_closed_and_rolls_back(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    state_root.mkdir()
    database = state_root / "definition_layouts.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unexpected (id INTEGER PRIMARY KEY)")
        connection.execute("PRAGMA user_version=2")
    store = WorkflowDefinitionLayoutStore(state_root)

    with pytest.raises(DefinitionRepositoryUnavailable):
        store.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)
    with pytest.raises(DefinitionRepositoryUnavailable):
        store.save(
            _DEFINITION_ID,
            1,
            expected_layout_revision=0,
            layout=_layout(),
            valid_nodes_by_scope=_VALID_NODES,
        )
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall() == [("unexpected",)]


def test_layout_database_rejects_unknown_ddl_even_with_user_version_one(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    state_root.mkdir()
    database = state_root / "definition_layouts.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE workflow_definition_layout_revisions ("
            "definition_id TEXT, definition_revision INTEGER, layout_revision INTEGER, "
            "created_at TEXT, schema_version INTEGER, payload_json TEXT)"
        )
        connection.execute("PRAGMA user_version=1")

    with pytest.raises(DefinitionRepositoryUnavailable):
        WorkflowDefinitionLayoutStore(state_root).get(
            _DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES
        )


def test_layout_state_and_database_paths_reject_symlink_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "workflow-state"
    root_store = WorkflowDefinitionLayoutStore(state_root)
    monkeypatch.setattr(
        layout_module,
        "_is_symlink_or_junction",
        lambda path: Path(path) == state_root,
    )
    with pytest.raises(DefinitionRepositoryUnavailable):
        root_store.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)
    with pytest.raises(DefinitionRepositoryUnavailable):
        root_store.save(
            _DEFINITION_ID,
            1,
            expected_layout_revision=0,
            layout=_layout(),
            valid_nodes_by_scope=_VALID_NODES,
        )

    state_root.mkdir()
    database = state_root / "definition_layouts.sqlite"
    database.write_bytes(b"not an actual sqlite file")
    monkeypatch.setattr(
        layout_module,
        "_is_symlink_or_junction",
        lambda path: Path(path) == database,
    )
    with pytest.raises(DefinitionRepositoryUnavailable):
        root_store.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)


@pytest.mark.asyncio
async def test_layout_http_is_authenticated_revision_pinned_and_separate_from_definition_etag(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    saved = _create_definition(repository, "layout-http")
    source_db = state_root / "definitions.sqlite"
    definition_db_before = source_db.read_bytes()
    app = _routes(repository)
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions/1"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        unauthorized = await client.get(base + "/layout")
        empty = await client.get(base + "/layout", headers=_auth())
        assert not (state_root / "definition_layouts.sqlite").exists()
        absent_definition_revision = await client.get(
            f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions/2/layout",
            headers=_auth(),
        )
        graph = await client.get(
            f"/ui-api/control/workflow-definitions/{saved.definition_id}/graph?revision=1",
            headers=_auth(),
        )
        node = graph.json()["graph"]["nodes"][0]
        scope = node["parent_scope"]
        pointer = node["node_id"]
        replacement = {
            "schema_version": 1,
            "scopes": {scope: {pointer: {"x": -25, "y": 30, "shape": "diamond"}}},
        }
        created = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": replacement},
        )
        latest = await client.get(base + "/layout", headers=_auth())
        explicit = await client.get(base + "/layouts/1", headers=_auth())
        initial = await client.get(base + "/layouts/0", headers=_auth())
        history = await client.get(base + "/layouts?limit=1", headers=_auth())
        stale = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": {"schema_version": 1, "scopes": {}}},
        )
        invalid = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"layout": replacement},
        )
        too_many = await client.get(base + "/layouts?limit=101", headers=_auth())

    assert unauthorized.status_code in {401, 403}
    assert empty.status_code == 200
    assert empty.json()["layout_revision"] == 0
    assert empty.headers.get("etag") is None
    assert absent_definition_revision.status_code == 404
    assert created.status_code == 200
    assert created.json()["layout_revision"] == 1
    assert latest.json()["layout_revision"] == 1
    assert created.json()["layout"]["scopes"][scope][pointer] == {
        "x": -25.0,
        "y": 30.0,
        "shape": "diamond",
    }
    assert explicit.json()["layout_revision"] == 1
    assert initial.json()["layout_revision"] == 0
    assert history.json()["layouts"][0]["layout_revision"] == 1
    assert stale.status_code == 409 and stale.json() == {"error": "layout_conflict"}
    assert invalid.status_code == 400
    assert too_many.status_code == 400
    current = repository.get(saved.definition_id, 1)
    assert current.etag == saved.etag
    assert current.source_sha256 == saved.source_sha256
    assert current.canonical_sha256 == saved.canonical_sha256
    assert source_db.read_bytes() == definition_db_before
    assert (state_root / "definition_layouts.sqlite").is_file()


@pytest.mark.asyncio
async def test_layout_routes_work_with_strict_v2_definition_repository(tmp_path: Path) -> None:
    state_root = tmp_path / "strict-state"
    repository = StrictWorkflowDefinitionRepository(state_root)
    repository._strict_store.initialize_new_database()
    saved = _create_definition(repository, "layout-v2")
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions/1"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        empty = await client.get(base + "/layout", headers=_auth())
        graph = await client.get(
            f"/ui-api/control/workflow-definitions/{saved.definition_id}/graph?revision=1",
            headers=_auth(),
        )
        node = graph.json()["graph"]["nodes"][0]
        result = await client.put(
            base + "/layout",
            headers=_auth(),
            json={
                "expected_layout_revision": 0,
                "layout": {
                    "schema_version": 1,
                    "scopes": {node["parent_scope"]: {node["node_id"]: {"x": 120, "y": -60}}},
                },
            },
        )

    assert empty.status_code == 200 and empty.json()["layout_revision"] == 0
    assert result.status_code == 200 and result.json()["layout_revision"] == 1


@pytest.mark.asyncio
async def test_layout_http_maps_unknown_store_schema_to_503(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    saved = _create_definition(repository, "layout-unavailable")
    database = state_root / "definition_layouts.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unexpected (id INTEGER PRIMARY KEY)")
        connection.execute("PRAGMA user_version=7")
    path = f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions/1/layout"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        response = await client.get(path, headers=_auth())

    assert response.status_code == 503
    assert response.json() == {"error": "repository_unavailable"}
