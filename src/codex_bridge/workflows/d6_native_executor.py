"""Private D6 native-child DBOS execution for the isolated I3-A slice."""

from __future__ import annotations

import sqlite3
from functools import cache
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID, WorkflowSerializationFormat

from .contracts import (
    CompiledContract,
    canonical_json,
    compile_contract,
    parse_strict_json,
    sha256_json,
    validate_output,
)
from .d6_agent_runtime import (
    D6AgentRuntimeError,
    open_d6_agent_scope_v1,
    run_d6_agent_action_v1,
    verify_d6_agent_authority_v1,
    verify_d6_agent_scope_v1,
)
from .d6_child_bindings import (
    ChildInvocationBindingV1,
    D6RootManifestV3,
    _verify_context_shape,
)
from .d6_child_ledger import D6ChildLedgerError
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_child_preparation import (
    D6ChildWorkflowPreparer,
    restore_prepared_child_input_v1,
)
from .d6_child_snapshot import (
    D6PinnedRevisionSnapshot,
    D6PinnedSnapshotError,
    D6VerifiedPinnedSnapshotV1,
)
from .d6_node_observation import open_d6_node_observation_attempt
from .d6_variable_runtime import (
    configure_d6_variable_durable_hooks,
    open_d6_root_variable_runtime,
)
from .debug_runtime import open_debug_boundary_if_enabled
from .execution_checkpoints import EvidenceReference
from .execution_layout_pins import WorkflowExecutionLayoutPinStore
from .interpreter import (
    D6AgentActionHandler,
    D6ChildCallHandler,
    D6GitActionHandler,
    D6PureActionHandler,
    Interpreter,
    OwsError,
    _validate_workflow_for_d6,
    compute_task_action,
)
from .strict_definitions import StrictDefinitionRevision
from .strict_variables import _is_symlink_or_junction
from .structured_loops import (
    StructuredLoopError,
    StructuredLoopPlan,
    compile_structured_loop_plan,
)
from .task_tree import TaskTreeClassificationError, classify_task_tree
from .workflow_diagnostics import (
    d6_workflow_diagnostic_identity,
    workflow_diagnostic_sink,
)

_D6_NATIVE_REASON_CODES = frozenset({"strict_operation_failed"})


class D6NativeExecutionError(RuntimeError):
    """Value-free failure for the private D6 native child runtime."""

    def __init__(self, reason_code: str | None = None) -> None:
        if reason_code is not None and (
            type(reason_code) is not str or reason_code not in _D6_NATIVE_REASON_CODES
        ):
            raise ValueError("D6 native execution reason code is invalid")
        self.reason_code = reason_code
        # DBOS portable error serialization preserves `code` while omitting arbitrary attrs.
        self.code = reason_code
        super().__init__("D6 native child execution is invalid or unavailable")


def d6_native_execution_reason(error: BaseException) -> str | None:
    """Read the one structured D6 reason without inspecting exception text."""
    if isinstance(error, D6NativeExecutionError):
        reason_code = error.reason_code
        return (
            reason_code
            if type(reason_code) is str and reason_code in _D6_NATIVE_REASON_CODES
            else None
        )
    try:
        error_name = getattr(error, "name", type(error).__name__)
        code = getattr(error, "code", None)
    except Exception:
        return None
    if (
        error_name == "D6NativeExecutionError"
        and type(code) is str
        and code in _D6_NATIVE_REASON_CODES
    ):
        return code
    return None


def _workflow_diagnostic_observer(
    observation: Any,
    diagnostic_sink: Any,
    task_map: dict[str, tuple[str, str, dict[str, Any]]],
    *,
    execution_id: str,
    workflow_id: str,
) -> Any:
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
                "execution_id": execution_id,
                "workflow_id": workflow_id,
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
            diagnostic_sink(diagnostic)
        except Exception:
            return

    return observe


def _dbos_parent_and_status(root_directory: Path, workflow_id: str) -> tuple[str | None, str]:
    database = root_directory / "dbos.sqlite"
    if _is_symlink_or_junction(root_directory) or _is_symlink_or_junction(database):
        raise D6NativeExecutionError()
    try:
        database_uri = database.resolve(strict=True).as_uri() + "?mode=ro"
        connection = sqlite3.connect(database_uri, uri=True, timeout=5.0)
        try:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                "SELECT parent_workflow_id, status FROM workflow_status WHERE workflow_uuid = ?",
                (workflow_id,),
            ).fetchall()
        finally:
            connection.close()
        if len(rows) != 1:
            raise D6NativeExecutionError()
        parent, status = rows[0]
        if (parent is not None and type(parent) is not str) or type(status) is not str:
            raise D6NativeExecutionError()
        return parent, status
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


def _check_workflow_parent(
    root_directory: Path,
    workflow_id: str,
    expected_parent_workflow_id: str | None,
) -> str:
    parent, status = _dbos_parent_and_status(root_directory, workflow_id)
    if expected_parent_workflow_id is None:
        if parent not in {None, ""}:
            raise D6NativeExecutionError()
    elif parent != expected_parent_workflow_id:
        raise D6NativeExecutionError()
    return status


def _reopen(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
) -> D6VerifiedPinnedSnapshotV1:
    try:
        return D6PinnedRevisionSnapshot.reopen_from_binding(
            Path(root_directory),
            manifest_json,
            anchor_json,
        )
    except D6PinnedSnapshotError:
        raise D6NativeExecutionError() from None
    except Exception:
        raise D6NativeExecutionError() from None


