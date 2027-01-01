"""Pure D5-I1 parsing and static planning for structured loop syntax.

This module is intentionally not imported by the workflow validator or runtime.
It describes D5 task structure without evaluating expressions or changing the
existing For, Agent, job, persistence, or execution paths.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from typing import Any, NoReturn, cast

from .agent_prompt import map_agent_operation_expressions
from .contracts import CompiledContract, compile_contract
from .workflow_compile_cache import (
    compile_static_jq_expression,
    has_jq_module_reference_candidate,
    strict_json_value_cache_key,
)

LOOP_MARKER_KEY = "codexbridge-loop"
LOOP_CONTROL_TARGET = "codexbridge-loop-control"
LOOP_MARKER_VERSION = 1

_JQ_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_JQ_NAMES = frozenset({"context", "input", "output", "cbvars"})
_TASK_ACTION_KEYS = frozenset(
    {"call", "for", "do", "set", "switch", "fork", "emit", "listen", "raise", "run", "try", "wait"}
)


class StructuredLoopError(ValueError):
    """A D5 marker, control call, or statically declared scope is invalid."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ScopePhaseVisibility:
    node_pointer: str
    phase: str
    visible_scope_paths: tuple[str, ...]
    visible_declaration_ids: tuple[str, ...]
    at_name: str | None = None
    at_value_phase: str | None = None


@dataclass(frozen=True, slots=True)
class StaticScopeFrame:
    scope_path: str
    frame_kind: str
    owner_node_pointer: str | None
    parent_scope_path: str | None
    enclosing_loop_pointers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VariableScopePlan:
    declaration_id: str
    owner_scope: str
    visible_in: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class TaskScopePlan:
    node_pointer: str
    enclosing_loop_pointers: tuple[str, ...]
    visible_scope_paths: tuple[str, ...]
    visible_declaration_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LoopPlan:
    node_pointer: str
    mode: str
    marked: bool
    enclosing_loop_pointers: tuple[str, ...]
    loop_scope_path: str
    iteration_scope_path: str
    collection_expression: str | None
    each_name: str | None
    at_name: str
    condition: str | None
    max_iterations: int | str | None
    phase_visibility: tuple[ScopePhaseVisibility, ...]
    rewritten_collection_expression: str | None = None
    rewritten_condition: str | None = None
    rewritten_max_iterations: int | str | None = None


@dataclass(frozen=True, slots=True)
class LoopControlPlan:
    node_pointer: str
    operation: str
    target_loop_pointer: str
    enclosing_loop_pointers: tuple[str, ...]
    visible_scope_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentLoopPlan:
    node_pointer: str
    enclosing_for_pointers: tuple[str, ...]
    eligible_for_future: bool


@dataclass(frozen=True, slots=True)
class StructuredLoopPlan:
    is_d5_revision: bool
    scope_frames: tuple[StaticScopeFrame, ...]
    phase_scopes: tuple[ScopePhaseVisibility, ...]
    task_scopes: tuple[TaskScopePlan, ...]
    declarations: tuple[VariableScopePlan, ...]
    loops: tuple[LoopPlan, ...]
    controls: tuple[LoopControlPlan, ...]
    agent_calls: tuple[AgentLoopPlan, ...]


@dataclass(frozen=True, slots=True)
class _Marker:
    mode: str
    condition: str | None
    max_iterations: int | str | None
    at_name: str | None


@dataclass(slots=True)
class _LoopDraft:
    node_pointer: str
    mode: str
    marked: bool
    enclosing_loop_pointers: tuple[str, ...]
    loop_scope_path: str
    iteration_scope_path: str
    collection_expression: str | None
    each_name: str | None
    at_name: str
    condition: str | None
    max_iterations: int | str | None
    phase_visibility: list[ScopePhaseVisibility]


@dataclass(frozen=True, slots=True)
class _DeclarationDraft:
    declaration_id: str
    owner_scope: str


@dataclass(frozen=True, slots=True)
class _AgentDraft:
    node_pointer: str
    enclosing_for_markers: tuple[tuple[str, bool], ...]


def _fail(code: str) -> NoReturn:
    raise StructuredLoopError(code)


def _escape_pointer_segment(value: str) -> str:
    """Use the same RFC 6901 escaping as workflow task node pointers."""
    return value.replace("~", "~0").replace("/", "~1")


def _validate_task_list_shape(tasks: object) -> list[Any]:
    if type(tasks) is not list:
        _fail("task_tree_invalid")
    for item in tasks:
        if type(item) is not dict or len(item) != 1:
            _fail("task_tree_invalid")
        name, spec = next(iter(item.items()))
        if type(name) is not str or not name or type(spec) is not dict:
            _fail("task_tree_invalid")
    return tasks


