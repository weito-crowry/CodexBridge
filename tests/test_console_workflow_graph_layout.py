from __future__ import annotations

import math

import pytest

from codex_bridge.console.workflow_graph_layout import (
    parse_workflow_layout_snapshot,
    workflow_layout_entry_for_display,
)


def test_layout_parser_and_lookup_keep_display_scope_and_legacy_loop_start() -> None:
    parsed = parse_workflow_layout_snapshot(
        {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    "/do/0/loop": {"x": -20, "y": 40},
                    "@scope:/do:entry": {"x": 60.0, "y": -10.0},
                    "@loop:/do/0/loop:end": {"x": 120.0, "y": 200.0, "shape": "hexagon"},
                },
                "/do/0/loop/do": {"/do/0/loop/do/0/work": {"x": 9, "y": 8}},
            },
        }
    )

    assert parsed is not None
    legacy_start = workflow_layout_entry_for_display(
        parsed.entries,
        "/do",
        "@loop:/do/0/loop:start",
        node_pointer="/do/0/loop",
        node_scope="/do",
    )
    assert legacy_start is not None and (legacy_start.x, legacy_start.y) == (-20.0, 40.0)
    assert (
        workflow_layout_entry_for_display(
            parsed.entries,
            "/do",
            "@loop:/do/0/loop:start",
            node_pointer="/do/0/loop",
            node_scope="/do/0/loop/do",
        )
        is None
    )
    assert parsed.entries[("/do", "@scope:/do:entry")].shape is None
    assert parsed.entries[("/do", "@loop:/do/0/loop:end")].shape == "hexagon"


@pytest.mark.parametrize(
    "layout",
    [
        {"schema_version": True, "scopes": {}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0": {"x": True, "y": 0}}}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0": {"x": 0, "y": math.inf}}}},
        {"schema_version": 1, "scopes": {"/do": {"/do/0": {"x": 10_000_001, "y": 0}}}},
        {
            "schema_version": 1,
            "scopes": {"/do": {"/do/0": {"x": 0, "y": 0, "shape": "unknown"}}},
        },
        {
            "schema_version": 1,
            "scopes": {
                "/do": {
                    "/do/0/loop": {"x": 0, "y": 0},
                    "@loop:/do/0/loop:start": {"x": 10, "y": 10},
                }
            },
        },
    ],
)
def test_layout_parser_rejects_invalid_snapshot_values(layout: object) -> None:
    assert parse_workflow_layout_snapshot(layout) is None
