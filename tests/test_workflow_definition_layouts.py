from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import httpx2 as httpx
import pytest
from starlette.applications import Starlette

import codex_bridge.workflows.definition_api as definition_api
import codex_bridge.workflows.definition_layouts as layout_module
from codex_bridge.workflows.definition_api import create_workflow_definition_routes
from codex_bridge.workflows.definition_layouts import (
    DefinitionLayoutRevision,
    WorkflowDefinitionLayoutStore,
)
from codex_bridge.workflows.definitions import (
    DefinitionInvalid,
    DefinitionLayoutConflict,
    DefinitionNotFound,
    DefinitionRepositoryUnavailable,
    DefinitionRevision,
    WorkflowDefinitionRepository,
)
from codex_bridge.workflows.execution_layout_pins import WorkflowExecutionLayoutPinStore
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


def _two_task_source(order: tuple[str, str], *, prompt_revision: str) -> str:
    task_blocks: list[str] = []
    for name in order:
        task_blocks.extend(
            [f"  - {name}:", "      metadata:", f'        display_name: "{name} {prompt_revision}"']
        )
        if name == "alpha":
            task_blocks.extend(
                [
                    "      set:",
                    f"        ready: {str(prompt_revision == 'before').lower()}",
                ]
            )
        else:
            task_blocks.extend(
                [
                    "      call: codex-job",
                    "      with:",
                    f'        prompt: "{name} {prompt_revision}"',
                ]
            )
    header = (
        "document:\n"
        '  dsl: "1.0.3"\n'
        "  namespace: codexbridge\n"
        "  name: layout-carry-forward\n"
        '  version: "1.0.0"\n'
        "evaluate:\n"
        "  language: jq\n"
        "  mode: strict\n"
        "do:\n"
    )
    return header + "\n".join(task_blocks) + "\n"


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
        displayed_scope = next(
            item for item in graph.json()["graph"]["scopes"] if item["scope_pointer"] == scope
        )
        replacement = {
            "schema_version": 1,
            "scopes": {
                scope: {
                    pointer: {"x": -25, "y": 30, "shape": "diamond"},
                    displayed_scope["entry_node"]: {"x": -100, "y": -60},
                    displayed_scope["exit_node"]: {"x": 160, "y": 220},
                }
            },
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
        arbitrary_endpoint = await client.put(
            base + "/layout",
            headers=_auth(),
            json={
                "expected_layout_revision": 1,
                "layout": {
                    "schema_version": 1,
                    "scopes": {scope: {"@scope:/do/not-a-real-scope:entry": {"x": 0, "y": 0}}},
                },
            },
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
    assert created.json()["layout"]["scopes"][scope][displayed_scope["entry_node"]] == {
        "x": -100.0,
        "y": -60.0,
    }
    assert explicit.json()["layout_revision"] == 1
    assert initial.json()["layout_revision"] == 0
    assert history.json()["layouts"][0]["layout_revision"] == 1
    assert stale.status_code == 409 and stale.json() == {"error": "layout_conflict"}
    assert invalid.status_code == 400
    assert arbitrary_endpoint.status_code == 400
    assert too_many.status_code == 400
    current = repository.get(saved.definition_id, 1)
    assert current.etag == saved.etag
    assert current.source_sha256 == saved.source_sha256
    assert current.canonical_sha256 == saved.canonical_sha256
    assert source_db.read_bytes() == definition_db_before
    assert (state_root / "definition_layouts.sqlite").is_file()


@pytest.mark.asyncio
async def test_external_layout_put_rejects_historical_revision_including_noop(
    tmp_path: Path,
) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    saved = _create_definition(repository, "historical-layout-write")
    updated = repository.update(
        definition_id=saved.definition_id,
        expected_revision=1,
        mutation_request_id="historical-layout-write-r2",
        source_yaml=saved.source_yaml.replace(
            "name: historical-layout-write", "name: historical-layout-next"
        ),
        max_live_codex_jobs=1,
    )
    assert updated.revision == 2
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions"
    empty_layout = {"schema_version": 1, "scopes": {}}
    current_layout = {
        "schema_version": 1,
        "scopes": {"/do": {"/do/0/calculate": {"x": 20, "y": -40}}},
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        historical_layout = await client.get(base + "/1/layout", headers=_auth())
        stale_noop = await client.put(
            base + "/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": empty_layout},
        )
        stale_write = await client.put(
            base + "/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": current_layout},
        )
        latest_write = await client.put(
            base + "/2/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": current_layout},
        )

    assert historical_layout.status_code == 200
    assert historical_layout.json()["layout_revision"] == 0
    assert stale_noop.status_code == 409
    assert stale_noop.json() == {"error": "definition_revision_not_latest"}
    assert stale_write.status_code == 409
    assert stale_write.json() == {"error": "definition_revision_not_latest"}
    assert latest_write.status_code == 200 and latest_write.json()["layout_revision"] == 1


