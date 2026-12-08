"""Best-effort append-only D6 native node observation journal."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .contracts import canonical_json
from .interpreter import _InterpreterEvent

MAX_NODE_EVENTS = 60_000
MAX_JOURNAL_BYTES = 24 * 1024 * 1024
MAX_EVENT_JSON_BYTES = 1_024
MAX_NODE_POINTER_BYTES = 2_048
MAX_VECTOR_ITEMS = 64
MAX_ITERATION_VALUE = 1_000_000
MAX_TASK_ORDINAL = 1_000_000
SQLITE_BUSY_TIMEOUT_MS = 250
SCHEMA_VERSION = 1

_DATABASE_NAME = "d6-node-observations.sqlite"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_ATTEMPT_KINDS = frozenset({"attempt_started", "attempt_returned", "attempt_raised"})
_TASK_KINDS = frozenset({"task_started", "task_completed", "task_failed"})
_EVENT_KINDS = _ATTEMPT_KINDS | _TASK_KINDS
_OPERATIONS = frozenset({"call", "do", "for", "set", "switch"})
_FAILURE_PHASES = frozenset({"input", "operation", "output", "export"})
_EXPECTED_OBJECTS = {
    ("journal_meta", "table"),
    ("root_binding", "table"),
    ("attempts", "table"),
    ("events", "table"),
    ("idx_attempts_execution_id", "index"),
    ("idx_events_attempt_sequence", "index"),
    ("journal_binding_immutable_update", "trigger"),
    ("journal_binding_immutable_delete", "trigger"),
    ("attempts_append_only_update", "trigger"),
    ("attempts_append_only_delete", "trigger"),
    ("events_append_only_update", "trigger"),
    ("events_append_only_delete", "trigger"),
}

_SCHEMA = (
    "CREATE TABLE journal_meta ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
    "event_count INTEGER NOT NULL CHECK(event_count >= 0)"
    ")",
    "CREATE TABLE root_binding ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
    "root_run_id TEXT NOT NULL, root_workflow_id TEXT NOT NULL, "
    "request_digest TEXT NOT NULL, graph_sha256 TEXT NOT NULL"
    ")",
    "CREATE TABLE attempts ("
    "attempt_id TEXT PRIMARY KEY, execution_id TEXT NOT NULL, workflow_id TEXT NOT NULL, "
    "definition_id TEXT NOT NULL, definition_revision INTEGER NOT NULL, "
    "binding_digest TEXT NOT NULL, invocation_sha256 TEXT NULL, created_at TEXT NOT NULL"
    ")",
    "CREATE TABLE events ("
    "event_id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL, "
    "sequence INTEGER NOT NULL CHECK(sequence >= 1), kind TEXT NOT NULL, "
    "node_pointer TEXT NULL, iteration_vector_json TEXT NULL, task_ordinal INTEGER NULL, "
    "operation TEXT NULL, failure_phase TEXT NULL, observed_at TEXT NOT NULL, "
    "UNIQUE(attempt_id, sequence), "
    "FOREIGN KEY(attempt_id) REFERENCES attempts(attempt_id), "
    "CHECK(kind IN ('attempt_started','attempt_returned','attempt_raised',"
    "'task_started','task_completed','task_failed')), "
    "CHECK(node_pointer IS NULL OR length(node_pointer) BETWEEN 1 AND 2048), "
    "CHECK(iteration_vector_json IS NULL OR length(iteration_vector_json) <= 1024), "
    "CHECK(task_ordinal IS NULL OR task_ordinal BETWEEN 1 AND 1000000), "
    "CHECK(operation IS NULL OR operation IN ('call','do','for','set','switch')), "
    "CHECK(failure_phase IS NULL OR failure_phase IN ('input','operation','output','export'))"
    ")",
    "CREATE INDEX idx_attempts_execution_id ON attempts(execution_id)",
    "CREATE INDEX idx_events_attempt_sequence ON events(attempt_id, sequence)",
    "CREATE TRIGGER journal_binding_immutable_update BEFORE UPDATE ON root_binding "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER journal_binding_immutable_delete BEFORE DELETE ON root_binding "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER attempts_append_only_update BEFORE UPDATE ON attempts "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER attempts_append_only_delete BEFORE DELETE ON attempts "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER events_append_only_update BEFORE UPDATE ON events "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER events_append_only_delete BEFORE DELETE ON events "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
)


class D6NodeObservationAttempt:
    """One root- or child-workflow entry into the native Interpreter."""

    def __init__(
        self,
        run_directory: Path,
        *,
        root_run_id: str,
        root_workflow_id: str,
        request_digest: str,
        graph_sha256: str,
        execution_identity: Mapping[str, Any],
        invocation_sha256: str | None,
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
        self._lock = threading.RLock()

        try:
            attempt_fields = self._validate_context(
                root_run_id=root_run_id,
                root_workflow_id=root_workflow_id,
                request_digest=request_digest,
                graph_sha256=graph_sha256,
                execution_identity=execution_identity,
                invocation_sha256=invocation_sha256,
                max_tasks=max_tasks,
            )
            validated_directory = self._validate_run_directory(run_directory)
            self._database_path = validated_directory / _DATABASE_NAME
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
            if was_present:
                self._validate_existing_journal(
                    root_run_id,
                    root_workflow_id,
                    request_digest,
                    graph_sha256,
                )
                self._start_existing_attempt(attempt_fields, created_at)
            else:
                self._initialize_new_journal(
                    root_run_id,
                    root_workflow_id,
                    request_digest,
                    graph_sha256,
                    attempt_fields,
                    created_at,
                )
        except _JournalError as error:
            self._disable(error.reason)
        except sqlite3.OperationalError as error:
            self._disable(_sqlite_reason(error))
        except sqlite3.Error:
            self._disable("database_invalid")
        except (OSError, RuntimeError, TypeError, ValueError):
            self._disable("write_failed")
        except Exception:
            self._disable("write_failed")

    def observe(self, event: _InterpreterEvent) -> None:
        """Append a task lifecycle event without allowing journal failures to escape."""
        if self.disabled_reason is not None or self._closed or self._terminal:
            return
        if not isinstance(event, _InterpreterEvent):
            self._disable("event_invalid")
            return
        if event.event_type not in _TASK_KINDS:
            return
        try:
            fields = self._task_event_fields(event)
        except _JournalError as error:
            self._disable(error.reason)
            return
        except Exception:
            self._disable("event_invalid")
            return
        self._append_event("task_" + event.event_type.removeprefix("task_"), *fields)

    def attempt_returned(self) -> None:
        self._append_event("attempt_returned", None, None, None, None, None)

    def attempt_raised(self) -> None:
        self._append_event("attempt_raised", None, None, None, None, None)

    def close(self) -> None:
        """Close the sidecar connection; no terminal marker is inferred on close."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            connection = self._connection
            self._connection = None
            if connection is None:
                return
            try:
                connection.close()
            except sqlite3.Error:
                self._set_disabled_reason("close_failed")
            except Exception:
                self._set_disabled_reason("close_failed")

    def _append_event(
        self,
        kind: str,
        node_pointer: str | None,
        iteration_vector_json: str | None,
        task_ordinal: int | None,
        operation: str | None,
        failure_phase: str | None,
    ) -> None:
        if self.disabled_reason is not None or self._closed or self._terminal:
            return
        with self._lock:
            connection = self._connection
            attempt_id = self.attempt_id
            if connection is None or attempt_id is None or self.disabled_reason is not None:
                return
            next_sequence = self._sequence + 1
            observed_at = _timestamp()
            try:
                connection.execute("BEGIN IMMEDIATE")
                meta = connection.execute(
                    "SELECT event_count FROM journal_meta WHERE singleton=1"
                ).fetchone()
                if meta is None or type(meta[0]) is not int:
                    raise _JournalError("schema_invalid")
                if meta[0] >= MAX_NODE_EVENTS:
                    raise _JournalError("capacity_events")
                if self._database_size(connection) >= MAX_JOURNAL_BYTES:
                    raise _JournalError("capacity_bytes")
                connection.execute(
                    "INSERT INTO events (attempt_id, sequence, kind, node_pointer, "
                    "iteration_vector_json, task_ordinal, operation, failure_phase, observed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        attempt_id,
                        next_sequence,
                        kind,
                        node_pointer,
                        iteration_vector_json,
                        task_ordinal,
                        operation,
                        failure_phase,
                        observed_at,
                    ),
                )
                updated = connection.execute(
                    "UPDATE journal_meta SET event_count=event_count+1 "
                    "WHERE singleton=1 AND event_count < ?",
                    (MAX_NODE_EVENTS,),
                ).rowcount
                if updated != 1:
                    raise _JournalError("capacity_events")
                if self._database_size(connection) > MAX_JOURNAL_BYTES:
                    raise _JournalError("capacity_bytes")
                connection.execute("COMMIT")
                self._sequence = next_sequence
                if kind in {"attempt_returned", "attempt_raised"}:
                    self._terminal = True
            except _JournalError as error:
                self._rollback(connection)
                self._disable(error.reason)
            except sqlite3.OperationalError as error:
                self._rollback(connection)
                self._disable(_sqlite_reason(error))
            except sqlite3.Error:
                self._rollback(connection)
                self._disable("write_failed")
            except Exception:
                self._rollback(connection)
                self._disable("write_failed")

    def _task_event_fields(
        self,
        event: _InterpreterEvent,
    ) -> tuple[str, str | None, int | None, str | None, str | None]:
        if not isinstance(event, _InterpreterEvent) or event.event_type not in _TASK_KINDS:
            raise _JournalError("event_invalid")
        pointer = event.node_id
        if not isinstance(pointer, str) or not self._valid_bounded_text(
            pointer,
            MAX_NODE_POINTER_BYTES,
        ):
            raise _JournalError("event_invalid")
        operation = event.operation
        if operation is not None and operation not in _OPERATIONS:
            raise _JournalError("event_invalid")
        failure_phase = event.failure_phase
        if event.event_type == "task_failed":
            if failure_phase is not None and failure_phase not in _FAILURE_PHASES:
                raise _JournalError("event_invalid")
        elif failure_phase is not None:
            raise _JournalError("event_invalid")

        iteration_vector_json: str | None = None
        vector = event.iteration_vector
        if vector is not None:
            if (
                type(vector) is not tuple
                or len(vector) > MAX_VECTOR_ITEMS
                or any(
                    type(value) is not int
                    or value < 0
                    or value >= self._max_tasks
                    or value > MAX_ITERATION_VALUE
                    for value in vector
                )
            ):
                raise _JournalError("event_invalid")
            iteration_vector_json = canonical_json(list(vector))
            if len(iteration_vector_json.encode("utf-8")) > MAX_EVENT_JSON_BYTES:
                raise _JournalError("event_too_large")

        task_ordinal = event.task_ordinal
        if task_ordinal is not None and (
            type(task_ordinal) is not int
            or not 1 <= task_ordinal <= min(self._max_tasks, MAX_TASK_ORDINAL)
        ):
            raise _JournalError("event_invalid")
        return pointer, iteration_vector_json, task_ordinal, operation, failure_phase

    def _initialize_new_journal(
        self,
        root_run_id: str,
        root_workflow_id: str,
        request_digest: str,
        graph_sha256: str,
        attempt_fields: tuple[str, str, str, int, str, str | None],
        created_at: str,
    ) -> None:
        connection = self._require_connection()
        mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise _JournalError("schema_invalid")
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            connection.execute("INSERT INTO journal_meta(singleton, event_count) VALUES (1, 1)")
            connection.execute(
                "INSERT INTO root_binding(singleton, root_run_id, root_workflow_id, "
                "request_digest, graph_sha256) VALUES (1, ?, ?, ?, ?)",
                (root_run_id, root_workflow_id, request_digest, graph_sha256),
            )
            self._insert_attempt_and_start(connection, attempt_fields, created_at)
            if self._database_size(connection) > MAX_JOURNAL_BYTES:
                raise _JournalError("capacity_bytes")
            connection.execute("COMMIT")
            self._sequence = 1
        except Exception:
            self._rollback(connection)
            raise

    def _start_existing_attempt(
        self,
        attempt_fields: tuple[str, str, str, int, str, str | None],
        created_at: str,
    ) -> None:
        connection = self._require_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            meta = connection.execute(
                "SELECT event_count FROM journal_meta WHERE singleton=1"
            ).fetchone()
            if meta is None or type(meta[0]) is not int:
                raise _JournalError("schema_invalid")
            if meta[0] >= MAX_NODE_EVENTS:
                raise _JournalError("capacity_events")
            if self._database_size(connection) >= MAX_JOURNAL_BYTES:
                raise _JournalError("capacity_bytes")
            connection.execute(
                "UPDATE journal_meta SET event_count=event_count+1 "
                "WHERE singleton=1 AND event_count < ?",
                (MAX_NODE_EVENTS,),
            )
            self._insert_attempt_and_start(connection, attempt_fields, created_at)
            if self._database_size(connection) > MAX_JOURNAL_BYTES:
                raise _JournalError("capacity_bytes")
            connection.execute("COMMIT")
            self._sequence = 1
        except Exception:
            self._rollback(connection)
            raise

    def _insert_attempt_and_start(
        self,
        connection: sqlite3.Connection,
        attempt_fields: tuple[str, str, str, int, str, str | None],
        created_at: str,
    ) -> None:
        attempt_id = self.attempt_id
        if attempt_id is None:
            raise _JournalError("identity_invalid")
        execution_id, workflow_id, definition_id, revision, binding_digest, invocation_sha256 = (
            attempt_fields
        )
        connection.execute(
            "INSERT INTO attempts (attempt_id, execution_id, workflow_id, definition_id, "
            "definition_revision, binding_digest, invocation_sha256, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                attempt_id,
                execution_id,
                workflow_id,
                definition_id,
                revision,
                binding_digest,
                invocation_sha256,
                created_at,
            ),
        )
        connection.execute(
            "INSERT INTO events (attempt_id, sequence, kind, observed_at) "
            "VALUES (?, 1, 'attempt_started', ?)",
            (attempt_id, created_at),
        )

    def _validate_existing_journal(
        self,
        root_run_id: str,
        root_workflow_id: str,
        request_digest: str,
        graph_sha256: str,
    ) -> None:
        connection = self._require_connection()
        mode = connection.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise _JournalError("schema_invalid")
        check_row = connection.execute("PRAGMA quick_check").fetchone()
        if check_row is None or check_row[0] != "ok":
            raise _JournalError("database_invalid")
        user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        objects = {
            (str(row[0]), str(row[1]))
            for row in connection.execute(
                "SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
        }
        if user_version != SCHEMA_VERSION or objects != _EXPECTED_OBJECTS:
            raise _JournalError("schema_invalid")
        expected_columns = {
            "journal_meta": ["singleton", "event_count"],
            "root_binding": [
                "singleton",
                "root_run_id",
                "root_workflow_id",
                "request_digest",
                "graph_sha256",
            ],
            "attempts": [
                "attempt_id",
                "execution_id",
                "workflow_id",
                "definition_id",
                "definition_revision",
                "binding_digest",
                "invocation_sha256",
                "created_at",
            ],
            "events": [
                "event_id",
                "attempt_id",
                "sequence",
                "kind",
                "node_pointer",
                "iteration_vector_json",
                "task_ordinal",
                "operation",
                "failure_phase",
                "observed_at",
            ],
        }
        for table, columns in expected_columns.items():
            actual = [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]
            if actual != columns:
                raise _JournalError("schema_invalid")
        binding = connection.execute(
            "SELECT root_run_id, root_workflow_id, request_digest, graph_sha256 "
            "FROM root_binding WHERE singleton=1"
        ).fetchall()
        if binding != [(root_run_id, root_workflow_id, request_digest, graph_sha256)]:
            raise _JournalError("root_binding_mismatch")
        meta = connection.execute(
            "SELECT event_count FROM journal_meta WHERE singleton=1"
        ).fetchall()
        if len(meta) != 1 or type(meta[0][0]) is not int:
            raise _JournalError("schema_invalid")
        actual_count = int(connection.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        attempt_count = int(connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0])
        if meta[0][0] != actual_count or attempt_count > actual_count:
            raise _JournalError("database_invalid")
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchone()
        if foreign_key_errors is not None:
            raise _JournalError("database_invalid")

    def _validate_context(
        self,
        *,
        root_run_id: str,
        root_workflow_id: str,
        request_digest: str,
        graph_sha256: str,
        execution_identity: Mapping[str, Any],
        invocation_sha256: str | None,
        max_tasks: int,
    ) -> tuple[str, str, str, int, str, str | None]:
        if (
            not self._valid_identifier(root_run_id)
            or not self._valid_identifier(root_workflow_id)
            or not self._is_sha256(request_digest)
            or not self._is_sha256(graph_sha256)
            or type(max_tasks) is not int
            or max_tasks < 1
            or not isinstance(execution_identity, Mapping)
        ):
            raise _JournalError("identity_invalid")
        execution_kind = execution_identity.get("execution_kind")
        execution_id = execution_identity.get("run_id")
        workflow_id = execution_identity.get("workflow_id")
        definition_id = execution_identity.get("definition_id")
        revision = execution_identity.get("definition_revision")
        binding_digest = execution_identity.get("binding_digest")
        if (
            not isinstance(execution_id, str)
            or not self._valid_identifier(execution_id)
            or not isinstance(workflow_id, str)
            or not self._valid_identifier(workflow_id)
            or not isinstance(definition_id, str)
            or not self._valid_identifier(definition_id)
            or type(revision) is not int
            or revision < 1
            or not isinstance(binding_digest, str)
            or not self._is_sha256(binding_digest)
        ):
            raise _JournalError("identity_invalid")
        if execution_kind == "d6-root-v1":
            if (
                execution_id != root_run_id
                or workflow_id != root_workflow_id
                or execution_identity.get("root_request_digest") != request_digest
                or execution_identity.get("graph_sha256") != graph_sha256
                or invocation_sha256 is not None
            ):
                raise _JournalError("identity_invalid")
        elif execution_kind == "d6-child-v1":
            if (
                execution_identity.get("root_run_id") != root_run_id
                or execution_identity.get("root_workflow_id") != root_workflow_id
                or execution_identity.get("root_request_digest") != request_digest
                or execution_identity.get("graph_sha256") != graph_sha256
                or not self._is_sha256(invocation_sha256)
                or execution_identity.get("child_invocation_sha256") != invocation_sha256
                or execution_id == root_run_id
            ):
                raise _JournalError("identity_invalid")
        else:
            raise _JournalError("identity_invalid")
        return (
            execution_id,
            workflow_id,
            definition_id,
            revision,
            binding_digest,
            invocation_sha256,
        )

    @staticmethod
    def _validate_run_directory(run_directory: Path) -> Path:
        path = Path(run_directory)
        if not path.is_absolute() or _is_reparse_point(path):
            raise _JournalError("run_dir_invalid")
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise _JournalError("run_dir_invalid") from None
        if not resolved.is_dir():
            raise _JournalError("run_dir_invalid")
        return resolved

    @staticmethod
    def _validate_database_path(database_path: Path) -> bool:
        try:
            file_stat = database_path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            raise _JournalError("journal_path_unsafe") from None
        if _is_reparse_stat(file_stat) or not stat.S_ISREG(file_stat.st_mode):
            raise _JournalError("journal_path_unsafe")
        if file_stat.st_size == 0:
            raise _JournalError("database_invalid")
        return True

    @staticmethod
    def _valid_identifier(value: object) -> bool:
        return type(value) is str and bool(value) and len(value) <= 256 and "\x00" not in value

    @staticmethod
    def _valid_bounded_text(value: object, limit: int) -> bool:
        if type(value) is not str or not value or "\x00" in value:
            return False
        try:
            return len(value.encode("utf-8", errors="strict")) <= limit
        except UnicodeEncodeError:
            return False

    @staticmethod
    def _is_sha256(value: object) -> bool:
        return type(value) is str and _SHA256.fullmatch(value) is not None

    def _require_connection(self) -> sqlite3.Connection:
        connection = self._connection
        if connection is None:
            raise _JournalError("write_failed")
        return connection

    @staticmethod
    def _database_size(connection: sqlite3.Connection) -> int:
        pages = connection.execute("PRAGMA page_count").fetchone()
        page_size = connection.execute("PRAGMA page_size").fetchone()
        if pages is None or page_size is None:
            raise _JournalError("database_invalid")
        return int(pages[0]) * int(page_size[0])

    @staticmethod
    def _rollback(connection: sqlite3.Connection) -> None:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _disable(self, reason: str) -> None:
        self._set_disabled_reason(reason)
        with self._lock:
            connection = self._connection
            self._connection = None
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
                except Exception:
                    pass

    def _set_disabled_reason(self, reason: str) -> None:
        if self.disabled_reason is None:
            self.disabled_reason = reason


class _JournalError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _is_reparse_stat(file_stat: os.stat_result) -> bool:
    if stat.S_ISLNK(file_stat.st_mode):
        return True
    reparse_attribute = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attributes = getattr(file_stat, "st_file_attributes", 0)
    return bool(attributes & reparse_attribute)


def _is_reparse_point(path: Path) -> bool:
    try:
        return _is_reparse_stat(path.lstat())
    except FileNotFoundError:
        return False


def _sqlite_reason(error: sqlite3.OperationalError) -> str:
    message = str(error).lower()
    if "locked" in message or "busy" in message:
        return "journal_busy"
    return "write_failed"


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def open_d6_node_observation_attempt(
    run_directory: Path,
    *,
    root_run_id: str,
    root_workflow_id: str,
    request_digest: str,
    graph_sha256: str,
    execution_identity: Mapping[str, Any],
    invocation_sha256: str | None,
    max_tasks: int,
) -> D6NodeObservationAttempt:
    """Start a best-effort attempt; invalid or unavailable journals remain disabled."""
    try:
        return D6NodeObservationAttempt(
            run_directory,
            root_run_id=root_run_id,
            root_workflow_id=root_workflow_id,
            request_digest=request_digest,
            graph_sha256=graph_sha256,
            execution_identity=execution_identity,
            invocation_sha256=invocation_sha256,
            max_tasks=max_tasks,
        )
    except Exception:
        attempt = object.__new__(D6NodeObservationAttempt)
        attempt.attempt_id = None
        attempt.disabled_reason = "write_failed"
        attempt._connection = None
        attempt._database_path = None
        attempt._sequence = 0
        attempt._max_tasks = max_tasks if type(max_tasks) is int else 1
        attempt._closed = False
        attempt._terminal = False
        attempt._lock = threading.RLock()
        return attempt


__all__ = ["D6NodeObservationAttempt", "open_d6_node_observation_attempt"]
