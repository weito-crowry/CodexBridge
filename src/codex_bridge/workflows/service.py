from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from ..paths import AllowedPathPolicy, PathPolicyError
from .agent_contracts import AgentResult, DispatchReceipt
from .agent_ledger import (
    AgentInvocationLedger,
    AgentLedgerIntegrityError,
    _sqlite_timestamp,
    _validate_invocation_id,
)
from .agent_runtime import (
    build_codex_agent_runtime,
    inspect_agent_ledger_binding,
    open_agent_ledger_for_manifest,
    validate_pinned_agent_definition,
)
from .contracts import (
    CompiledContract,
    ContractInputInvalid,
    ContractOutputInvalid,
    ContractResourceLimit,
    canonical_json,
    compile_contract,
    normalize_input,
    sha256_json,
    validate_output,
)
from .debug_control_service import (
    DebugControlError,
    DebugRunContext,
    DebugStartOptions,
    WorkflowDebugControlService,
)
from .definitions import DefinitionRepositoryUnavailable, WorkflowDefinitionRepository
from .diagnostic_log import append_lifecycle_event, read_lifecycle_events
from .execution_layout_pins import WorkflowExecutionLayoutPinStore
from .git_worktree import WorktreeClaimStore, WorktreeFailure
from .manager import (
    WorkflowManagerError,
    WorkflowWorkerStatus,
    _WorkerLifecycleEvent,
    missing_workflow_dependencies,
)
from .startup_diagnostics import (
    WorkflowStartupDiagnostic,
    WorkflowStartupFailureReason,
    WorkflowStartupStage,
    current_startup_diagnostic,
    startup_diagnostic_scope,
)
from .strict_binding import StrictWorkflowInputNormalization
from .strict_definitions import StrictDefinitionRevision
from .strict_manifest import (
    StrictWorkflowSnapshotError,
    StrictWorkflowSnapshotVerifier,
    StrictWorkflowSnapshotWriter,
    _is_symlink_or_junction,
    strict_request_digest_v2,
)
from .strict_output import DerivedOutputBindingMismatch, validate_strict_workflow_output
from .strict_reader_gate import (
    RunFormatVersion,
    StrictReaderGateError,
    _reserve_prepared_strict_run,
    classify_readonly,
    verify_strict_reserved_readonly,
)
from .strict_request_terminal import transition_request_state_cas
from .strict_requests import (
    StrictWorkflowRequestAdmissionRejected,
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestError,
    StrictWorkflowRequestInput,
    StrictWorkflowRequestReservation,
    StrictWorkflowRequestStore,
)
from .strict_variable_runtime import checkpoint_identity_from_manifest
from .strict_variables import StrictWorkflowRunBindingInput, StrictWorkflowVariableStore
from .summary_status_projection import WorkflowSummaryStatusProjection, _WorkflowSummaryCandidate
from .task_tree import (
    StrictTaskTreeKind,
    TaskTreeClassificationError,
    classify_task_tree,
    definition_has_call_target,
    definition_has_d6_runtime_call,
)
from .terminal_message import (
    MAX_TERMINAL_MESSAGE_BYTES,
    TERMINAL_MESSAGE_SIDECAR_FILENAME,
    validate_terminal_message_sidecar,
)
from .workflow_child_origins import (
    WorkflowChildOrigin,
    WorkflowChildOriginCandidate,
)
from .workflow_child_origins import (
    lookup_workflow_child_origins as _lookup_workflow_child_origins,
)
from .workflow_child_origins import (
    record_workflow_child_origins as _record_workflow_child_origins,
)
from .worktree_admission import (
    WorktreeAdmissionError,
    WorktreeAdmissionV1,
    prepare_worktree_admission,
    reserve_admission_claim,
    verify_admission_claim,
)

_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,99}\Z", re.ASCII)
_RUN_ID = re.compile(r"run-[0-9a-f]{32}\Z", re.ASCII)
_CODEX_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,99}\Z", re.ASCII)
_WORKFLOW_STATES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "succeeded",
        "failed",
        "failed_to_start",
        "needs_reconciliation",
        "unknown",
    }
)
_ACTIVE_STATES = frozenset({"queued", "starting", "running", "needs_reconciliation", "unknown"})
_TERMINAL_STATES = frozenset({"succeeded", "failed", "failed_to_start"})
_MAX_ACTIVE_WORKFLOWS = 5
_MAX_WORKFLOW_YAML_BYTES = 64 * 1024
_MAX_RESULT_BYTES = 64 * 1024
_MAX_RUN_FILE_BYTES = 2 * 1024 * 1024
_MAX_TERMINAL_MESSAGE_SIDECAR_BYTES = 2 * MAX_TERMINAL_MESSAGE_BYTES + 4 * 1024
_MAX_RUNNING_WORKFLOW_CANDIDATES = 100
_WORKFLOW_MONITORING_CACHE_TTL_SECONDS = 0.25
_WORKFLOW_SUMMARY_UNVERIFIED_RETRY_SECONDS = 10.0
_MAX_WORKFLOW_MONITORING_CACHE_ENTRIES = 50
_WORKER_START_TIMEOUT_SECONDS = 10.0
_SQLITE_INITIALIZATION_TIMEOUT_SECONDS = 5.0
_SQLITE_INITIALIZATION_RETRY_INTERVAL_SECONDS = 0.025
_SQLITE_INITIALIZATION_BUSY_TIMEOUT_MS = 100
_SQLITE_REQUEST_BUSY_TIMEOUT_MS = 5000
_SAVED_RUN_INPUT_MISSING = object()
_STRICT_TERMINAL_REASON_CODES = frozenset(
    {
        "strict_execution_uncertain",
        "strict_execution_invalid",
        "strict_execution_mode_invalid",
        "strict_execution_target_unavailable",
        "strict_operation_invalid",
        "strict_operation_failed",
        "resource_limit_exceeded",
        "output_contract_violation",
    }
)
_REQUEST_ROW_GENERATION = tuple[str, str, str, str, str, str, str]


class WorkflowWorkerStarter(Protocol):
    state_root: Path

    @property
    def allowed_roots(self) -> tuple[str, ...]: ...

    def create_run_directory(self) -> Path: ...

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: Literal["start", "recover"],
        workspace_root: Path | None = None,
        max_live_codex_jobs: int = 1,
        strict_runtime: bool = False,
        strict_child_workflows: bool = False,
        codex_bridge_port: int | None = None,
    ) -> object: ...


class WorkflowRequestError(ValueError):
    """A request does not match the fixed live codex-job contract."""


class WorkflowInputInvalid(WorkflowRequestError):
    """Strict saved-run input failed contract validation."""

    error_code = "workflow_input_invalid"

    def __init__(self) -> None:
        super().__init__(self.error_code)


class WorkflowResourceLimit(WorkflowRequestError):
    """Strict saved-run input exceeded a contract resource bound."""

    error_code = "workflow_resource_limit"

    def __init__(self) -> None:
        super().__init__(self.error_code)


class WorkflowRequestConflict(RuntimeError):
    """A request ID was reused for different content."""


class WorkflowConcurrencyConflict(RuntimeError):
    """Workflow capacity is full or its workspace overlaps an active workflow."""

    _REASON_CODES = frozenset({"workflow_count_limit", "workspace_conflict", "state_inconsistent"})

    def __init__(self, message: str, *, reason_code: str = "state_inconsistent") -> None:
        if reason_code not in self._REASON_CODES:
            reason_code = "state_inconsistent"
        self.reason_code = reason_code
        super().__init__(message)


class WorkflowNotFoundError(LookupError):
    """A workflow ID is absent from the durable request ledger."""


class WorkflowServiceUnavailable(RuntimeError):
    """The durable service or worker manager cannot accept the request."""


class WorkflowContractUnavailable(WorkflowServiceUnavailable):
    """The saved strict contract cannot be verified or executed in this slice."""

    error_code = "workflow_contract_unavailable"

    def __init__(self) -> None:
        super().__init__(self.error_code)


class WorkflowReconciliationRequired(RuntimeError):
    """The workflow may have started and must not be submitted again."""

    def __init__(self, snapshot: WorkflowSnapshot) -> None:
        super().__init__("workflow start needs reconciliation")
        self.snapshot = snapshot


class WorkflowStartFailed(RuntimeError):
    """The worker manager confirmed that a workflow worker did not start."""

    def __init__(self, snapshot: WorkflowSnapshot) -> None:
        super().__init__("workflow worker did not start")
        self.snapshot = snapshot


@dataclass(frozen=True, slots=True)
class WorkflowJobSnapshot:
    job_id: str
    task_identity: str
    state: str
    thread_id: str | None
    turn_id: str | None


