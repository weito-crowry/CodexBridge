from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from typing import ParamSpec, TypeVar
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

BRIDGE_LOG_FILE_NAME = "bridge-observability.jsonl"
CONSOLE_LOG_FILE_NAME = "console-observability.jsonl"
BRIDGE_RUNTIME_STDOUT_FILE_NAME = "bridge-runtime-stdout.log"
BRIDGE_RUNTIME_STDERR_FILE_NAME = "bridge-runtime-stderr.log"
_DEFAULT_MAX_BYTES = 1 * 1024 * 1024
_DEFAULT_BACKUP_COUNT = 3
_PROTOCOL_VERSION_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
_SAFE_STRING_PATTERN = re.compile(r"[^\r\n\x00-\x1f\x7f]{1,256}\Z")
_SUPERVISOR_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
_WORKFLOW_UI_REQUEST_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
_WORKFLOW_UI_DEFINITION_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{16}\Z")
_WORKFLOW_UI_RESPONSE_FIELD_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_WORKFLOW_UI_METHODS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER"}
)
_WORKFLOW_UI_ERROR_KINDS = frozenset(
    {
        "cancelled",
        "http_error",
        "invalid_json",
        "invalid_response",
        "network_error",
        "request_error",
        "response_too_large",
        "server_error",
        "timeout",
        "worker_error",
    }
)
_WORKFLOW_UI_ROUTE_TEMPLATES = frozenset(
    {
        "/ui-api/control/workflow-projects",
        "/ui-api/control/workflow-definitions",
        "/ui-api/control/workflow-definitions-summary",
        "/ui-api/control/workflow-definitions/validate",
        "/ui-api/control/workflow-definitions/{definition_id}",
        "/ui-api/control/workflow-definitions/{definition_id}/runs",
        "/ui-api/control/workflow-definitions/{definition_id}/metadata",
        "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}",
        "/ui-api/control/workflow-definitions/{definition_id}/graph",
        "/ui-api/control/workflow-runs/{run_id}/debug",
        "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}",
        "/ui-api/control/workflow-runs/{run_id}/debug/breakpoints",
        "/ui-api/control/workflow-runs/{run_id}/debug/breakpoints/{breakpoint_id}",
        "/ui-api/control/workflow-runs/{run_id}/debug/commands",
        "/ui-api/control/workflow-runs/{run_id}/debug/inspect",
        "/ui-api/control/workflow-runs/{run_id}/debug/preview",
        "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/breakpoints",
        "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/breakpoints/{breakpoint_id}",
        "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/commands",
        "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/inspect",
        "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/preview",
        "/ui-api/control/workflows",
        "/ui-api/control/workflows-summary",
        "/ui-api/control/workflows/{workflow_id}",
        "/ui-api/control/workflows/{workflow_id}/result",
        "/ui-api/control/workflows/{workflow_id}/tasks",
        "/ui-api/control/workflows/{workflow_id}/status",
        "/ui-api/control/workflows/{workflow_id}/task-events",
        "/ui-api/control/workflows/{workflow_id}/agent-invocations",
        "/ui-api/control/workflows/{workflow_id}/agent-invocations/{invocation_id}",
    }
)
_WORKFLOW_UI_SERVER_STAGE_NAMES = {
    "/ui-api/control/workflow-definitions/{definition_id}": frozenset(
        {"definition.revision_read", "definition.response_projection"}
    ),
    "/ui-api/control/workflows-summary": frozenset(
        {
            "history.ledger_read_initial",
            "history.evidence_signature",
            "history.ledger_read_recheck",
            "history.cache_projection",
            "history.response_projection",
        }
    ),
}
_ALL_WORKFLOW_UI_SERVER_STAGE_NAMES = frozenset(
    stage for stages in _WORKFLOW_UI_SERVER_STAGE_NAMES.values() for stage in stages
)
_WORKFLOW_UI_STATIC_ROUTE_TEMPLATES = frozenset(
    {
        "/ui-api/control/workflow-projects",
        "/ui-api/control/workflow-definitions",
        "/ui-api/control/workflow-definitions-summary",
        "/ui-api/control/workflows",
        "/ui-api/control/workflows-summary",
    }
)
_TUNNEL_REASONS = frozenset(
    {
        "readiness",
        "explicit_start",
        "retry_now",
        "restart",
        "recovery_timeout",
        "unexpected_exit",
        "process_error",
        "start_failed",
        "explicit_stop",
        "close",
    }
)
_BRIDGE_STATUS_EVENTS = frozenset(
    {
        "bridge.status.unavailable",
        "bridge.status.threshold_reached",
        "bridge.restart.requested",
        "bridge.status.recovered",
    }
)
_BRIDGE_STATUS_REASONS = frozenset(
    {
        "app_server_unavailable",
        "bridge_unavailable",
        "status_request_failed",
        "status_recovered",
    }
)
_BRIDGE_LAUNCH_EVENTS = frozenset(
    {
        "bridge.launch.started",
        "bridge.launch.readiness_soft_timeout",
        "bridge.launch.late_ready",
        "bridge.launch.exited_before_ready",
    }
)
_BRIDGE_LAUNCH_REASONS = frozenset(
    {"console_launch", "readiness_timeout", "late_ready", "child_exit"}
)
_BRIDGE_RECOVERY_EVENTS = frozenset(
    {
        "bridge.launch.identity_recorded",
        "bridge.launch.port_conflict",
        "bridge.recovery.stop_waiting",
        "bridge.recovery.grace_expired",
        "bridge.recovery.terminate_requested",
        "bridge.recovery.terminate_failed",
        "bridge.recovery.port_conflict",
        "bridge.recovery.failed",
        "bridge.recovery.stopped",
        "bridge.recovery.relaunch_result",
    }
)
_BRIDGE_RECOVERY_REASONS = frozenset(
    {
        "console_launch",
        "configuration_unavailable",
        "port_not_free",
        "port_observation_unknown",
        "control_shutdown_acknowledged",
        "control_request_failed",
        "process_exit_and_ports_free",
        "shutdown_grace_expired",
        "listener_not_owned_or_free",
        "terminated_process_not_released",
        "shutdown_timeout",
        "process_identity_unavailable",
        "termination_failed",
        "managed_process_unresponsive",
        "stop_confirmed",
    }
)
_BRIDGE_RECOVERY_STATES = frozenset(
    {
        "managed",
        "identity_unknown",
        "port_conflict",
        "recovery_failed",
        "stopping",
        "active",
        "exited",
        "reused",
        "identity_mismatch",
        "unknown",
        "recovering",
        "stopped",
        "relaunching",
    }
)
_LISTENER_STATES = frozenset({"free", "owned", "foreign", "unknown"})
_CONSOLE_LANGUAGE_VALUES = frozenset({"system", "ja-JP", "en", "missing", "invalid"})
_CONSOLE_RESOLVED_LANGUAGES = frozenset({"ja-JP", "en"})
_CONSOLE_SETTINGS_ORGANIZATIONS = frozenset({"CodexBridge", "other", "unknown"})
_CONSOLE_SETTINGS_APPLICATIONS = frozenset({"Console", "other", "unknown"})
_CONSOLE_SETTINGS_FORMATS = frozenset({"NativeFormat", "IniFormat", "Unknown"})
_CONSOLE_SETTINGS_SCOPES = frozenset({"UserScope", "SystemScope", "Unknown"})
_CONSOLE_UI_VERSIONS = frozenset({"v1", "v2", "unknown"})
_CONSOLE_LANGUAGE_RESULTS = frozenset({"saved", "settings_error", "readback_mismatch", "exception"})
_CONSOLE_LANGUAGE_STATUSES = frozenset({"NoError", "AccessError", "FormatError", "Unknown"})
_CONSOLE_LANGUAGE_CALLERS = frozenset({"language_menu", "direct"})
_CONSOLE_LANGUAGE_ROLLBACK_RESULTS = frozenset(
    {"not_needed", "readback_matches", "readback_mismatch"}
)
_CONSOLE_THREAD_LIST_PHASES = frozenset(
    {
        "http.request",
        "http.response",
        "http.failed",
        "http.discarded",
        "callback.received",
        "callback.applied",
        "callback.discarded",
        "active.merge",
        "active.suppressed",
        "session.snapshot",
        "render.gate",
        "pane.render",
    }
)
_CONSOLE_THREAD_LIST_KINDS = frozenset({"normal", "active", "more"})
_CONSOLE_THREAD_LIST_CALLBACK_KEYS = frozenset({"threads", "active-threads", "threads-more"})
_CONSOLE_THREAD_LIST_REASONS = frozenset(
    {
        "closing",
        "duplicate_key",
        "request_error",
        "network_error",
        "http_error",
        "invalid_response",
        "stale_reply",
        "runtime_binding_consumed",
        "invalid_payload",
        "terminal_turn_missing",
        "non_live_execution",
        "terminal_turn_match",
        "request_failed",
        "page_hidden",
    }
)
_CONSOLE_THREAD_LIST_RENDER_GATES = frozenset({"open", "page_hidden", "closing"})
_CONSOLE_THREAD_LIST_STATES = frozenset(
    {
        "in_progress",
        "needs_approval",
        "needs_input",
        "needs_user_input",
        "waiting",
        "completed",
        "failed",
        "interrupted",
        "error",
        "unknown",
        "missing",
    }
)
_THREAD_LIST_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,255}\Z")
_SAFE_BUILD_VERSION_PATTERN = re.compile(r"[A-Za-z0-9.+_-]{1,64}\Z")
_BRIDGE_RECOVERY_KILL_RESULTS = frozenset({"failed", "requested", "exit_or_port_release_timeout"})
_BRIDGE_RECOVERY_RELAUNCH_RESULTS = frozenset(
    {"blocked", "requested", "not_requested", "started", "failed"}
)
_ALLOWED_FIELDS = {
    "method",
    "path",
    "status",
    "duration_ms",
    "elapsed_ms",
    "request_id",
    "route_template",
    "error_kind",
    "stage",
    "executor_wait_ms",
    "worker_elapsed_ms",
    "stage_elapsed_ms",
    "definition_id_fingerprint",
    "expected_version",
    "if_match_version",
    "response_fields",
    "response_revision",
    "response_metadata_version",
    "response_definition_matches",
    "response_etag_version",
    "protocol_version",
    "exception_type",
    "cancelled",
    "exit_code",
    "supervisor_id",
    "attempt_id",
    "reason",
    "tunnel_pid",
    "process_error",
    "exit_status",
    "recovery_delay_ms",
    "consecutive_failures",
    "health_ok",
    "bridge_ready",
    "app_server_ready",
    "managed",
    "bridge_pid",
    "launch_generation",
    "creation_time_100ns",
    "mcp_host",
    "mcp_port",
    "ui_host",
    "ui_port",
    "mcp_listener_state",
    "ui_listener_state",
    "mcp_listener_pid",
    "ui_listener_pid",
    "recovery_state",
    "error_category",
    "grace_seconds",
    "kill_result",
    "port_release",
    "relaunch_result",
    "stored_language",
    "resolved_language",
    "settings_organization",
    "settings_application",
    "settings_format",
    "settings_scope",
    "ui_version",
    "build_version",
    "previous_language",
    "requested_language",
    "save_result",
    "readback_language",
    "settings_status",
    "rollback_result",
    "caller",
    "phase",
    "list_kind",
    "running_only",
    "query_limit",
    "cursor_present",
    "row_count",
    "active_count",
    "group_count",
    "matched_count",
    "rendered_count",
    "session_active_count",
    "filter_active",
    "render_gate",
    "callback_key",
    "reason_code",
    "thread_id",
    "turn_id",
    "state",
    "normal_request_id",
    "active_request_id",
    "thread_ids",
    "input_thread_ids",
    "before_thread_ids",
    "after_thread_ids",
    "suppressed_thread_ids",
    "session_active_ids",
    "matched_thread_ids",
    "rendered_thread_ids",
    "grouped_thread_ids",
    "active_rows",
    "session_rows",
}


