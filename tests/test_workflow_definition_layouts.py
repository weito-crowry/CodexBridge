from __future__ import annotations

import asyncio
import json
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
from codex_bridge.workflows.definition_layout_carry_forward import carry_forward_definition_layout
from codex_bridge.workflows.definition_layout_projection import (
    definition_layout_edge_display_endpoints_by_scope,
)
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
from codex_bridge.workflows.layout_types import (
    WorkflowEdgeSelection,
    parse_workflow_edge_key,
    workflow_edge_selection_identities,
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
_VALID_EDGE = WorkflowEdgeSelection("/do/0/first", "/do/1/second", "sequence", "", 0).canonical_key
_PORT_ID = "11111111-1111-4111-8111-111111111111"
_OTHER_PORT_ID = "22222222-2222-4222-8222-222222222222"
_VALID_EDGES = {"/do": {_VALID_EDGE}}


def _layout(x: int | float = 20, y: int | float = -40) -> dict[str, object]:
    return {
        "schema_version": 1,
        "scopes": {"/do": {"/do/0/first": {"x": x, "y": y}}},
    }


def _layout_v2() -> dict[str, object]:
    return {
        "schema_version": 2,
        "scopes": {"/do": {"/do/0/first": {"x": 20, "y": -40}}},
        "custom_ports_by_scope": {"/do": {"/do/0/first": {_PORT_ID: {"u": 0.2, "v": 0.7}}}},
        "edge_endpoint_overrides_by_scope": {
            "/do": {_VALID_EDGE: {"source": f"custom:{_PORT_ID}", "target": "standard:north"}}
        },
    }


def test_workflow_edge_identity_uses_only_raw_tuple_fields() -> None:
    selection = WorkflowEdgeSelection("/do/0/a", "/do/1/b", "branch", "条件: 日本語", 2)
    assert selection.canonical_key == '["/do/0/a","/do/1/b","branch","条件: 日本語",2]'
    assert parse_workflow_edge_key(selection.canonical_key) == selection
    assert parse_workflow_edge_key(selection.canonical_key.replace(",", ", ")) is None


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
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute(
            "SELECT definition_id, definition_revision, layout_revision, schema_version "
            "FROM workflow_definition_layout_revisions "
            "ORDER BY definition_id, definition_revision, layout_revision"
        ).fetchall() == [
            (_DEFINITION_ID, 1, 1, 2),
            (_DEFINITION_ID, 1, 2, 2),
            (_DEFINITION_ID, 2, 1, 2),
            (_OTHER_ID, 1, 1, 2),
        ]


def test_v2_layout_round_trips_and_v1_updates_preserve_new_fields(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    store = WorkflowDefinitionLayoutStore(state_root)
    first = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=0,
        layout=_layout_v2(),
        valid_nodes_by_scope=_VALID_NODES,
        valid_edges_by_scope=_VALID_EDGES,
    )
    assert first.schema_version == 2
    assert first.layout == {
        "schema_version": 2,
        "scopes": {"/do": {"/do/0/first": {"x": 20.0, "y": -40.0}}},
        "custom_ports_by_scope": {"/do": {"/do/0/first": {_PORT_ID: {"u": 0.2, "v": 0.7}}}},
        "edge_endpoint_overrides_by_scope": {
            "/do": {_VALID_EDGE: {"source": f"custom:{_PORT_ID}", "target": "standard:north"}}
        },
    }

    legacy_noop = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=1,
        layout=_layout(),
        valid_nodes_by_scope=_VALID_NODES,
        valid_edges_by_scope=_VALID_EDGES,
    )
    assert legacy_noop == first

    legacy_update = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=1,
        layout=_layout(100, 200),
        valid_nodes_by_scope=_VALID_NODES,
        valid_edges_by_scope=_VALID_EDGES,
    )
    assert legacy_update.schema_version == 2
    assert legacy_update.layout["scopes"] == {"/do": {"/do/0/first": {"x": 100.0, "y": 200.0}}}
    assert legacy_update.layout["custom_ports_by_scope"] == first.layout["custom_ports_by_scope"]
    assert (
        legacy_update.layout["edge_endpoint_overrides_by_scope"]
        == first.layout["edge_endpoint_overrides_by_scope"]
    )

    explicit_delete = dict(legacy_update.layout)
    explicit_delete["custom_ports_by_scope"] = {}
    explicit_delete["edge_endpoint_overrides_by_scope"] = {}
    deleted = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=2,
        layout=explicit_delete,
        valid_nodes_by_scope=_VALID_NODES,
        valid_edges_by_scope=_VALID_EDGES,
    )
    assert deleted.layout["custom_ports_by_scope"] == {}
    assert deleted.layout["edge_endpoint_overrides_by_scope"] == {}
    assert (
        store.get(
            _DEFINITION_ID,
            1,
            layout_revision=1,
            valid_nodes_by_scope=_VALID_NODES,
            valid_edges_by_scope=_VALID_EDGES,
        )
        == first
    )


