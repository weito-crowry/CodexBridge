"""Bounded durable reverse index for verified Workflow child turns."""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

WorkflowChildOrigin = tuple[str, str]
WorkflowChildOriginCandidate = tuple[str, str, str, str, str, str]

_DATABASE_NAME = "workflow_child_origins.sqlite"
_MAX_INDEXED_ORIGINS = 65_536
_MAX_LOOKUP_PAIRS = 4096
_SQLITE_PAIR_BATCH = 400
_SQLITE_WRITE_BATCH = 100
_SQLITE_BUSY_TIMEOUT_MS = 200
_SQLITE_INITIALIZATION_TIMEOUT_SECONDS = 3.0
_SQLITE_RETRY_INTERVAL_SECONDS = 0.025
_MAX_SAVED_EVIDENCE_FINGERPRINTS = 4096
_SOURCES = frozenset({"codex_job", "agent_invocation"})
_SavedEvidenceFingerprint = tuple[str, str, str, str | None, str | None, str, str, str]
_saved_evidence_fingerprints: OrderedDict[_SavedEvidenceFingerprint, None] = OrderedDict()
_saved_evidence_lock = Lock()


def record_workflow_child_origins(
    state_root: Path,
    candidates: Iterable[WorkflowChildOriginCandidate],
) -> int:
    """Merge verified evidence into the central index, preserving durable conflicts."""
    grouped = _group_candidates(candidates)
    if not grouped:
        return 0

    database = _write_database_path(state_root)
    database_key = str(database)
    with _saved_evidence_lock:
        pending: dict[tuple[str, str], tuple[str, str, str | None, str | None, str, str, str]] = {}
        pending_fingerprints: list[_SavedEvidenceFingerprint] = []
        for key, candidate in grouped.items():
            fingerprint: _SavedEvidenceFingerprint = (
                database_key,
                key[0],
                key[1],
                candidate[2],
                candidate[3],
                candidate[4],
                candidate[5],
                candidate[6],
            )
            if fingerprint not in _saved_evidence_fingerprints:
                pending[key] = candidate
                pending_fingerprints.append(fingerprint)
        if not pending:
            return 0

        connection = _connect_write(database)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT COUNT(*) FROM workflow_child_origins").fetchone()
            existing_count = int(row[0]) if row is not None else 0
            existing = _fetch_origins(connection, tuple(pending))
            available = max(0, _MAX_INDEXED_ORIGINS - existing_count)
            records: list[tuple[str, str, str | None, str | None, str, str, str, str]] = []
            observed_at = datetime.now(UTC).isoformat()
            for key, candidate in pending.items():
                if key not in existing:
                    if available <= 0:
                        continue
                    available -= 1
                records.append((key[0], key[1], *candidate[2:], observed_at))

            persisted = 0
            for start in range(0, len(records), _SQLITE_WRITE_BATCH):
                batch = records[start : start + _SQLITE_WRITE_BATCH]
                values_sql = ",".join("(?, ?, ?, ?, ?, ?, ?, ?)" for _ in batch)
                values: list[str | None] = []
                for record in batch:
                    values.extend(record)
                connection.execute(
                    f"""
                    INSERT INTO workflow_child_origins (
                        thread_id, turn_id, parent_workflow_id, parent_run_id,
                        evidence_source, evidence_id, state, observed_at
                    ) VALUES {values_sql}
                    ON CONFLICT(thread_id, turn_id) DO UPDATE SET
                        state = 'ambiguous',
                        parent_workflow_id = NULL,
                        parent_run_id = NULL,
                        observed_at = excluded.observed_at
                    WHERE workflow_child_origins.state = 'resolved'
                      AND (
                        excluded.state = 'ambiguous'
                        OR workflow_child_origins.parent_workflow_id
                           IS NOT excluded.parent_workflow_id
                        OR workflow_child_origins.parent_run_id
                           IS NOT excluded.parent_run_id
                      )
                    """,
                    values,
                )
                persisted += len(batch)
            connection.commit()
        except sqlite3.Error:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

        for fingerprint in pending_fingerprints:
            _saved_evidence_fingerprints[fingerprint] = None
            _saved_evidence_fingerprints.move_to_end(fingerprint)
        while len(_saved_evidence_fingerprints) > _MAX_SAVED_EVIDENCE_FINGERPRINTS:
            _saved_evidence_fingerprints.popitem(last=False)
        return persisted


def try_record_verified_workflow_child_origin(
    state_root: Path,
    candidate: WorkflowChildOriginCandidate,
) -> bool:
    """Record an already verified receipt without disrupting its normal status path."""
    try:
        record_workflow_child_origins(state_root, (candidate,))
    except (OSError, sqlite3.Error, ValueError):
        return False
    return True


def lookup_workflow_child_origins(
    state_root: Path,
    pairs: Iterable[tuple[str, str]],
) -> dict[tuple[str, str], WorkflowChildOrigin | None]:
    """Read exact pairs in bounded batches; missing or unreadable indexes are empty."""
    normalized = _normalize_pairs(pairs)
    if not normalized:
        return {}
    try:
        database = _read_database_path(state_root)
    except OSError:
        return {}
    if database is None:
        return {}
    try:
        connection = _connect_read(database)
    except (OSError, sqlite3.Error, ValueError):
        return {}
    try:
        return _fetch_origins(connection, normalized)
    except sqlite3.Error:
        return {}
    finally:
        connection.close()