@pytest.mark.asyncio
async def test_layout_put_serializes_with_definition_revision_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    saved = _create_definition(repository, "layout-publication-race")
    original_save = WorkflowDefinitionLayoutStore.save
    layout_save_entered = Event()
    release_layout_save = Event()
    update_started = Event()
    update_completed = Event()

    def blocked_layout_save(
        store: WorkflowDefinitionLayoutStore,
        definition_id: str,
        definition_revision: int,
        *,
        expected_layout_revision: int,
        layout: object,
        valid_nodes_by_scope: Mapping[str, Collection[str]],
    ) -> DefinitionLayoutRevision:
        layout_save_entered.set()
        assert release_layout_save.wait(timeout=5)
        return original_save(
            store,
            definition_id,
            definition_revision,
            expected_layout_revision=expected_layout_revision,
            layout=layout,
            valid_nodes_by_scope=valid_nodes_by_scope,
        )

    monkeypatch.setattr(WorkflowDefinitionLayoutStore, "save", blocked_layout_save)

    def publish_revision() -> DefinitionRevision:
        update_started.set()
        try:
            return repository.update(
                definition_id=saved.definition_id,
                expected_revision=1,
                mutation_request_id="layout-publication-race-r2",
                source_yaml=saved.source_yaml.replace(
                    "name: layout-publication-race", "name: layout-publication-next"
                ),
                max_live_codex_jobs=1,
            )
        finally:
            update_completed.set()

    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions/1/layout"
    current_layout = {
        "schema_version": 1,
        "scopes": {"/do": {"/do/0/calculate": {"x": 20, "y": -40}}},
    }
    with ThreadPoolExecutor(max_workers=1) as executor:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
        ) as client:
            put_task = asyncio.create_task(
                client.put(
                    base,
                    headers=_auth(),
                    json={"expected_layout_revision": 0, "layout": current_layout},
                )
            )
            assert await asyncio.to_thread(layout_save_entered.wait, 2)
            update_future = executor.submit(publish_revision)
            assert await asyncio.to_thread(update_started.wait, 2)
            assert not await asyncio.to_thread(update_completed.wait, 0.1)
            release_layout_save.set()
            put_response = await put_task
            updated = await asyncio.to_thread(update_future.result, 2)

    assert put_response.status_code == 200
    assert updated.revision == 2
    old_layout = WorkflowDefinitionLayoutStore(tmp_path / "workflow-state").get(
        saved.definition_id,
        1,
        valid_nodes_by_scope={"/do": {"/do/0/calculate"}},
        layout_revision=1,
    )
    assert old_layout.layout_revision == 1


