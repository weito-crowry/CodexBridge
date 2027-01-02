"""Run-local durable control state for workflow debugging.

This module stores debugger state only. A persisted permission command is not
evidence that DBOS received it; the runtime integration owns DBOS send/recv.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from .contracts import canonical_json, parse_strict_json
from .execution_checkpoints import (
    ExecutionCheckpointRunBinding,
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

_DATABASE_NAME = "debug_session.sqlite"
_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 10_000
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_MAX_IDENTIFIER_LENGTH = 4_096
_MAX_IDEMPOTENCY_KEY_LENGTH = 512
_FaultInjector = Callable[[str], None]
_Result = TypeVar("_Result")

DebugSessionState = Literal["ACTIVE", "PAUSED", "PERMIT_RECORDED", "CLOSED"]
BoundaryVisitStatus = Literal["OBSERVED", "PAUSED", "PERMIT_RECORDED", "PASSED"]
PermissionKind = Literal["STEP", "CONTINUE"]

_SESSION_STATES = frozenset({"ACTIVE", "PAUSED", "PERMIT_RECORDED", "CLOSED"})
_VISIT_STATES = frozenset({"OBSERVED", "PAUSED", "PERMIT_RECORDED", "PASSED"})
_PERMISSION_KINDS = frozenset({"STEP", "CONTINUE"})

_CREATE_STATEMENTS = (
    """
    CREATE TABLE store_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        schema_version INTEGER NOT NULL CHECK (schema_version = 1),
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256) = 64),
        target_workflow_id TEXT NOT NULL,
        target_workflow_id_sha256 TEXT NOT NULL
            CHECK (length(target_workflow_id_sha256) = 64),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE run_binding (
        run_id TEXT PRIMARY KEY NOT NULL,
        workflow_id TEXT NOT NULL,
        execution_id TEXT NOT NULL,
        definition_id TEXT NOT NULL,
        definition_revision INTEGER NOT NULL CHECK (definition_revision > 0),
        source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
        contract_sha256 TEXT NOT NULL CHECK (length(contract_sha256) = 64),
        binding_digest TEXT NOT NULL CHECK (length(binding_digest) = 64),
        normalized_input_sha256 TEXT NOT NULL
            CHECK (length(normalized_input_sha256) = 64),
        binding_json TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256) = 64)
    )
    """,
    """
    CREATE TABLE session_state (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        session_id TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (
            state IN ('ACTIVE', 'PAUSED', 'PERMIT_RECORDED', 'CLOSED')
        ),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        current_visit_key TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        closed_at TEXT,
        CHECK (
            (state = 'CLOSED' AND closed_at IS NOT NULL)
            OR (state != 'CLOSED' AND closed_at IS NULL)
        )
    )
    """,
    """
    CREATE TABLE breakpoints (
        breakpoint_id TEXT PRIMARY KEY NOT NULL
            CHECK (length(breakpoint_id) = 64),
        node_pointer TEXT NOT NULL,
        scope TEXT,
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE boundary_visits (
        session_id TEXT NOT NULL,
        visit_key TEXT NOT NULL CHECK (length(visit_key) = 64),
        identity_json TEXT NOT NULL,
        identity_sha256 TEXT NOT NULL CHECK (length(identity_sha256) = 64),
        status TEXT NOT NULL CHECK (
            status IN ('OBSERVED', 'PAUSED', 'PERMIT_RECORDED', 'PASSED')
        ),
        recorded_revision INTEGER NOT NULL CHECK (recorded_revision >= 1),
        arrived_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (session_id, visit_key),
        UNIQUE (session_id, identity_sha256),
        FOREIGN KEY (session_id) REFERENCES session_state (session_id)
            ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE permission_commands (
        command_id TEXT PRIMARY KEY NOT NULL CHECK (length(command_id) = 64),
        session_id TEXT NOT NULL,
        visit_key TEXT NOT NULL CHECK (length(visit_key) = 64),
        request_idempotency_sha256 TEXT NOT NULL
            CHECK (length(request_idempotency_sha256) = 64),
        command_kind TEXT NOT NULL CHECK (command_kind IN ('STEP', 'CONTINUE')),
        target_workflow_id TEXT NOT NULL,
        send_idempotency_key TEXT NOT NULL
            CHECK (length(send_idempotency_key) = 64),
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256) = 64),
        command_json TEXT NOT NULL,
        command_sha256 TEXT NOT NULL CHECK (length(command_sha256) = 64),
        recorded_revision INTEGER NOT NULL CHECK (recorded_revision >= 1),
        created_at TEXT NOT NULL,
        UNIQUE (session_id, request_idempotency_sha256),
        UNIQUE (session_id, visit_key),
        UNIQUE (send_idempotency_key),
        FOREIGN KEY (session_id) REFERENCES session_state (session_id)
            ON DELETE RESTRICT,
        FOREIGN KEY (session_id, visit_key)
            REFERENCES boundary_visits (session_id, visit_key)
            ON DELETE RESTRICT
    )
    """,
)


class DebugSessionError(RuntimeError):
    """Base class for sanitized debugger-store errors."""


class DebugSessionStorageUnavailable(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session storage is unavailable.")


class DebugSessionDatabaseMissing(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session database is missing.")


class DebugSessionSchemaError(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session database schema is invalid.")


class DebugSessionBindingMismatch(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session binding does not match.")


class DebugSessionInvalidMetadata(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session metadata is invalid.")


class DebugSessionConflict(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session state conflicts with the request.")


class DebugSessionStaleRevision(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session revision is stale.")


class DebugSessionNotFound(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session item was not found.")


class DebugSessionClosed(DebugSessionError):
    def __init__(self) -> None:
        super().__init__("Debug session is closed.")


@dataclass(frozen=True, slots=True, repr=False)
class DebugSessionBinding:
    run_binding: ExecutionCheckpointRunBinding = field(repr=False)
    target_workflow_id: str = field(repr=False)

    def __repr__(self) -> str:
        return "DebugSessionBinding(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class DebugSessionSnapshot:
    session_id: str = field(repr=False)
    state: DebugSessionState
    revision: int
    current_visit_key: str | None = field(repr=False)
    created_at: str = field(repr=False)
    updated_at: str = field(repr=False)
    closed_at: str | None = field(repr=False)

    def __repr__(self) -> str:
        return "DebugSessionSnapshot(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class DebugBreakpoint:
    breakpoint_id: str
    node_pointer: str = field(repr=False)
    scope: str | None = field(repr=False)
    enabled: bool

    def __repr__(self) -> str:
        return "DebugBreakpoint(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class InitialDebugBreakpoint:
    node_pointer: str = field(repr=False)
    scope: str | None = field(default=None, repr=False)
    enabled: bool = True

    def __repr__(self) -> str:
        return "InitialDebugBreakpoint(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class BreakpointMutationResult:
    breakpoint_id: str
    session_revision: int
    changed: bool
    enabled: bool | None

    def __repr__(self) -> str:
        return "BreakpointMutationResult(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class BoundaryVisitResult:
    visit_key: str
    status: BoundaryVisitStatus
    session_revision: int
    replay: bool

    @property
    def should_pause(self) -> bool:
        return self.status == "PAUSED"

    def __repr__(self) -> str:
        return "BoundaryVisitResult(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class BoundaryVisitPlan:
    visit_key: str = field(repr=False)
    identity_sha256: str = field(repr=False)
    expected_revision: int
    recorded_revision: int
    should_pause: bool
    capture_snapshot: bool
    replay: bool

    def __repr__(self) -> str:
        return "BoundaryVisitPlan(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class PausedBoundaryVisit:
    visit_key: str = field(repr=False)
    identity_sha256: str = field(repr=False)
    session_revision: int
    invocation: NodeInvocationIdentity = field(repr=False)

    def __repr__(self) -> str:
        return "PausedBoundaryVisit(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class PermissionCommandRecord:
    command_id: str
    visit_key: str = field(repr=False)
    command: PermissionKind
    target_workflow_id: str = field(repr=False)
    send_idempotency_key: str = field(repr=False)
    payload_json: str = field(repr=False)
    recorded_revision: int

    def __repr__(self) -> str:
        return "PermissionCommandRecord(<redacted>)"


class DebugSessionStore:
    """Explicitly initialized, run-local debug session SQLite store."""

    def __init__(
        self,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        target_workflow_id: str,
        *,
        _read_only: bool = False,
    ) -> None:
        try:
            self._run_directory = Path(run_directory)
            self._binding_json = _canonical_execution_binding(binding)
            self._binding = binding
            _validate_identifier(target_workflow_id)
            self._target_workflow_id = target_workflow_id
            self._target_workflow_id_sha256 = _sha256(canonical_json(target_workflow_id))
            self._binding_sha256 = _sha256(self._binding_json)
            self._read_only = _read_only
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionInvalidMetadata() from None

    def __repr__(self) -> str:
        mode = "read-only" if self._read_only else "writable"
        return f"DebugSessionStore(<{mode}>)"

    @classmethod
    def initialize_new_database(
        cls,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
        initial_breakpoints: tuple[InitialDebugBreakpoint, ...] = (),
        initialization_identity: str | None = None,
        _fault_injector: _FaultInjector | None = None,
    ) -> DebugSessionStore:
        """Create schema v1 and the initial ACTIVE session exactly once."""
        _validate_initial_breakpoints(initial_breakpoints)
        if initialization_identity is not None:
            _validate_sha256_value(initialization_identity)
        store = cls(run_directory, binding, target_workflow_id)
        root = store._resolve_run_directory()
        database = root / _DATABASE_NAME
        related_paths = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) or path.exists() for path in related_paths):
            raise DebugSessionConflict()
        try:
            if database.parent.resolve(strict=True) != root:
                raise DebugSessionStorageUnavailable()
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionStorageUnavailable() from None

        connection: sqlite3.Connection | None = None
        created_by_call = False
        initialized = False
        now = _utc_now()
        session_id = (
            uuid.uuid4().hex
            if initialization_identity is None
            else _debug_session_id(binding, target_workflow_id, initialization_identity)
        )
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
                "INSERT INTO store_meta VALUES (1, ?, ?, ?, ?, ?)",
                (
                    _SCHEMA_VERSION,
                    store._binding_sha256,
                    store._target_workflow_id,
                    store._target_workflow_id_sha256,
                    now,
                ),
            )
            binding_values = _binding_values(binding)
            connection.execute(
                """
                INSERT INTO run_binding (
                    run_id, workflow_id, execution_id, definition_id,
                    definition_revision, source_sha256, contract_sha256,
                    binding_digest, normalized_input_sha256, binding_json,
                    binding_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*binding_values, store._binding_json, store._binding_sha256),
            )
            connection.execute(
                """
                INSERT INTO session_state (
                    singleton, session_id, state, revision, current_visit_key,
                    created_at, updated_at, closed_at
                ) VALUES (1, ?, 'ACTIVE', 0, NULL, ?, ?, NULL)
                """,
                (session_id, now, now),
            )
            for breakpoint in initial_breakpoints:
                breakpoint_id = _breakpoint_id(
                    target_workflow_id,
                    breakpoint.node_pointer,
                    breakpoint.scope,
                )
                connection.execute(
                    """
                    INSERT INTO breakpoints (
                        breakpoint_id, node_pointer, scope, enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        breakpoint_id,
                        breakpoint.node_pointer,
                        breakpoint.scope,
                        int(breakpoint.enabled),
                        now,
                        now,
                    ),
                )
            connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            _fault_checkpoint(_fault_injector, "after_schema")
            _check_schema(connection)
            _check_integrity(connection)
            store._validate_binding(connection)
            store._read_session_snapshot(connection)
            _fault_checkpoint(_fault_injector, "before_commit")
            connection.execute("COMMIT")
            initialized = True
        except DebugSessionError:
            _rollback(connection)
            raise
        except Exception:
            _rollback(connection)
            raise DebugSessionStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    if initialized:
                        raise DebugSessionStorageUnavailable() from None
            if created_by_call and not initialized:
                _remove_created_database_files(related_paths)
        return store

    @classmethod
    def open_existing(
        cls,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
    ) -> DebugSessionStore:
        """Open an existing store without creating, repairing, or migrating it."""
        store = cls(run_directory, binding, target_workflow_id)
        store._verify_open(read_only=False)
        return store

    @classmethod
    def open_read_only(
        cls,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
    ) -> DebugSessionStore:
        """Open an existing database query-only; never create or repair it."""
        store = cls(run_directory, binding, target_workflow_id, _read_only=True)
        store._verify_open(read_only=True)
        return store

    @property
    def target_workflow_id(self) -> str:
        return self._target_workflow_id

    def read_binding(self) -> DebugSessionBinding:
        self._read(lambda connection: self._validate_binding(connection))
        return DebugSessionBinding(self._binding, self._target_workflow_id)

    def read_session(self) -> DebugSessionSnapshot:
        return self._read(self._read_session_snapshot)

    def list_breakpoints(self) -> tuple[DebugBreakpoint, ...]:
        def read(connection: sqlite3.Connection) -> tuple[DebugBreakpoint, ...]:
            rows = connection.execute("SELECT * FROM breakpoints ORDER BY breakpoint_id").fetchall()
            return tuple(_breakpoint_from_row(row, self._target_workflow_id) for row in rows)

        return self._read(read)

    def read_state(self) -> tuple[DebugSessionSnapshot, tuple[DebugBreakpoint, ...]]:
        """Read session revision and its breakpoints from one SQLite snapshot."""

        def read(
            connection: sqlite3.Connection,
        ) -> tuple[DebugSessionSnapshot, tuple[DebugBreakpoint, ...]]:
            session = self._read_session_snapshot(connection)
            rows = connection.execute("SELECT * FROM breakpoints ORDER BY breakpoint_id").fetchall()
            breakpoints = tuple(_breakpoint_from_row(row, self._target_workflow_id) for row in rows)
            return session, breakpoints

        return self._read(read)

    def add_breakpoint(
        self,
        node_pointer: str,
        *,
        expected_revision: int,
        scope: str | None = None,
        enabled: bool = True,
        _fault_injector: _FaultInjector | None = None,
    ) -> BreakpointMutationResult:
        _validate_identifier(node_pointer)
        if scope is not None:
            _validate_identifier(scope)
        _validate_bool(enabled)
        _validate_revision(expected_revision)
        breakpoint_id = _breakpoint_id(self._target_workflow_id, node_pointer, scope)

        def mutate(connection: sqlite3.Connection) -> BreakpointMutationResult:
            session = self._read_session_snapshot(connection)
            _ensure_open(session)
            row = connection.execute(
                "SELECT * FROM breakpoints WHERE breakpoint_id = ?", (breakpoint_id,)
            ).fetchone()
            if row is not None:
                current = _breakpoint_from_row(row, self._target_workflow_id)
                if (
                    current.node_pointer != node_pointer
                    or current.scope != scope
                    or current.enabled != enabled
                ):
                    raise DebugSessionConflict()
                return BreakpointMutationResult(
                    breakpoint_id=breakpoint_id,
                    session_revision=session.revision,
                    changed=False,
                    enabled=current.enabled,
                )
            _require_revision(session, expected_revision)
            now = _utc_now()
            connection.execute(
                """
                INSERT INTO breakpoints (
                    breakpoint_id, node_pointer, scope, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (breakpoint_id, node_pointer, scope, int(enabled), now, now),
            )
            _fault_checkpoint(_fault_injector, "after_breakpoint_write")
            revision = self._cas_revision(connection, expected_revision, now)
            _fault_checkpoint(_fault_injector, "after_session_update")
            return BreakpointMutationResult(breakpoint_id, revision, True, enabled)

        return self._write_transaction(mutate)

    def remove_breakpoint(
        self,
        breakpoint_id: str,
        *,
        expected_revision: int,
        _fault_injector: _FaultInjector | None = None,
    ) -> BreakpointMutationResult:
        _validate_sha256_value(breakpoint_id)
        _validate_revision(expected_revision)

        def mutate(connection: sqlite3.Connection) -> BreakpointMutationResult:
            session = self._read_session_snapshot(connection)
            _ensure_open(session)
            row = connection.execute(
                "SELECT * FROM breakpoints WHERE breakpoint_id = ?", (breakpoint_id,)
            ).fetchone()
            if row is None:
                return BreakpointMutationResult(breakpoint_id, session.revision, False, None)
            _breakpoint_from_row(row, self._target_workflow_id)
            _require_revision(session, expected_revision)
            connection.execute("DELETE FROM breakpoints WHERE breakpoint_id = ?", (breakpoint_id,))
            _fault_checkpoint(_fault_injector, "after_breakpoint_write")
            revision = self._cas_revision(connection, expected_revision, _utc_now())
            _fault_checkpoint(_fault_injector, "after_session_update")
            return BreakpointMutationResult(breakpoint_id, revision, True, None)

        return self._write_transaction(mutate)

    def set_breakpoint_enabled(
        self,
        breakpoint_id: str,
        enabled: bool,
        *,
        expected_revision: int,
        _fault_injector: _FaultInjector | None = None,
    ) -> BreakpointMutationResult:
        _validate_sha256_value(breakpoint_id)
        _validate_bool(enabled)
        _validate_revision(expected_revision)

        def mutate(connection: sqlite3.Connection) -> BreakpointMutationResult:
            session = self._read_session_snapshot(connection)
            _ensure_open(session)
            row = connection.execute(
                "SELECT * FROM breakpoints WHERE breakpoint_id = ?", (breakpoint_id,)
            ).fetchone()
            if row is None:
                raise DebugSessionNotFound()
            current = _breakpoint_from_row(row, self._target_workflow_id)
            if current.enabled is enabled:
                return BreakpointMutationResult(breakpoint_id, session.revision, False, enabled)
            _require_revision(session, expected_revision)
            connection.execute(
                "UPDATE breakpoints SET enabled = ?, updated_at = ? WHERE breakpoint_id = ?",
                (int(enabled), _utc_now(), breakpoint_id),
            )
            _fault_checkpoint(_fault_injector, "after_breakpoint_write")
            revision = self._cas_revision(connection, expected_revision, _utc_now())
            _fault_checkpoint(_fault_injector, "after_session_update")
            return BreakpointMutationResult(breakpoint_id, revision, True, enabled)

        return self._write_transaction(mutate)

    def enable_breakpoint(
        self, breakpoint_id: str, *, expected_revision: int
    ) -> BreakpointMutationResult:
        return self.set_breakpoint_enabled(breakpoint_id, True, expected_revision=expected_revision)

    def disable_breakpoint(
        self, breakpoint_id: str, *, expected_revision: int
    ) -> BreakpointMutationResult:
        return self.set_breakpoint_enabled(
            breakpoint_id, False, expected_revision=expected_revision
        )

    def record_boundary_visit(
        self,
        invocation: NodeInvocationIdentity,
        *,
        expected_revision: int,
        _fault_injector: _FaultInjector | None = None,
    ) -> BoundaryVisitResult:
        _validate_revision(expected_revision)
        identity_json = _identity_json(invocation)
        identity_sha256 = _sha256(identity_json)
        visit_key = _sha256(
            canonical_json(
                {
                    "domain": "codexbridge.debug.boundary-visit.v1",
                    "binding_sha256": self._binding_sha256,
                    "target_workflow_id": self._target_workflow_id,
                    "identity_sha256": identity_sha256,
                }
            )
        )

        def mutate(connection: sqlite3.Connection) -> BoundaryVisitResult:
            session = self._read_session_snapshot(connection)
            existing = connection.execute(
                "SELECT * FROM boundary_visits WHERE session_id = ? AND visit_key = ?",
                (session.session_id, visit_key),
            ).fetchone()
            if existing is not None:
                visit = _visit_from_row(existing, session.session_id)
                if (
                    visit.visit_key != visit_key
                    or visit.identity_json != identity_json
                    or visit.identity_sha256 != identity_sha256
                ):
                    raise DebugSessionConflict()
                return BoundaryVisitResult(visit_key, visit.status, session.revision, True)
            _ensure_open(session)
            _require_revision(session, expected_revision)
            if session.state == "PAUSED":
                raise DebugSessionConflict()

            step_after_permit = False
            if session.state == "PERMIT_RECORDED":
                if session.current_visit_key is None:
                    raise DebugSessionConflict()
                command_row = connection.execute(
                    """
                    SELECT * FROM permission_commands
                    WHERE session_id = ? AND visit_key = ?
                    """,
                    (session.session_id, session.current_visit_key),
                ).fetchone()
                if command_row is None:
                    raise DebugSessionConflict()
                command = _command_from_row(
                    command_row,
                    expected_binding_sha256=self._binding_sha256,
                    expected_target_workflow_id=self._target_workflow_id,
                    expected_run_id=self._binding.run_id,
                )
                step_after_permit = command.command == "STEP"

            if session.current_visit_key is not None:
                previous = connection.execute(
                    """
                    SELECT status FROM boundary_visits
                    WHERE session_id = ? AND visit_key = ?
                    """,
                    (session.session_id, session.current_visit_key),
                ).fetchone()
                if previous is None or previous["status"] not in {
                    "OBSERVED",
                    "PERMIT_RECORDED",
                }:
                    raise DebugSessionConflict()
                connection.execute(
                    """
                    UPDATE boundary_visits SET status = 'PASSED', updated_at = ?
                    WHERE session_id = ? AND visit_key = ?
                    """,
                    (_utc_now(), session.session_id, session.current_visit_key),
                )

            breakpoint_hit = (
                connection.execute(
                    """
                SELECT 1 FROM breakpoints
                WHERE enabled = 1 AND node_pointer = ?
                  AND (scope IS NULL OR scope = ?)
                LIMIT 1
                """,
                    (invocation.node_pointer, invocation.scope),
                ).fetchone()
                is not None
            )
            should_pause = step_after_permit or breakpoint_hit
            status: BoundaryVisitStatus = "PAUSED" if should_pause else "OBSERVED"
            next_revision = session.revision + 1
            now = _utc_now()
            connection.execute(
                """
                INSERT INTO boundary_visits (
                    session_id, visit_key, identity_json, identity_sha256, status,
                    recorded_revision, arrived_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.session_id,
                    visit_key,
                    identity_json,
                    identity_sha256,
                    status,
                    next_revision,
                    now,
                    now,
                ),
            )
            _fault_checkpoint(_fault_injector, "after_visit_write")
            state: DebugSessionState = "PAUSED" if should_pause else "ACTIVE"
            revision = self._cas_session(
                connection,
                session,
                expected_revision,
                state=state,
                current_visit_key=visit_key,
                now=now,
            )
            _fault_checkpoint(_fault_injector, "after_session_update")
            return BoundaryVisitResult(visit_key, status, revision, False)

        return self._write_transaction(mutate)

    def prepare_boundary_visit(self, invocation: NodeInvocationIdentity) -> BoundaryVisitPlan:
        """Predict one PRE visit and its revision before persisting inspect data."""
        identity_json = _identity_json(invocation)
        identity_sha256 = _sha256(identity_json)
        visit_key = _sha256(
            canonical_json(
                {
                    "domain": "codexbridge.debug.boundary-visit.v1",
                    "binding_sha256": self._binding_sha256,
                    "target_workflow_id": self._target_workflow_id,
                    "identity_sha256": identity_sha256,
                }
            )
        )

        def read(connection: sqlite3.Connection) -> BoundaryVisitPlan:
            connection.execute("BEGIN")
            try:
                session = self._read_session_snapshot(connection)
                existing = connection.execute(
                    "SELECT * FROM boundary_visits WHERE session_id = ? AND visit_key = ?",
                    (session.session_id, visit_key),
                ).fetchone()
                if existing is not None:
                    visit = _visit_from_row(existing, session.session_id)
                    if (
                        visit.identity_json != identity_json
                        or visit.identity_sha256 != identity_sha256
                    ):
                        raise DebugSessionConflict()
                    command = connection.execute(
                        "SELECT 1 FROM permission_commands WHERE session_id = ? AND visit_key = ?",
                        (session.session_id, visit_key),
                    ).fetchone()
                    capture_snapshot = visit.status in {"PAUSED", "PERMIT_RECORDED"} or (
                        visit.status == "PASSED" and command is not None
                    )
                    result = BoundaryVisitPlan(
                        visit_key=visit_key,
                        identity_sha256=identity_sha256,
                        expected_revision=session.revision,
                        recorded_revision=existing["recorded_revision"],
                        should_pause=visit.status == "PAUSED",
                        capture_snapshot=capture_snapshot,
                        replay=True,
                    )
                    connection.execute("COMMIT")
                    return result

                _ensure_open(session)
                if session.state == "PAUSED":
                    raise DebugSessionConflict()
                step_after_permit = False
                if session.state == "PERMIT_RECORDED":
                    if session.current_visit_key is None:
                        raise DebugSessionConflict()
                    command_row = connection.execute(
                        "SELECT * FROM permission_commands WHERE session_id = ? AND visit_key = ?",
                        (session.session_id, session.current_visit_key),
                    ).fetchone()
                    if command_row is None:
                        raise DebugSessionConflict()
                    command = _command_from_row(
                        command_row,
                        expected_binding_sha256=self._binding_sha256,
                        expected_target_workflow_id=self._target_workflow_id,
                        expected_run_id=self._binding.run_id,
                    )
                    step_after_permit = command.command == "STEP"
                breakpoint_hit = (
                    connection.execute(
                        """
                    SELECT 1 FROM breakpoints
                    WHERE enabled = 1 AND node_pointer = ?
                      AND (scope IS NULL OR scope = ?)
                    LIMIT 1
                    """,
                        (invocation.node_pointer, invocation.scope),
                    ).fetchone()
                    is not None
                )
                should_pause = step_after_permit or breakpoint_hit
                result = BoundaryVisitPlan(
                    visit_key=visit_key,
                    identity_sha256=identity_sha256,
                    expected_revision=session.revision,
                    recorded_revision=session.revision + 1,
                    should_pause=should_pause,
                    capture_snapshot=should_pause,
                    replay=False,
                )
                connection.execute("COMMIT")
                return result
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

        return self._read(read)

    def read_paused_boundary_visit(
        self, visit_key: str, *, expected_revision: int
    ) -> PausedBoundaryVisit:
        _validate_sha256_value(visit_key)
        _validate_revision(expected_revision)

        def read(connection: sqlite3.Connection) -> PausedBoundaryVisit:
            connection.execute("BEGIN")
            try:
                session = self._read_session_snapshot(connection)
                if (
                    session.state != "PAUSED"
                    or session.revision != expected_revision
                    or session.current_visit_key != visit_key
                ):
                    raise DebugSessionConflict()
                row = connection.execute(
                    "SELECT * FROM boundary_visits WHERE session_id = ? AND visit_key = ?",
                    (session.session_id, visit_key),
                ).fetchone()
                if row is None:
                    raise DebugSessionNotFound()
                visit = _visit_from_row(row, session.session_id)
                if visit.status != "PAUSED" or row["recorded_revision"] != session.revision:
                    raise DebugSessionConflict()
                identity_value = parse_strict_json(visit.identity_json)
                invocation = _identity_from_value(identity_value)
                result = PausedBoundaryVisit(
                    visit_key=visit_key,
                    identity_sha256=visit.identity_sha256,
                    session_revision=session.revision,
                    invocation=invocation,
                )
                connection.execute("COMMIT")
                return result
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

        return self._read(read)

    def read_boundary_visit(self, visit_key: str) -> BoundaryVisitResult:
        _validate_sha256_value(visit_key)

        def read(connection: sqlite3.Connection) -> BoundaryVisitResult:
            session = self._read_session_snapshot(connection)
            row = connection.execute(
                "SELECT * FROM boundary_visits WHERE session_id = ? AND visit_key = ?",
                (session.session_id, visit_key),
            ).fetchone()
            if row is None:
                raise DebugSessionNotFound()
            visit = _visit_from_row(row, session.session_id)
            return BoundaryVisitResult(visit_key, visit.status, session.revision, True)

        return self._read(read)

    def read_pending_permission_command(self) -> PermissionCommandRecord:
        """Read the persisted command for retry with its original DBOS key."""

        def read(connection: sqlite3.Connection) -> PermissionCommandRecord:
            session = self._read_session_snapshot(connection)
            if session.state != "PERMIT_RECORDED" or session.current_visit_key is None:
                raise DebugSessionNotFound()
            row = connection.execute(
                """
                SELECT * FROM permission_commands
                WHERE session_id = ? AND visit_key = ?
                """,
                (session.session_id, session.current_visit_key),
            ).fetchone()
            if row is None:
                raise DebugSessionConflict()
            return _command_from_row(
                row,
                expected_binding_sha256=self._binding_sha256,
                expected_target_workflow_id=self._target_workflow_id,
                expected_run_id=self._binding.run_id,
            )

        return self._read(read)

    def read_permission_command_for_visit(
        self,
        visit_key: str,
        *,
        idempotency_key: str | None = None,
    ) -> PermissionCommandRecord | None:
        """Read a visit's persisted permit, including one already marked PASSED."""
        _validate_sha256_value(visit_key)
        request_key_sha256 = (
            None if idempotency_key is None else _idempotency_digest(idempotency_key)
        )

        def read(connection: sqlite3.Connection) -> PermissionCommandRecord | None:
            session = self._read_session_snapshot(connection)
            visit = connection.execute(
                """
                SELECT 1 FROM boundary_visits
                WHERE session_id = ? AND visit_key = ?
                """,
                (session.session_id, visit_key),
            ).fetchone()
            if visit is None:
                raise DebugSessionNotFound()
            row = connection.execute(
                """
                SELECT * FROM permission_commands
                WHERE session_id = ? AND visit_key = ?
                """,
                (session.session_id, visit_key),
            ).fetchone()
            if row is None:
                return None
            if (
                request_key_sha256 is not None
                and row["request_idempotency_sha256"] != request_key_sha256
            ):
                raise DebugSessionStaleRevision()
            return _command_from_row(
                row,
                expected_binding_sha256=self._binding_sha256,
                expected_target_workflow_id=self._target_workflow_id,
                expected_run_id=self._binding.run_id,
            )

        return self._read(read)

    def record_permission_command(
        self,
        visit_key: str,
        command: PermissionKind,
        *,
        expected_revision: int,
        idempotency_key: str,
        _fault_injector: _FaultInjector | None = None,
    ) -> PermissionCommandRecord:
        _validate_sha256_value(visit_key)
        _validate_permission_kind(command)
        _validate_revision(expected_revision)
        request_key_sha256 = _idempotency_digest(idempotency_key)

        def mutate(connection: sqlite3.Connection) -> PermissionCommandRecord:
            session = self._read_session_snapshot(connection)
            existing = connection.execute(
                """
                SELECT * FROM permission_commands
                WHERE session_id = ? AND request_idempotency_sha256 = ?
                """,
                (session.session_id, request_key_sha256),
            ).fetchone()
            if existing is not None:
                record = _command_from_row(
                    existing,
                    expected_binding_sha256=self._binding_sha256,
                    expected_target_workflow_id=self._target_workflow_id,
                    expected_run_id=self._binding.run_id,
                )
                if record.visit_key != visit_key or record.command != command:
                    raise DebugSessionConflict()
                if session.state != "PERMIT_RECORDED" or session.current_visit_key != visit_key:
                    raise DebugSessionStaleRevision()
                return record

            _ensure_open(session)
            if session.current_visit_key != visit_key:
                raise DebugSessionStaleRevision()
            prior = connection.execute(
                """
                SELECT command_id FROM permission_commands
                WHERE session_id = ? AND visit_key = ?
                """,
                (session.session_id, visit_key),
            ).fetchone()
            if prior is not None:
                raise DebugSessionConflict()
            if session.state != "PAUSED":
                raise DebugSessionStaleRevision()
            _require_revision(session, expected_revision)

            command_id = _sha256(
                canonical_json(
                    {
                        "domain": "codexbridge.debug.permission-command.v1",
                        "session_id": session.session_id,
                        "request_idempotency_sha256": request_key_sha256,
                    }
                )
            )
            send_key = _sha256(
                canonical_json(
                    {
                        "domain": "codexbridge.debug.dbos-send.v1",
                        "session_id": session.session_id,
                        "request_idempotency_sha256": request_key_sha256,
                    }
                )
            )
            visit_row = connection.execute(
                """
                SELECT identity_sha256, status FROM boundary_visits
                WHERE session_id = ? AND visit_key = ?
                """,
                (session.session_id, visit_key),
            ).fetchone()
            if visit_row is None or visit_row["status"] != "PAUSED":
                raise DebugSessionConflict()
            recorded_revision = session.revision + 1
            command_value = {
                "version": 1,
                "session_id": session.session_id,
                "run_id": self._binding.run_id,
                "binding_sha256": self._binding_sha256,
                "target_workflow_id": self._target_workflow_id,
                "visit_key": visit_key,
                "identity_sha256": visit_row["identity_sha256"],
                "command": command,
                "send_idempotency_key": send_key,
            }
            command_json = canonical_json(command_value)
            now = _utc_now()
            connection.execute(
                """
                INSERT INTO permission_commands (
                    command_id, session_id, visit_key,
                    request_idempotency_sha256, command_kind,
                    target_workflow_id, send_idempotency_key, binding_sha256,
                    command_json, command_sha256, recorded_revision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    command_id,
                    session.session_id,
                    visit_key,
                    request_key_sha256,
                    command,
                    self._target_workflow_id,
                    send_key,
                    self._binding_sha256,
                    command_json,
                    _sha256(command_json),
                    recorded_revision,
                    now,
                ),
            )
            _fault_checkpoint(_fault_injector, "after_command_write")
            connection.execute(
                """
                UPDATE boundary_visits SET status = 'PERMIT_RECORDED', updated_at = ?
                WHERE session_id = ? AND visit_key = ? AND status = 'PAUSED'
                """,
                (now, session.session_id, visit_key),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise DebugSessionConflict()
            self._cas_session(
                connection,
                session,
                expected_revision,
                state="PERMIT_RECORDED",
                current_visit_key=visit_key,
                now=now,
            )
            _fault_checkpoint(_fault_injector, "after_session_update")
            return PermissionCommandRecord(
                command_id,
                visit_key,
                command,
                self._target_workflow_id,
                send_key,
                command_json,
                recorded_revision,
            )

        return self._write_transaction(mutate)

    def close(
        self,
        *,
        expected_revision: int,
        _fault_injector: _FaultInjector | None = None,
    ) -> DebugSessionSnapshot:
        _validate_revision(expected_revision)

        def mutate(connection: sqlite3.Connection) -> DebugSessionSnapshot:
            session = self._read_session_snapshot(connection)
            if session.state == "CLOSED":
                return session
            _require_revision(session, expected_revision)
            now = _utc_now()
            cursor = connection.execute(
                """
                UPDATE session_state
                SET state = 'CLOSED', revision = revision + 1,
                    updated_at = ?, closed_at = ?
                WHERE singleton = 1 AND revision = ? AND state != 'CLOSED'
                """,
                (now, now, expected_revision),
            )
            if cursor.rowcount != 1:
                raise DebugSessionStaleRevision()
            _fault_checkpoint(_fault_injector, "after_session_update")
            return self._read_session_snapshot(connection)

        return self._write_transaction(mutate)

    def close_after_success(
        self,
        *,
        expected_revision: int,
        _fault_injector: _FaultInjector | None = None,
    ) -> DebugSessionSnapshot:
        """Close a completed workflow's session and pass its final visit atomically."""
        _validate_revision(expected_revision)

        def mutate(connection: sqlite3.Connection) -> DebugSessionSnapshot:
            session = self._read_session_snapshot(connection)
            if session.state == "CLOSED":
                return session
            _require_revision(session, expected_revision)
            if session.state == "PAUSED":
                raise DebugSessionConflict()

            if session.current_visit_key is not None:
                visit_row = connection.execute(
                    """
                    SELECT status FROM boundary_visits
                    WHERE session_id = ? AND visit_key = ?
                    """,
                    (session.session_id, session.current_visit_key),
                ).fetchone()
                expected_status = {
                    "ACTIVE": "OBSERVED",
                    "PERMIT_RECORDED": "PERMIT_RECORDED",
                }.get(session.state)
                if visit_row is None or visit_row["status"] != expected_status:
                    raise DebugSessionConflict()
                if session.state == "PERMIT_RECORDED":
                    command_row = connection.execute(
                        """
                        SELECT * FROM permission_commands
                        WHERE session_id = ? AND visit_key = ?
                        """,
                        (session.session_id, session.current_visit_key),
                    ).fetchone()
                    if command_row is None:
                        raise DebugSessionConflict()
                    _command_from_row(
                        command_row,
                        expected_binding_sha256=self._binding_sha256,
                        expected_target_workflow_id=self._target_workflow_id,
                        expected_run_id=self._binding.run_id,
                    )
                connection.execute(
                    """
                    UPDATE boundary_visits SET status = 'PASSED', updated_at = ?
                    WHERE session_id = ? AND visit_key = ? AND status = ?
                    """,
                    (
                        _utc_now(),
                        session.session_id,
                        session.current_visit_key,
                        expected_status,
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise DebugSessionConflict()
                _fault_checkpoint(_fault_injector, "after_terminal_visit_update")

            now = _utc_now()
            cursor = connection.execute(
                """
                UPDATE session_state
                SET state = 'CLOSED', revision = revision + 1,
                    updated_at = ?, closed_at = ?
                WHERE singleton = 1 AND revision = ? AND state != 'CLOSED'
                """,
                (now, now, expected_revision),
            )
            if cursor.rowcount != 1:
                raise DebugSessionStaleRevision()
            _fault_checkpoint(_fault_injector, "after_session_update")
            return self._read_session_snapshot(connection)

        return self._write_transaction(mutate)

    def _cas_revision(
        self, connection: sqlite3.Connection, expected_revision: int, now: str
    ) -> int:
        cursor = connection.execute(
            """
            UPDATE session_state SET revision = revision + 1, updated_at = ?
            WHERE singleton = 1 AND revision = ? AND state != 'CLOSED'
            """,
            (now, expected_revision),
        )
        if cursor.rowcount != 1:
            raise DebugSessionStaleRevision()
        return expected_revision + 1

    def _cas_session(
        self,
        connection: sqlite3.Connection,
        session: DebugSessionSnapshot,
        expected_revision: int,
        *,
        state: DebugSessionState,
        current_visit_key: str,
        now: str,
    ) -> int:
        if session.revision != expected_revision:
            raise DebugSessionStaleRevision()
        cursor = connection.execute(
            """
            UPDATE session_state
            SET state = ?, revision = revision + 1,
                current_visit_key = ?, updated_at = ?
            WHERE singleton = 1 AND revision = ? AND state != 'CLOSED'
            """,
            (state, current_visit_key, now, expected_revision),
        )
        if cursor.rowcount != 1:
            raise DebugSessionStaleRevision()
        return expected_revision + 1

    def _read_session_snapshot(self, connection: sqlite3.Connection) -> DebugSessionSnapshot:
        rows = connection.execute("SELECT * FROM session_state").fetchall()
        if len(rows) != 1:
            raise DebugSessionSchemaError()
        session = _session_from_row(rows[0])
        if session.state in {"PAUSED", "PERMIT_RECORDED"} and session.current_visit_key is None:
            raise DebugSessionStorageUnavailable()
        if session.current_visit_key is not None:
            row = connection.execute(
                """
                SELECT * FROM boundary_visits
                WHERE session_id = ? AND visit_key = ?
                """,
                (session.session_id, session.current_visit_key),
            ).fetchone()
            if row is None:
                raise DebugSessionStorageUnavailable()
            visit = _visit_from_row(row, session.session_id)
            expected_status = {
                "ACTIVE": "OBSERVED",
                "PAUSED": "PAUSED",
                "PERMIT_RECORDED": "PERMIT_RECORDED",
            }.get(session.state)
            if expected_status is not None and visit.status != expected_status:
                raise DebugSessionStorageUnavailable()
        return session

    def _validate_binding(self, connection: sqlite3.Connection) -> None:
        try:
            meta = connection.execute("SELECT * FROM store_meta").fetchall()
            rows = connection.execute("SELECT * FROM run_binding").fetchall()
            if len(meta) != 1 or len(rows) != 1:
                raise ValueError
            meta_row = meta[0]
            binding_row = rows[0]
            parsed = parse_strict_json(binding_row["binding_json"])
            if (
                meta_row["singleton"] != 1
                or meta_row["schema_version"] != _SCHEMA_VERSION
                or meta_row["binding_sha256"] != self._binding_sha256
                or meta_row["target_workflow_id"] != self._target_workflow_id
                or meta_row["target_workflow_id_sha256"] != self._target_workflow_id_sha256
                or _sha256(canonical_json(meta_row["target_workflow_id"]))
                != meta_row["target_workflow_id_sha256"]
                or binding_row["binding_json"] != self._binding_json
                or binding_row["binding_sha256"] != self._binding_sha256
                or _sha256(binding_row["binding_json"]) != binding_row["binding_sha256"]
                or canonical_json(parsed) != binding_row["binding_json"]
                or tuple(binding_row[name] for name in _BINDING_COLUMNS)
                != _binding_values(self._binding)
                or type(meta_row["created_at"]) is not str
                or not _is_timestamp(meta_row["created_at"])
            ):
                raise ValueError
        except Exception:
            raise DebugSessionBindingMismatch() from None

    def _verify_open(self, *, read_only: bool) -> None:
        connection: sqlite3.Connection | None = None
        try:
            database = self._database_path()
            if read_only:
                connection = _read_connection(database)
            else:
                connection = self._write_connection()
            _check_schema(connection)
            _check_integrity(connection)
            self._validate_binding(connection)
            self._read_session_snapshot(connection)
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

    def _resolve_run_directory(self) -> Path:
        candidate = self._run_directory.expanduser()
        if _is_symlink_or_junction(candidate):
            raise DebugSessionStorageUnavailable()
        try:
            if not candidate.exists() or not candidate.is_dir():
                raise DebugSessionStorageUnavailable()
            root = candidate.resolve(strict=True)
            if not root.is_dir():
                raise DebugSessionStorageUnavailable()
            return root
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionStorageUnavailable() from None

    def _database_path(self) -> Path:
        root = self._resolve_run_directory()
        database = root / _DATABASE_NAME
        related_paths = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) for path in related_paths):
            raise DebugSessionStorageUnavailable()
        if not database.exists() or not database.is_file():
            raise DebugSessionDatabaseMissing()
        try:
            if (
                database.parent.resolve(strict=True) != root
                or database.resolve(strict=True).parent != root
            ):
                raise DebugSessionStorageUnavailable()
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionStorageUnavailable() from None
        return database

    def _write_connection(self) -> sqlite3.Connection:
        if self._read_only:
            raise DebugSessionConflict()
        try:
            database = self._database_path()
            connection = sqlite3.connect(
                database.resolve(strict=True).as_uri() + "?mode=rw",
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            _configure_write_connection(connection)
            return connection
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionStorageUnavailable() from None

    def _read(self, action: Callable[[sqlite3.Connection], _Result]) -> _Result:
        connection: sqlite3.Connection | None = None
        try:
            connection = _read_connection(self._database_path())
            _check_schema(connection)
            self._validate_binding(connection)
            return action(connection)
        except DebugSessionError:
            raise
        except Exception:
            raise DebugSessionStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

    def _write_transaction(self, action: Callable[[sqlite3.Connection], _Result]) -> _Result:
        if self._read_only:
            raise DebugSessionConflict()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._write_connection()
            connection.execute("BEGIN IMMEDIATE")
            _check_schema(connection)
            self._validate_binding(connection)
            result = action(connection)
            connection.execute("COMMIT")
            return result
        except DebugSessionError:
            _rollback(connection)
            raise
        except Exception:
            _rollback(connection)
            raise DebugSessionStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass


_BINDING_COLUMNS = (
    "run_id",
    "workflow_id",
    "execution_id",
    "definition_id",
    "definition_revision",
    "source_sha256",
    "contract_sha256",
    "binding_digest",
    "normalized_input_sha256",
)


def _check_schema(connection: sqlite3.Connection) -> None:
    try:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int or version[0] != _SCHEMA_VERSION:
            raise ValueError
        expected = {
            ("table", _object_name(statement), _normalize_sql(statement))
            for statement in _CREATE_STATEMENTS
        }
        actual = {
            (row["type"], row["name"], _normalize_sql(row["sql"]))
            for row in connection.execute(
                """
                SELECT type, name, sql FROM sqlite_master
                WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name
                """
            ).fetchall()
        }
        if actual != expected:
            raise ValueError
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
        if journal_mode is None or str(journal_mode[0]).casefold() != "wal":
            raise ValueError
    except Exception:
        raise DebugSessionSchemaError() from None


def _check_integrity(connection: sqlite3.Connection) -> None:
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        if len(integrity) != 1 or integrity[0][0] != "ok":
            raise ValueError
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError
    except Exception:
        raise DebugSessionStorageUnavailable() from None


def _object_name(statement: str) -> str:
    match = re.match(r"\s*CREATE TABLE\s+([a-z_]+)", statement, re.IGNORECASE)
    if match is None:
        raise ValueError
    return match.group(1)


def _normalize_sql(statement: object) -> str:
    if type(statement) is not str:
        raise ValueError
    return re.sub(r"\s+", " ", statement).strip().casefold()


def _binding_values(binding: ExecutionCheckpointRunBinding) -> tuple[Any, ...]:
    return tuple(getattr(binding, name) for name in _BINDING_COLUMNS)


def _identity_json(identity: NodeInvocationIdentity) -> str:
    try:
        if type(identity) is not NodeInvocationIdentity:
            raise ValueError
        for identifier in (
            identity.execution_id,
            identity.definition_id,
            identity.node_pointer,
            identity.invocation_id,
            identity.scope,
        ):
            _validate_identifier(identifier)
        if (
            type(identity.definition_revision) is not int
            or identity.definition_revision < 1
            or type(identity.ordinal) is not int
            or identity.ordinal < 0
            or type(identity.iteration_vector) is not tuple
            or any(type(item) is not int or item < 0 for item in identity.iteration_vector)
        ):
            raise ValueError
        value = {
            "execution_id": identity.execution_id,
            "definition_id": identity.definition_id,
            "definition_revision": identity.definition_revision,
            "node_pointer": identity.node_pointer,
            "iteration_vector": list(identity.iteration_vector),
            "invocation_id": identity.invocation_id,
            "ordinal": identity.ordinal,
            "scope": identity.scope,
        }
        return canonical_json(value)
    except Exception:
        raise DebugSessionInvalidMetadata() from None


def _validate_identity_value(value: Any) -> None:
    _identity_from_value(value)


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
        if type(vector) is not list:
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
        if _identity_json(identity) != canonical_json(value):
            raise ValueError
        return identity
    except Exception:
        raise DebugSessionStorageUnavailable() from None


@dataclass(frozen=True, slots=True, repr=False)
class _StoredVisit:
    visit_key: str = field(repr=False)
    identity_json: str = field(repr=False)
    identity_sha256: str = field(repr=False)
    status: BoundaryVisitStatus

    def __repr__(self) -> str:
        return "_StoredVisit(<redacted>)"


def _visit_from_row(row: sqlite3.Row, session_id: str) -> _StoredVisit:
    try:
        visit_key = row["visit_key"]
        identity_json = row["identity_json"]
        identity_sha256 = row["identity_sha256"]
        status = row["status"]
        identity = parse_strict_json(identity_json)
        if (
            row["session_id"] != session_id
            or not _is_sha256(visit_key)
            or not _is_sha256(identity_sha256)
            or _sha256(identity_json) != identity_sha256
            or canonical_json(identity) != identity_json
            or type(identity) is not dict
            or status not in _VISIT_STATES
            or type(row["recorded_revision"]) is not int
            or row["recorded_revision"] < 1
            or not _is_timestamp(row["arrived_at"])
            or not _is_timestamp(row["updated_at"])
        ):
            raise ValueError
        _validate_identity_value(identity)
        return _StoredVisit(
            visit_key, identity_json, identity_sha256, cast(BoundaryVisitStatus, status)
        )
    except Exception:
        raise DebugSessionStorageUnavailable() from None


def _session_from_row(row: sqlite3.Row) -> DebugSessionSnapshot:
    try:
        state = row["state"]
        current_visit = row["current_visit_key"]
        closed_at = row["closed_at"]
        if (
            row["singleton"] != 1
            or type(row["session_id"]) is not str
            or not row["session_id"]
            or state not in _SESSION_STATES
            or type(row["revision"]) is not int
            or row["revision"] < 0
            or (current_visit is not None and not _is_sha256(current_visit))
            or not _is_timestamp(row["created_at"])
            or not _is_timestamp(row["updated_at"])
            or (state == "CLOSED") != (closed_at is not None)
            or (closed_at is not None and not _is_timestamp(closed_at))
        ):
            raise ValueError
        return DebugSessionSnapshot(
            row["session_id"],
            cast(DebugSessionState, state),
            row["revision"],
            current_visit,
            row["created_at"],
            row["updated_at"],
            closed_at,
        )
    except Exception:
        raise DebugSessionStorageUnavailable() from None


def _breakpoint_id(target_workflow_id: str, node_pointer: str, scope: str | None) -> str:
    return _sha256(
        canonical_json(
            {
                "domain": "codexbridge.debug.breakpoint.v1",
                "target_workflow_id": target_workflow_id,
                "node_pointer": node_pointer,
                "scope": scope,
            }
        )
    )


def _debug_session_id(
    binding: ExecutionCheckpointRunBinding,
    target_workflow_id: str,
    initialization_identity: str,
) -> str:
    return _sha256(
        canonical_json(
            {
                "domain": "codexbridge.debug.session-initialization.v1",
                "run_id": binding.run_id,
                "binding_digest": binding.binding_digest,
                "target_workflow_id": target_workflow_id,
                "initialization_identity": initialization_identity,
            }
        )
    )[:32]


def _breakpoint_from_row(row: sqlite3.Row, target_workflow_id: str) -> DebugBreakpoint:
    try:
        breakpoint_id = row["breakpoint_id"]
        pointer = row["node_pointer"]
        scope = row["scope"]
        enabled = row["enabled"]
        _validate_identifier(pointer)
        if scope is not None:
            _validate_identifier(scope)
        if (
            breakpoint_id != _breakpoint_id(target_workflow_id, pointer, scope)
            or type(enabled) is not int
            or enabled not in (0, 1)
            or not _is_timestamp(row["created_at"])
            or not _is_timestamp(row["updated_at"])
        ):
            raise ValueError
        return DebugBreakpoint(breakpoint_id, pointer, scope, bool(enabled))
    except Exception:
        raise DebugSessionStorageUnavailable() from None


def _command_from_row(
    row: sqlite3.Row,
    *,
    expected_binding_sha256: str,
    expected_target_workflow_id: str,
    expected_run_id: str,
) -> PermissionCommandRecord:
    try:
        command_json = row["command_json"]
        parsed = parse_strict_json(command_json)
        command = row["command_kind"]
        command_id = row["command_id"]
        session_id = row["session_id"]
        visit_key = row["visit_key"]
        target = row["target_workflow_id"]
        send_key = row["send_idempotency_key"]
        binding_sha256 = row["binding_sha256"]
        request_idempotency_sha256 = row["request_idempotency_sha256"]
        expected_command_id = _sha256(
            canonical_json(
                {
                    "domain": "codexbridge.debug.permission-command.v1",
                    "session_id": session_id,
                    "request_idempotency_sha256": request_idempotency_sha256,
                }
            )
        )
        expected_send_key = _sha256(
            canonical_json(
                {
                    "domain": "codexbridge.debug.dbos-send.v1",
                    "session_id": session_id,
                    "request_idempotency_sha256": request_idempotency_sha256,
                }
            )
        )
        if (
            type(parsed) is not dict
            or canonical_json(parsed) != command_json
            or _sha256(command_json) != row["command_sha256"]
            or not _is_sha256(request_idempotency_sha256)
            or command_id != expected_command_id
            or not _is_sha256(visit_key)
            or send_key != expected_send_key
            or binding_sha256 != expected_binding_sha256
            or target != expected_target_workflow_id
            or type(session_id) is not str
            or not session_id
            or command not in _PERMISSION_KINDS
            or set(parsed)
            != {
                "version",
                "session_id",
                "run_id",
                "binding_sha256",
                "target_workflow_id",
                "visit_key",
                "identity_sha256",
                "command",
                "send_idempotency_key",
            }
            or type(parsed.get("version")) is not int
            or parsed.get("version") != 1
            or parsed.get("session_id") != session_id
            or parsed.get("run_id") != expected_run_id
            or parsed.get("command") != command
            or parsed.get("visit_key") != visit_key
            or parsed.get("target_workflow_id") != target
            or parsed.get("send_idempotency_key") != send_key
            or parsed.get("binding_sha256") != binding_sha256
            or not _is_sha256(parsed.get("identity_sha256"))
            or type(row["recorded_revision"]) is not int
            or row["recorded_revision"] < 1
            or not _is_timestamp(row["created_at"])
        ):
            raise ValueError
        return PermissionCommandRecord(
            command_id,
            visit_key,
            cast(PermissionKind, command),
            target,
            send_key,
            command_json,
            row["recorded_revision"],
        )
    except Exception:
        raise DebugSessionStorageUnavailable() from None


def _require_revision(session: DebugSessionSnapshot, expected: int) -> None:
    if session.revision != expected:
        raise DebugSessionStaleRevision()


def _ensure_open(session: DebugSessionSnapshot) -> None:
    if session.state == "CLOSED":
        raise DebugSessionClosed()


def _validate_identifier(value: object) -> None:
    if (
        type(value) is not str
        or not value
        or len(value) > _MAX_IDENTIFIER_LENGTH
        or value.strip() != value
    ):
        raise DebugSessionInvalidMetadata()
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        raise DebugSessionInvalidMetadata() from None


def _validate_revision(value: object) -> None:
    if type(value) is not int or value < 0:
        raise DebugSessionInvalidMetadata()


def _validate_initial_breakpoints(value: object) -> None:
    if type(value) is not tuple:
        raise DebugSessionInvalidMetadata()
    identities: set[tuple[str, str | None]] = set()
    for breakpoint in value:
        if type(breakpoint) is not InitialDebugBreakpoint:
            raise DebugSessionInvalidMetadata()
        _validate_identifier(breakpoint.node_pointer)
        if breakpoint.scope is not None:
            _validate_identifier(breakpoint.scope)
        _validate_bool(breakpoint.enabled)
        identity = (breakpoint.node_pointer, breakpoint.scope)
        if identity in identities:
            raise DebugSessionInvalidMetadata()
        identities.add(identity)


def _validate_bool(value: object) -> None:
    if type(value) is not bool:
        raise DebugSessionInvalidMetadata()


def _validate_sha256_value(value: object) -> None:
    if not _is_sha256(value):
        raise DebugSessionInvalidMetadata()


def _validate_permission_kind(value: object) -> None:
    if type(value) is not str or value not in _PERMISSION_KINDS:
        raise DebugSessionInvalidMetadata()


def _idempotency_digest(value: object) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > _MAX_IDEMPOTENCY_KEY_LENGTH
        or value.strip() != value
    ):
        raise DebugSessionInvalidMetadata()
    try:
        return _sha256(value)
    except Exception:
        raise DebugSessionInvalidMetadata() from None


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="strict")).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _is_timestamp(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.utcoffset() == UTC.utcoffset(parsed)
    except (ValueError, TypeError, OverflowError):
        return False


def _fault_checkpoint(injector: _FaultInjector | None, name: str) -> None:
    if injector is not None:
        injector(name)
