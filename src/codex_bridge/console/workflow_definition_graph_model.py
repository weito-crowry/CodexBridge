from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TypeAlias, cast

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode  # type: ignore[import-untyped]
from yaml.tokens import AliasToken, AnchorToken  # type: ignore[import-untyped]

_MAX_SOURCE_BYTES = 64 * 1024
_MAX_NODES = 256
_MAX_EDGES = 1024
_MAX_SCOPE_DEPTH = 24
_SUPPORTED_TAGS = frozenset(
    {
        "tag:yaml.org,2002:map",
        "tag:yaml.org,2002:seq",
        "tag:yaml.org,2002:str",
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:binary",
        "tag:yaml.org,2002:timestamp",
    }
)
_TASK_OPERATIONS = frozenset({"call", "for", "do", "set", "switch"})
_EDITABLE_SECTIONS = frozenset({"with", "input", "output", "export", "set"})
_STRUCTURAL_FIELDS = frozenset({"do", "for", "switch", "then", "metadata"})
_JSON_SCALAR_TAGS = frozenset(
    {
        "tag:yaml.org,2002:str",
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
    }
)

YamlPathSegment: TypeAlias = str | int


@dataclass(frozen=True, slots=True)
class WorkflowGraphProperty:
    path: tuple[YamlPathSegment, ...]
    fragment: str
    editable: bool
    reason: str | None = None
    start: int | None = None
    end: int | None = None

    @property
    def label(self) -> str:
        return ".".join(str(part) for part in self.path)


@dataclass(frozen=True, slots=True)
class WorkflowGraphNode:
    pointer: str
    name: str
    operation: str
    scope_pointer: str
    order: int
    child_scope: str | None
    loop_mode: str | None
    call_target: str | None
    control_kind: str | None
    properties: tuple[WorkflowGraphProperty, ...]
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class WorkflowGraphScope:
    pointer: str
    parent_pointer: str | None
    owner_node: str | None
    node_pointers: tuple[str, ...]
    loop_mode: str | None = None
    structure_editable: bool = True


@dataclass(frozen=True, slots=True)
class WorkflowGraphEdge:
    source: str
    target: str
    kind: str
    label: str | None = None


@dataclass(frozen=True, slots=True)
class WorkflowDefinitionGraph:
    source_yaml: str
    source_fingerprint: str
    nodes: tuple[WorkflowGraphNode, ...] = ()
    scopes: tuple[WorkflowGraphScope, ...] = ()
    edges: tuple[WorkflowGraphEdge, ...] = ()
    reasons: tuple[str, ...] = ()
    error: str | None = None

    @property
    def editable(self) -> bool:
        return self.error is None

    def node(self, pointer: str) -> WorkflowGraphNode:
        for node in self.nodes:
            if node.pointer == pointer:
                return node
        raise KeyError(pointer)

    def scope(self, pointer: str) -> WorkflowGraphScope:
        for scope in self.scopes:
            if scope.pointer == pointer:
                return scope
        raise KeyError(pointer)


@dataclass(frozen=True, slots=True)
class WorkflowGraphEditResult:
    source: str | None
    error: str | None = None


@dataclass(slots=True)
class _Task:
    node: WorkflowGraphNode
    spec: MappingNode
    child: _MutableScope | None = None


@dataclass(slots=True)
class _MutableScope:
    pointer: str
    parent_pointer: str | None
    owner_node: str | None
    loop_mode: str | None
    tasks: list[_Task]
    structure_editable: bool = True


