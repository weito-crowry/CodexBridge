from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..logging_utils import log_event
from ..paths import AllowedPathPolicy, AllowedRootsSource, PathPolicyError
from ..runtime_mode import WORKFLOW_WORKER_FLAG
from ..shutdown_budget import (
    DEFAULT_GRACEFUL_WORKER_SHUTDOWN_SECONDS,
    LIFECYCLE_SYNC_DRAIN_SECONDS,
    LIFECYCLE_WRITE_DRAIN_SECONDS,
    WorkflowManagerShutdownBudget,
    workflow_manager_shutdown_budget,
)
from .agent_ledger import AgentInvocationLedger
from .agent_runtime import (
    build_codex_agent_runtime,
    inspect_agent_ledger_binding,
    open_agent_ledger_for_manifest,
    validate_pinned_agent_definition,
)
from .diagnostic_log import append_lifecycle_event
from .http_client import CONTROL_TOKEN_ENV
from .startup_diagnostics import (
    WorkflowStartupStage,
    current_startup_diagnostic,
)
from .strict_manifest import StrictWorkflowSnapshotVerification
from .strict_reader_gate import (
    RunFormatVersion,
    StrictReaderGateError,
    classify_readonly,
    verify_strict_reserved_readonly,
)
from .task_tree import (
    StrictTaskTreeKind,
    TaskTreeClassificationError,
    classify_task_tree,
    definition_has_call_target,
)

WorkerMode = Literal["start", "recover"]
_RUN_ID_RE = re.compile(r"^run-[0-9a-f]{32}$")
_LOGGER = logging.getLogger(__name__)
_WORKFLOW_DEPENDENCIES = ("dbos", "jq", "jsonschema", "yaml")
_CHILD_ENVIRONMENT_KEYS = (
    "PATH",
    "SystemRoot",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
)


class WorkflowManagerError(RuntimeError):
    """A requested workflow worker could not be prepared or managed."""


@dataclass(frozen=True, slots=True)
class WorkflowWorkerStatus:
    run_id: str
    state: Literal["running", "completed", "failed", "stopped", "shutdown_failed"]
    pid: int | None
    returncode: int | None
    error: str | None = None
    workflow_id: str | None = None
    launch_id: str | None = None


@dataclass(frozen=True, slots=True)
class _WorkerLifecycleEvent:
    phase: Literal["recovering", "exited"]
    run_dir: Path = field(repr=False)
    run_id: str
    workflow_id: str | None
    request_digest: str | None = field(repr=False)
    run_format_version: int | None
    strict_run_verified: bool
    launch_id: str
    pid: int | None
    returncode: int | None
    state: Literal["running", "completed", "failed", "stopped", "shutdown_failed"]


_WorkerLifecycleHandler = Callable[[_WorkerLifecycleEvent], Awaitable[None]]
_WorkerLifecycleOperation = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class WorkflowShutdownReport:
    owned_turns: frozenset[tuple[str, str]]
    ownership_complete: bool
    errors: tuple[str, ...] = ()
    cleanup_complete: bool = True
    ownership_scan_skipped: bool = False


@dataclass(slots=True)
class _ManagedWorker:
    run_dir: Path
    mode: WorkerMode
    live: bool
    shutdown_file: Path
    launch_id: str
    workflow_id: str | None
    request_digest: str | None = None
    run_format_version: int | None = None
    strict_run_verified: bool = False
    process: asyncio.subprocess.Process | None = None
    exit_task: asyncio.Task[int] | None = None
    state: Literal["running", "completed", "failed", "stopped", "shutdown_failed"] = "running"
    returncode: int | None = None
    error: str | None = None
    shutdown_requested: bool = False


@dataclass(frozen=True, slots=True)
class _ShutdownRunSnapshot:
    run_dir: Path
    live: bool


@dataclass(frozen=True, slots=True)
class _ShutdownOwnershipSnapshot:
    state_root: Path
    allowed_roots: tuple[str, ...]
    runs: tuple[_ShutdownRunSnapshot, ...]
    worker_shutdown_complete: bool
    lifecycle_sync_drained: bool


@dataclass(frozen=True, slots=True)
class _ShutdownScanProgressSnapshot:
    phase: str
    substage: str
    phase_duration_seconds: float
    phase_budget_seconds: float
    target_count: int | None
    processed_count: int