def _has_d5_syntax(tasks: list[Any]) -> bool:
    """Find only real task metadata and call fields, never nested user data."""
    found = False

    def walk(task_list: list[Any]) -> None:
        nonlocal found
        for item in task_list:
            spec = next(iter(item.values()))
            metadata = spec.get("metadata")
            if type(metadata) is dict and LOOP_MARKER_KEY in metadata:
                found = True
            if spec.get("call") == LOOP_CONTROL_TARGET:
                found = True
            if "do" in spec:
                nested = _validate_task_list_shape(spec["do"])
                walk(nested)

    walk(tasks)
    return found


def _validate_contract_type(contract: object) -> CompiledContract | None:
    if contract is None:
        return None
    if not isinstance(contract, CompiledContract):
        _fail("strict_contract_invalid")
    return contract


def _contract_declarations(contract: CompiledContract) -> tuple[_DeclarationDraft, ...]:
    declarations: list[_DeclarationDraft] = []
    seen_ids: set[str] = set()
    try:
        values = contract.variables
    except Exception:
        _fail("strict_contract_invalid")
    for item in values:
        if type(item) is not dict:
            _fail("strict_contract_invalid")
        declaration_id = item.get("declaration_id")
        owner_scope = item.get("owner_scope")
        if (
            type(declaration_id) is not str
            or not declaration_id
            or type(owner_scope) is not str
            or not owner_scope
            or declaration_id in seen_ids
        ):
            _fail("strict_contract_invalid")
        seen_ids.add(declaration_id)
        declarations.append(_DeclarationDraft(declaration_id, owner_scope))
    return tuple(declarations)


def _required_expression(value: object) -> str:
    if type(value) is not str or not value.startswith("${") or not value.endswith("}"):
        _fail("jq_expression_shape_invalid")
    expression = value[2:-1].strip()
    if not expression:
        _fail("jq_expression_shape_invalid")
    return expression


def _compile_expression(
    value: object,
    variable_names: frozenset[str],
) -> str:
    if type(value) is not str:
        _fail("jq_expression_shape_invalid")
    expression = _required_expression(value)
    try:
        compile_static_jq_expression(expression, variable_names)
    except Exception:
        _fail("jq_expression_invalid")
    return value


def _planned_phase(
    plan: StructuredLoopPlan, node_pointer: str, phase_name: str
) -> ScopePhaseVisibility:
    matches = [
        item
        for item in plan.phase_scopes
        if item.node_pointer == node_pointer and item.phase == phase_name
    ]
    if phase_name in {"task", "task_input", "operation", "output", "export"} and not matches:
        task_matches = [item for item in plan.task_scopes if item.node_pointer == node_pointer]
        if len(task_matches) == 1:
            task = task_matches[0]
            return ScopePhaseVisibility(
                task.node_pointer,
                "task",
                task.visible_scope_paths,
                task.visible_declaration_ids,
            )
    if len(matches) != 1:
        _fail("scope_phase_unknown")
    return matches[0]


def rewrite_structured_loop_expression(
    plan: StructuredLoopPlan,
    strict_contract: CompiledContract,
    node_pointer: str,
    phase: str,
    expression: object,
    *,
    variable_names: frozenset[str] = frozenset(),
) -> str:
    """Validate and rewrite a D5 expression using its statically visible scopes."""
    if not isinstance(plan, StructuredLoopPlan) or not plan.is_d5_revision:
        _fail("scope_plan_required")
    if not isinstance(strict_contract, CompiledContract):
        _fail("strict_contract_invalid")
    phase_plan = _planned_phase(plan, node_pointer, phase)
    source = _required_expression(expression)
    try:
        from .interpreter import _rewrite_strict_cbvars

        rewritten = _rewrite_strict_cbvars(
            source,
            strict_contract,
            visible_scope_paths=phase_plan.visible_scope_paths,
        )
        names = set(variable_names) | {"cbvars", "context", "input"}
        if phase_plan.at_name is not None:
            names.add(phase_plan.at_name)
        compile_static_jq_expression(rewritten, names)
        return rewritten
    except Exception:
        _fail("jq_expression_invalid")


