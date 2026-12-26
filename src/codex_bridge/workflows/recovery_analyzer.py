"""Read-only recovery evidence analysis for one exact Workflow run."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .agent_contracts import TargetContext
from .agent_ledger import AgentInvocationLedger, AgentInvocationRecord
from .contracts import canonical_json, sha256_json
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_reservation import (
    D6ReservedRootV1,
    D6RootReservationCoordinator,
    _read_regular_file,
)
from .d6_tree_projection import (
    D6RootWorkerObservationV1,
    D6TreeProjectionError,
    project_d6_tree_status,
    read_verified_d6_child_native_result_digests,
)
from .execution_checkpoints import (
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointRecord,
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStore,
    ExecutionCheckpointStoreInspection,
)
from .recovery_agent_reparse import AgentSavedTextReparse, reparse_saved_agent_text
from .recovery_dbos_reader import (
    RecoveryDBOSError,
    RecoveryDBOSOperation,
    RecoveryDBOSReader,
    RecoveryDBOSWorkflowStatus,
)
from .strict_manifest import (
    _MAX_MANIFEST_BYTES,
    StrictWorkflowManifestV2,
    StrictWorkflowSnapshotVerification,
    _parse_manifest_timestamp,
    _resolve_run_directory,
    _resolve_state_root,
    _run_binding_input,
)
from .strict_reader_gate import (
    RunFormatVersion,
    StrictReaderGateError,
    _read_manifest_bytes,
    classify_readonly,
    verify_strict_reserved_readonly,
)
from .strict_variable_mutations import (
    MutationContext,
    StrictWorkflowVariableLedgerInfo,
    StrictWorkflowVariableMutation,
    StrictWorkflowVariableMutationStore,
)
from .strict_variables import StrictWorkflowRunBindingInput, _is_symlink_or_junction

EvidenceStatus = Literal["verified", "missing", "mismatch", "unsupported", "unavailable"]
DecisionStatus = Literal["ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN"]


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryEvidenceFinding:
    evidence_type: str = field(repr=False)
    status: EvidenceStatus = field(repr=False)
    reason_code: str = field(repr=False)
    execution_id: str | None = field(default=None, repr=False)
    invocation_id: str | None = field(default=None, repr=False)
    node_pointer: str | None = field(default=None, repr=False)
    digest_sha256: str | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        return f"RecoveryEvidenceFinding({self.evidence_type!r}, {self.status!r})"


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryDecision:
    status: DecisionStatus = field(repr=False)
    reason_code: str = field(repr=False)
    verified_facts: tuple[str, ...] = field(repr=False)

    def __repr__(self) -> str:
        return f"RecoveryDecision({self.status!r}, {self.reason_code!r})"


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryChildEvidence:
    child_execution_id: str = field(repr=False)
    child_workflow_id: str = field(repr=False)
    invocation_sha256: str = field(repr=False)
    receipt_status: EvidenceStatus = field(repr=False)
    ped_status: EvidenceStatus = field(repr=False)

    def __repr__(self) -> str:
        return f"RecoveryChildEvidence(receipt={self.receipt_status!r}, ped={self.ped_status!r})"


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryAnalysis:
    run_id: str = field(repr=False)
    expected_workflow_id: str = field(repr=False)
    expected_request_digest: str = field(repr=False)
    run_format_version: int | None = field(repr=False)
    binding_status: EvidenceStatus = field(repr=False)
    dbos_status: str | None = field(repr=False)
    dbos_operations: tuple[RecoveryDBOSOperation, ...] = field(repr=False)
    checkpoint_count: int | None = field(repr=False)
    variable_frame_count: int | None = field(repr=False)
    variable_state_count: int | None = field(repr=False)
    variable_mutation_count: int | None = field(repr=False)
    evidence: tuple[RecoveryEvidenceFinding, ...] = field(repr=False)
    agent_reparses: tuple[AgentSavedTextReparse, ...] = field(repr=False)
    children: tuple[RecoveryChildEvidence, ...] = field(repr=False)
    existing_run_continuation: RecoveryDecision = field(repr=False)
    derived_checkpoint_restoration: RecoveryDecision = field(repr=False)

    def __repr__(self) -> str:
        return (
            "RecoveryAnalysis("
            f"run_format_version={self.run_format_version!r}, "
            f"evidence_count={len(self.evidence)}, "
            f"agent_count={len(self.agent_reparses)}, child_count={len(self.children)})"
        )


@dataclass(slots=True)
class _RunReadContext:
    run_directory: Path
    manifest: Any | None = None
    strict_verification: StrictWorkflowSnapshotVerification | None = None
    d6_reserved: D6ReservedRootV1 | None = None
    run_format_version: int | None = None
    binding_status: EvidenceStatus = "unavailable"
    variables_by_execution: dict[str, dict[str, StrictWorkflowVariableMutation]] = field(
        default_factory=dict
    )
    variable_stores_by_execution: dict[str, StrictWorkflowVariableMutationStore] = field(
        default_factory=dict
    )
    variable_info: StrictWorkflowVariableLedgerInfo | None = None
    agents_by_invocation: dict[str, AgentInvocationRecord] = field(default_factory=dict)
    checkpoint_records: list[ExecutionCheckpointRecord] = field(default_factory=list)
    checkpoint_store_statuses: list[EvidenceStatus] = field(default_factory=list)
    checkpoint_count: int | None = None
    d6_children_by_invocation: dict[str, Any] = field(default_factory=dict)
    d6_receipts_by_invocation: dict[str, Any] = field(default_factory=dict)
    d6_native_result_digests_by_workflow: dict[str, str] = field(default_factory=dict)
    d6_projection_status: str | None = None


class RecoveryAnalyzer:
    """Analyze a caller-selected run using existing authoritative readers."""

    def __init__(self, state_root: Path, allowed_roots: tuple[str, ...]) -> None:
        self._state_root = Path(state_root)
        self._allowed_roots = tuple(allowed_roots)

    def analyze(
        self,
        run_id: str,
        *,
        expected_workflow_id: str,
        expected_request_digest: str,
    ) -> RecoveryAnalysis:
        evidence: list[RecoveryEvidenceFinding] = []
        agent_reparses: list[AgentSavedTextReparse] = []
        children: list[RecoveryChildEvidence] = []
        if not _is_nonempty_text(run_id) or not _is_nonempty_text(expected_workflow_id):
            return _invalid_analysis(run_id, expected_workflow_id, expected_request_digest)
        if not _is_sha256(expected_request_digest):
            return _invalid_analysis(run_id, expected_workflow_id, expected_request_digest)
        try:
            root = _resolve_state_root(self._state_root)
            run_directory = _resolve_run_directory(root, run_id, create=False)
        except Exception:
            finding = _finding("run_binding", "unavailable", "run_directory_unavailable")
            return _analysis_from_parts(
                run_id,
                expected_workflow_id,
                expected_request_digest,
                None,
                "unavailable",
                None,
                (),
                None,
                None,
                None,
                None,
                (finding,),
                (),
                (),
                RecoveryDecision("UNKNOWN", "run_identity_unavailable", ()),
                RecoveryDecision("UNKNOWN", "run_identity_unavailable", ()),
            )

        context = _RunReadContext(run_directory)
        try:
            manifest_bytes = _read_recovery_manifest_bytes(root, run_directory, run_id)
            context.run_format_version = _manifest_format_hint(manifest_bytes)
            run_format = classify_readonly(
                root,
                run_id,
                manifest_bytes,
                expected_workflow_id=expected_workflow_id,
                expected_request_digest=expected_request_digest,
            )
            if run_format is RunFormatVersion.STRICT_V2:
                context.run_format_version = 2
                context.strict_verification = verify_strict_reserved_readonly(
                    root,
                    run_id,
                    manifest_bytes,
                    expected_workflow_id=expected_workflow_id,
                    expected_request_digest=expected_request_digest,
                    allowed_roots=self._allowed_roots,
                )
                if context.strict_verification is None:
                    raise StrictReaderGateError()
                context.manifest = context.strict_verification.manifest
            elif run_format is RunFormatVersion.STRICT_V3:
                context.run_format_version = 3
                context.d6_reserved = D6RootReservationCoordinator(
                    root, self._allowed_roots
                ).verify_reserved_d6(run_id, historical_readonly=True)
                context.manifest = context.d6_reserved.context.manifest
            else:
                context.run_format_version = 1
                context.manifest = None
                evidence.append(
                    _finding(
                        "run_binding",
                        "unsupported",
                        "legacy_binding_not_reserved",
                    )
                )
            if context.manifest is not None:
                context.binding_status = "verified"
                evidence.append(
                    _finding(
                        "run_binding",
                        "verified",
                        "manifest_request_definition_input_binding_verified",
                        execution_id=run_id,
                    )
                )
        except StrictReaderGateError:
            context.binding_status = "mismatch"
            evidence.append(_finding("run_binding", "mismatch", "run_binding_mismatch"))
        except Exception:
            context.binding_status = "unavailable"
            evidence.append(_finding("run_binding", "unavailable", "run_binding_unavailable"))
        if context.binding_status != "verified" and _safe_file_present(
            run_directory / "execution_checkpoints.sqlite"
        ):
            evidence.append(
                _finding(
                    "execution_checkpoint_store",
                    "unsupported",
                    "checkpoint_binding_unverified",
                    execution_id=run_id,
                )
            )

        status, operations = self._read_dbos(
            context,
            expected_workflow_id,
            evidence,
        )
        if context.manifest is not None:
            self._read_variables(context, evidence)
            self._read_agents(context, evidence, agent_reparses)
            self._read_checkpoints(context, evidence, agent_reparses)
            if context.run_format_version == 3 and context.d6_reserved is not None:
                self._read_d6_children(context, evidence, children)
        elif context.run_format_version == 1:
            self._read_legacy_agent_ledger(context, evidence, agent_reparses)
            self._read_unbound_legacy_checkpoint_presence(context, evidence)
        elif context.run_format_version is None:
            evidence.append(_finding("run_format", "unsupported", "run_format_unrecognized"))
            self._read_unbound_legacy_checkpoint_presence(context, evidence)

        self._verify_checkpoint_evidence(context, evidence)
        continuation = _continuation_decision(status, context.binding_status)
        derived = _derived_decision(context)
        info = context.variable_info
        return _analysis_from_parts(
            run_id,
            expected_workflow_id,
            expected_request_digest,
            context.run_format_version,
            context.binding_status,
            None if status is None else status.status,
            operations,
            context.checkpoint_count,
            None if info is None else info.frame_count,
            None if info is None else info.state_count,
            None if info is None else info.mutation_count,
            tuple(evidence),
            tuple(agent_reparses),
            tuple(children),
            continuation,
            derived,
        )

    def _read_dbos(
        self,
        context: _RunReadContext,
        workflow_id: str,
        evidence: list[RecoveryEvidenceFinding],
    ) -> tuple[RecoveryDBOSWorkflowStatus | None, tuple[RecoveryDBOSOperation, ...]]:
        reader = RecoveryDBOSReader(context.run_directory)
        try:
            status = reader.read_workflow(workflow_id)
            if status is None:
                evidence.append(_finding("dbos_workflow", "missing", "dbos_workflow_missing"))
            else:
                evidence.append(
                    _finding(
                        "dbos_workflow",
                        "verified",
                        "dbos_workflow_identity_verified",
                        execution_id=workflow_id,
                    )
                )
            operations: list[RecoveryDBOSOperation] = []
            offset = 0
            page_size = 100
            while len(operations) < 100_000:
                page = reader.list_operations(
                    workflow_id,
                    limit=page_size,
                    offset=offset,
                )
                operations.extend(page)
                offset += len(page)
                if len(page) < page_size:
                    break
            if len(operations) >= 100_000:
                evidence.append(
                    _finding(
                        "dbos_operations",
                        "unsupported",
                        "dbos_operation_page_limit_reached",
                        execution_id=workflow_id,
                    )
                )
            else:
                function_ids = tuple(item.function_id for item in operations)
                if len(set(function_ids)) != len(function_ids):
                    evidence.append(
                        _finding(
                            "dbos_operations",
                            "mismatch",
                            "dbos_operation_identity_mismatch",
                            execution_id=workflow_id,
                        )
                    )
                    return status, ()
                evidence.append(
                    _finding(
                        "dbos_operations",
                        "verified",
                        "dbos_operation_pages_read",
                        execution_id=workflow_id,
                    )
                )
            return status, tuple(operations[:100_000])
        except RecoveryDBOSError as error:
            evidence.append(
                _finding(
                    "dbos_workflow",
                    "missing" if error.reason_code == "dbos_database_missing" else "unavailable",
                    error.reason_code,
                    execution_id=workflow_id,
                )
            )
            return None, ()
        except Exception:
            evidence.append(_finding("dbos_workflow", "unavailable", "dbos_read_unavailable"))
            return None, ()

    def _read_variables(
        self, context: _RunReadContext, evidence: list[RecoveryEvidenceFinding]
    ) -> None:
        manifest = context.manifest
        if manifest is None:
            evidence.append(_finding("variable_ledger", "unavailable", "manifest_unavailable"))
            return
        if context.run_format_version == 2 and isinstance(manifest, StrictWorkflowManifestV2):
            contract = (
                None
                if context.strict_verification is None
                or context.strict_verification._definition is None
                else context.strict_verification._definition.contract
            )
            binding = _run_binding_input(manifest)
        elif context.run_format_version == 3 and context.d6_reserved is not None:
            revision = context.d6_reserved.snapshot.revision(
                manifest.definition_id,
                manifest.definition_revision,
            )
            contract = revision.contract
            binding = _d6_root_variable_binding(manifest)
        else:
            evidence.append(
                _finding("variable_ledger", "unsupported", "legacy_variable_binding_unavailable")
            )
            return
        if contract is None:
            evidence.append(
                _finding("variable_ledger", "unsupported", "variable_contract_unavailable")
            )
            return
        try:
            store = StrictWorkflowVariableMutationStore(
                context.run_directory,
                binding,
                contract,
            )
            info = store.inspect_ledger()
            context.variable_info = info
            context.variable_stores_by_execution[manifest.run_id] = store
            context.variables_by_execution[manifest.run_id] = {
                item.execution_key: item for item in info.mutations
            }
            evidence.append(
                _finding(
                    "variable_ledger",
                    "verified",
                    "variable_frames_states_mutations_audited",
                    execution_id=manifest.run_id,
                )
            )
        except Exception:
            evidence.append(
                _finding(
                    "variable_ledger",
                    "unavailable",
                    "variable_ledger_unavailable",
                    execution_id=manifest.run_id,
                )
            )

    def _read_agents(
        self,
        context: _RunReadContext,
        evidence: list[RecoveryEvidenceFinding],
        reparses: list[AgentSavedTextReparse],
    ) -> None:
        manifest = context.manifest
        if context.run_format_version == 2:
            try:
                from .agent_runtime import open_agent_ledger_for_manifest

                ledger = open_agent_ledger_for_manifest(
                    context.run_directory,
                    manifest,
                )
                records = _read_agent_pages(ledger)
                self._record_agent_results(context, records, evidence, reparses)
            except Exception:
                if _safe_file_present(context.run_directory / "agent_invocations.sqlite"):
                    evidence.append(
                        _finding("agent_ledger", "unavailable", "agent_ledger_unavailable")
                    )
                return
            evidence.append(_finding("agent_ledger", "verified", "agent_binding_and_rows_verified"))
            return
        if context.run_format_version == 3 and context.d6_reserved is not None:
            self._read_d6_agent_ledger(
                context,
                context.run_directory,
                context.d6_reserved.context.manifest.run_id,
                context.d6_reserved.context.manifest.workflow_id,
                context.d6_reserved.context.manifest.request_digest,
                context.d6_reserved.context.manifest.definition_id,
                context.d6_reserved.context.manifest.definition_revision,
                context.d6_reserved.context.manifest.normalized_input_sha256,
                context.d6_reserved.snapshot,
                evidence,
                reparses,
            )

    def _read_legacy_agent_ledger(
        self,
        context: _RunReadContext,
        evidence: list[RecoveryEvidenceFinding],
        reparses: list[AgentSavedTextReparse],
    ) -> None:
        path = context.run_directory / "agent_invocations.sqlite"
        if not _safe_file_present(path):
            return
        try:
            inspection = AgentInvocationLedger.inspect_stored_binding(context.run_directory)
            binding_identity = inspection.binding_identity
            if binding_identity.get("run_id") != context.run_directory.name:
                evidence.append(_finding("agent_ledger", "mismatch", "agent_run_identity_mismatch"))
                return
            ledger = AgentInvocationLedger(
                context.run_directory,
                binding_identity,
                TargetContext.from_dict(inspection.target_context),
            )
            records = _read_agent_pages(ledger)
            self._record_agent_results(context, records, evidence, reparses)
            evidence.append(
                _finding("agent_ledger", "unsupported", "legacy_agent_binding_unreserved")
            )
        except Exception:
            evidence.append(_finding("agent_ledger", "unavailable", "agent_ledger_unavailable"))

    def _read_d6_agent_ledger(
        self,
        context: _RunReadContext,
        directory: Path,
        execution_id: str,
        workflow_id: str,
        request_digest: str,
        definition_id: str,
        definition_revision: int,
        normalized_input_sha256: str,
        snapshot: Any,
        evidence: list[RecoveryEvidenceFinding],
        reparses: list[AgentSavedTextReparse],
    ) -> None:
        path = directory / "agent_invocations.sqlite"
        if not _safe_file_present(path):
            return
        try:
            revision = snapshot.revision(definition_id, definition_revision)
            from .agent_runtime import canonical_agent_target_context
            from .d6_agent_runtime import (
                _agent_ledger_identity,
                verify_d6_agent_authority_v1,
            )

            identity = _agent_ledger_identity(
                execution_id,
                workflow_id,
                request_digest,
                revision,
                normalized_input_sha256,
            )
            inspection = AgentInvocationLedger.inspect_stored_binding(directory)
            if canonical_json(inspection.binding_identity) != canonical_json(identity):
                raise ValueError
            reserved = context.d6_reserved
            if reserved is None:
                raise ValueError
            authority_path = reserved.run_directory / "agent-authority.json"
            if not _safe_file_present(authority_path):
                raise ValueError
            authority_json = authority_path.read_text(encoding="utf-8", errors="strict")
            authority = verify_d6_agent_authority_v1(
                snapshot,
                authority_json,
                historical_readonly=True,
            )
            if authority is None:
                raise ValueError
            expected_context = canonical_agent_target_context(
                authority.port,
                authority.workspace_root,
            )
            if canonical_json(inspection.target_context) != canonical_json(
                expected_context.to_dict()
            ):
                raise ValueError
            ledger = AgentInvocationLedger(
                directory,
                identity,
                expected_context,
            )
            records = _read_agent_pages(ledger)
            self._record_agent_results(context, records, evidence, reparses)
            evidence.append(
                _finding(
                    "agent_ledger",
                    "verified",
                    "d6_agent_binding_and_rows_verified",
                    execution_id=execution_id,
                )
            )
        except Exception:
            evidence.append(
                _finding(
                    "agent_ledger",
                    "mismatch",
                    "d6_agent_binding_or_rows_mismatch",
                    execution_id=execution_id,
                )
            )

    def _record_agent_results(
        self,
        context: _RunReadContext,
        records: tuple[AgentInvocationRecord, ...],
        evidence: list[RecoveryEvidenceFinding],
        reparses: list[AgentSavedTextReparse],
    ) -> None:
        for record in records:
            context.agents_by_invocation[record.invocation_id] = record
            result = reparse_saved_agent_text(record)
            reparses.append(result)
            evidence.append(
                _finding(
                    "agent_saved_text",
                    _agent_reparse_evidence_status(result.status),
                    result.reason_code,
                    invocation_id=record.invocation_id,
                    node_pointer=record.node_pointer,
                    digest_sha256=record.result_sha256,
                )
            )

    def _read_checkpoints(
        self,
        context: _RunReadContext,
        evidence: list[RecoveryEvidenceFinding],
        reparses: list[AgentSavedTextReparse],
    ) -> None:
        manifest = context.manifest
        if manifest is None:
            evidence.append(
                _finding("execution_checkpoint_store", "unavailable", "manifest_unavailable")
            )
            return
        bindings: list[tuple[Path, ExecutionCheckpointRunBinding, str]] = []
        if context.run_format_version == 2 and isinstance(manifest, StrictWorkflowManifestV2):
            bindings.append(
                (
                    context.run_directory,
                    _checkpoint_binding(manifest),
                    manifest.run_id,
                )
            )
        elif context.run_format_version == 3 and context.d6_reserved is not None:
            bindings.append(
                (
                    context.run_directory,
                    _d6_checkpoint_binding(manifest),
                    manifest.run_id,
                )
            )
            ledger = ChildInvocationLedgerV2(context.run_directory, context.d6_reserved.context)
            try:
                tree = ledger.read_tree_snapshot()
            except Exception:
                evidence.append(
                    _finding("d6_child_ledger", "unavailable", "d6_child_ledger_unavailable")
                )
                tree = None
            if tree is not None:
                for child_record in tree.records:
                    child_binding = child_record.binding
                    child_directory = _child_directory(
                        context.run_directory, child_binding.child_execution_id
                    )
                    bindings.append(
                        (
                            child_directory,
                            _d6_checkpoint_binding(manifest, child_binding),
                            child_binding.child_execution_id,
                        )
                    )
                    from .d6_agent_runtime import d6_child_agent_request_digest_v1

                    child_agent_request_digest = d6_child_agent_request_digest_v1(
                        context.d6_reserved.context.manifest,
                        child_binding,
                    )
                    self._read_d6_agent_ledger(
                        context,
                        child_directory,
                        child_binding.child_execution_id,
                        child_binding.child_workflow_id,
                        child_agent_request_digest,
                        child_binding.child_definition_id,
                        child_binding.child_definition_revision,
                        child_binding.normalized_input_sha256,
                        context.d6_reserved.snapshot,
                        evidence,
                        reparses,
                    )
                    try:
                        variable = _d6_child_variable_store(
                            child_directory,
                            child_binding,
                            child_record.created_at,
                            context.d6_reserved.snapshot.revision(
                                child_binding.child_definition_id,
                                child_binding.child_definition_revision,
                            ).contract,
                        )
                        info = variable.inspect_ledger()
                        context.variable_stores_by_execution[child_binding.child_execution_id] = (
                            variable
                        )
                        context.variables_by_execution[child_binding.child_execution_id] = {
                            item.execution_key: item for item in info.mutations
                        }
                        evidence.append(
                            _finding(
                                "variable_ledger",
                                "verified",
                                "d6_child_variable_history_audited",
                                execution_id=child_binding.child_execution_id,
                            )
                        )
                    except Exception:
                        evidence.append(
                            _finding(
                                "variable_ledger",
                                "unavailable",
                                "d6_child_variable_history_unavailable",
                                execution_id=child_binding.child_execution_id,
                            )
                        )
        else:
            return
        all_records: list[ExecutionCheckpointRecord] = []
        verified_store_count = 0
        for directory, store_binding, execution_id in bindings:
            database = directory / "execution_checkpoints.sqlite"
            if not _safe_file_present(database):
                context.checkpoint_store_statuses.append("missing")
                evidence.append(
                    _finding(
                        "execution_checkpoint_store",
                        "missing",
                        "checkpoint_store_absent",
                        execution_id=execution_id,
                    )
                )
                continue
            try:
                store = ExecutionCheckpointStore.open_read_only(directory, store_binding)
                inspection = store.inspect()
                records = _read_checkpoint_pages(store, inspection)
                verified_store_count += 1
                context.checkpoint_store_statuses.append("verified")
                all_records.extend(records)
                evidence.append(
                    _finding(
                        "execution_checkpoint_store",
                        "verified",
                        "checkpoint_binding_schema_and_payloads_verified",
                        execution_id=execution_id,
                    )
                )
                for checkpoint_record in records:
                    evidence.append(
                        _finding(
                            "execution_checkpoint",
                            "verified",
                            "checkpoint_record_verified",
                            execution_id=checkpoint_record.invocation.execution_id,
                            invocation_id=checkpoint_record.invocation.invocation_id,
                            node_pointer=checkpoint_record.invocation.node_pointer,
                            digest_sha256=checkpoint_record.checkpoint_sha256,
                        )
                    )
            except ExecutionCheckpointBindingMismatch:
                context.checkpoint_store_statuses.append("mismatch")
                evidence.append(
                    _finding(
                        "execution_checkpoint_store",
                        "mismatch",
                        "checkpoint_store_binding_mismatch",
                        execution_id=execution_id,
                    )
                )
            except Exception:
                context.checkpoint_store_statuses.append("unavailable")
                evidence.append(
                    _finding(
                        "execution_checkpoint_store",
                        "unavailable",
                        "checkpoint_store_unavailable",
                        execution_id=execution_id,
                    )
                )
        context.checkpoint_records = all_records
        context.checkpoint_count = len(all_records) if verified_store_count else None
        _record_checkpoint_boundaries(all_records, evidence)

    def _read_d6_children(
        self,
        context: _RunReadContext,
        evidence: list[RecoveryEvidenceFinding],
        children: list[RecoveryChildEvidence],
    ) -> None:
        reserved = context.d6_reserved
        if reserved is None:
            return
        ledger = ChildInvocationLedgerV2(context.run_directory, reserved.context)
        try:
            tree = ledger.read_tree_snapshot()
            projection = project_d6_tree_status(
                reserved.snapshot,
                ledger,
                context.run_directory / "dbos.sqlite",
                D6RootWorkerObservationV1(ownership_verified=False, alive=None),
                historical_readonly=True,
                include_execution_evidence=False,
            )
            context.d6_projection_status = projection.status
            context.d6_children_by_invocation = {
                item.binding.invocation_sha256: item for item in tree.records
            }
            context.d6_receipts_by_invocation = {
                item.invocation_sha256: item for item in tree.receipts
            }
            try:
                context.d6_native_result_digests_by_workflow = (
                    read_verified_d6_child_native_result_digests(
                        reserved.snapshot,
                        ledger,
                        context.run_directory / "dbos.sqlite",
                    )
                )
            except D6TreeProjectionError:
                context.d6_native_result_digests_by_workflow = {}
            evidence.append(
                _finding(
                    "d6_tree_projection",
                    "verified" if projection.status != "needs_reconciliation" else "unavailable",
                    "d6_tree_projection_read"
                    if projection.reason_code is None
                    else projection.reason_code,
                    execution_id=reserved.context.manifest.run_id,
                )
            )
            for record in tree.records:
                binding = record.binding
                receipt = context.d6_receipts_by_invocation.get(binding.invocation_sha256)
                receipt_status: EvidenceStatus = "missing" if receipt is None else "verified"
                child_ped = _finding_for_execution(
                    evidence,
                    "execution_checkpoint_store",
                    binding.child_execution_id,
                )
                children.append(
                    RecoveryChildEvidence(
                        binding.child_execution_id,
                        binding.child_workflow_id,
                        binding.invocation_sha256,
                        receipt_status,
                        "missing" if child_ped is None else child_ped.status,
                    )
                )
                evidence.append(
                    _finding(
                        "d6_child_receipt",
                        receipt_status,
                        "d6_child_receipt_missing"
                        if receipt is None
                        else "d6_child_receipt_ledger_verified",
                        execution_id=binding.child_execution_id,
                        invocation_id=binding.invocation_sha256,
                        node_pointer=binding.node_pointer,
                        digest_sha256=None if receipt is None else receipt.result_sha256,
                    )
                )
        except Exception:
            evidence.append(
                _finding("d6_tree_projection", "unavailable", "d6_tree_projection_unavailable")
            )

    def _read_unbound_legacy_checkpoint_presence(
        self, context: _RunReadContext, evidence: list[RecoveryEvidenceFinding]
    ) -> None:
        if _safe_file_present(context.run_directory / "execution_checkpoints.sqlite"):
            evidence.append(
                _finding(
                    "execution_checkpoint_store",
                    "unsupported",
                    "legacy_checkpoint_binding_unavailable",
                    execution_id=context.run_directory.name,
                )
            )
        else:
            evidence.append(
                _finding(
                    "execution_checkpoint_store",
                    "missing",
                    "checkpoint_store_absent",
                    execution_id=context.run_directory.name,
                )
            )

    def _verify_checkpoint_evidence(
        self, context: _RunReadContext, evidence: list[RecoveryEvidenceFinding]
    ) -> None:
        for checkpoint in context.checkpoint_records:
            for reference in checkpoint.evidence_refs:
                result = _verify_evidence_reference(context, checkpoint, reference)
                evidence.append(result)


def _read_checkpoint_pages(
    store: ExecutionCheckpointStore,
    inspection: ExecutionCheckpointStoreInspection,
) -> tuple[ExecutionCheckpointRecord, ...]:
    expected_count = inspection.checkpoint_count
    if type(expected_count) is not int or not 0 <= expected_count <= 100_000:
        raise ValueError
    records: list[ExecutionCheckpointRecord] = []
    limit = 100
    for offset in range(0, expected_count, limit):
        records.extend(store.list_checkpoints(limit=limit, offset=offset))
    if len(records) != expected_count:
        raise ValueError
    return tuple(records)


def _record_checkpoint_boundaries(
    records: list[ExecutionCheckpointRecord],
    evidence: list[RecoveryEvidenceFinding],
) -> None:
    groups: dict[tuple[object, ...], dict[str, ExecutionCheckpointRecord]] = {}
    for record in records:
        identity = record.invocation
        key = (
            identity.execution_id,
            identity.definition_id,
            identity.definition_revision,
            identity.node_pointer,
            identity.iteration_vector,
            identity.invocation_id,
            identity.ordinal,
            identity.scope,
        )
        groups.setdefault(key, {})[record.kind] = record
    for values in groups.values():
        boundary_record = values.get("POST") or values.get("PRE")
        if boundary_record is None:
            continue
        identity = boundary_record.invocation
        has_pre = "PRE" in values
        has_post = "POST" in values
        if has_pre and has_post:
            status: EvidenceStatus = "verified"
            reason = "checkpoint_pre_post_pair_verified"
        elif has_pre:
            status = "missing"
            reason = "checkpoint_post_missing"
        else:
            status = "mismatch"
            reason = "checkpoint_pre_missing"
        evidence.append(
            _finding(
                "checkpoint_boundary",
                status,
                reason,
                execution_id=identity.execution_id,
                invocation_id=identity.invocation_id,
                node_pointer=identity.node_pointer,
            )
        )
        if not boundary_record.control.present or boundary_record.control.version is None:
            control_status: EvidenceStatus = "missing"
            control_reason = "control_snapshot_missing"
        else:
            control_status = "unsupported"
            control_reason = "control_restore_contract_unresolved"
        evidence.append(
            _finding(
                "control_snapshot",
                control_status,
                control_reason,
                execution_id=identity.execution_id,
                invocation_id=identity.invocation_id,
                node_pointer=identity.node_pointer,
            )
        )


def _read_agent_pages(ledger: AgentInvocationLedger) -> tuple[AgentInvocationRecord, ...]:
    records: list[AgentInvocationRecord] = []
    after: tuple[int, str] | None = None
    for _ in range(1000):
        page = ledger.list_invocations(limit=100, after=after)
        if not page:
            return tuple(records)
        records.extend(page)
        last = page[-1]
        after = (last.created_ms, last.invocation_id)
        if len(page) < 100:
            return tuple(records)
    raise ValueError


def _checkpoint_binding(manifest: StrictWorkflowManifestV2) -> ExecutionCheckpointRunBinding:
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


def _d6_checkpoint_binding(
    manifest: Any, child_binding: Any | None = None
) -> ExecutionCheckpointRunBinding:
    if child_binding is None:
        return _checkpoint_binding(manifest)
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


def _d6_root_variable_binding(manifest: Any) -> StrictWorkflowRunBindingInput:
    return StrictWorkflowRunBindingInput(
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


def _d6_child_variable_store(
    child_directory: Path,
    binding: Any,
    created_at: str,
    contract: Any,
) -> StrictWorkflowVariableMutationStore:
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
        store_schema_version=1,
    )
    return StrictWorkflowVariableMutationStore(child_directory, expected, contract)


def _child_directory(root: Path, child_execution_id: str) -> Path:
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


def _verify_evidence_reference(
    context: _RunReadContext,
    checkpoint: ExecutionCheckpointRecord,
    reference: Any,
) -> RecoveryEvidenceFinding:
    evidence_type = reference.evidence_type
    identity = reference.identity
    if type(evidence_type) is not str or type(identity) is not dict:
        return _finding("checkpoint_evidence", "mismatch", "checkpoint_evidence_identity_invalid")
    invocation_id = checkpoint.invocation.invocation_id
    execution_id = checkpoint.invocation.execution_id
    node_pointer = checkpoint.invocation.node_pointer
    digest = reference.digest_sha256
    if evidence_type in {"agent-request", "agent-dispatch-receipt", "agent-result"}:
        record = _match_agent_record(context, identity)
        if record is None:
            status: EvidenceStatus = (
                "missing"
                if type(identity.get("invocation_id")) is str
                and identity.get("invocation_id") not in context.agents_by_invocation
                else "mismatch"
            )
            return _finding(
                evidence_type,
                status,
                "agent_evidence_record_missing"
                if status == "missing"
                else "agent_evidence_identity_mismatch",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        if evidence_type == "agent-request":
            actual_digest: str | None = record.request_sha256
            identity_matches = (
                record.node_pointer == node_pointer
                and tuple(record.iteration_vector) == checkpoint.invocation.iteration_vector
            )
        elif evidence_type == "agent-dispatch-receipt":
            actual_digest = record.dispatch_receipt_sha256
            identity_matches = (
                record.node_pointer == node_pointer
                and tuple(record.iteration_vector) == checkpoint.invocation.iteration_vector
                and identity.get("dispatch_state") == record.dispatch_state
            )
        else:
            actual_digest = record.result_sha256
            identity_matches = (
                record.node_pointer == node_pointer
                and tuple(record.iteration_vector) == checkpoint.invocation.iteration_vector
                and identity.get("dispatch_state") == record.dispatch_state
            )
        matches = identity_matches and actual_digest == digest and actual_digest is not None
        return _finding(
            evidence_type,
            "verified" if matches else "mismatch",
            "agent_evidence_digest_and_identity_match"
            if matches
            else "agent_evidence_digest_mismatch",
            execution_id=execution_id,
            invocation_id=record.invocation_id,
            node_pointer=record.node_pointer,
            digest_sha256=digest,
        )
    if evidence_type == "variable-mutation":
        execution_key = identity.get("execution_key")
        mutations = context.variables_by_execution.get(execution_id)
        mutation = (
            None
            if mutations is None or type(execution_key) is not str
            else mutations.get(execution_key)
        )
        if mutation is None:
            return _finding(
                evidence_type,
                "missing",
                "variable_mutation_missing",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        if (
            identity.get("node_pointer") != node_pointer
            or type(identity.get("iteration_vector")) is not list
            or identity.get("iteration_vector") != list(checkpoint.invocation.iteration_vector)
            or identity.get("declaration_id") != mutation.declaration_id
            or identity.get("operation") != mutation.operation
        ):
            return _finding(
                evidence_type,
                "mismatch",
                "variable_mutation_identity_mismatch",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        iteration_vector = identity.get("iteration_vector")
        arguments_digest = identity.get("evaluated_arguments_sha256")
        variable_store = context.variable_stores_by_execution.get(execution_id)
        if (
            type(iteration_vector) is not list
            or not all(type(item) is int and item >= 0 for item in iteration_vector)
            or not _is_sha256(arguments_digest)
            or variable_store is None
        ):
            return _finding(
                evidence_type,
                "unsupported",
                "variable_mutation_context_unverifiable",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        try:
            expected_execution_key = variable_store.execution_key_for(
                MutationContext(
                    node_path=node_pointer,
                    iteration_vector=tuple(iteration_vector),
                    frame_id=mutation.frame_id,
                    mutation_ordinal=mutation.mutation_ordinal,
                )
            )
        except Exception:
            expected_execution_key = None
        if expected_execution_key != execution_key:
            return _finding(
                evidence_type,
                "mismatch",
                "variable_mutation_context_identity_mismatch",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        historical = (
            {"present": True, "value": mutation.after_value}
            if mutation.after_present
            else {"present": False}
        )
        matches = sha256_json(historical) == digest
        return _finding(
            evidence_type,
            "verified" if matches else "mismatch",
            "variable_mutation_digest_match" if matches else "variable_mutation_digest_mismatch",
            execution_id=execution_id,
            invocation_id=invocation_id,
            node_pointer=node_pointer,
            digest_sha256=digest,
        )
    if evidence_type == "d6-child-ledger-receipt":
        child_invocation = identity.get("invocation_sha256")
        receipt = (
            None
            if type(child_invocation) is not str
            else context.d6_receipts_by_invocation.get(child_invocation)
        )
        child = (
            None
            if type(child_invocation) is not str
            else context.d6_children_by_invocation.get(child_invocation)
        )
        if receipt is None or child is None:
            return _finding(
                evidence_type,
                "missing",
                "d6_child_receipt_missing",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        binding = child.binding
        matches = (
            identity.get("table") == "child_receipts"
            and identity.get("key") == {"invocation_sha256": child_invocation}
            and identity.get("binding_sha256") == binding.binding_sha256
            and identity.get("child_execution_id") == binding.child_execution_id
            and identity.get("child_workflow_id") == binding.child_workflow_id
            and identity.get("result_sha256") == receipt.result_sha256
            and binding.parent_execution_id == execution_id
            and binding.node_pointer == node_pointer
            and binding.iteration_vector == checkpoint.invocation.iteration_vector
            and digest == receipt.result_sha256
            and receipt.binding_sha256 == binding.binding_sha256
        )
        return _finding(
            evidence_type,
            "verified" if matches else "mismatch",
            "d6_child_receipt_identity_and_digest_match"
            if matches
            else "d6_child_receipt_identity_or_digest_mismatch",
            execution_id=execution_id,
            invocation_id=invocation_id,
            node_pointer=node_pointer,
            digest_sha256=digest,
        )
    if evidence_type == "d6-child-dbos-workflow":
        child_invocation = identity.get("invocation_sha256")
        child = (
            None
            if type(child_invocation) is not str
            else context.d6_children_by_invocation.get(child_invocation)
        )
        if child is None:
            return _finding(
                evidence_type,
                "missing",
                "d6_child_dbos_binding_missing",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        binding = child.binding
        identity_matches = (
            identity.get("invocation_sha256") == binding.invocation_sha256
            and identity.get("binding_sha256") == binding.binding_sha256
            and identity.get("workflow_id") == binding.child_workflow_id
            and identity.get("parent_workflow_id") == binding.parent_workflow_id
            and identity.get("status") == "SUCCESS"
            and binding.parent_execution_id == execution_id
            and binding.node_pointer == node_pointer
            and binding.iteration_vector == checkpoint.invocation.iteration_vector
        )
        if not identity_matches:
            return _finding(
                evidence_type,
                "mismatch",
                "d6_child_workflow_identity_mismatch",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        native_result_digest = context.d6_native_result_digests_by_workflow.get(
            binding.child_workflow_id
        )
        if native_result_digest is None:
            return _finding(
                evidence_type,
                "unavailable",
                "d6_child_native_result_unavailable",
                execution_id=execution_id,
                invocation_id=invocation_id,
                node_pointer=node_pointer,
                digest_sha256=digest,
            )
        matches = (
            identity.get("result_sha256") == native_result_digest and digest == native_result_digest
        )
        return _finding(
            evidence_type,
            "verified" if matches else "mismatch",
            "d6_child_workflow_native_result_digest_match"
            if matches
            else "d6_child_workflow_native_result_digest_mismatch",
            execution_id=execution_id,
            invocation_id=invocation_id,
            node_pointer=node_pointer,
            digest_sha256=digest,
        )
    if evidence_type == "dbos-step":
        return _finding(
            evidence_type,
            "unsupported",
            "dbos_step_payload_digest_domain_not_verified",
            execution_id=execution_id,
            invocation_id=invocation_id,
            node_pointer=node_pointer,
            digest_sha256=digest,
        )
    return _finding(
        evidence_type,
        "unsupported",
        "checkpoint_evidence_type_unsupported",
        execution_id=execution_id,
        invocation_id=invocation_id,
        node_pointer=node_pointer,
        digest_sha256=digest,
    )


def _match_agent_record(
    context: _RunReadContext, identity: dict[str, Any]
) -> AgentInvocationRecord | None:
    invocation_id = identity.get("invocation_id")
    if type(invocation_id) is not str:
        return None
    record = context.agents_by_invocation.get(invocation_id)
    if record is None:
        return None
    vector = identity.get("iteration_vector")
    if (
        identity.get("node_pointer") != record.node_pointer
        or type(vector) is not list
        or vector != record.iteration_vector
    ):
        return None
    return record


def _continuation_decision(
    status: RecoveryDBOSWorkflowStatus | None,
    binding_status: EvidenceStatus,
) -> RecoveryDecision:
    if status is None:
        return RecoveryDecision("UNKNOWN", "dbos_terminal_state_unavailable", ())
    terminal = {"SUCCESS", "ERROR", "CANCELLED", "FAILED", "COMPLETED", "TIMED_OUT", "INTERRUPTED"}
    if status.status in terminal:
        return RecoveryDecision(
            "NOT_ELIGIBLE",
            "existing_run_terminal",
            (f"dbos_status_{status.status.lower()}",),
        )
    if binding_status != "verified":
        return RecoveryDecision(
            "UNKNOWN", "run_binding_unverified", (f"dbos_status_{status.status.lower()}",)
        )
    return RecoveryDecision(
        "UNKNOWN",
        "nonterminal_continuation_control_unverified",
        (f"dbos_status_{status.status.lower()}",),
    )


def _derived_decision(context: _RunReadContext) -> RecoveryDecision:
    if "mismatch" in context.checkpoint_store_statuses:
        return RecoveryDecision("NOT_ELIGIBLE", "checkpoint_store_binding_mismatch", ())
    if context.binding_status != "verified":
        return RecoveryDecision("UNKNOWN", "run_binding_unverified", ())
    if context.checkpoint_count is None:
        if context.checkpoint_store_statuses and all(
            item == "missing" for item in context.checkpoint_store_statuses
        ):
            return RecoveryDecision("UNKNOWN", "checkpoint_store_absent", ())
        return RecoveryDecision("UNKNOWN", "checkpoint_store_unavailable", ())
    if context.checkpoint_count == 0:
        return RecoveryDecision("UNKNOWN", "checkpoint_store_has_no_records", ())
    if any(
        record.control.present is False or record.control.version is None
        for record in context.checkpoint_records
    ):
        return RecoveryDecision(
            "UNKNOWN",
            "control_snapshot_unavailable",
            (f"verified_checkpoint_count_{context.checkpoint_count}",),
        )
    return RecoveryDecision(
        "UNKNOWN",
        "control_restore_contract_unresolved",
        (f"verified_checkpoint_count_{context.checkpoint_count}",),
    )


def _finding_for_execution(
    evidence: list[RecoveryEvidenceFinding],
    evidence_type: str,
    execution_id: str,
) -> RecoveryEvidenceFinding | None:
    for item in evidence:
        if item.evidence_type == evidence_type and item.execution_id == execution_id:
            return item
    return None


def _agent_reparse_evidence_status(value: str) -> EvidenceStatus:
    if value == "verified":
        return "verified"
    if value == "missing":
        return "missing"
    if value == "mismatch":
        return "mismatch"
    if value == "unsupported":
        return "unsupported"
    return "unavailable"


def _safe_file_present(path: Path) -> bool:
    try:
        if _is_symlink_or_junction(path):
            return False
        return path.is_file() and path.resolve(strict=True).parent == path.parent.resolve(
            strict=True
        )
    except OSError:
        return False


def _is_nonempty_text(value: object) -> bool:
    return type(value) is str and bool(value)


def _manifest_format_hint(manifest_bytes: bytes) -> int | None:
    try:
        value = json.loads(manifest_bytes)
        if type(value) is not dict:
            return None
        if "run_format_version" not in value:
            return 1
        version = value["run_format_version"]
        return version if type(version) is int and version in {2, 3} else None
    except Exception:
        return None


def _read_recovery_manifest_bytes(root: Path, run_directory: Path, run_id: str) -> bytes:
    try:
        return _read_manifest_bytes(root, run_id)
    except Exception:
        try:
            return _read_regular_file(run_directory / "manifest.json", _MAX_MANIFEST_BYTES)
        except Exception:
            raise StrictReaderGateError() from None


def _is_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _finding(
    evidence_type: str,
    status: EvidenceStatus,
    reason_code: str,
    *,
    execution_id: str | None = None,
    invocation_id: str | None = None,
    node_pointer: str | None = None,
    digest_sha256: str | None = None,
) -> RecoveryEvidenceFinding:
    return RecoveryEvidenceFinding(
        evidence_type,
        status,
        reason_code,
        execution_id,
        invocation_id,
        node_pointer,
        digest_sha256,
    )


def _invalid_analysis(run_id: str, workflow_id: str, request_digest: str) -> RecoveryAnalysis:
    return _analysis_from_parts(
        run_id,
        workflow_id,
        request_digest,
        None,
        "mismatch",
        None,
        (),
        None,
        None,
        None,
        None,
        (_finding("run_binding", "mismatch", "requested_identity_invalid"),),
        (),
        (),
        RecoveryDecision("UNKNOWN", "requested_identity_invalid", ()),
        RecoveryDecision("UNKNOWN", "requested_identity_invalid", ()),
    )


def _analysis_from_parts(
    run_id: str,
    workflow_id: str,
    request_digest: str,
    format_version: int | None,
    binding_status: EvidenceStatus,
    dbos_status: str | None,
    operations: tuple[RecoveryDBOSOperation, ...],
    checkpoint_count: int | None,
    frame_count: int | None,
    state_count: int | None,
    mutation_count: int | None,
    evidence: tuple[RecoveryEvidenceFinding, ...],
    reparses: tuple[AgentSavedTextReparse, ...],
    children: tuple[RecoveryChildEvidence, ...],
    continuation: RecoveryDecision,
    derived: RecoveryDecision,
) -> RecoveryAnalysis:
    return RecoveryAnalysis(
        run_id,
        workflow_id,
        request_digest,
        format_version,
        binding_status,
        dbos_status,
        operations,
        checkpoint_count,
        frame_count,
        state_count,
        mutation_count,
        evidence,
        reparses,
        children,
        continuation,
        derived,
    )


__all__ = [
    "RecoveryAnalysis",
    "RecoveryAnalyzer",
    "RecoveryChildEvidence",
    "RecoveryDecision",
    "RecoveryEvidenceFinding",
]