def _group_candidates(
    candidates: Iterable[WorkflowChildOriginCandidate],
) -> dict[tuple[str, str], tuple[str, str, str | None, str | None, str, str, str]]:
    grouped: dict[tuple[str, str], tuple[str, str, str | None, str | None, str, str, str]] = {}
    for candidate in candidates:
        if not isinstance(candidate, tuple) or len(candidate) != 6:
            continue
        thread_id, turn_id, workflow_id, run_id, source, evidence_id = candidate
        values = (thread_id, turn_id, workflow_id, run_id, source, evidence_id)
        if any(type(value) is not str or not value for value in values) or source not in _SOURCES:
            continue
        key = (thread_id, turn_id)
        prior = grouped.get(key)
        if prior is None:
            grouped[key] = (
                workflow_id,
                run_id,
                workflow_id,
                run_id,
                source,
                evidence_id,
                "resolved",
            )
        elif prior[0] != workflow_id or prior[1] != run_id:
            grouped[key] = (
                prior[0],
                prior[1],
                None,
                None,
                prior[4],
                prior[5],
                "ambiguous",
            )
    return grouped


def _normalize_pairs(pairs: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in pairs:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            continue
        thread_id, turn_id = pair
        if type(thread_id) is not str or not thread_id or type(turn_id) is not str or not turn_id:
            continue
        key = (thread_id, turn_id)
        if key in seen:
            continue
        seen.add(key)
        result.append(key)
        if len(result) >= _MAX_LOOKUP_PAIRS:
            break
    return tuple(result)


def _fetch_origins(
    connection: sqlite3.Connection,
    pairs: tuple[tuple[str, str], ...],
) -> dict[tuple[str, str], WorkflowChildOrigin | None]:
    origins: dict[tuple[str, str], WorkflowChildOrigin | None] = {}
    for start in range(0, len(pairs), _SQLITE_PAIR_BATCH):
        batch = pairs[start : start + _SQLITE_PAIR_BATCH]
        values_sql = ",".join("(?, ?)" for _ in batch)
        values: list[str] = []
        for thread_id, turn_id in batch:
            values.extend((thread_id, turn_id))
        rows = connection.execute(
            f"""
            WITH requested(thread_id, turn_id) AS (VALUES {values_sql})
            SELECT origins.thread_id, origins.turn_id, origins.parent_workflow_id,
                   origins.parent_run_id, origins.state
            FROM workflow_child_origins AS origins
            JOIN requested USING (thread_id, turn_id)
            """,
            values,
        )
        for row in rows:
            key = (str(row["thread_id"]), str(row["turn_id"]))
            if row["state"] == "ambiguous":
                origins[key] = None
                continue
            workflow_id = row["parent_workflow_id"]
            run_id = row["parent_run_id"]
            if type(workflow_id) is str and workflow_id and type(run_id) is str and run_id:
                origins[key] = (workflow_id, run_id)
    return origins


def _write_database_path(state_root: Path) -> Path:
    root = Path(state_root).expanduser()
    if root.is_symlink():
        raise OSError("workflow state root is invalid")
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise OSError("workflow state root is invalid")
    database = root / _DATABASE_NAME
    if database.is_symlink():
        raise OSError("workflow child index is invalid")
    return database


def _read_database_path(state_root: Path) -> Path | None:
    root = Path(state_root).expanduser()
    if root.is_symlink() or not root.is_dir():
        return None
    try:
        canonical = root.resolve(strict=True)
    except OSError:
        return None
    database = canonical / _DATABASE_NAME
    if database.is_symlink() or not database.is_file():
        return None
    return database


def _connect_write(database: Path) -> sqlite3.Connection:
    deadline = time.monotonic() + _SQLITE_INITIALIZATION_TIMEOUT_SECONDS
    while True:
        try:
            connection = sqlite3.connect(
                database,
                timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
        except sqlite3.Error as error:
            if not _is_busy_or_locked(error) or time.monotonic() >= deadline:
                raise
            time.sleep(_SQLITE_RETRY_INTERVAL_SECONDS)
            continue
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
            if journal_mode is None or str(journal_mode[0]).casefold() != "wal":
                journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()
                if journal_mode is None or str(journal_mode[0]).casefold() != "wal":
                    raise sqlite3.DatabaseError("workflow child index could not enter WAL mode")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS workflow_child_origins (
                    thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    parent_workflow_id TEXT,
                    parent_run_id TEXT,
                    evidence_source TEXT NOT NULL CHECK (
                        evidence_source IN ('codex_job', 'agent_invocation')
                    ),
                    evidence_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('resolved', 'ambiguous')),
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY (thread_id, turn_id),
                    CHECK (
                        (state = 'resolved' AND parent_workflow_id IS NOT NULL
                         AND parent_run_id IS NOT NULL)
                        OR
                        (state = 'ambiguous' AND parent_workflow_id IS NULL
                         AND parent_run_id IS NULL)
                    )
                )
                """
            )
            return connection
        except sqlite3.Error as error:
            connection.close()
            if not _is_busy_or_locked(error) or time.monotonic() >= deadline:
                raise
            time.sleep(_SQLITE_RETRY_INTERVAL_SECONDS)


def _connect_read(database: Path) -> sqlite3.Connection:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=0.25, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 250")
    connection.execute("PRAGMA query_only = ON")
    return connection


def _is_busy_or_locked(error: sqlite3.Error) -> bool:
    error_code = getattr(error, "sqlite_errorcode", None)
    if type(error_code) is int and error_code & 0xFF in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    }:
        return True
    message = str(error).casefold()
    return message == "database is locked" or message == "database is busy"