@pytest.mark.asyncio
async def test_definition_revision_update_carries_layout_by_semantics_through_http_api(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    source_one = _two_task_source(("alpha", "beta"), prompt_revision="before")
    source_two = _two_task_source(("beta", "alpha"), prompt_revision="after")
    saved = repository.create(
        mutation_request_id="carry-forward-create",
        source_yaml=source_one,
        max_live_codex_jobs=1,
    )
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        source_graph_response = await client.get(base + "/graph?revision=1", headers=_auth())
        initial_layout = await client.get(base + "/revisions/1/layout", headers=_auth())
        source_graph = source_graph_response.json()["graph"]
        source_nodes = {node["task_name"]: node for node in source_graph["nodes"]}
        source_root_scope = source_graph["scopes"][0]
        source_layout = {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    source_nodes["alpha"]["node_id"]: {
                        "x": 15,
                        "y": 25,
                        "shape": "diamond",
                    },
                    source_nodes["beta"]["node_id"]: {"x": 45, "y": 55},
                    source_root_scope["entry_node"]: {"x": -100, "y": 20},
                    source_root_scope["exit_node"]: {"x": 200, "y": 20},
                }
            },
        }
        source_layout_saved = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": source_layout},
        )
        pinned = WorkflowExecutionLayoutPinStore(state_root).pin_latest(
            execution_id="run-before-definition-update",
            workflow_id="workflow-before-definition-update",
            definition_id=saved.definition_id,
            definition_revision=1,
        )
        updated = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json={
                "mutation_request_id": "carry-forward-reorder",
                "source_yaml": source_two,
                "max_live_codex_jobs": 1,
            },
        )
        target_layout_response = await client.get(base + "/revisions/2/layout", headers=_auth())
        updated_graph_response = await client.get(base + "/graph?revision=2", headers=_auth())
        old_layout_response = await client.get(base + "/revisions/1/layout", headers=_auth())

    assert source_graph_response.status_code == source_layout_saved.status_code == 200
    assert initial_layout.status_code == 200 and initial_layout.json()["layout_revision"] == 0
    assert pinned.state == "pinned" and pinned.layout_revision == 1
    assert updated.status_code == 200 and updated.json()["revision"] == 2
    assert target_layout_response.status_code == 200
    assert target_layout_response.json()["layout_revision"] == 1
    target_graph = updated_graph_response.json()["graph"]
    target_nodes = {node["task_name"]: node for node in target_graph["nodes"]}
    carried = target_layout_response.json()["layout"]["scopes"]["/do"]
    assert target_nodes["alpha"]["node_id"] != source_nodes["alpha"]["node_id"]
    assert carried[target_nodes["alpha"]["node_id"]] == {
        "x": 15.0,
        "y": 25.0,
        "shape": "diamond",
    }
    assert carried[target_nodes["beta"]["node_id"]] == {"x": 45.0, "y": 55.0}
    assert carried[target_graph["scopes"][0]["entry_node"]] == {"x": -100.0, "y": 20.0}
    assert carried[target_graph["scopes"][0]["exit_node"]] == {"x": 200.0, "y": 20.0}
    assert old_layout_response.json()["layout_revision"] == 1
    assert old_layout_response.json()["layout"] == source_layout_saved.json()["layout"]
    assert (
        WorkflowExecutionLayoutPinStore(state_root).get(
            execution_id="run-before-definition-update",
            workflow_id="workflow-before-definition-update",
            definition_id=saved.definition_id,
            definition_revision=1,
        )
        == pinned
    )
    assert repository.get(saved.definition_id, 1).etag == saved.etag


@pytest.mark.asyncio
async def test_noop_and_failed_definition_updates_do_not_create_carry_forward_layouts(
    tmp_path: Path,
) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    source = _two_task_source(("alpha", "beta"), prompt_revision="before")
    saved = repository.create(
        mutation_request_id="carry-forward-guard-create",
        source_yaml=source,
        max_live_codex_jobs=1,
    )
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        graph_response = await client.get(base + "/graph?revision=1", headers=_auth())
        graph = graph_response.json()["graph"]
        node = graph["nodes"][0]
        layout_saved = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={
                "expected_layout_revision": 0,
                "layout": {
                    "schema_version": 1,
                    "scopes": {"/do": {node["node_id"]: {"x": 80, "y": 90}}},
                },
            },
        )
        no_op = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json={
                "mutation_request_id": "carry-forward-no-op",
                "source_yaml": source,
                "max_live_codex_jobs": 1,
            },
        )
        failed = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json={
                "mutation_request_id": "carry-forward-stale-update",
                "source_yaml": "not valid: [",
                "max_live_codex_jobs": 1,
            },
        )
        absent_target = await client.get(base + "/revisions/2/layout", headers=_auth())

    assert graph_response.status_code == layout_saved.status_code == no_op.status_code == 200
    assert no_op.json()["revision"] == 1
    assert failed.status_code == 400
    assert absent_target.status_code == 404
    assert repository.get(saved.definition_id, 1).etag == saved.etag