@dataclass(frozen=True, slots=True)
class WorkflowSnapshot:
    workflow_id: str
    run_id: str
    status: str
    created_at: str
    updated_at: str
    worker_state: str
    terminal: bool
    job_id: str | None = None
    thread_id: str | None = None
    max_live_codex_jobs: int = 1
    jobs: tuple[WorkflowJobSnapshot, ...] = ()
    definition_id: str | None = None
    definition_revision: int | None = None
    status_version: str | None = field(default=None, repr=False, compare=False)
    business_status: str | None = field(default=None, repr=False, compare=False)
    _strict_metadata: _StrictRunMetadata | None = field(default=None, repr=False, compare=False)
    terminal_message: str | None = field(default=None, repr=False, compare=False)
    _terminal_evidence_identity: tuple[str, str] | None = field(
        default=None, repr=False, compare=False
    )
    _execution_occupied: bool = field(default=True, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class WorkflowListSummary:
    """GUI-only request-ledger identity with an optional verified status."""

    workflow_id: str
    run_id: str
    status: str
    created_at: str
    updated_at: str
    status_verified: bool = False
    business_status: str | None = None
    status_version: str | None = None
    ledger_identity: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class _WorkflowMonitoringCacheEntry:
    run_id: str
    updated_at: str
    ledger_identity: str
    evidence_signature: tuple[object, ...] | None
    expires_at: float
    summary_retry_after: float
    snapshot: WorkflowSnapshot
    tasks: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _StrictRunMetadata:
    run_format_version: int | None = None
    contract_version: int | None = None
    contract_sha256: str | None = None
    binding_digest: str | None = None
    reason_code: str | None = None
    derived_source_run_id: str | None = None
    derived_source_workflow_id: str | None = None
    derived_mode: str | None = None
    derived_plan_digest: str | None = None


@dataclass(frozen=True, slots=True)
class _SavedWorkflowReference:
    definition_id: str
    revision: int
    source_sha256: str
    canonical_sha256: str

    @property
    def identity(self) -> tuple[str, int, str]:
        return (self.definition_id, self.revision, self.source_sha256)


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedStrictSavedRun:
    client_request_id: str
    request_digest: str
    workspace_root: str
    definition_id: str
    revision: int
    source_sha256: str
    contract_version: int
    contract_sha256: str
    binding_digest: str
    normalized_input_sha256: str
    max_live_codex_jobs: int
    source_yaml: str = field(repr=False)
    definition: dict[str, Any] = field(repr=False)
    normalized_input: dict[str, Any] = field(repr=False)
    worktree_admission: WorktreeAdmissionV1 | None = field(default=None, repr=False)
    derived_execution_sha256: str | None = None
    derived_execution: dict[str, Any] | None = field(default=None, repr=False)
    debug_options: DebugStartOptions | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        return "_PreparedStrictSavedRun(<redacted>)"


@dataclass(frozen=True, slots=True)
class WorkflowResultSnapshot:
    workflow: WorkflowSnapshot
    result: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class _PreparedRequest:
    client_request_id: str
    definition_text: str
    definition_sha256: str
    input_text: str
    input_sha256: str
    input_data: Any
    workspace_root: str
    request_digest: str
    max_live_codex_jobs: int
    saved_reference: _SavedWorkflowReference | None = None


@dataclass(frozen=True, slots=True)
class _RequestRow:
    client_request_id: str
    workflow_id: str
    run_id: str
    request_digest: str
    state: str
    created_at: str
    updated_at: str
    saved_reference: _SavedWorkflowReference | None = None


@dataclass(frozen=True, slots=True)
class _RunInspection:
    status: str
    worker_state: str
    job_id: str | None
    thread_id: str | None
    result: dict[str, Any] | None
    updated_at: str
    max_live_codex_jobs: int = 1
    jobs: tuple[WorkflowJobSnapshot, ...] = ()
    _strict_verified: bool = False
    _strict_candidate: bool = False
    _strict_metadata: _StrictRunMetadata | None = None
    _d6_agent_invocations: tuple[Any, ...] | None = field(default=None, repr=False, compare=False)
    _verified_workspace: Path | None = field(default=None, repr=False, compare=False)
    _verified_request_binding: StrictWorkflowRequestReservation | None = field(
        default=None, repr=False, compare=False
    )
    _worker_generation: tuple[str | None, int | None, int | None, str] | None = field(
        default=None, repr=False, compare=False
    )
    _request_generation: _REQUEST_ROW_GENERATION | None = field(
        default=None, repr=False, compare=False
    )
    _d6_execution_evidence: Any | None = field(default=None, repr=False, compare=False)
    _terminal_evidence_verified: bool = field(default=False, repr=False, compare=False)
    _operator_reconciliation_verified: bool = field(default=False, repr=False, compare=False)
    _execution_occupied: bool = field(default=True, repr=False, compare=False)


class WorkflowService:
    """Durable request admission and read-only workflow state projection."""

    def __init__(
        self,
        worker_manager: WorkflowWorkerStarter,
        *,
        codex_bridge_port: int,
        enable_isolated_strict_runtime: bool = False,
        enable_isolated_strict_codex_jobs: bool = False,
        enable_strict_agent: bool = False,
        enable_strict_child_workflows: bool = False,
    ) -> None:
        if type(codex_bridge_port) is not int or not 1 <= codex_bridge_port <= 65535:
            raise ValueError("workflow CodexBridge port is invalid")
        self._worker_manager = worker_manager
        self._state_root = Path(worker_manager.state_root)
        self._codex_bridge_port = codex_bridge_port
        self._enable_isolated_strict_runtime = bool(
            enable_isolated_strict_runtime
            and getattr(worker_manager, "enable_isolated_strict_runtime", False)
        )
        self._enable_isolated_strict_codex_jobs = bool(
            enable_isolated_strict_codex_jobs
            and getattr(worker_manager, "_enable_isolated_strict_codex_jobs", False)
        )
        self._enable_strict_agent = bool(
            enable_strict_agent and getattr(worker_manager, "enable_strict_agent", False)
        )
        self._enable_strict_child_workflows = bool(
            enable_strict_child_workflows
            and getattr(worker_manager, "enable_strict_child_workflows", False)
        )
        self._start_lock = asyncio.Lock()
        self._terminal_publisher: Callable[[str, str, str], None] | None = None
        self._workflow_monitoring_cache: dict[str, _WorkflowMonitoringCacheEntry] = {}
        self._workflow_summary_status_projection = WorkflowSummaryStatusProjection(
            self._state_root,
            self._workflow_monitoring_cache,
            self.get_workflow_monitoring_snapshot,
            self._cache_unverified_summary_candidate,
        )
        self._debug_control = WorkflowDebugControlService(self._resolve_debug_run)
        set_lifecycle_handler = getattr(worker_manager, "set_lifecycle_handler", None)
        if callable(set_lifecycle_handler):
            set_lifecycle_handler(self._on_worker_lifecycle)

    @property
    def _allowed_roots(self) -> tuple[str, ...]:
        return tuple(self._worker_manager.allowed_roots)

    @property
    def debug_control(self) -> WorkflowDebugControlService:
        return self._debug_control

    async def workflow_debug(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        from .data_inspector import UnsupportedInspectionRun
        from .debug_api import (
            PreparedDerivedExecution,
            StaleExecutionPreview,
            WorkflowDebugService,
        )
        from .derived_execution import DerivedExecutionError
        from .execution_checkpoints import ExecutionCheckpointDatabaseMissing

        debug = WorkflowDebugService(self._state_root, self._allowed_roots)
        if operation == "start":
            try:
                prepared = await asyncio.to_thread(debug.prepare_derived, payload)
                if not isinstance(prepared, PreparedDerivedExecution):
                    return {"error": "debug_invalid"}
                snapshot = await self._start_derived_execution(prepared)
                return {
                    "workflow_id": snapshot.workflow_id,
                    "run_id": snapshot.run_id,
                    "status": snapshot.status,
                    "source_run_id": prepared.execution["source"]["run_id"],
                    "mode": prepared.execution["mode"],
                    "plan_digest": prepared.execution["plan_digest"],
                }
            except StaleExecutionPreview:
                return {"error": "debug_preview_stale"}
            except ExecutionCheckpointDatabaseMissing:
                return {"error": "debug_checkpoint_missing"}
            except UnsupportedInspectionRun:
                return {"error": "debug_unsupported"}
            except DerivedExecutionError:
                return {"error": "debug_plan_unresolved"}
            except WorkflowRequestConflict:
                return {"error": "debug_request_conflict"}
            except WorkflowReconciliationRequired as error:
                return {
                    "error": "debug_needs_reconciliation",
                    "workflow_id": error.snapshot.workflow_id,
                    "run_id": error.snapshot.run_id,
                    "status": error.snapshot.status,
                }
            except (WorkflowRequestError, WorkflowContractUnavailable):
                return {"error": "debug_invalid"}
            except (WorkflowStartFailed, WorkflowServiceUnavailable, WorkflowConcurrencyConflict):
                return {"error": "debug_unavailable"}
            except Exception:
                return {"error": "debug_unavailable"}
        return await asyncio.to_thread(debug.request, operation, payload)

    async def _start_derived_execution(self, request: Any) -> WorkflowSnapshot:
        missing = await asyncio.to_thread(missing_workflow_dependencies)
        if missing:
            raise WorkflowServiceUnavailable("workflow dependencies are unavailable")
        prepared = await asyncio.to_thread(
            self._prepare_strict_saved_run,
            request.source_definition,
            request.client_request_id,
            request.source_input,
            request.workspace_root,
        )
        derived_execution = copy.deepcopy(request.execution)
        derived_digest = sha256_json(derived_execution)
        request_digest = strict_request_digest_v2(
            workflow=prepared.definition,
            workspace_root=prepared.workspace_root,
            max_live_codex_jobs=prepared.max_live_codex_jobs,
            definition_id=prepared.definition_id,
            definition_revision=prepared.revision,
            source_sha256=prepared.source_sha256,
            contract_version=prepared.contract_version,
            contract_sha256=prepared.contract_sha256,
            binding_digest=prepared.binding_digest,
            normalized_input_sha256=prepared.normalized_input_sha256,
            derived_execution_sha256=derived_digest,
        )
        prepared = replace(
            prepared,
            request_digest=request_digest,
            derived_execution_sha256=derived_digest,
            derived_execution=derived_execution,
        )
        async with self._start_lock:
            try:
                existing = await asyncio.to_thread(
                    _find_request_with_initialization_retry,
                    _find_request_base,
                    self._state_root,
                    prepared.client_request_id,
                )
            except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
                raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None
            if existing is not None:
                if not await asyncio.to_thread(
                    _strict_request_candidate, self._state_root, existing.run_id
                ):
                    raise WorkflowRequestConflict(
                        "request ID is already bound to a different workflow mode"
                    )
                if existing.request_digest != prepared.request_digest:
                    raise WorkflowRequestConflict(
                        "request ID is already bound to different workflow content"
                    )
                try:
                    verification = await asyncio.to_thread(
                        _verify_existing_strict_request,
                        self._state_root,
                        existing,
                        prepared,
                        self._allowed_roots,
                    )
                except (OSError, StrictReaderGateError, ValueError, WorkflowServiceUnavailable):
                    raise WorkflowReconciliationRequired(
                        _invalid_strict_snapshot(existing)
                    ) from None
                if verification is None or not _verification_matches_prepared(
                    verification, prepared, existing
                ):
                    raise WorkflowReconciliationRequired(_invalid_strict_snapshot(existing))
                inspection = await asyncio.to_thread(
                    _inspect_run,
                    self._state_root,
                    existing,
                    allowed_roots=self._allowed_roots,
                    worker_status=self._worker_status_for_run(existing.run_id),
                )
                snapshot = _snapshot_from_inspection(
                    existing, inspection, state_root=self._state_root
                )
                if inspection.status == "needs_reconciliation":
                    raise WorkflowReconciliationRequired(snapshot)
                return snapshot

            if not self._enable_isolated_strict_runtime:
                raise WorkflowServiceUnavailable("strict workflow execution is not available")
            try:
                classification = classify_task_tree(prepared.definition, strict_contract=True)
            except TaskTreeClassificationError:
                raise WorkflowContractUnavailable() from None
            if classification.kind is StrictTaskTreeKind.STRICT_AGENT:
                if not self._enable_strict_agent or prepared.max_live_codex_jobs != 1:
                    raise WorkflowServiceUnavailable("strict Agent execution is not available")
            if classification.kind is StrictTaskTreeKind.STRICT_CODEX_JOB and (
                not self._enable_isolated_strict_codex_jobs
            ):
                raise WorkflowServiceUnavailable("strict codex-job execution is not available")
            return await self._admit_strict_saved_run(
                prepared,
                client_request_id=prepared.client_request_id,
            )

    def set_terminal_publisher(self, publisher: Callable[[str, str, str], None] | None) -> None:
        self._terminal_publisher = publisher

    async def start_workflow(
        self,
        *,
        client_request_id: str,
        workflow_yaml: str,
        input_data: Any,
        workspace_root: str,
        max_live_codex_jobs: int = 1,
        saved_reference: _SavedWorkflowReference | None = None,
    ) -> WorkflowSnapshot:
        missing = await asyncio.to_thread(missing_workflow_dependencies)
        if missing:
            raise WorkflowServiceUnavailable("workflow dependencies are unavailable")
        try:
            prepared = await asyncio.to_thread(
                self._prepare_request,
                client_request_id,
                workflow_yaml,
                input_data,
                workspace_root,
                max_live_codex_jobs,
                False,
                saved_reference,
            )
        except WorkflowRequestError:
            raise
        except (ImportError, ModuleNotFoundError):
            raise WorkflowServiceUnavailable("workflow dependencies are unavailable") from None
        if (
            saved_reference is not None
            and prepared.definition_sha256 != saved_reference.canonical_sha256
        ):
            raise WorkflowServiceUnavailable("saved workflow definition is inconsistent")
        async with self._start_lock:
            try:
                existing = await asyncio.to_thread(
                    _find_request_with_initialization_retry,
                    _find_request,
                    self._state_root,
                    prepared.client_request_id,
                )
            except (OSError, sqlite3.Error, ValueError):
                raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None
            if existing is not None:
                if await asyncio.to_thread(
                    _strict_request_candidate, self._state_root, existing.run_id
                ):
                    raise WorkflowRequestConflict(
                        "request ID is already bound to a strict workflow"
                    )
                if existing.request_digest != prepared.request_digest or _saved_reference_identity(
                    existing.saved_reference
                ) != _saved_reference_identity(prepared.saved_reference):
                    append_lifecycle_event(
                        self._state_root / existing.run_id,
                        source="bridge",
                        event="request_conflict",
                        run_id=existing.run_id,
                        workflow_id=existing.workflow_id,
                        request_digest=prepared.request_digest,
                        state=existing.state,
                        reason_code=(
                            "request_digest_mismatch"
                            if existing.request_digest != prepared.request_digest
                            else "source_identity_mismatch"
                        ),
                    )
                    raise WorkflowRequestConflict(
                        "request ID is already bound to different workflow content"
                    )
                try:
                    await asyncio.to_thread(self._validate_prepared_request, prepared)
                except WorkflowRequestError:
                    raise
                except (ImportError, ModuleNotFoundError):
                    raise WorkflowServiceUnavailable(
                        "workflow dependencies are unavailable"
                    ) from None
                return await self._replay(existing, prepared.request_digest)

            try:
                await asyncio.to_thread(self._validate_prepared_request, prepared)
            except WorkflowRequestError:
                raise
            except (ImportError, ModuleNotFoundError):
                raise WorkflowServiceUnavailable("workflow dependencies are unavailable") from None

            try:
                row, inserted = await asyncio.to_thread(
                    _reserve_request,
                    self._worker_manager,
                    self._state_root,
                    self._codex_bridge_port,
                    prepared,
                )
            except WorkflowRequestConflict:
                raise
            except WorkflowConcurrencyConflict:
                raise
            except WorkflowServiceUnavailable:
                raise
            except (OSError, sqlite3.Error, WorkflowManagerError, ValueError):
                raise WorkflowServiceUnavailable(
                    "workflow request could not be persisted"
                ) from None

            if not inserted:
                return await self._replay(row, prepared.request_digest)

            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_reserved",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                request_digest=row.request_digest,
            )

            diagnostic = WorkflowStartupDiagnostic(
                row.workflow_id,
                row.run_id,
                self._state_root / row.run_id,
            )
            with startup_diagnostic_scope(diagnostic):
                diagnostic.begin(WorkflowStartupStage.REQUEST_RESERVED)
                diagnostic.complete_if_active(WorkflowStartupStage.REQUEST_RESERVED)
                return await self._start_reserved_workflow(row, prepared, diagnostic)

    async def start_saved_workflow(
        self,
        *,
        repository: WorkflowDefinitionRepository,
        definition_id: str,
        revision: int,
        client_request_id: str,
        input_data: Any,
        workspace_root: str,
        legacy_null_input_as_empty: bool = False,
        debug_options: DebugStartOptions | None = None,
    ) -> WorkflowSnapshot:
        """Start one explicitly selected immutable definition revision."""
        if debug_options is not None and type(debug_options) is not DebugStartOptions:
            raise WorkflowRequestError("debug request is invalid")
        if self._enable_strict_child_workflows and bool(getattr(repository, "supports_d6", False)):
            get_d6 = getattr(repository, "get_d6", None)
            if callable(get_d6):
                try:
                    d6_candidate = await asyncio.to_thread(get_d6, definition_id, revision)
                except DefinitionRepositoryUnavailable:
                    if bool(getattr(repository, "supports_contracts", False)):
                        raise WorkflowContractUnavailable() from None
                    raise
                candidate_definition = getattr(d6_candidate, "definition", None)
                if definition_has_d6_runtime_call(candidate_definition):
                    if not self._enable_isolated_strict_runtime:
                        raise WorkflowServiceUnavailable(
                            "strict child Workflow runtime is not available"
                        )
                    prepared_d6 = await asyncio.to_thread(
                        self._prepare_strict_saved_run,
                        d6_candidate,
                        client_request_id,
                        input_data,
                        workspace_root,
                        debug_options=debug_options,
                    )
                    return await self._admit_d6_saved_run(
                        prepared_d6,
                        client_request_id=client_request_id,
                    )
                saved = d6_candidate
            else:
                try:
                    saved = await asyncio.to_thread(repository.get, definition_id, revision)
                except DefinitionRepositoryUnavailable:
                    if bool(getattr(repository, "supports_contracts", False)):
                        raise WorkflowContractUnavailable() from None
                    raise
        else:
            try:
                saved = await asyncio.to_thread(repository.get, definition_id, revision)
            except DefinitionRepositoryUnavailable:
                if bool(getattr(repository, "supports_contracts", False)):
                    raise WorkflowContractUnavailable() from None
                raise
        strict_claim = (
            getattr(saved, "contract_version", None) is not None
            or getattr(saved, "is_strict", False)
            or getattr(saved, "contract", None) is not None
        )
        if strict_claim:
            prepared = await asyncio.to_thread(
                self._prepare_strict_saved_run,
                saved,
                client_request_id,
                input_data,
                workspace_root,
                debug_options=debug_options,
            )
            async with self._start_lock:
                try:
                    existing = await asyncio.to_thread(
                        _find_request_with_initialization_retry,
                        _find_request_base,
                        self._state_root,
                        client_request_id,
                    )
                except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
                    raise WorkflowServiceUnavailable(
                        "workflow request ledger is unavailable"
                    ) from None
                if existing is not None:
                    if not await asyncio.to_thread(
                        _strict_request_candidate, self._state_root, existing.run_id
                    ):
                        raise WorkflowRequestConflict(
                            "request ID is already bound to a different workflow mode"
                        )
                    if existing.request_digest != prepared.request_digest:
                        raise WorkflowRequestConflict(
                            "request ID is already bound to different workflow content"
                        )
                    if (
                        existing.saved_reference is not None
                        and existing.saved_reference.identity
                        != (
                            prepared.definition_id,
                            prepared.revision,
                            prepared.source_sha256,
                        )
                    ):
                        raise WorkflowRequestConflict(
                            "request ID is already bound to a different saved revision"
                        )
                    try:
                        verification = await asyncio.to_thread(
                            _verify_existing_strict_request,
                            self._state_root,
                            existing,
                            prepared,
                            self._allowed_roots,
                        )
                    except (OSError, StrictReaderGateError, ValueError, WorkflowServiceUnavailable):
                        raise WorkflowReconciliationRequired(
                            _invalid_strict_snapshot(existing)
                        ) from None
                    if verification is None or not _verification_matches_prepared(
                        verification, prepared, existing
                    ):
                        raise WorkflowReconciliationRequired(
                            _invalid_strict_snapshot(existing)
                        ) from None
                    inspection = await asyncio.to_thread(
                        _inspect_run,
                        self._state_root,
                        existing,
                        allowed_roots=self._allowed_roots,
                        worker_status=self._worker_status_for_run(existing.run_id),
                    )
                    snapshot = _snapshot_from_inspection(
                        existing, inspection, state_root=self._state_root
                    )
                    if inspection.status == "needs_reconciliation":
                        raise WorkflowReconciliationRequired(snapshot) from None
                    if debug_options is not None:
                        try:
                            await asyncio.to_thread(
                                self._debug_control.require_initialized,
                                existing.run_id,
                                debug_options,
                            )
                        except DebugControlError as error:
                            if error.error_code in {
                                "debug_not_found",
                                "debug_binding_mismatch",
                            }:
                                raise WorkflowRequestConflict(
                                    "request ID is already bound to different debug settings"
                                ) from None
                            raise WorkflowReconciliationRequired(
                                _invalid_strict_snapshot(existing)
                            ) from None
                    return snapshot

                if not self._enable_isolated_strict_runtime:
                    raise WorkflowServiceUnavailable("strict workflow execution is not available")
                try:
                    classification = classify_task_tree(prepared.definition, strict_contract=True)
                except TaskTreeClassificationError:
                    raise WorkflowContractUnavailable() from None
                if classification.kind is StrictTaskTreeKind.STRICT_AGENT:
                    if not self._enable_strict_agent:
                        raise WorkflowServiceUnavailable("strict Agent execution is not available")
                    if prepared.max_live_codex_jobs != 1:
                        raise WorkflowContractUnavailable()
                if classification.kind is StrictTaskTreeKind.STRICT_CODEX_JOB and (
                    not self._enable_isolated_strict_codex_jobs
                ):
                    raise WorkflowServiceUnavailable("strict codex-job execution is not available")
                return await self._admit_strict_saved_run(
                    prepared,
                    client_request_id=client_request_id,
                )

        if debug_options is not None:
            raise DebugControlError("debug_unsupported")
        if input_data is _SAVED_RUN_INPUT_MISSING:
            input_data = {}
        elif legacy_null_input_as_empty and input_data is None:
            input_data = {}
        try:
            source_sha256 = hashlib.sha256(
                saved.source_yaml.encode("utf-8", errors="strict")
            ).hexdigest()
        except (AttributeError, UnicodeEncodeError):
            raise WorkflowServiceUnavailable("saved workflow definition is inconsistent") from None
        if source_sha256 != saved.source_sha256:
            raise WorkflowServiceUnavailable("saved workflow definition is inconsistent")
        reference = _SavedWorkflowReference(
            definition_id=saved.definition_id,
            revision=saved.revision,
            source_sha256=saved.source_sha256,
            canonical_sha256=saved.canonical_sha256,
        )
        return await self.start_workflow(
            client_request_id=client_request_id,
            workflow_yaml=saved.source_yaml,
            input_data=input_data,
            workspace_root=workspace_root,
            max_live_codex_jobs=saved.max_live_codex_jobs,
            saved_reference=reference,
        )

    def _prepare_strict_saved_run(
        self,
        saved: Any,
        client_request_id: str,
        input_data: Any,
        workspace_root: str,
        *,
        debug_options: DebugStartOptions | None = None,
    ) -> _PreparedStrictSavedRun:
        if (
            not isinstance(client_request_id, str)
            or _REQUEST_ID.fullmatch(client_request_id) is None
        ):
            raise WorkflowRequestError("client_request_id is invalid")
        try:
            source_bytes = saved.source_yaml.encode("utf-8", errors="strict")
        except (AttributeError, UnicodeEncodeError):
            raise WorkflowContractUnavailable() from None
        if not source_bytes or len(source_bytes) > _MAX_WORKFLOW_YAML_BYTES:
            raise WorkflowContractUnavailable() from None
        source_sha256 = hashlib.sha256(source_bytes).hexdigest()
        if (
            source_sha256 != getattr(saved, "source_sha256", None)
            or type(getattr(saved, "definition_id", None)) is not str
            or type(getattr(saved, "revision", None)) is not int
            or type(getattr(saved, "definition", None)) is not dict
            or type(getattr(saved, "max_live_codex_jobs", None)) is not int
        ):
            raise WorkflowContractUnavailable() from None
        contract_version = getattr(saved, "contract_version", None)
        if contract_version is None:
            contract_version = getattr(getattr(saved, "contract", None), "contract_version", None)
        if (
            contract_version != 1
            or type(contract_version) is not int
            or type(getattr(saved, "contract_sha256", None)) is not str
            or type(getattr(saved, "binding_digest", None)) is not str
            or getattr(saved, "contract", None) is None
            or type(getattr(saved, "max_live_codex_jobs", None)) is not int
            or not 1 <= saved.max_live_codex_jobs <= 10
        ):
            raise WorkflowContractUnavailable() from None
        try:
            saved_contract = getattr(saved, "contract", None)
            contract: CompiledContract = (
                saved_contract
                if type(saved) is StrictDefinitionRevision
                and type(saved_contract) is CompiledContract
                else compile_contract(saved_contract)
            )
        except Exception:
            raise WorkflowContractUnavailable() from None
        if contract.contract_sha256 != saved.contract_sha256:
            raise WorkflowContractUnavailable() from None
        try:
            normalized = normalize_input(
                contract,
                {} if input_data is _SAVED_RUN_INPUT_MISSING else input_data,
            )
        except ContractResourceLimit:
            raise WorkflowResourceLimit() from None
        except ContractInputInvalid:
            raise WorkflowInputInvalid() from None
        normalized_input_sha256 = sha256_json(normalized)
        if not isinstance(workspace_root, str):
            raise WorkflowRequestError("workspace_root must be an absolute allowed directory")
        try:
            policy = AllowedPathPolicy(self._allowed_roots)
            canonical_workspace = policy.validate_cwd(workspace_root)
        except (PathPolicyError, OSError):
            raise WorkflowRequestError("workspace_root is outside allowed roots") from None
        state_root = self._state_root.resolve(strict=False)
        workspace_path = Path(canonical_workspace)
        if (
            state_root == workspace_path
            or state_root.is_relative_to(workspace_path)
            or workspace_path.is_relative_to(state_root)
        ):
            raise WorkflowRequestError("workflow state and workspace must be separate")
        worktree_admission: WorktreeAdmissionV1 | None = None
        admission_contract = contract.worktree_admission
        if admission_contract is not None:
            try:
                worktree_admission = prepare_worktree_admission(
                    admission_contract,
                    saved.definition,
                    normalized,
                    canonical_workspace,
                    self._allowed_roots,
                )
            except WorktreeAdmissionError:
                raise WorkflowContractUnavailable() from None
        try:
            request_digest = strict_request_digest_v2(
                workflow=saved.definition,
                workspace_root=canonical_workspace,
                max_live_codex_jobs=saved.max_live_codex_jobs,
                definition_id=saved.definition_id,
                definition_revision=saved.revision,
                source_sha256=source_sha256,
                contract_version=contract.contract_version,
                contract_sha256=contract.contract_sha256,
                binding_digest=saved.binding_digest,
                normalized_input_sha256=normalized_input_sha256,
            )
        except StrictWorkflowSnapshotError:
            raise WorkflowContractUnavailable() from None
        return _PreparedStrictSavedRun(
            client_request_id=client_request_id,
            request_digest=request_digest,
            workspace_root=canonical_workspace,
            definition_id=saved.definition_id,
            revision=saved.revision,
            source_sha256=source_sha256,
            contract_version=contract.contract_version,
            contract_sha256=contract.contract_sha256,
            binding_digest=saved.binding_digest,
            normalized_input_sha256=normalized_input_sha256,
            max_live_codex_jobs=saved.max_live_codex_jobs,
            source_yaml=saved.source_yaml,
            definition=copy.deepcopy(saved.definition),
            normalized_input=copy.deepcopy(normalized),
            worktree_admission=worktree_admission,
            debug_options=debug_options,
        )

    def _reserve_d6_root(
        self,
        *,
        definition_id: str,
        revision: int,
        client_request_id: str,
        input_data: Any,
        workspace_root: str,
        debug_options: DebugStartOptions | None = None,
    ) -> Any:
        """Privately reserve a saved D6 root without starting a worker."""
        if not self._enable_isolated_strict_runtime:
            raise WorkflowServiceUnavailable("strict Workflow runtime is disabled")
        from .d6_reservation import (
            D6AgentReservationConfigV1,
            D6RootReservationCoordinator,
        )
        from .strict_definitions import StrictWorkflowDefinitionStore

        definitions = StrictWorkflowDefinitionStore(self._state_root)
        saved = definitions.get_d6_exact(definition_id, revision)
        prepared = self._prepare_strict_saved_run(
            saved,
            client_request_id,
            input_data,
            workspace_root,
            debug_options=debug_options,
        )
        agent_config = D6AgentReservationConfigV1(
            allowed_roots=self._allowed_roots,
            port=self._codex_bridge_port,
            strict_runtime_enabled=self._enable_isolated_strict_runtime,
            strict_agent_enabled=self._enable_strict_agent,
        )
        coordinator = D6RootReservationCoordinator(
            self._state_root,
            self._allowed_roots,
            definition_store=definitions,
            run_directory_factory=self._worker_manager.create_run_directory,
        )
        admission_callback = _strict_admission_reservation_callback(
            self._state_root,
            prepared.workspace_root,
            self._allowed_roots,
            worker_manager=self._worker_manager,
            requested_worktree=prepared.worktree_admission,
        )
        try:
            return coordinator.reserve_prepared_root(
                saved,
                prepared,
                client_request_id=client_request_id,
                agent_config=agent_config,
                admission_callback=admission_callback,
            )
        except StrictWorkflowRequestAdmissionRejected as error:
            if error.unavailable:
                raise WorkflowServiceUnavailable(
                    "workflow admission state is unavailable"
                ) from None
            raise WorkflowConcurrencyConflict(
                "workflow workspace is already occupied",
                reason_code=error.reason_code,
            ) from None

    async def _admit_d6_saved_run(
        self,
        prepared: _PreparedStrictSavedRun,
        *,
        client_request_id: str,
    ) -> WorkflowSnapshot:
        if not self._enable_strict_child_workflows:
            raise WorkflowServiceUnavailable("strict child Workflow runtime is not available")
        missing = await asyncio.to_thread(missing_workflow_dependencies)
        if missing:
            raise WorkflowServiceUnavailable("workflow dependencies are unavailable")
        try:
            request_info = await asyncio.to_thread(
                StrictWorkflowRequestStore(self._state_root).inspect
            )
        except (StrictWorkflowRequestError, OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None
        if request_info.user_version != 2:
            raise WorkflowServiceUnavailable("strict child Workflow request schema v2 is required")

        async with self._start_lock:
            try:
                existing = await asyncio.to_thread(
                    _find_request_base,
                    self._state_root,
                    client_request_id,
                )
            except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
                raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None
            if existing is not None:
                if not await asyncio.to_thread(
                    _strict_request_candidate, self._state_root, existing.run_id
                ):
                    raise WorkflowRequestConflict(
                        "request ID is already bound to a different workflow mode"
                    )
                try:
                    # Full v3 request, graph, and snapshot identity are compared by
                    # the repository coordinator before the existing row is reused.
                    reserved = await asyncio.to_thread(
                        self._reserve_d6_root,
                        definition_id=prepared.definition_id,
                        revision=prepared.revision,
                        client_request_id=client_request_id,
                        input_data=prepared.normalized_input,
                        workspace_root=prepared.workspace_root,
                        debug_options=prepared.debug_options,
                    )
                except Exception as error:
                    from .d6_reservation import D6ReservationConflict

                    if isinstance(error, D6ReservationConflict):
                        raise WorkflowRequestConflict(
                            "request ID is already bound to different workflow content"
                        ) from None
                    raise WorkflowReconciliationRequired(
                        _invalid_strict_snapshot(existing)
                    ) from None
                if not reserved.replayed:
                    raise WorkflowReconciliationRequired(
                        _invalid_strict_snapshot(existing)
                    ) from None
                if existing.state == "queued":
                    await self._transition_strict_state(
                        existing,
                        "failed_to_start",
                        verification=reserved,
                    )
                    return await self._snapshot_for_row(
                        existing,
                        forced_state="failed_to_start",
                    )
                if prepared.debug_options is not None:
                    try:
                        await asyncio.to_thread(
                            self._debug_control.require_initialized,
                            existing.run_id,
                            prepared.debug_options,
                        )
                    except DebugControlError as error:
                        if error.error_code in {
                            "debug_not_found",
                            "debug_binding_mismatch",
                        }:
                            raise WorkflowRequestConflict(
                                "request ID is already bound to different debug settings"
                            ) from None
                        raise WorkflowReconciliationRequired(
                            _invalid_strict_snapshot(existing)
                        ) from None
                inspection = await asyncio.to_thread(
                    _inspect_run,
                    self._state_root,
                    existing,
                    allowed_roots=self._allowed_roots,
                    worker_status=self._worker_status_for_run(existing.run_id),
                )
                snapshot = _snapshot_from_inspection(
                    existing, inspection, state_root=self._state_root
                )
                if inspection.status == "needs_reconciliation":
                    raise WorkflowReconciliationRequired(snapshot)
                return snapshot

            try:
                await asyncio.to_thread(
                    _assert_strict_admission_capacity,
                    self._state_root,
                    prepared.workspace_root,
                    self._allowed_roots,
                    promote_terminal_states=True,
                    request_schema_version=request_info.user_version,
                    worker_manager=self._worker_manager,
                    requested_worktree=prepared.worktree_admission,
                )
            except WorkflowConcurrencyConflict:
                raise
            except Exception:
                raise WorkflowServiceUnavailable(
                    "workflow admission state is unavailable"
                ) from None

            try:
                reserved = await asyncio.to_thread(
                    self._reserve_d6_root,
                    definition_id=prepared.definition_id,
                    revision=prepared.revision,
                    client_request_id=client_request_id,
                    input_data=prepared.normalized_input,
                    workspace_root=prepared.workspace_root,
                    debug_options=prepared.debug_options,
                )
            except WorkflowConcurrencyConflict:
                raise
            except StrictWorkflowRequestAdmissionRejected as error:
                if error.unavailable:
                    raise WorkflowServiceUnavailable(
                        "workflow admission state is unavailable"
                    ) from None
                raise WorkflowConcurrencyConflict(
                    "workflow workspace is already occupied",
                    reason_code=error.reason_code,
                ) from None
            except Exception as error:
                from .d6_reservation import (
                    D6ReservationConflict,
                    D6ReservationError,
                    D6ReservationNeedsReconciliation,
                )

                if isinstance(error, D6ReservationConflict):
                    raise WorkflowRequestConflict(
                        "request ID is already bound to different workflow content"
                    ) from None
                if isinstance(error, D6ReservationNeedsReconciliation):
                    existing_row = await asyncio.to_thread(
                        _find_request_base,
                        self._state_root,
                        client_request_id,
                    )
                    if existing_row is not None:
                        raise WorkflowReconciliationRequired(
                            _invalid_strict_snapshot(existing_row)
                        ) from None
                    raise WorkflowServiceUnavailable(
                        "D6 workflow reservation requires reconciliation"
                    ) from None
                if isinstance(error, D6ReservationError):
                    raise WorkflowContractUnavailable() from None
                raise WorkflowServiceUnavailable("D6 workflow reservation is unavailable") from None
            if reserved.replayed:
                existing_row = await asyncio.to_thread(
                    _find_request_base,
                    self._state_root,
                    client_request_id,
                )
                if existing_row is None:
                    raise WorkflowServiceUnavailable(
                        "D6 workflow reservation requires reconciliation"
                    ) from None
                raise WorkflowReconciliationRequired(
                    _invalid_strict_snapshot(existing_row)
                ) from None
            try:
                row = await asyncio.to_thread(
                    _find_request_base,
                    self._state_root,
                    client_request_id,
                )
            except Exception:
                raise WorkflowReconciliationRequired(_invalid_d6_snapshot(reserved)) from None
            if (
                row is None
                or row.run_id != reserved.reservation.run_id
                or row.workflow_id != reserved.reservation.workflow_id
                or row.request_digest != reserved.reservation.request_digest
            ):
                raise WorkflowReconciliationRequired(_invalid_d6_snapshot(reserved)) from None

            append_lifecycle_event(
                reserved.run_directory,
                source="bridge",
                event="request_reserved",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                request_digest=row.request_digest,
            )
            _pin_execution_layout(
                self._state_root,
                execution_id=row.run_id,
                workflow_id=row.workflow_id,
                definition_id=prepared.definition_id,
                definition_revision=prepared.revision,
            )
            diagnostic = WorkflowStartupDiagnostic(
                row.workflow_id,
                row.run_id,
                reserved.run_directory,
            )
            if prepared.debug_options is not None:
                diagnostic.begin(WorkflowStartupStage.REQUEST_RESERVED)
                try:
                    from .checkpoint_readers import checkpoint_binding

                    root_binding = checkpoint_binding(reserved.context.manifest)
                    await asyncio.to_thread(
                        self._debug_control.initialize_run,
                        reserved.run_directory,
                        root_binding,
                        target_workflow_id=reserved.context.manifest.workflow_id,
                        options=prepared.debug_options,
                    )
                except Exception:
                    diagnostic.fail(None, reason=WorkflowStartupFailureReason.EXCEPTION)
                    await self._transition_strict_state(
                        row,
                        "failed_to_start",
                        verification=reserved,
                    )
                    append_lifecycle_event(
                        reserved.run_directory,
                        source="bridge",
                        event="request_start_failed",
                        run_id=row.run_id,
                        workflow_id=row.workflow_id,
                        state="failed_to_start",
                        reason_code="debug_session_initialization_failed",
                        exception_class="WorkflowDebugControlError",
                    )
                    failed_row = replace(row, state="failed_to_start")
                    raise WorkflowStartFailed(
                        await self._snapshot_for_row(
                            failed_row,
                            forced_state="failed_to_start",
                        )
                    ) from None
            diagnostic.begin(WorkflowStartupStage.REQUEST_RESERVED)
            diagnostic.complete_if_active(WorkflowStartupStage.REQUEST_RESERVED)
            try:
                diagnostic.begin(WorkflowStartupStage.STARTING_STATE_PERSISTED)
                await self._transition_strict_state(
                    row,
                    "starting",
                    verification=reserved,
                )
                diagnostic.complete_if_active(WorkflowStartupStage.STARTING_STATE_PERSISTED)
                diagnostic.begin(WorkflowStartupStage.MANAGER_VALIDATION)
                with startup_diagnostic_scope(diagnostic):
                    await self._worker_manager.start_worker(
                        reserved.run_directory,
                        mode="start",
                        workspace_root=Path(reserved.context.manifest.workspace_root),
                        max_live_codex_jobs=reserved.context.manifest.max_live_codex_jobs,
                        strict_runtime=True,
                        strict_child_workflows=True,
                        codex_bridge_port=self._codex_bridge_port,
                    )
                diagnostic.complete_if_active(WorkflowStartupStage.MANAGER_VALIDATION)
            except WorkflowManagerError as error:
                diagnostic.fail(error, reason=WorkflowStartupFailureReason.WORKER_FAILED)
                await self._transition_strict_state(
                    row,
                    "failed_to_start",
                    verification=reserved,
                )
                append_lifecycle_event(
                    reserved.run_directory,
                    source="bridge",
                    event="request_start_failed",
                    run_id=row.run_id,
                    workflow_id=row.workflow_id,
                    state="failed_to_start",
                    reason_code="manager_start_failed",
                    exception_class=type(error).__name__,
                )
                failed_row = replace(row, state="failed_to_start")
                raise WorkflowStartFailed(
                    await self._snapshot_for_row(failed_row, forced_state="failed_to_start")
                ) from None
            except BaseException as error:
                diagnostic.fail(error)
                await asyncio.shield(
                    self._transition_strict_state(
                        row,
                        "needs_reconciliation",
                        verification=reserved,
                    )
                )
                append_lifecycle_event(
                    reserved.run_directory,
                    source="bridge",
                    event="request_start_failed",
                    run_id=row.run_id,
                    workflow_id=row.workflow_id,
                    state="needs_reconciliation",
                    reason_code="unexpected_start_failure",
                    exception_class=type(error).__name__,
                )
                raise WorkflowReconciliationRequired(
                    await self._snapshot_for_row(row, forced_state="needs_reconciliation")
                ) from None

            diagnostic.begin(WorkflowStartupStage.WORKER_READINESS_WAIT)
            try:
                with startup_diagnostic_scope(diagnostic):
                    inspection = await self._wait_for_worker_start(
                        row,
                        accept_starting_timeout=True,
                    )
            except BaseException as error:
                diagnostic.fail(error)
                raise
            if inspection.status in {"starting", "running", "succeeded", "failed"}:
                diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
                await self._transition_strict_state(
                    row,
                    inspection.status,
                    verification=reserved,
                    inspection=inspection,
                    expected_state="starting",
                )
                return await self._snapshot_for_row(row)
            if inspection.status == "failed_to_start":
                diagnostic.fail(None, reason=WorkflowStartupFailureReason.WORKER_FAILED)
                await self._transition_strict_state(
                    row,
                    "failed_to_start",
                    verification=reserved,
                    inspection=inspection,
                    expected_state="starting",
                )
                raise WorkflowStartFailed(
                    await self._snapshot_for_row(row, forced_state="failed_to_start")
                )
            diagnostic.fail(None, reason=WorkflowStartupFailureReason.READINESS_UNCONFIRMED)
            await self._transition_strict_state(
                row,
                "needs_reconciliation",
                verification=reserved,
                inspection=inspection,
                expected_state="starting",
            )
            raise WorkflowReconciliationRequired(
                await self._snapshot_for_row(row, forced_state="needs_reconciliation")
            )

    async def _admit_strict_saved_run(
        self,
        prepared: _PreparedStrictSavedRun,
        *,
        client_request_id: str,
    ) -> WorkflowSnapshot:
        missing = await asyncio.to_thread(missing_workflow_dependencies)
        if missing:
            raise WorkflowServiceUnavailable("workflow dependencies are unavailable")
        try:
            request_info = await asyncio.to_thread(
                StrictWorkflowRequestStore(self._state_root).inspect
            )
        except (StrictWorkflowRequestError, OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None

        await asyncio.to_thread(
            _assert_strict_admission_capacity,
            self._state_root,
            prepared.workspace_root,
            self._allowed_roots,
            promote_terminal_states=True,
            request_schema_version=request_info.user_version,
            worker_manager=self._worker_manager,
        )
        try:
            run_dir = Path(await asyncio.to_thread(self._worker_manager.create_run_directory))
            canonical_run_dir = _validated_run_directory(self._state_root, run_dir.name)
            if canonical_run_dir != run_dir.resolve(strict=True):
                raise WorkflowServiceUnavailable(
                    "workflow manager returned an invalid run directory"
                )
        except (OSError, WorkflowManagerError, WorkflowServiceUnavailable, ValueError):
            raise WorkflowServiceUnavailable(
                "workflow run directory could not be allocated"
            ) from None

        run_id = canonical_run_dir.name
        workflow_id = str(uuid.uuid4())
        created_at = datetime.now(UTC)
        normalized = StrictWorkflowInputNormalization(
            definition_id=prepared.definition_id,
            definition_revision=prepared.revision,
            normalized_input=copy.deepcopy(prepared.normalized_input),
            normalized_input_sha256=prepared.normalized_input_sha256,
        )
        binding = StrictWorkflowRunBindingInput(
            run_id=run_id,
            workflow_id=workflow_id,
            definition_id=prepared.definition_id,
            definition_revision=prepared.revision,
            contract_sha256=prepared.contract_sha256,
            binding_digest=prepared.binding_digest,
            normalized_input_sha256=prepared.normalized_input_sha256,
            created_at=created_at,
        )

        try:
            await asyncio.to_thread(
                StrictWorkflowVariableStore(canonical_run_dir).initialize_new_database,
                binding,
            )
            await asyncio.to_thread(
                StrictWorkflowSnapshotWriter(
                    self._state_root, self._allowed_roots
                ).prepare_snapshot,
                workflow_id=workflow_id,
                run_id=run_id,
                definition_id=prepared.definition_id,
                definition_revision=prepared.revision,
                workspace_root=prepared.workspace_root,
                normalized_input=normalized,
                created_at=created_at,
                derived_execution=prepared.derived_execution,
            )
            is_agent = classify_task_tree(prepared.definition, strict_contract=True).kind is (
                StrictTaskTreeKind.STRICT_AGENT
            )
            if is_agent:
                if not self._enable_strict_agent or prepared.max_live_codex_jobs != 1:
                    raise WorkflowServiceUnavailable("strict Agent execution is not available")
                verified_pre = await asyncio.to_thread(
                    StrictWorkflowSnapshotVerifier(
                        self._state_root, self._allowed_roots
                    ).verify_pre_reservation,
                    run_id,
                )
                manifest = verified_pre.manifest
                try:
                    _provider, registry, target_context = build_codex_agent_runtime(
                        port=self._codex_bridge_port,
                        allowed_roots=self._allowed_roots,
                        workspace_root=manifest.workspace_root,
                    )
                    validate_pinned_agent_definition(prepared.definition, registry)
                    binding_identity = checkpoint_identity_from_manifest(manifest)
                    AgentInvocationLedger.initialize_new_database(
                        canonical_run_dir,
                        binding_identity,
                        target_context,
                    )
                except Exception:
                    raise WorkflowServiceUnavailable(
                        "strict Agent target or ledger could not be initialized"
                    ) from None
            reserved = await asyncio.to_thread(
                _reserve_prepared_strict_run,
                self._state_root,
                run_id,
                client_request_id=client_request_id,
                allowed_roots=self._allowed_roots,
                admission_callback=_strict_admission_reservation_callback(
                    self._state_root,
                    prepared.workspace_root,
                    self._allowed_roots,
                    worker_manager=self._worker_manager,
                    requested_worktree=None,
                ),
            )
        except StrictWorkflowRequestAdmissionRejected as error:
            if error.unavailable:
                raise WorkflowServiceUnavailable(
                    "workflow admission state is unavailable"
                ) from None
            raise WorkflowConcurrencyConflict(
                "workflow workspace is already occupied",
                reason_code=error.reason_code,
            ) from None
        except Exception:
            try:
                existing = await asyncio.to_thread(
                    _find_request_base, self._state_root, client_request_id
                )
            except Exception:
                existing = None
            if existing is not None:
                if not await asyncio.to_thread(
                    _strict_request_candidate, self._state_root, existing.run_id
                ):
                    raise WorkflowRequestConflict(
                        "request ID is already bound to a different workflow mode"
                    ) from None
                if existing.request_digest != prepared.request_digest:
                    raise WorkflowRequestConflict(
                        "request ID is already bound to different workflow content"
                    ) from None
                try:
                    existing_verification = await asyncio.to_thread(
                        _verify_existing_strict_request,
                        self._state_root,
                        existing,
                        prepared,
                        self._allowed_roots,
                    )
                except (OSError, StrictReaderGateError, ValueError, WorkflowServiceUnavailable):
                    raise WorkflowReconciliationRequired(
                        _invalid_strict_snapshot(existing)
                    ) from None
                if existing_verification is None or not _verification_matches_prepared(
                    existing_verification, prepared, existing
                ):
                    raise WorkflowReconciliationRequired(
                        _invalid_strict_snapshot(existing)
                    ) from None
                existing_inspection = await asyncio.to_thread(
                    _inspect_run,
                    self._state_root,
                    existing,
                    allowed_roots=self._allowed_roots,
                    worker_status=self._worker_status_for_run(existing.run_id),
                )
                existing_snapshot = _snapshot_from_inspection(
                    existing, existing_inspection, state_root=self._state_root
                )
                if existing_snapshot.status == "needs_reconciliation":
                    raise WorkflowReconciliationRequired(existing_snapshot) from None
                return existing_snapshot
            raise WorkflowServiceUnavailable(
                "strict workflow snapshot could not be reserved"
            ) from None

        reservation = reserved.reservation
        row = _RequestRow(
            client_request_id=reservation.client_request_id,
            workflow_id=reservation.workflow_id,
            run_id=reservation.run_id,
            request_digest=reservation.request_digest,
            state=reservation.state,
            created_at=reservation.created_at,
            updated_at=reservation.created_at,
            saved_reference=_SavedWorkflowReference(
                definition_id=reservation.definition_id,
                revision=reservation.definition_revision,
                source_sha256=reservation.source_sha256,
                canonical_sha256="",
            ),
        )
        if not _verification_matches_prepared(reserved.verification, prepared, row):
            raise WorkflowReconciliationRequired(
                _strict_reconciliation_snapshot(row, reserved.verification)
            ) from None

        # This call is reached only after the new request row has been reserved.
        # Existing-run replay and worker restart paths never initialize PED here.
        task_list = prepared.definition.get("do")
        if type(task_list) is list and (
            not definition_has_d6_runtime_call(prepared.definition)
            or prepared.derived_execution is not None
        ):
            from .strict_executor import _initialize_execution_checkpoint_store_for_new_strict_run

            _initialize_execution_checkpoint_store_for_new_strict_run(
                canonical_run_dir,
                reserved.verification.manifest,
            )
            if prepared.derived_execution is not None:
                try:
                    from .execution_checkpoints import (
                        ExecutionCheckpointStore,
                        NodeInvocationIdentity,
                    )
                    from .strict_executor import _execution_checkpoint_binding

                    lineage_store = ExecutionCheckpointStore.open_existing(
                        canonical_run_dir,
                        _execution_checkpoint_binding(reserved.verification.manifest),
                    )
                    source = prepared.derived_execution["source"]
                    for reference in prepared.derived_execution["source_checkpoints"]:
                        raw_identity = reference["identity"]
                        source_identity = NodeInvocationIdentity(
                            execution_id=raw_identity["execution_id"],
                            definition_id=raw_identity["definition_id"],
                            definition_revision=raw_identity["definition_revision"],
                            node_pointer=raw_identity["node_pointer"],
                            iteration_vector=tuple(raw_identity["iteration_vector"]),
                            invocation_id=raw_identity["invocation_id"],
                            ordinal=raw_identity["ordinal"],
                            scope=raw_identity["scope"],
                        )
                        checkpoint_kinds: tuple[tuple[str, str], ...] = (
                            ("PRE", "pre_checkpoint_sha256"),
                            ("POST", "post_checkpoint_sha256"),
                        )
                        for kind_text, digest_name in checkpoint_kinds:
                            checkpoint_digest = reference.get(digest_name)
                            if checkpoint_digest is None:
                                continue
                            lineage_store.append_lineage(
                                source_run_id=source["run_id"],
                                source_binding_digest=source["binding_digest"],
                                source_checkpoint_identity=source_identity,
                                source_checkpoint_kind=("PRE" if kind_text == "PRE" else "POST"),
                                source_checkpoint_sha256=checkpoint_digest,
                            )
                except Exception:
                    raise WorkflowReconciliationRequired(
                        _strict_reconciliation_snapshot(row, reserved.verification)
                    ) from None

        append_lifecycle_event(
            canonical_run_dir,
            source="bridge",
            event="request_reserved",
            run_id=row.run_id,
            workflow_id=row.workflow_id,
            request_digest=row.request_digest,
        )
        _pin_execution_layout(
            self._state_root,
            execution_id=row.run_id,
            workflow_id=row.workflow_id,
            definition_id=prepared.definition_id,
            definition_revision=prepared.revision,
        )
        diagnostic = WorkflowStartupDiagnostic(
            row.workflow_id,
            row.run_id,
            canonical_run_dir,
        )
        if prepared.debug_options is not None:
            diagnostic.begin(WorkflowStartupStage.REQUEST_RESERVED)
            try:
                from .checkpoint_readers import checkpoint_binding

                root_binding = checkpoint_binding(reserved.verification.manifest)
                await asyncio.to_thread(
                    self._debug_control.initialize_run,
                    canonical_run_dir,
                    root_binding,
                    target_workflow_id=reserved.verification.manifest.workflow_id,
                    options=prepared.debug_options,
                )
            except Exception:
                diagnostic.fail(None, reason=WorkflowStartupFailureReason.EXCEPTION)
                await self._transition_strict_state(
                    row,
                    "failed_to_start",
                    verification=reserved.verification,
                )
                append_lifecycle_event(
                    canonical_run_dir,
                    source="bridge",
                    event="request_start_failed",
                    run_id=row.run_id,
                    workflow_id=row.workflow_id,
                    state="failed_to_start",
                    reason_code="debug_session_initialization_failed",
                    exception_class="WorkflowDebugControlError",
                )
                failed_row = replace(row, state="failed_to_start")
                raise WorkflowStartFailed(
                    await self._snapshot_for_row(
                        failed_row,
                        forced_state="failed_to_start",
                    )
                ) from None
        with startup_diagnostic_scope(diagnostic):
            diagnostic.begin(WorkflowStartupStage.REQUEST_RESERVED)
            diagnostic.complete_if_active(WorkflowStartupStage.REQUEST_RESERVED)
            try:
                diagnostic.begin(WorkflowStartupStage.STARTING_STATE_PERSISTED)
                await self._transition_strict_state(
                    row,
                    "starting",
                    verification=reserved.verification,
                )
                row = replace(row, state="starting")
                diagnostic.complete_if_active(WorkflowStartupStage.STARTING_STATE_PERSISTED)
                diagnostic.begin(WorkflowStartupStage.MANAGER_VALIDATION)
                await self._worker_manager.start_worker(
                    canonical_run_dir,
                    mode="start",
                    workspace_root=Path(prepared.workspace_root),
                    max_live_codex_jobs=prepared.max_live_codex_jobs,
                    strict_runtime=True,
                    codex_bridge_port=(
                        self._codex_bridge_port
                        if _definition_contains_codex_job(prepared.definition)
                        or _definition_contains_agent(prepared.definition)
                        else None
                    ),
                )
                diagnostic.begin(WorkflowStartupStage.WORKER_READINESS_WAIT)
                try:
                    inspection = await self._wait_for_worker_start(
                        row,
                        accept_starting_timeout=True,
                    )
                except BaseException as error:
                    diagnostic.fail(error)
                    raise
                startup_state = inspection.status
                if startup_state == "starting":
                    diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
                    return _snapshot_from_inspection(row, inspection, state_root=self._state_root)
                if startup_state in {"running", "succeeded", "failed", "failed_to_start"}:
                    if startup_state == "failed_to_start":
                        diagnostic.fail(None, reason=WorkflowStartupFailureReason.WORKER_FAILED)
                    else:
                        diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
                    await self._transition_strict_state(
                        row,
                        startup_state,
                        verification=reserved.verification,
                        inspection=inspection,
                        expected_state="starting",
                    )
                    return await self._snapshot_for_row(row)
                diagnostic.fail(None, reason=WorkflowStartupFailureReason.READINESS_UNCONFIRMED)
                await self._transition_strict_state(
                    row,
                    "needs_reconciliation",
                    verification=reserved.verification,
                    inspection=inspection,
                    expected_state="starting",
                )
                raise WorkflowReconciliationRequired(await self._snapshot_for_row(row))
            except WorkflowReconciliationRequired as error:
                diagnostic.fail(error)
                raise
            except BaseException as error:
                diagnostic.fail(error)
                try:
                    await asyncio.shield(
                        self._transition_strict_state(
                            row,
                            "needs_reconciliation",
                            verification=reserved.verification,
                        )
                    )
                except Exception:
                    pass
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise WorkflowReconciliationRequired(
                    _strict_reconciliation_snapshot(row, reserved.verification)
                ) from None

    async def _transition_strict_state(
        self,
        row: _RequestRow,
        state: str,
        *,
        verification: Any,
        inspection: _RunInspection | None = None,
        expected_state: str | None = None,
    ) -> None:
        try:
            await self._transition_request_row(
                row,
                state,
                require_binding=True,
                inspection=inspection,
                expected_state=expected_state,
            )
        except WorkflowConcurrencyConflict:
            raise
        except (StrictWorkflowRequestError, OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable(
                "strict workflow lifecycle state is unavailable"
            ) from None

    async def _on_worker_lifecycle(self, event: _WorkerLifecycleEvent) -> None:
        if event.phase == "recovering":
            await self._activate_recovered_worker(event)
        else:
            await self._sync_worker_exit(event)

    async def _activate_recovered_worker(self, event: _WorkerLifecycleEvent) -> None:
        try:
            row, version = await asyncio.to_thread(
                _find_request_lifecycle_by_run_id, self._state_root, event.run_id
            )
            if row is None:
                return
            if event.workflow_id != row.workflow_id or (
                event.request_digest is not None and event.request_digest != row.request_digest
            ):
                raise WorkflowManagerError("workflow recovery identity does not match")
            strict_run = event.run_format_version in {2, 3}
            if strict_run and (not event.strict_run_verified or version not in {1, 2}):
                raise WorkflowManagerError("workflow recovery snapshot is not verified")
            activated = await self._transition_request_row(
                row,
                "starting",
                require_binding=strict_run,
                allow_terminal_reactivation=True,
                refresh_generation=True,
            )
            if not activated:
                raise WorkflowManagerError("workflow recovery request generation changed")
        except WorkflowConcurrencyConflict as error:
            raise WorkflowManagerError("workflow recovery state changed") from error
        except (StrictWorkflowRequestError, OSError, sqlite3.Error, ValueError):
            raise WorkflowManagerError("workflow recovery request state is unavailable") from None

    async def _sync_worker_exit(self, event: _WorkerLifecycleEvent) -> None:
        row, version = await asyncio.to_thread(
            _find_request_lifecycle_by_run_id, self._state_root, event.run_id
        )
        if row is None or version not in {0, 1, 2}:
            return
        if event.workflow_id != row.workflow_id or (
            event.request_digest is not None and event.request_digest != row.request_digest
        ):
            return
        worker_status = WorkflowWorkerStatus(
            run_id=event.run_id,
            state=event.state,
            pid=event.pid,
            returncode=event.returncode,
            workflow_id=event.workflow_id,
            launch_id=event.launch_id,
        )
        inspection = await asyncio.to_thread(
            _inspect_run,
            self._state_root,
            row,
            allowed_roots=self._allowed_roots,
            worker_status=worker_status,
        )
        if inspection.status not in _TERMINAL_STATES:
            return
        manager_sync = getattr(self._worker_manager, "sync_if_current_exit", None)
        if not callable(manager_sync):
            return

        terminal_projection_promoted = False

        async def commit_terminal_projection() -> None:
            nonlocal terminal_projection_promoted
            write_task = asyncio.create_task(
                asyncio.to_thread(
                    _promote_inspected_terminal_state,
                    self._state_root,
                    row,
                    inspection,
                    expected_user_version=version,
                )
            )
            terminal_projection_promoted = await self._await_lifecycle_write(write_task)

        promoted = await manager_sync(event, commit_terminal_projection)
        if not promoted or not terminal_projection_promoted:
            return
        publisher = self._terminal_publisher
        if publisher is None:
            return
        from .monitoring import _codex_state, workflow_thread_id, workflow_turn_id

        snapshot = _snapshot_from_inspection(row, inspection, state_root=self._state_root)
        event_status = _codex_state(snapshot.status, snapshot.business_status)
        if event_status not in {"completed", "failed", "interrupted"}:
            return
        try:
            publisher(
                workflow_thread_id(snapshot.workflow_id),
                workflow_turn_id(snapshot.run_id),
                event_status,
            )
        except Exception:
            return

    async def _transition_request_row(
        self,
        row: _RequestRow,
        state: str,
        *,
        require_binding: bool,
        inspection: _RunInspection | None = None,
        expected_state: str | None = None,
        allow_terminal_reactivation: bool = False,
        refresh_generation: bool = False,
        reason_code: str | None = None,
    ) -> bool:
        if inspection is not None:
            if inspection.status != state or not await self._worker_generation_is_current(
                inspection, row.run_id
            ):
                return False
        current, version = await asyncio.to_thread(
            _find_request_lifecycle_by_run_id, self._state_root, row.run_id
        )
        if current is None or not _same_request_identity(row, current):
            raise WorkflowServiceUnavailable("workflow request identity is unavailable")
        if version not in {0, 1, 2}:
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable")
        if inspection is not None and inspection._request_generation != _request_row_generation(
            current
        ):
            return False
        if expected_state is not None and current.state != expected_state:
            return False
        if current.state in _TERMINAL_STATES and not allow_terminal_reactivation:
            return False
        if state in _TERMINAL_STATES and inspection is None and state != "failed_to_start":
            return False
        if require_binding and version not in {1, 2}:
            raise WorkflowServiceUnavailable("strict workflow binding is unavailable")
        if inspection is not None and inspection.status in _TERMINAL_STATES:
            write_task = asyncio.create_task(
                asyncio.to_thread(
                    _promote_inspected_terminal_state,
                    self._state_root,
                    current,
                    inspection,
                    expected_user_version=version,
                )
            )
            try:
                return await self._await_lifecycle_write(write_task)
            except WorkflowConcurrencyConflict:
                return False

        binding: StrictWorkflowRequestReservation | None = None
        if require_binding:
            binding = await asyncio.to_thread(
                StrictWorkflowRequestStore(self._state_root).read_binding,
                row.run_id,
            )
            if binding is None or binding.state != current.state:
                return False
        write_task = asyncio.create_task(
            asyncio.to_thread(
                transition_request_state_cas,
                self._state_root,
                client_request_id=current.client_request_id,
                workflow_id=current.workflow_id,
                run_id=current.run_id,
                request_digest=current.request_digest,
                created_at=current.created_at,
                observed_state=current.state,
                observed_updated_at=current.updated_at,
                target_state=state,
                expected_user_version=version,
                expected_binding=binding,
                allow_terminal_reactivation=allow_terminal_reactivation,
                refresh_generation=refresh_generation,
            )
        )

        def log_state_change() -> None:
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="workflow_state_changed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                previous_state=current.state,
                state=state,
                reason_code=reason_code,
            )

        try:
            changed = await self._await_lifecycle_write(
                write_task,
                on_commit=log_state_change if current.state != state else None,
            )
        except StrictWorkflowRequestConflict:
            return False
        return changed

    async def _await_lifecycle_write(
        self,
        task: asyncio.Task[bool | None],
        *,
        on_commit: Callable[[], None] | None = None,
    ) -> bool:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            result = await task
            if result and on_commit is not None:
                await asyncio.to_thread(on_commit)
            raise
        if result and on_commit is not None:
            await asyncio.to_thread(on_commit)
        return bool(result)

    async def _worker_generation_is_current(
        self,
        inspection: _RunInspection,
        run_id: str,
    ) -> bool:
        expected = inspection._worker_generation
        current = self._worker_status_for_run(run_id)
        return expected == _worker_generation(current)

    async def _start_reserved_workflow(
        self,
        row: _RequestRow,
        prepared: _PreparedRequest,
        diagnostic: WorkflowStartupDiagnostic,
    ) -> WorkflowSnapshot:
        starting_state_persisted = False
        try:
            if prepared.saved_reference is not None:
                _pin_execution_layout(
                    self._state_root,
                    execution_id=row.run_id,
                    workflow_id=row.workflow_id,
                    definition_id=prepared.saved_reference.definition_id,
                    definition_revision=prepared.saved_reference.revision,
                )
            diagnostic.begin(WorkflowStartupStage.STARTING_STATE_PERSISTED)
            await self._transition_state(
                row.run_id,
                "starting",
                previous_state=row.state,
                workflow_id=row.workflow_id,
            )
            starting_state_persisted = True
            diagnostic.complete_if_active(WorkflowStartupStage.STARTING_STATE_PERSISTED)
            diagnostic.begin(WorkflowStartupStage.MANAGER_VALIDATION)
            if prepared.max_live_codex_jobs > 1:
                await self._worker_manager.start_worker(
                    self._run_directory(row.run_id),
                    mode="start",
                    workspace_root=Path(prepared.workspace_root),
                    max_live_codex_jobs=prepared.max_live_codex_jobs,
                )
            else:
                await self._worker_manager.start_worker(
                    self._run_directory(row.run_id),
                    mode="start",
                    workspace_root=Path(prepared.workspace_root),
                )
            diagnostic.complete_if_active(WorkflowStartupStage.MANAGER_VALIDATION)
        except WorkflowStartFailed as error:
            diagnostic.fail(error)
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_start_failed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                state=error.snapshot.status,
                reason_code="manager_start_failed",
                exception_class=type(error).__name__,
            )
            raise
        except WorkflowManagerError as error:
            diagnostic.fail(error)
            await self._transition_state(
                row.run_id,
                "failed_to_start",
                previous_state="starting",
                workflow_id=row.workflow_id,
                reason_code="manager_start_failed",
            )
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_start_failed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                state="failed_to_start",
                reason_code="manager_start_failed",
                exception_class=type(error).__name__,
            )
            raise WorkflowStartFailed(
                await self._snapshot_for_row(row, forced_state="failed_to_start")
            ) from None
        except asyncio.CancelledError as error:
            diagnostic.fail(error)
            await asyncio.shield(
                self._transition_state(
                    row.run_id,
                    "needs_reconciliation",
                    previous_state=("starting" if starting_state_persisted else None),
                    workflow_id=row.workflow_id,
                    reason_code="request_start_cancelled",
                )
            )
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_start_failed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                state="needs_reconciliation",
                reason_code="request_start_cancelled",
                exception_class=type(error).__name__,
            )
            raise
        except BaseException as error:
            diagnostic.fail(error)
            await self._transition_state(
                row.run_id,
                "needs_reconciliation",
                previous_state=("starting" if starting_state_persisted else None),
                workflow_id=row.workflow_id,
                reason_code="unexpected_start_failure",
            )
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_start_failed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                state="needs_reconciliation",
                reason_code="unexpected_start_failure",
                exception_class=type(error).__name__,
            )
            raise WorkflowReconciliationRequired(
                await self._snapshot_for_row(row, forced_state="needs_reconciliation")
            ) from None

        diagnostic.begin(WorkflowStartupStage.WORKER_READINESS_WAIT)
        try:
            inspection = await self._wait_for_worker_start(row)
            startup_state = inspection.status
        except BaseException as error:
            diagnostic.fail(error)
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_start_failed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                state="starting",
                reason_code="readiness_wait_failed",
                exception_class=type(error).__name__,
            )
            raise
        if startup_state == "running":
            diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
            await self._transition_state(
                row.run_id,
                "running",
                previous_state="starting",
                workflow_id=row.workflow_id,
                inspection=inspection,
            )
            return await self._snapshot_for_row(row)
        if startup_state in {"succeeded", "failed"}:
            diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
            await self._transition_state(
                row.run_id,
                startup_state,
                previous_state="starting",
                workflow_id=row.workflow_id,
                inspection=inspection,
            )
            return await self._snapshot_for_row(row)
        if startup_state == "failed_to_start":
            diagnostic.fail(None, reason=WorkflowStartupFailureReason.WORKER_FAILED)
            await self._transition_state(
                row.run_id,
                "failed_to_start",
                previous_state="starting",
                workflow_id=row.workflow_id,
                reason_code="worker_failed_before_ready",
                inspection=inspection,
            )
            append_lifecycle_event(
                self._run_directory(row.run_id),
                source="bridge",
                event="request_start_failed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                state="failed_to_start",
                reason_code="worker_failed_before_ready",
            )
            raise WorkflowStartFailed(
                await self._snapshot_for_row(row, forced_state="failed_to_start")
            )
        diagnostic.fail(None, reason=WorkflowStartupFailureReason.READINESS_UNCONFIRMED)
        await self._transition_state(
            row.run_id,
            "needs_reconciliation",
            previous_state="starting",
            workflow_id=row.workflow_id,
            reason_code="readiness_unconfirmed",
            inspection=inspection,
        )
        append_lifecycle_event(
            self._run_directory(row.run_id),
            source="bridge",
            event="request_start_failed",
            run_id=row.run_id,
            workflow_id=row.workflow_id,
            state="needs_reconciliation",
            reason_code="readiness_unconfirmed",
        )
        raise WorkflowReconciliationRequired(
            await self._snapshot_for_row(row, forced_state="needs_reconciliation")
        )

    async def list_workflows(
        self,
        *,
        limit: int = 50,
        definition_id: str | None = None,
        revision: int | None = None,
        unassigned: bool = False,
    ) -> list[WorkflowSnapshot]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise WorkflowRequestError("workflow list limit must be between 1 and 100")
        definition_filter = _definition_history_filter(definition_id, revision)
        if type(unassigned) is not bool or (unassigned and definition_filter is not None):
            raise WorkflowRequestError("workflow history filter is invalid")
        try:
            return await asyncio.to_thread(
                _list_workflows,
                self._state_root,
                limit,
                allowed_roots=self._allowed_roots,
                worker_manager=self._worker_manager,
                definition_id=None if definition_filter is None else definition_filter[0],
                revision=None if definition_filter is None else definition_filter[1],
                unassigned=unassigned,
            )
        except WorkflowServiceUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None

    async def list_running_workflows(
        self, *, limit: int = _MAX_RUNNING_WORKFLOW_CANDIDATES + 1
    ) -> list[WorkflowSnapshot]:
        """Verify active and unresolved candidates directly from the request ledger."""
        if type(limit) is not int or not 1 <= limit <= _MAX_RUNNING_WORKFLOW_CANDIDATES + 1:
            raise WorkflowRequestError("running workflow limit is invalid")
        try:
            return await asyncio.to_thread(
                _list_running_workflows,
                self._state_root,
                limit,
                allowed_roots=self._allowed_roots,
                worker_manager=self._worker_manager,
            )
        except WorkflowServiceUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None

    async def list_workflow_summaries(
        self,
        *,
        limit: int = 50,
        definition_id: str | None = None,
        revision: int | None = None,
        unassigned: bool = False,
    ) -> list[WorkflowListSummary]:
        """Return light list headers, reusing current status and scheduling bounded enrichment."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise WorkflowRequestError("workflow summary limit must be between 1 and 50")
        definition_filter = _definition_history_filter(definition_id, revision)
        if type(unassigned) is not bool or (unassigned and definition_filter is not None):
            raise WorkflowRequestError("workflow history filter is invalid")

        def list_reader(state_root: Path, page_limit: int) -> list[WorkflowListSummary]:
            if definition_filter is not None:
                return _list_workflow_summaries(
                    state_root,
                    page_limit,
                    definition_id=definition_filter[0],
                    revision=definition_filter[1],
                )
            if unassigned:
                return _list_workflow_summaries(state_root, page_limit, unassigned=True)
            return _list_workflow_summaries(state_root, page_limit)

        try:
            return await self._workflow_summary_status_projection.project(
                limit=limit,
                list_reader=list_reader,
                signature_reader=_workflow_summary_evidence_signatures,
                version_builder=_workflow_status_version,
            )
        except WorkflowServiceUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None

    async def get_workflow(self, workflow_id: str) -> WorkflowSnapshot:
        normalized = _normalize_workflow_id(workflow_id)
        try:
            row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if row is None:
                raise WorkflowNotFoundError("workflow was not found")
            return await asyncio.to_thread(
                _snapshot,
                self._state_root,
                row,
                allowed_roots=self._allowed_roots,
                worker_status=self._worker_status_for_run(row.run_id),
            )
        except WorkflowNotFoundError:
            raise
        except WorkflowServiceUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow state is unavailable") from None

    async def get_workflow_detail_snapshot(self, workflow_id: str) -> WorkflowSnapshot:
        """Read detail and attach a version only across a stable ledger/evidence read."""
        normalized = _normalize_workflow_id(workflow_id)
        try:
            row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if row is None:
                raise WorkflowNotFoundError("workflow was not found")
            signature = await asyncio.to_thread(
                _workflow_summary_evidence_signature,
                self._state_root,
                row.run_id,
            )
            snapshot = await asyncio.to_thread(
                _snapshot,
                self._state_root,
                row,
                allowed_roots=self._allowed_roots,
                worker_status=self._worker_status_for_run(row.run_id),
            )
            latest_row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            latest_signature = await asyncio.to_thread(
                _workflow_summary_evidence_signature,
                self._state_root,
                row.run_id,
            )
            if (
                signature is not None
                and latest_signature == signature
                and _same_workflow_ledger_version(row, latest_row)
                and snapshot.status not in {"unknown", "needs_reconciliation"}
            ):
                snapshot = replace(
                    snapshot,
                    status_version=_workflow_status_version(
                        row.workflow_id,
                        row.run_id,
                        row.updated_at,
                        row.request_digest,
                        signature,
                    ),
                )
            return snapshot
        except WorkflowNotFoundError:
            raise
        except WorkflowServiceUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow state is unavailable") from None

    async def _cache_unverified_summary_candidate(
        self,
        candidate: _WorkflowSummaryCandidate,
        observed_snapshot: WorkflowSnapshot | None = None,
    ) -> None:
        row = await asyncio.to_thread(_find_workflow, self._state_root, candidate.workflow_id)
        if row is None or not _candidate_matches_row(candidate, row):
            return
        signature = await asyncio.to_thread(
            _workflow_summary_evidence_signature,
            self._state_root,
            candidate.run_id,
        )
        if signature != candidate.evidence_signature:
            return
        latest_row = await asyncio.to_thread(
            _find_workflow, self._state_root, candidate.workflow_id
        )
        if latest_row is None or not _candidate_matches_row(candidate, latest_row):
            return
        latest_signature = await asyncio.to_thread(
            _workflow_summary_evidence_signature,
            self._state_root,
            candidate.run_id,
        )
        if latest_signature != signature or latest_signature != candidate.evidence_signature:
            return
        cached = self._workflow_monitoring_cache.get(candidate.workflow_id)
        cached_matches = bool(
            signature is not None
            and cached is not None
            and cached.run_id == row.run_id
            and cached.updated_at == row.updated_at
            and cached.ledger_identity == row.request_digest
            and cached.evidence_signature == signature
        )
        if cached_matches and cached is not None:
            if cached.snapshot.status not in {"unknown", "needs_reconciliation"}:
                return
            snapshot = cached.snapshot
            tasks = cached.tasks
        else:
            snapshot = (
                observed_snapshot
                if observed_snapshot is not None
                and observed_snapshot.status in {"unknown", "needs_reconciliation"}
                else WorkflowSnapshot(
                    workflow_id=candidate.workflow_id,
                    run_id=candidate.run_id,
                    status="unknown",
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    worker_state="unknown",
                    terminal=False,
                )
            )
            tasks = {}
        self._store_workflow_monitoring_cache(
            row,
            signature,
            snapshot,
            tasks,
        )

    def _store_workflow_monitoring_cache(
        self,
        row: _RequestRow,
        signature: tuple[object, ...] | None,
        snapshot: WorkflowSnapshot,
        tasks: dict[str, Any],
    ) -> None:
        if (
            row.workflow_id not in self._workflow_monitoring_cache
            and len(self._workflow_monitoring_cache) >= _MAX_WORKFLOW_MONITORING_CACHE_ENTRIES
        ):
            self._workflow_monitoring_cache.pop(next(iter(self._workflow_monitoring_cache)))
        now = time.monotonic()
        self._workflow_monitoring_cache[row.workflow_id] = _WorkflowMonitoringCacheEntry(
            run_id=row.run_id,
            updated_at=row.updated_at,
            ledger_identity=row.request_digest,
            evidence_signature=signature,
            expires_at=now + _WORKFLOW_MONITORING_CACHE_TTL_SECONDS,
            summary_retry_after=(
                now + _WORKFLOW_SUMMARY_UNVERIFIED_RETRY_SECONDS
                if (signature is None or snapshot.status in {"unknown", "needs_reconciliation"})
                else 0.0
            ),
            snapshot=snapshot,
            tasks=tasks,
        )

    async def get_result(self, workflow_id: str) -> WorkflowResultSnapshot:
        normalized = _normalize_workflow_id(workflow_id)
        try:
            row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if row is None:
                raise WorkflowNotFoundError("workflow was not found")
            inspection = await asyncio.to_thread(
                _inspect_run,
                self._state_root,
                row,
                allowed_roots=self._allowed_roots,
                worker_status=self._worker_status_for_run(row.run_id),
            )
            snapshot = _snapshot_from_inspection(row, inspection, state_root=self._state_root)
            return WorkflowResultSnapshot(snapshot, inspection.result)
        except WorkflowNotFoundError:
            raise
        except WorkflowServiceUnavailable:
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow result is unavailable") from None

    async def get_workflow_tasks(
        self, workflow_id: str, *, projection_version: int = 1
    ) -> dict[str, Any]:
        _validate_task_projection_version(projection_version)
        normalized = _normalize_workflow_id(workflow_id)
        try:
            row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if row is None:
                raise WorkflowNotFoundError("workflow was not found")
            inspection_kwargs: dict[str, Any] = {
                "allowed_roots": self._allowed_roots,
                "worker_status": self._worker_status_for_run(row.run_id),
            }
            if projection_version == 2:
                inspection_kwargs["include_execution_evidence"] = True
            inspection = await asyncio.to_thread(
                _inspect_run, self._state_root, row, **inspection_kwargs
            )
            from .task_projection import project_workflow_tasks

            projection_kwargs: dict[str, Any] = {"allowed_roots": self._allowed_roots}
            if projection_version == 2:
                projection_kwargs["projection_version"] = 2
            return await asyncio.to_thread(
                project_workflow_tasks,
                self._state_root,
                row,
                inspection,
                **projection_kwargs,
            )
        except (WorkflowNotFoundError, WorkflowServiceUnavailable):
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow task projection is unavailable") from None

    async def get_workflow_monitoring_snapshot(
        self, workflow_id: str
    ) -> tuple[WorkflowSnapshot, dict[str, Any]]:
        """Build one current root snapshot and its bounded v2 observation projection."""
        normalized = _normalize_workflow_id(workflow_id)
        try:
            row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if row is None:
                raise WorkflowNotFoundError("workflow was not found")
            run_directory = self._run_directory(row.run_id)
            signature = await asyncio.to_thread(
                _workflow_monitoring_evidence_signature, run_directory
            )
            now = time.monotonic()
            cached = self._workflow_monitoring_cache.get(normalized)
            if (
                signature is not None
                and cached is not None
                and cached.run_id == row.run_id
                and cached.updated_at == row.updated_at
                and cached.ledger_identity == row.request_digest
                and cached.evidence_signature == signature
                and now < cached.expires_at
                and cached.snapshot.status not in {"needs_reconciliation", "unknown"}
            ):
                return cached.snapshot, cached.tasks
            inspection = await asyncio.to_thread(
                _inspect_run,
                self._state_root,
                row,
                allowed_roots=self._allowed_roots,
                worker_status=self._worker_status_for_run(row.run_id),
                include_execution_evidence=True,
            )
            from .task_projection import project_workflow_tasks

            tasks = await asyncio.to_thread(
                project_workflow_tasks,
                self._state_root,
                row,
                inspection,
                allowed_roots=self._allowed_roots,
                projection_version=2,
            )
            snapshot = _snapshot_from_inspection(row, inspection, state_root=self._state_root)
            if signature is not None:
                after_signature = await asyncio.to_thread(
                    _workflow_monitoring_evidence_signature, run_directory
                )
                latest_row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
                if after_signature == signature and _same_workflow_ledger_version(row, latest_row):
                    if snapshot.status not in {"needs_reconciliation", "unknown"}:
                        candidates = _workflow_child_turns_from_projection(snapshot, tasks)
                        if candidates:
                            try:
                                await asyncio.to_thread(
                                    _record_workflow_child_origins,
                                    self._state_root,
                                    candidates,
                                )
                            except (OSError, sqlite3.Error, ValueError):
                                pass
                    self._store_workflow_monitoring_cache(row, signature, snapshot, tasks)
            return snapshot, tasks
        except (WorkflowNotFoundError, WorkflowServiceUnavailable):
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow monitor is unavailable") from None

    def cached_workflow_child_turns(self) -> tuple[tuple[str, str, str, str, str, str], ...]:
        """Return exact child turn identities from already verified, unexpired projections."""
        now = time.monotonic()
        candidates: list[tuple[str, str, str, str, str, str]] = []
        for cache_workflow_id, cached in self._workflow_monitoring_cache.items():
            snapshot = cached.snapshot
            workflow_id = snapshot.workflow_id
            run_id = snapshot.run_id
            if (
                now >= cached.expires_at
                or cache_workflow_id != workflow_id
                or cached.run_id != run_id
                or type(workflow_id) is not str
                or not workflow_id
                or type(run_id) is not str
                or not run_id
            ):
                continue
            candidates.extend(_workflow_child_turns_from_projection(snapshot, cached.tasks))
        return tuple(candidates)

    async def lookup_workflow_child_origins(
        self, pairs: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], WorkflowChildOrigin | None]:
        """Batch read exact child origins from the bounded central index."""
        try:
            return await asyncio.to_thread(
                _lookup_workflow_child_origins,
                self._state_root,
                pairs,
            )
        except (OSError, sqlite3.Error, ValueError):
            return {}

    async def get_workflow_task_events(
        self,
        workflow_id: str,
        *,
        after_id: int = 0,
        limit: int = 100,
        projection_version: int = 1,
    ) -> dict[str, Any]:
        _validate_task_projection_version(projection_version)
        if type(after_id) is not int or not 0 <= after_id <= 2**63 - 1:
            raise WorkflowRequestError("after_id must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise WorkflowRequestError("event limit must be an integer from 1 to 100")
        normalized = _normalize_workflow_id(workflow_id)
        try:
            row = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if row is None:
                raise WorkflowNotFoundError("workflow was not found")
            inspection_kwargs: dict[str, Any] = {
                "allowed_roots": self._allowed_roots,
                "worker_status": self._worker_status_for_run(row.run_id),
            }
            if projection_version == 2:
                inspection_kwargs["include_execution_evidence"] = True
            inspection = await asyncio.to_thread(
                _inspect_run, self._state_root, row, **inspection_kwargs
            )
            from .task_projection import project_workflow_task_events

            projection_kwargs: dict[str, Any] = {
                "after_id": after_id,
                "limit": limit,
                "allowed_roots": self._allowed_roots,
            }
            if projection_version == 2:
                projection_kwargs["projection_version"] = 2
            return await asyncio.to_thread(
                project_workflow_task_events,
                self._state_root,
                row,
                inspection,
                **projection_kwargs,
            )
        except (WorkflowNotFoundError, WorkflowServiceUnavailable):
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("workflow task events are unavailable") from None

    async def list_agent_invocations(
        self,
        workflow_id: str,
        *,
        limit: int = 50,
        after: tuple[int, str] | None = None,
    ) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise WorkflowRequestError("Agent invocation limit is invalid")
        normalized = _normalize_workflow_id(workflow_id)
        try:
            lookup = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if lookup is None:
                raise WorkflowNotFoundError("workflow was not found")
            row, ledger, inspection = await asyncio.to_thread(
                _open_readonly_agent_ledger_for_workflow,
                self._state_root,
                self._allowed_roots,
                normalized,
                worker_status=self._worker_status_for_run(lookup.run_id),
            )
            snapshot = _snapshot_from_inspection(row, inspection, state_root=self._state_root)
            if inspection.status == "needs_reconciliation":
                raise WorkflowReconciliationRequired(snapshot)
            if ledger is None:
                verified_records = inspection._d6_agent_invocations
                if verified_records is None:
                    raise WorkflowNotFoundError(
                        "Agent invocations are not available for this workflow"
                    )
                records = _page_verified_agent_invocations(verified_records, limit, after)
            else:
                records = await asyncio.to_thread(ledger.list_invocations, limit=limit, after=after)
            return {
                "invocations": [_agent_invocation_json(record) for record in records],
                "limit": limit,
                "next_after": (
                    (records[-1].created_ms, records[-1].invocation_id)
                    if len(records) == limit and records
                    else None
                ),
            }
        except (WorkflowNotFoundError, WorkflowReconciliationRequired, WorkflowRequestError):
            raise
        except (OSError, sqlite3.Error, ValueError, AgentLedgerIntegrityError):
            raise WorkflowServiceUnavailable("Agent invocation ledger is unavailable") from None

    async def get_agent_invocation(self, workflow_id: str, invocation_id: str) -> dict[str, Any]:
        if type(invocation_id) is not str or re.fullmatch(r"[0-9a-f]{64}", invocation_id) is None:
            raise WorkflowRequestError("Agent invocation ID is invalid")
        normalized = _normalize_workflow_id(workflow_id)
        try:
            lookup = await asyncio.to_thread(_find_workflow, self._state_root, normalized)
            if lookup is None:
                raise WorkflowNotFoundError("workflow was not found")
            row, ledger, inspection = await asyncio.to_thread(
                _open_readonly_agent_ledger_for_workflow,
                self._state_root,
                self._allowed_roots,
                normalized,
                worker_status=self._worker_status_for_run(lookup.run_id),
            )
            snapshot = _snapshot_from_inspection(row, inspection, state_root=self._state_root)
            if inspection.status == "needs_reconciliation":
                raise WorkflowReconciliationRequired(snapshot)
            if ledger is None:
                verified_records = inspection._d6_agent_invocations
                if verified_records is None:
                    raise WorkflowNotFoundError(
                        "Agent invocations are not available for this workflow"
                    )
                record = next(
                    (item for item in verified_records if item.invocation_id == invocation_id),
                    None,
                )
                if record is None:
                    raise WorkflowNotFoundError("Agent invocation was not found")
            else:
                record = await asyncio.to_thread(ledger.get_invocation, invocation_id)
            return _agent_invocation_json(record, include_digest=True)
        except (WorkflowNotFoundError, WorkflowReconciliationRequired, WorkflowRequestError):
            raise
        except AgentLedgerIntegrityError as error:
            if "missing" in str(error).casefold():
                raise WorkflowNotFoundError("Agent invocation was not found") from None
            raise WorkflowServiceUnavailable("Agent invocation ledger is unavailable") from None
        except (OSError, sqlite3.Error, ValueError):
            raise WorkflowServiceUnavailable("Agent invocation ledger is unavailable") from None

    async def _replay(self, row: _RequestRow, request_digest: str) -> WorkflowSnapshot:
        if row.request_digest != request_digest:
            raise WorkflowRequestConflict(
                "request ID is already bound to different workflow content"
            )
        replay_reason = (
            "queued_replay_failed_to_start" if row.state == "queued" else "same_request_id"
        )
        append_lifecycle_event(
            self._run_directory(row.run_id),
            source="bridge",
            event="request_replayed",
            run_id=row.run_id,
            workflow_id=row.workflow_id,
            request_digest=request_digest,
            state=row.state,
            reason_code=replay_reason,
        )
        if row.state == "queued":
            await self._transition_state(
                row.run_id,
                "failed_to_start",
                previous_state="queued",
                workflow_id=row.workflow_id,
                reason_code="queued_replay_failed_to_start",
            )
            return await self._snapshot_for_row(row, forced_state="failed_to_start")
        return await self._snapshot_for_row(row)

    async def _wait_for_worker_start(
        self,
        row: _RequestRow,
        *,
        accept_starting_timeout: bool = False,
    ) -> _RunInspection:
        diagnostic = current_startup_diagnostic()
        started_at = time.monotonic()
        deadline = started_at + _WORKER_START_TIMEOUT_SECONDS
        observed_worker: WorkflowWorkerStatus | None = None
        observed_row: _RequestRow | None = None
        last_inspection: _RunInspection | None = None
        while True:
            worker_status = self._worker_status_for_run(row.run_id)
            try:
                current_row, version = await asyncio.to_thread(
                    _find_request_lifecycle_by_run_id,
                    self._state_root,
                    row.run_id,
                )
                if (
                    current_row is None
                    or version not in {0, 1, 2}
                    or not _same_request_identity(row, current_row)
                ):
                    raise WorkflowServiceUnavailable("workflow request identity is unavailable")
                inspection = await asyncio.to_thread(
                    _inspect_run,
                    self._state_root,
                    current_row,
                    allowed_roots=self._allowed_roots,
                    worker_status=worker_status,
                )
                inspection = replace(
                    inspection,
                    _worker_generation=_worker_generation(worker_status),
                    _request_generation=_request_row_generation(current_row),
                )
            except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable) as error:
                if diagnostic is not None:
                    diagnostic.fail(
                        error,
                        reason=WorkflowStartupFailureReason.READINESS_INSPECTION_FAILED,
                    )
                return _RunInspection(
                    "needs_reconciliation", "unknown", None, None, None, row.updated_at
                )
            observed_worker = worker_status
            observed_row = current_row
            last_inspection = inspection
            if inspection.status in {"running", "succeeded", "failed", "failed_to_start"}:
                return inspection
            if inspection.status == "needs_reconciliation" and inspection.worker_state == "failed":
                if diagnostic is not None:
                    diagnostic.fail(None, reason=WorkflowStartupFailureReason.WORKER_FAILED)
                return inspection
            if time.monotonic() >= deadline:
                if observed_row is None or last_inspection is None:
                    return _RunInspection(
                        "needs_reconciliation", "unknown", None, None, None, row.updated_at
                    )
                return await self._final_worker_start_inspection(
                    row,
                    observed_row=observed_row,
                    observed_worker=observed_worker,
                    last_inspection=last_inspection,
                    accept_starting_timeout=accept_starting_timeout,
                    diagnostic=diagnostic,
                    started_at=started_at,
                )
            await asyncio.sleep(0.05)

    async def _final_worker_start_inspection(
        self,
        row: _RequestRow,
        *,
        observed_row: _RequestRow,
        observed_worker: WorkflowWorkerStatus | None,
        last_inspection: _RunInspection,
        accept_starting_timeout: bool,
        diagnostic: WorkflowStartupDiagnostic | None,
        started_at: float,
    ) -> _RunInspection:
        final_worker = self._worker_status_for_run(row.run_id)
        same_launch = (
            _same_worker_launch_generation(observed_worker, final_worker)
            and final_worker is not None
            and final_worker.workflow_id == row.workflow_id
        )
        try:
            final_row, version = await asyncio.to_thread(
                _find_request_lifecycle_by_run_id,
                self._state_root,
                row.run_id,
            )
        except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
            final_row, version = None, -1

        final_inspection: _RunInspection | None = None
        if (
            same_launch
            and final_worker is not None
            and final_row is not None
            and version in {0, 1, 2}
            and _same_request_identity(row, final_row)
        ):
            try:
                final_inspection = await asyncio.to_thread(
                    _inspect_run,
                    self._state_root,
                    final_row,
                    allowed_roots=self._allowed_roots,
                    worker_status=final_worker,
                )
            except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
                final_inspection = None
            if final_inspection is not None:
                final_inspection = replace(
                    final_inspection,
                    _worker_generation=_worker_generation(final_worker),
                    _request_generation=_request_row_generation(final_row),
                )

        current_worker = self._worker_status_for_run(row.run_id)
        try:
            current_row, current_version = await asyncio.to_thread(
                _find_request_lifecycle_by_run_id,
                self._state_root,
                row.run_id,
            )
        except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
            current_row, current_version = None, -1
        same_request_generation = (
            observed_row is not None
            and final_row is not None
            and current_row is not None
            and _request_row_generation(observed_row) == _request_row_generation(final_row)
            and _request_row_generation(final_row) == _request_row_generation(current_row)
        )
        request_row_matches_projection = (
            final_row is not None
            and current_row is not None
            and _request_row_generation(final_row) == _request_row_generation(current_row)
        )
        final_generation_is_fresh = (
            final_inspection is not None
            and _worker_generation(final_worker) == _worker_generation(current_worker)
            and final_row is not None
            and request_row_matches_projection
            and current_version == version
        )

        if final_generation_is_fresh and final_inspection is not None:
            if final_inspection.status in {"running", "succeeded", "failed", "failed_to_start"}:
                if diagnostic is not None:
                    diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
                result = final_inspection
            elif (
                accept_starting_timeout
                and final_inspection.status == "starting"
                and final_inspection._strict_verified
                and final_inspection._strict_candidate
                and final_inspection._strict_metadata is not None
                and final_inspection._strict_metadata.run_format_version in {2, 3}
                and final_row is not None
                and final_row.state == "starting"
                and _is_live_worker_status(final_worker, row.run_id)
            ):
                if diagnostic is not None:
                    diagnostic.complete_if_active(WorkflowStartupStage.WORKER_READINESS_WAIT)
                result = final_inspection
            elif final_inspection.status == "needs_reconciliation":
                if diagnostic is not None:
                    diagnostic.fail(None, reason=WorkflowStartupFailureReason.READINESS_TIMEOUT)
                result = final_inspection
            else:
                if diagnostic is not None:
                    diagnostic.fail(None, reason=WorkflowStartupFailureReason.READINESS_TIMEOUT)
                result = replace(final_inspection, status="needs_reconciliation")
        else:
            if diagnostic is not None:
                diagnostic.fail(None, reason=WorkflowStartupFailureReason.READINESS_TIMEOUT)
            result = replace(last_inspection, status="needs_reconciliation")

        _record_readiness_deadline(
            run_dir=self._run_directory(row.run_id),
            row=row,
            inspection=(final_inspection or result),
            worker_status=final_worker,
            request_state=(None if final_row is None else final_row.state),
            elapsed_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            same_launch=same_launch and final_generation_is_fresh,
            same_request_generation=same_request_generation,
            live=_is_live_worker_status(final_worker, row.run_id),
            reason_code=_readiness_deadline_reason(result, final_inspection),
        )
        return result

    async def _snapshot_for_row(
        self,
        row: _RequestRow,
        *,
        forced_state: str | None = None,
    ) -> WorkflowSnapshot:
        try:
            inspection = await asyncio.to_thread(
                _inspect_run,
                self._state_root,
                row,
                allowed_roots=self._allowed_roots,
                worker_status=self._worker_status_for_run(row.run_id),
            )
        except (OSError, sqlite3.Error, ValueError):
            inspection = _RunInspection(
                "needs_reconciliation", "unknown", None, None, None, row.updated_at
            )
        if forced_state is not None and not inspection._strict_candidate:
            inspection = _RunInspection(
                forced_state,
                inspection.worker_state,
                inspection.job_id,
                inspection.thread_id,
                inspection.result,
                inspection.updated_at,
                inspection.max_live_codex_jobs,
                inspection.jobs,
                inspection._strict_verified,
                inspection._strict_candidate,
                inspection._strict_metadata,
            )
        return _snapshot_from_inspection(row, inspection, state_root=self._state_root)

    def _worker_status_for_run(self, run_id: str) -> WorkflowWorkerStatus | None:
        getter = getattr(self._worker_manager, "get_status", None)
        if not callable(getter):
            return None
        try:
            status = getter(run_id)
        except Exception:
            return None
        if not isinstance(status, WorkflowWorkerStatus) or status.run_id != run_id:
            return None
        return status

    async def _transition_state(
        self,
        run_id: str,
        state: str,
        *,
        previous_state: str | None,
        workflow_id: str,
        reason_code: str | None = None,
        inspection: _RunInspection | None = None,
    ) -> None:
        row, _version = await asyncio.to_thread(
            _find_request_lifecycle_by_run_id,
            self._state_root,
            run_id,
        )
        if row is None or row.workflow_id != workflow_id:
            raise WorkflowServiceUnavailable("workflow request identity is unavailable")
        await self._transition_request_row(
            row,
            state,
            require_binding=False,
            inspection=inspection,
            expected_state=previous_state,
            reason_code=reason_code,
        )

    def _resolve_debug_run(
        self,
        run_id: str,
        execution_id: str | None = None,
    ) -> DebugRunContext:
        if _RUN_ID.fullmatch(run_id) is None or (
            execution_id is not None and _RUN_ID.fullmatch(execution_id) is None
        ):
            raise DebugControlError("debug_invalid")
        try:
            row, version = _find_request_lifecycle_by_run_id(self._state_root, run_id)
        except Exception:
            raise DebugControlError("debug_unavailable") from None
        if row is None:
            raise DebugControlError("debug_not_found")
        if row.run_id != run_id or version not in {1, 2}:
            raise DebugControlError("debug_binding_mismatch")
        try:
            from .checkpoint_readers import (
                checkpoint_binding,
                read_checkpoint_manifest,
                verify_checkpoint_run,
            )

            run_directory = _validated_run_directory(self._state_root, row.run_id)
            manifest_bytes = read_checkpoint_manifest(
                self._state_root,
                run_directory,
                row.run_id,
            )
            verified = verify_checkpoint_run(
                self._state_root,
                row.run_id,
                manifest_bytes,
                expected_workflow_id=row.workflow_id,
                expected_request_digest=row.request_digest,
                allowed_roots=self._allowed_roots,
            )
        except Exception:
            raise DebugControlError("debug_unavailable") from None
        if verified is None:
            raise DebugControlError("debug_unsupported")
        from .d6_child_bindings import D6RootManifestV3, D6VerifiedRootContextV1
        from .d6_reservation import D6ReservedRootV1
        from .strict_manifest import StrictWorkflowManifestV2

        verified_context: D6VerifiedRootContextV1 | None = None
        manifest: StrictWorkflowManifestV2 | D6RootManifestV3
        if isinstance(verified, D6ReservedRootV1):
            verified_context = verified.context
            manifest = verified.context.manifest
        else:
            manifest = verified.manifest
        try:
            binding = checkpoint_binding(manifest)
        except Exception:
            raise DebugControlError("debug_unavailable") from None
        if (
            binding.run_id != row.run_id
            or binding.workflow_id != row.workflow_id
            or manifest.workflow_id != row.workflow_id
        ):
            raise DebugControlError("debug_binding_mismatch")
        if execution_id is None or execution_id == binding.execution_id:
            return DebugRunContext(
                run_id=row.run_id,
                execution_id=binding.execution_id,
                run_directory=run_directory,
                binding=binding,
                target_workflow_id=manifest.workflow_id,
            )
        if verified_context is None:
            raise DebugControlError("debug_unsupported")
        try:
            from .checkpoint_readers import checkpoint_child_directory
            from .d6_child_ledger_v2 import ChildInvocationLedgerV2

            ledger = ChildInvocationLedgerV2(run_directory, verified_context)
            child = ledger.find_child_by_execution_id(execution_id)
            if child is None:
                raise DebugControlError("debug_not_found")
            if (
                child.child_execution_id != execution_id
                or child.root_run_id != row.run_id
                or child.root_workflow_id != row.workflow_id
            ):
                raise DebugControlError("debug_binding_mismatch")
            child_directory = checkpoint_child_directory(run_directory, execution_id)
            if _is_symlink_or_junction(child_directory) or not child_directory.is_dir():
                raise DebugControlError("debug_unavailable")
            child_run_binding = checkpoint_binding(manifest, child)
        except DebugControlError:
            raise
        except Exception:
            raise DebugControlError("debug_unavailable") from None
        return DebugRunContext(
            run_id=row.run_id,
            execution_id=child.child_execution_id,
            run_directory=child_directory,
            binding=child_run_binding,
            target_workflow_id=child.child_workflow_id,
        )

    def _run_directory(self, run_id: str) -> Path:
        if _RUN_ID.fullmatch(run_id) is None:
            raise WorkflowServiceUnavailable("workflow run identity is invalid")
        return self._state_root / run_id

    def _prepare_request(
        self,
        client_request_id: str,
        workflow_yaml: str,
        input_data: Any,
        workspace_root: str,
        max_live_codex_jobs: int = 1,
        validate_definition: bool = True,
        saved_reference: _SavedWorkflowReference | None = None,
    ) -> _PreparedRequest:
        if (
            not isinstance(client_request_id, str)
            or _REQUEST_ID.fullmatch(client_request_id) is None
        ):
            raise WorkflowRequestError("client_request_id is invalid")
        if not isinstance(workflow_yaml, str):
            raise WorkflowRequestError("workflow_yaml must be a string")
        try:
            encoded_yaml = workflow_yaml.encode("utf-8")
        except UnicodeEncodeError:
            raise WorkflowRequestError("workflow_yaml is invalid UTF-8") from None
        if not encoded_yaml or len(encoded_yaml) > _MAX_WORKFLOW_YAML_BYTES:
            raise WorkflowRequestError("workflow_yaml must not exceed 64 KiB")
        if not isinstance(workspace_root, str):
            raise WorkflowRequestError("workspace_root must be an absolute allowed directory")
        if type(max_live_codex_jobs) is not int or not 1 <= max_live_codex_jobs <= 10:
            raise WorkflowRequestError("max_live_codex_jobs must be an integer from 1 to 10")

        from .interpreter import (
            OwsError,
            parse_workflow_text,
            three_live_codex_job_input_kind,
            validate_three_live_codex_job_input,
            validate_workflow,
        )

        try:
            definition = parse_workflow_text(workflow_yaml)
            if validate_definition:
                validate_workflow(
                    definition,
                    codex_job_live=True,
                    max_live_codex_jobs=max_live_codex_jobs,
                )
            if max_live_codex_jobs == 3:
                input_kind = three_live_codex_job_input_kind(definition)
                validate_three_live_codex_job_input(input_data, input_kind=input_kind)
            definition_text = _canonical_json(definition)
            input_text = _canonical_json(input_data)
        except (OwsError, TypeError, ValueError, RecursionError):
            raise WorkflowRequestError("workflow YAML or input is invalid") from None
        try:
            definition_text.encode("utf-8")
            input_text.encode("utf-8")
        except UnicodeEncodeError:
            raise WorkflowRequestError("workflow YAML or input is invalid") from None
        try:
            policy = AllowedPathPolicy(self._allowed_roots)
            canonical_workspace = policy.validate_cwd(workspace_root)
        except (PathPolicyError, OSError):
            raise WorkflowRequestError("workspace_root is outside allowed roots") from None

        state_root = self._state_root.resolve(strict=False)
        workspace_path = Path(canonical_workspace)
        if (
            state_root == workspace_path
            or state_root.is_relative_to(workspace_path)
            or workspace_path.is_relative_to(state_root)
        ):
            raise WorkflowRequestError("workflow state and workspace must be separate")

        definition_hash = hashlib.sha256((definition_text + "\n").encode("utf-8")).hexdigest()
        input_hash = hashlib.sha256(_canonical_json(input_data).encode("utf-8")).hexdigest()
        digest_payload = {
            "workflow": definition,
            "input": input_data,
            "workspace_root": canonical_workspace,
        }
        if max_live_codex_jobs > 1:
            digest_payload["max_live_codex_jobs"] = max_live_codex_jobs
        digest = hashlib.sha256(_canonical_json(digest_payload).encode("utf-8")).hexdigest()
        return _PreparedRequest(
            client_request_id=client_request_id,
            definition_text=definition_text,
            definition_sha256=definition_hash,
            input_text=input_text,
            input_sha256=input_hash,
            input_data=input_data,
            workspace_root=canonical_workspace,
            request_digest=digest,
            max_live_codex_jobs=max_live_codex_jobs,
            saved_reference=saved_reference,
        )

    @staticmethod
    def _validate_prepared_request(prepared: _PreparedRequest) -> None:
        from .interpreter import (
            OwsError,
            three_live_codex_job_input_kind,
            validate_three_live_codex_job_input,
            validate_workflow,
        )

        try:
            definition = _strict_json(prepared.definition_text.encode("utf-8"))
            validate_workflow(
                definition,
                codex_job_live=True,
                max_live_codex_jobs=prepared.max_live_codex_jobs,
            )
            if prepared.max_live_codex_jobs == 3:
                input_kind = three_live_codex_job_input_kind(definition)
                validate_three_live_codex_job_input(prepared.input_data, input_kind=input_kind)
        except (OwsError, TypeError, ValueError, RecursionError):
            raise WorkflowRequestError("workflow YAML or input is invalid") from None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _workflow_child_turns_from_projection(
    snapshot: WorkflowSnapshot,
    tasks: Mapping[str, Any],
) -> tuple[WorkflowChildOriginCandidate, ...]:
    workflow_id = snapshot.workflow_id
    run_id = snapshot.run_id
    if type(workflow_id) is not str or not workflow_id or type(run_id) is not str or not run_id:
        return ()
    candidates: list[WorkflowChildOriginCandidate] = []
    valid_job_states = {"ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED"}
    for job in snapshot.jobs:
        if job.state not in valid_job_states:
            continue
        thread_id = job.thread_id
        turn_id = job.turn_id
        job_id = job.job_id
        if (
            type(thread_id) is str
            and thread_id
            and type(turn_id) is str
            and turn_id
            and type(job_id) is str
            and job_id
        ):
            candidates.append((thread_id, turn_id, workflow_id, run_id, "codex_job", job_id))

    records = tasks.get("agent_invocations")
    record_counts = tasks.get("record_counts")
    agent_counts = (
        record_counts.get("agent_invocations") if isinstance(record_counts, Mapping) else None
    )
    if (
        not isinstance(records, list)
        or not isinstance(agent_counts, Mapping)
        or agent_counts.get("truncated") is not False
    ):
        return tuple(candidates)
    for record in records:
        if not isinstance(record, Mapping):
            continue
        operation = record.get("operation")
        dispatch_state = record.get("dispatch_state")
        if (
            type(operation) is not str
            or operation.casefold() != "invoke"
            or type(dispatch_state) is not str
            or dispatch_state.casefold() != "accepted"
        ):
            continue
        thread_id = record.get("agent_thread_id")
        turn_id = record.get("agent_turn_id")
        parent_workflow_id = record.get("workflow_id")
        parent_run_id = record.get("execution_id")
        invocation_id = record.get("invocation_id")
        if all(
            type(value) is str and value
            for value in (
                thread_id,
                turn_id,
                parent_workflow_id,
                parent_run_id,
                invocation_id,
            )
        ):
            assert isinstance(thread_id, str)
            assert isinstance(turn_id, str)
            assert isinstance(parent_workflow_id, str)
            assert isinstance(parent_run_id, str)
            assert isinstance(invocation_id, str)
            candidates.append(
                (
                    thread_id,
                    turn_id,
                    parent_workflow_id,
                    parent_run_id,
                    "agent_invocation",
                    invocation_id,
                )
            )
    return tuple(candidates)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _ensure_state_root(state_root: Path, *, create: bool) -> Path | None:
    candidate = Path(state_root).expanduser()
    if candidate.is_symlink():
        raise WorkflowServiceUnavailable("workflow state root is invalid")
    if create:
        candidate.mkdir(parents=True, exist_ok=True)
    if not candidate.exists():
        return None
    try:
        canonical = candidate.resolve(strict=True)
    except OSError:
        raise WorkflowServiceUnavailable("workflow state root is unavailable") from None
    if not canonical.is_dir() or canonical != candidate.resolve(strict=False):
        raise WorkflowServiceUnavailable("workflow state root is invalid")
    return canonical


def _request_database(state_root: Path) -> Path:
    root = _ensure_state_root(state_root, create=True)
    if root is None:
        raise WorkflowServiceUnavailable("workflow state root is unavailable")
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    return database


def _is_sqlite_busy_or_locked(error: sqlite3.Error) -> bool:
    error_code = getattr(error, "sqlite_errorcode", None)
    if type(error_code) is int:
        primary_code = error_code & 0xFF
        return primary_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    message = str(error).casefold()
    return message in {"database is locked", "database is busy"} or message.startswith(
        ("database table is locked", "database schema is locked")
    )


def _initialize_write_connection(connection: sqlite3.Connection) -> None:
    connection.execute(f"PRAGMA busy_timeout = {_SQLITE_INITIALIZATION_BUSY_TIMEOUT_MS}")
    journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
    if journal_mode is None or str(journal_mode[0]).casefold() != "wal":
        changed_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()
        if changed_mode is None or str(changed_mode[0]).casefold() != "wal":
            raise sqlite3.DatabaseError("workflow request ledger could not enter WAL mode")
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow_requests (
            client_request_id TEXT NOT NULL UNIQUE,
            workflow_id TEXT NOT NULL UNIQUE,
            run_id TEXT NOT NULL UNIQUE,
            request_digest TEXT NOT NULL,
            state TEXT NOT NULL CHECK (
                state IN (
                    'queued','starting','running','succeeded','failed',
                    'failed_to_start','needs_reconciliation'
                )
            ),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS workflow_requests_created_idx "
        "ON workflow_requests(created_at DESC, workflow_id DESC)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS workflow_requests_state_idx ON workflow_requests(state)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow_request_sources (
            run_id TEXT PRIMARY KEY,
            definition_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision >= 1),
            source_sha256 TEXT NOT NULL
        )
        """
    )
    connection.execute(f"PRAGMA busy_timeout = {_SQLITE_REQUEST_BUSY_TIMEOUT_MS}")


