"""Bounded, immutable PRE snapshots for the internal Workflow debugger."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from .contracts import canonical_json, parse_strict_json
from .debug_session_store import (
    DebugSessionError,
    DebugSessionStore,
    PausedBoundaryVisit,
)
from .execution_checkpoints import (
    ExecutionCheckpointDatabaseMissing,
    ExecutionCheckpointError,
    ExecutionCheckpointNotFound,
    ExecutionCheckpointRecord,
    ExecutionCheckpointRunBinding,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
)
from .execution_checkpoints import (
    _canonical_binding as _canonical_execution_binding,
)
from .strict_variables import (
    _configure_write_connection,
    _database_related_paths,
    _expect_empty_database,
    _is_symlink_or_junction,
    _read_connection,
    _remove_created_database_files,
    _rollback,
)

_DATABASE_NAME = "debug_inspection.sqlite"
_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 10_000
_MAX_SNAPSHOT_BYTES = 1_048_576
_MAX_SNAPSHOT_DEPTH = 32
_MAX_ARRAY_ITEMS = 1_000
_MAX_OBJECT_FIELDS = 1_000
_MAX_JSON_NODES = 10_000
_MAX_STRING_CHARS = 65_536
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_SENSITIVE_KEY = re.compile(
    r"secret|password|passwd|credential|authorization|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|token|cookie",
    re.IGNORECASE | re.ASCII,
)
_ENVIRONMENT_KEYS = frozenset(
    {"env", "environment", "environment_vars", "environment_variables", "process_env"}
)
_UNAVAILABLE_REASONS = frozenset(
    {
        "pre_checkpoint_unavailable",
        "pre_checkpoint_mismatch",
        "snapshot_limit_exceeded",
        "snapshot_value_unsupported",
    }
)
_Result = TypeVar("_Result")
_CREATE_STATEMENTS = (
    """
    CREATE TABLE store_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        schema_version INTEGER NOT NULL CHECK (schema_version = 1),
        run_id TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256) = 64),
        target_workflow_id TEXT NOT NULL,
        target_workflow_id_sha256 TEXT NOT NULL
            CHECK (length(target_workflow_id_sha256) = 64),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE snapshots (
        run_id TEXT NOT NULL,
        target_workflow_id TEXT NOT NULL,
        visit_key TEXT NOT NULL CHECK (length(visit_key) = 64),
        identity_sha256 TEXT NOT NULL CHECK (length(identity_sha256) = 64),
        session_revision INTEGER NOT NULL CHECK (session_revision >= 1),
        status TEXT NOT NULL CHECK (status IN ('available', 'unavailable')),
        unavailable_reason TEXT,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('inline', 'checkpoint', 'unavailable')),
        snapshot_sha256 TEXT NOT NULL CHECK (length(snapshot_sha256) = 64),
        payload_json TEXT,
        checkpoint_identity_json TEXT,
        checkpoint_sha256 TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (run_id, target_workflow_id, visit_key),
        CHECK (
            (status = 'unavailable' AND source_kind = 'unavailable'
             AND unavailable_reason IS NOT NULL AND payload_json IS NULL
             AND checkpoint_identity_json IS NULL AND checkpoint_sha256 IS NULL)
            OR
            (status = 'available' AND unavailable_reason IS NULL
             AND ((source_kind = 'inline' AND payload_json IS NOT NULL
                   AND checkpoint_identity_json IS NULL AND checkpoint_sha256 IS NULL)
               OR (source_kind = 'checkpoint' AND payload_json IS NULL
                   AND checkpoint_identity_json IS NOT NULL
                   AND checkpoint_sha256 IS NOT NULL)))
        )
    )
    """,
    """
    CREATE TRIGGER immutable_snapshots_update BEFORE UPDATE ON snapshots
    BEGIN SELECT RAISE(ABORT, 'immutable'); END
    """,
    """
    CREATE TRIGGER immutable_snapshots_delete BEFORE DELETE ON snapshots
    BEGIN SELECT RAISE(ABORT, 'immutable'); END
    """,
)


class DebugInspectionError(RuntimeError):
    """Base class for sanitized inspection-store errors."""


class DebugInspectionStorageUnavailable(DebugInspectionError):
    def __init__(self) -> None:
        super().__init__("Debug inspection storage is unavailable.")


class DebugInspectionDatabaseMissing(DebugInspectionError):
    def __init__(self) -> None:
        super().__init__("Debug inspection snapshot is unavailable.")


class DebugInspectionConflict(DebugInspectionError):
    def __init__(self) -> None:
        super().__init__("Debug inspection snapshot conflicts with the visit.")


class DebugInspectionSnapshotConflict(DebugInspectionConflict):
    def __init__(self) -> None:
        super().__init__()


class DebugInspectionAccessDenied(DebugInspectionError):
    def __init__(self) -> None:
        super().__init__("Debug inspection is unavailable for this visit.")


@dataclass(frozen=True, slots=True, repr=False)
class _SnapshotRecord:
    run_id: str = field(repr=False)
    target_workflow_id: str = field(repr=False)
    visit_key: str = field(repr=False)
    identity_sha256: str = field(repr=False)
    session_revision: int
    status: Literal["available", "unavailable"]
    unavailable_reason: str | None
    source_kind: Literal["inline", "checkpoint", "unavailable"]
    snapshot_sha256: str = field(repr=False)
    payload_json: str | None = field(repr=False)
    checkpoint_identity_json: str | None = field(repr=False)
    checkpoint_sha256: str | None = field(repr=False)

    def __repr__(self) -> str:
        return "_SnapshotRecord(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class DebugInspectionSnapshot:
    run_id: str = field(repr=False)
    target_workflow_id: str = field(repr=False)
    visit_key: str = field(repr=False)
    identity_sha256: str = field(repr=False)
    session_revision: int
    snapshot_sha256: str = field(repr=False)
    _payload_json: str = field(repr=False)

    @property
    def data(self) -> dict[str, Any]:
        value = parse_strict_json(self._payload_json)
        if type(value) is not dict:
            raise DebugInspectionStorageUnavailable()
        return cast(dict[str, Any], value)

    def __repr__(self) -> str:
        return "DebugInspectionSnapshot(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class DebugInspectionResult:
    snapshot: DebugInspectionSnapshot | None
    unavailable_reason: str | None

    @property
    def available(self) -> bool:
        return self.snapshot is not None

    def __repr__(self) -> str:
        return f"DebugInspectionResult(available={self.available})"


class DebugInspectionStore:
    """Write-once, run-local references to sanitized PRE inspection data."""

    def __init__(
        self,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        target_workflow_id: str,
        *,
        read_only: bool = False,
    ) -> None:
        self._run_directory = Path(run_directory)
        self._binding = binding
        self._binding_json = _canonical_execution_binding(binding)
        self._binding_sha256 = _sha256(self._binding_json)
        self._target_workflow_id = target_workflow_id
        self._target_sha256 = _sha256(canonical_json(target_workflow_id))
        self._read_only = read_only

    def __repr__(self) -> str:
        return "DebugInspectionStore(<redacted>)"

    @classmethod
    def open_or_initialize(
        cls,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
    ) -> DebugInspectionStore:
        store = cls(run_directory, binding, target_workflow_id)
        database = store._database_path(missing_ok=True)
        if database.exists():
            store._verify_open()
            return store
        try:
            store._initialize()
        except DebugInspectionConflict:
            if not database.exists():
                raise
            store._verify_open()
        return store

    @classmethod
    def open_read_only(
        cls,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
    ) -> DebugInspectionStore:
        store = cls(run_directory, binding, target_workflow_id, read_only=True)
        store._verify_open()
        return store

    def write(self, record: _SnapshotRecord, *, fault_injector: Any = None) -> bool:
        if self._read_only:
            raise DebugInspectionConflict()
        _validate_record(record)
        if (
            record.run_id != self._binding.run_id
            or record.target_workflow_id != self._target_workflow_id
        ):
            raise DebugInspectionConflict()

        def mutate(connection: sqlite3.Connection) -> bool:
            row = connection.execute(
                "SELECT * FROM snapshots WHERE run_id = ? AND target_workflow_id = ? "
                "AND visit_key = ?",
                (record.run_id, record.target_workflow_id, record.visit_key),
            ).fetchone()
            if row is not None:
                existing = _record_from_row(row)
                if _immutable_snapshot_key(existing) != _immutable_snapshot_key(record):
                    raise DebugInspectionSnapshotConflict()
                return False
            connection.execute(
                """
                INSERT INTO snapshots (
                    run_id, target_workflow_id, visit_key, identity_sha256,
                    session_revision, status, unavailable_reason, source_kind,
                    snapshot_sha256, payload_json, checkpoint_identity_json,
                    checkpoint_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.target_workflow_id,
                    record.visit_key,
                    record.identity_sha256,
                    record.session_revision,
                    record.status,
                    record.unavailable_reason,
                    record.source_kind,
                    record.snapshot_sha256,
                    record.payload_json,
                    record.checkpoint_identity_json,
                    record.checkpoint_sha256,
                    _utc_now(),
                ),
            )
            _fault_checkpoint(fault_injector, "after_snapshot_insert")
            return True

        return self._write_transaction(mutate)

    def read(self, visit_key: str) -> _SnapshotRecord:
        _validate_sha256(visit_key)

        def query(connection: sqlite3.Connection) -> _SnapshotRecord:
            row = connection.execute(
                "SELECT * FROM snapshots WHERE run_id = ? AND target_workflow_id = ? "
                "AND visit_key = ?",
                (self._binding.run_id, self._target_workflow_id, visit_key),
            ).fetchone()
            if row is None:
                raise DebugInspectionDatabaseMissing()
            return _record_from_row(row)

        return self._read(query)

    def _initialize(self) -> None:
        root = self._resolve_run_directory()
        database = root / _DATABASE_NAME
        related_paths = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) or path.exists() for path in related_paths):
            raise DebugInspectionConflict()
        if database.parent.resolve(strict=True) != root:
            raise DebugInspectionStorageUnavailable()

        connection: sqlite3.Connection | None = None
        created_by_call = False
        initialized = False
        try:
            with database.open("xb"):
                pass
            created_by_call = True
            connection = sqlite3.connect(
                database.resolve(strict=True).as_uri() + "?mode=rw",
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            _configure_write_connection(connection)
            connection.execute("BEGIN IMMEDIATE")
            _expect_empty_database(connection)
            for statement in _CREATE_STATEMENTS:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO store_meta VALUES (1, ?, ?, ?, ?, ?, ?)",
                (
                    _SCHEMA_VERSION,
                    self._binding.run_id,
                    self._binding_sha256,
                    self._target_workflow_id,
                    self._target_sha256,
                    _utc_now(),
                ),
            )
            connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            _check_schema(connection)
            self._validate_store(connection)
            connection.execute("COMMIT")
            initialized = True
        except DebugInspectionError:
            _rollback(connection)
            raise
        except FileExistsError:
            _rollback(connection)
            raise DebugInspectionConflict() from None
        except Exception:
            _rollback(connection)
            raise DebugInspectionStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    if initialized:
                        raise DebugInspectionStorageUnavailable() from None
            if created_by_call and not initialized:
                _remove_created_database_files(related_paths)

    def _verify_open(self) -> None:
        connection: sqlite3.Connection | None = None
        try:
            database = self._database_path()
            connection = (
                _read_connection(database) if self._read_only else self._write_connection(database)
            )
            _check_schema(connection)
            self._validate_store(connection)
        except DebugInspectionError:
            raise
        except Exception:
            raise DebugInspectionStorageUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

    def _resolve_run_directory(self) -> Path:
        candidate = self._run_directory.expanduser()
        if _is_symlink_or_junction(candidate):
            raise DebugInspectionStorageUnavailable()
        try:
            if not candidate.exists() or not candidate.is_dir():
                raise DebugInspectionStorageUnavailable()
            root = candidate.resolve(strict=True)
            if not root.is_dir():
                raise DebugInspectionStorageUnavailable()
            return root
        except DebugInspectionError:
            raise
        except Exception:
            raise DebugInspectionStorageUnavailable() from None

    def _database_path(self, *, missing_ok: bool = False) -> Path:
        root = self._resolve_run_directory()
        database = root / _DATABASE_NAME
        related_paths = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) for path in related_paths):
            raise DebugInspectionStorageUnavailable()
        if not database.exists():
            if missing_ok:
                return database
            raise DebugInspectionDatabaseMissing()
        if not database.is_file():
            raise DebugInspectionStorageUnavailable()
        try:
            if (
                database.parent.resolve(strict=True) != root
                or database.resolve(strict=True).parent != root
            ):
                raise DebugInspectionStorageUnavailable()
        except DebugInspectionError:
            raise
        except Exception:
            raise DebugInspectionStorageUnavailable() from None
        return database

    def _write_connection(self, database: Path | None = None) -> sqlite3.Connection:
        if self._read_only:
            raise DebugInspectionConflict()
        connection: sqlite3.Connection | None = None
        try:
            path = self._database_path() if database is None else database
            connection = sqlite3.connect(
                path.resolve(strict=True).as_uri() + "?mode=rw",
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            _configure_write_connection(connection)
            return connection
        except DebugInspectionError:
            if connection is not None:
                connection.close()
            raise
        except Exception:
            if connection is not None:
                connection.close()
            raise DebugInspectionStorageUnavailable() from None

    def _read(self, action: Callable[[sqlite3.Connection], _Result]) -> _Result:
        connection: sqlite3.Connection | None = None
        try:
            connection = _read_connection(self._database_path())
            _check_schema(connection)
            self._validate_store(connection)
            return action(connection)
        except DebugInspectionError:
            raise
        except Exception:
            raise DebugInspectionStorageUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

    def _write_transaction(self, action: Callable[[sqlite3.Connection], _Result]) -> _Result:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._write_connection()
            connection.execute("BEGIN IMMEDIATE")
            _check_schema(connection)
            self._validate_store(connection)
            result = action(connection)
            connection.execute("COMMIT")
            return result
        except DebugInspectionError:
            _rollback(connection)
            raise
        except Exception:
            _rollback(connection)
            raise DebugInspectionStorageUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

    def _validate_store(self, connection: sqlite3.Connection) -> None:
        try:
            rows = connection.execute("SELECT * FROM store_meta").fetchall()
            if len(rows) != 1:
                raise ValueError
            row = rows[0]
            if (
                row["singleton"] != 1
                or row["schema_version"] != _SCHEMA_VERSION
                or row["run_id"] != self._binding.run_id
                or row["binding_sha256"] != self._binding_sha256
                or row["target_workflow_id"] != self._target_workflow_id
                or row["target_workflow_id_sha256"] != self._target_sha256
                or _sha256(canonical_json(row["target_workflow_id"])) != self._target_sha256
                or not _is_timestamp(row["created_at"])
            ):
                raise ValueError
        except Exception:
            raise DebugInspectionConflict() from None


def record_pre_inspection_snapshot(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
    visit_key: str,
    identity_sha256: str,
    session_revision: int,
    invocation: NodeInvocationIdentity,
    payload: dict[str, Any],
    checkpoint_invocation_domain: str | None = None,
) -> None:
    """Persist one immutable snapshot reference before exposing a paused visit."""
    record = _snapshot_record(
        run_directory,
        binding,
        target_workflow_id=target_workflow_id,
        visit_key=visit_key,
        identity_sha256=identity_sha256,
        session_revision=session_revision,
        invocation=invocation,
        payload=payload,
        checkpoint_invocation_domain=checkpoint_invocation_domain,
    )
    store = DebugInspectionStore.open_or_initialize(
        run_directory,
        binding,
        target_workflow_id=target_workflow_id,
    )
    store.write(record)


def inspect_paused_debug_visit(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
    visit_key: str,
    expected_revision: int,
) -> DebugInspectionResult:
    """Read an inspect snapshot only while its exact visit remains PAUSED."""
    try:
        debug_store = DebugSessionStore.open_read_only(
            run_directory,
            binding,
            target_workflow_id=target_workflow_id,
        )
        paused = debug_store.read_paused_boundary_visit(
            visit_key,
            expected_revision=expected_revision,
        )
    except DebugSessionError:
        raise DebugInspectionAccessDenied() from None

    try:
        store = DebugInspectionStore.open_read_only(
            run_directory,
            binding,
            target_workflow_id=target_workflow_id,
        )
        record = store.read(visit_key)
    except DebugInspectionDatabaseMissing:
        _confirm_paused_visit(debug_store, paused, visit_key, expected_revision)
        return DebugInspectionResult(None, "snapshot_unavailable")
    except DebugInspectionError:
        _confirm_paused_visit(debug_store, paused, visit_key, expected_revision)
        return DebugInspectionResult(None, "snapshot_unavailable")
    if (
        record.visit_key != paused.visit_key
        or record.identity_sha256 != paused.identity_sha256
        or record.session_revision != paused.session_revision
        or record.run_id != binding.run_id
        or record.target_workflow_id != target_workflow_id
    ):
        raise DebugInspectionAccessDenied()
    if record.status == "unavailable":
        _confirm_paused_visit(debug_store, paused, visit_key, expected_revision)
        return DebugInspectionResult(None, record.unavailable_reason)
    try:
        payload_json = _materialize_snapshot(run_directory, binding, paused.invocation, record)
    except DebugInspectionError:
        _confirm_paused_visit(debug_store, paused, visit_key, expected_revision)
        return DebugInspectionResult(None, "snapshot_unavailable")
    _confirm_paused_visit(debug_store, paused, visit_key, expected_revision)
    snapshot = DebugInspectionSnapshot(
        run_id=record.run_id,
        target_workflow_id=record.target_workflow_id,
        visit_key=record.visit_key,
        identity_sha256=record.identity_sha256,
        session_revision=record.session_revision,
        snapshot_sha256=record.snapshot_sha256,
        _payload_json=payload_json,
    )
    return DebugInspectionResult(snapshot, None)


def _confirm_paused_visit(
    debug_store: DebugSessionStore,
    expected: PausedBoundaryVisit,
    visit_key: str,
    expected_revision: int,
) -> None:
    try:
        confirmed = debug_store.read_paused_boundary_visit(
            visit_key,
            expected_revision=expected_revision,
        )
    except DebugSessionError:
        raise DebugInspectionAccessDenied() from None
    if confirmed != expected:
        raise DebugInspectionAccessDenied()


def _snapshot_record(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
    visit_key: str,
    identity_sha256: str,
    session_revision: int,
    invocation: NodeInvocationIdentity,
    payload: dict[str, Any],
    checkpoint_invocation_domain: str | None,
) -> _SnapshotRecord:
    _validate_sha256(visit_key)
    _validate_sha256(identity_sha256)
    if type(session_revision) is not int or session_revision < 1:
        raise DebugInspectionConflict()
    if _identity_sha256(invocation) != identity_sha256:
        raise DebugInspectionConflict()
    try:
        checkpoint = _find_matching_checkpoint(
            run_directory,
            binding,
            payload,
            checkpoint_invocation_domain,
        )
        if checkpoint is not None:
            checkpoint_identity, checkpoint_record = checkpoint
            content = _checkpoint_content(invocation, payload, checkpoint_record)
            sanitized = _sanitize_json(content)
            encoded = canonical_json(sanitized)
            _check_snapshot_size(encoded)
            return _SnapshotRecord(
                run_id=binding.run_id,
                target_workflow_id=target_workflow_id,
                visit_key=visit_key,
                identity_sha256=identity_sha256,
                session_revision=session_revision,
                status="available",
                unavailable_reason=None,
                source_kind="checkpoint",
                snapshot_sha256=_sha256(encoded),
                payload_json=None,
                checkpoint_identity_json=_identity_json(checkpoint_identity),
                checkpoint_sha256=checkpoint_record.checkpoint_sha256,
            )
        content = _pre_payload_content(invocation, payload)
        sanitized = _sanitize_json(content)
        encoded = canonical_json(sanitized)
        _check_snapshot_size(encoded)
        return _SnapshotRecord(
            run_id=binding.run_id,
            target_workflow_id=target_workflow_id,
            visit_key=visit_key,
            identity_sha256=identity_sha256,
            session_revision=session_revision,
            status="available",
            unavailable_reason=None,
            source_kind="inline",
            snapshot_sha256=_sha256(encoded),
            payload_json=encoded,
            checkpoint_identity_json=None,
            checkpoint_sha256=None,
        )
    except _SnapshotTooLarge:
        return _unavailable_record(
            binding,
            target_workflow_id,
            visit_key,
            identity_sha256,
            session_revision,
            "snapshot_limit_exceeded",
        )
    except _SnapshotUnsupported:
        return _unavailable_record(
            binding,
            target_workflow_id,
            visit_key,
            identity_sha256,
            session_revision,
            "snapshot_value_unsupported",
        )
    except _CheckpointMismatch:
        return _unavailable_record(
            binding,
            target_workflow_id,
            visit_key,
            identity_sha256,
            session_revision,
            "pre_checkpoint_mismatch",
        )
    except ExecutionCheckpointError:
        return _unavailable_record(
            binding,
            target_workflow_id,
            visit_key,
            identity_sha256,
            session_revision,
            "pre_checkpoint_unavailable",
        )
    except Exception:
        return _unavailable_record(
            binding,
            target_workflow_id,
            visit_key,
            identity_sha256,
            session_revision,
            "snapshot_value_unsupported",
        )


def _find_matching_checkpoint(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    payload: dict[str, Any],
    invocation_domain: str | None,
) -> tuple[NodeInvocationIdentity, ExecutionCheckpointRecord] | None:
    if invocation_domain is None:
        return None
    expected = _checkpoint_identity(binding, payload, invocation_domain)
    try:
        store = ExecutionCheckpointStore.open_read_only(run_directory, binding)
    except ExecutionCheckpointDatabaseMissing:
        return None
    try:
        record = store.get_checkpoint(expected, "PRE")
    except ExecutionCheckpointNotFound:
        return None
    if not _checkpoint_matches_payload(record, payload):
        raise _CheckpointMismatch()
    return expected, record


def _checkpoint_matches_payload(record: ExecutionCheckpointRecord, payload: dict[str, Any]) -> bool:
    try:
        control_version = payload.get("control_version", 1)
        return (
            record.kind == "PRE"
            and record.effective_input is not None
            and record.effective_input.present
            and record.variables.present
            and record.control.present
            and record.control.version == control_version
            and canonical_json(record.effective_input.value)
            == canonical_json(payload["effective_input"])
            and canonical_json(record.variables.value) == canonical_json(payload["variables"])
            and canonical_json(record.control.state) == canonical_json(payload["control"])
        )
    except Exception:
        return False


def _checkpoint_content(
    invocation: NodeInvocationIdentity,
    payload: dict[str, Any],
    record: ExecutionCheckpointRecord,
) -> dict[str, Any]:
    if not _checkpoint_matches_payload(record, payload):
        raise _CheckpointMismatch()
    if record.effective_input is None:
        raise _CheckpointMismatch()
    return {
        "node_identity": _identity_value(invocation),
        "effective_input": record.effective_input.value,
        "variables": record.variables.value,
        "control": {"version": record.control.version, "state": record.control.state},
    }


def _pre_payload_content(
    invocation: NodeInvocationIdentity, payload: dict[str, Any]
) -> dict[str, Any]:
    if (
        "effective_input" not in payload
        or type(payload.get("effective_input")) not in (dict, list, str, int, float, bool)
        and payload.get("effective_input") is not None
    ):
        raise _SnapshotUnsupported()
    variables = payload.get("variables")
    control = payload.get("control")
    control_version = payload.get("control_version", 1)
    if type(variables) is not dict or type(control) is not dict or type(control_version) is not int:
        raise _SnapshotUnsupported()
    return {
        "node_identity": _identity_value(invocation),
        "effective_input": payload.get("effective_input"),
        "variables": variables,
        "control": {"version": control_version, "state": control},
    }


def _materialize_snapshot(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    debug_invocation: NodeInvocationIdentity,
    record: _SnapshotRecord,
) -> str:
    if record.status != "available":
        raise DebugInspectionDatabaseMissing()
    if record.source_kind == "inline":
        encoded = record.payload_json
        if encoded is None:
            raise DebugInspectionStorageUnavailable()
        parsed = parse_strict_json(encoded)
        sanitized = _sanitize_json(parsed)
        canonical = canonical_json(sanitized)
        _check_snapshot_size(canonical)
        if canonical != encoded or _sha256(encoded) != record.snapshot_sha256:
            raise DebugInspectionStorageUnavailable()
        return encoded
    if (
        record.source_kind != "checkpoint"
        or record.checkpoint_identity_json is None
        or record.checkpoint_sha256 is None
    ):
        raise DebugInspectionStorageUnavailable()
    identity_value = parse_strict_json(record.checkpoint_identity_json)
    checkpoint_identity = _identity_from_value(identity_value)
    try:
        store = ExecutionCheckpointStore.open_read_only(run_directory, binding)
        checkpoint = store.get_checkpoint(checkpoint_identity, "PRE")
    except ExecutionCheckpointError:
        raise DebugInspectionStorageUnavailable() from None
    if (
        checkpoint.kind != "PRE"
        or checkpoint.effective_input is None
        or not checkpoint.effective_input.present
        or not checkpoint.variables.present
        or not checkpoint.control.present
        or checkpoint.checkpoint_sha256 != record.checkpoint_sha256
    ):
        raise DebugInspectionStorageUnavailable()
    content = {
        "node_identity": _identity_value(debug_invocation),
        "effective_input": (
            checkpoint.effective_input.value
            if checkpoint.effective_input is not None and checkpoint.effective_input.present
            else None
        ),
        "variables": checkpoint.variables.value,
        "control": {
            "version": checkpoint.control.version,
            "state": checkpoint.control.state,
        },
    }
    try:
        encoded = canonical_json(_sanitize_json(content))
        _check_snapshot_size(encoded)
    except Exception:
        raise DebugInspectionStorageUnavailable() from None
    if _sha256(encoded) != record.snapshot_sha256:
        raise DebugInspectionStorageUnavailable()
    return encoded


def _unavailable_record(
    binding: ExecutionCheckpointRunBinding,
    target_workflow_id: str,
    visit_key: str,
    identity_sha256: str,
    session_revision: int,
    reason: str,
) -> _SnapshotRecord:
    if reason not in _UNAVAILABLE_REASONS:
        reason = "snapshot_value_unsupported"
    encoded = canonical_json({"unavailable": reason})
    return _SnapshotRecord(
        run_id=binding.run_id,
        target_workflow_id=target_workflow_id,
        visit_key=visit_key,
        identity_sha256=identity_sha256,
        session_revision=session_revision,
        status="unavailable",
        unavailable_reason=reason,
        source_kind="unavailable",
        snapshot_sha256=_sha256(encoded),
        payload_json=None,
        checkpoint_identity_json=None,
        checkpoint_sha256=None,
    )


class _SnapshotTooLarge(Exception):
    pass


class _SnapshotUnsupported(Exception):
    pass


class _CheckpointMismatch(Exception):
    pass


def _sanitize_json(value: Any) -> Any:
    nodes = 0

    def visit(item: Any, depth: int) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_JSON_NODES or depth > _MAX_SNAPSHOT_DEPTH:
            raise _SnapshotTooLarge()
        if item is None or type(item) in (bool, int):
            return item
        if type(item) is float:
            if not math.isfinite(item):
                raise _SnapshotUnsupported()
            return item
        if type(item) is str:
            if len(item) > _MAX_STRING_CHARS:
                raise _SnapshotTooLarge()
            return item
        if type(item) is list:
            if len(item) > _MAX_ARRAY_ITEMS:
                raise _SnapshotTooLarge()
            return [visit(child, depth + 1) for child in item]
        if type(item) is dict:
            if len(item) > _MAX_OBJECT_FIELDS:
                raise _SnapshotTooLarge()
            output: dict[str, Any] = {}
            for key, child in item.items():
                if type(key) is not str or len(key) > 256:
                    raise _SnapshotUnsupported()
                normalized = key.casefold().replace("-", "_")
                if normalized in _ENVIRONMENT_KEYS or _SENSITIVE_KEY.search(key):
                    output[key] = "[REDACTED]"
                else:
                    output[key] = visit(child, depth + 1)
            return output
        raise _SnapshotUnsupported()

    return visit(value, 0)


def _check_snapshot_size(encoded: str) -> None:
    if len(encoded.encode("utf-8")) > _MAX_SNAPSHOT_BYTES:
        raise _SnapshotTooLarge()


def _checkpoint_identity(
    binding: ExecutionCheckpointRunBinding,
    payload: dict[str, Any],
    invocation_domain: str,
) -> NodeInvocationIdentity:
    task_identity = payload.get("task_identity")
    node_pointer = payload.get("node_pointer")
    vector = payload.get("iteration_vector")
    ordinal = payload.get("ordinal")
    scope = payload.get("scope")
    if (
        type(task_identity) is not str
        or not task_identity
        or type(node_pointer) is not str
        or type(vector) is not list
        or any(type(index) is not int or index < 0 for index in vector)
        or type(ordinal) is not int
        or type(scope) is not str
    ):
        raise _SnapshotUnsupported()
    invocation_id = _sha256(
        canonical_json(
            {
                "domain": invocation_domain,
                "binding_digest": binding.binding_digest,
                "task_identity": task_identity,
                "node_pointer": node_pointer,
                "iteration_vector": vector,
                "ordinal": ordinal,
                "scope": scope,
            }
        )
    )
    return NodeInvocationIdentity(
        execution_id=binding.execution_id,
        definition_id=binding.definition_id,
        definition_revision=binding.definition_revision,
        node_pointer=node_pointer,
        iteration_vector=tuple(vector),
        invocation_id=invocation_id,
        ordinal=ordinal,
        scope=scope,
    )


def _identity_value(identity: NodeInvocationIdentity) -> dict[str, Any]:
    return {
        "execution_id": identity.execution_id,
        "definition_id": identity.definition_id,
        "definition_revision": identity.definition_revision,
        "node_pointer": identity.node_pointer,
        "iteration_vector": list(identity.iteration_vector),
        "invocation_id": identity.invocation_id,
        "ordinal": identity.ordinal,
        "scope": identity.scope,
    }


def _identity_json(identity: NodeInvocationIdentity) -> str:
    return canonical_json(_identity_value(identity))


def _identity_from_value(value: Any) -> NodeInvocationIdentity:
    try:
        if type(value) is not dict or set(value) != {
            "execution_id",
            "definition_id",
            "definition_revision",
            "node_pointer",
            "iteration_vector",
            "invocation_id",
            "ordinal",
            "scope",
        }:
            raise ValueError
        vector = value["iteration_vector"]
        if (
            type(vector) is not list
            or any(type(index) is not int or index < 0 for index in vector)
            or type(value["execution_id"]) is not str
            or type(value["definition_id"]) is not str
            or type(value["definition_revision"]) is not int
            or type(value["node_pointer"]) is not str
            or type(value["invocation_id"]) is not str
            or type(value["ordinal"]) is not int
            or type(value["scope"]) is not str
        ):
            raise ValueError
        identity = NodeInvocationIdentity(
            execution_id=value["execution_id"],
            definition_id=value["definition_id"],
            definition_revision=value["definition_revision"],
            node_pointer=value["node_pointer"],
            iteration_vector=tuple(vector),
            invocation_id=value["invocation_id"],
            ordinal=value["ordinal"],
            scope=value["scope"],
        )
        if canonical_json(_identity_value(identity)) != canonical_json(value):
            raise ValueError
        return identity
    except Exception:
        raise DebugInspectionStorageUnavailable() from None


def _identity_sha256(identity: NodeInvocationIdentity) -> str:
    return _sha256(_identity_json(identity))


def _record_from_row(row: sqlite3.Row) -> _SnapshotRecord:
    try:
        record = _SnapshotRecord(
            run_id=row["run_id"],
            target_workflow_id=row["target_workflow_id"],
            visit_key=row["visit_key"],
            identity_sha256=row["identity_sha256"],
            session_revision=row["session_revision"],
            status=row["status"],
            unavailable_reason=row["unavailable_reason"],
            source_kind=row["source_kind"],
            snapshot_sha256=row["snapshot_sha256"],
            payload_json=row["payload_json"],
            checkpoint_identity_json=row["checkpoint_identity_json"],
            checkpoint_sha256=row["checkpoint_sha256"],
        )
        _validate_record(record)
        if not _is_timestamp(row["created_at"]):
            raise ValueError
        if record.payload_json is not None:
            if canonical_json(parse_strict_json(record.payload_json)) != record.payload_json:
                raise ValueError
        if record.checkpoint_identity_json is not None:
            parsed_identity = parse_strict_json(record.checkpoint_identity_json)
            if canonical_json(parsed_identity) != record.checkpoint_identity_json:
                raise ValueError
            _identity_from_value(parsed_identity)
        return record
    except Exception:
        raise DebugInspectionStorageUnavailable() from None


def _immutable_snapshot_key(record: _SnapshotRecord) -> tuple[Any, ...]:
    return (
        record.run_id,
        record.target_workflow_id,
        record.visit_key,
        record.identity_sha256,
        record.session_revision,
        record.status,
        record.unavailable_reason,
        record.snapshot_sha256,
    )


def _validate_record(record: _SnapshotRecord) -> None:
    if (
        type(record.run_id) is not str
        or not record.run_id
        or type(record.target_workflow_id) is not str
        or not record.target_workflow_id
        or not _is_sha256(record.visit_key)
        or not _is_sha256(record.identity_sha256)
        or type(record.session_revision) is not int
        or record.session_revision < 1
        or not _is_sha256(record.snapshot_sha256)
        or record.status not in {"available", "unavailable"}
    ):
        raise DebugInspectionStorageUnavailable()
    if record.status == "unavailable":
        if (
            record.source_kind != "unavailable"
            or record.unavailable_reason not in _UNAVAILABLE_REASONS
            or record.payload_json is not None
            or record.checkpoint_identity_json is not None
            or record.checkpoint_sha256 is not None
        ):
            raise DebugInspectionStorageUnavailable()
        if (
            _sha256(canonical_json({"unavailable": record.unavailable_reason}))
            != record.snapshot_sha256
        ):
            raise DebugInspectionStorageUnavailable()
        return
    if record.unavailable_reason is not None:
        raise DebugInspectionStorageUnavailable()
    if record.source_kind == "inline":
        if (
            record.payload_json is None
            or record.checkpoint_identity_json is not None
            or record.checkpoint_sha256 is not None
            or _sha256(record.payload_json) != record.snapshot_sha256
        ):
            raise DebugInspectionStorageUnavailable()
        try:
            parsed = parse_strict_json(record.payload_json)
            if (
                canonical_json(parsed) != record.payload_json
                or canonical_json(_sanitize_json(parsed)) != record.payload_json
            ):
                raise ValueError
            _check_snapshot_size(record.payload_json)
        except Exception:
            raise DebugInspectionStorageUnavailable() from None
    elif record.source_kind == "checkpoint":
        if (
            record.payload_json is not None
            or record.checkpoint_identity_json is None
            or not _is_sha256(record.checkpoint_sha256)
        ):
            raise DebugInspectionStorageUnavailable()
        try:
            parsed_identity = parse_strict_json(record.checkpoint_identity_json)
            if canonical_json(parsed_identity) != record.checkpoint_identity_json:
                raise ValueError
            _identity_from_value(parsed_identity)
        except Exception:
            raise DebugInspectionStorageUnavailable() from None
    else:
        raise DebugInspectionStorageUnavailable()


def _check_schema(connection: sqlite3.Connection) -> None:
    try:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or version[0] != _SCHEMA_VERSION:
            raise ValueError
        expected = {
            (_statement_type(statement), _statement_name(statement), _normalize_sql(statement))
            for statement in _CREATE_STATEMENTS
        }
        actual = {
            (row["type"], row["name"], _normalize_sql(row["sql"]))
            for row in connection.execute(
                "SELECT type,name,sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            ).fetchall()
        }
        if actual != expected:
            raise ValueError
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError
    except Exception:
        raise DebugInspectionStorageUnavailable() from None


def _statement_type(statement: str) -> str:
    return "trigger" if "CREATE TRIGGER" in statement.upper() else "table"


def _statement_name(statement: str) -> str:
    match = re.search(r"CREATE\s+(?:TABLE|TRIGGER)\s+([a-z_]+)", statement, re.IGNORECASE)
    if match is None:
        raise DebugInspectionStorageUnavailable()
    return match.group(1)


def _normalize_sql(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _validate_sha256(value: object) -> None:
    if not _is_sha256(value):
        raise DebugInspectionConflict()


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _is_timestamp(value: object) -> bool:
    if type(value) is not str or not value.endswith("Z"):
        return False
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return False
    return parsed.utcoffset() == datetime.now(UTC).utcoffset()


def _fault_checkpoint(injector: Any, name: str) -> None:
    if injector is not None:
        injector(name)
