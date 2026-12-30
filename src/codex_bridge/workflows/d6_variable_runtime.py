"""Private D6 variable adapters and durable hooks for the isolated I3-B slice."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from dbos import DBOS

from .contracts import (
    CompiledContract,
    canonical_json,
    compile_contract,
    parse_strict_json,
    sha256_json,
)
from .d6_child_snapshot import (
    D6PinnedRevisionSnapshot,
    D6PinnedSnapshotError,
    D6VerifiedPinnedSnapshotV1,
)
from .strict_definitions import StrictDefinitionRevision
from .strict_manifest import _parse_manifest_timestamp
from .strict_variable_mutations import StrictWorkflowVariableMutationStore
from .strict_variable_runtime import StrictWorkflowVariableRuntimeAdapter
from .strict_variables import (
    StrictWorkflowRunBindingInput,
    _format_utc_timestamp,
    _is_symlink_or_junction,
)
from .structured_loops import StructuredLoopError, StructuredLoopPlan, compile_structured_loop_plan

_VARIABLES_FILENAME = "variables.sqlite"
_VARIABLE_STORE_SCHEMA_VERSION = 1
_VARIABLE_CHECKPOINT_VERSION = 1


class D6VariableRuntimeError(RuntimeError):
    """Value-free error for the isolated D6 variable runtime."""

    def __init__(self) -> None:
        super().__init__("D6 variable runtime is invalid or unavailable")


class D6WorkflowVariableRuntimeAdapter(StrictWorkflowVariableRuntimeAdapter):
    """Reuse the D1 adapter while supplying a private v3/child checkpoint identity."""

    def __init__(self, *args: Any, checkpoint_identity: dict[str, Any], **kwargs: Any) -> None:
        try:
            if type(checkpoint_identity) is not dict:
                raise D6VariableRuntimeError()
            max_tasks = kwargs.pop("d6_max_tasks", None)
            max_live_codex_jobs = kwargs.pop("d6_max_live_codex_jobs", None)
            if max_tasks is not None and (type(max_tasks) is not int or max_tasks < 1):
                raise D6VariableRuntimeError()
            if max_live_codex_jobs is not None and (
                type(max_live_codex_jobs) is not int or not 1 <= max_live_codex_jobs <= 10
            ):
                raise D6VariableRuntimeError()
            self._d6_checkpoint_identity_json = canonical_json(checkpoint_identity)
            self._d6_max_tasks = max_tasks
            self._d6_max_live_codex_jobs = max_live_codex_jobs
            super().__init__(*args, **kwargs)
        except D6VariableRuntimeError:
            raise
        except Exception:
            raise D6VariableRuntimeError() from None

    @property
    def checkpoint_identity(self) -> dict[str, object]:
        value = parse_strict_json(self._d6_checkpoint_identity_json)
        if type(value) is not dict:
            raise D6VariableRuntimeError()
        return copy.deepcopy(value)

    @property
    def max_tasks(self) -> int:
        value = self._d6_max_tasks
        return super().max_tasks if value is None else value

    @property
    def max_live_codex_jobs(self) -> int:
        value = self._d6_max_live_codex_jobs
        return super().max_live_codex_jobs if value is None else value


@dataclass(frozen=True, slots=True, repr=False)
class D6VariableRuntimeContextV1:
    runtime_adapter: D6WorkflowVariableRuntimeAdapter
    checkpoint_context_json: str

    def __repr__(self) -> str:
        return "D6VariableRuntimeContextV1(<verified>)"


def d6_variable_checkpoint_context_json(
    *,
    root_directory: Path,
    binding: StrictWorkflowRunBindingInput,
    contract: CompiledContract,
    checkpoint_identity: dict[str, Any],
    d5_plan_sha256: str | None = None,
    max_tasks: int | None = None,
    max_live_codex_jobs: int | None = None,
) -> str:
    """Serialize only the verified scope inputs needed to reopen an I3-B step."""
    try:
        if type(contract) is not CompiledContract or type(checkpoint_identity) is not dict:
            raise D6VariableRuntimeError()
        if (
            checkpoint_identity.get("run_id") != binding.run_id
            or checkpoint_identity.get("workflow_id") != binding.workflow_id
            or checkpoint_identity.get("definition_id") != binding.definition_id
            or checkpoint_identity.get("definition_revision") != binding.definition_revision
            or checkpoint_identity.get("contract_sha256") != binding.contract_sha256
            or checkpoint_identity.get("binding_digest") != binding.binding_digest
            or checkpoint_identity.get("normalized_input_sha256") != binding.normalized_input_sha256
            or checkpoint_identity.get("execution_kind") not in {"d6-root-v1", "d6-child-v1"}
        ):
            raise D6VariableRuntimeError()
        store_binding = {
            "run_id": binding.run_id,
            "workflow_id": binding.workflow_id,
            "definition_id": binding.definition_id,
            "definition_revision": binding.definition_revision,
            "contract_sha256": binding.contract_sha256,
            "binding_digest": binding.binding_digest,
            "normalized_input_sha256": binding.normalized_input_sha256,
            "created_at": _format_utc_timestamp(binding.created_at),
            "run_format_version": binding.run_format_version,
            "store_schema_version": binding.store_schema_version,
        }
        context: dict[str, Any] = {
            "version": 2 if d5_plan_sha256 is not None else _VARIABLE_CHECKPOINT_VERSION,
            "root_directory": str(root_directory.resolve(strict=True)),
            "checkpoint_identity": checkpoint_identity,
            "store_binding": store_binding,
            "contract_json": contract.contract_json_canonical,
        }
        if d5_plan_sha256 is not None:
            if (
                type(d5_plan_sha256) is not str
                or len(d5_plan_sha256) != 64
                or any(character not in "0123456789abcdef" for character in d5_plan_sha256)
                or type(max_tasks) is not int
                or max_tasks < 1
                or type(max_live_codex_jobs) is not int
                or not 1 <= max_live_codex_jobs <= 10
            ):
                raise D6VariableRuntimeError()
            context["version"] = 3
            context["d5_plan_sha256"] = d5_plan_sha256
            context["max_tasks"] = max_tasks
            context["max_live_codex_jobs"] = max_live_codex_jobs
        return canonical_json(context)
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def open_d6_root_variable_runtime(
    snapshot: D6VerifiedPinnedSnapshotV1,
    revision: StrictDefinitionRevision,
    checkpoint_identity: dict[str, Any],
    scope_plan: StructuredLoopPlan | None = None,
) -> D6VariableRuntimeContextV1:
    """Open, never initialize, the root's explicitly prepared D1 variable store."""
    try:
        context = snapshot.context
        manifest = context.manifest
        contract = revision.contract
        compiled_plan = compile_structured_loop_plan(
            revision.definition,
            strict_contract=contract,
        )
        expected_scope_plan = compiled_plan if compiled_plan.is_d5_revision else None
        if scope_plan is not None and scope_plan != expected_scope_plan:
            raise D6VariableRuntimeError()
        scope_plan = expected_scope_plan
        root_path = snapshot.directory.parent
        if _is_symlink_or_junction(root_path):
            raise D6VariableRuntimeError()
        root_directory = root_path.resolve(strict=True)
        expected_identity = {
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
        if (
            type(contract) is not CompiledContract
            or type(checkpoint_identity) is not dict
            or canonical_json(checkpoint_identity) != canonical_json(expected_identity)
            or revision.definition_id != manifest.definition_id
            or revision.revision != manifest.definition_revision
            or revision.contract_sha256 != manifest.contract_sha256
            or revision.binding_digest != manifest.binding_digest
            or manifest.variable_store_filename != _VARIABLES_FILENAME
            or manifest.variable_store_schema_version != _VARIABLE_STORE_SCHEMA_VERSION
            or snapshot.root_input is None
            or sha256_json(snapshot.root_input) != manifest.normalized_input_sha256
            or _is_symlink_or_junction(root_directory)
        ):
            raise D6VariableRuntimeError()
        binding = StrictWorkflowRunBindingInput(
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
            created_at=_parse_manifest_timestamp(manifest.created_at),
            run_format_version=2,
            store_schema_version=manifest.variable_store_schema_version,
        )
        store = StrictWorkflowVariableMutationStore(root_directory, binding, contract)
        store.verify_complete_state_readonly()
        adapter = D6WorkflowVariableRuntimeAdapter(
            root_directory,
            contract,
            store,
            normalized_input=snapshot.root_input,
            pinned_definition=revision.definition,
            scope_plan=scope_plan,
            checkpoint_identity=checkpoint_identity,
            d6_max_tasks=manifest.max_tasks,
            d6_max_live_codex_jobs=manifest.max_live_codex_jobs,
        )
        plan_sha256 = None
        if scope_plan is not None:
            from .strict_executor import _d5_plan_sha256

            plan_sha256 = _d5_plan_sha256(adapter)
        durable_context = d6_variable_checkpoint_context_json(
            root_directory=root_directory,
            binding=binding,
            contract=contract,
            checkpoint_identity=checkpoint_identity,
            d5_plan_sha256=plan_sha256,
            max_tasks=manifest.max_tasks if scope_plan is not None else None,
            max_live_codex_jobs=(manifest.max_live_codex_jobs if scope_plan is not None else None),
        )
        return D6VariableRuntimeContextV1(adapter, durable_context)
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def _step_name(kind: str, identity: object) -> str:
    digest = sha256_json({"domain": "codexbridge-d6-variable-step-v1", "identity": identity})
    return f"d6-variable-{kind}-{digest}"


@cache
def _projection_step(name: str) -> Any:
    return DBOS.step(name=name)(_projection_step_body)


@cache
def _prepare_step(name: str) -> Any:
    return DBOS.step(name=name)(_prepare_step_body)


@cache
def _apply_step(name: str) -> Any:
    return DBOS.step(name=name)(_apply_step_body)


@cache
def _d5_checkpoint_step(name: str) -> Any:
    return DBOS.step(name=name)(_d5_checkpoint_step_body)


def _configure_d6_d5_checkpoint_provider(
    adapter: D6WorkflowVariableRuntimeAdapter,
    checkpoint_context_json: str,
    context: dict[str, Any],
    agent_action_handler: Callable[..., Any] | None,
) -> None:
    try:
        from .strict_executor import (
            _d5_checkpoint_identity,
            _d5_plan_sha256,
            _execute_d5_scoped_mutation,
            _run_d5_checkpoint_step,
        )

        identity = context["checkpoint_identity"]
        plan_sha256 = context["d5_plan_sha256"]
        if (
            adapter._scope_plan is None
            or not adapter._scope_plan.is_d5_revision
            or _d5_plan_sha256(adapter) != plan_sha256
        ):
            raise D6VariableRuntimeError()

        def checkpoint_runner(
            action: str,
            action_identity: str,
            payload: dict[str, Any],
            payload_sha256: str,
        ) -> Any:
            step_identity = {
                "binding_identity": identity,
                "plan_sha256": plan_sha256,
                "action_identity": action_identity,
            }
            step_name = _step_name("d5-checkpoint", step_identity)
            return _d5_checkpoint_step(step_name)(
                checkpoint_context_json,
                identity,
                plan_sha256,
                action,
                action_identity,
                payload,
                payload_sha256,
            )

        def run_checkpoint(action: str, payload: dict[str, Any]) -> Any:
            return _run_d5_checkpoint_step(
                context["root_directory"],
                identity["run_id"],
                [],
                identity,
                plan_sha256,
                action,
                payload,
                checkpoint_runner=checkpoint_runner,
            )

        def scoped_checkpoint_runner(action: str, payload: dict[str, Any]) -> Any:
            return checkpoint_runner(
                action,
                _d5_checkpoint_identity(action, payload),
                payload,
                sha256_json(payload),
            )

        def provider(action: str, *arguments: Any) -> Any:
            if action == "agent_action":
                if agent_action_handler is None or len(arguments) != 7:
                    raise D6VariableRuntimeError()
                return agent_action_handler(*arguments)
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
                    scope_path,
                    task_ordinal,
                ) = arguments
                if (
                    type(task_identity) is not str
                    or not task_identity
                    or type(task_name) is not str
                    or not task_name
                    or type(scope_path) is not str
                    or not scope_path
                    or type(task_ordinal) is not int
                    or task_ordinal < 1
                ):
                    raise D6VariableRuntimeError()
                task_prefix = f"{scope_path}["
                task_suffix = f"].{task_name}"
                if not task_identity.startswith(task_prefix) or not task_identity.endswith(
                    task_suffix
                ):
                    raise D6VariableRuntimeError()
                task_index = task_identity[len(task_prefix) : -len(task_suffix)]
                if not task_index.isascii() or not task_index.isdigit():
                    raise D6VariableRuntimeError()
                # Preserve the legacy D6 payload shape and its durable checkpoint digest.
                payload = {
                    "task_identity": task_identity,
                    "task_name": task_name,
                    "operation": operation,
                    "task_spec": task_spec,
                    "input": input_data,
                    "variables": variables,
                    "node_id": node_id,
                    "iteration_vector": list(vector),
                }
            elif action == "scoped_mutation":
                arguments_value, node_id, phase, vector = arguments
                return _execute_d5_scoped_mutation(
                    adapter,
                    state_root=context["root_directory"],
                    run_id=identity["run_id"],
                    roots=[],
                    identity=identity,
                    plan_sha256=plan_sha256,
                    arguments=arguments_value,
                    node_id=node_id,
                    phase=phase,
                    iteration_vector=tuple(vector),
                    checkpoint_runner=scoped_checkpoint_runner,
                )
            else:
                raise D6VariableRuntimeError()
            return run_checkpoint(action, payload)

        adapter.configure_d5_checkpoint_provider(provider)
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def _d5_checkpoint_step_body(
    checkpoint_context_json: str,
    expected_identity: dict[str, Any],
    expected_plan_sha256: str,
    action: str,
    action_identity: str,
    payload: dict[str, Any],
    payload_sha256: str,
) -> dict[str, Any]:
    try:
        context = _parse_checkpoint_context(checkpoint_context_json)
        if (
            context["version"] != 3
            or context["d5_plan_sha256"] != expected_plan_sha256
            or canonical_json(context["checkpoint_identity"]) != canonical_json(expected_identity)
        ):
            raise D6VariableRuntimeError()
        adapter, _store = _open_step_runtime(context)
        from .strict_executor import _execute_d5_checkpoint_for_verified_adapter

        return _execute_d5_checkpoint_for_verified_adapter(
            adapter,
            expected_identity,
            expected_plan_sha256,
            action,
            action_identity,
            payload,
            payload_sha256,
        )
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def configure_d6_variable_durable_hooks(
    adapter: D6WorkflowVariableRuntimeAdapter,
    checkpoint_context_json: str,
    *,
    agent_action_handler: Callable[..., Any] | None = None,
) -> None:
    """Connect the existing D1 prepare/apply/history API to D6-only DBOS steps."""
    try:
        context = _parse_checkpoint_context(checkpoint_context_json)
        identity = context["checkpoint_identity"]
        if canonical_json(adapter.checkpoint_identity) != canonical_json(identity):
            raise D6VariableRuntimeError()

        def projection_provider(
            phase: str, node_id: str, vector: tuple[int, ...], phase_id: str
        ) -> dict[str, Any]:
            key = {"identity": identity, "phase_id": phase_id}
            checkpoint = _projection_step(_step_name("projection", key))(
                checkpoint_context_json,
                phase,
                node_id,
                list(vector),
                phase_id,
            )
            checkpoint = _validate_envelope(
                checkpoint,
                "projection",
                identity,
                {"phase", "node_id", "iteration_vector", "phase_id", "projection"},
            )
            if (
                checkpoint["phase"] != phase
                or checkpoint["node_id"] != node_id
                or checkpoint["iteration_vector"] != list(vector)
                or checkpoint["phase_id"] != phase_id
                or type(checkpoint["projection"]) is not dict
            ):
                raise D6VariableRuntimeError()
            return checkpoint["projection"]

        def prepare_provider(
            arguments: dict[str, Any], node_id: str, vector: tuple[int, ...]
        ) -> Any:
            detached = parse_strict_json(canonical_json(arguments))
            digest = sha256_json(detached)
            key = {
                "identity": identity,
                "node_id": node_id,
                "iteration_vector": list(vector),
            }
            checkpoint = _prepare_step(_step_name("prepare", key))(
                checkpoint_context_json,
                detached,
                node_id,
                list(vector),
                digest,
            )
            checkpoint = _validate_envelope(
                checkpoint,
                "prepare",
                identity,
                {"node_id", "iteration_vector", "evaluated_arguments_sha256", "prepared"},
            )
            if (
                checkpoint["node_id"] != node_id
                or checkpoint["iteration_vector"] != list(vector)
                or checkpoint["evaluated_arguments_sha256"] != digest
                or type(checkpoint["prepared"]) is not dict
            ):
                raise D6VariableRuntimeError()
            return adapter.restore_prepared_mutation(
                checkpoint["prepared"],
                node_id=node_id,
                iteration_vector=vector,
                evaluated_arguments_sha256=digest,
            )

        def apply_provider(prepared: Any) -> dict[str, Any]:
            payload = adapter.serialize_prepared_mutation(prepared)
            node_id = prepared.context.node_path
            vector = list(prepared.context.iteration_vector)
            execution_key = str(payload["execution_key"])
            checkpoint = _apply_step(
                _step_name("apply", {"identity": identity, "key": execution_key})
            )(
                checkpoint_context_json,
                payload,
                node_id,
                vector,
                execution_key,
            )
            checkpoint = _validate_envelope(
                checkpoint,
                "apply",
                identity,
                {"node_id", "iteration_vector", "execution_key", "result"},
            )
            if (
                checkpoint["node_id"] != node_id
                or checkpoint["iteration_vector"] != vector
                or checkpoint["execution_key"] != execution_key
                or type(checkpoint["result"]) is not dict
            ):
                raise D6VariableRuntimeError()
            historical = adapter.verify_historical_prepared_readonly(prepared)
            if canonical_json(historical) != canonical_json(checkpoint["result"]):
                raise D6VariableRuntimeError()
            return historical

        adapter.configure_durable_hooks(
            projection_provider=projection_provider,
            prepare_provider=prepare_provider,
            apply_provider=apply_provider,
            task_provider=lambda *_args: (_ for _ in ()).throw(D6VariableRuntimeError()),
        )
        if context["version"] == 3:
            _configure_d6_d5_checkpoint_provider(
                adapter,
                checkpoint_context_json,
                context,
                agent_action_handler,
            )
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def _projection_step_body(
    checkpoint_context_json: str,
    phase: str,
    node_id: str,
    iteration_vector: list[int],
    phase_id: str,
) -> dict[str, Any]:
    try:
        context = _parse_checkpoint_context(checkpoint_context_json)
        adapter, _store = _open_step_runtime(context)
        projection = adapter.projection_for_phase(phase, node_id, iteration_vector)
        return _envelope(
            "projection",
            context["checkpoint_identity"],
            {
                "phase": phase,
                "node_id": node_id,
                "iteration_vector": iteration_vector,
                "phase_id": phase_id,
                "projection": projection["workflow"],
            },
        )
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def _prepare_step_body(
    checkpoint_context_json: str,
    arguments: dict[str, Any],
    node_id: str,
    iteration_vector: list[int],
    evaluated_arguments_sha256: str,
) -> dict[str, Any]:
    try:
        context = _parse_checkpoint_context(checkpoint_context_json)
        adapter, _store = _open_step_runtime(context)
        if (
            type(arguments) is not dict
            or sha256_json(arguments) != evaluated_arguments_sha256
            or type(node_id) is not str
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
        ):
            raise D6VariableRuntimeError()
        prepared = adapter.prepare_mutation(
            arguments,
            node_id=node_id,
            iteration_vector=iteration_vector,
        )
        return _envelope(
            "prepare",
            context["checkpoint_identity"],
            {
                "node_id": node_id,
                "iteration_vector": iteration_vector,
                "evaluated_arguments_sha256": evaluated_arguments_sha256,
                "prepared": adapter.serialize_prepared_mutation(prepared),
            },
        )
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def _apply_step_body(
    checkpoint_context_json: str,
    payload: dict[str, Any],
    node_id: str,
    iteration_vector: list[int],
    execution_key: str,
) -> dict[str, Any]:
    try:
        context = _parse_checkpoint_context(checkpoint_context_json)
        adapter, store = _open_step_runtime(context)
        prepared = adapter.restore_prepared_mutation(
            payload,
            node_id=node_id,
            iteration_vector=iteration_vector,
        )
        if store.execution_key_for(prepared.context) != execution_key:
            raise D6VariableRuntimeError()
        result = adapter.apply_prepared(prepared)
        return _envelope(
            "apply",
            context["checkpoint_identity"],
            {
                "node_id": node_id,
                "iteration_vector": iteration_vector,
                "execution_key": execution_key,
                "result": result,
            },
        )
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def _parse_checkpoint_context(payload: str) -> dict[str, Any]:
    value = parse_strict_json(payload)
    expected_fields = {
        "version",
        "root_directory",
        "checkpoint_identity",
        "store_binding",
        "contract_json",
    }
    if type(value) is dict and value.get("version") == 2:
        expected_fields.add("d5_plan_sha256")
    if type(value) is dict and value.get("version") == 3:
        expected_fields.update({"d5_plan_sha256", "max_tasks", "max_live_codex_jobs"})
    if (
        type(value) is not dict
        or set(value) != expected_fields
        or type(value["version"]) is not int
        or value["version"] not in {_VARIABLE_CHECKPOINT_VERSION, 2, 3}
        or type(value["root_directory"]) is not str
        or type(value["checkpoint_identity"]) is not dict
        or type(value["store_binding"]) is not dict
        or type(value["contract_json"]) is not str
        or (
            value["version"] in {2, 3}
            and (
                type(value["d5_plan_sha256"]) is not str
                or len(value["d5_plan_sha256"]) != 64
                or any(character not in "0123456789abcdef" for character in value["d5_plan_sha256"])
            )
        )
        or (
            value["version"] == 3
            and (
                type(value["max_tasks"]) is not int
                or value["max_tasks"] < 1
                or type(value["max_live_codex_jobs"]) is not int
                or not 1 <= value["max_live_codex_jobs"] <= 10
            )
        )
        or canonical_json(value) != payload
    ):
        raise D6VariableRuntimeError()
    return value


