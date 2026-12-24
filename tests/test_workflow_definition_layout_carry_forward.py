from __future__ import annotations

from typing import Any

import pytest

from codex_bridge.workflows.definition_layout_carry_forward import (
    carry_forward_definition_layout,
)


def _graph(
    *,
    scopes: list[tuple[str, str | None, str | None]],
    nodes: list[tuple[str, str, str, str]],
    node_attributes: dict[str, dict[str, object]] | None = None,
) -> dict[str, Any]:
    return {
        "scopes": [
            {
                "scope_pointer": pointer,
                "parent_scope": parent,
                "owner_node": owner,
            }
            for pointer, parent, owner in scopes
        ],
        "nodes": [
            {
                "node_id": pointer,
                "task_name": task_name,
                "operation": operation,
                "parent_scope": parent_scope,
                "attributes": (node_attributes or {}).get(pointer, {}),
            }
            for pointer, task_name, operation, parent_scope in nodes
        ],
    }


def test_layout_carry_forward_uses_semantic_identity_across_reorder_and_parameter_change() -> None:
    previous_graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[
            ("/do/0/alpha", "alpha", "call", "/do"),
            ("/do/1/beta", "beta", "call", "/do"),
        ],
    )
    new_graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[
            ("/do/0/beta", "beta", "call", "/do"),
            ("/do/1/alpha", "alpha", "call", "/do"),
        ],
    )

    carried = carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    "/do/0/alpha": {"x": 10, "y": 20, "shape": "diamond"},
                    "/do/1/beta": {"x": 30, "y": 40},
                }
            },
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": {"/do/0/alpha", "/do/1/beta"}},
        new_nodes_by_scope={"/do": {"/do/0/beta", "/do/1/alpha"}},
    )

    assert carried == {
        "schema_version": 1,
        "scopes": {
            "/do": {
                "/do/0/beta": {"x": 30, "y": 40},
                "/do/1/alpha": {"x": 10, "y": 20, "shape": "diamond"},
            }
        },
    }


def test_layout_carry_forward_skips_renamed_changed_removed_and_ambiguous_tasks() -> None:
    previous_graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[
            ("/do/0/renamed", "old-name", "call", "/do"),
            ("/do/1/changed", "same-name", "call", "/do"),
            ("/do/2/removed", "removed", "call", "/do"),
            ("/do/3/ambiguous-a", "duplicate", "call", "/do"),
            ("/do/4/ambiguous-b", "duplicate", "call", "/do"),
        ],
    )
    new_graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[
            ("/do/0/renamed", "new-name", "call", "/do"),
            ("/do/1/changed", "same-name", "set", "/do"),
            ("/do/2/ambiguous", "duplicate", "call", "/do"),
            ("/do/3/new", "brand-new", "call", "/do"),
        ],
    )
    previous_members = {node["node_id"] for node in previous_graph["nodes"]}
    new_members = {node["node_id"] for node in new_graph["nodes"]}
    source_layout = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                pointer: {"x": index, "y": index} for index, pointer in enumerate(previous_members)
            }
        },
    }

    carried = carry_forward_definition_layout(
        source_layout,
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": previous_members},
        new_nodes_by_scope={"/do": new_members},
    )

    assert carried == {"schema_version": 1, "scopes": {}}


