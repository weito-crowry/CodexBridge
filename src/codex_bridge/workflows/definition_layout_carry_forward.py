from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Mapping
from typing import TypeAlias

from .layout_types import WORKFLOW_NODE_SHAPES

_TaskIdentity: TypeAlias = tuple[str, str, str | None]
_ScopeIdentity: TypeAlias = tuple[_TaskIdentity, ...]
_MAX_COORDINATE = 10_000_000


def carry_forward_definition_layout(
    source_layout: Mapping[str, object],
    previous_graph: Mapping[str, object],
    new_graph: Mapping[str, object],
    *,
    previous_nodes_by_scope: Mapping[str, Collection[str]],
    new_nodes_by_scope: Mapping[str, Collection[str]],
) -> dict[str, object]:
    """Copy entries whose semantic task and display-scope identities are unique."""
    source_scopes = source_layout.get("scopes")
    if source_layout.get("schema_version") != 1 or not isinstance(source_scopes, Mapping):
        return {"schema_version": 1, "scopes": {}}

    previous = _GraphIndex(previous_graph)
    current = _GraphIndex(new_graph)
    carried_scopes: dict[str, dict[str, dict[str, object]]] = {}

    for previous_scope, raw_entries in source_scopes.items():
        if (
            not isinstance(previous_scope, str)
            or not isinstance(raw_entries, Mapping)
            or previous_scope not in previous_nodes_by_scope
        ):
            continue
        scope_identity = previous.scope_identities.get(previous_scope)
        if scope_identity is None:
            continue
        previous_matches = previous.scope_pointers_by_identity.get(scope_identity, ())
        new_matches = current.scope_pointers_by_identity.get(scope_identity, ())
        if len(previous_matches) != 1 or previous_matches[0] != previous_scope:
            continue
        if len(new_matches) != 1:
            continue
        new_scope = new_matches[0]
        previous_members = previous_nodes_by_scope[previous_scope]
        new_members = new_nodes_by_scope.get(new_scope)
        if new_members is None:
            continue

        carried_entries: dict[str, dict[str, object]] = {}
        for previous_pointer, raw_entry in raw_entries.items():
            if not isinstance(previous_pointer, str) or previous_pointer not in previous_members:
                continue
            new_pointer = _matching_display_pointer(
                previous_pointer,
                previous_scope,
                new_scope,
                previous,
                current,
                previous_members,
                new_members,
            )
            if new_pointer is None or new_pointer not in new_members:
                continue
            entry = _copy_layout_entry(raw_entry, new_pointer)
            if entry is not None:
                carried_entries[new_pointer] = entry
        if carried_entries:
            carried_scopes[new_scope] = {
                pointer: carried_entries[pointer] for pointer in sorted(carried_entries)
            }

    return {
        "schema_version": 1,
        "scopes": {pointer: carried_scopes[pointer] for pointer in sorted(carried_scopes)},
    }


def _matching_display_pointer(
    previous_pointer: str,
    previous_scope: str,
    new_scope: str,
    previous: _GraphIndex,
    current: _GraphIndex,
    previous_members: Collection[str],
    new_members: Collection[str],
) -> str | None:
    if previous_pointer.startswith("@scope:"):
        for side in ("entry", "exit"):
            if previous_pointer == f"@scope:{previous_scope}:{side}":
                mapped = f"@scope:{new_scope}:{side}"
                return mapped if mapped in new_members else None
        return None

    if previous_pointer.startswith("@loop:"):
        suffix = next(
            (candidate for candidate in (":start", ":end") if previous_pointer.endswith(candidate)),
            None,
        )
        if suffix is None:
            return None
        owner_pointer = previous_pointer[len("@loop:") : -len(suffix)]
        new_owner = _matching_task_pointer(owner_pointer, previous, current)
        if new_owner is None:
            return None
        mapped = f"@loop:{new_owner}{suffix}"
        return mapped if mapped in new_members else None

    new_pointer = _matching_task_pointer(previous_pointer, previous, current)
    if new_pointer is None:
        return None
    previous_start = f"@loop:{previous_pointer}:start"
    if previous_start in previous_members and f"@loop:{new_pointer}:start" not in new_members:
        # A legacy owner pointer represented a loop-start display item.
        return None
    return new_pointer


def _matching_task_pointer(
    previous_pointer: str,
    previous: _GraphIndex,
    current: _GraphIndex,
) -> str | None:
    identity = previous.node_identities.get(previous_pointer)
    if identity is None:
        return None
    previous_matches = previous.node_pointers_by_identity.get(identity, ())
    current_matches = current.node_pointers_by_identity.get(identity, ())
    if len(previous_matches) != 1 or previous_matches[0] != previous_pointer:
        return None
    if len(current_matches) != 1:
        return None
    return current_matches[0]