def test_v2_layout_rejects_invalid_port_edge_and_version_references(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    store = WorkflowDefinitionLayoutStore(state_root)
    valid = _layout_v2()
    invalid_layouts: list[dict[str, object]] = []

    unknown_version = dict(valid)
    unknown_version["schema_version"] = 3
    invalid_layouts.append(unknown_version)

    for port_id, coordinates in (
        ("not-a-uuid", {"u": 0.2, "v": 0.7}),
        (_PORT_ID, {"u": 0.5, "v": 0.5}),
        (_PORT_ID, {"u": 1.01, "v": 0.7}),
        (_PORT_ID, {"u": float("inf"), "v": 0.7}),
    ):
        invalid = dict(valid)
        invalid["custom_ports_by_scope"] = {"/do": {"/do/0/first": {port_id: coordinates}}}
        invalid_layouts.append(invalid)

    duplicate = dict(valid)
    duplicate["custom_ports_by_scope"] = {
        "/do": {
            "/do/0/first": {_PORT_ID: {"u": 0.2, "v": 0.7}},
            "/do/1/second": {_PORT_ID: {"u": 0.8, "v": 0.7}},
        }
    }
    invalid_layouts.append(duplicate)

    invalid_scope = dict(valid)
    invalid_scope["custom_ports_by_scope"] = {
        "/do/0/first/do": {"/do/0/first": {_PORT_ID: {"u": 0.2, "v": 0.7}}}
    }
    invalid_layouts.append(invalid_scope)

    cross_scope_reference = dict(valid)
    cross_scope_reference["custom_ports_by_scope"] = {
        "/do/0/first/do": {"/do/0/first/do/0/child": {_PORT_ID: {"u": 0.2, "v": 0.7}}}
    }
    cross_scope_reference["edge_endpoint_overrides_by_scope"] = {
        "/do": {_VALID_EDGE: {"source": f"custom:{_PORT_ID}"}}
    }
    invalid_layouts.append(cross_scope_reference)

    invalid_edge = dict(valid)
    invalid_edge["edge_endpoint_overrides_by_scope"] = {
        "/do": {'["/do/0/first","/do/1/second","sequence","",1]': {"source": "standard:north"}}
    }
    invalid_layouts.append(invalid_edge)

    wrong_endpoint_port = dict(valid)
    wrong_endpoint_port["edge_endpoint_overrides_by_scope"] = {
        "/do": {_VALID_EDGE: {"target": f"custom:{_PORT_ID}"}}
    }
    invalid_layouts.append(wrong_endpoint_port)

    invalid_standard = dict(valid)
    invalid_standard["edge_endpoint_overrides_by_scope"] = {
        "/do": {_VALID_EDGE: {"source": "standard:vertex:ellipse:0"}}
    }
    invalid_layouts.append(invalid_standard)

    invalid_canonical_key = dict(valid)
    invalid_canonical_key["edge_endpoint_overrides_by_scope"] = {
        "/do": {'[ "/do/0/first","/do/1/second","sequence","",0 ]': {"source": "standard:north"}}
    }
    invalid_layouts.append(invalid_canonical_key)

    for invalid in invalid_layouts:
        with pytest.raises(DefinitionInvalid):
            store.save(
                _DEFINITION_ID,
                1,
                expected_layout_revision=0,
                layout=invalid,
                valid_nodes_by_scope=_VALID_NODES,
                valid_edges_by_scope=_VALID_EDGES,
            )
    assert not state_root.exists()


def _create_v1_layout_database(database: Path, *, created_at: str, payload: str) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute(layout_module._TABLE_DDL_V1)
        connection.execute(
            "INSERT INTO workflow_definition_layout_revisions "
            "(definition_id, definition_revision, layout_revision, "
            "created_at, schema_version, payload_json) "
            "VALUES (?, 1, 1, ?, 1, ?)",
            (_DEFINITION_ID, created_at, payload),
        )
        connection.execute("PRAGMA user_version=1")


def test_v1_layout_reads_before_write_and_migration_preserves_history_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "workflow-state"
    state_root.mkdir()
    database = state_root / "definition_layouts.sqlite"
    old_layout = _layout(25, 35)
    old_payload = layout_module._canonical_json(
        layout_module._canonicalize_layout(old_layout, _VALID_NODES)
    )
    old_created_at = "2026-01-02T03:04:05Z"
    _create_v1_layout_database(database, created_at=old_created_at, payload=old_payload)
    second_old_layout = _layout(40, 50)
    second_old_payload = layout_module._canonical_json(
        layout_module._canonicalize_layout(second_old_layout, _VALID_NODES)
    )
    second_old_created_at = "2026-01-03T03:04:05Z"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO workflow_definition_layout_revisions "
            "(definition_id, definition_revision, layout_revision, created_at, "
            "schema_version, payload_json) VALUES (?, 1, 2, ?, 1, ?)",
            (_DEFINITION_ID, second_old_created_at, second_old_payload),
        )
    store = WorkflowDefinitionLayoutStore(state_root)

    before_write = store.get(_DEFINITION_ID, 1, valid_nodes_by_scope=_VALID_NODES)
    assert before_write.layout_revision == 2
    assert before_write.schema_version == 1
    assert before_write.layout["schema_version"] == 1
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

    original_ddl = layout_module._TABLE_DDL
    monkeypatch.setattr(layout_module, "_TABLE_DDL", "CREATE TABLE broken (")
    with pytest.raises(DefinitionRepositoryUnavailable):
        store.save(
            _DEFINITION_ID,
            1,
            expected_layout_revision=2,
            layout=_layout(45, 55),
            valid_nodes_by_scope=_VALID_NODES,
        )
    monkeypatch.setattr(layout_module, "_TABLE_DDL", original_ddl)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute(
            "SELECT layout_revision, created_at, schema_version, payload_json "
            "FROM workflow_definition_layout_revisions ORDER BY layout_revision"
        ).fetchall() == [
            (1, old_created_at, 1, old_payload),
            (2, second_old_created_at, 1, second_old_payload),
        ]

    saved = store.save(
        _DEFINITION_ID,
        1,
        expected_layout_revision=2,
        layout=_layout(45, 55),
        valid_nodes_by_scope=_VALID_NODES,
    )
    assert saved.layout_revision == 3 and saved.schema_version == 2
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='workflow_definition_layout_revisions'"
        ).fetchone()[0]
        assert "CHECK(schema_version IN (1, 2))" in table_sql
        assert connection.execute(
            "SELECT layout_revision, created_at, schema_version, payload_json "
            "FROM workflow_definition_layout_revisions ORDER BY layout_revision"
        ).fetchall() == [
            (1, old_created_at, 1, old_payload),
            (2, second_old_created_at, 1, second_old_payload),
            (
                3,
                saved.created_at,
                2,
                json.dumps(
                    saved.layout,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            ),
        ]


def test_v1_migration_serializes_concurrent_writers(tmp_path: Path) -> None:
    state_root = tmp_path / "workflow-state"
    state_root.mkdir()
    database = state_root / "definition_layouts.sqlite"
    old_payload = layout_module._canonical_json(
        layout_module._canonicalize_layout(_layout(10, 20), _VALID_NODES)
    )
    _create_v1_layout_database(database, created_at="2026-01-02T03:04:05Z", payload=old_payload)
    barrier = Barrier(2)

    def save(x: int) -> str:
        store = WorkflowDefinitionLayoutStore(state_root)
        barrier.wait(timeout=3)
        try:
            saved = store.save(
                _DEFINITION_ID,
                1,
                expected_layout_revision=1,
                layout=_layout(x, x + 1),
                valid_nodes_by_scope=_VALID_NODES,
            )
            return f"saved:{saved.layout_revision}"
        except DefinitionLayoutConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = sorted(executor.map(save, (40, 60)))
    assert outcomes == ["conflict", "saved:2"]
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT count(*) FROM workflow_definition_layout_revisions"
            ).fetchone()[0]
            == 2
        )