def _connect_write(database: Path) -> sqlite3.Connection:
    deadline = time.monotonic() + _SQLITE_INITIALIZATION_TIMEOUT_SECONDS
    while True:
        try:
            connection = sqlite3.connect(database, timeout=0.1, isolation_level=None)
        except sqlite3.Error as error:
            remaining = deadline - time.monotonic()
            if not _is_sqlite_busy_or_locked(error) or remaining <= 0:
                raise
            time.sleep(min(_SQLITE_INITIALIZATION_RETRY_INTERVAL_SECONDS, remaining))
            continue
        connection.row_factory = sqlite3.Row
        try:
            _initialize_write_connection(connection)
        except sqlite3.Error as error:
            try:
                connection.close()
            except sqlite3.Error:
                pass
            remaining = deadline - time.monotonic()
            if not _is_sqlite_busy_or_locked(error) or remaining <= 0:
                raise
            time.sleep(min(_SQLITE_INITIALIZATION_RETRY_INTERVAL_SECONDS, remaining))
            continue
        return connection


def _connect_read(database: Path) -> sqlite3.Connection:
    if database.is_symlink() or not database.is_file():
        raise WorkflowServiceUnavailable("workflow request ledger is unavailable")
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 2000")
    connection.execute("PRAGMA query_only = ON")
    return connection


