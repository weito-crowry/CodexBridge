from __future__ import annotations

from pathlib import Path

import pytest

import codex_bridge.workflows.definition_api as definition_api
from codex_bridge.workflows.definition_layout_carry_forward import carry_forward_definition_layout
from codex_bridge.workflows.definition_layout_projection import (
    definition_layout_edge_display_endpoints_by_scope,
)
from codex_bridge.workflows.definition_layouts import WorkflowDefinitionLayoutStore
from codex_bridge.workflows.definitions import DefinitionInvalid
from codex_bridge.workflows.layout_types import workflow_edge_selection_identities

_PORT_START = "33333333-3333-4333-8333-333333333333"
_PORT_END = "44444444-4444-4444-8444-444444444444"
_PORT_BODY = "55555555-5555-4555-8555-555555555555"
_PORT_RAW_OWNER = "66666666-6666-4666-8666-666666666666"
_PORT_CHILD_ENTRY = "77777777-7777-4777-8777-777777777777"
_PORT_CHILD_EXIT = "88888888-8888-4888-8888-888888888888"


def _loop_graph(owner_pointer: str = "/do/0/loop") -> dict[str, object]:
    child_scope = f"{owner_pointer}/do"
    child_pointer = f"{child_scope}/0/body"
    after_pointer = "/do/1/after" if owner_pointer == "/do/0/loop" else "/do/2/after"
    root_entry = "@scope:/do:entry"
    root_exit = "@scope:/do:exit"
    child_entry = f"@scope:{child_scope}:entry"
    child_exit = f"@scope:{child_scope}:exit"
    return {
        "schema_version": 1,
        "nodes": [
            {
                "node_id": owner_pointer,
                "task_name": "loop",
                "operation": "for",
                "parent_scope": "/do",
                "attributes": {},
            },
            {
                "node_id": child_pointer,
                "task_name": "body",
                "operation": "set",
                "parent_scope": child_scope,
                "attributes": {},
            },
            {
                "node_id": after_pointer,
                "task_name": "after",
                "operation": "set",
                "parent_scope": "/do",
                "attributes": {},
            },
        ],
        "scopes": [
            {
                "scope_pointer": "/do",
                "parent_scope": None,
                "owner_node": None,
                "child_task_ids": [owner_pointer, after_pointer],
                "entry_node": root_entry,
                "exit_node": root_exit,
            },
            {
                "scope_pointer": child_scope,
                "parent_scope": "/do",
                "owner_node": owner_pointer,
                "child_task_ids": [child_pointer],
                "entry_node": child_entry,
                "exit_node": child_exit,
            },
        ],
        "edges": [
            {"source": root_entry, "target": owner_pointer, "kind": "scope_entry"},
            {"source": owner_pointer, "target": child_entry, "kind": "loop_body"},
            {"source": owner_pointer, "target": after_pointer, "kind": "loop_exit"},
            {"source": child_entry, "target": child_pointer, "kind": "scope_entry"},
            {"source": child_pointer, "target": child_exit, "kind": "scope_exit"},
            {"source": child_exit, "target": child_entry, "kind": "loop_repeat"},
            {"source": child_exit, "target": after_pointer, "kind": "loop_exit"},
            {"source": after_pointer, "target": root_exit, "kind": "scope_exit"},
        ],
    }


def _edge_key(
    graph: dict[str, object], *, kind: str, source: str | None = None, target: str | None = None
) -> str:
    edges = graph["edges"]
    assert isinstance(edges, list)
    selections = workflow_edge_selection_identities(
        tuple(
            (
                edge["source"],
                edge["target"],
                edge["kind"],
                edge.get("label") or "",
            )
            for edge in edges
        )
    )
    return next(
        selection.canonical_key
        for selection in selections
        if selection.kind == kind
        and (source is None or selection.source == source)
        and (target is None or selection.target == target)
    )