def _ledger(snapshot: D6VerifiedPinnedSnapshotV1) -> ChildInvocationLedgerV2:
    try:
        ledger = ChildInvocationLedgerV2(snapshot.directory.parent, snapshot.context)
        # Opening a read verifies the immutable root binding and schema without mutation.
        ledger.verify_root_binding_readonly()
        return ledger
    except (D6ChildLedgerError, AttributeError):
        raise D6NativeExecutionError() from None
    except Exception:
        raise D6NativeExecutionError() from None


def _verify_i3a_graph(snapshot: D6VerifiedPinnedSnapshotV1) -> bool:
    try:
        _verify_context_shape(snapshot.context)
        uses_git = False
        for node in snapshot.context.graph_plan.nodes:
            revision = snapshot.revision(node.definition_id, node.revision)
            contract = revision.contract
            if type(contract) is not CompiledContract:
                raise D6NativeExecutionError()
            classification = classify_task_tree(revision.definition, strict_contract=True)
            if any(
                call.target
                not in {
                    "codexbridge-workflow",
                    "codexbridge-variable",
                    "codexbridge-loop-control",
                    "codexbridge-agent",
                    "codexbridge-git",
                    "codexbridge-command",
                }
                for call in classification.calls
            ):
                raise D6NativeExecutionError()
            uses_git = uses_git or any(
                call.target in {"codexbridge-git", "codexbridge-command"}
                for call in classification.calls
            )
            plan = compile_structured_loop_plan(revision.definition, strict_contract=contract)
            if plan.agent_calls and revision.max_live_codex_jobs != 1:
                raise D6NativeExecutionError()
            _validate_workflow_for_d6(
                revision.definition,
                max_live_codex_jobs=revision.max_live_codex_jobs,
                strict_contract=contract,
            )
        return uses_git
    except D6NativeExecutionError:
        raise
    except (OwsError, TaskTreeClassificationError, StructuredLoopError):
        raise D6NativeExecutionError() from None
    except Exception:
        raise D6NativeExecutionError() from None


def _snapshot_uses_git(snapshot: D6VerifiedPinnedSnapshotV1) -> bool:
    try:
        return any(
            call.target in {"codexbridge-git", "codexbridge-command"}
            for node in snapshot.context.graph_plan.nodes
            for call in classify_task_tree(
                snapshot.revision(node.definition_id, node.revision).definition,
                strict_contract=True,
            ).calls
        )
    except Exception:
        raise D6NativeExecutionError() from None


def _root_execution_identity(
    revision: StrictDefinitionRevision,
    manifest: D6RootManifestV3,
) -> dict[str, Any]:
    return {
        "execution_kind": "d6-root-v1",
        "run_id": manifest.run_id,
        "workflow_id": manifest.workflow_id,
        "definition_id": revision.definition_id,
        "definition_revision": revision.revision,
        "source_sha256": revision.source_sha256,
        "canonical_sha256": revision.canonical_sha256,
        "contract_sha256": revision.contract_sha256,
        "binding_digest": revision.binding_digest,
        "normalized_input_sha256": manifest.normalized_input_sha256,
        "root_request_digest": manifest.request_digest,
        "graph_sha256": manifest.graph_sha256,
    }


def _step_digest(kind: str, value: object) -> str:
    return sha256_json({"domain": "codexbridge-d6-native-step-v1", "kind": kind, "value": value})


@cache
def _prepare_child_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_prepare_child_step_body)


@cache
def _materialize_child_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_materialize_child_step_body)


@cache
def _pure_action_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_pure_action_step_body)


@cache
def _receipt_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_receipt_step_body)


def _binding_mapping(binding: ChildInvocationBindingV1) -> dict[str, Any]:
    value: dict[str, Any] = {
        name: getattr(binding, name) for name in ChildInvocationBindingV1.__dataclass_fields__
    }
    value["iteration_vector"] = list(binding.iteration_vector)
    return value


def _binding_from_json(payload: str) -> ChildInvocationBindingV1 | None:
    if payload == "null":
        return None
    value = parse_strict_json(payload)
    expected = set(ChildInvocationBindingV1.__dataclass_fields__)
    if (
        type(value) is not dict
        or set(value) != expected
        or type(value["iteration_vector"]) is not list
    ):
        raise D6NativeExecutionError()
    detached = dict(value)
    detached["iteration_vector"] = tuple(detached["iteration_vector"])
    binding = ChildInvocationBindingV1(**detached)
    if canonical_json(_binding_mapping(binding)) != payload:
        raise D6NativeExecutionError()
    return binding


def _prepare_child_step_body(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    parent_binding_json: str,
    node_pointer: str,
    iteration_vector: list[int],
    parent_eval_data: Any,
    jq_variables: dict[str, Any],
    parent_execution_id: str,
    parent_workflow_id: str,
) -> str:
    try:
        snapshot = _reopen(root_directory, manifest_json, anchor_json)
        _verify_i3a_graph(snapshot)
        ledger = _ledger(snapshot)
        parent = _binding_from_json(parent_binding_json)
        manifest = snapshot.context.manifest
        if parent is None:
            if (parent_execution_id, parent_workflow_id) != (manifest.run_id, manifest.workflow_id):
                raise D6NativeExecutionError()
        else:
            record = ledger.read_child_record(parent.invocation_sha256)
            if (
                record.binding != parent
                or parent.child_execution_id != parent_execution_id
                or parent.child_workflow_id != parent_workflow_id
            ):
                raise D6NativeExecutionError()
        prepared_input = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child_input(
            parent,
            node_pointer,
            iteration_vector,
            parent_eval_data=parent_eval_data,
            jq_variables=jq_variables,
        )
        durable_input_json = prepared_input.to_json()
        envelope = {
            "version": 1,
            "parent_execution_id": parent_execution_id,
            "parent_workflow_id": parent_workflow_id,
            "node_pointer": node_pointer,
            "iteration_vector": iteration_vector,
            "parent_eval_sha256": sha256_json(parent_eval_data),
            "jq_variables_sha256": sha256_json(jq_variables),
            "prepared_input_json": durable_input_json,
        }
        return canonical_json(envelope)
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


