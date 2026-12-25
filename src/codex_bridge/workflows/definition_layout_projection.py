from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from .layout_types import WorkflowEdgeSelection, workflow_edge_selection_identities


@dataclass(frozen=True, slots=True)
class WorkflowLoopDisplay:
    pointer: str
    child_scope: str
    mode: str
    expanded: bool
    child_node_ids: tuple[str, ...]


def loop_edge_display_endpoints(
    source: str,
    target: str,
    kind: str,
    loops: Sequence[WorkflowLoopDisplay],
) -> tuple[str, str]:
    """Project raw loop and scope edges onto the endpoint items shown in the graph."""
    projected_source, projected_target = source, target
    for loop in loops:
        start_id = f"@loop:{loop.pointer}:start"
        end_id = f"@loop:{loop.pointer}:end"
        entry_id = f"@scope:{loop.child_scope}:entry"
        exit_id = f"@scope:{loop.child_scope}:exit"

        if kind == "loop_body" and source == loop.pointer:
            projected_source = start_id
            projected_target = (
                loop.child_node_ids[0] if loop.expanded and loop.child_node_ids else end_id
            )
            continue

        is_repeat_edge = kind == "loop_repeat" and (
            source == exit_id
            or (
                loop.expanded
                and loop.child_node_ids
                and source == loop.child_node_ids[-1]
                and target == loop.child_node_ids[0]
            )
        )
        if is_repeat_edge:
            projected_source = end_id
            if not loop.expanded or loop.mode in {"for", "while"}:
                projected_target = start_id
        elif source == exit_id:
            projected_source = end_id

        if target == exit_id:
            projected_target = end_id
        elif target == entry_id:
            projected_target = start_id

    return projected_source, projected_target