@pytest.mark.asyncio
async def test_carry_forward_target_uses_layout_revision_zero_cas_without_overwrite(
    tmp_path: Path,
) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    source_one = _two_task_source(("alpha", "beta"), prompt_revision="before")
    source_two = _two_task_source(("beta", "alpha"), prompt_revision="after")
    saved = repository.create(
        mutation_request_id="carry-forward-cas-create",
        source_yaml=source_one,
        max_live_codex_jobs=1,
    )
    store = WorkflowDefinitionLayoutStore(tmp_path / "workflow-state")
    store.save(
        saved.definition_id,
        1,
        expected_layout_revision=0,
        layout={
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/alpha": {"x": 10, "y": 20}}},
        },
        valid_nodes_by_scope={"/do": {"/do/0/alpha", "/do/1/beta"}},
    )
    target_layout = {
        "schema_version": 1,
        "scopes": {"/do": {"/do/0/beta": {"x": 900, "y": 800}}},
    }
    store.save(
        saved.definition_id,
        2,
        expected_layout_revision=0,
        layout=target_layout,
        valid_nodes_by_scope={"/do": {"/do/0/beta", "/do/1/alpha"}},
    )
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        updated = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json={
                "mutation_request_id": "carry-forward-target-cas",
                "source_yaml": source_two,
                "max_live_codex_jobs": 1,
            },
        )
        target = await client.get(base + "/revisions/2/layout", headers=_auth())

    assert updated.status_code == 200 and updated.json()["revision"] == 2
    assert target.status_code == 200
    assert target.json()["layout_revision"] == 1
    assert target.json()["layout"] == target_layout


@pytest.mark.asyncio
async def test_layout_carry_forward_failure_does_not_block_or_retry_definition_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    source_one = _two_task_source(("alpha", "beta"), prompt_revision="before")
    source_two = _two_task_source(("beta", "alpha"), prompt_revision="after")
    saved = repository.create(
        mutation_request_id="carry-forward-failure-create",
        source_yaml=source_one,
        max_live_codex_jobs=1,
    )
    store = WorkflowDefinitionLayoutStore(state_root)
    store.save(
        saved.definition_id,
        1,
        expected_layout_revision=0,
        layout={
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/alpha": {"x": 10, "y": 20}}},
        },
        valid_nodes_by_scope={"/do": {"/do/0/alpha", "/do/1/beta"}},
    )
    original_save = WorkflowDefinitionLayoutStore.save
    attempted_revisions: list[int] = []

    def fail_target_save(
        self: WorkflowDefinitionLayoutStore,
        definition_id: str,
        definition_revision: int,
        **kwargs: object,
    ):
        if definition_revision == 2:
            attempted_revisions.append(definition_revision)
            raise DefinitionRepositoryUnavailable("test-only layout write failure")
        return original_save(self, definition_id, definition_revision, **kwargs)

    monkeypatch.setattr(WorkflowDefinitionLayoutStore, "save", fail_target_save)
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"
    update_payload = {
        "mutation_request_id": "carry-forward-failure-update",
        "source_yaml": source_two,
        "max_live_codex_jobs": 1,
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        updated = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json=update_payload,
        )
        replay = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json=update_payload,
        )
        target = await client.get(base + "/revisions/2/layout", headers=_auth())

    assert updated.status_code == replay.status_code == 200
    assert updated.json()["revision"] == replay.json()["revision"] == 2
    assert attempted_revisions == [2]
    assert target.status_code == 200 and target.json()["layout_revision"] == 0
    assert "workflow layout carry-forward did not complete" in caplog.text


