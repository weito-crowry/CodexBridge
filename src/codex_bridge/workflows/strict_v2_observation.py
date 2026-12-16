"""Strict v2 adapter for the shared, value-only node observation journal."""

from __future__ import annotations

import re
import sqlite3
import stat
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

from .contracts import canonical_json
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1
from .d6_execution_evidence import D6NodeObservationJournalEvidenceV1, NodeObservationReason
from .d6_node_observation import (
    _EXPECTED_OBJECTS,
    _SCHEMA,
    MAX_JOURNAL_BYTES,
    MAX_NODE_EVENTS,
    SQLITE_BUSY_TIMEOUT_MS,
    D6NodeObservationAttempt,
    _is_reparse_point,
    _is_reparse_stat,
    _JournalError,
    _sqlite_reason,
    _timestamp,
)
from .d6_node_observation_reader import (
    _V2_EVENT_COLUMNS,
    _empty_evidence,
    _normalize_sql,
    _project_rows,
    _RawJournal,
)

_DATABASE_NAME = "strict-v2-node-observations.sqlite"
_SCHEMA_VERSION = 3
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_STRICT_V2_BINDING_SCHEMA = (
    "CREATE TABLE strict_v2_binding ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
    "execution_identity_json TEXT NOT NULL CHECK(length(execution_identity_json) <= 4096)"
    ")"
)
_SCHEMA_V3 = (
    _SCHEMA[0],
    _STRICT_V2_BINDING_SCHEMA,
    *_SCHEMA[2:6],
    "CREATE TRIGGER strict_v2_binding_immutable_update BEFORE UPDATE ON strict_v2_binding "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER strict_v2_binding_immutable_delete BEFORE DELETE ON strict_v2_binding "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    *_SCHEMA[8:],
)
_EXPECTED_OBJECTS_V3 = frozenset(
    {
        *(
            (name, kind)
            for name, kind in _EXPECTED_OBJECTS
            if name
            not in {
                "root_binding",
                "journal_binding_immutable_update",
                "journal_binding_immutable_delete",
            }
        ),
        ("strict_v2_binding", "table"),
        ("strict_v2_binding_immutable_update", "trigger"),
        ("strict_v2_binding_immutable_delete", "trigger"),
    }
)
_EXPECTED_COLUMNS = {
    "journal_meta": ("singleton", "event_count"),
    "strict_v2_binding": ("singleton", "execution_identity_json"),
    "attempts": (
        "attempt_id",
        "execution_id",
        "workflow_id",
        "definition_id",
        "definition_revision",
        "binding_digest",
        "invocation_sha256",
        "created_at",
    ),
    "events": _V2_EVENT_COLUMNS,
}


