"""Narrow direct-runtime adapter for verified strict variable snapshots.

This adapter is for isolated I7-B evaluation only. It does not start a worker,
create a reservation, or provide durable replay across Interpreter restarts.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import strict_variable_frames as _frames
from .contracts import (
    CompiledContract,
    ContractResourceLimit,
    canonical_json,
    parse_strict_json,
    sha256_json,
)
from .strict_manifest import (
    StrictWorkflowManifestV2,
    _run_binding_input,
    parse_strict_manifest_v2,
)
from .strict_reader_gate import _read_manifest_bytes, verify_strict_reserved_readonly
from .strict_variable_logic import (
    StrictVariableLogicError,
    StrictVariableLogicResourceLimit,
    _pointer_segments,
    resolve_variable_declaration,
    resolve_variable_declarations,
)
from .strict_variable_mutations import (
    MutationContext,
    StrictWorkflowScopeFrameReference,
    StrictWorkflowVariableMutationStore,
    StrictWorkflowVariableNeedsReconciliation,
    StrictWorkflowVariableResourceLimit,
)
from .strict_variables import (
    StrictWorkflowVariableError,
    StrictWorkflowVariableInvalidMetadata,
    StrictWorkflowVariableStorageUnavailable,
)

if TYPE_CHECKING:
    from .structured_loops import StructuredLoopPlan

_OPERATIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "initialize": (frozenset({"value"}), frozenset()),
    "assign": (frozenset({"value"}), frozenset()),
    "increment": (frozenset(), frozenset({"by"})),
    "decrement": (frozenset(), frozenset({"by"})),
    "append": (frozenset({"value"}), frozenset()),
    "object_set": (frozenset({"path", "value"}), frozenset()),
    "object_delete": (frozenset({"path"}), frozenset()),
    "variable_delete": (frozenset(), frozenset()),
}


def _startup_measure(name: str) -> AbstractContextManager[None]:
    from .worker_startup_diagnostics import WorkerStartupSubstage, worker_startup_measure

    return worker_startup_measure(WorkerStartupSubstage(name))


def _scope_runtime_error(error: Exception) -> StrictVariableRuntimeError:
    if isinstance(error, StrictVariableRuntimeError):
        return error
    if isinstance(error, (StrictWorkflowVariableResourceLimit, ContractResourceLimit)):
        return StrictVariableRuntimeError("strict_variable_resource_limit")
    if isinstance(error, (StrictWorkflowVariableStorageUnavailable,)):
        return StrictVariableRuntimeError("strict_variable_storage_unavailable")
    if isinstance(error, StrictWorkflowVariableInvalidMetadata):
        return StrictVariableRuntimeError("strict_variable_invalid")
    if isinstance(error, (StrictWorkflowVariableNeedsReconciliation, StrictWorkflowVariableError)):
        return StrictVariableRuntimeError("strict_variable_needs_reconciliation")
    if isinstance(error, StrictVariableLogicResourceLimit):
        return StrictVariableRuntimeError("strict_variable_resource_limit")
    if isinstance(error, StrictVariableLogicError):
        return StrictVariableRuntimeError("strict_variable_invalid")
    from .structured_loops import StructuredLoopError

    if isinstance(error, StructuredLoopError):
        return StrictVariableRuntimeError("strict_variable_invalid")
    return StrictVariableRuntimeError("strict_variable_invalid")


class StrictVariableRuntimeError(RuntimeError):
    """Stable value-free error returned by the I7-B adapter."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__("Strict workflow variable operation is unavailable.")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<{self.reason_code}>)"


def checkpoint_identity_from_manifest(
    manifest: StrictWorkflowManifestV2,
) -> dict[str, object]:
    """Build the shared DBOS and Agent ledger binding from a verified manifest."""
    if type(manifest) is not StrictWorkflowManifestV2:
        raise StrictVariableRuntimeError("strict_variable_run_invalid")
    return {
        "run_id": manifest.run_id,
        "workflow_id": manifest.workflow_id,
        "definition_id": manifest.definition_id,
        "definition_revision": manifest.definition_revision,
        "request_digest": manifest.request_digest,
        "source_sha256": manifest.source_sha256,
        "contract_sha256": manifest.contract_sha256,
        "binding_digest": manifest.binding_digest,
        "normalized_input_sha256": manifest.normalized_input_sha256,
    }


@dataclass(frozen=True, slots=True, repr=False)
class PreparedStrictVariableMutation:
    """Detached apply arguments captured before the I4 ledger transaction."""

    context: MutationContext = field(repr=False)
    declaration_id: str = field(repr=False)
    operation: str = field(repr=False)
    expected_before_version: int = field(repr=False)
    expected_before_digest: str | None = field(repr=False)
    evaluated_arguments_sha256: str = field(repr=False)
    _operation_args_json: str = field(repr=False)
    owner_scope: str = field(default="workflow", repr=False)
    scope_phase: str | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        return "PreparedStrictVariableMutation(<redacted>)"