def rewrite_agent_operation_expressions(
    plan: StructuredLoopPlan,
    strict_contract: CompiledContract,
    node_pointer: str,
    operation: object,
) -> dict[str, Any]:
    """Rewrite scoped jq only in the D2 Agent operation's expression fields."""
    agent_matches = [item for item in plan.agent_calls if item.node_pointer == node_pointer]
    task_matches = [item for item in plan.task_scopes if item.node_pointer == node_pointer]
    if (
        not plan.is_d5_revision
        or len(agent_matches) != 1
        or not agent_matches[0].eligible_for_future
        or len(task_matches) != 1
    ):
        _fail("agent_loop_plan_invalid")

    loops_by_pointer = {item.node_pointer: item for item in plan.loops}
    variable_names = {"cbvars", "context", "input"}
    for loop_pointer in task_matches[0].enclosing_loop_pointers:
        loop = loops_by_pointer.get(loop_pointer)
        if loop is None:
            _fail("scope_loop_chain_invalid")
        if loop.each_name is not None:
            variable_names.add(loop.each_name)
        variable_names.add(loop.at_name)

    def rewrite(expression: str) -> str:
        rewritten = rewrite_structured_loop_expression(
            plan,
            strict_contract,
            node_pointer,
            "operation",
            expression,
            variable_names=frozenset(variable_names),
        )
        return "${" + rewritten + "}"

    return map_agent_operation_expressions(operation, rewrite)


def validate_scoped_variable_owner(
    plan: StructuredLoopPlan,
    node_pointer: str,
    phase: str,
    owner_scope: str,
    declaration_id: str,
) -> VariableScopePlan:
    """Resolve one explicit mutation owner inside a planned lexical phase."""
    if not isinstance(plan, StructuredLoopPlan) or not plan.is_d5_revision:
        _fail("scope_plan_required")
    phase_plan = _planned_phase(plan, node_pointer, phase)
    if type(owner_scope) is not str or owner_scope not in phase_plan.visible_scope_paths:
        _fail("scope_reference_invisible")
    matches = [item for item in plan.declarations if item.declaration_id == declaration_id]
    if len(matches) != 1:
        _fail("scope_reference_invalid")
    declaration = matches[0]
    visible_in = (
        declaration_id in phase_plan.visible_declaration_ids
        if phase_plan.phase == "task"
        else (node_pointer, phase) in declaration.visible_in
    )
    if declaration.owner_scope != owner_scope or not visible_in:
        _fail("scope_reference_invalid")
    return declaration


def _rewrite_loop_expressions(
    plan: StructuredLoopPlan, strict_contract: CompiledContract
) -> StructuredLoopPlan:
    loops_by_pointer = {item.node_pointer: item for item in plan.loops}
    rewritten: list[LoopPlan] = []
    for loop in plan.loops:
        names = {"cbvars", "context", "input"}
        for pointer in loop.enclosing_loop_pointers:
            parent = loops_by_pointer.get(pointer)
            if parent is None:
                _fail("scope_loop_chain_invalid")
            if parent.each_name is not None:
                names.add(parent.each_name)
            names.add(parent.at_name)
        scoped_names = frozenset(names)
        collection = (
            rewrite_structured_loop_expression(
                plan,
                strict_contract,
                loop.node_pointer,
                "entry",
                loop.collection_expression,
                variable_names=scoped_names,
            )
            if loop.collection_expression is not None
            else None
        )
        condition_phase = "condition_pre" if loop.mode == "while" else "condition_post"
        condition = (
            rewrite_structured_loop_expression(
                plan,
                strict_contract,
                loop.node_pointer,
                condition_phase,
                loop.condition,
                variable_names=frozenset((*names, loop.at_name)),
            )
            if loop.condition is not None
            else None
        )
        maximum: int | str | None = loop.max_iterations
        if type(maximum) is str:
            maximum = rewrite_structured_loop_expression(
                plan,
                strict_contract,
                loop.node_pointer,
                "entry",
                maximum,
                variable_names=scoped_names,
            )
        rewritten.append(
            replace(
                loop,
                rewritten_collection_expression=collection,
                rewritten_condition=condition,
                rewritten_max_iterations=maximum,
            )
        )
    return replace(plan, loops=tuple(rewritten))


