from __future__ import annotations

import json
import math
import re
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import jq
import yaml
from jsonschema import Draft202012Validator

from .agent_contracts import AgentContractError, codex_agent_i4b_registry, validate_agent_wire
from .agent_prompt import collect_agent_operation_expressions
from .command_node import (
    DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES,
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    MAX_COMMAND_ARGV_BYTES,
    MAX_COMMAND_ARGV_COUNT,
    MAX_COMMAND_CWD_BYTES,
    MAX_COMMAND_OUTPUT_LIMIT_BYTES,
    MAX_COMMAND_TIMEOUT_SECONDS,
)
from .contracts import MAX_INPUT_BYTES, CompiledContract, canonical_json, parse_strict_json
from .job_adapter import JobRequestError, validate_mock_job_request
from .strict_variable_logic import (
    MISSING,
    StrictVariableLogicError,
    _pointer_segments,
    calculate_variable_candidate,
)
from .task_tree import TaskTreeClassificationError, classify_task_tree
from .terminal_message import (
    TerminalMessageError,
    terminal_message_settings_from_definition,
)
from .workflow_compile_cache import (
    compile_static_jq_expression,
    strict_json_value_cache_key,
)

if TYPE_CHECKING:
    from .strict_variable_runtime import StrictWorkflowVariableRuntimeAdapter

SCHEMA_PATH: Traversable = files("codex_bridge.workflows").joinpath("schema", "workflow.yaml")
SUPPORTED_TASKS = frozenset({"do", "set", "switch", "for", "call"})
SUPPORTED_DIRECTIVES = frozenset({"continue", "exit"})
_JQ_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_GIT_BASE_OID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z", re.ASCII)
_GIT_INDEX_FINGERPRINT = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_GIT_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
# Retained as the Phase 5E-0 fixture and historical evidence, not as a live allowlist.
SAFE_CODEX_JOB_PROMPT = (
    "2+2を計算し、外部ツール・コマンド・ファイル操作・Git操作・ネットワーク操作を行わず、"
    "回答本文に4の1文字だけを返すこと"
)


class OwsError(ValueError):
    """Raised when a workflow is invalid or outside this PoC's subset."""


def validate_codex_job_prompt(prompt: object) -> str:
    """Validate and preserve one literal Codex job prompt."""
    if not isinstance(prompt, str):
        raise OwsError("codex-job prompt must be a literal string")
    if not prompt or prompt.isspace():
        raise OwsError("codex-job prompt must not be empty or whitespace-only")
    try:
        encoded = prompt.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise OwsError("codex-job prompt must be valid UTF-8") from None
    if len(encoded) > 16 * 1024:
        raise OwsError("codex-job prompt exceeds the 16 KiB UTF-8 limit")
    if any(
        unicodedata.category(character) == "Cc" and character not in "\t\n\r"
        for character in prompt
    ):
        raise OwsError("codex-job prompt contains a disallowed control character")
    return prompt


@dataclass(frozen=True)
class _ScopeResult:
    value: Any
    exited: bool = False


class _DerivedExecutionComplete(BaseException):
    __slots__ = ("output",)

    def __init__(self, output: Any) -> None:
        self.output = output


def _execution_checkpoint_next_position(
    tasks: list[dict[str, Any]],
    names: list[str],
    scope_node_pointer: str,
    next_index: int | None,
    *,
    terminal: bool,
) -> dict[str, Any]:
    if terminal or next_index is None or next_index >= len(tasks):
        return {
            "scope_node_pointer": scope_node_pointer,
            "task_index": None,
            "node_pointer": None,
            "scope_terminal": True,
        }
    next_name = names[next_index]
    return {
        "scope_node_pointer": scope_node_pointer,
        "task_index": next_index,
        "node_pointer": (
            f"{scope_node_pointer}/{next_index}/{_escape_node_pointer_segment(next_name)}"
        ),
        "scope_terminal": False,
    }


class _StructuredLoopControlSignal(Exception):
    """Internal control transfer consumed only by its planned D5 loop."""

    def __init__(
        self,
        operation: str,
        target_loop_pointer: str,
        input_data: Any,
        *,
        source_node_pointer: str,
        source_task_identity: str,
        source_scope: str,
        source_iteration_vector: tuple[int, ...],
        source_ordinal: int,
    ) -> None:
        self.operation = operation
        self.target_loop_pointer = target_loop_pointer
        self.input_data = input_data
        self.source_node_pointer = source_node_pointer
        self.source_task_identity = source_task_identity
        self.source_scope = source_scope
        self.source_iteration_vector = source_iteration_vector
        self.source_ordinal = source_ordinal
        super().__init__(operation)


@dataclass(frozen=True)
class _InterpreterEvent:
    event_type: str
    node_id: str | None = None
    task_identity: str | None = None
    scope_identity: str | None = None
    operation: str | None = None
    iteration_ordinal: int | None = None
    branch_class: str | None = None
    case_index: int | None = None
    failure_phase: str | None = None
    iteration_vector: tuple[int, ...] | None = None
    task_ordinal: int | None = None
    target_node_pointer: str | None = None
    loop_mode: str | None = None
    control_kind: str | None = None
    target_loop_pointer: str | None = None
    termination: str | None = None
    propagated: bool | None = None


