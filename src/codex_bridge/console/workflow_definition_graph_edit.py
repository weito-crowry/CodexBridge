from __future__ import annotations

import json
import re
import textwrap
from dataclasses import dataclass
from typing import Any, cast

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode  # type: ignore[import-untyped]
from yaml.tokens import AliasToken, AnchorToken  # type: ignore[import-untyped]

from .workflow_definition_graph_model import (
    _MAX_NODES,
    _MAX_SCOPE_DEPTH,
    WorkflowDefinitionGraph,
    _escape_pointer_segment,
    _mapping_value,
    _validate_node_tree,
    parse_workflow_definition_graph,
)

_MAX_SOURCE_BYTES = 64 * 1024
_TASK_NAME_CONTROLS = re.compile(r"[\x00-\x1f\x7f]")
_SUPPORTED_DIRECTIVES = frozenset({"continue", "exit"})


def default_call_arguments_yaml(call_target: str) -> str:
    """Return a small existing-contract-shaped starting map for a call target."""
    templates = {
        "codex-job": 'prompt: "Replace this with the Codex job prompt."\n',
        "codexbridge-agent": (
            "provider: codex\n"
            "target: default\n"
            "session: {mode: new}\n"
            "# options.cwd: new threadの作業フォルダ。省略時はWorkflow workspace。\n"
            "# 固定絶対パスまたはstrict式を指定できます。continueは既存threadのcwdを使います。\n"
            '# options: {cwd: "${ .worktree_path }"}\n'
            'prompt: "Replace this with the Agent prompt."\n'
            "response:\n"
            "  format: json\n"
            "  schema:\n"
            "    type: object\n"
            "    properties: {}\n"
            "    additionalProperties: true\n"
        ),
        "codexbridge-variable": (
            "operation: assign\n"
            "declaration_id: replace-with-contract-declaration-id\n"
            "scope: workflow\n"
            "value: 0\n"
        ),
        "codexbridge-git": (
            "# Git operations: fetch(remote), inspect_branch(remote, branch_ref),\n"
            "# create_branch(branch_ref, base_oid), switch_branch(branch_ref, expected_head).\n"
            "operation: observe\nbase_commit: null\n"
        ),
        "codexbridge-command": (
            "# argv\u306f\u5f15\u6570\u914d\u5217\u3067\u6307\u5b9a\u3057\u3001"
            "\u30b7\u30a7\u30eb\u6587\u5b57\u5217\u306b\u306f\u3057\u307e\u305b\u3093\u3002\n"
            "# cwd\u7701\u7565\u6642\u306f\u56fa\u5b9aworkspace\u3092\u4f7f\u3044\u3001"
            "\u660e\u793acwd\u3082\u8a31\u53ef\u6e08\u307froot\u5185\u306b\u9650\u5b9a\u3057\u307e\u3059\u3002\n"
            "# env\u4e0a\u66f8\u304d\u306f\u672a\u5bfe\u5fdc\u3067\u3059\u3002stdout/stderr\u306f"
            "\u5404stream\u3054\u3068\u306b\u4e0a\u9650\u3092\u9069\u7528\u3057\u307e\u3059\u3002\n"
            'operation: execute\nargv: ["powershell", "-NoProfile", "-Command", "Get-Location"]\n'
            "timeout_seconds: 60\noutput_limit_bytes: 4096\n"
        ),
    }
    return templates.get(call_target, "{}\n")


@dataclass(frozen=True, slots=True)
class WorkflowGraphStructureEdit:
    source: str | None
    selected_pointer: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class WorkflowGraphSwitchCase:
    index: int
    name: str
    when_expression: str | None
    target: str | None
    is_default: bool


@dataclass(slots=True)
class _TaskRef:
    index: int
    name: str
    item: MappingNode
    name_node: ScalarNode
    spec: MappingNode
    block_start: int
    block_end: int


@dataclass(slots=True)
class _ScopeRef:
    pointer: str
    yaml_path: tuple[str | int, ...]
    sequence: SequenceNode
    sequence_key: ScalarNode
    tasks: list[_TaskRef]


@dataclass(slots=True)
class _CaseRef:
    index: int
    name: str
    item: MappingNode
    name_node: ScalarNode
    spec: MappingNode
    when_node: Node | None
    then_node: Node | None


def build_task_fragment(
    name: str,
    template: str,
    *,
    call_target: str = "mock-job",
    call_arguments_yaml: str | None = None,
    definition_id: str = "00000000-0000-4000-8000-000000000001",
    revision: int = 1,
    loop_is_d5: bool = False,
    raw_spec_yaml: str | None = None,
) -> str:
    """Build one new block-sequence task fragment; never serializes an existing draft."""
    _require_task_name(name)
    if template == "raw":
        if not isinstance(raw_spec_yaml, str) or not raw_spec_yaml.strip():
            raise ValueError("raw_task_spec_required")
        spec_source = textwrap.dedent(raw_spec_yaml.strip("\r\n"))
        spec_root = _compose(spec_source)
        if not isinstance(spec_root, MappingNode) or not spec_root.value:
            raise ValueError("invalid_task_spec_fragment")
        fragment = f"- {_dump_scalar(name)}:\n" + textwrap.indent(spec_source, "    ") + "\n"
        _parse_task_fragment(fragment)
        return fragment

    body = {"nested-step": {"set": "${ null }"}}
    if template == "set":
        spec: dict[str, Any] = {"set": "${ null }"}
    elif template == "call":
        spec = {"call": call_target}
        if call_target == "mock-job":
            spec["with"] = {"operation": "process", "payload": {}, "duration_ms": 0}
        else:
            arguments = _load_safe_yaml_value(
                call_arguments_yaml
                if call_arguments_yaml is not None
                else default_call_arguments_yaml(call_target)
            )
            if not isinstance(arguments, dict):
                raise ValueError("call_arguments_must_be_map")
            spec["with"] = arguments
    elif template == "child-workflow":
        if type(revision) is not int or revision < 1:
            raise ValueError("invalid_child_revision")
        if not _canonical_uuid(definition_id):
            raise ValueError("invalid_child_definition_id")
        spec = {
            "call": "codexbridge-workflow",
            "with": {"definition_id": definition_id, "revision": revision, "input": {}},
        }
    elif template == "do":
        spec = {"do": [body]}
    elif template == "for":
        spec = {
            "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
            "for": {"in": "${ [] }"},
            "do": [body],
        }
    elif template == "switch":
        spec = {"switch": [{"default": {"then": "exit"}}]}
    elif template in {"while", "repeat-until"}:
        marker: dict[str, Any] = {
            "version": 1,
            "mode": template,
            "condition": "${ false }" if template == "while" else "${ true }",
            "max_iterations": 1,
        }
        spec = {"metadata": {"codexbridge-loop": marker}, "do": [body]}
    elif template in {"break", "continue"}:
        if not loop_is_d5:
            raise ValueError("loop_control_requires_d5_loop")
        spec = {"call": "codexbridge-loop-control", "with": {"operation": template}}
    else:
        raise ValueError("unknown_task_template")
    rendered = cast(
        str,
        yaml.safe_dump(
            [{name: spec}],
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
            indent=2,
        ),
    )
    _parse_task_fragment(rendered)
    return rendered


