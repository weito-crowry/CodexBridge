"""Isolated D6 child input, snapshot, variable, and return boundaries for I2."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from .child_workflow_graph import WorkflowRevisionKey
from .contracts import (
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    CompiledContract,
    canonical_json,
    normalize_input,
    parse_strict_json,
    sha256_json,
    validate_output,
)
from .d6_child_bindings import (
    ChildInvocationBindingV1,
    D6BindingError,
    D6VerifiedRootContextV1,
    make_child_invocation_binding_v1,
    verify_child_invocation_binding_v1,
)
from .d6_child_ledger import (
    ChildInvocationLedgerV1,
    ChildInvocationReceiptV1,
    ChildInvocationRecordV1,
    D6ChildLedgerError,
    _VerifiedChildOutputV1,
)
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_child_snapshot import (
    D6PinnedSnapshotError,
    D6VerifiedPinnedSnapshotV1,
)
from .d6_variable_runtime import (
    D6WorkflowVariableRuntimeAdapter,
    d6_variable_checkpoint_context_json,
)
from .interpreter import (
    OwsError,
    _optional_expression,
    _parse_d6_workflow_reference,
    evaluate_jq_single_result,
)
from .strict_definitions import StrictDefinitionRevision
from .strict_manifest import _MAX_MANIFEST_BYTES, _parse_manifest_timestamp
from .strict_variable_mutations import StrictWorkflowVariableMutationStore
from .strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
    _is_symlink_or_junction,
)
from .task_tree import classify_task_tree

_CHILD_DIRECTORY = "children"
_CHILD_MANIFEST_FILENAME = "child-manifest.json"
_CHILD_INPUT_FILENAME = "input.json"
_VARIABLES_FILENAME = "variables.sqlite"
_STAGE_OWNER_FILENAME = ".d6-child-stage-owner.json"
_CHILD_FORMAT_VERSION = 1
_VARIABLE_STORE_SCHEMA_VERSION = 1
_CHILD_SEAL = object()
_PREPARED_INPUT_SEAL = object()


class D6ChildPreparationError(RuntimeError):
    """Value-free failure while preparing or reopening a private child."""

    def __init__(self) -> None:
        super().__init__("D6 child preparation is unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class D6PreparedChildInputV1:
    binding: ChildInvocationBindingV1 = field(repr=False)
    parent: ChildInvocationBindingV1 | None = field(repr=False)
    _normalized_input_json: str = field(repr=False)
    _seal: object = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        return "D6PreparedChildInputV1(<detached>)"

    @property
    def normalized_input(self) -> dict[str, Any]:
        if self._seal is not _PREPARED_INPUT_SEAL:
            raise D6ChildPreparationError()
        value = parse_strict_json(self._normalized_input_json)
        if type(value) is not dict:
            raise D6ChildPreparationError()
        return value

    def to_json(self) -> str:
        if self._seal is not _PREPARED_INPUT_SEAL:
            raise D6ChildPreparationError()
        return canonical_json(
            {
                "version": 1,
                "binding": _binding_value(self.binding),
                "parent": None if self.parent is None else _binding_value(self.parent),
                "normalized_input": parse_strict_json(self._normalized_input_json),
            }
        )


@dataclass(frozen=True, slots=True, repr=False)
class D6PreparedChildV1:
    binding: ChildInvocationBindingV1 = field(repr=False)
    directory: Path = field(repr=False)
    _normalized_input_json: str = field(repr=False)
    durable_input: D6PreparedChildInputV1 = field(repr=False)
    variable_runtime: D6ChildVariableRuntimeV1 = field(repr=False)
    _seal: object = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        return "D6PreparedChildV1(<prepared>)"

    @property
    def normalized_input(self) -> dict[str, Any]:
        if self._seal is not _CHILD_SEAL:
            raise D6ChildPreparationError()
        value = parse_strict_json(self._normalized_input_json)
        if type(value) is not dict:
            raise D6ChildPreparationError()
        return value


class D6ChildVariableRuntimeV1:
    """Child-local I4 adapter with a D6-only checkpoint identity boundary."""

    def __init__(
        self,
        *,
        snapshot: D6VerifiedPinnedSnapshotV1,
        ledger: ChildInvocationLedgerV1,
        binding: ChildInvocationBindingV1,
        parent: ChildInvocationBindingV1 | None,
        directory: Path,
        normalized_input_json: str,
        created_at: str,
        _seal: object,
    ) -> None:
        try:
            if _seal is not _CHILD_SEAL:
                raise D6ChildPreparationError()
            verify_child_invocation_binding_v1(binding, snapshot.context, parent)
            record = ledger.read_child_record(binding.invocation_sha256)
            if record.binding != binding or record.created_at != created_at:
                raise D6ChildPreparationError()
            revision = snapshot.revision(
                binding.child_definition_id,
                binding.child_definition_revision,
            )
            contract = revision.contract
            if (
                type(contract) is not CompiledContract
                or contract.contract_sha256 != binding.child_contract_sha256
                or revision.binding_digest != binding.child_definition_binding_digest
            ):
                raise D6ChildPreparationError()
            normalized_input = parse_strict_json(normalized_input_json)
            if (
                type(normalized_input) is not dict
                or canonical_json(normalized_input) != normalized_input_json
                or sha256_json(normalized_input) != binding.normalized_input_sha256
            ):
                raise D6ChildPreparationError()
            expected = StrictWorkflowRunBindingInput(
                run_id=binding.child_execution_id,
                workflow_id=binding.child_workflow_id,
                definition_id=binding.child_definition_id,
                definition_revision=binding.child_definition_revision,
                contract_sha256=binding.child_contract_sha256,
                binding_digest=binding.child_definition_binding_digest,
                normalized_input_sha256=binding.normalized_input_sha256,
                created_at=_parse_manifest_timestamp(created_at),
                run_format_version=2,
                store_schema_version=_VARIABLE_STORE_SCHEMA_VERSION,
            )
            mutation_store = StrictWorkflowVariableMutationStore(
                directory,
                expected,
                contract,
            )
            mutation_store.verify_complete_state_readonly()
            from .structured_loops import compile_structured_loop_plan

            loop_plan = compile_structured_loop_plan(
                revision.definition,
                strict_contract=contract,
            )
            scope_plan = loop_plan if loop_plan.is_d5_revision else None
            identity = _child_checkpoint_identity(binding)
            self.runtime_adapter = D6WorkflowVariableRuntimeAdapter(
                directory,
                contract,
                mutation_store,
                normalized_input=normalized_input,
                pinned_definition=revision.definition,
                scope_plan=scope_plan,
                checkpoint_identity=identity,
                d6_max_tasks=snapshot.context.manifest.max_tasks,
                d6_max_live_codex_jobs=binding.child_max_live_codex_jobs,
            )
            self._snapshot = snapshot
            self._ledger = ledger
            self._binding = binding
            self._parent = parent
            self._contract = contract
            self._created_at = created_at
            self._checkpoint_identity_json = canonical_json(identity)
        except D6ChildPreparationError:
            raise
        except Exception:
            raise D6ChildPreparationError() from None

    @property
    def checkpoint_identity(self) -> dict[str, object]:
        value = parse_strict_json(self._checkpoint_identity_json)
        if type(value) is not dict:
            raise D6ChildPreparationError()
        return value

    @property
    def checkpoint_context_json(self) -> str:
        try:
            plan_sha256 = None
            if self.runtime_adapter._scope_plan is not None:
                from .strict_executor import _d5_plan_sha256

                plan_sha256 = _d5_plan_sha256(self.runtime_adapter)
            return d6_variable_checkpoint_context_json(
                root_directory=self._snapshot.directory.parent,
                binding=_variable_binding(self._binding, self._created_at),
                contract=self._contract,
                checkpoint_identity=self.checkpoint_identity,
                d5_plan_sha256=plan_sha256,
                max_tasks=self._snapshot.context.manifest.max_tasks
                if plan_sha256 is not None
                else None,
                max_live_codex_jobs=self._binding.child_max_live_codex_jobs
                if plan_sha256 is not None
                else None,
            )
        except Exception:
            raise D6ChildPreparationError() from None

    def record_child_output(self, raw_output: object) -> dict[str, Any]:
        """Persist a D1-validated isolated result, without asserting DBOS success."""
        try:
            binding = self._binding
            record = self._ledger.read_child_record(binding.invocation_sha256)
            if record.binding != binding or record.created_at != self._created_at:
                raise D6ChildPreparationError()
            verified = _make_contract_verified_output(
                binding,
                self._snapshot.context,
                self._parent,
                self._contract,
                raw_output,
            )
            receipt = self._ledger.record_verified_receipt(binding, verified)
            return self._verify_receipt(receipt)
        except D6ChildPreparationError:
            raise
        except Exception:
            raise D6ChildPreparationError() from None

    def read_child_output(self) -> dict[str, Any]:
        try:
            binding = self._binding
            record = self._ledger.read_child_record(binding.invocation_sha256)
            if record.binding != binding or record.created_at != self._created_at:
                raise D6ChildPreparationError()
            receipt = self._ledger.read_receipt(binding.invocation_sha256)
            if receipt is None:
                raise D6ChildPreparationError()
            return self._verify_receipt(receipt)
        except D6ChildPreparationError:
            raise
        except Exception:
            raise D6ChildPreparationError() from None

    def _verify_receipt(self, receipt: ChildInvocationReceiptV1) -> dict[str, Any]:
        binding = self._binding
        if receipt.binding_sha256 != binding.binding_sha256:
            raise D6ChildPreparationError()
        value = parse_strict_json(receipt.result_json)
        if (
            type(value) is not dict
            or canonical_json(value) != receipt.result_json
            or sha256_json(value) != receipt.result_sha256
        ):
            raise D6ChildPreparationError()
        validated = validate_output(self._contract, value)
        if canonical_json(validated) != receipt.result_json:
            raise D6ChildPreparationError()
        detached = parse_strict_json(receipt.result_json)
        if type(detached) is not dict:
            raise D6ChildPreparationError()
        return detached


class D6ChildWorkflowPreparer:
    """Prepare one pinned child invocation under an I1-B verified root context."""

    def __init__(
        self,
        snapshot: D6VerifiedPinnedSnapshotV1,
        ledger: ChildInvocationLedgerV1,
    ) -> None:
        try:
            root_directory = snapshot.directory.parent.resolve(strict=True)
            configured_ledger_root = ledger.root_run_directory.resolve(strict=True)
            if root_directory != configured_ledger_root:
                raise D6ChildPreparationError()
            self._snapshot = snapshot
            self._ledger = ledger
            self._context = snapshot.context
        except D6ChildPreparationError:
            raise
        except Exception:
            raise D6ChildPreparationError() from None

    def prepare_child(
        self,
        parent: ChildInvocationBindingV1 | None,
        node_pointer: str,
        iteration_vector: tuple[int, ...] | list[int],
        *,
        parent_eval_data: object,
        jq_variables: Mapping[str, object],
    ) -> D6PreparedChildV1:
        prepared_input = self.prepare_child_input(
            parent,
            node_pointer,
            iteration_vector,
            parent_eval_data=parent_eval_data,
            jq_variables=jq_variables,
        )
        return self.prepare_from_saved(prepared_input)

    def prepare_child_input(
        self,
        parent: ChildInvocationBindingV1 | None,
        node_pointer: str,
        iteration_vector: tuple[int, ...] | list[int],
        *,
        parent_eval_data: object,
        jq_variables: Mapping[str, object],
    ) -> D6PreparedChildInputV1:
        """Persist or restore immutable child input before snapshot materialization."""
        try:
            parent_revision = self._parent_revision(parent)
            task_spec, callee_key = self._verified_call(parent_revision, node_pointer)
            raw_data = _detached_json(parent_eval_data)
            raw_variables = _detached_variables(jq_variables)
            with_value = task_spec.get("with")
            if type(with_value) is not dict or set(with_value) != {
                "definition_id",
                "revision",
                "input",
            }:
                raise D6ChildPreparationError()
            child_revision = self._snapshot.revision(
                callee_key.definition_id,
                callee_key.revision,
            )
            child_contract = child_revision.contract
            if type(child_contract) is not CompiledContract:
                raise D6ChildPreparationError()
            from .structured_loops import compile_structured_loop_plan

            parent_plan = compile_structured_loop_plan(
                parent_revision.definition,
                strict_contract=parent_revision.contract,
            )
            d5_parent_plan = parent_plan if parent_plan.is_d5_revision else None
            parent_eval_sha256 = sha256_json(raw_data)
            jq_variables_sha256 = sha256_json(raw_variables)
            if type(self._ledger) is ChildInvocationLedgerV2:
                manifest = self._context.manifest
                parent_execution_id = (
                    manifest.run_id if parent is None else parent.child_execution_id
                )
                parent_workflow_id = (
                    manifest.workflow_id if parent is None else parent.child_workflow_id
                )
                existing = self._ledger.find_prepared_child(
                    parent_execution_id=parent_execution_id,
                    parent_workflow_id=parent_workflow_id,
                    parent=parent,
                    node_pointer=node_pointer,
                    iteration_vector=iteration_vector,
                )
                if existing is not None:
                    binding = existing.binding
                    normalized = existing.normalized_input
                    normalized_json = canonical_json(normalized)
                    if (
                        existing.parent_eval_sha256 != parent_eval_sha256
                        or existing.jq_variables_sha256 != jq_variables_sha256
                        or binding.child_definition_id != callee_key.definition_id
                        or binding.child_definition_revision != callee_key.revision
                        or canonical_json(normalize_input(child_contract, normalized))
                        != existing.normalized_input_json
                        or normalized_json != existing.normalized_input_json
                    ):
                        raise D6ChildPreparationError()
                    return D6PreparedChildInputV1(
                        binding=binding,
                        parent=parent,
                        _normalized_input_json=normalized_json,
                        _seal=_PREPARED_INPUT_SEAL,
                    )
            raw_child_input = _evaluate_child_input(
                with_value["input"],
                raw_data,
                raw_variables,
                parent_revision.contract,
                plan=d5_parent_plan,
                node_pointer=node_pointer,
                variable_names=frozenset(raw_variables),
            )
            if type(raw_child_input) is not dict:
                raise D6ChildPreparationError()
            normalized = normalize_input(child_contract, raw_child_input)
            normalized_json = canonical_json(normalized)
            input_bytes = normalized_json.encode("utf-8", errors="strict")
            if not input_bytes or len(input_bytes) > MAX_INPUT_BYTES:
                raise D6ChildPreparationError()
            binding = make_child_invocation_binding_v1(
                self._context,
                parent,
                node_pointer,
                iteration_vector,
                sha256_json(normalized),
            )
            if (
                binding.child_definition_id != callee_key.definition_id
                or binding.child_definition_revision != callee_key.revision
            ):
                raise D6ChildPreparationError()
            if type(self._ledger) is ChildInvocationLedgerV2:
                self._ledger.prepare_child_input(
                    binding,
                    parent=parent,
                    normalized_input_json=normalized_json,
                    parent_eval_sha256=parent_eval_sha256,
                    jq_variables_sha256=jq_variables_sha256,
                )
            else:
                self._ledger.prepare_child(binding, parent=parent)
            return D6PreparedChildInputV1(
                binding=binding,
                parent=parent,
                _normalized_input_json=normalized_json,
                _seal=_PREPARED_INPUT_SEAL,
            )
        except D6ChildPreparationError:
            raise
        except (D6BindingError, D6ChildLedgerError, D6PinnedSnapshotError, OwsError):
            raise D6ChildPreparationError() from None
        except Exception:
            raise D6ChildPreparationError() from None

    def prepare_from_saved(self, prepared_input: D6PreparedChildInputV1) -> D6PreparedChildV1:
        """Materialize a saved preparation without reevaluating parent expressions."""
        try:
            if (
                type(prepared_input) is not D6PreparedChildInputV1
                or prepared_input._seal is not _PREPARED_INPUT_SEAL
            ):
                raise D6ChildPreparationError()
            binding = prepared_input.binding
            parent = prepared_input.parent
            verify_child_invocation_binding_v1(binding, self._context, parent)
            record = self._ledger.read_child_record(binding.invocation_sha256)
            if record.binding != binding:
                raise D6ChildPreparationError()
            if type(self._ledger) is ChildInvocationLedgerV2:
                persisted = self._ledger.find_prepared_child(
                    parent_execution_id=binding.parent_execution_id,
                    parent_workflow_id=binding.parent_workflow_id,
                    parent=parent,
                    node_pointer=binding.node_pointer,
                    iteration_vector=binding.iteration_vector,
                )
                if (
                    persisted is None
                    or persisted.binding != binding
                    or persisted.created_at != record.created_at
                    or persisted.normalized_input_json != prepared_input._normalized_input_json
                ):
                    raise D6ChildPreparationError()
            normalized_input = prepared_input.normalized_input
            revision = self._snapshot.revision(
                binding.child_definition_id,
                binding.child_definition_revision,
            )
            contract = revision.contract
            if (
                type(contract) is not CompiledContract
                or revision.contract_sha256 != binding.child_contract_sha256
                or revision.binding_digest != binding.child_definition_binding_digest
                or canonical_json(normalize_input(contract, normalized_input))
                != prepared_input._normalized_input_json
                or sha256_json(normalized_input) != binding.normalized_input_sha256
            ):
                raise D6ChildPreparationError()
            child_directory = self._materialize_child(
                binding,
                prepared_input._normalized_input_json,
                revision,
                record,
            )
            variable_runtime = D6ChildVariableRuntimeV1(
                snapshot=self._snapshot,
                ledger=self._ledger,
                binding=binding,
                parent=parent,
                directory=child_directory,
                normalized_input_json=prepared_input._normalized_input_json,
                created_at=record.created_at,
                _seal=_CHILD_SEAL,
            )
            return D6PreparedChildV1(
                binding=binding,
                directory=child_directory,
                _normalized_input_json=prepared_input._normalized_input_json,
                durable_input=prepared_input,
                variable_runtime=variable_runtime,
                _seal=_CHILD_SEAL,
            )
        except D6ChildPreparationError:
            raise
        except Exception:
            raise D6ChildPreparationError() from None

    def _parent_revision(
        self,
        parent: ChildInvocationBindingV1 | None,
    ) -> StrictDefinitionRevision:
        if parent is None:
            manifest = self._context.manifest
            return self._snapshot.revision(manifest.definition_id, manifest.definition_revision)
        record = self._ledger.read_child_record(parent.invocation_sha256)
        if record.binding != parent:
            raise D6ChildPreparationError()
        return self._snapshot.revision(
            parent.child_definition_id,
            parent.child_definition_revision,
        )

    def _verified_call(
        self,
        parent_revision: StrictDefinitionRevision,
        node_pointer: str,
    ) -> tuple[dict[str, Any], WorkflowRevisionKey]:
        if type(node_pointer) is not str:
            raise D6ChildPreparationError()
        caller = WorkflowRevisionKey(parent_revision.definition_id, parent_revision.revision)
        edges = [
            edge
            for edge in self._context.graph_plan.edges
            if edge.caller == caller and edge.node_pointer == node_pointer
        ]
        if len(edges) != 1:
            raise D6ChildPreparationError()
        classification = classify_task_tree(
            parent_revision.definition,
            strict_contract=True,
        )
        calls = [
            call
            for call in classification.calls
            if call.node_pointer == node_pointer and call.target == "codexbridge-workflow"
        ]
        if len(calls) != 1:
            raise D6ChildPreparationError()
        task_spec = calls[0].task_spec
        definition_id, revision = _parse_d6_workflow_reference(task_spec.get("with"))
        edge = edges[0]
        if (definition_id, revision) != (edge.callee.definition_id, edge.callee.revision):
            raise D6ChildPreparationError()
        return task_spec, edge.callee

    def _materialize_child(
        self,
        binding: ChildInvocationBindingV1,
        normalized_input_json: str,
        revision: StrictDefinitionRevision,
        record: ChildInvocationRecordV1,
    ) -> Path:
        root = self._snapshot.directory.parent.resolve(strict=True)
        children = root / _CHILD_DIRECTORY
        if _is_symlink_or_junction(children):
            raise D6ChildPreparationError()
        if not children.exists():
            children.mkdir()
        if not children.is_dir() or children.resolve(strict=True).parent != root:
            raise D6ChildPreparationError()
        target = children / binding.child_execution_id
        if _is_symlink_or_junction(target):
            raise D6ChildPreparationError()
        if target.exists():
            self._verify_child_directory(target, binding, normalized_input_json, revision, record)
            return target.resolve(strict=True)

        _cleanup_owned_child_stages(children, binding)

        stage = Path(tempfile.mkdtemp(prefix=".d6-child-stage-", dir=children))
        published = False
        try:
            if _is_symlink_or_junction(stage):
                raise D6ChildPreparationError()
            (stage / _STAGE_OWNER_FILENAME).write_bytes(_child_stage_owner_bytes(binding))
            (stage / _CHILD_MANIFEST_FILENAME).write_bytes(
                _child_manifest_bytes(binding, record.created_at)
            )
            (stage / _CHILD_INPUT_FILENAME).write_bytes(
                normalized_input_json.encode("utf-8", errors="strict")
            )
            variable_binding = _variable_binding(binding, record.created_at)
            StrictWorkflowVariableStore(stage).initialize_new_database(variable_binding)
            from .strict_executor import _initialize_d6_execution_checkpoint_store

            _initialize_d6_execution_checkpoint_store(
                stage,
                self._snapshot.context.manifest,
                binding,
                diagnostic_directory=root,
            )
            self._verify_child_directory(
                stage,
                binding,
                normalized_input_json,
                revision,
                record,
                stage_owner=True,
            )
            (stage / _STAGE_OWNER_FILENAME).unlink()
            try:
                os.rename(stage, target)
                published = True
            except OSError:
                if not target.exists() or _is_symlink_or_junction(target):
                    raise
                self._verify_child_directory(
                    target,
                    binding,
                    normalized_input_json,
                    revision,
                    record,
                )
                _remove_owned_child_stage(stage, binding, current_process=True)
                return target.resolve(strict=True)
            self._verify_child_directory(target, binding, normalized_input_json, revision, record)
            return target.resolve(strict=True)
        except D6ChildPreparationError:
            raise
        except Exception:
            raise D6ChildPreparationError() from None
        finally:
            if not published and stage.exists():
                _remove_owned_child_stage(stage, binding, current_process=True)

    def _verify_child_directory(
        self,
        directory: Path,
        binding: ChildInvocationBindingV1,
        normalized_input_json: str,
        revision: StrictDefinitionRevision,
        record: ChildInvocationRecordV1,
        *,
        stage_owner: bool = False,
    ) -> None:
        if (
            _is_symlink_or_junction(directory)
            or not directory.is_dir()
            or directory.resolve(strict=True).parent != directory.parent.resolve(strict=True)
        ):
            raise D6ChildPreparationError()
        files = _list_child_files(directory)
        required = {_CHILD_MANIFEST_FILENAME, _CHILD_INPUT_FILENAME, _VARIABLES_FILENAME}
        if stage_owner:
            required.add(_STAGE_OWNER_FILENAME)
        checkpoint_files = {
            "execution_checkpoints.sqlite",
            "execution_checkpoints.sqlite-wal",
            "execution_checkpoints.sqlite-shm",
            "execution_checkpoints.sqlite-journal",
        }
        allowed = (
            required
            | checkpoint_files
            | {
                f"{_VARIABLES_FILENAME}-wal",
                f"{_VARIABLES_FILENAME}-shm",
                f"{_VARIABLES_FILENAME}-journal",
            }
        )
        try:
            from .task_tree import classify_task_tree

            has_agent = bool(
                classify_task_tree(revision.definition, strict_contract=True).agent_calls
            )
        except Exception:
            raise D6ChildPreparationError() from None
        if has_agent:
            agent_database = "agent_invocations.sqlite"
            allowed.update(
                {
                    agent_database,
                    f"{agent_database}-wal",
                    f"{agent_database}-shm",
                    f"{agent_database}-journal",
                }
            )
            if agent_database in files and _is_symlink_or_junction(directory / agent_database):
                raise D6ChildPreparationError()
        if not required.issubset(files) or not files.issubset(allowed):
            raise D6ChildPreparationError()
        if stage_owner and _read_child_file(
            directory / _STAGE_OWNER_FILENAME, 4096
        ) != _child_stage_owner_bytes(binding):
            raise D6ChildPreparationError()
        manifest_bytes = _read_child_file(
            directory / _CHILD_MANIFEST_FILENAME,
            _MAX_MANIFEST_BYTES + 4096,
        )
        if manifest_bytes != _child_manifest_bytes(binding, record.created_at):
            raise D6ChildPreparationError()
        input_bytes = _read_child_file(directory / _CHILD_INPUT_FILENAME, MAX_INPUT_BYTES)
        stored_input = parse_strict_json(input_bytes)
        if (
            input_bytes.decode("utf-8", errors="strict") != normalized_input_json
            or type(stored_input) is not dict
            or canonical_json(stored_input).encode("utf-8") != input_bytes
            or sha256_json(stored_input) != binding.normalized_input_sha256
        ):
            raise D6ChildPreparationError()
        if revision.contract is None or revision.contract_sha256 != binding.child_contract_sha256:
            raise D6ChildPreparationError()
        variable_store = StrictWorkflowVariableMutationStore(
            directory,
            _variable_binding(binding, record.created_at),
            revision.contract,
        )
        variable_store.verify_complete_state_readonly()
        from .strict_executor import _inspect_optional_d6_execution_checkpoint_store

        _inspect_optional_d6_execution_checkpoint_store(
            directory,
            self._snapshot.context.manifest,
            binding,
            missing_is_unavailable=not stage_owner,
            diagnostic_directory=self._snapshot.directory.parent.resolve(strict=True),
        )


def restore_prepared_child_input_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    payload: str,
) -> D6PreparedChildInputV1:
    """Restore and verify a durable prepared value without reevaluating its input."""
    try:
        max_bytes = MAX_INPUT_BYTES + MAX_OUTPUT_BYTES + 4096
        if type(payload) is not str or len(payload.encode("utf-8", errors="strict")) > max_bytes:
            raise D6ChildPreparationError()
        value = parse_strict_json(payload)
        if (
            type(value) is not dict
            or set(value) != {"version", "binding", "parent", "normalized_input"}
            or type(value["version"]) is not int
            or value["version"] != 1
            or type(value["normalized_input"]) is not dict
            or canonical_json(value) != payload
        ):
            raise D6ChildPreparationError()
        binding = _binding_from_value(value["binding"])
        parent = None if value["parent"] is None else _binding_from_value(value["parent"])
        verify_child_invocation_binding_v1(binding, snapshot.context, parent)
        revision = snapshot.revision(
            binding.child_definition_id,
            binding.child_definition_revision,
        )
        contract = revision.contract
        if type(contract) is not CompiledContract:
            raise D6ChildPreparationError()
        normalized = normalize_input(contract, value["normalized_input"])
        normalized_json = canonical_json(normalized)
        if (
            contract.contract_sha256 != binding.child_contract_sha256
            or revision.binding_digest != binding.child_definition_binding_digest
            or normalized_json != canonical_json(value["normalized_input"])
            or sha256_json(normalized) != binding.normalized_input_sha256
        ):
            raise D6ChildPreparationError()
        return D6PreparedChildInputV1(
            binding=binding,
            parent=parent,
            _normalized_input_json=normalized_json,
            _seal=_PREPARED_INPUT_SEAL,
        )
    except D6ChildPreparationError:
        raise
    except Exception:
        raise D6ChildPreparationError() from None


def _evaluate_child_input(
    template: object,
    data: object,
    variables: dict[str, Any],
    contract: CompiledContract | None,
    *,
    plan: Any | None = None,
    node_pointer: str | None = None,
    variable_names: frozenset[str] = frozenset(),
) -> Any:
    if contract is None:
        raise D6ChildPreparationError()

    def evaluate(value: str) -> Any:
        expression = value
        if plan is not None and node_pointer is not None:
            if not value.startswith("${") or not value.endswith("}"):
                raise D6ChildPreparationError()
            from .structured_loops import rewrite_structured_loop_expression

            rewritten = rewrite_structured_loop_expression(
                plan,
                contract,
                node_pointer,
                "operation",
                value,
                variable_names=variable_names,
            )
            expression = "${" + rewritten + "}"
        return evaluate_jq_single_result(
            expression,
            data,
            variables,
            strict_contract=(contract if plan is None or node_pointer is None else None),
            strict_error_boundary=True,
        )

    if type(template) is str:
        return _detached_json(evaluate(template))
    if type(template) is not dict:
        raise D6ChildPreparationError()

    def visit(value: object) -> Any:
        if type(value) is str:
            expression = _optional_expression(value, "child_input")
            if expression is None:
                return value
            return _detached_json(evaluate(value))
        if type(value) is dict:
            if any(type(key) is not str for key in value):
                raise D6ChildPreparationError()
            return {key: visit(item) for key, item in value.items()}
        if type(value) is list:
            return [visit(item) for item in value]
        return value

    result = visit(template)
    if type(result) is not dict:
        raise D6ChildPreparationError()
    return _detached_json(result)


def _make_contract_verified_output(
    binding: ChildInvocationBindingV1,
    context: D6VerifiedRootContextV1,
    parent: ChildInvocationBindingV1 | None,
    contract: CompiledContract,
    raw_output: object,
) -> _VerifiedChildOutputV1:
    try:
        if (
            type(contract) is not CompiledContract
            or contract.contract_sha256 != binding.child_contract_sha256
        ):
            raise D6ChildPreparationError()
        verify_child_invocation_binding_v1(binding, context, parent)
        validated = validate_output(contract, raw_output)
        result_json = canonical_json(validated)
        result_bytes = result_json.encode("utf-8", errors="strict")
        if not result_bytes or len(result_bytes) > MAX_OUTPUT_BYTES:
            raise D6ChildPreparationError()
        return _VerifiedChildOutputV1(
            binding.invocation_sha256,
            binding.binding_sha256,
            result_json,
            hashlib.sha256(result_bytes).hexdigest(),
        )
    except D6ChildPreparationError:
        raise
    except Exception:
        raise D6ChildPreparationError() from None


def _detached_json(value: object) -> Any:
    serialized = canonical_json(value)
    detached = parse_strict_json(serialized)
    return detached


def _detached_variables(value: Mapping[str, object]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise D6ChildPreparationError()
    raw = dict(value)
    if any(type(key) is not str or not key for key in raw):
        raise D6ChildPreparationError()
    detached = _detached_json(raw)
    if type(detached) is not dict:
        raise D6ChildPreparationError()
    return detached


def _binding_value(binding: ChildInvocationBindingV1) -> dict[str, object]:
    value: dict[str, object] = {item.name: getattr(binding, item.name) for item in fields(binding)}
    value["iteration_vector"] = list(binding.iteration_vector)
    return value


def _binding_from_value(value: object) -> ChildInvocationBindingV1:
    expected_fields = {item.name for item in fields(ChildInvocationBindingV1)}
    if type(value) is not dict or set(value) != expected_fields:
        raise D6ChildPreparationError()
    if type(value["iteration_vector"]) is not list:
        raise D6ChildPreparationError()
    detached = dict(value)
    detached["iteration_vector"] = tuple(detached["iteration_vector"])
    try:
        binding = ChildInvocationBindingV1(**detached)
        if _binding_value(binding) != value:
            raise D6ChildPreparationError()
        return binding
    except D6ChildPreparationError:
        raise
    except Exception:
        raise D6ChildPreparationError() from None


def _child_manifest_bytes(binding: ChildInvocationBindingV1, created_at: str) -> bytes:
    manifest = {
        "child_format_version": _CHILD_FORMAT_VERSION,
        "binding": _binding_value(binding),
        "binding_sha256": binding.binding_sha256,
        "normalized_input_sha256": binding.normalized_input_sha256,
        "created_at": created_at,
        "variable_store_filename": _VARIABLES_FILENAME,
        "variable_store_schema_version": _VARIABLE_STORE_SCHEMA_VERSION,
    }
    payload = canonical_json(manifest).encode("utf-8", errors="strict")
    if len(payload) > _MAX_MANIFEST_BYTES + 4096:
        raise D6ChildPreparationError()
    _parse_manifest_timestamp(created_at)
    return payload


def _variable_binding(
    binding: ChildInvocationBindingV1,
    created_at: str,
) -> StrictWorkflowRunBindingInput:
    return StrictWorkflowRunBindingInput(
        run_id=binding.child_execution_id,
        workflow_id=binding.child_workflow_id,
        definition_id=binding.child_definition_id,
        definition_revision=binding.child_definition_revision,
        contract_sha256=binding.child_contract_sha256,
        binding_digest=binding.child_definition_binding_digest,
        normalized_input_sha256=binding.normalized_input_sha256,
        created_at=_parse_manifest_timestamp(created_at),
        run_format_version=2,
        store_schema_version=_VARIABLE_STORE_SCHEMA_VERSION,
    )


def _child_checkpoint_identity(binding: ChildInvocationBindingV1) -> dict[str, Any]:
    return {
        "execution_kind": "d6-child-v1",
        "run_id": binding.child_execution_id,
        "workflow_id": binding.child_workflow_id,
        "child_execution_id": binding.child_execution_id,
        "child_workflow_id": binding.child_workflow_id,
        "definition_id": binding.child_definition_id,
        "definition_revision": binding.child_definition_revision,
        "source_sha256": binding.child_source_sha256,
        "canonical_sha256": binding.child_canonical_sha256,
        "contract_sha256": binding.child_contract_sha256,
        "binding_digest": binding.child_definition_binding_digest,
        "normalized_input_sha256": binding.normalized_input_sha256,
        "root_run_id": binding.root_run_id,
        "root_workflow_id": binding.root_workflow_id,
        "root_request_digest": binding.root_request_digest,
        "graph_sha256": binding.graph_sha256,
        "child_invocation_sha256": binding.invocation_sha256,
        "child_binding_sha256": binding.binding_sha256,
    }


def _list_child_files(directory: Path) -> set[str]:
    result: set[str] = set()
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            if (
                _is_symlink_or_junction(path)
                or entry.is_symlink()
                or not entry.is_file(follow_symlinks=False)
            ):
                raise D6ChildPreparationError()
            result.add(entry.name)
    return result


def _child_stage_owner_bytes(binding: ChildInvocationBindingV1) -> bytes:
    return canonical_json(
        {
            "version": 1,
            "invocation_sha256": binding.invocation_sha256,
            "binding_sha256": binding.binding_sha256,
        }
    ).encode("utf-8", errors="strict")


def _cleanup_owned_child_stages(children: Path, binding: ChildInvocationBindingV1) -> None:
    try:
        for stage in children.iterdir():
            if stage.name.startswith(".d6-child-stage-"):
                _remove_owned_child_stage(stage, binding, current_process=False)
    except D6ChildPreparationError:
        raise
    except Exception:
        raise D6ChildPreparationError() from None


def _remove_owned_child_stage(
    stage: Path,
    binding: ChildInvocationBindingV1,
    *,
    current_process: bool,
) -> None:
    try:
        if (
            _is_symlink_or_junction(stage)
            or not stage.is_dir()
            or stage.parent.resolve(strict=True) != stage.resolve(strict=True).parent
        ):
            return
        marker = stage / _STAGE_OWNER_FILENAME
        marker_matches = (
            not _is_symlink_or_junction(marker)
            and marker.is_file()
            and marker.stat().st_size <= 4096
            and marker.read_bytes() == _child_stage_owner_bytes(binding)
        )
        if not current_process and not marker_matches:
            return
        if marker.exists() and not marker_matches:
            return
        with os.scandir(stage) as entries:
            for entry in entries:
                path = Path(entry.path)
                if (
                    _is_symlink_or_junction(path)
                    or entry.is_symlink()
                    or not entry.is_file(follow_symlinks=False)
                ):
                    return
        shutil.rmtree(stage)
    except OSError:
        return


def _read_child_file(path: Path, max_bytes: int) -> bytes:
    if _is_symlink_or_junction(path) or not path.is_file():
        raise D6ChildPreparationError()
    try:
        size = path.stat().st_size
        if size <= 0 or size > max_bytes:
            raise D6ChildPreparationError()
        if path.resolve(strict=True).parent != path.parent.resolve(strict=True):
            raise D6ChildPreparationError()
        payload = path.read_bytes()
    except D6ChildPreparationError:
        raise
    except Exception:
        raise D6ChildPreparationError() from None
    if not payload or len(payload) > max_bytes:
        raise D6ChildPreparationError()
    return payload


__all__ = [
    "D6PreparedChildInputV1",
    "D6ChildPreparationError",
    "D6ChildVariableRuntimeV1",
    "D6ChildWorkflowPreparer",
    "D6PreparedChildV1",
    "restore_prepared_child_input_v1",
]