def test_layout_edge_projection_matches_parent_and_child_renderer_views() -> None:
    graph = _loop_graph()
    child_scope = "/do/0/loop/do"
    owner = "/do/0/loop"
    body = f"{child_scope}/0/body"
    endpoints = definition_layout_edge_display_endpoints_by_scope(graph)
    loop_body = _edge_key(graph, kind="loop_body", source=owner)
    child_entry = f"@scope:{child_scope}:entry"
    child_entry_edge = _edge_key(graph, kind="scope_entry", source=child_entry)
    loop_repeat = _edge_key(graph, kind="loop_repeat")
    assert set(endpoints["/do"]) == {
        _edge_key(graph, kind="scope_entry", source="@scope:/do:entry"),
        loop_body,
        _edge_key(graph, kind="loop_exit", source=owner),
        _edge_key(graph, kind="scope_exit", source=body),
        loop_repeat,
        _edge_key(graph, kind="loop_exit", source=f"@scope:{child_scope}:exit"),
        _edge_key(graph, kind="scope_exit", source="/do/1/after"),
    }
    assert endpoints["/do"][loop_body] == (
        (f"@loop:{owner}:start", body),
        (f"@loop:{owner}:start", f"@loop:{owner}:end"),
    )
    assert child_entry_edge not in endpoints["/do"]
    assert endpoints[child_scope][child_entry_edge] == ((f"@scope:{child_scope}:entry", body),)
    assert endpoints["/do"][loop_repeat] == ((f"@loop:{owner}:end", f"@loop:{owner}:start"),)
    assert endpoints[child_scope][loop_repeat] == (
        (f"@scope:{child_scope}:exit", f"@scope:{child_scope}:entry"),
    )


def test_layout_api_accepts_only_custom_ports_on_display_endpoints(tmp_path: Path) -> None:
    graph = _loop_graph()
    child_scope = "/do/0/loop/do"
    owner = "/do/0/loop"
    body = f"{child_scope}/0/body"
    edges = {
        "loop_body": _edge_key(graph, kind="loop_body", source=owner),
        "loop_repeat": _edge_key(graph, kind="loop_repeat"),
    }
    nodes = definition_api._layout_nodes_by_scope(graph)
    display_endpoints = definition_api._layout_edge_display_endpoints_by_scope(graph)
    valid_edges = definition_api._layout_edges_by_scope(graph, nodes, display_endpoints)
    store = WorkflowDefinitionLayoutStore(tmp_path / "state")
    valid_layout = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {
            "/do": {
                f"@loop:{owner}:start": {_PORT_START: {"u": 0.2, "v": 0.7}},
                f"@loop:{owner}:end": {_PORT_END: {"u": 0.8, "v": 0.7}},
                body: {_PORT_BODY: {"u": 0.3, "v": 0.6}},
            },
            child_scope: {
                f"@scope:{child_scope}:entry": {_PORT_CHILD_ENTRY: {"u": 0.2, "v": 0.7}},
                f"@scope:{child_scope}:exit": {_PORT_CHILD_EXIT: {"u": 0.8, "v": 0.7}},
            },
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                edges["loop_body"]: {
                    "source": f"custom:{_PORT_START}",
                    "target": f"custom:{_PORT_BODY}",
                },
                edges["loop_repeat"]: {
                    "source": f"custom:{_PORT_END}",
                    "target": f"custom:{_PORT_START}",
                },
            },
            child_scope: {
                edges["loop_repeat"]: {
                    "source": f"custom:{_PORT_CHILD_EXIT}",
                    "target": f"custom:{_PORT_CHILD_ENTRY}",
                }
            },
        },
    }
    saved = store.save(
        "00000000-0000-4000-8000-000000000501",
        1,
        expected_layout_revision=0,
        layout=valid_layout,
        valid_nodes_by_scope=nodes,
        valid_edges_by_scope=valid_edges,
        edge_display_endpoints_by_scope=display_endpoints,
    )
    assert (
        saved.layout["edge_endpoint_overrides_by_scope"]
        == valid_layout["edge_endpoint_overrides_by_scope"]
    )

    raw_owner_layout = dict(valid_layout)
    raw_owner_layout["custom_ports_by_scope"] = {
        "/do": {owner: {_PORT_RAW_OWNER: {"u": 0.4, "v": 0.8}}}
    }
    raw_owner_layout["edge_endpoint_overrides_by_scope"] = {
        "/do": {edges["loop_body"]: {"source": f"custom:{_PORT_RAW_OWNER}"}}
    }
    with pytest.raises(DefinitionInvalid):
        store.save(
            "00000000-0000-4000-8000-000000000502",
            1,
            expected_layout_revision=0,
            layout=raw_owner_layout,
            valid_nodes_by_scope=nodes,
            valid_edges_by_scope=valid_edges,
            edge_display_endpoints_by_scope=display_endpoints,
        )

    hidden_child_entry = dict(valid_layout)
    # The child entry edge is not rendered in the parent view even though its
    # target task is visible there.
    child_entry_edge = _edge_key(graph, kind="scope_entry", source=f"@scope:{child_scope}:entry")
    hidden_child_entry["edge_endpoint_overrides_by_scope"] = {
        "/do": {child_entry_edge: {"source": "standard:north"}}
    }
    with pytest.raises(DefinitionInvalid):
        store.save(
            "00000000-0000-4000-8000-000000000503",
            1,
            expected_layout_revision=0,
            layout=hidden_child_entry,
            valid_nodes_by_scope=nodes,
            valid_edges_by_scope=valid_edges,
            edge_display_endpoints_by_scope=display_endpoints,
        )