class _UnsupportedYaml(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def parse_workflow_definition_graph(source_yaml: str) -> WorkflowDefinitionGraph:
    """Read a bounded OWS YAML draft without constructing arbitrary objects."""
    fingerprint = _fingerprint(source_yaml)
    try:
        source_bytes = source_yaml.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return _empty_graph(source_yaml, fingerprint, "invalid_source")
    if len(source_bytes) > _MAX_SOURCE_BYTES:
        return _empty_graph(source_yaml, fingerprint, "source_too_large")
    if not source_yaml.strip():
        return _empty_graph(source_yaml, fingerprint, "empty_source")

    try:
        if any(
            isinstance(token, (AliasToken, AnchorToken))
            for token in yaml.scan(source_yaml, Loader=yaml.SafeLoader)
        ):
            return _empty_graph(source_yaml, fingerprint, "yaml_anchor_alias_unsupported")
        documents = iter(yaml.compose_all(source_yaml, Loader=yaml.SafeLoader))
        root = next(documents, None)
        if root is None or next(documents, None) is not None:
            return _empty_graph(source_yaml, fingerprint, "invalid_yaml")
        if not isinstance(root, MappingNode):
            return _empty_graph(source_yaml, fingerprint, "invalid_definition")
        _validate_node_tree(root)
        task_list = _mapping_value(root, "do")
        if not isinstance(task_list, SequenceNode):
            return _empty_graph(source_yaml, fingerprint, "missing_task_list")
        builder = _GraphBuilder(source_yaml)
        builder.collect_scope(task_list, "/do", None, None, None, 0)
        builder.project_edges()
        if len(builder.nodes) > _MAX_NODES:
            return _empty_graph(source_yaml, fingerprint, "node_limit")
        if len(builder.edges) > _MAX_EDGES:
            return _empty_graph(source_yaml, fingerprint, "edge_limit")
        return WorkflowDefinitionGraph(
            source_yaml=source_yaml,
            source_fingerprint=fingerprint,
            nodes=tuple(builder.nodes),
            scopes=tuple(builder.scopes),
            edges=tuple(builder.edges),
            reasons=tuple(dict.fromkeys(builder.reasons)),
        )
    except _UnsupportedYaml as exc:
        return _empty_graph(source_yaml, fingerprint, exc.reason)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, OverflowError):
        return _empty_graph(source_yaml, fingerprint, "invalid_yaml")


def apply_node_property_fragment(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    property_path: Sequence[YamlPathSegment],
    fragment: str,
    *,
    current_source: str,
) -> WorkflowGraphEditResult:
    """Replace one unambiguous value span while preserving all other source bytes."""
    if current_source != graph.source_yaml:
        return WorkflowGraphEditResult(None, "stale_source")
    try:
        node = graph.node(node_pointer)
    except KeyError:
        return WorkflowGraphEditResult(None, "unknown_node")
    key = tuple(property_path)
    prop = next((item for item in node.properties if item.path == key), None)
    if prop is None:
        return WorkflowGraphEditResult(None, "unknown_property")
    if not prop.editable or prop.start is None or prop.end is None:
        return WorkflowGraphEditResult(None, prop.reason or "read_only_property")
    if not _valid_replacement_fragment(fragment):
        return WorkflowGraphEditResult(None, "unsupported_fragment")

    candidate = current_source[: prop.start] + fragment + current_source[prop.end :]
    updated = parse_workflow_definition_graph(candidate)
    if updated.error is not None:
        return WorkflowGraphEditResult(None, "invalid_candidate")
    property_location = _node_yaml_path(node, key)
    original_root = _compose_root(current_source)
    updated_root = _compose_root(candidate)
    if property_location is None or original_root is None or updated_root is None:
        return WorkflowGraphEditResult(None, "invalid_candidate")
    original_context = _semantic_without_property(original_root, property_location)
    updated_context = _semantic_without_property(updated_root, property_location)
    if original_context is None or original_context != updated_context:
        return WorkflowGraphEditResult(None, "semantic_context_changed")
    if _topology(graph) != _topology(updated):
        return WorkflowGraphEditResult(None, "topology_changed")
    updated_node = next((item for item in updated.nodes if item.pointer == node_pointer), None)
    if updated_node is None or not any(item.path == key for item in updated_node.properties):
        return WorkflowGraphEditResult(None, "property_changed_shape")
    return WorkflowGraphEditResult(candidate)


def _empty_graph(source_yaml: str, fingerprint: str, reason: str) -> WorkflowDefinitionGraph:
    return WorkflowDefinitionGraph(
        source_yaml=source_yaml,
        source_fingerprint=fingerprint,
        reasons=(reason,),
        error=reason,
    )


def _fingerprint(source_yaml: str) -> str:
    return hashlib.sha256(source_yaml.encode("utf-8", errors="replace")).hexdigest()


