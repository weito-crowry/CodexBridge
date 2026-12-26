"""Bounded, value-free, run-local Workflow diagnostics."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import stat
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contracts import canonical_json, parse_strict_json

MAX_DIAGNOSTICS = 1_000
MAX_RETURNED_DIAGNOSTICS = 20
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_DIAGNOSTIC_BYTES = 4_096
SQLITE_BUSY_TIMEOUT_MS = 250
_DATABASE_NAME = "workflow-diagnostics.sqlite"
_SCHEMA = (
    "CREATE TABLE journal_identity ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
    "execution_identity_json TEXT NOT NULL CHECK(length(execution_identity_json) <= 4096)"
    ")",
    "CREATE TABLE diagnostics ("
    "event_id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe_key TEXT NOT NULL UNIQUE, "
    "diagnostic_json TEXT NOT NULL CHECK(length(diagnostic_json) <= 4096)"
    ")",
    "CREATE TRIGGER identity_immutable_update BEFORE UPDATE ON journal_identity "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER identity_immutable_delete BEFORE DELETE ON journal_identity "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER diagnostics_append_only_update BEFORE UPDATE ON diagnostics "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER diagnostics_append_only_delete BEFORE DELETE ON diagnostics "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
)
_EXPECTED_OBJECTS = frozenset(
    {
        ("journal_identity", "table"),
        ("diagnostics", "table"),
        ("identity_immutable_update", "trigger"),
        ("identity_immutable_delete", "trigger"),
        ("diagnostics_append_only_update", "trigger"),
        ("diagnostics_append_only_delete", "trigger"),
    }
)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_ATTRIBUTE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
_POINTER = re.compile(r"[A-Za-z0-9_~./-]{1,512}\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_STAGES = frozenset(
    {
        "request_preparation",
        "provider_preparation",
        "http_preflight",
        "agent_response_validation",
        "workflow_task",
        "workflow_output",
        "execution_checkpoint",
    }
)
_REASON_CODES = frozenset(
    {
        "binding_evaluation_failed",
        "text_binding_type",
        "json_binding_type",
        "preflight_failed",
        "unauthorized",
        "invalid_request",
        "unsupported_operation",
        "unsupported_option",
        "unsupported_target",
        "request_too_large",
        "invalid_json",
        "schema_mismatch",
        "additional_properties_removed",
        "output_too_large",
        "strict_operation_invalid",
        "strict_variable_invalid",
        "strict_variable_missing",
        "strict_execution_uncertain",
        "workflow_output_invalid",
        "workflow_task_failed",
        "observation_unavailable",
    }
)
_VALIDATOR_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "const",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "maxItems",
        "maxLength",
        "maxProperties",
        "maximum",
        "minItems",
        "minLength",
        "minProperties",
        "minimum",
        "multipleOf",
        "pattern",
        "propertyNames",
        "required",
        "type",
        "uniqueItems",
    }
)
_DIAGNOSTIC_FIELDS = frozenset(
    {
        "stage",
        "reason_code",
        "node_pointer",
        "execution_id",
        "workflow_id",
        "task_name",
        "binding_name",
        "failure_phase",
        "iteration_vector",
        "attempt_id",
        "source",
        "cause_id",
        "agent_thread_id",
        "agent_turn_id",
        "validator_keyword",
        "instance_path",
        "schema_path",
        "missing_attributes",
        "extra_attributes",
        "expected_type",
        "actual_type",
        "occurred_at",
    }
)


def append_workflow_diagnostic(
    run_directory: Path,
    execution_identity: Mapping[str, Any],
    diagnostic: Mapping[str, Any],
) -> bool:
    """Append one allowlisted diagnostic; failures never affect Workflow results."""
    safe_identity = _identity_json(execution_identity)
    safe_diagnostic = _normalize_diagnostic(diagnostic)
    if safe_identity is None or safe_diagnostic is None:
        return False
    try:
        directory = _validate_run_directory(run_directory)
        database = directory / _DATABASE_NAME
        if _is_reparse_point(database):
            return False
        existed = database.exists()
        connection = sqlite3.connect(
            database,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1_000,
            isolation_level=None,
        )
        try:
            connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA synchronous=FULL")
            mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
            if mode is None or str(mode[0]).lower() != "delete":
                return False
            if existed:
                if not _validate_database(connection, safe_identity):
                    return False
            else:
                connection.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version=1")
                connection.execute(
                    "INSERT INTO journal_identity(singleton, execution_identity_json) "
                    "VALUES (1, ?)",
                    (safe_identity,),
                )
                connection.execute("COMMIT")
            if database.stat().st_size >= MAX_JOURNAL_BYTES:
                return False
            event_count = connection.execute("SELECT COUNT(*) FROM diagnostics").fetchone()
            if event_count is None or type(event_count[0]) is not int:
                return False
            if event_count[0] >= MAX_DIAGNOSTICS:
                return False
            encoded = canonical_json(safe_diagnostic)
            if len(encoded.encode("utf-8")) > MAX_DIAGNOSTIC_BYTES:
                return False
            dedupe_payload = dict(safe_diagnostic)
            dedupe_payload.pop("occurred_at", None)
            dedupe_key = hashlib.sha256(canonical_json(dedupe_payload).encode("utf-8")).hexdigest()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO diagnostics(dedupe_key, diagnostic_json) VALUES (?, ?)",
                (dedupe_key, encoded),
            )
            connection.execute("COMMIT")
            return True
        except Exception:
            _rollback(connection)
            return False
        finally:
            connection.close()
    except Exception:
        return False


def read_workflow_diagnostics(
    run_directory: Path,
    execution_identity: Mapping[str, Any],
    *,
    limit: int = MAX_RETURNED_DIAGNOSTICS,
) -> dict[str, Any]:
    """Read a bounded diagnostic page from the exact verified run identity."""
    safe_identity = _identity_json(execution_identity)
    if (
        safe_identity is None
        or type(limit) is not int
        or not 1 <= limit <= MAX_RETURNED_DIAGNOSTICS
    ):
        return _unavailable("identity_invalid")
    try:
        directory = _validate_run_directory(run_directory)
        database = directory / _DATABASE_NAME
        if _is_reparse_point(database):
            return _unavailable("journal_unsafe")
        if not database.exists():
            return _unavailable("journal_missing")
        if not stat.S_ISREG(database.stat().st_mode):
            return _unavailable("journal_unsafe")
        if database.stat().st_size > MAX_JOURNAL_BYTES:
            return _unavailable("journal_oversized")
        connection = sqlite3.connect(
            database.as_uri() + "?mode=ro",
            uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1_000,
            isolation_level=None,
        )
        try:
            connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA query_only=ON")
            if connection.execute("PRAGMA query_only").fetchone() != (1,):
                return _unavailable("schema_invalid")
            if not _validate_database(connection, safe_identity):
                return _unavailable("root_binding_mismatch")
            check = connection.execute("PRAGMA quick_check").fetchone()
            if check is None or check[0] != "ok":
                return _unavailable("journal_corrupt")
            rows = connection.execute(
                "SELECT diagnostic_json FROM diagnostics ORDER BY event_id LIMIT ?",
                (limit + 1,),
            ).fetchall()
            truncated = len(rows) > limit
            rows = rows[:limit]
            diagnostics: list[dict[str, Any]] = []
            for row in rows:
                if len(row) != 1 or type(row[0]) is not str:
                    return _unavailable("schema_invalid")
                try:
                    raw = parse_strict_json(row[0])
                except Exception:
                    return _unavailable("journal_corrupt")
                safe = _normalize_diagnostic(raw, preserve_time=True)
                if safe is None or canonical_json(safe) != row[0]:
                    return _unavailable("journal_corrupt")
                diagnostics.append(safe)
            return {
                "coverage": "available",
                "coverage_reason": None,
                "diagnostics": diagnostics,
                "truncated": truncated,
            }
        finally:
            connection.close()
    except Exception:
        return _unavailable("journal_corrupt")


def _identity_json(identity: Mapping[str, Any]) -> str | None:
    common = {
        "execution_kind",
        "run_id",
        "workflow_id",
        "definition_id",
        "definition_revision",
        "binding_digest",
    }
    optional = {
        "request_digest",
        "source_sha256",
        "contract_sha256",
        "canonical_sha256",
        "normalized_input_sha256",
        "root_request_digest",
        "graph_sha256",
    }
    execution_kind = identity.get("execution_kind") if isinstance(identity, Mapping) else None
    variant_required = (
        {"request_digest"}
        if execution_kind == "strict-v2-root-v1"
        else {"root_request_digest", "graph_sha256"}
        if execution_kind == "d6-root-v1"
        else set()
    )
    if (
        not isinstance(identity, Mapping)
        or set(identity) - common - optional
        or not common <= set(identity)
        or not variant_required <= set(identity)
        or type(identity.get("execution_kind")) is not str
        or identity["execution_kind"] not in {"strict-v2-root-v1", "d6-root-v1"}
        or any(not _is_id(identity.get(key)) for key in ("run_id", "workflow_id", "definition_id"))
        or type(identity.get("definition_revision")) is not int
        or identity["definition_revision"] < 1
        or not _is_sha256(identity.get("binding_digest"))
        or any(
            not _is_sha256(identity[key])
            for key in variant_required | (set(optional) & set(identity))
            if key in identity
        )
    ):
        return None
    try:
        encoded = canonical_json(dict(identity))
        return encoded if len(encoded.encode("utf-8")) <= 4_096 else None
    except Exception:
        return None


def _normalize_diagnostic(
    value: object,
    *,
    preserve_time: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    stage = value.get("stage")
    reason = value.get("reason_code")
    if type(stage) is not str or stage not in _STAGES:
        return None
    if type(reason) is not str or reason not in _REASON_CODES:
        return None
    result: dict[str, Any] = {"stage": stage, "reason_code": reason}
    for key in (
        "node_pointer",
        "execution_id",
        "workflow_id",
        "task_name",
        "binding_name",
        "source",
        "attempt_id",
        "agent_thread_id",
        "agent_turn_id",
    ):
        item = value.get(key)
        if item is None:
            continue
        if type(item) is not str or not _safe_text(item, 512):
            return None
        if key == "node_pointer" and (not item.startswith("/") or _POINTER.fullmatch(item) is None):
            return None
        if key in {"execution_id", "workflow_id"} and not _is_id(item):
            return None
        if key == "binding_name" and _ATTRIBUTE.fullmatch(item) is None:
            return None
        if key == "attempt_id" and not _is_id(item):
            return None
        if key in {"agent_thread_id", "agent_turn_id"} and not _is_id(item):
            return None
        result[key] = item
    source = result.get("source")
    if source is not None and source not in {
        "interpreter",
        "agent_request",
        "agent_preflight",
        "agent_response",
        "workflow_output",
    }:
        result.pop("source", None)
    vector = value.get("iteration_vector")
    if vector is not None:
        if (
            type(vector) is not list
            or len(vector) > 64
            or any(type(index) is not int or not 0 <= index <= 1_000_000 for index in vector)
        ):
            return None
        result["iteration_vector"] = list(vector)
    cause = value.get("cause_id")
    if cause is not None:
        if type(cause) is not int or cause < 1:
            return None
        result["cause_id"] = cause
    keyword = value.get("validator_keyword")
    if keyword is not None:
        if type(keyword) is not str or keyword not in _VALIDATOR_KEYWORDS:
            return None
        result["validator_keyword"] = keyword
    failure_phase = value.get("failure_phase")
    if failure_phase is not None:
        if type(failure_phase) is not str or failure_phase not in {
            "input",
            "preparation",
            "operation",
            "nested",
            "frame",
            "output",
            "export",
        }:
            return None
        result["failure_phase"] = failure_phase
    for key in ("instance_path", "schema_path"):
        path = value.get(key)
        if path is not None:
            if (
                type(path) is not str
                or len(path) > 512
                or (path != "" and not _safe_text(path, 512))
            ):
                return None
            result[key] = path
    for key in ("missing_attributes", "extra_attributes"):
        attributes = value.get(key)
        if attributes is not None:
            if (
                type(attributes) is not list
                or len(attributes) > 32
                or any(
                    type(name) is not str or _ATTRIBUTE.fullmatch(name) is None
                    for name in attributes
                )
            ):
                return None
            result[key] = sorted(set(attributes))
    for key in ("expected_type", "actual_type"):
        item = value.get(key)
        if item is not None:
            if type(item) is not str or not _valid_type_summary(item):
                return None
            result[key] = item
    occurred_at = value.get("occurred_at") if preserve_time else None
    if occurred_at is not None:
        if type(occurred_at) is not str or not _safe_text(occurred_at, 40):
            return None
        result["occurred_at"] = occurred_at
    else:
        result["occurred_at"] = (
            datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
    if set(value) - _DIAGNOSTIC_FIELDS - {"private_value"}:
        # Unknown fields are ignored; caller payloads never pass through verbatim.
        pass
    return result


def _validate_database(connection: sqlite3.Connection, expected_identity: str) -> bool:
    try:
        version = connection.execute("PRAGMA user_version").fetchone()
        mode = connection.execute("PRAGMA journal_mode").fetchone()
        if version != (1,) or mode is None or str(mode[0]).lower() != "delete":
            return False
        rows = tuple(
            (str(row[0]), str(row[1]))
            for row in connection.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            )
        )
        if frozenset(rows) != _EXPECTED_OBJECTS:
            return False
        identity_rows = tuple(
            connection.execute("SELECT singleton, execution_identity_json FROM journal_identity")
        )
        return (
            len(identity_rows) == 1
            and identity_rows[0][0] == 1
            and identity_rows[0][1] == expected_identity
        )
    except sqlite3.Error:
        return False


def _validate_run_directory(path: Path) -> Path:
    directory = Path(path)
    file_stat = directory.lstat()
    if stat.S_ISLNK(file_stat.st_mode) or not stat.S_ISDIR(file_stat.st_mode):
        raise OSError("run directory is unsafe")
    if _is_reparse_stat(file_stat):
        raise OSError("run directory is unsafe")
    return directory


def _is_reparse_point(path: Path) -> bool:
    try:
        file_stat = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(file_stat.st_mode) or _is_reparse_stat(file_stat)


def _is_reparse_stat(file_stat: Any) -> bool:
    attributes = getattr(file_stat, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _safe_text(value: str, limit: int) -> bool:
    return (
        bool(value)
        and len(value.encode("utf-8", errors="strict")) <= limit
        and all(ord(char) >= 0x20 and ord(char) != 0x7F for char in value)
    )


def _valid_type_summary(value: str) -> bool:
    supported = {"null", "boolean", "integer", "number", "string", "array", "object"}
    parts = value.split("|")
    return bool(parts) and len(parts) <= len(supported) and all(part in supported for part in parts)


def _is_id(value: object) -> bool:
    return type(value) is str and _ID.fullmatch(value) is not None


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _unavailable(reason: str) -> dict[str, Any]:
    return {
        "coverage": "unavailable",
        "coverage_reason": reason,
        "diagnostics": [],
        "truncated": False,
    }


def workflow_diagnostic_sink(
    run_directory: Path,
    execution_identity: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    """Build a best-effort writer that adds only its fixed, allowlisted context."""
    fixed_context = {} if context is None else dict(context)

    def append(diagnostic: Mapping[str, Any]) -> None:
        try:
            value = dict(diagnostic)
            value.update(fixed_context)
            append_workflow_diagnostic(run_directory, execution_identity, value)
        except Exception:
            return

    return append


def d6_workflow_diagnostic_identity(manifest: Any) -> dict[str, Any]:
    """Use the verified v3 run binding shared by D6 writer and read paths."""
    return {
        "execution_kind": "d6-root-v1",
        "run_id": manifest.run_id,
        "workflow_id": manifest.workflow_id,
        "definition_id": manifest.definition_id,
        "definition_revision": manifest.definition_revision,
        "root_request_digest": manifest.request_digest,
        "binding_digest": manifest.binding_digest,
        "graph_sha256": manifest.graph_sha256,
    }


__all__ = [
    "append_workflow_diagnostic",
    "d6_workflow_diagnostic_identity",
    "read_workflow_diagnostics",
    "workflow_diagnostic_sink",
]