def _row_from_sql(row: sqlite3.Row) -> _RequestRow:
    result = _RequestRow(
        client_request_id=str(row["client_request_id"]),
        workflow_id=str(row["workflow_id"]),
        run_id=str(row["run_id"]),
        request_digest=str(row["request_digest"]),
        state=str(row["state"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
    if (
        _REQUEST_ID.fullmatch(result.client_request_id) is None
        or _normalize_workflow_id(result.workflow_id) != result.workflow_id
        or _RUN_ID.fullmatch(result.run_id) is None
        or re.fullmatch(r"[0-9a-f]{64}", result.request_digest, re.ASCII) is None
        or result.state not in _WORKFLOW_STATES
    ):
        raise WorkflowServiceUnavailable("workflow request ledger row is invalid")
    return result


def _saved_reference_identity(
    reference: _SavedWorkflowReference | None,
) -> tuple[str, int, str] | None:
    return None if reference is None else reference.identity


def _source_reference_for_run(
    connection: sqlite3.Connection, run_id: str
) -> _SavedWorkflowReference | None:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("workflow_request_sources",),
    ).fetchone()
    if table is None:
        return None
    row = connection.execute(
        "SELECT definition_id, revision, source_sha256 FROM workflow_request_sources "
        "WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    definition_id = row["definition_id"]
    revision = row["revision"]
    source_sha256 = row["source_sha256"]
    try:
        canonical_id = str(uuid.UUID(str(definition_id)))
    except (ValueError, AttributeError):
        raise WorkflowServiceUnavailable("workflow source reference is invalid") from None
    if (
        canonical_id != definition_id
        or type(revision) is not int
        or revision < 1
        or not isinstance(source_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", source_sha256, re.ASCII) is None
    ):
        raise WorkflowServiceUnavailable("workflow source reference is invalid")
    return _SavedWorkflowReference(
        definition_id=canonical_id,
        revision=revision,
        source_sha256=source_sha256,
        canonical_sha256="",
    )


def _find_request(state_root: Path, client_request_id: str) -> _RequestRow | None:
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return None
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return None
    connection = _connect_read(database)
    try:
        row = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests WHERE client_request_id = ?",
            (client_request_id,),
        ).fetchone()
        if row is None:
            return None
        request = _row_from_sql(row)
        return replace(
            request,
            saved_reference=_source_reference_for_run(connection, request.run_id),
        )
    finally:
        connection.close()


def _find_request_base(state_root: Path, client_request_id: str) -> _RequestRow | None:
    """Read the authoritative request identity without resolving optional source rows."""
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return None
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return None
    connection = _connect_read(database)
    try:
        row = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests WHERE client_request_id = ?",
            (client_request_id,),
        ).fetchone()
        return None if row is None else _row_from_sql(row)
    finally:
        connection.close()


def _find_request_with_initialization_retry(
    finder: Callable[[Path, str], _RequestRow | None],
    state_root: Path,
    client_request_id: str,
) -> _RequestRow | None:
    deadline = time.monotonic() + _SQLITE_INITIALIZATION_TIMEOUT_SECONDS
    while True:
        try:
            return finder(state_root, client_request_id)
        except sqlite3.OperationalError as error:
            if str(error).casefold() not in {
                "no such table: workflow_requests",
                "no such table: workflow_request_sources",
            }:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(_SQLITE_INITIALIZATION_RETRY_INTERVAL_SECONDS, remaining))


def _find_request_lifecycle_by_run_id(
    state_root: Path,
    run_id: str,
) -> tuple[_RequestRow | None, int]:
    """Read one existing lifecycle row and schema version without initializing storage."""
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return None, 0
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return None, 0
    connection = _connect_read(database)
    try:
        connection.execute("BEGIN")
        version_row = connection.execute("PRAGMA user_version").fetchone()
        if version_row is None or type(version_row[0]) is not int:
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable")
        version = int(version_row[0])
        if version not in {0, 1, 2}:
            raise WorkflowServiceUnavailable("workflow request ledger is unavailable")
        row = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return (None if row is None else _row_from_sql(row), version)
    finally:
        connection.close()


def _same_request_identity(expected: _RequestRow, current: _RequestRow) -> bool:
    return all(
        getattr(expected, name) == getattr(current, name)
        for name in (
            "client_request_id",
            "workflow_id",
            "run_id",
            "request_digest",
            "created_at",
        )
    )


def _same_worker_launch_generation(
    expected: WorkflowWorkerStatus | None,
    current: WorkflowWorkerStatus | None,
) -> bool:
    return (
        isinstance(expected, WorkflowWorkerStatus)
        and isinstance(current, WorkflowWorkerStatus)
        and expected.run_id == current.run_id
        and expected.workflow_id is not None
        and expected.workflow_id == current.workflow_id
        and expected.launch_id is not None
        and expected.launch_id == current.launch_id
        and expected.pid is not None
        and expected.pid == current.pid
    )


def _request_row_generation(row: _RequestRow) -> _REQUEST_ROW_GENERATION:
    return (
        row.client_request_id,
        row.workflow_id,
        row.run_id,
        row.request_digest,
        row.created_at,
        row.state,
        row.updated_at,
    )


def _record_readiness_deadline(
    *,
    run_dir: Path,
    row: _RequestRow,
    inspection: _RunInspection,
    worker_status: WorkflowWorkerStatus | None,
    request_state: str | None,
    elapsed_ms: int,
    same_launch: bool,
    same_request_generation: bool,
    live: bool,
    reason_code: str,
) -> None:
    metadata = inspection._strict_metadata
    append_lifecycle_event(
        run_dir,
        source="bridge",
        event="worker_readiness_deadline",
        run_id=row.run_id,
        workflow_id=row.workflow_id,
        launch_id=None if worker_status is None else worker_status.launch_id,
        pid=None if worker_status is None else worker_status.pid,
        state=inspection.status,
        reason_code=reason_code,
        worker_state=("unknown" if worker_status is None else worker_status.state),
        request_state=request_state or "unknown",
        elapsed_ms=elapsed_ms,
        same_launch=same_launch,
        same_request_generation=same_request_generation,
        worker_live=live,
        inspection_reason=None if metadata is None else metadata.reason_code,
    )


def _readiness_deadline_reason(
    result: _RunInspection,
    final_inspection: _RunInspection | None,
) -> str:
    if result.status != "needs_reconciliation":
        return "readiness_timeout"
    metadata = None if final_inspection is None else final_inspection._strict_metadata
    if metadata is not None and metadata.reason_code in {
        "strict_execution_uncertain",
        "strict_execution_invalid",
        "run_integrity_invalid",
    }:
        return metadata.reason_code
    return "strict_execution_uncertain"


def _worker_generation(
    status: WorkflowWorkerStatus | None,
) -> tuple[str | None, int | None, int | None, str] | None:
    if status is None:
        return None
    return status.launch_id, status.pid, status.returncode, status.state


def _same_worker_generation(
    expected: WorkflowWorkerStatus | None,
    current: WorkflowWorkerStatus | None,
) -> bool:
    return _worker_generation(expected) == _worker_generation(current)


def _assert_strict_admission_capacity(
    state_root: Path,
    workspace_root: str,
    allowed_roots: tuple[str, ...],
    *,
    promote_terminal_states: bool = False,
    request_schema_version: int | None = None,
    worker_manager: WorkflowWorkerStarter | None = None,
    requested_worktree: WorktreeAdmissionV1 | None = None,
    request_connection: sqlite3.Connection | None = None,
) -> None:
    if promote_terminal_states and request_schema_version not in {1, 2}:
        raise WorkflowServiceUnavailable("workflow request ledger is unavailable")
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        raise WorkflowServiceUnavailable("workflow request ledger is unavailable")
    connection = request_connection
    owns_connection = connection is None
    if connection is None:
        connection = _connect_read(root / "requests.sqlite")
    try:
        candidates = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests "
            "WHERE state IN ('queued','starting','running','needs_reconciliation','unknown') "
            "ORDER BY created_at DESC"
        ).fetchall()
    finally:
        if owns_connection:
            connection.close()
    requested_workspace = Path(workspace_root)
    active_workspaces: list[Path] = []
    active_worktree_admissions: list[WorktreeAdmissionV1 | None] = []
    for candidate_sql in candidates:
        candidate = _row_from_sql(candidate_sql)
        worker_status = (
            _manager_worker_status(worker_manager, candidate.run_id)
            if promote_terminal_states
            else None
        )
        inspection = _inspect_run(
            state_root,
            candidate,
            allowed_roots=allowed_roots,
            worker_status=worker_status,
        )
        if inspection.status in _TERMINAL_STATES:
            if promote_terminal_states:
                latest_worker_status = _manager_worker_status(worker_manager, candidate.run_id)
                if not _same_worker_generation(worker_status, latest_worker_status):
                    raise WorkflowConcurrencyConflict(
                        "workflow admission state changed", reason_code="state_inconsistent"
                    )
                if _is_managed_worker_in_progress(latest_worker_status, candidate.run_id):
                    raise WorkflowConcurrencyConflict(
                        "workflow capacity is occupied", reason_code="state_inconsistent"
                    )
                _promote_inspected_terminal_state(
                    root,
                    candidate,
                    inspection,
                    expected_user_version=request_schema_version,
                )
            continue
        if getattr(inspection, "_execution_occupied", True) is False:
            continue
        if inspection.status not in _ACTIVE_STATES:
            raise WorkflowConcurrencyConflict(
                "workflow capacity is occupied", reason_code="state_inconsistent"
            )
        active_workspace = inspection._verified_workspace
        if active_workspace is None:
            try:
                active_workspace = _verified_active_workspace(
                    state_root,
                    candidate,
                    allowed_roots,
                )
            except WorkflowServiceUnavailable:
                raise WorkflowConcurrencyConflict(
                    "active workflow workspace cannot be verified",
                    reason_code="state_inconsistent",
                ) from None
        active_worktree = (
            _verified_active_worktree_admission(
                state_root,
                candidate,
                allowed_roots,
                active_workspace,
            )
            if requested_worktree is not None
            else None
        )
        if any(
            _paths_overlap(active_workspace, active)
            and not _compatible_worktree_admissions(active_worktree, previous_worktree)
            for active, previous_worktree in zip(
                active_workspaces,
                active_worktree_admissions,
                strict=True,
            )
        ):
            raise WorkflowConcurrencyConflict(
                "workflow workspace is already occupied", reason_code="workspace_conflict"
            )
        if _paths_overlap(active_workspace, requested_workspace) and not (
            _compatible_worktree_admissions(active_worktree, requested_worktree)
        ):
            raise WorkflowConcurrencyConflict(
                "workflow workspace is already occupied", reason_code="workspace_conflict"
            )
        active_workspaces.append(active_workspace)
        active_worktree_admissions.append(active_worktree)
    if len(active_workspaces) >= _MAX_ACTIVE_WORKFLOWS:
        raise WorkflowConcurrencyConflict(
            "workflow capacity is occupied", reason_code="workflow_count_limit"
        )


def _compatible_worktree_admissions(
    first: WorktreeAdmissionV1 | None,
    second: WorktreeAdmissionV1 | None,
) -> bool:
    return (
        first is not None
        and second is not None
        and os.path.normcase(first.repository_common_dir)
        == os.path.normcase(second.repository_common_dir)
    )


def _verified_active_worktree_admission(
    state_root: Path,
    row: _RequestRow,
    allowed_roots: tuple[str, ...],
    active_workspace: Path,
) -> WorktreeAdmissionV1 | None:
    try:
        from .d6_reservation import D6RootReservationCoordinator

        reserved = D6RootReservationCoordinator(state_root, allowed_roots).verify_reserved_d6(
            row.run_id,
            historical_readonly=True,
        )
        manifest = reserved.context.manifest
        if (
            reserved.reservation.workflow_id != row.workflow_id
            or reserved.reservation.request_digest != row.request_digest
            or os.path.normcase(manifest.workspace_root)
            != os.path.normcase(os.fspath(active_workspace))
        ):
            return None
        root_revision = reserved.snapshot.revision(
            manifest.definition_id,
            manifest.definition_revision,
        )
        if root_revision.contract is None:
            return None
        contract = root_revision.contract.worktree_admission
        if contract is None:
            return None
        admission = prepare_worktree_admission(
            contract,
            root_revision.definition,
            reserved.snapshot.root_input,
            manifest.workspace_root,
            allowed_roots,
        )
        verify_admission_claim(
            state_root,
            admission,
            run_id=row.run_id,
            workflow_id=row.workflow_id,
        )
        return admission
    except Exception:
        return None