def _validate_node_tree(root: Node) -> None:
    seen: set[int] = set()

    def visit(node: Node, depth: int) -> None:
        if depth > _MAX_SCOPE_DEPTH * 8:
            raise _UnsupportedYaml("yaml_depth_limit")
        identity = id(node)
        if identity in seen:
            raise _UnsupportedYaml("yaml_alias_unsupported")
        seen.add(identity)
        if node.tag not in _SUPPORTED_TAGS:
            raise _UnsupportedYaml("yaml_tag_unsupported")
        if isinstance(node, MappingNode):
            keys: set[tuple[str, str]] = set()
            for key_node, value_node in node.value:
                if not isinstance(key_node, ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                    raise _UnsupportedYaml("yaml_complex_key_unsupported")
                key = (key_node.tag, key_node.value)
                if key in keys:
                    raise _UnsupportedYaml("yaml_duplicate_key")
                keys.add(key)
                visit(key_node, depth + 1)
                visit(value_node, depth + 1)
        elif isinstance(node, SequenceNode):
            for child in node.value:
                visit(child, depth + 1)

    visit(root, 0)


class _GraphBuilder:
    def __init__(self, source: str) -> None:
        self.source = source
        self.nodes: list[WorkflowGraphNode] = []
        self.scopes: list[WorkflowGraphScope] = []
        self.edges: list[WorkflowGraphEdge] = []
        self.reasons: list[str] = []
        self._mutable_scopes: list[_MutableScope] = []
        self._task_item_count = 0

    def collect_scope(
        self,
        tasks_node: SequenceNode,
        scope_pointer: str,
        parent_pointer: str | None,
        owner_node: str | None,
        loop_mode: str | None,
        depth: int,
    ) -> _MutableScope:
        if depth > _MAX_SCOPE_DEPTH:
            raise _UnsupportedYaml("scope_depth_limit")
        scope = _MutableScope(scope_pointer, parent_pointer, owner_node, loop_mode, [])
        self._mutable_scopes.append(scope)
        seen_names: set[str] = set()
        if not tasks_node.value:
            self.reasons.append("empty_scope")
        for order, item_node in enumerate(tasks_node.value):
            if self._task_item_count >= _MAX_NODES:
                raise _UnsupportedYaml("node_limit")
            self._task_item_count += 1
            if not isinstance(item_node, MappingNode) or len(item_node.value) != 1:
                self.reasons.append("invalid_task_item")
                scope.structure_editable = False
                continue
            name_node, spec_node = item_node.value[0]
            if not isinstance(name_node, ScalarNode) or name_node.tag != "tag:yaml.org,2002:str":
                self.reasons.append("invalid_task_name")
                scope.structure_editable = False
                continue
            if not isinstance(spec_node, MappingNode):
                self.reasons.append("invalid_task_spec")
                scope.structure_editable = False
                continue
            name = name_node.value
            if name in seen_names:
                self.reasons.append("duplicate_task_name")
                scope.structure_editable = False
            seen_names.add(name)
            pointer = f"{scope_pointer}/{order}/{_escape_pointer_segment(name)}"
            operation = _task_operation(spec_node)
            loop_mode_for_node = _loop_mode(spec_node, operation)
            child_tasks = _mapping_value(spec_node, "do")
            child_scope = None
            child_seq: SequenceNode | None = None
            if isinstance(child_tasks, SequenceNode) and (
                operation in {"do", "for"} or loop_mode_for_node in {"while", "repeat-until"}
            ):
                child_scope = f"{pointer}/do"
                child_seq = child_tasks
            call_target = _scalar_text(_mapping_value(spec_node, "call"))
            metadata_node = _mapping_value(spec_node, "metadata")
            display_name_node = _mapping_value(metadata_node, "display_name")
            display_name = (
                cast(str, display_name_node.value)
                if isinstance(display_name_node, ScalarNode)
                and display_name_node.tag == "tag:yaml.org,2002:str"
                else None
            )
            control_kind = None
            if call_target == "codexbridge-loop-control":
                with_node = _mapping_value(spec_node, "with")
                control_kind = _scalar_text(_mapping_value(with_node, "operation"))
            node = WorkflowGraphNode(
                pointer=pointer,
                name=name,
                operation=operation,
                scope_pointer=scope_pointer,
                order=order,
                child_scope=child_scope,
                loop_mode=loop_mode_for_node,
                call_target=call_target,
                control_kind=control_kind,
                properties=tuple(self._properties(spec_node)),
                display_name=display_name,
            )
            task = _Task(node, spec_node)
            scope.tasks.append(task)
            self.nodes.append(node)
            if child_seq is not None and child_scope is not None:
                task.child = self.collect_scope(
                    child_seq,
                    child_scope,
                    scope_pointer,
                    pointer,
                    loop_mode_for_node,
                    depth + 1,
                )
        self.scopes.append(
            WorkflowGraphScope(
                pointer=scope_pointer,
                parent_pointer=parent_pointer,
                owner_node=owner_node,
                node_pointers=tuple(task.node.pointer for task in scope.tasks),
                loop_mode=loop_mode,
                structure_editable=scope.structure_editable,
            )
        )
        return scope

    def _properties(self, spec: MappingNode) -> Iterator[WorkflowGraphProperty]:
        for key_node, value_node in spec.value:
            key = key_node.value if isinstance(key_node, ScalarNode) else ""
            if key not in _EDITABLE_SECTIONS:
                continue
            yield from self._property_values(value_node, (key,))
        metadata = _mapping_value(spec, "metadata")
        loop_marker = _mapping_value(metadata, "codexbridge-loop")
        version = _mapping_value(loop_marker, "version")
        mode = _scalar_text(_mapping_value(loop_marker, "mode"))
        if (
            isinstance(version, ScalarNode)
            and version.tag == "tag:yaml.org,2002:int"
            and version.value == "1"
            and mode in {"while", "repeat-until"}
        ):
            for key in ("condition", "max_iterations"):
                value = _mapping_value(loop_marker, key)
                if isinstance(value, ScalarNode):
                    yield from self._property_values(value, ("metadata", "codexbridge-loop", key))

    def _property_values(
        self, node: Node, path: tuple[YamlPathSegment, ...]
    ) -> Iterator[WorkflowGraphProperty]:
        if isinstance(node, ScalarNode):
            raw = self.source[node.start_mark.index : node.end_mark.index]
            reason = _scalar_span_reason(node, raw)
            yield WorkflowGraphProperty(
                path=path,
                fragment=raw,
                editable=reason is None,
                reason=reason,
                start=node.start_mark.index,
                end=node.end_mark.index,
            )
            return
        if (
            isinstance(node, SequenceNode)
            and node.flow_style
            and _is_json_fragment(self.source[node.start_mark.index : node.end_mark.index])
        ):
            start = node.start_mark.index
            end = node.end_mark.index
            raw = self.source[start:end]
            yield WorkflowGraphProperty(path, raw, True, start=start, end=end)
            return
        if (
            isinstance(node, MappingNode)
            and node.flow_style
            and _is_json_fragment(self.source[node.start_mark.index : node.end_mark.index])
        ):
            start = node.start_mark.index
            end = node.end_mark.index
            raw = self.source[start:end]
            yield WorkflowGraphProperty(path, raw, True, start=start, end=end)
            return
        if isinstance(node, SequenceNode):
            if not node.value:
                yield WorkflowGraphProperty(path, "[]", False, "block_collection_read_only")
                return
            for index, child in enumerate(node.value):
                yield from self._property_values(child, (*path, index))
            return
        if isinstance(node, MappingNode):
            if not node.value:
                yield WorkflowGraphProperty(path, "{}", False, "block_collection_read_only")
                return
            for key_node, child in node.value:
                if not isinstance(key_node, ScalarNode):
                    continue
                yield from self._property_values(child, (*path, key_node.value))
            return
        yield WorkflowGraphProperty(path, "", False, "unsupported_property_value")

    def project_edges(self) -> None:
        for scope in self._mutable_scopes:
            tasks = scope.tasks
            if tasks:
                self._add(f"@scope:{scope.pointer}:entry", tasks[0].node.pointer, "scope_entry")
                if scope.loop_mode in {"for", "while", "repeat-until"}:
                    self._add(
                        tasks[-1].node.pointer,
                        tasks[0].node.pointer,
                        "loop_repeat",
                        "next iteration",
                    )
            for index, task in enumerate(tasks):
                node = task.node
                continuation, continuation_kind = self._continuation(scope, index, _then(task.spec))
                if node.operation == "switch":
                    cases = _mapping_value(task.spec, "switch")
                    defaults = False
                    if isinstance(cases, SequenceNode):
                        for case in cases.value:
                            case_pair = _single_string_pair(case)
                            if case_pair is None:
                                self.reasons.append("invalid_switch_case")
                                continue
                            case_name, case_spec = case_pair
                            target, _kind = self._continuation(
                                scope, index, _then(case_spec, default="continue")
                            )
                            defaults = defaults or _mapping_value(case_spec, "when") is None
                            self._add(node.pointer, target, "branch", case_name)
                    if not defaults:
                        self._add(node.pointer, continuation, "fallthrough", "no match")
                    continue
                if task.child is not None:
                    child = task.child
                    child_entry = f"@scope:{child.pointer}:entry"
                    child_exit = f"@scope:{child.pointer}:exit"
                    if node.loop_mode in {"for", "while", "repeat-until"}:
                        self._add(node.pointer, child_entry, "loop_body")
                        if node.loop_mode != "repeat-until":
                            self._add(node.pointer, continuation, "loop_exit", "zero iterations")
                        if child.tasks:
                            self._add(
                                child_exit,
                                child.tasks[0].node.pointer,
                                "loop_repeat",
                                "until condition is false"
                                if node.loop_mode == "repeat-until"
                                else "repeat",
                            )
                        exit_label = (
                            "until condition or limit"
                            if node.loop_mode == "repeat-until"
                            else _then(task.spec)
                        )
                        self._add(child_exit, continuation, "loop_exit", exit_label)
                    else:
                        self._add(node.pointer, child_entry, "scope_entry")
                        self._add(
                            child_exit,
                            continuation,
                            "scope_return",
                            _then(task.spec),
                        )
                        self._add(node.pointer, continuation, "scope_return", "after child")
                    continue
                self._add(node.pointer, continuation, continuation_kind)

    def _continuation(
        self, scope: _MutableScope, task_index: int, directive: str
    ) -> tuple[str, str]:
        if directive == "exit":
            return f"@scope:{scope.pointer}:exit", "scope_exit"
        if directive == "continue":
            next_index = task_index + 1
            if next_index < len(scope.tasks):
                return scope.tasks[next_index].node.pointer, "sequence"
            return f"@scope:{scope.pointer}:exit", "scope_exit"
        for task in scope.tasks:
            if task.node.name == directive:
                return task.node.pointer, "jump"
        self.reasons.append("unknown_jump_target")
        return f"@scope:{scope.pointer}:exit", "jump_unresolved"

    def _add(self, source: str, target: str, kind: str, label: str | None = None) -> None:
        if len(self.edges) >= _MAX_EDGES:
            raise _UnsupportedYaml("edge_limit")
        self.edges.append(WorkflowGraphEdge(source, target, kind, label))


def _mapping_value(node: Node | None, key: str) -> Node | None:
    if not isinstance(node, MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            return value_node
    return None


def _scalar_text(node: Node | None) -> str | None:
    if isinstance(node, ScalarNode) and node.tag == "tag:yaml.org,2002:str":
        return cast(str, node.value)
    return None


def _task_operation(spec: MappingNode) -> str:
    keys = {cast(str, key.value) for key, _value in spec.value if isinstance(key, ScalarNode)}
    for operation in ("call", "for", "do"):
        if operation in keys:
            return operation
    matches = keys.intersection({"set", "switch"})
    if len(matches) == 1:
        return next(iter(matches))
    return "unsupported"


def _loop_mode(spec: MappingNode, operation: str) -> str | None:
    metadata = _mapping_value(spec, "metadata")
    marker = _mapping_value(metadata, "codexbridge-loop")
    marker_mode = _scalar_text(_mapping_value(marker, "mode"))
    if marker_mode in {"for", "while", "repeat-until"}:
        return marker_mode
    return "for" if operation == "for" else None


def _then(spec: Node, *, default: str = "continue") -> str:
    value = _scalar_text(_mapping_value(spec, "then"))
    return value if value is not None else default


def _single_string_pair(node: Node) -> tuple[str, Node] | None:
    if not isinstance(node, MappingNode) or len(node.value) != 1:
        return None
    key, value = node.value[0]
    if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str":
        return None
    if not isinstance(value, MappingNode):
        return None
    return cast(str, key.value), value


def _escape_pointer_segment(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _scalar_span_reason(node: ScalarNode, raw: str) -> str | None:
    if node.tag not in _JSON_SCALAR_TAGS:
        return "non_json_scalar_read_only"
    if raw.lstrip().startswith(("!", "&", "*")):
        return "yaml_tag_or_anchor_read_only"
    if node.style in {"|", ">"} or "\n" in raw or "\r" in raw:
        return "block_scalar_read_only"
    if "#" in raw:
        return "comment_in_value_span"
    if node.tag == "tag:yaml.org,2002:float" and not _finite_yaml_float(node.value):
        return "non_finite_scalar_read_only"
    return None


def _is_json_fragment(fragment: str) -> bool:
    if "\n" in fragment or "\r" in fragment or "#" in fragment:
        return False
    try:
        value = json.loads(
            fragment,
            object_pairs_hook=_unique_json_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
        )
    except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
        return False
    return _json_value_is_finite(value, 0)


def _valid_replacement_fragment(fragment: str) -> bool:
    if not fragment or "\n" in fragment or "\r" in fragment or "#" in fragment:
        return False
    try:
        documents = iter(yaml.compose_all(fragment, Loader=yaml.SafeLoader))
        node = next(documents, None)
        if node is None or next(documents, None) is not None:
            return False
        _validate_node_tree(node)
        if isinstance(node, ScalarNode):
            return (
                node.tag in _JSON_SCALAR_TAGS
                and node.style not in {"|", ">"}
                and _scalar_span_reason(node, fragment) is None
                and not fragment.lstrip().startswith(("!", "&"))
            )
        return node.flow_style is True and _is_json_fragment(fragment)
    except (yaml.YAMLError, _UnsupportedYaml, RecursionError, ValueError, TypeError):
        return False


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json_value_is_finite(value: object, depth: int) -> bool:
    if depth > _MAX_SCOPE_DEPTH * 8:
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_json_value_is_finite(item, depth + 1) for item in value.values())
    if isinstance(value, list):
        return all(_json_value_is_finite(item, depth + 1) for item in value)
    return True


def _finite_yaml_float(value: str) -> bool:
    try:
        return math.isfinite(float(value.replace("_", "")))
    except ValueError:
        return False


def _topology(graph: WorkflowDefinitionGraph) -> tuple[object, ...]:
    nodes = tuple(
        (
            node.pointer,
            node.name,
            node.operation,
            node.scope_pointer,
            node.child_scope,
            node.loop_mode,
        )
        for node in graph.nodes
    )
    scopes = tuple(
        (scope.pointer, scope.parent_pointer, scope.owner_node, scope.node_pointers)
        for scope in graph.scopes
    )
    edges = tuple((edge.source, edge.target, edge.kind, edge.label) for edge in graph.edges)
    return nodes, scopes, edges


def _node_yaml_path(
    node: WorkflowGraphNode, property_path: tuple[YamlPathSegment, ...]
) -> tuple[YamlPathSegment, ...] | None:
    parts = node.scope_pointer.strip("/").split("/")
    result: list[YamlPathSegment] = []
    index = 0
    while index < len(parts):
        if parts[index] != "do":
            return None
        result.append("do")
        index += 1
        if index == len(parts):
            break
        if index + 1 >= len(parts):
            return None
        try:
            task_order = int(parts[index])
        except ValueError:
            return None
        result.extend((task_order, _unescape_pointer_segment(parts[index + 1])))
        index += 2
    result.extend((node.order, node.name, *property_path))
    return tuple(result)


def _unescape_pointer_segment(value: str) -> str:
    return value.replace("~1", "/").replace("~0", "~")


def _compose_root(source: str) -> Node | None:
    try:
        documents = iter(yaml.compose_all(source, Loader=yaml.SafeLoader))
        root = next(documents, None)
        if root is None or next(documents, None) is not None:
            return None
        _validate_node_tree(root)
        return root
    except (yaml.YAMLError, _UnsupportedYaml, RecursionError, ValueError, TypeError):
        return None


def _semantic_without_property(
    root: Node, excluded_path: tuple[YamlPathSegment, ...]
) -> tuple[object, ...] | None:
    found = False

    def visit(node: Node, path: tuple[YamlPathSegment, ...]) -> object:
        nonlocal found
        if path == excluded_path:
            found = True
            return ("selected-property",)
        if isinstance(node, MappingNode):
            pairs: list[object] = []
            for key_node, value_node in node.value:
                if not isinstance(key_node, ScalarNode):
                    pairs.append(("unsupported-key",))
                    continue
                key = cast(str, key_node.value)
                pairs.append(
                    (
                        (key_node.tag, key),
                        visit(value_node, (*path, key)),
                    )
                )
            return ("mapping", tuple(pairs))
        if isinstance(node, SequenceNode):
            return (
                "sequence",
                tuple(visit(child, (*path, index)) for index, child in enumerate(node.value)),
            )
        if isinstance(node, ScalarNode):
            return ("scalar", node.tag, cast(str, node.value))
        return ("unknown-node", node.tag)

    semantic = visit(root, ())
    return (semantic, excluded_path) if found else None