def _escape_node_pointer_segment(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


@dataclass
class _WorkflowContext:
    value: Any


StepRunner = Callable[[str, str, str, dict[str, Any], Any, dict[str, Any]], Any]
D6ChildCallHandler = Callable[
    [str, str, dict[str, Any], Any, dict[str, Any], str, tuple[int, ...]], Any
]
D6PureActionHandler = Callable[
    [str, str, str, dict[str, Any], Any, dict[str, Any], str, tuple[int, ...]], Any
]
D6AgentActionHandler = Callable[
    [str, str, dict[str, Any], Any, dict[str, Any], str, tuple[int, ...]], Any
]
D6GitActionHandler = Callable[[str, str, dict[str, Any], dict[str, Any], str, tuple[int, ...]], Any]


def parse_workflow_text(text: str) -> dict[str, Any]:
    try:
        definition = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise OwsError(f"YAML parse failed: {error}") from error
    if not isinstance(definition, dict):
        raise OwsError("workflow YAML root must be an object")
    return definition


def load_workflow(
    path: Path,
    schema_path: Path | Traversable | None = None,
) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise OwsError(f"cannot read workflow file {path}: {error}") from error
    definition = parse_workflow_text(text)
    validate_workflow(definition, schema_path=schema_path)
    return definition


def validate_official_schema(
    definition: Any,
    schema_path: Path | Traversable | None = None,
) -> None:
    schema_resource = SCHEMA_PATH if schema_path is None else schema_path
    try:
        schema_text = schema_resource.read_text(encoding="utf-8")
    except OSError as load_error:
        raise OwsError(f"could not load official OWS v1.0.3 schema: {load_error}") from load_error

    definition_json = _official_schema_cache_definition_json(definition)
    try:
        if definition_json is None:
            _validate_official_schema_text(schema_text, definition)
        else:
            _validate_official_schema_cached(schema_text, definition_json)
    except OwsError:
        raise
    except (OSError, yaml.YAMLError, ValueError) as load_error:
        raise OwsError(f"could not load official OWS v1.0.3 schema: {load_error}") from load_error


def _official_schema_cache_definition_json(definition: Any) -> str | None:
    return strict_json_value_cache_key(definition)


def _validate_official_schema_text(schema_text: str, definition: Any) -> None:
    schema = yaml.safe_load(schema_text)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    errors = sorted(
        validator.iter_errors(definition),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        validation_error = errors[0]
        location = "/" + "/".join(str(part) for part in validation_error.absolute_path)
        raise OwsError(
            f"official OWS v1.0.3 schema violation at {location}: {validation_error.message}"
        )


@lru_cache(maxsize=16)
def _validate_official_schema_cached(schema_text: str, definition_json: str) -> None:
    _validate_official_schema_text(schema_text, json.loads(definition_json))


def validate_workflow(
    definition: Any,
    schema_path: Path | Traversable | None = None,
    *,
    codex_job_live: bool = False,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract | None = None,
) -> None:
    _validate_workflow(
        definition,
        schema_path,
        codex_job_live=codex_job_live,
        max_live_codex_jobs=max_live_codex_jobs,
        strict_contract=strict_contract,
        _allow_d6_calls=False,
    )


def _validate_workflow_for_d6(
    definition: Any,
    schema_path: Path | Traversable | None = None,
    *,
    codex_job_live: bool = False,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract,
) -> None:
    """Validate a static D6 definition without exposing the call to public save paths."""
    _validate_workflow(
        definition,
        schema_path,
        codex_job_live=codex_job_live,
        max_live_codex_jobs=max_live_codex_jobs,
        strict_contract=strict_contract,
        _allow_d6_calls=True,
    )


def _validate_workflow(
    definition: Any,
    schema_path: Path | Traversable | None = None,
    *,
    codex_job_live: bool = False,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract | None = None,
    _allow_d6_calls: bool,
) -> None:
    try:
        terminal_message_settings_from_definition(definition)
    except TerminalMessageError as error:
        raise OwsError(f"Workflow terminal message is invalid ({error.code})") from None

    if strict_contract is not None and type(definition) is dict:
        from .structured_loops import (
            StructuredLoopError,
            _has_d5_syntax,
            compile_structured_loop_plan,
            normalize_structured_loop_validation_view,
        )

        tasks = definition.get("do")
        has_d5_syntax = False
        if type(tasks) is list:
            try:
                has_d5_syntax = _has_d5_syntax(tasks)
            except (StructuredLoopError, AttributeError, RecursionError, StopIteration, TypeError):
                # Leave malformed task trees to the established subset validator.
                pass
        if has_d5_syntax:
            try:
                plan = compile_structured_loop_plan(
                    definition,
                    strict_contract=strict_contract,
                )
                if not plan.is_d5_revision:
                    raise StructuredLoopError("strict_contract_required")
                if plan.agent_calls:
                    if max_live_codex_jobs != 1:
                        raise OwsError("codexbridge-agent requires max_live_codex_jobs=1 sentinel")
                    validation_view, validation_contract = (
                        normalize_structured_loop_validation_view(
                            definition,
                            plan,
                            strict_contract,
                        )
                    )
                    _validate_d5_agent_validation_view(
                        definition,
                        plan,
                        validation_view,
                        strict_contract,
                        validation_contract,
                        schema_path=schema_path,
                        allow_d6_calls=_allow_d6_calls,
                    )
                else:
                    validation_view, validation_contract = (
                        normalize_structured_loop_validation_view(
                            definition,
                            plan,
                            strict_contract,
                        )
                    )
                    _validate_subset(
                        validation_view,
                        codex_job_live=codex_job_live,
                        max_live_codex_jobs=max_live_codex_jobs,
                        strict_contract=validation_contract,
                        _allow_d6_calls=_allow_d6_calls,
                    )
                    validate_official_schema(validation_view, schema_path=schema_path)
                return
            except StructuredLoopError:
                raise OwsError("D5 structured loop validation failed") from None

    _validate_subset(
        definition,
        codex_job_live=codex_job_live,
        max_live_codex_jobs=max_live_codex_jobs,
        strict_contract=strict_contract,
        _allow_d6_calls=_allow_d6_calls,
    )
    validate_official_schema(definition, schema_path=schema_path)
    if strict_contract is not None and any(
        variable.get("owner_scope") != "workflow" for variable in strict_contract.variables
    ):
        raise OwsError("non-root variable declarations require an explicit D5 marker")


def _validate_d5_agent_validation_view(
    original_definition: Any,
    plan: object,
    validation_view: Any,
    original_contract: CompiledContract,
    validation_contract: CompiledContract,
    *,
    schema_path: Path | Traversable | None = None,
    allow_d6_calls: bool = False,
) -> None:
    """Validate a normalized D5 view with permission for its pinned Agent calls only."""
    from .structured_loops import (
        LOOP_CONTROL_TARGET,
        StructuredLoopPlan,
        compile_structured_loop_plan,
    )

    if (
        type(original_definition) is not dict
        or not isinstance(plan, StructuredLoopPlan)
        or not plan.is_d5_revision
        or not isinstance(original_contract, CompiledContract)
        or not isinstance(validation_contract, CompiledContract)
    ):
        raise OwsError("D5 Agent validation view mismatch")
    try:
        verified_plan = compile_structured_loop_plan(
            original_definition,
            strict_contract=original_contract,
        )
        original_calls = classify_task_tree(original_definition, strict_contract=True)
        normalized_calls = classify_task_tree(validation_view, strict_contract=True)
    except Exception:
        raise OwsError("D5 Agent validation view mismatch") from None
    if verified_plan != plan:
        raise OwsError("D5 Agent validation view mismatch")

    control_plans = {control.node_pointer: control for control in plan.controls}
    control_calls = [call for call in original_calls.calls if call.target == LOOP_CONTROL_TARGET]
    original_tasks: dict[str, tuple[str, dict[str, Any]]] = {}

    def index_tasks(tasks: list[Any], scope_pointer: str) -> None:
        for index, task in enumerate(tasks):
            task_name, task_spec = next(iter(task.items()))
            node_pointer = f"{scope_pointer}/{index}/{_escape_node_pointer_segment(task_name)}"
            original_tasks[node_pointer] = (task_name, task_spec)
            if "do" in task_spec:
                index_tasks(task_spec["do"], f"{node_pointer}/do")

    index_tasks(original_definition["do"], "/do")
    actual_control_pointers = {call.node_pointer for call in control_calls}
    if (
        len(control_calls) != len(control_plans)
        or actual_control_pointers != set(control_plans)
        or len(actual_control_pointers) != len(control_calls)
    ):
        raise OwsError("D5 Agent validation view mismatch")
    for call in control_calls:
        control = control_plans.get(call.node_pointer)
        indexed = original_tasks.get(call.node_pointer)
        if control is None or indexed is None:
            raise OwsError("D5 Agent validation view mismatch")
        _task_name, task_spec = indexed
        target_loop = next(
            (loop for loop in plan.loops if loop.node_pointer == control.target_loop_pointer),
            None,
        )
        if (
            call.target != LOOP_CONTROL_TARGET
            or set(task_spec) != {"call", "with"}
            or task_spec.get("call") != LOOP_CONTROL_TARGET
            or task_spec.get("with") != {"operation": control.operation}
            or control.operation not in {"break", "continue"}
            or not control.enclosing_loop_pointers
            or control.target_loop_pointer != control.enclosing_loop_pointers[-1]
            or target_loop is None
            or not target_loop.marked
        ):
            raise OwsError("D5 Agent validation view mismatch")

    if any(
        call.target == LOOP_CONTROL_TARGET or call.node_pointer in control_plans
        for call in normalized_calls.calls
    ):
        raise OwsError("D5 Agent validation view mismatch")

    def call_identity(
        classification: Any,
        *,
        excluded_pointers: frozenset[str] = frozenset(),
    ) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            sorted(
                (call.node_pointer, call.target, call.task_name)
                for call in classification.calls
                if call.node_pointer not in excluded_pointers
            )
        )

    original_agent_pointers = {call.node_pointer for call in original_calls.agent_calls}
    normalized_agent_pointers = {call.node_pointer for call in normalized_calls.agent_calls}
    planned_agent_pointers = {call.node_pointer for call in plan.agent_calls}
    allowed_agent_pointers = {
        call.node_pointer for call in plan.agent_calls if call.eligible_for_future
    }
    if (
        call_identity(original_calls, excluded_pointers=frozenset(control_plans))
        != call_identity(normalized_calls)
        or original_agent_pointers != normalized_agent_pointers
        or original_agent_pointers != planned_agent_pointers
        or any(not call.eligible_for_future for call in plan.agent_calls)
        or any(
            call.node_pointer not in allowed_agent_pointers
            for call in normalized_calls.agent_calls_under_for
        )
    ):
        raise OwsError("D5 Agent validation view mismatch")

    _validate_subset(
        validation_view,
        codex_job_live=True,
        max_live_codex_jobs=1,
        strict_contract=validation_contract,
        _d5_agent_call_pointers=frozenset(allowed_agent_pointers),
        _allow_d6_calls=allow_d6_calls,
    )
    validate_official_schema(validation_view, schema_path=schema_path)


def _validate_dataflow_config(
    config: Any,
    *,
    config_name: str,
    expression_key: str,
    path: str,
    jq_variables: frozenset[str],
    strict_contract: CompiledContract | None = None,
) -> None:
    if not isinstance(config, dict):
        raise OwsError(f"unsupported {config_name} configuration at {path}; expected an object")
    unsupported = set(config) - {expression_key}
    if unsupported:
        key = sorted(unsupported)[0]
        raise OwsError(f"unsupported {config_name} property '{key}' at {path}")
    if expression_key not in config:
        return
    expression = config[expression_key]
    if not isinstance(expression, str):
        raise OwsError(
            f"unsupported {config_name}.{expression_key} type at {path}; "
            "only strict jq expression strings are supported"
        )
    _compile_required_expression(
        expression,
        f"{path}.{expression_key}",
        jq_variables,
        strict_contract=strict_contract,
    )


def _validate_max_live_codex_jobs(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 10:
        raise OwsError("max_live_codex_jobs must be an integer from 1 to 10")
    return value


_THREE_JOB_INPUT_FROM = "${ {issues: (.issues | sort_by(.number))} }"
_THREE_JOB_PROMPT_PREFIX = "Reply with only the synthetic issue number: "
_THREE_JOB_PROMPT_FROM = "${ .number | tostring }"
_THREE_JOB_OUTPUT_AS = (
    "${ {number: $input.number, status: .status, job_id: .job_id, "
    "request_key: .request_key, final_text: .result.final_text} }"
)
_THREE_ITEM_INPUT_FROM = "${ {items: .items} }"
_THREE_ITEM_PROMPT_FROM = "${ .prompt }"
_THREE_ITEM_OUTPUT_AS = (
    "${ {id: $input.id, status: .status, job_id: .job_id, "
    "request_key: .request_key, final_text: .result.final_text} }"
)
_THREE_ITEM_RESULT_AS = (
    "${ {results: ., summary: {total: length, "
    'succeeded: ([.[] | select(.status == "SUCCEEDED")] | length), '
    'skipped: ([.[] | select(.status == "skipped")] | length)}} }'
)
_THREE_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z", re.ASCII)


def three_live_codex_job_input_kind(definition: Any) -> str:
    """Return the fixed three-job input contract selected by a template."""
    if not isinstance(definition, dict):
        raise OwsError("three-job workflow definition must be an object")
    input_config = definition.get("input")
    if input_config == {"from": _THREE_JOB_INPUT_FROM}:
        return "issues"
    if input_config == {"from": _THREE_ITEM_INPUT_FROM}:
        return "items"
    raise OwsError("three-job workflow must select the fixed issues or items input shape")


def validate_three_live_codex_job_input(
    input_data: Any, *, input_kind: str = "issues"
) -> tuple[dict[str, Any], ...]:
    """Validate and sort the bounded synthetic input used by the three-job mode."""
    if input_kind == "items":
        return validate_three_live_codex_items_input(input_data)
    if input_kind != "issues":
        raise OwsError("three-job input kind must be issues or items")
    if not isinstance(input_data, dict) or set(input_data) != {"issues"}:
        raise OwsError("three-job input must contain only an issues array")
    issues = input_data["issues"]
    if not isinstance(issues, list) or len(issues) > 4:
        raise OwsError("three-job input issues must be an array with at most four items")

    numbers: set[int] = set()
    enabled_count = 0
    normalized: list[dict[str, Any]] = []
    for issue in issues:
        if not isinstance(issue, dict) or set(issue) != {"number", "enabled"}:
            raise OwsError("each three-job issue must contain only number and enabled")
        number = issue["number"]
        enabled = issue["enabled"]
        if type(number) is not int or number <= 0 or number in numbers:
            raise OwsError("three-job issue numbers must be unique positive integers")
        if type(enabled) is not bool:
            raise OwsError("three-job issue enabled values must be booleans")
        numbers.add(number)
        enabled_count += int(enabled)
        normalized.append({"number": number, "enabled": enabled})
    if enabled_count > 3:
        raise OwsError("three-job input may enable at most three issues")
    return tuple(sorted(normalized, key=lambda issue: issue["number"]))


def validate_three_live_codex_items_input(input_data: Any) -> tuple[dict[str, Any], ...]:
    """Validate bounded item input while preserving its submitted order."""
    if not isinstance(input_data, dict) or set(input_data) != {"items"}:
        raise OwsError("three-job items input must contain only an items array")
    items = input_data["items"]
    if not isinstance(items, list) or len(items) > 4:
        raise OwsError("three-job items input must be an array with at most four items")

    identifiers: set[str] = set()
    enabled_count = 0
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "enabled", "prompt"}:
            raise OwsError("each three-job item must contain only id, enabled, and prompt")
        identifier = item["id"]
        enabled = item["enabled"]
        if (
            not isinstance(identifier, str)
            or _THREE_ITEM_ID.fullmatch(identifier) is None
            or identifier in identifiers
        ):
            raise OwsError("three-job item ids must be unique ASCII stable identifiers")
        if type(enabled) is not bool:
            raise OwsError("three-job item enabled values must be booleans")
        prompt = validate_codex_job_prompt(item["prompt"])
        identifiers.add(identifier)
        enabled_count += int(enabled)
        normalized.append({"id": identifier, "enabled": enabled, "prompt": prompt})
    if enabled_count > 3:
        raise OwsError("three-job items input may enable at most three items")
    return tuple(normalized)


def _validate_three_live_codex_job_shape(
    definition: dict[str, Any], tasks: list[Any]
) -> tuple[str, str]:
    if three_live_codex_job_input_kind(definition) == "items":
        return _validate_three_live_codex_items_shape(definition, tasks)
    if set(definition) != {"document", "evaluate", "input", "do"}:
        raise OwsError("three-job live mode requires only document, evaluate, input, and do")
    if definition.get("input") != {"from": _THREE_JOB_INPUT_FROM}:
        raise OwsError("three-job live mode requires the fixed ascending issue-number input sort")
    if len(tasks) != 1 or not isinstance(tasks[0], dict) or len(tasks[0]) != 1:
        raise OwsError("three-job live mode requires one top-level for task")
    for_name, for_task = next(iter(tasks[0].items()))
    if not isinstance(for_name, str) or not for_name or not isinstance(for_task, dict):
        raise OwsError("three-job live mode requires a named top-level for task")
    if set(for_task) != {"for", "do"}:
        raise OwsError("three-job live for task may contain only for and do")
    if for_task.get("for") != {"in": "${ .issues }", "each": "issue", "at": "index"}:
        raise OwsError("three-job live mode requires the fixed issue loop")
    body = for_task.get("do")
    if not isinstance(body, list) or len(body) != 3:
        raise OwsError("three-job live loop requires switch, codex-job, and skip tasks")
    if any(not isinstance(item, dict) or len(item) != 1 for item in body):
        raise OwsError("three-job live loop requires three named tasks")
    body_names = [next(iter(item)) for item in body]
    if (
        any(not isinstance(name, str) or not name for name in body_names)
        or len(set(body_names)) != 3
    ):
        raise OwsError("three-job live loop task names must be distinct non-empty strings")
    switch_name, dispatch_name, skip_name = body_names
    switch_task = body[0][switch_name]
    dispatch_task = body[1][dispatch_name]
    skip_task = body[2][skip_name]
    if not isinstance(switch_task, dict) or set(switch_task) != {"switch"}:
        raise OwsError("three-job live loop must start with one switch task")
    if switch_task["switch"] != [
        {"enabled": {"when": "${ $issue.enabled == true }", "then": dispatch_name}},
        {"disabled": {"then": skip_name}},
    ]:
        raise OwsError("three-job live switch must dispatch enabled issues and skip the rest")
    if not isinstance(dispatch_task, dict) or set(dispatch_task) != {
        "input",
        "call",
        "with",
        "output",
        "then",
    }:
        raise OwsError("three-job live dispatch task has an unsupported shape")
    if (
        dispatch_task.get("input") != {"from": "${ {number: $issue.number} }"}
        or dispatch_task.get("call") != "codex-job"
        or dispatch_task.get("with")
        != {"prompt": _THREE_JOB_PROMPT_PREFIX, "prompt_from": _THREE_JOB_PROMPT_FROM}
        or dispatch_task.get("output") != {"as": _THREE_JOB_OUTPUT_AS}
        or dispatch_task.get("then") != "exit"
    ):
        raise OwsError("three-job live dispatch must use its fixed prompt, output, and exit flow")
    if not isinstance(skip_task, dict) or set(skip_task) != {"set"}:
        raise OwsError("three-job live loop must end with one skip set task")
    if skip_task["set"] != {
        "number": "${ $issue.number }",
        "status": "skipped",
        "job_id": None,
        "request_key": None,
        "final_text": None,
    }:
        raise OwsError("three-job live skip output has an unsupported shape")
    return for_name, dispatch_name


def _validate_three_live_codex_items_shape(
    definition: dict[str, Any], tasks: list[Any]
) -> tuple[str, str]:
    if set(definition) != {"document", "evaluate", "input", "output", "do"}:
        raise OwsError("three-job items mode requires document, evaluate, input, output, and do")
    if definition.get("output") != {"as": _THREE_ITEM_RESULT_AS}:
        raise OwsError("three-job items mode requires the fixed results and summary projection")
    if len(tasks) != 1 or not isinstance(tasks[0], dict) or len(tasks[0]) != 1:
        raise OwsError("three-job items mode requires one top-level for task")
    for_name, for_task = next(iter(tasks[0].items()))
    if not isinstance(for_name, str) or not for_name or not isinstance(for_task, dict):
        raise OwsError("three-job items mode requires a named top-level for task")
    if set(for_task) != {"for", "do"}:
        raise OwsError("three-job items for task may contain only for and do")
    if for_task.get("for") != {"in": "${ .items }", "each": "item", "at": "index"}:
        raise OwsError("three-job items mode requires the fixed input-order item loop")
    body = for_task.get("do")
    if not isinstance(body, list) or len(body) != 3:
        raise OwsError("three-job items loop requires switch, codex-job, and skip tasks")
    if any(not isinstance(item, dict) or len(item) != 1 for item in body):
        raise OwsError("three-job items loop requires three named tasks")
    body_names = [next(iter(item)) for item in body]
    if (
        any(not isinstance(name, str) or not name for name in body_names)
        or len(set(body_names)) != 3
    ):
        raise OwsError("three-job items loop task names must be distinct non-empty strings")
    switch_name, dispatch_name, skip_name = body_names
    switch_task = body[0][switch_name]
    dispatch_task = body[1][dispatch_name]
    skip_task = body[2][skip_name]
    if not isinstance(switch_task, dict) or set(switch_task) != {"switch"}:
        raise OwsError("three-job items loop must start with one switch task")
    if switch_task["switch"] != [
        {"enabled": {"when": "${ $item.enabled == true }", "then": dispatch_name}},
        {"disabled": {"then": skip_name}},
    ]:
        raise OwsError("three-job items switch must dispatch enabled items and skip the rest")
    if not isinstance(dispatch_task, dict) or set(dispatch_task) != {
        "input",
        "call",
        "with",
        "output",
        "then",
    }:
        raise OwsError("three-job items dispatch task has an unsupported shape")
    if (
        dispatch_task.get("input") != {"from": "${ {id: $item.id, prompt: $item.prompt} }"}
        or dispatch_task.get("call") != "codex-job"
        or dispatch_task.get("with") != {"prompt": "", "prompt_from": _THREE_ITEM_PROMPT_FROM}
        or dispatch_task.get("output") != {"as": _THREE_ITEM_OUTPUT_AS}
        or dispatch_task.get("then") != "exit"
    ):
        raise OwsError("three-job items dispatch must use the fixed prompt and output flow")
    if not isinstance(skip_task, dict) or set(skip_task) != {"set"}:
        raise OwsError("three-job items loop must end with one skip set task")
    if skip_task["set"] != {
        "id": "${ $item.id }",
        "status": "skipped",
        "job_id": None,
        "request_key": None,
        "final_text": None,
    }:
        raise OwsError("three-job items skip output has an unsupported shape")
    return for_name, dispatch_name


def _validate_two_live_codex_job_shape(definition: dict[str, Any], tasks: list[Any]) -> None:
    if "input" in definition or "output" in definition:
        raise OwsError("two-job live mode does not support top-level input or output")
    if len(tasks) != 2:
        raise OwsError("two-job live mode requires exactly two top-level codex-job calls")
    task_names: set[str] = set()
    for index, item in enumerate(tasks):
        expected_arguments = {"prompt"} if index == 0 else {"prompt", "prompt_from"}
        if not isinstance(item, dict) or len(item) != 1:
            raise OwsError("two-job live mode requires two named top-level codex-job calls")
        task_name, task_spec = next(iter(item.items()))
        if not isinstance(task_name, str) or not task_name or task_name in task_names:
            raise OwsError("two-job live mode requires distinct non-empty task names")
        task_names.add(task_name)
        if not isinstance(task_spec, dict) or set(task_spec) != {"call", "with"}:
            raise OwsError("two-job live tasks may contain only call and with")
        if task_spec.get("call") != "codex-job":
            raise OwsError("two-job live mode permits only codex-job calls")
        arguments = task_spec.get("with")
        if not isinstance(arguments, dict) or set(arguments) != expected_arguments:
            raise OwsError("two-job live mode has an invalid codex-job argument shape")
        if index == 0:
            validate_codex_job_prompt(arguments["prompt"])
        elif not isinstance(arguments["prompt"], str):
            raise OwsError("second codex-job prompt must be a literal string prefix")


def _validate_multi_live_codex_job_shape(
    definition: dict[str, Any], tasks: list[Any], max_live_codex_jobs: int
) -> None:
    if "input" in definition or "output" in definition:
        raise OwsError("multi-job live mode does not support top-level input or output")
    if not 1 <= len(tasks) <= max_live_codex_jobs:
        raise OwsError("multi-job live mode requires between one and its job limit calls")
    task_names: set[str] = set()
    for item in tasks:
        if not isinstance(item, dict) or len(item) != 1:
            raise OwsError("multi-job live mode requires named top-level codex-job calls")
        task_name, task_spec = next(iter(item.items()))
        if not isinstance(task_name, str) or not task_name or task_name in task_names:
            raise OwsError("multi-job live mode requires distinct non-empty task names")
        task_names.add(task_name)
        if not isinstance(task_spec, dict) or set(task_spec) != {"call", "with"}:
            raise OwsError("multi-job live tasks may contain only call and with")
        arguments = task_spec.get("with")
        if task_spec.get("call") != "codex-job" or not isinstance(arguments, dict):
            raise OwsError("multi-job live mode permits only codex-job calls")
        if set(arguments) not in ({"prompt"}, {"prompt", "prompt_from"}):
            raise OwsError("multi-job live mode has an invalid codex-job argument shape")
        if not isinstance(arguments.get("prompt"), str):
            raise OwsError("multi-job live prompts must be literal strings")
        if "prompt_from" not in arguments:
            validate_codex_job_prompt(arguments["prompt"])


def _validate_subset(
    definition: Any,
    *,
    codex_job_live: bool = False,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract | None = None,
    _d5_agent_call_pointers: frozenset[str] = frozenset(),
    _allow_d6_calls: bool = False,
) -> None:
    if type(_allow_d6_calls) is not bool:
        raise OwsError("strict workflow validation context is invalid")
    if type(_d5_agent_call_pointers) is not frozenset or any(
        type(pointer) is not str for pointer in _d5_agent_call_pointers
    ):
        raise OwsError("strict workflow validation context is invalid")
    if strict_contract is not None and not isinstance(strict_contract, CompiledContract):
        raise OwsError("strict workflow validation context is invalid")
    max_live_codex_jobs = _validate_max_live_codex_jobs(max_live_codex_jobs)
    if max_live_codex_jobs > 1 and not codex_job_live:
        raise OwsError(f"max_live_codex_jobs={max_live_codex_jobs} requires codex-job live mode")
    if not isinstance(definition, dict):
        raise OwsError("workflow definition must be an object")

    for key in definition:
        if key not in {"document", "evaluate", "do", "input", "output"}:
            if key == "use":
                raise OwsError("unsupported top-level use")
            raise OwsError(f"unsupported top-level key '{key}'")

    document = definition.get("document")
    if not isinstance(document, dict):
        raise OwsError("document must be an object")
    if document.get("dsl") != "1.0.3" or not isinstance(document.get("dsl"), str):
        raise OwsError("DSL version must be the string '1.0.3'")

    evaluate = definition.get("evaluate")
    if evaluate != {"language": "jq", "mode": "strict"}:
        raise OwsError("evaluate must explicitly set language=jq and mode=strict")

    if "input" in definition:
        _validate_dataflow_config(
            definition["input"],
            config_name="input",
            expression_key="from",
            path="input",
            jq_variables=frozenset(),
        )
    if "output" in definition:
        output_variables = {"context"}
        if strict_contract is not None:
            output_variables.add("cbvars")
        _validate_dataflow_config(
            definition["output"],
            config_name="output",
            expression_key="as",
            path="output",
            jq_variables=frozenset(output_variables),
            strict_contract=strict_contract,
        )

    tasks = definition.get("do")
    if not isinstance(tasks, list) or not tasks:
        raise OwsError("top-level do must be a non-empty task list")
    try:
        task_tree = classify_task_tree(definition, strict_contract=strict_contract is not None)
    except TaskTreeClassificationError as error:
        raise OwsError(str(error)) from None
    codex_calls, mock_calls, looped_codex_calls = _find_job_calls(tasks)
    agent_calls = task_tree.agent_calls
    if agent_calls and strict_contract is None:
        raise OwsError("codexbridge-agent requires a strict workflow contract")
    if agent_calls and max_live_codex_jobs != 1:
        raise OwsError("codexbridge-agent requires max_live_codex_jobs=1 sentinel")
    if any(
        call.node_pointer not in _d5_agent_call_pointers for call in task_tree.agent_calls_under_for
    ):
        raise OwsError("codexbridge-agent may not be nested under for")
    if codex_calls and not codex_job_live:
        raise OwsError("codex-job requires --codex-job-live")
    if codex_job_live:
        if (
            max_live_codex_jobs == 1
            and len(codex_calls) != 1
            and not (strict_contract is not None and not codex_calls)
        ):
            raise OwsError("codex-job live mode requires exactly one codex-job call")
        if max_live_codex_jobs == 2:
            _validate_two_live_codex_job_shape(definition, tasks)
            if len(codex_calls) != 2:
                raise OwsError("two-job live mode requires exactly two codex-job calls")
        if max_live_codex_jobs == 3:
            _validate_three_live_codex_job_shape(definition, tasks)
            if len(codex_calls) != 1 or not looped_codex_calls:
                raise OwsError(
                    "three-job live mode requires one codex-job call inside its fixed loop"
                )
        if max_live_codex_jobs >= 4:
            _validate_multi_live_codex_job_shape(definition, tasks, max_live_codex_jobs)
        if mock_calls:
            raise OwsError("codex-job live mode cannot be mixed with mock-job")
        if max_live_codex_jobs >= 4 and len(codex_calls) > max_live_codex_jobs:
            raise OwsError("codex-job call count exceeds max_live_codex_jobs")
        if looped_codex_calls and max_live_codex_jobs != 3:
            raise OwsError("codex-job may not be nested under for")
    _validate_task_list(
        tasks,
        "do",
        frozenset({"cbvars"}) if strict_contract is not None else frozenset(),
        codex_job_live=codex_job_live,
        max_live_codex_jobs=max_live_codex_jobs,
        strict_contract=strict_contract,
        _allow_d6_calls=_allow_d6_calls,
    )


def _find_job_calls(tasks: list[dict[str, Any]]) -> tuple[list[str], int, bool]:
    try:
        task_tree = classify_task_tree({"do": tasks}, strict_contract=False)
    except TaskTreeClassificationError as error:
        raise OwsError(str(error)) from None
    codex_calls = [call.task_name for call in task_tree.codex_job_calls]
    mock_calls = len(task_tree.mock_job_calls)
    looped_codex_calls = any(call.under_for for call in task_tree.codex_job_calls)
    return codex_calls, mock_calls, looped_codex_calls


def _validate_task_list(
    tasks: Any,
    scope_path: str,
    jq_variables: frozenset[str],
    *,
    codex_job_live: bool = False,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract | None = None,
    _allow_d6_calls: bool = False,
) -> None:
    if not isinstance(tasks, list) or not tasks:
        raise OwsError(f"{scope_path} must be a non-empty task list")

    names: list[str] = []
    parsed_tasks: list[tuple[str, str, dict[str, Any]]] = []
    for index, task_item in enumerate(tasks):
        if not isinstance(task_item, dict) or len(task_item) != 1:
            raise OwsError(f"{scope_path}[{index}] must contain exactly one named task")
        task_name, task_spec = next(iter(task_item.items()))
        if not isinstance(task_name, str) or not task_name:
            raise OwsError(f"{scope_path}[{index}] task name must be a non-empty string")
        if task_name in names:
            raise OwsError(f"duplicate task name '{task_name}' in {scope_path}")
        names.append(task_name)
        if not isinstance(task_spec, dict):
            raise OwsError(f"task '{task_name}' definition must be an object")

        rejected_attrs = {"if"}.intersection(task_spec)
        if rejected_attrs:
            attr = sorted(rejected_attrs)[0]
            raise OwsError(f"unsupported task attribute '{attr}' on '{task_name}'")

        operation, action = _task_action(task_name, task_spec)
        if operation not in SUPPORTED_TASKS:
            raise OwsError(f"unsupported task '{operation}' at {scope_path}[{index}]")
        unsupported = set(task_spec) - {
            "then",
            operation,
            "input",
            "output",
            "export",
            "metadata",
        }
        if operation == "for":
            unsupported = set(task_spec) - {
                "then",
                "for",
                "do",
                "input",
                "output",
                "export",
                "metadata",
            }
        elif operation == "call":
            unsupported = set(task_spec) - {
                "then",
                "call",
                "with",
                "input",
                "output",
                "export",
                "metadata",
            }
        if unsupported:
            key = sorted(unsupported)[0]
            raise OwsError(f"unsupported task key '{key}' on '{task_name}'")

        if "metadata" in task_spec:
            metadata = task_spec["metadata"]
            if not isinstance(metadata, dict):
                raise OwsError(f"task metadata on '{task_name}' must be an object")
            unsupported_metadata = set(metadata) - {"display_name"}
            if unsupported_metadata:
                key = sorted(unsupported_metadata, key=str)[0]
                raise OwsError(f"unsupported task metadata key '{key}' on '{task_name}'")
            if "display_name" in metadata and type(metadata["display_name"]) is not str:
                raise OwsError(f"task metadata.display_name on '{task_name}' must be a string")

        task_path = f"{scope_path}[{index}].{task_name}"
        if "input" in task_spec:
            _validate_dataflow_config(
                task_spec["input"],
                config_name="input",
                expression_key="from",
                path=f"{task_path}.input",
                jq_variables=jq_variables.union({"context"}),
                strict_contract=strict_contract,
            )
        if "output" in task_spec:
            _validate_dataflow_config(
                task_spec["output"],
                config_name="output",
                expression_key="as",
                path=f"{task_path}.output",
                jq_variables=jq_variables.union({"context", "input"}),
                strict_contract=strict_contract,
            )
        if "export" in task_spec:
            _validate_dataflow_config(
                task_spec["export"],
                config_name="export",
                expression_key="as",
                path=f"{task_path}.export",
                jq_variables=jq_variables.union({"context", "input", "output"}),
                strict_contract=strict_contract,
            )
        _validate_action(
            operation,
            action,
            task_name,
            task_path,
            jq_variables,
            codex_job_live=codex_job_live,
            max_live_codex_jobs=max_live_codex_jobs,
            strict_contract=strict_contract,
            _allow_d6_calls=_allow_d6_calls,
        )
        directive = task_spec.get("then")
        if directive is not None:
            _validate_directive_shape(directive, task_name)
        if operation == "switch" and directive is not None:
            raise OwsError(f"switch task '{task_name}' must put its flow directive in a case")
        parsed_tasks.append((task_name, operation, task_spec))

    name_to_index = {name: index for index, name in enumerate(names)}
    for task_name, operation, task_spec in parsed_tasks:
        targets: list[str] = []
        if operation == "switch":
            targets.extend(_switch_targets(task_spec["switch"], task_name))
        else:
            directive = task_spec.get("then")
            if isinstance(directive, str) and directive not in SUPPORTED_DIRECTIVES:
                targets.append(directive)
        for target in targets:
            if target not in name_to_index:
                raise OwsError(
                    f"jump target '{target}' from task '{task_name}' is not in the same do scope"
                )

    _reject_jump_cycles(parsed_tasks, name_to_index, scope_path)


def _task_action(task_name: str, task_spec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    action_keys = set(task_spec) - {"then", "input", "output", "export", "metadata"}
    if "call" in action_keys:
        operation = "call"
        action = {"call": task_spec["call"], "with": task_spec.get("with")}
    elif "for" in action_keys:
        operation = "for"
        action = {key: task_spec[key] for key in ("for", "do") if key in task_spec}
    elif "do" in action_keys:
        operation = "do"
        action = {"do": task_spec["do"]}
    elif len(action_keys) == 1:
        operation = next(iter(action_keys))
        action = {operation: task_spec[operation]}
    elif not action_keys:
        raise OwsError(f"task '{task_name}' has no task type")
    else:
        unsupported = sorted(action_keys - SUPPORTED_TASKS)
        if unsupported:
            operation = unsupported[0]
            raise OwsError(f"unsupported task '{operation}' on '{task_name}'")
        raise OwsError(f"task '{task_name}' must define exactly one task type")
    if operation not in SUPPORTED_TASKS:
        raise OwsError(f"unsupported task '{operation}' on '{task_name}'")
    return operation, action


def _non_looped_codex_job_task_identities(definition: Any) -> tuple[str, ...]:
    """Return job ledger identities using the Interpreter's OWS task paths.

    Strict profile 1 forbids Codex jobs beneath ``for``. Nested ``do`` scopes
    remain supported, so their identities follow ``_run_scope``'s task path
    convention exactly.
    """
    tasks = definition.get("do") if isinstance(definition, dict) else None
    if not isinstance(tasks, list):
        raise ValueError("strict workflow task list is invalid")
    identities: list[str] = []

    def walk(task_list: list[Any], scope_path: str) -> None:
        for index, task_item in enumerate(task_list):
            if not isinstance(task_item, dict) or len(task_item) != 1:
                raise ValueError("strict workflow task is invalid")
            task_name, task_spec = next(iter(task_item.items()))
            if not isinstance(task_name, str) or not isinstance(task_spec, dict):
                raise ValueError("strict workflow task is invalid")
            task_path = f"{scope_path}[{index}].{task_name}"
            operation, _action = _task_action(task_name, task_spec)
            if operation == "call" and task_spec.get("call") == "codex-job":
                identities.append(task_path)
            elif operation == "do":
                nested = task_spec.get("do")
                if not isinstance(nested, list):
                    raise ValueError("strict workflow scope is invalid")
                walk(nested, f"{task_path}.do")

    walk(tasks, "do")
    return tuple(identities)


def _strict_codex_job_task_identities(
    definition: Any,
    input_data: Any,
    max_live_codex_jobs: int,
) -> tuple[str, ...]:
    """Return strict job ledger identities using the Interpreter task paths."""
    if max_live_codex_jobs == 1:
        return _non_looped_codex_job_task_identities(definition)

    tasks = definition.get("do") if isinstance(definition, dict) else None
    if max_live_codex_jobs == 2:
        if not isinstance(tasks, list) or len(tasks) != 2:
            raise ValueError("two-job workflow task list is invalid")
        names: list[str] = []
        for task in tasks:
            if not isinstance(task, dict) or len(task) != 1:
                raise ValueError("two-job workflow task is invalid")
            name = next(iter(task))
            if not isinstance(name, str) or not name:
                raise ValueError("two-job workflow task name is invalid")
            names.append(name)
        return (f"do[0].{names[0]}", f"do[1].{names[1]}")

    if max_live_codex_jobs >= 4:
        identities = _non_looped_codex_job_task_identities(definition)
        if not 1 <= len(identities) <= max_live_codex_jobs:
            raise ValueError("multi-job workflow task list is invalid")
        return identities

    if max_live_codex_jobs != 3:
        raise ValueError("strict workflow job limit is invalid")
    if not isinstance(tasks, list) or len(tasks) != 1 or not isinstance(tasks[0], dict):
        raise ValueError("three-job workflow task list is invalid")
    for_name = next(iter(tasks[0]))
    for_task = tasks[0].get(for_name)
    body = for_task.get("do") if isinstance(for_task, dict) else None
    if not isinstance(body, list) or len(body) != 3 or not isinstance(body[1], dict):
        raise ValueError("three-job workflow loop body is invalid")
    dispatch_name = next(iter(body[1]))
    if not isinstance(for_name, str) or not isinstance(dispatch_name, str):
        raise ValueError("three-job workflow task names are invalid")
    input_kind = three_live_codex_job_input_kind(definition)
    items = validate_three_live_codex_job_input(input_data, input_kind=input_kind)
    return tuple(
        f"do[0].{for_name}.iteration[{index}].do[1].{dispatch_name}"
        for index, item in enumerate(items)
        if item["enabled"]
    )


def _validate_action(
    operation: str,
    action: dict[str, Any],
    task_name: str,
    task_path: str,
    jq_variables: frozenset[str],
    *,
    codex_job_live: bool = False,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract | None = None,
    _allow_d6_calls: bool = False,
) -> None:
    if operation == "call":
        target = action["call"]
        if target == "codexbridge-workflow":
            if not _allow_d6_calls:
                raise OwsError("unsupported call target 'codexbridge-workflow'")
            _validate_d6_workflow_call(
                action.get("with"),
                task_path,
                jq_variables,
                strict_contract,
            )
            return
        if target == "codexbridge-git":
            if not _allow_d6_calls:
                raise OwsError("unsupported call target 'codexbridge-git'")
            _validate_d6_git_call(
                action.get("with"),
                task_path,
                jq_variables.union({"context", "input"}),
                strict_contract,
            )
            return
        if target == "codexbridge-command":
            if not _allow_d6_calls:
                raise OwsError("unsupported call target 'codexbridge-command'")
            _validate_d6_command_call(
                action.get("with"),
                task_path,
                jq_variables.union({"context", "input"}),
                strict_contract,
            )
            return
        if target == "codexbridge-variable":
            if strict_contract is None:
                raise OwsError("unsupported call target 'codexbridge-variable'")
            _validate_strict_variable_call(
                action.get("with"),
                task_path,
                jq_variables.union({"context", "input"}),
                strict_contract,
            )
            return
        if target == "codex-job":
            if not codex_job_live:
                raise OwsError("codex-job requires --codex-job-live")
            arguments = action.get("with")
            if not isinstance(arguments, dict):
                raise OwsError("codex-job with must be an argument map")
            allowed_arguments = {"prompt"}
            if max_live_codex_jobs > 1:
                allowed_arguments.add("prompt_from")
            unsupported = set(arguments) - allowed_arguments
            if unsupported:
                key = sorted(unsupported)[0]
                raise OwsError(f"unsupported codex-job argument '{key}'")
            if set(arguments) not in ({"prompt"}, {"prompt", "prompt_from"}):
                raise OwsError("codex-job requires argument 'prompt'")
            if "prompt_from" not in arguments:
                validate_codex_job_prompt(arguments["prompt"])
            else:
                if max_live_codex_jobs <= 1:
                    raise OwsError("codex-job prompt_from requires a multi-job live profile")
                if not isinstance(arguments["prompt"], str):
                    raise OwsError("second codex-job prompt must be a literal string prefix")
                _compile_required_expression(
                    arguments["prompt_from"],
                    f"{task_path}.with.prompt_from",
                    jq_variables,
                    strict_contract=strict_contract,
                )
            return
        if target == "codexbridge-agent":
            if strict_contract is None:
                raise OwsError("codexbridge-agent requires a strict workflow contract")
            wire = action.get("with")
            try:
                validate_agent_wire(wire, codex_agent_i4b_registry())
            except AgentContractError as error:
                raise OwsError(f"invalid codexbridge-agent definition ({error.code})") from None
            for expression_index, expression in enumerate(
                collect_agent_operation_expressions(wire)
            ):
                _compile_required_expression(
                    expression,
                    f"{task_path}.with.agent_expression[{expression_index}]",
                    jq_variables.union({"context", "input"}),
                    strict_contract=strict_contract,
                )
            return
        if target != "mock-job":
            raise OwsError(f"unsupported call target {target!r}; only 'mock-job' is allowed")
        arguments = action.get("with")
        if not isinstance(arguments, dict):
            raise OwsError("mock-job with must be an argument map")
        allowed = {"operation", "payload", "duration_ms"}
        unsupported = set(arguments) - allowed
        if unsupported:
            key = sorted(unsupported)[0]
            raise OwsError(f"unsupported mock-job argument '{key}'")
        if set(arguments) != allowed:
            missing = sorted(allowed - set(arguments))[0]
            raise OwsError(f"mock-job requires argument '{missing}'")
        if arguments["operation"] != "process":
            raise OwsError("mock-job operation must be 'process'")
        duration = arguments["duration_ms"]
        if isinstance(duration, str):
            duration_expression = _optional_expression(duration, f"{task_path}.with.duration_ms")
            if duration_expression is None:
                raise OwsError("mock-job duration_ms must be an integer expression or literal")
            _compile_jq(
                duration_expression,
                f"{task_path}.with.duration_ms",
                jq_variables.union({"context", "input"}),
            )
        elif type(duration) is not int or not 0 <= duration <= 2000:
            raise OwsError("mock-job duration_ms must be an integer from 0 to 2000")
        _validate_set_value(
            arguments["payload"],
            f"{task_path}.with.payload",
            jq_variables.union({"context", "input"}),
            strict_contract=strict_contract,
        )
        return
    if operation == "set":
        value = action["set"]
        if not isinstance(value, (dict, str)):
            raise OwsError(f"set on '{task_name}' must be a map or string")
        _validate_set_value(
            value,
            task_path,
            jq_variables.union({"context", "input"}),
            strict_contract=strict_contract,
        )
        return
    if operation == "do":
        _validate_task_list(
            action["do"],
            f"{task_path}.do",
            jq_variables,
            codex_job_live=codex_job_live,
            max_live_codex_jobs=max_live_codex_jobs,
            strict_contract=strict_contract,
            _allow_d6_calls=_allow_d6_calls,
        )
        return
    if operation == "for":
        for_spec = action.get("for")
        body = action.get("do")
        if not isinstance(for_spec, dict):
            raise OwsError(f"for on '{task_name}' must be an object")
        unsupported = set(for_spec) - {"in", "each", "at"}
        if unsupported:
            key = sorted(unsupported)[0]
            if key == "while":
                raise OwsError("unsupported for.while")
            raise OwsError(f"unsupported for key '{key}' on '{task_name}'")
        if "in" not in for_spec:
            raise OwsError(f"for.in is required on '{task_name}'")
        _compile_required_expression(
            for_spec["in"],
            f"{task_path}.for.in",
            jq_variables.union({"context", "input"}),
            strict_contract=strict_contract,
        )
        each_name = for_spec.get("each", "item")
        at_name = for_spec.get("at", "index")
        if not isinstance(each_name, str) or not _JQ_NAME.fullmatch(each_name):
            raise OwsError(f"for.each on '{task_name}' must be a jq variable name")
        if not isinstance(at_name, str) or not _JQ_NAME.fullmatch(at_name):
            raise OwsError(f"for.at on '{task_name}' must be a jq variable name")
        if each_name == at_name:
            raise OwsError(f"for.each and for.at must use different names on '{task_name}'")
        if {each_name, at_name}.intersection({"context", "input", "output"}):
            raise OwsError(
                f"for.each and for.at on '{task_name}' cannot shadow OWS dataflow variables"
            )
        if strict_contract is not None and "cbvars" in {each_name, at_name}:
            raise OwsError("strict for.each and for.at cannot shadow $cbvars")
        _validate_task_list(
            body,
            f"{task_path}.do",
            jq_variables.union({each_name, at_name}),
            codex_job_live=codex_job_live,
            max_live_codex_jobs=max_live_codex_jobs,
            strict_contract=strict_contract,
            _allow_d6_calls=_allow_d6_calls,
        )
        return
    if operation == "switch":
        cases = action["switch"]
        if not isinstance(cases, list) or not cases:
            raise OwsError(f"switch on '{task_name}' must be a non-empty case list")
        defaults = 0
        for case_index, case in enumerate(cases):
            if not isinstance(case, dict) or len(case) != 1:
                raise OwsError(f"switch case {case_index} on '{task_name}' must have one name")
            case_name, case_spec = next(iter(case.items()))
            if not isinstance(case_name, str) or not isinstance(case_spec, dict):
                raise OwsError(f"invalid switch case on '{task_name}'")
            if set(case_spec) - {"when", "then"}:
                raise OwsError(f"unsupported switch case key on '{task_name}'")
            if "then" not in case_spec:
                raise OwsError(f"switch case '{case_name}' requires then")
            _validate_directive_shape(case_spec["then"], task_name)
            if "when" not in case_spec:
                defaults += 1
                if case_index != len(cases) - 1:
                    raise OwsError("switch default case must be last")
            else:
                _compile_required_expression(
                    case_spec["when"],
                    f"{task_path}.switch.{case_name}.when",
                    jq_variables.union({"context", "input"}),
                    strict_contract=strict_contract,
                )
        if defaults > 1:
            raise OwsError(f"switch on '{task_name}' has more than one default")


def _validate_strict_variable_call(
    arguments: Any,
    task_path: str,
    jq_variables: frozenset[str],
    contract: CompiledContract,
) -> None:
    operation_arguments: dict[str, tuple[frozenset[str], frozenset[str]]] = {
        "initialize": (frozenset({"value"}), frozenset()),
        "assign": (frozenset({"value"}), frozenset()),
        "increment": (frozenset(), frozenset({"by"})),
        "decrement": (frozenset(), frozenset({"by"})),
        "append": (frozenset({"value"}), frozenset()),
        "object_set": (frozenset({"path", "value"}), frozenset()),
        "object_delete": (frozenset({"path"}), frozenset()),
        "variable_delete": (frozenset(), frozenset()),
    }
    if not isinstance(arguments, dict):
        raise OwsError("codexbridge-variable with must be an argument object")
    operation = arguments.get("operation")
    if type(operation) is not str or operation not in operation_arguments:
        raise OwsError("codexbridge-variable operation is invalid")
    declaration_id = arguments.get("declaration_id")
    declaration = next(
        (
            item
            for item in contract.variables
            if item.get("declaration_id") == declaration_id
            and item.get("owner_scope") == "workflow"
        ),
        None,
    )
    if type(declaration_id) is not str or declaration is None:
        raise OwsError("codexbridge-variable declaration is invalid")
    if arguments.get("scope") != "workflow":
        raise OwsError("codexbridge-variable scope must be workflow")

    required, optional = operation_arguments[operation]
    allowed = {"operation", "declaration_id", "scope"} | required | optional
    if set(arguments) - allowed:
        raise OwsError("codexbridge-variable arguments contain unsupported keys")
    required_keys = {"operation", "declaration_id", "scope"} | required
    if not required_keys.issubset(arguments):
        raise OwsError("codexbridge-variable arguments are incomplete")

    if operation in {"increment", "decrement"}:
        amount = arguments.get("by", 1)
        if (
            type(amount) not in {int, float}
            or (type(amount) is float and not math.isfinite(amount))
            or amount < 0
        ):
            raise OwsError("codexbridge-variable by must be a finite non-negative number")
    if operation in {"object_set", "object_delete"}:
        if not _valid_rfc6901_pointer(arguments.get("path")):
            raise OwsError("codexbridge-variable path must be an RFC 6901 JSON Pointer")
    if "value" in required:
        value = arguments["value"]
        _validate_set_value(
            value,
            f"{task_path}.with.value",
            jq_variables,
            strict_contract=contract,
        )
        if operation in {"initialize", "assign"} and _is_static_json_value(
            value, f"{task_path}.with.value"
        ):
            try:
                calculate_variable_candidate(
                    contract,
                    declaration_id,
                    "workflow",
                    operation,
                    previous_exists=False,
                    previous_present=False,
                    previous_value=MISSING,
                    value=value,
                )
            except Exception:
                raise OwsError(
                    "codexbridge-variable value does not match its declaration"
                ) from None


def _valid_rfc6901_pointer(value: Any) -> bool:
    try:
        _pointer_segments(value)
    except StrictVariableLogicError:
        return False
    return True


def _is_static_json_value(value: Any, path: str) -> bool:
    if isinstance(value, str):
        return _optional_expression(value, path) is None
    if isinstance(value, dict):
        return all(_is_static_json_value(child, f"{path}.{key}") for key, child in value.items())
    if isinstance(value, list):
        return all(
            _is_static_json_value(child, f"{path}[{index}]") for index, child in enumerate(value)
        )
    return True


def _validate_set_value(
    value: Any,
    path: str,
    jq_variables: frozenset[str],
    *,
    strict_contract: CompiledContract | None = None,
) -> None:
    if isinstance(value, str):
        expression = _optional_expression(value, path)
        if expression is not None:
            _compile_jq(expression, path, jq_variables, strict_contract=strict_contract)
        return
    if isinstance(value, dict):
        for key, child in value.items():
            _validate_set_value(
                child, f"{path}.{key}", jq_variables, strict_contract=strict_contract
            )
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            _validate_set_value(
                child, f"{path}[{index}]", jq_variables, strict_contract=strict_contract
            )


def _validate_directive_shape(directive: Any, task_name: str) -> None:
    if not isinstance(directive, str) or not directive:
        raise OwsError(f"then on '{task_name}' must be a non-empty string")
    if directive == "end":
        raise OwsError("unsupported flow directive 'end'")


def _switch_targets(cases: Any, task_name: str) -> list[str]:
    targets: list[str] = []
    for case in cases:
        case_spec = next(iter(case.values()))
        target = case_spec["then"]
        if target not in SUPPORTED_DIRECTIVES:
            targets.append(target)
    return targets


def _parse_d6_workflow_reference(wire: object) -> tuple[str, int]:
    """Read the literal target from the private D6 call wire."""
    if type(wire) is not dict or set(wire) != {"definition_id", "revision", "input"}:
        raise OwsError("codexbridge-workflow with must contain definition_id, revision, and input")
    definition_id = wire["definition_id"]
    if type(definition_id) is not str:
        raise OwsError("codexbridge-workflow definition_id must be a canonical UUID")
    try:
        if str(uuid.UUID(definition_id)) != definition_id:
            raise ValueError
    except (ValueError, AttributeError):
        raise OwsError("codexbridge-workflow definition_id must be a canonical UUID") from None
    revision = wire["revision"]
    if type(revision) is not int or revision <= 0:
        raise OwsError("codexbridge-workflow revision must be a positive integer")
    return definition_id, revision


def _validate_d6_workflow_call(
    wire: object,
    task_path: str,
    jq_variables: frozenset[str],
    strict_contract: CompiledContract | None,
) -> None:
    if type(strict_contract) is not CompiledContract:
        raise OwsError("codexbridge-workflow requires a strict workflow contract")
    _parse_d6_workflow_reference(wire)
    assert type(wire) is dict
    input_value = wire["input"]
    input_path = f"{task_path}.with.input"
    visible_variables = jq_variables.union({"context", "input"})
    if type(input_value) is str:
        _compile_required_expression(
            input_value,
            input_path,
            visible_variables,
            strict_contract=strict_contract,
        )
        return
    if type(input_value) is not dict:
        raise OwsError("codexbridge-workflow input must be an object template or jq expression")
    try:
        detached_input = parse_strict_json(canonical_json(input_value))
    except Exception:
        raise OwsError("codexbridge-workflow input template must be strict JSON") from None
    if type(detached_input) is not dict:
        raise OwsError("codexbridge-workflow input must be an object template")
    _validate_set_value(
        detached_input,
        input_path,
        visible_variables,
        strict_contract=strict_contract,
    )


def _compile_git_argument_expression(
    value: object,
    path: str,
    jq_variables: frozenset[str],
    strict_contract: CompiledContract,
) -> bool:
    if type(value) is not str:
        raise OwsError(f"codexbridge-git argument at {path} must be a literal or jq expression")
    expression = _optional_expression(value, path)
    if expression is None:
        return False
    _compile_required_expression(
        value,
        path,
        jq_variables,
        strict_contract=strict_contract,
    )
    return True


def _valid_git_relative_path(value: str) -> bool:
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or ":" in value
        or "\x00" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        return False
    try:
        return len(value.encode("utf-8", errors="strict")) <= 4096
    except UnicodeEncodeError:
        return False


def _valid_git_stage_path(value: str) -> bool:
    return _valid_git_relative_path(value) and all(
        part.casefold() != ".git" for part in value.split("/")
    )


def _validate_d6_git_call(
    wire: object,
    task_path: str,
    jq_variables: frozenset[str],
    strict_contract: CompiledContract | None,
) -> None:
    if type(strict_contract) is not CompiledContract:
        raise OwsError("codexbridge-git requires a strict workflow contract")
    if type(wire) is not dict or type(wire.get("operation")) is not str:
        raise OwsError("codexbridge-git with must be an operation object")
    operation = wire["operation"]
    if operation == "observe":
        if set(wire) != {"operation", "base_commit"}:
            raise OwsError("codexbridge-git observe requires operation and base_commit")
        base_commit = wire["base_commit"]
        if base_commit is None:
            return
        if type(base_commit) is not str:
            raise OwsError(
                "codexbridge-git base_commit must be null, a full OID, or a jq expression"
            )
        base_path = f"{task_path}.with.base_commit"
        expression = _optional_expression(base_commit, base_path)
        if expression is not None:
            _compile_required_expression(
                base_commit,
                base_path,
                jq_variables,
                strict_contract=strict_contract,
            )
            return
        if _GIT_BASE_OID.fullmatch(base_commit) is None:
            raise OwsError(
                "codexbridge-git base_commit must be null, a full OID, or a jq expression"
            )
        return
    if operation == "fetch":
        if set(wire) != {"operation", "remote"}:
            raise OwsError("codexbridge-git fetch requires operation and remote")
        remote = wire["remote"]
        if not _compile_git_argument_expression(
            remote,
            f"{task_path}.with.remote",
            jq_variables,
            strict_contract,
        ) and (
            type(remote) is not str
            or _GIT_REMOTE_NAME.fullmatch(remote) is None
            or remote in {".", ".."}
            or remote.endswith(".")
            or ".." in remote
        ):
            raise OwsError(
                "codexbridge-git remote must be a registered remote name or jq expression"
            )
        return
    if operation == "prepare_worktree":
        required = {"operation", "worktree_path", "branch_ref", "base_ref"}
        if set(wire) != required:
            raise OwsError("codexbridge-git prepare_worktree arguments are invalid")
        worktree_path = wire["worktree_path"]
        if not _compile_git_argument_expression(
            worktree_path,
            f"{task_path}.with.worktree_path",
            jq_variables,
            strict_contract,
        ) and (
            type(worktree_path) is not str
            or not worktree_path
            or "\x00" in worktree_path
            or len(worktree_path) > 32768
        ):
            raise OwsError(
                "codexbridge-git worktree_path must be an absolute path or jq expression"
            )
        branch_ref = wire["branch_ref"]
        if not _compile_git_argument_expression(
            branch_ref,
            f"{task_path}.with.branch_ref",
            jq_variables,
            strict_contract,
        ) and (
            type(branch_ref) is not str
            or not branch_ref.startswith("refs/heads/")
            or any(part in {"", ".", ".."} for part in branch_ref.split("/"))
            or any(character in branch_ref for character in " ~^:?*[\\")
            or branch_ref.endswith((".", ".lock", "/"))
            or ".." in branch_ref
            or "@{" in branch_ref
        ):
            raise OwsError(
                "codexbridge-git branch_ref must be a full local branch ref or jq expression"
            )
        base_ref = wire["base_ref"]
        if not _compile_git_argument_expression(
            base_ref,
            f"{task_path}.with.base_ref",
            jq_variables,
            strict_contract,
        ) and (type(base_ref) is not str or not base_ref.startswith("refs/remotes/")):
            raise OwsError(
                "codexbridge-git base_ref must be an explicit remote-tracking ref or jq expression"
            )
        return
    if operation in {"inspect_branch", "create_branch", "switch_branch"}:
        if operation == "inspect_branch":
            required = {"operation", "remote", "branch_ref"}
        elif operation == "create_branch":
            required = {"operation", "branch_ref", "base_oid"}
        else:
            required = {"operation", "branch_ref", "expected_head"}
        if set(wire) != required:
            raise OwsError(f"codexbridge-git {operation} arguments are invalid")
        if operation == "inspect_branch":
            remote = wire["remote"]
            if not _compile_git_argument_expression(
                remote,
                f"{task_path}.with.remote",
                jq_variables,
                strict_contract,
            ) and (
                type(remote) is not str
                or _GIT_REMOTE_NAME.fullmatch(remote) is None
                or remote in {".", ".."}
                or remote.endswith(".")
                or ".." in remote
            ):
                raise OwsError(
                    "codexbridge-git remote must be a registered remote name or jq expression"
                )
        branch_ref = wire["branch_ref"]
        if not _compile_git_argument_expression(
            branch_ref,
            f"{task_path}.with.branch_ref",
            jq_variables,
            strict_contract,
        ) and (
            type(branch_ref) is not str
            or not branch_ref.startswith("refs/heads/")
            or any(part in {"", ".", ".."} for part in branch_ref.split("/"))
            or any(character in branch_ref for character in " ~^:?*[\\")
            or branch_ref.endswith((".", ".lock", "/"))
            or ".." in branch_ref
            or "@{" in branch_ref
        ):
            raise OwsError(
                "codexbridge-git branch_ref must be a full local branch ref or jq expression"
            )
        if operation in {"create_branch", "switch_branch"}:
            oid_key = "base_oid" if operation == "create_branch" else "expected_head"
            oid_value = wire[oid_key]
            if not _compile_git_argument_expression(
                oid_value,
                f"{task_path}.with.{oid_key}",
                jq_variables,
                strict_contract,
            ) and (type(oid_value) is not str or _GIT_BASE_OID.fullmatch(oid_value) is None):
                raise OwsError(f"codexbridge-git {oid_key} must be a full OID or jq expression")
        return
    if operation == "inspect_index":
        if set(wire) != {"operation"}:
            raise OwsError("codexbridge-git inspect_index accepts only operation")
        return
    if operation == "push_commit":
        required = {
            "operation",
            "remote",
            "branch_ref",
            "expected_head",
            "expected_remote_head",
        }
        if set(wire) != required:
            raise OwsError("codexbridge-git push_commit arguments are invalid")
        remote = wire["remote"]
        if not _compile_git_argument_expression(
            remote,
            f"{task_path}.with.remote",
            jq_variables,
            strict_contract,
        ) and (
            type(remote) is not str
            or _GIT_REMOTE_NAME.fullmatch(remote) is None
            or remote in {".", ".."}
            or remote.endswith(".")
            or ".." in remote
        ):
            raise OwsError(
                "codexbridge-git remote must be a registered remote name or jq expression"
            )
        branch_ref = wire["branch_ref"]
        if not _compile_git_argument_expression(
            branch_ref,
            f"{task_path}.with.branch_ref",
            jq_variables,
            strict_contract,
        ) and (
            type(branch_ref) is not str
            or not branch_ref.startswith("refs/heads/")
            or any(part in {"", ".", ".."} for part in branch_ref.split("/"))
            or any(character in branch_ref for character in " ~^:?*[\\")
            or branch_ref.endswith((".", ".lock", "/"))
            or ".." in branch_ref
            or "@{" in branch_ref
        ):
            raise OwsError(
                "codexbridge-git branch_ref must be a full local branch ref or jq expression"
            )
        expected_head = wire["expected_head"]
        if not _compile_git_argument_expression(
            expected_head,
            f"{task_path}.with.expected_head",
            jq_variables,
            strict_contract,
        ) and (type(expected_head) is not str or _GIT_BASE_OID.fullmatch(expected_head) is None):
            raise OwsError("codexbridge-git expected_head must be a full OID or jq expression")
        expected_remote_head = wire["expected_remote_head"]
        if (
            expected_remote_head is not None
            and not _compile_git_argument_expression(
                expected_remote_head,
                f"{task_path}.with.expected_remote_head",
                jq_variables,
                strict_contract,
            )
            and (
                type(expected_remote_head) is not str
                or _GIT_BASE_OID.fullmatch(expected_remote_head) is None
            )
        ):
            raise OwsError(
                "codexbridge-git expected_remote_head must be null, a full OID, or jq expression"
            )
        return
    if operation not in {"commit_staged", "stage_paths"}:
        raise OwsError("codexbridge-git operation is unsupported")

    if operation == "commit_staged":
        required = {
            "operation",
            "branch_ref",
            "expected_head",
            "index_fingerprint",
            "staged_paths",
            "message",
        }
        paths_key = "staged_paths"
        path_validator = _valid_git_relative_path
    else:
        required = {"operation", "branch_ref", "expected_head", "index_fingerprint", "paths"}
        paths_key = "paths"
        path_validator = _valid_git_stage_path
    if set(wire) != required:
        raise OwsError(f"codexbridge-git {operation} arguments are invalid")

    branch_ref = wire["branch_ref"]
    branch_expression = _compile_git_argument_expression(
        branch_ref,
        f"{task_path}.with.branch_ref",
        jq_variables,
        strict_contract,
    )
    if not branch_expression:
        if (
            type(branch_ref) is not str
            or not branch_ref.startswith("refs/heads/")
            or any(part in {"", ".", ".."} for part in branch_ref.split("/"))
            or any(character in branch_ref for character in " ~^:?*[\\")
            or branch_ref.endswith((".", ".lock", "/"))
            or ".." in branch_ref
            or "@{" in branch_ref
        ):
            raise OwsError(
                "codexbridge-git branch_ref must be a full local branch ref or jq expression"
            )

    expected_head = wire["expected_head"]
    if not _compile_git_argument_expression(
        expected_head,
        f"{task_path}.with.expected_head",
        jq_variables,
        strict_contract,
    ) and (type(expected_head) is not str or _GIT_BASE_OID.fullmatch(expected_head) is None):
        raise OwsError("codexbridge-git expected_head must be a full OID or jq expression")

    index_fingerprint = wire["index_fingerprint"]
    if not _compile_git_argument_expression(
        index_fingerprint,
        f"{task_path}.with.index_fingerprint",
        jq_variables,
        strict_contract,
    ) and (
        type(index_fingerprint) is not str
        or _GIT_INDEX_FINGERPRINT.fullmatch(index_fingerprint) is None
    ):
        raise OwsError("codexbridge-git index_fingerprint must be SHA-256 or jq expression")

    staged_paths = wire[paths_key]
    if type(staged_paths) is list:
        if not staged_paths:
            raise OwsError("codexbridge-git paths must not be empty")
        literal_paths: list[str] = []
        for index, path_value in enumerate(staged_paths):
            path_is_expression = _compile_git_argument_expression(
                path_value,
                f"{task_path}.with.{paths_key}[{index}]",
                jq_variables,
                strict_contract,
            )
            if not path_is_expression:
                if type(path_value) is not str or not path_validator(path_value):
                    raise OwsError(f"codexbridge-git {paths_key} contains an invalid path")
                literal_paths.append(path_value)
        if literal_paths and len(literal_paths) == len(staged_paths):
            if literal_paths != sorted(set(literal_paths)):
                raise OwsError(f"codexbridge-git {paths_key} must be sorted and unique")
    elif not _compile_git_argument_expression(
        staged_paths,
        f"{task_path}.with.staged_paths",
        jq_variables,
        strict_contract,
    ):
        raise OwsError(f"codexbridge-git {paths_key} must be an array or jq expression")

    if operation == "commit_staged":
        message = wire["message"]
        if not _compile_git_argument_expression(
            message,
            f"{task_path}.with.message",
            jq_variables,
            strict_contract,
        ):
            if type(message) is not str or not message or "\x00" in message:
                raise OwsError("codexbridge-git message must be nonempty UTF-8 or jq expression")
            try:
                message_bytes = message.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                raise OwsError("codexbridge-git message must be valid UTF-8") from None
            if len(message_bytes) > MAX_INPUT_BYTES:
                raise OwsError("codexbridge-git message exceeds the Workflow input limit")


def _validate_d6_command_call(
    wire: object,
    task_path: str,
    jq_variables: frozenset[str],
    strict_contract: CompiledContract | None,
) -> None:
    if type(strict_contract) is not CompiledContract:
        raise OwsError("codexbridge-command requires a strict workflow contract")
    if type(wire) is not dict or wire.get("operation") != "execute":
        raise OwsError("codexbridge-command with must specify operation: execute")
    allowed = {"operation", "argv", "cwd", "timeout_seconds", "output_limit_bytes"}
    if not {"operation", "argv"} <= set(wire) or not set(wire) <= allowed:
        raise OwsError("codexbridge-command arguments are invalid")
    argv = wire["argv"]
    if type(argv) is not list or not 1 <= len(argv) <= MAX_COMMAND_ARGV_COUNT:
        raise OwsError("codexbridge-command argv must be a nonempty bounded array")
    total_bytes = 0
    for index, argument in enumerate(argv):
        path = f"{task_path}.with.argv[{index}]"
        if type(argument) is not str or (index == 0 and not argument):
            raise OwsError("codexbridge-command argv entries must be nonempty strings")
        try:
            total_bytes += len(argument.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            raise OwsError("codexbridge-command argv must be valid UTF-8") from None
        if "\x00" in argument:
            raise OwsError("codexbridge-command argv must not contain NUL")
        _compile_git_argument_expression(argument, path, jq_variables, strict_contract)
    if total_bytes > MAX_COMMAND_ARGV_BYTES:
        raise OwsError("codexbridge-command argv exceeds the byte limit")
    cwd = wire.get("cwd")
    if cwd is not None:
        if type(cwd) is not str or not cwd:
            raise OwsError("codexbridge-command cwd must be a literal or jq expression")
        try:
            cwd_bytes = len(cwd.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            raise OwsError("codexbridge-command cwd must be valid UTF-8") from None
        if cwd_bytes > MAX_COMMAND_CWD_BYTES or "\x00" in cwd:
            raise OwsError("codexbridge-command cwd is invalid or too long")
        _compile_git_argument_expression(
            cwd,
            f"{task_path}.with.cwd",
            jq_variables,
            strict_contract,
        )
    timeout = wire.get("timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS)
    if type(timeout) is not int or not 1 <= timeout <= MAX_COMMAND_TIMEOUT_SECONDS:
        raise OwsError("codexbridge-command timeout_seconds is outside its supported range")
    output_limit = wire.get("output_limit_bytes", DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES)
    if type(output_limit) is not int or not 1 <= output_limit <= MAX_COMMAND_OUTPUT_LIMIT_BYTES:
        raise OwsError("codexbridge-command output_limit_bytes is outside its supported range")


def _reject_jump_cycles(
    tasks: list[tuple[str, str, dict[str, Any]]],
    name_to_index: dict[str, int],
    scope_path: str,
) -> None:
    edges: dict[int, set[int]] = {index: set() for index in range(len(tasks))}
    for index, (_, operation, task_spec) in enumerate(tasks):
        next_index = index + 1
        if operation == "switch":
            has_default = False
            for case in task_spec["switch"]:
                case_name, case_spec = next(iter(case.items()))
                has_default = has_default or "when" not in case_spec
                directive = case_spec["then"]
                if directive in SUPPORTED_DIRECTIVES:
                    if directive == "continue" and next_index < len(tasks):
                        edges[index].add(next_index)
                else:
                    edges[index].add(name_to_index[directive])
            if not has_default and next_index < len(tasks):
                edges[index].add(next_index)
        else:
            directive = task_spec.get("then", "continue")
            if directive == "continue":
                if next_index < len(tasks):
                    edges[index].add(next_index)
            elif directive != "exit":
                edges[index].add(name_to_index[directive])

    visiting: set[int] = set()
    visited: set[int] = set()

    def visit(index: int) -> None:
        if index in visiting:
            raise OwsError(f"jump cycle detected in {scope_path}")
        if index in visited:
            return
        visiting.add(index)
        for target in edges[index]:
            visit(target)
        visiting.remove(index)
        visited.add(index)

    for index in range(len(tasks)):
        visit(index)


def _optional_expression(value: str, path: str) -> str | None:
    if value.startswith("${") and value.endswith("}"):
        source = value[2:-1].strip()
        if not source:
            raise OwsError(f"empty jq expression at {path}")
        return source
    if "${" in value or value.startswith("${"):
        raise OwsError(f"strict jq expression must be a full ${{...}} value at {path}")
    return None


def _required_expression(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise OwsError(f"strict jq expression at {path} must be a string")
    expression = _optional_expression(value, path)
    if expression is None:
        raise OwsError(f"strict jq expression must use ${{...}} at {path}")
    return expression


def _rewrite_strict_cbvars(
    expression: str,
    contract: CompiledContract,
    *,
    visible_scope_paths: tuple[str, ...] | None = None,
) -> str:
    """Guard supported static variable lookups so absence cannot become null."""
    if type(expression) is not str:
        raise OwsError("strict jq expression is invalid")
    declarations = [
        item
        for item in contract.variables
        if type(item.get("owner_scope")) is str
        and type(item.get("declaration_id")) is str
        and type(item.get("name")) is str
    ]

    def lookup_id(key: str, *, shorthand: bool, scope_path: str = "workflow") -> str:
        if shorthand:
            matches = [
                item
                for item in declarations
                if item["owner_scope"] == scope_path and item["name"] == key
            ]
        else:
            matches = [
                item
                for item in declarations
                if item["owner_scope"] == scope_path and item["declaration_id"] == key
            ]
        unique = {item["declaration_id"]: item for item in matches}
        if len(unique) != 1:
            raise OwsError("strict jq references an unsupported workflow variable")
        declaration_id = next(iter(unique.values())).get("declaration_id")
        if type(declaration_id) is not str:
            raise OwsError("strict jq references an unsupported workflow variable")
        return declaration_id

    def guarded(name: str) -> str:
        literal = json.dumps(name, ensure_ascii=False)
        return (
            f"((if ($cbvars.workflow | has({literal})) then "
            f"$cbvars.workflow[{literal}] "
            'else error("strict workflow variable is missing") end))'
        )

    def guarded_scoped(scope_path: str, declaration_id: str) -> str:
        path_literal = json.dumps(scope_path, ensure_ascii=False)
        id_literal = json.dumps(declaration_id, ensure_ascii=False)
        return (
            "((if ((($cbvars.scopes | has("
            f'{path_literal}))) and (($cbvars.scopes[{path_literal}] | type) == "object") '
            f"and ($cbvars.scopes[{path_literal}] | has({id_literal}))) then "
            f"$cbvars.scopes[{path_literal}][{id_literal}] "
            'else error("strict workflow variable is missing") end))'
        )

    def scan(start: int, *, stop_at_paren: bool = False) -> tuple[str, int]:
        output: list[str] = []
        index = start
        depth = 0
        while index < len(expression):
            character = expression[index]
            if character == '"':
                output.append(character)
                index += 1
                while index < len(expression):
                    current = expression[index]
                    if current == "\\" and index + 1 < len(expression):
                        next_character = expression[index + 1]
                        if next_character == "(":
                            output.append("\\(")
                            nested, index = scan(index + 2, stop_at_paren=True)
                            output.append(nested)
                            output.append(")")
                            continue
                        output.append(expression[index : index + 2])
                        index += 2
                        continue
                    output.append(current)
                    index += 1
                    if current == '"':
                        break
                else:
                    raise OwsError("strict jq string is invalid")
                continue
            if character == "#":
                end = expression.find("\n", index)
                if end < 0:
                    output.append(expression[index:])
                    return "".join(output), len(expression)
                output.append(expression[index:end])
                index = end
                continue
            if character == "(":
                depth += 1
                output.append(character)
                index += 1
                continue
            if character == ")":
                if stop_at_paren and depth == 0:
                    return "".join(output), index + 1
                depth = max(0, depth - 1)
                output.append(character)
                index += 1
                continue
            if expression.startswith("$cbvars", index) and (
                index + len("$cbvars") == len(expression)
                or not (expression[index + 7].isalnum() or expression[index + 7] == "_")
            ):
                replacement, index = parse_lookup(index + len("$cbvars"))
                output.append(replacement)
                continue
            output.append(character)
            index += 1
        if stop_at_paren:
            raise OwsError("strict jq interpolation is invalid")
        return "".join(output), index

    def parse_lookup(index: int) -> tuple[str, int]:
        def skip_space(position: int) -> int:
            while position < len(expression) and expression[position].isspace():
                position += 1
            return position

        position = skip_space(index)
        if position >= len(expression) or expression[position] != ".":
            raise OwsError("strict jq requires a static workflow variable lookup")
        position = skip_space(position + 1)
        scope_name_match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", expression[position:])
        if scope_name_match is None:
            raise OwsError("strict jq requires a static workflow variable lookup")
        scope_name = scope_name_match.group(0)
        after_scope = position + len(scope_name)
        position = skip_space(after_scope)

        def read_static_key(start: int) -> tuple[str, int]:
            start = skip_space(start)
            if start >= len(expression) or expression[start] != "[":
                raise OwsError("strict jq requires a static variable lookup")
            start = skip_space(start + 1)
            if start >= len(expression) or expression[start] != '"':
                raise OwsError("strict jq requires a JSON quoted variable selector")
            try:
                key, consumed = json.JSONDecoder().raw_decode(expression[start:])
            except Exception:
                raise OwsError("strict jq requires a JSON quoted variable selector") from None
            if type(key) is not str:
                raise OwsError("strict jq requires a JSON quoted variable selector")
            close = skip_space(start + consumed)
            if close >= len(expression) or expression[close] != "]":
                raise OwsError("strict jq requires a static variable lookup")
            return key, close + 1

        if scope_name == "workflow":
            if after_scope < len(expression) and (
                expression[after_scope].isalnum() or expression[after_scope] == "_"
            ):
                raise OwsError("strict jq requires a workflow variable lookup")
            root_visible_paths = (
                ("workflow",) if visible_scope_paths is None else visible_scope_paths
            )
            if "workflow" not in root_visible_paths:
                raise OwsError("strict jq references an invisible workflow variable")
            if position < len(expression) and expression[position] == "[":
                key, end = read_static_key(position)
                return guarded(lookup_id(key, shorthand=False)), end
            if position < len(expression) and expression[position] == ".":
                name_start = position + 1
                match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", expression[name_start:])
                if match is None:
                    raise OwsError("strict jq requires a static workflow variable lookup")
                declaration_id = lookup_id(match.group(0), shorthand=True)
                return guarded(declaration_id), name_start + len(match.group(0))
            raise OwsError("strict jq requires a static workflow variable lookup")

        if scope_name == "scopes":
            if visible_scope_paths is None:
                raise OwsError("strict jq scoped variables require a D5 scope plan")
            scope_path, position = read_static_key(position)
            declaration_id, position = read_static_key(position)
            if scope_path == "workflow" or scope_path not in visible_scope_paths:
                raise OwsError("strict jq references an invisible scope")
            declaration_id = lookup_id(
                declaration_id,
                shorthand=False,
                scope_path=scope_path,
            )
            return guarded_scoped(scope_path, declaration_id), position

        raise OwsError("strict jq requires a workflow or scoped variable lookup")

    rewritten, _end = scan(0)
    return rewritten


def _uses_strict_cbvars(value: Any, contract: CompiledContract) -> bool:
    if isinstance(value, str):
        expression = _optional_expression(value, "strict")
        return expression is not None and _rewrite_strict_cbvars(expression, contract) != expression
    if isinstance(value, dict):
        return any(_uses_strict_cbvars(child, contract) for child in value.values())
    if isinstance(value, (list, tuple)):
        return any(_uses_strict_cbvars(child, contract) for child in value)
    return False


def _contains_d5_cbvars_reference(expression: str) -> bool:
    def scan(index: int, *, stop_at_closing_paren: bool = False) -> tuple[bool, int]:
        in_string = False
        escaped = False
        parenthesis_depth = 0
        while index < len(expression):
            character = expression[index]
            if in_string:
                if escaped:
                    if character == "(":
                        found, end = scan(index + 1, stop_at_closing_paren=True)
                        if found:
                            return True, end
                        index = end - 1
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    in_string = False
                index += 1
                continue
            if character == '"':
                in_string = True
            elif character == "#":
                newline = expression.find("\n", index)
                index = len(expression) if newline < 0 else newline
            elif character == "(":
                parenthesis_depth += 1
            elif character == ")":
                if stop_at_closing_paren and parenthesis_depth == 0:
                    return False, index + 1
                if parenthesis_depth:
                    parenthesis_depth -= 1
            elif expression.startswith("$cbvars", index):
                end = index + len("$cbvars")
                if end == len(expression) or not (
                    expression[end].isalnum() or expression[end] == "_"
                ):
                    return True, end
                index = end - 1
            index += 1
        return False, index

    found, _end = scan(0)
    return found


def _contains_d5_cbvars_expression(value: Any) -> bool:
    if isinstance(value, str):
        expression = _optional_expression(value, "strict")
        return expression is not None and _contains_d5_cbvars_reference(expression)
    if isinstance(value, dict):
        return any(_contains_d5_cbvars_expression(child) for child in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_d5_cbvars_expression(child) for child in value)
    return False


def _compile_required_expression(
    value: Any,
    path: str,
    jq_variables: frozenset[str],
    *,
    strict_contract: CompiledContract | None = None,
) -> None:
    _compile_jq(
        _required_expression(value, path),
        path,
        jq_variables,
        strict_contract=strict_contract,
    )


def _compile_jq(
    expression: str,
    path: str,
    jq_variables: frozenset[str],
    *,
    strict_contract: CompiledContract | None = None,
) -> None:
    try:
        compiled_expression = (
            _rewrite_strict_cbvars(expression, strict_contract)
            if strict_contract is not None
            else expression
        )
        compile_static_jq_expression(compiled_expression, jq_variables)
    except Exception as error:
        raise OwsError(f"jq compile failed at {path}: {error}") from error


def _normalize_jq_outputs(outputs: Sequence[Any]) -> Any:
    if len(outputs) == 0:
        return None
    if len(outputs) == 1:
        return outputs[0]
    return list(outputs)


def evaluate_jq(
    value: str,
    data: Any,
    variables: Mapping[str, Any] | None = None,
    *,
    strict_contract: CompiledContract | None = None,
    strict_error_boundary: bool = False,
) -> Any:
    expression = _required_expression(value, "runtime")
    args = dict(variables or {})
    try:
        compiled_expression = (
            _rewrite_strict_cbvars(expression, strict_contract)
            if strict_contract is not None
            else expression
        )
        outputs = jq.compile(compiled_expression, args=args).input_value(data).all()
    except Exception as error:
        if strict_contract is not None or strict_error_boundary:
            raise OwsError("strict workflow jq evaluation failed") from None
        raise OwsError(f"jq evaluation failed for {value!r}: {error}") from error
    return _normalize_jq_outputs(outputs)


def evaluate_jq_single_result(
    value: str,
    data: Any,
    variables: Mapping[str, Any] | None = None,
    *,
    strict_contract: CompiledContract | None = None,
    strict_error_boundary: bool = False,
) -> Any:
    """Evaluate an Agent expression only when jq emits exactly one result."""
    try:
        expression = _required_expression(value, "agent")
        args = dict(variables or {})
        compiled_expression = (
            _rewrite_strict_cbvars(expression, strict_contract)
            if strict_contract is not None
            else expression
        )
        # jq's Python API exposes eager all()/first() methods. Wrapping the
        # filter in limit(2; ...) bounds materialization while distinguishing
        # zero, one, and multiple results.
        bounded_expression = f"limit(2; ({compiled_expression}\n))"
        outputs = jq.compile(bounded_expression, args=args).input_value(data).all()
    except Exception:
        message = (
            "strict workflow jq evaluation failed"
            if strict_contract is not None or strict_error_boundary
            else "Agent jq evaluation failed"
        )
        raise OwsError(message) from None
    if len(outputs) != 1:
        raise OwsError("Agent jq expression must produce exactly one result")
    return outputs[0]


def _evaluate_set_value(
    value: Any,
    data: Any,
    variables: Mapping[str, Any],
    *,
    strict_contract: CompiledContract | None = None,
) -> Any:
    if isinstance(value, str):
        expression = _optional_expression(value, "set")
        if expression is None:
            return value
        return evaluate_jq(value, data, variables, strict_contract=strict_contract)
    if isinstance(value, dict):
        return {
            key: _evaluate_set_value(child, data, variables, strict_contract=strict_contract)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [
            _evaluate_set_value(child, data, variables, strict_contract=strict_contract)
            for child in value
        ]
    return value


def compute_task_action(
    operation: str,
    task_spec: Mapping[str, Any],
    input_data: Any,
    variables: Mapping[str, Any],
    *,
    strict_contract: CompiledContract | None = None,
) -> Any:
    """Compute one pure supported task action for direct or DBOS execution."""
    if operation == "set":
        return _evaluate_set_value(
            task_spec["set"], input_data, variables, strict_contract=strict_contract
        )
    if operation == "do":
        return input_data
    if operation == "for":
        value = evaluate_jq(
            task_spec["for"]["in"],
            input_data,
            variables,
            strict_contract=strict_contract,
        )
        if not isinstance(value, list):
            raise OwsError("for.in must produce an array")
        return value
    if operation == "switch":
        default: str | None = None
        for case in task_spec["switch"]:
            _, case_spec = next(iter(case.items()))
            if "when" not in case_spec:
                default = case_spec["then"]
                continue
            condition = evaluate_jq(
                case_spec["when"],
                input_data,
                variables,
                strict_contract=strict_contract,
            )
            if not isinstance(condition, bool):
                raise OwsError("switch condition must produce a boolean")
            if condition:
                return {"__ows_control__": case_spec["then"]}
        return {"__ows_control__": default or "continue"}
    if operation == "call":
        if task_spec.get("call") == "codex-job":
            raise OwsError("call requires the codex-job live adapter")
        raise OwsError("call requires the mock-job DBOS adapter")
    raise OwsError(f"unsupported task '{operation}'")


def compute_mock_job_request(
    task_spec: Mapping[str, Any],
    input_data: Any,
    variables: Mapping[str, Any],
) -> dict[str, Any]:
    try:
        evaluated = _evaluate_set_value(task_spec["with"], input_data, variables)
        return validate_mock_job_request(evaluated)
    except JobRequestError as error:
        raise OwsError(str(error)) from error


def compute_codex_job_request(
    task_spec: Mapping[str, Any],
    input_data: Any = None,
    variables: Mapping[str, Any] | None = None,
    *,
    max_live_codex_jobs: int = 1,
    strict_contract: CompiledContract | None = None,
) -> dict[str, str]:
    max_live_codex_jobs = _validate_max_live_codex_jobs(max_live_codex_jobs)
    arguments = task_spec.get("with")
    if not isinstance(arguments, Mapping):
        raise OwsError("codex-job with must be an argument map")
    if set(arguments) == {"prompt"}:
        return {"prompt": validate_codex_job_prompt(arguments["prompt"])}
    if max_live_codex_jobs < 2 or set(arguments) != {"prompt", "prompt_from"}:
        raise OwsError("codex-job prompt_from requires a multi-job live profile")
    prefix = arguments["prompt"]
    if not isinstance(prefix, str):
        raise OwsError("second codex-job prompt must be a literal string prefix")
    try:
        evaluated = evaluate_jq(
            arguments["prompt_from"],
            input_data,
            variables,
            strict_contract=strict_contract,
        )
    except Exception:
        raise OwsError("codex-job prompt_from evaluation failed") from None
    if not isinstance(evaluated, str) or not evaluated:
        raise OwsError("codex-job prompt_from must produce a non-empty string")
    return {"prompt": validate_codex_job_prompt(prefix + evaluated)}


class Interpreter:
    def __init__(
        self,
        definition: dict[str, Any],
        *,
        max_tasks: int = 10_000,
        step_runner: StepRunner | None = None,
        codex_job_live: bool = False,
        max_live_codex_jobs: int = 1,
        observer: Callable[[_InterpreterEvent], None] | None = None,
        strict_variable_runtime: StrictWorkflowVariableRuntimeAdapter | None = None,
        execution_checkpoint_hook: Callable[[str, Mapping[str, Any]], bool] | None = None,
        debug_boundary_hook: Callable[[Mapping[str, Any]], None] | None = None,
        _structured_loop_plan: Any | None = None,
        _strict_contract_override: CompiledContract | None = None,
        _d6_child_call_handler: D6ChildCallHandler | None = None,
        _d6_pure_action_handler: D6PureActionHandler | None = None,
        _d6_agent_action_handler: D6AgentActionHandler | None = None,
        _d6_git_action_handler: D6GitActionHandler | None = None,
        _allow_d6_calls: bool = False,
        _persisted_operation_failure_observation_enabled: bool = False,
        _d6_observation_enabled: bool = False,
        _execution_definition: dict[str, Any] | None = None,
        _partial_output: bool = False,
        _execution_plan_hook: Callable[[str, Mapping[str, Any]], None] | None = None,
        _derived_execution_overlay: Mapping[tuple[str, str, tuple[int, ...], int], dict[str, Any]]
        | None = None,
        _derived_execution_end: tuple[str, str, tuple[int, ...], int] | None = None,
    ) -> None:
        strict_contract = (
            strict_variable_runtime.compiled_contract
            if strict_variable_runtime is not None
            else _strict_contract_override
        )
        if (
            _d6_child_call_handler is not None
            or _d6_pure_action_handler is not None
            or _d6_agent_action_handler is not None
            or _d6_git_action_handler is not None
        ):
            if strict_contract is None:
                raise OwsError("D6 private execution requires a strict contract")
            if _structured_loop_plan is None:
                runtime_plan = (
                    strict_variable_runtime._scope_plan
                    if strict_variable_runtime is not None
                    else None
                )
                if runtime_plan is not None and runtime_plan.is_d5_revision:
                    raise OwsError("D6 D5 execution requires its verified loop plan")
                _validate_workflow_for_d6(
                    definition,
                    max_live_codex_jobs=max_live_codex_jobs,
                    strict_contract=strict_contract,
                )
            else:
                from .structured_loops import (
                    StructuredLoopError,
                    compile_structured_loop_plan,
                    normalize_structured_loop_validation_view,
                )

                try:
                    compiled_plan = compile_structured_loop_plan(
                        definition,
                        strict_contract=strict_contract,
                    )
                except StructuredLoopError:
                    raise OwsError("D6 D5 execution plan is invalid") from None
                if (
                    not compiled_plan.is_d5_revision
                    or compiled_plan != _structured_loop_plan
                    or (
                        strict_variable_runtime is not None
                        and strict_variable_runtime._scope_plan != compiled_plan
                    )
                ):
                    raise OwsError("D6 D5 execution plan does not match its runtime")
                validation_view, validation_contract = normalize_structured_loop_validation_view(
                    definition,
                    compiled_plan,
                    strict_contract,
                )
                if compiled_plan.agent_calls:
                    if max_live_codex_jobs != 1:
                        raise OwsError("D6 D5 Agent validation requires its sentinel")
                    _validate_d5_agent_validation_view(
                        definition,
                        compiled_plan,
                        validation_view,
                        strict_contract,
                        validation_contract,
                        allow_d6_calls=_allow_d6_calls,
                    )
                else:
                    _validate_workflow_for_d6(
                        validation_view,
                        max_live_codex_jobs=max_live_codex_jobs,
                        strict_contract=validation_contract,
                    )
        elif _derived_execution_overlay is not None:
            if strict_contract is None:
                raise OwsError("derived Workflow replay requires a strict contract")
            _validate_workflow_for_d6(
                definition,
                codex_job_live=codex_job_live,
                max_live_codex_jobs=max_live_codex_jobs,
                strict_contract=strict_contract,
            )
        elif _structured_loop_plan is None:
            validate_workflow(
                definition,
                codex_job_live=codex_job_live,
                max_live_codex_jobs=max_live_codex_jobs,
                strict_contract=strict_contract,
            )
        else:
            from .structured_loops import (
                StructuredLoopError,
                compile_structured_loop_plan,
                normalize_structured_loop_validation_view,
            )

            if strict_contract is None:
                raise OwsError("D5 internal execution requires a strict contract")
            try:
                compiled_plan = compile_structured_loop_plan(
                    definition,
                    strict_contract=strict_contract,
                )
            except StructuredLoopError:
                raise OwsError("D5 internal execution plan is invalid") from None
            if not compiled_plan.is_d5_revision or compiled_plan != _structured_loop_plan:
                raise OwsError("D5 internal execution plan does not match the definition")
            if (
                strict_variable_runtime is not None
                and strict_variable_runtime._scope_plan != compiled_plan
            ):
                raise OwsError("D5 internal runtime plan does not match the definition")
            validation_view, validation_contract = normalize_structured_loop_validation_view(
                definition,
                compiled_plan,
                strict_contract,
            )
            if compiled_plan.agent_calls:
                if strict_variable_runtime is None or max_live_codex_jobs != 1:
                    raise OwsError("D5 Agent validation requires its verified runtime")
                _validate_d5_agent_validation_view(
                    definition,
                    compiled_plan,
                    validation_view,
                    strict_contract,
                    validation_contract,
                    allow_d6_calls=_allow_d6_calls,
                )
            else:
                if _allow_d6_calls:
                    _validate_workflow_for_d6(
                        validation_view,
                        max_live_codex_jobs=max_live_codex_jobs,
                        strict_contract=validation_contract,
                    )
                else:
                    validate_workflow(
                        validation_view,
                        codex_job_live=codex_job_live,
                        max_live_codex_jobs=max_live_codex_jobs,
                        strict_contract=validation_contract,
                    )
        if strict_variable_runtime is not None:
            pinned = strict_variable_runtime.pinned_definition
            if pinned is None or canonical_json(definition) != canonical_json(pinned):
                raise OwsError("strict workflow does not match its verified pinned definition")
        if max_tasks < 1:
            raise ValueError("max_tasks must be positive")
        self.definition = definition
        self._execution_definition = (
            definition if _execution_definition is None else _execution_definition
        )
        self._partial_output = _partial_output is True
        self._execution_plan_hook = _execution_plan_hook
        self._derived_execution_overlay = _derived_execution_overlay
        self._derived_execution_end = _derived_execution_end
        self._derived_stop_requested = False
        self.max_tasks = max_tasks
        self.step_runner = step_runner
        self.max_live_codex_jobs = max_live_codex_jobs
        self.observer = observer
        self.strict_variable_runtime = strict_variable_runtime
        self.execution_checkpoint_hook = execution_checkpoint_hook
        self.debug_boundary_hook = debug_boundary_hook
        self._structured_loop_plan = _structured_loop_plan
        self._strict_contract_override = _strict_contract_override
        self._d6_child_call_handler = _d6_child_call_handler
        self._d6_pure_action_handler = _d6_pure_action_handler
        self._d6_agent_action_handler = _d6_agent_action_handler
        self._d6_git_action_handler = _d6_git_action_handler
        self._persisted_operation_failure_observation_enabled = (
            _persisted_operation_failure_observation_enabled is True
        )
        self._d6_observation_enabled = _d6_observation_enabled is True
        self._d5_loops = (
            {loop.node_pointer: loop for loop in _structured_loop_plan.loops}
            if _structured_loop_plan is not None
            else {}
        )
        self._d5_controls = (
            {control.node_pointer: control for control in _structured_loop_plan.controls}
            if _structured_loop_plan is not None
            else {}
        )
        self._task_count = 0
        self._execution_checkpoint_loop_controls: dict[
            tuple[str, tuple[int, ...], int], list[dict[str, Any]]
        ] = {}

    def _record_execution_checkpoint_loop_control(
        self,
        *,
        loop_node_pointer: str,
        owner_iteration_vector: tuple[int, ...],
        owner_ordinal: int,
        iteration_vector: tuple[int, ...],
        signal: _StructuredLoopControlSignal,
        propagated: bool,
    ) -> None:
        if self.execution_checkpoint_hook is None:
            return
        key = (loop_node_pointer, owner_iteration_vector, owner_ordinal)
        self._execution_checkpoint_loop_controls.setdefault(key, []).append(
            {
                "operation": signal.operation,
                "target_loop_pointer": signal.target_loop_pointer,
                "signal_node_pointer": signal.source_node_pointer,
                "signal_task_identity": signal.source_task_identity,
                "signal_scope": signal.source_scope,
                "signal_iteration_vector": list(signal.source_iteration_vector),
                "signal_ordinal": signal.source_ordinal,
                "observed_iteration_vector": list(iteration_vector),
                "propagated": propagated,
                "consumed_by_loop_pointer": None if propagated else loop_node_pointer,
            }
        )

    def _take_execution_checkpoint_loop_controls(
        self,
        node_pointer: str,
        iteration_vector: tuple[int, ...],
        ordinal: int,
    ) -> list[dict[str, Any]]:
        return self._execution_checkpoint_loop_controls.pop(
            (node_pointer, iteration_vector, ordinal), []
        )

    def _discard_execution_checkpoint_loop_controls(
        self,
        node_pointer: str,
        iteration_vector: tuple[int, ...],
        ordinal: int,
    ) -> None:
        self._execution_checkpoint_loop_controls.pop(
            (node_pointer, iteration_vector, ordinal), None
        )

    def _record_execution_checkpoint(self, phase: str, payload: Mapping[str, Any]) -> bool:
        hook = self.execution_checkpoint_hook
        if hook is None:
            return False
        try:
            detached = parse_strict_json(canonical_json(dict(payload)))
            if type(detached) is not dict:
                return False
            return hook(phase, detached) is True
        except Exception:
            # A best-effort checkpoint must not change workflow execution.
            return False

    def run(self, input_data: Any) -> Any:
        self._task_count = 0
        if self.max_live_codex_jobs == 3:
            validate_three_live_codex_job_input(
                input_data,
                input_kind=three_live_codex_job_input_kind(self.definition),
            )
        workflow_input = input_data
        run_definition = self._execution_definition
        workflow_input_config = run_definition.get("input", {})
        if "from" in workflow_input_config:
            workflow_input = evaluate_jq(
                workflow_input_config["from"],
                input_data,
                strict_error_boundary=self.strict_variable_runtime is not None,
            )
        context = _WorkflowContext(workflow_input)
        try:
            result = self._run_scope(
                run_definition["do"], workflow_input, {}, context, "do", "/do", ()
            ).value
        except _DerivedExecutionComplete as complete:
            result = complete.output
        except _StructuredLoopControlSignal:
            raise OwsError("D5 loop control escaped its planned loop") from None
        if self._partial_output:
            return result
        workflow_output_config = run_definition.get("output", {})
        if "as" in workflow_output_config:
            output_variables: dict[str, Any] = {"context": context.value}
            output_variables = self._strict_phase_variables(
                output_variables,
                workflow_output_config["as"],
                "/output",
                "workflow_output",
                (),
            )
            return evaluate_jq(
                workflow_output_config["as"],
                result,
                output_variables,
                strict_contract=(
                    None if self._structured_loop_plan is not None else self._strict_contract
                ),
            )
        return result

    def _observe(self, event: _InterpreterEvent) -> None:
        if self.observer is None:
            return
        try:
            self.observer(event)
        except Exception:
            # Observation must not affect workflow evaluation or control flow.
            return

    def _observe_d6_task_controlled(
        self,
        *,
        node_pointer: str,
        operation: str,
        iteration_vector: tuple[int, ...],
        task_ordinal: int,
        control_kind: str,
        target_loop_pointer: str,
        propagated: bool,
    ) -> None:
        if not self._d6_observation_enabled:
            return
        self._observe(
            _InterpreterEvent(
                "task_controlled",
                node_id=node_pointer,
                operation=operation,
                iteration_vector=iteration_vector,
                task_ordinal=task_ordinal,
                control_kind=control_kind,
                target_loop_pointer=target_loop_pointer,
                propagated=propagated,
            )
        )

    def _observe_d6_iteration(
        self,
        event_type: str,
        *,
        node_pointer: str,
        operation: str,
        loop_mode: str,
        iteration_vector: tuple[int, ...],
        task_ordinal: int,
        control_kind: str | None = None,
        target_loop_pointer: str | None = None,
        propagated: bool | None = None,
    ) -> None:
        if not self._d6_observation_enabled:
            return
        self._observe(
            _InterpreterEvent(
                event_type,
                node_id=node_pointer,
                operation=operation,
                iteration_vector=iteration_vector,
                task_ordinal=task_ordinal,
                loop_mode=loop_mode,
                control_kind=control_kind,
                target_loop_pointer=target_loop_pointer,
                propagated=propagated,
            )
        )

    def _observe_d6_loop_termination(
        self,
        *,
        node_pointer: str,
        operation: str,
        loop_mode: str,
        iteration_vector: tuple[int, ...],
        task_ordinal: int,
        termination: str,
        control_kind: str | None = None,
        target_loop_pointer: str | None = None,
        propagated: bool | None = None,
    ) -> None:
        if not self._d6_observation_enabled:
            return
        self._observe(
            _InterpreterEvent(
                "loop_terminated",
                node_id=node_pointer,
                operation=operation,
                iteration_vector=iteration_vector,
                task_ordinal=task_ordinal,
                loop_mode=loop_mode,
                control_kind=control_kind,
                target_loop_pointer=target_loop_pointer,
                termination=termination,
                propagated=propagated,
            )
        )

    def _run_scope(
        self,
        tasks: list[dict[str, Any]],
        input_data: Any,
        variables: dict[str, Any],
        context: _WorkflowContext,
        scope_path: str,
        scope_node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> _ScopeResult:
        names = [next(iter(task)) for task in tasks]
        name_to_index = {name: index for index, name in enumerate(names)}
        current = input_data
        index = 0
        while index < len(tasks):
            self._task_count += 1
            if self._task_count > self.max_tasks:
                raise OwsError(f"maximum task execution count {self.max_tasks} exceeded")
            task_ordinal = self._task_count
            task_name, task_spec = next(iter(tasks[index].items()))
            task_path = f"{scope_path}[{index}].{task_name}"
            node_id = f"{scope_node_pointer}/{index}/{_escape_node_pointer_segment(task_name)}"
            derived_key = (node_id, scope_path, iteration_vector, task_ordinal)
            if self._derived_execution_overlay is not None:
                overlay = self._derived_execution_overlay.get(derived_key)
                if type(overlay) is not dict:
                    raise OwsError("derived Workflow invocation identity is unresolved")
                task_spec = overlay
            operation, _ = _task_action(task_name, task_spec)
            derived_stop_after_task = False
            d5_loop = self._d5_loops.get(node_id)
            d5_control = self._d5_controls.get(node_id)
            self._observe(
                _InterpreterEvent(
                    "task_started",
                    node_id=node_id,
                    task_identity=task_path,
                    operation=operation,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                )
            )
            task_failure_emitted = False

            def observe_task_failure(
                failure_phase: str,
                *,
                legacy: bool = False,
                failed_node_id: str = node_id,
                failed_task_path: str = task_path,
                failed_operation: str = operation,
                failed_vector: tuple[int, ...] = iteration_vector,
                failed_ordinal: int = task_ordinal,
            ) -> None:
                nonlocal task_failure_emitted
                persisted_operation_failure = (
                    self._persisted_operation_failure_observation_enabled
                    and failure_phase == "operation"
                )
                if task_failure_emitted or not (
                    self._d6_observation_enabled or legacy or persisted_operation_failure
                ):
                    return
                self._observe(
                    _InterpreterEvent(
                        "task_failed",
                        node_id=failed_node_id,
                        task_identity=failed_task_path,
                        operation=failed_operation,
                        failure_phase=failure_phase,
                        iteration_vector=failed_vector,
                        task_ordinal=failed_ordinal,
                    )
                )
                task_failure_emitted = True

            task_input = current
            task_input_variables = dict(variables)
            task_input_variables["context"] = context.value
            task_input_phase_variables: dict[str, Any] | None = None
            input_config = task_spec.get("input", {})
            if "from" in input_config:
                try:
                    input_expression = self._rewrite_d5_value(
                        node_id,
                        "task_input",
                        input_config["from"],
                        task_input_variables,
                    )
                    task_input_variables = self._strict_phase_variables(
                        task_input_variables,
                        input_config["from"],
                        node_id,
                        "task_input",
                        iteration_vector,
                    )
                    task_input = evaluate_jq(
                        input_expression,
                        current,
                        task_input_variables,
                        strict_contract=(
                            None
                            if self._structured_loop_plan is not None
                            else self._strict_contract
                        ),
                    )
                    task_input_phase_variables = task_input_variables
                except Exception:
                    observe_task_failure("input", legacy=True)
                    raise
            task_variables = dict(variables)
            task_variables["context"] = context.value
            task_variables["input"] = task_input
            try:
                phase = "entry" if d5_loop is not None else "operation"
                phase_expressions = (
                    self._d5_loop_entry_expressions(d5_loop)
                    if d5_loop is not None
                    else self._operation_jq_values(operation, task_spec)
                )
                operation_variables = self._strict_phase_variables(
                    task_variables,
                    phase_expressions,
                    node_id,
                    phase,
                    iteration_vector,
                )
            except Exception:
                observe_task_failure("preparation")
                raise
            pre_checkpoint_recorded = False
            checkpoint_boundary_enabled = self.execution_checkpoint_hook is not None
            debug_boundary_enabled = self.debug_boundary_hook is not None
            loop_mode = (
                d5_loop.mode if d5_loop is not None else "for" if operation == "for" else None
            )
            if checkpoint_boundary_enabled or debug_boundary_enabled:
                pre_phases: dict[str, Any] = {"operation": operation_variables}
                if task_input_phase_variables is not None:
                    pre_phases["task_input"] = task_input_phase_variables
                pre_control: dict[str, Any] = {
                    "state": "before_action",
                    "scope": scope_path,
                    "scope_node_pointer": scope_node_pointer,
                    "task_index": index,
                    "node_pointer": node_id,
                    "task_ordinal": task_ordinal,
                }
                control_version = 1
                if loop_mode is not None:
                    control_version = 2
                    pre_control["loop_owner"] = {
                        "mode": loop_mode,
                        "state": "before_entry",
                    }
                if d5_control is not None:
                    control_version = 2
                    pre_control["loop_control_signal"] = {
                        "state": "before_transfer",
                        "operation": d5_control.operation,
                        "target_loop_pointer": d5_control.target_loop_pointer,
                        "post_unavailable_reason": "loop_control_transfer",
                    }
                pre_payload = {
                    "task_identity": task_path,
                    "operation": operation,
                    "node_pointer": node_id,
                    "iteration_vector": list(iteration_vector),
                    "ordinal": task_ordinal,
                    "scope": scope_path,
                    "control_version": control_version,
                    "scope_node_pointer": scope_node_pointer,
                    "task_index": index,
                    "effective_input": task_input,
                    "variables": {
                        "scope": variables,
                        "context": context.value,
                        "input": task_input,
                        "phases": pre_phases,
                    },
                    "control": pre_control,
                }
                if checkpoint_boundary_enabled:
                    if self._execution_plan_hook is not None:
                        self._execution_plan_hook("PRE", pre_payload)
                    pre_checkpoint_recorded = self._record_execution_checkpoint("PRE", pre_payload)
                if self.debug_boundary_hook is not None:
                    self.debug_boundary_hook(pre_payload)
            try:
                if d5_control is not None:
                    raise _StructuredLoopControlSignal(
                        d5_control.operation,
                        d5_control.target_loop_pointer,
                        task_input,
                        source_node_pointer=node_id,
                        source_task_identity=task_path,
                        source_scope=scope_path,
                        source_iteration_vector=iteration_vector,
                        source_ordinal=task_ordinal,
                    )
                if d5_loop is not None:
                    action_result = self._run_d5_loop(
                        d5_loop,
                        task_spec,
                        task_input,
                        operation_variables,
                        context,
                        task_path,
                        iteration_vector,
                        operation,
                        task_ordinal,
                    )
                else:
                    action_result = self._execute_step(
                        task_path,
                        task_name,
                        operation,
                        task_spec,
                        task_input,
                        operation_variables,
                        node_id=node_id,
                        iteration_vector=iteration_vector,
                        scope_path=scope_path,
                        task_ordinal=task_ordinal,
                    )
            except _StructuredLoopControlSignal as signal:
                if d5_loop is not None:
                    self._discard_execution_checkpoint_loop_controls(
                        node_id,
                        iteration_vector,
                        task_ordinal,
                    )
                self._observe_d6_task_controlled(
                    node_pointer=node_id,
                    operation=operation,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                    control_kind=signal.operation,
                    target_loop_pointer=signal.target_loop_pointer,
                    propagated=d5_control is None,
                )
                raise
            except Exception:
                observe_task_failure(
                    "operation",
                    legacy=self.step_runner is None and operation in {"set", "for", "switch"},
                )
                raise

            if d5_loop is not None:
                raw_task_output = action_result
                if self._derived_stop_requested:
                    derived_stop_after_task = True
                    self._derived_stop_requested = False
            elif operation == "do":
                child_scope_identity = f"{task_path}.do"
                child_node_pointer = f"{node_id}/do"
                if self._structured_loop_plan is not None:
                    try:
                        self._enter_d5_frame(node_id, "nested_do", "entry", iteration_vector)
                    except Exception:
                        observe_task_failure("frame")
                        raise
                self._observe(
                    _InterpreterEvent(
                        "scope_entered",
                        node_id=node_id,
                        scope_identity=child_scope_identity,
                        operation="do",
                    )
                )
                try:
                    nested = self._run_scope(
                        task_spec["do"],
                        task_input,
                        dict(variables),
                        context,
                        child_scope_identity,
                        child_node_pointer,
                        iteration_vector,
                    )
                except _DerivedExecutionComplete as complete:
                    nested = _ScopeResult(complete.output)
                    derived_stop_after_task = True
                except _StructuredLoopControlSignal as signal:
                    if self._structured_loop_plan is not None:
                        try:
                            self._close_d5_frame(
                                node_id,
                                "nested_do",
                                "output",
                                iteration_vector,
                            )
                        except Exception:
                            observe_task_failure("frame")
                            raise
                    self._observe(
                        _InterpreterEvent(
                            "scope_exited",
                            node_id=node_id,
                            scope_identity=child_scope_identity,
                            operation="do",
                        )
                    )
                    self._observe_d6_task_controlled(
                        node_pointer=node_id,
                        operation=operation,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        control_kind=signal.operation,
                        target_loop_pointer=signal.target_loop_pointer,
                        propagated=True,
                    )
                    raise
                except Exception:
                    observe_task_failure("nested")
                    raise
                if self._structured_loop_plan is not None:
                    try:
                        self._close_d5_frame(node_id, "nested_do", "output", iteration_vector)
                    except Exception:
                        observe_task_failure("frame")
                        raise
                self._observe(
                    _InterpreterEvent(
                        "scope_exited",
                        node_id=node_id,
                        scope_identity=child_scope_identity,
                        operation="do",
                    )
                )
                raw_task_output = nested.value
            elif operation == "for":
                for_spec = task_spec["for"]
                each_name = for_spec.get("each", "item")
                at_name = for_spec.get("at", "index")
                loop_outputs: list[Any] = []
                for loop_index, item in enumerate(action_result):
                    full_iteration_vector = iteration_vector + (loop_index,)
                    loop_variables = dict(variables)
                    loop_variables[each_name] = item
                    loop_variables[at_name] = loop_index
                    iteration_identity = f"{task_path}.iteration[{loop_index}]"
                    child_scope_identity = f"{iteration_identity}.do"
                    self._observe(
                        _InterpreterEvent(
                            "iteration_started",
                            node_id=node_id,
                            task_identity=task_path,
                            scope_identity=iteration_identity,
                            operation="for",
                            iteration_ordinal=loop_index,
                            iteration_vector=(
                                full_iteration_vector if self._d6_observation_enabled else None
                            ),
                            task_ordinal=(task_ordinal if self._d6_observation_enabled else None),
                            loop_mode=("for" if self._d6_observation_enabled else None),
                        )
                    )
                    self._observe(
                        _InterpreterEvent(
                            "scope_entered",
                            node_id=node_id,
                            scope_identity=child_scope_identity,
                            operation="for",
                            iteration_ordinal=loop_index,
                        )
                    )
                    try:
                        nested = self._run_scope(
                            task_spec["do"],
                            task_input,
                            loop_variables,
                            context,
                            child_scope_identity,
                            f"{node_id}/do",
                            full_iteration_vector,
                        )
                    except _DerivedExecutionComplete as complete:
                        loop_outputs.append(complete.output)
                        derived_stop_after_task = True
                        break
                    except _StructuredLoopControlSignal as signal:
                        if self._d6_observation_enabled:
                            self._observe_d6_iteration(
                                "iteration_controlled",
                                node_pointer=node_id,
                                operation=operation,
                                loop_mode="for",
                                iteration_vector=full_iteration_vector,
                                task_ordinal=task_ordinal,
                                control_kind=signal.operation,
                                target_loop_pointer=signal.target_loop_pointer,
                                propagated=True,
                            )
                            self._observe_d6_loop_termination(
                                node_pointer=node_id,
                                operation=operation,
                                loop_mode="for",
                                iteration_vector=iteration_vector,
                                task_ordinal=task_ordinal,
                                termination="control_propagated",
                                control_kind=signal.operation,
                                target_loop_pointer=signal.target_loop_pointer,
                                propagated=True,
                            )
                            self._observe_d6_task_controlled(
                                node_pointer=node_id,
                                operation=operation,
                                iteration_vector=iteration_vector,
                                task_ordinal=task_ordinal,
                                control_kind=signal.operation,
                                target_loop_pointer=signal.target_loop_pointer,
                                propagated=True,
                            )
                        raise
                    except Exception:
                        observe_task_failure("nested")
                        raise
                    self._observe(
                        _InterpreterEvent(
                            "scope_exited",
                            node_id=node_id,
                            scope_identity=child_scope_identity,
                            operation="for",
                            iteration_ordinal=loop_index,
                        )
                    )
                    loop_outputs.append(nested.value)
                    self._observe(
                        _InterpreterEvent(
                            "iteration_completed",
                            node_id=node_id,
                            task_identity=task_path,
                            scope_identity=iteration_identity,
                            operation="for",
                            iteration_ordinal=loop_index,
                            iteration_vector=(
                                full_iteration_vector if self._d6_observation_enabled else None
                            ),
                            task_ordinal=(task_ordinal if self._d6_observation_enabled else None),
                            loop_mode=("for" if self._d6_observation_enabled else None),
                        )
                    )
                raw_task_output = loop_outputs
                self._observe_d6_loop_termination(
                    node_pointer=node_id,
                    operation=operation,
                    loop_mode="for",
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                    termination="exhausted",
                )
            elif operation == "switch":
                raw_task_output = task_input
            else:
                raw_task_output = action_result

            output_config = task_spec.get("output", {})
            output_phase_variables: dict[str, Any] | None = None
            if "as" in output_config:
                raw_output_variables = dict(variables)
                raw_output_variables.update({"context": context.value, "input": task_input})
                try:
                    output_expression = self._rewrite_d5_value(
                        node_id,
                        "output",
                        output_config["as"],
                        raw_output_variables,
                    )
                    raw_output_variables = self._strict_phase_variables(
                        raw_output_variables,
                        output_config["as"],
                        node_id,
                        "output",
                        iteration_vector,
                    )
                    output_phase_variables = raw_output_variables
                    transformed_task_output = evaluate_jq(
                        output_expression,
                        raw_task_output,
                        raw_output_variables,
                        strict_contract=(
                            None
                            if self._structured_loop_plan is not None
                            else self._strict_contract
                        ),
                    )
                except Exception:
                    self._observe(
                        _InterpreterEvent(
                            "task_failed",
                            node_id=node_id,
                            task_identity=task_path,
                            operation=operation,
                            failure_phase="output",
                            iteration_vector=iteration_vector,
                            task_ordinal=task_ordinal,
                        )
                    )
                    raise
            else:
                transformed_task_output = raw_task_output

            export_config = task_spec.get("export", {})
            export_phase_variables: dict[str, Any] | None = None
            if "as" in export_config:
                export_variables = dict(variables)
                export_variables.update(
                    {
                        "context": context.value,
                        "input": task_input,
                        "output": transformed_task_output,
                    }
                )
                try:
                    export_expression = self._rewrite_d5_value(
                        node_id,
                        "export",
                        export_config["as"],
                        export_variables,
                    )
                    export_variables = self._strict_phase_variables(
                        export_variables,
                        export_config["as"],
                        node_id,
                        "export",
                        iteration_vector,
                    )
                    export_phase_variables = export_variables
                    context.value = evaluate_jq(
                        export_expression,
                        transformed_task_output,
                        export_variables,
                        strict_contract=(
                            None
                            if self._structured_loop_plan is not None
                            else self._strict_contract
                        ),
                    )
                except Exception:
                    self._observe(
                        _InterpreterEvent(
                            "task_failed",
                            node_id=node_id,
                            task_identity=task_path,
                            operation=operation,
                            failure_phase="export",
                            iteration_vector=iteration_vector,
                            task_ordinal=task_ordinal,
                        )
                    )
                    raise

            current = transformed_task_output
            self._observe(
                _InterpreterEvent(
                    "task_completed",
                    node_id=node_id,
                    task_identity=task_path,
                    operation=operation,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                )
            )

            if operation == "switch":
                directive = action_result["__ows_control__"]
                if isinstance(directive, str) and (
                    directive in {"exit", "continue"} or directive in name_to_index
                ):
                    target_node_pointer = None
                    if self._d6_observation_enabled and directive in name_to_index:
                        target_index = name_to_index[directive]
                        target_name = names[target_index]
                        target_node_pointer = (
                            f"{scope_node_pointer}/{target_index}/"
                            f"{_escape_node_pointer_segment(target_name)}"
                        )
                    self._observe(
                        _InterpreterEvent(
                            "branch_selected",
                            node_id=node_id,
                            task_identity=task_path,
                            operation=operation,
                            branch_class=(
                                "exit"
                                if directive == "exit"
                                else "continue"
                                if directive == "continue"
                                else "jump"
                            ),
                            case_index=self._switch_case_index(task_spec["switch"], directive),
                            iteration_vector=(
                                iteration_vector if self._d6_observation_enabled else None
                            ),
                            task_ordinal=(task_ordinal if self._d6_observation_enabled else None),
                            target_node_pointer=target_node_pointer,
                        )
                    )
                terminal = directive == "exit"
                next_index = (
                    None
                    if terminal
                    else index + 1
                    if directive == "continue"
                    else name_to_index[directive]
                )
                if checkpoint_boundary_enabled and pre_checkpoint_recorded:
                    next_position = _execution_checkpoint_next_position(
                        tasks,
                        names,
                        scope_node_pointer,
                        next_index,
                        terminal=terminal,
                    )
                    post_phases: dict[str, Any] = {"operation": operation_variables}
                    if task_input_phase_variables is not None:
                        post_phases["task_input"] = task_input_phase_variables
                    if output_phase_variables is not None:
                        post_phases["output"] = output_phase_variables
                    if export_phase_variables is not None:
                        post_phases["export"] = export_phase_variables
                    post_payload = {
                        "task_identity": task_path,
                        "operation": operation,
                        "node_pointer": node_id,
                        "iteration_vector": list(iteration_vector),
                        "ordinal": task_ordinal,
                        "scope": scope_path,
                        "scope_node_pointer": scope_node_pointer,
                        "task_index": index,
                        "effective_output": transformed_task_output,
                        "variables": {
                            "scope": variables,
                            "context": context.value,
                            "input": task_input,
                            "output": transformed_task_output,
                            "phases": post_phases,
                        },
                        "control": {
                            "state": "after_branch",
                            "scope": scope_path,
                            "scope_node_pointer": scope_node_pointer,
                            "task_index": index,
                            "node_pointer": node_id,
                            "task_ordinal": task_ordinal,
                            "branch": directive,
                            "next_position": next_position,
                        },
                        "next_position": next_position,
                    }
                    if self._execution_plan_hook is not None:
                        self._execution_plan_hook("POST", post_payload)
                    self._record_execution_checkpoint("POST", post_payload)
                if directive == "exit":
                    return _ScopeResult(current, exited=True)
                if directive == "continue":
                    index += 1
                else:
                    index = name_to_index[directive]
                continue

            directive = task_spec.get("then", "continue")
            if (
                self._d6_observation_enabled
                and operation != "switch"
                and (directive == "exit" or directive in name_to_index)
            ):
                target_node_pointer = None
                branch_class = "exit"
                if directive != "exit":
                    target_index = name_to_index[directive]
                    target_name = names[target_index]
                    target_node_pointer = (
                        f"{scope_node_pointer}/{target_index}/"
                        f"{_escape_node_pointer_segment(target_name)}"
                    )
                    branch_class = "jump"
                self._observe(
                    _InterpreterEvent(
                        "branch_selected",
                        node_id=node_id,
                        task_identity=task_path,
                        operation=operation,
                        branch_class=branch_class,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        target_node_pointer=target_node_pointer,
                    )
                )
            terminal = directive == "exit"
            next_index = (
                None
                if terminal
                else index + 1
                if directive == "continue"
                else name_to_index[directive]
            )
            if checkpoint_boundary_enabled and pre_checkpoint_recorded:
                next_position = _execution_checkpoint_next_position(
                    tasks,
                    names,
                    scope_node_pointer,
                    next_index,
                    terminal=terminal,
                )
                post_phases = {"operation": operation_variables}
                if task_input_phase_variables is not None:
                    post_phases["task_input"] = task_input_phase_variables
                if output_phase_variables is not None:
                    post_phases["output"] = output_phase_variables
                if export_phase_variables is not None:
                    post_phases["export"] = export_phase_variables
                post_control: dict[str, Any] = {
                    "state": "after_branch",
                    "scope": scope_path,
                    "scope_node_pointer": scope_node_pointer,
                    "task_index": index,
                    "node_pointer": node_id,
                    "task_ordinal": task_ordinal,
                    "branch": directive,
                    "next_position": next_position,
                }
                post_control_version = 1
                if loop_mode is not None:
                    signals = self._take_execution_checkpoint_loop_controls(
                        node_id,
                        iteration_vector,
                        task_ordinal,
                    )
                    termination = (
                        action_result.get("termination")
                        if type(action_result) is dict
                        and type(action_result.get("termination")) is str
                        else None
                    )
                    if termination is None:
                        termination = (
                            "break"
                            if any(
                                item["operation"] == "break" and not item["propagated"]
                                for item in signals
                            )
                            else "exhausted"
                        )
                    loop_owner: dict[str, Any] = {
                        "mode": loop_mode,
                        "termination": termination,
                        "signals": signals,
                    }
                    if type(action_result) is list:
                        loop_owner["iteration_result_count"] = len(action_result)
                    elif (
                        type(action_result) is dict and type(action_result.get("iterations")) is int
                    ):
                        loop_owner["iteration_result_count"] = action_result["iterations"]
                    post_control["loop_owner"] = loop_owner
                    post_control_version = 2
                post_payload = {
                    "task_identity": task_path,
                    "operation": operation,
                    "node_pointer": node_id,
                    "iteration_vector": list(iteration_vector),
                    "ordinal": task_ordinal,
                    "scope": scope_path,
                    "control_version": post_control_version,
                    "scope_node_pointer": scope_node_pointer,
                    "task_index": index,
                    "effective_output": transformed_task_output,
                    "variables": {
                        "scope": variables,
                        "context": context.value,
                        "input": task_input,
                        "output": transformed_task_output,
                        "phases": post_phases,
                    },
                    "control": post_control,
                    "next_position": next_position,
                }
                if self._execution_plan_hook is not None:
                    self._execution_plan_hook("POST", post_payload)
                self._record_execution_checkpoint("POST", post_payload)
            if self._derived_execution_end == derived_key or derived_stop_after_task:
                raise _DerivedExecutionComplete(current)
            if directive == "exit":
                return _ScopeResult(current, exited=True)
            if directive == "continue":
                index += 1
            else:
                index = name_to_index[directive]
        return _ScopeResult(current)

    @staticmethod
    def _d5_loop_entry_expressions(loop: Any) -> Any:
        if loop.collection_expression is not None:
            return loop.collection_expression
        return loop.max_iterations if type(loop.max_iterations) is str else None

    @staticmethod
    def _d5_expression(value: str | None) -> str:
        if type(value) is not str:
            raise OwsError("D5 loop expression is unavailable")
        return value if value.startswith("${") else "${" + value + "}"

    def _rewrite_d5_value(
        self,
        node_id: str,
        phase: str,
        value: Any,
        variables: Mapping[str, Any],
    ) -> Any:
        if self._structured_loop_plan is None or self._strict_contract is None:
            return value
        if type(value) is str and value.startswith("${") and value.endswith("}"):
            from .structured_loops import rewrite_structured_loop_expression

            try:
                rewritten = rewrite_structured_loop_expression(
                    self._structured_loop_plan,
                    self._strict_contract,
                    node_id,
                    phase,
                    value,
                    variable_names=frozenset(variables),
                )
            except Exception:
                raise OwsError("D5 workflow expression is invalid") from None
            return "${" + rewritten + "}"
        if type(value) is dict:
            return {
                key: self._rewrite_d5_value(node_id, phase, child, variables)
                for key, child in value.items()
            }
        if type(value) is list:
            return [self._rewrite_d5_value(node_id, phase, child, variables) for child in value]
        return value

    def _enter_d5_frame(
        self,
        node_id: str,
        frame_kind: str,
        phase: str,
        iteration_vector: tuple[int, ...],
    ) -> None:
        if self.strict_variable_runtime is not None:
            self.strict_variable_runtime.enter_scope_frame(
                node_id,
                frame_kind,
                phase,
                iteration_vector,
                (
                    None
                    if self.strict_variable_runtime.has_durable_d5_checkpoint_provider
                    else datetime.now(UTC)
                ),
            )

    def _close_d5_frame(
        self,
        node_id: str,
        frame_kind: str,
        phase: str,
        iteration_vector: tuple[int, ...],
    ) -> None:
        if self.strict_variable_runtime is not None:
            self.strict_variable_runtime.close_scope_frame(
                node_id,
                frame_kind,
                phase,
                iteration_vector,
                (
                    None
                    if self.strict_variable_runtime.has_durable_d5_checkpoint_provider
                    else datetime.now(UTC)
                ),
            )

    def _d5_checkpoint(self, action: str, *arguments: Any) -> Any:
        adapter = self.strict_variable_runtime
        if adapter is None or not adapter.has_durable_d5_checkpoint_provider:
            return None
        return adapter.run_d5_checkpoint(action, *arguments)

    def _has_durable_d5_checkpoint_provider(self) -> bool:
        adapter = self.strict_variable_runtime
        return adapter is not None and adapter.has_durable_d5_checkpoint_provider

    @staticmethod
    def _require_d5_checkpoint(
        action: str,
        checkpoint: Any,
        expected_fields: set[str],
        expected_values: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if type(checkpoint) is not dict or set(checkpoint) != expected_fields:
            raise OwsError(f"D5 {action} checkpoint is invalid")
        for key, expected in (expected_values or {}).items():
            if canonical_json(checkpoint[key]) != canonical_json(expected):
                raise OwsError(f"D5 {action} checkpoint is invalid")
        return checkpoint

    def _require_d5_control_checkpoint(
        self,
        action: str,
        checkpoint: Any,
        expected_result: Any,
        expected_control: str,
        expected_target: str,
    ) -> dict[str, Any]:
        return self._require_d5_checkpoint(
            action,
            checkpoint,
            {"result", "control", "target_loop_pointer"},
            {
                "result": expected_result,
                "control": expected_control,
                "target_loop_pointer": expected_target,
            },
        )

    def _run_d5_loop(
        self,
        loop: Any,
        task_spec: dict[str, Any],
        task_input: Any,
        entry_variables: dict[str, Any],
        context: _WorkflowContext,
        task_path: str,
        iteration_vector: tuple[int, ...],
        operation: str = "do",
        task_ordinal: int = 1,
    ) -> Any:
        entry = self._d5_checkpoint(
            "loop_entry",
            loop.node_pointer,
            iteration_vector,
            task_input,
            entry_variables,
        )
        collection: Any = None
        maximum: Any = None
        if self._has_durable_d5_checkpoint_provider():
            entry = self._require_d5_checkpoint(
                "loop entry",
                entry,
                {"collection", "maximum"},
            )
            collection = entry.get("collection")
            maximum = entry.get("maximum")
            if loop.mode == "for":
                if type(collection) is not list or maximum is not None:
                    raise OwsError("D5 loop entry checkpoint is invalid")
            elif collection is not None or type(maximum) is not int or maximum <= 0:
                raise OwsError("D5 loop entry checkpoint is invalid")
        else:
            if loop.mode == "for":
                expression = self._d5_expression(loop.rewritten_collection_expression)
                collection = evaluate_jq(
                    expression,
                    task_input,
                    entry_variables,
                    strict_error_boundary=True,
                )
                if not isinstance(collection, list):
                    raise OwsError("for.in must produce an array")
                maximum = None
            else:
                maximum_value = loop.rewritten_max_iterations
                if type(maximum_value) is int:
                    maximum = maximum_value
                else:
                    try:
                        maximum = evaluate_jq_single_result(
                            self._d5_expression(maximum_value),
                            task_input,
                            entry_variables,
                            strict_error_boundary=True,
                        )
                    except OwsError:
                        raise OwsError(
                            "structured loop max_iterations must produce exactly one "
                            "positive integer"
                        ) from None
                if type(maximum) is not int or maximum <= 0:
                    raise OwsError("structured loop max_iterations must be a positive integer")

        self._enter_d5_frame(loop.node_pointer, "loop", "entry", iteration_vector)
        try:
            if loop.mode == "for":
                outputs: list[Any] = []
                loop_termination = "exhausted"
                if loop.each_name is None:
                    raise OwsError("D5 For plan has no item variable")
                assert isinstance(collection, list)
                for ordinal, item in enumerate(collection):
                    vector = iteration_vector + (ordinal,)
                    body_variables = dict(entry_variables)
                    body_variables[loop.each_name] = item
                    body_variables[loop.at_name] = ordinal
                    iteration_start = self._d5_checkpoint(
                        "iteration_start", loop.node_pointer, vector
                    )
                    if self._has_durable_d5_checkpoint_provider():
                        self._require_d5_checkpoint(
                            "iteration start",
                            iteration_start,
                            {"iteration_vector", "started"},
                            {"iteration_vector": list(vector), "started": True},
                        )
                    self._observe_d6_iteration(
                        "iteration_started",
                        node_pointer=loop.node_pointer,
                        operation=operation,
                        loop_mode=loop.mode,
                        iteration_vector=vector,
                        task_ordinal=task_ordinal,
                    )
                    self._enter_d5_frame(loop.node_pointer, "iteration", "body", vector)
                    try:
                        body = self._run_scope(
                            task_spec["do"],
                            task_input,
                            body_variables,
                            context,
                            f"{task_path}.iteration[{ordinal}].do",
                            f"{loop.node_pointer}/do",
                            vector,
                        )
                    except _DerivedExecutionComplete as complete:
                        iteration_result = self._finish_derived_d5_iteration(
                            loop,
                            vector,
                            complete.output,
                            operation,
                            task_ordinal,
                        )
                        outputs.append(iteration_result)
                        loop_termination = "derived"
                        break
                    except _StructuredLoopControlSignal as signal:
                        self._close_d5_frame(loop.node_pointer, "iteration", "body", vector)
                        end = self._d5_checkpoint(
                            "iteration_end",
                            loop.node_pointer,
                            vector,
                            signal.input_data,
                            signal.operation,
                            signal.target_loop_pointer,
                        )
                        if self._has_durable_d5_checkpoint_provider():
                            end = self._require_d5_control_checkpoint(
                                "iteration end",
                                end,
                                signal.input_data,
                                signal.operation,
                                signal.target_loop_pointer,
                            )
                        if signal.operation not in {"break", "continue"}:
                            raise OwsError("D5 loop control operation is invalid") from None
                        propagated = signal.target_loop_pointer != loop.node_pointer
                        self._record_execution_checkpoint_loop_control(
                            loop_node_pointer=loop.node_pointer,
                            owner_iteration_vector=iteration_vector,
                            owner_ordinal=task_ordinal,
                            iteration_vector=vector,
                            signal=signal,
                            propagated=propagated,
                        )
                        self._observe_d6_iteration(
                            "iteration_controlled",
                            node_pointer=loop.node_pointer,
                            operation=operation,
                            loop_mode=loop.mode,
                            iteration_vector=vector,
                            task_ordinal=task_ordinal,
                            control_kind=signal.operation,
                            target_loop_pointer=signal.target_loop_pointer,
                            propagated=propagated,
                        )
                        if propagated:
                            self._observe_d6_loop_termination(
                                node_pointer=loop.node_pointer,
                                operation=operation,
                                loop_mode=loop.mode,
                                iteration_vector=iteration_vector,
                                task_ordinal=task_ordinal,
                                termination="control_propagated",
                                control_kind=signal.operation,
                                target_loop_pointer=signal.target_loop_pointer,
                                propagated=True,
                            )
                            raise
                        iteration_result = (
                            end["result"]
                            if self._has_durable_d5_checkpoint_provider()
                            else signal.input_data
                        )
                        outputs.append(iteration_result)
                        if signal.operation == "break":
                            loop_termination = "break"
                            self._observe_d6_loop_termination(
                                node_pointer=loop.node_pointer,
                                operation=operation,
                                loop_mode=loop.mode,
                                iteration_vector=iteration_vector,
                                task_ordinal=task_ordinal,
                                termination="break",
                                control_kind="break",
                                target_loop_pointer=loop.node_pointer,
                            )
                            break
                    else:
                        self._close_d5_frame(loop.node_pointer, "iteration", "body", vector)
                        end = self._d5_checkpoint(
                            "iteration_end",
                            loop.node_pointer,
                            vector,
                            body.value,
                            "normal",
                            loop.node_pointer,
                        )
                        if self._has_durable_d5_checkpoint_provider():
                            end = self._require_d5_control_checkpoint(
                                "iteration end",
                                end,
                                body.value,
                                "normal",
                                loop.node_pointer,
                            )
                        self._observe_d6_iteration(
                            "iteration_completed",
                            node_pointer=loop.node_pointer,
                            operation=operation,
                            loop_mode=loop.mode,
                            iteration_vector=vector,
                            task_ordinal=task_ordinal,
                        )
                        iteration_result = (
                            end["result"]
                            if self._has_durable_d5_checkpoint_provider()
                            else body.value
                        )
                        outputs.append(iteration_result)
                if loop_termination == "exhausted":
                    self._observe_d6_loop_termination(
                        node_pointer=loop.node_pointer,
                        operation=operation,
                        loop_mode=loop.mode,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        termination="exhausted",
                    )
                result: Any = outputs
            elif loop.mode == "while":
                assert isinstance(maximum, int)
                result = self._run_d5_while(
                    loop,
                    task_spec,
                    task_input,
                    entry_variables,
                    context,
                    task_path,
                    iteration_vector,
                    maximum,
                    operation,
                    task_ordinal,
                )
            elif loop.mode == "repeat-until":
                assert isinstance(maximum, int)
                result = self._run_d5_repeat_until(
                    loop,
                    task_spec,
                    task_input,
                    entry_variables,
                    context,
                    task_path,
                    iteration_vector,
                    maximum,
                    operation,
                    task_ordinal,
                )
            else:
                raise OwsError("D5 loop mode is invalid")
        except _StructuredLoopControlSignal as signal:
            self._close_d5_frame(loop.node_pointer, "loop", "output", iteration_vector)
            exit_result = self._d5_checkpoint(
                "loop_exit",
                loop.node_pointer,
                iteration_vector,
                None,
                signal.operation,
                signal.target_loop_pointer,
            )
            if self._has_durable_d5_checkpoint_provider():
                self._require_d5_control_checkpoint(
                    "loop exit",
                    exit_result,
                    None,
                    signal.operation,
                    signal.target_loop_pointer,
                )
            raise
        self._close_d5_frame(loop.node_pointer, "loop", "output", iteration_vector)
        exit_result = self._d5_checkpoint(
            "loop_exit",
            loop.node_pointer,
            iteration_vector,
            result,
            "normal",
            loop.node_pointer,
        )
        if self._has_durable_d5_checkpoint_provider():
            exit_result = self._require_d5_control_checkpoint(
                "loop exit",
                exit_result,
                result,
                "normal",
                loop.node_pointer,
            )
            return exit_result["result"]
        return result

    def _evaluate_d5_condition(
        self,
        loop: Any,
        phase: str,
        candidate_input: Any,
        variables: dict[str, Any],
        iteration_vector: tuple[int, ...],
    ) -> bool:
        condition = self._d5_expression(loop.rewritten_condition)
        condition_variables = self._strict_phase_variables(
            variables,
            condition,
            loop.node_pointer,
            phase,
            iteration_vector,
        )
        if self._structured_loop_plan is not None and self._has_durable_d5_checkpoint_provider():
            checkpoint = self._require_d5_checkpoint(
                "condition",
                self._d5_checkpoint(
                    "condition",
                    phase,
                    loop.node_pointer,
                    iteration_vector,
                    candidate_input,
                    condition_variables,
                ),
                {"condition", "iteration_vector"},
            )
            checkpoint_condition = checkpoint.get("condition")
            if type(checkpoint_condition) is not bool:
                raise OwsError("structured loop condition must produce exactly one boolean")
            checkpoint_vector = checkpoint.get("iteration_vector")
            if (
                type(checkpoint_vector) is not list
                or any(type(index) is not int or index < 0 for index in checkpoint_vector)
                or tuple(checkpoint_vector) != iteration_vector
            ):
                raise OwsError("D5 condition checkpoint is invalid")
            return checkpoint_condition
        try:
            result = evaluate_jq_single_result(
                condition,
                candidate_input,
                condition_variables,
                strict_error_boundary=True,
            )
        except OwsError:
            raise OwsError("structured loop condition must produce exactly one boolean") from None
        if type(result) is not bool:
            raise OwsError("structured loop condition must produce exactly one boolean")
        return result

    def _finish_derived_d5_iteration(
        self,
        loop: Any,
        iteration_vector: tuple[int, ...],
        result: Any,
        operation: str,
        task_ordinal: int,
    ) -> Any:
        self._close_d5_frame(loop.node_pointer, "iteration", "body", iteration_vector)
        checkpoint = self._d5_checkpoint(
            "iteration_end",
            loop.node_pointer,
            iteration_vector,
            result,
            "normal",
            loop.node_pointer,
        )
        if self._has_durable_d5_checkpoint_provider():
            checkpoint = self._require_d5_control_checkpoint(
                "iteration end",
                checkpoint,
                result,
                "normal",
                loop.node_pointer,
            )
            result = checkpoint["result"]
        self._observe_d6_iteration(
            "iteration_completed",
            node_pointer=loop.node_pointer,
            operation=operation,
            loop_mode=loop.mode,
            iteration_vector=iteration_vector,
            task_ordinal=task_ordinal,
        )
        self._derived_stop_requested = True
        return result

    def _run_d5_while(
        self,
        loop: Any,
        task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        context: _WorkflowContext,
        task_path: str,
        iteration_vector: tuple[int, ...],
        maximum: int,
        operation: str,
        task_ordinal: int,
    ) -> dict[str, Any]:
        last: Any = None
        iterations = 0
        condition_input = task_input
        termination = "condition"
        while True:
            candidate_vector = iteration_vector + (iterations,)
            condition_variables = dict(variables)
            condition_variables.update(
                {"context": context.value, "input": task_input, loop.at_name: iterations}
            )
            if not self._evaluate_d5_condition(
                loop,
                "condition_pre",
                condition_input,
                condition_variables,
                candidate_vector,
            ):
                termination = "condition"
                self._observe_d6_loop_termination(
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                    termination=termination,
                )
                break
            if iterations >= maximum:
                termination = "limit"
                self._observe_d6_loop_termination(
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                    termination=termination,
                )
                break
            vector = iteration_vector + (iterations,)
            body_variables = dict(variables)
            body_variables[loop.at_name] = iterations
            iteration_start = self._d5_checkpoint("iteration_start", loop.node_pointer, vector)
            if self._has_durable_d5_checkpoint_provider():
                self._require_d5_checkpoint(
                    "iteration start",
                    iteration_start,
                    {"iteration_vector", "started"},
                    {"iteration_vector": list(vector), "started": True},
                )
            self._observe_d6_iteration(
                "iteration_started",
                node_pointer=loop.node_pointer,
                operation=operation,
                loop_mode=loop.mode,
                iteration_vector=vector,
                task_ordinal=task_ordinal,
            )
            self._enter_d5_frame(loop.node_pointer, "iteration", "body", vector)
            try:
                body = self._run_scope(
                    task_spec["do"],
                    task_input,
                    body_variables,
                    context,
                    f"{task_path}.iteration[{iterations}].do",
                    f"{loop.node_pointer}/do",
                    vector,
                )
            except _DerivedExecutionComplete as complete:
                last = self._finish_derived_d5_iteration(
                    loop,
                    vector,
                    complete.output,
                    operation,
                    task_ordinal,
                )
                iterations += 1
                termination = "derived"
                break
            except _StructuredLoopControlSignal as signal:
                self._close_d5_frame(loop.node_pointer, "iteration", "body", vector)
                end = self._d5_checkpoint(
                    "iteration_end",
                    loop.node_pointer,
                    vector,
                    signal.input_data,
                    signal.operation,
                    signal.target_loop_pointer,
                )
                if self._has_durable_d5_checkpoint_provider():
                    end = self._require_d5_control_checkpoint(
                        "iteration end",
                        end,
                        signal.input_data,
                        signal.operation,
                        signal.target_loop_pointer,
                    )
                if signal.operation not in {"break", "continue"}:
                    raise OwsError("D5 loop control operation is invalid") from None
                propagated = signal.target_loop_pointer != loop.node_pointer
                self._record_execution_checkpoint_loop_control(
                    loop_node_pointer=loop.node_pointer,
                    owner_iteration_vector=iteration_vector,
                    owner_ordinal=task_ordinal,
                    iteration_vector=vector,
                    signal=signal,
                    propagated=propagated,
                )
                self._observe_d6_iteration(
                    "iteration_controlled",
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=vector,
                    task_ordinal=task_ordinal,
                    control_kind=signal.operation,
                    target_loop_pointer=signal.target_loop_pointer,
                    propagated=propagated,
                )
                if propagated:
                    self._observe_d6_loop_termination(
                        node_pointer=loop.node_pointer,
                        operation=operation,
                        loop_mode=loop.mode,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        termination="control_propagated",
                        control_kind=signal.operation,
                        target_loop_pointer=signal.target_loop_pointer,
                        propagated=True,
                    )
                    raise
                last = (
                    end["result"]
                    if self._has_durable_d5_checkpoint_provider()
                    else signal.input_data
                )
                iterations += 1
                if signal.operation == "break":
                    termination = "break"
                    self._observe_d6_loop_termination(
                        node_pointer=loop.node_pointer,
                        operation=operation,
                        loop_mode=loop.mode,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        termination=termination,
                        control_kind="break",
                        target_loop_pointer=loop.node_pointer,
                    )
                    break
            else:
                self._close_d5_frame(loop.node_pointer, "iteration", "body", vector)
                end = self._d5_checkpoint(
                    "iteration_end",
                    loop.node_pointer,
                    vector,
                    body.value,
                    "normal",
                    loop.node_pointer,
                )
                if self._has_durable_d5_checkpoint_provider():
                    end = self._require_d5_control_checkpoint(
                        "iteration end",
                        end,
                        body.value,
                        "normal",
                        loop.node_pointer,
                    )
                self._observe_d6_iteration(
                    "iteration_completed",
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=vector,
                    task_ordinal=task_ordinal,
                )
                last = end["result"] if self._has_durable_d5_checkpoint_provider() else body.value
                iterations += 1
            if termination == "derived":
                break
            condition_input = last
        return {"iterations": iterations, "termination": termination, "last": last}

    def _run_d5_repeat_until(
        self,
        loop: Any,
        task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        context: _WorkflowContext,
        task_path: str,
        iteration_vector: tuple[int, ...],
        maximum: int,
        operation: str,
        task_ordinal: int,
    ) -> dict[str, Any]:
        last: Any = None
        iterations = 0
        termination = "condition"
        while True:
            completed_index = iterations
            vector = iteration_vector + (completed_index,)
            body_variables = dict(variables)
            body_variables[loop.at_name] = completed_index
            iteration_start = self._d5_checkpoint("iteration_start", loop.node_pointer, vector)
            if self._has_durable_d5_checkpoint_provider():
                self._require_d5_checkpoint(
                    "iteration start",
                    iteration_start,
                    {"iteration_vector", "started"},
                    {"iteration_vector": list(vector), "started": True},
                )
            self._observe_d6_iteration(
                "iteration_started",
                node_pointer=loop.node_pointer,
                operation=operation,
                loop_mode=loop.mode,
                iteration_vector=vector,
                task_ordinal=task_ordinal,
            )
            self._enter_d5_frame(loop.node_pointer, "iteration", "body", vector)
            try:
                body = self._run_scope(
                    task_spec["do"],
                    task_input,
                    body_variables,
                    context,
                    f"{task_path}.iteration[{completed_index}].do",
                    f"{loop.node_pointer}/do",
                    vector,
                )
            except _DerivedExecutionComplete as complete:
                last = self._finish_derived_d5_iteration(
                    loop,
                    vector,
                    complete.output,
                    operation,
                    task_ordinal,
                )
                iterations += 1
                termination = "derived"
                break
            except _StructuredLoopControlSignal as signal:
                self._close_d5_frame(loop.node_pointer, "iteration", "body", vector)
                end = self._d5_checkpoint(
                    "iteration_end",
                    loop.node_pointer,
                    vector,
                    signal.input_data,
                    signal.operation,
                    signal.target_loop_pointer,
                )
                if self._has_durable_d5_checkpoint_provider():
                    end = self._require_d5_control_checkpoint(
                        "iteration end",
                        end,
                        signal.input_data,
                        signal.operation,
                        signal.target_loop_pointer,
                    )
                if signal.operation not in {"break", "continue"}:
                    raise OwsError("D5 loop control operation is invalid") from None
                propagated = signal.target_loop_pointer != loop.node_pointer
                self._record_execution_checkpoint_loop_control(
                    loop_node_pointer=loop.node_pointer,
                    owner_iteration_vector=iteration_vector,
                    owner_ordinal=task_ordinal,
                    iteration_vector=vector,
                    signal=signal,
                    propagated=propagated,
                )
                self._observe_d6_iteration(
                    "iteration_controlled",
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=vector,
                    task_ordinal=task_ordinal,
                    control_kind=signal.operation,
                    target_loop_pointer=signal.target_loop_pointer,
                    propagated=propagated,
                )
                if propagated:
                    self._observe_d6_loop_termination(
                        node_pointer=loop.node_pointer,
                        operation=operation,
                        loop_mode=loop.mode,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        termination="control_propagated",
                        control_kind=signal.operation,
                        target_loop_pointer=signal.target_loop_pointer,
                        propagated=True,
                    )
                    raise
                last = (
                    end["result"]
                    if self._has_durable_d5_checkpoint_provider()
                    else signal.input_data
                )
                iterations += 1
                if signal.operation == "break":
                    termination = "break"
                    self._observe_d6_loop_termination(
                        node_pointer=loop.node_pointer,
                        operation=operation,
                        loop_mode=loop.mode,
                        iteration_vector=iteration_vector,
                        task_ordinal=task_ordinal,
                        termination=termination,
                        control_kind="break",
                        target_loop_pointer=loop.node_pointer,
                    )
                    break
            else:
                self._close_d5_frame(loop.node_pointer, "iteration", "body", vector)
                end = self._d5_checkpoint(
                    "iteration_end",
                    loop.node_pointer,
                    vector,
                    body.value,
                    "normal",
                    loop.node_pointer,
                )
                if self._has_durable_d5_checkpoint_provider():
                    end = self._require_d5_control_checkpoint(
                        "iteration end",
                        end,
                        body.value,
                        "normal",
                        loop.node_pointer,
                    )
                self._observe_d6_iteration(
                    "iteration_completed",
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=vector,
                    task_ordinal=task_ordinal,
                )
                last = end["result"] if self._has_durable_d5_checkpoint_provider() else body.value
                iterations += 1

            if termination == "derived":
                break
            condition_variables = dict(variables)
            condition_variables.update(
                {
                    "context": context.value,
                    "input": task_input,
                    loop.at_name: completed_index,
                }
            )
            if self._evaluate_d5_condition(
                loop,
                "condition_post",
                last,
                condition_variables,
                vector,
            ):
                termination = "condition"
                self._observe_d6_loop_termination(
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                    termination=termination,
                )
                break
            if iterations >= maximum:
                termination = "limit"
                self._observe_d6_loop_termination(
                    node_pointer=loop.node_pointer,
                    operation=operation,
                    loop_mode=loop.mode,
                    iteration_vector=iteration_vector,
                    task_ordinal=task_ordinal,
                    termination=termination,
                )
                break
        return {"iterations": iterations, "termination": termination, "last": last}

    @staticmethod
    def _switch_case_index(cases: list[dict[str, Any]], directive: str) -> int | None:
        matches = [
            case_index
            for case_index, case in enumerate(cases)
            if next(iter(case.values())).get("then") == directive
        ]
        if len(matches) != 1:
            return None
        has_default = any("when" not in next(iter(case.values())) for case in cases)
        if directive == "continue" and not has_default:
            return None
        return matches[0]

    def _execute_step(
        self,
        identity: str,
        task_name: str,
        operation: str,
        task_spec: dict[str, Any],
        input_data: Any,
        variables: dict[str, Any],
        *,
        node_id: str,
        iteration_vector: tuple[int, ...],
        scope_path: str,
        task_ordinal: int,
    ) -> Any:
        if operation == "call" and task_spec.get("call") == "codexbridge-agent":
            if (
                self._structured_loop_plan is not None
                and self.strict_variable_runtime is not None
                and self.strict_variable_runtime.has_durable_d5_checkpoint_provider
            ):
                return self._d5_checkpoint(
                    "agent_action",
                    identity,
                    task_name,
                    task_spec,
                    input_data,
                    variables,
                    node_id,
                    iteration_vector,
                )
            if self._d6_agent_action_handler is not None:
                return self._d6_agent_action_handler(
                    identity,
                    task_name,
                    task_spec,
                    input_data,
                    variables,
                    node_id,
                    iteration_vector,
                )
        if operation == "call" and task_spec.get("call") == "codexbridge-workflow":
            if self._d6_child_call_handler is None:
                raise OwsError("codexbridge-workflow requires a verified D6 runtime")
            return self._d6_child_call_handler(
                identity,
                task_name,
                task_spec,
                input_data,
                variables,
                node_id,
                iteration_vector,
            )
        if operation == "call" and task_spec.get("call") == "codexbridge-git":
            if self._d6_git_action_handler is None:
                raise OwsError("codexbridge-git requires a verified D6 runtime")
            evaluated = self._rewrite_d5_value(
                node_id,
                "operation",
                task_spec["with"],
                variables,
            )
            evaluated_arguments = _evaluate_set_value(
                evaluated,
                input_data,
                variables,
                strict_contract=(
                    None if self._structured_loop_plan is not None else self._strict_contract
                ),
            )
            if type(evaluated_arguments) is not dict:
                raise OwsError("codexbridge-git arguments must be an object")
            return self._d6_git_action_handler(
                identity,
                task_name,
                task_spec,
                evaluated_arguments,
                node_id,
                iteration_vector,
            )
        if operation == "call" and task_spec.get("call") == "codexbridge-command":
            if self._d6_git_action_handler is None:
                raise OwsError("codexbridge-command requires a verified D6 runtime")
            evaluated = self._rewrite_d5_value(
                node_id,
                "operation",
                task_spec["with"],
                variables,
            )
            evaluated_arguments = _evaluate_set_value(
                evaluated,
                input_data,
                variables,
                strict_contract=(
                    None if self._structured_loop_plan is not None else self._strict_contract
                ),
            )
            if type(evaluated_arguments) is not dict:
                raise OwsError("codexbridge-command arguments must be an object")
            return self._d6_git_action_handler(
                identity,
                task_name,
                task_spec,
                evaluated_arguments,
                node_id,
                iteration_vector,
            )
        if (
            self._d6_pure_action_handler is not None
            and self._structured_loop_plan is None
            and operation
            in {
                "do",
                "set",
                "for",
                "switch",
            }
        ):
            return self._d6_pure_action_handler(
                identity,
                task_name,
                operation,
                task_spec,
                input_data,
                variables,
                node_id,
                iteration_vector,
            )
        if operation == "call" and task_spec.get("call") == "codexbridge-variable":
            if self.strict_variable_runtime is None:
                raise OwsError("codexbridge-variable requires a verified strict runtime")
            if self._structured_loop_plan is not None:
                evaluated = self._rewrite_d5_value(
                    node_id,
                    "operation",
                    task_spec["with"],
                    variables,
                )
                evaluated_arguments = _evaluate_set_value(
                    evaluated,
                    input_data,
                    variables,
                    strict_contract=None,
                )
                return self.strict_variable_runtime.execute_scoped_mutation(
                    evaluated_arguments,
                    node_id=node_id,
                    phase="operation",
                    iteration_vector=iteration_vector,
                )
            evaluated_arguments = _evaluate_set_value(
                task_spec["with"],
                input_data,
                variables,
                strict_contract=self._strict_contract,
            )
            return self.strict_variable_runtime.execute_mutation(
                evaluated_arguments,
                node_id=node_id,
                iteration_vector=iteration_vector,
            )
        if (
            operation == "call"
            and task_spec.get("call") == "codexbridge-agent"
            and self._structured_loop_plan is not None
            and self.strict_variable_runtime is not None
            and self.strict_variable_runtime.has_durable_d5_checkpoint_provider
        ):
            return self._d5_checkpoint(
                "agent_action",
                identity,
                task_name,
                task_spec,
                input_data,
                variables,
                node_id,
                iteration_vector,
            )
        if (
            self._structured_loop_plan is not None
            and self.strict_variable_runtime is not None
            and self.strict_variable_runtime.has_durable_d5_checkpoint_provider
        ):
            return self._d5_checkpoint(
                "task_action",
                identity,
                task_name,
                operation,
                task_spec,
                input_data,
                variables,
                node_id,
                iteration_vector,
                scope_path,
                task_ordinal,
            )
        if (
            self.strict_variable_runtime is not None
            and self.strict_variable_runtime.has_durable_task_provider
        ):
            return self.strict_variable_runtime.run_durable_task(
                identity,
                task_name,
                operation,
                task_spec,
                input_data,
                variables,
                node_id,
                iteration_vector,
            )
        if self.step_runner is not None:
            return self.step_runner(
                identity,
                task_name,
                operation,
                task_spec,
                input_data,
                variables,
            )
        if self._structured_loop_plan is not None and operation in {"set", "switch"}:
            task_spec = dict(task_spec)
            expression_key = "set" if operation == "set" else "switch"
            task_spec[expression_key] = self._rewrite_d5_value(
                node_id,
                "operation",
                task_spec[expression_key],
                variables,
            )
            return compute_task_action(
                operation,
                task_spec,
                input_data,
                variables,
                strict_contract=None,
            )
        return compute_task_action(
            operation,
            task_spec,
            input_data,
            variables,
            strict_contract=self._strict_contract,
        )

    @property
    def _strict_contract(self) -> CompiledContract | None:
        if self.strict_variable_runtime is not None:
            return self.strict_variable_runtime.compiled_contract
        return self._strict_contract_override

    def _strict_phase_variables(
        self,
        variables: dict[str, Any],
        expressions: Any,
        node_id: str,
        phase: str,
        iteration_vector: tuple[int, ...],
    ) -> dict[str, Any]:
        contract = self._strict_contract
        adapter = self.strict_variable_runtime
        if contract is None:
            return variables
        uses_cbvars = (
            _contains_d5_cbvars_expression(expressions)
            if self._structured_loop_plan is not None
            else _uses_strict_cbvars(expressions, contract)
        )
        if not uses_cbvars:
            return variables
        if adapter is None:
            raise OwsError("D5 variable projection requires a verified strict runtime")
        result = dict(variables)
        if self._structured_loop_plan is not None:
            result["cbvars"] = adapter.scoped_projection_for_phase(
                phase,
                node_id,
                iteration_vector,
            )
        else:
            result["cbvars"] = adapter.projection_for_phase(phase, node_id, iteration_vector)
        return result

    @staticmethod
    def _operation_jq_values(operation: str, task_spec: dict[str, Any]) -> Any:
        if operation == "call":
            if task_spec.get("call") == "codexbridge-agent":
                return collect_agent_operation_expressions(task_spec.get("with"))
            return task_spec.get("with")
        if operation == "set":
            return task_spec.get("set")
        if operation == "for":
            return task_spec.get("for", {}).get("in")
        if operation == "switch":
            return [
                case_spec.get("when")
                for case in task_spec.get("switch", [])
                for case_spec in case.values()
                if isinstance(case_spec, dict) and "when" in case_spec
            ]
        return None


def _execute_structured_loop_plan_for_tests(
    definition: dict[str, Any],
    input_data: Any,
    *,
    strict_contract: CompiledContract,
    max_tasks: int = 10_000,
) -> Any:
    """Run the isolated D5 test plan without wiring it into a Workflow entrypoint."""
    from .structured_loop_executor import execute_structured_loop_plan_for_tests

    return execute_structured_loop_plan_for_tests(
        definition,
        input_data,
        strict_contract=strict_contract,
        max_tasks=max_tasks,
    )