class _ShutdownScanProgress:
    def __init__(self, *, budget_seconds: float) -> None:
        self._lock = threading.Lock()
        self._owned_turns: set[tuple[str, str]] = set()
        self._run_count = 0
        self._deadline = time.monotonic() + budget_seconds
        self._phase = "unknown"
        self._substage = "start"
        self._phase_started_at = time.monotonic()
        self._phase_budget_seconds = budget_seconds
        self._phase_duration_seconds = 0.0
        self._target_count: int | None = None
        self._processed_count = 0
        self._phase_active = False

    def publish(self, owned_turns: set[tuple[str, str]], *, run_count: int) -> None:
        with self._lock:
            self._owned_turns.update(owned_turns)
            self._run_count = max(self._run_count, run_count)

    def snapshot(self) -> tuple[frozenset[tuple[str, str]], int]:
        with self._lock:
            return frozenset(self._owned_turns), self._run_count

    def begin_phase(
        self,
        phase: str,
        *,
        substage: str,
        target_count: int | None = None,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._phase = phase
            self._substage = substage
            self._phase_started_at = now
            self._phase_budget_seconds = max(0.0, self._deadline - now)
            self._phase_duration_seconds = 0.0
            self._target_count = target_count
            self._processed_count = 0
            self._phase_active = True

    def set_substage(self, substage: str) -> None:
        with self._lock:
            self._substage = substage

    def set_target_count(self, target_count: int | None) -> None:
        with self._lock:
            self._target_count = target_count

    def set_processed_count(self, processed_count: int) -> None:
        with self._lock:
            self._processed_count = max(self._processed_count, processed_count)

    def end_phase(
        self,
        *,
        complete: bool,
        timed_out: bool = False,
        error_category: str | None = None,
    ) -> None:
        with self._lock:
            if not self._phase_active:
                return
            self._phase_duration_seconds = max(0.0, time.monotonic() - self._phase_started_at)
            self._phase_active = False
            phase = self._phase
            substage = self._substage
            duration = self._phase_duration_seconds
            budget_seconds = self._phase_budget_seconds
            target_count = self._target_count
            processed_count = self._processed_count
        _log_shutdown_stage(
            "ownership_scan_phase",
            duration=duration,
            budget_seconds=budget_seconds,
            complete=complete,
            timed_out=timed_out,
            error_category=error_category,
            phase=phase,
            substage=substage,
            processed_count=processed_count,
            target_count=target_count,
        )

    def diagnostic_snapshot(self) -> _ShutdownScanProgressSnapshot:
        with self._lock:
            duration = self._phase_duration_seconds
            if self._phase_active:
                duration = max(0.0, time.monotonic() - self._phase_started_at)
            return _ShutdownScanProgressSnapshot(
                phase=self._phase,
                substage=self._substage,
                phase_duration_seconds=duration,
                phase_budget_seconds=self._phase_budget_seconds,
                target_count=self._target_count,
                processed_count=self._processed_count,
            )


@dataclass(slots=True)
class WorkflowWorkerHandle:
    _manager: WorkflowWorkerManager = field(repr=False)
    run_id: str
    pid: int

    @property
    def status(self) -> WorkflowWorkerStatus:
        status = self._manager.get_status(self.run_id)
        if status is None:
            raise WorkflowManagerError("managed worker status is unavailable")
        return status

    async def wait(self, timeout_seconds: float | None = None) -> WorkflowWorkerStatus:
        record = self._manager._records.get(self.run_id)
        if record is None or record.exit_task is None:
            raise WorkflowManagerError("managed worker process is unavailable")
        wait_task = asyncio.shield(record.exit_task)
        if timeout_seconds is None:
            await wait_task
        else:
            await asyncio.wait_for(wait_task, timeout_seconds)
        return self.status


class WorkflowWorkerManager:
    """Own explicit DBOS worker children without starting one during construction."""

    def __init__(
        self,
        *,
        state_root: Path | None = None,
        allowed_roots: tuple[str, ...] | AllowedRootsSource = (),
        control_token: str | None = None,
        python_executable: str | None = None,
        frozen: bool | None = None,
        graceful_shutdown_seconds: float = DEFAULT_GRACEFUL_WORKER_SHUTDOWN_SECONDS,
        shutdown_grace_seconds: float = 3.0,
        enable_isolated_strict_runtime: bool = False,
        enable_isolated_strict_codex_jobs: bool = False,
        enable_strict_agent: bool = False,
        enable_strict_child_workflows: bool = False,
    ) -> None:
        shutdown_budget = workflow_manager_shutdown_budget(
            shutdown_grace_seconds,
            graceful_worker_wait_seconds=graceful_shutdown_seconds,
        )
        self.state_root = (
            Path(state_root or default_workflow_state_root()).expanduser().resolve(strict=False)
        )
        if hasattr(allowed_roots, "snapshot"):
            self._allowed_roots_source: AllowedRootsSource | None = allowed_roots
            self._fixed_allowed_roots: tuple[str, ...] | None = None
        else:
            self._allowed_roots_source = None
            self._fixed_allowed_roots = tuple(allowed_roots)
        self._control_token = control_token
        self._python_executable = python_executable or sys.executable
        self._frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
        self._graceful_shutdown_seconds = graceful_shutdown_seconds
        self._shutdown_budget: WorkflowManagerShutdownBudget = shutdown_budget
        self.enable_isolated_strict_runtime = bool(enable_isolated_strict_runtime)
        self._enable_isolated_strict_codex_jobs = bool(enable_isolated_strict_codex_jobs)
        self.enable_strict_agent = bool(enable_strict_agent)
        self.enable_strict_child_workflows = bool(enable_strict_child_workflows)
        self._accepting = True
        self._lifecycle_lock = asyncio.Lock()
        self._shutdown_report: WorkflowShutdownReport | None = None
        self._shutdown_task: asyncio.Task[WorkflowShutdownReport] | None = None
        self._records: dict[str, _ManagedWorker] = {}
        self._lifecycle_handler: _WorkerLifecycleHandler | None = None
        self._lifecycle_sync_tasks: set[asyncio.Task[None]] = set()
        self._lifecycle_sync_closing = False

    @property
    def allowed_roots(self) -> tuple[str, ...]:
        if self._allowed_roots_source is not None:
            return self._allowed_roots_source.snapshot.roots
        return self._fixed_allowed_roots or ()

    def set_lifecycle_handler(self, handler: _WorkerLifecycleHandler) -> None:
        """Attach the owning service's private request-lifecycle observer."""
        self._lifecycle_handler = handler

    async def sync_if_current_exit(
        self,
        event: _WorkerLifecycleEvent,
        operation: _WorkerLifecycleOperation,
    ) -> bool:
        """Run a short CAS only while the observed worker launch is current."""
        async with self._lifecycle_lock:
            record = self._records.get(event.run_id)
            if (
                record is None
                or record.launch_id != event.launch_id
                or record.workflow_id != event.workflow_id
                or record.process is None
                or record.process.pid != event.pid
                or record.returncode != event.returncode
                or record.state != event.state
            ):
                return False
            await operation()
            return True

    def _lifecycle_event(
        self,
        record: _ManagedWorker,
        phase: Literal["recovering", "exited"],
        manifest: Mapping[str, object] | None = None,
    ) -> _WorkerLifecycleEvent:
        status = self.get_status(record.run_dir.name)
        if status is None:
            raise WorkflowManagerError("managed worker status is unavailable")
        request_digest = (
            record.request_digest if manifest is None else manifest.get("request_digest")
        )
        run_format_version = (
            record.run_format_version if manifest is None else manifest.get("run_format_version")
        )
        return _WorkerLifecycleEvent(
            phase=phase,
            run_dir=record.run_dir,
            run_id=record.run_dir.name,
            workflow_id=record.workflow_id,
            request_digest=request_digest if isinstance(request_digest, str) else None,
            run_format_version=(run_format_version if type(run_format_version) is int else None),
            strict_run_verified=record.strict_run_verified,
            launch_id=record.launch_id,
            pid=status.pid,
            returncode=status.returncode,
            state=status.state,
        )

    def _schedule_lifecycle_sync(self, event: _WorkerLifecycleEvent) -> None:
        if self._lifecycle_sync_closing or self._lifecycle_handler is None:
            return
        task = asyncio.create_task(self._run_lifecycle_handler(event))
        self._lifecycle_sync_tasks.add(task)
        task.add_done_callback(self._consume_lifecycle_task)

    async def _run_lifecycle_handler(self, event: _WorkerLifecycleEvent) -> None:
        handler = self._lifecycle_handler
        if handler is None:
            return
        try:
            await handler(event)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _LOGGER.warning("workflow worker lifecycle sync failed (%s)", type(error).__name__)

    def _consume_lifecycle_task(self, task: asyncio.Task[None]) -> None:
        self._lifecycle_sync_tasks.discard(task)
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            _LOGGER.warning("workflow worker lifecycle task failed (%s)", type(error).__name__)

    async def _drain_lifecycle_sync_tasks(self, *, deadline: float | None = None) -> bool:
        pending = set(self._lifecycle_sync_tasks)
        if not pending:
            return True
        initial_timeout = LIFECYCLE_SYNC_DRAIN_SECONDS
        if deadline is not None:
            initial_timeout = min(initial_timeout, max(0.0, deadline - time.monotonic()))
        _done, pending = await asyncio.wait(pending, timeout=initial_timeout)
        for task in pending:
            task.cancel()
        if pending:
            write_timeout = LIFECYCLE_WRITE_DRAIN_SECONDS
            if deadline is not None:
                write_timeout = min(write_timeout, max(0.0, deadline - time.monotonic()))
            _done, pending = await asyncio.wait(pending, timeout=write_timeout)
        return not pending

    def __repr__(self) -> str:
        return (
            "WorkflowWorkerManager("
            f"state_root={str(self.state_root)!r}, "
            f"allowed_roots={self.allowed_roots!r}, accepting={self._accepting})"
        )

    def create_run_directory(self) -> Path:
        if not self._accepting:
            raise WorkflowManagerError("workflow worker manager is shutting down")
        self.state_root.mkdir(parents=True, exist_ok=True)
        if self.state_root.is_symlink():
            raise WorkflowManagerError("workflow state root may not be a symlink")
        for _ in range(5):
            run_id = f"run-{uuid.uuid4().hex}"
            run_dir = self.state_root / run_id
            try:
                run_dir.mkdir(mode=0o700)
            except FileExistsError:
                continue
            if os.name != "nt":
                os.chmod(run_dir, 0o700)
            return run_dir.resolve(strict=True)
        raise WorkflowManagerError("could not allocate a unique workflow run directory")

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: WorkerMode,
        workspace_root: Path | None = None,
        max_live_codex_jobs: int = 1,
        strict_runtime: bool = False,
        strict_child_workflows: bool = False,
        codex_bridge_port: int | None = None,
    ) -> WorkflowWorkerHandle:
        diagnostic = current_startup_diagnostic()
        if diagnostic is not None:
            diagnostic.begin(WorkflowStartupStage.MANAGER_VALIDATION)
        try:
            async with self._lifecycle_lock:
                if not self._accepting:
                    raise WorkflowManagerError("workflow worker manager is shutting down")
                if mode not in {"start", "recover"}:
                    raise WorkflowManagerError("worker mode must be start or recover")
                canonical_run_dir = self._validate_run_directory(run_dir)
                run_id = canonical_run_dir.name
                current = self._records.get(run_id)
                if current is not None and current.state == "running":
                    raise WorkflowManagerError("a worker is already running for this workflow run")
                manifest = self._read_manifest(canonical_run_dir, verify_d6=False)
                strict_verification: StrictWorkflowSnapshotVerification | None = None
                d6_verification: Any | None = None
                strict_execution_mode: str | None = None
                strict_agent_enabled = False
                if manifest.get("run_format_version") == 3:
                    if (
                        not strict_runtime
                        or not strict_child_workflows
                        or not self.enable_isolated_strict_runtime
                        or not self.enable_strict_child_workflows
                    ):
                        raise WorkflowManagerError("strict child Workflow runtime is not supported")
                    d6_verification = self._verify_d6_run(
                        canonical_run_dir,
                        historical_readonly=False,
                        codex_bridge_port=codex_bridge_port,
                    )
                    plan = d6_verification.context.graph_plan
                    manifest_value = d6_verification.context.manifest
                    has_agents = plan.requires_agent
                    declared_jobs = manifest_value.max_live_codex_jobs
                    if max_live_codex_jobs != declared_jobs:
                        raise WorkflowManagerError("worker job limit does not match the manifest")
                    if has_agents:
                        if (
                            declared_jobs != 1
                            or not self.enable_strict_agent
                            or not self._control_token
                            or type(codex_bridge_port) is not int
                            or not 1 <= codex_bridge_port <= 65535
                        ):
                            raise WorkflowManagerError("strict Agent runtime is not available")
                        self._validate_d6_agent_targets(d6_verification, codex_bridge_port)
                        live = True
                        strict_agent_enabled = True
                    else:
                        live = False
                    strict_execution_mode = "d6"
                elif manifest.get("run_format_version") == 2:
                    if not strict_runtime or not self.enable_isolated_strict_runtime:
                        raise WorkflowManagerError("strict workflow runtime is not supported")
                    strict_verification = self._verify_strict_run(canonical_run_dir)
                    definition_revision = strict_verification._definition
                    if (
                        definition_revision is None
                        or type(definition_revision.definition) is not dict
                    ):
                        raise WorkflowManagerError("strict workflow definition is invalid")
                    try:
                        classification = classify_task_tree(
                            definition_revision.definition, strict_contract=True
                        )
                    except TaskTreeClassificationError:
                        raise WorkflowManagerError(
                            "strict workflow definition is invalid"
                        ) from None
                    has_codex_jobs = classification.kind is StrictTaskTreeKind.STRICT_CODEX_JOB
                    has_agents = classification.kind is StrictTaskTreeKind.STRICT_AGENT
                    declared_jobs = manifest.get("max_live_codex_jobs")
                    if type(declared_jobs) is not int or declared_jobs not in {1, 2, 3}:
                        raise WorkflowManagerError("strict workflow job limit is invalid")
                    if max_live_codex_jobs != declared_jobs:
                        raise WorkflowManagerError("worker job limit does not match the manifest")
                    if has_agents:
                        if declared_jobs != 1:
                            raise WorkflowManagerError("strict Agent job limit is invalid")
                        if (
                            not self.enable_strict_agent
                            or not self._control_token
                            or type(codex_bridge_port) is not int
                            or not 1 <= codex_bridge_port <= 65535
                        ):
                            raise WorkflowManagerError("strict Agent runtime is not available")
                        manifest_workspace = strict_verification.manifest.workspace_root
                        try:
                            provider, registry, context = build_codex_agent_runtime(
                                port=codex_bridge_port,
                                allowed_roots=self.allowed_roots,
                                workspace_root=manifest_workspace,
                            )
                            validate_pinned_agent_definition(
                                definition_revision.definition, registry
                            )
                            ledger = open_agent_ledger_for_manifest(
                                canonical_run_dir,
                                strict_verification.manifest,
                                expected_port=codex_bridge_port,
                            )
                            del provider, context, ledger
                        except Exception:
                            raise WorkflowManagerError(
                                "strict Agent ledger or target binding is invalid"
                            ) from None
                        live = True
                        strict_execution_mode = "authorized_agent"
                        strict_agent_enabled = True
                    elif has_codex_jobs:
                        if (
                            not self._enable_isolated_strict_codex_jobs
                            or not self._control_token
                            or type(codex_bridge_port) is not int
                            or not 1 <= codex_bridge_port <= 65535
                        ):
                            raise WorkflowManagerError("strict codex-job runtime is not available")
                        live = True
                        strict_execution_mode = "authorized_codex"
                    else:
                        live = False
                        strict_execution_mode = "isolated"
                else:
                    if strict_runtime:
                        raise WorkflowManagerError("strict runtime option requires a v2 run")
                    live = _codex_job_live(
                        manifest,
                        max_live_codex_jobs=max_live_codex_jobs,
                    )
                canonical_workspace = self._validate_workspace(
                    canonical_run_dir, workspace_root, live
                )
                if strict_verification is not None:
                    expected_workspace = Path(strict_verification.manifest.workspace_root)
                    if canonical_workspace is None or os.path.normcase(
                        os.fspath(canonical_workspace)
                    ) != os.path.normcase(os.fspath(expected_workspace)):
                        raise WorkflowManagerError(
                            "strict workspace does not match the verified manifest"
                        )
                if d6_verification is not None:
                    expected_workspace = Path(d6_verification.context.manifest.workspace_root)
                    if canonical_workspace is None or os.path.normcase(
                        os.fspath(canonical_workspace)
                    ) != os.path.normcase(os.fspath(expected_workspace)):
                        raise WorkflowManagerError(
                            "strict workspace does not match the verified manifest"
                        )
                if live and not self._control_token:
                    raise WorkflowManagerError("live codex-job requires the Bridge control token")
                if diagnostic is not None:
                    diagnostic.complete_if_active(WorkflowStartupStage.MANAGER_VALIDATION)
                    diagnostic.begin(WorkflowStartupStage.WORKER_CONFIG_WRITE)

                launch_id = uuid.uuid4().hex
                config_path = canonical_run_dir / f"worker-config-{launch_id}.json"
                shutdown_file = canonical_run_dir / f"worker-shutdown-{launch_id}.request"
                worker_config: dict[str, object] = {
                    "version": 1,
                    "mode": mode,
                    "workspace_root": (
                        None if canonical_workspace is None else str(canonical_workspace)
                    ),
                    "allowed_roots": list(self.allowed_roots),
                    "shutdown_file": shutdown_file.name,
                }
                if strict_execution_mode == "d6":
                    worker_config = {
                        "version": 3,
                        "mode": mode,
                        "workspace_root": (
                            None if canonical_workspace is None else str(canonical_workspace)
                        ),
                        "allowed_roots": list(self.allowed_roots),
                        "shutdown_file": shutdown_file.name,
                        "strict_runtime": True,
                        "strict_child_workflows": True,
                        "execution_mode": "d6",
                        "strict_agent_enabled": strict_agent_enabled,
                        "codex_bridge_port": codex_bridge_port if live else None,
                    }
                elif strict_execution_mode is not None:
                    worker_config = {
                        "version": 2,
                        "mode": mode,
                        "workspace_root": (
                            None if canonical_workspace is None else str(canonical_workspace)
                        ),
                        "allowed_roots": list(self.allowed_roots),
                        "shutdown_file": shutdown_file.name,
                        "strict_runtime": True,
                        "execution_mode": strict_execution_mode,
                        "codex_bridge_port": codex_bridge_port if live else None,
                    }
                    if strict_execution_mode == "authorized_agent":
                        worker_config["strict_agent_enabled"] = strict_agent_enabled
                _write_private_json(config_path, worker_config)
                if diagnostic is not None:
                    diagnostic.complete_if_active(WorkflowStartupStage.WORKER_CONFIG_WRITE)
                    diagnostic.begin(WorkflowStartupStage.WORKER_SPAWN)
                manifest_workflow_id = manifest.get("workflow_id")
                workflow_id = (
                    manifest_workflow_id if isinstance(manifest_workflow_id, str) else None
                )
                manifest_request_digest = manifest.get("request_digest")
                request_digest = (
                    manifest_request_digest if isinstance(manifest_request_digest, str) else None
                )
                manifest_run_format_version = manifest.get("run_format_version")
                run_format_version = (
                    manifest_run_format_version
                    if type(manifest_run_format_version) is int
                    else None
                )
                record = _ManagedWorker(
                    run_dir=canonical_run_dir,
                    mode=mode,
                    live=live,
                    shutdown_file=shutdown_file,
                    launch_id=launch_id,
                    workflow_id=workflow_id,
                    request_digest=request_digest,
                    run_format_version=run_format_version,
                    strict_run_verified=(
                        d6_verification is not None
                        or (
                            strict_verification is not None
                            and strict_verification.reservation_verified is True
                        )
                    ),
                )
                self._records[run_id] = record
                command = self._command(mode, canonical_run_dir, config_path)
                environment = build_worker_environment(
                    os.environ,
                    control_token=self._control_token if live else None,
                )
                if strict_execution_mode == "authorized_codex":
                    environment["CODEXBRIDGE_WORKFLOW_BRIDGE_PORT"] = str(codex_bridge_port)
                elif strict_execution_mode == "authorized_agent":
                    environment["CODEXBRIDGE_WORKFLOW_BRIDGE_PORT"] = str(codex_bridge_port)
                    environment["CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED"] = "1"
                elif strict_execution_mode == "d6":
                    environment["CODEXBRIDGE_WORKFLOW_STRICT_CHILD_WORKFLOWS_ENABLED"] = "1"
                    if strict_agent_enabled:
                        environment["CODEXBRIDGE_WORKFLOW_BRIDGE_PORT"] = str(codex_bridge_port)
                        environment["CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED"] = "1"
                if diagnostic is not None:
                    diagnostic.mark_worker_spawned(None)
                append_lifecycle_event(
                    canonical_run_dir,
                    source="bridge",
                    event="worker_launch_requested",
                    run_id=run_id,
                    workflow_id=record.workflow_id,
                    launch_id=launch_id,
                    mode=mode,
                )
                if mode == "recover" and self._lifecycle_handler is not None:
                    try:
                        await self._lifecycle_handler(
                            self._lifecycle_event(record, "recovering", manifest)
                        )
                    except BaseException as error:
                        if self._records.get(run_id) is record:
                            if current is None:
                                self._records.pop(run_id, None)
                            else:
                                self._records[run_id] = current
                        if isinstance(error, asyncio.CancelledError):
                            raise
                        if isinstance(error, WorkflowManagerError):
                            raise
                        raise WorkflowManagerError(
                            "workflow recovery request state could not be prepared"
                        ) from None
                try:
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        cwd=str(canonical_run_dir),
                        env=environment,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                except (OSError, ValueError) as error:
                    append_lifecycle_event(
                        canonical_run_dir,
                        source="bridge",
                        event="worker_spawn_failed",
                        run_id=run_id,
                        workflow_id=record.workflow_id,
                        launch_id=launch_id,
                        mode=mode,
                        reason_code=(
                            "spawn_os_error" if isinstance(error, OSError) else "spawn_value_error"
                        ),
                        exception_class=type(error).__name__,
                    )
                    if diagnostic is not None:
                        diagnostic.mark_worker_spawned(False)
                        diagnostic.fail(error)
                    record.state = "failed"
                    record.error = "workflow worker process could not be started"
                    raise WorkflowManagerError(record.error) from None
                except asyncio.CancelledError as error:
                    append_lifecycle_event(
                        canonical_run_dir,
                        source="bridge",
                        event="worker_spawn_outcome_unknown",
                        run_id=run_id,
                        workflow_id=record.workflow_id,
                        launch_id=launch_id,
                        mode=mode,
                        reason_code="spawn_cancelled_outcome_unknown",
                        exception_class=type(error).__name__,
                    )
                    raise
                except Exception as error:
                    append_lifecycle_event(
                        canonical_run_dir,
                        source="bridge",
                        event="worker_spawn_outcome_unknown",
                        run_id=run_id,
                        workflow_id=record.workflow_id,
                        launch_id=launch_id,
                        mode=mode,
                        reason_code="spawn_exception_outcome_unknown",
                        exception_class=type(error).__name__,
                    )
                    raise
                record.process = process
                append_lifecycle_event(
                    canonical_run_dir,
                    source="bridge",
                    event="worker_spawn_succeeded",
                    run_id=run_id,
                    workflow_id=record.workflow_id,
                    launch_id=launch_id,
                    mode=mode,
                    pid=process.pid,
                )
                if diagnostic is not None:
                    diagnostic.mark_worker_spawned(True)
                    diagnostic.complete_if_active(WorkflowStartupStage.WORKER_SPAWN)
                record.exit_task = asyncio.create_task(self._observe_exit(record))
                return WorkflowWorkerHandle(self, run_id, process.pid)
        except BaseException as error:
            if diagnostic is not None:
                diagnostic.fail(error)
            raise

    def get_status(self, run_id: str) -> WorkflowWorkerStatus | None:
        record = self._records.get(run_id)
        if record is None:
            return None
        process = record.process
        process_returncode = None if process is None else process.returncode
        returncode = record.returncode
        state = record.state
        if process_returncode is not None:
            returncode = process_returncode
            if record.shutdown_requested:
                state = "stopped"
            elif returncode == 0:
                state = "completed"
            else:
                state = "failed"
        return WorkflowWorkerStatus(
            run_id=run_id,
            state=state,
            pid=None if process is None else process.pid,
            returncode=returncode,
            error=record.error,
            workflow_id=record.workflow_id,
            launch_id=record.launch_id,
        )

    @property
    def shutdown_budget_seconds(self) -> float:
        return self._shutdown_budget.total_seconds

    async def shutdown(self, *, ownership_scan_required: bool = True) -> WorkflowShutdownReport:
        if self._shutdown_report is not None:
            return self._shutdown_report
        if self._shutdown_task is None:
            self._accepting = False
            task = asyncio.create_task(
                self._finish_shutdown_coordinated(ownership_scan_required=ownership_scan_required)
            )
            task.add_done_callback(self._consume_shutdown_task)
            self._shutdown_task = task
        return await asyncio.shield(self._shutdown_task)

    async def _finish_shutdown_coordinated(
        self, *, ownership_scan_required: bool
    ) -> WorkflowShutdownReport:
        started = time.monotonic()
        deadline = started + self._shutdown_budget.total_seconds
        lock_started = time.monotonic()
        try:
            await asyncio.wait_for(
                self._lifecycle_lock.acquire(),
                timeout=max(0.0, deadline - time.monotonic()),
            )
        except TimeoutError:
            self._shutdown_report = WorkflowShutdownReport(
                frozenset(),
                False,
                ("workflow lifecycle lock acquisition timed out",),
                cleanup_complete=False,
            )
            _log_shutdown_stage(
                "lifecycle_lock",
                duration=time.monotonic() - lock_started,
                budget_seconds=self._shutdown_budget.total_seconds,
                complete=False,
                timed_out=True,
                error_category="TimeoutError",
            )
            return self._shutdown_report
        try:
            records = tuple(self._records.values())
            running = tuple(record for record in records if record.state == "running")
        finally:
            self._lifecycle_lock.release()
        _log_shutdown_stage(
            "lifecycle_lock",
            duration=time.monotonic() - lock_started,
            budget_seconds=self._shutdown_budget.total_seconds,
            complete=True,
        )
        try:
            return await self._finish_shutdown(
                running,
                records,
                started_at=started,
                deadline=deadline,
                ownership_scan_required=ownership_scan_required,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._shutdown_report = WorkflowShutdownReport(
                frozenset(),
                False,
                ("workflow manager shutdown failed",),
                cleanup_complete=False,
            )
            _log_shutdown_stage(
                "manager",
                duration=time.monotonic() - started,
                budget_seconds=self._shutdown_budget.total_seconds,
                complete=False,
                timed_out=time.monotonic() >= deadline,
                error_category=type(error).__name__,
            )
            return self._shutdown_report

    @staticmethod
    def _consume_shutdown_task(task: asyncio.Task[WorkflowShutdownReport]) -> None:
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            _LOGGER.error("workflow shutdown task failed (%s)", type(error).__name__)

    async def _finish_shutdown(
        self,
        running: tuple[_ManagedWorker, ...],
        records: tuple[_ManagedWorker, ...],
        *,
        started_at: float,
        deadline: float,
        ownership_scan_required: bool,
    ) -> WorkflowShutdownReport:
        budget = self._shutdown_budget
        pre_scan_deadline = started_at + budget.pre_scan_seconds
        lifecycle_event_failures = 0
        _log_shutdown_stage(
            "begin",
            duration=0.0,
            budget_seconds=budget.total_seconds,
            complete=True,
            worker_count=len(running),
        )

        def append_event(record: _ManagedWorker, event: str, **fields: object) -> None:
            nonlocal lifecycle_event_failures
            try:
                append_lifecycle_event(
                    record.run_dir,
                    source="bridge",
                    event=event,
                    run_id=record.run_dir.name,
                    workflow_id=record.workflow_id,
                    launch_id=record.launch_id,
                    mode=record.mode,
                    **fields,
                )
            except Exception as error:
                lifecycle_event_failures += 1
                _LOGGER.warning("workflow lifecycle event write failed (%s)", type(error).__name__)

        signal_started = time.monotonic()
        signal_failures = 0
        for index, record in enumerate(running):
            if time.monotonic() >= pre_scan_deadline:
                signal_failures += len(running) - index
                break
            record.shutdown_requested = True
            try:
                _write_shutdown_signal(record.shutdown_file)
            except OSError as error:
                signal_failures += 1
                record.error = "workflow worker shutdown signal could not be written"
                append_event(
                    record,
                    "shutdown_signal_failed",
                    pid=None if record.process is None else record.process.pid,
                    reason_code="shutdown_signal_write_failed",
                    exception_class=type(error).__name__,
                )
            else:
                append_event(
                    record,
                    "shutdown_signal_requested",
                    pid=None if record.process is None else record.process.pid,
                )
        _log_shutdown_stage(
            "worker_signal",
            duration=time.monotonic() - signal_started,
            budget_seconds=max(0.0, pre_scan_deadline - signal_started),
            complete=signal_failures == 0,
            timed_out=time.monotonic() >= pre_scan_deadline,
            worker_count=len(running),
            error_category="OSError" if signal_failures else None,
        )

        tasks = [record.exit_task for record in running if record.exit_task is not None]
        graceful_started = time.monotonic()
        graceful_timeout = min(
            budget.graceful_worker_wait_seconds,
            max(0.0, pre_scan_deadline - graceful_started),
        )
        pending = await _wait_tasks(tasks, graceful_timeout)
        _log_shutdown_stage(
            "worker_graceful_wait",
            duration=time.monotonic() - graceful_started,
            budget_seconds=graceful_timeout,
            complete=not pending,
            timed_out=bool(pending),
            worker_count=len(tasks),
        )

        terminate_started = time.monotonic()
        terminate_failures = 0
        for record in running:
            if record.exit_task not in pending or record.process is None:
                continue
            if time.monotonic() >= pre_scan_deadline:
                break
            append_event(record, "worker_terminate_requested", pid=record.process.pid)
            try:
                record.process.terminate()
            except ProcessLookupError as error:
                terminate_failures += 1
                append_event(
                    record,
                    "worker_terminate_failed",
                    pid=record.process.pid,
                    reason_code="process_already_exited",
                    exception_class=type(error).__name__,
                )
            except Exception as error:
                terminate_failures += 1
                append_event(
                    record,
                    "worker_terminate_failed",
                    pid=record.process.pid,
                    reason_code="terminate_failed",
                    exception_class=type(error).__name__,
                )
        terminate_wait = min(
            budget.terminate_wait_seconds,
            max(0.0, pre_scan_deadline - time.monotonic()),
        )
        pending = await _wait_tasks(pending, terminate_wait)
        _log_shutdown_stage(
            "worker_terminate",
            duration=time.monotonic() - terminate_started,
            budget_seconds=terminate_wait,
            complete=not pending and terminate_failures == 0,
            timed_out=bool(pending),
            worker_count=len(tasks),
            error_category="ProcessError" if terminate_failures else None,
        )

        kill_started = time.monotonic()
        kill_failures = 0
        for record in running:
            if record.exit_task not in pending or record.process is None:
                continue
            if time.monotonic() >= pre_scan_deadline:
                break
            append_event(record, "worker_kill_requested", pid=record.process.pid)
            try:
                record.process.kill()
            except ProcessLookupError as error:
                kill_failures += 1
                append_event(
                    record,
                    "worker_kill_failed",
                    pid=record.process.pid,
                    reason_code="process_already_exited",
                    exception_class=type(error).__name__,
                )
            except Exception as error:
                kill_failures += 1
                append_event(
                    record,
                    "worker_kill_failed",
                    pid=record.process.pid,
                    reason_code="kill_failed",
                    exception_class=type(error).__name__,
                )
        kill_wait = min(
            budget.kill_wait_seconds,
            max(0.0, pre_scan_deadline - time.monotonic()),
        )
        pending = await _wait_tasks(pending, kill_wait)
        _log_shutdown_stage(
            "worker_kill",
            duration=time.monotonic() - kill_started,
            budget_seconds=kill_wait,
            complete=not pending and kill_failures == 0,
            timed_out=bool(pending),
            worker_count=len(tasks),
            error_category="ProcessError" if kill_failures else None,
        )

        worker_shutdown_complete = not pending
        worker_errors: list[str] = []
        if pending:
            worker_errors.append("workflow workers did not stop")
        for record in running:
            if record.exit_task in pending:
                record.state = "shutdown_failed"
                record.error = "workflow worker did not exit after terminate and kill"
                append_event(
                    record,
                    "worker_shutdown_failed",
                    pid=None if record.process is None else record.process.pid,
                    reason_code="worker_did_not_exit",
                )

        self._lifecycle_sync_closing = True
        lifecycle_drain_started = time.monotonic()
        lifecycle_drain_budget = min(
            budget.lifecycle_sync_wait_seconds + budget.lifecycle_write_wait_seconds,
            max(0.0, pre_scan_deadline - lifecycle_drain_started),
        )
        lifecycle_sync_drained = await self._drain_lifecycle_sync_tasks(deadline=pre_scan_deadline)
        _log_shutdown_stage(
            "lifecycle_drain",
            duration=time.monotonic() - lifecycle_drain_started,
            budget_seconds=lifecycle_drain_budget,
            complete=lifecycle_sync_drained,
            timed_out=not lifecycle_sync_drained,
            worker_count=len(self._lifecycle_sync_tasks),
        )

        if not lifecycle_sync_drained:
            worker_errors.append("worker lifecycle sync did not drain")
        if lifecycle_event_failures:
            worker_errors.append("workflow lifecycle event persistence failed")

        snapshot = _ShutdownOwnershipSnapshot(
            state_root=self.state_root,
            allowed_roots=self.allowed_roots,
            runs=tuple(_ShutdownRunSnapshot(record.run_dir, record.live) for record in records),
            worker_shutdown_complete=worker_shutdown_complete,
            lifecycle_sync_drained=lifecycle_sync_drained,
        )
        scan_started = time.monotonic()
        if not ownership_scan_required:
            run_count = None
            report = WorkflowShutdownReport(
                frozenset(),
                False,
                tuple(dict.fromkeys(worker_errors)),
                cleanup_complete=not worker_errors,
                ownership_scan_skipped=True,
            )
            scan_timed_out = False
            scan_thread_alive = False
        else:
            scan_deadline = deadline - budget.margin_seconds
            scan_timeout = min(
                budget.ownership_scan_wait_seconds,
                max(0.0, scan_deadline - scan_started),
            )
            if scan_timeout <= 0:
                scan_errors = list(worker_errors)
                if not lifecycle_sync_drained:
                    scan_errors.append("worker lifecycle sync did not drain")
                scan_errors.append("persisted workflow ownership scan timed out")
                run_count = 0
                report = WorkflowShutdownReport(
                    frozenset(),
                    False,
                    tuple(dict.fromkeys(scan_errors)),
                )
                scan_timed_out = True
                scan_thread_alive = False
                scan_progress = _ShutdownScanProgressSnapshot(
                    phase="unknown",
                    substage="unknown",
                    phase_duration_seconds=0.0,
                    phase_budget_seconds=0.0,
                    target_count=None,
                    processed_count=0,
                )
            else:
                (
                    report,
                    scan_timed_out,
                    scan_thread_alive,
                    run_count,
                    scan_progress,
                ) = await _run_shutdown_scan_daemon(snapshot, timeout=scan_timeout)
            _log_shutdown_stage(
                "ownership_scan",
                duration=time.monotonic() - scan_started,
                budget_seconds=scan_timeout,
                complete=report.ownership_complete,
                timed_out=scan_timed_out,
                worker_count=len(running),
                run_count=run_count,
                owned_turn_count=len(report.owned_turns),
                thread_alive=scan_thread_alive,
                phase=scan_progress.phase,
                substage=scan_progress.substage,
                processed_count=scan_progress.processed_count,
                target_count=scan_progress.target_count,
                progress_duration=scan_progress.phase_duration_seconds,
                error_category=(
                    "TimeoutError"
                    if scan_timed_out
                    else "WorkflowOwnershipIncomplete"
                    if not report.ownership_complete
                    else None
                ),
                ownership_scan_skipped=False,
                scan_status="complete" if report.ownership_complete else "incomplete",
            )
        cleanup_complete = not worker_errors
        if ownership_scan_required:
            report = WorkflowShutdownReport(
                report.owned_turns,
                report.ownership_complete and cleanup_complete,
                tuple(dict.fromkeys((*report.errors, *worker_errors))),
                cleanup_complete=cleanup_complete,
            )
        else:
            report = WorkflowShutdownReport(
                frozenset(),
                False,
                tuple(dict.fromkeys(worker_errors)),
                cleanup_complete=cleanup_complete,
                ownership_scan_skipped=True,
            )
        self._shutdown_report = report
        final_state = (
            "complete"
            if report.ownership_complete
            else "skipped"
            if report.ownership_scan_skipped and report.cleanup_complete
            else "incomplete"
        )
        _log_shutdown_stage(
            final_state,
            duration=time.monotonic() - started_at,
            budget_seconds=self._shutdown_budget.total_seconds,
            complete=report.ownership_complete,
            timed_out=time.monotonic() >= deadline,
            worker_count=len(running),
            run_count=run_count,
            owned_turn_count=len(report.owned_turns),
            error_category=(
                "WorkflowShutdownIncomplete"
                if not report.ownership_complete and not report.ownership_scan_skipped
                else "WorkflowCleanupIncomplete"
                if not report.cleanup_complete
                else None
            ),
            ownership_scan_skipped=report.ownership_scan_skipped,
            cleanup_complete=report.cleanup_complete,
            scan_status=(
                "skipped"
                if report.ownership_scan_skipped
                else "complete"
                if report.ownership_complete
                else "incomplete"
            ),
        )
        return report

    async def _observe_exit(self, record: _ManagedWorker) -> int:
        process = record.process
        if process is None:
            raise WorkflowManagerError("managed worker process is unavailable")
        returncode = await process.wait()
        record.returncode = returncode
        if record.shutdown_requested:
            record.state = "stopped"
            if returncode != 0 and record.error is None:
                record.error = "workflow worker exited during shutdown"
        elif returncode == 0:
            record.state = "completed"
        else:
            record.state = "failed"
        if returncode != 0 and record.error is None:
            record.error = f"workflow worker exited with code {returncode}"
        append_lifecycle_event(
            record.run_dir,
            source="bridge",
            event="worker_exited",
            run_id=record.run_dir.name,
            workflow_id=record.workflow_id,
            launch_id=record.launch_id,
            mode=record.mode,
            pid=process.pid,
            returncode=returncode,
            shutdown_requested=record.shutdown_requested,
            state=record.state,
        )
        if not self._lifecycle_sync_closing:
            self._schedule_lifecycle_sync(self._lifecycle_event(record, "exited"))
        return returncode

    def _validate_run_directory(self, run_dir: Path) -> Path:
        candidate = Path(run_dir).expanduser()
        if candidate.is_symlink():
            raise WorkflowManagerError("workflow run directory may not be a symlink")
        try:
            canonical = candidate.resolve(strict=True)
            root = self.state_root.resolve(strict=True)
        except OSError:
            raise WorkflowManagerError(
                "workflow run directory or state root is unavailable"
            ) from None
        if (
            not canonical.is_dir()
            or not _RUN_ID_RE.fullmatch(canonical.name)
            or canonical.parent != root
        ):
            raise WorkflowManagerError(
                "workflow run directory must be a unique child of state root"
            )
        return canonical

    def _read_manifest(
        self,
        run_dir: Path,
        *,
        verify_d6: bool = True,
    ) -> dict[str, object]:
        return _read_manifest_readonly(
            run_dir,
            state_root=self.state_root,
            allowed_roots=self.allowed_roots,
            verify_d6=verify_d6,
        )

    def _verify_strict_run(self, run_dir: Path) -> StrictWorkflowSnapshotVerification:
        return _verify_strict_run_readonly(run_dir, self.allowed_roots)

    def _verify_d6_run(
        self,
        run_dir: Path,
        *,
        historical_readonly: bool,
        codex_bridge_port: int | None = None,
    ) -> Any:
        try:
            from .d6_reservation import (
                D6AgentReservationConfigV1,
                D6RootReservationCoordinator,
            )

            agent_config = None
            if not historical_readonly and codex_bridge_port is not None:
                agent_config = D6AgentReservationConfigV1(
                    allowed_roots=self.allowed_roots,
                    port=(self._valid_bridge_port(codex_bridge_port)),
                    strict_runtime_enabled=self.enable_isolated_strict_runtime,
                    strict_agent_enabled=self.enable_strict_agent,
                )
            coordinator = D6RootReservationCoordinator(
                self.state_root,
                self.allowed_roots,
            )
            return coordinator.verify_reserved_d6(
                run_dir.name,
                agent_config=agent_config,
                historical_readonly=historical_readonly,
            )
        except Exception:
            raise WorkflowManagerError("D6 root reservation is invalid") from None

    @staticmethod
    def _valid_bridge_port(port: int | None) -> int:
        if type(port) is not int or not 1 <= port <= 65535:
            raise WorkflowManagerError("D6 Agent target configuration is invalid")
        return port

    def _validate_d6_agent_targets(self, reserved: Any, port: int) -> None:
        try:
            from .agent_runtime import build_codex_agent_runtime, validate_pinned_agent_definition
            from .task_tree import definition_has_call_target

            _provider, registry, _context = build_codex_agent_runtime(
                port=port,
                allowed_roots=self.allowed_roots,
                workspace_root=reserved.context.manifest.workspace_root,
            )
            for node in reserved.context.graph_plan.nodes:
                revision = reserved.snapshot.revision(node.definition_id, node.revision)
                if definition_has_call_target(
                    revision.definition,
                    "codexbridge-agent",
                ):
                    validate_pinned_agent_definition(revision.definition, registry)
        except Exception:
            raise WorkflowManagerError("D6 Agent target or pinned definition is invalid") from None

    def _validate_workspace(
        self,
        run_dir: Path,
        workspace_root: Path | None,
        live: bool,
    ) -> Path | None:
        if workspace_root is None:
            if live:
                raise WorkflowManagerError("live codex-job requires an explicit allowed workspace")
            return None
        try:
            policy = AllowedPathPolicy(self.allowed_roots)
            canonical_text = policy.validate_cwd(str(workspace_root))
        except (PathPolicyError, OSError):
            raise WorkflowManagerError(
                "workflow workspace is outside an allowed existing root"
            ) from None
        canonical = Path(canonical_text)
        if not os.access(canonical, os.W_OK):
            raise WorkflowManagerError("workflow workspace is not writable")
        if (
            canonical == run_dir
            or canonical.is_relative_to(run_dir)
            or run_dir.is_relative_to(canonical)
        ):
            raise WorkflowManagerError("workflow state and job workspace must be separate")
        return canonical

    def _command(self, mode: WorkerMode, run_dir: Path, config_path: Path) -> tuple[str, ...]:
        arguments = (
            "--mode",
            mode,
            "--run-dir",
            str(run_dir),
            "--config",
            str(config_path),
        )
        if self._frozen:
            return (self._python_executable, WORKFLOW_WORKER_FLAG, *arguments)
        return (
            self._python_executable,
            "-m",
            "codex_bridge.workflows.worker_entry",
            *arguments,
        )


def _log_shutdown_stage(
    state: str,
    *,
    duration: float,
    budget_seconds: float,
    complete: bool,
    timed_out: bool = False,
    worker_count: int | None = None,
    run_count: int | None = None,
    owned_turn_count: int | None = None,
    thread_alive: bool | None = None,
    error_category: str | None = None,
    phase: str | None = None,
    substage: str | None = None,
    processed_count: int | None = None,
    target_count: int | None = None,
    progress_duration: float | None = None,
    ownership_scan_skipped: bool | None = None,
    cleanup_complete: bool | None = None,
    scan_status: str | None = None,
) -> None:
    log_event(
        "workflow.manager.shutdown.stage",
        state=state,
        duration=max(0.0, duration),
        budget_seconds=max(0.0, budget_seconds),
        complete=complete,
        timed_out=timed_out,
        worker_count=worker_count,
        run_count=run_count,
        owned_turn_count=owned_turn_count,
        thread_alive=thread_alive,
        error_category=error_category,
        phase=phase,
        substage=substage,
        processed_count=processed_count,
        target_count=target_count,
        progress_duration=progress_duration,
        ownership_scan_skipped=ownership_scan_skipped,
        cleanup_complete=cleanup_complete,
        scan_status=scan_status,
        process_id=os.getpid(),
    )


def _read_manifest_readonly(
    run_dir: Path,
    *,
    state_root: Path,
    allowed_roots: tuple[str, ...],
    verify_d6: bool = True,
) -> dict[str, object]:
    manifest_path = run_dir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise WorkflowManagerError("workflow run manifest is unavailable")
    try:
        manifest_bytes = manifest_path.read_bytes()
        value = json.loads(manifest_bytes, object_pairs_hook=_unique_json_object)
    except (OSError, ValueError):
        raise WorkflowManagerError("workflow run manifest is invalid") from None
    if not isinstance(value, dict):
        raise WorkflowManagerError("workflow run manifest must be an object")
    if "run_format_version" in value:
        run_format_version = value.get("run_format_version")
        if type(run_format_version) is not int or run_format_version not in {2, 3}:
            raise WorkflowManagerError("workflow run format is unsupported")
        if run_format_version == 3:
            try:
                from .d6_child_bindings import parse_d6_root_manifest_v3

                manifest = parse_d6_root_manifest_v3(manifest_bytes)
                run_format = classify_readonly(
                    run_dir.parent,
                    run_dir.name,
                    manifest_bytes,
                    expected_workflow_id=manifest.workflow_id,
                    expected_request_digest=manifest.request_digest,
                )
                if run_format is not RunFormatVersion.STRICT_V3:
                    raise ValueError
                if verify_d6:
                    from .d6_reservation import D6RootReservationCoordinator

                    verified = D6RootReservationCoordinator(
                        state_root,
                        allowed_roots,
                    ).verify_reserved_d6(run_dir.name, historical_readonly=True)
                    return verified.context.manifest.to_dict()
                return manifest.to_dict()
            except Exception:
                raise WorkflowManagerError("workflow request binding is invalid") from None
        workflow_id = value.get("workflow_id")
        request_digest = value.get("request_digest")
        if type(workflow_id) is not str or type(request_digest) is not str:
            raise WorkflowManagerError("workflow request binding is invalid")
        try:
            verification = verify_strict_reserved_readonly(
                run_dir.parent,
                run_dir.name,
                manifest_bytes,
                expected_workflow_id=workflow_id,
                expected_request_digest=request_digest,
                allowed_roots=allowed_roots,
            )
        except StrictReaderGateError:
            raise WorkflowManagerError("workflow request binding is invalid") from None
        if verification is None:
            raise WorkflowManagerError("workflow request binding is invalid")
        return verification.manifest.to_dict()

    request_database = run_dir.parent / "requests.sqlite"
    try:
        if request_database.is_symlink():
            raise WorkflowManagerError("workflow request storage is unavailable")
        if request_database.exists():
            if not request_database.is_file():
                raise WorkflowManagerError("workflow request storage is unavailable")
            workflow_id = value.get("workflow_id")
            request_digest = value.get("request_digest")
            if type(workflow_id) is not str or type(request_digest) is not str:
                raise WorkflowManagerError("workflow request binding is invalid")
            run_format = classify_readonly(
                run_dir.parent,
                run_dir.name,
                manifest_bytes,
                expected_workflow_id=workflow_id,
                expected_request_digest=request_digest,
            )
            if run_format is not RunFormatVersion.LEGACY_V1:
                raise WorkflowManagerError("workflow run format is unsupported")
    except WorkflowManagerError:
        raise
    except Exception:
        raise WorkflowManagerError("workflow request binding is invalid") from None
    return value


def _verify_strict_run_readonly(
    run_dir: Path,
    allowed_roots: tuple[str, ...],
) -> StrictWorkflowSnapshotVerification:
    manifest_path = run_dir / "manifest.json"
    try:
        manifest_bytes = manifest_path.read_bytes()
        value = json.loads(manifest_bytes, object_pairs_hook=_unique_json_object)
        if not isinstance(value, dict):
            raise ValueError
        workflow_id = value.get("workflow_id")
        request_digest = value.get("request_digest")
        if type(workflow_id) is not str or type(request_digest) is not str:
            raise ValueError
        verification = verify_strict_reserved_readonly(
            run_dir.parent,
            run_dir.name,
            manifest_bytes,
            expected_workflow_id=workflow_id,
            expected_request_digest=request_digest,
            allowed_roots=allowed_roots,
        )
        if verification is None or verification.reservation_verified is not True:
            raise ValueError
        return verification
    except Exception:
        raise WorkflowManagerError("workflow request binding is invalid") from None


def _shutdown_scan_cancelled(cancel_event: threading.Event, deadline: float) -> bool:
    return cancel_event.is_set() or time.monotonic() >= deadline


def _shutdown_scan_sql_timeout(deadline: float) -> float:
    return max(0.001, min(2.0, deadline - time.monotonic()))


def _collect_shutdown_ownership(
    snapshot: _ShutdownOwnershipSnapshot,
    cancel_event: threading.Event,
    deadline: float,
    progress: _ShutdownScanProgress,
) -> WorkflowShutdownReport:
    progress.begin_phase("adapter_import", substage="import")
    try:
        from .codex_job_adapter import CodexJobAdapter
    except Exception as error:
        progress.end_phase(complete=False, error_category=type(error).__name__)
        raise
    progress.end_phase(complete=True)

    owned_turns: set[tuple[str, str]] = set()
    errors: list[str] = []
    ownership_complete = True
    if not snapshot.worker_shutdown_complete:
        ownership_complete = False
        errors.append("workflow workers did not stop")
    if not snapshot.lifecycle_sync_drained:
        ownership_complete = False
        errors.append("worker lifecycle sync did not drain")

    ownership_runs: dict[Path, bool] = {run.run_dir: run.live for run in snapshot.runs}
    if _shutdown_scan_cancelled(cancel_event, deadline):
        errors.append("persisted workflow ownership scan timed out")
        progress.begin_phase("persisted_live_runs", substage="request_query")
        progress.end_phase(complete=False, timed_out=True, error_category="TimeoutError")
        return WorkflowShutdownReport(frozenset(), False, tuple(errors))
    verified_d6_run_ids: set[str] | None = (
        set() if snapshot.worker_shutdown_complete and snapshot.lifecycle_sync_drained else None
    )
    progress.begin_phase("persisted_live_runs", substage="request_query")
    persisted_runs, persisted_complete = _persisted_live_run_directories(
        snapshot.state_root,
        allowed_roots=snapshot.allowed_roots,
        shutdown_deadline=deadline,
        cancel_event=cancel_event,
        progress=progress,
        verified_d6_run_ids=verified_d6_run_ids,
    )
    persisted_timed_out = _shutdown_scan_cancelled(cancel_event, deadline)
    progress.end_phase(
        complete=persisted_complete,
        timed_out=not persisted_complete and persisted_timed_out,
        error_category=(
            "TimeoutError"
            if not persisted_complete and persisted_timed_out
            else "WorkflowOwnershipIncomplete"
            if not persisted_complete
            else None
        ),
    )
    if not persisted_complete:
        ownership_complete = False
        errors.append("persisted workflow run list is incomplete")
    for run_dir in persisted_runs:
        ownership_runs.setdefault(run_dir, True)

    progress.begin_phase(
        "active_run_ownership",
        substage="manifest_validate",
        target_count=len(ownership_runs),
    )
    active_scan_complete = True
    for run_count, (run_dir, live) in enumerate(ownership_runs.items(), start=1):
        progress.set_processed_count(run_count - 1)
        if _shutdown_scan_cancelled(cancel_event, deadline):
            ownership_complete = False
            active_scan_complete = False
            errors.append("persisted workflow ownership scan timed out")
            break
        if not live:
            progress.publish(owned_turns, run_count=run_count)
            progress.set_processed_count(run_count)
            continue
        database_path = run_dir / "codex_jobs.sqlite"
        try:
            progress.set_substage("manifest_validate")
            persisted_manifest = _read_manifest_readonly(
                run_dir,
                state_root=snapshot.state_root,
                allowed_roots=snapshot.allowed_roots,
                verify_d6=(verified_d6_run_ids is None or run_dir.name not in verified_d6_run_ids),
            )
            if persisted_manifest.get("run_format_version") == 3:
                # D6 Agent ownership is inventoried from its verified root/child ledgers below.
                # D6 intentionally does not create the legacy codex_jobs.sqlite database.
                progress.publish(owned_turns, run_count=run_count)
                progress.set_processed_count(run_count)
                continue
            if persisted_manifest.get("run_format_version") == 2:
                progress.set_substage("strict_run_verify")
                verification = _verify_strict_run_readonly(run_dir, snapshot.allowed_roots)
                pinned = verification._definition
                if pinned is None or type(pinned.definition) is not dict:
                    raise WorkflowManagerError("strict workflow definition is unavailable")
                classification = classify_task_tree(pinned.definition, strict_contract=True)
                if classification.kind is StrictTaskTreeKind.STRICT_AGENT:
                    # Agent ownership is read from every reserved strict run below.
                    progress.publish(owned_turns, run_count=run_count)
                    progress.set_processed_count(run_count)
                    continue

            turns: set[tuple[str, str]]
            if database_path.is_symlink() or not database_path.is_file():
                turns, complete = set(), False
            else:
                expected_workflow_id: str | None = None
                expected_task_identities: tuple[str, ...] | None = None
                try:
                    progress.set_substage("manifest_validate")
                    persisted_manifest = _read_manifest_readonly(
                        run_dir,
                        state_root=snapshot.state_root,
                        allowed_roots=snapshot.allowed_roots,
                    )
                    if persisted_manifest.get("run_format_version") == 2:
                        expected_workflow_id = str(persisted_manifest["workflow_id"])
                        progress.set_substage("strict_run_verify")
                        verification = _verify_strict_run_readonly(run_dir, snapshot.allowed_roots)
                        pinned = verification._definition
                        if pinned is None or pinned.contract is None:
                            raise WorkflowManagerError("strict workflow definition is unavailable")
                        from .interpreter import _strict_codex_job_task_identities

                        expected_task_identities = _strict_codex_job_task_identities(
                            pinned.definition,
                            verification._normalized_input,
                            pinned.max_live_codex_jobs,
                        )
                except WorkflowManagerError:
                    expected_workflow_id = ""
                progress.set_substage("codex_jobs_read")
                turns, complete = CodexJobAdapter.read_shutdown_ownership(
                    database_path,
                    expected_workflow_id=expected_workflow_id,
                    expected_task_identities=expected_task_identities,
                    timeout_seconds=_shutdown_scan_sql_timeout(deadline),
                    cancellation_check=lambda: _shutdown_scan_cancelled(cancel_event, deadline),
                )
        except Exception:
            turns, complete = set(), False
        if not complete:
            active_scan_complete = False
        owned_turns.update(turns)
        progress.publish(owned_turns, run_count=run_count)
        progress.set_processed_count(run_count)
        if not complete:
            ownership_complete = False
            errors.append("workflow turn ownership is incomplete")

    progress.end_phase(
        complete=active_scan_complete,
        timed_out=not active_scan_complete and _shutdown_scan_cancelled(cancel_event, deadline),
        error_category=(
            "TimeoutError"
            if not active_scan_complete and _shutdown_scan_cancelled(cancel_event, deadline)
            else "WorkflowOwnershipIncomplete"
            if not active_scan_complete
            else None
        ),
    )
    progress.begin_phase("reserved_agent_ownership", substage="request_query")
    agent_turns, agent_complete = _persisted_reserved_strict_agent_turns(
        snapshot.state_root,
        allowed_roots=snapshot.allowed_roots,
        shutdown_deadline=deadline,
        cancel_event=cancel_event,
        progress=progress,
        progress_callback=lambda turns: progress.publish(
            owned_turns | turns,
            run_count=len(ownership_runs),
        ),
    )
    agent_timed_out = not agent_complete and _shutdown_scan_cancelled(cancel_event, deadline)
    progress.end_phase(
        complete=agent_complete,
        timed_out=agent_timed_out,
        error_category=(
            "TimeoutError"
            if agent_timed_out
            else "WorkflowOwnershipIncomplete"
            if not agent_complete
            else None
        ),
    )
    owned_turns.update(agent_turns)
    progress.publish(owned_turns, run_count=len(ownership_runs))
    if not agent_complete:
        ownership_complete = False
        errors.append(
            "persisted workflow ownership scan timed out"
            if _shutdown_scan_cancelled(cancel_event, deadline)
            else "strict Agent turn ownership is incomplete"
        )
    if _shutdown_scan_cancelled(cancel_event, deadline):
        ownership_complete = False
        if "persisted workflow ownership scan timed out" not in errors:
            errors.append("persisted workflow ownership scan timed out")
    progress.begin_phase("complete", substage="complete")
    progress.end_phase(
        complete=ownership_complete,
        timed_out=not ownership_complete and _shutdown_scan_cancelled(cancel_event, deadline),
        error_category=(
            "TimeoutError"
            if not ownership_complete and _shutdown_scan_cancelled(cancel_event, deadline)
            else "WorkflowOwnershipIncomplete"
            if not ownership_complete
            else None
        ),
    )
    return WorkflowShutdownReport(
        frozenset(owned_turns),
        ownership_complete,
        tuple(dict.fromkeys(errors)),
    )


async def _run_shutdown_scan_daemon(
    snapshot: _ShutdownOwnershipSnapshot,
    *,
    timeout: float,
) -> tuple[WorkflowShutdownReport, bool, bool, int, _ShutdownScanProgressSnapshot]:
    loop = asyncio.get_running_loop()
    future: asyncio.Future[WorkflowShutdownReport] = loop.create_future()
    cancel_event = threading.Event()
    progress = _ShutdownScanProgress(budget_seconds=timeout)
    thread_deadline = time.monotonic() + timeout

    def deliver(report: WorkflowShutdownReport) -> None:
        if not future.done():
            future.set_result(report)

    def run() -> None:
        try:
            report = _collect_shutdown_ownership(
                snapshot,
                cancel_event,
                thread_deadline,
                progress,
            )
        except Exception as error:
            progress.end_phase(complete=False, error_category=type(error).__name__)
            owned_turns, _ = progress.snapshot()
            report = WorkflowShutdownReport(
                owned_turns,
                False,
                (f"persisted workflow ownership scan failed ({type(error).__name__})",),
            )
        try:
            loop.call_soon_threadsafe(deliver, report)
        except RuntimeError:
            # The event loop may close after the caller deadline; this daemon thread is read-only.
            return

    thread = threading.Thread(
        target=run,
        name="workflow-shutdown-ownership-scan",
        daemon=True,
    )
    try:
        thread.start()
    except Exception as error:
        return (
            WorkflowShutdownReport(
                frozenset(),
                False,
                (f"persisted workflow ownership scan could not start ({type(error).__name__})",),
            ),
            False,
            False,
            0,
            progress.diagnostic_snapshot(),
        )

    try:
        done, _pending = await asyncio.wait({future}, timeout=timeout)
    except BaseException:
        cancel_event.set()
        if not future.done():
            future.cancel()
        raise
    if future in done and time.monotonic() <= thread_deadline:
        return (
            future.result(),
            False,
            thread.is_alive(),
            progress.snapshot()[1],
            progress.diagnostic_snapshot(),
        )

    cancel_event.set()
    if not future.done():
        future.cancel()
    owned_turns, run_count = progress.snapshot()
    errors: list[str] = []
    if not snapshot.worker_shutdown_complete:
        errors.append("workflow workers did not stop")
    if not snapshot.lifecycle_sync_drained:
        errors.append("worker lifecycle sync did not drain")
    errors.append("persisted workflow ownership scan timed out")
    return (
        WorkflowShutdownReport(owned_turns, False, tuple(dict.fromkeys(errors))),
        True,
        thread.is_alive(),
        run_count,
        progress.diagnostic_snapshot(),
    )


def default_workflow_state_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise WorkflowManagerError("LOCALAPPDATA is required for workflow state storage")
    return Path(local_app_data) / "CodexBridge" / "workflows"


def _persisted_reserved_strict_agent_turns(
    state_root: Path,
    *,
    allowed_roots: tuple[str, ...],
    shutdown_deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    progress: _ShutdownScanProgress | None = None,
    progress_callback: Callable[[set[tuple[str, str]]], None] | None = None,
) -> tuple[set[tuple[str, str]], bool]:
    """Read Agent ownership from every reserved strict run using stable pages."""
    root = Path(state_root)
    if root.is_symlink():
        return set(), False
    if not root.exists():
        return set(), True
    try:
        canonical_root = root.resolve(strict=True)
    except OSError:
        return set(), False
    database = canonical_root / "requests.sqlite"
    if database.is_symlink():
        return set(), False
    if not database.exists():
        return set(), True
    if not database.is_file():
        return set(), False

    connection: sqlite3.Connection | None = None
    turns: set[tuple[str, str]] = set()

    def scan_cancelled() -> bool:
        return shutdown_deadline is not None and (
            time.monotonic() >= shutdown_deadline
            or (cancel_event is not None and cancel_event.is_set())
        )

    def publish_progress() -> None:
        if progress_callback is not None:
            progress_callback(turns)

    if scan_cancelled():
        publish_progress()
        return turns, False
    try:
        if progress is not None:
            progress.set_substage("request_query")
        timeout = (
            2.0
            if shutdown_deadline is None
            else max(0.001, min(2.0, shutdown_deadline - time.monotonic()))
        )
        connection = sqlite3.connect(
            database.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=timeout
        )
        if shutdown_deadline is not None:
            connection.execute(f"PRAGMA busy_timeout={max(1, int(timeout * 1000))}")
            connection.set_progress_handler(
                lambda: int(scan_cancelled()),
                1_000,
            )
        connection.execute("PRAGMA query_only = ON")
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "workflow_requests" not in tables:
            return set(), False
        total_request_rows = int(
            connection.execute("SELECT COUNT(*) FROM workflow_requests").fetchone()[0]
        )
        if progress is not None:
            progress.set_target_count(total_request_rows)
        has_binding_table = "workflow_request_contract_bindings" in tables
        complete = True
        after_run_id = ""
        processed_count = 0
        while True:
            if scan_cancelled():
                publish_progress()
                return turns, False
            if has_binding_table:
                rows = connection.execute(
                    "SELECT r.workflow_id,r.run_id,r.request_digest,b.workflow_id,b.request_digest "
                    "FROM workflow_requests AS r LEFT JOIN workflow_request_contract_bindings AS b "
                    "ON b.run_id=r.run_id WHERE r.run_id>? ORDER BY r.run_id LIMIT 100",
                    (after_run_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT workflow_id,run_id,request_digest,NULL,NULL "
                    "FROM workflow_requests WHERE run_id>? ORDER BY run_id LIMIT 100",
                    (after_run_id,),
                ).fetchall()
            if not rows:
                break
            after_run_id = str(rows[-1][1])
            for row_index, (
                workflow_id,
                run_id,
                request_digest,
                binding_workflow_id,
                binding_digest,
            ) in enumerate(rows, start=1):
                if progress is not None:
                    progress.set_processed_count(processed_count + row_index - 1)
                if scan_cancelled():
                    publish_progress()
                    return turns, False
                try:
                    if (
                        type(workflow_id) is not str
                        or type(run_id) is not str
                        or type(request_digest) is not str
                        or _RUN_ID_RE.fullmatch(run_id) is None
                        or re.fullmatch(r"[0-9a-f]{64}", request_digest, re.ASCII) is None
                        or str(uuid.UUID(workflow_id)) != workflow_id
                    ):
                        raise ValueError
                    run_dir = canonical_root / run_id
                    manifest_path = run_dir / "manifest.json"
                    if binding_workflow_id is None and binding_digest is None:
                        if not run_dir.exists() and not run_dir.is_symlink():
                            continue
                        if run_dir.is_symlink() or not run_dir.is_dir():
                            raise ValueError
                        if not manifest_path.exists() and not manifest_path.is_symlink():
                            # Pre-v2 runs have no manifest or v2 reservation binding.
                            continue
                        if manifest_path.is_symlink() or not manifest_path.is_file():
                            raise ValueError
                        try:
                            manifest_bytes = manifest_path.read_bytes()
                            if len(manifest_bytes) > 32 * 1024:
                                raise ValueError
                            legacy_manifest = json.loads(
                                manifest_bytes,
                                object_pairs_hook=_unique_json_object,
                            )
                        except Exception:
                            complete = False
                            continue
                        if (
                            type(legacy_manifest) is dict
                            and legacy_manifest.get("run_format_version") == 2
                        ):
                            complete = False
                        continue
                    if (
                        type(binding_workflow_id) is not str
                        or type(binding_digest) is not str
                        or workflow_id != binding_workflow_id
                        or request_digest != binding_digest
                        or run_dir.is_symlink()
                        or not run_dir.is_dir()
                        or manifest_path.is_symlink()
                        or not manifest_path.is_file()
                    ):
                        raise ValueError
                    if progress is not None:
                        progress.set_substage("manifest_validate")
                    manifest_bytes = manifest_path.read_bytes()
                    try:
                        manifest_claim = json.loads(
                            manifest_bytes,
                            object_pairs_hook=_unique_json_object,
                        )
                    except Exception:
                        complete = False
                        continue
                    if (
                        type(manifest_claim) is dict
                        and manifest_claim.get("run_format_version") == 3
                    ):
                        from .d6_agent_runtime import inspect_d6_owned_agent_handles_v1
                        from .d6_child_ledger_v2 import ChildInvocationLedgerV2
                        from .d6_reservation import D6RootReservationCoordinator

                        try:
                            if progress is not None:
                                progress.set_substage("manifest_validate")
                            run_format = classify_readonly(
                                canonical_root,
                                run_id,
                                manifest_bytes,
                                expected_workflow_id=workflow_id,
                                expected_request_digest=request_digest,
                            )
                            if run_format is not RunFormatVersion.STRICT_V3:
                                raise ValueError
                            if progress is not None:
                                progress.set_substage("d6_root_verify")
                            reserved = D6RootReservationCoordinator(
                                canonical_root,
                                allowed_roots,
                            ).verify_reserved_d6(
                                run_id,
                                historical_readonly=True,
                            )
                            if not reserved.context.graph_plan.requires_agent:
                                continue
                            if progress is not None:
                                progress.set_substage("d6_agent_inventory")
                            authority_path = run_dir / "agent-authority.json"
                            if authority_path.is_symlink() or not authority_path.is_file():
                                raise ValueError
                            authority_json = authority_path.read_text(encoding="utf-8")
                            inventory = inspect_d6_owned_agent_handles_v1(
                                reserved.snapshot,
                                ChildInvocationLedgerV2(run_dir, reserved.context),
                                authority_json,
                                historical_readonly=True,
                            )
                            if not inventory.complete:
                                complete = False
                            for d6_owned in inventory.handles:
                                d6_handle = d6_owned.handle
                                if (
                                    set(d6_handle) != {"thread_id", "turn_id"}
                                    or type(d6_handle.get("thread_id")) is not str
                                    or type(d6_handle.get("turn_id")) is not str
                                ):
                                    complete = False
                                    continue
                                turns.add((d6_handle["thread_id"], d6_handle["turn_id"]))
                        except Exception:
                            complete = False
                        continue
                    if progress is not None:
                        progress.set_substage("strict_run_verify")
                    verification = verify_strict_reserved_readonly(
                        canonical_root,
                        run_id,
                        manifest_bytes,
                        expected_workflow_id=workflow_id,
                        expected_request_digest=request_digest,
                        allowed_roots=allowed_roots,
                    )
                    if verification is None or verification._definition is None:
                        raise ValueError
                    definition_revision = verification._definition
                    definition = definition_revision.definition
                    classification = classify_task_tree(definition, strict_contract=True)
                    if classification.kind is not StrictTaskTreeKind.STRICT_AGENT:
                        continue
                    validate_pinned_agent_definition(definition)
                    inspection, target_context = inspect_agent_ledger_binding(
                        run_dir, verification.manifest
                    )
                    ledger = AgentInvocationLedger(
                        run_dir,
                        inspection.binding_identity,
                        target_context,
                    )
                    pinned = {
                        call.node_pointer: call.task_spec for call in classification.agent_calls
                    }
                    after: tuple[int, str] | None = None
                    if progress is not None:
                        progress.set_substage("strict_agent_ledger")
                    while True:
                        if scan_cancelled():
                            complete = False
                            break
                        invocations = ledger.list_invocations(
                            limit=100,
                            after=after,
                            read_timeout_seconds=_shutdown_scan_sql_timeout(shutdown_deadline)
                            if shutdown_deadline is not None
                            else None,
                            cancellation_check=scan_cancelled
                            if shutdown_deadline is not None
                            else None,
                        )
                        for record in invocations:
                            task = pinned.get(record.node_pointer)
                            wire = task.get("with") if type(task) is dict else None
                            operation = (
                                wire.get("operation", "invoke") if type(wire) is dict else None
                            )
                            if (
                                operation != record.operation
                                or record.invocation_id
                                != ledger.invocation_id_for(
                                    record.node_pointer, record.iteration_vector
                                )
                            ):
                                raise ValueError
                            if record.dispatch_state == "MAYBE_SENT":
                                complete = False
                            if record.result_json is not None:
                                from .agent_contracts import AgentResult

                                result = AgentResult.from_json(record.result_json)
                                if result.invocation_id != record.invocation_id:
                                    raise ValueError
                        if len(invocations) < 100:
                            break
                        last = invocations[-1]
                        after = (last.created_ms, last.invocation_id)
                    after_invocation_id: str | None = None
                    while True:
                        if scan_cancelled():
                            complete = False
                            break
                        handles = ledger.list_owned_handles(
                            limit=100,
                            after_invocation_id=after_invocation_id,
                            read_timeout_seconds=_shutdown_scan_sql_timeout(shutdown_deadline)
                            if shutdown_deadline is not None
                            else None,
                            cancellation_check=scan_cancelled
                            if shutdown_deadline is not None
                            else None,
                        )
                        for owned in handles:
                            handle = owned.handle
                            if (
                                owned.provider != "codex"
                                or set(handle) != {"thread_id", "turn_id"}
                                or type(handle.get("thread_id")) is not str
                                or type(handle.get("turn_id")) is not str
                            ):
                                raise ValueError
                            if not owned.remote_terminal:
                                turns.add((handle["thread_id"], handle["turn_id"]))
                        if len(handles) < 100:
                            break
                        after_invocation_id = handles[-1].invocation_id
                except Exception:
                    complete = False
                publish_progress()
            processed_count += len(rows)
            if progress is not None:
                progress.set_processed_count(processed_count)
            if len(rows) < 100:
                break
        return turns, complete
    except (OSError, sqlite3.Error, ValueError):
        publish_progress()
        return turns, False
    finally:
        if connection is not None:
            connection.close()


def _persisted_live_run_directories(
    state_root: Path,
    *,
    allowed_roots: tuple[str, ...] = (),
    shutdown_deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    progress: _ShutdownScanProgress | None = None,
    verified_d6_run_ids: set[str] | None = None,
) -> tuple[tuple[Path, ...], bool]:
    def scan_cancelled() -> bool:
        return shutdown_deadline is not None and (
            time.monotonic() >= shutdown_deadline
            or (cancel_event is not None and cancel_event.is_set())
        )

    root = Path(state_root)
    if scan_cancelled():
        return (), False
    if root.is_symlink():
        return (), False
    if not root.exists():
        return (), True
    try:
        canonical_root = root.resolve(strict=True)
    except OSError:
        return (), False
    if not canonical_root.is_dir():
        return (), False
    request_database = canonical_root / "requests.sqlite"
    if request_database.is_symlink():
        return (), False
    if not request_database.exists():
        return (), True
    if not request_database.is_file():
        return (), False
    connection: sqlite3.Connection | None = None
    try:
        if progress is not None:
            progress.set_substage("request_query")
        uri = request_database.resolve(strict=True).as_uri() + "?mode=ro"
        timeout = (
            2.0
            if shutdown_deadline is None
            else max(0.001, min(2.0, shutdown_deadline - time.monotonic()))
        )
        connection = sqlite3.connect(uri, uri=True, timeout=timeout)
        if shutdown_deadline is not None:
            connection.execute(f"PRAGMA busy_timeout={max(1, int(timeout * 1000))}")
            connection.set_progress_handler(lambda: int(scan_cancelled()), 1_000)
        connection.execute("PRAGMA query_only = ON")
        if scan_cancelled():
            return (), False
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "workflow_requests" not in tables:
            return (), False
        rows = connection.execute(
            "SELECT workflow_id, run_id, request_digest, state FROM workflow_requests "
            "WHERE state IN ('starting','running','needs_reconciliation') "
            "ORDER BY created_at DESC LIMIT 101"
        ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return (), False
    finally:
        if connection is not None:
            connection.close()
    if len(rows) > 100:
        if progress is not None:
            progress.set_target_count(len(rows))
        return (), False

    persisted: list[Path] = []
    complete = True
    if progress is not None:
        progress.set_target_count(len(rows))
        progress.set_substage("manifest_validate")
    for index, (raw_workflow_id, raw_run_id, raw_digest, raw_state) in enumerate(rows, start=1):
        if progress is not None:
            progress.set_processed_count(index - 1)
        if scan_cancelled():
            return tuple(persisted), False
        workflow_id = str(raw_workflow_id)
        run_id = str(raw_run_id)
        request_digest = str(raw_digest)
        state = str(raw_state)
        if state not in {"starting", "running", "needs_reconciliation"}:
            complete = False
            continue
        try:
            parsed_workflow_id = str(uuid.UUID(workflow_id))
        except ValueError:
            complete = False
            continue
        if (
            parsed_workflow_id != workflow_id
            or _RUN_ID_RE.fullmatch(run_id) is None
            or re.fullmatch(r"[0-9a-f]{64}", request_digest, re.ASCII) is None
        ):
            complete = False
            continue
        run_dir = canonical_root / run_id
        if run_dir.is_symlink():
            complete = False
            continue
        try:
            resolved = run_dir.resolve(strict=True)
        except OSError:
            complete = False
            continue
        if not resolved.is_dir() or resolved.parent != canonical_root:
            complete = False
            continue
        manifest_path = resolved / "manifest.json"
        try:
            if manifest_path.is_symlink() or not manifest_path.is_file():
                complete = False
                continue
            manifest_bytes = manifest_path.read_bytes()
            manifest_claim = json.loads(
                manifest_bytes,
                object_pairs_hook=_unique_json_object,
            )
            if (
                type(manifest_claim) is dict
                and type(manifest_claim.get("run_format_version")) is int
                and manifest_claim.get("run_format_version") == 3
            ):
                if progress is not None:
                    progress.set_substage("d6_root_verify")
                if scan_cancelled():
                    return tuple(persisted), False
                run_format = classify_readonly(
                    canonical_root,
                    run_id,
                    manifest_bytes,
                    expected_workflow_id=workflow_id,
                    expected_request_digest=request_digest,
                )
                if run_format is not RunFormatVersion.STRICT_V3:
                    complete = False
                    continue
                from .d6_reservation import D6RootReservationCoordinator

                if scan_cancelled():
                    return tuple(persisted), False
                D6RootReservationCoordinator(
                    canonical_root,
                    allowed_roots,
                ).verify_reserved_d6(
                    run_id,
                    historical_readonly=True,
                )
                if verified_d6_run_ids is not None:
                    verified_d6_run_ids.add(run_id)
                persisted.append(resolved)
                continue
            if progress is not None:
                progress.set_substage("strict_run_verify")
            verification = verify_strict_reserved_readonly(
                canonical_root,
                run_id,
                manifest_bytes,
                expected_workflow_id=workflow_id,
                expected_request_digest=request_digest,
                allowed_roots=allowed_roots,
            )
            if verification is not None:
                pinned = verification._definition
                if pinned is None or type(pinned.definition) is not dict:
                    complete = False
                    continue
                has_codex_jobs = _definition_contains_codex_job(pinned.definition)
                jobs_path = resolved / "codex_jobs.sqlite"
                if not has_codex_jobs:
                    if jobs_path.exists() or jobs_path.is_symlink():
                        complete = False
                    continue
                if type(
                    pinned.max_live_codex_jobs
                ) is not int or pinned.max_live_codex_jobs not in {
                    1,
                    2,
                    3,
                }:
                    complete = False
                    continue
                persisted.append(resolved)
                continue
            manifest = json.loads(
                manifest_bytes,
                object_pairs_hook=_unique_json_object,
            )
            if not isinstance(manifest, dict):
                complete = False
                continue
            control = manifest.get("control")
            declared_limit = (
                control.get("max_live_codex_jobs", 1) if isinstance(control, dict) else 1
            )
            live = _codex_job_live(
                manifest,
                max_live_codex_jobs=declared_limit,
            )
        except Exception:
            complete = False
            continue
        if (
            not live
            or manifest.get("workflow_id") != workflow_id
            or manifest.get("run_id") != run_id
            or manifest.get("request_digest") != request_digest
            or manifest.get("mode") != "codex-job-live"
        ):
            complete = False
            continue
        if declared_limit in {2, 3} and manifest.get("workflow_source") != "ui-api":
            complete = False
            continue
        persisted.append(resolved)
    if progress is not None:
        progress.set_processed_count(len(rows))
    return tuple(persisted), complete


def build_worker_environment(
    parent_environment: Mapping[str, str],
    *,
    control_token: str | None,
) -> dict[str, str]:
    environment = {
        key: parent_environment[key] for key in _CHILD_ENVIRONMENT_KEYS if key in parent_environment
    }
    environment["PYTHONUTF8"] = "1"
    if control_token and control_token.strip():
        environment[CONTROL_TOKEN_ENV] = control_token
    return environment


def missing_workflow_dependencies() -> tuple[str, ...]:
    from importlib.util import find_spec

    return tuple(name for name in _WORKFLOW_DEPENDENCIES if find_spec(name) is None)


def _codex_job_live(
    manifest: Mapping[str, object],
    *,
    max_live_codex_jobs: object = 1,
) -> bool:
    control = manifest.get("control", {})
    if not isinstance(control, dict):
        raise WorkflowManagerError("workflow manifest control must be an object")
    if type(max_live_codex_jobs) is not int or max_live_codex_jobs not in {1, 2, 3}:
        raise WorkflowManagerError("worker max_live_codex_jobs must be the integer 1, 2, or 3")
    declared_limit = control.get("max_live_codex_jobs", 1)
    if type(declared_limit) is not int or declared_limit not in {1, 2, 3}:
        raise WorkflowManagerError("workflow manifest max_live_codex_jobs is invalid")
    if declared_limit != max_live_codex_jobs:
        raise WorkflowManagerError("worker max_live_codex_jobs does not match the manifest")
    if declared_limit == 1 and "max_live_codex_jobs" in control:
        raise WorkflowManagerError("single-job manifests must omit max_live_codex_jobs")
    if declared_limit in {2, 3}:
        expected_control = {
            "codex_job_live",
            "codex_bridge_port",
            "codex_job_max_polls",
            "codex_job_poll_interval_seconds",
            "max_live_codex_jobs",
        }
        bridge_port = control.get("codex_bridge_port")
        if (
            set(control) != expected_control
            or control.get("codex_job_live") is not True
            or type(bridge_port) is not int
            or not 1 <= bridge_port <= 65535
            or manifest.get("codex_bridge_port") != bridge_port
            or control.get("codex_job_max_polls") != 600
            or control.get("codex_job_poll_interval_seconds") != 0.2
            or manifest.get("max_tasks") != 10_000
        ):
            message = (
                "two-job workflow manifest control is invalid"
                if declared_limit == 2
                else "three-job workflow manifest control is invalid"
            )
            raise WorkflowManagerError(message)
    live = control.get("codex_job_live", False)
    if not isinstance(live, bool):
        raise WorkflowManagerError("workflow manifest codex_job_live must be a boolean")
    return live


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("workflow manifest contains a duplicate key")
        result[key] = value
    return result


def _definition_contains_codex_job(value: object) -> bool:
    return definition_has_call_target(value, "codex-job")


def _write_private_json(path: Path, value: Mapping[str, object]) -> None:
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    if os.name != "nt":
        os.chmod(path, 0o600)


def _write_shutdown_signal(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise OSError("worker shutdown signal already exists")
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("shutdown\n")
        stream.flush()
        os.fsync(stream.fileno())
    if os.name != "nt":
        os.chmod(path, 0o600)


async def _wait_tasks(
    tasks: list[asyncio.Task[int]] | set[asyncio.Task[int]], timeout: float
) -> set[asyncio.Task[int]]:
    if not tasks:
        return set()
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    return set(pending)