def _strict_admission_reservation_callback(
    state_root: Path,
    workspace_root: str,
    allowed_roots: tuple[str, ...],
    *,
    worker_manager: WorkflowWorkerStarter,
    requested_worktree: WorktreeAdmissionV1 | None,
) -> Callable[[sqlite3.Connection, StrictWorkflowRequestInput], Callable[[], None] | None]:
    def reserve(
        connection: sqlite3.Connection,
        request: StrictWorkflowRequestInput,
    ) -> Callable[[], None] | None:
        try:
            _assert_strict_admission_capacity(
                state_root,
                workspace_root,
                allowed_roots,
                worker_manager=worker_manager,
                requested_worktree=requested_worktree,
                request_connection=connection,
            )
        except WorkflowConcurrencyConflict as error:
            raise StrictWorkflowRequestAdmissionRejected(error.reason_code) from None
        except Exception:
            raise StrictWorkflowRequestAdmissionRejected(
                "state_inconsistent",
                unavailable=True,
            ) from None
        if requested_worktree is None:
            return None
        try:
            claim = reserve_admission_claim(
                state_root,
                requested_worktree,
                run_id=request.run_id,
                workflow_id=request.workflow_id,
            )
        except WorktreeFailure as error:
            raise StrictWorkflowRequestAdmissionRejected(
                "workspace_conflict"
                if error.reason == "worktree_claim_conflict"
                else "state_inconsistent",
                unavailable=error.reason != "worktree_claim_conflict",
            ) from None
        except Exception:
            raise StrictWorkflowRequestAdmissionRejected(
                "state_inconsistent",
                unavailable=True,
            ) from None

        def cleanup() -> None:
            WorktreeClaimStore(state_root).release_uncommitted_admission_claim(
                run_id=request.run_id,
                workflow_id=request.workflow_id,
                request_digest=claim.request_digest,
            )

        return cleanup

    return reserve


def _promote_inspected_terminal_state(
    state_root: Path,
    row: _RequestRow,
    inspection: _RunInspection,
    *,
    expected_user_version: int | None,
) -> bool:
    expected_binding = inspection._verified_request_binding
    if inspection._strict_candidate:
        metadata = inspection._strict_metadata
        if (
            inspection._strict_verified is not True
            or metadata is None
            or expected_binding is None
            or metadata.run_format_version != expected_binding.run_format_version
            or expected_binding.run_format_version not in {2, 3}
            or expected_binding.state != row.state
        ):
            raise WorkflowConcurrencyConflict(
                "workflow admission state changed", reason_code="state_inconsistent"
            )
    elif inspection._strict_metadata is not None or expected_binding is not None:
        raise WorkflowConcurrencyConflict(
            "workflow admission state changed", reason_code="state_inconsistent"
        )

    try:
        promoted = StrictWorkflowRequestStore(state_root).promote_terminal_state(
            client_request_id=row.client_request_id,
            workflow_id=row.workflow_id,
            run_id=row.run_id,
            request_digest=row.request_digest,
            created_at=row.created_at,
            observed_state=row.state,
            observed_updated_at=row.updated_at,
            terminal_state=inspection.status,
            expected_user_version=expected_user_version if expected_user_version is not None else 0,
            expected_binding=expected_binding,
        )
        if promoted:
            append_lifecycle_event(
                state_root / row.run_id,
                source="bridge",
                event="workflow_state_changed",
                run_id=row.run_id,
                workflow_id=row.workflow_id,
                previous_state=row.state,
                state=inspection.status,
                reason_code=None,
            )
        return promoted
    except StrictWorkflowRequestConflict:
        raise WorkflowConcurrencyConflict(
            "workflow admission state changed", reason_code="state_inconsistent"
        ) from None
    except (StrictWorkflowRequestError, OSError, sqlite3.Error, ValueError):
        raise WorkflowServiceUnavailable("workflow request ledger is unavailable") from None


def _find_workflow(state_root: Path, workflow_id: str) -> _RequestRow | None:
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return None
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return None
    connection = _connect_read(database)
    try:
        row = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
    finally:
        connection.close()
    return None if row is None else _row_from_sql(row)


def _list_workflows(
    state_root: Path,
    limit: int,
    *,
    allowed_roots: tuple[str, ...] = (),
    worker_manager: WorkflowWorkerStarter | None = None,
    definition_id: str | None = None,
    revision: int | None = None,
    unassigned: bool = False,
) -> list[WorkflowSnapshot]:
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return []
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return []
    connection = _connect_read(database)
    try:
        rows = _list_request_rows(
            connection,
            limit,
            definition_id=definition_id,
            revision=revision,
            unassigned=unassigned,
        )
    finally:
        connection.close()
    snapshots: list[WorkflowSnapshot] = []
    for raw in rows:
        row = _row_from_sql(raw)
        snapshots.append(
            _snapshot(
                state_root,
                row,
                allowed_roots=allowed_roots,
                worker_status=_manager_worker_status(worker_manager, row.run_id),
            )
        )
    return snapshots


def _definition_history_filter(
    definition_id: str | None, revision: int | None
) -> tuple[str, int] | None:
    if definition_id is None and revision is None:
        return None
    if not isinstance(definition_id, str) or type(revision) is not int or revision < 1:
        raise WorkflowRequestError("definition history filter must include an ID and revision")
    try:
        canonical_id = str(uuid.UUID(definition_id))
    except (ValueError, AttributeError):
        raise WorkflowRequestError("definition history filter is invalid") from None
    if canonical_id != definition_id:
        raise WorkflowRequestError("definition history filter is invalid")
    return canonical_id, revision


def _list_request_rows(
    connection: sqlite3.Connection,
    limit: int,
    *,
    definition_id: str | None,
    revision: int | None,
    unassigned: bool,
) -> list[sqlite3.Row]:
    definition_filter = _definition_history_filter(definition_id, revision)
    if definition_filter is None and not unassigned:
        return connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests "
            "ORDER BY created_at DESC, workflow_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    source_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("workflow_request_sources",),
    ).fetchone()
    if source_table is None:
        return (
            connection.execute(
                "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
                "created_at, updated_at FROM workflow_requests "
                "ORDER BY created_at DESC, workflow_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            if unassigned
            else []
        )
    if unassigned:
        return connection.execute(
            "SELECT r.client_request_id, r.workflow_id, r.run_id, r.request_digest, r.state, "
            "r.created_at, r.updated_at FROM workflow_requests AS r "
            "LEFT JOIN workflow_request_sources AS s ON s.run_id = r.run_id "
            "WHERE s.run_id IS NULL "
            "ORDER BY r.created_at DESC, r.workflow_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    assert definition_filter is not None
    return connection.execute(
        "SELECT r.client_request_id, r.workflow_id, r.run_id, r.request_digest, r.state, "
        "r.created_at, r.updated_at FROM workflow_requests AS r "
        "INNER JOIN workflow_request_sources AS s ON s.run_id = r.run_id "
        "WHERE s.definition_id = ? AND s.revision = ? "
        "ORDER BY r.created_at DESC, r.workflow_id DESC LIMIT ?",
        (definition_filter[0], definition_filter[1], limit),
    ).fetchall()


def _list_running_workflows(
    state_root: Path,
    limit: int,
    *,
    allowed_roots: tuple[str, ...] = (),
    worker_manager: WorkflowWorkerStarter | None = None,
) -> list[WorkflowSnapshot]:
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return []
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return []
    connection = _connect_read(database)
    try:
        rows = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests "
            "WHERE state IN ('queued','starting','running','needs_reconciliation','unknown') "
            "ORDER BY updated_at DESC, created_at DESC, workflow_id DESC"
        ).fetchall()
    finally:
        connection.close()
    snapshots: list[WorkflowSnapshot] = []
    for raw in rows:
        row = _row_from_sql(raw)
        snapshot = _snapshot(
            state_root,
            row,
            allowed_roots=allowed_roots,
            worker_status=_manager_worker_status(worker_manager, row.run_id),
        )
        if snapshot.status in _ACTIVE_STATES and snapshot._execution_occupied is not False:
            snapshots.append(snapshot)
            if len(snapshots) >= limit:
                break
    return snapshots


def _list_workflow_summaries(
    state_root: Path,
    limit: int,
    *,
    definition_id: str | None = None,
    revision: int | None = None,
    unassigned: bool = False,
) -> list[WorkflowListSummary]:
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        return []
    database = root / "requests.sqlite"
    if database.is_symlink():
        raise WorkflowServiceUnavailable("workflow request ledger is invalid")
    if not database.exists():
        return []
    connection = _connect_read(database)
    try:
        rows = _list_request_rows(
            connection,
            limit,
            definition_id=definition_id,
            revision=revision,
            unassigned=unassigned,
        )
    finally:
        connection.close()
    return [
        WorkflowListSummary(
            workflow_id=row.workflow_id,
            run_id=row.run_id,
            status="unknown",
            created_at=row.created_at,
            updated_at=row.updated_at,
            ledger_identity=row.request_digest,
        )
        for row in (_row_from_sql(raw) for raw in rows)
    ]


def _reserve_request(
    worker_manager: WorkflowWorkerStarter,
    state_root: Path,
    codex_bridge_port: int,
    prepared: _PreparedRequest,
) -> tuple[_RequestRow, bool]:
    database = _request_database(state_root)
    connection = _connect_write(database)
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing_sql = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests WHERE client_request_id = ?",
            (prepared.client_request_id,),
        ).fetchone()
        if existing_sql is not None:
            existing_row = _row_from_sql(existing_sql)
            existing = replace(
                existing_row,
                saved_reference=_source_reference_for_run(connection, existing_row.run_id),
            )
            if existing.request_digest != prepared.request_digest or _saved_reference_identity(
                existing.saved_reference
            ) != _saved_reference_identity(prepared.saved_reference):
                raise WorkflowRequestConflict(
                    "request ID is already bound to different workflow content"
                )
            connection.execute("COMMIT")
            return existing, False

        candidates = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests "
            "WHERE state IN ('queued','starting','running','needs_reconciliation','unknown') "
            "ORDER BY created_at DESC"
        ).fetchall()
        active_workspaces: list[Path] = []
        for candidate_sql in candidates:
            candidate = _row_from_sql(candidate_sql)
            inspection = _inspect_run(
                state_root, candidate, allowed_roots=tuple(worker_manager.allowed_roots)
            )
            if inspection.status in _TERMINAL_STATES:
                connection.execute(
                    "UPDATE workflow_requests SET state = ?, updated_at = ? WHERE run_id = ?",
                    (inspection.status, _utc_now(), candidate.run_id),
                )
            elif getattr(inspection, "_execution_occupied", True) is False:
                continue
            elif inspection.status in _ACTIVE_STATES:
                workspace = _verified_active_workspace(
                    state_root,
                    candidate,
                    worker_manager.allowed_roots,
                )
                if any(_paths_overlap(workspace, active) for active in active_workspaces):
                    raise WorkflowConcurrencyConflict(
                        "workflow workspace is already occupied", reason_code="workspace_conflict"
                    )
                if _paths_overlap(workspace, Path(prepared.workspace_root)):
                    raise WorkflowConcurrencyConflict(
                        "workflow workspace is already occupied", reason_code="workspace_conflict"
                    )
                active_workspaces.append(workspace)
            else:
                raise WorkflowConcurrencyConflict(
                    "workflow capacity is occupied", reason_code="state_inconsistent"
                )

        if len(active_workspaces) >= _MAX_ACTIVE_WORKFLOWS:
            raise WorkflowConcurrencyConflict(
                "workflow capacity is occupied", reason_code="workflow_count_limit"
            )

        workflow_id = str(uuid.uuid4())
        run_dir = Path(worker_manager.create_run_directory())
        run_id = run_dir.name
        if _RUN_ID.fullmatch(run_id) is None or _validated_run_directory(
            state_root, run_id
        ) != run_dir.resolve(strict=True):
            raise WorkflowServiceUnavailable("workflow manager returned an invalid run directory")
        now = _utc_now()
        control: dict[str, object] = {
            "codex_job_live": True,
            "codex_bridge_port": codex_bridge_port,
            "codex_job_max_polls": 600,
            "codex_job_poll_interval_seconds": 0.2,
        }
        if prepared.max_live_codex_jobs > 1:
            control["max_live_codex_jobs"] = prepared.max_live_codex_jobs
        manifest = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "workflow_source": "ui-api",
            "mode": "codex-job-live",
            "workspace_root": prepared.workspace_root,
            "request_digest": prepared.request_digest,
            "definition_sha256": prepared.definition_sha256,
            "input_sha256": prepared.input_sha256,
            "max_tasks": 10_000,
            "codex_bridge_port": codex_bridge_port,
            "control": control,
            "created_at": now,
        }
        if prepared.saved_reference is not None:
            manifest["definition_id"] = prepared.saved_reference.definition_id
            manifest["definition_revision"] = prepared.saved_reference.revision
        _write_new_file(run_dir / "workflow.yaml", prepared.definition_text.encode("utf-8"))
        _write_new_file(run_dir / "input.json", prepared.input_text.encode("utf-8"))
        _write_new_file(run_dir / "manifest.json", _canonical_json(manifest).encode("utf-8"))
        connection.execute(
            "INSERT INTO workflow_requests "
            "(client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'queued', ?, ?)",
            (
                prepared.client_request_id,
                workflow_id,
                run_id,
                prepared.request_digest,
                now,
                now,
            ),
        )
        if prepared.saved_reference is not None:
            connection.execute(
                "INSERT INTO workflow_request_sources "
                "(run_id, definition_id, revision, source_sha256) VALUES (?, ?, ?, ?)",
                (
                    run_id,
                    prepared.saved_reference.definition_id,
                    prepared.saved_reference.revision,
                    prepared.saved_reference.source_sha256,
                ),
            )
        connection.execute("COMMIT")
        return (
            _RequestRow(
                prepared.client_request_id,
                workflow_id,
                run_id,
                prepared.request_digest,
                "queued",
                now,
                now,
                prepared.saved_reference,
            ),
            True,
        )
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def _verified_active_workspace(
    state_root: Path,
    row: _RequestRow,
    allowed_roots: tuple[str, ...],
) -> Path:
    """Return the canonical workspace only when the active run snapshot verifies."""
    try:
        run_dir = _validated_run_directory(state_root, row.run_id)
        manifest_bytes = _read_regular_file(run_dir / "manifest.json", limit=32 * 1024)
        manifest_claim = _strict_json(manifest_bytes)
        if isinstance(manifest_claim, dict) and manifest_claim.get("run_format_version") == 3:
            run_format = classify_readonly(
                state_root,
                row.run_id,
                manifest_bytes,
                expected_workflow_id=row.workflow_id,
                expected_request_digest=row.request_digest,
            )
            if run_format is not RunFormatVersion.STRICT_V3:
                raise ValueError("D6 workflow binding is invalid")
            from .d6_reservation import D6RootReservationCoordinator

            reserved = D6RootReservationCoordinator(state_root, allowed_roots).verify_reserved_d6(
                row.run_id, historical_readonly=True
            )
            return Path(reserved.context.manifest.workspace_root)
        strict_verification = verify_strict_reserved_readonly(
            state_root,
            row.run_id,
            manifest_bytes,
            expected_workflow_id=row.workflow_id,
            expected_request_digest=row.request_digest,
            allowed_roots=allowed_roots,
        )
        if strict_verification is not None:
            return Path(strict_verification.manifest.workspace_root)
        manifest = _strict_json(manifest_bytes)
        if not isinstance(manifest, dict):
            raise ValueError("workflow manifest is invalid")
        if (
            manifest.get("workflow_id") != row.workflow_id
            or manifest.get("run_id") != row.run_id
            or manifest.get("request_digest") != row.request_digest
            or manifest.get("mode") != "codex-job-live"
            or manifest.get("workflow_source") != "ui-api"
            or manifest.get("max_tasks") != 10_000
        ):
            raise ValueError("workflow manifest identity is invalid")

        control = manifest.get("control")
        if not isinstance(control, dict):
            raise ValueError("workflow manifest control is invalid")
        max_live_codex_jobs = control.get("max_live_codex_jobs", 1)
        if (
            type(max_live_codex_jobs) is not int
            or not 1 <= max_live_codex_jobs <= 10
            or control.get("codex_job_live") is not True
        ):
            raise ValueError("workflow manifest job limit is invalid")

        workspace_value = manifest.get("workspace_root")
        if not isinstance(workspace_value, str) or not Path(workspace_value).is_absolute():
            raise ValueError("workflow manifest workspace is invalid")
        definition_text = _read_regular_file(
            run_dir / "workflow.yaml", limit=_MAX_WORKFLOW_YAML_BYTES
        ).decode("utf-8")
        definition = _strict_json(definition_text.encode("utf-8"))
        input_data = _strict_json(
            _read_regular_file(run_dir / "input.json", limit=_MAX_RUN_FILE_BYTES)
        )
        digest_payload = {
            "workflow": definition,
            "input": input_data,
            "workspace_root": workspace_value,
        }
        if max_live_codex_jobs > 1:
            digest_payload["max_live_codex_jobs"] = max_live_codex_jobs
        if (
            hashlib.sha256(_canonical_json(digest_payload).encode("utf-8")).hexdigest()
            != row.request_digest
            or hashlib.sha256(definition_text.encode("utf-8")).hexdigest()
            != manifest.get("definition_sha256")
            or hashlib.sha256(_canonical_json(input_data).encode("utf-8")).hexdigest()
            != manifest.get("input_sha256")
        ):
            raise ValueError("workflow manifest digest is invalid")

        workspace = Path(AllowedPathPolicy(allowed_roots).validate_cwd(workspace_value))
        if os.path.normcase(os.fspath(workspace)) != os.path.normcase(workspace_value):
            raise ValueError("workflow manifest workspace is not canonical")
        canonical_state_root = state_root.resolve(strict=False)
        if _paths_overlap(workspace, canonical_state_root):
            raise ValueError("workflow state and workspace overlap")
        return workspace
    except (
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        RecursionError,
        RuntimeError,
        WorkflowServiceUnavailable,
    ):
        raise WorkflowConcurrencyConflict(
            "active workflow workspace cannot be verified", reason_code="state_inconsistent"
        ) from None


def _paths_overlap(first: Path, second: Path) -> bool:
    first_value = os.path.normcase(os.path.abspath(os.fspath(first)))
    second_value = os.path.normcase(os.path.abspath(os.fspath(second)))
    try:
        common = os.path.commonpath((first_value, second_value))
    except ValueError:
        return False
    return common in {first_value, second_value}


def _write_new_file(path: Path, payload: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    if path.exists() or path.is_symlink() or temporary.exists() or temporary.is_symlink():
        raise WorkflowServiceUnavailable("workflow snapshot path is already occupied")
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            os.chmod(path, 0o600)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _update_request_state(state_root: Path, run_id: str, state: str) -> None:
    if not _RUN_ID.fullmatch(run_id) or state not in _WORKFLOW_STATES:
        raise ValueError("workflow state update is invalid")
    database = _request_database(state_root)
    connection = _connect_write(database)
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            "UPDATE workflow_requests SET state = ?, updated_at = ? WHERE run_id = ?",
            (state, _utc_now(), run_id),
        )
        if cursor.rowcount != 1:
            raise WorkflowServiceUnavailable("workflow request row is unavailable")
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def _normalize_workflow_id(workflow_id: str) -> str:
    if not isinstance(workflow_id, str):
        raise ValueError("workflow_id is invalid")
    try:
        parsed = uuid.UUID(workflow_id)
    except (ValueError, AttributeError):
        raise ValueError("workflow_id is invalid") from None
    if str(parsed) != workflow_id.lower():
        raise ValueError("workflow_id is invalid")
    return str(parsed)


def _validated_run_directory(state_root: Path, run_id: str) -> Path:
    if _RUN_ID.fullmatch(run_id) is None:
        raise WorkflowServiceUnavailable("workflow run identity is invalid")
    root = _ensure_state_root(state_root, create=False)
    if root is None:
        raise WorkflowServiceUnavailable("workflow state root is unavailable")
    candidate = root / run_id
    if candidate.is_symlink():
        raise WorkflowServiceUnavailable("workflow run directory is invalid")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        raise WorkflowServiceUnavailable("workflow run directory is unavailable") from None
    if not resolved.is_dir() or resolved.parent != root or resolved.name != run_id:
        raise WorkflowServiceUnavailable("workflow run directory is invalid")
    return resolved


def _workflow_monitoring_evidence_signature(run_directory: Path) -> tuple[object, ...] | None:
    """Return a cheap file-stat generation for the bounded monitor projection cache."""
    evidence_names = (
        "node_events.sqlite",
        "node_events.sqlite-wal",
        "node_events.sqlite-shm",
        "node_events.sqlite-journal",
        "strict-v2-node-observations.sqlite",
        "strict-v2-node-observations.sqlite-wal",
        "strict-v2-node-observations.sqlite-shm",
        "d6-node-observations.sqlite",
        "d6-node-observations.sqlite-wal",
        "d6-node-observations.sqlite-shm",
        "agent_invocations.sqlite",
        "agent_invocations.sqlite-wal",
        "agent_invocations.sqlite-shm",
        "child-invocations.sqlite",
        "child-invocations.sqlite-wal",
        "child-invocations.sqlite-shm",
        "codex_jobs.sqlite",
        "codex_jobs.sqlite-wal",
        "codex_jobs.sqlite-shm",
        "dbos.sqlite",
        "dbos.sqlite-wal",
        "dbos.sqlite-shm",
        "task-events.jsonl",
        "worker-lifecycle.jsonl",
        "initial-worker-heartbeat.jsonl",
        "worker-entry-status.json",
        "result.json",
        "strict-terminal.json",
        "child-workflow-graph.json",
    )
    try:
        if _is_symlink_or_junction(run_directory):
            return None
        root = run_directory.resolve(strict=True)
        root_info = root.lstat()
        if not stat.S_ISDIR(root_info.st_mode):
            return None
        directories = [root]
        index = 0
        while index < len(directories):
            directory = directories[index]
            index += 1
            children = directory / "children"
            try:
                if _is_symlink_or_junction(children):
                    return None
                children_info = children.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(children_info.st_mode):
                return None
            with os.scandir(children) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    child_directory = Path(entry.path)
                    if _is_symlink_or_junction(child_directory):
                        return None
                    directories.append(child_directory)
                    if len(directories) > 128:
                        return None
        signature: list[object] = []
        for directory in directories:
            directory_info = directory.lstat()
            signature.append(
                (
                    directory.relative_to(root).as_posix(),
                    directory_info.st_mtime_ns,
                )
            )
            for name in evidence_names:
                path = directory / name
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    signature.append((name, None))
                    continue
                if _is_symlink_or_junction(path):
                    return None
                signature.append((name, info.st_size, info.st_mtime_ns, info.st_ino, info.st_mode))
        return tuple(signature)
    except (OSError, RuntimeError, ValueError):
        return None


def _workflow_summary_evidence_signature(
    state_root: Path,
    run_id: str,
) -> tuple[object, ...] | None:
    try:
        run_directory = _validated_run_directory(state_root, run_id)
    except (OSError, RuntimeError, ValueError, WorkflowServiceUnavailable):
        return None
    return _workflow_monitoring_evidence_signature(run_directory)


def _workflow_summary_evidence_signatures(
    state_root: Path,
    rows: Sequence[tuple[str, str]],
) -> dict[str, tuple[object, ...] | None]:
    return {
        workflow_id: _workflow_summary_evidence_signature(state_root, run_id)
        for workflow_id, run_id in rows
    }


def _candidate_matches_row(
    candidate: _WorkflowSummaryCandidate,
    row: _RequestRow | None,
) -> bool:
    return bool(
        row is not None
        and candidate.workflow_id == row.workflow_id
        and candidate.run_id == row.run_id
        and candidate.updated_at == row.updated_at
        and candidate.ledger_identity == row.request_digest
    )


def _same_workflow_ledger_version(
    first: _RequestRow,
    second: _RequestRow | None,
) -> bool:
    return bool(
        second is not None
        and first.workflow_id == second.workflow_id
        and first.run_id == second.run_id
        and first.request_digest == second.request_digest
        and first.updated_at == second.updated_at
    )