def test_l4_carries_custom_ports_to_new_display_endpoints_only() -> None:
    previous_graph = _loop_graph()
    new_graph = _loop_graph("/do/1/loop")
    previous_nodes = definition_api._layout_nodes_by_scope(previous_graph)
    new_nodes = definition_api._layout_nodes_by_scope(new_graph)
    previous_display = definition_api._layout_edge_display_endpoints_by_scope(previous_graph)
    new_display = definition_api._layout_edge_display_endpoints_by_scope(new_graph)
    previous_edges = definition_api._layout_edges_by_scope(
        previous_graph, previous_nodes, previous_display
    )
    new_edges = definition_api._layout_edges_by_scope(new_graph, new_nodes, new_display)
    old_owner = "/do/0/loop"
    new_owner = "/do/1/loop"
    previous_keys = {
        "loop_exit": _edge_key(previous_graph, kind="loop_exit", source=old_owner),
        "loop_repeat": _edge_key(previous_graph, kind="loop_repeat"),
    }
    new_keys = {
        "loop_exit": _edge_key(new_graph, kind="loop_exit", source=new_owner),
        "loop_repeat": _edge_key(new_graph, kind="loop_repeat"),
    }
    source_layout = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {
            "/do": {
                f"@loop:{old_owner}:start": {_PORT_START: {"u": 0.2, "v": 0.7}},
                f"@loop:{old_owner}:end": {_PORT_END: {"u": 0.8, "v": 0.7}},
            }
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                previous_keys["loop_exit"]: {"source": f"custom:{_PORT_START}"},
                previous_keys["loop_repeat"]: {"source": f"custom:{_PORT_END}"},
            }
        },
    }

    carried = carry_forward_definition_layout(
        source_layout,
        previous_graph,
        new_graph,
        previous_nodes_by_scope=previous_nodes,
        new_nodes_by_scope=new_nodes,
        previous_edges_by_scope=previous_edges,
        new_edges_by_scope=new_edges,
        previous_edge_display_endpoints_by_scope=previous_display,
        new_edge_display_endpoints_by_scope=new_display,
    )

    assert carried["custom_ports_by_scope"] == {
        "/do": {
            f"@loop:{new_owner}:start": {_PORT_START: {"u": 0.2, "v": 0.7}},
            f"@loop:{new_owner}:end": {_PORT_END: {"u": 0.8, "v": 0.7}},
        }
    }
    assert carried["edge_endpoint_overrides_by_scope"] == {
        "/do": {
            new_keys["loop_exit"]: {"source": f"custom:{_PORT_START}"},
            new_keys["loop_repeat"]: {"source": f"custom:{_PORT_END}"},
        }
    }