class StrictWorkflowVariableRuntimeAdapter:
    """Apply OWS root-scope variable calls through the existing I4 ledger."""

    def __init__(
        self,
        run_directory: Path,
        compiled_contract: CompiledContract,
        store: StrictWorkflowVariableMutationStore,
        *,
        projection_provider: Callable[[str], Mapping[str, Any]] | None = None,
        normalized_input: dict[str, Any] | None = None,
        verified_manifest: StrictWorkflowManifestV2 | None = None,
        pinned_definition: dict[str, Any] | None = None,
        scope_plan: StructuredLoopPlan | None = None,
    ) -> None:
        self._run_directory = Path(run_directory)
        self.compiled_contract = compiled_contract
        self._store = store
        self._projection_provider = projection_provider
        self._normalized_input = copy.deepcopy(normalized_input)
        self._verified_manifest = verified_manifest
        self.pinned_definition = copy.deepcopy(pinned_definition) if pinned_definition else None
        self._scope_plan = scope_plan
        if scope_plan is not None:
            from .structured_loops import StructuredLoopPlan

            if not isinstance(scope_plan, StructuredLoopPlan) or not scope_plan.is_d5_revision:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            plan_declarations = {
                (item.declaration_id, item.owner_scope) for item in scope_plan.declarations
            }
            contract_declarations = {
                (item.declaration_id, item.owner_scope)
                for item in resolve_variable_declarations(compiled_contract)
            }
            if plan_declarations != contract_declarations:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            if self.pinned_definition is not None:
                from .structured_loops import compile_structured_loop_plan

                try:
                    pinned_plan = compile_structured_loop_plan(
                        self.pinned_definition,
                        strict_contract=compiled_contract,
                    )
                except Exception:
                    raise StrictVariableRuntimeError("strict_variable_invalid") from None
                if pinned_plan != scope_plan:
                    raise StrictVariableRuntimeError("strict_variable_invalid")
        self._durable_projection_provider: Callable[..., Mapping[str, Any]] | None = None
        self._durable_prepare_provider: Callable[..., PreparedStrictVariableMutation] | None = None
        self._durable_apply_provider: (
            Callable[[PreparedStrictVariableMutation], dict[str, Any]] | None
        ) = None
        self._durable_task_provider: Callable[..., Any] | None = None
        self._durable_d5_checkpoint_provider: Callable[..., Any] | None = None
        self._workflow_names = frozenset(
            variable["declaration_id"]
            for variable in compiled_contract.variables
            if variable.get("owner_scope") == "workflow"
            and type(variable.get("declaration_id")) is str
        )

    @classmethod
    def from_reserved_run(
        cls,
        state_root: Path,
        run_id: str,
        *,
        expected_workflow_id: str,
        expected_request_digest: str,
        allowed_roots: tuple[str, ...],
        projection_provider: Callable[[str], Mapping[str, Any]] | None = None,
        scope_plan: StructuredLoopPlan | None = None,
    ) -> StrictWorkflowVariableRuntimeAdapter:
        """Verify a reserved run through I5 before attaching the I4 store."""
        try:
            manifest_bytes = _read_manifest_bytes(Path(state_root), run_id)
            return cls._from_reserved_manifest_bytes(
                Path(state_root),
                run_id,
                manifest_bytes,
                expected_workflow_id=expected_workflow_id,
                expected_request_digest=expected_request_digest,
                allowed_roots=allowed_roots,
                projection_provider=projection_provider,
                scope_plan=scope_plan,
            )
        except StrictVariableRuntimeError:
            raise
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_run_invalid") from None

    @classmethod
    def from_manifest_claim(
        cls,
        state_root: Path,
        run_id: str,
        *,
        allowed_roots: tuple[str, ...],
        scope_plan: StructuredLoopPlan | None = None,
    ) -> StrictWorkflowVariableRuntimeAdapter:
        """Use only identity claims read from the reserved manifest itself."""
        try:
            with _startup_measure("strict_variable_manifest_read"):
                manifest_bytes = _read_manifest_bytes(Path(state_root), run_id)
            with _startup_measure("strict_variable_manifest_parse"):
                claim = parse_strict_manifest_v2(manifest_bytes)
            return cls._from_reserved_manifest_bytes(
                Path(state_root),
                run_id,
                manifest_bytes,
                expected_workflow_id=claim.workflow_id,
                expected_request_digest=claim.request_digest,
                allowed_roots=allowed_roots,
                scope_plan=scope_plan,
            )
        except StrictVariableRuntimeError:
            raise
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_run_invalid") from None

    @classmethod
    def from_d5_isolated_manifest_claim(
        cls,
        state_root: Path,
        run_id: str,
        *,
        allowed_roots: tuple[str, ...],
    ) -> StrictWorkflowVariableRuntimeAdapter:
        """Verify a pinned D5 reservation through the private isolated reader."""
        try:
            from .strict_reader_gate import _verify_strict_d5_isolated_reserved_readonly
            from .structured_loops import compile_structured_loop_plan

            manifest_bytes = _read_manifest_bytes(Path(state_root), run_id)
            claim = parse_strict_manifest_v2(manifest_bytes)
            verified = _verify_strict_d5_isolated_reserved_readonly(
                Path(state_root),
                run_id,
                manifest_bytes,
                expected_workflow_id=claim.workflow_id,
                expected_request_digest=claim.request_digest,
                allowed_roots=allowed_roots,
            )
            definition = verified._definition
            if (
                verified.reservation_verified is not True
                or definition is None
                or definition.contract is None
                or type(verified._normalized_input) is not dict
            ):
                raise StrictVariableRuntimeError("strict_variable_run_invalid")
            plan = compile_structured_loop_plan(
                definition.definition,
                strict_contract=definition.contract,
            )
            if not plan.is_d5_revision:
                raise StrictVariableRuntimeError("strict_variable_run_invalid")
            run_binding = _run_binding_input(verified.manifest)
            store = StrictWorkflowVariableMutationStore(
                Path(state_root) / run_id,
                run_binding,
                definition.contract,
            )
            return cls(
                Path(state_root) / run_id,
                definition.contract,
                store,
                normalized_input=verified._normalized_input,
                verified_manifest=verified.manifest,
                pinned_definition=definition.definition,
                scope_plan=plan,
            )
        except StrictVariableRuntimeError:
            raise
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_run_invalid") from None

    @classmethod
    def _from_reserved_manifest_bytes(
        cls,
        state_root: Path,
        run_id: str,
        manifest_bytes: bytes,
        *,
        expected_workflow_id: str,
        expected_request_digest: str,
        allowed_roots: tuple[str, ...],
        projection_provider: Callable[[str], Mapping[str, Any]] | None = None,
        scope_plan: StructuredLoopPlan | None = None,
    ) -> StrictWorkflowVariableRuntimeAdapter:
        try:
            run_directory = Path(state_root) / run_id
            with _startup_measure("strict_variable_reserved_verify"):
                verified = verify_strict_reserved_readonly(
                    state_root,
                    run_id,
                    manifest_bytes,
                    expected_workflow_id=expected_workflow_id,
                    expected_request_digest=expected_request_digest,
                    allowed_roots=allowed_roots,
                )
            with _startup_measure("strict_variable_metadata_check"):
                if verified is None or verified.reservation_verified is not True:
                    raise StrictVariableRuntimeError("strict_variable_run_invalid")
                definition = verified._definition
                if definition is None or definition.contract is None:
                    raise StrictVariableRuntimeError("strict_variable_run_invalid")
                normalized_input = verified._normalized_input
                if type(normalized_input) is not dict:
                    raise StrictVariableRuntimeError("strict_variable_run_invalid")
                run_binding = _run_binding_input(verified.manifest)
            with _startup_measure("strict_variable_mutation_store_construct"):
                store = StrictWorkflowVariableMutationStore(
                    run_directory,
                    run_binding,
                    definition.contract,
                )
            with _startup_measure("strict_variable_adapter_construct"):
                adapter = cls(
                    run_directory,
                    definition.contract,
                    store,
                    projection_provider=projection_provider,
                    normalized_input=normalized_input,
                    verified_manifest=verified.manifest,
                    pinned_definition=definition.definition,
                    scope_plan=scope_plan,
                )
            return adapter
        except StrictVariableRuntimeError:
            raise
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_run_invalid") from None

    @property
    def checkpoint_identity(self) -> dict[str, object]:
        manifest = self._verified_manifest
        if manifest is None:
            raise StrictVariableRuntimeError("strict_variable_run_invalid")
        return checkpoint_identity_from_manifest(manifest)

    def _require_scope_plan(self) -> StructuredLoopPlan:
        from .structured_loops import StructuredLoopPlan

        if (
            not isinstance(self._scope_plan, StructuredLoopPlan)
            or not self._scope_plan.is_d5_revision
        ):
            raise StrictVariableRuntimeError("strict_variable_invalid")
        return self._scope_plan

    def _scope_phase(
        self,
        node_id: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
    ) -> tuple[Any, tuple[int, ...]]:
        from .structured_loops import ScopePhaseVisibility

        plan = self._require_scope_plan()
        if (
            type(node_id) is not str
            or not node_id
            or type(phase) is not str
            or not phase
            or type(iteration_vector) not in (tuple, list)
            or any(type(index) is not int or index < 0 for index in iteration_vector)
        ):
            raise StrictVariableRuntimeError("strict_variable_invalid")
        vector = tuple(iteration_vector)
        if phase in {"task", "task_input", "operation", "output", "export"}:
            tasks = [item for item in plan.task_scopes if item.node_pointer == node_id]
            matches = [
                item
                for item in plan.phase_scopes
                if item.node_pointer == node_id and item.phase == phase
            ]
            if len(tasks) != 1:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            task = tasks[0]
            if matches:
                if len(matches) != 1:
                    raise StrictVariableRuntimeError("strict_variable_invalid")
                phase_plan = matches[0]
            else:
                phase_plan = ScopePhaseVisibility(
                    task.node_pointer,
                    "task",
                    task.visible_scope_paths,
                    task.visible_declaration_ids,
                )
        else:
            matches = [
                item
                for item in plan.phase_scopes
                if item.node_pointer == node_id and item.phase == phase
            ]
            if len(matches) != 1:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            phase_plan = matches[0]
            tasks = [item for item in plan.task_scopes if item.node_pointer == node_id]
            if len(tasks) != 1:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            task = tasks[0]
        expected_depth = len(task.enclosing_loop_pointers)
        if phase == "body" and any(loop.node_pointer == node_id for loop in plan.loops):
            expected_depth += 1
        elif phase in {"condition_pre", "condition_post"}:
            expected_depth += 1
        if len(vector) != expected_depth:
            raise StrictVariableRuntimeError("strict_variable_invalid")
        return phase_plan, vector

    def _frame_references_for_paths(
        self,
        scope_paths: tuple[str, ...],
        iteration_vector: tuple[int, ...],
    ) -> tuple[StrictWorkflowScopeFrameReference, ...]:
        plan = self._require_scope_plan()
        if not scope_paths or scope_paths[0] != "workflow":
            raise StrictVariableRuntimeError("strict_variable_invalid")
        frames = {item.scope_path: item for item in plan.scope_frames}
        root = StrictWorkflowScopeFrameReference("workflow", "workflow-root", None, ())
        references = [root]
        if len(scope_paths) == 1:
            return tuple(references)
        if len(set(scope_paths)) != len(scope_paths):
            raise StrictVariableRuntimeError("strict_variable_invalid")
        for scope_path in scope_paths[1:]:
            planned = frames.get(scope_path)
            if planned is None or planned.frame_kind == "workflow":
                raise StrictVariableRuntimeError("strict_variable_invalid")
            parent = references[-1]
            if planned.parent_scope_path != parent.scope_path:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            vector_depth = len(planned.enclosing_loop_pointers)
            if vector_depth > len(iteration_vector):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            frame_vector = iteration_vector[:vector_depth]
            if (
                len(frame_vector) < len(parent.iteration_vector)
                or frame_vector[: len(parent.iteration_vector)] != parent.iteration_vector
            ):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            vector_json = _frames._canonical_iteration_vector(list(frame_vector))
            frame_id = _frames._child_frame_id(
                self._store._expected_binding.run_id,
                parent.frame_id,
                scope_path,
                vector_json,
            )
            references.append(
                StrictWorkflowScopeFrameReference(
                    scope_path,
                    frame_id,
                    parent.frame_id,
                    frame_vector,
                )
            )
        return tuple(references)

    def _frame_path_to(
        self, scope_path: str, iteration_vector: tuple[int, ...]
    ) -> tuple[StrictWorkflowScopeFrameReference, ...]:
        plan = self._require_scope_plan()
        frames = {item.scope_path: item for item in plan.scope_frames}
        reversed_paths = [scope_path]
        seen = {scope_path}
        while reversed_paths[-1] != "workflow":
            frame = frames.get(reversed_paths[-1])
            if frame is None or frame.parent_scope_path is None:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            parent = frame.parent_scope_path
            if parent in seen or len(reversed_paths) > len(frames):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            seen.add(parent)
            reversed_paths.append(parent)
        return self._frame_references_for_paths(tuple(reversed(reversed_paths)), iteration_vector)

    @property
    def max_live_codex_jobs(self) -> int:
        manifest = self._verified_manifest
        if manifest is None:
            raise StrictVariableRuntimeError("strict_variable_run_invalid")
        return manifest.max_live_codex_jobs

    @property
    def max_tasks(self) -> int:
        manifest = self._verified_manifest
        if manifest is None:
            raise StrictVariableRuntimeError("strict_variable_run_invalid")
        return manifest.max_tasks

    def normalized_input(self) -> dict[str, Any]:
        if self._normalized_input is None:
            raise StrictVariableRuntimeError("strict_variable_run_invalid")
        return copy.deepcopy(self._normalized_input)

    def configure_durable_hooks(
        self,
        *,
        projection_provider: Callable[..., Mapping[str, Any]],
        prepare_provider: Callable[..., PreparedStrictVariableMutation],
        apply_provider: Callable[[PreparedStrictVariableMutation], dict[str, Any]],
        task_provider: Callable[..., Any],
    ) -> None:
        """Install internal DBOS providers after a reserved adapter is verified."""
        if any(
            hook is not None
            for hook in (
                self._durable_projection_provider,
                self._durable_prepare_provider,
                self._durable_apply_provider,
                self._durable_task_provider,
            )
        ):
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
        self._durable_projection_provider = projection_provider
        self._durable_prepare_provider = prepare_provider
        self._durable_apply_provider = apply_provider
        self._durable_task_provider = task_provider

    @property
    def has_durable_task_provider(self) -> bool:
        return self._durable_task_provider is not None

    def run_durable_task(self, *arguments: Any) -> Any:
        provider = self._durable_task_provider
        if provider is None:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
        return provider(*arguments)

    def configure_d5_checkpoint_provider(self, provider: Callable[..., Any]) -> None:
        """Install the isolated D5 DBOS checkpoint adapter once per run."""
        if self._scope_plan is None or not callable(provider):
            raise StrictVariableRuntimeError("strict_variable_invalid")
        if self._durable_d5_checkpoint_provider is not None:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
        self._durable_d5_checkpoint_provider = provider

    @property
    def has_durable_d5_checkpoint_provider(self) -> bool:
        return self._durable_d5_checkpoint_provider is not None

    def run_d5_checkpoint(self, *arguments: Any) -> Any:
        provider = self._durable_d5_checkpoint_provider
        if provider is None:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
        return provider(*arguments)

    def projection_for_phase(
        self,
        phase: str,
        node_id: str,
        iteration_vector: tuple[int, ...] | list[int] = (),
    ) -> dict[str, dict[str, Any]]:
        """Return one detached root projection for a stable evaluation phase."""
        try:
            if type(phase) is not str or not phase or type(node_id) is not str or not node_id:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            if type(iteration_vector) not in (tuple, list) or any(
                type(index) is not int or index < 0 for index in iteration_vector
            ):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            phase_id = f"{node_id}#{phase}:{canonical_json(list(iteration_vector))}"
            if self._durable_projection_provider is not None:
                values = self._durable_projection_provider(
                    phase, node_id, tuple(iteration_vector), phase_id
                )
            elif self._projection_provider is not None:
                values = self._projection_provider(phase_id)
            else:
                values = self._store.read_root_projection()
            if not isinstance(values, Mapping) or set(values) - self._workflow_names:
                raise StrictVariableRuntimeError("strict_variable_storage_unavailable")
            detached = parse_strict_json(canonical_json(dict(values)))
            return {"workflow": detached}
        except StrictVariableRuntimeError:
            raise
        except StrictWorkflowVariableResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except ContractResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictWorkflowVariableStorageUnavailable:
            raise StrictVariableRuntimeError("strict_variable_storage_unavailable") from None
        except StrictWorkflowVariableError:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictVariableLogicResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictVariableLogicError:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_storage_unavailable") from None

    def scoped_projection_for_phase(
        self,
        phase: str,
        node_id: str,
        iteration_vector: tuple[int, ...] | list[int] = (),
    ) -> dict[str, Any]:
        """Return detached present values from the root and planned visible frames."""
        try:
            if self._durable_d5_checkpoint_provider is not None:
                values = self._durable_d5_checkpoint_provider(
                    "scoped_projection",
                    phase,
                    node_id,
                    tuple(iteration_vector),
                )
                if not isinstance(values, Mapping):
                    raise StrictVariableRuntimeError("strict_variable_storage_unavailable")
                return cast(dict[str, Any], parse_strict_json(canonical_json(dict(values))))
            phase_plan, vector = self._scope_phase(node_id, phase, iteration_vector)
            references = self._frame_references_for_paths(
                phase_plan.visible_scope_paths,
                vector,
            )
            return self._store.read_scoped_projection(references)
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def enter_scope_frame(
        self,
        node_id: str,
        frame_kind: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
        created_at: Any,
        *,
        _allow_existing_timestamp: bool = False,
    ) -> Any:
        """Enter one frame named by the pinned D5 plan and persist its initials."""
        try:
            plan = self._require_scope_plan()
            phase_plan, vector = self._scope_phase(node_id, phase, iteration_vector)
            expected_phase = "body" if frame_kind == "iteration" else "entry"
            if phase != expected_phase or frame_kind not in {"loop", "iteration", "nested_do"}:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            matches = [
                frame
                for frame in plan.scope_frames
                if frame.owner_node_pointer == node_id and frame.frame_kind == frame_kind
            ]
            if len(matches) != 1:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            planned = matches[0]
            if (
                len(vector) != len(planned.enclosing_loop_pointers)
                or planned.parent_scope_path not in phase_plan.visible_scope_paths
            ):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            parent_chain = self._frame_path_to(planned.parent_scope_path or "", vector)
            if self._durable_d5_checkpoint_provider is not None:
                checkpoint = self._durable_d5_checkpoint_provider(
                    "frame_enter",
                    node_id,
                    frame_kind,
                    phase,
                    vector,
                )
                self.verify_scope_frame_checkpoint(
                    "frame_enter",
                    node_id,
                    frame_kind,
                    phase,
                    vector,
                    checkpoint,
                )
                return checkpoint
            parent = parent_chain[-1]
            vector_json = _frames._canonical_iteration_vector(list(vector))
            frame_id = _frames._child_frame_id(
                self._store._expected_binding.run_id,
                parent.frame_id,
                planned.scope_path,
                vector_json,
            )
            existing = self._store.read_frame_history_if_present(frame_id)
            if existing is not None:
                if (
                    existing.parent_frame_id != parent.frame_id
                    or existing.scope_path != planned.scope_path
                    or existing.iteration_vector != vector
                    or existing.status != "ACTIVE"
                    or (
                        not _allow_existing_timestamp
                        and existing.created_at != _frames._canonical_timestamp(created_at)
                    )
                ):
                    raise StrictWorkflowVariableNeedsReconciliation()
                self._store.initialize_scope_frame(frame_id, node_id, vector)
                return existing
            entered = self._store.enter_frame(
                parent.frame_id,
                planned.scope_path,
                list(vector),
                created_at,
            )
            if entered.created_at != _frames._canonical_timestamp(created_at):
                raise StrictWorkflowVariableNeedsReconciliation()
            self._store.initialize_scope_frame(entered.frame_id, node_id, vector)
            return entered
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def close_scope_frame(
        self,
        node_id: str,
        frame_kind: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
        closed_at: Any,
        *,
        _allow_existing_timestamp: bool = False,
    ) -> Any:
        """Close the deterministic frame selected by its planned owner node."""
        try:
            plan = self._require_scope_plan()
            _phase_plan, vector = self._scope_phase(node_id, phase, iteration_vector)
            expected_phase = "body" if frame_kind == "iteration" else "output"
            if phase != expected_phase or frame_kind not in {"loop", "iteration", "nested_do"}:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            matches = [
                frame
                for frame in plan.scope_frames
                if frame.owner_node_pointer == node_id and frame.frame_kind == frame_kind
            ]
            if len(matches) != 1:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            planned = matches[0]
            if len(vector) != len(planned.enclosing_loop_pointers):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            if self._durable_d5_checkpoint_provider is not None:
                checkpoint = self._durable_d5_checkpoint_provider(
                    "frame_close",
                    node_id,
                    frame_kind,
                    phase,
                    vector,
                )
                self.verify_scope_frame_checkpoint(
                    "frame_close",
                    node_id,
                    frame_kind,
                    phase,
                    vector,
                    checkpoint,
                )
                return checkpoint
            references = self._frame_path_to(planned.scope_path, vector)
            target = references[-1]
            existing = self._store.read_frame_history(target.frame_id)
            if (
                existing.parent_frame_id != target.parent_frame_id
                or existing.scope_path != target.scope_path
                or existing.iteration_vector != vector
                or (
                    existing.status == "CLOSED"
                    and not _allow_existing_timestamp
                    and existing.closed_at != _frames._canonical_timestamp(closed_at)
                )
            ):
                raise StrictWorkflowVariableNeedsReconciliation()
            if existing.status == "CLOSED":
                self._verify_scope_frame_initials(target.frame_id, node_id, vector)
                return existing
            return self._store.close_frame(target.frame_id, closed_at)
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def verify_scope_frame_checkpoint(
        self,
        action: str,
        node_id: str,
        frame_kind: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
        checkpoint: Any,
    ) -> None:
        """Read-verify a DBOS frame result without reopening or reading values."""
        try:
            if action not in {"frame_enter", "frame_close"} or type(checkpoint) is not dict:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            plan = self._require_scope_plan()
            phase_plan, vector = self._scope_phase(node_id, phase, iteration_vector)
            del phase_plan
            matches = [
                frame
                for frame in plan.scope_frames
                if frame.owner_node_pointer == node_id and frame.frame_kind == frame_kind
            ]
            if len(matches) != 1:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            planned = matches[0]
            if len(vector) != len(planned.enclosing_loop_pointers):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            parent_chain = self._frame_path_to(planned.parent_scope_path or "", vector)
            parent = parent_chain[-1]
            vector_json = _frames._canonical_iteration_vector(list(vector))
            frame_id = _frames._child_frame_id(
                self._store._expected_binding.run_id,
                parent.frame_id,
                planned.scope_path,
                vector_json,
            )
            frame = self._store.read_frame_history(frame_id)
            if (
                frame.frame_id != frame_id
                or frame.parent_frame_id != parent.frame_id
                or frame.scope_path != planned.scope_path
                or frame.iteration_vector != vector
                or type(checkpoint.get("frame_id")) is not str
                or checkpoint.get("frame_id") != frame.frame_id
                or checkpoint.get("parent_frame_id") != frame.parent_frame_id
                or checkpoint.get("scope_path") != frame.scope_path
                or checkpoint.get("iteration_vector") != list(frame.iteration_vector)
                or checkpoint.get("created_at") != frame.created_at
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if action == "frame_enter":
                if (
                    frame.status not in {"ACTIVE", "CLOSED"}
                    or checkpoint.get("status") != "ACTIVE"
                    or checkpoint.get("closed_at") is not None
                ):
                    raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            elif (
                frame.status != "CLOSED"
                or frame.closed_at is None
                or checkpoint.get("status") != "CLOSED"
                or checkpoint.get("closed_at") != frame.closed_at
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            self._verify_scope_frame_initials(frame.frame_id, node_id, vector)
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def _verify_scope_frame_initials(
        self,
        frame_id: str,
        node_id: str,
        iteration_vector: tuple[int, ...],
    ) -> None:
        frame = self._store.read_frame_history(frame_id)
        for ordinal, declaration in enumerate(
            resolve_variable_declarations(self.compiled_contract),
            start=1,
        ):
            if declaration.owner_scope != frame.scope_path or not declaration.has_initial:
                continue
            context = MutationContext(
                node_path=node_id,
                iteration_vector=iteration_vector,
                frame_id=frame_id,
                mutation_ordinal=ordinal,
            )
            self._store.verify_existing_prepared_scoped(
                context,
                declaration.owner_scope,
                declaration.declaration_id,
                "initialize",
                expected_before_version=0,
                expected_before_digest=None,
            )

    def prepare_mutation(
        self,
        arguments: Mapping[str, Any],
        *,
        node_id: str,
        iteration_vector: tuple[int, ...] | list[int] = (),
    ) -> PreparedStrictVariableMutation:
        """Snapshot evaluated OWS arguments and the applicable before-CAS."""
        try:
            if not isinstance(arguments, Mapping):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            operation = arguments.get("operation")
            if type(operation) is not str or operation not in _OPERATIONS:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            declaration_id = arguments.get("declaration_id")
            if type(declaration_id) is not str or arguments.get("scope") != "workflow":
                raise StrictVariableRuntimeError("strict_variable_invalid")
            declaration = resolve_variable_declaration(
                self.compiled_contract, declaration_id, "workflow"
            )
            required, optional = _OPERATIONS[operation]
            expected = {"operation", "declaration_id", "scope"} | required | optional
            if set(arguments) - expected or not (
                {"operation", "declaration_id", "scope"} | required
            ) <= set(arguments):
                raise StrictVariableRuntimeError("strict_variable_invalid")

            operation_args = {
                name: value
                for name, value in arguments.items()
                if name not in {"operation", "declaration_id", "scope"}
            }
            if operation in {"object_set", "object_delete"}:
                pointer = operation_args.pop("path")
                _pointer_segments(pointer)
                operation_args["pointer"] = pointer
            operation_args_json = canonical_json(operation_args)
            evaluated_arguments_sha256 = sha256_json(dict(arguments))
            context = MutationContext(
                node_path=node_id,
                iteration_vector=tuple(iteration_vector),
                frame_id="workflow-root",
                mutation_ordinal=0,
                subflow_call_context=None,
            )
            execution_key = self._store.execution_key_for(context)
            current = self._store.read_current("workflow-root", declaration_id)
            historical = self._store.get_mutation(execution_key)
            if historical is None:
                before_version = current.version
                before_digest = current.value_digest
            else:
                before_version = historical.before_version
                before_digest = historical.before_digest
            if declaration.declaration_id not in self._workflow_names:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            return PreparedStrictVariableMutation(
                context=context,
                declaration_id=declaration_id,
                operation=operation,
                expected_before_version=before_version,
                expected_before_digest=before_digest,
                evaluated_arguments_sha256=evaluated_arguments_sha256,
                _operation_args_json=operation_args_json,
            )
        except StrictVariableRuntimeError:
            raise
        except StrictWorkflowVariableNeedsReconciliation:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictWorkflowVariableResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except ContractResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictWorkflowVariableStorageUnavailable:
            raise StrictVariableRuntimeError("strict_variable_storage_unavailable") from None
        except StrictWorkflowVariableInvalidMetadata:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except StrictWorkflowVariableError:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictVariableLogicResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictVariableLogicError:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None

    def prepare_scoped_mutation(
        self,
        arguments: Mapping[str, Any],
        *,
        node_id: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
    ) -> PreparedStrictVariableMutation:
        """Prepare an explicit D5 owner-scope mutation against its planned frame."""
        try:
            from .structured_loops import validate_scoped_variable_owner

            if not isinstance(arguments, Mapping):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            owner_scope = arguments.get("scope")
            declaration_id = arguments.get("declaration_id")
            operation = arguments.get("operation")
            if (
                type(owner_scope) is not str
                or type(declaration_id) is not str
                or type(operation) is not str
                or operation not in _OPERATIONS
            ):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            plan = self._require_scope_plan()
            _phase_plan, vector = self._scope_phase(node_id, phase, iteration_vector)
            validate_scoped_variable_owner(plan, node_id, phase, owner_scope, declaration_id)
            if owner_scope == "workflow":
                return self.prepare_mutation(
                    arguments,
                    node_id=node_id,
                    iteration_vector=vector,
                )
            resolve_variable_declaration(self.compiled_contract, declaration_id, owner_scope)

            required, optional = _OPERATIONS[operation]
            expected = {"operation", "declaration_id", "scope"} | required | optional
            base = {"operation", "declaration_id", "scope"}
            if set(arguments) - expected or not (base | required) <= set(arguments):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            operation_args = {
                name: value
                for name, value in arguments.items()
                if name not in {"operation", "declaration_id", "scope"}
            }
            if operation in {"object_set", "object_delete"}:
                pointer = operation_args.pop("path")
                _pointer_segments(pointer)
                operation_args["pointer"] = pointer
            args_json = canonical_json(operation_args)
            args_digest = sha256_json(dict(arguments))
            references = self._frame_references_for_paths(
                _phase_plan.visible_scope_paths,
                vector,
            )
            target = next(
                (item for item in references if item.scope_path == owner_scope),
                None,
            )
            if target is None:
                raise StrictVariableRuntimeError("strict_variable_invalid")
            context = MutationContext(
                node_path=node_id,
                iteration_vector=vector,
                frame_id=target.frame_id,
                mutation_ordinal=0,
            )
            execution_key = self._store.execution_key_for(context)
            historical = self._store.get_mutation(execution_key)
            if historical is not None:
                prepared = PreparedStrictVariableMutation(
                    context=context,
                    declaration_id=declaration_id,
                    operation=operation,
                    expected_before_version=historical.before_version,
                    expected_before_digest=historical.before_digest,
                    evaluated_arguments_sha256=args_digest,
                    _operation_args_json=args_json,
                    owner_scope=owner_scope,
                    scope_phase=phase,
                )
                self._store.verify_existing_prepared_scoped(
                    context,
                    owner_scope,
                    declaration_id,
                    operation,
                    expected_before_version=historical.before_version,
                    expected_before_digest=historical.before_digest,
                    **operation_args,
                )
                return prepared

            self._store.read_scoped_projection(references)
            current = self._store.read_current(target.frame_id, declaration_id)
            return PreparedStrictVariableMutation(
                context=context,
                declaration_id=declaration_id,
                operation=operation,
                expected_before_version=current.version,
                expected_before_digest=current.value_digest,
                evaluated_arguments_sha256=args_digest,
                _operation_args_json=args_json,
                owner_scope=owner_scope,
                scope_phase=phase,
            )
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def _validate_prepared_scope(
        self, prepared: PreparedStrictVariableMutation
    ) -> tuple[tuple[StrictWorkflowScopeFrameReference, ...], StrictWorkflowScopeFrameReference]:
        from .structured_loops import validate_scoped_variable_owner

        if not isinstance(prepared, PreparedStrictVariableMutation):
            raise StrictVariableRuntimeError("strict_variable_invalid")
        if prepared.owner_scope == "workflow":
            raise StrictVariableRuntimeError("strict_variable_invalid")
        if type(prepared.scope_phase) is not str:
            raise StrictVariableRuntimeError("strict_variable_invalid")
        phase_plan, vector = self._scope_phase(
            prepared.context.node_path,
            prepared.scope_phase,
            prepared.context.iteration_vector,
        )
        validate_scoped_variable_owner(
            self._require_scope_plan(),
            prepared.context.node_path,
            prepared.scope_phase,
            prepared.owner_scope,
            prepared.declaration_id,
        )
        if prepared.context.mutation_ordinal != 0:
            raise StrictVariableRuntimeError("strict_variable_invalid")
        references = self._frame_references_for_paths(phase_plan.visible_scope_paths, vector)
        target = next(
            (item for item in references if item.scope_path == prepared.owner_scope),
            None,
        )
        if target is None or prepared.context.frame_id != target.frame_id:
            raise StrictVariableRuntimeError("strict_variable_invalid")
        return references, target

    def apply_scoped_prepared(self, prepared: PreparedStrictVariableMutation) -> dict[str, Any]:
        """Apply a prepared D5 mutation, or read-verify its already committed key."""
        try:
            references, _target = self._validate_prepared_scope(prepared)
            arguments = parse_strict_json(prepared._operation_args_json)
            execution_key = self._store.execution_key_for(prepared.context)
            historical = self._store.get_mutation(execution_key)
            if historical is not None:
                result = self._store.verify_existing_prepared_scoped(
                    prepared.context,
                    prepared.owner_scope,
                    prepared.declaration_id,
                    prepared.operation,
                    expected_before_version=prepared.expected_before_version,
                    expected_before_digest=prepared.expected_before_digest,
                    **arguments,
                )
            else:
                self._store.read_scoped_projection(references)
                result = self._store.apply_scoped(
                    prepared.context,
                    prepared.owner_scope,
                    prepared.declaration_id,
                    prepared.operation,
                    expected_before_version=prepared.expected_before_version,
                    expected_before_digest=prepared.expected_before_digest,
                    **arguments,
                )
            if result.after_present:
                return {"present": True, "value": copy.deepcopy(result.after_value)}
            return {"present": False}
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def verify_scoped_historical_prepared_readonly(
        self, prepared: PreparedStrictVariableMutation
    ) -> dict[str, Any]:
        """Verify a scoped ledger result without reading current frame values."""
        try:
            self._validate_prepared_scope(prepared)
            arguments = parse_strict_json(prepared._operation_args_json)
            result = self._store.verify_existing_prepared_scoped(
                prepared.context,
                prepared.owner_scope,
                prepared.declaration_id,
                prepared.operation,
                expected_before_version=prepared.expected_before_version,
                expected_before_digest=prepared.expected_before_digest,
                **arguments,
            )
            if result.after_present:
                return {"present": True, "value": copy.deepcopy(result.after_value)}
            return {"present": False}
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def serialize_scoped_prepared_mutation(
        self, prepared: PreparedStrictVariableMutation
    ) -> dict[str, Any]:
        """Serialize the explicit v2 scoped checkpoint without changing root v1."""
        try:
            self._validate_prepared_scope(prepared)
            if prepared.owner_scope == "workflow":
                raise StrictVariableRuntimeError("strict_variable_invalid")
            return {
                "format_version": 2,
                "binding_identity": self.checkpoint_identity,
                "execution_key": self._store.execution_key_for(prepared.context),
                "node_id": prepared.context.node_path,
                "iteration_vector": list(prepared.context.iteration_vector),
                "frame_id": prepared.context.frame_id,
                "mutation_ordinal": prepared.context.mutation_ordinal,
                "subflow_call_context": None,
                "owner_scope": prepared.owner_scope,
                "scope_phase": prepared.scope_phase,
                "declaration_id": prepared.declaration_id,
                "operation": prepared.operation,
                "expected_before_version": prepared.expected_before_version,
                "expected_before_digest": prepared.expected_before_digest,
                "evaluated_arguments_sha256": prepared.evaluated_arguments_sha256,
                "operation_args": parse_strict_json(prepared._operation_args_json),
            }
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def restore_scoped_prepared_mutation(
        self,
        payload: Mapping[str, Any],
        *,
        node_id: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
        evaluated_arguments_sha256: str | None = None,
    ) -> PreparedStrictVariableMutation:
        """Validate a v2 scoped checkpoint against its static owner and frame chain."""
        try:
            from .structured_loops import validate_scoped_variable_owner

            fields = {
                "format_version",
                "binding_identity",
                "execution_key",
                "node_id",
                "iteration_vector",
                "frame_id",
                "mutation_ordinal",
                "subflow_call_context",
                "owner_scope",
                "scope_phase",
                "declaration_id",
                "operation",
                "expected_before_version",
                "expected_before_digest",
                "evaluated_arguments_sha256",
                "operation_args",
            }
            if type(payload) is not dict or set(payload) != fields:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if (
                type(payload.get("format_version")) is not int
                or payload.get("format_version") != 2
                or payload.get("binding_identity") != self.checkpoint_identity
                or payload.get("node_id") != node_id
                or type(payload.get("iteration_vector")) is not list
                or payload.get("iteration_vector") != list(iteration_vector)
                or type(payload.get("mutation_ordinal")) is not int
                or payload.get("mutation_ordinal") != 0
                or payload.get("subflow_call_context") is not None
                or payload.get("scope_phase") != phase
                or type(payload.get("owner_scope")) is not str
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            owner_scope = payload["owner_scope"]
            declaration_id = payload.get("declaration_id")
            operation = payload.get("operation")
            if (
                owner_scope == "workflow"
                or type(declaration_id) is not str
                or type(operation) is not str
                or operation not in _OPERATIONS
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            _phase_plan, vector = self._scope_phase(node_id, phase, iteration_vector)
            validate_scoped_variable_owner(
                self._require_scope_plan(),
                node_id,
                phase,
                owner_scope,
                declaration_id,
            )
            resolve_variable_declaration(self.compiled_contract, declaration_id, owner_scope)
            required, optional = _OPERATIONS[operation]
            operation_args = payload.get("operation_args")
            if type(operation_args) is not dict:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            required_internal = set(required)
            allowed_internal = set(required | optional)
            if operation in {"object_set", "object_delete"}:
                required_internal.discard("path")
                allowed_internal.discard("path")
                required_internal.add("pointer")
                allowed_internal.add("pointer")
            if set(operation_args) - allowed_internal or not required_internal <= set(
                operation_args
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if operation in {"object_set", "object_delete"}:
                _pointer_segments(operation_args.get("pointer"))
            version = payload.get("expected_before_version")
            digest = payload.get("expected_before_digest")
            if type(version) is not int or version < 0:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if version == 0:
                if digest is not None:
                    raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            elif (
                type(digest) is not str
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            arguments_digest = payload.get("evaluated_arguments_sha256")
            if (
                type(arguments_digest) is not str
                or len(arguments_digest) != 64
                or any(character not in "0123456789abcdef" for character in arguments_digest)
                or (
                    evaluated_arguments_sha256 is not None
                    and arguments_digest != evaluated_arguments_sha256
                )
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            reconstructed_arguments: dict[str, Any] = {
                "operation": operation,
                "declaration_id": declaration_id,
                "scope": owner_scope,
                **operation_args,
            }
            if operation in {"object_set", "object_delete"}:
                reconstructed_arguments["path"] = reconstructed_arguments.pop("pointer")
            if sha256_json(reconstructed_arguments) != arguments_digest:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            references = self._frame_references_for_paths(
                _phase_plan.visible_scope_paths,
                vector,
            )
            target = next(
                (item for item in references if item.scope_path == owner_scope),
                None,
            )
            if target is None or payload.get("frame_id") != target.frame_id:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            context = MutationContext(
                node_path=node_id,
                iteration_vector=vector,
                frame_id=target.frame_id,
                mutation_ordinal=0,
            )
            if payload.get("execution_key") != self._store.execution_key_for(context):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            return PreparedStrictVariableMutation(
                context=context,
                declaration_id=declaration_id,
                operation=operation,
                expected_before_version=version,
                expected_before_digest=digest,
                evaluated_arguments_sha256=arguments_digest,
                _operation_args_json=canonical_json(operation_args),
                owner_scope=owner_scope,
                scope_phase=phase,
            )
        except Exception as error:
            raise _scope_runtime_error(error) from None

    def apply_prepared(self, prepared: PreparedStrictVariableMutation) -> dict[str, Any]:
        """Commit/replay the captured payload and return the call's safe output."""
        try:
            if not isinstance(prepared, PreparedStrictVariableMutation):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            arguments = parse_strict_json(prepared._operation_args_json)
            # The root frame must still be ACTIVE when a prepared historical key
            # is replayed; I4 keeps generic ledger replay behavior unchanged.
            self._store.read_current("workflow-root", prepared.declaration_id)
            result = self._store.apply(
                prepared.context,
                prepared.declaration_id,
                prepared.operation,
                expected_before_version=prepared.expected_before_version,
                expected_before_digest=prepared.expected_before_digest,
                **arguments,
            )
            if result.after_present:
                return {"present": True, "value": copy.deepcopy(result.after_value)}
            return {"present": False}
        except StrictVariableRuntimeError:
            raise
        except StrictWorkflowVariableNeedsReconciliation:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictWorkflowVariableResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except ContractResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictWorkflowVariableStorageUnavailable:
            raise StrictVariableRuntimeError("strict_variable_storage_unavailable") from None
        except StrictWorkflowVariableInvalidMetadata:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except StrictWorkflowVariableError:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictVariableLogicResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictVariableLogicError:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None

    def verify_historical_prepared_readonly(
        self, prepared: PreparedStrictVariableMutation
    ) -> dict[str, Any]:
        """Require and verify the I4 historical record without applying it."""
        try:
            if not isinstance(prepared, PreparedStrictVariableMutation):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            arguments = parse_strict_json(prepared._operation_args_json)
            result = self._store.verify_existing_prepared(
                prepared.context,
                prepared.declaration_id,
                prepared.operation,
                expected_before_version=prepared.expected_before_version,
                expected_before_digest=prepared.expected_before_digest,
                **arguments,
            )
            if result.after_present:
                return {"present": True, "value": copy.deepcopy(result.after_value)}
            return {"present": False}
        except StrictVariableRuntimeError:
            raise
        except StrictWorkflowVariableNeedsReconciliation:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictWorkflowVariableStorageUnavailable:
            raise StrictVariableRuntimeError("strict_variable_storage_unavailable") from None
        except StrictWorkflowVariableInvalidMetadata:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except StrictWorkflowVariableError:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictVariableLogicResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictVariableLogicError:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None

    def serialize_prepared_mutation(
        self, prepared: PreparedStrictVariableMutation
    ) -> dict[str, Any]:
        """Serialize only the immutable apply arguments required by a durable step."""
        try:
            if not isinstance(prepared, PreparedStrictVariableMutation):
                raise StrictVariableRuntimeError("strict_variable_invalid")
            context = prepared.context
            execution_key = self._store.execution_key_for(context)
            return {
                "format_version": 1,
                "binding_identity": self.checkpoint_identity,
                "execution_key": execution_key,
                "node_id": context.node_path,
                "iteration_vector": list(context.iteration_vector),
                "frame_id": context.frame_id,
                "mutation_ordinal": context.mutation_ordinal,
                "subflow_call_context": None,
                "declaration_id": prepared.declaration_id,
                "operation": prepared.operation,
                "expected_before_version": prepared.expected_before_version,
                "expected_before_digest": prepared.expected_before_digest,
                "evaluated_arguments_sha256": prepared.evaluated_arguments_sha256,
                "operation_args": parse_strict_json(prepared._operation_args_json),
            }
        except StrictVariableRuntimeError:
            raise
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_invalid") from None

    def restore_prepared_mutation(
        self,
        payload: Mapping[str, Any],
        *,
        node_id: str,
        iteration_vector: tuple[int, ...] | list[int],
        evaluated_arguments_sha256: str | None = None,
    ) -> PreparedStrictVariableMutation:
        """Validate a DBOS checkpoint before any I4 mutation is attempted."""
        try:
            fields = {
                "format_version",
                "binding_identity",
                "execution_key",
                "node_id",
                "iteration_vector",
                "frame_id",
                "mutation_ordinal",
                "subflow_call_context",
                "declaration_id",
                "operation",
                "expected_before_version",
                "expected_before_digest",
                "evaluated_arguments_sha256",
                "operation_args",
            }
            if type(payload) is not dict or set(payload) != fields:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if (
                type(payload.get("format_version")) is not int
                or payload.get("format_version") != 1
                or payload.get("binding_identity") != self.checkpoint_identity
                or payload.get("node_id") != node_id
                or payload.get("iteration_vector") != list(iteration_vector)
                or payload.get("frame_id") != "workflow-root"
                or payload.get("mutation_ordinal") != 0
                or payload.get("subflow_call_context") is not None
                or (
                    evaluated_arguments_sha256 is not None
                    and payload.get("evaluated_arguments_sha256") != evaluated_arguments_sha256
                )
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            operation = payload.get("operation")
            declaration_id = payload.get("declaration_id")
            if type(operation) is not str or operation not in _OPERATIONS:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if type(declaration_id) is not str:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            resolve_variable_declaration(self.compiled_contract, declaration_id, "workflow")
            required, optional = _OPERATIONS[operation]
            operation_args = payload.get("operation_args")
            if type(operation_args) is not dict:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            mandatory_internal = set(required)
            allowed_internal = set(required | optional)
            if operation in {"object_set", "object_delete"}:
                mandatory_internal.discard("path")
                allowed_internal.discard("path")
                allowed_internal.add("pointer")
                mandatory_internal.add("pointer")
            if set(operation_args) - allowed_internal or not mandatory_internal <= set(
                operation_args
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if operation in {"object_set", "object_delete"}:
                pointer = operation_args.get("pointer")
                _pointer_segments(pointer)
            version = payload.get("expected_before_version")
            digest = payload.get("expected_before_digest")
            if type(version) is not int or version < 0:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            if digest is not None and (
                type(digest) is not str
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            args_digest = payload.get("evaluated_arguments_sha256")
            if (
                type(args_digest) is not str
                or len(args_digest) != 64
                or any(c not in "0123456789abcdef" for c in args_digest)
            ):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            reconstructed_arguments = {
                "operation": operation,
                "declaration_id": declaration_id,
                "scope": "workflow",
                **operation_args,
            }
            if operation in {"object_set", "object_delete"}:
                reconstructed_arguments["path"] = reconstructed_arguments.pop("pointer")
            if sha256_json(reconstructed_arguments) != args_digest:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            context = MutationContext(
                node_path=node_id,
                iteration_vector=tuple(iteration_vector),
                frame_id="workflow-root",
                mutation_ordinal=0,
                subflow_call_context=None,
            )
            if payload.get("execution_key") != self._store.execution_key_for(context):
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            return PreparedStrictVariableMutation(
                context=context,
                declaration_id=declaration_id,
                operation=operation,
                expected_before_version=version,
                expected_before_digest=digest,
                evaluated_arguments_sha256=args_digest,
                _operation_args_json=canonical_json(operation_args),
            )
        except StrictVariableRuntimeError:
            raise
        except StrictWorkflowVariableError:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except StrictVariableLogicResourceLimit:
            raise StrictVariableRuntimeError("strict_variable_resource_limit") from None
        except StrictVariableLogicError:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None
        except Exception:
            raise StrictVariableRuntimeError("strict_variable_needs_reconciliation") from None

    def execute_mutation(
        self,
        arguments: Mapping[str, Any],
        *,
        node_id: str,
        iteration_vector: tuple[int, ...] | list[int] = (),
    ) -> dict[str, Any]:
        """Prepare once, then apply through the I4 transaction."""
        vector = tuple(iteration_vector)
        prepared = (
            self.prepare_mutation(arguments, node_id=node_id, iteration_vector=vector)
            if self._durable_prepare_provider is None
            else self._durable_prepare_provider(arguments, node_id, vector)
        )
        return (
            self.apply_prepared(prepared)
            if self._durable_apply_provider is None
            else self._durable_apply_provider(prepared)
        )

    def execute_scoped_mutation(
        self,
        arguments: Mapping[str, Any],
        *,
        node_id: str,
        phase: str,
        iteration_vector: tuple[int, ...] | list[int],
    ) -> dict[str, Any]:
        """Execute one D5 mutation after resolving its pinned visible owner."""
        if self._durable_d5_checkpoint_provider is not None:
            result = self._durable_d5_checkpoint_provider(
                "scoped_mutation",
                arguments,
                node_id,
                phase,
                tuple(iteration_vector),
            )
            if type(result) is not dict:
                raise StrictVariableRuntimeError("strict_variable_needs_reconciliation")
            return cast(dict[str, Any], parse_strict_json(canonical_json(result)))
        prepared = self.prepare_scoped_mutation(
            arguments,
            node_id=node_id,
            phase=phase,
            iteration_vector=iteration_vector,
        )
        if prepared.owner_scope == "workflow":
            return self.apply_prepared(prepared)
        return self.apply_scoped_prepared(prepared)


__all__ = [
    "PreparedStrictVariableMutation",
    "StrictVariableRuntimeError",
    "StrictWorkflowVariableRuntimeAdapter",
    "checkpoint_identity_from_manifest",
]