def _workflow_status_version(
    workflow_id: str,
    run_id: str,
    ledger_updated_at: str,
    ledger_identity: str,
    evidence_signature: tuple[object, ...],
) -> str:
    material = repr(
        (workflow_id, run_id, ledger_updated_at, ledger_identity, evidence_signature)
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _read_regular_file(path: Path, *, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("workflow file is unavailable")
    try:
        if path.stat().st_size > limit:
            raise ValueError("workflow file exceeds its size limit")
        return path.read_bytes()
    except OSError:
        raise ValueError("workflow file is unavailable") from None


def _strict_json(payload: bytes) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON value: {value}")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result

    return json.loads(payload, parse_constant=reject_constant, object_pairs_hook=unique_object)


def _manager_worker_status(
    worker_manager: WorkflowWorkerStarter | None,
    run_id: str,
) -> WorkflowWorkerStatus | None:
    if worker_manager is None:
        return None
    getter = getattr(worker_manager, "get_status", None)
    if not callable(getter):
        return None
    try:
        status = getter(run_id)
    except Exception:
        return None
    if not isinstance(status, WorkflowWorkerStatus) or status.run_id != run_id:
        return None
    return status


def _is_live_worker_status(
    status: WorkflowWorkerStatus | None,
    run_id: str,
) -> bool:
    return (
        isinstance(status, WorkflowWorkerStatus)
        and status.run_id == run_id
        and status.state == "running"
        and type(status.pid) is int
        and status.pid > 0
        and status.returncode is None
    )


def _is_managed_worker_in_progress(
    status: WorkflowWorkerStatus | None,
    run_id: str,
) -> bool:
    return (
        isinstance(status, WorkflowWorkerStatus)
        and status.run_id == run_id
        and status.state == "running"
        and status.returncode is None
    )


def _validate_task_projection_version(value: int) -> None:
    if type(value) is not int or value not in {1, 2}:
        raise WorkflowRequestError("projection_version must be 1 or 2")


def _inspect_run(
    state_root: Path,
    row: _RequestRow,
    *,
    allowed_roots: tuple[str, ...] = (),
    worker_status: WorkflowWorkerStatus | None = None,
    include_execution_evidence: bool = False,
    release_terminal_claims: bool = True,
) -> _RunInspection:
    base_updated = row.updated_at
    strict_candidate = False
    try:
        run_dir = _validated_run_directory(state_root, row.run_id)
        manifest_bytes = _read_regular_file(run_dir / "manifest.json", limit=32 * 1024)
        try:
            manifest_claim = _strict_json(manifest_bytes)
        except Exception:
            manifest_claim = None
        strict_candidate = b'"run_format_version"' in manifest_bytes or (
            isinstance(manifest_claim, dict) and "run_format_version" in manifest_claim
        )
        if isinstance(manifest_claim, dict) and manifest_claim.get("run_format_version") == 3:
            inspect_kwargs: dict[str, Any] = {}
            if include_execution_evidence:
                inspect_kwargs["include_execution_evidence"] = True
            inspection = _inspect_d6_reserved_run(
                state_root,
                run_dir,
                row,
                manifest_bytes,
                updated_at=base_updated,
                worker_status=worker_status,
                **inspect_kwargs,
            )
            inspection = _mark_terminal_evidence_verified(inspection)
            terminal_identity = _verified_terminal_evidence_identity(row, inspection)
            if (
                terminal_identity is not None
                and release_terminal_claims
                and not (inspection._operator_reconciliation_verified and row.state != "failed")
            ):
                from .git_worktree import release_worktree_claims_after_terminal

                release_worktree_claims_after_terminal(state_root, terminal_identity)
            return inspection
        strict_verification = verify_strict_reserved_readonly(
            state_root,
            row.run_id,
            manifest_bytes,
            expected_workflow_id=row.workflow_id,
            expected_request_digest=row.request_digest,
            allowed_roots=allowed_roots,
        )
        if strict_verification is not None:
            inspection = _inspect_strict_reserved_run(
                run_dir,
                row,
                strict_verification,
                updated_at=base_updated,
                allowed_roots=allowed_roots,
                worker_status=worker_status,
            )
            manifest = strict_verification.manifest
            if (
                strict_verification.reservation_verified is True
                and manifest.workflow_id == row.workflow_id
                and manifest.run_id == row.run_id
                and manifest.request_digest == row.request_digest
            ):
                request_binding = None
                if (
                    inspection.status in _TERMINAL_STATES
                    and inspection._strict_verified
                    and inspection._strict_candidate
                ):
                    request_binding = _request_reservation_from_v2_manifest(row, manifest)
                return replace(
                    inspection,
                    _verified_workspace=Path(manifest.workspace_root),
                    _verified_request_binding=request_binding,
                )
            return inspection
        manifest_value = _strict_json(manifest_bytes)
        if not isinstance(manifest_value, dict):
            raise ValueError("manifest is invalid")
        if (
            manifest_value.get("workflow_id") != row.workflow_id
            or manifest_value.get("run_id") != row.run_id
            or manifest_value.get("request_digest") != row.request_digest
            or manifest_value.get("mode") != "codex-job-live"
            or manifest_value.get("workflow_source") != "ui-api"
            or manifest_value.get("max_tasks") != 10_000
        ):
            raise ValueError("manifest identity does not match the request ledger")
        control = manifest_value.get("control")
        base_control_keys = {
            "codex_job_live",
            "codex_bridge_port",
            "codex_job_max_polls",
            "codex_job_poll_interval_seconds",
        }
        if not isinstance(control, dict):
            raise ValueError("manifest live control is invalid")
        max_live_codex_jobs = 1
        if set(control) == base_control_keys | {"max_live_codex_jobs"}:
            if type(control.get("max_live_codex_jobs")) is not int:
                raise ValueError("manifest live job limit is invalid")
            max_live_codex_jobs = control["max_live_codex_jobs"]
        elif set(control) != base_control_keys:
            raise ValueError("manifest live control is invalid")
        bridge_port = control.get("codex_bridge_port")
        if (
            not 1 <= max_live_codex_jobs <= 10
            or control.get("codex_job_live") is not True
            or type(bridge_port) is not int
            or not 1 <= bridge_port <= 65535
            or manifest_value.get("codex_bridge_port") != bridge_port
            or control.get("codex_job_max_polls") != 600
            or control.get("codex_job_poll_interval_seconds") != 0.2
            or (max_live_codex_jobs == 1 and "max_live_codex_jobs" in control)
        ):
            raise ValueError("manifest live control is invalid")
        definition_text = _read_regular_file(
            run_dir / "workflow.yaml", limit=_MAX_WORKFLOW_YAML_BYTES
        ).decode("utf-8")
        input_data = _strict_json(
            _read_regular_file(run_dir / "input.json", limit=_MAX_RUN_FILE_BYTES)
        )
        definition = _strict_json(definition_text.encode("utf-8"))
        expected_task_identities: tuple[str, ...] = ()
        three_job_input_kind = "issues"
        if max_live_codex_jobs > 1:
            from .interpreter import (
                OwsError,
                three_live_codex_job_input_kind,
                validate_three_live_codex_job_input,
                validate_workflow,
            )

            try:
                validate_workflow(
                    definition,
                    codex_job_live=True,
                    max_live_codex_jobs=max_live_codex_jobs,
                )
                if max_live_codex_jobs == 3:
                    three_job_input_kind = three_live_codex_job_input_kind(definition)
                    validate_three_live_codex_job_input(input_data, input_kind=three_job_input_kind)
            except (OwsError, TypeError, ValueError, RecursionError):
                raise ValueError("multi-job workflow definition or input is invalid") from None
            if max_live_codex_jobs == 2:
                expected_task_identities = _two_job_task_identities(definition)
            elif max_live_codex_jobs == 3:
                expected_task_identities = _three_job_task_identities(definition, input_data)
            else:
                from .interpreter import _non_looped_codex_job_task_identities

                expected_task_identities = _non_looped_codex_job_task_identities(definition)
        workspace = manifest_value.get("workspace_root")
        if not isinstance(workspace, str) or not Path(workspace).is_absolute():
            raise ValueError("manifest workspace is invalid")
        digest_payload = {
            "workflow": definition,
            "input": input_data,
            "workspace_root": workspace,
        }
        if max_live_codex_jobs > 1:
            digest_payload["max_live_codex_jobs"] = max_live_codex_jobs
        digest = hashlib.sha256(_canonical_json(digest_payload).encode("utf-8")).hexdigest()
        if (
            digest != row.request_digest
            or hashlib.sha256(definition_text.encode("utf-8")).hexdigest()
            != manifest_value.get("definition_sha256")
            or hashlib.sha256(_canonical_json(input_data).encode("utf-8")).hexdigest()
            != manifest_value.get("input_sha256")
        ):
            raise ValueError("workflow request digest does not match stored files")
    except (
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        RecursionError,
        sqlite3.Error,
        StrictReaderGateError,
        WorkflowServiceUnavailable,
    ):
        strict_candidate = strict_candidate or _strict_binding_claim(state_root, row.run_id)
        return _RunInspection(
            "needs_reconciliation",
            "unknown",
            None,
            None,
            None,
            base_updated,
            _strict_candidate=strict_candidate,
            _strict_metadata=(
                _StrictRunMetadata(reason_code="run_integrity_invalid")
                if strict_candidate
                else None
            ),
        )

    worker_state = "not_started"
    worker_status_path = run_dir / "worker-entry-status.json"
    if worker_status_path.exists() or worker_status_path.is_symlink():
        try:
            raw_status = _strict_json(_read_regular_file(worker_status_path, limit=4096))
            if not isinstance(raw_status, dict) or raw_status.get("state") not in {
                "running",
                "completed",
                "failed",
            }:
                raise ValueError("worker status is invalid")
            worker_state = str(raw_status["state"])
            base_updated = _latest_file_time(base_updated, worker_status_path)
        except (OSError, ValueError, TypeError):
            return _RunInspection("needs_reconciliation", "unknown", None, None, None, base_updated)

    job_record: dict[str, Any] | None = None
    job_records: tuple[dict[str, Any], ...] = ()
    reconciliation_marker = False
    public_jobs: tuple[WorkflowJobSnapshot, ...] = ()
    jobs_path = run_dir / "codex_jobs.sqlite"
    if jobs_path.exists() or jobs_path.is_symlink():
        try:
            if max_live_codex_jobs > 1:
                job_records, reconciliation_marker = _read_codex_jobs(
                    jobs_path,
                    row.workflow_id,
                    expected_task_identities,
                    max_jobs=max_live_codex_jobs,
                )
                public_jobs = tuple(
                    WorkflowJobSnapshot(
                        job_id=str(job["job_id"]),
                        task_identity=str(job["task_identity"]),
                        state=str(job["state"]),
                        thread_id=_optional_string(job.get("thread_id")),
                        turn_id=_optional_string(job.get("turn_id")),
                    )
                    for job in job_records
                )
            else:
                job_record = _read_codex_job(jobs_path, row.workflow_id)
        except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
            return _RunInspection(
                "needs_reconciliation",
                worker_state,
                None,
                None,
                None,
                base_updated,
                max_live_codex_jobs=max_live_codex_jobs,
            )
    job_state = None if job_record is None else job_record.get("state")
    job_id = None if job_record is None else _optional_string(job_record.get("job_id"))
    thread_id = None if job_record is None else _optional_string(job_record.get("thread_id"))
    if max_live_codex_jobs > 1 and public_jobs:
        job_id = public_jobs[-1].job_id
        thread_id = public_jobs[-1].thread_id
        job_state = public_jobs[-1].state
    if max_live_codex_jobs == 1 and job_state == "MAYBE_SENT":
        return _RunInspection(
            "needs_reconciliation", worker_state, job_id, thread_id, None, base_updated
        )

    dbos_status: str | None = None
    dbos_invalid = False
    dbos_path = run_dir / "dbos.sqlite"
    if dbos_path.exists() or dbos_path.is_symlink():
        try:
            dbos_status = _read_dbos_status(dbos_path, row.workflow_id)
        except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
            if max_live_codex_jobs == 1:
                return _RunInspection(
                    "needs_reconciliation", worker_state, job_id, thread_id, None, base_updated
                )
            dbos_invalid = True

    result_value: dict[str, Any] | None = None
    result_invalid = False
    result_path = run_dir / "result.json"
    if result_path.exists() or result_path.is_symlink():
        try:
            raw_result = _read_regular_file(result_path, limit=_MAX_RESULT_BYTES)
            parsed_result = _strict_json(raw_result)
            if (
                not isinstance(parsed_result, dict)
                or parsed_result.get("workflow_id") != row.workflow_id
                or parsed_result.get("definition_sha256") != manifest_value.get("definition_sha256")
                or parsed_result.get("input_sha256") != manifest_value.get("input_sha256")
                or "result" not in parsed_result
            ):
                raise ValueError("workflow result identity is invalid")
            result_value = parsed_result
            base_updated = _latest_file_time(base_updated, result_path)
        except (OSError, ValueError, TypeError):
            if max_live_codex_jobs == 1:
                return _RunInspection(
                    "unknown", worker_state, job_id, thread_id, None, base_updated
                )
            result_invalid = True

    if max_live_codex_jobs == 2:
        inspection = _project_two_job_run(
            row,
            worker_state=worker_state,
            dbos_status=dbos_status,
            result_value=result_value,
            updated_at=base_updated,
            jobs=public_jobs,
            records=job_records,
            reconciliation_marker=reconciliation_marker,
            dbos_invalid=dbos_invalid,
            result_invalid=result_invalid,
        )
        return _mark_terminal_evidence_verified(inspection)

    if max_live_codex_jobs == 3:
        inspection = _project_three_job_run(
            row,
            worker_state=worker_state,
            dbos_status=dbos_status,
            result_value=result_value,
            updated_at=base_updated,
            jobs=public_jobs,
            records=job_records,
            expected_job_count=len(expected_task_identities),
            input_kind=three_job_input_kind,
            input_data=input_data,
            reconciliation_marker=reconciliation_marker,
            dbos_invalid=dbos_invalid,
            result_invalid=result_invalid,
        )
        return _mark_terminal_evidence_verified(inspection)

    if max_live_codex_jobs >= 4:
        inspection = _project_multi_job_run(
            row,
            worker_state=worker_state,
            dbos_status=dbos_status,
            result_value=result_value,
            updated_at=base_updated,
            jobs=public_jobs,
            records=job_records,
            expected_job_count=len(expected_task_identities),
            max_live_codex_jobs=max_live_codex_jobs,
            reconciliation_marker=reconciliation_marker,
            dbos_invalid=dbos_invalid,
            result_invalid=result_invalid,
        )
        return _mark_terminal_evidence_verified(inspection)

    active_job_evidence = job_state in {"PREPARED", "MAYBE_SENT", "ACCEPTED", "RUNNING"}
    if job_state == "FAILED" or dbos_status in {"ERROR", "CANCELLED", "FAILED"}:
        return _mark_terminal_evidence_verified(
            _RunInspection("failed", worker_state, job_id, thread_id, None, base_updated),
            active_job_evidence=active_job_evidence,
        )
    if worker_state == "failed":
        status = "failed" if job_state is not None else "failed_to_start"
        inspection = _RunInspection(status, worker_state, job_id, thread_id, None, base_updated)
        return _mark_terminal_evidence_verified(
            inspection,
            active_job_evidence=active_job_evidence,
        )
    if result_value is not None:
        if worker_state == "completed" and dbos_status in {"SUCCESS", "SUCCEEDED"}:
            return _mark_terminal_evidence_verified(
                _RunInspection(
                    "succeeded", worker_state, job_id, thread_id, result_value, base_updated
                ),
                active_job_evidence=active_job_evidence,
            )
        if worker_state == "running":
            return _RunInspection("running", worker_state, job_id, thread_id, None, base_updated)
        return _RunInspection("unknown", worker_state, job_id, thread_id, None, base_updated)
    if worker_state == "running" and dbos_status in {"SUCCESS", "SUCCEEDED"}:
        return _RunInspection("running", worker_state, job_id, thread_id, None, base_updated)
    if worker_state == "completed" or dbos_status in {"SUCCESS", "SUCCEEDED"}:
        return _RunInspection("unknown", worker_state, job_id, thread_id, None, base_updated)
    if (
        worker_state == "running"
        or dbos_status
        in {
            "PENDING",
            "ENQUEUED",
            "RETRIES_EXCEEDED",
            "RUNNING",
        }
        or job_state in {"PREPARED", "ACCEPTED", "RUNNING"}
    ):
        return _RunInspection("running", worker_state, job_id, thread_id, None, base_updated)
    if row.state == "queued":
        return _RunInspection("queued", worker_state, job_id, thread_id, None, base_updated)
    if row.state == "failed_to_start":
        return _RunInspection(
            "failed_to_start", worker_state, job_id, thread_id, None, base_updated
        )
    return _RunInspection(
        "needs_reconciliation", worker_state, job_id, thread_id, None, base_updated
    )


def _inspect_d6_reserved_run(
    state_root: Path,
    run_dir: Path,
    row: _RequestRow,
    manifest_bytes: bytes,
    *,
    updated_at: str,
    worker_status: WorkflowWorkerStatus | None,
    include_execution_evidence: bool = False,
) -> _RunInspection:
    verified_bindings: list[StrictWorkflowRequestReservation] = []
    inspect_kwargs: dict[str, Any] = {}
    if include_execution_evidence:
        inspect_kwargs["include_execution_evidence"] = True
    inspection = _inspect_d6_reserved_run_impl(
        state_root,
        run_dir,
        row,
        manifest_bytes,
        updated_at=updated_at,
        worker_status=worker_status,
        verified_bindings=verified_bindings,
        **inspect_kwargs,
    )
    if (
        inspection.status in _TERMINAL_STATES
        and inspection._strict_verified
        and inspection._strict_candidate
        and len(verified_bindings) == 1
    ):
        return replace(inspection, _verified_request_binding=verified_bindings[0])
    return inspection


def _inspect_d6_reserved_run_impl(
    state_root: Path,
    run_dir: Path,
    row: _RequestRow,
    manifest_bytes: bytes,
    *,
    updated_at: str,
    worker_status: WorkflowWorkerStatus | None,
    verified_bindings: list[StrictWorkflowRequestReservation],
    include_execution_evidence: bool = False,
) -> _RunInspection:
    """Project v3 roots from their reservation, native tree, and worker terminal."""
    from .d6_child_ledger_v2 import ChildInvocationLedgerV2
    from .d6_reservation import D6RootReservationCoordinator
    from .d6_tree_projection import project_d6_tree_status

    metadata = _StrictRunMetadata(
        run_format_version=3,
        reason_code="strict_execution_uncertain",
    )
    max_live_codex_jobs = 1
    verified_workspace: Path | None = None
    projection: Any | None = None

    def reconciliation(
        worker_state: str = "unknown",
        *,
        reason_code: str = "strict_execution_uncertain",
        timestamp: str = updated_at,
    ) -> _RunInspection:
        execution_occupied = (
            True if projection is None else projection._execution_occupied is not False
        )
        return _RunInspection(
            "needs_reconciliation",
            worker_state,
            None,
            None,
            None,
            timestamp,
            max_live_codex_jobs=max_live_codex_jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code=reason_code),
            _verified_workspace=verified_workspace,
            _execution_occupied=execution_occupied,
        )

    try:
        run_format = classify_readonly(
            state_root,
            row.run_id,
            manifest_bytes,
            expected_workflow_id=row.workflow_id,
            expected_request_digest=row.request_digest,
        )
        if run_format is not RunFormatVersion.STRICT_V3:
            return reconciliation(reason_code="run_integrity_invalid")
        reserved = D6RootReservationCoordinator(state_root, ()).verify_reserved_d6(
            row.run_id, historical_readonly=True
        )
        manifest = reserved.context.manifest
        max_live_codex_jobs = manifest.max_live_codex_jobs
        if (
            manifest.workflow_id != row.workflow_id
            or manifest.run_id != row.run_id
            or manifest.request_digest != row.request_digest
        ):
            return reconciliation(reason_code="run_integrity_invalid")
        verified_bindings.append(reserved.reservation)
        # historical_readonly validates the recorded root in both paths, not current allowed_roots.
        verified_workspace = Path(manifest.workspace_root)
        metadata = _StrictRunMetadata(
            run_format_version=3,
            contract_version=manifest.contract_version,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            reason_code="strict_execution_uncertain",
        )

        worker_state = "not_started"
        status_path = run_dir / "worker-entry-status.json"
        entry_status: dict[str, Any] | None = None
        if status_path.exists() or status_path.is_symlink():
            entry_status = _strict_json(_read_regular_file(status_path, limit=4096))
            if (
                type(entry_status) is not dict
                or set(entry_status) != {"state", "exit_code", "error_code"}
                or entry_status.get("state") not in {"running", "completed", "failed"}
                or (
                    entry_status.get("exit_code") is not None
                    and type(entry_status.get("exit_code")) is not int
                )
                or (
                    entry_status.get("error_code") is not None
                    and type(entry_status.get("error_code")) is not str
                )
            ):
                return reconciliation()
            worker_state = str(entry_status["state"])
            updated_at = _latest_file_time(updated_at, status_path)

        def refresh_entry_status() -> bool:
            nonlocal entry_status, worker_state, updated_at
            if not status_path.exists() and not status_path.is_symlink():
                entry_status = None
                worker_state = "not_started"
                return True
            try:
                refreshed = _strict_json(_read_regular_file(status_path, limit=4096))
            except Exception:
                return False
            if (
                type(refreshed) is not dict
                or set(refreshed) != {"state", "exit_code", "error_code"}
                or refreshed.get("state") not in {"running", "completed", "failed"}
                or (
                    refreshed.get("exit_code") is not None
                    and type(refreshed.get("exit_code")) is not int
                )
                or (
                    refreshed.get("error_code") is not None
                    and type(refreshed.get("error_code")) is not str
                )
            ):
                return False
            entry_status = refreshed
            worker_state = str(refreshed["state"])
            updated_at = _latest_file_time(updated_at, status_path)
            return True

        worker_observation = _d6_root_worker_observation(
            run_dir,
            row,
            worker_status,
        )

        def root_worker_is_live(observation: Any) -> bool:
            return observation.ownership_verified is True and observation.alive is True

        ledger = ChildInvocationLedgerV2(run_dir, reserved.context)
        authority_path = run_dir / "agent-authority.json"
        authority_json = (
            _read_regular_file(authority_path, limit=16 * 1024).decode("utf-8", errors="strict")
            if authority_path.exists() or authority_path.is_symlink()
            else None
        )
        if row.state == "failed_to_start" and _d6_prestart_failure_is_proven(
            run_dir,
            row,
            worker_status,
            ledger,
        ):
            return _RunInspection(
                "failed_to_start",
                worker_state,
                None,
                None,
                None,
                updated_at,
                max_live_codex_jobs=max_live_codex_jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code="strict_execution_invalid"),
                _terminal_evidence_verified=True,
                _execution_occupied=False,
                _verified_workspace=verified_workspace,
            )
        projection_kwargs: dict[str, Any] = {}
        if include_execution_evidence:
            projection_kwargs["include_execution_evidence"] = True
        projection = project_d6_tree_status(
            reserved.snapshot,
            ledger,
            run_dir / "dbos.sqlite",
            worker_observation,
            agent_authority_json=authority_json,
            historical_readonly=True,
            **projection_kwargs,
        )
        terminal_path = run_dir / "d6-terminal.json"
        terminal: dict[str, Any] | None = None
        if terminal_path.exists() or terminal_path.is_symlink():
            terminal = _strict_json(_read_regular_file(terminal_path, limit=_MAX_RESULT_BYTES))
            if type(terminal) is not dict:
                return reconciliation(worker_state)
            manifest = reserved.context.manifest
            binding_identity = {
                "definition_id": manifest.definition_id,
                "definition_revision": manifest.definition_revision,
                "source_sha256": manifest.source_sha256,
                "contract_version": manifest.contract_version,
                "contract_sha256": manifest.contract_sha256,
                "binding_digest": manifest.binding_digest,
                "normalized_input_sha256": manifest.normalized_input_sha256,
            }
            terminal_status = terminal.get("status")
            expected_keys = {
                "format_version",
                "status",
                "reason_code",
                "run_id",
                "workflow_id",
                "request_digest",
                "graph_sha256",
                "binding_identity",
            }
            expected_keys |= (
                {"result", "result_sha256"} if terminal_status == "succeeded" else set()
            )
            if (
                set(terminal) != expected_keys
                or type(terminal.get("format_version")) is not int
                or terminal["format_version"] != 1
                or terminal_status not in {"succeeded", "failed", "needs_reconciliation"}
                or terminal.get("run_id") != row.run_id
                or terminal.get("workflow_id") != row.workflow_id
                or terminal.get("request_digest") != manifest.request_digest
                or terminal.get("graph_sha256") != manifest.graph_sha256
                or (terminal_status == "succeeded" and terminal.get("reason_code") is not None)
                or canonical_json(terminal.get("binding_identity"))
                != canonical_json(binding_identity)
            ):
                return reconciliation(worker_state)
            updated_at = _latest_file_time(updated_at, terminal_path)

        if terminal is None:
            if projection.status == "succeeded":
                if (
                    entry_status is None
                    or entry_status.get("state") != "running"
                    or entry_status.get("exit_code") is not None
                    or entry_status.get("error_code") is not None
                    or not root_worker_is_live(worker_observation)
                    or not refresh_entry_status()
                ):
                    return reconciliation(worker_state)
                refreshed_observation = _d6_root_worker_observation(
                    run_dir,
                    row,
                    worker_status,
                )
                if (
                    entry_status is None
                    or entry_status.get("state") != "running"
                    or entry_status.get("exit_code") is not None
                    or entry_status.get("error_code") is not None
                    or not root_worker_is_live(refreshed_observation)
                ):
                    return reconciliation(worker_state)
                return _RunInspection(
                    "running",
                    worker_state,
                    None,
                    None,
                    None,
                    updated_at,
                    max_live_codex_jobs=max_live_codex_jobs,
                    _strict_verified=True,
                    _strict_candidate=True,
                    _strict_metadata=replace(metadata, reason_code=None),
                    _d6_agent_invocations=projection.agent_invocations,
                    _d6_execution_evidence=projection._execution_evidence,
                    _verified_workspace=verified_workspace,
                )
            if projection.status in {"starting", "running"}:
                if (
                    worker_observation.alive is True
                    and entry_status is None
                    and projection.status == "starting"
                ) or (
                    worker_observation.alive is True
                    and entry_status is not None
                    and entry_status["state"] == "running"
                    and entry_status["exit_code"] is None
                    and entry_status["error_code"] is None
                ):
                    return _RunInspection(
                        projection.status,
                        worker_state,
                        None,
                        None,
                        None,
                        updated_at,
                        max_live_codex_jobs=max_live_codex_jobs,
                        _strict_verified=True,
                        _strict_candidate=True,
                        _strict_metadata=replace(metadata, reason_code=None),
                        _d6_agent_invocations=projection.agent_invocations,
                        _d6_execution_evidence=projection._execution_evidence,
                        _verified_workspace=verified_workspace,
                    )
                return reconciliation(worker_state)
            if projection.status == "failed" and worker_observation.alive is True:
                if entry_status is not None and entry_status.get("state") == "running":
                    return _RunInspection(
                        "running",
                        worker_state,
                        None,
                        None,
                        None,
                        updated_at,
                        max_live_codex_jobs=max_live_codex_jobs,
                        _strict_verified=True,
                        _strict_candidate=True,
                        _strict_metadata=replace(metadata, reason_code=None),
                        _d6_agent_invocations=projection.agent_invocations,
                        _d6_execution_evidence=projection._execution_evidence,
                        _verified_workspace=verified_workspace,
                    )
            return reconciliation(worker_state)

        terminal_status = terminal["status"]
        if terminal_status == "succeeded":
            if projection.status != "succeeded" or type(projection.result) is not dict:
                return reconciliation(worker_state)
            from .contracts import CompiledContract

            root_revision = reserved.snapshot.revision(
                manifest.definition_id,
                manifest.definition_revision,
            )
            if type(root_revision.contract) is not CompiledContract:
                return reconciliation(worker_state)
            result = validate_output(
                root_revision.contract,
                terminal["result"],
            )
            if (
                canonical_json(result) != canonical_json(terminal["result"])
                or canonical_json(result) != canonical_json(projection.result)
                or terminal.get("result_sha256") != sha256_json(result)
            ):
                return reconciliation(worker_state)
            if (
                entry_status is not None
                and entry_status.get("state") == "running"
                and entry_status.get("exit_code") is None
                and entry_status.get("error_code") is None
                and root_worker_is_live(worker_observation)
            ):
                if not refresh_entry_status():
                    return reconciliation(worker_state)
                refreshed_observation = _d6_root_worker_observation(
                    run_dir,
                    row,
                    worker_status,
                )
                if (
                    entry_status is not None
                    and entry_status.get("state") == "running"
                    and entry_status.get("exit_code") is None
                    and entry_status.get("error_code") is None
                    and root_worker_is_live(refreshed_observation)
                ):
                    return _RunInspection(
                        "running",
                        worker_state,
                        None,
                        None,
                        None,
                        updated_at,
                        max_live_codex_jobs=max_live_codex_jobs,
                        _strict_verified=True,
                        _strict_candidate=True,
                        _strict_metadata=replace(metadata, reason_code=None),
                        _d6_agent_invocations=projection.agent_invocations,
                        _d6_execution_evidence=projection._execution_evidence,
                        _verified_workspace=verified_workspace,
                    )
            if (
                entry_status is None
                or entry_status.get("state") != "completed"
                or entry_status.get("exit_code") != 0
                or entry_status.get("error_code") is not None
            ):
                return reconciliation(worker_state)
            envelope = {
                "workflow_id": row.workflow_id,
                "run_id": row.run_id,
                "status": "succeeded",
                "result": result,
                "run_format_version": 3,
                "contract_version": manifest.contract_version,
                "contract_sha256": manifest.contract_sha256,
                "binding_digest": manifest.binding_digest,
            }
            return _RunInspection(
                "succeeded",
                worker_state,
                None,
                None,
                envelope,
                updated_at,
                max_live_codex_jobs=max_live_codex_jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code=None),
                _d6_agent_invocations=projection.agent_invocations,
                _d6_execution_evidence=projection._execution_evidence,
                _execution_occupied=projection._execution_occupied,
                _verified_workspace=verified_workspace,
            )

        reason_code = terminal.get("reason_code")
        operator_failed_terminal = (
            terminal_status == "failed" and reason_code == "strict_execution_failed"
        )
        if type(reason_code) is not str or (
            reason_code not in _STRICT_TERMINAL_REASON_CODES and not operator_failed_terminal
        ):
            return reconciliation(worker_state)
        if terminal_status == "needs_reconciliation" or reason_code == "strict_execution_uncertain":
            return reconciliation(worker_state, reason_code="strict_execution_uncertain")
        operator_reconciliation_verified = False
        if operator_failed_terminal:
            from .operator_reconciliation import _verified_operator_failed_terminal

            if not _verified_operator_failed_terminal(state_root, row, reserved):
                return reconciliation(worker_state)
            operator_reconciliation_verified = True
        if (
            terminal_status == "failed"
            and projection.status == "failed"
            and entry_status is not None
            and entry_status.get("state") == "failed"
            and entry_status.get("exit_code") == 1
            and entry_status.get("error_code") == "worker_exit_nonzero"
        ):
            return _RunInspection(
                "failed",
                worker_state,
                None,
                None,
                None,
                updated_at,
                max_live_codex_jobs=max_live_codex_jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code=reason_code),
                _d6_agent_invocations=projection.agent_invocations,
                _d6_execution_evidence=projection._execution_evidence,
                _execution_occupied=projection._execution_occupied,
                _operator_reconciliation_verified=operator_reconciliation_verified,
                _verified_workspace=verified_workspace,
            )
        return reconciliation(worker_state)
    except Exception:
        return reconciliation("unknown", reason_code="run_integrity_invalid")


def _d6_prestart_failure_is_proven(
    run_dir: Path,
    row: _RequestRow,
    worker_status: WorkflowWorkerStatus | None,
    ledger: Any,
) -> bool:
    if row.state != "failed_to_start" or _is_live_worker_status(worker_status, row.run_id):
        return False
    if _has_any_path(run_dir, _D6_PRESTART_ABSENT_FILES) or _has_any_matching_path(
        run_dir,
        ("*-worker-identity.json", "*.identity.json", "start-worker*", "recovery-worker*"),
    ):
        return False
    try:
        tree = ledger.read_tree_snapshot()
    except Exception:
        return False
    return not tree.records and not tree.receipts


def _d6_root_worker_observation(
    run_dir: Path,
    row: _RequestRow,
    worker_status: WorkflowWorkerStatus | None,
) -> Any:
    from .d6_tree_projection import D6RootWorkerObservationV1

    if worker_status is not None and (
        worker_status.run_id != row.run_id or worker_status.workflow_id != row.workflow_id
    ):
        return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
    worker_live = _is_live_worker_status(worker_status, row.run_id)
    worker_stopped = _d6_worker_status_proves_stopped(worker_status)
    if worker_status is not None and not worker_live and not worker_stopped:
        return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
    candidates: list[tuple[int, dict[str, Any]]] = []
    try:
        for name, expected_mode in (
            ("start-worker.json", "start"),
            ("recovery-worker.json", "recover"),
        ):
            path = run_dir / name
            if not path.exists() and not path.is_symlink():
                continue
            if _is_symlink_or_junction(path):
                return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
            value = _strict_json(_read_regular_file(path, limit=32 * 1024))
            if (
                type(value) is not dict
                or value.get("mode") != expected_mode
                or value.get("run_dir") != str(run_dir)
                or value.get("workflow_id") != row.workflow_id
                or type(value.get("pid")) is not int
                or value["pid"] <= 0
                or type(value.get("parent_pid")) is not int
                or value["parent_pid"] <= 0
                or value["pid"] == value["parent_pid"]
                or type(value.get("creation_time_100ns")) is not int
                or value["creation_time_100ns"] <= 0
                or type(value.get("image_path")) is not str
                or not value["image_path"].strip()
            ):
                return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
            candidates.append((path.stat().st_mtime_ns, value))
        if not candidates:
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
        _, latest = max(candidates, key=lambda item: item[0])
        if worker_status is not None and latest["parent_pid"] != worker_status.pid:
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
        from .process_identity import get_process_identity

        actual = get_process_identity(latest["pid"])
        if (
            actual is not None
            and actual.get("creation_time_100ns") != latest["creation_time_100ns"]
        ):
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
        if actual is None or actual.get("active") is False:
            if worker_status is None:
                worker_status = _d6_persisted_worker_exit_status(run_dir, row, latest)
                worker_stopped = _d6_worker_status_proves_stopped(worker_status)
            if worker_status is not None and latest["parent_pid"] != worker_status.pid:
                return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
            return D6RootWorkerObservationV1(
                ownership_verified=worker_stopped,
                alive=False if worker_stopped else None,
            )
        actual_image_path = actual.get("image_path")
        if actual.get("active") is not True or actual.get("parent_pid") != latest["parent_pid"]:
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
        if type(actual_image_path) is not str or os.path.normcase(
            actual_image_path
        ) != os.path.normcase(latest["image_path"]):
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)
        return D6RootWorkerObservationV1(ownership_verified=True, alive=True)
    except Exception:
        return D6RootWorkerObservationV1(ownership_verified=False, alive=None)


def _d6_worker_status_proves_stopped(status: WorkflowWorkerStatus | None) -> bool:
    if (
        status is None
        or status.state not in {"completed", "failed", "stopped"}
        or type(status.pid) is not int
        or status.pid <= 0
        or type(status.returncode) is not int
    ):
        return False
    if status.state == "completed":
        return status.returncode == 0
    if status.state == "failed":
        return status.returncode != 0
    return True


def _d6_persisted_worker_exit_status(
    run_dir: Path,
    row: _RequestRow,
    identity: Mapping[str, Any],
) -> WorkflowWorkerStatus | None:
    """Recover one exact terminal manager observation from the durable lifecycle log."""
    try:
        events = read_lifecycle_events(
            run_dir,
            source="bridge",
            expected_run_id=row.run_id,
        )
    except Exception:
        return None
    if not events:
        return None

    mode = identity.get("mode")
    parent_pid = identity.get("parent_pid")
    if mode not in {"start", "recover"} or type(parent_pid) is not int or parent_pid <= 0:
        return None

    matching: list[WorkflowWorkerStatus] = []
    for exit_index, exited in enumerate(events):
        launch_id = exited.get("launch_id")
        returncode = exited.get("returncode")
        state = exited.get("state")
        if (
            exited.get("event") != "worker_exited"
            or exited.get("workflow_id") != row.workflow_id
            or exited.get("mode") != mode
            or exited.get("pid") != parent_pid
            or type(launch_id) is not str
            or not launch_id
            or state not in {"completed", "failed", "stopped"}
            or type(returncode) is not int
            or (state == "completed" and returncode != 0)
            or (state == "failed" and returncode == 0)
        ):
            continue
        requested_indexes = [
            index
            for index, event in enumerate(events[:exit_index])
            if event.get("event") == "worker_launch_requested"
            and event.get("workflow_id") == row.workflow_id
            and event.get("mode") == mode
            and event.get("launch_id") == launch_id
        ]
        spawned_indexes = [
            index
            for index, event in enumerate(events[:exit_index])
            if event.get("event") == "worker_spawn_succeeded"
            and event.get("workflow_id") == row.workflow_id
            and event.get("mode") == mode
            and event.get("launch_id") == launch_id
            and event.get("pid") == parent_pid
        ]
        if (
            len(requested_indexes) == 1
            and len(spawned_indexes) == 1
            and requested_indexes[0] < spawned_indexes[0] < exit_index
        ):
            matching.append(
                WorkflowWorkerStatus(
                    run_id=row.run_id,
                    state=state,
                    pid=parent_pid,
                    returncode=returncode,
                    workflow_id=row.workflow_id,
                    launch_id=launch_id,
                )
            )
    return matching[0] if len(matching) == 1 else None


def _two_job_task_identities(definition: Any) -> tuple[str, str]:
    from .interpreter import _strict_codex_job_task_identities

    identities = _strict_codex_job_task_identities(definition, {}, 2)
    if len(identities) != 2:
        raise ValueError("two-job workflow task list is invalid")
    return identities[0], identities[1]


def _strict_binding_identity(verification: Any) -> dict[str, object]:
    manifest = verification.manifest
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