def _carry_graph(
    *,
    nodes: tuple[tuple[str, str], ...],
    edges: tuple[tuple[str, str, str, str], ...],
) -> dict[str, object]:
    return {
        "nodes": [
            {
                "node_id": pointer,
                "task_name": name,
                "operation": "set",
                "parent_scope": "/do",
            }
            for pointer, name in nodes
        ],
        "scopes": [{"scope_pointer": "/do", "parent_scope": None, "owner_node": None}],
        "edges": [
            {"source": source, "target": target, "kind": kind, "label": label}
            for source, target, kind, label in edges
        ],
    }


def test_v2_carry_forward_maps_port_only_nodes_and_unique_raw_edges() -> None:
    old_alpha = "/do/0/alpha"
    old_beta = "/do/1/beta"
    new_beta = "/do/0/beta"
    new_alpha = "/do/1/alpha"
    old_edge = (old_alpha, old_beta, "sequence", "")
    new_edge = (new_alpha, new_beta, "sequence", "")
    old_selection = workflow_edge_selection_identities((old_edge,))[0]
    new_selection = workflow_edge_selection_identities((new_edge,))[0]
    previous_graph = _carry_graph(
        nodes=((old_alpha, "alpha"), (old_beta, "beta")), edges=(old_edge,)
    )
    new_graph = _carry_graph(nodes=((new_beta, "beta"), (new_alpha, "alpha")), edges=(new_edge,))
    source_layout = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {"/do": {old_alpha: {_PORT_ID: {"u": 0.3, "v": 0.6}}}},
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                old_selection.canonical_key: {
                    "source": f"custom:{_PORT_ID}",
                    "target": "standard:north",
                }
            }
        },
    }

    carried = carry_forward_definition_layout(
        source_layout,
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": {old_alpha, old_beta}},
        new_nodes_by_scope={"/do": {new_alpha, new_beta}},
        previous_edges_by_scope={"/do": {old_selection.canonical_key}},
        new_edges_by_scope={"/do": {new_selection.canonical_key}},
    )

    assert carried["scopes"] == {}
    assert carried["custom_ports_by_scope"] == {
        "/do": {new_alpha: {_PORT_ID: {"u": 0.3, "v": 0.6}}}
    }
    assert carried["edge_endpoint_overrides_by_scope"] == {
        "/do": {
            new_selection.canonical_key: {
                "source": f"custom:{_PORT_ID}",
                "target": "standard:north",
            }
        }
    }

    invalid_reference = dict(source_layout)
    invalid_reference["custom_ports_by_scope"] = {}
    invalid_reference["edge_endpoint_overrides_by_scope"] = {
        "/do": {
            old_selection.canonical_key: {
                "source": f"custom:{_PORT_ID}",
                "target": "standard:south",
            }
        }
    }
    partially_carried = carry_forward_definition_layout(
        invalid_reference,
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": {old_alpha, old_beta}},
        new_nodes_by_scope={"/do": {new_alpha, new_beta}},
        previous_edges_by_scope={"/do": {old_selection.canonical_key}},
        new_edges_by_scope={"/do": {new_selection.canonical_key}},
    )
    assert partially_carried["edge_endpoint_overrides_by_scope"] == {
        "/do": {new_selection.canonical_key: {"target": "standard:south"}}
    }