def add_graph_task(
    graph: WorkflowDefinitionGraph,
    scope_pointer: str,
    task_fragment: str,
    *,
    after_node_pointer: str | None,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    scope = _resolve_scope(graph, context.root, scope_pointer)
    if isinstance(scope, WorkflowGraphStructureEdit):
        return scope
    new_item = _parse_task_fragment(task_fragment)
    if new_item is None:
        return _error("invalid_task_fragment")
    task_pair = _task_pair(new_item)
    if task_pair is None:
        return _error("invalid_task_fragment")
    name_node, _spec = task_pair
    name = cast(str, name_node.value)
    try:
        _require_task_name(name)
    except ValueError as exc:
        return _error(str(exc))
    if any(task.name == name for task in scope.tasks):
        return _error("duplicate_task_name")
    if len(graph.nodes) >= _MAX_NODES or _task_count(context.root) >= _MAX_NODES:
        return _error("node_limit")

    if after_node_pointer is None:
        insert_index = 0 if not scope.tasks else len(scope.tasks)
    else:
        after = _task_from_pointer(graph, context.root, after_node_pointer)
        if isinstance(after, WorkflowGraphStructureEdit):
            return after
        if after[0].pointer != scope_pointer:
            return _error("scope_mismatch")
        insert_index = after[1].index + 1

    patch = _insert_sequence_item(current_source, scope, insert_index, task_fragment)
    if patch is None:
        return _error(
            "flow_sequence_read_only" if scope.sequence.flow_style else "comment_boundary_ambiguous"
        )
    candidate = _apply_patch(current_source, patch)
    expected = _sequence_insert(
        context.semantic,
        scope.yaml_path,
        insert_index,
        _semantic(new_item),
    )
    selected_pointer = f"{scope_pointer}/{insert_index}/{_escape_pointer_segment(name)}"
    return _finish(graph, candidate, expected, selected_pointer)


def delete_graph_task(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, task_path = resolved
    if _has_explicit_reference(scope, task.name):
        return _error("task_is_referenced")
    patch = _remove_sequence_item(current_source, scope, task.index)
    if patch is None:
        return _error("comment_boundary_ambiguous")
    candidate = _apply_patch(current_source, patch)
    expected = _sequence_remove(context.semantic, scope.yaml_path, task.index)
    remaining = [item for item in scope.tasks if item.index != task.index]
    selected = remaining[min(task.index, len(remaining) - 1)] if remaining else None
    selected_pointer = (
        f"{scope.pointer}/{selected.index if selected.index < task.index else selected.index - 1}/"
        f"{_escape_pointer_segment(selected.name)}"
        if selected is not None
        else scope.pointer
    )
    del task_path
    return _finish(graph, candidate, expected, selected_pointer)


def move_graph_task(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    direction: str,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, _task_path = resolved
    if direction not in {"up", "down"}:
        return _error("invalid_move_direction")
    target_index = task.index - 1 if direction == "up" else task.index + 1
    if not 0 <= target_index < len(scope.tasks):
        return _error("scope_boundary")
    left_index, right_index = sorted((task.index, target_index))
    left = scope.tasks[left_index]
    right = scope.tasks[right_index]
    gap = current_source[left.block_end : right.block_start]
    if _ambiguous_gap(gap):
        return _error("comment_boundary_ambiguous")
    left_block = current_source[left.block_start : left.block_end]
    right_block = current_source[right.block_start : right.block_end]
    replacement = right_block + gap + left_block
    patch = (left.block_start, right.block_end, replacement)
    expected = _sequence_swap(context.semantic, scope.yaml_path, left_index, right_index)
    selected_index = target_index
    selected_pointer = f"{scope.pointer}/{selected_index}/{_escape_pointer_segment(task.name)}"
    return _finish(graph, _apply_patch(current_source, patch), expected, selected_pointer)


def rename_graph_task(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    new_name: str,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, task_path = resolved
    try:
        _require_task_name(new_name)
    except ValueError as exc:
        return _error(str(exc))
    if new_name != task.name and any(item.name == new_name for item in scope.tasks):
        return _error("duplicate_task_name")
    if new_name == task.name:
        return WorkflowGraphStructureEdit(current_source, node_pointer)

    replacements: list[tuple[int, int, str]] = [
        (task.name_node.start_mark.index, task.name_node.end_mark.index, _dump_scalar(new_name))
    ]
    reference_paths = _explicit_reference_paths(scope, task.name)
    expected = _rename_sequence_key(context.semantic, scope.yaml_path, task.index, new_name)
    for path, target_node in reference_paths:
        replacements.append(
            (target_node.start_mark.index, target_node.end_mark.index, _dump_scalar(new_name))
        )
        expected = _semantic_set(expected, path, _semantic_scalar(new_name))
    candidate = _apply_patches(current_source, replacements)
    selected_pointer = f"{scope.pointer}/{task.index}/{_escape_pointer_segment(new_name)}"
    return _finish(graph, candidate, expected, selected_pointer)


def set_graph_display_name(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    display_name: str | None,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    """Set or remove only metadata.display_name using local YAML source patches."""
    if display_name is not None and type(display_name) is not str:
        return _error("invalid_display_name")
    value = display_name if isinstance(display_name, str) and display_name.strip() else None
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    _scope, task, task_path = resolved

    if _mapping_pair_count(task.spec, "metadata") > 1:
        return _error("task_metadata_ambiguous")
    metadata = _mapping_value(task.spec, "metadata")
    if metadata is not None and not isinstance(metadata, MappingNode):
        return _error("task_metadata_unavailable")
    if not isinstance(metadata, MappingNode):
        if value is None:
            return WorkflowGraphStructureEdit(current_source, node_pointer)
        metadata_source = "{display_name: " + _dump_scalar(value) + "}"
        patch = _insert_mapping_value_source(
            current_source,
            task.spec,
            "metadata",
            metadata_source,
        )
        if patch is None:
            return _error("task_metadata_read_only")
        expected_metadata = (
            "mapping",
            ((_semantic_scalar("display_name"), _semantic_scalar(value)),),
        )
        expected = _semantic_map_append(context.semantic, task_path, "metadata", expected_metadata)
        return _finish(graph, _apply_patch(current_source, patch), expected, node_pointer)

    display_pair_count = _mapping_pair_count(metadata, "display_name")
    if display_pair_count > 1:
        return _error("task_display_name_ambiguous")
    display_node = _mapping_value(metadata, "display_name")
    metadata_path = (*task_path, "metadata")
    if value is None:
        if display_pair_count == 0:
            return WorkflowGraphStructureEdit(current_source, node_pointer)
        if len(metadata.value) == 1:
            patch = _remove_mapping_pair_local(current_source, task.spec, "metadata")
            if patch is None:
                return _error("task_metadata_read_only")
            expected = _semantic_map_remove(context.semantic, task_path, "metadata")
        else:
            patch = _remove_mapping_pair_local(current_source, metadata, "display_name")
            if patch is None:
                return _error("task_display_name_read_only")
            expected = _semantic_map_remove(context.semantic, metadata_path, "display_name")
        return _finish(graph, _apply_patch(current_source, patch), expected, node_pointer)

    if display_node is None:
        patch = _insert_mapping_value_source(
            current_source,
            metadata,
            "display_name",
            _dump_scalar(value),
        )
        if patch is None:
            return _error("task_display_name_read_only")
        expected = _semantic_map_append(
            context.semantic,
            metadata_path,
            "display_name",
            _semantic_scalar(value),
        )
    elif isinstance(display_node, ScalarNode):
        if display_node.tag == "tag:yaml.org,2002:str" and display_node.value == value:
            return WorkflowGraphStructureEdit(current_source, node_pointer)
        patch = (
            display_node.start_mark.index,
            display_node.end_mark.index,
            _dump_scalar(value),
        )
        expected = _semantic_set(
            context.semantic,
            (*metadata_path, "display_name"),
            _semantic_scalar(value),
        )
    else:
        return _error("task_display_name_read_only")
    return _finish(graph, _apply_patch(current_source, patch), expected, node_pointer)


def get_graph_continuation(
    graph: WorkflowDefinitionGraph, node_pointer: str, *, current_source: str
) -> str | None:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return None
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return None
    _scope, task, _path = resolved
    if _mapping_value(task.spec, "switch") is not None:
        return None
    then_node = _mapping_value(task.spec, "then")
    if isinstance(then_node, ScalarNode) and then_node.tag == "tag:yaml.org,2002:str":
        return cast(str, then_node.value)
    return "continue"


def graph_scope_is_complete(
    graph: WorkflowDefinitionGraph, scope_pointer: str, *, current_source: str
) -> bool:
    if current_source != graph.source_yaml or graph.error is not None:
        return False
    try:
        return graph.scope(scope_pointer).structure_editable
    except KeyError:
        return False


def scope_has_d5_loop_control(
    graph: WorkflowDefinitionGraph, scope_pointer: str, *, current_source: str
) -> bool:
    """Return whether the nearest enclosing loop has the existing D5 marker."""
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return False
    try:
        scope_record = graph.scope(scope_pointer)
    except KeyError:
        return False
    while scope_record.parent_pointer is not None:
        if scope_record.loop_mode is not None and scope_record.owner_node is not None:
            resolved = _task_from_pointer(graph, context.root, scope_record.owner_node)
            if isinstance(resolved, WorkflowGraphStructureEdit):
                return False
            _parent, owner, _path = resolved
            metadata = _mapping_value(owner.spec, "metadata")
            marker = _mapping_value(metadata, "codexbridge-loop")
            version = _mapping_value(marker, "version")
            mode = _mapping_value(marker, "mode")
            return (
                isinstance(version, ScalarNode)
                and version.tag == "tag:yaml.org,2002:int"
                and version.value == "1"
                and isinstance(mode, ScalarNode)
                and mode.tag == "tag:yaml.org,2002:str"
                and mode.value in {"for", "while", "repeat-until"}
            )
        try:
            scope_record = graph.scope(scope_record.parent_pointer)
        except KeyError:
            return False
    return False


def set_graph_continuation(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    directive: str,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, task_path = resolved
    if _mapping_value(task.spec, "switch") is not None:
        return _error("switch_uses_case_targets")
    if not _valid_target(directive, scope):
        return _error("unknown_continuation_target")
    current_directive = get_graph_continuation(graph, node_pointer, current_source=current_source)
    if current_directive == directive:
        return WorkflowGraphStructureEdit(current_source, node_pointer)
    then_node = _mapping_value(task.spec, "then")
    replacement = _dump_scalar(directive)
    expected = _semantic_scalar(directive)
    if then_node is not None:
        if not isinstance(then_node, ScalarNode):
            return _error("continuation_read_only")
        patch = (
            then_node.start_mark.index,
            then_node.end_mark.index,
            replacement,
        )
        expected_root = _semantic_set(context.semantic, (*task_path, "then"), expected)
    else:
        insertion = _insert_mapping_pair(current_source, task.spec, "then", directive)
        if insertion is None:
            return _error("continuation_read_only")
        patch = insertion
        expected_root = _semantic_map_append(context.semantic, (*task_path,), "then", expected)
    if _apply_patch(current_source, patch) == current_source:
        return WorkflowGraphStructureEdit(current_source, node_pointer)
    return _finish(graph, _apply_patch(current_source, patch), expected_root, node_pointer)


def set_graph_terminal_message(
    graph: WorkflowDefinitionGraph,
    settings: dict[str, Any] | None,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    """Set or remove the root terminal-message metadata with local YAML edits."""
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    selected_pointer = "@scope:/do:exit"
    document = _mapping_value(context.root, "document")
    if not isinstance(document, MappingNode):
        return _error("document_metadata_unavailable")
    document_matches = _mapping_pair_count(context.root, "document")
    if document_matches != 1:
        return _error("document_metadata_ambiguous")
    if _mapping_pair_count(document, "metadata") > 1:
        return _error("document_metadata_ambiguous")

    metadata = _mapping_value(document, "metadata")
    if metadata is not None and not isinstance(metadata, MappingNode):
        return _error("document_metadata_unavailable")
    if (
        isinstance(metadata, MappingNode)
        and _mapping_pair_count(metadata, "codexbridge-terminal-message") > 1
    ):
        return _error("terminal_message_ambiguous")
    terminal_value = (
        _mapping_value(metadata, "codexbridge-terminal-message")
        if isinstance(metadata, MappingNode)
        else None
    )

    if settings is None:
        if terminal_value is None:
            return WorkflowGraphStructureEdit(current_source, selected_pointer)
        if not isinstance(metadata, MappingNode):
            return _error("document_metadata_unavailable")
        if len(metadata.value) > 1:
            patch = _remove_mapping_pair_local(
                current_source, metadata, "codexbridge-terminal-message"
            )
            if patch is None:
                return _error("terminal_message_read_only")
            expected = _semantic_map_remove(
                context.semantic, ("document", "metadata"), "codexbridge-terminal-message"
            )
        else:
            patch = _remove_mapping_pair_local(current_source, document, "metadata")
            if patch is None:
                return _error("terminal_message_read_only")
            expected = _semantic_map_remove(context.semantic, ("document",), "metadata")
        return _finish(
            graph,
            _apply_patch(current_source, patch),
            expected,
            selected_pointer,
        )

    try:
        from ..workflows.terminal_message import validate_terminal_message_settings

        validate_terminal_message_settings(settings)
        encoded = json.dumps(settings, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except Exception as error:
        code = getattr(error, "code", None)
        return _error(code if isinstance(code, str) else "invalid_terminal_message")

    desired_root = _compose(encoded)
    if not isinstance(desired_root, MappingNode):
        return _error("invalid_terminal_message")
    if not isinstance(metadata, MappingNode):
        if document.flow_style:
            metadata_source = '{"codexbridge-terminal-message": ' + encoded + "}"
        elif document.value:
            metadata_source = (
                "\n"
                + " " * (document.value[0][0].start_mark.column + 2)
                + "codexbridge-terminal-message: "
                + encoded
            )
        else:
            return _error("document_metadata_unavailable")
        patch = _insert_mapping_value_source(
            current_source,
            document,
            "metadata",
            metadata_source,
        )
        if patch is None:
            return _error("terminal_message_read_only")
        expected = _semantic_map_append(
            context.semantic,
            ("document",),
            "metadata",
            (
                "mapping",
                ((_semantic_scalar("codexbridge-terminal-message"), _semantic(desired_root)),),
            ),
        )
        candidate = _apply_patch(current_source, patch)
        return _finish(graph, candidate, expected, selected_pointer)

    if terminal_value is None:
        patch = _insert_mapping_value_source(
            current_source,
            metadata,
            "codexbridge-terminal-message",
            encoded,
        )
        if patch is None:
            return _error("terminal_message_read_only")
        expected = _semantic_map_append(
            context.semantic,
            ("document", "metadata"),
            "codexbridge-terminal-message",
            _semantic(desired_root),
        )
        return _finish(
            graph,
            _apply_patch(current_source, patch),
            expected,
            selected_pointer,
        )

    if len(metadata.value) == 0:
        return _error("terminal_message_unavailable")
    current_config = terminal_value if isinstance(terminal_value, MappingNode) else None
    desired_fields = {
        cast(str, key.value): value
        for key, value in desired_root.value
        if isinstance(key, ScalarNode)
    }
    if current_config is not None:
        existing_fields = {
            cast(str, key.value): value
            for key, value in current_config.value
            if isinstance(key, ScalarNode)
        }
        if set(existing_fields) == {"version", "template", "bindings"} and len(
            existing_fields
        ) == len(current_config.value):
            patches: list[tuple[int, int, str]] = []
            expected = context.semantic
            for key in ("version", "template", "bindings"):
                existing_value = existing_fields[key]
                desired_value = desired_fields[key]
                if _semantic(existing_value) == _semantic(desired_value):
                    continue
                replacement = json.dumps(
                    settings[key], ensure_ascii=False, allow_nan=False, separators=(",", ":")
                )
                patches.append(
                    (existing_value.start_mark.index, existing_value.end_mark.index, replacement)
                )
                expected = _semantic_set(
                    expected,
                    ("document", "metadata", "codexbridge-terminal-message", key),
                    _semantic(desired_value),
                )
            if not patches:
                return WorkflowGraphStructureEdit(current_source, selected_pointer)
            return _finish(
                graph,
                _apply_patches(current_source, patches),
                expected,
                selected_pointer,
            )

    patch = (
        terminal_value.start_mark.index,
        terminal_value.end_mark.index,
        encoded,
    )
    expected = _semantic_set(
        context.semantic,
        ("document", "metadata", "codexbridge-terminal-message"),
        _semantic(desired_root),
    )
    return _finish(
        graph,
        _apply_patch(current_source, patch),
        expected,
        selected_pointer,
    )


def terminal_message_editor_source(
    graph: WorkflowDefinitionGraph, *, current_source: str
) -> tuple[str, str, bool] | WorkflowGraphStructureEdit:
    """Read editable values while leaving the source YAML untouched."""
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    document = _mapping_value(context.root, "document")
    metadata = _mapping_value(document, "metadata") if isinstance(document, MappingNode) else None
    settings = (
        _mapping_value(metadata, "codexbridge-terminal-message")
        if isinstance(metadata, MappingNode)
        else None
    )
    if settings is None:
        return "", "{}\n", False
    if not isinstance(settings, MappingNode):
        return "", "{}\n", True
    template_node = _mapping_value(settings, "template")
    template = (
        cast(str, template_node.value)
        if isinstance(template_node, ScalarNode) and template_node.tag == "tag:yaml.org,2002:str"
        else ""
    )
    bindings_node = _mapping_value(settings, "bindings")
    if bindings_node is None:
        bindings = "{}\n"
    else:
        bindings = current_source[bindings_node.start_mark.index : bindings_node.end_mark.index]
    return template, bindings, True


def list_switch_cases(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    *,
    current_source: str,
) -> tuple[WorkflowGraphSwitchCase, ...]:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return ()
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return ()
    _scope, task, _path = resolved
    cases = _switch_case_refs(task.spec)
    if cases is None:
        return ()
    return tuple(
        WorkflowGraphSwitchCase(
            case.index,
            case.name,
            cast(str, case.when_node.value)
            if isinstance(case.when_node, ScalarNode)
            and case.when_node.tag == "tag:yaml.org,2002:str"
            else None,
            cast(str, case.then_node.value)
            if isinstance(case.then_node, ScalarNode)
            and case.then_node.tag == "tag:yaml.org,2002:str"
            else None,
            case.when_node is None,
        )
        for case in cases
    )


def edit_switch_case(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    case_index: int,
    *,
    when_expression: str | None,
    target: str,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, task_path = resolved
    cases = _switch_case_refs(task.spec)
    if cases is None or not 0 <= case_index < len(cases):
        return _error("switch_case_not_found")
    case = cases[case_index]
    if not _valid_target(target, scope):
        return _error("unknown_continuation_target")
    if when_expression is not None and not when_expression.strip():
        when_expression = None
    if when_expression is not None and "\x00" in when_expression:
        return _error("invalid_switch_condition")
    current_when = (
        cast(str, case.when_node.value)
        if isinstance(case.when_node, ScalarNode) and case.when_node.tag == "tag:yaml.org,2002:str"
        else None
    )
    current_target = (
        cast(str, case.then_node.value)
        if isinstance(case.then_node, ScalarNode) and case.then_node.tag == "tag:yaml.org,2002:str"
        else None
    )
    if current_when == when_expression and current_target == target:
        return WorkflowGraphStructureEdit(current_source, node_pointer)

    patches: list[tuple[int, int, str]] = []
    expected = context.semantic
    when_path = (*task_path, "switch", case_index, case.name, "when")
    then_path = (*task_path, "switch", case_index, case.name, "then")
    if case.then_node is not None:
        if not isinstance(case.then_node, ScalarNode):
            return _error("switch_target_read_only")
        patches.append(
            (
                case.then_node.start_mark.index,
                case.then_node.end_mark.index,
                _dump_scalar(target),
            )
        )
        expected = _semantic_set(expected, then_path, _semantic_scalar(target))
    else:
        insertion = _insert_mapping_pair(current_source, case.spec, "then", target)
        if insertion is None:
            return _error("switch_target_read_only")
        patches.append(insertion)
        expected = _semantic_map_append(
            expected,
            (*task_path, "switch", case_index, case.name),
            "then",
            _semantic_scalar(target),
        )

    if when_expression is None:
        if case.when_node is not None:
            removal = _remove_mapping_pair(current_source, case.spec, "when")
            if removal is None:
                return _error("switch_condition_read_only")
            patches.append(removal)
            expected = _semantic_map_remove(
                expected, (*task_path, "switch", case_index, case.name), "when"
            )
    elif case.when_node is not None:
        if not isinstance(case.when_node, ScalarNode):
            return _error("switch_condition_read_only")
        patches.append(
            (
                case.when_node.start_mark.index,
                case.when_node.end_mark.index,
                _dump_scalar(when_expression),
            )
        )
        expected = _semantic_set(expected, when_path, _semantic_scalar(when_expression))
    else:
        insertion = _insert_mapping_pair(current_source, case.spec, "when", when_expression)
        if insertion is None:
            return _error("switch_condition_read_only")
        patches.append(insertion)
        expected = _semantic_map_append(
            expected,
            (*task_path, "switch", case_index, case.name),
            "when",
            _semantic_scalar(when_expression),
        )

    candidate = _apply_patches(current_source, patches)
    return _finish(graph, candidate, expected, node_pointer)


def set_switch_case_target(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    case_index: int,
    target: str,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    return edit_switch_case(
        graph,
        node_pointer,
        case_index,
        when_expression=(
            list_switch_cases(graph, node_pointer, current_source=current_source)[
                case_index
            ].when_expression
            if 0
            <= case_index
            < len(list_switch_cases(graph, node_pointer, current_source=current_source))
            else None
        ),
        target=target,
        current_source=current_source,
    )


def add_switch_case(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    case_name: str,
    *,
    when_expression: str | None,
    target: str,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, task_path = resolved
    switch_node = _mapping_value(task.spec, "switch")
    if not isinstance(switch_node, SequenceNode) or switch_node.flow_style:
        return _error("switch_cases_read_only")
    cases = _switch_case_refs(task.spec)
    if cases is None:
        return _error("switch_cases_invalid")
    if (
        not isinstance(case_name, str)
        or not case_name.strip()
        or _TASK_NAME_CONTROLS.search(case_name)
    ):
        return _error("invalid_switch_case_name")
    if any(case.name == case_name for case in cases):
        return _error("duplicate_switch_case")
    if not _valid_target(target, scope):
        return _error("unknown_continuation_target")
    if when_expression is not None and not when_expression.strip():
        when_expression = None
    has_default = any(case.when_node is None for case in cases)
    if when_expression is None and has_default:
        return _error("duplicate_switch_default")
    case_spec: dict[str, Any] = {"then": target}
    if when_expression is not None:
        case_spec = {"when": when_expression, "then": target}
    rendered = yaml.safe_dump(
        [{case_name: case_spec}],
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        indent=2,
    )
    case_item = _parse_single_sequence_item(rendered)
    if case_item is None:
        return _error("invalid_switch_case")
    insert_index = next((case.index for case in cases if case.when_node is None), len(cases))
    switch_key = _mapping_key(task.spec, "switch")
    if switch_key is None:
        return _error("switch_cases_invalid")
    patch = _insert_sequence_item(
        current_source,
        _scope_for_sequence(scope, switch_node, switch_key, current_source),
        insert_index,
        rendered,
    )
    if patch is None:
        return _error("switch_cases_read_only")
    expected = _sequence_insert(
        context.semantic,
        (*task_path, "switch"),
        insert_index,
        _semantic(case_item),
    )
    return _finish(graph, _apply_patch(current_source, patch), expected, node_pointer)


def delete_switch_case(
    graph: WorkflowDefinitionGraph,
    node_pointer: str,
    case_index: int,
    *,
    current_source: str,
) -> WorkflowGraphStructureEdit:
    context = _context(graph, current_source)
    if isinstance(context, WorkflowGraphStructureEdit):
        return context
    resolved = _task_from_pointer(graph, context.root, node_pointer)
    if isinstance(resolved, WorkflowGraphStructureEdit):
        return resolved
    scope, task, task_path = resolved
    cases = _switch_case_refs(task.spec)
    if cases is None or not 0 <= case_index < len(cases):
        return _error("switch_case_not_found")
    if len(cases) <= 1:
        return _error("last_switch_case")
    sequence = _mapping_value(task.spec, "switch")
    if not isinstance(sequence, SequenceNode):
        return _error("switch_cases_invalid")
    switch_key = _mapping_key(task.spec, "switch")
    if switch_key is None:
        return _error("switch_cases_invalid")
    fake_scope = _scope_for_sequence(scope, sequence, switch_key, current_source)
    patch = _remove_sequence_item(current_source, fake_scope, case_index)
    if patch is None:
        return _error("switch_cases_read_only")
    expected = _sequence_remove(context.semantic, (*task_path, "switch"), case_index)
    return _finish(graph, _apply_patch(current_source, patch), expected, node_pointer)


def _scope_for_sequence(
    scope: _ScopeRef, sequence: SequenceNode, sequence_key: ScalarNode, source: str
) -> _ScopeRef:
    tasks: list[_TaskRef] = []
    for index, item in enumerate(sequence.value):
        pair = _task_pair(item)
        if pair is None:
            return _ScopeRef(scope.pointer, scope.yaml_path, sequence, sequence_key, [])
        name_node, spec = pair
        tasks.append(
            _TaskRef(
                index,
                cast(str, name_node.value),
                item,
                name_node,
                spec,
                _line_start(source, item.start_mark.index),
                _line_end(source, _semantic_end(item)),
            )
        )
    return _ScopeRef(scope.pointer, scope.yaml_path, sequence, sequence_key, tasks)


def _context(
    graph: WorkflowDefinitionGraph, current_source: str
) -> _SourceContext | WorkflowGraphStructureEdit:
    if current_source != graph.source_yaml:
        return _error("stale_source")
    if graph.error is not None:
        return _error(graph.error)
    try:
        if len(current_source.encode("utf-8", errors="strict")) > _MAX_SOURCE_BYTES:
            return _error("source_too_large")
        root = _compose(current_source)
        if not isinstance(root, MappingNode):
            return _error("invalid_yaml")
        return _SourceContext(root, _semantic(root))
    except (UnicodeEncodeError, yaml.YAMLError, RecursionError, ValueError, TypeError):
        return _error("invalid_yaml")


@dataclass(frozen=True, slots=True)
class _SourceContext:
    root: MappingNode
    semantic: tuple[object, ...]


def _resolve_scope(
    graph: WorkflowDefinitionGraph, root: MappingNode, pointer: str
) -> _ScopeRef | WorkflowGraphStructureEdit:
    try:
        graph.scope(pointer)
    except KeyError:
        return _error("unknown_scope")
    parts = pointer.strip("/").split("/")
    if not parts or parts[0] != "do":
        return _error("unknown_scope")
    scope_path: tuple[str | int, ...] = ("do",)
    key_node: ScalarNode | None = _mapping_key(root, "do")
    sequence = _mapping_value(root, "do")
    index = 1
    while index < len(parts):
        if index + 2 >= len(parts) or parts[index + 2] != "do":
            return _error("unknown_scope")
        try:
            task_index = int(parts[index])
        except ValueError:
            return _error("unknown_scope")
        task_name = _unescape_pointer(parts[index + 1])
        if not isinstance(sequence, SequenceNode) or not 0 <= task_index < len(sequence.value):
            return _error("unknown_scope")
        pair = _task_pair(sequence.value[task_index])
        if pair is None or cast(str, pair[0].value) != task_name:
            return _error("unknown_scope")
        task_spec = pair[1]
        sequence, key_node = _mapping_pair(task_spec, "do")
        if not isinstance(sequence, SequenceNode) or key_node is None:
            return _error("unknown_scope")
        scope_path = (*scope_path, task_index, task_name, "do")
        index += 3

    if not isinstance(sequence, SequenceNode) or not isinstance(key_node, ScalarNode):
        return _error("unknown_scope")

    tasks: list[_TaskRef] = []
    seen_names: set[str] = set()
    source = graph.source_yaml
    for task_index, item in enumerate(sequence.value):
        pair = _task_pair(item)
        if pair is None:
            return _error("partial_scope")
        name_node, spec = pair
        name = cast(str, name_node.value)
        if name in seen_names:
            return _error("partial_scope")
        seen_names.add(name)
        node_pointer = f"{pointer}/{task_index}/{_escape_pointer_segment(name)}"
        try:
            graph.node(node_pointer)
        except KeyError:
            return _error("partial_scope")
        tasks.append(
            _TaskRef(
                task_index,
                name,
                item,
                name_node,
                spec,
                _line_start(source, item.start_mark.index),
                _line_end(source, _semantic_end(item)),
            )
        )

    # The source is attached to PyYAML marks by the caller below; validate graph
    # projection completeness independently before resolving source spans.
    graph_scope = graph.scope(pointer)
    expected_pointers = tuple(
        f"{pointer}/{task.index}/{_escape_pointer_segment(task.name)}" for task in tasks
    )
    if (
        len(sequence.value) != len(graph_scope.node_pointers)
        or expected_pointers != graph_scope.node_pointers
    ):
        return _error("partial_scope")
    return _ScopeRef(pointer, scope_path, sequence, key_node, tasks)


def _task_from_pointer(
    graph: WorkflowDefinitionGraph, root: MappingNode, node_pointer: str
) -> tuple[_ScopeRef, _TaskRef, tuple[str | int, ...]] | WorkflowGraphStructureEdit:
    try:
        node = graph.node(node_pointer)
    except KeyError:
        return _error("unknown_node")
    scope = _resolve_scope(graph, root, node.scope_pointer)
    if isinstance(scope, WorkflowGraphStructureEdit):
        return scope
    if not 0 <= node.order < len(scope.tasks):
        return _error("partial_scope")
    task = scope.tasks[node.order]
    if task.name != node.name:
        return _error("stale_node_pointer")
    return scope, task, (*scope.yaml_path, task.index, task.name)


def _task_pair(node: Node) -> tuple[ScalarNode, MappingNode] | None:
    if not isinstance(node, MappingNode) or len(node.value) != 1:
        return None
    name_node, spec = node.value[0]
    if (
        not isinstance(name_node, ScalarNode)
        or name_node.tag != "tag:yaml.org,2002:str"
        or not isinstance(spec, MappingNode)
    ):
        return None
    return name_node, spec


def _mapping_pair(node: Node, name: str) -> tuple[Node | None, ScalarNode | None]:
    if not isinstance(node, MappingNode):
        return None, None
    for key, value in node.value:
        if isinstance(key, ScalarNode) and key.value == name:
            return value, key
    return None, None


def _mapping_key(node: Node, name: str) -> ScalarNode | None:
    _value, key = _mapping_pair(node, name)
    return key


def _switch_case_refs(spec: MappingNode) -> list[_CaseRef] | None:
    value = _mapping_value(spec, "switch")
    if not isinstance(value, SequenceNode):
        return None
    result: list[_CaseRef] = []
    for index, item in enumerate(value.value):
        pair = _task_pair(item)
        if pair is None:
            return None
        name_node, case_spec = pair
        when_node = _mapping_value(case_spec, "when")
        then_node = _mapping_value(case_spec, "then")
        result.append(
            _CaseRef(
                index, cast(str, name_node.value), item, name_node, case_spec, when_node, then_node
            )
        )
    return result


def _valid_target(value: str, scope: _ScopeRef) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and (value in _SUPPORTED_DIRECTIVES or any(task.name == value for task in scope.tasks))
    )


def _has_explicit_reference(scope: _ScopeRef, target: str) -> bool:
    for task in scope.tasks:
        then_node = _mapping_value(task.spec, "then")
        if isinstance(then_node, ScalarNode) and then_node.value == target:
            return True
        for case in _switch_case_refs(task.spec) or ():
            if isinstance(case.then_node, ScalarNode) and case.then_node.value == target:
                return True
    return False


def _explicit_reference_paths(
    scope: _ScopeRef, target: str
) -> list[tuple[tuple[str | int, ...], ScalarNode]]:
    paths: list[tuple[tuple[str | int, ...], ScalarNode]] = []
    for task in scope.tasks:
        task_path = (*scope.yaml_path, task.index, task.name)
        then_node = _mapping_value(task.spec, "then")
        if (
            isinstance(then_node, ScalarNode)
            and then_node.tag == "tag:yaml.org,2002:str"
            and then_node.value == target
        ):
            paths.append(((*task_path, "then"), then_node))
        for case in _switch_case_refs(task.spec) or ():
            if (
                isinstance(case.then_node, ScalarNode)
                and case.then_node.tag == "tag:yaml.org,2002:str"
                and case.then_node.value == target
            ):
                paths.append(
                    ((*task_path, "switch", case.index, case.name, "then"), case.then_node)
                )
    return paths


def _insert_sequence_item(
    source: str, scope: _ScopeRef, index: int, fragment: str
) -> tuple[int, int, str] | None:
    newline = _newline(source)
    rendered = fragment.rstrip("\r\n")
    if not rendered or "\r" in rendered.replace("\r\n", ""):
        return None
    sequence = scope.sequence
    if sequence.flow_style:
        if sequence.value or len(sequence.value) != 0:
            return None
        indent = scope.sequence_key.start_mark.column + 2
        replacement = newline + _indent_block(rendered, indent, newline) + newline
        return sequence.start_mark.index, sequence.end_mark.index, replacement
    indent = (
        sequence.start_mark.column if sequence.value else scope.sequence_key.start_mark.column + 2
    )
    block = _indent_block(rendered, indent, newline) + newline
    if not scope.tasks:
        position = _line_end(source, sequence.start_mark.index)
        if _ambiguous_gap(source[position : sequence.end_mark.index]):
            return None
        return position, position, block
    if not 0 <= index <= len(scope.tasks):
        return None
    if index == 0:
        position = scope.tasks[0].block_start
        leading_start = _line_end(source, sequence.start_mark.index)
        if _ambiguous_gap(source[leading_start:position]):
            return None
        return position, position, block
    previous = scope.tasks[index - 1]
    if index == len(scope.tasks):
        position = previous.block_end
        tail_end = sequence.end_mark.index
        if _ambiguous_gap(source[position:tail_end]):
            return None
        return position, position, block
    following = scope.tasks[index]
    position = following.block_start
    if _ambiguous_gap(source[previous.block_end : position]):
        return None
    return position, position, block


def _remove_sequence_item(source: str, scope: _ScopeRef, index: int) -> tuple[int, int, str] | None:
    if scope.sequence.flow_style or not 0 <= index < len(scope.tasks):
        return None
    task = scope.tasks[index]
    return task.block_start, task.block_end, ""


def _insert_mapping_pair(
    source: str, mapping: MappingNode, key: str, value: str
) -> tuple[int, int, str] | None:
    if mapping.flow_style or not mapping.value:
        return None
    if any(
        isinstance(existing, ScalarNode) and existing.value == key for existing, _ in mapping.value
    ):
        return None
    semantic_end = _semantic_end(mapping)
    position = _line_end(source, semantic_end)
    if _ambiguous_gap(source[position : mapping.end_mark.index]):
        return None
    indent = mapping.value[0][0].start_mark.column
    newline = _newline(source)
    return position, position, f"{' ' * indent}{key}: {_dump_scalar(value)}{newline}"


def _remove_mapping_pair(
    source: str, mapping: MappingNode, key: str
) -> tuple[int, int, str] | None:
    if mapping.flow_style:
        return None
    pair = next(
        (
            (key_node, value_node)
            for key_node, value_node in mapping.value
            if isinstance(key_node, ScalarNode) and key_node.value == key
        ),
        None,
    )
    if pair is None:
        return None
    key_node, value_node = pair
    semantic_end = _semantic_end(value_node)
    line_end = _line_end(source, semantic_end)
    line_start = _line_start(source, key_node.start_mark.index)
    line = source[line_start:line_end]
    value_end_on_line = source[semantic_end:line_end]
    if "#" in value_end_on_line or not line.lstrip().startswith(f"{key}:"):
        return None
    return line_start, line_end, ""


def _mapping_pair_count(mapping: MappingNode, key: str) -> int:
    return sum(
        1
        for key_node, _value_node in mapping.value
        if isinstance(key_node, ScalarNode) and key_node.value == key
    )


def _insert_mapping_value_source(
    source: str,
    mapping: MappingNode,
    key: str,
    value_source: str,
) -> tuple[int, int, str] | None:
    if _mapping_pair_count(mapping, key) != 0:
        return None
    if mapping.flow_style:
        if mapping.end_mark.index <= mapping.start_mark.index:
            return None
        closing = mapping.end_mark.index - 1
        if source[closing : closing + 1] != "}":
            return None
        before = source[mapping.start_mark.index + 1 : closing]
        stripped = before.rstrip()
        separator = "" if not stripped else ("" if stripped.endswith(",") else ", ")
        insertion = separator + _dump_scalar(key) + ": " + value_source
        return closing, closing, insertion
    if not mapping.value:
        return None
    semantic_end = _semantic_end(mapping)
    position = _line_end(source, semantic_end)
    if _ambiguous_gap(source[position : mapping.end_mark.index]):
        return None
    indent = mapping.value[0][0].start_mark.column
    newline = _newline(source)
    if value_source.startswith("\n"):
        rendered = f"{' ' * indent}{key}:{value_source}{newline}"
    else:
        rendered = f"{' ' * indent}{key}: {value_source}{newline}"
    return position, position, rendered


def _remove_mapping_pair_local(
    source: str, mapping: MappingNode, key: str
) -> tuple[int, int, str] | None:
    if not mapping.flow_style:
        matches = [
            (key_node, value_node)
            for key_node, value_node in mapping.value
            if isinstance(key_node, ScalarNode) and key_node.value == key
        ]
        if len(matches) != 1:
            return None
        key_node, value_node = matches[0]
        start = _line_start(source, key_node.start_mark.index)
        end = _line_end(source, _semantic_end(value_node))
        line = source[start:end]
        if not line.lstrip().startswith(f"{key}:"):
            return None
        return start, end, ""
    flow_match_indices: list[int] = [
        index
        for index, (key_node, _value_node) in enumerate(mapping.value)
        if isinstance(key_node, ScalarNode) and key_node.value == key
    ]
    if len(flow_match_indices) != 1:
        return None
    index = flow_match_indices[0]
    key_node, value_node = mapping.value[index]
    if not isinstance(key_node, ScalarNode):
        return None
    pair_start = key_node.start_mark.index
    pair_end = value_node.end_mark.index
    if "#" in source[pair_start:pair_end]:
        return None
    if len(mapping.value) == 1:
        inner = source[mapping.start_mark.index + 1 : mapping.end_mark.index - 1]
        if "#" in inner:
            return None
        return mapping.start_mark.index + 1, mapping.end_mark.index - 1, ""
    if index + 1 < len(mapping.value):
        next_key = mapping.value[index + 1][0]
        next_key_start = next_key.start_mark.index
        if "#" in source[pair_start:next_key_start]:
            return None
        return pair_start, next_key_start, ""
    previous_value = mapping.value[index - 1][1]
    comma = source.rfind(",", previous_value.end_mark.index, pair_start)
    if comma < 0:
        return None
    if "#" in source[comma:pair_end]:
        return None
    return comma, pair_end, ""


def _resolve_switch_sequence(scope: _ScopeRef, sequence: SequenceNode) -> _ScopeRef:
    return _ScopeRef(scope.pointer, scope.yaml_path, sequence, scope.sequence_key, [])


def _parse_task_fragment(fragment: str) -> MappingNode | None:
    root = _compose(fragment)
    if not isinstance(root, SequenceNode) or len(root.value) != 1:
        return None
    item = root.value[0]
    return item if isinstance(item, MappingNode) and _task_pair(item) is not None else None


def _parse_single_sequence_item(fragment: str) -> MappingNode | None:
    root = _compose(fragment)
    if not isinstance(root, SequenceNode) or len(root.value) != 1:
        return None
    item = root.value[0]
    return item if isinstance(item, MappingNode) else None


def _compose(source: str) -> Node | None:
    if len(source.encode("utf-8", errors="strict")) > _MAX_SOURCE_BYTES:
        return None
    if any(
        isinstance(token, (AliasToken, AnchorToken))
        for token in yaml.scan(source, Loader=yaml.SafeLoader)
    ):
        raise ValueError("yaml_anchor_alias_unsupported")
    documents = iter(yaml.compose_all(source, Loader=yaml.SafeLoader))
    root = next(documents, None)
    if root is None or next(documents, None) is not None:
        return None
    _validate_node_tree(root)
    return root


def _load_safe_yaml_value(source: str) -> object:
    root = _compose(source)
    if root is None:
        raise ValueError("invalid_yaml_fragment")
    return yaml.safe_load(source)


def _task_count(root: MappingNode) -> int:
    count = 0

    def walk(node: Node, depth: int) -> None:
        nonlocal count
        if depth > _MAX_SCOPE_DEPTH:
            return
        if isinstance(node, SequenceNode):
            for item in node.value:
                if _task_pair(item) is not None:
                    count += 1
                    pair = _task_pair(item)
                    if pair is not None:
                        child = _mapping_value(pair[1], "do")
                        if isinstance(child, SequenceNode):
                            walk(child, depth + 1)

    tasks = _mapping_value(root, "do")
    if isinstance(tasks, SequenceNode):
        walk(tasks, 0)
    return count


def _require_task_name(name: str) -> None:
    if not isinstance(name, str) or not name or _TASK_NAME_CONTROLS.search(name):
        raise ValueError("invalid_task_name")
    if name in _SUPPORTED_DIRECTIVES:
        raise ValueError("reserved_task_name")


def _canonical_uuid(value: str) -> bool:
    import uuid

    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _dump_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _finish(
    graph: WorkflowDefinitionGraph,
    candidate: str,
    expected: tuple[object, ...],
    selected_pointer: str,
) -> WorkflowGraphStructureEdit:
    if candidate == graph.source_yaml:
        return WorkflowGraphStructureEdit(candidate, selected_pointer)
    if len(candidate.encode("utf-8", errors="strict")) > _MAX_SOURCE_BYTES:
        return _error("source_too_large")
    try:
        parsed = parse_workflow_definition_graph(candidate)
        root = _compose(candidate)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, UnicodeEncodeError):
        return _error("invalid_candidate")
    if parsed.error is not None or not isinstance(root, MappingNode):
        return _error("invalid_candidate")
    if _semantic(root) != expected:
        return _error("semantic_context_changed")
    return WorkflowGraphStructureEdit(candidate, selected_pointer)


def _semantic(node: Node) -> tuple[object, ...]:
    if isinstance(node, ScalarNode):
        return _semantic_scalar(cast(str, node.value), node.tag)
    if isinstance(node, SequenceNode):
        return ("sequence", tuple(_semantic(child) for child in node.value))
    if isinstance(node, MappingNode):
        return (
            "mapping",
            tuple((_semantic(key), _semantic(value)) for key, value in node.value),
        )
    return ("unknown", node.tag)


def _semantic_scalar(value: str, tag: str = "tag:yaml.org,2002:str") -> tuple[object, ...]:
    return ("scalar", tag, value)


def _semantic_set(
    root: tuple[object, ...], path: tuple[str | int, ...], replacement: tuple[object, ...]
) -> tuple[object, ...]:
    if not path:
        return replacement
    kind = root[0]
    if kind == "sequence" and isinstance(path[0], int):
        values = list(cast(tuple[object, ...], root[1]))
        values[path[0]] = _semantic_set(
            cast(tuple[object, ...], values[path[0]]), path[1:], replacement
        )
        return ("sequence", tuple(values))
    if kind == "mapping" and isinstance(path[0], str):
        pairs = list(cast(tuple[object, ...], root[1]))
        for index, pair in enumerate(pairs):
            key, value = cast(tuple[tuple[object, ...], tuple[object, ...]], pair)
            if _semantic_key(key) == path[0]:
                pairs[index] = (key, _semantic_set(value, path[1:], replacement))
                break
        else:
            raise ValueError("semantic_path_missing")
        return ("mapping", tuple(pairs))
    raise ValueError("semantic_path_invalid")


def _semantic_map_append(
    root: tuple[object, ...],
    path: tuple[str | int, ...],
    key: str,
    value: tuple[object, ...],
) -> tuple[object, ...]:
    target = _semantic_get(root, path)
    if target[0] != "mapping":
        raise ValueError("semantic_map_missing")
    pairs = cast(tuple[object, ...], target[1])
    updated = ("mapping", (*pairs, (_semantic_scalar(key), value)))
    return _semantic_set(root, path, updated)


def _semantic_map_remove(
    root: tuple[object, ...], path: tuple[str | int, ...], key: str
) -> tuple[object, ...]:
    target = _semantic_get(root, path)
    if target[0] != "mapping":
        raise ValueError("semantic_map_missing")
    pairs = tuple(
        pair
        for pair in cast(tuple[object, ...], target[1])
        if _semantic_key(cast(tuple[tuple[object, ...], tuple[object, ...]], pair)[0]) != key
    )
    return _semantic_set(root, path, ("mapping", pairs))


def _semantic_get(root: tuple[object, ...], path: tuple[str | int, ...]) -> tuple[object, ...]:
    target = root
    for part in path:
        if target[0] == "sequence" and isinstance(part, int):
            target = cast(tuple[object, ...], cast(tuple[object, ...], target[1])[part])
        elif target[0] == "mapping" and isinstance(part, str):
            target = next(
                value
                for key, value in cast(
                    tuple[tuple[tuple[object, ...], tuple[object, ...]], ...], target[1]
                )
                if _semantic_key(key) == part
            )
        else:
            raise ValueError("semantic_path_invalid")
    return target


def _semantic_key(value: tuple[object, ...]) -> str | None:
    if value[0] == "scalar" and value[1] == "tag:yaml.org,2002:str":
        return cast(str, value[2])
    return None


def _sequence_insert(
    root: tuple[object, ...], path: tuple[str | int, ...], index: int, value: tuple[object, ...]
) -> tuple[object, ...]:
    target = _semantic_get(root, path)
    if target[0] != "sequence":
        raise ValueError("semantic_sequence_missing")
    values = list(cast(tuple[object, ...], target[1]))
    values.insert(index, value)
    return _semantic_set(root, path, ("sequence", tuple(values)))


def _sequence_remove(
    root: tuple[object, ...], path: tuple[str | int, ...], index: int
) -> tuple[object, ...]:
    target = _semantic_get(root, path)
    if target[0] != "sequence":
        raise ValueError("semantic_sequence_missing")
    values = list(cast(tuple[object, ...], target[1]))
    del values[index]
    return _semantic_set(root, path, ("sequence", tuple(values)))


def _sequence_swap(
    root: tuple[object, ...], path: tuple[str | int, ...], first: int, second: int
) -> tuple[object, ...]:
    target = _semantic_get(root, path)
    if target[0] != "sequence":
        raise ValueError("semantic_sequence_missing")
    values = list(cast(tuple[object, ...], target[1]))
    values[first], values[second] = values[second], values[first]
    return _semantic_set(root, path, ("sequence", tuple(values)))


def _rename_sequence_key(
    root: tuple[object, ...], path: tuple[str | int, ...], index: int, new_name: str
) -> tuple[object, ...]:
    target = _semantic_get(root, path)
    if target[0] != "sequence":
        raise ValueError("semantic_sequence_missing")
    values = list(cast(tuple[object, ...], target[1]))
    item = cast(tuple[object, ...], values[index])
    if item[0] != "mapping":
        raise ValueError("semantic_task_missing")
    pairs = list(cast(tuple[object, ...], item[1]))
    if len(pairs) != 1:
        raise ValueError("semantic_task_invalid")
    _key, value = cast(tuple[tuple[object, ...], tuple[object, ...]], pairs[0])
    pairs[0] = (_semantic_scalar(new_name), value)
    values[index] = ("mapping", tuple(pairs))
    return _semantic_set(root, path, ("sequence", tuple(values)))


def _semantic_end(node: Node) -> int:
    if isinstance(node, ScalarNode):
        return cast(int, node.end_mark.index)
    children: list[Node] = []
    if isinstance(node, MappingNode):
        children = [child for pair in node.value for child in pair]
    elif isinstance(node, SequenceNode):
        children = list(node.value)
    if not children:
        return cast(int, node.end_mark.index)
    return max(_semantic_end(child) for child in children)


def _line_start(source: str, position: int) -> int:
    prior = source.rfind("\n", 0, position)
    return prior + 1


def _line_end(source: str, position: int) -> int:
    newline = source.find("\n", position)
    return len(source) if newline < 0 else newline + 1


def _newline(source: str) -> str:
    return "\r\n" if "\r\n" in source else "\n"


def _indent_block(fragment: str, indent: int, newline: str) -> str:
    lines = fragment.splitlines()
    return newline.join(f"{' ' * indent}{line}" for line in lines)


def _ambiguous_gap(value: str) -> bool:
    for line in value.splitlines():
        stripped = line.strip()
        if stripped and stripped.startswith("#"):
            return True
        if stripped:
            return True
    return False


def _apply_patch(source: str, patch: tuple[int, int, str]) -> str:
    start, end, replacement = patch
    return source[:start] + replacement + source[end:]


def _apply_patches(source: str, patches: list[tuple[int, int, str]]) -> str:
    result = source
    previous_start = len(source) + 1
    for start, end, replacement in sorted(patches, key=lambda patch: patch[0], reverse=True):
        if end > previous_start:
            raise ValueError("overlapping_source_patches")
        result = result[:start] + replacement + result[end:]
        previous_start = start
    return result


def _unescape_pointer(value: str) -> str:
    return value.replace("~1", "/").replace("~0", "~")


def _error(code: str) -> WorkflowGraphStructureEdit:
    return WorkflowGraphStructureEdit(None, error=code)