def test_layout_carry_forward_keeps_parent_and_direct_child_display_scopes_independent() -> None:
    previous_graph = _graph(
        scopes=[
            ("/do", None, None),
            ("/do/0/while/do", "/do", "/do/0/while"),
        ],
        nodes=[
            ("/do/0/while", "while-loop", "do", "/do"),
            ("/do/0/while/do/0/increment", "increment", "call", "/do/0/while/do"),
        ],
        node_attributes={
            "/do/0/while": {
                "metadata": {"codexbridge-loop": {"mode": "while"}, "display_name": "Old loop"},
                "do": [{"increment": {"set": {"count": 1}}}],
            }
        },
    )
    new_graph = _graph(
        scopes=[
            ("/do", None, None),
            ("/do/1/while/do", "/do", "/do/1/while"),
        ],
        nodes=[
            ("/do/1/while", "while-loop", "do", "/do"),
            ("/do/1/while/do/0/increment", "increment", "call", "/do/1/while/do"),
        ],
        node_attributes={
            "/do/1/while": {
                "metadata": {
                    "codexbridge-loop": {"mode": "while"},
                    "display_name": "Renamed display label",
                },
                "do": [{"increment": {"set": {"count": 2}}}],
            }
        },
    )
    previous_parent = {
        "/do/0/while",
        "/do/0/while/do/0/increment",
        "@loop:/do/0/while:start",
        "@loop:/do/0/while:end",
    }
    new_parent = {
        "/do/1/while",
        "/do/1/while/do/0/increment",
        "@loop:/do/1/while:start",
        "@loop:/do/1/while:end",
    }
    previous_child = {
        "/do/0/while/do/0/increment",
        "@scope:/do/0/while/do:entry",
        "@scope:/do/0/while/do:exit",
    }
    new_child = {
        "/do/1/while/do/0/increment",
        "@scope:/do/1/while/do:entry",
        "@scope:/do/1/while/do:exit",
    }
    carried = carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    "/do/0/while/do/0/increment": {"x": 100, "y": 200},
                    "@loop:/do/0/while:start": {"x": 20, "y": 40, "shape": "loop_start"},
                    "@loop:/do/0/while:end": {"x": 80, "y": 40, "shape": "loop_end"},
                },
                "/do/0/while/do": {
                    "/do/0/while/do/0/increment": {"x": 500, "y": 600},
                    "@scope:/do/0/while/do:entry": {"x": 450, "y": 580},
                    "@scope:/do/0/while/do:exit": {"x": 700, "y": 580},
                },
            },
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": previous_parent, "/do/0/while/do": previous_child},
        new_nodes_by_scope={"/do": new_parent, "/do/1/while/do": new_child},
    )

    assert carried["scopes"]["/do"]["/do/1/while/do/0/increment"] == {
        "x": 100,
        "y": 200,
    }
    assert carried["scopes"]["/do/1/while/do"]["/do/1/while/do/0/increment"] == {
        "x": 500,
        "y": 600,
    }
    assert carried["scopes"]["/do"]["@loop:/do/1/while:start"] == {
        "x": 20,
        "y": 40,
        "shape": "loop_start",
    }
    assert carried["scopes"]["/do"]["@loop:/do/1/while:end"] == {
        "x": 80,
        "y": 40,
        "shape": "loop_end",
    }
    assert carried["scopes"]["/do/1/while/do"]["@scope:/do/1/while/do:entry"] == {
        "x": 450,
        "y": 580,
    }
    assert carried["scopes"]["/do/1/while/do"]["@scope:/do/1/while/do:exit"] == {
        "x": 700,
        "y": 580,
    }


def test_layout_carry_forward_maps_legacy_loop_owner_start_only_to_an_existing_loop() -> None:
    previous_graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[("/do/0/loop", "loop", "for", "/do")],
    )
    new_graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[("/do/1/loop", "loop", "for", "/do")],
    )

    carried = carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/loop": {"x": 11, "y": 22, "shape": "loop_start"}}},
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={"/do": {"/do/0/loop", "@loop:/do/0/loop:start"}},
        new_nodes_by_scope={"/do": {"/do/1/loop", "@loop:/do/1/loop:start"}},
    )

    assert carried["scopes"]["/do"]["/do/1/loop"] == {
        "x": 11,
        "y": 22,
        "shape": "loop_start",
    }

    no_longer_loop = _graph(
        scopes=[("/do", None, None)],
        nodes=[("/do/1/loop", "loop", "do", "/do")],
    )
    assert carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/loop": {"x": 11, "y": 22}}},
        },
        previous_graph,
        no_longer_loop,
        previous_nodes_by_scope={"/do": {"/do/0/loop", "@loop:/do/0/loop:start"}},
        new_nodes_by_scope={"/do": {"/do/1/loop"}},
    ) == {"schema_version": 1, "scopes": {}}


