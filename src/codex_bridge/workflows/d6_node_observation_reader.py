"""Read-only projection of the private D6 node observation sidecar."""

from __future__ import annotations

import re
import sqlite3
import stat
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from .contracts import canonical_json, parse_strict_json
from .d6_child_snapshot import D6VerifiedPinnedSnapshotV1
from .d6_execution_evidence import (
    D6ExecutionIdentityV1,
    D6NodeExecutionIdentityV1,
    D6NodeObservationAttemptV1,
    D6NodeObservationEventV1,
    D6NodeObservationJournalEvidenceV1,
    D6NodeObservationJournalSummaryV1,
    NodeObservationAttemptState,
    NodeObservationReason,
)
from .d6_node_observation import (
    _DATABASE_NAME,
    _EXPECTED_OBJECTS,
    _SCHEMA,
    MAX_EVENT_JSON_BYTES,
    MAX_ITERATION_VALUE,
    MAX_JOURNAL_BYTES,
    MAX_NODE_EVENTS,
    MAX_TASK_ORDINAL,
    MAX_VECTOR_ITEMS,
    SQLITE_BUSY_TIMEOUT_MS,
    D6NodeObservationAttempt,
    _is_reparse_stat,
    _JournalError,
    _validate_d6_node_observation_event,
)
from .interpreter import _InterpreterEvent

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_CREATE_OBJECT = re.compile(r"^CREATE\s+(TABLE|INDEX|TRIGGER)\s+([a-z_][a-z0-9_]*)\b", re.I)
_V1_EVENT_COLUMNS = (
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
)
_V2_EVENT_COLUMNS = (
    *_V1_EVENT_COLUMNS,
    "branch_class",
    "case_index",
    "target_node_pointer",
    "loop_mode",
    "control_kind",
    "target_loop_pointer",
    "termination",
    "propagated",
)
_COMMON_COLUMNS = {
    "journal_meta": ("singleton", "event_count"),
    "root_binding": (
        "singleton",
        "root_run_id",
        "root_workflow_id",
        "request_digest",
        "graph_sha256",
    ),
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
}
_V1_SCHEMA = (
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
_ATTEMPT_KINDS = frozenset({"attempt_started", "attempt_returned", "attempt_raised"})
_TASK_END_KINDS = frozenset({"task_completed", "task_failed", "task_controlled"})
_REASONS = (
    "journal_missing",
    "unsupported_schema",
    "journal_unsafe",
    "journal_busy",
    "journal_oversized",
    "journal_corrupt",
    "schema_invalid",
    "root_binding_mismatch",
    "scope_unavailable",
    "unverified_scope",
    "invalid_attempt",
    "orphan_event",
    "marker_missing",
    "schema1_loop_coverage_missing",
)


class _ReaderError(ValueError):
    def __init__(self, reason: NodeObservationReason, *, schema_version: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.schema_version = schema_version


@dataclass(frozen=True, slots=True)
class _LoopContext:
    mode: str
    enclosing_loop_pointers: tuple[str, ...]


def read_d6_node_observation_journal_v1(
    snapshot: D6VerifiedPinnedSnapshotV1,
    children: Sequence[Any],
) -> D6NodeObservationJournalEvidenceV1:
    """Read one verified root run's schema 1/2 journal without opening it for writes."""
    schema_version: int | None = None
    try:
        if type(snapshot) is not D6VerifiedPinnedSnapshotV1:
            raise _ReaderError("scope_unavailable")
        run_directory = D6NodeObservationAttempt._validate_run_directory(snapshot.directory.parent)
        database = run_directory / _DATABASE_NAME
        _validate_related_files(database)
        if not D6NodeObservationAttempt._validate_database_path(database):
            return _empty_evidence("partial", ("journal_missing",))
        try:
            size = database.lstat().st_size
        except OSError:
            raise _ReaderError("journal_unsafe") from None
        if size > MAX_JOURNAL_BYTES:
            raise _ReaderError("journal_oversized")
        raw = _read_database(database, snapshot)
        schema_version = raw.schema_version
        scopes = _verified_scopes(snapshot, children)
        return _project_rows(snapshot, raw, scopes)
    except _ReaderError as error:
        return _empty_evidence(
            "unavailable",
            (error.reason,),
            schema_version=(
                error.schema_version if error.schema_version is not None else schema_version
            ),
        )
    except _JournalError as error:
        reason: NodeObservationReason = (
            "journal_unsafe"
            if error.reason in {"run_dir_invalid", "journal_path_unsafe"}
            else "journal_corrupt"
        )
        return _empty_evidence("unavailable", (reason,), schema_version=schema_version)
    except sqlite3.OperationalError as error:
        return _empty_evidence(
            "unavailable",
            (_sqlite_reason(error),),
            schema_version=schema_version,
        )
    except (sqlite3.Error, OSError, RuntimeError, TypeError, ValueError):
        return _empty_evidence("unavailable", ("journal_corrupt",), schema_version=schema_version)
    except Exception:
        return _empty_evidence("unavailable", ("schema_invalid",), schema_version=schema_version)


def _validate_related_files(database: Path) -> None:
    related: dict[str, Path | None] = {}
    for suffix in ("-journal", "-wal", "-shm"):
        path = database.with_name(database.name + suffix)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            related[suffix] = None
            continue
        except OSError:
            raise _ReaderError("journal_unsafe") from None
        if _is_reparse_stat(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise _ReaderError("journal_unsafe")
        if metadata.st_size > MAX_JOURNAL_BYTES:
            raise _ReaderError("journal_oversized")
        related[suffix] = path
    if related["-journal"] is not None:
        # A hot rollback journal could require recovery. Never ask SQLite to repair it.
        raise _ReaderError("journal_corrupt")
    if related["-wal"] is not None and related["-shm"] is None:
        raise _ReaderError("journal_busy")


class _RawJournal:
    __slots__ = (
        "schema_version",
        "attempts",
        "events",
        "event_count",
        "latest_event_id",
        "orphan_rowids",
    )

    def __init__(
        self,
        schema_version: int,
        attempts: tuple[dict[str, object], ...],
        events: tuple[dict[str, object], ...],
        event_count: int,
        latest_event_id: int | None,
        orphan_rowids: frozenset[int],
    ) -> None:
        self.schema_version = schema_version
        self.attempts = attempts
        self.events = events
        self.event_count = event_count
        self.latest_event_id = latest_event_id
        self.orphan_rowids = orphan_rowids


def _read_database(database: Path, snapshot: D6VerifiedPinnedSnapshotV1) -> _RawJournal:
    try:
        connection = sqlite3.connect(
            database.as_uri() + "?mode=ro",
            uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1_000,
            isolation_level=None,
        )
    except sqlite3.OperationalError as error:
        raise _ReaderError(_sqlite_reason(error)) from None
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA query_only=ON")
        query_only = connection.execute("PRAGMA query_only").fetchone()
        if query_only is None or query_only[0] != 1:
            raise _ReaderError("schema_invalid")
        connection.execute("BEGIN")
        version_row = connection.execute("PRAGMA user_version").fetchone()
        if version_row is None or type(version_row[0]) is not int:
            raise _ReaderError("schema_invalid")
        version = version_row[0]
        if version not in {1, 2}:
            raise _ReaderError("unsupported_schema", schema_version=version)
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
        if journal_mode is None or str(journal_mode[0]).lower() != "delete":
            raise _ReaderError("schema_invalid", schema_version=version)
        _validate_database_schema(connection, version)
        _validate_root_binding(connection, snapshot, version)
        event_count = _read_event_count(connection)
        if event_count > MAX_NODE_EVENTS:
            raise _ReaderError("journal_oversized", schema_version=version)
        attempt_rows = tuple(
            dict(row)
            for row in connection.execute(
                "SELECT attempt_id, execution_id, workflow_id, definition_id, "
                "definition_revision, binding_digest, invocation_sha256, created_at "
                "FROM attempts ORDER BY rowid"
            )
        )
        event_columns = _V1_EVENT_COLUMNS if version == 1 else _V2_EVENT_COLUMNS
        column_sql = ", ".join(event_columns)
        event_rows = tuple(
            dict(row)
            for row in connection.execute(
                f"SELECT rowid AS _rowid, {column_sql} FROM events ORDER BY event_id"
            )
        )
        if len(event_rows) != event_count or len(attempt_rows) > event_count:
            raise _ReaderError("schema_invalid", schema_version=version)
        foreign_key_rows = tuple(connection.execute("PRAGMA foreign_key_check"))
        orphan_rowids: set[int] = set()
        for row in foreign_key_rows:
            if len(row) < 4 or row[0] != "events" or type(row[1]) is not int:
                raise _ReaderError("schema_invalid", schema_version=version)
            orphan_rowids.add(row[1])
        quick_check = tuple(row[0] for row in connection.execute("PRAGMA quick_check"))
        if quick_check != ("ok",):
            raise _ReaderError("journal_corrupt", schema_version=version)
        event_ids: list[int] = []
        for row in event_rows:
            value = row.get("event_id")
            if type(value) is not int or value < 0:
                raise _ReaderError("schema_invalid", schema_version=version)
            event_ids.append(value)
        if any(left >= right for left, right in zip(event_ids, event_ids[1:], strict=False)):
            raise _ReaderError("schema_invalid", schema_version=version)
        latest_event_id = event_ids[-1] if event_ids else None
        connection.execute("COMMIT")
        return _RawJournal(
            version,
            attempt_rows,
            event_rows,
            event_count,
            latest_event_id,
            frozenset(orphan_rowids),
        )
    except _ReaderError:
        _rollback(connection)
        raise
    except sqlite3.OperationalError as error:
        _rollback(connection)
        raise _ReaderError(_sqlite_reason(error)) from None
    except sqlite3.DatabaseError:
        _rollback(connection)
        raise _ReaderError("journal_corrupt") from None
    except Exception:
        _rollback(connection)
        raise
    finally:
        connection.close()


def _validate_database_schema(connection: sqlite3.Connection, version: int) -> None:
    schema = _V1_SCHEMA if version == 1 else _SCHEMA
    expected_sql = _schema_sql(schema)
    objects = {
        (str(row[0]), str(row[1])): row[2]
        for row in connection.execute("SELECT name, type, sql FROM sqlite_master")
        if not str(row[0]).startswith("sqlite_")
    }
    if set(objects) != _EXPECTED_OBJECTS or set(expected_sql) != _EXPECTED_OBJECTS:
        raise _ReaderError("schema_invalid", schema_version=version)
    if any(
        _normalize_sql(objects[key]) != _normalize_sql(expected_sql[key])
        for key in _EXPECTED_OBJECTS
    ):
        raise _ReaderError("schema_invalid", schema_version=version)
    expected_columns = dict(_COMMON_COLUMNS)
    expected_columns["events"] = _V1_EVENT_COLUMNS if version == 1 else _V2_EVENT_COLUMNS
    for table, columns in expected_columns.items():
        actual = tuple(str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})"))
        if actual != columns:
            raise _ReaderError("schema_invalid", schema_version=version)


def _schema_sql(schema: Sequence[str]) -> dict[tuple[str, str], str]:
    result: dict[tuple[str, str], str] = {}
    for statement in schema:
        match = _CREATE_OBJECT.match(statement)
        if match is None:
            raise _ReaderError("schema_invalid")
        object_type, name = match.groups()
        result[(name, object_type.lower())] = statement
    return result


def _normalize_sql(sql: object) -> str:
    if type(sql) is not str:
        return ""
    return re.sub(r"[\s`\"\[\]]+", " ", sql.strip().rstrip(";")).strip().lower()


def _validate_root_binding(
    connection: sqlite3.Connection,
    snapshot: D6VerifiedPinnedSnapshotV1,
    schema_version: int,
) -> None:
    manifest = snapshot.context.manifest
    rows = tuple(
        connection.execute(
            "SELECT singleton, root_run_id, root_workflow_id, request_digest, graph_sha256 "
            "FROM root_binding"
        )
    )
    expected = (
        1,
        manifest.run_id,
        manifest.workflow_id,
        manifest.request_digest,
        manifest.graph_sha256,
    )
    if len(rows) != 1 or tuple(rows[0]) != expected:
        raise _ReaderError("root_binding_mismatch", schema_version=schema_version)


def _read_event_count(connection: sqlite3.Connection) -> int:
    rows = tuple(connection.execute("SELECT singleton, event_count FROM journal_meta"))
    if len(rows) != 1 or rows[0][0] != 1 or type(rows[0][1]) is not int:
        raise _ReaderError("schema_invalid")
    actual = int(connection.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    if rows[0][1] != actual:
        raise _ReaderError("schema_invalid")
    return actual


def _verified_scopes(
    snapshot: D6VerifiedPinnedSnapshotV1,
    children: Sequence[Any],
) -> dict[str, Any]:
    try:
        from .d6_checkpoint_evidence import _checkpoint_scopes

        by_workflow = _checkpoint_scopes(snapshot, children)
        scopes = {scope.execution_id: scope for scope in by_workflow.values()}
        if len(scopes) != len(by_workflow):
            raise _ReaderError("scope_unavailable")
        manifest = snapshot.context.manifest
        if manifest.run_id not in scopes:
            raise _ReaderError("scope_unavailable")
        return scopes
    except _ReaderError:
        raise
    except Exception:
        raise _ReaderError("scope_unavailable") from None


def _project_rows(
    snapshot: D6VerifiedPinnedSnapshotV1,
    raw: _RawJournal,
    scopes: dict[str, Any],
) -> D6NodeObservationJournalEvidenceV1:
    reasons: set[NodeObservationReason] = set()
    if raw.schema_version == 1:
        reasons.add("schema1_loop_coverage_missing")
    attempt_by_id: dict[str, tuple[dict[str, object], Any]] = {}
    unverified_attempt_ids: set[str] = set()
    accepted_attempts: list[D6NodeObservationAttemptV1] = []
    for row in raw.attempts:
        attempt_id = row.get("attempt_id")
        execution_id = row.get("execution_id")
        if (
            type(attempt_id) is not str
            or not _is_canonical_uuid(attempt_id)
            or type(execution_id) is not str
        ):
            reasons.add("invalid_attempt")
            continue
        scope = scopes.get(execution_id)
        if scope is None:
            reasons.add("unverified_scope")
            unverified_attempt_ids.add(attempt_id)
            continue
        if not _attempt_matches_scope(row, scope):
            reasons.add("invalid_attempt")
            continue
        if not _valid_timestamp(row.get("created_at")):
            reasons.add("invalid_attempt")
            continue
        if attempt_id in attempt_by_id:
            reasons.add("invalid_attempt")
            continue
        attempt_by_id[attempt_id] = (row, scope)

    events_by_attempt: dict[str, list[dict[str, object]]] = defaultdict(list)
    retry_from_event_id: int | None = None
    for row in raw.events:
        attempt_id = row.get("attempt_id")
        rowid = row.get("_rowid")
        event_id = row.get("event_id")
        if (
            attempt_id in unverified_attempt_ids
            and type(event_id) is int
            and event_id >= 0
            and type(rowid) is int
            and rowid not in raw.orphan_rowids
        ):
            retry_from_event_id = (
                event_id if retry_from_event_id is None else min(retry_from_event_id, event_id)
            )
        if (
            type(attempt_id) is not str
            or type(rowid) is not int
            or rowid in raw.orphan_rowids
            or attempt_id not in attempt_by_id
        ):
            reasons.add("orphan_event")
            continue
        events_by_attempt[attempt_id].append(row)

    accepted_events: list[D6NodeObservationEventV1] = []
    accepted_attempt_ids: set[str] = set()
    open_attempt_count = 0
    for attempt_id, (attempt_row, scope) in attempt_by_id.items():
        rows = events_by_attempt.get(attempt_id, [])
        try:
            attempts, events, is_open, missing_markers = _validate_attempt(
                snapshot,
                raw.schema_version,
                attempt_id,
                attempt_row,
                rows,
                scope,
            )
        except _ReaderError:
            reasons.add("invalid_attempt")
            continue
        accepted_attempt_ids.add(attempt_id)
        accepted_attempts.extend(attempts)
        accepted_events.extend(events)
        if is_open:
            open_attempt_count += 1
            reasons.add("marker_missing")
        if missing_markers:
            reasons.add("marker_missing")

    accepted_attempts.sort(key=lambda item: (item.created_at, item.attempt_id))
    accepted_events.sort(key=lambda item: item.event_id)
    accepted_event_count = len(accepted_events)
    excluded_attempt_count = len(raw.attempts) - len(accepted_attempt_ids)
    excluded_event_count = raw.event_count - accepted_event_count
    if excluded_attempt_count < 0 or excluded_event_count < 0:
        return _empty_evidence(
            "unavailable",
            ("schema_invalid",),
            schema_version=raw.schema_version,
            observed_attempt_count=len(raw.attempts),
            observed_event_count=raw.event_count,
            latest_event_id=raw.latest_event_id,
        )
    summary = D6NodeObservationJournalSummaryV1(
        schema_version=raw.schema_version,
        coverage="partial",
        reason_codes=tuple(reason for reason in _REASONS if reason in reasons),
        observed_attempt_count=len(raw.attempts),
        accepted_attempt_count=len(accepted_attempt_ids),
        excluded_attempt_count=excluded_attempt_count,
        observed_event_count=raw.event_count,
        accepted_event_count=accepted_event_count,
        excluded_event_count=excluded_event_count,
        open_attempt_count=open_attempt_count,
        latest_event_id=raw.latest_event_id,
        retry_from_event_id=retry_from_event_id,
    )
    return D6NodeObservationJournalEvidenceV1(
        summary=summary,
        attempts=tuple(accepted_attempts),
        events=tuple(accepted_events),
    )


def _attempt_matches_scope(row: dict[str, object], scope: Any) -> bool:
    identity = scope.execution_identity
    expected_invocation = identity.get("child_invocation_sha256")
    return (
        row.get("execution_id") == scope.execution_id
        and row.get("workflow_id") == scope.workflow_id
        and row.get("definition_id") == scope.definition_id
        and type(row.get("definition_revision")) is int
        and row.get("definition_revision") == scope.definition_revision
        and row.get("binding_digest") == identity.get("binding_digest")
        and row.get("invocation_sha256") == expected_invocation
    )


def _validate_attempt(
    snapshot: D6VerifiedPinnedSnapshotV1,
    schema_version: int,
    attempt_id: str,
    attempt_row: dict[str, object],
    rows: list[dict[str, object]],
    scope: Any,
) -> tuple[
    tuple[D6NodeObservationAttemptV1, ...],
    tuple[D6NodeObservationEventV1, ...],
    bool,
    bool,
]:
    if not rows:
        raise _ReaderError("invalid_attempt")
    expected_sequences = list(range(1, len(rows) + 1))
    sequences = [row.get("sequence") for row in rows]
    if sequences != expected_sequences:
        raise _ReaderError("invalid_attempt")
    if rows[0].get("kind") != "attempt_started":
        raise _ReaderError("invalid_attempt")
    if rows[0].get("observed_at") != attempt_row.get("created_at"):
        raise _ReaderError("invalid_attempt")
    if not _is_marker_shape(rows[0], schema_version):
        raise _ReaderError("invalid_attempt")
    terminal_indices = [
        index
        for index, row in enumerate(rows)
        if row.get("kind") in {"attempt_returned", "attempt_raised"}
    ]
    if len(terminal_indices) > 1 or (terminal_indices and terminal_indices[0] != len(rows) - 1):
        raise _ReaderError("invalid_attempt")
    if any(not _valid_timestamp(row.get("observed_at")) for row in rows):
        raise _ReaderError("invalid_attempt")

    manifest = snapshot.context.manifest
    identity = D6ExecutionIdentityV1(
        root_run_id=manifest.run_id,
        workflow_id=scope.workflow_id,
        execution_id=scope.execution_id,
        definition_id=scope.definition_id,
        definition_revision=scope.definition_revision,
    )
    projected: list[D6NodeObservationEventV1] = []
    typed_rows: list[tuple[dict[str, object], _InterpreterEvent, tuple[int, ...] | None]] = []
    task_enclosing_loops, loop_map = _scope_maps(scope)
    for row in rows:
        kind = row.get("kind")
        if type(kind) is not str:
            raise _ReaderError("invalid_attempt")
        if kind in _ATTEMPT_KINDS:
            if not _is_marker_shape(row, schema_version):
                raise _ReaderError("invalid_attempt")
            typed_rows.append((row, _InterpreterEvent(kind), None))
            projected.append(
                D6NodeObservationEventV1(
                    event_id=_exact_int(row.get("event_id"), minimum=0),
                    attempt_id=attempt_id,
                    sequence=_exact_int(row.get("sequence"), minimum=1),
                    kind=kind,
                    observed_at=str(row["observed_at"]),
                    node_identity=None,
                    task_ordinal=None,
                    operation=None,
                    failure_phase=None,
                    branch_class=None,
                    case_index=None,
                    target_node_pointer=None,
                    loop_mode=None,
                    control_kind=None,
                    target_loop_pointer=None,
                    termination=None,
                    propagated=None,
                )
            )
            continue
        vector = _parse_vector(row.get("iteration_vector_json"))
        event = _event_from_row(row, schema_version, vector)
        try:
            _validate_d6_node_observation_event(event, max_tasks=manifest.max_tasks)
        except Exception:
            raise _ReaderError("invalid_attempt") from None
        node_identity = D6NodeExecutionIdentityV1(
            root_run_id=manifest.run_id,
            execution_id=scope.execution_id,
            workflow_id=scope.workflow_id,
            definition_id=scope.definition_id,
            definition_revision=scope.definition_revision,
            node_pointer=event.node_id or "",
            iteration_vector=vector or (),
        )
        _validate_event_location(
            scope,
            event,
            node_identity.iteration_vector,
            task_enclosing_loops,
            loop_map,
        )
        typed_rows.append((row, event, node_identity.iteration_vector))
        projected.append(
            D6NodeObservationEventV1(
                event_id=_exact_int(row.get("event_id"), minimum=0),
                attempt_id=attempt_id,
                sequence=_exact_int(row.get("sequence"), minimum=1),
                kind=kind,
                observed_at=str(row["observed_at"]),
                node_identity=node_identity,
                task_ordinal=event.task_ordinal,
                operation=event.operation,
                failure_phase=event.failure_phase,
                branch_class=event.branch_class,
                case_index=event.case_index,
                target_node_pointer=event.target_node_pointer,
                loop_mode=event.loop_mode,
                control_kind=event.control_kind,
                target_loop_pointer=event.target_loop_pointer,
                termination=event.termination,
                propagated=event.propagated,
            )
        )
    _validate_lifecycle(scope, typed_rows, task_enclosing_loops, loop_map)
    last_sequence = sequences[-1]
    if type(last_sequence) is not int:
        raise _ReaderError("invalid_attempt")
    is_open = not terminal_indices
    missing_markers = _has_open_occurrences(typed_rows)
    state: NodeObservationAttemptState = (
        "open"
        if is_open
        else "observed_returned"
        if rows[-1].get("kind") == "attempt_returned"
        else "observed_raised"
    )
    attempt = D6NodeObservationAttemptV1(
        attempt_id=attempt_id,
        identity=identity,
        created_at=str(attempt_row["created_at"]),
        state=state,
        last_sequence=last_sequence,
        event_count=len(rows),
    )
    return (attempt,), tuple(projected), is_open, missing_markers


def _event_from_row(
    row: dict[str, object],
    schema_version: int,
    vector: tuple[int, ...],
) -> _InterpreterEvent:
    propagated_value = row.get("propagated") if schema_version == 2 else None
    if propagated_value is None:
        propagated = None
    elif type(propagated_value) is int and propagated_value in {0, 1}:
        propagated = bool(propagated_value)
    else:
        raise _ReaderError("invalid_attempt")
    return _InterpreterEvent(
        cast_str(row.get("kind")),
        node_id=cast_str(row.get("node_pointer")),
        operation=cast_str_or_none(row.get("operation")),
        failure_phase=cast_str_or_none(row.get("failure_phase")),
        iteration_vector=vector,
        task_ordinal=cast_int_or_none(row.get("task_ordinal")),
        branch_class=cast_str_or_none(row.get("branch_class")),
        case_index=cast_int_or_none(row.get("case_index")),
        target_node_pointer=cast_str_or_none(row.get("target_node_pointer")),
        loop_mode=cast_str_or_none(row.get("loop_mode")),
        control_kind=cast_str_or_none(row.get("control_kind")),
        target_loop_pointer=cast_str_or_none(row.get("target_loop_pointer")),
        termination=cast_str_or_none(row.get("termination")),
        propagated=propagated,
    )


def _validate_event_location(
    scope: Any,
    event: _InterpreterEvent,
    vector: tuple[int, ...],
    task_enclosing: dict[str, tuple[str, ...]],
    loop_map: dict[str, _LoopContext],
) -> None:
    node_pointer = event.node_id
    if type(node_pointer) is not str:
        raise _ReaderError("invalid_attempt")
    task = scope.task_map.get(node_pointer)
    task_enclosing_loops = task_enclosing.get(node_pointer)
    if task is None or task_enclosing_loops is None or event.operation != task[1]:
        raise _ReaderError("invalid_attempt")
    kind = event.event_type
    if kind in {
        "task_started",
        "task_completed",
        "task_failed",
        "task_controlled",
        "branch_selected",
    }:
        if len(vector) != len(task_enclosing_loops):
            raise _ReaderError("invalid_attempt")
    elif kind in {"iteration_started", "iteration_completed", "iteration_controlled"}:
        loop = loop_map.get(node_pointer)
        if (
            loop is None
            or event.loop_mode != loop.mode
            or len(vector) != len(loop.enclosing_loop_pointers) + 1
        ):
            raise _ReaderError("invalid_attempt")
        if kind == "iteration_controlled":
            _validate_control_target(
                event,
                loop.enclosing_loop_pointers,
                node_pointer,
                allow_self=True,
            )
    elif kind == "loop_terminated":
        loop = loop_map.get(node_pointer)
        if loop is None or event.loop_mode != loop.mode:
            raise _ReaderError("invalid_attempt")
        if len(vector) != len(loop.enclosing_loop_pointers):
            raise _ReaderError("invalid_attempt")
        if event.termination == "break":
            if event.target_loop_pointer != node_pointer:
                raise _ReaderError("invalid_attempt")
        elif event.termination == "control_propagated":
            _validate_control_target(event, loop.enclosing_loop_pointers, node_pointer)
    else:
        raise _ReaderError("invalid_attempt")
    if kind == "branch_selected":
        if event.case_index is not None:
            switch_cases = task[2].get("switch")
            if (
                event.operation != "switch"
                or type(switch_cases) is not list
                or not 0 <= event.case_index < len(switch_cases)
            ):
                raise _ReaderError("invalid_attempt")
        if event.branch_class == "jump":
            target = event.target_node_pointer
            if target is None or target not in scope.task_map:
                raise _ReaderError("invalid_attempt")
            if _static_scope_pointer(target) != _static_scope_pointer(node_pointer):
                raise _ReaderError("invalid_attempt")
        elif event.target_node_pointer is not None:
            raise _ReaderError("invalid_attempt")
    if kind == "task_controlled":
        _validate_control_target(event, task_enclosing_loops, node_pointer)


def _validate_control_target(
    event: _InterpreterEvent,
    enclosing_loops: Sequence[str],
    node_pointer: str,
    *,
    allow_self: bool = False,
) -> None:
    target = event.target_loop_pointer
    if target == node_pointer and allow_self:
        if event.propagated is not False:
            raise _ReaderError("invalid_attempt")
        return
    if target not in enclosing_loops:
        raise _ReaderError("invalid_attempt")
    if event.propagated is not True and event.event_type == "iteration_controlled":
        raise _ReaderError("invalid_attempt")


def _scope_maps(scope: Any) -> tuple[dict[str, tuple[str, ...]], dict[str, _LoopContext]]:
    loops = {
        item.node_pointer: _LoopContext(item.mode, tuple(item.enclosing_loop_pointers))
        for item in scope.loop_plan.loops
    }
    for node_pointer, task in scope.task_map.items():
        if task[1] == "for" and node_pointer not in loops:
            loops[node_pointer] = _LoopContext(
                "for",
                _enclosing_loop_pointers(node_pointer, loops),
            )
    task_enclosing = {
        node_pointer: _enclosing_loop_pointers(node_pointer, loops)
        for node_pointer in scope.task_map
    }
    return task_enclosing, loops


def _enclosing_loop_pointers(
    node_pointer: str,
    loops: dict[str, _LoopContext],
) -> tuple[str, ...]:
    ancestors = [
        loop_pointer for loop_pointer in loops if node_pointer.startswith(f"{loop_pointer}/do/")
    ]
    return tuple(sorted(ancestors, key=len))


def _validate_lifecycle(
    scope: Any,
    rows: Sequence[tuple[dict[str, object], _InterpreterEvent, tuple[int, ...] | None]],
    task_enclosing: dict[str, tuple[str, ...]],
    loop_map: dict[str, _LoopContext],
) -> None:
    started_tasks: dict[int, tuple[str, tuple[int, ...], str]] = {}
    task_end: dict[int, str] = {}
    branch_seen: set[int] = set()
    iteration_starts: set[tuple[int, str, tuple[int, ...]]] = set()
    iteration_ends: set[tuple[int, str, tuple[int, ...]]] = set()
    loop_terminations: set[tuple[int, str, tuple[int, ...]]] = set()
    highest_ordinal = 0
    for _row, event, vector in rows:
        kind = event.event_type
        if kind in _ATTEMPT_KINDS:
            continue
        ordinal = event.task_ordinal
        pointer = event.node_id
        if ordinal is None or pointer is None or vector is None:
            raise _ReaderError("invalid_attempt")
        if kind == "task_started":
            if ordinal <= highest_ordinal or ordinal in started_tasks:
                raise _ReaderError("invalid_attempt")
            highest_ordinal = ordinal
            started_tasks[ordinal] = (pointer, vector, event.operation or "")
            continue
        if kind in {"task_completed", "task_failed", "task_controlled"}:
            start = started_tasks.get(ordinal)
            if start != (pointer, vector, event.operation or "") or ordinal in task_end:
                raise _ReaderError("invalid_attempt")
            task_end[ordinal] = kind
            continue
        if kind == "branch_selected":
            if (
                ordinal not in started_tasks
                or task_end.get(ordinal) != "task_completed"
                or started_tasks[ordinal] != (pointer, vector, event.operation or "")
                or ordinal in branch_seen
            ):
                raise _ReaderError("invalid_attempt")
            branch_seen.add(ordinal)
            continue
        loop = loop_map.get(pointer)
        if loop is None or ordinal not in started_tasks:
            raise _ReaderError("invalid_attempt")
        outer_vector = (
            vector[:-1]
            if kind
            in {
                "iteration_started",
                "iteration_completed",
                "iteration_controlled",
            }
            else vector
        )
        if started_tasks[ordinal] != (pointer, outer_vector, event.operation or ""):
            raise _ReaderError("invalid_attempt")
        if kind == "iteration_started":
            key = (ordinal, pointer, vector)
            if key in iteration_starts:
                raise _ReaderError("invalid_attempt")
            iteration_starts.add(key)
        elif kind in {"iteration_completed", "iteration_controlled"}:
            key = (ordinal, pointer, vector)
            if key not in iteration_starts or key in iteration_ends:
                raise _ReaderError("invalid_attempt")
            iteration_ends.add(key)
        elif kind == "loop_terminated":
            key = (ordinal, pointer, vector)
            if key in loop_terminations:
                raise _ReaderError("invalid_attempt")
            loop_terminations.add(key)


def _has_open_occurrences(
    rows: Sequence[tuple[dict[str, object], _InterpreterEvent, tuple[int, ...] | None]],
) -> bool:
    started: set[int] = set()
    ended: set[int] = set()
    iterations: set[tuple[int, str, tuple[int, ...]]] = set()
    iteration_ends: set[tuple[int, str, tuple[int, ...]]] = set()
    for _row, event, vector in rows:
        ordinal = event.task_ordinal
        pointer = event.node_id
        if ordinal is None or pointer is None:
            continue
        if event.event_type == "task_started":
            started.add(ordinal)
        elif event.event_type in _TASK_END_KINDS:
            ended.add(ordinal)
        elif event.event_type == "iteration_started" and vector is not None:
            iterations.add((ordinal, pointer, vector))
        elif event.event_type in {"iteration_completed", "iteration_controlled"} and vector:
            iteration_ends.add((ordinal, pointer, vector))
    return bool(started - ended or iterations - iteration_ends)


def _parse_vector(value: object) -> tuple[int, ...]:
    if type(value) is not str or len(value.encode("utf-8", errors="strict")) > MAX_EVENT_JSON_BYTES:
        raise _ReaderError("invalid_attempt")
    try:
        parsed = parse_strict_json(value)
    except Exception:
        raise _ReaderError("invalid_attempt") from None
    if (
        type(parsed) is not list
        or len(parsed) > MAX_VECTOR_ITEMS
        or canonical_json(parsed) != value
        or any(
            type(item) is not int
            or item < 0
            or item >= MAX_TASK_ORDINAL + 1
            or item > MAX_ITERATION_VALUE
            for item in parsed
        )
    ):
        raise _ReaderError("invalid_attempt")
    return tuple(parsed)


def _is_marker_shape(row: dict[str, object], schema_version: int) -> bool:
    keys = (
        "node_pointer",
        "iteration_vector_json",
        "task_ordinal",
        "operation",
        "failure_phase",
        *(_V2_EVENT_COLUMNS[10:] if schema_version == 2 else ()),
    )
    return all(row.get(key) is None for key in keys)


def _valid_timestamp(value: object) -> bool:
    if type(value) is not str or len(value) != 32:
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo == UTC and parsed.isoformat(timespec="microseconds") == value


def _is_canonical_uuid(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        return str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _static_scope_pointer(node_pointer: str) -> str:
    pieces = node_pointer.rsplit("/", 2)
    if len(pieces) != 3 or not pieces[1].isdigit() or not pieces[2]:
        raise _ReaderError("invalid_attempt")
    return pieces[0]


def _exact_int(value: object, *, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise _ReaderError("invalid_attempt")
    return value


def cast_str(value: object) -> str:
    if type(value) is not str:
        raise _ReaderError("invalid_attempt")
    return value


def cast_str_or_none(value: object) -> str | None:
    if value is None:
        return None
    return cast_str(value)


def cast_int_or_none(value: object) -> int | None:
    if value is None:
        return None
    return _exact_int(value, minimum=0)


def _empty_evidence(
    coverage: str,
    reason_codes: tuple[NodeObservationReason, ...],
    *,
    schema_version: int | None = None,
    observed_attempt_count: int = 0,
    observed_event_count: int = 0,
    latest_event_id: int | None = None,
) -> D6NodeObservationJournalEvidenceV1:
    summary = D6NodeObservationJournalSummaryV1(
        schema_version=schema_version,
        coverage=coverage,  # type: ignore[arg-type]
        reason_codes=reason_codes,
        observed_attempt_count=observed_attempt_count,
        accepted_attempt_count=0,
        excluded_attempt_count=observed_attempt_count,
        observed_event_count=observed_event_count,
        accepted_event_count=0,
        excluded_event_count=observed_event_count,
        open_attempt_count=0,
        latest_event_id=latest_event_id,
    )
    return D6NodeObservationJournalEvidenceV1(summary=summary, attempts=(), events=())


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _sqlite_reason(error: sqlite3.OperationalError) -> NodeObservationReason:
    message = str(error).lower()
    if "busy" in message or "locked" in message:
        return "journal_busy"
    if "not a database" in message or "malformed" in message:
        return "journal_corrupt"
    return "schema_invalid"


__all__ = ["read_d6_node_observation_journal_v1"]