def normalize_structured_loop_validation_view(
    definition: dict[str, Any],
    plan: StructuredLoopPlan,
    strict_contract: CompiledContract,
) -> tuple[dict[str, Any], CompiledContract]:
    """Remove only D5 syntax for the existing OWS subset validator."""
    if type(definition) is not dict or not plan.is_d5_revision:
        _fail("scope_plan_required")
    validation = deepcopy(definition)
    loops = {item.node_pointer: item for item in plan.loops}
    names = {
        name for loop in plan.loops for name in (loop.each_name, loop.at_name) if name is not None
    }
    item_name = "_d5_validation_item"
    while item_name in names:
        item_name += "_"
    expression_names = frozenset(names | {"cbvars", "context", "input", "output"})
    scoped_selector = re.compile(
        r'\$cbvars\.scopes\[("(?:\\.|[^"\\])*")\]'
        r'\[("(?:\\.|[^"\\])*")\]'
    )

    def root_validation_expression(
        value: object,
        node_pointer: str,
        phase: str,
    ) -> object:
        if type(value) is not str or not value.startswith("${") or not value.endswith("}"):
            return value
        rewrite_structured_loop_expression(
            plan,
            strict_contract,
            node_pointer,
            phase,
            value,
            variable_names=expression_names,
        )

        def replace_selector(match: re.Match[str]) -> str:
            declaration_id = json.loads(match.group(2))
            return "$cbvars.workflow[" + json.dumps(declaration_id) + "]"

        validation_expression = scoped_selector.sub(replace_selector, value[2:-1].strip())
        return "${" + validation_expression + "}"

    def root_agent_validation_expression(expression: str, node_pointer: str) -> str:
        rewritten_expression = root_validation_expression(
            expression,
            node_pointer,
            "operation",
        )
        if type(rewritten_expression) is not str:
            _fail("agent_expression_invalid")
        return rewritten_expression

    def normalize_task_expressions(task_spec: dict[str, Any], node_pointer: str) -> None:
        input_config = task_spec.get("input")
        if type(input_config) is dict and "from" in input_config:
            input_config["from"] = root_validation_expression(
                input_config["from"], node_pointer, "task_input"
            )
        if "set" in task_spec:
            task_spec["set"] = transform_expression_tree(
                task_spec["set"], node_pointer, "operation"
            )
        for_task = task_spec.get("for")
        if type(for_task) is dict and "in" in for_task:
            loop = loops.get(node_pointer)
            phase = "entry" if loop is not None else "operation"
            for_task["in"] = root_validation_expression(for_task["in"], node_pointer, phase)
        switch = task_spec.get("switch")
        if type(switch) is list:
            task_spec["switch"] = transform_expression_tree(switch, node_pointer, "operation")
        arguments = task_spec.get("with")
        if task_spec.get("call") == "codexbridge-agent":
            from .agent_contracts import (
                codex_agent_i4b_registry,
                validate_agent_wire,
            )

            validate_agent_wire(arguments, codex_agent_i4b_registry())
            task_spec["with"] = map_agent_operation_expressions(
                arguments,
                lambda expression: root_agent_validation_expression(expression, node_pointer),
            )
        elif type(arguments) in (dict, list):
            task_spec["with"] = transform_expression_tree(arguments, node_pointer, "operation")
        for section, phase in (("output", "output"), ("export", "export")):
            config = task_spec.get(section)
            if type(config) is dict and "as" in config:
                config["as"] = root_validation_expression(config["as"], node_pointer, phase)

    def transform_expression_tree(value: Any, node_pointer: str, phase: str) -> Any:
        if type(value) is str:
            return root_validation_expression(value, node_pointer, phase)
        if type(value) is dict:
            return {
                key: transform_expression_tree(child, node_pointer, phase)
                for key, child in value.items()
            }
        if type(value) is list:
            return [transform_expression_tree(child, node_pointer, phase) for child in value]
        return value

    def walk(tasks: object, scope_pointer: str) -> None:
        if type(tasks) is not list:
            return
        for index, item in enumerate(tasks):
            if type(item) is not dict or len(item) != 1:
                continue
            task_name, task_spec = next(iter(item.items()))
            if type(task_name) is not str or type(task_spec) is not dict:
                continue
            node_pointer = f"{scope_pointer}/{index}/{_escape_pointer_segment(task_name)}"
            loop = loops.get(node_pointer)
            metadata = task_spec.get("metadata")
            if type(metadata) is dict and LOOP_MARKER_KEY in metadata:
                remaining = {
                    key: value for key, value in metadata.items() if key != LOOP_MARKER_KEY
                }
                if remaining:
                    task_spec["metadata"] = remaining
                else:
                    task_spec.pop("metadata")
            if loop is not None and loop.mode in {"while", "repeat-until"}:
                task_spec["for"] = {
                    "in": "${ [0] }",
                    "each": item_name,
                    "at": loop.at_name,
                }
            normalize_task_expressions(task_spec, node_pointer)
            if task_spec.get("call") == LOOP_CONTROL_TARGET:
                task_spec.clear()
                task_spec["set"] = {"_d5_validation_placeholder": True}
            elif task_spec.get("call") == "codexbridge-variable":
                arguments = task_spec.get("with")
                if type(arguments) is not dict:
                    _fail("scope_mutation_invalid")
                owner_scope = arguments.get("scope")
                declaration_id = arguments.get("declaration_id")
                if type(owner_scope) is not str or type(declaration_id) is not str:
                    _fail("scope_mutation_invalid")
                try:
                    validate_scoped_variable_owner(
                        plan,
                        node_pointer,
                        "operation",
                        owner_scope,
                        declaration_id,
                    )
                except StructuredLoopError:
                    _fail("scope_mutation_invalid")
                arguments["scope"] = "workflow"
            if "do" in task_spec:
                walk(task_spec["do"], f"{node_pointer}/do")

    walk(validation.get("do"), "/do")
    contract_value: dict[str, Any] = {
        "contract_version": strict_contract.contract_version,
        "input_schema": strict_contract.input_schema,
        "output_schema": strict_contract.output_schema,
        "variables": deepcopy(strict_contract.variables),
    }
    next_name = 0
    for declaration in contract_value["variables"]:
        if declaration.get("owner_scope") != "workflow":
            declaration["owner_scope"] = "workflow"
            declaration["name"] = f"__d5_validation_{next_name}"
            next_name += 1
    return validation, compile_contract(contract_value)