def test_layout_api_scope_membership_is_view_scoped_and_loop_descendants_are_valid() -> None:
    loop_pointer = "/do/0/loop"
    child_scope_pointer = f"{loop_pointer}/do"
    child_pointer = f"{child_scope_pointer}/0/child"
    graph = {
        "scopes": [
            {
                "scope_pointer": "/do",
                "parent_scope": None,
                "owner_node": None,
                "child_task_ids": [loop_pointer, "/do/1/after"],
                "entry_node": "@scope:/do:entry",
                "exit_node": "@scope:/do:exit",
            },
            {
                "scope_pointer": child_scope_pointer,
                "parent_scope": "/do",
                "owner_node": loop_pointer,
                "child_task_ids": [child_pointer],
                "entry_node": f"@scope:{child_scope_pointer}:entry",
                "exit_node": f"@scope:{child_scope_pointer}:exit",
            },
        ],
        "nodes": [
            {
                "node_id": loop_pointer,
                "parent_scope": "/do",
                "operation": "for",
                "attributes": {},
            },
            {
                "node_id": "/do/1/after",
                "parent_scope": "/do",
                "operation": "set",
                "attributes": {},
            },
            {
                "node_id": child_pointer,
                "parent_scope": child_scope_pointer,
                "operation": "set",
                "attributes": {},
            },
        ],
    }

    valid_nodes = definition_api._layout_nodes_by_scope(graph)

    assert valid_nodes["/do"] == {
        loop_pointer,
        "/do/1/after",
        "@scope:/do:entry",
        "@scope:/do:exit",
        f"@loop:{loop_pointer}:start",
        f"@loop:{loop_pointer}:end",
        child_pointer,
    }
    assert valid_nodes[child_scope_pointer] == {
        child_pointer,
        f"@scope:{child_scope_pointer}:entry",
        f"@scope:{child_scope_pointer}:exit",
    }
    assert f"@scope:{child_scope_pointer}:entry" not in valid_nodes["/do"]
    valid_layout = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                f"@loop:{loop_pointer}:start": {"x": 20, "y": 40, "shape": "loop_start"},
                child_pointer: {"x": 60, "y": 80, "shape": "diamond"},
            },
            child_scope_pointer: {child_pointer: {"x": 500, "y": 260, "shape": "ellipse"}},
        },
    }
    assert (
        layout_module._canonicalize_layout(valid_layout, valid_nodes)["scopes"]["/do"][
            child_pointer
        ]["shape"]
        == "diamond"
    )
    with pytest.raises(DefinitionInvalid):
        layout_module._canonicalize_layout(
            {
                "schema_version": 1,
                "scopes": {"/do": {f"@loop:{'/do/1/after'}:start": {"x": 0, "y": 0}}},
            },
            valid_nodes,
        )
    with pytest.raises(DefinitionInvalid):
        layout_module._canonicalize_layout(
            {
                "schema_version": 1,
                "scopes": {
                    "/do": {
                        loop_pointer: {"x": 0, "y": 0},
                        f"@loop:{loop_pointer}:start": {"x": 20, "y": 0},
                    }
                },
            },
            valid_nodes,
        )
    with pytest.raises(DefinitionInvalid):
        layout_module._canonicalize_layout(
            {
                "schema_version": 1,
                "scopes": {"/do": {"@scope:/do:entry": {"x": 0, "y": 0, "shape": "ellipse"}}},
            },
            valid_nodes,
        )
    with pytest.raises(DefinitionInvalid):
        layout_module._canonicalize_layout(
            {
                "schema_version": 1,
                "scopes": {"/do": {f"@scope:{child_scope_pointer}:entry": {"x": 0, "y": 0}}},
            },
            valid_nodes,
        )