def workflow_ui_route_template(path: object, method: object) -> str | None:
    """Return a fixed Workflow UI route template without retaining path values."""
    if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
        return None
    method_name = method.upper() if isinstance(method, str) else ""
    validation_path = "/ui-api/control/workflow-definitions/validate"
    if path == validation_path and method_name == "POST":
        return validation_path
    if path in _WORKFLOW_UI_STATIC_ROUTE_TEMPLATES:
        return path

    parts = path[1:].split("/")
    if not parts or any(not part for part in parts):
        return None
    if parts[:3] == ["ui-api", "control", "workflow-definitions"]:
        if len(parts) == 4:
            return "/ui-api/control/workflow-definitions/{definition_id}"
        if len(parts) == 5:
            suffix = parts[4]
            if suffix in {"runs", "metadata", "graph", "flow-direction"}:
                return f"/ui-api/control/workflow-definitions/{{definition_id}}/{suffix}"
        if len(parts) == 6 and parts[4] == "revisions":
            return "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}"
        return None
    if parts[:3] == ["ui-api", "control", "workflow-runs"]:
        if len(parts) == 5 and parts[4] == "debug":
            return "/ui-api/control/workflow-runs/{run_id}/debug"
        if len(parts) == 6 and parts[4] == "debug":
            suffix = parts[5]
            if suffix in {"breakpoints", "commands", "inspect", "preview"}:
                return f"/ui-api/control/workflow-runs/{{run_id}}/debug/{suffix}"
        if len(parts) == 7 and parts[4:6] == ["debug", "breakpoints"]:
            return "/ui-api/control/workflow-runs/{run_id}/debug/breakpoints/{breakpoint_id}"
        if len(parts) == 7 and parts[4:6] == ["debug", "executions"]:
            return "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}"
        if len(parts) == 8 and parts[4:6] == ["debug", "executions"]:
            suffix = parts[7]
            if suffix in {"breakpoints", "commands", "inspect", "preview"}:
                return (
                    "/ui-api/control/workflow-runs/{run_id}/debug/executions/"
                    f"{{execution_id}}/{suffix}"
                )
        if len(parts) == 9 and parts[4:6] == ["debug", "executions"] and parts[7] == "breakpoints":
            return (
                "/ui-api/control/workflow-runs/{run_id}/debug/executions/"
                "{execution_id}/breakpoints/{breakpoint_id}"
            )
        return None
    if parts[:3] == ["ui-api", "control", "workflows"]:
        if len(parts) == 4:
            return "/ui-api/control/workflows/{workflow_id}"
        if len(parts) == 5:
            suffix = parts[4]
            if suffix in {"result", "tasks", "status", "task-events", "agent-invocations"}:
                return f"/ui-api/control/workflows/{{workflow_id}}/{suffix}"
        if len(parts) == 6 and parts[4] == "agent-invocations":
            return "/ui-api/control/workflows/{workflow_id}/agent-invocations/{invocation_id}"
    return None