def _materialize_child_step_body(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    prepared_input_json: str,
) -> str:
    try:
        snapshot = _reopen(root_directory, manifest_json, anchor_json)
        _verify_i3a_graph(snapshot)
        ledger = _ledger(snapshot)
        prepared_input = restore_prepared_child_input_v1(snapshot, prepared_input_json)
        prepared = D6ChildWorkflowPreparer(snapshot, ledger).prepare_from_saved(prepared_input)
        return canonical_json(
            {
                "version": 1,
                "invocation_sha256": prepared.binding.invocation_sha256,
                "binding_sha256": prepared.binding.binding_sha256,
            }
        )
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


def _pure_action_step_body(
    execution_identity_json: str,
    source_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    operation: str,
    task_spec_json: str,
    input_data: Any,
    variables: dict[str, Any],
    contract_json: str,
) -> dict[str, Any]:
    try:
        execution_identity = parse_strict_json(execution_identity_json)
        task_spec = parse_strict_json(task_spec_json)
        raw_contract = parse_strict_json(contract_json)
        if (
            type(execution_identity) is not dict
            or type(task_spec) is not dict
            or type(raw_contract) is not dict
            or operation not in {"do", "set", "for", "switch"}
        ):
            raise D6NativeExecutionError()
        contract = compile_contract(raw_contract)
        if contract.contract_sha256 != execution_identity.get("contract_sha256"):
            raise D6NativeExecutionError()
        try:
            result = compute_task_action(
                operation,
                task_spec,
                input_data,
                variables,
                strict_contract=contract,
            )
        except OwsError:
            # Pure task evaluation has no external side effect. Keep the reason code only;
            # the original exception can contain workflow data and is intentionally dropped.
            raise D6NativeExecutionError("strict_operation_failed") from None
        result_json = canonical_json(result)
        return {
            "version": 1,
            "execution_identity_json": execution_identity_json,
            "source_sha256": source_sha256,
            "node_pointer": node_pointer,
            "iteration_vector": iteration_vector,
            "task_name": task_name,
            "operation": operation,
            "task_spec_sha256": sha256_json(task_spec),
            "input_sha256": sha256_json(input_data),
            "variables_sha256": sha256_json(variables),
            "result_json": result_json,
            "result_sha256": sha256_json(parse_strict_json(result_json)),
        }
    except D6NativeExecutionError:
        raise
    except Exception as error:
        reason_code = d6_native_execution_reason(error)
        raise D6NativeExecutionError(reason_code) from None


def _receipt_step_body(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    prepared_input_json: str,
    result_json: str,
) -> str:
    try:
        snapshot = _reopen(root_directory, manifest_json, anchor_json)
        _verify_i3a_graph(snapshot)
        ledger = _ledger(snapshot)
        preparer = D6ChildWorkflowPreparer(snapshot, ledger)
        durable_input = restore_prepared_child_input_v1(snapshot, prepared_input_json)
        prepared = preparer.prepare_from_saved(durable_input)
        raw_output = parse_strict_json(result_json)
        if type(raw_output) is not dict or canonical_json(raw_output) != result_json:
            raise D6NativeExecutionError()
        output = prepared.variable_runtime.record_child_output(raw_output)
        output_json = canonical_json(output)
        if output_json != result_json:
            raise D6NativeExecutionError()
        return output_json
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


def _run_pure_action(
    *,
    execution_identity: dict[str, Any],
    revision: StrictDefinitionRevision,
    task_name: str,
    operation: str,
    task_spec: dict[str, Any],
    input_data: Any,
    variables: dict[str, Any],
    node_pointer: str,
    iteration_vector: tuple[int, ...],
) -> Any:
    try:
        identity_json = canonical_json(execution_identity)
        task_spec_json = canonical_json(task_spec)
        contract = revision.contract
        if type(contract) is not CompiledContract or revision.contract_json_canonical is None:
            raise D6NativeExecutionError()
        step_identity = {
            "execution": execution_identity.get("run_id"),
            "workflow": execution_identity.get("workflow_id"),
            "node": node_pointer,
            "vector": list(iteration_vector),
        }
        step_name = f"d6-action-{_step_digest('action', step_identity)}"
        checkpoint = _pure_action_step(step_name)(
            identity_json,
            revision.source_sha256,
            node_pointer,
            list(iteration_vector),
            task_name,
            operation,
            task_spec_json,
            input_data,
            variables,
            revision.contract_json_canonical,
        )
        expected = {
            "version",
            "execution_identity_json",
            "source_sha256",
            "node_pointer",
            "iteration_vector",
            "task_name",
            "operation",
            "task_spec_sha256",
            "input_sha256",
            "variables_sha256",
            "result_json",
            "result_sha256",
        }
        if (
            type(checkpoint) is not dict
            or set(checkpoint) != expected
            or checkpoint["version"] != 1
            or checkpoint["execution_identity_json"] != identity_json
            or checkpoint["source_sha256"] != revision.source_sha256
            or checkpoint["node_pointer"] != node_pointer
            or checkpoint["iteration_vector"] != list(iteration_vector)
            or checkpoint["task_name"] != task_name
            or checkpoint["operation"] != operation
            or checkpoint["task_spec_sha256"] != sha256_json(task_spec)
            or checkpoint["input_sha256"] != sha256_json(input_data)
            or checkpoint["variables_sha256"] != sha256_json(variables)
            or type(checkpoint["result_json"]) is not str
        ):
            raise D6NativeExecutionError()
        result = parse_strict_json(checkpoint["result_json"])
        if (
            canonical_json(result) != checkpoint["result_json"]
            or sha256_json(result) != checkpoint["result_sha256"]
        ):
            raise D6NativeExecutionError()
        return result
    except D6NativeExecutionError:
        raise
    except Exception as error:
        reason_code = d6_native_execution_reason(error)
        raise D6NativeExecutionError(reason_code) from None


