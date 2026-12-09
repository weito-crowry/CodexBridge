from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .contracts import CompiledContract
from .d6_child_bindings import D6RootManifestV3, parse_d6_root_manifest_v3
from .d6_reservation import D6RootReservationCoordinator
from .strict_reader_gate import RunFormatVersion, classify_readonly


@dataclass(frozen=True, slots=True, repr=False)
class D6TaskProjectionVerification:
    manifest: D6RootManifestV3 = field(repr=False)
    definition: dict[str, Any] = field(repr=False)
    contract: CompiledContract = field(repr=False)
    run_directory: Path = field(repr=False)
    reason_code: str = field(repr=False)


def verify_d6_task_projection_source(
    state_root: Path,
    row: Any,
    inspection: Any,
    manifest_bytes: bytes,
) -> D6TaskProjectionVerification:
    """Reverify a v3 run's pinned root source for read-only task projection."""
    metadata = inspection._strict_metadata
    if (
        metadata is None
        or metadata.run_format_version != 3
        or metadata.reason_code == "run_integrity_invalid"
    ):
        raise ValueError("D6 task source is unavailable")
    if (
        classify_readonly(
            state_root,
            row.run_id,
            manifest_bytes,
            expected_workflow_id=row.workflow_id,
            expected_request_digest=row.request_digest,
        )
        is not RunFormatVersion.STRICT_V3
    ):
        raise ValueError("D6 task source is unavailable")

    manifest = parse_d6_root_manifest_v3(manifest_bytes)
    reserved = D6RootReservationCoordinator(state_root, ()).verify_reserved_d6(
        row.run_id,
        historical_readonly=True,
    )
    fresh_manifest = reserved.context.manifest
    if (
        manifest != fresh_manifest
        or manifest.workflow_id != row.workflow_id
        or manifest.run_id != row.run_id
        or manifest.request_digest != row.request_digest
        or metadata.contract_version != fresh_manifest.contract_version
        or metadata.contract_sha256 != fresh_manifest.contract_sha256
        or metadata.binding_digest != fresh_manifest.binding_digest
    ):
        raise ValueError("D6 task source is unavailable")

    root_revision = reserved.snapshot.revision(
        manifest.definition_id,
        manifest.definition_revision,
    )
    if (
        not isinstance(root_revision.definition, dict)
        or type(root_revision.contract) is not CompiledContract
    ):
        raise ValueError("D6 task source is unavailable")
    return D6TaskProjectionVerification(
        manifest=manifest,
        definition=root_revision.definition,
        contract=root_revision.contract,
        run_directory=reserved.run_directory,
        reason_code=metadata.reason_code or "workflow_not_confirmed",
    )
