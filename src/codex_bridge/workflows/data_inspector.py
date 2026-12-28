"""Read effective node values from one exact historical Workflow execution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .checkpoint_readers import (
    checkpoint_binding,
    checkpoint_child_directory,
    read_checkpoint_manifest,
    verify_checkpoint_run,
)
from .d6_child_ledger import D6ChildLedgerError
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_reservation import D6ReservationError, D6ReservedRootV1
from .execution_checkpoints import (
    CheckpointKind,
    CheckpointValue,
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointError,
    ExecutionCheckpointIntegrityError,
    ExecutionCheckpointNotFound,
    ExecutionCheckpointRecord,
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStorageUnavailable,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    ValueOrigin,
)
from .strict_manifest import (
    StrictWorkflowSnapshotError,
    _resolve_run_directory,
    _resolve_state_root,
)
from .strict_reader_gate import StrictReaderGateError


class UnsupportedInspectionRun(ExecutionCheckpointError):
    """The legacy run has no strict checkpoint binding."""

    def __init__(self) -> None:
        super().__init__("This run format does not support checkpoint inspection.")


@dataclass(frozen=True, slots=True, repr=False)
class InspectionTarget:
    """Root request identity plus the selected root or D6 child execution."""

    run_id: str
    workflow_id: str
    request_digest: str
    execution_id: str


@dataclass(frozen=True, slots=True, repr=False)
class CheckpointSource:
    """Value-free reference retained when a user selects a historical value."""

    target: InspectionTarget
    binding: ExecutionCheckpointRunBinding
    invocation: NodeInvocationIdentity
    kind: CheckpointKind
    checkpoint_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class InspectedPhase:
    source: CheckpointSource
    origin: ValueOrigin
    value: CheckpointValue
    variables: CheckpointValue


@dataclass(frozen=True, slots=True, repr=False)
class InvocationData:
    pre: InspectedPhase
    post: InspectedPhase | None


class DataInspector:
    """Reopen the selected saved execution for each read. Never start or repair it."""

    def __init__(self, state_root: Path, allowed_roots: tuple[str, ...]) -> None:
        self._state_root = Path(state_root)
        self._allowed_roots = tuple(allowed_roots)

    def list_invocations(
        self,
        target: InspectionTarget,
        *,
        node_pointer: str | None = None,
        iteration_vector: list[int] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[NodeInvocationIdentity, ...]:
        store, binding = self._open(target)
        identities = store.list_invocations(
            node_pointer=node_pointer, iteration_vector=iteration_vector, limit=limit, offset=offset
        )
        for invocation in identities:
            _match_invocation(binding, invocation)
        return identities

    def inspect(
        self, target: InspectionTarget, invocation: NodeInvocationIdentity
    ) -> InvocationData:
        """Read PRE and any POST without inferring an output or a terminal state."""
        data, _, _ = self.inspect_records(target, invocation)
        return data

    def inspect_records(
        self, target: InspectionTarget, invocation: NodeInvocationIdentity
    ) -> tuple[InvocationData, ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]:
        """Read the exact phase records when a caller needs their control evidence."""
        store, binding = self._open(target)
        _match_invocation(binding, invocation)
        pre_record = store.get_checkpoint(invocation, "PRE")
        pre = _phase(target, binding, pre_record)
        try:
            post_record = store.get_checkpoint(invocation, "POST")
            post = _phase(target, binding, post_record)
        except ExecutionCheckpointNotFound:
            post_record = None
            post = None
        return InvocationData(pre, post), pre_record, post_record

    def binding(self, target: InspectionTarget) -> ExecutionCheckpointRunBinding:
        """Return the verified binding of an existing execution without changing it."""
        _, binding = self._open(target)
        return binding

    def read_source(self, source: CheckpointSource) -> InspectedPhase:
        """Revalidate the selected source and return its persisted value for import."""
        store, binding = self._open(source.target)
        if binding != source.binding:
            raise ExecutionCheckpointBindingMismatch()
        _match_invocation(binding, source.invocation)
        record = store.get_checkpoint(source.invocation, source.kind)
        if record.checkpoint_sha256 != source.checkpoint_sha256:
            raise ExecutionCheckpointBindingMismatch()
        phase = _phase(source.target, binding, record)
        if not phase.value.present:
            raise ExecutionCheckpointNotFound()
        return phase

    def _open(
        self, target: InspectionTarget
    ) -> tuple[ExecutionCheckpointStore, ExecutionCheckpointRunBinding]:
        try:
            root = _resolve_state_root(self._state_root)
            directory = _resolve_run_directory(root, target.run_id, create=False)
            manifest_bytes = read_checkpoint_manifest(root, directory, target.run_id)
            verified = verify_checkpoint_run(
                root,
                target.run_id,
                manifest_bytes,
                expected_workflow_id=target.workflow_id,
                expected_request_digest=target.request_digest,
                allowed_roots=self._allowed_roots,
            )
            if verified is None:
                raise UnsupportedInspectionRun()
            if isinstance(verified, D6ReservedRootV1):
                manifest = verified.context.manifest
                if target.execution_id == manifest.run_id:
                    binding = checkpoint_binding(manifest)
                else:
                    ledger = ChildInvocationLedgerV2(directory, verified.context)
                    child = ledger.find_child_by_execution_id(target.execution_id)
                    if child is None:
                        raise ExecutionCheckpointBindingMismatch()
                    directory = checkpoint_child_directory(directory, child.child_execution_id)
                    binding = checkpoint_binding(manifest, child)
            else:
                if target.execution_id != verified.manifest.run_id:
                    raise ExecutionCheckpointBindingMismatch()
                binding = checkpoint_binding(verified.manifest)
        except StrictReaderGateError:
            raise ExecutionCheckpointBindingMismatch() from None
        except (
            StrictWorkflowSnapshotError,
            D6ReservationError,
            D6ChildLedgerError,
            OSError,
            ValueError,
        ):
            raise ExecutionCheckpointStorageUnavailable() from None
        return ExecutionCheckpointStore.open_read_only(directory, binding), binding


def _match_invocation(
    binding: ExecutionCheckpointRunBinding, invocation: NodeInvocationIdentity
) -> None:
    if (
        invocation.execution_id != binding.execution_id
        or invocation.definition_id != binding.definition_id
        or invocation.definition_revision != binding.definition_revision
    ):
        raise ExecutionCheckpointBindingMismatch()


def _phase(
    target: InspectionTarget,
    binding: ExecutionCheckpointRunBinding,
    record: ExecutionCheckpointRecord,
) -> InspectedPhase:
    if record.kind == "PRE":
        value, origin = record.effective_input, record.input_origin
    else:
        value, origin = record.effective_output, record.output_origin
    if value is None or origin is None:
        raise ExecutionCheckpointIntegrityError()
    source = CheckpointSource(
        target, binding, record.invocation, record.kind, record.checkpoint_sha256
    )
    return InspectedPhase(source, origin, value, record.variables)
