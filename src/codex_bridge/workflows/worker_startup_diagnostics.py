"""Bounded, value-free diagnostics for failures before a workflow starts."""

from __future__ import annotations

import json
import os
import re
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from .startup_diagnostics import _RUN_ID, _write_diagnostic_exclusive
from .strict_manifest import _is_symlink_or_junction

_MAX_DIAGNOSTIC_BYTES = 4096
_MAX_FRAMES = 8
_MAX_TRACEBACK_DEPTH = 64
_SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z", re.ASCII)
_LAUNCH_ID = re.compile(r"[0-9a-f]{32}\Z", re.ASCII)
_SHUTDOWN_FILE = re.compile(r"worker-shutdown-([0-9a-f]{32})\.request\Z", re.ASCII)
_PACKAGE_ROOT = Path(__file__).absolute().parents[1]

_ALLOWED_REASON_CODES = frozenset(
    {
        "missing_workflows_extra",
        "missing_control_token",
        "strict_execution_uncertain",
        "strict_execution_invalid",
        "strict_execution_mode_invalid",
        "strict_execution_target_unavailable",
        "strict_operation_invalid",
        "resource_limit_exceeded",
        "output_contract_violation",
        "strict_variable_run_invalid",
        "strict_variable_needs_reconciliation",
        "strict_variable_invalid",
        "strict_variable_storage_unavailable",
        "strict_variable_resource_limit",
    }
)


class WorkerStartupStage(StrEnum):
    ENTRY_CONFIG_READ = "worker_entry_config_read"
    ENTRY_MANIFEST_READ = "worker_entry_manifest_read"
    ENTRY_STRICT_MANIFEST_REVALIDATION = "worker_entry_strict_manifest_revalidation"
    ENTRY_DEFINITION_CLASSIFICATION = "worker_entry_definition_classification"
    ENTRY_WORKSPACE_FLAG_VALIDATION = "worker_entry_workspace_flag_validation"
    ENTRY_ENVIRONMENT_FLAG_VALIDATION = "worker_entry_environment_flag_validation"
    ENTRY_AGENT_RUNTIME_BINDING = "worker_entry_agent_runtime_binding"
    ENTRY_AGENT_DEFINITION_VALIDATION = "worker_entry_agent_definition_validation"
    ENTRY_AGENT_LEDGER_OPEN = "worker_entry_agent_ledger_open"
    ENTRY_WORKER_ARGUMENTS_VALIDATION = "worker_entry_worker_arguments_validation"
    ENTRY_DEPENDENCIES = "worker_entry_dependencies"
    ENTRY_TOKEN_VALIDATION = "worker_entry_token_validation"
    ENTRY_WORKER_IMPORT = "worker_entry_worker_import"
    MAIN_ARGUMENTS_VALIDATION = "worker_main_arguments_validation"
    MAIN_RUN_DIRECTORY_VERIFICATION = "worker_main_run_directory_verification"
    MAIN_STARTUP_SHUTDOWN_PATH_VALIDATION = "worker_main_startup_shutdown_path_validation"
    MAIN_STRICT_MANIFEST_REVALIDATION = "worker_main_strict_manifest_revalidation"
    MAIN_DEFINITION_CLASSIFICATION = "worker_main_definition_classification"
    MAIN_WORKSPACE_VALIDATION = "worker_main_workspace_validation"
    MAIN_ENVIRONMENT_VALIDATION = "worker_main_environment_validation"
    MAIN_AGENT_RUNTIME_BINDING = "worker_main_agent_runtime_binding"
    MAIN_AGENT_DEFINITION_VALIDATION = "worker_main_agent_definition_validation"
    MAIN_AGENT_LEDGER_OPEN = "worker_main_agent_ledger_open"
    MAIN_PROCESS_IDENTITY = "worker_main_process_identity"
    MAIN_IDENTITY_WRITE = "worker_main_identity_write"
    MAIN_BOOTSTRAP = "worker_main_bootstrap"
    MAIN_DBOS_CONFIGURE = "worker_main_dbos_configure"
    MAIN_DBOS_LAUNCH = "worker_main_dbos_launch"
    MAIN_WORKER_SETUP = "worker_main_worker_setup"
    MAIN_WORKFLOW_START = "worker_main_workflow_start"
    MAIN_WORKFLOW_METADATA_PERSIST = "worker_main_workflow_metadata_persist"
    MAIN_WORKFLOW_STARTED = "worker_main_workflow_started"
    MAIN_DBOS_DESTROY = "worker_main_dbos_destroy"