def _inspect_strict_reserved_run(
    run_dir: Path,
    row: _RequestRow,
    verification: Any,
    *,
    updated_at: str,
    allowed_roots: tuple[str, ...],
    worker_status: WorkflowWorkerStatus | None,
) -> _RunInspection:
    """Project only reserved strict evidence and the worker's bound terminal file."""
    manifest = verification.manifest
    definition_revision = verification._definition
    metadata = _strict_metadata_from_verification(
        verification, reason_code="strict_execution_uncertain"
    )
    max_jobs = manifest.max_live_codex_jobs

    def reconciliation(
        worker_state: str = "unknown",
        *,
        reason_code: str = "strict_execution_uncertain",
        jobs: tuple[WorkflowJobSnapshot, ...] = (),
        job_id: str | None = None,
        thread_id: str | None = None,
        timestamp: str = updated_at,
    ) -> _RunInspection:
        return _RunInspection(
            "needs_reconciliation",
            worker_state,
            job_id,
            thread_id,
            None,
            timestamp,
            max_live_codex_jobs=max_jobs,
            jobs=jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code=reason_code),
        )

    if (
        definition_revision is None
        or definition_revision.contract is None
        or verification.reservation_verified is not True
    ):
        return reconciliation(reason_code="run_integrity_invalid")

    timestamp = updated_at
    worker_state = "not_started"
    entry_status: dict[str, Any] | None = None
    status_path = run_dir / "worker-entry-status.json"

    def read_entry_status() -> dict[str, Any] | None:
        if not status_path.exists() and not status_path.is_symlink():
            return None
        raw_status = _strict_json(_read_regular_file(status_path, limit=4096))
        if (
            not isinstance(raw_status, dict)
            or set(raw_status) != {"state", "exit_code", "error_code"}
            or raw_status.get("state") not in {"running", "completed", "failed"}
            or (
                raw_status.get("exit_code") is not None
                and type(raw_status.get("exit_code")) is not int
            )
            or (
                raw_status.get("error_code") is not None
                and type(raw_status.get("error_code")) is not str
            )
        ):
            raise ValueError
        return raw_status

    try:
        entry_status = read_entry_status()
        if entry_status is not None:
            worker_state = str(entry_status["state"])
            timestamp = _latest_file_time(timestamp, status_path)
    except (OSError, ValueError, TypeError):
        return reconciliation()

    startup_seen = False
    for startup_name in ("start-worker.json", "recovery-worker.json"):
        startup_path = run_dir / startup_name
        if not startup_path.exists() and not startup_path.is_symlink():
            continue
        try:
            startup = _strict_json(_read_regular_file(startup_path, limit=32 * 1024))
            if (
                not isinstance(startup, dict)
                or startup.get("workflow_id") != row.workflow_id
                or startup.get("run_dir") != str(run_dir)
                or startup.get("mode")
                != ("start" if startup_name.startswith("start") else "recover")
                or type(startup.get("pid")) is not int
                or startup["pid"] <= 0
                or type(startup.get("creation_time_100ns")) is not int
                or type(startup.get("image_path")) is not str
            ):
                raise ValueError
            startup_seen = True
            timestamp = _latest_file_time(timestamp, startup_path)
        except (OSError, ValueError, TypeError):
            return reconciliation(worker_state)

    dbos_path = run_dir / "dbos.sqlite"
    try:
        dbos_present = dbos_path.exists() or dbos_path.is_symlink()
        dbos_status = (
            _read_dbos_status(
                dbos_path,
                row.workflow_id,
                reject_incomplete_schema=True,
            )
            if dbos_present
            else None
        )
    except (OSError, sqlite3.Error, ValueError, WorkflowServiceUnavailable):
        return reconciliation(worker_state)
    dbos_initializing = dbos_present and dbos_status is None

    jobs: tuple[WorkflowJobSnapshot, ...] = ()
    records: tuple[dict[str, Any], ...] = ()
    expected: tuple[str, ...] = ()
    job_reconciliation = False
    job_id: str | None = None
    thread_id: str | None = None
    definition = definition_revision.definition
    try:
        task_classification = classify_task_tree(definition, strict_contract=True)
    except TaskTreeClassificationError:
        return reconciliation(reason_code="run_integrity_invalid")
    has_codex_jobs = task_classification.kind is StrictTaskTreeKind.STRICT_CODEX_JOB
    has_agents = task_classification.kind is StrictTaskTreeKind.STRICT_AGENT
    derived_execution: dict[str, Any] | None = None
    if manifest.derived_execution_sha256 is not None:
        try:
            from .strict_executor import _load_verified_derived_execution

            derived_execution = _load_verified_derived_execution(
                state_root=str(run_dir.parent),
                run_id=row.run_id,
                allowed_roots=list(allowed_roots),
                manifest=manifest,
                definition=definition,
            )
        except Exception:
            return reconciliation(worker_state, reason_code="strict_execution_uncertain")
    agent_records: tuple[Any, ...] = ()
    if has_agents:
        try:
            agent_records = _read_verified_agent_invocations(
                run_dir,
                manifest,
                definition_revision,
            )
        except Exception:
            return reconciliation(reason_code="strict_execution_uncertain")
    jobs_path = run_dir / "codex_jobs.sqlite"
    if has_agents and (jobs_path.exists() or jobs_path.is_symlink()):
        return reconciliation(worker_state, reason_code="run_integrity_invalid")
    if has_codex_jobs:
        if not (jobs_path.exists() or jobs_path.is_symlink()):
            if dbos_status in {"SUCCESS", "SUCCEEDED", "ERROR", "CANCELLED", "FAILED"}:
                return reconciliation(worker_state)
        else:
            try:
                if max_jobs == 2:
                    expected = _two_job_task_identities(definition)
                elif max_jobs == 3:
                    expected = _three_job_task_identities(
                        definition, verification._normalized_input
                    )
                else:
                    from .interpreter import _strict_codex_job_task_identities

                    expected = _strict_codex_job_task_identities(
                        definition, verification._normalized_input, max_jobs
                    )
                if not expected:
                    raise ValueError
                records, job_reconciliation = _read_codex_jobs(
                    jobs_path,
                    row.workflow_id,
                    expected,
                    max_jobs=max_jobs,
                )
                jobs = tuple(
                    WorkflowJobSnapshot(
                        job_id=str(job["job_id"]),
                        task_identity=str(job["task_identity"]),
                        state=str(job["state"]),
                        thread_id=_optional_string(job.get("thread_id")),
                        turn_id=_optional_string(job.get("turn_id")),
                    )
                    for job in records
                )
                if jobs:
                    job_id = jobs[-1].job_id
                    thread_id = jobs[-1].thread_id
            except (OSError, sqlite3.Error, ValueError, TypeError, WorkflowServiceUnavailable):
                return reconciliation(worker_state)
    elif not has_agents and (jobs_path.exists() or jobs_path.is_symlink()):
        return reconciliation(worker_state, reason_code="run_integrity_invalid")

    if job_reconciliation or any(job["state"] == "MAYBE_SENT" for job in records):
        return reconciliation(worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id)

    def pending_terminal_publication() -> _RunInspection | None:
        if (
            entry_status is None
            or entry_status.get("state") != "running"
            or entry_status.get("exit_code") is not None
            or entry_status.get("error_code") is not None
            or not startup_seen
            or dbos_status not in {"SUCCESS", "SUCCEEDED"}
            or not _is_live_worker_status(worker_status, row.run_id)
            or (has_codex_jobs and len(records) != len(expected))
            or any(job["state"] != "SUCCEEDED" for job in records)
            or (has_agents and any(record.result_json is None for record in agent_records))
        ):
            return None
        return _RunInspection(
            "running",
            "running",
            job_id,
            thread_id,
            None,
            timestamp,
            max_live_codex_jobs=max_jobs,
            jobs=jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code=None),
        )

    terminal_path = run_dir / "strict-terminal.json"
    terminal: dict[str, Any] | None = None
    if terminal_path.exists() or terminal_path.is_symlink():
        try:
            terminal = _strict_json(_read_regular_file(terminal_path, limit=_MAX_RESULT_BYTES))
            if not isinstance(terminal, dict):
                raise ValueError
            common_fields = {
                "format_version",
                "status",
                "reason_code",
                "run_id",
                "workflow_id",
                "binding_identity",
            }
            terminal_status = terminal.get("status")
            expected_fields = common_fields | (
                {"result"} if terminal_status == "succeeded" else set()
            )
            if (
                set(terminal) != expected_fields
                or type(terminal.get("format_version")) is not int
                or terminal["format_version"] != 1
                or terminal_status not in {"succeeded", "failed", "needs_reconciliation"}
                or terminal.get("run_id") != row.run_id
                or terminal.get("workflow_id") != row.workflow_id
                or _canonical_json(terminal.get("binding_identity"))
                != _canonical_json(_strict_binding_identity(verification))
            ):
                raise ValueError
            if terminal_status == "succeeded":
                if terminal.get("reason_code") is not None:
                    raise ValueError
            elif (
                type(terminal.get("reason_code")) is not str
                or terminal["reason_code"] not in _STRICT_TERMINAL_REASON_CODES
            ):
                raise ValueError
            timestamp = _latest_file_time(timestamp, terminal_path)
        except (OSError, ValueError, TypeError):
            return reconciliation(worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id)

    if terminal is not None:
        terminal_status = terminal["status"]
        if terminal_status == "succeeded":
            if worker_state == "running":
                try:
                    latest_entry_status = read_entry_status()
                except (OSError, ValueError, TypeError):
                    return reconciliation(
                        worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id
                    )
                if latest_entry_status is None:
                    return reconciliation(
                        worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id
                    )
                entry_status = latest_entry_status
                worker_state = str(latest_entry_status["state"])
                timestamp = _latest_file_time(timestamp, status_path)
                if worker_state == "running":
                    try:
                        validate_strict_workflow_output(
                            terminal["result"],
                            contract=definition_revision.contract,
                            definition=definition,
                            derived_execution=derived_execution,
                            derived_execution_sha256=manifest.derived_execution_sha256,
                        )
                    except DerivedOutputBindingMismatch:
                        return reconciliation(
                            worker_state,
                            reason_code="strict_execution_uncertain",
                            jobs=jobs,
                            job_id=job_id,
                            thread_id=thread_id,
                        )
                    except (
                        ContractOutputInvalid,
                        ContractResourceLimit,
                        ValueError,
                        TypeError,
                    ):
                        return reconciliation(
                            worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id
                        )
                    pending = pending_terminal_publication()
                    if pending is not None:
                        return pending
                    return reconciliation(
                        worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id
                    )
            if (
                worker_state != "completed"
                or entry_status is None
                or entry_status.get("exit_code") != 0
                or entry_status.get("error_code") is not None
                or not startup_seen
                or dbos_status not in {"SUCCESS", "SUCCEEDED"}
                or (has_codex_jobs and len(records) != len(expected))
                or any(job["state"] != "SUCCEEDED" for job in records)
                or (has_agents and any(record.result_json is None for record in agent_records))
            ):
                return reconciliation(worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id)
            try:
                result_value = validate_strict_workflow_output(
                    terminal["result"],
                    contract=definition_revision.contract,
                    definition=definition,
                    derived_execution=derived_execution,
                    derived_execution_sha256=manifest.derived_execution_sha256,
                )
            except DerivedOutputBindingMismatch:
                return reconciliation(
                    worker_state,
                    reason_code="strict_execution_uncertain",
                    jobs=jobs,
                    job_id=job_id,
                    thread_id=thread_id,
                )
            except (ContractOutputInvalid, ContractResourceLimit, ValueError, TypeError):
                return _RunInspection(
                    "failed",
                    worker_state,
                    job_id,
                    thread_id,
                    None,
                    timestamp,
                    max_live_codex_jobs=max_jobs,
                    jobs=jobs,
                    _strict_verified=True,
                    _strict_candidate=True,
                    _strict_metadata=replace(metadata, reason_code="output_contract_violation"),
                    _terminal_evidence_verified=_agent_records_have_terminal_results(agent_records),
                )
            result_envelope: dict[str, Any] = {
                "workflow_id": row.workflow_id,
                "run_id": row.run_id,
                "status": "succeeded",
                "result": result_value,
                "run_format_version": manifest.run_format_version,
                "contract_version": manifest.contract_version,
                "contract_sha256": manifest.contract_sha256,
                "binding_digest": manifest.binding_digest,
            }
            return _RunInspection(
                "succeeded",
                worker_state,
                job_id,
                thread_id,
                result_envelope,
                timestamp,
                max_live_codex_jobs=max_jobs,
                jobs=jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code=None),
                _terminal_evidence_verified=_agent_records_have_terminal_results(agent_records),
            )
        reason_code = terminal["reason_code"]
        if terminal_status == "needs_reconciliation" or reason_code == "strict_execution_uncertain":
            return reconciliation(
                worker_state,
                reason_code="strict_execution_uncertain",
                jobs=jobs,
                job_id=job_id,
                thread_id=thread_id,
                timestamp=timestamp,
            )
        dbos_failure_confirmed = dbos_status in {"ERROR", "CANCELLED", "FAILED"}
        output_contract_rejected = reason_code == "output_contract_violation" and dbos_status in {
            "SUCCESS",
            "SUCCEEDED",
        }
        if (
            worker_state == "failed"
            and (dbos_failure_confirmed or output_contract_rejected)
            and all(job["state"] in {"SUCCEEDED", "FAILED"} for job in records)
        ):
            return _RunInspection(
                "failed",
                worker_state,
                job_id,
                thread_id,
                None,
                timestamp,
                max_live_codex_jobs=max_jobs,
                jobs=jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code=reason_code),
                _terminal_evidence_verified=_agent_records_have_terminal_results(agent_records),
            )
        return reconciliation(worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id)

    if worker_state == "failed" and entry_status is not None and not startup_seen:
        if _is_live_worker_status(worker_status, row.run_id):
            return reconciliation(worker_state, timestamp=timestamp)
        if (
            entry_status.get("error_code")
            in {
                "invalid_config",
                "missing_workflows_extra",
                "missing_control_token",
            }
            and dbos_status is None
        ):
            return _RunInspection(
                "failed_to_start",
                "failed",
                None,
                None,
                None,
                timestamp,
                max_live_codex_jobs=max_jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code="strict_execution_invalid"),
            )
        try:
            prestart_proven = _verified_prestart_failure(
                run_dir,
                row,
                verification,
                task_classification,
                entry_status,
                dbos_status=dbos_status,
                jobs_path=jobs_path,
                jobs=records,
                job_reconciliation=job_reconciliation,
                agent_records=agent_records,
                allowed_roots=allowed_roots,
            )
        except Exception:
            prestart_proven = False
        if prestart_proven:
            return _RunInspection(
                "failed_to_start",
                "failed",
                None,
                None,
                None,
                timestamp,
                max_live_codex_jobs=max_jobs,
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=replace(metadata, reason_code="strict_execution_invalid"),
            )
        return reconciliation(worker_state, timestamp=timestamp)

    if dbos_status in {"ERROR", "CANCELLED", "FAILED", "RETRIES_EXCEEDED"}:
        return reconciliation(worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id)
    if dbos_status in {"PENDING", "ENQUEUED", "RUNNING"}:
        return _RunInspection(
            "running" if startup_seen or row.state == "running" else "starting",
            worker_state,
            job_id,
            thread_id,
            None,
            timestamp,
            max_live_codex_jobs=max_jobs,
            jobs=jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code=None),
        )
    if dbos_status in {"SUCCESS", "SUCCEEDED"}:
        pending = pending_terminal_publication()
        if pending is not None:
            return pending
        return reconciliation(worker_state, jobs=jobs, job_id=job_id, thread_id=thread_id)
    if (
        dbos_status is None
        and startup_seen
        and worker_state == "running"
        and _is_live_worker_status(worker_status, row.run_id)
        and _pre_dbos_starting_evidence_is_consistent(
            run_dir,
            verification,
            task_classification,
            entry_status,
            agent_records,
            records,
            jobs,
            job_reconciliation,
            dbos_initializing=dbos_initializing,
        )
    ):
        return _RunInspection(
            "starting",
            worker_state,
            job_id,
            thread_id,
            None,
            timestamp,
            max_live_codex_jobs=max_jobs,
            jobs=jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code=None),
        )
    if (
        row.state == "starting"
        and worker_state in {"not_started", "running"}
        and dbos_status is None
        and _is_live_worker_status(worker_status, row.run_id)
        and _pre_dbos_starting_evidence_is_consistent(
            run_dir,
            verification,
            task_classification,
            entry_status,
            agent_records,
            records,
            jobs,
            job_reconciliation,
            dbos_initializing=dbos_initializing,
        )
    ):
        return _RunInspection(
            "starting",
            worker_state,
            None,
            None,
            None,
            timestamp,
            max_live_codex_jobs=max_jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code=None),
        )
    if row.state == "failed_to_start":
        return _RunInspection(
            "failed_to_start",
            worker_state,
            None,
            None,
            None,
            timestamp,
            max_live_codex_jobs=max_jobs,
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=replace(metadata, reason_code="strict_execution_invalid"),
        )
    return reconciliation(
        "unknown" if worker_state == "not_started" else worker_state,
        jobs=jobs,
        job_id=job_id,
        thread_id=thread_id,
    )


def _pre_dbos_starting_evidence_is_consistent(
    run_dir: Path,
    verification: Any,
    task_classification: Any,
    entry_status: dict[str, Any] | None,
    agent_records: tuple[Any, ...],
    job_records: tuple[dict[str, Any], ...],
    jobs: tuple[WorkflowJobSnapshot, ...],
    job_reconciliation: bool,
    *,
    dbos_initializing: bool,
) -> bool:
    """Reject pre-DBOS pending projections when execution evidence already exists."""
    dbos_paths = (
        "dbos.sqlite",
        "dbos.sqlite-wal",
        "dbos.sqlite-shm",
        "dbos.sqlite-journal",
    )
    if dbos_initializing:
        dbos_path = run_dir / "dbos.sqlite"
        if (
            dbos_path.is_symlink()
            or not dbos_path.is_file()
            or any((run_dir / name).is_symlink() for name in dbos_paths[1:])
        ):
            return False
    elif _has_any_path(run_dir, dbos_paths):
        return False
    if (
        verification.mutation_count != 0
        or agent_records
        or job_records
        or jobs
        or job_reconciliation
        or (
            entry_status is not None
            and (
                entry_status.get("state") != "running"
                or entry_status.get("exit_code") is not None
                or entry_status.get("error_code") is not None
            )
        )
        or _has_any_path(
            run_dir,
            (
                "strict-terminal.json",
                "result.json",
                "task-events.jsonl",
                "jobs.sqlite",
                "jobs.sqlite-wal",
                "jobs.sqlite-shm",
            ),
        )
    ):
        return False

    has_agents = task_classification.kind is StrictTaskTreeKind.STRICT_AGENT
    has_codex_jobs = task_classification.kind is StrictTaskTreeKind.STRICT_CODEX_JOB
    agent_database_paths = (
        "agent_invocations.sqlite",
        "agent_invocations.sqlite-wal",
        "agent_invocations.sqlite-shm",
        "agent_invocations.sqlite-journal",
    )
    codex_job_database_paths = (
        "codex_jobs.sqlite",
        "codex_jobs.sqlite-wal",
        "codex_jobs.sqlite-shm",
        "codex_jobs.sqlite-journal",
    )
    if not has_agents and _has_any_path(run_dir, agent_database_paths):
        return False
    if not has_codex_jobs and _has_any_path(run_dir, codex_job_database_paths):
        return False
    if has_agents:
        try:
            ledger = open_agent_ledger_for_manifest(run_dir, verification.manifest)
            if ledger.list_owned_handles(limit=1):
                return False
        except Exception:
            return False
    return True


_WORKER_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z", re.ASCII)
_D6_PRESTART_ABSENT_FILES = (
    "dbos.sqlite",
    "dbos.sqlite-wal",
    "dbos.sqlite-shm",
    "dbos.sqlite-journal",
    "d6-terminal.json",
    "worker-entry-status.json",
    "worker-entry-status.json.tmp",
    "worker-lifecycle.jsonl",
    "initial-worker-heartbeat.jsonl",
    "task-events.jsonl",
)
_PRESTART_ABSENT_FILES = (
    "dbos.sqlite",
    "dbos.sqlite-wal",
    "dbos.sqlite-shm",
    "dbos.sqlite-journal",
    "strict-terminal.json",
    "result.json",
    "start-worker.json",
    "recovery-worker.json",
    "worker-lifecycle.jsonl",
    "initial-worker-heartbeat.jsonl",
    "task-events.jsonl",
    "jobs.sqlite",
    "jobs.sqlite-wal",
    "jobs.sqlite-shm",
    "worker-entry-status.json.tmp",
)


def _verified_prestart_failure(
    run_dir: Path,
    row: _RequestRow,
    verification: Any,
    task_classification: Any,
    entry_status: dict[str, Any],
    *,
    dbos_status: str | None,
    jobs_path: Path,
    jobs: tuple[dict[str, Any], ...],
    job_reconciliation: bool,
    agent_records: tuple[Any, ...],
    allowed_roots: tuple[str, ...],
) -> bool:
    """Prove a strict entry failure occurred before any workflow execution."""
    exit_code = entry_status.get("exit_code")
    error_code = entry_status.get("error_code")
    manifest = verification.manifest
    if (
        dbos_status is not None
        or entry_status.get("state") != "failed"
        or type(exit_code) is not int
        or exit_code == 0
        or type(error_code) is not str
        or _WORKER_ERROR_CODE.fullmatch(error_code) is None
        or verification.reservation_verified is not True
        or verification.mutation_count != 0
        or verification.frame_count != 1
        or verification.state_count != 0
        or agent_records
        or jobs
        or job_reconciliation
        or _has_any_path(run_dir, _PRESTART_ABSENT_FILES)
        or _has_any_matching_path(run_dir, ("*-worker-identity.json", "*.identity.json"))
        or _has_any_matching_path(run_dir, ("start-worker*", "recovery-worker*"))
    ):
        return False

    has_agents = task_classification.kind is StrictTaskTreeKind.STRICT_AGENT
    has_codex_jobs = task_classification.kind is StrictTaskTreeKind.STRICT_CODEX_JOB
    agent_database = run_dir / "agent_invocations.sqlite"
    if has_agents:
        try:
            ledger = open_agent_ledger_for_manifest(run_dir, manifest)
            if ledger.list_owned_handles(limit=1):
                return False
        except Exception:
            return False
    elif _path_exists(agent_database):
        return False

    if has_codex_jobs:
        if _path_exists(jobs_path) and (jobs or job_reconciliation):
            return False
    elif _path_exists(jobs_path):
        return False

    if (
        read_lifecycle_events(
            run_dir,
            source="worker",
            expected_run_id=row.run_id,
        )
        is not None
    ):
        return False
    bridge_events = read_lifecycle_events(
        run_dir,
        source="bridge",
        expected_run_id=row.run_id,
    )
    if not bridge_events:
        return False
    if any(event.get("workflow_id") != row.workflow_id for event in bridge_events):
        return False
    if any(
        event.get("event") == "workflow_state_changed"
        and event.get("state") in {"running", "succeeded", "failed"}
        for event in bridge_events
    ):
        return False
    for event in bridge_events:
        event_name = event.get("event")
        if isinstance(event_name, str) and event_name.startswith(
            ("shutdown_", "worker_shutdown_", "worker_terminate_", "worker_kill_")
        ):
            return False

    launch_events = [
        event
        for event in bridge_events
        if event.get("event")
        in {
            "worker_launch_requested",
            "worker_spawn_succeeded",
            "worker_spawn_failed",
            "worker_spawn_outcome_unknown",
            "worker_exited",
        }
    ]
    if [event.get("event") for event in launch_events] != [
        "worker_launch_requested",
        "worker_spawn_succeeded",
        "worker_exited",
    ]:
        return False
    requested, spawned, exited = launch_events
    launch_id = requested.get("launch_id")
    pid = spawned.get("pid")
    if (
        type(launch_id) is not str
        or requested.get("mode") != "start"
        or spawned.get("mode") != "start"
        or exited.get("mode") != "start"
        or spawned.get("launch_id") != launch_id
        or exited.get("launch_id") != launch_id
        or type(pid) is not int
        or pid <= 0
        or exited.get("pid") != pid
        or exited.get("state") != "failed"
        or exited.get("shutdown_requested") is not False
        or type(exited.get("returncode")) is not int
        or exited.get("returncode") == 0
        or exited.get("returncode") != exit_code
    ):
        return False

    config_paths = tuple(run_dir.glob("worker-config-*.json"))
    if len(config_paths) != 1 or config_paths[0].name != f"worker-config-{launch_id}.json":
        return False
    config_path = config_paths[0]
    if _is_symlink_or_junction(config_path):
        return False
    try:
        config_info = os.lstat(config_path)
        if not stat.S_ISREG(config_info.st_mode) or config_info.st_size > 32 * 1024:
            return False
        config = _strict_json(config_path.read_bytes())
    except (OSError, TypeError, ValueError):
        return False

    expected_mode = (
        "authorized_agent" if has_agents else "authorized_codex" if has_codex_jobs else "isolated"
    )
    expected_config_keys = {
        "version",
        "mode",
        "workspace_root",
        "allowed_roots",
        "shutdown_file",
        "strict_runtime",
        "execution_mode",
        "codex_bridge_port",
    }
    if has_agents:
        expected_config_keys.add("strict_agent_enabled")
    expected_port = config.get("codex_bridge_port") if isinstance(config, dict) else None
    saved_allowed_roots = config.get("allowed_roots") if isinstance(config, dict) else None
    workspace_allowed_by_both_root_sets = False
    if (
        isinstance(saved_allowed_roots, list)
        and saved_allowed_roots
        and all(
            isinstance(root, str)
            and root
            and Path(root).is_absolute()
            and ".." not in Path(root).parts
            for root in saved_allowed_roots
        )
    ):
        try:
            saved_workspace = AllowedPathPolicy(tuple(saved_allowed_roots)).validate_cwd(
                manifest.workspace_root
            )
            current_workspace = AllowedPathPolicy(allowed_roots).validate_cwd(
                manifest.workspace_root
            )
            workspace_allowed_by_both_root_sets = os.path.normcase(
                saved_workspace
            ) == os.path.normcase(current_workspace)
        except (OSError, PathPolicyError, RuntimeError, ValueError):
            workspace_allowed_by_both_root_sets = False
    if (
        not isinstance(config, dict)
        or set(config) != expected_config_keys
        or type(config.get("version")) is not int
        or config.get("version") != 2
        or config.get("mode") != "start"
        or config.get("workspace_root") != manifest.workspace_root
        or not workspace_allowed_by_both_root_sets
        or config.get("shutdown_file") != f"worker-shutdown-{launch_id}.request"
        or config.get("strict_runtime") is not True
        or config.get("execution_mode") != expected_mode
        or (has_agents and config.get("strict_agent_enabled") is not True)
        or (expected_mode == "isolated" and expected_port is not None)
        or (
            expected_mode != "isolated"
            and (type(expected_port) is not int or not 1 <= expected_port <= 65535)
        )
        or _path_exists(run_dir / f"worker-shutdown-{launch_id}.request")
    ):
        return False
    return True


