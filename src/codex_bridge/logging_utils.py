from __future__ import annotations

import logging
import math
import os
from datetime import datetime
from typing import Any

logger = logging.getLogger("codex_bridge")
_SAFE_FIELDS = {
    "catalog_sha256",
    "codex_version",
    "complete",
    "connection_generation",
    "decision",
    "duration",
    "budget_seconds",
    "cleanup_complete",
    "error_category",
    "error_type",
    "exposed_remote_tool_count",
    "exit_code",
    "method",
    "native_tool_count",
    "owner_generation",
    "outcome",
    "notification",
    "page",
    "provider",
    "reconnect",
    "process_alive",
    "owned_turn_count",
    "run_count",
    "process_id",
    "reason",
    "scan_status",
    "skip_reason",
    "ownership_scan_skipped",
    "interrupt_candidate_count",
    "request_id",
    "serialized_schema_bytes",
    "state",
    "thread_alive",
    "timed_out",
    "target_id",
    "thread_id",
    "tool_name",
    "total_tool_count",
    "turn_id",
    "upstream_tool_count",
    "worker_count",
    "stderr_had_output",
    "stderr_line_count",
    "phase",
    "substage",
    "processed_count",
    "target_count",
    "progress_duration",
}
_SAFE_CONTROL_REASONS = frozenset({"control_api"})
_SAFE_SHUTDOWN_SCAN_PHASES = frozenset(
    {
        "adapter_import",
        "persisted_live_runs",
        "active_run_ownership",
        "reserved_agent_ownership",
        "complete",
        "unknown",
    }
)
_SAFE_SHUTDOWN_SCAN_SUBSTAGES = frozenset(
    {
        "start",
        "import",
        "request_query",
        "manifest_validate",
        "strict_run_verify",
        "d6_root_verify",
        "codex_jobs_read",
        "d6_agent_inventory",
        "strict_agent_ledger",
        "complete",
        "unknown",
    }
)
_SAFE_SHUTDOWN_SCAN_STATUSES = frozenset({"complete", "incomplete", "skipped"})
_SAFE_SHUTDOWN_SCAN_SKIP_REASONS = frozenset({"no_interrupt_candidates"})
_SAFE_REMOTE_OUTCOMES = frozenset(
    {"cancelled", "close_error", "closed", "connected", "failed", "startup_failed", "stopped"}
)


class _IsoTimestampFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        del datefmt
        return (
            datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")
        )


def configure_logging() -> None:
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    formatter = _IsoTimestampFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    if not root_logger.handlers:
        root_logger.addHandler(logging.StreamHandler())
    for handler in root_logger.handlers:
        handler.setFormatter(formatter)
    logging.captureWarnings(True)


def log_event(event: str, **fields: Any) -> None:
    if event.startswith("mcp.mount."):
        fields["process_id"] = os.getpid()
    safe_fields: dict[str, str | int | float | bool] = {}
    for key, value in fields.items():
        if key not in _SAFE_FIELDS or not isinstance(value, (str, int, float, bool)):
            continue
        if key == "reason" and value not in _SAFE_CONTROL_REASONS:
            continue
        if key == "process_id" and (
            isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 4_294_967_295
        ):
            continue
        if key in {"owner_generation", "connection_generation"} and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            continue
        if key == "outcome" and value not in _SAFE_REMOTE_OUTCOMES:
            continue
        if key == "scan_status" and value not in _SAFE_SHUTDOWN_SCAN_STATUSES:
            continue
        if key == "skip_reason" and value not in _SAFE_SHUTDOWN_SCAN_SKIP_REASONS:
            continue
        if key == "phase" and value not in _SAFE_SHUTDOWN_SCAN_PHASES:
            continue
        if key == "substage" and value not in _SAFE_SHUTDOWN_SCAN_SUBSTAGES:
            continue
        if key == "reconnect" and not isinstance(value, bool):
            continue
        if key in {
            "complete",
            "cleanup_complete",
            "ownership_scan_skipped",
            "thread_alive",
            "timed_out",
        } and not isinstance(value, bool):
            continue
        if key in {"worker_count", "run_count", "owned_turn_count"} and (
            isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647
        ):
            continue
        if key in {"processed_count", "target_count", "interrupt_candidate_count"} and (
            isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647
        ):
            continue
        if key == "budget_seconds" and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            continue
        if key == "progress_duration" and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            continue
        if key in {"process_alive", "stderr_had_output"} and not isinstance(value, bool):
            continue
        if key == "stderr_line_count" and (
            isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647
        ):
            continue
        safe_fields[key] = value
    details = " ".join(f"{key}={value}" for key, value in sorted(safe_fields.items()))
    logger.info("%s%s", event, f" {details}" if details else "")


def log_thread_started(thread_id: str, prompt: str | None = None, **fields: Any) -> None:
    del prompt
    log_event("thread.start", thread_id=thread_id, **fields)