def is_workflow_ui_request_path(path: object) -> bool:
    if not isinstance(path, str):
        return False
    return any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in (
            "/ui-api/control/workflow-projects",
            "/ui-api/control/workflow-definitions",
            "/ui-api/control/workflow-definitions-summary",
            "/ui-api/control/workflow-runs",
            "/ui-api/control/workflows",
            "/ui-api/control/workflows-summary",
        )
    )


def is_valid_workflow_ui_request_id(value: object) -> bool:
    return isinstance(value, str) and bool(_WORKFLOW_UI_REQUEST_ID_PATTERN.fullmatch(value))


_observer: ObservabilityLogger | None = None


def default_log_path(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    file_name: str = BRIDGE_LOG_FILE_NAME,
) -> Path:
    values = os.environ if environ is None else environ
    platform_name = sys.platform if platform is None else platform
    if platform_name.startswith("win"):
        root_value = values.get("LOCALAPPDATA")
        root = Path(root_value) if root_value else Path.home() / "AppData" / "Local"
    else:
        state_home = values.get("XDG_STATE_HOME")
        root = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return root / "CodexBridge" / "logs" / file_name


def bridge_log_path(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path:
    return default_log_path(environ, platform=platform, file_name=BRIDGE_LOG_FILE_NAME)


def console_log_path(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path:
    return default_log_path(environ, platform=platform, file_name=CONSOLE_LOG_FILE_NAME)


def bridge_runtime_stdout_log_path(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path:
    return default_log_path(
        environ,
        platform=platform,
        file_name=BRIDGE_RUNTIME_STDOUT_FILE_NAME,
    )


def bridge_runtime_stderr_log_path(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> Path:
    return default_log_path(
        environ,
        platform=platform,
        file_name=BRIDGE_RUNTIME_STDERR_FILE_NAME,
    )


@dataclass(frozen=True, slots=True)
class RequestObservation:
    method: str
    path: str
    protocol_version: str | None
    started_at: float


@dataclass(frozen=True, slots=True)
class _WorkflowUiStageContext:
    observer: ObservabilityLogger
    request_id: str
    route_template: str


_workflow_ui_stage_context: ContextVar[_WorkflowUiStageContext | None] = ContextVar(
    "workflow_ui_stage_context", default=None
)
_P = ParamSpec("_P")
_T = TypeVar("_T")


class ObservabilityLogger:
    def __init__(
        self,
        log_path: Path | None = None,
        *,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        backup_count: int = _DEFAULT_BACKUP_COUNT,
        clock: Callable[[], float] = monotonic,
        handler_factory: Callable[..., logging.Handler] | None = None,
    ) -> None:
        self.log_path = default_log_path() if log_path is None else Path(log_path)
        self._clock = clock
        self._handler: logging.Handler | None = None
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            factory = handler_factory or RotatingFileHandler
            handler = factory(
                os.fspath(self.log_path),
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._handler = handler
        except Exception:
            self._handler = None

    def server_start(self) -> None:
        self._emit("server.start")

    def server_shutdown(self) -> None:
        self._emit("server.shutdown")

    def console_language_startup(
        self,
        *,
        stored_language: str,
        resolved_language: str,
        settings_organization: str,
        settings_application: str,
        settings_format: str,
        settings_scope: str,
        ui_version: str,
        build_version: str,
    ) -> None:
        if (
            stored_language not in _CONSOLE_LANGUAGE_VALUES
            or resolved_language not in _CONSOLE_RESOLVED_LANGUAGES
            or settings_organization not in _CONSOLE_SETTINGS_ORGANIZATIONS
            or settings_application not in _CONSOLE_SETTINGS_APPLICATIONS
            or settings_format not in _CONSOLE_SETTINGS_FORMATS
            or settings_scope not in _CONSOLE_SETTINGS_SCOPES
            or ui_version not in _CONSOLE_UI_VERSIONS
            or not _SAFE_BUILD_VERSION_PATTERN.fullmatch(build_version)
        ):
            return
        self._emit(
            "console.language.startup",
            stored_language=stored_language,
            resolved_language=resolved_language,
            settings_organization=settings_organization,
            settings_application=settings_application,
            settings_format=settings_format,
            settings_scope=settings_scope,
            ui_version=ui_version,
            build_version=build_version,
        )

    def console_language_save(
        self,
        *,
        previous_language: str,
        requested_language: str,
        save_result: str,
        readback_language: str,
        settings_status: str,
        rollback_result: str,
        caller: str,
    ) -> None:
        if (
            previous_language not in _CONSOLE_LANGUAGE_VALUES
            or requested_language not in _CONSOLE_LANGUAGE_VALUES
            or save_result not in _CONSOLE_LANGUAGE_RESULTS
            or readback_language not in _CONSOLE_LANGUAGE_VALUES | {"unavailable"}
            or settings_status not in _CONSOLE_LANGUAGE_STATUSES
            or rollback_result not in _CONSOLE_LANGUAGE_ROLLBACK_RESULTS
            or caller not in _CONSOLE_LANGUAGE_CALLERS
        ):
            return
        self._emit(
            "console.language.save",
            previous_language=previous_language,
            requested_language=requested_language,
            save_result=save_result,
            readback_language=readback_language,
            settings_status=settings_status,
            rollback_result=rollback_result,
            caller=caller,
        )

    def console_thread_list_diagnostic(self, phase: str, **fields: object) -> None:
        """Write bounded metadata for one opt-in Console thread-list trace."""
        if phase not in _CONSOLE_THREAD_LIST_PHASES:
            return
        self._emit("console.thread_list", phase=phase, **fields)

    def workflow_ui_request(
        self,
        source: str,
        *,
        request_id: str,
        route_template: str,
        method: str,
        elapsed_ms: float,
        status: int | None,
        error_kind: str | None = None,
        definition_id_fingerprint: str | None = None,
        expected_version: int | None = None,
        if_match_version: str | None = None,
        response_fields: tuple[str, ...] | None = None,
        response_revision: int | None = None,
        response_metadata_version: int | None = None,
        response_definition_matches: bool | None = None,
        response_etag_version: str | None = None,
        started: bool = False,
    ) -> None:
        if (
            not isinstance(source, str)
            or source not in {"client", "server"}
            or not is_valid_workflow_ui_request_id(request_id)
            or not isinstance(route_template, str)
            or route_template not in _WORKFLOW_UI_ROUTE_TEMPLATES | {"unknown"}
            or not isinstance(method, str)
            or method not in _WORKFLOW_UI_METHODS
            or isinstance(elapsed_ms, bool)
            or not isinstance(elapsed_ms, (int, float))
            or not math.isfinite(float(elapsed_ms))
            or elapsed_ms < 0
            or (
                status is not None
                and (
                    isinstance(status, bool)
                    or not isinstance(status, int)
                    or not 0 <= status <= 599
                )
            )
            or (
                error_kind is not None
                and (not isinstance(error_kind, str) or error_kind not in _WORKFLOW_UI_ERROR_KINDS)
            )
            or not isinstance(started, bool)
            or (started and source != "client")
        ):
            return
        details: dict[str, object] = {}
        optional_values: tuple[tuple[str, object | None], ...] = (
            ("definition_id_fingerprint", definition_id_fingerprint),
            ("expected_version", expected_version),
            ("if_match_version", if_match_version),
            ("response_fields", response_fields),
            ("response_revision", response_revision),
            ("response_metadata_version", response_metadata_version),
            ("response_definition_matches", response_definition_matches),
            ("response_etag_version", response_etag_version),
        )
        details.update((key, value) for key, value in optional_values if value is not None)
        self._emit(
            f"workflow.ui.{source}.request.start" if started else f"workflow.ui.{source}.request",
            request_id=request_id,
            route_template=route_template,
            method=method,
            elapsed_ms=elapsed_ms,
            status=status,
            error_kind=error_kind,
            **details,
        )

    def workflow_ui_server_stage(
        self,
        *,
        request_id: str,
        route_template: str,
        stage: str,
        executor_wait_ms: float | None = None,
        worker_elapsed_ms: float | None = None,
        stage_elapsed_ms: float | None = None,
        error_kind: str | None = None,
    ) -> None:
        durations = (executor_wait_ms, worker_elapsed_ms, stage_elapsed_ms)
        if (
            not is_valid_workflow_ui_request_id(request_id)
            or not isinstance(route_template, str)
            or route_template not in _WORKFLOW_UI_SERVER_STAGE_NAMES
            or not isinstance(stage, str)
            or stage not in _WORKFLOW_UI_SERVER_STAGE_NAMES.get(route_template, frozenset())
            or not any(duration is not None for duration in durations)
            or any(
                duration is not None
                and (
                    isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or not math.isfinite(float(duration))
                    or duration < 0
                )
                for duration in durations
            )
            or (
                error_kind is not None
                and (not isinstance(error_kind, str) or error_kind not in _WORKFLOW_UI_ERROR_KINDS)
            )
        ):
            return
        self._emit(
            "workflow.ui.server.stage",
            request_id=request_id,
            route_template=route_template,
            stage=stage,
            executor_wait_ms=executor_wait_ms,
            worker_elapsed_ms=worker_elapsed_ms,
            stage_elapsed_ms=stage_elapsed_ms,
            error_kind=error_kind,
        )

    def bridge_status_observation(
        self,
        event: str,
        *,
        reason: str,
        consecutive_failures: int,
        health_ok: bool,
        bridge_ready: bool,
        app_server_ready: bool,
        managed: bool,
        bridge_pid: int | None = None,
    ) -> None:
        if event not in _BRIDGE_STATUS_EVENTS or reason not in _BRIDGE_STATUS_REASONS:
            return
        if (
            isinstance(consecutive_failures, bool)
            or not isinstance(consecutive_failures, int)
            or consecutive_failures < 1
            or any(
                not isinstance(value, bool)
                for value in (health_ok, bridge_ready, app_server_ready, managed)
            )
            or (
                bridge_pid is not None
                and (
                    isinstance(bridge_pid, bool)
                    or not isinstance(bridge_pid, int)
                    or not 1 <= bridge_pid <= 4_294_967_295
                )
            )
        ):
            return
        self._emit(
            event,
            reason=reason,
            consecutive_failures=consecutive_failures,
            health_ok=health_ok,
            bridge_ready=bridge_ready,
            app_server_ready=app_server_ready,
            managed=managed,
            bridge_pid=bridge_pid,
        )

    def bridge_launch_observation(
        self,
        event: str,
        *,
        reason: str,
        launch_generation: int,
        bridge_pid: int | None = None,
    ) -> None:
        if (
            event not in _BRIDGE_LAUNCH_EVENTS
            or reason not in _BRIDGE_LAUNCH_REASONS
            or isinstance(launch_generation, bool)
            or not isinstance(launch_generation, int)
            or launch_generation < 1
        ):
            return
        self._emit(
            event,
            reason=reason,
            launch_generation=launch_generation,
            bridge_pid=bridge_pid,
        )

    def bridge_recovery_observation(
        self,
        event: str,
        *,
        reason: str,
        bridge_pid: int | None = None,
        creation_time_100ns: int | None = None,
        launch_generation: int | None = None,
        mcp_host: str | None = None,
        mcp_port: int | None = None,
        ui_host: str | None = None,
        ui_port: int | None = None,
        mcp_listener_state: str | None = None,
        ui_listener_state: str | None = None,
        mcp_listener_pid: int | None = None,
        ui_listener_pid: int | None = None,
        recovery_state: str | None = None,
        error_category: str | None = None,
        grace_seconds: float | None = None,
        kill_result: str | None = None,
        port_release: bool | None = None,
        relaunch_result: str | None = None,
    ) -> None:
        if event not in _BRIDGE_RECOVERY_EVENTS or reason not in _BRIDGE_RECOVERY_REASONS:
            return
        self._emit(
            event,
            reason=reason,
            bridge_pid=bridge_pid,
            creation_time_100ns=creation_time_100ns,
            launch_generation=launch_generation,
            mcp_host=mcp_host,
            mcp_port=mcp_port,
            ui_host=ui_host,
            ui_port=ui_port,
            mcp_listener_state=mcp_listener_state,
            ui_listener_state=ui_listener_state,
            mcp_listener_pid=mcp_listener_pid,
            ui_listener_pid=ui_listener_pid,
            recovery_state=recovery_state,
            error_category=error_category,
            grace_seconds=grace_seconds,
            kill_result=kill_result,
            port_release=port_release,
            relaunch_result=relaunch_result,
        )

    def mcp_request_start(
        self,
        method: str,
        path: str,
        protocol_version: str | None,
    ) -> RequestObservation:
        started_at = self._now()
        fields = self._request_fields(method, path, protocol_version)
        self._emit("mcp.request.start", **fields)
        return RequestObservation(
            method=method,
            path=path,
            protocol_version=protocol_version,
            started_at=started_at,
        )

    def mcp_request_end(
        self,
        request: RequestObservation,
        *,
        status: int | None,
        exception_type: str | None = None,
        cancelled: bool = False,
    ) -> None:
        try:
            duration_ms = max(0.0, (self._clock() - request.started_at) * 1000.0)
        except Exception:
            duration_ms = None
        fields = self._request_fields(request.method, request.path, request.protocol_version)
        fields["status"] = status
        fields["duration_ms"] = duration_ms
        if cancelled:
            fields["cancelled"] = True
        elif exception_type is not None:
            fields["exception_type"] = exception_type
        self._emit("mcp.request.end", **fields)

    def tunnel_start(
        self,
        *,
        supervisor_id: str | None = None,
        attempt_id: int | None = None,
        reason: str | None = None,
    ) -> None:
        self._emit(
            "tunnel.start",
            supervisor_id=supervisor_id,
            attempt_id=attempt_id,
            reason=reason,
        )

    def tunnel_started(
        self,
        *,
        supervisor_id: str | None = None,
        attempt_id: int | None = None,
        reason: str | None = None,
        tunnel_pid: int | None = None,
    ) -> None:
        self._emit(
            "tunnel.started",
            supervisor_id=supervisor_id,
            attempt_id=attempt_id,
            reason=reason,
            tunnel_pid=tunnel_pid,
        )

    def tunnel_exit(
        self,
        exit_code: int | None = None,
        *,
        supervisor_id: str | None = None,
        attempt_id: int | None = None,
        reason: str | None = None,
        tunnel_pid: int | None = None,
        process_error: str | None = None,
        exit_status: str | None = None,
    ) -> None:
        self._emit(
            "tunnel.exit",
            exit_code=exit_code,
            supervisor_id=supervisor_id,
            attempt_id=attempt_id,
            reason=reason,
            tunnel_pid=tunnel_pid,
            process_error=process_error,
            exit_status=exit_status,
        )

    def tunnel_recovery(
        self,
        *,
        supervisor_id: str | None = None,
        attempt_id: int | None = None,
        reason: str | None = None,
        recovery_delay_ms: int | None = None,
    ) -> None:
        self._emit(
            "tunnel.recovery",
            supervisor_id=supervisor_id,
            attempt_id=attempt_id,
            reason=reason,
            recovery_delay_ms=recovery_delay_ms,
        )

    def _now(self) -> float:
        try:
            return self._clock()
        except Exception:
            return 0.0

    @staticmethod
    def _safe_string(value: object, *, max_length: int = 256) -> str | None:
        if not isinstance(value, str) or len(value) > max_length:
            return None
        return value if _SAFE_STRING_PATTERN.fullmatch(value) else None

    @classmethod
    def _safe_protocol_version(cls, value: object) -> str | None:
        if not isinstance(value, str) or not _PROTOCOL_VERSION_PATTERN.fullmatch(value):
            return None
        return value

    @classmethod
    def _request_fields(
        cls,
        method: object,
        path: object,
        protocol_version: object,
    ) -> dict[str, object]:
        return {
            "method": cls._safe_string(method, max_length=32),
            "path": cls._safe_string(path),
            "protocol_version": cls._safe_protocol_version(protocol_version),
        }

    def _emit(self, event: str, **fields: object) -> None:
        handler = self._handler
        if handler is None:
            return
        try:
            payload: dict[str, object] = {
                "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "event": event,
                "pid": os.getpid(),
            }
            for key, value in fields.items():
                if key not in _ALLOWED_FIELDS or value is None:
                    continue
                if key in {
                    "method",
                    "path",
                    "exception_type",
                    "process_error",
                    "exit_status",
                }:
                    value = self._safe_string(value)
                elif key == "request_id":
                    if not is_valid_workflow_ui_request_id(value):
                        value = None
                elif key == "definition_id_fingerprint":
                    if (
                        not isinstance(value, str)
                        or _WORKFLOW_UI_DEFINITION_FINGERPRINT_PATTERN.fullmatch(value) is None
                    ):
                        value = None
                elif key in {"expected_version", "response_revision", "response_metadata_version"}:
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or not 0 <= value <= 4_294_967_295
                    ):
                        value = None
                elif key in {"if_match_version", "response_etag_version"}:
                    allowed_versions = (
                        {"v1", "v2"}
                        if key == "if_match_version"
                        else {"v1", "v2", "missing", "invalid"}
                    )
                    if not isinstance(value, str) or value not in allowed_versions:
                        value = None
                elif key == "response_fields":
                    if (
                        not isinstance(value, tuple)
                        or len(value) > 16
                        or any(
                            not isinstance(field, str)
                            or _WORKFLOW_UI_RESPONSE_FIELD_PATTERN.fullmatch(field) is None
                            for field in value
                        )
                    ):
                        value = None
                elif key == "response_definition_matches" and not isinstance(value, bool):
                    value = None
                elif key == "route_template":
                    if value not in _WORKFLOW_UI_ROUTE_TEMPLATES | {"unknown"}:
                        value = None
                elif key == "error_kind":
                    if not isinstance(value, str) or value not in _WORKFLOW_UI_ERROR_KINDS:
                        value = None
                elif key in {
                    "elapsed_ms",
                    "executor_wait_ms",
                    "worker_elapsed_ms",
                    "stage_elapsed_ms",
                }:
                    if (
                        not isinstance(value, (int, float))
                        or isinstance(value, bool)
                        or not math.isfinite(float(value))
                        or value < 0
                    ):
                        value = None
                    else:
                        value = round(float(value), 3)
                elif key == "stage":
                    if (
                        not isinstance(value, str)
                        or value not in _ALL_WORKFLOW_UI_SERVER_STAGE_NAMES
                    ):
                        value = None
                elif key == "protocol_version":
                    value = self._safe_protocol_version(value)
                elif key == "supervisor_id":
                    if not isinstance(value, str) or not _SUPERVISOR_ID_PATTERN.fullmatch(value):
                        value = None
                elif key == "reason":
                    allowed_reasons = (
                        _TUNNEL_REASONS
                        if event.startswith("tunnel.")
                        else _BRIDGE_STATUS_REASONS
                        if event in _BRIDGE_STATUS_EVENTS
                        else _BRIDGE_LAUNCH_REASONS
                        if event in _BRIDGE_LAUNCH_EVENTS
                        else _BRIDGE_RECOVERY_REASONS
                        if event in _BRIDGE_RECOVERY_EVENTS
                        else frozenset()
                    )
                    if not isinstance(value, str) or value not in allowed_reasons:
                        value = None
                elif key in {
                    "status",
                    "exit_code",
                    "attempt_id",
                    "tunnel_pid",
                    "recovery_delay_ms",
                    "consecutive_failures",
                    "bridge_pid",
                    "launch_generation",
                    "creation_time_100ns",
                    "mcp_port",
                    "ui_port",
                    "mcp_listener_pid",
                    "ui_listener_pid",
                }:
                    if isinstance(value, bool) or not isinstance(value, int):
                        value = None
                    elif key in {
                        "attempt_id",
                        "tunnel_pid",
                        "recovery_delay_ms",
                        "consecutive_failures",
                        "bridge_pid",
                        "launch_generation",
                        "creation_time_100ns",
                        "mcp_port",
                        "ui_port",
                        "mcp_listener_pid",
                        "ui_listener_pid",
                    } and value < (0 if key == "creation_time_100ns" else 1):
                        value = None
                    elif (
                        key
                        in {
                            "bridge_pid",
                            "consecutive_failures",
                            "launch_generation",
                        }
                        and value > 4_294_967_295
                    ):
                        value = None
                    elif key in {"mcp_port", "ui_port"} and value > 65_535:
                        value = None
                elif key in {
                    "health_ok",
                    "bridge_ready",
                    "app_server_ready",
                    "managed",
                }:
                    if not isinstance(value, bool):
                        value = None
                elif key == "port_release" and not isinstance(value, bool):
                    value = None
                elif key in {"mcp_host", "ui_host", "error_category"}:
                    value = self._safe_string(value)
                elif key == "recovery_state":
                    if not isinstance(value, str) or value not in _BRIDGE_RECOVERY_STATES:
                        value = None
                elif key in {"mcp_listener_state", "ui_listener_state"}:
                    if not isinstance(value, str) or value not in _LISTENER_STATES:
                        value = None
                elif key == "kill_result":
                    if not isinstance(value, str) or value not in _BRIDGE_RECOVERY_KILL_RESULTS:
                        value = None
                elif key == "relaunch_result":
                    if not isinstance(value, str) or value not in _BRIDGE_RECOVERY_RELAUNCH_RESULTS:
                        value = None
                elif key == "grace_seconds":
                    if (
                        not isinstance(value, (int, float))
                        or isinstance(value, bool)
                        or not math.isfinite(float(value))
                        or value <= 0
                    ):
                        value = None
                    else:
                        value = round(float(value), 3)
                elif key == "duration_ms":
                    if not isinstance(value, (int, float)) or isinstance(value, bool):
                        value = None
                    else:
                        value = round(float(value), 3)
                elif key == "cancelled" and not isinstance(value, bool):
                    value = None
                elif key == "phase":
                    if value not in _CONSOLE_THREAD_LIST_PHASES:
                        value = None
                elif key == "list_kind":
                    if value not in _CONSOLE_THREAD_LIST_KINDS:
                        value = None
                elif key == "callback_key":
                    if value not in _CONSOLE_THREAD_LIST_CALLBACK_KEYS:
                        value = None
                elif key == "reason_code":
                    if value not in _CONSOLE_THREAD_LIST_REASONS:
                        value = None
                elif key == "render_gate":
                    if value not in _CONSOLE_THREAD_LIST_RENDER_GATES:
                        value = None
                elif key in {"normal_request_id", "active_request_id"}:
                    if not is_valid_workflow_ui_request_id(value):
                        value = None
                elif key in {"thread_id", "turn_id"}:
                    if (
                        not isinstance(value, str)
                        or _THREAD_LIST_ID_PATTERN.fullmatch(value) is None
                    ):
                        value = None
                elif key == "state":
                    if not isinstance(value, str) or value not in _CONSOLE_THREAD_LIST_STATES:
                        value = None
                elif key in {"running_only", "cursor_present", "filter_active"}:
                    if not isinstance(value, bool):
                        value = None
                elif key in {
                    "query_limit",
                    "row_count",
                    "active_count",
                    "group_count",
                    "matched_count",
                    "rendered_count",
                    "session_active_count",
                }:
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or not 0 <= value <= 10_000
                    ):
                        value = None
                elif key in {
                    "thread_ids",
                    "input_thread_ids",
                    "before_thread_ids",
                    "after_thread_ids",
                    "suppressed_thread_ids",
                    "session_active_ids",
                    "matched_thread_ids",
                    "rendered_thread_ids",
                }:
                    if not isinstance(value, (tuple, list)):
                        value = None
                    else:
                        value = [
                            thread_id
                            for thread_id in value[:600]
                            if isinstance(thread_id, str)
                            and _THREAD_LIST_ID_PATTERN.fullmatch(thread_id) is not None
                        ]
                elif key == "grouped_thread_ids":
                    if not isinstance(value, (tuple, list)):
                        value = None
                    else:
                        groups: list[list[str]] = []
                        remaining_ids = 600
                        for group in value[:400]:
                            if not isinstance(group, (tuple, list)) or remaining_ids == 0:
                                continue
                            ids = [
                                thread_id
                                for thread_id in group[:remaining_ids]
                                if isinstance(thread_id, str)
                                and _THREAD_LIST_ID_PATTERN.fullmatch(thread_id) is not None
                            ]
                            if ids:
                                groups.append(ids)
                                remaining_ids -= len(ids)
                        value = groups
                elif key in {"active_rows", "session_rows"}:
                    if not isinstance(value, (tuple, list)):
                        value = None
                    else:
                        rows: list[dict[str, str]] = []
                        for row in value[:300]:
                            if not isinstance(row, Mapping):
                                continue
                            thread_id = row.get("thread_id")
                            turn_id = row.get("turn_id")
                            state = row.get("state")
                            if (
                                not isinstance(thread_id, str)
                                or _THREAD_LIST_ID_PATTERN.fullmatch(thread_id) is None
                                or (
                                    turn_id is not None
                                    and (
                                        not isinstance(turn_id, str)
                                        or _THREAD_LIST_ID_PATTERN.fullmatch(turn_id) is None
                                    )
                                )
                                or (
                                    state is not None
                                    and (
                                        not isinstance(state, str)
                                        or state not in _CONSOLE_THREAD_LIST_STATES
                                    )
                                )
                            ):
                                continue
                            safe_row = {"thread_id": thread_id}
                            if turn_id is not None:
                                safe_row["turn_id"] = turn_id
                            if state is not None:
                                safe_row["state"] = state
                            rows.append(safe_row)
                        value = rows
                if value is not None:
                    payload[key] = value
            message = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            record = logging.LogRecord(
                name="codex_bridge.observability",
                level=logging.INFO,
                pathname=__file__,
                lineno=0,
                msg=message,
                args=(),
                exc_info=None,
            )
            handler.handle(record)
        except Exception:
            return


async def run_workflow_ui_server_worker_stage(
    stage: str,
    function: Callable[_P, _T],
    *args: _P.args,
    **kwargs: _P.kwargs,
) -> _T:
    """Run one fixed Workflow UI worker stage and record queue/execution time."""
    context = _workflow_ui_stage_context.get()
    if context is None:
        return await asyncio.to_thread(function, *args, **kwargs)
    submitted_at = monotonic()

    def execute() -> _T:
        worker_started_at = monotonic()
        error_kind: str | None = None
        try:
            return function(*args, **kwargs)
        except BaseException:
            error_kind = "worker_error"
            raise
        finally:
            worker_finished_at = monotonic()
            if context is not None:
                context.observer.workflow_ui_server_stage(
                    request_id=context.request_id,
                    route_template=context.route_template,
                    stage=stage,
                    executor_wait_ms=max(0.0, worker_started_at - submitted_at) * 1000.0,
                    worker_elapsed_ms=max(0.0, worker_finished_at - worker_started_at) * 1000.0,
                    stage_elapsed_ms=max(0.0, worker_finished_at - submitted_at) * 1000.0,
                    error_kind=error_kind,
                )

    return await asyncio.to_thread(execute)


def record_workflow_ui_server_stage(stage: str, started_at: float) -> None:
    context = _workflow_ui_stage_context.get()
    if context is None:
        return
    context.observer.workflow_ui_server_stage(
        request_id=context.request_id,
        route_template=context.route_template,
        stage=stage,
        stage_elapsed_ms=max(0.0, monotonic() - started_at) * 1000.0,
    )


@contextmanager
def workflow_ui_server_stage_timer(stage: str) -> Iterator[None]:
    """Record one fixed event-loop stage without adding data from the request."""
    context = _workflow_ui_stage_context.get()
    if context is None:
        yield
        return
    started_at = monotonic()
    error_kind: str | None = None
    try:
        yield
    except BaseException:
        error_kind = "worker_error"
        raise
    finally:
        context.observer.workflow_ui_server_stage(
            request_id=context.request_id,
            route_template=context.route_template,
            stage=stage,
            stage_elapsed_ms=max(0.0, monotonic() - started_at) * 1000.0,
            error_kind=error_kind,
        )


class MCPObservabilityMiddleware:
    def __init__(self, app: ASGIApp, *, observer: ObservabilityLogger) -> None:
        self.app = app
        self.observer = observer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("path") != "/mcp":
            await self.app(scope, receive, send)
            return

        request = self.observer.mcp_request_start(
            scope.get("method", ""),
            scope.get("path", ""),
            _protocol_version(scope),
        )
        status: int | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                value = message.get("status")
                if isinstance(value, int) and not isinstance(value, bool):
                    status = value
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except asyncio.CancelledError:
            self.observer.mcp_request_end(request, status=status, cancelled=True)
            raise
        except Exception as exc:
            self.observer.mcp_request_end(
                request,
                status=status,
                exception_type=type(exc).__name__,
            )
            raise
        else:
            self.observer.mcp_request_end(request, status=status)


class WorkflowUiObservabilityMiddleware:
    def __init__(self, app: ASGIApp, *, observer: ObservabilityLogger) -> None:
        self.app = app
        self.observer = observer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not is_workflow_ui_request_path(scope.get("path")):
            await self.app(scope, receive, send)
            return

        raw_method = scope.get("method")
        method = raw_method.upper() if isinstance(raw_method, str) else "OTHER"
        if method not in _WORKFLOW_UI_METHODS:
            method = "OTHER"
        route_template = workflow_ui_route_template(scope.get("path"), method) or "unknown"
        request_id = self._request_id(scope)
        stage_context_token = _workflow_ui_stage_context.set(
            _WorkflowUiStageContext(
                observer=self.observer,
                request_id=request_id,
                route_template=route_template,
            )
        )
        started_at = monotonic()
        status: int | None = None
        response_started_at: float | None = None
        error_kind: str | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started_at, status
            if message.get("type") == "http.response.start":
                value = message.get("status")
                if isinstance(value, int) and not isinstance(value, bool):
                    status = value
                    if response_started_at is None:
                        response_started_at = monotonic()
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except asyncio.CancelledError:
            error_kind = "cancelled"
            raise
        except Exception:
            error_kind = "server_error"
            raise
        finally:
            _workflow_ui_stage_context.reset(stage_context_token)
            ended_at = response_started_at if response_started_at is not None else monotonic()
            elapsed_ms = max(0.0, (ended_at - started_at) * 1000.0)
            if error_kind is None and status is not None:
                if status >= 500:
                    error_kind = "server_error"
                elif status >= 400:
                    error_kind = "http_error"
            self.observer.workflow_ui_request(
                "server",
                request_id=request_id,
                route_template=route_template,
                method=method,
                elapsed_ms=elapsed_ms,
                status=status,
                error_kind=error_kind,
            )

    @staticmethod
    def _request_id(scope: Scope) -> str:
        headers = scope.get("headers", ())
        values = [
            value
            for item in headers
            if isinstance(item, (tuple, list))
            and len(item) == 2
            and isinstance(item[0], bytes)
            and item[0].lower() == b"x-codexbridge-request-id"
            for value in (item[1],)
        ]
        if len(values) == 1 and isinstance(values[0], bytes):
            try:
                value = values[0].decode("ascii")
            except UnicodeDecodeError:
                value = ""
            if is_valid_workflow_ui_request_id(value):
                return value
        return uuid4().hex


def _protocol_version(scope: Scope) -> str | None:
    headers = scope.get("headers", ())
    for header in headers:
        if not isinstance(header, (tuple, list)) or len(header) != 2:
            continue
        name, value = header
        if not isinstance(name, bytes) or name.lower() != b"mcp-protocol-version":
            continue
        if not isinstance(value, bytes):
            return None
        try:
            decoded = value.decode("ascii")
        except UnicodeDecodeError:
            return None
        return decoded if _PROTOCOL_VERSION_PATTERN.fullmatch(decoded) else None
    return None


def get_observer() -> ObservabilityLogger:
    global _observer
    if _observer is None:
        _observer = ObservabilityLogger(log_path=console_log_path())
    return _observer