def definition_layout_edge_display_endpoints_by_scope(
    graph: Mapping[str, object],
) -> dict[str, dict[str, tuple[tuple[str, str], ...]]]:
    """Return only renderer-visible raw edges and their possible displayed endpoints.

    A scope's stored edge identity remains the raw edge key. Endpoint pairs include the
    fully expanded view and each single-loop collapsed view because expansion is a
    transient renderer state while layout overrides are persisted per scope.
    """
    raw_scopes = graph.get("scopes")
    raw_nodes = graph.get("nodes")
    raw_edges = graph.get("edges")
    if not isinstance(raw_scopes, list) or not isinstance(raw_nodes, list):
        raise ValueError("projected graph is invalid")
    if not isinstance(raw_edges, list):
        raise ValueError("projected graph edges are invalid")

    scopes: dict[str, Mapping[str, object]] = {}
    for raw_scope in raw_scopes:
        if not isinstance(raw_scope, Mapping):
            raise ValueError("projected graph scope is invalid")
        pointer = raw_scope.get("scope_pointer")
        if not isinstance(pointer, str) or not pointer or pointer in scopes:
            raise ValueError("projected graph scope identity is invalid")
        scopes[pointer] = cast(Mapping[str, object], raw_scope)

    nodes: dict[str, Mapping[str, object]] = {}
    direct_nodes: dict[str, list[str]] = {pointer: [] for pointer in scopes}
    for raw_node in raw_nodes:
        if not isinstance(raw_node, Mapping):
            raise ValueError("projected graph node is invalid")
        pointer = raw_node.get("node_id")
        scope_pointer = raw_node.get("parent_scope")
        if (
            not isinstance(pointer, str)
            or not pointer
            or pointer in nodes
            or not isinstance(scope_pointer, str)
            or scope_pointer not in scopes
        ):
            raise ValueError("projected graph node identity is invalid")
        nodes[pointer] = cast(Mapping[str, object], raw_node)
        direct_nodes[scope_pointer].append(pointer)

    loop_children: dict[tuple[str, str], str] = {}
    for child_scope, scope in scopes.items():
        parent_scope = scope.get("parent_scope")
        owner_node = scope.get("owner_node")
        if parent_scope is None and owner_node is None:
            continue
        if (
            not isinstance(parent_scope, str)
            or parent_scope not in scopes
            or not isinstance(owner_node, str)
            or owner_node not in direct_nodes[parent_scope]
        ):
            raise ValueError("projected graph child scope identity is invalid")
        if _loop_mode(nodes[owner_node]) is not None:
            identity = (parent_scope, owner_node)
            if identity in loop_children:
                raise ValueError("projected graph loop scope is duplicated")
            loop_children[identity] = child_scope

    edge_values: list[tuple[str, str, str, str]] = []
    for raw_edge in raw_edges:
        if not isinstance(raw_edge, Mapping):
            raise ValueError("projected graph edge is invalid")
        source = raw_edge.get("source")
        target = raw_edge.get("target")
        kind = raw_edge.get("kind")
        label = raw_edge.get("label", "")
        if label is None:
            label = ""
        if not all(isinstance(value, str) for value in (source, target, kind, label)):
            raise ValueError("projected graph edge identity is invalid")
        edge_values.append(
            (cast(str, source), cast(str, target), cast(str, kind), cast(str, label))
        )
    edge_identities = workflow_edge_selection_identities(edge_values)

    def collect_loop_owners(scope_pointer: str, active: set[str]) -> list[str]:
        if scope_pointer in active:
            raise ValueError("projected graph scope ancestry contains a cycle")
        owners: list[str] = []
        for pointer in direct_nodes[scope_pointer]:
            child_scope = loop_children.get((scope_pointer, pointer))
            if child_scope is None:
                continue
            owners.append(pointer)
            owners.extend(collect_loop_owners(child_scope, active | {scope_pointer}))
        return owners

    def render_configuration(
        root_scope: str,
        collapsed_owner: str | None,
    ) -> dict[str, tuple[WorkflowEdgeSelection, tuple[str, str]]]:
        visible_ids: dict[str, str] = {}
        loops: list[WorkflowLoopDisplay] = []
        expanded_scopes: set[str] = set()

        def add_scope(scope_pointer: str) -> None:
            for pointer in direct_nodes[scope_pointer]:
                child_scope = loop_children.get((scope_pointer, pointer))
                if child_scope is None:
                    visible_ids[pointer] = pointer
                    continue
                start_id = f"@loop:{pointer}:start"
                end_id = f"@loop:{pointer}:end"
                expanded = pointer != collapsed_owner
                visible_ids[pointer] = start_id
                visible_ids[start_id] = start_id
                visible_ids[end_id] = end_id
                loops.append(
                    WorkflowLoopDisplay(
                        pointer,
                        child_scope,
                        cast(str, _loop_mode(nodes[pointer])),
                        expanded,
                        tuple(direct_nodes[child_scope]),
                    )
                )
                if expanded:
                    expanded_scopes.add(child_scope)
                    add_scope(child_scope)

        add_scope(root_scope)
        root_nodes = direct_nodes[root_scope]
        if root_nodes:
            entry = scopes[root_scope].get("entry_node")
            exit_node = scopes[root_scope].get("exit_node")
            if isinstance(entry, str) and isinstance(exit_node, str):
                visible_ids[entry] = entry
                visible_ids[exit_node] = exit_node

        result: dict[str, tuple[WorkflowEdgeSelection, tuple[str, str]]] = {}
        switch_sources = {
            pointer for pointer, node in nodes.items() if node.get("operation") == "switch"
        }
        for selection in edge_identities:
            source_id, target_id = loop_edge_display_endpoints(
                selection.source,
                selection.target,
                selection.kind,
                loops,
            )
            if (
                selection.kind in {"branch", "fallthrough"}
                and selection.source in switch_sources
                and (source_id not in visible_ids or target_id not in visible_ids)
            ):
                continue
            if selection.kind == "scope_entry" and any(
                source_id == f"@scope:{child_scope}:entry" for child_scope in expanded_scopes
            ):
                continue
            source_display = visible_ids.get(source_id)
            target_display = visible_ids.get(target_id)
            if source_display is None or target_display is None:
                continue
            result[selection.canonical_key] = (
                selection,
                (source_display, target_display),
            )
        return result

    endpoints_by_scope: dict[str, dict[str, set[tuple[str, str]]]] = {
        scope_pointer: {} for scope_pointer in scopes
    }
    for scope_pointer in scopes:
        owner_order = collect_loop_owners(scope_pointer, set())
        configurations = [None, *owner_order]
        for collapsed_owner in configurations:
            rendered = render_configuration(scope_pointer, collapsed_owner)
            for edge_key, (_selection, endpoints) in rendered.items():
                endpoints_by_scope[scope_pointer].setdefault(edge_key, set()).add(endpoints)

    return {
        scope_pointer: {
            edge_key: tuple(sorted(endpoints)) for edge_key, endpoints in sorted(edges.items())
        }
        for scope_pointer, edges in endpoints_by_scope.items()
    }


def _loop_mode(node: Mapping[str, object]) -> str | None:
    operation = node.get("operation")
    if operation == "for":
        return "for"
    attributes = node.get("attributes")
    metadata = attributes.get("metadata") if isinstance(attributes, Mapping) else None
    loop = metadata.get("codexbridge-loop") if isinstance(metadata, Mapping) else None
    mode = loop.get("mode") if isinstance(loop, Mapping) else None
    return mode if mode in {"for", "while", "repeat-until"} else None