def test_layout_carry_forward_matches_same_named_tasks_only_within_their_logical_scope() -> None:
    previous_graph = _graph(
        scopes=[
            ("/do", None, None),
            ("/do/0/left/do", "/do", "/do/0/left"),
            ("/do/1/right/do", "/do", "/do/1/right"),
        ],
        nodes=[
            ("/do/0/left", "left", "do", "/do"),
            ("/do/1/right", "right", "do", "/do"),
            ("/do/0/left/do/0/shared", "shared", "call", "/do/0/left/do"),
            ("/do/1/right/do/0/shared", "shared", "call", "/do/1/right/do"),
        ],
    )
    new_graph = _graph(
        scopes=[
            ("/do", None, None),
            ("/do/1/left/do", "/do", "/do/1/left"),
            ("/do/0/right/do", "/do", "/do/0/right"),
        ],
        nodes=[
            ("/do/1/left", "left", "do", "/do"),
            ("/do/0/right", "right", "do", "/do"),
            ("/do/1/left/do/0/shared", "shared", "call", "/do/1/left/do"),
            ("/do/0/right/do/0/shared", "shared", "call", "/do/0/right/do"),
        ],
    )
    carried = carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {
                "/do/0/left/do": {
                    "/do/0/left/do/0/shared": {"x": 70, "y": 90},
                    "@scope:/do/0/left/do:entry": {"x": 10, "y": 20},
                    "@scope:/do/0/left/do:exit": {"x": 130, "y": 20},
                }
            },
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={
            "/do/0/left/do": {
                "/do/0/left/do/0/shared",
                "@scope:/do/0/left/do:entry",
                "@scope:/do/0/left/do:exit",
            },
            "/do/1/right/do": {"/do/1/right/do/0/shared"},
        },
        new_nodes_by_scope={
            "/do/1/left/do": {
                "/do/1/left/do/0/shared",
                "@scope:/do/1/left/do:entry",
                "@scope:/do/1/left/do:exit",
            },
            "/do/0/right/do": {"/do/0/right/do/0/shared"},
        },
    )

    assert carried["scopes"]["/do/1/left/do"]["/do/1/left/do/0/shared"] == {
        "x": 70,
        "y": 90,
    }
    assert "/do/0/right/do" not in carried["scopes"]


def test_layout_carry_forward_does_not_follow_a_task_moved_to_another_scope() -> None:
    previous_graph = _graph(
        scopes=[
            ("/do", None, None),
            ("/do/0/left/do", "/do", "/do/0/left"),
            ("/do/1/right/do", "/do", "/do/1/right"),
        ],
        nodes=[
            ("/do/0/left", "left", "do", "/do"),
            ("/do/1/right", "right", "do", "/do"),
            ("/do/0/left/do/0/shared", "shared", "call", "/do/0/left/do"),
        ],
    )
    new_graph = _graph(
        scopes=[
            ("/do", None, None),
            ("/do/0/left/do", "/do", "/do/0/left"),
            ("/do/1/right/do", "/do", "/do/1/right"),
        ],
        nodes=[
            ("/do/0/left", "left", "do", "/do"),
            ("/do/1/right", "right", "do", "/do"),
            ("/do/1/right/do/0/shared", "shared", "call", "/do/1/right/do"),
        ],
    )
    carried = carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {
                "/do/0/left/do": {
                    "/do/0/left/do/0/shared": {"x": 70, "y": 90},
                }
            },
        },
        previous_graph,
        new_graph,
        previous_nodes_by_scope={
            "/do/0/left/do": {"/do/0/left/do/0/shared"},
            "/do/1/right/do": set(),
        },
        new_nodes_by_scope={
            "/do/0/left/do": set(),
            "/do/1/right/do": {"/do/1/right/do/0/shared"},
        },
    )

    assert carried == {"schema_version": 1, "scopes": {}}