def _path_exists(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _has_any_path(run_dir: Path, names: tuple[str, ...]) -> bool:
    return any(_path_exists(run_dir / name) for name in names)


def _has_any_matching_path(run_dir: Path, patterns: tuple[str, ...]) -> bool:
    try:
        return any(path for pattern in patterns for path in run_dir.glob(pattern))
    except OSError:
        return True


def _read_verified_agent_invocations(
    run_dir: Path,
    manifest: Any,
    definition_revision: StrictDefinitionRevision,
) -> tuple[Any, ...]:
    """Read every Agent row and validate it against the pinned task tree."""
    definition = definition_revision.definition
    inspection, target_context = inspect_agent_ledger_binding(run_dir, manifest)
    ledger = AgentInvocationLedger(run_dir, inspection.binding_identity, target_context)
    from .strict_executor import _strict_task_map

    tasks = definition.get("do")
    if type(tasks) is list:
        from .structured_loops import _has_d5_syntax, compile_structured_loop_plan

        if _has_d5_syntax(tasks):
            contract = definition_revision.contract
            if contract is None:
                raise AgentLedgerIntegrityError("Agent definition contract is unavailable")
            d5_plan = compile_structured_loop_plan(definition, strict_contract=contract)
            if not d5_plan.is_d5_revision:
                raise AgentLedgerIntegrityError("Agent D5 plan is not pinned")
            pinned = _strict_task_map(
                definition,
                execution_mode="authorized_agent",
                d5_plan=d5_plan,
                d5_contract=contract,
            )
        else:
            pinned = _strict_task_map(definition, execution_mode="authorized_agent")
    else:
        pinned = _strict_task_map(definition, execution_mode="authorized_agent")
    collected: list[Any] = []
    after: tuple[int, str] | None = None
    while True:
        page = ledger.list_invocations(limit=100, after=after)
        for record in page:
            task = pinned.get(record.node_pointer)
            if task is None or task[1] != "call" or task[2].get("call") != "codexbridge-agent":
                raise AgentLedgerIntegrityError("Agent invocation is not pinned to a task")
            wire = task[2].get("with")
            expected_operation = wire.get("operation", "invoke") if type(wire) is dict else None
            request = record.request
            if (
                expected_operation != record.operation
                or request.operation != record.operation
                or request.provider != "codex"
                or request.target != "default"
                or canonical_json(request.target_identity)
                != canonical_json(target_context.to_dict())
                or record.invocation_id
                != ledger.invocation_id_for(record.node_pointer, record.iteration_vector)
            ):
                raise AgentLedgerIntegrityError("Agent invocation does not match its pinned task")
            if record.result_json is not None:
                result = AgentResult.from_json(record.result_json)
                if (
                    result.invocation_id != record.invocation_id
                    or result.operation != record.operation
                    or result.provider != "codex"
                    or result.target != "default"
                ):
                    raise AgentLedgerIntegrityError("Agent result identity is invalid")
            collected.append(record)
        if len(page) < 100:
            break
        last = page[-1]
        after = (last.created_ms, last.invocation_id)
    return tuple(collected)


def _open_readonly_agent_ledger_for_workflow(
    state_root: Path,
    allowed_roots: tuple[str, ...],
    workflow_id: str,
    *,
    worker_status: WorkflowWorkerStatus | None,
) -> tuple[_RequestRow, AgentInvocationLedger | None, _RunInspection]:
    row = _find_workflow(state_root, workflow_id)
    if row is None:
        raise WorkflowNotFoundError("workflow was not found")
    run_dir = _validated_run_directory(state_root, row.run_id)
    inspection = _inspect_run(
        state_root,
        row,
        allowed_roots=allowed_roots,
        worker_status=worker_status,
    )
    if inspection.status == "needs_reconciliation":
        raise WorkflowReconciliationRequired(_snapshot_from_inspection(row, inspection))
    if (
        inspection._strict_metadata is not None
        and inspection._strict_metadata.run_format_version == 3
    ):
        if inspection._d6_agent_invocations is None:
            raise WorkflowNotFoundError("Agent invocations are not available for this workflow")
        return row, None, inspection
    manifest_path = run_dir / "manifest.json"
    manifest_bytes = _read_regular_file(manifest_path, limit=32 * 1024)
    verification = verify_strict_reserved_readonly(
        state_root,
        row.run_id,
        manifest_bytes,
        expected_workflow_id=row.workflow_id,
        expected_request_digest=row.request_digest,
        allowed_roots=allowed_roots,
    )
    if verification is None or verification._definition is None:
        raise WorkflowNotFoundError("Agent invocations are not available for this workflow")
    classification = classify_task_tree(
        verification._definition.definition,
        strict_contract=True,
    )
    if classification.kind is not StrictTaskTreeKind.STRICT_AGENT:
        raise WorkflowNotFoundError("Agent invocations are not available for this workflow")
    ledger_binding, target_context = inspect_agent_ledger_binding(run_dir, verification.manifest)
    return (
        row,
        AgentInvocationLedger(run_dir, ledger_binding.binding_identity, target_context),
        inspection,
    )


def _page_verified_agent_invocations(
    records: tuple[Any, ...],
    limit: int,
    after: tuple[int, str] | None,
) -> tuple[Any, ...]:
    if after is None:
        start = 0
    else:
        if type(after) is not tuple or len(after) != 2:
            raise AgentLedgerIntegrityError("Agent invocation cursor is invalid")
        timestamp = _sqlite_timestamp(after[0])
        invocation_id = _validate_invocation_id(after[1])
        start = next(
            (
                index
                for index, record in enumerate(records)
                if (record.created_ms, record.invocation_id) > (timestamp, invocation_id)
            ),
            len(records),
        )
    return records[start : start + limit]


def _agent_invocation_json(record: Any, *, include_digest: bool = False) -> dict[str, Any]:
    request = record.request
    result = AgentResult.from_json(record.result_json) if record.result_json is not None else None
    receipt = (
        DispatchReceipt.from_json(record.dispatch_receipt_json)
        if record.dispatch_receipt_json is not None
        else None
    )
    if result is not None:
        value = result.to_dict()
        status = result.status
        handle = value["handle"]
        remote_state = result.remote_state
        usage = value["usage"]
        error_code = None if value["error"] is None else value["error"]["code"]
    else:
        status = "PREPARED" if record.dispatch_state == "NONE" else record.dispatch_state
        handle = None
        remote_state = None
        usage = None
        error_code = None
    if handle is None and receipt is not None:
        handle = receipt.handle
    if remote_state is None and receipt is not None:
        remote_state = receipt.remote_state
    if handle is None:
        handle = request.handle
    metadata: dict[str, Any] = {
        "invocation_id": record.invocation_id,
        "operation": record.operation,
        "provider": request.provider,
        "target": request.target,
        "status": status,
        "handle": handle,
        "remote_state": remote_state,
        "usage": usage,
        "error_code": error_code,
        "created_ms": record.created_ms,
        "deadline_ms": record.deadline_ms,
    }
    if include_digest:
        metadata["result_digest"] = record.result_sha256
    return metadata


def _three_job_task_identities(definition: Any, input_data: Any) -> tuple[str, ...]:
    from .interpreter import _strict_codex_job_task_identities

    return _strict_codex_job_task_identities(definition, input_data, 3)


def _read_codex_jobs(
    database: Path,
    workflow_id: str,
    expected_task_identities: tuple[str, ...],
    *,
    max_jobs: int = 2,
) -> tuple[tuple[dict[str, Any], ...], bool]:
    if type(max_jobs) is not int or not 1 <= max_jobs <= 10:
        raise ValueError("strict job ledger limit is invalid")
    mode_name = {1: "single-job", 2: "two-job", 3: "three-job"}.get(max_jobs, "multi-job")
    if (
        database.is_symlink()
        or not database.is_file()
        or database.stat().st_size > _MAX_RUN_FILE_BYTES * 8
    ):
        raise ValueError("codex job ledger is invalid")
    connection = _connect_read(database)
    try:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if not {"jobs", "job_reconciliation"} <= tables:
            raise ValueError(f"{mode_name} ledger schema is incomplete")
        unique_indexes: set[tuple[str, ...]] = set()
        for index in connection.execute("PRAGMA index_list(jobs)"):
            if not bool(index[2]):
                continue
            index_name = str(index[1]).replace('"', '""')
            columns = tuple(
                str(column[2])
                for column in connection.execute(f'PRAGMA index_info("{index_name}")')
                if column[2] is not None
            )
            unique_indexes.add(columns)
        if ("workflow_id", "task_identity") not in unique_indexes:
            raise ValueError("strict job ledger must use the V2 workflow/task uniqueness")
        rows = connection.execute(
            "SELECT job_id, request_key, workflow_id, task_identity, state, thread_id, turn_id, "
            "remote_state, receipt_json FROM jobs "
            "ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (max_jobs + 1,),
        ).fetchall()
        markers = connection.execute(
            "SELECT job_id, marker FROM job_reconciliation LIMIT ?",
            (max_jobs + 1,),
        ).fetchall()
    finally:
        connection.close()

    if len(rows) > max_jobs or len(rows) > len(expected_task_identities) or len(markers) > max_jobs:
        raise ValueError(f"{mode_name} ledger contains too many rows")
    records: list[dict[str, Any]] = []
    job_ids: set[str] = set()
    for index, row in enumerate(rows):
        job_id = row["job_id"]
        task_identity = row["task_identity"]
        state = row["state"]
        if (
            row["workflow_id"] != workflow_id
            or not isinstance(job_id, str)
            or _CODEX_JOB_ID.fullmatch(job_id) is None
            or job_id in job_ids
            or task_identity != expected_task_identities[index]
            or row["request_key"] != f"{workflow_id}::{task_identity}"
            or state not in {"PREPARED", "MAYBE_SENT", "ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED"}
        ):
            raise ValueError(f"{mode_name} ledger identity or order is invalid")
        job_ids.add(job_id)
        thread_id = row["thread_id"]
        turn_id = row["turn_id"]
        if state in {"PREPARED", "MAYBE_SENT"}:
            if thread_id is not None or turn_id is not None:
                raise ValueError(f"unaccepted {mode_name} row has a remote identity")
        elif (
            not isinstance(thread_id, str)
            or _CODEX_JOB_ID.fullmatch(thread_id) is None
            or not isinstance(turn_id, str)
            or _CODEX_JOB_ID.fullmatch(turn_id) is None
        ):
            raise ValueError(f"accepted {mode_name} row has an invalid remote identity")

        remote_state = row["remote_state"]
        receipt_json = row["receipt_json"]
        receipt: dict[str, Any] | None = None
        if state in {"PREPARED", "MAYBE_SENT"}:
            if remote_state is not None or receipt_json is not None:
                raise ValueError(f"unaccepted {mode_name} row has a remote receipt")
        elif state in {"ACCEPTED", "RUNNING"}:
            if (
                remote_state
                not in {
                    "in_progress",
                    "needs_approval",
                    "needs_input",
                    "completed",
                    "interrupted",
                    "failed",
                    "not_loaded",
                    "unknown",
                }
                or receipt_json is not None
            ):
                raise ValueError(f"active {mode_name} row has an invalid receipt")
        elif state == "SUCCEEDED":
            if (
                not isinstance(receipt_json, str)
                or len(receipt_json.encode("utf-8")) > _MAX_RESULT_BYTES
            ):
                raise ValueError(f"succeeded {mode_name} row has no bounded receipt")
            receipt = _strict_json(receipt_json.encode("utf-8"))
            result = receipt.get("result") if isinstance(receipt, dict) else None
            if (
                not isinstance(receipt, dict)
                or set(receipt) != {"result"}
                or not isinstance(result, dict)
                or set(result) != {"final_text"}
                or not isinstance(result.get("final_text"), str)
                or remote_state != "completed"
            ):
                raise ValueError(f"succeeded {mode_name} row receipt is invalid")
        else:
            if not isinstance(receipt_json, str) or len(receipt_json.encode("utf-8")) > 4096:
                raise ValueError(f"failed {mode_name} row has no bounded receipt")
            receipt = _strict_json(receipt_json.encode("utf-8"))
            if (
                not isinstance(receipt, dict)
                or set(receipt) != {"remote_state"}
                or receipt.get("remote_state") != remote_state
                or remote_state not in {"failed", "interrupted"}
            ):
                raise ValueError(f"failed {mode_name} row receipt is invalid")
        records.append(
            {
                "job_id": job_id,
                "task_identity": task_identity,
                "state": state,
                "thread_id": thread_id,
                "turn_id": turn_id,
                "remote_state": remote_state,
                "receipt": receipt,
            }
        )

    reconciliation_marker = False
    for marker_row in markers:
        marker_job_id = marker_row["job_id"]
        if marker_job_id not in job_ids or marker_row["marker"] != "NEEDS_RECONCILIATION":
            raise ValueError(f"{mode_name} reconciliation marker is invalid")
        reconciliation_marker = True
    return tuple(records), reconciliation_marker


def _project_two_job_run(
    row: _RequestRow,
    *,
    worker_state: str,
    dbos_status: str | None,
    result_value: dict[str, Any] | None,
    updated_at: str,
    jobs: tuple[WorkflowJobSnapshot, ...],
    records: tuple[dict[str, Any], ...],
    reconciliation_marker: bool,
    dbos_invalid: bool,
    result_invalid: bool,
) -> _RunInspection:
    job_id = jobs[-1].job_id if jobs else None
    thread_id = jobs[-1].thread_id if jobs else None

    def inspection(status: str, result: dict[str, Any] | None = None) -> _RunInspection:
        return _RunInspection(
            status,
            worker_state,
            job_id,
            thread_id,
            result,
            updated_at,
            max_live_codex_jobs=2,
            jobs=jobs,
        )

    if reconciliation_marker or any(job["state"] == "MAYBE_SENT" for job in records):
        return inspection("needs_reconciliation")
    if any(job["state"] == "FAILED" for job in records) or dbos_status in {
        "ERROR",
        "CANCELLED",
        "FAILED",
    }:
        return inspection("failed")
    if worker_state == "failed":
        return inspection("failed")
    if len(records) == 2 and records[0]["state"] != "SUCCEEDED":
        return inspection("needs_reconciliation")
    if dbos_invalid:
        return inspection("needs_reconciliation")
    if result_invalid:
        return inspection("unknown")

    if len(records) == 2 and all(job["state"] == "SUCCEEDED" for job in records):
        if result_value is not None and not _two_job_result_matches(row, records[1], result_value):
            return inspection("unknown")
        if (
            worker_state == "completed"
            and dbos_status in {"SUCCESS", "SUCCEEDED"}
            and result_value is not None
        ):
            return inspection("succeeded", result_value)
        if worker_state == "running":
            return inspection("running")
        return inspection("unknown")

    if result_value is not None:
        return inspection("unknown")
    if worker_state == "completed" or dbos_status in {"SUCCESS", "SUCCEEDED"}:
        return inspection("unknown")
    if (
        worker_state == "running"
        or dbos_status
        in {
            "PENDING",
            "ENQUEUED",
            "RETRIES_EXCEEDED",
            "RUNNING",
        }
        or records
    ):
        return inspection("running")
    if row.state == "queued":
        return inspection("queued")
    if row.state == "failed_to_start":
        return inspection("failed_to_start")
    return inspection("needs_reconciliation")


def _project_three_job_run(
    row: _RequestRow,
    *,
    worker_state: str,
    dbos_status: str | None,
    result_value: dict[str, Any] | None,
    updated_at: str,
    jobs: tuple[WorkflowJobSnapshot, ...],
    records: tuple[dict[str, Any], ...],
    expected_job_count: int,
    input_kind: str,
    input_data: Any,
    reconciliation_marker: bool,
    dbos_invalid: bool,
    result_invalid: bool,
) -> _RunInspection:
    job_id = jobs[-1].job_id if jobs else None
    thread_id = jobs[-1].thread_id if jobs else None

    def inspection(status: str, result: dict[str, Any] | None = None) -> _RunInspection:
        return _RunInspection(
            status,
            worker_state,
            job_id,
            thread_id,
            result,
            updated_at,
            max_live_codex_jobs=3,
            jobs=jobs,
        )

    if reconciliation_marker:
        return inspection("needs_reconciliation")
    maybe_sent_indexes = [
        index for index, job in enumerate(records) if job["state"] == "MAYBE_SENT"
    ]
    if maybe_sent_indexes:
        transient_last_maybe_sent = (
            len(maybe_sent_indexes) == 1
            and maybe_sent_indexes[0] == len(records) - 1
            and 1 <= len(records) <= expected_job_count
            and all(job["state"] == "SUCCEEDED" for job in records[:-1])
            and worker_state == "running"
            and result_value is None
            and not dbos_invalid
            and not result_invalid
            and dbos_status not in {"SUCCESS", "SUCCEEDED", "ERROR", "CANCELLED", "FAILED"}
        )
        return inspection("running" if transient_last_maybe_sent else "needs_reconciliation")
    if any(job["state"] == "FAILED" for job in records) or dbos_status in {
        "ERROR",
        "CANCELLED",
        "FAILED",
    }:
        return inspection("failed")
    if worker_state == "failed":
        return inspection("failed")
    if any(job["state"] != "SUCCEEDED" for job in records[:-1]):
        return inspection("needs_reconciliation")
    if dbos_invalid:
        return inspection("needs_reconciliation")
    if result_invalid:
        return inspection("unknown")

    all_expected_jobs_succeeded = len(records) == expected_job_count and all(
        job["state"] == "SUCCEEDED" for job in records
    )
    if all_expected_jobs_succeeded:
        if result_value is not None and not _three_job_result_matches(
            row, records, input_data, result_value, input_kind=input_kind
        ):
            return inspection("unknown")
        if (
            worker_state == "completed"
            and dbos_status in {"SUCCESS", "SUCCEEDED"}
            and result_value is not None
        ):
            return inspection("succeeded", result_value)
        if worker_state == "running":
            return inspection("running")
        return inspection("unknown")

    if result_value is not None:
        return inspection("unknown")
    if worker_state == "completed" or dbos_status in {"SUCCESS", "SUCCEEDED"}:
        return inspection("unknown")
    if (
        worker_state == "running"
        or dbos_status
        in {
            "PENDING",
            "ENQUEUED",
            "RETRIES_EXCEEDED",
            "RUNNING",
        }
        or records
    ):
        return inspection("running")
    if row.state == "queued":
        return inspection("queued")
    if row.state == "failed_to_start":
        return inspection("failed_to_start")
    return inspection("needs_reconciliation")


def _project_multi_job_run(
    row: _RequestRow,
    *,
    worker_state: str,
    dbos_status: str | None,
    result_value: dict[str, Any] | None,
    updated_at: str,
    jobs: tuple[WorkflowJobSnapshot, ...],
    records: tuple[dict[str, Any], ...],
    expected_job_count: int,
    max_live_codex_jobs: int,
    reconciliation_marker: bool,
    dbos_invalid: bool,
    result_invalid: bool,
) -> _RunInspection:
    job_id = jobs[-1].job_id if jobs else None
    thread_id = jobs[-1].thread_id if jobs else None

    def inspection(status: str, result: dict[str, Any] | None = None) -> _RunInspection:
        return _RunInspection(
            status,
            worker_state,
            job_id,
            thread_id,
            result,
            updated_at,
            max_live_codex_jobs=max_live_codex_jobs,
            jobs=jobs,
        )

    if reconciliation_marker or any(record["state"] == "MAYBE_SENT" for record in records):
        return inspection("needs_reconciliation")
    if any(record["state"] == "FAILED" for record in records) or dbos_status in {
        "ERROR",
        "CANCELLED",
        "FAILED",
    }:
        return inspection("failed")
    if worker_state == "failed":
        return inspection("failed")
    if any(record["state"] != "SUCCEEDED" for record in records[:-1]):
        return inspection("needs_reconciliation")
    if dbos_invalid:
        return inspection("needs_reconciliation")
    if result_invalid:
        return inspection("unknown")

    if len(records) == expected_job_count and all(
        record["state"] == "SUCCEEDED" for record in records
    ):
        if result_value is not None and not _two_job_result_matches(row, records[-1], result_value):
            return inspection("unknown")
        if (
            worker_state == "completed"
            and dbos_status in {"SUCCESS", "SUCCEEDED"}
            and result_value is not None
        ):
            return inspection("succeeded", result_value)
        if worker_state == "running":
            return inspection("running")
        return inspection("unknown")

    if result_value is not None:
        return inspection("unknown")
    if worker_state == "completed" or dbos_status in {"SUCCESS", "SUCCEEDED"}:
        return inspection("unknown")
    if (
        worker_state == "running"
        or dbos_status
        in {
            "PENDING",
            "ENQUEUED",
            "RETRIES_EXCEEDED",
            "RUNNING",
        }
        or records
    ):
        return inspection("running")
    if row.state == "queued":
        return inspection("queued")
    if row.state == "failed_to_start":
        return inspection("failed_to_start")
    return inspection("needs_reconciliation")


def _three_job_result_matches(
    row: _RequestRow,
    records: tuple[dict[str, Any], ...],
    input_data: Any,
    result_value: dict[str, Any],
    *,
    input_kind: str = "issues",
) -> bool:
    from .interpreter import OwsError, validate_three_live_codex_job_input

    try:
        items = validate_three_live_codex_job_input(input_data, input_kind=input_kind)
    except OwsError:
        return False
    if input_kind == "items":
        if (
            set(result_value)
            != {
                "workflow_id",
                "definition_sha256",
                "input_sha256",
                "result",
            }
            or result_value.get("workflow_id") != row.workflow_id
        ):
            return False
        expected_rows: list[dict[str, Any]] = []
        record_index = 0
        for item in items:
            if not item["enabled"]:
                expected_rows.append(
                    {
                        "id": item["id"],
                        "status": "skipped",
                        "job_id": None,
                        "request_key": None,
                        "final_text": None,
                    }
                )
                continue
            if record_index >= len(records):
                return False
            record = records[record_index]
            receipt = record.get("receipt")
            job_result = receipt.get("result") if isinstance(receipt, dict) else None
            final_text = job_result.get("final_text") if isinstance(job_result, dict) else None
            if record.get("state") != "SUCCEEDED" or not isinstance(final_text, str):
                return False
            expected_rows.append(
                {
                    "id": item["id"],
                    "status": "SUCCEEDED",
                    "job_id": record["job_id"],
                    "request_key": f"{row.workflow_id}::{record['task_identity']}",
                    "final_text": final_text,
                }
            )
            record_index += 1
        if record_index != len(records):
            return False
        expected_result = {
            "results": expected_rows,
            "summary": {
                "total": len(items),
                "succeeded": record_index,
                "skipped": len(items) - record_index,
            },
        }
        try:
            return _canonical_json(result_value.get("result")) == _canonical_json(expected_result)
        except (TypeError, ValueError):
            return False

    expected: list[dict[str, Any]] = []
    record_index = 0
    for issue in items:
        if not issue["enabled"]:
            expected.append(
                {
                    "number": issue["number"],
                    "status": "skipped",
                    "job_id": None,
                    "request_key": None,
                    "final_text": None,
                }
            )
            continue
        if record_index >= len(records):
            return False
        record = records[record_index]
        receipt = record.get("receipt")
        job_result = receipt.get("result") if isinstance(receipt, dict) else None
        final_text = job_result.get("final_text") if isinstance(job_result, dict) else None
        if record.get("state") != "SUCCEEDED" or not isinstance(final_text, str):
            return False
        expected.append(
            {
                "number": issue["number"],
                "status": "SUCCEEDED",
                "job_id": record["job_id"],
                "request_key": f"{row.workflow_id}::{record['task_identity']}",
                "final_text": final_text,
            }
        )
        record_index += 1
    return record_index == len(records) and result_value.get("result") == expected


def _two_job_result_matches(
    row: _RequestRow,
    second_job: dict[str, Any],
    result_value: dict[str, Any],
) -> bool:
    receipt = second_job.get("receipt")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("result"), dict):
        return False
    expected = {
        "job_id": second_job["job_id"],
        "request_key": f"{row.workflow_id}::{second_job['task_identity']}",
        "thread_id": second_job["thread_id"],
        "turn_id": second_job["turn_id"],
        "status": "SUCCEEDED",
        "result": receipt["result"],
    }
    return result_value.get("result") == expected


def _read_codex_job(database: Path, workflow_id: str) -> dict[str, Any] | None:
    if (
        database.is_symlink()
        or not database.is_file()
        or database.stat().st_size > _MAX_RUN_FILE_BYTES * 8
    ):
        raise ValueError("codex job ledger is invalid")
    connection = _connect_read(database)
    try:
        row = connection.execute(
            "SELECT job_id, workflow_id, state, thread_id, turn_id FROM jobs LIMIT 2"
        ).fetchall()
        if len(row) > 1:
            raise ValueError("codex job ledger contains multiple workflow rows")
        if not row:
            return None
        values = dict(row[0])
        if values.get("workflow_id") != workflow_id:
            raise ValueError("codex job ledger belongs to a different workflow")
        if values.get("state") not in {
            "PREPARED",
            "MAYBE_SENT",
            "ACCEPTED",
            "RUNNING",
            "SUCCEEDED",
            "FAILED",
        }:
            raise ValueError("codex job state is invalid")
        return values
    finally:
        connection.close()


def _read_dbos_status(
    database: Path,
    workflow_id: str,
    *,
    reject_incomplete_schema: bool = False,
) -> str | None:
    if (
        database.is_symlink()
        or not database.is_file()
        or database.stat().st_size > _MAX_RUN_FILE_BYTES * 8
    ):
        raise ValueError("DBOS database is invalid")
    connection = _connect_read(database)
    try:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        table_names = {str(table["name"]) for table in tables}
        if "workflow_status" not in table_names:
            if reject_incomplete_schema:
                object_row = connection.execute(
                    "SELECT type FROM sqlite_master WHERE name = 'workflow_status'"
                ).fetchone()
                if object_row is not None or any(
                    not name.startswith("sqlite_") for name in table_names
                ):
                    raise ValueError("DBOS workflow status table is unavailable")
            return None
        row = connection.execute(
            "SELECT workflow_uuid, status FROM workflow_status LIMIT 2"
        ).fetchall()
        if len(row) > 1:
            raise ValueError("DBOS database contains multiple workflow rows")
        if not row:
            return None
        if row[0]["workflow_uuid"] != workflow_id:
            raise ValueError("DBOS database belongs to a different workflow")
        status = row[0]["status"]
        if not isinstance(status, str):
            raise ValueError("DBOS workflow status is invalid")
        return status.upper()
    finally:
        connection.close()


def _latest_file_time(previous: str, path: Path) -> str:
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
        return max(previous, modified)
    except OSError:
        return previous


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _snapshot(
    state_root: Path,
    row: _RequestRow,
    *,
    allowed_roots: tuple[str, ...] = (),
    worker_status: WorkflowWorkerStatus | None = None,
) -> WorkflowSnapshot:
    return _snapshot_from_inspection(
        row,
        _inspect_run(
            state_root,
            row,
            allowed_roots=allowed_roots,
            worker_status=worker_status,
        ),
        state_root=state_root,
    )


def _snapshot_from_inspection(
    row: _RequestRow,
    inspection: _RunInspection,
    *,
    state_root: Path | None = None,
) -> WorkflowSnapshot:
    status = inspection.status if inspection.status in _WORKFLOW_STATES else "unknown"
    return WorkflowSnapshot(
        workflow_id=row.workflow_id,
        run_id=row.run_id,
        status=status,
        created_at=row.created_at,
        updated_at=inspection.updated_at,
        worker_state=inspection.worker_state,
        terminal=status in _TERMINAL_STATES,
        job_id=inspection.job_id,
        thread_id=inspection.thread_id,
        max_live_codex_jobs=inspection.max_live_codex_jobs,
        jobs=inspection.jobs,
        definition_id=(None if row.saved_reference is None else row.saved_reference.definition_id),
        definition_revision=(None if row.saved_reference is None else row.saved_reference.revision),
        business_status=_inspection_business_status(
            inspection.result,
            workflow_id=row.workflow_id,
            run_id=row.run_id,
        ),
        _strict_metadata=inspection._strict_metadata,
        _terminal_evidence_identity=_verified_terminal_evidence_identity(row, inspection),
        _execution_occupied=inspection._execution_occupied,
        terminal_message=(
            None
            if state_root is None
            else _read_persisted_terminal_message(state_root, row, inspection)
        ),
    )


def _read_persisted_terminal_message(
    state_root: Path,
    row: _RequestRow,
    inspection: _RunInspection,
) -> str | None:
    if inspection.status != "succeeded":
        return None
    try:
        run_directory = _validated_run_directory(state_root, row.run_id)
        manifest = _strict_json(
            _read_regular_file(run_directory / "manifest.json", limit=_MAX_RESULT_BYTES)
        )
        if (
            type(manifest) is not dict
            or manifest.get("workflow_id") != row.workflow_id
            or (manifest.get("run_id") is not None and manifest.get("run_id") != row.run_id)
        ):
            return None

        manifest_revision = manifest.get("definition_revision")
        if manifest_revision is not None and (
            type(manifest_revision) is not int or manifest_revision < 1
        ):
            return None
        if row.saved_reference is None:
            definition_revision = manifest_revision
        else:
            if manifest_revision is not None and manifest_revision != row.saved_reference.revision:
                return None
            manifest_definition_id = manifest.get("definition_id")
            if (
                manifest_definition_id is not None
                and manifest_definition_id != row.saved_reference.definition_id
            ):
                return None
            definition_revision = row.saved_reference.revision

        identity = {
            "workflow_id": row.workflow_id,
            "run_id": row.run_id,
            "definition_revision": definition_revision,
            "definition_digest": manifest.get("definition_sha256") or manifest.get("source_sha256"),
            "input_digest": manifest.get("input_sha256") or manifest.get("normalized_input_sha256"),
        }
        sidecar = _strict_json(
            _read_regular_file(
                run_directory / TERMINAL_MESSAGE_SIDECAR_FILENAME,
                limit=_MAX_TERMINAL_MESSAGE_SIDECAR_BYTES,
            )
        )
        return validate_terminal_message_sidecar(sidecar, identity)
    except Exception:
        # A missing or damaged optional sidecar must not change the workflow result.
        return None


def _verified_terminal_evidence_identity(
    row: _RequestRow,
    inspection: _RunInspection,
) -> tuple[str, str] | None:
    worker_terminal_states = (
        {"not_started"} if inspection.status == "failed_to_start" else {"completed", "failed"}
    )
    if (
        not inspection._terminal_evidence_verified
        or inspection.status
        not in {"succeeded", "failed", "interrupted", "timed_out", "failed_to_start"}
        or inspection.worker_state not in worker_terminal_states
        or (inspection._strict_candidate and not inspection._strict_verified)
        or (
            inspection._strict_metadata is not None
            and inspection._strict_metadata.reason_code == "strict_execution_failed"
            and not inspection._operator_reconciliation_verified
        )
    ):
        return None
    try:
        if _normalize_workflow_id(row.workflow_id) != row.workflow_id:
            return None
    except (ValueError, TypeError):
        return None
    if _RUN_ID.fullmatch(row.run_id) is None:
        return None
    if any(job.state.upper() not in {"SUCCEEDED", "FAILED"} for job in inspection.jobs):
        return None
    if (
        inspection._strict_metadata is not None
        and inspection._strict_metadata.run_format_version == 3
    ):
        # A clear D6 projection has verified DBOS, worker, child, and Agent state.
        if inspection._execution_occupied is not False and not _d6_agent_evidence_is_terminal(
            inspection._d6_agent_invocations
        ):
            return None
    if inspection.status == "succeeded":
        result = inspection.result
        if (
            not isinstance(result, Mapping)
            or result.get("workflow_id") != row.workflow_id
            or ("run_id" in result and result.get("run_id") != row.run_id)
        ):
            return None
    return row.workflow_id, row.run_id


def _d6_agent_evidence_is_terminal(records: tuple[Any, ...] | None) -> bool:
    if records is None:
        return False
    terminal_results = {
        "succeeded",
        "completed",
        "failed",
        "timed_out",
        "blocked",
        "interrupted",
        "rejected",
    }
    terminal_agents = {"completed", "failed", "interrupted", "timed_out"}
    active_agents = {"accepted", "in_progress", "running", "needs_approval", "needs_input"}
    for record in records:
        dispatch_state = getattr(record, "dispatch_state", None)
        result_status = getattr(record, "result_status", None)
        agent_state = getattr(record, "agent_state", None)
        if not isinstance(dispatch_state, str) or not isinstance(agent_state, str):
            return False
        dispatch_state = dispatch_state.casefold()
        result_code = result_status.casefold() if isinstance(result_status, str) else None
        agent_code = agent_state.casefold()
        if dispatch_state == "rejected":
            continue
        if dispatch_state in {"unknown", "maybe_sent"}:
            return False
        terminal_result = result_code in terminal_results
        terminal_agent = agent_code in terminal_agents
        if not terminal_result and not terminal_agent:
            return False
        if terminal_result and agent_code in active_agents:
            return False
        if terminal_agent and result_code in {"unknown", "maybe_sent", "running", "accepted"}:
            return False
    return True


def _agent_records_have_terminal_results(records: tuple[Any, ...]) -> bool:
    terminal_statuses = {"SUCCEEDED", "FAILED", "TIMED_OUT", "BLOCKED", "INTERRUPTED"}
    for record in records:
        if getattr(record, "dispatch_state", None) == "REJECTED":
            continue
        result_json = getattr(record, "result_json", None)
        if not isinstance(result_json, str):
            return False
        try:
            result_status = AgentResult.from_json(result_json).status
        except Exception:
            return False
        if result_status not in terminal_statuses:
            return False
    return True


def _mark_terminal_evidence_verified(
    inspection: _RunInspection,
    *,
    active_job_evidence: bool = False,
    active_agent_evidence: bool = False,
) -> _RunInspection:
    if (
        inspection.status not in {"succeeded", "failed", "interrupted", "timed_out"}
        or inspection.worker_state not in {"completed", "failed"}
        or active_job_evidence
        or active_agent_evidence
        or any(job.state.upper() not in {"SUCCEEDED", "FAILED"} for job in inspection.jobs)
    ):
        return inspection
    if (
        inspection._strict_metadata is not None
        and inspection._strict_metadata.run_format_version == 3
    ):
        # A clear D6 projection has verified DBOS, worker, child, and Agent state.
        if inspection._execution_occupied is not False and not _d6_agent_evidence_is_terminal(
            inspection._d6_agent_invocations
        ):
            return inspection
    return replace(inspection, _terminal_evidence_verified=True)


def _inspection_business_status(
    result: object,
    *,
    workflow_id: str,
    run_id: str,
) -> str | None:
    if not isinstance(result, Mapping):
        return None
    if "result" in result:
        if result.get("workflow_id") != workflow_id:
            return None
        if "run_id" in result and result.get("run_id") != run_id:
            return None
        result = result.get("result")
    if not isinstance(result, Mapping):
        return None
    for key in ("business_status", "verdict", "status", "outcome"):
        value = result.get(key)
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized:
                return normalized[:64]
    return None


def strict_run_metadata_json(
    snapshot: WorkflowSnapshot,
    *,
    reason_only: bool = False,
    reason_code: str | None = None,
) -> dict[str, object]:
    """Return only the allowlisted, verified strict run metadata."""
    return _strict_metadata_json(
        snapshot._strict_metadata,
        reason_only=reason_only,
        reason_code=reason_code,
    )


def strict_verification_metadata_json(
    verification: Any,
    *,
    reason_code: str = "strict_execution_uncertain",
) -> dict[str, object]:
    """Project metadata from a fresh reserved verifier result."""
    return _strict_metadata_json(
        _strict_metadata_from_verification(verification, reason_code=reason_code)
    )


def _strict_metadata_json(
    metadata: _StrictRunMetadata | None,
    *,
    reason_only: bool = False,
    reason_code: str | None = None,
) -> dict[str, object]:
    if metadata is None:
        return {}
    if reason_only:
        value = reason_code if reason_code is not None else metadata.reason_code
        return {"reason_code": value} if value is not None else {}
    result: dict[str, object] = {}
    for key in (
        "run_format_version",
        "contract_version",
        "contract_sha256",
        "binding_digest",
        "reason_code",
        "derived_source_run_id",
        "derived_source_workflow_id",
        "derived_mode",
        "derived_plan_digest",
    ):
        value = getattr(metadata, key)
        if value is not None:
            result[key] = value
    return result


def _strict_metadata_from_verification(
    verification: Any,
    *,
    reason_code: str,
) -> _StrictRunMetadata:
    manifest = verification.manifest
    return _StrictRunMetadata(
        run_format_version=manifest.run_format_version,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        reason_code=reason_code,
        derived_source_run_id=getattr(verification, "derived_source_run_id", None),
        derived_source_workflow_id=getattr(verification, "derived_source_workflow_id", None),
        derived_mode=getattr(verification, "derived_mode", None),
        derived_plan_digest=getattr(verification, "derived_plan_digest", None),
    )


def _request_reservation_from_v2_manifest(
    row: _RequestRow,
    manifest: Any,
) -> StrictWorkflowRequestReservation:
    return StrictWorkflowRequestReservation(
        client_request_id=row.client_request_id,
        workflow_id=manifest.workflow_id,
        run_id=manifest.run_id,
        request_digest=manifest.request_digest,
        state=row.state,
        created_at=row.created_at,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        run_format_version=manifest.run_format_version,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
        graph_sha256=None,
    )


def _strict_reconciliation_snapshot(
    row: _RequestRow,
    verification: Any,
) -> WorkflowSnapshot:
    manifest = verification.manifest
    return WorkflowSnapshot(
        workflow_id=row.workflow_id,
        run_id=row.run_id,
        status="needs_reconciliation",
        created_at=row.created_at,
        updated_at=row.updated_at,
        worker_state="unknown",
        terminal=False,
        max_live_codex_jobs=manifest.max_live_codex_jobs,
        _strict_metadata=_strict_metadata_from_verification(
            verification, reason_code="strict_execution_uncertain"
        ),
    )


def _invalid_d6_snapshot(reserved: Any) -> WorkflowSnapshot:
    manifest = reserved.context.manifest
    return WorkflowSnapshot(
        workflow_id=manifest.workflow_id,
        run_id=manifest.run_id,
        status="needs_reconciliation",
        created_at=manifest.created_at,
        updated_at=manifest.created_at,
        worker_state="unknown",
        terminal=False,
        max_live_codex_jobs=manifest.max_live_codex_jobs,
        _strict_metadata=_StrictRunMetadata(
            run_format_version=3,
            contract_version=manifest.contract_version,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            reason_code="run_integrity_invalid",
        ),
    )


def _invalid_strict_snapshot(row: _RequestRow) -> WorkflowSnapshot:
    return WorkflowSnapshot(
        workflow_id=row.workflow_id,
        run_id=row.run_id,
        status="needs_reconciliation",
        created_at=row.created_at,
        updated_at=row.updated_at,
        worker_state="unknown",
        terminal=False,
        _strict_metadata=_StrictRunMetadata(reason_code="run_integrity_invalid"),
    )


def _verify_existing_strict_request(
    state_root: Path,
    row: _RequestRow,
    prepared: _PreparedStrictSavedRun,
    allowed_roots: tuple[str, ...],
) -> Any:
    manifest_bytes = _read_regular_file(
        _validated_run_directory(state_root, row.run_id) / "manifest.json",
        limit=32 * 1024,
    )
    verification = verify_strict_reserved_readonly(
        state_root,
        row.run_id,
        manifest_bytes,
        expected_workflow_id=row.workflow_id,
        expected_request_digest=row.request_digest,
        allowed_roots=allowed_roots,
    )
    if verification is None or not _verification_matches_prepared(verification, prepared, row):
        raise StrictReaderGateError()
    return verification


def _verification_matches_prepared(
    verification: Any,
    prepared: _PreparedStrictSavedRun,
    row: _RequestRow,
) -> bool:
    if verification.reservation_verified is not True:
        return False
    manifest = verification.manifest
    definition = verification._definition
    return (
        definition is not None
        and manifest.workflow_id == row.workflow_id
        and manifest.run_id == row.run_id
        and manifest.request_digest == prepared.request_digest == row.request_digest
        and manifest.definition_id == prepared.definition_id
        and manifest.definition_revision == prepared.revision
        and manifest.source_sha256 == prepared.source_sha256
        and manifest.contract_version == prepared.contract_version
        and manifest.contract_sha256 == prepared.contract_sha256
        and manifest.binding_digest == prepared.binding_digest
        and manifest.normalized_input_sha256 == prepared.normalized_input_sha256
        and manifest.derived_execution_sha256 == prepared.derived_execution_sha256
        and manifest.workspace_root == prepared.workspace_root
        and manifest.max_live_codex_jobs == prepared.max_live_codex_jobs
        and definition.definition_id == prepared.definition_id
        and definition.revision == prepared.revision
        and definition.source_sha256 == prepared.source_sha256
        and definition.contract_sha256 == prepared.contract_sha256
        and definition.binding_digest == prepared.binding_digest
    )


def _strict_binding_claim(state_root: Path, run_id: str) -> bool:
    """Distinguish a healthy legacy ledger from an unknown/corrupt one."""
    connection: sqlite3.Connection | None = None
    try:
        database = Path(state_root) / "requests.sqlite"
        if not database.exists() and not database.is_symlink():
            return False
        if database.is_symlink():
            return True
        connection = _connect_read(database)
        user_version = connection.execute("PRAGMA user_version").fetchone()
        if user_version is None or type(user_version[0]) is not int:
            return True
        if user_version[0] == 0:
            from .strict_reader_gate import _check_legacy_v0_metadata

            _check_legacy_v0_metadata(connection, allow_missing_request_sources=True)
            return False
        if user_version[0] not in {1, 2}:
            return True
        from .strict_requests import _check_request_database, _check_v1_database

        if user_version[0] == 1:
            _check_v1_database(connection)
        else:
            _check_request_database(connection)
        binding = connection.execute(
            "SELECT 1 FROM workflow_request_contract_bindings WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return binding is not None
    except Exception:
        return True
    finally:
        if connection is not None:
            connection.close()


def _strict_request_candidate(state_root: Path, run_id: str) -> bool:
    try:
        manifest = _read_regular_file(
            _validated_run_directory(state_root, run_id) / "manifest.json",
            limit=32 * 1024,
        )
    except Exception:
        manifest = b""
    if b'"run_format_version"' in manifest:
        return True
    return _strict_binding_claim(state_root, run_id)


def _definition_contains_codex_job(value: object) -> bool:
    return definition_has_call_target(value, "codex-job")


def _definition_contains_agent(value: object) -> bool:
    return definition_has_call_target(value, "codexbridge-agent")


def _pin_execution_layout(
    state_root: Path,
    *,
    execution_id: str,
    workflow_id: str,
    definition_id: str,
    definition_revision: int,
) -> None:
    """Record one display-only layout choice without affecting run admission."""
    try:
        WorkflowExecutionLayoutPinStore(state_root).pin_latest(
            execution_id=execution_id,
            workflow_id=workflow_id,
            definition_id=definition_id,
            definition_revision=definition_revision,
        )
    except Exception:
        return
