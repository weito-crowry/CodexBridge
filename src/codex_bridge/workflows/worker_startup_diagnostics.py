"""Bounded, value-free diagnostics for failures before a workflow starts."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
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
_MAX_EXCEPTION_CHAIN_DEPTH = 8
_MAX_EXCEPTION_CHAIN_WALK = 64
_MAX_STAGE_HISTORY = 64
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
        "NEEDS_RECONCILIATION",
    }
)
_ALLOWED_SQLITE_ERROR_NAMES = frozenset(
    {
        "SQLITE_ABORT",
        "SQLITE_AUTH",
        "SQLITE_BUSY",
        "SQLITE_CANTOPEN",
        "SQLITE_CONSTRAINT",
        "SQLITE_CORRUPT",
        "SQLITE_ERROR",
        "SQLITE_FULL",
        "SQLITE_IOERR",
        "SQLITE_LOCKED",
        "SQLITE_MISMATCH",
        "SQLITE_MISUSE",
        "SQLITE_NOMEM",
        "SQLITE_NOTADB",
        "SQLITE_PERM",
        "SQLITE_PROTOCOL",
        "SQLITE_READONLY",
        "SQLITE_SCHEMA",
        "SQLITE_TOOBIG",
        "SQLITE_WARNING",
        "SQLITE_BUSY_RECOVERY",
        "SQLITE_BUSY_SNAPSHOT",
        "SQLITE_LOCKED_SHAREDCACHE",
        "SQLITE_IOERR_READ",
        "SQLITE_IOERR_SHORT_READ",
        "SQLITE_IOERR_WRITE",
        "SQLITE_IOERR_FSYNC",
        "SQLITE_IOERR_SHMOPEN",
        "SQLITE_IOERR_SHMSIZE",
        "SQLITE_IOERR_SHMLOCK",
        "SQLITE_IOERR_SHMMAP",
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


class WorkerStartupSubstage(StrEnum):
    """Fixed names for bounded strict-startup measurements."""

    VARIABLE_MANIFEST_READ = "strict_variable_manifest_read"
    VARIABLE_MANIFEST_PARSE = "strict_variable_manifest_parse"
    VARIABLE_RESERVED_VERIFY = "strict_variable_reserved_verify"
    VARIABLE_METADATA_CHECK = "strict_variable_metadata_check"
    VARIABLE_MUTATION_STORE = "strict_variable_mutation_store_construct"
    VARIABLE_ADAPTER = "strict_variable_adapter_construct"
    READER_CLASSIFY = "strict_reader_classify_readonly"
    READER_REQUEST_IDENTITY = "strict_reader_request_identity_check"
    READER_RESERVED_VERIFY = "strict_reader_reserved_verify"
    READER_AGENT_LEDGER = "strict_reader_agent_ledger_inspect"
    SNAPSHOT_RESERVATION_READ = "strict_snapshot_reservation_read"
    SNAPSHOT_FILES = "strict_snapshot_files_verify"
    SNAPSHOT_NORMALIZED_INPUT = "strict_snapshot_normalized_input_verify"
    SNAPSHOT_RESERVATION_METADATA = "strict_snapshot_reservation_metadata_check"
    SNAPSHOT_BINDING_METADATA = "strict_snapshot_binding_metadata_check"
    SNAPSHOT_VARIABLE_LEDGER = "strict_snapshot_variable_ledger_inspect"
    SNAPSHOT_INITIAL_STORE = "strict_snapshot_initial_store_inspect"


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
        self._stage_started_ns = time.perf_counter_ns()
        self._stages: list[dict[str, object]] = []
        self._stage_history_truncated = False

    @property
    def stage(self) -> WorkerStartupStage:
        return self._stage

    def begin(self, stage: WorkerStartupStage) -> None:
        if not self._completed and not self._failed:
            if stage is not self._stage:
                self._append_stage(
                    stage=self._stage,
                    substage=None,
                    elapsed_ns=time.perf_counter_ns() - self._stage_started_ns,
                    outcome="completed",
                )
            self._stage = stage
            self._stage_started_ns = time.perf_counter_ns()

    def record_substage(
        self,
        substage: WorkerStartupSubstage,
        *,
        elapsed_ns: int,
        outcome: str,
    ) -> None:
        if self._completed or self._failed:
            return
        self._append_stage(
            stage=self._stage,
            substage=substage,
            elapsed_ns=elapsed_ns,
            outcome=outcome,
        )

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
            self._append_stage(
                stage=self._stage,
                substage=None,
                elapsed_ns=time.perf_counter_ns() - self._stage_started_ns,
                outcome="failed",
            )
            failure: dict[str, object] = {
                "stage": self._stage.value,
                "exception_class": _safe_exception_class(error),
                "at_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
            }
            safe_reason = _safe_reason_code(error, reason_code)
            if safe_reason is not None:
                failure["reason_code"] = safe_reason
            _add_safe_exception_codes(error, failure)
            chain, chain_errors, chain_cycle, chain_truncated = _safe_exception_chain(error)
            failure["exception_chain"] = chain
            failure["exception_chain_cycle_detected"] = chain_cycle
            failure["exception_chain_truncated"] = chain_truncated
            remaining_frames = self._add_chain_frames(
                chain,
                chain_errors,
                remaining=_MAX_FRAMES,
            )
            outer_frames = _safe_frames(error)
            emitted_outer_frames = outer_frames[-remaining_frames:] if remaining_frames else []
            if emitted_outer_frames:
                failure["frames"] = emitted_outer_frames
            self._persist(failure)
        except BaseException:
            # Never let diagnostic extraction replace the startup exception.
            return

    def _append_stage(
        self,
        *,
        stage: WorkerStartupStage,
        substage: WorkerStartupSubstage | None,
        elapsed_ns: int,
        outcome: str,
    ) -> None:
        entry: dict[str, object] = {
            "stage": stage.value,
            "elapsed_ms": min(max(int(elapsed_ns // 1_000_000), 0), 3_600_000),
            "outcome": outcome,
        }
        if substage is not None:
            entry["substage"] = substage.value
        self._stages.append(entry)
        if len(self._stages) > _MAX_STAGE_HISTORY:
            del self._stages[0]
            self._stage_history_truncated = True

    def _add_chain_frames(
        self,
        chain: list[dict[str, object]],
        errors: list[BaseException],
        *,
        remaining: int,
    ) -> int:
        for entry, error in reversed(list(zip(chain, errors, strict=True))):
            if remaining <= 0:
                break
            frames = _safe_frames(error)[-remaining:]
            if frames:
                entry["frames"] = frames
                remaining -= len(frames)
        return remaining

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
                "stages": _compact_stage_history(self._stages),
                "stage_history_truncated": self._stage_history_truncated,
            }
            payload = _bounded_payload(document)
            if payload is not None:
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


@contextmanager
def worker_startup_measure(substage: WorkerStartupSubstage) -> Iterator[None]:
    """Record a fixed-name elapsed time only inside a startup diagnostic scope."""
    diagnostic = current_worker_startup_diagnostic()
    if diagnostic is None:
        yield
        return
    started_ns = time.perf_counter_ns()
    try:
        yield
    except BaseException:
        try:
            diagnostic.record_substage(
                substage,
                elapsed_ns=time.perf_counter_ns() - started_ns,
                outcome="failed",
            )
        except BaseException:
            pass
        raise
    else:
        try:
            diagnostic.record_substage(
                substage,
                elapsed_ns=time.perf_counter_ns() - started_ns,
                outcome="completed",
            )
        except BaseException:
            pass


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
    elif candidate is None and type(error).__name__ in {
        "StrictReaderGateError",
        "StrictWorkflowSnapshotError",
    }:
        candidate = "NEEDS_RECONCILIATION"
    elif candidate is None and type(error).__name__ == "AgentRuntimeBindingError":
        args = getattr(error, "args", ())
        if isinstance(args, tuple) and args and type(args[0]) is str:
            candidate = args[0]
    return candidate if type(candidate) is str and candidate in _ALLOWED_REASON_CODES else None


def _add_safe_exception_codes(error: BaseException, target: dict[str, object]) -> None:
    if isinstance(error, OSError):
        for name in ("errno", "winerror"):
            value = getattr(error, name, None)
            if type(value) is int and abs(value) <= 65535:
                target[name] = value
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", None)
        if type(code) is int and 0 < code <= 2_147_483_647:
            target["sqlite_errorcode"] = code
        sqlite_name = getattr(error, "sqlite_errorname", None)
        if type(sqlite_name) is str and sqlite_name in _ALLOWED_SQLITE_ERROR_NAMES:
            target["sqlite_errorname"] = sqlite_name


def _safe_exception_chain(
    error: BaseException,
) -> tuple[list[dict[str, object]], list[BaseException], bool, bool]:
    errors: list[BaseException] = []
    seen = {id(error)}
    current = error
    cycle_detected = False
    walk_truncated = False
    try:
        for _ in range(_MAX_EXCEPTION_CHAIN_WALK):
            explicit_cause = current.__cause__
            nested = explicit_cause if explicit_cause is not None else current.__context__
            if nested is None:
                break
            if id(nested) in seen:
                cycle_detected = True
                break
            seen.add(id(nested))
            errors.append(nested)
            current = nested
        else:
            walk_truncated = current.__cause__ is not None or current.__context__ is not None
    except BaseException:
        # Exception chain access is observational and best effort.
        return [], [], False, False

    truncated = walk_truncated or len(errors) > _MAX_EXCEPTION_CHAIN_DEPTH
    selected_errors = errors[-_MAX_EXCEPTION_CHAIN_DEPTH:]
    entries: list[dict[str, object]] = []
    for nested in selected_errors:
        entry: dict[str, object] = {"exception_class": _safe_exception_class(nested)}
        reason_code = _safe_reason_code(nested, None)
        if reason_code is not None:
            entry["reason_code"] = reason_code
        _add_safe_exception_codes(nested, entry)
        entries.append(entry)
    return entries, selected_errors, cycle_detected, truncated


def _bounded_payload(document: dict[str, object]) -> bytes | None:
    def encode() -> bytes:
        return json.dumps(
            document,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    while True:
        payload = encode()
        if len(payload) <= _MAX_DIAGNOSTIC_BYTES:
            return payload

        stages = document.get("stages")
        if isinstance(stages, list) and stages:
            first_group = stages[0]
            if isinstance(first_group, dict):
                events = first_group.get("events")
                if isinstance(events, list):
                    if events:
                        del events[0]
                    else:
                        del stages[0]
                    document["stage_history_truncated"] = True
                    continue
            if len(stages) > 1:
                del stages[0]
                document["stage_history_truncated"] = True
                continue

        failure = document.get("failure")
        if not isinstance(failure, dict):
            return None
        outer_frames = failure.get("frames")
        if isinstance(outer_frames, list) and outer_frames:
            del outer_frames[0]
            continue

        chain = failure.get("exception_chain")
        if isinstance(chain, list):
            entry_with_frames = next(
                (
                    entry
                    for entry in chain
                    if isinstance(entry, dict)
                    and isinstance(entry.get("frames"), list)
                    and entry["frames"]
                ),
                None,
            )
            if entry_with_frames is not None:
                del entry_with_frames["frames"][0]
                continue
            if len(chain) > 1:
                del chain[0]
                failure["exception_chain_truncated"] = True
                continue
        return None


def _compact_stage_history(
    stages: list[dict[str, object]],
) -> list[dict[str, object]]:
    groups: list[dict[str, object]] = []
    for stage in stages:
        stage_name = stage["stage"]
        if groups and groups[-1]["stage"] == stage_name:
            events = groups[-1]["events"]
        else:
            group: dict[str, object] = {"stage": stage_name, "events": []}
            groups.append(group)
            events = group["events"]
        assert isinstance(events, list)
        events.append(
            [
                stage.get("substage"),
                stage["elapsed_ms"],
                "ok" if stage["outcome"] == "completed" else "failed",
            ]
        )
    return groups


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
            if len(relative) > 180:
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