def _validate_jq_name(value: object) -> str:
    if type(value) is not str:
        _fail("loop_index_name_invalid")
    if _JQ_NAME.fullmatch(value) is None or value in _RESERVED_JQ_NAMES:
        _fail("loop_index_name_invalid")
    return value


def _parse_marker(value: object) -> _Marker:
    if type(value) is not dict:
        _fail("loop_marker_invalid")
    mode = value.get("mode")
    if type(mode) is not str:
        _fail("loop_mode_invalid")
    if mode == "for":
        allowed = {"version", "mode"}
    elif mode in {"while", "repeat-until"}:
        allowed = {"version", "mode", "condition", "max_iterations", "at"}
    else:
        _fail("loop_mode_invalid")
    if (
        type(value.get("version")) is not int
        or value["version"] != LOOP_MARKER_VERSION
        or set(value) - allowed
    ):
        _fail("loop_marker_invalid")
    if mode == "for":
        if set(value) != {"version", "mode"}:
            _fail("loop_marker_invalid")
        return _Marker(mode, None, None, None)
    if not {"version", "mode", "condition", "max_iterations"}.issubset(value):
        _fail("loop_marker_invalid")
    condition = value["condition"]
    limit = value["max_iterations"]
    at_name = _validate_jq_name(value.get("at", "index"))
    if type(condition) is not str:
        _fail("loop_marker_invalid")
    _required_expression(condition)
    if type(limit) is int:
        if limit <= 0:
            _fail("loop_limit_invalid")
        checked_limit: int | str = limit
    elif type(limit) is str:
        _required_expression(limit)
        checked_limit = limit
    else:
        _fail("loop_limit_invalid")
    return _Marker(mode, condition, checked_limit, at_name)


def _check_action_shape(task_spec: dict[str, Any], *, for_task: bool) -> None:
    actions = set(task_spec) & _TASK_ACTION_KEYS
    expected = {"for", "do"} if for_task else {"do"}
    if actions != expected:
        _fail("loop_task_shape_invalid")


def _read_for_spec(
    value: object,
    variable_names: frozenset[str],
) -> tuple[str, str, str]:
    if type(value) is not dict or set(value) - {"in", "each", "at"} or "in" not in value:
        _fail("for_task_shape_invalid")
    expression = _compile_expression(value["in"], variable_names | {"context", "input"})
    each_name = value.get("each", "item")
    at_name = value.get("at", "index")
    each = _validate_jq_name(each_name)
    at = _validate_jq_name(at_name)
    if each == at:
        _fail("for_index_names_conflict")
    return expression, each, at


_COMPILED_CONTRACT_FIELD_NAMES = tuple(item.name for item in fields(CompiledContract))


def _compiled_contract_cache_values(contract: object) -> tuple[str | None, ...] | None:
    if type(contract) is not CompiledContract:
        return None
    values = tuple(getattr(contract, name) for name in _COMPILED_CONTRACT_FIELD_NAMES)
    if any(type(value) is not str and value is not None for value in values):
        return None
    return cast(tuple[str | None, ...], values)


def _definition_has_jq_module_expression(value: object) -> bool:
    if type(value) is str:
        if value.startswith("${") and value.endswith("}"):
            return has_jq_module_reference_candidate(value[2:-1])
        return False
    if type(value) is list:
        return any(_definition_has_jq_module_expression(child) for child in value)
    if type(value) is dict:
        return any(_definition_has_jq_module_expression(child) for child in value.values())
    return False


def _structured_loop_plan_cache_key(
    definition: object,
    strict_contract: CompiledContract | None,
) -> tuple[str, tuple[str | None, ...]] | None:
    if type(definition) is not dict or type(strict_contract) is not CompiledContract:
        return None
    contract_values = _compiled_contract_cache_values(strict_contract)
    if contract_values is None:
        return None
    definition_json = strict_json_value_cache_key(definition)
    if definition_json is None or _definition_has_jq_module_expression(definition):
        return None
    tasks = definition.get("do")
    if type(tasks) is not list:
        return None
    try:
        if not _has_d5_syntax(tasks):
            return None
    except Exception:
        # Preserve the original compiler's validation and error ordering.
        return None
    return definition_json, contract_values


