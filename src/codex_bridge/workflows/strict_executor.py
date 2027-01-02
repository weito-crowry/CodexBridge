"""Isolated DBOS executor for already-reserved strict-v2 workflow runs.

The service and worker entry points deliberately do not call this executor yet.
I7-C2 owns that lifecycle connection.
"""

from __future__ import annotations

import copy
import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any, cast

from dbos import DBOS

from .agent_contracts import (
    AgentContractError,
    AgentError,
    AgentRequest,
    AgentResult,
    ProviderProtocol,
    ProviderRegistry,
    TargetContext,
    evaluate_agent_request,
    validate_agent_wire,
)
from .agent_executor import AgentInvocationExecutor
from .agent_ledger import (
    AgentInvocationLedger,
    AgentLedgerConflictError,
    AgentLedgerIntegrityError,
)
from .agent_runtime import (
    build_codex_agent_runtime,
    open_agent_ledger_for_manifest,
    validate_pinned_agent_definition,
)
from .contracts import (
    CompiledContract,
    ContractOutputInvalid,
    ContractResourceLimit,
    canonical_json,
    parse_strict_json,
    sha256_json,
    validate_output,
)
from .debug_runtime import open_debug_boundary_if_enabled
from .derived_execution import (
    DerivedExecutionError,
    _identity_key,
    _root_task_index,
    project_derived_definition,
    project_derived_execution_overlay,
    requires_dynamic_derived_projection,
    validate_derived_execution,
)
from .execution_checkpoints import (
    EvidenceReference,
    ExecutionCheckpointRecord,
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    VersionedControlPayload,
)
from .interpreter import (
    Interpreter,
    OwsError,
    _escape_node_pointer_segment,
    _task_action,
    _validate_workflow_for_d6,
    compute_codex_job_request,
    compute_task_action,
    evaluate_jq,
    evaluate_jq_single_result,
    validate_workflow,
)
from .strict_manifest import (
    _DERIVED_EXECUTION_FILENAME,
    _MAX_DERIVED_EXECUTION_BYTES,
    StrictWorkflowSnapshotVerifier,
    _read_regular_snapshot_file,
)
from .strict_v2_observation import (
    open_strict_v2_node_observation_attempt,
    strict_v2_execution_identity,
)
from .strict_variable_runtime import (
    PreparedStrictVariableMutation,
    StrictVariableRuntimeError,
    StrictWorkflowVariableRuntimeAdapter,
)
from .task_tree import (
    StrictTaskTreeKind,
    TaskTreeClassificationError,
    classify_task_tree,
    definition_has_d6_runtime_call,
)
from .workflow_diagnostics import workflow_diagnostic_sink

_STEP_DOMAIN = "codexbridge.workflow.strict.dbos-checkpoint.v1"


