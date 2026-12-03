"""Private D6 variable adapters and durable hooks for the isolated I3-B slice."""

from __future__ import annotations

import copy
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
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1
from .strict_definitions import StrictDefinitionRevision
from .strict_manifest import _parse_manifest_timestamp
from .strict_variable_mutations import StrictWorkflowVariableMutationStore
from .strict_variable_runtime import StrictWorkflowVariableRuntimeAdapter
from .strict_variables import (
    StrictWorkflowRunBindingInput,
    _format_utc_timestamp,
    _is_symlink_or_junction,
)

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
            self._d6_checkpoint_identity_json = canonical_json(checkpoint_identity)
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
        return canonical_json(
            {
                "version": _VARIABLE_CHECKPOINT_VERSION,
                "root_directory": str(root_directory.resolve(strict=True)),
                "checkpoint_identity": checkpoint_identity,
                "store_binding": store_binding,
                "contract_json": contract.contract_json_canonical,
            }
        )
    except D6VariableRuntimeError:
        raise
    except Exception:
        raise D6VariableRuntimeError() from None


def open_d6_root_variable_runtime(
    snapshot: D6VerifiedPinnedSnapshotV1,
    revision: StrictDefinitionRevision,
    checkpoint_identity: dict[str, Any],
) -> D6VariableRuntimeContextV1:
    """Open, never initialize, the root's explicitly prepared D1 variable store."""
    try:
        context = snapshot.context
        manifest = context.manifest
        contract = revision.contract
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
            checkpoint_identity=checkpoint_identity,
        )
        durable_context = d6_variable_checkpoint_context_json(
            root_directory=root_directory,
            binding=binding,
            contract=contract,
            checkpoint_identity=checkpoint_identity,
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


def configure_d6_variable_durable_hooks(
    adapter: D6WorkflowVariableRuntimeAdapter,
    checkpoint_context_json: str,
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
    if (
        type(value) is not dict
        or set(value)
        != {"version", "root_directory", "checkpoint_identity", "store_binding", "contract_json"}
        or type(value["version"]) is not int
        or value["version"] != _VARIABLE_CHECKPOINT_VERSION
        or type(value["root_directory"]) is not str
        or type(value["checkpoint_identity"]) is not dict
        or type(value["store_binding"]) is not dict
        or type(value["contract_json"]) is not str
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
    adapter = D6WorkflowVariableRuntimeAdapter(
        directory,
        contract,
        store,
        checkpoint_identity=identity,
    )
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