def _open_step_runtime(
    context: dict[str, Any],
) -> tuple[D6WorkflowVariableRuntimeAdapter, StrictWorkflowVariableMutationStore]:
    identity = context["checkpoint_identity"]
    binding_data = context["store_binding"]
    root = Path(context["root_directory"])
    run_kind = identity.get("execution_kind")
    children: Path | None = None
    if run_kind == "d6-root-v1":
        directory = root
    elif run_kind == "d6-child-v1":
        child_id = identity.get("child_execution_id")
        if type(child_id) is not str or identity.get("run_id") != child_id:
            raise D6VariableRuntimeError()
        children = root / "children"
        directory = children / child_id
    else:
        raise D6VariableRuntimeError()
    if (
        _is_symlink_or_junction(root)
        or (
            children is not None
            and (
                _is_symlink_or_junction(children)
                or not children.is_dir()
                or children.resolve(strict=True).parent != root.resolve(strict=True)
            )
        )
        or _is_symlink_or_junction(directory)
        or not directory.is_dir()
        or directory.resolve(strict=True).parent != directory.parent.resolve(strict=True)
    ):
        raise D6VariableRuntimeError()
    expected_fields = {
        "run_id",
        "workflow_id",
        "definition_id",
        "definition_revision",
        "contract_sha256",
        "binding_digest",
        "normalized_input_sha256",
        "created_at",
        "run_format_version",
        "store_schema_version",
    }
    if set(binding_data) != expected_fields:
        raise D6VariableRuntimeError()
    if any(
        identity.get(identity_name) != binding_data[binding_name]
        for identity_name, binding_name in (
            ("run_id", "run_id"),
            ("workflow_id", "workflow_id"),
            ("definition_id", "definition_id"),
            ("definition_revision", "definition_revision"),
            ("contract_sha256", "contract_sha256"),
            ("binding_digest", "binding_digest"),
            ("normalized_input_sha256", "normalized_input_sha256"),
        )
    ):
        raise D6VariableRuntimeError()
    contract_json = context["contract_json"]
    raw_contract = parse_strict_json(contract_json)
    if type(raw_contract) is not dict:
        raise D6VariableRuntimeError()
    contract = compile_contract(raw_contract)
    if (
        contract.contract_json_canonical != contract_json
        or contract.contract_sha256 != binding_data["contract_sha256"]
    ):
        raise D6VariableRuntimeError()
    binding = StrictWorkflowRunBindingInput(
        run_id=binding_data["run_id"],
        workflow_id=binding_data["workflow_id"],
        definition_id=binding_data["definition_id"],
        definition_revision=binding_data["definition_revision"],
        contract_sha256=binding_data["contract_sha256"],
        binding_digest=binding_data["binding_digest"],
        normalized_input_sha256=binding_data["normalized_input_sha256"],
        created_at=_parse_manifest_timestamp(binding_data["created_at"]),
        run_format_version=binding_data["run_format_version"],
        store_schema_version=binding_data["store_schema_version"],
    )
    store = StrictWorkflowVariableMutationStore(directory, binding, contract)
    pinned_definition = None
    scope_plan = None
    if context["version"] in {2, 3}:
        try:
            revision = D6PinnedRevisionSnapshot.read_exact_revision_for_checkpoint(
                root,
                identity,
            )
            if (
                revision.contract is None
                or revision.contract.contract_sha256 != contract.contract_sha256
                or revision.contract_json_canonical != contract.contract_json_canonical
                or revision.binding_digest != binding.binding_digest
                or (
                    context["version"] == 3
                    and revision.max_live_codex_jobs != context["max_live_codex_jobs"]
                )
            ):
                raise D6VariableRuntimeError()
            compiled_plan = compile_structured_loop_plan(
                revision.definition,
                strict_contract=contract,
            )
            if not compiled_plan.is_d5_revision:
                raise D6VariableRuntimeError()
            pinned_definition = revision.definition
            scope_plan = compiled_plan
        except (D6PinnedSnapshotError, StructuredLoopError):
            raise D6VariableRuntimeError() from None
    adapter = D6WorkflowVariableRuntimeAdapter(
        directory,
        contract,
        store,
        pinned_definition=pinned_definition,
        scope_plan=scope_plan,
        checkpoint_identity=identity,
        d6_max_tasks=(context["max_tasks"] if context["version"] == 3 else None),
        d6_max_live_codex_jobs=(
            context["max_live_codex_jobs"] if context["version"] == 3 else None
        ),
    )
    if scope_plan is not None:
        from .strict_executor import _d5_plan_sha256

        if _d5_plan_sha256(adapter) != context["d5_plan_sha256"]:
            raise D6VariableRuntimeError()
    return adapter, store


def _envelope(kind: str, identity: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    return {
        "checkpoint_version": _VARIABLE_CHECKPOINT_VERSION,
        "kind": f"d6_variable_{kind}",
        "binding_identity": identity,
        **fields,
    }


def _validate_envelope(
    value: object,
    kind: str,
    identity: dict[str, Any],
    fields: set[str],
) -> dict[str, Any]:
    expected = {"checkpoint_version", "kind", "binding_identity"} | fields
    if (
        type(value) is not dict
        or set(value) != expected
        or value["checkpoint_version"] != _VARIABLE_CHECKPOINT_VERSION
        or value["kind"] != f"d6_variable_{kind}"
        or canonical_json(value["binding_identity"]) != canonical_json(identity)
    ):
        raise D6VariableRuntimeError()
    return value


__all__ = [
    "D6VariableRuntimeContextV1",
    "D6VariableRuntimeError",
    "D6WorkflowVariableRuntimeAdapter",
    "configure_d6_variable_durable_hooks",
    "d6_variable_checkpoint_context_json",
    "open_d6_root_variable_runtime",
]