@pytest.mark.parametrize(
    "old_edges,new_edges",
    [
        (
            (("/do/0/alpha", "/do/1/beta", "sequence", ""),) * 2,
            (("/do/1/alpha", "/do/0/beta", "sequence", ""),),
        ),
        ((("/do/0/alpha", "/do/1/beta", "sequence", ""),), ()),
        (
            (("/do/0/alpha", "/do/1/beta", "sequence", ""),),
            (("/do/1/alpha", "/do/0/beta", "jump", ""),),
        ),
        (
            (("/do/0/alpha", "/do/1/beta", "sequence", ""),),
            (("/do/1/alpha", "/do/0/beta", "sequence", ""),) * 2,
        ),
    ],
)
def test_v2_carry_drops_ambiguous_or_unmatched_edge_overrides(
    old_edges: tuple[tuple[str, str, str, str], ...],
    new_edges: tuple[tuple[str, str, str, str], ...],
) -> None:
    old_alpha = "/do/0/alpha"
    old_beta = "/do/1/beta"
    new_beta = "/do/0/beta"
    new_alpha = "/do/1/alpha"
    old_selections = workflow_edge_selection_identities(old_edges)
    old_selection = old_selections[0]
    previous_graph = _carry_graph(nodes=((old_alpha, "alpha"), (old_beta, "beta")), edges=old_edges)
    new_graph = _carry_graph(nodes=((new_beta, "beta"), (new_alpha, "alpha")), edges=new_edges)
    previous_edge_keys = {item.canonical_key for item in old_selections}
    new_edge_keys = {item.canonical_key for item in workflow_edge_selection_identities(new_edges)}
    carried = carry_forward_definition_layout(
        {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {},
            "edge_endpoint_overrides_by_scope": {
                "/do": {old_selection.canonical_key: {"source": "standard:north"}}
            },
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": {old_alpha, old_beta}},
        new_nodes_by_scope={"/do": {new_alpha, new_beta}},
        previous_edges_by_scope={"/do": previous_edge_keys},
        new_edges_by_scope={"/do": new_edge_keys},
    )
    assert carried["edge_endpoint_overrides_by_scope"] == {}


def test_v2_carry_drops_port_only_node_when_semantic_node_was_deleted() -> None:
    old_alpha = "/do/0/alpha"
    old_beta = "/do/1/beta"
    old_edge = (old_alpha, old_beta, "sequence", "")
    old_selection = workflow_edge_selection_identities((old_edge,))[0]
    previous_graph = _carry_graph(
        nodes=((old_alpha, "alpha"), (old_beta, "beta")), edges=(old_edge,)
    )
    new_graph = _carry_graph(nodes=(("/do/0/beta", "beta"),), edges=())
    carried = carry_forward_definition_layout(
        {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {"/do": {old_alpha: {_PORT_ID: {"u": 0.3, "v": 0.6}}}},
            "edge_endpoint_overrides_by_scope": {
                "/do": {old_selection.canonical_key: {"source": f"custom:{_PORT_ID}"}}
            },
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": {old_alpha, old_beta}},
        new_nodes_by_scope={"/do": {"/do/0/beta"}},
        previous_edges_by_scope={"/do": {old_selection.canonical_key}},
        new_edges_by_scope={"/do": set()},
    )
    assert carried["custom_ports_by_scope"] == {}
    assert carried["edge_endpoint_overrides_by_scope"] == {}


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

    assert saved.layout == {
        "schema_version": 2,
        "scopes": {"/do/0/first/do": {"/do/0/first/do/0/child": {"x": -100.0, "y": 200.0}}},
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {},
    }
    assert "/do" not in saved.layout["scopes"]
    assert store.get(
        _DEFINITION_ID, 1, layout_revision=1, valid_nodes_by_scope=_VALID_NODES
    ).layout == {
        "schema_version": 2,
        "scopes": {"/do": {"/do/0/first": {"x": 20.0, "y": -40.0}}},
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {},
    }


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


@pytest.mark.asyncio
async def test_layout_v1_to_v2_history_pin_cas_and_definition_identity_are_independent(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    saved = _create_definition(repository, "layout-v2-api")
    initial_etag = saved.etag
    initial_source = saved.source_yaml
    initial_source_hash = saved.source_sha256
    initial_canonical_hash = saved.canonical_sha256
    initial_binding_digest = saved.binding_digest
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"
    app = _routes(repository)
    store = WorkflowDefinitionLayoutStore(state_root)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        graph_response = await client.get(base + "/graph?revision=1", headers=_auth())
        graph = graph_response.json()["graph"]
        root_scope = next(scope for scope in graph["scopes"] if scope["parent_scope"] is None)
        task_ids = {node["node_id"] for node in graph["nodes"]}
        edge_values = tuple(
            (
                edge["source"],
                edge["target"],
                edge["kind"],
                edge.get("label") or "",
            )
            for edge in graph["edges"]
        )
        edge_identities = workflow_edge_selection_identities(edge_values)
        edge = next(item for item in edge_identities if item.source in task_ids)
        node_id = edge.source
        v1 = {
            "schema_version": 1,
            "scopes": {root_scope["scope_pointer"]: {node_id: {"x": 10, "y": 20}}},
        }
        first = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": v1},
        )
        pin = WorkflowExecutionLayoutPinStore(state_root).pin_latest(
            execution_id="layout-v2-pinned-run",
            workflow_id="layout-v2-pinned-workflow",
            definition_id=saved.definition_id,
            definition_revision=1,
        )
        pinned = store.get(
            saved.definition_id,
            1,
            layout_revision=pin.layout_revision,
            valid_nodes_by_scope=definition_api._layout_nodes_by_scope(graph),
            valid_edges_by_scope=definition_api._layout_edges_by_scope(
                graph, definition_api._layout_nodes_by_scope(graph)
            ),
        )
        v2 = {
            "schema_version": 2,
            "scopes": {root_scope["scope_pointer"]: {node_id: {"x": 30, "y": 40}}},
            "custom_ports_by_scope": {
                root_scope["scope_pointer"]: {node_id: {_PORT_ID: {"u": 0.2, "v": 0.8}}}
            },
            "edge_endpoint_overrides_by_scope": {
                root_scope["scope_pointer"]: {
                    edge.canonical_key: {
                        "source": f"custom:{_PORT_ID}",
                        "target": "standard:vertex:diamond:0",
                    }
                }
            },
        }
        second = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 1, "layout": v2},
        )
        exact_first = await client.get(base + "/revisions/1/layouts/1", headers=_auth())
        latest = await client.get(base + "/revisions/1/layout", headers=_auth())
        history = await client.get(base + "/revisions/1/layouts", headers=_auth())
        stale = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 1, "layout": v2},
        )

    assert graph_response.status_code == first.status_code == second.status_code == 200
    assert first.json()["schema_version"] == 2 and first.json()["layout_revision"] == 1
    assert pin.state == "pinned" and pin.layout_revision == 1
    assert pinned.schema_version == 2
    assert pinned.layout["custom_ports_by_scope"] == {}
    assert second.json()["layout_revision"] == 2
    assert latest.json()["layout"] == second.json()["layout"]
    assert exact_first.json()["layout_revision"] == 1
    assert len(history.json()["layouts"]) == 2
    assert stale.status_code == 409
    assert (
        WorkflowExecutionLayoutPinStore(state_root).get(
            execution_id="layout-v2-pinned-run",
            workflow_id="layout-v2-pinned-workflow",
            definition_id=saved.definition_id,
            definition_revision=1,
        )
        == pin
    )
    assert repository.get(saved.definition_id, 1).etag == initial_etag
    unchanged_definition = repository.get(saved.definition_id, 1)
    assert unchanged_definition.source_yaml == initial_source
    assert unchanged_definition.source_sha256 == initial_source_hash
    assert unchanged_definition.canonical_sha256 == initial_canonical_hash
    assert unchanged_definition.binding_digest == initial_binding_digest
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
        valid_edges_by_scope: Mapping[str, Collection[str]] | None = None,
        edge_display_endpoints_by_scope: Mapping[str, Mapping[str, Collection[tuple[str, str]]]]
        | None = None,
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
            valid_edges_by_scope=valid_edges_by_scope,
            edge_display_endpoints_by_scope=edge_display_endpoints_by_scope,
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
async def test_definition_update_carries_v2_metadata_without_coordinate_entries(
    tmp_path: Path,
) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    source_one = _two_task_source(("alpha", "beta"), prompt_revision="before")
    source_two = _two_task_source(("alpha", "beta"), prompt_revision="after")
    saved = repository.create(
        mutation_request_id="carry-forward-port-only-create",
        source_yaml=source_one,
        max_live_codex_jobs=1,
    )
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        graph_response = await client.get(base + "/graph?revision=1", headers=_auth())
        source_graph = graph_response.json()["graph"]
        source_nodes = {node["task_name"]: node for node in source_graph["nodes"]}
        edge_values = tuple(
            (edge["source"], edge["target"], edge["kind"], edge.get("label") or "")
            for edge in source_graph["edges"]
        )
        source_edge = workflow_edge_selection_identities(edge_values)[0]
        source_layout = {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": {
                "/do": {source_nodes["alpha"]["node_id"]: {_PORT_ID: {"u": 0.3, "v": 0.6}}}
            },
            "edge_endpoint_overrides_by_scope": {
                "/do": {source_edge.canonical_key: {"source": "standard:north"}}
            },
        }
        source_layout_response = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": source_layout},
        )
        updated = await client.put(
            base,
            headers={**_auth(), "if-match": saved.etag},
            json={
                "mutation_request_id": "carry-forward-port-only-reorder",
                "source_yaml": source_two,
                "max_live_codex_jobs": 1,
            },
        )
        target_graph_response = await client.get(base + "/graph?revision=2", headers=_auth())
        target_layout_response = await client.get(base + "/revisions/2/layout", headers=_auth())

    assert graph_response.status_code == source_layout_response.status_code == 200
    assert updated.status_code == 200 and updated.json()["revision"] == 2
    assert target_graph_response.status_code == target_layout_response.status_code == 200
    target_graph = target_graph_response.json()["graph"]
    target_nodes = {node["task_name"]: node for node in target_graph["nodes"]}
    target_layout = target_layout_response.json()["layout"]
    assert target_layout_response.json()["layout_revision"] == 1
    assert target_layout["scopes"] == {}
    assert target_layout["custom_ports_by_scope"] == {
        "/do": {target_nodes["alpha"]["node_id"]: {_PORT_ID: {"u": 0.3, "v": 0.6}}}
    }
    target_edge_keys = {
        selection.canonical_key
        for selection in workflow_edge_selection_identities(
            tuple(
                (edge["source"], edge["target"], edge["kind"], edge.get("label") or "")
                for edge in target_graph["edges"]
            )
        )
    }
    target_overrides = target_layout["edge_endpoint_overrides_by_scope"]["/do"]
    assert len(target_overrides) == 1
    ((target_edge_key, override),) = target_overrides.items()
    assert target_edge_key in target_edge_keys
    assert override == {"source": "standard:north"}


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
    assert target.json()["layout"] == {
        "schema_version": 2,
        "scopes": target_layout["scopes"],
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {},
    }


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
async def test_layout_v2_api_accepts_virtual_loop_and_scope_ports_per_display_scope(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    source = (
        _workflow_yaml()
        .replace("fixed-codex-job", "layout-virtual-ports")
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
        mutation_request_id="layout-virtual-ports-create",
        source_yaml=source,
        max_live_codex_jobs=1,
    )
    base = f"/ui-api/control/workflow-definitions/{saved.definition_id}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_routes(repository)), base_url="http://localhost"
    ) as client:
        graph_response = await client.get(base + "/graph?revision=1", headers=_auth())
        graph = graph_response.json()["graph"]
        scopes = {scope["scope_pointer"]: scope for scope in graph["scopes"]}
        root_scope = scopes["/do"]
        child_scope = next(scope for pointer, scope in scopes.items() if pointer != "/do")
        child_scope_pointer = child_scope["scope_pointer"]
        loop_pointer = child_scope["owner_node"]
        child_pointer = child_scope["child_task_ids"][0]
        loop_start_id = f"@loop:{loop_pointer}:start"
        loop_end_id = f"@loop:{loop_pointer}:end"
        edges = tuple(
            (
                edge["source"],
                edge["target"],
                edge["kind"],
                edge.get("label") or "",
            )
            for edge in graph["edges"]
        )
        identities = workflow_edge_selection_identities(edges)

        def identity_for(source_id: str, target_id: str, kind: str) -> WorkflowEdgeSelection:
            return next(
                item
                for item in identities
                if item.source == source_id and item.target == target_id and item.kind == kind
            )

        loop_body = identity_for(loop_pointer, child_scope["entry_node"], "loop_body")
        child_loop_exit = identity_for(child_pointer, child_scope["exit_node"], "scope_exit")
        root_entry = identity_for(
            root_scope["entry_node"], root_scope["child_task_ids"][0], "scope_entry"
        )
        root_exit = identity_for(
            root_scope["child_task_ids"][-1], root_scope["exit_node"], "scope_exit"
        )
        child_entry = identity_for(child_scope["entry_node"], child_pointer, "scope_entry")
        valid_display_endpoints = definition_layout_edge_display_endpoints_by_scope(graph)
        root_child_exit_endpoints = valid_display_endpoints["/do"][child_loop_exit.canonical_key]
        child_exit_endpoints = valid_display_endpoints[child_scope_pointer][
            child_loop_exit.canonical_key
        ]
        assert (child_pointer, loop_end_id) in root_child_exit_endpoints
        assert (child_pointer, child_scope["exit_node"]) in child_exit_endpoints

        port_ids = {
            "loop_start": "10101010-1010-4010-8010-101010101010",
            "loop_end": "20202020-2020-4020-8020-202020202020",
            "root_entry": "30303030-3030-4030-8030-303030303030",
            "root_exit": "40404040-4040-4040-8040-404040404040",
            "child_entry": "50505050-5050-4050-8050-505050505050",
            "child_exit": "60606060-6060-4060-8060-606060606060",
            "child_parent": "70707070-7070-4070-8070-707070707070",
            "child_scope_a": "80808080-8080-4080-8080-808080808080",
            "child_scope_b": "90909090-9090-4090-8090-909090909090",
        }
        custom_ports = {
            "/do": {
                loop_start_id: {port_ids["loop_start"]: {"u": 0.2, "v": 0.8}},
                loop_end_id: {port_ids["loop_end"]: {"u": 0.8, "v": 0.2}},
                root_scope["entry_node"]: {port_ids["root_entry"]: {"u": 0.1, "v": 0.5}},
                root_scope["exit_node"]: {port_ids["root_exit"]: {"u": 0.9, "v": 0.5}},
                child_pointer: {port_ids["child_parent"]: {"u": 0.3, "v": 0.7}},
            },
            child_scope_pointer: {
                child_scope["entry_node"]: {port_ids["child_entry"]: {"u": 0.2, "v": 0.7}},
                child_scope["exit_node"]: {port_ids["child_exit"]: {"u": 0.8, "v": 0.3}},
                child_pointer: {
                    port_ids["child_scope_a"]: {"u": 0.25, "v": 0.75},
                    port_ids["child_scope_b"]: {"u": 0.75, "v": 0.25},
                },
            },
        }
        layout = {
            "schema_version": 2,
            "scopes": {},
            "custom_ports_by_scope": custom_ports,
            "edge_endpoint_overrides_by_scope": {
                "/do": {
                    loop_body.canonical_key: {
                        "source": f"custom:{port_ids['loop_start']}",
                        "target": f"custom:{port_ids['loop_end']}",
                    },
                    child_loop_exit.canonical_key: {
                        "source": f"custom:{port_ids['child_parent']}",
                        "target": f"custom:{port_ids['loop_end']}",
                    },
                    root_entry.canonical_key: {"source": f"custom:{port_ids['root_entry']}"},
                    root_exit.canonical_key: {"target": f"custom:{port_ids['root_exit']}"},
                },
                child_scope_pointer: {
                    child_loop_exit.canonical_key: {
                        "source": f"custom:{port_ids['child_scope_a']}",
                        "target": f"custom:{port_ids['child_exit']}",
                    },
                    child_entry.canonical_key: {
                        "source": f"custom:{port_ids['child_entry']}",
                        "target": f"custom:{port_ids['child_scope_a']}",
                    },
                },
            },
        }
        valid_nodes = definition_api._layout_nodes_by_scope(graph)
        edge_display_endpoints = definition_layout_edge_display_endpoints_by_scope(graph)
        valid_edges = definition_api._layout_edges_by_scope(
            graph, valid_nodes, edge_display_endpoints
        )
        for scope_pointer, overrides in layout["edge_endpoint_overrides_by_scope"].items():
            assert isinstance(overrides, dict)
            for edge_key, override in overrides.items():
                candidate = {
                    **layout,
                    "edge_endpoint_overrides_by_scope": {scope_pointer: {edge_key: override}},
                }
                assert layout_module._canonicalize_write_layout(
                    candidate, valid_nodes, valid_edges, edge_display_endpoints
                ), (scope_pointer, edge_key, override)
        created = await client.put(
            base + "/revisions/1/layout",
            headers=_auth(),
            json={"expected_layout_revision": 0, "layout": layout},
        )
        readback = await client.get(base + "/revisions/1/layout", headers=_auth())

    assert graph_response.status_code == 200
    assert created.status_code == 200, created.text
    assert readback.status_code == 200
    assert created.json()["layout_revision"] == 1
    assert readback.json()["layout"]["custom_ports_by_scope"] == custom_ports
    assert (
        readback.json()["layout"]["edge_endpoint_overrides_by_scope"]
        == layout["edge_endpoint_overrides_by_scope"]
    )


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
