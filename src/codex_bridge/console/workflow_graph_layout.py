from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeVar, cast

from .workflow_graph_presentation import WORKFLOW_NODE_SHAPES


@dataclass(frozen=True, slots=True)
class WorkflowLayoutEntry:
    x: float
    y: float
    shape: str | None = None
    has_shape: bool = False


@dataclass(frozen=True, slots=True)
class WorkflowLayoutSnapshot:
    entries: Mapping[tuple[str, str], WorkflowLayoutEntry]
    schema_version: int = 1
    custom_ports_by_scope: Mapping[str, object] | None = None
    edge_endpoint_overrides_by_scope: Mapping[str, object] | None = None


_EntryT = TypeVar("_EntryT")


def parse_workflow_layout_snapshot(value: object) -> WorkflowLayoutSnapshot | None:
    """Parse v1/v2 coordinates and retain v2 metadata for GUI round trips."""
    if not isinstance(value, Mapping) or type(value.get("schema_version")) is not int:
        return None
    schema_version = cast(int, value.get("schema_version"))
    expected_keys = (
        {"schema_version", "scopes"}
        if schema_version == 1
        else {
            "schema_version",
            "scopes",
            "custom_ports_by_scope",
            "edge_endpoint_overrides_by_scope",
        }
        if schema_version == 2
        else set()
    )
    if (
        not expected_keys
        or set(value) != expected_keys
        or not isinstance(value.get("scopes"), Mapping)
        or (
            schema_version == 2
            and (
                not isinstance(value.get("custom_ports_by_scope"), Mapping)
                or not isinstance(value.get("edge_endpoint_overrides_by_scope"), Mapping)
            )
        )
    ):
        return None

    entries: dict[tuple[str, str], WorkflowLayoutEntry] = {}
    scopes = value["scopes"]
    for scope_pointer, raw_nodes in scopes.items():
        if not isinstance(scope_pointer, str) or not isinstance(raw_nodes, Mapping):
            return None
        if any(
            isinstance(display_id, str)
            and display_id.startswith("@loop:")
            and display_id.endswith(":start")
            and display_id[len("@loop:") : -len(":start")] in raw_nodes
            for display_id in raw_nodes
        ):
            return None
        for display_id, raw_entry in raw_nodes.items():
            if (
                not isinstance(display_id, str)
                or not isinstance(raw_entry, Mapping)
                or set(raw_entry) - {"x", "y", "shape"}
                or not {"x", "y"} <= set(raw_entry)
            ):
                return None
            x, y = raw_entry.get("x"), raw_entry.get("y")
            if type(x) not in {int, float} or type(y) not in {int, float}:
                return None
            try:
                numeric_x = float(cast(int | float, x))
                numeric_y = float(cast(int | float, y))
            except (OverflowError, ValueError):
                return None
            if (
                not math.isfinite(numeric_x)
                or not math.isfinite(numeric_y)
                or abs(numeric_x) > 10_000_000
                or abs(numeric_y) > 10_000_000
            ):
                return None
            has_shape = "shape" in raw_entry
            shape = raw_entry.get("shape")
            if has_shape and (
                not isinstance(shape, str)
                or shape not in WORKFLOW_NODE_SHAPES
                or display_id.startswith("@scope:")
            ):
                return None
            entries[(scope_pointer, display_id)] = WorkflowLayoutEntry(
                numeric_x,
                numeric_y,
                shape if isinstance(shape, str) else None,
                has_shape,
            )
    return WorkflowLayoutSnapshot(
        entries,
        schema_version,
        value.get("custom_ports_by_scope") if schema_version == 2 else {},
        value.get("edge_endpoint_overrides_by_scope") if schema_version == 2 else {},
    )


def workflow_layout_entry_for_display(
    entries: Mapping[tuple[str, str], _EntryT],
    display_scope: str,
    display_id: str,
    *,
    node_pointer: str | None = None,
    node_scope: str | None = None,
) -> _EntryT | None:
    """Find an exact display entry, with the legacy loop-start key scoped to its owner."""
    entry = entries.get((display_scope, display_id))
    if entry is not None:
        return entry
    if (
        node_pointer is not None
        and node_scope == display_scope
        and display_id == f"@loop:{node_pointer}:start"
    ):
        return entries.get((display_scope, node_pointer))
    return None