@lru_cache(maxsize=16)
def _compile_structured_loop_plan_cached(
    definition_json: str,
    contract_values: tuple[str | None, ...],
) -> StructuredLoopPlan:
    definition = json.loads(definition_json)
    contract_kwargs = dict(zip(_COMPILED_CONTRACT_FIELD_NAMES, contract_values, strict=True))
    contract = CompiledContract(**cast(dict[str, Any], contract_kwargs))
    return _compile_structured_loop_plan(definition, strict_contract=contract)


def compile_structured_loop_plan(
    definition: object,
    *,
    strict_contract: CompiledContract | None,
) -> StructuredLoopPlan:
    """Compile D5 syntax, reusing only immutable content-keyed plans."""
    cache_key = _structured_loop_plan_cache_key(definition, strict_contract)
    if cache_key is None:
        return _compile_structured_loop_plan(definition, strict_contract=strict_contract)
    return _compile_structured_loop_plan_cached(*cache_key)


def _compile_structured_loop_plan(
    definition: object,
    *,
    strict_contract: CompiledContract | None,
) -> StructuredLoopPlan:
    """Compile explicit D5 loop syntax to an immutable static structure plan."""
    contract = _validate_contract_type(strict_contract)
    if type(definition) is not dict:
        _fail("task_tree_invalid")
    tasks = _validate_task_list_shape(definition.get("do"))
    if not _has_d5_syntax(tasks):
        if contract is not None and any(
            item.owner_scope != "workflow" for item in _contract_declarations(contract)
        ):
            _fail("nonroot_scope_requires_d5_marker")
        root = StaticScopeFrame("workflow", "workflow", None, None, ())
        return StructuredLoopPlan(False, (root,), (), (), (), (), (), ())
    if contract is None:
        _fail("strict_contract_required")

    declarations = _contract_declarations(contract)
    root_frame = StaticScopeFrame("workflow", "workflow", None, None, ())
    frames: list[StaticScopeFrame] = [root_frame]
    frame_paths = {root_frame.scope_path}
    phase_drafts: list[tuple[str, str, tuple[str, ...], str | None, str | None]] = []
    task_drafts: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
    loops: list[_LoopDraft] = []
    controls: list[LoopControlPlan] = []
    agents: list[_AgentDraft] = []
    job_targets: set[str] = set()

    def add_frame(
        scope_path: str,
        frame_kind: str,
        owner_node_pointer: str,
        parent_scopes: tuple[str, ...],
        enclosing_loop_pointers: tuple[str, ...],
    ) -> None:
        if scope_path in frame_paths:
            _fail("scope_path_duplicate")
        frame_paths.add(scope_path)
        frames.append(
            StaticScopeFrame(
                scope_path,
                frame_kind,
                owner_node_pointer,
                parent_scopes[-1] if parent_scopes else "workflow",
                enclosing_loop_pointers,
            )
        )

    def add_phase(
        node_pointer: str,
        phase: str,
        scope_paths: tuple[str, ...],
        at_name: str | None = None,
        at_value_phase: str | None = None,
    ) -> None:
        phase_drafts.append((node_pointer, phase, scope_paths, at_name, at_value_phase))

    def walk(
        task_list: list[Any],
        list_pointer: str,
        scope_paths: tuple[str, ...],
        loop_stack: tuple[_LoopDraft, ...],
        jq_variables: frozenset[str],
    ) -> None:
        for index, task_item in enumerate(task_list):
            task_name, task_spec = next(iter(task_item.items()))
            node_pointer = f"{list_pointer}/{index}/{_escape_pointer_segment(task_name)}"
            enclosing_loop_pointers = tuple(loop.node_pointer for loop in loop_stack)
            task_drafts.append((node_pointer, enclosing_loop_pointers, scope_paths))

            metadata = task_spec.get("metadata")
            marker_value: object | None = None
            marker_present = type(metadata) is dict and LOOP_MARKER_KEY in metadata
            if marker_present:
                marker_value = metadata[LOOP_MARKER_KEY]
            marker = _parse_marker(marker_value) if marker_present else None
            has_for = "for" in task_spec
            has_do = "do" in task_spec
            target = task_spec.get("call")
            is_control = target == LOOP_CONTROL_TARGET

            if is_control:
                if set(task_spec) != {"call", "with"}:
                    _fail("loop_control_shape_invalid")
                arguments = task_spec.get("with")
                if (
                    type(arguments) is not dict
                    or set(arguments) != {"operation"}
                    or type(arguments.get("operation")) is not str
                    or arguments["operation"] not in {"break", "continue"}
                ):
                    _fail("loop_control_shape_invalid")
                if not loop_stack:
                    _fail("loop_control_outside_loop")
                target_loop = loop_stack[-1]
                if not target_loop.marked:
                    _fail("loop_control_target_unmarked")
                controls.append(
                    LoopControlPlan(
                        node_pointer,
                        arguments["operation"],
                        target_loop.node_pointer,
                        enclosing_loop_pointers,
                        scope_paths,
                    )
                )
            elif type(target) is str:
                if target in {"codex-job", "mock-job"}:
                    job_targets.add(target)
                elif target == "codexbridge-agent":
                    agents.append(
                        _AgentDraft(
                            node_pointer,
                            tuple(
                                (loop.node_pointer, loop.marked)
                                for loop in loop_stack
                                if loop.mode == "for"
                            ),
                        )
                    )

            if marker is not None:
                if marker.mode == "for":
                    if not has_for or not has_do:
                        _fail("loop_marker_shape_mismatch")
                elif has_for or not has_do:
                    _fail("loop_marker_shape_mismatch")

            if has_for:
                if not has_do:
                    _fail("for_task_shape_invalid")
                if "while" in task_spec:
                    _fail("for_task_shape_invalid")
                _check_action_shape(task_spec, for_task=True)
                body = _validate_task_list_shape(task_spec["do"])
                collection, each_name, at_name = _read_for_spec(task_spec["for"], jq_variables)
                if marker is not None and marker.mode != "for":
                    _fail("loop_marker_shape_mismatch")
                loop_path = node_pointer
                iteration_path = f"{node_pointer}/do"
                add_frame(loop_path, "loop", node_pointer, scope_paths, enclosing_loop_pointers)
                add_frame(
                    iteration_path,
                    "iteration",
                    node_pointer,
                    (*scope_paths, loop_path),
                    (*enclosing_loop_pointers, node_pointer),
                )
                body_scopes = (*scope_paths, loop_path, iteration_path)
                loop = _LoopDraft(
                    node_pointer=node_pointer,
                    mode="for",
                    marked=marker is not None,
                    enclosing_loop_pointers=enclosing_loop_pointers,
                    loop_scope_path=loop_path,
                    iteration_scope_path=iteration_path,
                    collection_expression=collection,
                    each_name=each_name,
                    at_name=at_name,
                    condition=None,
                    max_iterations=None,
                    phase_visibility=[],
                )
                loops.append(loop)
                add_phase(node_pointer, "entry", scope_paths)
                add_phase(node_pointer, "body", body_scopes, at_name, "iteration_index")
                add_phase(node_pointer, "output", scope_paths)
                add_phase(node_pointer, "export", scope_paths)
                walk(
                    body,
                    iteration_path,
                    body_scopes,
                    (*loop_stack, loop),
                    jq_variables | {each_name, at_name},
                )
                continue

            if marker is not None and marker.mode in {"while", "repeat-until"}:
                _check_action_shape(task_spec, for_task=False)
                body = _validate_task_list_shape(task_spec["do"])
                conditional_at_name = marker.at_name
                if (
                    conditional_at_name is None
                    or marker.condition is None
                    or marker.max_iterations is None
                ):
                    _fail("loop_marker_invalid")
                loop_variables = jq_variables | {
                    conditional_at_name,
                    "context",
                    "input",
                    "cbvars",
                }
                _compile_expression(marker.condition, loop_variables)
                if type(marker.max_iterations) is str:
                    _compile_expression(
                        marker.max_iterations,
                        jq_variables | {"context", "input", "cbvars"},
                    )
                loop_path = node_pointer
                iteration_path = f"{node_pointer}/do"
                add_frame(loop_path, "loop", node_pointer, scope_paths, enclosing_loop_pointers)
                add_frame(
                    iteration_path,
                    "iteration",
                    node_pointer,
                    (*scope_paths, loop_path),
                    (*enclosing_loop_pointers, node_pointer),
                )
                body_scopes = (*scope_paths, loop_path, iteration_path)
                loop = _LoopDraft(
                    node_pointer=node_pointer,
                    mode=marker.mode,
                    marked=True,
                    enclosing_loop_pointers=enclosing_loop_pointers,
                    loop_scope_path=loop_path,
                    iteration_scope_path=iteration_path,
                    collection_expression=None,
                    each_name=None,
                    at_name=conditional_at_name,
                    condition=marker.condition,
                    max_iterations=marker.max_iterations,
                    phase_visibility=[],
                )
                loops.append(loop)
                add_phase(node_pointer, "entry", scope_paths)
                if marker.mode == "while":
                    add_phase(
                        node_pointer,
                        "condition_pre",
                        (*scope_paths, loop_path),
                        conditional_at_name,
                        "candidate_iteration_index",
                    )
                add_phase(
                    node_pointer,
                    "body",
                    body_scopes,
                    conditional_at_name,
                    "iteration_index",
                )
                if marker.mode == "repeat-until":
                    add_phase(
                        node_pointer,
                        "condition_post",
                        (*scope_paths, loop_path),
                        conditional_at_name,
                        "completed_iteration_index",
                    )
                add_phase(node_pointer, "output", scope_paths)
                add_phase(node_pointer, "export", scope_paths)
                walk(
                    body,
                    iteration_path,
                    body_scopes,
                    (*loop_stack, loop),
                    jq_variables | {conditional_at_name},
                )
                continue

            if marker is not None:
                _fail("loop_marker_shape_mismatch")

            if has_do:
                _check_action_shape(task_spec, for_task=False)
                body = _validate_task_list_shape(task_spec["do"])
                nested_path = f"{node_pointer}/do"
                add_frame(
                    nested_path,
                    "nested_do",
                    node_pointer,
                    scope_paths,
                    enclosing_loop_pointers,
                )
                body_scopes = (*scope_paths, nested_path)
                add_phase(node_pointer, "entry", scope_paths)
                add_phase(node_pointer, "body", body_scopes)
                add_phase(node_pointer, "output", scope_paths)
                add_phase(node_pointer, "export", scope_paths)
                walk(body, nested_path, body_scopes, loop_stack, jq_variables)

    walk(tasks, "/do", ("workflow",), (), frozenset({"cbvars"}))

    if job_targets:
        _fail("job_call_mixed_with_d5")
    for agent in agents:
        if any(not marked for _, marked in agent.enclosing_for_markers):
            _fail("agent_under_unmarked_for")

    for declaration in declarations:
        if declaration.owner_scope not in frame_paths:
            _fail("owner_scope_unknown")

    def visible_declaration_ids(scope_paths: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            item.declaration_id for item in declarations if item.owner_scope in scope_paths
        )

    phase_scopes = tuple(
        ScopePhaseVisibility(
            node_pointer,
            phase,
            scope_paths,
            visible_declaration_ids(scope_paths),
            at_name,
            at_value_phase,
        )
        for node_pointer, phase, scope_paths, at_name, at_value_phase in phase_drafts
    )
    phase_by_node: dict[str, list[ScopePhaseVisibility]] = {}
    declaration_visibility: dict[str, list[tuple[str, str]]] = {
        item.declaration_id: [] for item in declarations
    }
    for phase in phase_scopes:
        phase_by_node.setdefault(phase.node_pointer, []).append(phase)
        for declaration in declarations:
            if declaration.owner_scope in phase.visible_scope_paths:
                declaration_visibility[declaration.declaration_id].append(
                    (phase.node_pointer, phase.phase)
                )

    task_scopes = tuple(
        TaskScopePlan(
            node_pointer,
            enclosing_loop_pointers,
            scope_paths,
            visible_declaration_ids(scope_paths),
        )
        for node_pointer, enclosing_loop_pointers, scope_paths in task_drafts
    )
    loop_plans = tuple(
        LoopPlan(
            loop.node_pointer,
            loop.mode,
            loop.marked,
            loop.enclosing_loop_pointers,
            loop.loop_scope_path,
            loop.iteration_scope_path,
            loop.collection_expression,
            loop.each_name,
            loop.at_name,
            loop.condition,
            loop.max_iterations,
            tuple(phase_by_node.get(loop.node_pointer, ())),
        )
        for loop in loops
    )
    declaration_plans = tuple(
        VariableScopePlan(
            declaration.declaration_id,
            declaration.owner_scope,
            tuple(declaration_visibility[declaration.declaration_id]),
        )
        for declaration in declarations
    )
    agent_plans = tuple(
        AgentLoopPlan(
            agent.node_pointer,
            tuple(pointer for pointer, _marked in agent.enclosing_for_markers),
            all(marked for _pointer, marked in agent.enclosing_for_markers),
        )
        for agent in agents
    )
    plan = StructuredLoopPlan(
        True,
        tuple(frames),
        phase_scopes,
        task_scopes,
        declaration_plans,
        loop_plans,
        tuple(controls),
        agent_plans,
    )
    return _rewrite_loop_expressions(plan, contract)


__all__ = [
    "AgentLoopPlan",
    "LOOP_CONTROL_TARGET",
    "LOOP_MARKER_KEY",
    "LOOP_MARKER_VERSION",
    "LoopControlPlan",
    "LoopPlan",
    "ScopePhaseVisibility",
    "StaticScopeFrame",
    "StructuredLoopError",
    "StructuredLoopPlan",
    "TaskScopePlan",
    "VariableScopePlan",
    "compile_structured_loop_plan",
    "normalize_structured_loop_validation_view",
    "rewrite_agent_operation_expressions",
    "rewrite_structured_loop_expression",
    "validate_scoped_variable_owner",
]