def strict_v2_execution_identity(manifest: Any) -> dict[str, Any]:
    """Project only verified strict v2 manifest fields; never fabricate a graph hash."""
    return {
        "execution_kind": "strict-v2-root-v1",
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


class StrictV2NodeObservationAttempt(D6NodeObservationAttempt):
    """A v2 journal attempt using D6's normalized event writer and bounds."""

    def __init__(
        self,
        run_directory: Path,
        *,
        execution_identity: Mapping[str, Any],
        max_tasks: int,
    ) -> None:
        self.attempt_id: str | None = None
        self.disabled_reason: str | None = None
        self._connection: sqlite3.Connection | None = None
        self._database_path: Path | None = None
        self._sequence = 0
        self._max_tasks = max_tasks
        self._closed = False
        self._terminal = False
        import threading

        self._lock = threading.RLock()
        try:
            identity_json = _validated_identity_json(execution_identity)
            if identity_json is None or type(max_tasks) is not int or max_tasks < 1:
                raise _JournalError("identity_invalid")
            identity = dict(execution_identity)
            directory = self._validate_run_directory(run_directory)
            self._database_path = directory / _DATABASE_NAME
            was_present = self._validate_database_path(self._database_path)
            connection = sqlite3.connect(
                self._database_path,
                timeout=SQLITE_BUSY_TIMEOUT_MS / 1_000,
                isolation_level=None,
                check_same_thread=False,
            )
            self._connection = connection
            connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            self.attempt_id = str(uuid4())
            created_at = _timestamp()
            attempt_fields = (
                identity["run_id"],
                identity["workflow_id"],
                identity["definition_id"],
                identity["definition_revision"],
                identity["binding_digest"],
                None,
            )
            if was_present:
                self._start_attempt(attempt_fields, created_at, identity_json)
            else:
                self._initialize_journal(identity, identity_json, attempt_fields, created_at)
        except _JournalError as error:
            self.attempt_id = None
            self._disable(error.reason)
        except sqlite3.OperationalError as error:
            self.attempt_id = None
            self._disable(_sqlite_reason(error))
        except sqlite3.Error:
            self.attempt_id = None
            self._disable("database_invalid")
        except Exception:
            self.attempt_id = None
            self._disable("write_failed")

    def _initialize_journal(
        self,
        identity: dict[str, Any],
        identity_json: str,
        attempt_fields: tuple[str, str, str, int, str, None],
        created_at: str,
    ) -> None:
        connection = self._require_connection()
        mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise _JournalError("schema_invalid")
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA_V3:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            connection.execute("INSERT INTO journal_meta(singleton, event_count) VALUES (1, 1)")
            connection.execute(
                "INSERT INTO strict_v2_binding(singleton, execution_identity_json) VALUES (1, ?)",
                (identity_json,),
            )
            self._insert_attempt_and_start(connection, attempt_fields, created_at)
            if self._database_size(connection) > MAX_JOURNAL_BYTES:
                raise _JournalError("capacity_bytes")
            connection.execute("COMMIT")
            self._sequence = 1
        except Exception:
            self._rollback(connection)
            raise

    def _start_attempt(
        self,
        attempt_fields: tuple[str, str, str, int, str, None],
        created_at: str,
        identity_json: str,
    ) -> None:
        connection = self._require_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if not _validate_existing_journal(connection, identity_json):
                raise _JournalError("schema_invalid")
            meta = connection.execute(
                "SELECT event_count FROM journal_meta WHERE singleton=1"
            ).fetchone()
            if meta is None or type(meta[0]) is not int:
                raise _JournalError("schema_invalid")
            if meta[0] >= MAX_NODE_EVENTS:
                raise _JournalError("capacity_events")
            if self._database_size(connection) >= MAX_JOURNAL_BYTES:
                raise _JournalError("capacity_bytes")
            updated = connection.execute(
                "UPDATE journal_meta SET event_count=event_count+1 "
                "WHERE singleton=1 AND event_count < ?",
                (MAX_NODE_EVENTS,),
            ).rowcount
            if updated != 1:
                raise _JournalError("capacity_events")
            self._insert_attempt_and_start(connection, attempt_fields, created_at)
            if self._database_size(connection) > MAX_JOURNAL_BYTES:
                raise _JournalError("capacity_bytes")
            connection.execute("COMMIT")
            self._sequence = 1
        except Exception:
            self._rollback(connection)
            raise


def open_strict_v2_node_observation_attempt(
    run_directory: Path,
    *,
    execution_identity: Mapping[str, Any],
    max_tasks: int,
) -> StrictV2NodeObservationAttempt:
    """Start a best-effort strict-v2 attempt without changing verified run data."""
    try:
        return StrictV2NodeObservationAttempt(
            run_directory,
            execution_identity=execution_identity,
            max_tasks=max_tasks,
        )
    except Exception:
        attempt = object.__new__(StrictV2NodeObservationAttempt)
        _set_disabled_attempt(attempt, max_tasks)
        return attempt


def read_strict_v2_node_observation_journal(
    run_directory: Path,
    *,
    execution_identity: Mapping[str, Any],
    task_map: Mapping[str, tuple[str, str, dict[str, Any]]],
    loop_plan: Any,
    max_tasks: int,
) -> D6NodeObservationJournalEvidenceV1:
    """Read strict-v2 events into the common v2/D6 execution projection model."""
    identity_json = _validated_identity_json(execution_identity)
    if identity_json is None or type(max_tasks) is not int or max_tasks < 1:
        return _empty_evidence("unavailable", ("scope_unavailable",))
    database: Path | None = None
    schema_version: int | None = None
    try:
        directory = D6NodeObservationAttempt._validate_run_directory(run_directory)
        database = directory / _DATABASE_NAME
        if _is_reparse_point(database):
            return _empty_evidence("unavailable", ("journal_unsafe",))
        try:
            file_stat = database.lstat()
        except FileNotFoundError:
            return _empty_evidence("partial", ("journal_missing",))
        if _is_reparse_stat(file_stat) or not stat.S_ISREG(file_stat.st_mode):
            return _empty_evidence("unavailable", ("journal_unsafe",))
        if file_stat.st_size > MAX_JOURNAL_BYTES:
            return _empty_evidence("unavailable", ("journal_oversized",))
        connection = sqlite3.connect(
            database.as_uri() + "?mode=ro",
            uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1_000,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA query_only=ON")
            if tuple(connection.execute("PRAGMA query_only").fetchone() or ()) != (1,):
                return _empty_evidence("unavailable", ("schema_invalid",))
            connection.execute("BEGIN")
            if not _validate_existing_journal(connection, identity_json):
                return _empty_evidence("unavailable", ("root_binding_mismatch",))
            version = tuple(connection.execute("PRAGMA user_version").fetchone() or ())
            if version != (_SCHEMA_VERSION,):
                return _empty_evidence("unavailable", ("unsupported_schema",))
            schema_version = 2
            event_count_row = connection.execute(
                "SELECT event_count FROM journal_meta WHERE singleton=1"
            ).fetchone()
            event_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()
            if (
                event_count_row is None
                or event_count is None
                or type(event_count_row[0]) is not int
                or type(event_count[0]) is not int
                or event_count_row[0] != event_count[0]
                or event_count[0] > MAX_NODE_EVENTS
            ):
                return _empty_evidence("unavailable", ("schema_invalid",), schema_version=2)
            attempts = tuple(
                dict(row)
                for row in connection.execute(
                    "SELECT attempt_id, execution_id, workflow_id, definition_id, "
                    "definition_revision, binding_digest, invocation_sha256, created_at "
                    "FROM attempts ORDER BY rowid"
                )
            )
            event_columns = ", ".join(_V2_EVENT_COLUMNS)
            events = tuple(
                dict(row)
                for row in connection.execute(
                    f"SELECT rowid AS _rowid, {event_columns} FROM events ORDER BY event_id"
                )
            )
            if len(events) != event_count[0] or len(attempts) > event_count[0]:
                return _empty_evidence("unavailable", ("schema_invalid",), schema_version=2)
            orphan_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
            orphan_rowids = frozenset(
                row[1] for row in orphan_rows if row and row[0] == "events" and type(row[1]) is int
            )
            quick_check = tuple(row[0] for row in connection.execute("PRAGMA quick_check"))
            if quick_check != ("ok",):
                return _empty_evidence("unavailable", ("journal_corrupt",), schema_version=2)
            latest_event_id = max((int(row["event_id"]) for row in events), default=None)
            raw = _RawJournal(
                2,
                attempts,
                events,
                event_count[0],
                latest_event_id,
                orphan_rowids,
            )
            connection.execute("COMMIT")
        finally:
            if connection.in_transaction:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            connection.close()

        identity = dict(execution_identity)
        manifest = SimpleNamespace(run_id=identity["run_id"], max_tasks=max_tasks)
        snapshot = SimpleNamespace(context=SimpleNamespace(manifest=manifest))
        scope = SimpleNamespace(
            execution_id=identity["run_id"],
            workflow_id=identity["workflow_id"],
            definition_id=identity["definition_id"],
            definition_revision=identity["definition_revision"],
            execution_identity=identity,
            task_map=dict(task_map),
            loop_plan=loop_plan,
        )
        return _project_rows(
            cast(D6VerifiedPinnedSnapshotV1, snapshot),
            raw,
            {identity["run_id"]: scope},
        )
    except sqlite3.OperationalError as error:
        return _empty_evidence(
            "unavailable", (_reader_sqlite_reason(error),), schema_version=schema_version
        )
    except sqlite3.DatabaseError:
        return _empty_evidence("unavailable", ("journal_corrupt",), schema_version=schema_version)
    except (OSError, RuntimeError):
        return _empty_evidence("unavailable", ("scope_unavailable",), schema_version=schema_version)
    except (sqlite3.Error, TypeError, ValueError):
        return _empty_evidence("unavailable", ("journal_corrupt",), schema_version=schema_version)
    except Exception:
        return _empty_evidence("unavailable", ("journal_corrupt",), schema_version=schema_version)


def _validate_existing_journal(
    connection: sqlite3.Connection,
    expected_identity_json: str,
) -> bool:
    try:
        version = tuple(connection.execute("PRAGMA user_version").fetchone() or ())
        mode = tuple(connection.execute("PRAGMA journal_mode").fetchone() or ())
        if version != (_SCHEMA_VERSION,) or mode is None or str(mode[0]).lower() != "delete":
            return False
        objects = {
            (str(row[0]), str(row[1])): row[2]
            for row in connection.execute("SELECT name, type, sql FROM sqlite_master")
            if not str(row[0]).startswith("sqlite_")
        }
        expected_sql = {_object_key(statement): statement for statement in _SCHEMA_V3}
        if set(objects) != _EXPECTED_OBJECTS_V3 or set(expected_sql) != _EXPECTED_OBJECTS_V3:
            return False
        if any(
            _normalize_sql(objects[key]) != _normalize_sql(expected_sql[key])
            for key in _EXPECTED_OBJECTS_V3
        ):
            return False
        for table, columns in _EXPECTED_COLUMNS.items():
            actual = tuple(str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})"))
            if actual != columns:
                return False
        identity_rows = tuple(
            connection.execute("SELECT singleton, execution_identity_json FROM strict_v2_binding")
        )
        return len(identity_rows) == 1 and tuple(identity_rows[0]) == (1, expected_identity_json)
    except sqlite3.Error:
        return False


def _reader_sqlite_reason(error: sqlite3.OperationalError) -> NodeObservationReason:
    message = str(error).lower()
    if "busy" in message or "locked" in message:
        return "journal_busy"
    if "not a database" in message or "malformed" in message:
        return "journal_corrupt"
    if any(
        marker in message
        for marker in ("unable to open", "disk i/o", "readonly", "interrupted", "i/o error")
    ):
        return "scope_unavailable"
    return "schema_invalid"


def _validated_identity_json(identity: Mapping[str, Any]) -> str | None:
    keys = {
        "execution_kind",
        "run_id",
        "workflow_id",
        "definition_id",
        "definition_revision",
        "request_digest",
        "source_sha256",
        "contract_sha256",
        "binding_digest",
        "normalized_input_sha256",
    }
    if (
        not isinstance(identity, Mapping)
        or set(identity) != keys
        or identity.get("execution_kind") != "strict-v2-root-v1"
        or any(
            type(identity.get(name)) is not str
            or not identity[name]
            or len(identity[name]) > 256
            or "\x00" in identity[name]
            for name in ("run_id", "workflow_id", "definition_id")
        )
        or type(identity.get("definition_revision")) is not int
        or identity["definition_revision"] < 1
        or any(
            type(identity.get(name)) is not str or _SHA256.fullmatch(identity[name]) is None
            for name in (
                "request_digest",
                "source_sha256",
                "contract_sha256",
                "binding_digest",
                "normalized_input_sha256",
            )
        )
    ):
        return None
    try:
        encoded = canonical_json(dict(identity))
        return encoded if len(encoded.encode("utf-8")) <= 4_096 else None
    except Exception:
        return None


def _object_key(statement: str) -> tuple[str, str]:
    match = re.match(r"^CREATE\s+(TABLE|INDEX|TRIGGER)\s+([a-z_][a-z0-9_]*)\b", statement, re.I)
    if match is None:
        raise ValueError("schema is invalid")
    return match.group(2), match.group(1).lower()


def _set_disabled_attempt(attempt: StrictV2NodeObservationAttempt, max_tasks: int) -> None:
    import threading

    attempt.attempt_id = None
    attempt.disabled_reason = "write_failed"
    attempt._connection = None
    attempt._database_path = None
    attempt._sequence = 0
    attempt._max_tasks = max_tasks if type(max_tasks) is int and max_tasks > 0 else 1
    attempt._closed = False
    attempt._terminal = False
    attempt._lock = threading.RLock()


__all__ = [
    "StrictV2NodeObservationAttempt",
    "open_strict_v2_node_observation_attempt",
    "read_strict_v2_node_observation_journal",
    "strict_v2_execution_identity",
]
