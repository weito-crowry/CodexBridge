"""Shared historical reservation and execution bindings for read-only PED consumers."""

from __future__ import annotations

from pathlib import Path

from .d6_child_bindings import ChildInvocationBindingV1, D6RootManifestV3
from .d6_reservation import D6ReservedRootV1, D6RootReservationCoordinator, _read_regular_file
from .execution_checkpoints import ExecutionCheckpointRunBinding
from .strict_manifest import (
    _MAX_MANIFEST_BYTES,
    StrictWorkflowManifestV2,
    StrictWorkflowSnapshotVerification,
)
from .strict_reader_gate import (
    RunFormatVersion,
    StrictReaderGateError,
    _read_manifest_bytes,
    classify_readonly,
    verify_strict_reserved_readonly,
)
from .strict_variables import _is_symlink_or_junction


def read_checkpoint_manifest(root: Path, run_directory: Path, run_id: str) -> bytes:
    try:
        return _read_manifest_bytes(root, run_id)
    except Exception:
        try:
            return _read_regular_file(run_directory / "manifest.json", _MAX_MANIFEST_BYTES)
        except Exception:
            raise StrictReaderGateError() from None


def verify_checkpoint_run(
    root: Path,
    run_id: str,
    manifest_bytes: bytes,
    *,
    expected_workflow_id: str,
    expected_request_digest: str,
    allowed_roots: tuple[str, ...],
) -> StrictWorkflowSnapshotVerification | D6ReservedRootV1 | None:
    """Match the requested run to its reservation. Legacy has no PED binding."""
    run_format = classify_readonly(
        root,
        run_id,
        manifest_bytes,
        expected_workflow_id=expected_workflow_id,
        expected_request_digest=expected_request_digest,
    )
    if run_format is RunFormatVersion.STRICT_V2:
        verified = verify_strict_reserved_readonly(
            root,
            run_id,
            manifest_bytes,
            expected_workflow_id=expected_workflow_id,
            expected_request_digest=expected_request_digest,
            allowed_roots=allowed_roots,
        )
        if verified is None:
            raise StrictReaderGateError()
        return verified
    if run_format is RunFormatVersion.STRICT_V3:
        return D6RootReservationCoordinator(root, allowed_roots).verify_reserved_d6(
            run_id, historical_readonly=True
        )
    return None


def checkpoint_binding(
    manifest: StrictWorkflowManifestV2 | D6RootManifestV3,
    child_binding: ChildInvocationBindingV1 | None = None,
) -> ExecutionCheckpointRunBinding:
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


def checkpoint_child_directory(root: Path, child_execution_id: str) -> Path:
    children = root / "children"
    child = children / child_execution_id
    if not children.is_dir() or not child.is_dir():
        return child
    if _is_symlink_or_junction(children) or _is_symlink_or_junction(child):
        raise ValueError
    if children.resolve(strict=True).parent != root.resolve(strict=True):
        raise ValueError
    if child.resolve(strict=True).parent != children.resolve(strict=True):
        raise ValueError
    return child