@pytest.mark.parametrize(
    ("previous_mode", "new_mode"),
    [(None, "while"), ("while", "repeat-until"), ("repeat-until", "while")],
)
def test_loop_mode_change_does_not_carry_loop_owner_descendant_or_endpoints(
    previous_mode: str | None,
    new_mode: str | None,
) -> None:
    previous_owner = "/do/0/loop"
    new_owner = "/do/1/loop"
    previous_child_scope = f"{previous_owner}/do"
    new_child_scope = f"{new_owner}/do"
    previous_child = f"{previous_child_scope}/0/increment"
    new_child = f"{new_child_scope}/0/increment"
    previous_graph = _graph(
        scopes=[("/do", None, None), (previous_child_scope, "/do", previous_owner)],
        nodes=[
            (previous_owner, "loop", "do", "/do"),
            (previous_child, "increment", "call", previous_child_scope),
        ],
        node_attributes={
            previous_owner: {
                "metadata": {
                    **(
                        {}
                        if previous_mode is None
                        else {"codexbridge-loop": {"mode": previous_mode}}
                    ),
                    "display_name": "Before",
                },
                "do": [{"increment": {"set": {"count": 1}}}],
            }
        },
    )
    new_graph = _graph(
        scopes=[("/do", None, None), (new_child_scope, "/do", new_owner)],
        nodes=[
            (new_owner, "loop", "do", "/do"),
            (new_child, "increment", "call", new_child_scope),
        ],
        node_attributes={
            new_owner: {
                "metadata": {
                    **({} if new_mode is None else {"codexbridge-loop": {"mode": new_mode}}),
                    "display_name": "After",
                },
                "do": [{"increment": {"set": {"count": 2}}}],
            }
        },
    )
    previous_root_members = {
        previous_owner,
        previous_child,
        "@scope:/do:entry",
        "@scope:/do:exit",
    }
    new_root_members = {
        new_owner,
        new_child,
        "@scope:/do:entry",
        "@scope:/do:exit",
    }
    previous_child_members = {
        previous_child,
        f"@scope:{previous_child_scope}:entry",
        f"@scope:{previous_child_scope}:exit",
    }
    new_child_members = {
        new_child,
        f"@scope:{new_child_scope}:entry",
        f"@scope:{new_child_scope}:exit",
    }
    if previous_mode is not None:
        previous_root_members.update(
            {f"@loop:{previous_owner}:start", f"@loop:{previous_owner}:end"}
        )
    if new_mode is not None:
        new_root_members.update({f"@loop:{new_owner}:start", f"@loop:{new_owner}:end"})

    layout: dict[str, object] = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                previous_owner: {"x": 20, "y": 30},
                previous_child: {"x": 40, "y": 50},
                "@scope:/do:entry": {"x": -20, "y": 0},
                "@scope:/do:exit": {"x": 100, "y": 0},
            },
            previous_child_scope: {
                previous_child: {"x": 400, "y": 500},
                f"@scope:{previous_child_scope}:entry": {"x": 350, "y": 500},
                f"@scope:{previous_child_scope}:exit": {"x": 550, "y": 500},
            },
        },
    }
    if previous_mode is not None:
        layout_scopes = layout["scopes"]
        assert isinstance(layout_scopes, dict)
        previous_root = layout_scopes["/do"]
        assert isinstance(previous_root, dict)
        previous_root[f"@loop:{previous_owner}:start"] = {
            "x": 10,
            "y": 20,
            "shape": "loop_start",
        }
        previous_root[f"@loop:{previous_owner}:end"] = {
            "x": 80,
            "y": 20,
            "shape": "loop_end",
        }

    carried = carry_forward_definition_layout(
        layout,
        previous_graph,
        new_graph,
        previous_nodes_by_scope={
            "/do": previous_root_members,
            previous_child_scope: previous_child_members,
        },
        new_nodes_by_scope={"/do": new_root_members, new_child_scope: new_child_members},
    )

    assert carried == {
        "schema_version": 1,
        "scopes": {
            "/do": {
                "@scope:/do:entry": {"x": -20, "y": 0},
                "@scope:/do:exit": {"x": 100, "y": 0},
            }
        },
    }


@pytest.mark.parametrize(
    "coordinate",
    [True, float("inf"), float("nan"), 10_000_001],
)
def test_layout_carry_forward_does_not_copy_invalid_coordinates(coordinate: object) -> None:
    graph = _graph(
        scopes=[("/do", None, None)],
        nodes=[("/do/0/task", "task", "call", "/do")],
    )

    carried = carry_forward_definition_layout(
        {
            "schema_version": 1,
            "scopes": {"/do": {"/do/0/task": {"x": coordinate, "y": 2}}},
        },
        graph,
        graph,
        previous_nodes_by_scope={"/do": {"/do/0/task"}},
        new_nodes_by_scope={"/do": {"/do/0/task"}},
    )

    assert carried == {"schema_version": 1, "scopes": {}}