@pytest.mark.asyncio
async def test_layout_http_saves_loop_endpoints_and_view_scoped_descendant_nodes(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    source = (
        _workflow_yaml()
        .replace("fixed-codex-job", "layout-loop")
        .replace(
            "do:\n  - calculate:",
            "\n".join(
                (
                    "do:",
                    "  - loop:",
                    '      for: {each: item, in: "${ .items }"}',
                    "      do:",
                    "        - child: {set: {value: 1}}",
                    "  - calculate:",
                )
            ),
        )
    )
    saved = repository.create(
        mutation_request_id="layout-loop-endpoints",
        source_yaml=source,
        max_live_codex_jobs=1,
    )
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}/revisions/1"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        graph_response = await client.get(
            f"/ui-api/control/workflow-definitions/{saved.definition_id}/graph?revision=1",
            headers=_auth(),
        )
        graph = graph_response.json()["graph"]
        root_scope = next(scope for scope in graph["scopes"] if scope["scope_pointer"] == "/do")
        child_scope = next(scope for scope in graph["scopes"] if scope["scope_pointer"] != "/do")
        loop_pointer = child_scope["owner_node"]
        child_pointer = child_scope["child_task_ids"][0]
        call_pointer = next(
            node["node_id"] for node in graph["nodes"] if node["operation"] == "call"
        )
        snapshot = {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    root_scope["entry_node"]: {"x": -80, "y": -120},
                    root_scope["exit_node"]: {"x": 420, "y": 520},
                    f"@loop:{loop_pointer}:start": {
                        "x": 100,
                        "y": 40,
                        "shape": "loop_start",
                    },
                    f"@loop:{loop_pointer}:end": {"x": 220, "y": 280, "shape": "loop_end"},
                    child_pointer: {"x": 60, "y": 180, "shape": "diamond"},
                },
                child_scope["scope_pointer"]: {
                    child_scope["entry_node"]: {"x": -20, "y": -60},
                    child_scope["exit_node"]: {"x": 300, "y": 360},
                    child_pointer: {"x": 500, "y": 260, "shape": "ellipse"},
                },
            },
        }
        created = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": snapshot},
        )
        legacy_snapshot = {
            "schema_version": 1,
            "scopes": {"/do": {loop_pointer: {"x": 140, "y": 80}}},
        }
        legacy_saved = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"expected_layout_revision": 1, "layout": legacy_snapshot},
        )
        legacy_readback = await client.get(base + "/layout", headers=_auth())
        non_loop_endpoint = await client.put(
            base + "/layout",
            headers=_auth(),
            json={
                "expected_layout_revision": 2,
                "layout": {
                    "schema_version": 1,
                    "scopes": {"/do": {f"@loop:{call_pointer}:start": {"x": 0, "y": 0}}},
                },
            },
        )
        child_scope_endpoint_in_parent = await client.put(
            base + "/layout",
            headers=_auth(),
            json={
                "expected_layout_revision": 2,
                "layout": {
                    "schema_version": 1,
                    "scopes": {"/do": {child_scope["entry_node"]: {"x": 0, "y": 0}}},
                },
            },
        )

    assert graph_response.status_code == 200
    assert created.status_code == 200
    assert created.json()["layout"]["scopes"]["/do"][child_pointer] == {
        "x": 60.0,
        "y": 180.0,
        "shape": "diamond",
    }
    assert created.json()["layout"]["scopes"][child_scope["scope_pointer"]][child_pointer] == {
        "x": 500.0,
        "y": 260.0,
        "shape": "ellipse",
    }
    assert legacy_saved.status_code == 200
    assert legacy_readback.json()["layout"]["scopes"]["/do"][loop_pointer] == {
        "x": 140.0,
        "y": 80.0,
    }
    assert non_loop_endpoint.status_code == 400
    assert child_scope_endpoint_in_parent.status_code == 400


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
        updated = repository.update(
            definition_id=saved.definition_id,
            expected_revision=1,
            mutation_request_id="layout-v2-update",
            source_yaml=saved.source_yaml.replace("name: layout-v2", "name: layout-v2-next"),
            max_live_codex_jobs=1,
        )
        stale = await client.put(
            base + "/layout",
            headers=_auth(),
            json={"expected_layout_revision": 1, "layout": result.json()["layout"]},
        )

    assert empty.status_code == 200 and empty.json()["layout_revision"] == 0
    assert result.status_code == 200 and result.json()["layout_revision"] == 1
    assert updated.revision == 2
    assert stale.status_code == 409
    assert stale.json() == {"error": "definition_revision_not_latest"}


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