class WorkerStartupDiagnostic:
    """Write one exclusive run-local diagnostic for a startup failure."""

    def __init__(self, run_dir: Path, *, mode: str) -> None:
        self._run_dir = run_dir
        self._run_id = run_dir.name if _RUN_ID.fullmatch(run_dir.name) else None
        self._mode = mode if mode in {"start", "recover"} else None
        self._launch_id: str | None = None
        self._stage = WorkerStartupStage.ENTRY_CONFIG_READ
        self._failed = False
        self._completed = False

    @property
    def stage(self) -> WorkerStartupStage:
        return self._stage

    def begin(self, stage: WorkerStartupStage) -> None:
        if not self._completed and not self._failed:
            self._stage = stage

    def set_launch_id_from_config(self, shutdown_file: object) -> None:
        if not isinstance(shutdown_file, str):
            return
        match = _SHUTDOWN_FILE.fullmatch(shutdown_file)
        if match is not None and _LAUNCH_ID.fullmatch(match.group(1)):
            self._launch_id = match.group(1)

    def complete(self) -> None:
        self._completed = True

    def fail(self, error: BaseException, *, reason_code: str | None = None) -> None:
        if self._failed or self._completed:
            return
        self._failed = True
        try:
            failure: dict[str, object] = {
                "stage": self._stage.value,
                "exception_class": _safe_exception_class(error),
                "at_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
            }
            safe_reason = _safe_reason_code(error, reason_code)
            if safe_reason is not None:
                failure["reason_code"] = safe_reason
            if isinstance(error, OSError):
                for name in ("errno", "winerror"):
                    value = getattr(error, name, None)
                    if type(value) is int and abs(value) <= 65535:
                        failure[name] = value
            frames = _safe_frames(error)
            if frames:
                failure["frames"] = frames
            self._persist(failure)
        except BaseException:
            # Never let diagnostic extraction replace the startup exception.
            return

    def _persist(self, failure: dict[str, object]) -> None:
        if self._run_id is None or self._mode is None:
            return
        try:
            if _is_symlink_or_junction(self._run_dir):
                return
            resolved = self._run_dir.resolve(strict=True)
            if resolved != self._run_dir.absolute() or not resolved.is_dir():
                return
            filename = (
                f"worker-startup-diagnostic-{self._launch_id}.json"
                if self._launch_id is not None
                else "worker-startup-diagnostic.json"
            )
            document = {
                "version": 1,
                "run_id": self._run_id,
                "mode": self._mode,
                "launch_id": self._launch_id,
                "failure": failure,
            }
            payload = json.dumps(
                document,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            if len(payload) <= _MAX_DIAGNOSTIC_BYTES:
                _write_diagnostic_exclusive(self._run_dir, payload, filename=filename)
        except BaseException:
            # Diagnostic persistence is observational and cannot replace startup behavior.
            return


_ACTIVE_DIAGNOSTIC: ContextVar[WorkerStartupDiagnostic | None] = ContextVar(
    "worker_startup_diagnostic", default=None
)


@contextmanager
def worker_startup_diagnostic_scope(
    diagnostic: WorkerStartupDiagnostic,
) -> Iterator[None]:
    token = _ACTIVE_DIAGNOSTIC.set(diagnostic)
    try:
        yield
    finally:
        _ACTIVE_DIAGNOSTIC.reset(token)


def current_worker_startup_diagnostic() -> WorkerStartupDiagnostic | None:
    return _ACTIVE_DIAGNOSTIC.get()


def worker_startup_stage(stage: WorkerStartupStage) -> None:
    diagnostic = current_worker_startup_diagnostic()
    if diagnostic is not None:
        diagnostic.begin(stage)


def record_worker_startup_failure(
    error: BaseException,
    *,
    reason_code: str | None = None,
) -> None:
    diagnostic = current_worker_startup_diagnostic()
    if diagnostic is not None:
        diagnostic.fail(error, reason_code=reason_code)


def complete_worker_startup() -> None:
    diagnostic = current_worker_startup_diagnostic()
    if diagnostic is not None:
        diagnostic.complete()


def _safe_exception_class(error: BaseException) -> str:
    name = type(error).__name__
    return name if _SAFE_NAME.fullmatch(name) else "UnknownException"


def _safe_reason_code(error: BaseException, reason_code: str | None) -> str | None:
    candidate = reason_code
    if candidate is None and type(error).__name__ == "StrictVariableRuntimeError":
        candidate = getattr(error, "reason_code", None)
    elif candidate is None and type(error).__name__ == "AgentRuntimeBindingError":
        args = getattr(error, "args", ())
        if isinstance(args, tuple) and args and type(args[0]) is str:
            candidate = args[0]
    return candidate if type(candidate) is str and candidate in _ALLOWED_REASON_CODES else None


def _safe_frames(error: BaseException) -> list[dict[str, object]]:
    frames: list[dict[str, object]] = []
    try:
        for index, (frame, line_number) in enumerate(traceback.walk_tb(error.__traceback__)):
            if index >= _MAX_TRACEBACK_DEPTH:
                break
            try:
                filename = os.path.abspath(os.path.normpath(frame.f_code.co_filename))
                relative = os.path.relpath(filename, _PACKAGE_ROOT)
            except (OSError, TypeError, ValueError):
                continue
            if relative == os.pardir or relative.startswith(os.pardir + os.sep):
                continue
            function = frame.f_code.co_name
            if not _SAFE_NAME.fullmatch(function):
                function = "unknown"
            if type(line_number) is not int or line_number < 1:
                continue
            frames.append(
                {"file": relative.replace(os.sep, "/"), "function": function, "line": line_number}
            )
        return frames[-_MAX_FRAMES:]
    except BaseException:
        return []