def _copy_layout_entry(raw_entry: object, target_pointer: str) -> dict[str, object] | None:
    if not isinstance(raw_entry, Mapping):
        return None
    x = raw_entry.get("x")
    y = raw_entry.get("y")
    if not _valid_coordinate(x) or not _valid_coordinate(y):
        return None
    entry: dict[str, object] = {"x": x, "y": y}
    shape = raw_entry.get("shape")
    if (
        "shape" in raw_entry
        and not target_pointer.startswith("@scope:")
        and isinstance(shape, str)
        and shape in WORKFLOW_NODE_SHAPES
    ):
        entry["shape"] = shape
    return entry


def _valid_coordinate(value: object) -> bool:
    if type(value) is int:
        try:
            coordinate = float(value)
        except OverflowError:
            return False
    elif type(value) is float:
        coordinate = value
    else:
        return False
    return math.isfinite(coordinate) and abs(coordinate) <= _MAX_COORDINATE


class _GraphIndex:
    def __init__(self, graph: Mapping[str, object]) -> None:
        raw_nodes = graph.get("nodes")
        raw_scopes = graph.get("scopes")
        if not isinstance(raw_nodes, list) or not isinstance(raw_scopes, list):
            raise ValueError("projected graph is invalid")

        self.nodes_by_pointer: dict[str, Mapping[str, object]] = {}
        for raw_node in raw_nodes:
            if not isinstance(raw_node, Mapping):
                raise ValueError("projected graph node is invalid")
            pointer = raw_node.get("node_id")
            if not isinstance(pointer, str) or not pointer or pointer in self.nodes_by_pointer:
                raise ValueError("projected graph node identity is invalid")
            self.nodes_by_pointer[pointer] = raw_node

        self.scopes_by_pointer: dict[str, Mapping[str, object]] = {}
        for raw_scope in raw_scopes:
            if not isinstance(raw_scope, Mapping):
                raise ValueError("projected graph scope is invalid")
            pointer = raw_scope.get("scope_pointer")
            if not isinstance(pointer, str) or not pointer or pointer in self.scopes_by_pointer:
                raise ValueError("projected graph scope identity is invalid")
            self.scopes_by_pointer[pointer] = raw_scope

        self.scope_identities: dict[str, _ScopeIdentity] = {}
        self.scope_pointers_by_identity: dict[_ScopeIdentity, list[str]] = defaultdict(list)
        for pointer in self.scopes_by_pointer:
            identity = self._scope_identity(pointer, set())
            self.scope_identities[pointer] = identity
            self.scope_pointers_by_identity[identity].append(pointer)

        self.node_identities: dict[str, _ScopeIdentity] = {}
        self.node_pointers_by_identity: dict[_ScopeIdentity, list[str]] = defaultdict(list)
        for pointer, node in self.nodes_by_pointer.items():
            scope_pointer = node.get("parent_scope")
            if not isinstance(scope_pointer, str) or scope_pointer not in self.scope_identities:
                raise ValueError("projected graph node scope is invalid")
            task_identity = self._task_identity(node)
            identity = self.scope_identities[scope_pointer] + (task_identity,)
            self.node_identities[pointer] = identity
            self.node_pointers_by_identity[identity].append(pointer)

    def _scope_identity(self, pointer: str, active: set[str]) -> _ScopeIdentity:
        cached = self.scope_identities.get(pointer)
        if cached is not None:
            return cached
        if pointer in active:
            raise ValueError("projected graph scope ancestry contains a cycle")
        scope = self.scopes_by_pointer.get(pointer)
        if scope is None:
            raise ValueError("projected graph scope ancestry is missing")
        parent_scope = scope.get("parent_scope")
        owner_node = scope.get("owner_node")
        if parent_scope is None:
            if owner_node is not None:
                raise ValueError("projected graph root scope has an owner")
            identity: _ScopeIdentity = ()
        else:
            if not isinstance(parent_scope, str) or not isinstance(owner_node, str):
                raise ValueError("projected graph child scope identity is invalid")
            owner = self.nodes_by_pointer.get(owner_node)
            if owner is None or owner.get("parent_scope") != parent_scope:
                raise ValueError("projected graph child scope owner is invalid")
            identity = self._scope_identity(parent_scope, active | {pointer}) + (
                self._task_identity(owner),
            )
        self.scope_identities[pointer] = identity
        return identity

    @staticmethod
    def _task_identity(node: Mapping[str, object]) -> _TaskIdentity:
        task_name = node.get("task_name")
        operation = node.get("operation")
        if not isinstance(task_name, str) or not isinstance(operation, str):
            raise ValueError("projected graph task identity is invalid")
        return task_name, operation, _effective_loop_mode(node, operation)


def _effective_loop_mode(node: Mapping[str, object], operation: str) -> str | None:
    if operation == "for":
        return "for"
    attributes = node.get("attributes")
    if not isinstance(attributes, Mapping):
        return None
    metadata = attributes.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    loop = metadata.get("codexbridge-loop")
    if not isinstance(loop, Mapping):
        return None
    mode = loop.get("mode")
    return mode if isinstance(mode, str) and mode in {"for", "while", "repeat-until"} else None