class StrictWorkflowExecutionError(RuntimeError):
    """Small internal error contract for I7-C2 status and reason projection."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__("Strict workflow execution did not complete.")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<{self.reason_code}>)"


def _safe_execution_error(error: BaseException) -> StrictWorkflowExecutionError:
    if isinstance(error, StrictWorkflowExecutionError):
        return error
    if isinstance(error, StrictVariableRuntimeError):
        if error.reason_code == "strict_variable_resource_limit":
            return StrictWorkflowExecutionError("resource_limit_exceeded")
        if error.reason_code == "strict_variable_invalid":
            return StrictWorkflowExecutionError("strict_operation_invalid")
        return StrictWorkflowExecutionError("strict_execution_uncertain")
    if isinstance(error, ContractResourceLimit):
        return StrictWorkflowExecutionError("resource_limit_exceeded")
    if isinstance(error, ContractOutputInvalid):
        return StrictWorkflowExecutionError("output_contract_violation")
    if isinstance(error, OwsError):
        return StrictWorkflowExecutionError("strict_execution_invalid")
    return StrictWorkflowExecutionError("strict_execution_uncertain")


def _step_name(kind: str, identity: str) -> str:
    material = f"{_STEP_DOMAIN}\0{kind}\0{identity}"
    return f"ows7c1_{hashlib.sha256(material.encode('utf-8')).hexdigest()}"


def _verified_adapter(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: Mapping[str, Any] | None = None,
) -> StrictWorkflowVariableRuntimeAdapter:
    try:
        if (
            type(state_root) is not str
            or type(run_id) is not str
            or type(allowed_roots) is not list
            or not allowed_roots
            or any(type(root) is not str for root in allowed_roots)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
            Path(state_root),
            run_id,
            allowed_roots=tuple(allowed_roots),
        )
        if expected_identity is not None and dict(expected_identity) != adapter.checkpoint_identity:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        if adapter.pinned_definition is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return adapter
    except StrictWorkflowExecutionError:
        raise
    except Exception as error:
        raise _safe_execution_error(error) from None


def _phase_id(phase: str, node_id: str, iteration_vector: list[int]) -> str:
    return f"{node_id}#{phase}:{canonical_json(iteration_vector)}"


def _validate_envelope(
    value: Any,
    *,
    expected_fields: set[str],
    expected_kind: str,
    expected_identity: Mapping[str, Any],
    expected_version: int = 1,
) -> dict[str, Any]:
    try:
        if type(value) is not dict or set(value) != expected_fields:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        if (
            type(value.get("checkpoint_version")) is not int
            or value["checkpoint_version"] != expected_version
            or value.get("kind") != expected_kind
            or value.get("binding_identity") != dict(expected_identity)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        detached = parse_strict_json(canonical_json(value))
        if type(detached) is not dict:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return detached
    except StrictWorkflowExecutionError:
        raise
    except Exception:
        raise StrictWorkflowExecutionError("strict_execution_uncertain") from None


def _projection_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    phase: str,
    node_id: str,
    iteration_vector: list[int],
    phase_id: str,
) -> dict[str, Any]:
    try:
        adapter = _verified_adapter(state_root, run_id, allowed_roots, expected_identity)
        if (
            type(phase) is not str
            or type(node_id) is not str
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
            or phase_id != _phase_id(phase, node_id, iteration_vector)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        projected = adapter.projection_for_phase(phase, node_id, iteration_vector)
        if type(projected) is not dict or type(projected.get("workflow")) is not dict:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return {
            "checkpoint_version": 1,
            "kind": "phase_projection",
            "binding_identity": expected_identity,
            "phase_id": phase_id,
            "phase": phase,
            "node_id": node_id,
            "iteration_vector": iteration_vector,
            "projection": projected["workflow"],
        }
    except Exception as error:
        raise _safe_execution_error(error) from None


@cache
def _projection_step(phase_id: str) -> Any:
    return DBOS.step(name=_step_name("phase-projection", phase_id))(_projection_checkpoint_body)


def _prepare_mutation_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    arguments: dict[str, Any],
    node_id: str,
    iteration_vector: list[int],
    evaluated_arguments_sha256: str,
) -> dict[str, Any]:
    try:
        adapter = _verified_adapter(state_root, run_id, allowed_roots, expected_identity)
        if (
            type(arguments) is not dict
            or hashlib.sha256(canonical_json(arguments).encode("utf-8")).hexdigest()
            != evaluated_arguments_sha256
            or type(node_id) is not str
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        prepared = adapter.prepare_mutation(
            arguments,
            node_id=node_id,
            iteration_vector=iteration_vector,
        )
        return {
            "checkpoint_version": 1,
            "kind": "prepared_variable_mutation",
            "binding_identity": expected_identity,
            "node_id": node_id,
            "iteration_vector": iteration_vector,
            "evaluated_arguments_sha256": evaluated_arguments_sha256,
            "prepared": adapter.serialize_prepared_mutation(prepared),
        }
    except Exception as error:
        raise _safe_execution_error(error) from None


@cache
def _prepare_mutation_step(step_identity: str) -> Any:
    return DBOS.step(name=_step_name("variable-prepare", step_identity))(
        _prepare_mutation_checkpoint_body
    )


def _apply_mutation_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    prepared_payload: dict[str, Any],
    node_id: str,
    iteration_vector: list[int],
    execution_key: str,
) -> dict[str, Any]:
    try:
        adapter = _verified_adapter(state_root, run_id, allowed_roots, expected_identity)
        prepared = adapter.restore_prepared_mutation(
            prepared_payload,
            node_id=node_id,
            iteration_vector=iteration_vector,
        )
        if prepared_payload.get("execution_key") != execution_key:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        result = adapter.apply_prepared(prepared)
        return {
            "checkpoint_version": 1,
            "kind": "applied_variable_mutation",
            "binding_identity": expected_identity,
            "node_id": node_id,
            "iteration_vector": iteration_vector,
            "execution_key": execution_key,
            "result": result,
        }
    except Exception as error:
        raise _safe_execution_error(error) from None


@cache
def _apply_mutation_step(execution_key: str) -> Any:
    return DBOS.step(name=_step_name("variable-apply", execution_key))(
        _apply_mutation_checkpoint_body
    )


def _d5_plan_sha256(adapter: StrictWorkflowVariableRuntimeAdapter) -> str:
    plan = adapter._scope_plan
    if plan is None:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")

    def detached(value: Any) -> Any:
        if type(value) is tuple:
            return [detached(item) for item in value]
        if type(value) is list:
            return [detached(item) for item in value]
        if type(value) is dict:
            return {key: detached(item) for key, item in value.items()}
        return value

    return sha256_json(detached(asdict(plan)))


def _verified_d5_adapter(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: Mapping[str, Any],
    expected_plan_sha256: str,
) -> StrictWorkflowVariableRuntimeAdapter:
    try:
        if (
            type(state_root) is not str
            or type(run_id) is not str
            or type(allowed_roots) is not list
            or not allowed_roots
            or any(type(root) is not str for root in allowed_roots)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
            Path(state_root),
            run_id,
            allowed_roots=tuple(allowed_roots),
        )
        if (
            adapter._scope_plan is None
            or not adapter._scope_plan.is_d5_revision
            or dict(expected_identity) != adapter.checkpoint_identity
            or _d5_plan_sha256(adapter) != expected_plan_sha256
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return adapter
    except StrictWorkflowExecutionError:
        raise
    except Exception as error:
        raise _safe_execution_error(error) from None


def _d5_loop_for_adapter(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    node_id: str,
) -> Any:
    plan = adapter._scope_plan
    loops = [loop for loop in plan.loops if loop.node_pointer == node_id] if plan else []
    if len(loops) != 1:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return loops[0]


def _validate_d5_iteration(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    node_id: str,
    vector: Any,
) -> tuple[int, ...]:
    plan = adapter._scope_plan
    loops = [loop for loop in plan.loops if loop.node_pointer == node_id] if plan else []
    if (
        len(loops) != 1
        or type(vector) is not list
        or any(type(index) is not int or index < 0 for index in vector)
        or len(vector) != len(loops[0].enclosing_loop_pointers) + 1
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return tuple(vector)


def _validate_d5_agent_iteration(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    node_id: str,
    vector: Any,
) -> tuple[int, ...]:
    plan = adapter._scope_plan
    task_scopes = (
        [item for item in plan.task_scopes if item.node_pointer == node_id] if plan else []
    )
    agents = [item for item in plan.agent_calls if item.node_pointer == node_id] if plan else []
    if (
        len(task_scopes) != 1
        or len(agents) != 1
        or not agents[0].eligible_for_future
        or type(vector) is not list
        or any(type(index) is not int or index < 0 for index in vector)
        or len(vector) != len(task_scopes[0].enclosing_loop_pointers)
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return tuple(vector)


def _validate_d5_loop_vector(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    node_id: str,
    vector: Any,
) -> tuple[int, ...]:
    loop = _d5_loop_for_adapter(adapter, node_id)
    if (
        type(vector) is not list
        or any(type(index) is not int or index < 0 for index in vector)
        or len(vector) != len(loop.enclosing_loop_pointers)
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return tuple(vector)


def _d5_payload_node_and_vector(payload: dict[str, Any]) -> tuple[str, list[int]]:
    node_id = payload.get("node_id")
    vector = payload.get("iteration_vector")
    if (
        type(node_id) is not str
        or type(vector) is not list
        or any(type(index) is not int or index < 0 for index in vector)
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return node_id, cast(list[int], vector)


def _d5_payload_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if type(value) is not str:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return value


def _frame_checkpoint_payload(frame: Any) -> dict[str, Any]:
    return {
        "frame_id": frame.frame_id,
        "parent_frame_id": frame.parent_frame_id,
        "scope_path": frame.scope_path,
        "iteration_vector": list(frame.iteration_vector),
        "status": frame.status,
        "created_at": frame.created_at,
        "closed_at": frame.closed_at,
    }


def _d5_runtime_expression(value: str) -> str:
    """Ensure a pinned D5 jq filter uses the workflow runtime wire form."""
    return value if value.startswith("${") else "${" + value + "}"


def _d5_checkpoint_datetime(value: Any) -> datetime:
    if type(value) is not str:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise StrictWorkflowExecutionError("strict_execution_uncertain") from None
    if (
        parsed.tzinfo is None
        or parsed.utcoffset() != UTC.utcoffset(parsed)
        or parsed.isoformat(timespec="microseconds") != value
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return parsed


def _d5_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    expected_plan_sha256: str,
    action: str,
    action_identity: str,
    payload: dict[str, Any],
    payload_sha256: str,
    *,
    adapter_override: StrictWorkflowVariableRuntimeAdapter | None = None,
) -> dict[str, Any]:
    try:
        if adapter_override is None:
            adapter = _verified_d5_adapter(
                state_root,
                run_id,
                allowed_roots,
                expected_identity,
                expected_plan_sha256,
            )
        else:
            adapter = adapter_override
            if (
                adapter._scope_plan is None
                or not adapter._scope_plan.is_d5_revision
                or canonical_json(dict(expected_identity))
                != canonical_json(adapter.checkpoint_identity)
                or _d5_plan_sha256(adapter) != expected_plan_sha256
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
        if (
            type(action) is not str
            or type(action_identity) is not str
            or type(payload) is not dict
            or sha256_json(payload) != payload_sha256
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        plan = adapter._scope_plan
        if plan is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        node_id, vector = _d5_payload_node_and_vector(payload)

        if action == "scoped_projection":
            phase = _d5_payload_string(payload, "phase")
            result: Any = adapter.scoped_projection_for_phase(
                phase,
                node_id,
                vector,
            )
        elif action == "frame_timestamp":
            frame_kind = _d5_payload_string(payload, "frame_kind")
            phase = _d5_payload_string(payload, "phase")
            frame_action = _d5_payload_string(payload, "frame_action")
            expected_phase = {
                "frame_enter": "body" if frame_kind == "iteration" else "entry",
                "frame_close": "body" if frame_kind == "iteration" else "output",
            }.get(frame_action)
            if frame_kind not in {"loop", "iteration", "nested_do"} or phase != expected_phase:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            phase_plan, frame_vector = adapter._scope_phase(node_id, phase, vector)
            del phase_plan
            frames = [
                frame
                for frame in plan.scope_frames
                if frame.owner_node_pointer == node_id and frame.frame_kind == frame_kind
            ]
            if len(frames) != 1 or len(frame_vector) != len(frames[0].enclosing_loop_pointers):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            result = datetime.now(UTC).isoformat(timespec="microseconds")
        elif action == "frame_enter":
            timestamp = _d5_checkpoint_datetime(payload.get("timestamp"))
            frame_kind = _d5_payload_string(payload, "frame_kind")
            phase = _d5_payload_string(payload, "phase")
            info = adapter.enter_scope_frame(
                node_id,
                frame_kind,
                phase,
                vector,
                timestamp,
            )
            result = _frame_checkpoint_payload(info)
        elif action == "frame_close":
            timestamp = _d5_checkpoint_datetime(payload.get("timestamp"))
            frame_kind = _d5_payload_string(payload, "frame_kind")
            phase = _d5_payload_string(payload, "phase")
            expected_phase = "body" if frame_kind == "iteration" else "output"
            if phase != expected_phase:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            info = adapter.close_scope_frame(
                node_id,
                frame_kind,
                phase,
                vector,
                timestamp,
            )
            result = _frame_checkpoint_payload(info)
        elif action == "loop_entry":
            loop = _d5_loop_for_adapter(adapter, node_id)
            _validate_d5_loop_vector(adapter, node_id, vector)
            loop_input = payload.get("input")
            variables = payload.get("variables")
            if type(variables) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            if loop.mode == "for":
                expression = loop.rewritten_collection_expression
                if type(expression) is not str:
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                value = evaluate_jq(
                    _d5_runtime_expression(expression),
                    loop_input,
                    variables,
                    strict_error_boundary=True,
                )
                if type(value) is not list:
                    raise OwsError("for.in must produce an array")
                result = {"collection": value, "maximum": None}
            else:
                maximum_value = loop.rewritten_max_iterations
                if type(maximum_value) is int:
                    maximum = maximum_value
                elif type(maximum_value) is str:
                    maximum = evaluate_jq_single_result(
                        _d5_runtime_expression(maximum_value),
                        loop_input,
                        variables,
                        strict_error_boundary=True,
                    )
                else:
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                if type(maximum) is not int or maximum <= 0:
                    raise OwsError("structured loop max_iterations must be a positive integer")
                result = {"collection": None, "maximum": maximum}
        elif action == "condition":
            loop = _d5_loop_for_adapter(adapter, node_id)
            phase = _d5_payload_string(payload, "phase")
            expected_phase = "condition_pre" if loop.mode == "while" else "condition_post"
            vector_value = _validate_d5_iteration(adapter, node_id, vector)
            if phase != expected_phase or type(payload.get("variables")) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            condition = loop.rewritten_condition
            if type(condition) is not str:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            result_value = evaluate_jq_single_result(
                _d5_runtime_expression(condition),
                payload.get("input"),
                payload["variables"],
                strict_error_boundary=True,
            )
            if type(result_value) is not bool:
                raise OwsError("structured loop condition must produce exactly one boolean")
            result = {"condition": result_value, "iteration_vector": list(vector_value)}
        elif action == "iteration_start":
            vector_value = _validate_d5_iteration(adapter, node_id, vector)
            result = {"iteration_vector": list(vector_value), "started": True}
        elif action in {"iteration_end", "loop_exit"}:
            loop = _d5_loop_for_adapter(adapter, node_id)
            operation = payload.get("control")
            target = payload.get("target_loop_pointer")
            allowed_targets = {loop.node_pointer, *loop.enclosing_loop_pointers}
            if (
                operation not in {"normal", "break", "continue"}
                or target not in allowed_targets
                or (operation == "normal" and target != loop.node_pointer)
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            if action == "iteration_end":
                _validate_d5_iteration(adapter, node_id, vector)
            else:
                _validate_d5_loop_vector(adapter, node_id, vector)
            result = {
                "result": payload.get("result"),
                "control": operation,
                "target_loop_pointer": target,
            }
        elif action == "task_action":
            definition = adapter.pinned_definition
            if definition is None or type(payload.get("variables")) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            task_name = payload.get("task_name")
            operation = payload.get("operation")
            task_spec = payload.get("task_spec")
            if (
                type(task_name) is not str
                or type(operation) is not str
                or type(task_spec) is not dict
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            derived_digest = payload.get("derived_execution_sha256")
            if derived_digest is None:
                pinned = _pinned_task_map(definition).get(node_id)
                task_matches = (
                    pinned is not None
                    and pinned[0] == task_name
                    and pinned[1] == operation
                    and canonical_json(pinned[2]) == canonical_json(task_spec)
                )
            else:
                manifest = adapter._verified_manifest
                scope = payload.get("scope")
                ordinal = payload.get("ordinal")
                if (
                    adapter_override is not None
                    or manifest is None
                    or manifest.derived_execution_sha256 != derived_digest
                    or type(scope) is not str
                    or type(ordinal) is not int
                    or ordinal < 1
                ):
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                execution = _load_verified_derived_execution(
                    state_root=state_root,
                    run_id=run_id,
                    allowed_roots=allowed_roots,
                    manifest=manifest,
                    definition=definition,
                )
                projection = _project_verified_derived_execution(
                    state_root=state_root,
                    allowed_roots=allowed_roots,
                    execution=execution,
                    definition=definition,
                )
                source_records = projection[7]
                derived_overlay, _derived_end = project_derived_execution_overlay(
                    execution,
                    _pinned_task_map(definition),
                    source_records,
                )
                projected_task = derived_overlay.get((node_id, scope, tuple(vector), ordinal))
                task_matches = (
                    type(projected_task) is dict
                    and canonical_json(projected_task) == canonical_json(task_spec)
                    and _task_action(task_name, projected_task)[0] == operation
                )
            if not task_matches:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            if operation == "call":
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
            interpreter = Interpreter(
                definition,
                max_tasks=adapter.max_tasks,
                max_live_codex_jobs=adapter.max_live_codex_jobs,
                strict_variable_runtime=adapter,
                _strict_contract_override=adapter.compiled_contract,
                _structured_loop_plan=plan,
                _allow_d6_calls=adapter_override is not None,
            )
            rewritten = interpreter._rewrite_d5_value(
                node_id,
                "operation",
                task_spec,
                payload["variables"],
            )
            result = compute_task_action(
                operation,
                rewritten,
                payload.get("input"),
                payload["variables"],
                strict_contract=None,
            )
        elif action == "mutation_prepare":
            arguments = payload.get("arguments")
            phase = _d5_payload_string(payload, "phase")
            arguments_sha256 = payload.get("evaluated_arguments_sha256")
            if (
                type(arguments) is not dict
                or type(arguments_sha256) is not str
                or sha256_json(arguments) != arguments_sha256
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            pinned = _pinned_task_map(adapter.pinned_definition or {}).get(node_id)
            if (
                pinned is None
                or pinned[1] != "call"
                or pinned[2].get("call") != "codexbridge-variable"
            ):
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
            prepared = adapter.prepare_scoped_mutation(
                arguments,
                node_id=node_id,
                phase=phase,
                iteration_vector=vector,
            )
            serialized = (
                adapter.serialize_prepared_mutation(prepared)
                if prepared.owner_scope == "workflow"
                else adapter.serialize_scoped_prepared_mutation(prepared)
            )
            result = {
                "owner_scope": prepared.owner_scope,
                "execution_key": serialized["execution_key"],
                "prepared": serialized,
                "evaluated_arguments_sha256": arguments_sha256,
            }
        elif action == "mutation_apply":
            prepared_payload = payload.get("prepared")
            phase = _d5_payload_string(payload, "phase")
            owner_scope = payload.get("owner_scope")
            execution_key = payload.get("execution_key")
            arguments_sha256 = payload.get("evaluated_arguments_sha256")
            format_version = (
                prepared_payload.get("format_version") if type(prepared_payload) is dict else None
            )
            if (
                type(prepared_payload) is not dict
                or type(owner_scope) is not str
                or type(execution_key) is not str
                or prepared_payload.get("execution_key") != execution_key
                or type(format_version) is not int
                or format_version not in {1, 2}
                or type(arguments_sha256) is not str
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            prepared = (
                adapter.restore_prepared_mutation(
                    prepared_payload,
                    node_id=node_id,
                    iteration_vector=vector,
                    evaluated_arguments_sha256=arguments_sha256,
                )
                if owner_scope == "workflow" and format_version == 1
                else adapter.restore_scoped_prepared_mutation(
                    prepared_payload,
                    node_id=node_id,
                    phase=phase,
                    iteration_vector=vector,
                    evaluated_arguments_sha256=arguments_sha256,
                )
            )
            result = (
                adapter.apply_prepared(prepared)
                if owner_scope == "workflow"
                else adapter.apply_scoped_prepared(prepared)
            )
            result = {
                "owner_scope": owner_scope,
                "execution_key": execution_key,
                "result": result,
                "evaluated_arguments_sha256": arguments_sha256,
            }
        else:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")

        result = parse_strict_json(canonical_json(result))
        return {
            "checkpoint_version": 1,
            "kind": f"d5_{action}",
            "binding_identity": expected_identity,
            "plan_sha256": expected_plan_sha256,
            "action_identity": action_identity,
            "payload_sha256": payload_sha256,
            "result": result,
        }
    except StrictWorkflowExecutionError:
        raise
    except Exception as error:
        raise _safe_execution_error(error) from None


def _execute_d5_checkpoint_for_verified_adapter(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    expected_identity: Mapping[str, Any],
    expected_plan_sha256: str,
    action: str,
    action_identity: str,
    payload: dict[str, Any],
    payload_sha256: str,
) -> dict[str, Any]:
    """Reuse D5 checkpoint semantics for a separately verified D6 scope adapter."""
    return _d5_checkpoint_body(
        "",
        "",
        [],
        dict(expected_identity),
        expected_plan_sha256,
        action,
        action_identity,
        payload,
        payload_sha256,
        adapter_override=adapter,
    )


@cache
def _d5_checkpoint_step(action: str, action_identity: str) -> Any:
    return DBOS.step(name=_step_name(f"d5-{action}", action_identity))(_d5_checkpoint_body)


def _d5_checkpoint_identity(action: str, payload: dict[str, Any]) -> str:
    identity: dict[str, Any] = {"action": action}
    for key in (
        "node_id",
        "phase",
        "frame_kind",
        "frame_action",
        "iteration_vector",
        "task_identity",
    ):
        if key in payload:
            identity[key] = payload[key]
    return canonical_json(identity)


def _run_d5_checkpoint_step(
    state_root: str,
    run_id: str,
    roots: list[str],
    identity: dict[str, Any],
    plan_sha256: str,
    action: str,
    payload: dict[str, Any],
    *,
    checkpoint_runner: Callable[[str, str, dict[str, Any], str], Any] | None = None,
) -> Any:
    try:
        detached = parse_strict_json(canonical_json(payload))
        if action in {"frame_enter", "frame_close"}:
            timestamp = _run_d5_checkpoint_step(
                state_root,
                run_id,
                roots,
                identity,
                plan_sha256,
                "frame_timestamp",
                {
                    "node_id": detached.get("node_id"),
                    "frame_kind": detached.get("frame_kind"),
                    "frame_action": action,
                    "phase": detached.get("phase"),
                    "iteration_vector": detached.get("iteration_vector"),
                },
                checkpoint_runner=checkpoint_runner,
            )
            if type(timestamp) is not str:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            detached["timestamp"] = timestamp
        payload_sha256 = sha256_json(detached)
        action_identity = _d5_checkpoint_identity(action, detached)
        checkpoint = (
            _d5_checkpoint_step(action, action_identity)(
                state_root,
                run_id,
                roots,
                identity,
                plan_sha256,
                action,
                action_identity,
                detached,
                payload_sha256,
            )
            if checkpoint_runner is None
            else checkpoint_runner(action, action_identity, detached, payload_sha256)
        )
        checkpoint = _validate_envelope(
            checkpoint,
            expected_fields={
                "checkpoint_version",
                "kind",
                "binding_identity",
                "plan_sha256",
                "action_identity",
                "payload_sha256",
                "result",
            },
            expected_kind=f"d5_{action}",
            expected_identity=identity,
        )
        if (
            checkpoint["plan_sha256"] != plan_sha256
            or checkpoint["action_identity"] != action_identity
            or checkpoint["payload_sha256"] != payload_sha256
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return checkpoint["result"]
    except StrictWorkflowExecutionError:
        raise
    except Exception as error:
        raise _safe_execution_error(error) from None


def _execute_d5_scoped_mutation(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    *,
    state_root: str,
    run_id: str,
    roots: list[str],
    identity: dict[str, Any],
    plan_sha256: str,
    arguments: Mapping[str, Any],
    node_id: str,
    phase: str,
    iteration_vector: tuple[int, ...],
    checkpoint_runner: Callable[[str, dict[str, Any]], Any] | None = None,
    on_verified_mutation: Callable[[str, PreparedStrictVariableMutation, dict[str, Any]], None]
    | None = None,
) -> dict[str, Any]:
    detached_arguments = parse_strict_json(canonical_json(dict(arguments)))
    arguments_sha256 = sha256_json(detached_arguments)
    prepare_payload = {
        "arguments": detached_arguments,
        "node_id": node_id,
        "phase": phase,
        "iteration_vector": list(iteration_vector),
        "evaluated_arguments_sha256": arguments_sha256,
    }
    prepared_result = _run_d5_checkpoint_step(
        state_root,
        run_id,
        roots,
        identity,
        plan_sha256,
        "mutation_prepare",
        prepare_payload,
        checkpoint_runner=(
            None
            if checkpoint_runner is None
            else lambda action, _identity, value, _digest: checkpoint_runner(action, value)
        ),
    )
    if (
        type(prepared_result) is not dict
        or set(prepared_result)
        != {
            "owner_scope",
            "execution_key",
            "prepared",
            "evaluated_arguments_sha256",
        }
        or type(prepared_result["prepared"]) is not dict
        or prepared_result["evaluated_arguments_sha256"] != arguments_sha256
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    owner_scope = prepared_result["owner_scope"]
    prepared = (
        adapter.restore_prepared_mutation(
            prepared_result["prepared"],
            node_id=node_id,
            iteration_vector=iteration_vector,
            evaluated_arguments_sha256=arguments_sha256,
        )
        if owner_scope == "workflow"
        else adapter.restore_scoped_prepared_mutation(
            prepared_result["prepared"],
            node_id=node_id,
            phase=phase,
            iteration_vector=iteration_vector,
            evaluated_arguments_sha256=arguments_sha256,
        )
    )
    serialized = prepared_result["prepared"]
    if (
        prepared.owner_scope != owner_scope
        or serialized.get("execution_key") != prepared_result["execution_key"]
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    apply_payload = {
        "prepared": serialized,
        "owner_scope": owner_scope,
        "execution_key": prepared_result["execution_key"],
        "node_id": node_id,
        "phase": phase,
        "iteration_vector": list(iteration_vector),
        "evaluated_arguments_sha256": arguments_sha256,
    }
    applied_result = _run_d5_checkpoint_step(
        state_root,
        run_id,
        roots,
        identity,
        plan_sha256,
        "mutation_apply",
        apply_payload,
        checkpoint_runner=(
            None
            if checkpoint_runner is None
            else lambda action, _identity, value, _digest: checkpoint_runner(action, value)
        ),
    )
    if (
        type(applied_result) is not dict
        or set(applied_result)
        != {"owner_scope", "execution_key", "result", "evaluated_arguments_sha256"}
        or applied_result["owner_scope"] != owner_scope
        or applied_result["execution_key"] != prepared_result["execution_key"]
        or applied_result["evaluated_arguments_sha256"] != arguments_sha256
        or type(applied_result["result"]) is not dict
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    historical = (
        adapter.verify_historical_prepared_readonly(prepared)
        if owner_scope == "workflow"
        else adapter.verify_scoped_historical_prepared_readonly(prepared)
    )
    if canonical_json(historical) != canonical_json(applied_result["result"]):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    if on_verified_mutation is not None:
        on_verified_mutation(prepared_result["execution_key"], prepared, historical)
    return historical


def _pinned_task_map(definition: dict[str, Any]) -> dict[str, tuple[str, str, dict[str, Any]]]:
    tasks_by_node: dict[str, tuple[str, str, dict[str, Any]]] = {}

    def walk(tasks: list[dict[str, Any]], scope_pointer: str) -> None:
        for index, task in enumerate(tasks):
            if type(task) is not dict or len(task) != 1:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            task_name, task_spec = next(iter(task.items()))
            if type(task_name) is not str or type(task_spec) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            operation, _action = _task_action(task_name, task_spec)
            node_id = f"{scope_pointer}/{index}/{_escape_node_pointer_segment(task_name)}"
            tasks_by_node[node_id] = (task_name, operation, task_spec)
            if operation == "do":
                walk(task_spec["do"], f"{node_id}/do")
            elif operation == "for":
                walk(task_spec["do"], f"{node_id}/do")

    walk(definition["do"], "/do")
    return tasks_by_node


def _compute_task_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    node_id: str,
    iteration_vector: list[int],
    input_data: Any,
    variables: dict[str, Any],
    effective_task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        adapter = _verified_adapter(state_root, run_id, allowed_roots, expected_identity)
        definition = adapter.pinned_definition
        if definition is None or type(variables) is not dict:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        pinned = _pinned_task_map(definition).get(node_id)
        if pinned is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        task_name, operation, task_spec = pinned
        if effective_task is not None:
            if (
                type(effective_task) is not dict
                or set(effective_task) != {"task_name", "operation", "task_spec"}
                or effective_task.get("task_name") != task_name
                or type(effective_task.get("operation")) is not str
                or effective_task.get("operation") == "call"
                or type(effective_task.get("task_spec")) is not dict
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            operation = effective_task["operation"]
            task_spec = effective_task["task_spec"]
        if operation == "call":
            raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
        result = compute_task_action(
            operation,
            task_spec,
            input_data,
            variables,
            strict_contract=adapter.compiled_contract,
        )
        return {
            "checkpoint_version": 2,
            "kind": "pure_task_action",
            "binding_identity": expected_identity,
            "input_sha256": sha256_json(input_data),
            "variables_sha256": sha256_json(variables),
            "node_id": node_id,
            "iteration_vector": iteration_vector,
            "task_name": task_name,
            "operation": operation,
            "result": result,
        }
    except Exception as error:
        raise _safe_execution_error(error) from None


@cache
def _task_action_step(step_identity: str) -> Any:
    return DBOS.step(name=_step_name("pure-task", step_identity))(_compute_task_checkpoint_body)


def _prepare_agent_request_payload(
    wire: object,
    registry: ProviderRegistry,
    provider: ProviderProtocol,
    context: TargetContext,
    input_data: Any,
    variables: dict[str, Any],
    strict_contract: CompiledContract,
    *,
    rewrite_wire: Callable[[object], dict[str, Any]] | None = None,
    diagnostic_sink: Callable[[Mapping[str, Any]], None] | None = None,
) -> tuple[str | None, str | None]:
    try:
        if rewrite_wire is not None:
            validate_agent_wire(wire, registry)
            wire = rewrite_wire(wire)
        call_definition = validate_agent_wire(wire, registry)
        evaluation_contract = None if rewrite_wire is not None else strict_contract
        request = evaluate_agent_request(
            call_definition,
            lambda expression: evaluate_jq_single_result(
                expression,
                input_data,
                variables,
                strict_contract=evaluation_contract,
            ),
        )
        prepared = provider.prepare(request, context)
        if prepared.options != request.options:
            payload = request.to_dict()
            payload["options"] = prepared.options
            request = AgentRequest.from_dict(payload)
        return request.to_json(), None
    except (AgentContractError, OwsError) as error:
        if diagnostic_sink is not None:
            details = getattr(error, "diagnostic", None)
            if isinstance(details, Mapping):
                diagnostic = dict(details)
            else:
                code = getattr(error, "code", None)
                safe_codes = {
                    "invalid_request",
                    "unsupported_operation",
                    "unsupported_option",
                    "unsupported_target",
                    "request_too_large",
                    "unauthorized",
                    "preflight_failed",
                }
                diagnostic = {
                    "stage": "request_preparation",
                    "reason_code": code
                    if type(code) is str and code in safe_codes
                    else "invalid_request",
                }
            diagnostic["source"] = "agent_request"
            diagnostic_sink(diagnostic)
        code = getattr(error, "code", None)
        return None, code if type(code) is str else "preflight_failed"


def _agent_preparation_error_result(
    invocation_id: str,
    operation: object,
    error_code: object,
) -> dict[str, Any]:
    if (
        type(invocation_id) is not str
        or type(operation) is not str
        or operation not in {"invoke", "observe", "wait", "interrupt"}
        or type(error_code) is not str
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    return AgentResult(
        invocation_id=invocation_id,
        operation=operation,
        provider="codex",
        target="default",
        status="FAILED",
        error=AgentError(error_code),
    ).to_dict()


def _execute_prepared_agent_invocation(
    ledger: AgentInvocationLedger,
    provider: ProviderProtocol,
    context: TargetContext,
    request_json: object,
    *,
    node_id: str,
    iteration_vector: list[int],
    definition_sha256: str,
    input_data: Any,
    variables: dict[str, Any],
    workflow_state_root: Path,
    diagnostic_sink: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if type(request_json) is not str:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    request = AgentRequest.from_json(request_json)
    if request.target_context != context:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    existing = ledger.get_invocation_for_node(node_id, iteration_vector)
    if (
        existing is not None
        and provider.prepare(request, context).to_json() != existing.request_json
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    result = AgentInvocationExecutor(
        ledger,
        provider,
        workflow_state_root=workflow_state_root,
        diagnostic_sink=diagnostic_sink,
    ).execute(
        lambda: AgentRequest.from_json(request_json),
        node_pointer=node_id,
        iteration_vector=iteration_vector,
        definition_sha256=definition_sha256,
        task_input=input_data,
        variables=variables,
    )
    return result.to_dict()


def _agent_node_diagnostic_sink(
    run_directory: Path,
    execution_identity: Mapping[str, Any],
    *,
    node_id: str,
    task_name: str,
    iteration_vector: list[int] | tuple[int, ...],
    execution_id: str | None = None,
    workflow_id: str | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    context: dict[str, Any] = {
        "node_pointer": node_id,
        "task_name": task_name,
        "iteration_vector": list(iteration_vector),
    }
    if execution_id is not None:
        context["execution_id"] = execution_id
    if workflow_id is not None:
        context["workflow_id"] = workflow_id
    return workflow_diagnostic_sink(
        run_directory,
        execution_identity,
        context=context,
    )


def _prepare_agent_request_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    port: int,
    node_id: str,
    iteration_vector: list[int],
    task_name: str,
    task_spec: dict[str, Any],
    input_data: Any,
    variables: dict[str, Any],
) -> dict[str, Any]:
    try:
        adapter = _verified_adapter(state_root, run_id, allowed_roots, expected_identity)
        manifest = adapter._verified_manifest
        definition = adapter.pinned_definition
        if (
            manifest is None
            or definition is None
            or type(node_id) is not str
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
            or type(task_name) is not str
            or type(task_spec) is not dict
            or type(variables) is not dict
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        pinned = _strict_task_map(definition, execution_mode="authorized_agent").get(node_id)
        if (
            pinned is None
            or pinned[0] != task_name
            or pinned[1] != "call"
            or canonical_json(pinned[2]) != canonical_json(task_spec)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        provider, registry, context = build_codex_agent_runtime(
            port=port,
            allowed_roots=tuple(allowed_roots),
            workspace_root=manifest.workspace_root,
        )
        validate_pinned_agent_definition(definition, registry)
        run_directory = Path(state_root) / run_id
        ledger = open_agent_ledger_for_manifest(
            run_directory,
            manifest,
            expected_port=port,
        )
        invocation_id = ledger.invocation_id_for(node_id, iteration_vector)
        request_json, error_code = _prepare_agent_request_payload(
            task_spec.get("with"),
            registry,
            provider,
            context,
            input_data,
            variables,
            adapter.compiled_contract,
            diagnostic_sink=_agent_node_diagnostic_sink(
                run_directory,
                strict_v2_execution_identity(manifest),
                node_id=node_id,
                task_name=task_name,
                iteration_vector=iteration_vector,
            ),
        )
        return {
            "checkpoint_version": 1,
            "kind": "agent_request_preparation",
            "binding_identity": expected_identity,
            "node_id": node_id,
            "iteration_vector": iteration_vector,
            "task_name": task_name,
            "input_sha256": sha256_json(input_data),
            "variables_sha256": sha256_json(variables),
            "invocation_id": invocation_id,
            "request_json": request_json,
            "error_code": error_code,
        }
    except StrictWorkflowExecutionError:
        raise
    except (AgentLedgerConflictError, AgentLedgerIntegrityError):
        raise StrictWorkflowExecutionError("strict_execution_uncertain") from None
    except Exception as error:
        raise _safe_execution_error(error) from None


@cache
def _prepare_agent_request_step(step_identity: str) -> Any:
    return DBOS.step(name=_step_name("agent-request-prepare", step_identity))(
        _prepare_agent_request_checkpoint_body
    )


def _prepare_d5_agent_request_checkpoint_body(
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    expected_plan_sha256: str,
    port: int,
    node_id: str,
    iteration_vector: list[int],
    task_name: str,
    task_spec: dict[str, Any],
    input_data: Any,
    variables: dict[str, Any],
) -> dict[str, Any]:
    try:
        adapter = _verified_d5_adapter(
            state_root,
            run_id,
            allowed_roots,
            expected_identity,
            expected_plan_sha256,
        )
        manifest = adapter._verified_manifest
        definition = adapter.pinned_definition
        plan = adapter._scope_plan
        if (
            manifest is None
            or definition is None
            or plan is None
            or adapter.max_live_codex_jobs != 1
            or type(node_id) is not str
            or type(iteration_vector) is not list
            or type(task_name) is not str
            or type(task_spec) is not dict
            or type(variables) is not dict
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        vector = _validate_d5_agent_iteration(adapter, node_id, iteration_vector)
        pinned = _strict_task_map(
            definition,
            execution_mode="authorized_agent",
            d5_plan=plan,
            d5_contract=adapter.compiled_contract,
        ).get(node_id)
        if (
            pinned is None
            or pinned[0] != task_name
            or pinned[1] != "call"
            or pinned[2].get("call") != "codexbridge-agent"
            or canonical_json(pinned[2]) != canonical_json(task_spec)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")

        provider, registry, context = build_codex_agent_runtime(
            port=port,
            allowed_roots=tuple(allowed_roots),
            workspace_root=manifest.workspace_root,
        )
        validate_pinned_agent_definition(definition, registry)
        run_directory = Path(state_root) / run_id
        ledger = open_agent_ledger_for_manifest(
            run_directory,
            manifest,
            expected_port=port,
        )
        invocation_id = ledger.invocation_id_for(node_id, list(vector))
        task_spec_sha256 = sha256_json(task_spec)
        input_sha256 = sha256_json(input_data)
        variables_sha256 = sha256_json(variables)
        projection_present = "cbvars" in variables
        projection = variables.get("cbvars")
        if projection_present and type(projection) is not dict:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        projection_sha256 = sha256_json(projection)

        def checkpoint(request_json: str | None, error_code: str | None) -> dict[str, Any]:
            return {
                "checkpoint_version": 1,
                "kind": "d5_agent_request_preparation",
                "binding_identity": expected_identity,
                "d5_plan_sha256": expected_plan_sha256,
                "node_id": node_id,
                "iteration_vector": list(vector),
                "task_name": task_name,
                "task_spec_sha256": task_spec_sha256,
                "input_sha256": input_sha256,
                "variables_sha256": variables_sha256,
                "projection_present": projection_present,
                "projection_sha256": projection_sha256,
                "invocation_id": invocation_id,
                "request_json": request_json,
                "error_code": error_code,
            }

        from .structured_loops import rewrite_agent_operation_expressions

        request_json, error_code = _prepare_agent_request_payload(
            task_spec.get("with"),
            registry,
            provider,
            context,
            input_data,
            variables,
            adapter.compiled_contract,
            rewrite_wire=lambda wire: rewrite_agent_operation_expressions(
                plan,
                adapter.compiled_contract,
                node_id,
                wire,
            ),
            diagnostic_sink=_agent_node_diagnostic_sink(
                run_directory,
                strict_v2_execution_identity(manifest),
                node_id=node_id,
                task_name=task_name,
                iteration_vector=vector,
            ),
        )
        if error_code is not None and ledger.get_invocation_for_node(node_id, list(vector)):
            raise StrictWorkflowExecutionError("strict_execution_uncertain") from None
        return checkpoint(request_json, error_code)
    except StrictWorkflowExecutionError:
        raise
    except (AgentLedgerConflictError, AgentLedgerIntegrityError):
        raise StrictWorkflowExecutionError("strict_execution_uncertain") from None
    except Exception as error:
        raise _safe_execution_error(error) from None


@cache
def _prepare_d5_agent_request_step(step_identity: str) -> Any:
    return DBOS.step(name=_step_name("d5-agent-request-prepare", step_identity))(
        _prepare_d5_agent_request_checkpoint_body
    )


def _execute_d5_agent_action(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    *,
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    expected_identity: dict[str, Any],
    expected_plan_sha256: str,
    port: int,
    task_identity: str,
    task_name: str,
    task_spec: dict[str, Any],
    input_data: Any,
    variables: dict[str, Any],
    node_id: str,
    iteration_vector: tuple[int, ...],
) -> dict[str, Any]:
    if os.environ.get("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED") != "1":
        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
    manifest = adapter._verified_manifest
    definition = adapter.pinned_definition
    if manifest is None or definition is None or adapter._scope_plan is None:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    vector = _validate_d5_agent_iteration(adapter, node_id, list(iteration_vector))
    if type(task_identity) is not str:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    port_text = os.environ.get("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "")
    if not port_text.isascii() or not port_text.isdigit() or int(port_text) != port:
        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
    provider, registry, context = build_codex_agent_runtime(
        port=port,
        allowed_roots=tuple(allowed_roots),
        workspace_root=manifest.workspace_root,
    )
    validate_pinned_agent_definition(definition, registry)
    run_directory = Path(state_root) / run_id
    ledger = open_agent_ledger_for_manifest(
        run_directory,
        manifest,
        expected_port=port,
    )
    step_identity = f"{node_id}:{canonical_json(list(vector))}"
    checkpoint = _prepare_d5_agent_request_step(step_identity)(
        state_root,
        run_id,
        allowed_roots,
        expected_identity,
        expected_plan_sha256,
        port,
        node_id,
        list(vector),
        task_name,
        task_spec,
        input_data,
        variables,
    )
    checkpoint = _validate_envelope(
        checkpoint,
        expected_fields={
            "checkpoint_version",
            "kind",
            "binding_identity",
            "d5_plan_sha256",
            "node_id",
            "iteration_vector",
            "task_name",
            "task_spec_sha256",
            "input_sha256",
            "variables_sha256",
            "projection_present",
            "projection_sha256",
            "invocation_id",
            "request_json",
            "error_code",
        },
        expected_kind="d5_agent_request_preparation",
        expected_identity=expected_identity,
        expected_version=1,
    )
    projection_present = "cbvars" in variables
    if (
        checkpoint["checkpoint_version"] != 1
        or checkpoint["d5_plan_sha256"] != expected_plan_sha256
        or checkpoint["node_id"] != node_id
        or checkpoint["iteration_vector"] != list(vector)
        or checkpoint["task_name"] != task_name
        or checkpoint["task_spec_sha256"] != sha256_json(task_spec)
        or checkpoint["input_sha256"] != sha256_json(input_data)
        or checkpoint["variables_sha256"] != sha256_json(variables)
        or checkpoint["projection_present"] is not projection_present
        or checkpoint["projection_sha256"] != sha256_json(variables.get("cbvars"))
        or checkpoint["invocation_id"] != ledger.invocation_id_for(node_id, list(vector))
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    if checkpoint["error_code"] is not None:
        wire = task_spec.get("with")
        operation = wire.get("operation", "invoke") if type(wire) is dict else "invoke"
        if (
            checkpoint["request_json"] is not None
            or ledger.get_invocation_for_node(node_id, list(vector)) is not None
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return _agent_preparation_error_result(
            checkpoint["invocation_id"],
            operation,
            checkpoint["error_code"],
        )
    return _execute_prepared_agent_invocation(
        ledger,
        provider,
        context,
        checkpoint["request_json"],
        node_id=node_id,
        iteration_vector=list(vector),
        definition_sha256=manifest.source_sha256,
        input_data=input_data,
        variables=variables,
        workflow_state_root=Path(state_root),
        diagnostic_sink=_agent_node_diagnostic_sink(
            run_directory,
            strict_v2_execution_identity(manifest),
            node_id=node_id,
            task_name=task_name,
            iteration_vector=list(vector),
        ),
    )


def _strict_task_map(
    definition: dict[str, Any],
    *,
    execution_mode: str = "isolated",
    d5_plan: object | None = None,
    d5_contract: CompiledContract | None = None,
    derived_replay: bool = False,
) -> dict[str, tuple[str, str, dict[str, Any]]]:
    try:
        if execution_mode not in {"isolated", "authorized_codex", "authorized_agent"}:
            raise StrictWorkflowExecutionError("strict_execution_mode_invalid")
        classification = classify_task_tree(definition, strict_contract=True)
        if (
            not derived_replay
            and execution_mode == "authorized_agent"
            and (classification.kind is not StrictTaskTreeKind.STRICT_AGENT)
        ):
            raise StrictWorkflowExecutionError("strict_execution_mode_invalid")
        if (
            not derived_replay
            and execution_mode == "isolated"
            and classification.kind is StrictTaskTreeKind.STRICT_AGENT
        ):
            raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
        task_map = _pinned_task_map(definition)
        allowed_call_targets = {"codexbridge-variable"}
        if derived_replay:
            allowed_call_targets.update(
                {
                    "codexbridge-agent",
                    "codexbridge-workflow",
                    "codexbridge-git",
                    "codexbridge-command",
                    "codex-job",
                }
            )
        if execution_mode == "authorized_codex":
            allowed_call_targets.add("codex-job")
        elif execution_mode == "authorized_agent":
            allowed_call_targets.add("codexbridge-agent")
        d5_control_pointers: set[str] = set()
        if d5_plan is not None or d5_contract is not None:
            from .structured_loops import (
                LOOP_CONTROL_TARGET,
                StructuredLoopPlan,
                compile_structured_loop_plan,
            )

            if (
                not isinstance(d5_plan, StructuredLoopPlan)
                or not d5_plan.is_d5_revision
                or not isinstance(d5_contract, CompiledContract)
                or compile_structured_loop_plan(
                    definition,
                    strict_contract=d5_contract,
                )
                != d5_plan
            ):
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
            controls_by_pointer = {control.node_pointer: control for control in d5_plan.controls}
            actual_controls = {
                node_id: task
                for node_id, task in task_map.items()
                if task[1] == "call" and task[2].get("call") == LOOP_CONTROL_TARGET
            }
            if len(controls_by_pointer) != len(d5_plan.controls) or set(actual_controls) != set(
                controls_by_pointer
            ):
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
            for node_id, control in controls_by_pointer.items():
                task = task_map.get(node_id)
                target_loop = next(
                    (
                        loop
                        for loop in d5_plan.loops
                        if loop.node_pointer == control.target_loop_pointer
                    ),
                    None,
                )
                if (
                    task is None
                    or task[1] != "call"
                    or task[2].get("call") != LOOP_CONTROL_TARGET
                    or set(task[2]) != {"call", "with"}
                    or task[2].get("with") != {"operation": control.operation}
                    or control.operation not in {"break", "continue"}
                    or not control.enclosing_loop_pointers
                    or control.target_loop_pointer != control.enclosing_loop_pointers[-1]
                    or target_loop is None
                    or not target_loop.marked
                ):
                    raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                d5_control_pointers.add(node_id)
        if any(
            operation == "call"
            and task_spec.get("call") not in allowed_call_targets
            and not (
                task_spec.get("call") == "codexbridge-loop-control"
                and node_id in d5_control_pointers
            )
            for node_id, (_name, operation, task_spec) in task_map.items()
        ):
            raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
        return task_map
    except StrictWorkflowExecutionError:
        raise
    except TaskTreeClassificationError:
        raise StrictWorkflowExecutionError("strict_execution_invalid") from None
    except Exception as error:
        raise _safe_execution_error(error) from None


def _validated_output(contract: Any, result: Any) -> dict[str, Any]:
    try:
        return validate_output(contract, result)
    except Exception as error:
        raise _safe_execution_error(error) from None


def _execution_checkpoint_binding(manifest: Any) -> ExecutionCheckpointRunBinding:
    """Bind PED to verified strict-v2 identity; v2 has no separate execution ID."""
    return ExecutionCheckpointRunBinding(
        run_id=manifest.run_id,
        workflow_id=manifest.workflow_id,
        execution_id=manifest.run_id,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
    )


def _d6_execution_checkpoint_binding(
    manifest: Any,
    child_binding: Any | None = None,
) -> ExecutionCheckpointRunBinding:
    """Bind one D6 PED store to its verified root or child execution identity."""
    if child_binding is None:
        return ExecutionCheckpointRunBinding(
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            execution_id=manifest.run_id,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            source_sha256=manifest.source_sha256,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
        )
    return ExecutionCheckpointRunBinding(
        run_id=manifest.run_id,
        workflow_id=child_binding.child_workflow_id,
        execution_id=child_binding.child_execution_id,
        definition_id=child_binding.child_definition_id,
        definition_revision=child_binding.child_definition_revision,
        source_sha256=child_binding.child_source_sha256,
        contract_sha256=child_binding.child_contract_sha256,
        binding_digest=child_binding.child_definition_binding_digest,
        normalized_input_sha256=child_binding.normalized_input_sha256,
    )


def _d6_execution_checkpoint_diagnostic_sink(
    run_directory: Path,
    manifest: Any,
    *,
    execution_id: str | None = None,
    node_pointer: str | None = None,
    iteration_vector: tuple[int, ...] | None = None,
) -> Callable[[], None]:
    try:
        from .workflow_diagnostics import d6_workflow_diagnostic_identity

        context: dict[str, Any] = {
            "stage": "execution_checkpoint",
            "reason_code": "observation_unavailable",
            "source": "interpreter",
        }
        if execution_id is not None:
            context["execution_id"] = execution_id
        if node_pointer is not None and iteration_vector is not None:
            context["node_pointer"] = node_pointer
            context["iteration_vector"] = list(iteration_vector)
        sink = workflow_diagnostic_sink(
            run_directory,
            d6_workflow_diagnostic_identity(manifest),
            context=context,
        )
    except Exception:
        return lambda: None

    def record() -> None:
        try:
            sink({})
        except Exception:
            return

    return record


def _initialize_d6_execution_checkpoint_store(
    run_directory: Path,
    manifest: Any,
    child_binding: Any | None = None,
    *,
    diagnostic_directory: Path | None = None,
) -> bool:
    """Best-effort PED initialization at a verified new D6 directory boundary."""
    try:
        binding = _d6_execution_checkpoint_binding(manifest, child_binding)
        ExecutionCheckpointStore.initialize_new_database(run_directory, binding)
        return True
    except Exception:
        execution_id = (
            getattr(child_binding, "child_execution_id", None)
            if child_binding is not None
            else getattr(manifest, "run_id", None)
        )
        _d6_execution_checkpoint_diagnostic_sink(
            run_directory if diagnostic_directory is None else diagnostic_directory,
            manifest,
            execution_id=execution_id if type(execution_id) is str else None,
        )()
        return False


def _inspect_optional_d6_execution_checkpoint_store(
    run_directory: Path,
    manifest: Any,
    child_binding: Any,
    *,
    missing_is_unavailable: bool = True,
    diagnostic_directory: Path | None = None,
) -> ExecutionCheckpointStore | None:
    """Inspect an existing optional child PED without creating or repairing it."""
    database = run_directory / "execution_checkpoints.sqlite"
    try:
        from .strict_variables import _is_symlink_or_junction

        related_paths = tuple(
            run_directory / f"execution_checkpoints.sqlite{suffix}"
            for suffix in ("", "-wal", "-shm", "-journal")
        )
        if any(_is_symlink_or_junction(path) for path in related_paths):
            raise OSError
    except Exception:
        _d6_execution_checkpoint_diagnostic_sink(
            run_directory if diagnostic_directory is None else diagnostic_directory,
            manifest,
            execution_id=(
                child_binding.child_execution_id
                if type(getattr(child_binding, "child_execution_id", None)) is str
                else None
            ),
        )()
        return None
    if not database.exists():
        if missing_is_unavailable:
            _d6_execution_checkpoint_diagnostic_sink(
                run_directory if diagnostic_directory is None else diagnostic_directory,
                manifest,
                execution_id=(
                    child_binding.child_execution_id
                    if type(getattr(child_binding, "child_execution_id", None)) is str
                    else None
                ),
            )()
        return None
    try:
        binding = _d6_execution_checkpoint_binding(manifest, child_binding)
        store = ExecutionCheckpointStore.open_existing(run_directory, binding)
        store.inspect()
        return store
    except Exception:
        _d6_execution_checkpoint_diagnostic_sink(
            run_directory if diagnostic_directory is None else diagnostic_directory,
            manifest,
            execution_id=(
                child_binding.child_execution_id
                if type(getattr(child_binding, "child_execution_id", None)) is str
                else None
            ),
        )()
        return None


def _execution_checkpoint_diagnostic_sink(
    run_directory: Path,
    manifest: Any,
    *,
    node_pointer: str | None = None,
    iteration_vector: tuple[int, ...] | None = None,
) -> Callable[[], None]:
    try:
        sink = workflow_diagnostic_sink(
            run_directory,
            strict_v2_execution_identity(manifest),
            context=(
                {"node_pointer": node_pointer, "iteration_vector": list(iteration_vector)}
                if node_pointer is not None and iteration_vector is not None
                else None
            ),
        )
    except Exception:
        return lambda: None

    def record() -> None:
        try:
            sink(
                {
                    "stage": "execution_checkpoint",
                    "reason_code": "observation_unavailable",
                    "source": "interpreter",
                }
            )
        except Exception:
            return

    return record


def _initialize_execution_checkpoint_store_for_new_strict_run(
    run_directory: Path,
    manifest: Any,
) -> bool:
    """Initialize PED only at a caller-confirmed new strict reservation boundary."""
    try:
        ExecutionCheckpointStore.initialize_new_database(
            run_directory,
            _execution_checkpoint_binding(manifest),
        )
        return True
    except Exception:
        _execution_checkpoint_diagnostic_sink(run_directory, manifest)()
        return False


class _ExecutionCheckpointRecorder:
    """Best-effort shared PED boundary and evidence recorder for strict-v2 runs."""

    def __init__(
        self,
        run_directory: Path,
        manifest: Any,
        store: ExecutionCheckpointStore,
        *,
        execution_id: str | None = None,
        definition_id: str | None = None,
        definition_revision: int | None = None,
        binding_digest: str | None = None,
        invocation_domain: str = "codexbridge.strict-v2-ped-invocation.v1",
        unavailable_callback: Callable[[str | None, tuple[int, ...] | None], None] | None = None,
    ) -> None:
        self.run_directory = run_directory
        self.manifest = manifest
        self.store = store
        self.execution_id = manifest.run_id if execution_id is None else execution_id
        self.definition_id = manifest.definition_id if definition_id is None else definition_id
        self.definition_revision = (
            manifest.definition_revision if definition_revision is None else definition_revision
        )
        self.binding_digest = manifest.binding_digest if binding_digest is None else binding_digest
        self.invocation_domain = invocation_domain
        self.unavailable_callback = unavailable_callback
        self.pending_evidence: dict[tuple[str, tuple[int, ...]], list[EvidenceReference]] = {}
        self.evidence: dict[tuple[str, tuple[int, ...], int, str], list[EvidenceReference]] = {}
        self.variable_mutations: dict[tuple[str, tuple[int, ...], int, str], dict[str, Any]] = {}
        self.active_invocation: dict[
            tuple[str, tuple[int, ...]], tuple[str, tuple[int, ...], int, str]
        ] = {}
        self.suppressed_nodes: set[tuple[str, tuple[int, ...]]] = set()
        self.pre_written: set[tuple[str, tuple[int, ...], int, str]] = set()

    def unavailable(
        self,
        node_pointer: str | None = None,
        iteration_vector: tuple[int, ...] | None = None,
    ) -> None:
        if self.unavailable_callback is not None:
            try:
                self.unavailable_callback(node_pointer, iteration_vector)
            except Exception:
                return
            return
        _execution_checkpoint_diagnostic_sink(
            self.run_directory,
            self.manifest,
            node_pointer=node_pointer,
            iteration_vector=iteration_vector,
        )()

    def add_evidence(
        self,
        node_pointer: str,
        iteration_vector: tuple[int, ...],
        evidence: EvidenceReference,
    ) -> None:
        try:
            node_key = (node_pointer, iteration_vector)
            if node_key in self.suppressed_nodes:
                return
            invocation_key = self.active_invocation.get(node_key)
            if invocation_key is None:
                self.pending_evidence.setdefault(node_key, []).append(evidence)
                return
            self.evidence.setdefault(invocation_key, []).append(evidence)
        except Exception:
            self.unavailable(node_pointer, iteration_vector)

    def set_variable_mutation(
        self,
        node_pointer: str,
        iteration_vector: tuple[int, ...],
        mutation: dict[str, Any],
    ) -> None:
        invocation_key = self.active_invocation.get((node_pointer, iteration_vector))
        if invocation_key is not None:
            self.variable_mutations[invocation_key] = mutation

    def variable_mutation_for(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        node_pointer = payload.get("node_pointer")
        iteration_vector = payload.get("iteration_vector")
        if type(node_pointer) is not str or type(iteration_vector) is not list:
            return None
        node_key = (node_pointer, tuple(iteration_vector))
        invocation_key = self.active_invocation.get(node_key)
        return self.variable_mutations.get(invocation_key) if invocation_key is not None else None

    def _invocation(self, payload: Mapping[str, Any]) -> NodeInvocationIdentity | None:
        try:
            task_identity = payload.get("task_identity")
            node_pointer = payload.get("node_pointer")
            vector = payload.get("iteration_vector")
            ordinal = payload.get("ordinal")
            scope = payload.get("scope")
            if (
                type(task_identity) is not str
                or not task_identity
                or type(node_pointer) is not str
                or not node_pointer.startswith("/")
                or type(ordinal) is not int
                or ordinal < 1
                or type(scope) is not str
                or not scope
                or type(vector) not in (tuple, list)
            ):
                return None
            iteration_vector = cast(tuple[Any, ...] | list[Any], vector)
            if any(type(index) is not int or index < 0 for index in iteration_vector):
                return None
            invocation_id = sha256_json(
                {
                    "domain": self.invocation_domain,
                    "binding_digest": self.binding_digest,
                    "task_identity": task_identity,
                    "node_pointer": node_pointer,
                    "iteration_vector": list(iteration_vector),
                    "ordinal": ordinal,
                    "scope": scope,
                }
            )
            return NodeInvocationIdentity(
                execution_id=self.execution_id,
                definition_id=self.definition_id,
                definition_revision=self.definition_revision,
                node_pointer=node_pointer,
                iteration_vector=tuple(iteration_vector),
                invocation_id=invocation_id,
                ordinal=ordinal,
                scope=scope,
            )
        except Exception:
            return None

    def record(self, phase: str, payload: Mapping[str, Any]) -> bool:
        if phase not in {"PRE", "POST"}:
            return False
        invocation = self._invocation(payload)
        if invocation is None:
            self.unavailable()
            return False
        node_key = (invocation.node_pointer, invocation.iteration_vector)
        invocation_key = (
            invocation.node_pointer,
            invocation.iteration_vector,
            invocation.ordinal,
            invocation.invocation_id,
        )
        try:
            if phase == "PRE":
                pending_evidence = self.pending_evidence.pop(node_key, [])
                self.active_invocation.pop(node_key, None)
                self.suppressed_nodes.discard(node_key)
                control_version = payload.get("control_version", 1)
                if type(control_version) is not int or control_version < 1:
                    raise ValueError("invalid control version")
                self.store.append_pre(
                    invocation,
                    effective_input=payload["effective_input"],
                    variables=payload["variables"],
                    control=VersionedControlPayload(control_version, payload["control"]),
                    input_origin="EXECUTED",
                )
                self.pre_written.add(invocation_key)
                self.active_invocation[node_key] = invocation_key
                self.evidence[invocation_key] = pending_evidence
                return True
            if invocation_key not in self.pre_written:
                return False
            control_version = payload.get("control_version", 1)
            if type(control_version) is not int or control_version < 1:
                raise ValueError("invalid control version")
            post_variables = dict(payload["variables"])
            mutation = self.variable_mutations.get(invocation_key)
            if mutation is not None:
                post_variables["durable_mutation"] = mutation
            self.store.append_post(
                invocation,
                effective_output=payload["effective_output"],
                variables=post_variables,
                control=VersionedControlPayload(control_version, payload["control"]),
                next_position=payload["next_position"],
                output_origin="EXECUTED",
                evidence_refs=tuple(self.evidence.get(invocation_key, ())),
            )
            return True
        except Exception:
            if phase == "PRE":
                self.pending_evidence.pop(node_key, None)
                self.active_invocation.pop(node_key, None)
                self.suppressed_nodes.add(node_key)
            self.unavailable(invocation.node_pointer, invocation.iteration_vector)
            return False
        finally:
            if phase == "POST":
                if self.active_invocation.get(node_key) == invocation_key:
                    self.active_invocation.pop(node_key, None)
                self.evidence.pop(invocation_key, None)
                self.variable_mutations.pop(invocation_key, None)
                self.pre_written.discard(invocation_key)


def _open_d6_execution_checkpoint_recorder(
    run_directory: Path,
    manifest: Any,
    child_binding: Any | None = None,
    *,
    diagnostic_directory: Path | None = None,
) -> _ExecutionCheckpointRecorder | None:
    try:
        binding = _d6_execution_checkpoint_binding(manifest, child_binding)
        store = ExecutionCheckpointStore.open_existing(run_directory, binding)
        store.inspect()
        recorder = _ExecutionCheckpointRecorder(
            run_directory,
            manifest,
            store,
            execution_id=binding.execution_id,
            definition_id=binding.definition_id,
            definition_revision=binding.definition_revision,
            binding_digest=binding.binding_digest,
            invocation_domain="codexbridge.d6-ped-invocation.v1",
            unavailable_callback=lambda node_pointer, iteration_vector: (
                _d6_execution_checkpoint_diagnostic_sink(
                    run_directory if diagnostic_directory is None else diagnostic_directory,
                    manifest,
                    execution_id=binding.execution_id,
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                )()
            ),
        )
        return recorder
    except Exception:
        _d6_execution_checkpoint_diagnostic_sink(
            run_directory if diagnostic_directory is None else diagnostic_directory,
            manifest,
            execution_id=(
                child_binding.child_execution_id
                if child_binding is not None
                and type(getattr(child_binding, "child_execution_id", None)) is str
                else getattr(manifest, "run_id", None)
            ),
        )()
        return None


def _record_verified_d5_checkpoint_evidence(
    recorder: _ExecutionCheckpointRecorder,
    *,
    action: str,
    payload: dict[str, Any],
    result: Any,
    identity: dict[str, Any],
    plan_sha256: str,
) -> None:
    if action in {"frame_enter", "frame_close", "frame_timestamp"}:
        return
    try:
        node_pointer = payload.get("node_id")
        vector = payload.get("iteration_vector")
        if (
            type(node_pointer) is not str
            or type(vector) is not list
            or any(type(index) is not int or index < 0 for index in vector)
        ):
            raise ValueError("invalid D5 evidence identity")
        evidence_vector = tuple(vector)
        if action in {"condition", "iteration_start", "iteration_end"}:
            if not evidence_vector:
                raise ValueError("missing D5 iteration vector")
            evidence_vector = evidence_vector[:-1]
        detached = parse_strict_json(canonical_json(payload))
        payload_sha256 = sha256_json(detached)
        action_identity = _d5_checkpoint_identity(action, detached)
        envelope = {
            "checkpoint_version": 1,
            "kind": f"d5_{action}",
            "binding_identity": identity,
            "plan_sha256": plan_sha256,
            "action_identity": action_identity,
            "payload_sha256": payload_sha256,
            "result": result,
        }
        recorder.add_evidence(
            node_pointer,
            evidence_vector,
            EvidenceReference(
                "dbos-step",
                {
                    "step_name": _step_name(f"d5-{action}", action_identity),
                    "action_identity": action_identity,
                    "payload_sha256": payload_sha256,
                },
                sha256_json(envelope),
            ),
        )
    except Exception:
        recorder.unavailable(
            payload.get("node_id") if type(payload.get("node_id")) is str else None,
            tuple(payload["iteration_vector"])
            if type(payload.get("iteration_vector")) is list
            and all(type(index) is int and index >= 0 for index in payload["iteration_vector"])
            else None,
        )


def _load_verified_derived_execution(
    *,
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    manifest: Any,
    definition: dict[str, Any],
) -> dict[str, Any]:
    try:
        payload = _read_regular_snapshot_file(
            Path(state_root) / run_id,
            _DERIVED_EXECUTION_FILENAME,
            _MAX_DERIVED_EXECUTION_BYTES,
        )
        value = parse_strict_json(payload)
        if canonical_json(value).encode("utf-8") != payload:
            raise DerivedExecutionError()
        execution = validate_derived_execution(value)
        if sha256_json(execution) != manifest.derived_execution_sha256:
            raise DerivedExecutionError()
        source = execution["source"]
        verification = StrictWorkflowSnapshotVerifier(
            Path(state_root), tuple(allowed_roots)
        ).verify_reserved(source["run_id"])
        source_manifest = verification.manifest
        if (
            source_manifest.run_id != source["run_id"]
            or source_manifest.workflow_id != source["workflow_id"]
            or source_manifest.definition_id != source["definition_id"]
            or source_manifest.definition_revision != source["definition_revision"]
            or source_manifest.contract_sha256 != source["contract_sha256"]
            or source_manifest.binding_digest != source["binding_digest"]
            or source_manifest.normalized_input_sha256 != source["normalized_input_sha256"]
            or verification._definition is None
            or canonical_json(verification._definition.definition) != canonical_json(definition)
        ):
            raise DerivedExecutionError()
        return execution
    except Exception:
        raise StrictWorkflowExecutionError("strict_execution_uncertain") from None


def _project_verified_derived_execution(
    *,
    state_root: str,
    allowed_roots: list[str],
    execution: dict[str, Any],
    definition: dict[str, Any],
) -> tuple[
    dict[str, Any],
    dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]],
    dict[str, dict[str, Any]],
    dict[str, str | None],
    dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]],
    dict[tuple[str, str, tuple[int, ...], int], dict[str, Any]] | None,
    tuple[str, str, tuple[int, ...], int] | None,
    dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]],
]:
    try:
        source = execution["source"]
        source_verification = StrictWorkflowSnapshotVerifier(
            Path(state_root), tuple(allowed_roots)
        ).verify_reserved(source["run_id"])
        source_manifest = source_verification.manifest
        store = ExecutionCheckpointStore.open_read_only(
            Path(state_root) / source["run_id"],
            _execution_checkpoint_binding(source_manifest),
        )
        source_records: dict[
            str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]
        ] = {}
        for reference in execution["source_checkpoints"]:
            identity = _derived_identity(reference["identity"])
            pre = store.get_checkpoint(identity, "PRE")
            if pre.checkpoint_sha256 != reference["pre_checkpoint_sha256"]:
                raise DerivedExecutionError()
            post_hash = reference["post_checkpoint_sha256"]
            post = store.get_checkpoint(identity, "POST") if post_hash is not None else None
            if post is not None and post.checkpoint_sha256 != post_hash:
                raise DerivedExecutionError()
            identity_key = _identity_key(identity)
            if identity_key in source_records:
                raise DerivedExecutionError()
            source_records[identity_key] = (pre, post)
        if requires_dynamic_derived_projection(execution, definition):
            task_map = _pinned_task_map(definition)
            overlay, end = project_derived_execution_overlay(
                execution,
                task_map,
                source_records,
            )
            return copy.deepcopy(definition), {}, {}, {}, {}, overlay, end, source_records

        root_records: dict[
            str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]
        ] = {}
        for reference in execution["source_checkpoints"]:
            identity = _derived_identity(reference["identity"])
            if identity.node_pointer in root_records:
                raise DerivedExecutionError()
            root_records[identity.node_pointer] = source_records[_identity_key(identity)]
        projected, expected_replay_records = project_derived_definition(
            definition, execution, root_records
        )
        replay_records = {
            pointer: (pre, post) for pointer, (pre, post) in expected_replay_records.items()
        }
        plan_items: dict[str, dict[str, Any]] = {}
        planned_records: dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]] = {}
        ordered_items = execution["plan"]["items"]
        definition_tasks = definition.get("do")
        if type(definition_tasks) is not list:
            raise DerivedExecutionError()
        expected_control: dict[str, str | None] = {}
        for index, item in enumerate(ordered_items):
            pointer = item["identity"].get("node_pointer")
            if type(pointer) is not str or pointer in plan_items:
                raise DerivedExecutionError()
            node_index = _root_task_index(_derived_identity(item["identity"]))
            if node_index is None or node_index >= len(definition_tasks):
                raise DerivedExecutionError()
            task_entry = definition_tasks[node_index]
            if type(task_entry) is not dict or len(task_entry) != 1:
                raise DerivedExecutionError()
            task_spec = next(iter(task_entry.values()))
            if type(task_spec) is not dict:
                raise DerivedExecutionError()
            identity = _derived_identity(item["identity"])
            source_record = root_records.get(pointer)
            if source_record is None:
                raise DerivedExecutionError()
            source_post = source_record[1]
            item_state = dict(item)
            output_pin_changed = False
            if item.get("action") in {"reuse", "skip_candidate"}:
                if source_post is None or not source_post.variables.present:
                    raise DerivedExecutionError()
                planned_records[pointer] = (source_record[0], source_post)
                output = item.get("output")
                if type(output) is not dict:
                    raise DerivedExecutionError()
                output_pin_changed = (
                    item.get("action") == "skip_candidate"
                    and output.get("source") == "PIN"
                    and source_post.effective_output is not None
                    and source_post.effective_output.present
                    and canonical_json(output.get("value"))
                    != canonical_json(source_post.effective_output.value)
                )
            item_state["_output_pin_changed"] = output_pin_changed
            item_state["_allow_context_pin_change"] = output_pin_changed and "export" in task_spec
            item_state["_preserve_operation_phase"] = (
                source_post is not None
                and source_post.variables.present
                and type(source_post.variables.value) is dict
                and "durable_mutation" in source_post.variables.value
            )
            plan_items[pointer] = item_state
            expected_control[pointer] = (
                ordered_items[index + 1]["identity"]["node_pointer"]
                if index + 1 < len(ordered_items)
                else None
            )
        return (
            projected,
            replay_records,
            plan_items,
            expected_control,
            planned_records,
            None,
            None,
            source_records,
        )
    except Exception:
        raise StrictWorkflowExecutionError("strict_execution_uncertain") from None


def _derived_identity(value: object) -> NodeInvocationIdentity:
    if type(value) is not dict:
        raise DerivedExecutionError()
    try:
        identity = NodeInvocationIdentity(
            execution_id=value["execution_id"],
            definition_id=value["definition_id"],
            definition_revision=value["definition_revision"],
            node_pointer=value["node_pointer"],
            iteration_vector=tuple(value["iteration_vector"]),
            invocation_id=value["invocation_id"],
            ordinal=value["ordinal"],
            scope=value["scope"],
        )
    except (KeyError, TypeError, ValueError):
        raise DerivedExecutionError() from None
    if (
        type(identity.execution_id) is not str
        or type(identity.definition_id) is not str
        or type(identity.definition_revision) is not int
        or type(identity.node_pointer) is not str
        or type(identity.invocation_id) is not str
        or type(identity.ordinal) is not int
        or type(identity.scope) is not str
        or any(type(index) is not int or index < 0 for index in identity.iteration_vector)
    ):
        raise DerivedExecutionError()
    return identity


def _derived_execution_checkpoint_hook(
    expected_replays: dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]],
    plan_items: dict[str, dict[str, Any]],
    expected_control: dict[str, str | None],
    planned_records: dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]],
    mutation_for_checkpoint: Callable[[Mapping[str, Any]], dict[str, Any] | None],
) -> Callable[[str, Mapping[str, Any]], None]:
    def verify(phase: str, payload: Mapping[str, Any]) -> None:
        pointer = payload.get("node_pointer")
        if type(pointer) is not str:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        replay = expected_replays.get(pointer)
        if replay is not None:
            record = replay[0] if phase == "PRE" else replay[1]
            _verify_derived_checkpoint_payload(
                payload,
                record,
                phase,
                actual_mutation=mutation_for_checkpoint(payload) if phase == "POST" else None,
            )
        item = plan_items.get(pointer)
        if item is None:
            return
        planned = planned_records.get(pointer)
        if planned is not None:
            record = planned[0] if phase == "PRE" else planned[1]
            _verify_derived_checkpoint_payload(
                payload,
                record,
                phase,
                allow_output_pin_change=(
                    phase == "POST" and item.get("_output_pin_changed") is True
                ),
                allow_context_pin_change=(
                    phase == "POST" and item.get("_allow_context_pin_change") is True
                ),
                preserve_operation_phase=item.get("_preserve_operation_phase") is True,
                actual_mutation=mutation_for_checkpoint(payload) if phase == "POST" else None,
                allow_terminal_boundary_change=(
                    phase == "POST" and expected_control.get(pointer) is None
                ),
            )
        if phase == "PRE":
            planned_input = item.get("input")
            if type(planned_input) is dict and planned_input.get("source") in {
                "explicit",
                "PIN",
                "inherited",
            }:
                _verify_planned_value(payload.get("effective_input"), planned_input)
        elif phase == "POST" and item.get("action") in {"reuse", "skip_candidate"}:
            output = item.get("output")
            if type(output) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            _verify_planned_value(payload.get("effective_output"), output)
        if phase == "POST":
            control = payload.get("control")
            next_position = payload.get("next_position")
            expected_next = expected_control[pointer]
            if (
                type(control) is not dict
                or control.get("branch") != "continue"
                or type(next_position) is not dict
                or next_position.get("scope_terminal") is not (expected_next is None)
                or next_position.get("node_pointer") != expected_next
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")

    return verify


def _derived_overlay_checkpoint_hook(
    execution: dict[str, Any],
    source_records: dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]],
    task_map: dict[str, tuple[str, str, dict[str, Any]]],
    mutation_for_checkpoint: Callable[[Mapping[str, Any]], dict[str, Any] | None],
) -> Callable[[str, Mapping[str, Any]], None]:
    prefix: dict[
        tuple[str, str, tuple[int, ...], int],
        tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord],
    ] = {}
    for reference in execution["replay_prefix"]:
        identity = _derived_identity(reference["identity"])
        records = source_records.get(_identity_key(identity))
        if records is None or records[1] is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        prefix[_derived_position(identity)] = (records[0], records[1])

    plan_items: dict[tuple[str, str, tuple[int, ...], int], dict[str, Any]] = {}
    planned_records: dict[
        tuple[str, str, tuple[int, ...], int],
        tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None],
    ] = {}
    for item in execution["plan"]["items"]:
        identity = _derived_identity(item["identity"])
        position = _derived_position(identity)
        records = source_records.get(_identity_key(identity))
        if records is None or position in plan_items:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        plan_items[position] = item
        planned_records[position] = records
    end_identity = _derived_identity(execution["plan"]["items"][-1]["identity"])

    def verify(phase: str, payload: Mapping[str, Any]) -> None:
        position = _derived_payload_position(payload)
        if position is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        prefix_records = prefix.get(position)
        if prefix_records is not None:
            record = prefix_records[0] if phase == "PRE" else prefix_records[1]
            pointer = position[0]
            task = task_map.get(pointer)
            is_control_ancestor = (
                phase == "POST"
                and task is not None
                and task[1] in {"do", "for"}
                and end_identity.node_pointer.startswith(pointer + "/do/")
                and end_identity.iteration_vector[: len(record.invocation.iteration_vector)]
                == record.invocation.iteration_vector
            )
            if is_control_ancestor:
                _verify_derived_control_prefix_post(payload, record)
            else:
                _verify_derived_checkpoint_payload(
                    payload,
                    record,
                    phase,
                    actual_mutation=(mutation_for_checkpoint(payload) if phase == "POST" else None),
                )
            return

        item = plan_items.get(position)
        records = planned_records.get(position)
        if item is None or records is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        task_kind = item.get("task_kind")
        action = item.get("action")
        control_kind = task_kind in {
            "switch",
            "for",
            "do",
            "codexbridge-loop-control",
        }
        requires_post = control_kind or action in {"reuse", "skip_candidate"}
        source_record = records[0] if phase == "PRE" else records[1]
        if requires_post and source_record is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")

        output_pin_changed = False
        output = item.get("output")
        if (
            action == "skip_candidate"
            and type(output) is dict
            and output.get("source") == "PIN"
            and records[1] is not None
            and records[1].effective_output is not None
            and records[1].effective_output.present
        ):
            output_pin_changed = canonical_json(output.get("value")) != canonical_json(
                records[1].effective_output.value
            )
        preserve_operation_phase = (
            records[1] is not None
            and records[1].variables.present
            and type(records[1].variables.value) is dict
            and "durable_mutation" in records[1].variables.value
        )
        if action in {"reuse", "skip_candidate"} or control_kind:
            assert source_record is not None
            _verify_derived_checkpoint_payload(
                payload,
                source_record,
                phase,
                allow_output_pin_change=(phase == "POST" and output_pin_changed),
                allow_context_pin_change=(
                    phase == "POST"
                    and output_pin_changed
                    and _derived_identity(item["identity"]).node_pointer in task_map
                    and "export" in task_map[_derived_identity(item["identity"]).node_pointer][2]
                ),
                preserve_operation_phase=preserve_operation_phase,
                actual_mutation=mutation_for_checkpoint(payload) if phase == "POST" else None,
            )

        if phase == "PRE":
            planned_input = item.get("input")
            if type(planned_input) is dict and planned_input.get("source") in {
                "explicit",
                "PIN",
                "inherited",
            }:
                _verify_planned_value(payload.get("effective_input"), planned_input)
        elif phase == "POST" and action in {"reuse", "skip_candidate"}:
            if type(output) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            _verify_planned_value(payload.get("effective_output"), output)

    return verify


def _verify_derived_control_prefix_post(
    payload: Mapping[str, Any],
    record: ExecutionCheckpointRecord,
) -> None:
    identity = record.invocation
    stored = record.control.state
    actual = payload.get("control")
    if (
        record.kind != "POST"
        or not record.control.present
        or type(stored) is not dict
        or type(actual) is not dict
        or payload.get("node_pointer") != identity.node_pointer
        or payload.get("iteration_vector") != list(identity.iteration_vector)
        or payload.get("scope") != identity.scope
        or payload.get("ordinal") != identity.ordinal
        or payload.get("control_version") != record.control.version
        or type(payload.get("variables")) is not dict
        or any(
            actual.get(name) != stored.get(name)
            for name in (
                "scope",
                "scope_node_pointer",
                "task_index",
                "node_pointer",
                "task_ordinal",
                "branch",
            )
        )
        or record.next_position is None
        or not record.next_position.present
        or canonical_json(payload.get("next_position"))
        != canonical_json(record.next_position.value)
        or canonical_json(actual.get("next_position")) != canonical_json(record.next_position.value)
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")


def _derived_position(
    identity: NodeInvocationIdentity,
) -> tuple[str, str, tuple[int, ...], int]:
    return (
        identity.node_pointer,
        identity.scope,
        identity.iteration_vector,
        identity.ordinal,
    )


def _derived_payload_position(
    payload: Mapping[str, Any],
) -> tuple[str, str, tuple[int, ...], int] | None:
    pointer = payload.get("node_pointer")
    scope = payload.get("scope")
    vector = payload.get("iteration_vector")
    ordinal = payload.get("ordinal")
    if (
        type(pointer) is not str
        or type(scope) is not str
        or type(vector) is not list
        or any(type(index) is not int or index < 0 for index in vector)
        or type(ordinal) is not int
        or ordinal < 0
    ):
        return None
    return pointer, scope, tuple(vector), ordinal


def _verify_derived_checkpoint_payload(
    payload: Mapping[str, Any],
    record: ExecutionCheckpointRecord,
    phase: str,
    *,
    allow_output_pin_change: bool = False,
    allow_context_pin_change: bool = False,
    preserve_operation_phase: bool = False,
    actual_mutation: dict[str, Any] | None = None,
    allow_terminal_boundary_change: bool = False,
) -> None:
    invocation = record.invocation
    if (
        (phase == "PRE" and record.kind != "PRE")
        or (phase == "POST" and record.kind != "POST")
        or payload.get("node_pointer") != invocation.node_pointer
        or payload.get("iteration_vector") != list(invocation.iteration_vector)
        or payload.get("scope") != invocation.scope
        or payload.get("control_version") != record.control.version
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    stored_variables = record.variables.value
    actual_variables = payload.get("variables")
    if type(stored_variables) is not dict or type(actual_variables) is not dict:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    for name in ("scope", "input"):
        if name in stored_variables and (
            name not in actual_variables
            or canonical_json(actual_variables[name]) != canonical_json(stored_variables[name])
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
    for name, allow_change in (
        ("context", allow_context_pin_change),
        ("output", allow_output_pin_change),
    ):
        if (
            name in stored_variables
            and not allow_change
            and (
                name not in actual_variables
                or canonical_json(actual_variables[name]) != canonical_json(stored_variables[name])
            )
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
    actual_control = payload.get("control")
    if canonical_json(actual_control) != canonical_json(record.control.state):
        if not allow_terminal_boundary_change or not _terminal_boundary_matches(
            record.control.state, actual_control, payload.get("next_position")
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
    if phase == "POST":
        _verify_derived_post_variables(
            stored_variables,
            actual_variables,
            allow_output_pin_change=allow_output_pin_change,
            allow_context_pin_change=allow_context_pin_change,
            preserve_operation_phase=preserve_operation_phase,
            actual_mutation=actual_mutation,
        )
    if phase == "PRE":
        if (
            record.effective_input is None
            or not record.effective_input.present
            or canonical_json(payload.get("effective_input"))
            != canonical_json(record.effective_input.value)
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
    elif phase == "POST":
        if (
            (
                not allow_output_pin_change
                and (
                    record.effective_output is None
                    or not record.effective_output.present
                    or canonical_json(payload.get("effective_output"))
                    != canonical_json(record.effective_output.value)
                )
            )
            or record.next_position is None
            or not record.next_position.present
            or (
                not allow_terminal_boundary_change
                and canonical_json(payload.get("next_position"))
                != canonical_json(record.next_position.value)
            )
            or (
                allow_terminal_boundary_change
                and not _terminal_position_matches(
                    record.next_position.value, payload.get("next_position")
                )
            )
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")


def _terminal_boundary_matches(
    stored_control: object,
    actual_control: object,
    actual_next_position: object,
) -> bool:
    if type(stored_control) is not dict or type(actual_control) is not dict:
        return False
    if {key: value for key, value in stored_control.items() if key != "next_position"} != {
        key: value for key, value in actual_control.items() if key != "next_position"
    }:
        return False
    return _terminal_position_matches(
        stored_control.get("next_position"), actual_control.get("next_position")
    ) and canonical_json(actual_control.get("next_position")) == canonical_json(
        actual_next_position
    )


def _terminal_position_matches(stored_position: object, actual_position: object) -> bool:
    if type(stored_position) is not dict or type(actual_position) is not dict:
        return False
    if stored_position.get("scope_terminal") is True:
        return canonical_json(stored_position) == canonical_json(actual_position)
    return (
        set(actual_position)
        == {"scope_node_pointer", "task_index", "node_pointer", "scope_terminal"}
        and actual_position.get("scope_node_pointer") == stored_position.get("scope_node_pointer")
        and actual_position.get("task_index") is None
        and actual_position.get("node_pointer") is None
        and actual_position.get("scope_terminal") is True
    )


def _verify_derived_post_variables(
    stored: Mapping[str, Any],
    actual: Mapping[str, Any],
    *,
    allow_output_pin_change: bool,
    allow_context_pin_change: bool,
    preserve_operation_phase: bool,
    actual_mutation: dict[str, Any] | None,
) -> None:
    stored_mutation = stored.get("durable_mutation")
    if stored_mutation is None:
        if actual_mutation is not None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
    elif (
        type(stored_mutation) is not dict
        or type(actual_mutation) is not dict
        or {key: value for key, value in stored_mutation.items() if key != "execution_key"}
        != {key: value for key, value in actual_mutation.items() if key != "execution_key"}
        or type(actual_mutation.get("execution_key")) is not str
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")

    stored_phases = stored.get("phases", {})
    actual_phases = actual.get("phases", {})
    if type(stored_phases) is not dict or type(actual_phases) is not dict:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")
    for phase_name in ("export", "operation") if preserve_operation_phase else ("export",):
        stored_present = phase_name in stored_phases
        actual_present = phase_name in actual_phases
        if stored_present != actual_present:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        if not stored_present:
            continue
        stored_phase = stored_phases[phase_name]
        actual_phase = actual_phases[phase_name]
        if phase_name == "export" and allow_output_pin_change:
            if type(stored_phase) is not dict or type(actual_phase) is not dict:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            stored_phase = {key: value for key, value in stored_phase.items() if key != "output"}
            actual_phase = {key: value for key, value in actual_phase.items() if key != "output"}
        if canonical_json(stored_phase) != canonical_json(actual_phase):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")

    if allow_context_pin_change and "export" not in stored_phases:
        raise StrictWorkflowExecutionError("strict_execution_uncertain")


def _verify_planned_value(actual: object, planned: Mapping[str, Any]) -> None:
    if (
        planned.get("present") is not True
        or "value" not in planned
        or canonical_json(actual) != canonical_json(planned["value"])
    ):
        raise StrictWorkflowExecutionError("strict_execution_uncertain")


def _execute_verified_run(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    *,
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    execution_mode: str = "isolated",
) -> dict[str, Any]:
    try:
        definition = adapter.pinned_definition
        if definition is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        if execution_mode not in {"isolated", "authorized_codex", "authorized_agent"}:
            raise StrictWorkflowExecutionError("strict_execution_mode_invalid")
        identity = adapter.checkpoint_identity
        state_root = str(Path(state_root).resolve(strict=True))
        run_id = str(run_id)
        roots = list(allowed_roots)
        manifest = adapter._verified_manifest
        derived_execution: dict[str, Any] | None = None
        if manifest is not None and manifest.derived_execution_sha256 is not None:
            derived_execution = _load_verified_derived_execution(
                state_root=state_root,
                run_id=run_id,
                allowed_roots=roots,
                manifest=manifest,
                definition=definition,
            )
        strict_task_map = _strict_task_map(
            definition,
            execution_mode=execution_mode,
            derived_replay=derived_execution is not None,
        )
        if derived_execution is None:
            validate_workflow(
                definition,
                codex_job_live=execution_mode == "authorized_codex",
                max_live_codex_jobs=adapter.max_live_codex_jobs,
                strict_contract=adapter.compiled_contract,
            )
        else:
            _validate_workflow_for_d6(
                definition,
                codex_job_live=execution_mode == "authorized_codex",
                max_live_codex_jobs=adapter.max_live_codex_jobs,
                strict_contract=adapter.compiled_contract,
            )
        debug_boundary = None
        if manifest is not None and derived_execution is None:
            debug_boundary = open_debug_boundary_if_enabled(
                Path(state_root) / run_id,
                _execution_checkpoint_binding(manifest),
                target_workflow_id=manifest.workflow_id,
                current_workflow_id=DBOS.workflow_id,
                checkpoint_invocation_domain="codexbridge.strict-v2-ped-invocation.v1",
            )
        execution_checkpoint_store: ExecutionCheckpointStore | None = None
        if (
            adapter._scope_plan is None
            and manifest is not None
            and not definition_has_d6_runtime_call(definition)
        ):
            try:
                execution_checkpoint_store = ExecutionCheckpointStore.open_existing(
                    Path(state_root) / run_id,
                    _execution_checkpoint_binding(manifest),
                )
            except Exception:
                _execution_checkpoint_diagnostic_sink(
                    Path(state_root) / run_id,
                    manifest,
                )()

        def checkpoint_unavailable(
            node_id: str | None = None,
            iteration_vector: tuple[int, ...] | None = None,
        ) -> None:
            if manifest is None:
                return
            _execution_checkpoint_diagnostic_sink(
                Path(state_root) / run_id,
                manifest,
                node_pointer=node_id,
                iteration_vector=iteration_vector,
            )()

        checkpoint_recorder = (
            _ExecutionCheckpointRecorder(
                Path(state_root) / run_id,
                manifest,
                execution_checkpoint_store,
            )
            if manifest is not None and execution_checkpoint_store is not None
            else None
        )

        def add_checkpoint_evidence(
            node_id: str,
            iteration_vector: tuple[int, ...],
            evidence: EvidenceReference,
        ) -> None:
            if checkpoint_recorder is not None:
                checkpoint_recorder.add_evidence(node_id, iteration_vector, evidence)

        def execution_checkpoint_hook(phase: str, payload: Mapping[str, Any]) -> bool:
            return checkpoint_recorder.record(phase, payload) if checkpoint_recorder else False

        run_definition = definition
        execution_task_map = strict_task_map
        derived_plan_hook: Callable[[str, Mapping[str, Any]], None] | None = None
        derived_overlay: dict[tuple[str, str, tuple[int, ...], int], dict[str, Any]] | None = None
        derived_end: tuple[str, str, tuple[int, ...], int] | None = None
        if derived_execution is not None:
            (
                run_definition,
                expected_replays,
                plan_items,
                expected_control,
                planned_records,
                derived_overlay,
                derived_end,
                derived_source_records,
            ) = _project_verified_derived_execution(
                state_root=state_root,
                allowed_roots=roots,
                execution=derived_execution,
                definition=definition,
            )
            if derived_overlay is None:
                execution_task_map = _strict_task_map(
                    run_definition,
                    execution_mode=execution_mode,
                )

            def mutation_for_checkpoint(payload: Mapping[str, Any]) -> dict[str, Any] | None:
                if checkpoint_recorder is None:
                    return None
                return checkpoint_recorder.variable_mutation_for(payload)

            if derived_overlay is not None:
                derived_plan_hook = _derived_overlay_checkpoint_hook(
                    derived_execution,
                    derived_source_records,
                    execution_task_map,
                    mutation_for_checkpoint,
                )
            else:
                derived_plan_hook = _derived_execution_checkpoint_hook(
                    expected_replays,
                    plan_items,
                    expected_control,
                    planned_records,
                    mutation_for_checkpoint,
                )

        def projection_provider(
            phase: str, node_id: str, iteration_vector: tuple[int, ...], phase_id: str
        ) -> Mapping[str, Any]:
            checkpoint = _projection_step(phase_id)(
                state_root,
                run_id,
                roots,
                identity,
                phase,
                node_id,
                list(iteration_vector),
                phase_id,
            )
            checkpoint = _validate_envelope(
                checkpoint,
                expected_fields={
                    "checkpoint_version",
                    "kind",
                    "binding_identity",
                    "phase_id",
                    "phase",
                    "node_id",
                    "iteration_vector",
                    "projection",
                },
                expected_kind="phase_projection",
                expected_identity=identity,
            )
            if (
                checkpoint["phase_id"] != phase_id
                or checkpoint["phase"] != phase
                or checkpoint["node_id"] != node_id
                or checkpoint["iteration_vector"] != list(iteration_vector)
                or type(checkpoint["projection"]) is not dict
            ):
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            add_checkpoint_evidence(
                node_id,
                iteration_vector,
                EvidenceReference(
                    "dbos-step",
                    {
                        "step_name": _step_name("phase-projection", phase_id),
                        "phase_id": phase_id,
                        "node_pointer": node_id,
                        "iteration_vector": list(iteration_vector),
                    },
                    sha256_json(checkpoint),
                ),
            )
            return checkpoint["projection"]

        def prepare_provider(
            arguments: Mapping[str, Any], node_id: str, iteration_vector: tuple[int, ...]
        ) -> PreparedStrictVariableMutation:
            try:
                detached_arguments = parse_strict_json(canonical_json(dict(arguments)))
                arguments_digest = hashlib.sha256(
                    canonical_json(detached_arguments).encode("utf-8")
                ).hexdigest()
                step_identity = f"{node_id}:{canonical_json(list(iteration_vector))}"
                checkpoint = _prepare_mutation_step(step_identity)(
                    state_root,
                    run_id,
                    roots,
                    identity,
                    detached_arguments,
                    node_id,
                    list(iteration_vector),
                    arguments_digest,
                )
                checkpoint = _validate_envelope(
                    checkpoint,
                    expected_fields={
                        "checkpoint_version",
                        "kind",
                        "binding_identity",
                        "node_id",
                        "iteration_vector",
                        "evaluated_arguments_sha256",
                        "prepared",
                    },
                    expected_kind="prepared_variable_mutation",
                    expected_identity=identity,
                )
                if (
                    checkpoint["node_id"] != node_id
                    or checkpoint["iteration_vector"] != list(iteration_vector)
                    or checkpoint["evaluated_arguments_sha256"] != arguments_digest
                    or type(checkpoint["prepared"]) is not dict
                ):
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                return adapter.restore_prepared_mutation(
                    checkpoint["prepared"],
                    node_id=node_id,
                    iteration_vector=iteration_vector,
                    evaluated_arguments_sha256=arguments_digest,
                )
            except Exception as error:
                raise _safe_execution_error(error) from None

        def apply_provider(prepared: PreparedStrictVariableMutation) -> dict[str, Any]:
            try:
                payload = adapter.serialize_prepared_mutation(prepared)
                node_id = prepared.context.node_path
                iteration_vector = tuple(prepared.context.iteration_vector)
                execution_key = str(payload["execution_key"])
                checkpoint = _apply_mutation_step(execution_key)(
                    state_root,
                    run_id,
                    roots,
                    identity,
                    payload,
                    node_id,
                    list(iteration_vector),
                    execution_key,
                )
                checkpoint = _validate_envelope(
                    checkpoint,
                    expected_fields={
                        "checkpoint_version",
                        "kind",
                        "binding_identity",
                        "node_id",
                        "iteration_vector",
                        "execution_key",
                        "result",
                    },
                    expected_kind="applied_variable_mutation",
                    expected_identity=identity,
                )
                if (
                    checkpoint["node_id"] != node_id
                    or checkpoint["iteration_vector"] != list(iteration_vector)
                    or checkpoint["execution_key"] != execution_key
                    or type(checkpoint["result"]) is not dict
                ):
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                # Re-read the I4 historical execution record even when DBOS returned
                # an existing checkpoint; this validates it without using latest state.
                historical = adapter.verify_historical_prepared_readonly(prepared)
                if canonical_json(historical) != canonical_json(checkpoint["result"]):
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                if checkpoint_recorder is not None:
                    checkpoint_recorder.set_variable_mutation(
                        node_id,
                        iteration_vector,
                        {
                            "execution_key": execution_key,
                            "declaration_id": prepared.declaration_id,
                            "operation": prepared.operation,
                            "evaluated_arguments_sha256": prepared.evaluated_arguments_sha256,
                            "after": historical,
                        },
                    )
                add_checkpoint_evidence(
                    node_id,
                    iteration_vector,
                    EvidenceReference(
                        "dbos-step",
                        {
                            "step_name": _step_name("variable-apply", execution_key),
                            "execution_key": execution_key,
                            "node_pointer": node_id,
                            "iteration_vector": list(iteration_vector),
                        },
                        sha256_json(checkpoint),
                    ),
                )
                add_checkpoint_evidence(
                    node_id,
                    iteration_vector,
                    EvidenceReference(
                        "variable-mutation",
                        {
                            "execution_key": execution_key,
                            "node_pointer": node_id,
                            "iteration_vector": list(iteration_vector),
                            "declaration_id": prepared.declaration_id,
                            "operation": prepared.operation,
                            "evaluated_arguments_sha256": prepared.evaluated_arguments_sha256,
                        },
                        sha256_json(historical),
                    ),
                )
                return historical
            except Exception as error:
                raise _safe_execution_error(error) from None

        def task_provider(
            task_identity: str,
            _task_name: str,
            _operation: str,
            _task_spec: dict[str, Any],
            input_data: Any,
            variables: dict[str, Any],
            node_id: str,
            iteration_vector: tuple[int, ...],
        ) -> Any:
            try:
                if _operation == "call" and _task_spec.get("call") == "codexbridge-agent":
                    if execution_mode != "authorized_agent":
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    if os.environ.get("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED") != "1":
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    port_text = os.environ.get("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "")
                    if not port_text.isascii() or not port_text.isdigit():
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    port = int(port_text)
                    if not 1 <= port <= 65535:
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    manifest = adapter._verified_manifest
                    pinned_definition = adapter.pinned_definition
                    if manifest is None or pinned_definition is None:
                        raise StrictWorkflowExecutionError("strict_execution_uncertain")
                    provider, registry, context = build_codex_agent_runtime(
                        port=port,
                        allowed_roots=tuple(roots),
                        workspace_root=manifest.workspace_root,
                    )
                    validate_pinned_agent_definition(pinned_definition, registry)
                    ledger = open_agent_ledger_for_manifest(
                        Path(state_root) / run_id,
                        manifest,
                        expected_port=port,
                    )
                    step_identity = f"{node_id}:{canonical_json(list(iteration_vector))}"
                    checkpoint = _prepare_agent_request_step(step_identity)(
                        state_root,
                        run_id,
                        roots,
                        identity,
                        port,
                        node_id,
                        list(iteration_vector),
                        _task_name,
                        _task_spec,
                        input_data,
                        variables,
                    )
                    checkpoint = _validate_envelope(
                        checkpoint,
                        expected_fields={
                            "checkpoint_version",
                            "kind",
                            "binding_identity",
                            "node_id",
                            "iteration_vector",
                            "task_name",
                            "input_sha256",
                            "variables_sha256",
                            "invocation_id",
                            "request_json",
                            "error_code",
                        },
                        expected_kind="agent_request_preparation",
                        expected_identity=identity,
                    )
                    if (
                        checkpoint["node_id"] != node_id
                        or checkpoint["iteration_vector"] != list(iteration_vector)
                        or checkpoint["task_name"] != _task_name
                        or checkpoint["input_sha256"] != sha256_json(input_data)
                        or checkpoint["variables_sha256"] != sha256_json(variables)
                        or checkpoint["invocation_id"]
                        != ledger.invocation_id_for(node_id, list(iteration_vector))
                    ):
                        raise StrictWorkflowExecutionError("strict_execution_uncertain")
                    add_checkpoint_evidence(
                        node_id,
                        iteration_vector,
                        EvidenceReference(
                            "dbos-step",
                            {
                                "step_name": _step_name("agent-request-prepare", step_identity),
                                "node_pointer": node_id,
                                "iteration_vector": list(iteration_vector),
                                "invocation_id": checkpoint["invocation_id"],
                            },
                            sha256_json(checkpoint),
                        ),
                    )
                    if checkpoint["error_code"] is not None:
                        if (
                            checkpoint["request_json"] is not None
                            or ledger.get_invocation_for_node(node_id, list(iteration_vector))
                            is not None
                        ):
                            raise StrictWorkflowExecutionError("strict_execution_uncertain")
                        wire = _task_spec.get("with")
                        operation = (
                            wire.get("operation", "invoke") if type(wire) is dict else "invoke"
                        )
                        return _agent_preparation_error_result(
                            checkpoint["invocation_id"],
                            operation,
                            checkpoint["error_code"],
                        )
                    agent_result = _execute_prepared_agent_invocation(
                        ledger,
                        provider,
                        context,
                        checkpoint["request_json"],
                        node_id=node_id,
                        iteration_vector=list(iteration_vector),
                        definition_sha256=manifest.source_sha256,
                        input_data=input_data,
                        variables=variables,
                        workflow_state_root=Path(state_root),
                        diagnostic_sink=_agent_node_diagnostic_sink(
                            Path(state_root) / run_id,
                            strict_v2_execution_identity(manifest),
                            node_id=node_id,
                            task_name=_task_name,
                            iteration_vector=list(iteration_vector),
                        ),
                    )
                    try:
                        agent_record = ledger.get_invocation_for_node(
                            node_id,
                            list(iteration_vector),
                        )
                        if agent_record is not None:
                            agent_identity = {
                                "invocation_id": agent_record.invocation_id,
                                "node_pointer": node_id,
                                "iteration_vector": list(iteration_vector),
                            }
                            add_checkpoint_evidence(
                                node_id,
                                iteration_vector,
                                EvidenceReference(
                                    "agent-request",
                                    agent_identity,
                                    agent_record.request_sha256,
                                ),
                            )
                            if agent_record.dispatch_receipt_sha256 is not None:
                                add_checkpoint_evidence(
                                    node_id,
                                    iteration_vector,
                                    EvidenceReference(
                                        "agent-dispatch-receipt",
                                        {
                                            **agent_identity,
                                            "dispatch_state": agent_record.dispatch_state,
                                        },
                                        agent_record.dispatch_receipt_sha256,
                                    ),
                                )
                            if agent_record.result_sha256 is not None:
                                add_checkpoint_evidence(
                                    node_id,
                                    iteration_vector,
                                    EvidenceReference(
                                        "agent-result",
                                        {
                                            **agent_identity,
                                            "dispatch_state": agent_record.dispatch_state,
                                        },
                                        agent_record.result_sha256,
                                    ),
                                )
                    except Exception:
                        checkpoint_unavailable(node_id, iteration_vector)
                    return agent_result
                if _operation == "call" and _task_spec.get("call") == "codex-job":
                    if execution_mode != "authorized_codex":
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    port_text = os.environ.get("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "")
                    if not port_text.isascii() or not port_text.isdigit():
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    port = int(port_text)
                    if not 1 <= port <= 65535:
                        raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                    manifest = adapter._verified_manifest
                    if manifest is None:
                        raise StrictWorkflowExecutionError("strict_execution_uncertain")
                    codex_job_request = compute_codex_job_request(
                        _task_spec,
                        input_data,
                        variables,
                        max_live_codex_jobs=adapter.max_live_codex_jobs,
                        strict_contract=adapter.compiled_contract,
                    )
                    from .worker import _run_durable_codex_job

                    return _run_durable_codex_job(
                        identity=task_identity,
                        task_name=_task_name,
                        operation=_operation,
                        task_input=input_data,
                        variables=variables,
                        request=codex_job_request,
                        definition_sha256=manifest.source_sha256,
                        trace_path=str(Path(state_root) / run_id / "task-events.jsonl"),
                        control={
                            "max_live_codex_jobs": adapter.max_live_codex_jobs,
                            "codex_bridge_port": port,
                            "codex_job_max_polls": 600,
                            "codex_job_poll_interval_seconds": 0.2,
                            "workspace_root": manifest.workspace_root,
                            "allowed_roots": roots,
                        },
                    )
                if _operation == "call" and _task_spec.get("call") != "codexbridge-variable":
                    raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                step_identity = f"{node_id}:{canonical_json(list(iteration_vector))}"
                step = _task_action_step(step_identity)
                if derived_execution is None:
                    checkpoint = step(
                        state_root,
                        run_id,
                        roots,
                        identity,
                        node_id,
                        list(iteration_vector),
                        input_data,
                        variables,
                    )
                else:
                    checkpoint = step(
                        state_root,
                        run_id,
                        roots,
                        identity,
                        node_id,
                        list(iteration_vector),
                        input_data,
                        variables,
                        {
                            "task_name": _task_name,
                            "operation": _operation,
                            "task_spec": _task_spec,
                        },
                    )
                checkpoint = _validate_envelope(
                    checkpoint,
                    expected_fields={
                        "checkpoint_version",
                        "kind",
                        "binding_identity",
                        "input_sha256",
                        "variables_sha256",
                        "node_id",
                        "iteration_vector",
                        "task_name",
                        "operation",
                        "result",
                    },
                    expected_kind="pure_task_action",
                    expected_identity=identity,
                    expected_version=2,
                )
                pinned_task = execution_task_map.get(node_id)
                expected_task = (
                    (_task_name, _operation)
                    if derived_execution is not None
                    else (pinned_task[0], pinned_task[1])
                    if pinned_task is not None
                    else None
                )
                if (
                    checkpoint["checkpoint_version"] != 2
                    or checkpoint["input_sha256"] != sha256_json(input_data)
                    or checkpoint["variables_sha256"] != sha256_json(variables)
                    or checkpoint["node_id"] != node_id
                    or checkpoint["iteration_vector"] != list(iteration_vector)
                    or expected_task is None
                    or checkpoint["task_name"] != expected_task[0]
                    or checkpoint["operation"] != expected_task[1]
                ):
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                add_checkpoint_evidence(
                    node_id,
                    iteration_vector,
                    EvidenceReference(
                        "dbos-step",
                        {
                            "step_name": _step_name("pure-task", step_identity),
                            "node_pointer": node_id,
                            "iteration_vector": list(iteration_vector),
                            "task_name": checkpoint["task_name"],
                            "operation": checkpoint["operation"],
                        },
                        sha256_json(checkpoint),
                    ),
                )
                return checkpoint["result"]
            except Exception as error:
                raise _safe_execution_error(error) from None

        adapter.configure_durable_hooks(
            projection_provider=projection_provider,
            prepare_provider=prepare_provider,
            apply_provider=apply_provider,
            task_provider=task_provider,
        )
        result = Interpreter(
            definition,
            max_tasks=adapter.max_tasks,
            codex_job_live=execution_mode == "authorized_codex",
            max_live_codex_jobs=adapter.max_live_codex_jobs,
            strict_variable_runtime=adapter,
            execution_checkpoint_hook=(
                execution_checkpoint_hook if execution_checkpoint_store is not None else None
            ),
            debug_boundary_hook=(None if debug_boundary is None else debug_boundary.before_node),
            _execution_definition=run_definition,
            _partial_output=derived_execution is not None,
            _execution_plan_hook=derived_plan_hook,
            _derived_execution_overlay=derived_overlay,
            _derived_execution_end=derived_end,
        ).run(adapter.normalized_input())
        if derived_execution is not None:
            result_value: Any = {
                "partial": True,
                "mode": derived_execution["mode"],
                "source_run_id": derived_execution["source"]["run_id"],
                "plan_digest": derived_execution["plan_digest"],
                "output": result,
            }
        else:
            result_value = _validated_output(adapter.compiled_contract, result)
        return {
            "format_version": 1,
            "status": "succeeded",
            "reason_code": None,
            "run_id": run_id,
            "workflow_id": identity["workflow_id"],
            "binding": identity,
            "result": result_value,
        }
    except Exception as error:
        raise _safe_execution_error(error) from None


def _execute_verified_d5_run(
    adapter: StrictWorkflowVariableRuntimeAdapter,
    *,
    state_root: str,
    run_id: str,
    allowed_roots: list[str],
    d5_agent_mode: bool = False,
) -> dict[str, Any]:
    try:
        definition = adapter.pinned_definition
        plan = adapter._scope_plan
        if definition is None or plan is None or not plan.is_d5_revision:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        manifest = adapter._verified_manifest
        derived_execution_sha256 = None if manifest is None else manifest.derived_execution_sha256
        derived_execution: dict[str, Any] | None = None
        derived_overlay: dict[tuple[str, str, tuple[int, ...], int], dict[str, Any]] | None = None
        derived_end: tuple[str, str, tuple[int, ...], int] | None = None
        if manifest is not None and manifest.derived_execution_sha256 is not None:
            derived_execution = _load_verified_derived_execution(
                state_root=state_root,
                run_id=run_id,
                allowed_roots=allowed_roots,
                manifest=manifest,
                definition=definition,
            )
            projection = _project_verified_derived_execution(
                state_root=state_root,
                allowed_roots=allowed_roots,
                execution=derived_execution,
                definition=definition,
            )
            derived_overlay, derived_end = project_derived_execution_overlay(
                derived_execution,
                _pinned_task_map(definition),
                projection[7],
            )
        classification = classify_task_tree(definition, strict_contract=True)
        if d5_agent_mode:
            if (
                classification.kind is not StrictTaskTreeKind.STRICT_AGENT
                or adapter.max_live_codex_jobs != 1
            ):
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
            _strict_task_map(
                definition,
                execution_mode="authorized_agent",
                d5_plan=plan,
                d5_contract=adapter.compiled_contract,
                derived_replay=derived_execution is not None,
            )
            from .interpreter import _validate_d5_agent_validation_view
            from .structured_loops import normalize_structured_loop_validation_view

            validation_view, validation_contract = normalize_structured_loop_validation_view(
                definition,
                plan,
                adapter.compiled_contract,
            )
            _validate_d5_agent_validation_view(
                definition,
                plan,
                validation_view,
                adapter.compiled_contract,
                validation_contract,
            )
        else:
            if classification.kind is StrictTaskTreeKind.STRICT_AGENT:
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
            _strict_task_map(
                definition,
                execution_mode="isolated",
                d5_plan=plan,
                d5_contract=adapter.compiled_contract,
                derived_replay=derived_execution is not None,
            )
        identity = adapter.checkpoint_identity
        state_root = str(Path(state_root).resolve(strict=True))
        roots = list(allowed_roots)
        plan_sha256 = _d5_plan_sha256(adapter)
        run_directory = Path(state_root) / run_id
        debug_boundary = None
        if manifest is not None and derived_execution is None:
            debug_boundary = open_debug_boundary_if_enabled(
                run_directory,
                _execution_checkpoint_binding(manifest),
                target_workflow_id=manifest.workflow_id,
                current_workflow_id=DBOS.workflow_id,
                checkpoint_invocation_domain="codexbridge.strict-v2-ped-invocation.v1",
            )
        checkpoint_recorder: _ExecutionCheckpointRecorder | None = None
        if manifest is not None and not definition_has_d6_runtime_call(definition):
            try:
                store = ExecutionCheckpointStore.open_existing(
                    run_directory,
                    _execution_checkpoint_binding(manifest),
                )
                checkpoint_recorder = _ExecutionCheckpointRecorder(
                    run_directory,
                    manifest,
                    store,
                )
            except Exception:
                _execution_checkpoint_diagnostic_sink(run_directory, manifest)()

        def checkpoint_provider(action: str, *arguments: Any) -> Any:
            if action == "scoped_projection":
                phase, node_id, vector = arguments
                payload = {
                    "phase": phase,
                    "node_id": node_id,
                    "iteration_vector": list(vector),
                }
            elif action in {"frame_enter", "frame_close"}:
                node_id, frame_kind, phase, vector = arguments
                payload = {
                    "node_id": node_id,
                    "frame_kind": frame_kind,
                    "phase": phase,
                    "iteration_vector": list(vector),
                }
            elif action == "loop_entry":
                node_id, vector, input_data, variables = arguments
                payload = {
                    "node_id": node_id,
                    "iteration_vector": list(vector),
                    "input": input_data,
                    "variables": variables,
                }
            elif action == "condition":
                phase, node_id, vector, input_data, variables = arguments
                payload = {
                    "phase": phase,
                    "node_id": node_id,
                    "iteration_vector": list(vector),
                    "input": input_data,
                    "variables": variables,
                }
            elif action in {"iteration_start", "iteration_end", "loop_exit"}:
                node_id, vector, *details = arguments
                payload = {"node_id": node_id, "iteration_vector": list(vector)}
                if action != "iteration_start":
                    result, control, target = details
                    payload.update(
                        {
                            "result": result,
                            "control": control,
                            "target_loop_pointer": target,
                        }
                    )
            elif action == "task_action":
                (
                    task_identity,
                    task_name,
                    operation,
                    task_spec,
                    input_data,
                    variables,
                    node_id,
                    vector,
                    scope,
                    ordinal,
                ) = arguments
                payload = {
                    "task_identity": task_identity,
                    "task_name": task_name,
                    "operation": operation,
                    "task_spec": task_spec,
                    "input": input_data,
                    "variables": variables,
                    "node_id": node_id,
                    "iteration_vector": list(vector),
                    "scope": scope,
                    "ordinal": ordinal,
                    "derived_execution_sha256": derived_execution_sha256,
                }
            elif action == "agent_action":
                if not d5_agent_mode:
                    raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                (
                    task_identity,
                    task_name,
                    task_spec,
                    input_data,
                    variables,
                    node_id,
                    vector,
                ) = arguments
                if type(variables) is not dict:
                    raise StrictWorkflowExecutionError("strict_execution_uncertain")
                port_text = os.environ.get("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "")
                if not port_text.isascii() or not port_text.isdigit():
                    raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                port = int(port_text)
                if not 1 <= port <= 65535:
                    raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
                agent_result = _execute_d5_agent_action(
                    adapter,
                    state_root=state_root,
                    run_id=run_id,
                    allowed_roots=roots,
                    expected_identity=identity,
                    expected_plan_sha256=plan_sha256,
                    port=port,
                    task_identity=task_identity,
                    task_name=task_name,
                    task_spec=task_spec,
                    input_data=input_data,
                    variables=variables,
                    node_id=node_id,
                    iteration_vector=tuple(vector),
                )
                if checkpoint_recorder is not None:
                    try:
                        current_manifest = adapter._verified_manifest
                        if current_manifest is None:
                            raise StrictWorkflowExecutionError("strict_execution_uncertain")
                        ledger = open_agent_ledger_for_manifest(
                            run_directory,
                            current_manifest,
                            expected_port=port,
                        )
                        agent_record = ledger.get_invocation_for_node(node_id, list(vector))
                        if agent_record is not None:
                            agent_identity = {
                                "invocation_id": agent_record.invocation_id,
                                "node_pointer": node_id,
                                "iteration_vector": list(vector),
                            }
                            checkpoint_recorder.add_evidence(
                                node_id,
                                tuple(vector),
                                EvidenceReference(
                                    "agent-request",
                                    agent_identity,
                                    agent_record.request_sha256,
                                ),
                            )
                            if agent_record.dispatch_receipt_sha256 is not None:
                                checkpoint_recorder.add_evidence(
                                    node_id,
                                    tuple(vector),
                                    EvidenceReference(
                                        "agent-dispatch-receipt",
                                        {
                                            **agent_identity,
                                            "dispatch_state": agent_record.dispatch_state,
                                        },
                                        agent_record.dispatch_receipt_sha256,
                                    ),
                                )
                            if agent_record.result_sha256 is not None:
                                checkpoint_recorder.add_evidence(
                                    node_id,
                                    tuple(vector),
                                    EvidenceReference(
                                        "agent-result",
                                        {
                                            **agent_identity,
                                            "dispatch_state": agent_record.dispatch_state,
                                        },
                                        agent_record.result_sha256,
                                    ),
                                )
                    except Exception:
                        checkpoint_recorder.unavailable(node_id, tuple(vector))
                return agent_result
            elif action == "scoped_mutation":
                arguments_value, node_id, phase, vector = arguments

                def observe_verified_mutation(
                    execution_key: str,
                    prepared: PreparedStrictVariableMutation,
                    historical: dict[str, Any],
                ) -> None:
                    if checkpoint_recorder is None:
                        return
                    try:
                        mutation = {
                            "execution_key": execution_key,
                            "declaration_id": prepared.declaration_id,
                            "operation": prepared.operation,
                            "evaluated_arguments_sha256": prepared.evaluated_arguments_sha256,
                            "after": historical,
                        }
                        checkpoint_recorder.set_variable_mutation(
                            node_id,
                            tuple(vector),
                            mutation,
                        )
                        checkpoint_recorder.add_evidence(
                            node_id,
                            tuple(vector),
                            EvidenceReference(
                                "variable-mutation",
                                {
                                    "execution_key": execution_key,
                                    "declaration_id": prepared.declaration_id,
                                    "operation": prepared.operation,
                                    "node_pointer": node_id,
                                    "iteration_vector": list(vector),
                                },
                                sha256_json(mutation),
                            ),
                        )
                    except Exception:
                        checkpoint_recorder.unavailable(node_id, tuple(vector))

                return _execute_d5_scoped_mutation(
                    adapter,
                    state_root=state_root,
                    run_id=run_id,
                    roots=roots,
                    identity=identity,
                    plan_sha256=plan_sha256,
                    arguments=arguments_value,
                    node_id=node_id,
                    phase=phase,
                    iteration_vector=tuple(vector),
                    on_verified_mutation=observe_verified_mutation,
                )
            else:
                raise StrictWorkflowExecutionError("strict_execution_uncertain")
            result = _run_d5_checkpoint_step(
                state_root,
                run_id,
                roots,
                identity,
                plan_sha256,
                action,
                payload,
            )
            if checkpoint_recorder is not None:
                _record_verified_d5_checkpoint_evidence(
                    checkpoint_recorder,
                    action=action,
                    payload=payload,
                    result=result,
                    identity=identity,
                    plan_sha256=plan_sha256,
                )
            return result

        adapter.configure_d5_checkpoint_provider(checkpoint_provider)
        observation = None
        diagnostic_sink = None
        try:
            manifest = adapter._verified_manifest
            if manifest is not None:
                diagnostic_identity = strict_v2_execution_identity(manifest)
                observation = open_strict_v2_node_observation_attempt(
                    Path(state_root) / run_id,
                    execution_identity=diagnostic_identity,
                    max_tasks=adapter.max_tasks,
                )
                diagnostic_sink = workflow_diagnostic_sink(
                    Path(state_root) / run_id,
                    diagnostic_identity,
                )
        except Exception:
            observation = None
        diagnostic_observer = None
        if observation is not None:
            try:
                task_map = _pinned_task_map(definition)

                def observe(event: Any) -> None:
                    observation.observe(event)
                    if getattr(event, "event_type", None) != "task_failed":
                        return
                    try:
                        node_pointer = event.node_id
                        pinned = task_map.get(node_pointer) if type(node_pointer) is str else None
                        diagnostic: dict[str, Any] = {
                            "stage": "workflow_task",
                            "reason_code": "workflow_task_failed",
                            "source": "interpreter",
                        }
                        if type(node_pointer) is str:
                            diagnostic["node_pointer"] = node_pointer
                        if pinned is not None:
                            diagnostic["task_name"] = pinned[0]
                        vector = getattr(event, "iteration_vector", None)
                        if type(vector) is tuple:
                            diagnostic["iteration_vector"] = list(vector)
                        phase = getattr(event, "failure_phase", None)
                        if type(phase) is str:
                            diagnostic["failure_phase"] = phase
                        if diagnostic_sink is not None:
                            diagnostic_sink(diagnostic)
                    except Exception:
                        return

                diagnostic_observer = observe
            except Exception:
                diagnostic_observer = None
        try:
            result = Interpreter(
                definition,
                max_tasks=adapter.max_tasks,
                max_live_codex_jobs=adapter.max_live_codex_jobs,
                strict_variable_runtime=adapter,
                execution_checkpoint_hook=(
                    checkpoint_recorder.record if checkpoint_recorder is not None else None
                ),
                debug_boundary_hook=(
                    None if debug_boundary is None else debug_boundary.before_node
                ),
                _structured_loop_plan=plan,
                _partial_output=derived_execution is not None,
                _derived_execution_overlay=derived_overlay,
                _derived_execution_end=derived_end,
                _d6_observation_enabled=observation is not None,
                observer=(
                    None
                    if observation is None
                    else observation.observe
                    if diagnostic_observer is None
                    else diagnostic_observer
                ),
            ).run(adapter.normalized_input())
            try:
                if derived_execution is None:
                    result_value = _validated_output(adapter.compiled_contract, result)
                else:
                    result_value = {
                        "partial": True,
                        "mode": derived_execution["mode"],
                        "source_run_id": derived_execution["source"]["run_id"],
                        "plan_digest": derived_execution["plan_digest"],
                        "output": result,
                    }
            except Exception:
                if diagnostic_sink is not None:
                    diagnostic_sink(
                        {
                            "stage": "workflow_output",
                            "reason_code": "workflow_output_invalid",
                            "source": "workflow_output",
                        }
                    )
                raise
            if observation is not None:
                observation.attempt_returned()
            return {
                "format_version": 1,
                "status": "succeeded",
                "reason_code": None,
                "run_id": run_id,
                "workflow_id": identity["workflow_id"],
                "binding": identity,
                "result": result_value,
            }
        except BaseException:
            if observation is not None:
                observation.attempt_raised()
            raise
        finally:
            if observation is not None:
                observation.close()
    except Exception as error:
        raise _safe_execution_error(error) from None


@DBOS.workflow()
def _execute_d5_isolated_ows_workflow(
    run_id: str,
    state_root: str,
    allowed_roots: list[str],
) -> dict[str, Any]:
    """Execute one verified pure D5 run through the private SQLite DBOS path."""
    try:
        adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
            Path(state_root),
            run_id,
            allowed_roots=tuple(allowed_roots),
        )
        workflow_id = DBOS.workflow_id
        if (
            type(workflow_id) is not str
            or workflow_id != adapter.checkpoint_identity["workflow_id"]
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return _execute_verified_d5_run(
            adapter,
            state_root=state_root,
            run_id=run_id,
            allowed_roots=allowed_roots,
        )
    except Exception as error:
        raise _safe_execution_error(error) from None


@DBOS.workflow()
def _execute_d5_isolated_agent_ows_workflow(
    run_id: str,
    state_root: str,
    allowed_roots: list[str],
) -> dict[str, Any]:
    """Execute a verified isolated D5 Agent run through the existing ledger path."""
    try:
        adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
            Path(state_root),
            run_id,
            allowed_roots=tuple(allowed_roots),
        )
        workflow_id = DBOS.workflow_id
        if (
            type(workflow_id) is not str
            or workflow_id != adapter.checkpoint_identity["workflow_id"]
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        return _execute_verified_d5_run(
            adapter,
            state_root=state_root,
            run_id=run_id,
            allowed_roots=allowed_roots,
            d5_agent_mode=True,
        )
    except Exception as error:
        raise _safe_execution_error(error) from None


@DBOS.workflow()
def execute_strict_ows_workflow(
    run_id: str,
    state_root: str,
    allowed_roots: list[str],
    execution_mode: str,
) -> dict[str, Any]:
    """Run only an existing reserved strict snapshot in the selected private mode."""
    try:
        if execution_mode not in {"isolated", "authorized_codex", "authorized_agent"}:
            raise StrictWorkflowExecutionError("strict_execution_mode_invalid")
        adapter = _verified_adapter(state_root, run_id, allowed_roots)
        definition = adapter.pinned_definition
        if definition is None:
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        d5_plan = adapter._scope_plan
        if d5_plan is not None:
            if execution_mode == "authorized_codex":
                raise StrictWorkflowExecutionError("strict_execution_target_unavailable")
        else:
            manifest = adapter._verified_manifest
            _strict_task_map(
                definition,
                execution_mode=execution_mode,
                derived_replay=(
                    manifest is not None and manifest.derived_execution_sha256 is not None
                ),
            )
        workflow_id = DBOS.workflow_id
        if (
            type(workflow_id) is not str
            or workflow_id != adapter.checkpoint_identity["workflow_id"]
        ):
            raise StrictWorkflowExecutionError("strict_execution_uncertain")
        if d5_plan is not None:
            return _execute_verified_d5_run(
                adapter,
                state_root=state_root,
                run_id=run_id,
                allowed_roots=allowed_roots,
                d5_agent_mode=execution_mode == "authorized_agent",
            )
        return _execute_verified_run(
            adapter,
            state_root=state_root,
            run_id=run_id,
            allowed_roots=allowed_roots,
            execution_mode=execution_mode,
        )
    except Exception as error:
        raise _safe_execution_error(error) from None


__all__ = ["StrictWorkflowExecutionError", "execute_strict_ows_workflow"]