def _verify_child_result(
    result_json: object,
    *,
    binding: ChildInvocationBindingV1,
    parent_workflow_id: str,
    child_workflow_id: str,
    contract: CompiledContract,
) -> tuple[dict[str, Any], str]:
    try:
        if type(result_json) is not str:
            raise D6NativeExecutionError()
        value = parse_strict_json(result_json)
        if (
            type(value) is not dict
            or set(value)
            != {
                "version",
                "workflow_id",
                "parent_workflow_id",
                "invocation_sha256",
                "binding_sha256",
                "result_json",
                "result_sha256",
            }
            or type(value["result_json"]) is not str
            or canonical_json(value) != result_json
            or value["version"] != 1
            or value["workflow_id"] != child_workflow_id
            or value["parent_workflow_id"] != parent_workflow_id
            or value["invocation_sha256"] != binding.invocation_sha256
            or value["binding_sha256"] != binding.binding_sha256
        ):
            raise D6NativeExecutionError()
        output = parse_strict_json(value["result_json"])
        validated = validate_output(contract, output)
        if canonical_json(validated) != value["result_json"] or value[
            "result_sha256"
        ] != sha256_json(validated):
            raise D6NativeExecutionError()
        return validated, value["result_json"]
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


def _make_runtime_handlers(
    *,
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    snapshot: D6VerifiedPinnedSnapshotV1,
    ledger: ChildInvocationLedgerV2,
    parent: ChildInvocationBindingV1 | None,
    parent_execution_id: str,
    parent_workflow_id: str,
    revision: StrictDefinitionRevision,
    execution_identity: dict[str, Any],
    agent_authority_json: str | None,
    agent_scope: Any,
    scope_plan: StructuredLoopPlan | None,
    allowed_roots: list[str] | None,
    checkpoint_recorder: Any | None,
) -> tuple[
    D6ChildCallHandler,
    D6PureActionHandler,
    D6AgentActionHandler,
    D6GitActionHandler,
]:
    preparer = D6ChildWorkflowPreparer(snapshot, ledger)

    def child_call_handler(
        _identity: str,
        _task_name: str,
        _task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> Any:
        try:
            if DBOS.workflow_id != parent_workflow_id:
                raise D6NativeExecutionError()
            vector = list(iteration_vector)
            parent_binding_json = (
                "null" if parent is None else canonical_json(_binding_mapping(parent))
            )
            step_identity = {
                "parent_execution_id": parent_execution_id,
                "parent_workflow_id": parent_workflow_id,
                "node_pointer": node_pointer,
                "iteration_vector": vector,
            }
            prepared_step_name = f"d6-prepare-{_step_digest('prepare', step_identity)}"
            prepared_envelope_json = _prepare_child_step(prepared_step_name)(
                root_directory,
                manifest_json,
                anchor_json,
                parent_binding_json,
                node_pointer,
                vector,
                task_input,
                variables,
                parent_execution_id,
                parent_workflow_id,
            )
            envelope = parse_strict_json(prepared_envelope_json)
            if (
                type(envelope) is not dict
                or set(envelope)
                != {
                    "version",
                    "parent_execution_id",
                    "parent_workflow_id",
                    "node_pointer",
                    "iteration_vector",
                    "parent_eval_sha256",
                    "jq_variables_sha256",
                    "prepared_input_json",
                }
                or canonical_json(envelope) != prepared_envelope_json
                or envelope["version"] != 1
                or envelope["parent_execution_id"] != parent_execution_id
                or envelope["parent_workflow_id"] != parent_workflow_id
                or envelope["node_pointer"] != node_pointer
                or envelope["iteration_vector"] != vector
                or envelope["parent_eval_sha256"] != sha256_json(task_input)
                or envelope["jq_variables_sha256"] != sha256_json(variables)
                or type(envelope["prepared_input_json"]) is not str
            ):
                raise D6NativeExecutionError()
            durable_input = restore_prepared_child_input_v1(
                snapshot,
                envelope["prepared_input_json"],
            )
            if durable_input.parent != parent:
                raise D6NativeExecutionError()
            binding = durable_input.binding
            if (
                binding.parent_execution_id != parent_execution_id
                or binding.parent_workflow_id != parent_workflow_id
                or binding.node_pointer != node_pointer
                or binding.iteration_vector != tuple(vector)
            ):
                raise D6NativeExecutionError()
            materialize_step_name = f"d6-materialize-{binding.invocation_sha256}"
            materialized_json = _materialize_child_step(materialize_step_name)(
                root_directory,
                manifest_json,
                anchor_json,
                envelope["prepared_input_json"],
            )
            materialized = parse_strict_json(materialized_json)
            if (
                type(materialized) is not dict
                or set(materialized) != {"version", "invocation_sha256", "binding_sha256"}
                or canonical_json(materialized) != materialized_json
                or materialized["version"] != 1
                or materialized["invocation_sha256"] != binding.invocation_sha256
                or materialized["binding_sha256"] != binding.binding_sha256
            ):
                raise D6NativeExecutionError()
            prepared_child = preparer.prepare_from_saved(durable_input)
            child_arguments: tuple[Any, ...] = (
                root_directory,
                manifest_json,
                anchor_json,
                envelope["prepared_input_json"],
                agent_authority_json,
            )
            if allowed_roots is not None:
                child_arguments += (allowed_roots,)
            with SetWorkflowID(binding.child_workflow_id):
                handle = DBOS.start_workflow(
                    execute_d6_native_child_workflow,
                    *child_arguments,
                )
            if handle.workflow_id != binding.child_workflow_id:
                raise D6NativeExecutionError()
            native_result = handle.get_result()
            status_parent, status = _dbos_parent_and_status(
                Path(root_directory),
                binding.child_workflow_id,
            )
            if status != "SUCCESS" or status_parent != parent_workflow_id:
                raise D6NativeExecutionError()
            child_revision = snapshot.revision(
                binding.child_definition_id,
                binding.child_definition_revision,
            )
            contract = child_revision.contract
            if type(contract) is not CompiledContract:
                raise D6NativeExecutionError()
            output, output_json = _verify_child_result(
                native_result,
                binding=binding,
                parent_workflow_id=parent_workflow_id,
                child_workflow_id=handle.workflow_id,
                contract=contract,
            )
            verify_d6_agent_scope_v1(
                snapshot,
                agent_authority_json,
                child_binding=binding,
            )
            receipt_step_name = f"d6-receipt-{binding.invocation_sha256}"
            receipt_json = _receipt_step(receipt_step_name)(
                root_directory,
                manifest_json,
                anchor_json,
                envelope["prepared_input_json"],
                output_json,
            )
            receipt = parse_strict_json(receipt_json)
            if (
                type(receipt) is not dict
                or canonical_json(receipt) != receipt_json
                or canonical_json(validate_output(contract, receipt)) != output_json
            ):
                raise D6NativeExecutionError()
            fresh_receipt = prepared_child.variable_runtime.read_child_output()
            if canonical_json(fresh_receipt) != output_json:
                raise D6NativeExecutionError()
            if checkpoint_recorder is not None:
                try:
                    persisted_receipt = ledger.read_receipt(binding.invocation_sha256)
                    verified_output_sha256 = sha256_json(output)
                    if (
                        persisted_receipt is None
                        or persisted_receipt.invocation_sha256 != binding.invocation_sha256
                        or persisted_receipt.binding_sha256 != binding.binding_sha256
                        or persisted_receipt.result_json != output_json
                        or persisted_receipt.result_sha256 != verified_output_sha256
                    ):
                        raise D6NativeExecutionError()
                    receipt_identity = {
                        "table": "child_receipts",
                        "key": {"invocation_sha256": binding.invocation_sha256},
                        "invocation_sha256": binding.invocation_sha256,
                        "binding_sha256": binding.binding_sha256,
                        "child_execution_id": binding.child_execution_id,
                        "child_workflow_id": binding.child_workflow_id,
                        "result_sha256": persisted_receipt.result_sha256,
                    }
                    native_result_sha256 = sha256_json(native_result)
                    dbos_identity = {
                        "invocation_sha256": binding.invocation_sha256,
                        "binding_sha256": binding.binding_sha256,
                        "workflow_id": handle.workflow_id,
                        "parent_workflow_id": parent_workflow_id,
                        "status": status,
                        "result_sha256": native_result_sha256,
                    }
                    checkpoint_recorder.add_evidence(
                        node_pointer,
                        iteration_vector,
                        EvidenceReference(
                            "d6-child-ledger-receipt",
                            receipt_identity,
                            persisted_receipt.result_sha256,
                        ),
                    )
                    checkpoint_recorder.add_evidence(
                        node_pointer,
                        iteration_vector,
                        EvidenceReference(
                            "d6-child-dbos-workflow",
                            dbos_identity,
                            native_result_sha256,
                        ),
                    )
                except Exception:
                    try:
                        checkpoint_recorder.unavailable(node_pointer, iteration_vector)
                    except Exception:
                        pass
            return parse_strict_json(output_json)
        except D6NativeExecutionError:
            raise
        except Exception:
            raise D6NativeExecutionError() from None

    def pure_action_handler(
        identity: str,
        task_name: str,
        operation: str,
        task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> Any:
        del identity
        return _run_pure_action(
            execution_identity=execution_identity,
            revision=revision,
            task_name=task_name,
            operation=operation,
            task_spec=task_spec,
            input_data=task_input,
            variables=variables,
            node_pointer=node_pointer,
            iteration_vector=iteration_vector,
        )

    def agent_action_handler(
        task_identity: str,
        task_name: str,
        task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> Any:
        if agent_scope is None or agent_authority_json is None:
            raise D6NativeExecutionError()
        try:
            return run_d6_agent_action_v1(
                agent_scope,
                root_directory=root_directory,
                manifest_json=manifest_json,
                anchor_json=anchor_json,
                authority_json=agent_authority_json,
                parent_binding=parent,
                task_identity=task_identity,
                task_name=task_name,
                task_spec=task_spec,
                input_data=task_input,
                variables=variables,
                node_pointer=node_pointer,
                iteration_vector=iteration_vector,
                d5_plan=scope_plan,
            )
        except D6AgentRuntimeError:
            raise D6NativeExecutionError() from None
        except Exception:
            raise D6NativeExecutionError() from None

    def git_action_handler(
        task_identity: str,
        task_name: str,
        task_spec: dict[str, Any],
        arguments: dict[str, Any],
        node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> Any:
        if allowed_roots is None or DBOS.workflow_id != parent_workflow_id:
            raise D6NativeExecutionError()
        from .d6_git_runtime import D6GitObservationRuntimeError, run_d6_git_observation

        try:
            operation = arguments.get("operation")
            if operation == "observe":
                return run_d6_git_observation(
                    execution_identity=execution_identity,
                    source_sha256=str(execution_identity["source_sha256"]),
                    contract_sha256=str(execution_identity["contract_sha256"]),
                    binding_digest=str(execution_identity["binding_digest"]),
                    graph_sha256=str(execution_identity["graph_sha256"]),
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                    task_name=task_name,
                    task_identity=task_identity,
                    task_spec=task_spec,
                    arguments=arguments,
                    workspace_root=snapshot.context.manifest.workspace_root,
                    allowed_roots=tuple(allowed_roots),
                )
            if operation in {"inspect_index", "commit_staged"}:
                from .d6_git_commit_runtime import (
                    run_d6_git_commit_action,
                )

                return run_d6_git_commit_action(
                    execution_identity=execution_identity,
                    source_sha256=str(execution_identity["source_sha256"]),
                    contract_sha256=str(execution_identity["contract_sha256"]),
                    binding_digest=str(execution_identity["binding_digest"]),
                    graph_sha256=str(execution_identity["graph_sha256"]),
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                    task_name=task_name,
                    task_identity=task_identity,
                    task_spec=task_spec,
                    arguments=arguments,
                    workspace_root=snapshot.context.manifest.workspace_root,
                    allowed_roots=tuple(allowed_roots),
                )
            if operation == "stage_paths":
                from .d6_git_stage_runtime import run_d6_git_stage_action

                return run_d6_git_stage_action(
                    execution_identity=execution_identity,
                    source_sha256=str(execution_identity["source_sha256"]),
                    contract_sha256=str(execution_identity["contract_sha256"]),
                    binding_digest=str(execution_identity["binding_digest"]),
                    graph_sha256=str(execution_identity["graph_sha256"]),
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                    task_name=task_name,
                    task_identity=task_identity,
                    task_spec=task_spec,
                    arguments=arguments,
                    workspace_root=snapshot.context.manifest.workspace_root,
                    allowed_roots=tuple(allowed_roots),
                )
            if operation == "push_commit":
                from .d6_git_push_runtime import run_d6_git_push_action

                return run_d6_git_push_action(
                    execution_identity=execution_identity,
                    source_sha256=str(execution_identity["source_sha256"]),
                    contract_sha256=str(execution_identity["contract_sha256"]),
                    binding_digest=str(execution_identity["binding_digest"]),
                    graph_sha256=str(execution_identity["graph_sha256"]),
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                    task_name=task_name,
                    task_identity=task_identity,
                    task_spec=task_spec,
                    arguments=arguments,
                    workspace_root=snapshot.context.manifest.workspace_root,
                    allowed_roots=tuple(allowed_roots),
                )
            if operation in {
                "fetch",
                "inspect_branch",
                "create_branch",
                "switch_branch",
                "prepare_worktree",
            }:
                from .d6_git_branch_runtime import run_d6_git_branch_action

                state_root = (
                    str(Path(root_directory).resolve(strict=True).parent)
                    if operation == "prepare_worktree"
                    else None
                )
                return run_d6_git_branch_action(
                    execution_identity=execution_identity,
                    source_sha256=str(execution_identity["source_sha256"]),
                    contract_sha256=str(execution_identity["contract_sha256"]),
                    binding_digest=str(execution_identity["binding_digest"]),
                    graph_sha256=str(execution_identity["graph_sha256"]),
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                    task_name=task_name,
                    task_identity=task_identity,
                    task_spec=task_spec,
                    arguments=arguments,
                    workspace_root=snapshot.context.manifest.workspace_root,
                    allowed_roots=tuple(allowed_roots),
                    state_root=state_root,
                )
            if operation == "execute":
                if task_spec.get("call") != "codexbridge-command":
                    raise D6NativeExecutionError()
                from .d6_command_runtime import run_d6_command_action

                return run_d6_command_action(
                    root_directory=root_directory,
                    execution_identity=execution_identity,
                    source_sha256=str(execution_identity["source_sha256"]),
                    contract_sha256=str(execution_identity["contract_sha256"]),
                    binding_digest=str(execution_identity["binding_digest"]),
                    graph_sha256=str(execution_identity["graph_sha256"]),
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                    task_name=task_name,
                    task_identity=task_identity,
                    task_spec=task_spec,
                    arguments=arguments,
                    workspace_root=snapshot.context.manifest.workspace_root,
                    allowed_roots=tuple(allowed_roots),
                )
            raise D6NativeExecutionError()
        except D6GitObservationRuntimeError:
            raise D6NativeExecutionError() from None
        except Exception:
            raise D6NativeExecutionError() from None

    return child_call_handler, pure_action_handler, agent_action_handler, git_action_handler


def _execute_d6_native_root_body(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    agent_authority_json: str | None = None,
    allowed_roots: list[str] | None = None,
) -> dict[str, Any]:
    try:
        snapshot = _reopen(root_directory, manifest_json, anchor_json)
        if _verify_i3a_graph(snapshot) and allowed_roots is None:
            raise D6NativeExecutionError()
        verify_d6_agent_authority_v1(snapshot, agent_authority_json)
        manifest = snapshot.context.manifest
        if DBOS.workflow_id != manifest.workflow_id:
            raise D6NativeExecutionError()
        root = Path(root_directory).resolve(strict=True)
        try:
            WorkflowExecutionLayoutPinStore(root.parent).pin_latest(
                execution_id=manifest.run_id,
                workflow_id=manifest.workflow_id,
                definition_id=manifest.definition_id,
                definition_revision=manifest.definition_revision,
            )
        except Exception:
            pass
        _check_workflow_parent(root, manifest.workflow_id, None)
        ledger = _ledger(snapshot)
        revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
        contract = revision.contract
        if type(contract) is not CompiledContract:
            raise D6NativeExecutionError()
        compiled_plan = compile_structured_loop_plan(
            revision.definition,
            strict_contract=contract,
        )
        scope_plan: StructuredLoopPlan | None = (
            compiled_plan if compiled_plan.is_d5_revision else None
        )
        agent_scope = open_d6_agent_scope_v1(
            snapshot,
            agent_authority_json,
            child_binding=None,
        )
        execution_identity = _root_execution_identity(revision, manifest)
        variable_runtime = open_d6_root_variable_runtime(
            snapshot,
            revision,
            execution_identity,
            scope_plan=scope_plan,
        )
        from .strict_executor import (
            _d6_execution_checkpoint_binding,
            _open_d6_execution_checkpoint_recorder,
        )

        checkpoint_recorder = _open_d6_execution_checkpoint_recorder(root, manifest)
        debug_boundary = open_debug_boundary_if_enabled(
            root,
            _d6_execution_checkpoint_binding(manifest),
            target_workflow_id=manifest.workflow_id,
            current_workflow_id=DBOS.workflow_id,
            checkpoint_invocation_domain="codexbridge.d6-ped-invocation.v1",
        )
        handlers = _make_runtime_handlers(
            root_directory=str(root),
            manifest_json=manifest_json,
            anchor_json=anchor_json,
            snapshot=snapshot,
            ledger=ledger,
            parent=None,
            parent_execution_id=manifest.run_id,
            parent_workflow_id=manifest.workflow_id,
            revision=revision,
            execution_identity=execution_identity,
            agent_authority_json=agent_authority_json,
            agent_scope=agent_scope,
            scope_plan=scope_plan,
            allowed_roots=allowed_roots,
            checkpoint_recorder=checkpoint_recorder,
        )
        configure_d6_variable_durable_hooks(
            variable_runtime.runtime_adapter,
            variable_runtime.checkpoint_context_json,
            agent_action_handler=handlers[2],
        )
        observation = open_d6_node_observation_attempt(
            root,
            root_run_id=manifest.run_id,
            root_workflow_id=manifest.workflow_id,
            request_digest=manifest.request_digest,
            graph_sha256=manifest.graph_sha256,
            execution_identity=execution_identity,
            invocation_sha256=None,
            max_tasks=manifest.max_tasks,
        )
        diagnostic_sink = None
        try:
            diagnostic_sink = workflow_diagnostic_sink(
                root,
                d6_workflow_diagnostic_identity(manifest),
            )
        except Exception:
            diagnostic_sink = None
        try:
            from .strict_executor import _pinned_task_map

            diagnostic_observer = _workflow_diagnostic_observer(
                observation,
                diagnostic_sink,
                _pinned_task_map(revision.definition),
                execution_id=manifest.run_id,
                workflow_id=manifest.workflow_id,
            )
        except Exception:
            diagnostic_observer = observation.observe
        try:
            interpreter = Interpreter(
                revision.definition,
                max_tasks=manifest.max_tasks,
                max_live_codex_jobs=manifest.max_live_codex_jobs,
                strict_variable_runtime=variable_runtime.runtime_adapter,
                _strict_contract_override=contract,
                _structured_loop_plan=scope_plan,
                _d6_child_call_handler=handlers[0],
                _d6_pure_action_handler=handlers[1],
                _d6_agent_action_handler=handlers[2],
                _d6_git_action_handler=handlers[3],
                execution_checkpoint_hook=(
                    checkpoint_recorder.record if checkpoint_recorder is not None else None
                ),
                debug_boundary_hook=(
                    None if debug_boundary is None else debug_boundary.before_node
                ),
                _allow_d6_calls=True,
                _d6_observation_enabled=True,
                observer=diagnostic_observer,
            )
            raw_result = interpreter.run(snapshot.root_input)
            try:
                result = validate_output(contract, raw_result)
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
            from .d6_tree_projection import require_d6_children_complete_for_root

            require_d6_children_complete_for_root(
                snapshot,
                ledger,
                root / "dbos.sqlite",
                agent_authority_json=agent_authority_json,
            )
            observation.attempt_returned()
            return result
        except BaseException:
            observation.attempt_raised()
            raise
        finally:
            observation.close()
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


@DBOS.workflow(
    name="d6.native.root.v1",
    serialization_type=WorkflowSerializationFormat.PORTABLE,
)
def execute_d6_native_root_workflow(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    agent_authority_json: str | None = None,
    allowed_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Run one private D6 root with native sequential children in the same DBOS system DB."""
    return _execute_d6_native_root_body(
        root_directory,
        manifest_json,
        anchor_json,
        agent_authority_json,
        allowed_roots,
    )


@DBOS.workflow(
    name="d6.native.child.v1",
    serialization_type=WorkflowSerializationFormat.PORTABLE,
)
def execute_d6_native_child_workflow(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    prepared_input_json: str,
    agent_authority_json: str | None = None,
    allowed_roots: list[str] | None = None,
) -> str:
    """Run a prepared child under its deterministic DBOS workflow ID."""
    try:
        snapshot = _reopen(root_directory, manifest_json, anchor_json)
        if _verify_i3a_graph(snapshot) and allowed_roots is None:
            raise D6NativeExecutionError()
        verify_d6_agent_authority_v1(snapshot, agent_authority_json)
        ledger = _ledger(snapshot)
        preparer = D6ChildWorkflowPreparer(snapshot, ledger)
        durable_input = restore_prepared_child_input_v1(snapshot, prepared_input_json)
        prepared = preparer.prepare_from_saved(durable_input)
        binding = prepared.binding
        workflow_id = DBOS.workflow_id
        if type(workflow_id) is not str or workflow_id != binding.child_workflow_id:
            raise D6NativeExecutionError()
        parent = durable_input.parent
        if parent is None:
            if binding.parent_workflow_id != snapshot.context.manifest.workflow_id:
                raise D6NativeExecutionError()
        else:
            parent_record = ledger.read_child_record(parent.invocation_sha256)
            if parent_record.binding != parent:
                raise D6NativeExecutionError()
        root = Path(root_directory).resolve(strict=True)
        try:
            WorkflowExecutionLayoutPinStore(root.parent).pin_latest(
                execution_id=binding.child_execution_id,
                workflow_id=binding.child_workflow_id,
                definition_id=binding.child_definition_id,
                definition_revision=binding.child_definition_revision,
            )
        except Exception:
            pass
        _check_workflow_parent(root, workflow_id, binding.parent_workflow_id)
        revision = snapshot.revision(binding.child_definition_id, binding.child_definition_revision)
        contract = revision.contract
        if type(contract) is not CompiledContract:
            raise D6NativeExecutionError()
        manifest = snapshot.context.manifest
        child_directory = root / "children" / binding.child_execution_id
        from .strict_executor import (
            _d6_execution_checkpoint_binding,
            _open_d6_execution_checkpoint_recorder,
        )

        checkpoint_recorder = _open_d6_execution_checkpoint_recorder(
            child_directory,
            manifest,
            binding,
            diagnostic_directory=root,
        )
        child_run_binding = _d6_execution_checkpoint_binding(manifest, binding)
        debug_boundary = open_debug_boundary_if_enabled(
            child_directory,
            child_run_binding,
            target_workflow_id=binding.child_workflow_id,
            current_workflow_id=workflow_id,
            checkpoint_invocation_domain="codexbridge.d6-ped-invocation.v1",
        )
        scope_plan = prepared.variable_runtime.runtime_adapter._scope_plan
        agent_scope = open_d6_agent_scope_v1(
            snapshot,
            agent_authority_json,
            child_binding=binding,
        )
        handlers = _make_runtime_handlers(
            root_directory=str(root),
            manifest_json=manifest_json,
            anchor_json=anchor_json,
            snapshot=snapshot,
            ledger=ledger,
            parent=binding,
            parent_execution_id=binding.child_execution_id,
            parent_workflow_id=binding.child_workflow_id,
            revision=revision,
            execution_identity=prepared.variable_runtime.checkpoint_identity,
            agent_authority_json=agent_authority_json,
            agent_scope=agent_scope,
            scope_plan=scope_plan,
            allowed_roots=allowed_roots,
            checkpoint_recorder=checkpoint_recorder,
        )
        configure_d6_variable_durable_hooks(
            prepared.variable_runtime.runtime_adapter,
            prepared.variable_runtime.checkpoint_context_json,
            agent_action_handler=handlers[2],
        )
        execution_identity = prepared.variable_runtime.checkpoint_identity
        observation = open_d6_node_observation_attempt(
            root,
            root_run_id=manifest.run_id,
            root_workflow_id=manifest.workflow_id,
            request_digest=manifest.request_digest,
            graph_sha256=manifest.graph_sha256,
            execution_identity=execution_identity,
            invocation_sha256=binding.invocation_sha256,
            max_tasks=manifest.max_tasks,
        )
        diagnostic_sink = None
        try:
            diagnostic_sink = workflow_diagnostic_sink(
                root,
                d6_workflow_diagnostic_identity(manifest),
            )
        except Exception:
            diagnostic_sink = None
        try:
            from .strict_executor import _pinned_task_map

            diagnostic_observer = _workflow_diagnostic_observer(
                observation,
                diagnostic_sink,
                _pinned_task_map(revision.definition),
                execution_id=binding.child_execution_id,
                workflow_id=binding.child_workflow_id,
            )
        except Exception:
            diagnostic_observer = observation.observe
        try:
            interpreter = Interpreter(
                revision.definition,
                max_tasks=manifest.max_tasks,
                max_live_codex_jobs=binding.child_max_live_codex_jobs,
                strict_variable_runtime=prepared.variable_runtime.runtime_adapter,
                _structured_loop_plan=scope_plan,
                _d6_child_call_handler=handlers[0],
                _d6_pure_action_handler=handlers[1],
                _d6_agent_action_handler=handlers[2],
                _d6_git_action_handler=handlers[3],
                execution_checkpoint_hook=(
                    checkpoint_recorder.record if checkpoint_recorder is not None else None
                ),
                debug_boundary_hook=(
                    None if debug_boundary is None else debug_boundary.before_node
                ),
                _allow_d6_calls=True,
                _d6_observation_enabled=True,
                observer=diagnostic_observer,
            )
            raw_result = interpreter.run(durable_input.normalized_input)
            try:
                validated = validate_output(contract, raw_result)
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
            result_json = canonical_json(validated)
            result_envelope = canonical_json(
                {
                    "version": 1,
                    "workflow_id": workflow_id,
                    "parent_workflow_id": binding.parent_workflow_id,
                    "invocation_sha256": binding.invocation_sha256,
                    "binding_sha256": binding.binding_sha256,
                    "result_json": result_json,
                    "result_sha256": sha256_json(validated),
                }
            )
            observation.attempt_returned()
            return result_envelope
        except BaseException:
            observation.attempt_raised()
            raise
        finally:
            observation.close()
    except D6NativeExecutionError:
        raise
    except Exception:
        raise D6NativeExecutionError() from None


__all__ = [
    "D6NativeExecutionError",
    "execute_d6_native_child_workflow",
    "execute_d6_native_root_workflow",
]
