"""Run-local append-only store for effective Workflow execution checkpoints.

The store is deliberately independent from workflow execution and DBOS. Callers
provide already-established run and invocation identities; this module stores
those identities and JSON evidence without reconstructing runtime state.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from .contracts import canonical_json, parse_strict_json
from .strict_variables import (
    _check_integrity,
    _configure_write_connection,
    _database_related_paths,
    _expect_empty_database,
    _is_symlink_or_junction,
    _read_connection,
    _rollback,
)

_DATABASE_NAME = "execution_checkpoints.sqlite"
_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 10_000
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_VALUE_ORIGINS = frozenset({"EXECUTED", "REUSED", "PINNED", "REPARSED", "MOCKED", "SKIPPED"})
_CHECKPOINT_KINDS = frozenset({"PRE", "POST"})
_MAX_PAGE_SIZE = 1_000
_Result = TypeVar("_Result")


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"


_MISSING = _Missing()

_CREATE_STATEMENTS = (
    """
    CREATE TABLE store_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        schema_version INTEGER NOT NULL CHECK (schema_version = 1),
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256) = 64),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE run_binding (
        run_id TEXT PRIMARY KEY,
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
    CREATE TABLE node_invocations (
        run_id TEXT NOT NULL,
        invocation_key TEXT NOT NULL CHECK (length(invocation_key) = 64),
        identity_json TEXT NOT NULL,
        identity_sha256 TEXT NOT NULL CHECK (length(identity_sha256) = 64),
        execution_id TEXT NOT NULL,
        definition_id TEXT NOT NULL,
        definition_revision INTEGER NOT NULL CHECK (definition_revision > 0),
        node_pointer TEXT NOT NULL,
        iteration_vector_json TEXT NOT NULL,
        invocation_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
        scope TEXT NOT NULL,
        PRIMARY KEY (run_id, invocation_key),
        UNIQUE (
            run_id, execution_id, definition_id, definition_revision,
            node_pointer, iteration_vector_json, invocation_id, ordinal, scope
        ),
        FOREIGN KEY (run_id) REFERENCES run_binding (run_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE payloads (
        run_id TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
        payload_json TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL CHECK (payload_bytes >= 0),
        PRIMARY KEY (run_id, payload_sha256),
        FOREIGN KEY (run_id) REFERENCES run_binding (run_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE checkpoints (
        checkpoint_id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL,
        invocation_key TEXT NOT NULL,
        checkpoint_kind TEXT NOT NULL CHECK (checkpoint_kind IN ('PRE', 'POST')),
        input_origin TEXT,
        output_origin TEXT,
        input_payload_sha256 TEXT,
        output_payload_sha256 TEXT,
        variables_payload_sha256 TEXT,
        control_payload_sha256 TEXT,
        next_position_payload_sha256 TEXT,
        evidence_sha256 TEXT NOT NULL CHECK (length(evidence_sha256) = 64),
        checkpoint_sha256 TEXT NOT NULL CHECK (length(checkpoint_sha256) = 64),
        created_at TEXT NOT NULL,
        UNIQUE (run_id, invocation_key, checkpoint_kind),
        FOREIGN KEY (run_id, invocation_key)
            REFERENCES node_invocations (run_id, invocation_key) ON DELETE RESTRICT,
        FOREIGN KEY (run_id, input_payload_sha256)
            REFERENCES payloads (run_id, payload_sha256) ON DELETE RESTRICT,
        FOREIGN KEY (run_id, output_payload_sha256)
            REFERENCES payloads (run_id, payload_sha256) ON DELETE RESTRICT,
        FOREIGN KEY (run_id, variables_payload_sha256)
            REFERENCES payloads (run_id, payload_sha256) ON DELETE RESTRICT,
        FOREIGN KEY (run_id, control_payload_sha256)
            REFERENCES payloads (run_id, payload_sha256) ON DELETE RESTRICT,
        FOREIGN KEY (run_id, next_position_payload_sha256)
            REFERENCES payloads (run_id, payload_sha256) ON DELETE RESTRICT,
        CHECK (
            (checkpoint_kind = 'PRE'
             AND input_origin IN (
                 'EXECUTED', 'REUSED', 'PINNED', 'REPARSED', 'MOCKED', 'SKIPPED'
             )
             AND output_origin IS NULL
             AND output_payload_sha256 IS NULL
             AND next_position_payload_sha256 IS NULL)
            OR
            (checkpoint_kind = 'POST'
             AND input_origin IS NULL
             AND output_origin IN (
                 'EXECUTED', 'REUSED', 'PINNED', 'REPARSED', 'MOCKED', 'SKIPPED'
             )
             AND input_payload_sha256 IS NULL)
        )
    )
    """,
    """
    CREATE TABLE evidence_refs (
        checkpoint_id INTEGER NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
        evidence_type TEXT NOT NULL,
        identity_json TEXT NOT NULL,
        identity_sha256 TEXT NOT NULL CHECK (length(identity_sha256) = 64),
        digest_sha256 TEXT NOT NULL CHECK (length(digest_sha256) = 64),
        PRIMARY KEY (checkpoint_id, ordinal),
        FOREIGN KEY (checkpoint_id)
            REFERENCES checkpoints (checkpoint_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE run_lineage (
        lineage_id TEXT PRIMARY KEY CHECK (length(lineage_id) = 64),
        run_id TEXT NOT NULL,
        source_run_id TEXT NOT NULL,
        source_binding_digest TEXT NOT NULL
            CHECK (length(source_binding_digest) = 64),
        source_checkpoint_identity_json TEXT NOT NULL,
        source_checkpoint_identity_sha256 TEXT NOT NULL
            CHECK (length(source_checkpoint_identity_sha256) = 64),
        source_checkpoint_kind TEXT NOT NULL
            CHECK (source_checkpoint_kind IN ('PRE', 'POST')),
        source_checkpoint_sha256 TEXT NOT NULL
            CHECK (length(source_checkpoint_sha256) = 64),
        lineage_sha256 TEXT NOT NULL CHECK (length(lineage_sha256) = 64),
        created_at TEXT NOT NULL,
        UNIQUE (run_id, lineage_id),
        FOREIGN KEY (run_id) REFERENCES run_binding (run_id) ON DELETE RESTRICT
    )
    """,
)

_IMMUTABLE_TABLES = (
    "store_meta",
    "run_binding",
    "node_invocations",
    "payloads",
    "checkpoints",
    "evidence_refs",
    "run_lineage",
)
_IMMUTABILITY_TRIGGERS = tuple(
    statement
    for table_name in _IMMUTABLE_TABLES
    for operation in ("UPDATE", "DELETE")
    for statement in (
        f"""
        CREATE TRIGGER immutable_{table_name}_{operation.casefold()}
        BEFORE {operation} ON {table_name}
        BEGIN
            SELECT RAISE(ABORT, 'append-only');
        END
        """,
    )
)
_ALL_CREATE_STATEMENTS = (*_CREATE_STATEMENTS, *_IMMUTABILITY_TRIGGERS)


class ExecutionCheckpointError(RuntimeError):
    """Base class for value-free execution checkpoint errors."""

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"


class ExecutionCheckpointInvalidMetadata(ExecutionCheckpointError):
    """Caller supplied an invalid identity or JSON value."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint metadata is invalid.")


class ExecutionCheckpointDatabaseMissing(ExecutionCheckpointError):
    """The required run-local database does not exist."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint database is missing.")


class ExecutionCheckpointStorageUnavailable(ExecutionCheckpointError):
    """The run-local database cannot be safely accessed."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint storage is unavailable.")


class ExecutionCheckpointSchemaError(ExecutionCheckpointError):
    """The database schema is unsupported or damaged."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint schema is invalid.")


class ExecutionCheckpointBindingMismatch(ExecutionCheckpointError):
    """Stored and expected run bindings differ."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint run binding does not match.")


class ExecutionCheckpointIntegrityError(ExecutionCheckpointError):
    """Stored checkpoint data or digest validation failed."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint data integrity validation failed.")


class ExecutionCheckpointConflict(ExecutionCheckpointError):
    """An immutable checkpoint identity already has different content."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint identity conflicts with stored content.")


class ExecutionCheckpointCapacityExceeded(ExecutionCheckpointError):
    """A configured logical checkpoint-store limit was exceeded."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint capacity limit exceeded.")


class ExecutionCheckpointReadOnly(ExecutionCheckpointError):
    """A write was requested from a read-only store."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint store is read-only.")


class ExecutionCheckpointNotFound(ExecutionCheckpointError):
    """A requested checkpoint or payload is not present."""

    def __init__(self) -> None:
        super().__init__("Execution checkpoint record was not found.")


ValueOrigin = Literal["EXECUTED", "REUSED", "PINNED", "REPARSED", "MOCKED", "SKIPPED"]
CheckpointKind = Literal["PRE", "POST"]
_FaultInjector = Callable[[str], None]


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionCheckpointRunBinding:
    run_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    execution_id: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    source_sha256: str = field(repr=False)
    contract_sha256: str = field(repr=False)
    binding_digest: str = field(repr=False)
    normalized_input_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "ExecutionCheckpointRunBinding(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class NodeInvocationIdentity:
    execution_id: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    node_pointer: str = field(repr=False)
    iteration_vector: tuple[int, ...] = field(repr=False)
    invocation_id: str = field(repr=False)
    ordinal: int = field(repr=False)
    scope: str = field(repr=False)

    def __repr__(self) -> str:
        return "NodeInvocationIdentity(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class VersionedControlPayload:
    version: int = field(repr=False)
    state: Any = field(repr=False)

    def __repr__(self) -> str:
        return "VersionedControlPayload(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class EvidenceReference:
    evidence_type: str = field(repr=False)
    identity: Any = field(repr=False)
    digest_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "EvidenceReference(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class CheckpointValue:
    present: bool = field(repr=False)
    value: Any = field(repr=False)

    def __repr__(self) -> str:
        return f"CheckpointValue(present={self.present})"


@dataclass(frozen=True, slots=True, repr=False)
class VersionedControlSnapshot:
    version: int | None = field(repr=False)
    present: bool = field(repr=False)
    state: Any = field(repr=False)

    def __repr__(self) -> str:
        return f"VersionedControlSnapshot(version={self.version}, present={self.present})"


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionCheckpointRecord:
    checkpoint_id: int = field(repr=False)
    invocation: NodeInvocationIdentity = field(repr=False)
    kind: CheckpointKind = field(repr=False)
    effective_input: CheckpointValue | None = field(repr=False)
    effective_output: CheckpointValue | None = field(repr=False)
    variables: CheckpointValue = field(repr=False)
    control: VersionedControlSnapshot = field(repr=False)
    next_position: CheckpointValue | None = field(repr=False)
    input_origin: ValueOrigin | None = field(repr=False)
    output_origin: ValueOrigin | None = field(repr=False)
    evidence_refs: tuple[EvidenceReference, ...] = field(repr=False)
    checkpoint_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            "ExecutionCheckpointRecord("
            f"kind={self.kind!r}, evidence_count={len(self.evidence_refs)})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionCheckpointLineageRecord:
    lineage_id: str = field(repr=False)
    source_run_id: str = field(repr=False)
    source_checkpoint_kind: CheckpointKind = field(repr=False)
    source_checkpoint_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "ExecutionCheckpointLineageRecord(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionCheckpointStoreInspection:
    run_id: str = field(repr=False)
    workflow_id: str = field(repr=False)
    execution_id: str = field(repr=False)
    definition_id: str = field(repr=False)
    definition_revision: int = field(repr=False)
    schema_version: int = field(repr=False)
    invocation_count: int = field(repr=False)
    checkpoint_count: int = field(repr=False)
    unique_payload_count: int = field(repr=False)
    unique_payload_bytes: int = field(repr=False)
    lineage_count: int = field(repr=False)

    def __repr__(self) -> str:
        return (
            "ExecutionCheckpointStoreInspection("
            f"checkpoint_count={self.checkpoint_count}, "
            f"unique_payload_count={self.unique_payload_count})"
        )


@dataclass(frozen=True, slots=True)
class _ExecutionCheckpointLimits:
    max_payload_bytes: int = 16 * 1024 * 1024
    max_unique_payload_bytes: int = 256 * 1024 * 1024
    max_checkpoints: int = 100_000

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value <= 0
            for value in (
                self.max_payload_bytes,
                self.max_unique_payload_bytes,
                self.max_checkpoints,
            )
        ):
            raise ExecutionCheckpointInvalidMetadata()


class ExecutionCheckpointStore:
    """Explicitly initialized run-local SQLite checkpoint store."""

    def __init__(
        self,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        _read_only: bool = False,
        _limits: _ExecutionCheckpointLimits | None = None,
    ) -> None:
        self._run_directory = Path(run_directory)
        self._binding = binding
        self._binding_json = _canonical_binding(binding)
        self._binding_sha256 = _sha256(self._binding_json)
        self._read_only = _read_only
        self._limits = _ExecutionCheckpointLimits() if _limits is None else _limits

    def __repr__(self) -> str:
        mode = "read-only" if self._read_only else "writable"
        return f"ExecutionCheckpointStore(<{mode}>)"

    @classmethod
    def initialize_new_database(
        cls,
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        _limits: _ExecutionCheckpointLimits | None = None,
        _fault_injector: _FaultInjector | None = None,
    ) -> ExecutionCheckpointStore:
        """Create the schema and binding once; refuse any existing DB or sidecar."""
        store = cls(run_directory, binding, _limits=_limits)
        root = store._resolve_run_directory()
        database = root / _DATABASE_NAME
        related_paths = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) or path.exists() for path in related_paths):
            raise ExecutionCheckpointConflict()
        if database.parent.resolve(strict=True) != root:
            raise ExecutionCheckpointStorageUnavailable()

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
            for statement in _ALL_CREATE_STATEMENTS:
                connection.execute(statement)
            now = _utc_now()
            connection.execute(
                "INSERT INTO store_meta VALUES (1, ?, ?, ?)",
                (_SCHEMA_VERSION, store._binding_sha256, now),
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
            connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            _fault_checkpoint(_fault_injector, "after_schema")
            _check_schema(connection)
            _check_integrity(connection)
            _validate_binding(connection, binding, store._binding_json, store._binding_sha256)
            _fault_checkpoint(_fault_injector, "before_commit")
            connection.execute("COMMIT")
            initialized = True
        except ExecutionCheckpointError:
            _rollback(connection)
            raise
        except Exception:
            _rollback(connection)
            raise ExecutionCheckpointStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    if initialized:
                        raise ExecutionCheckpointStorageUnavailable() from None
            if created_by_call and not initialized:
                _remove_created_files(related_paths)
        return store

    @classmethod
    def open_existing(
        cls,
        run_directory: Path,
        expected_binding: ExecutionCheckpointRunBinding,
        *,
        _limits: _ExecutionCheckpointLimits | None = None,
    ) -> ExecutionCheckpointStore:
        """Open a required existing database for appends, without repair or migration."""
        store = cls(run_directory, expected_binding, _limits=_limits)
        store._verify_open(read_only=False)
        return store

    @classmethod
    def open_read_only(
        cls,
        run_directory: Path,
        expected_binding: ExecutionCheckpointRunBinding,
        *,
        _limits: _ExecutionCheckpointLimits | None = None,
    ) -> ExecutionCheckpointStore:
        """Open an existing store query-only; never create, repair, or migrate it."""
        store = cls(run_directory, expected_binding, _read_only=True, _limits=_limits)
        store._verify_open(read_only=True)
        return store

    def read_binding(self) -> ExecutionCheckpointRunBinding:
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
        return self._binding

    def append_pre(
        self,
        invocation: NodeInvocationIdentity,
        *,
        effective_input: Any = _MISSING,
        variables: Any = _MISSING,
        control: VersionedControlPayload | object = _MISSING,
        input_origin: ValueOrigin,
        _fault_injector: _FaultInjector | None = None,
    ) -> ExecutionCheckpointRecord:
        """Append the immutable effective PRE state for an invocation."""
        prepared = _prepare_invocation(invocation)
        input_payload = _optional_payload(effective_input)
        variables_payload = _optional_payload(variables)
        control_payload = _control_payload(control)
        _validate_origin(input_origin)
        return self._append_checkpoint(
            prepared,
            "PRE",
            input_payload=input_payload,
            variables_payload=variables_payload,
            control_payload=control_payload,
            input_origin=input_origin,
            output_origin=None,
            next_position_payload=None,
            evidence=(),
            fault_injector=_fault_injector,
        )

    def append_post(
        self,
        invocation: NodeInvocationIdentity,
        *,
        effective_output: Any = _MISSING,
        variables: Any = _MISSING,
        control: VersionedControlPayload | object = _MISSING,
        next_position: Any = _MISSING,
        output_origin: ValueOrigin,
        evidence_refs: Iterable[EvidenceReference] = (),
        _fault_injector: _FaultInjector | None = None,
    ) -> ExecutionCheckpointRecord:
        """Append POST state and typed evidence refs atomically after its PRE."""
        prepared = _prepare_invocation(invocation)
        output_payload = _optional_payload(effective_output)
        variables_payload = _optional_payload(variables)
        control_payload = _control_payload(control)
        next_payload = _optional_payload(next_position)
        _validate_origin(output_origin)
        evidence = _prepare_evidence(evidence_refs)
        return self._append_checkpoint(
            prepared,
            "POST",
            input_payload=None,
            output_payload=output_payload,
            variables_payload=variables_payload,
            control_payload=control_payload,
            input_origin=None,
            output_origin=output_origin,
            next_position_payload=next_payload,
            evidence=evidence,
            fault_injector=_fault_injector,
        )

    def get_checkpoint(
        self, invocation: NodeInvocationIdentity, kind: CheckpointKind
    ) -> ExecutionCheckpointRecord:
        prepared = _prepare_invocation(invocation)
        _validate_checkpoint_kind(kind)
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            row = connection.execute(
                """
                SELECT c.*, n.identity_json, n.identity_sha256, n.execution_id,
                       n.definition_id, n.definition_revision, n.node_pointer,
                       n.iteration_vector_json, n.invocation_id, n.ordinal, n.scope
                FROM checkpoints AS c
                JOIN node_invocations AS n
                  ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key
                WHERE c.run_id = ? AND c.invocation_key = ? AND c.checkpoint_kind = ?
                """,
                (self._binding.run_id, prepared.key, kind),
            ).fetchone()
            if row is None:
                raise ExecutionCheckpointNotFound()
            return _read_checkpoint_row(connection, row, prepared)

    def list_invocations(
        self,
        *,
        node_pointer: str | None = None,
        iteration_vector: list[int] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[NodeInvocationIdentity, ...]:
        """Page identities in PRE order without loading checkpoint payloads."""
        _validate_page(limit, offset)
        vector = None
        if iteration_vector is not None:
            if type(iteration_vector) is not list or any(
                type(i) is not int or i < 0 for i in iteration_vector
            ):
                raise ExecutionCheckpointInvalidMetadata()
            vector = _json(iteration_vector)
        if node_pointer is not None:
            try:
                _validate_identifier(node_pointer)
            except ValueError:
                raise ExecutionCheckpointInvalidMetadata() from None
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            rows = connection.execute(
                """
                SELECT n.*
                FROM checkpoints AS c
                JOIN node_invocations AS n
                  ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key
                WHERE c.run_id = ? AND c.checkpoint_kind = 'PRE'
                  AND (? IS NULL OR n.node_pointer = ?)
                  AND (? IS NULL OR n.iteration_vector_json = ?)
                ORDER BY c.checkpoint_id
                LIMIT ? OFFSET ?
                """,
                (self._binding.run_id, node_pointer, node_pointer, vector, vector, limit, offset),
            )
            return tuple(_invocation_from_row(row) for row in rows)

    def list_checkpoints(
        self, *, limit: int = 100, offset: int = 0
    ) -> tuple[ExecutionCheckpointRecord, ...]:
        _validate_page(limit, offset)
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            rows = connection.execute(
                """
                SELECT c.*, n.identity_json, n.identity_sha256, n.execution_id,
                       n.definition_id, n.definition_revision, n.node_pointer,
                       n.iteration_vector_json, n.invocation_id, n.ordinal, n.scope
                FROM checkpoints AS c
                JOIN node_invocations AS n
                  ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key
                WHERE c.run_id = ?
                ORDER BY c.checkpoint_id
                LIMIT ? OFFSET ?
                """,
                (self._binding.run_id, limit, offset),
            ).fetchall()
            records: list[ExecutionCheckpointRecord] = []
            for row in rows:
                invocation = _invocation_from_row(row)
                prepared = _prepare_invocation(invocation)
                records.append(_read_checkpoint_row(connection, row, prepared))
            return tuple(records)

    def read_payload(self, payload_sha256: str) -> Any:
        if not _is_sha256(payload_sha256):
            raise ExecutionCheckpointInvalidMetadata()
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            row = connection.execute(
                "SELECT * FROM payloads WHERE run_id = ? AND payload_sha256 = ?",
                (self._binding.run_id, payload_sha256),
            ).fetchone()
            if row is None:
                raise ExecutionCheckpointNotFound()
            return _read_payload_row(row, self._limits)

    def inspect(self) -> ExecutionCheckpointStoreInspection:
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            payload_summary = connection.execute(
                """
                SELECT COUNT(*) AS item_count, COALESCE(SUM(payload_bytes), 0) AS byte_count
                FROM payloads WHERE run_id = ?
                """,
                (self._binding.run_id,),
            ).fetchone()
            counts: dict[str, int] = {}
            for name, table in (
                ("invocation_count", "node_invocations"),
                ("checkpoint_count", "checkpoints"),
                ("lineage_count", "run_lineage"),
            ):
                row = connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE run_id = ?",
                    (self._binding.run_id,),
                ).fetchone()
                counts[name] = int(row[0])
            if (
                counts["checkpoint_count"] > self._limits.max_checkpoints
                or int(payload_summary["byte_count"]) > self._limits.max_unique_payload_bytes
            ):
                raise ExecutionCheckpointIntegrityError()
            return ExecutionCheckpointStoreInspection(
                run_id=self._binding.run_id,
                workflow_id=self._binding.workflow_id,
                execution_id=self._binding.execution_id,
                definition_id=self._binding.definition_id,
                definition_revision=self._binding.definition_revision,
                schema_version=_SCHEMA_VERSION,
                invocation_count=counts["invocation_count"],
                checkpoint_count=counts["checkpoint_count"],
                unique_payload_count=int(payload_summary["item_count"]),
                unique_payload_bytes=int(payload_summary["byte_count"]),
                lineage_count=counts["lineage_count"],
            )

    def append_lineage(
        self,
        *,
        source_run_id: str,
        source_binding_digest: str,
        source_checkpoint_identity: NodeInvocationIdentity,
        source_checkpoint_kind: CheckpointKind,
        source_checkpoint_sha256: str,
        _fault_injector: _FaultInjector | None = None,
    ) -> ExecutionCheckpointLineageRecord:
        """Record a value-free reference to an immutable source checkpoint."""
        _validate_identifier(source_run_id)
        if (
            source_run_id == self._binding.run_id
            or not _is_sha256(source_binding_digest)
            or not _is_sha256(source_checkpoint_sha256)
        ):
            raise ExecutionCheckpointInvalidMetadata()
        _validate_checkpoint_kind(source_checkpoint_kind)
        source = _prepare_invocation(source_checkpoint_identity)
        identity = {
            "source_run_id": source_run_id,
            "source_binding_digest": source_binding_digest,
            "source_checkpoint_identity": source.value,
            "source_checkpoint_kind": source_checkpoint_kind,
            "source_checkpoint_sha256": source_checkpoint_sha256,
        }
        identity_json = _json(identity)
        identity_sha256 = _sha256(identity_json)
        lineage_id = identity_sha256
        row_values = (
            lineage_id,
            self._binding.run_id,
            source_run_id,
            source_binding_digest,
            source.json,
            source.digest,
            source_checkpoint_kind,
            source_checkpoint_sha256,
            identity_sha256,
            _utc_now(),
        )

        def append(connection: sqlite3.Connection) -> ExecutionCheckpointLineageRecord:
            existing = connection.execute(
                "SELECT * FROM run_lineage WHERE lineage_id = ?", (lineage_id,)
            ).fetchone()
            if existing is not None:
                _validate_lineage_row(existing, self._binding.run_id)
                if (
                    existing["lineage_sha256"] != identity_sha256
                    or existing["source_run_id"] != source_run_id
                    or existing["source_checkpoint_sha256"] != source_checkpoint_sha256
                    or existing["source_binding_digest"] != source_binding_digest
                    or existing["source_checkpoint_identity_json"] != source.json
                    or existing["source_checkpoint_kind"] != source_checkpoint_kind
                ):
                    raise ExecutionCheckpointConflict()
                return _lineage_from_row(existing)
            connection.execute(
                """
                INSERT INTO run_lineage (
                    lineage_id, run_id, source_run_id, source_binding_digest,
                    source_checkpoint_identity_json,
                    source_checkpoint_identity_sha256, source_checkpoint_kind,
                    source_checkpoint_sha256, lineage_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row_values,
            )
            _fault_checkpoint(_fault_injector, "after_lineage")
            row = connection.execute(
                "SELECT * FROM run_lineage WHERE lineage_id = ?", (lineage_id,)
            ).fetchone()
            if row is None:
                raise ExecutionCheckpointIntegrityError()
            _validate_lineage_row(row, self._binding.run_id)
            return _lineage_from_row(row)

        return self._write_transaction(append)

    def list_lineage(
        self, *, limit: int = 100, offset: int = 0
    ) -> tuple[ExecutionCheckpointLineageRecord, ...]:
        _validate_page(limit, offset)
        with self._read_connection() as connection:
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            rows = connection.execute(
                """
                SELECT * FROM run_lineage WHERE run_id = ?
                ORDER BY lineage_id LIMIT ? OFFSET ?
                """,
                (self._binding.run_id, limit, offset),
            ).fetchall()
            for row in rows:
                _validate_lineage_row(row, self._binding.run_id)
            return tuple(_lineage_from_row(row) for row in rows)

    def _append_checkpoint(
        self,
        invocation: _PreparedInvocation,
        kind: CheckpointKind,
        *,
        input_payload: _PreparedPayload | None = None,
        output_payload: _PreparedPayload | None = None,
        variables_payload: _PreparedPayload | None,
        control_payload: _PreparedPayload | None,
        input_origin: ValueOrigin | None,
        output_origin: ValueOrigin | None,
        next_position_payload: _PreparedPayload | None,
        evidence: tuple[_PreparedEvidence, ...],
        fault_injector: _FaultInjector | None,
    ) -> ExecutionCheckpointRecord:
        self._ensure_writable()
        evidence_digest = _evidence_list_digest(evidence)
        payloads = {
            "input": input_payload,
            "output": output_payload,
            "variables": variables_payload,
            "control": control_payload,
            "next_position": next_position_payload,
        }
        payload_hashes = {
            name: None if value is None else value.digest for name, value in payloads.items()
        }
        checkpoint_digest = _checkpoint_digest(
            invocation.digest,
            kind,
            payload_hashes,
            input_origin,
            output_origin,
            evidence_digest,
        )

        def append(connection: sqlite3.Connection) -> ExecutionCheckpointRecord:
            invocation_row = connection.execute(
                """
                SELECT * FROM node_invocations
                WHERE run_id = ? AND invocation_key = ?
                """,
                (self._binding.run_id, invocation.key),
            ).fetchone()
            if kind == "POST" and invocation_row is None:
                raise ExecutionCheckpointConflict()
            if invocation_row is not None:
                _validate_invocation_row(invocation_row, invocation)
            else:
                connection.execute(
                    """
                    INSERT INTO node_invocations (
                        run_id, invocation_key, identity_json, identity_sha256,
                        execution_id, definition_id, definition_revision,
                        node_pointer, iteration_vector_json, invocation_id,
                        ordinal, scope
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self._binding.run_id,
                        invocation.key,
                        invocation.json,
                        invocation.digest,
                        invocation.identity.execution_id,
                        invocation.identity.definition_id,
                        invocation.identity.definition_revision,
                        invocation.identity.node_pointer,
                        _json(list(invocation.identity.iteration_vector)),
                        invocation.identity.invocation_id,
                        invocation.identity.ordinal,
                        invocation.identity.scope,
                    ),
                )

            if kind == "POST":
                pre_row = connection.execute(
                    """
                    SELECT c.*, n.identity_json, n.identity_sha256, n.execution_id,
                           n.definition_id, n.definition_revision, n.node_pointer,
                           n.iteration_vector_json, n.invocation_id, n.ordinal, n.scope
                    FROM checkpoints AS c
                    JOIN node_invocations AS n
                      ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key
                    WHERE c.run_id = ? AND c.invocation_key = ?
                      AND c.checkpoint_kind = 'PRE'
                    """,
                    (self._binding.run_id, invocation.key),
                ).fetchone()
                if pre_row is None:
                    raise ExecutionCheckpointConflict()
                _read_checkpoint_row(connection, pre_row, invocation)

            existing = connection.execute(
                """
                SELECT c.*, n.identity_json, n.identity_sha256, n.execution_id,
                       n.definition_id, n.definition_revision, n.node_pointer,
                       n.iteration_vector_json, n.invocation_id, n.ordinal, n.scope
                FROM checkpoints AS c
                JOIN node_invocations AS n
                  ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key
                WHERE c.run_id = ? AND c.invocation_key = ?
                  AND c.checkpoint_kind = ?
                """,
                (self._binding.run_id, invocation.key, kind),
            ).fetchone()
            if existing is not None:
                record = _read_checkpoint_row(connection, existing, invocation)
                if record.checkpoint_sha256 != checkpoint_digest:
                    raise ExecutionCheckpointConflict()
                if (
                    kind == "POST"
                    and _evidence_list_digest(_prepare_evidence(record.evidence_refs))
                    != evidence_digest
                ):
                    raise ExecutionCheckpointConflict()
                return record

            count_row = connection.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE run_id = ?",
                (self._binding.run_id,),
            ).fetchone()
            if count_row is None or int(count_row[0]) >= self._limits.max_checkpoints:
                raise ExecutionCheckpointCapacityExceeded()

            _check_payload_capacity(connection, self._binding.run_id, payloads, self._limits)
            _fault_checkpoint(fault_injector, "before_payloads")
            for payload in payloads.values():
                if payload is not None:
                    _insert_payload(connection, self._binding.run_id, payload, self._limits)
            _fault_checkpoint(fault_injector, "after_payloads")

            cursor = connection.execute(
                """
                INSERT INTO checkpoints (
                    run_id, invocation_key, checkpoint_kind, input_origin,
                    output_origin, input_payload_sha256, output_payload_sha256,
                    variables_payload_sha256, control_payload_sha256,
                    next_position_payload_sha256, evidence_sha256,
                    checkpoint_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._binding.run_id,
                    invocation.key,
                    kind,
                    input_origin,
                    output_origin,
                    payload_hashes["input"],
                    payload_hashes["output"],
                    payload_hashes["variables"],
                    payload_hashes["control"],
                    payload_hashes["next_position"],
                    evidence_digest,
                    checkpoint_digest,
                    _utc_now(),
                ),
            )
            if cursor.lastrowid is None:
                raise ExecutionCheckpointIntegrityError()
            checkpoint_id = cursor.lastrowid
            _fault_checkpoint(fault_injector, "after_checkpoint")
            for ordinal, item in enumerate(evidence):
                connection.execute(
                    """
                    INSERT INTO evidence_refs (
                        checkpoint_id, ordinal, evidence_type, identity_json,
                        identity_sha256, digest_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        checkpoint_id,
                        ordinal,
                        item.evidence_type,
                        item.identity_json,
                        item.identity_sha256,
                        item.digest_sha256,
                    ),
                )
            _fault_checkpoint(fault_injector, "after_evidence")
            row = connection.execute(
                """
                SELECT c.*, n.identity_json, n.identity_sha256, n.execution_id,
                       n.definition_id, n.definition_revision, n.node_pointer,
                       n.iteration_vector_json, n.invocation_id, n.ordinal, n.scope
                FROM checkpoints AS c
                JOIN node_invocations AS n
                  ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key
                WHERE c.checkpoint_id = ?
                """,
                (checkpoint_id,),
            ).fetchone()
            if row is None:
                raise ExecutionCheckpointIntegrityError()
            record = _read_checkpoint_row(connection, row, invocation)
            _fault_checkpoint(fault_injector, "before_commit")
            return record

        return self._write_transaction(append)

    def _write_transaction(self, action: Callable[[sqlite3.Connection], _Result]) -> _Result:
        self._ensure_writable()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._write_connection()
            connection.execute("BEGIN IMMEDIATE")
            _check_schema(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)
            result = action(connection)
            connection.execute("COMMIT")
            return result
        except ExecutionCheckpointError:
            _rollback(connection)
            raise
        except Exception:
            _rollback(connection)
            raise ExecutionCheckpointStorageUnavailable() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

    def _verify_open(self, *, read_only: bool) -> None:
        with self._connection(read_only=read_only) as connection:
            _check_schema(connection)
            _check_integrity(connection)
            _validate_binding(connection, self._binding, self._binding_json, self._binding_sha256)

    def _resolve_run_directory(self) -> Path:
        candidate = self._run_directory.expanduser()
        if _is_symlink_or_junction(candidate):
            raise ExecutionCheckpointStorageUnavailable()
        try:
            if not candidate.exists() or not candidate.is_dir():
                raise ExecutionCheckpointDatabaseMissing()
            root = candidate.resolve(strict=True)
            if not root.is_dir():
                raise ExecutionCheckpointStorageUnavailable()
            return root
        except ExecutionCheckpointError:
            raise
        except Exception:
            raise ExecutionCheckpointStorageUnavailable() from None

    def _database_path(self) -> Path:
        root = self._resolve_run_directory()
        database = root / _DATABASE_NAME
        related_paths = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) for path in related_paths):
            raise ExecutionCheckpointStorageUnavailable()
        if not database.exists() or not database.is_file():
            raise ExecutionCheckpointDatabaseMissing()
        try:
            if (
                database.parent.resolve(strict=True) != root
                or database.resolve(strict=True).parent != root
            ):
                raise ExecutionCheckpointStorageUnavailable()
        except ExecutionCheckpointError:
            raise
        except Exception:
            raise ExecutionCheckpointStorageUnavailable() from None
        return database

    def _connection(self, *, read_only: bool) -> _ConnectionContext:
        return _ConnectionContext(self._database_path(), read_only=read_only)

    def _read_connection(self) -> _ConnectionContext:
        return self._connection(read_only=True)

    def _write_connection(self) -> sqlite3.Connection:
        database = self._database_path()
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                database.resolve(strict=True).as_uri() + "?mode=rw",
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            mode = connection.execute("PRAGMA journal_mode").fetchone()
            if mode is None or str(mode[0]).casefold() != "wal":
                raise ValueError
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            return connection
        except Exception:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
            raise ExecutionCheckpointStorageUnavailable() from None

    def _ensure_writable(self) -> None:
        if self._read_only:
            raise ExecutionCheckpointReadOnly()


class _ConnectionContext:
    def __init__(self, database: Path, *, read_only: bool) -> None:
        self._database = database
        self._read_only = read_only
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        try:
            if self._read_only:
                connection = _read_connection(self._database)
            else:
                connection = sqlite3.connect(
                    self._database.resolve(strict=True).as_uri() + "?mode=rw",
                    uri=True,
                    timeout=_BUSY_TIMEOUT_MS / 1000,
                    isolation_level=None,
                )
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                connection.execute("PRAGMA query_only=ON")
            connection.row_factory = sqlite3.Row
            self._connection = connection
            return connection
        except ExecutionCheckpointError:
            raise
        except Exception:
            raise ExecutionCheckpointStorageUnavailable() from None

    def __exit__(self, error_type: Any, error: Any, traceback: Any) -> Literal[False]:
        if self._connection is not None:
            try:
                self._connection.close()
            except sqlite3.Error:
                pass
        return False


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedInvocation:
    identity: NodeInvocationIdentity = field(repr=False)
    value: dict[str, Any] = field(repr=False)
    json: str = field(repr=False)
    digest: str = field(repr=False)
    key: str = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedPayload:
    json: str = field(repr=False)
    digest: str = field(repr=False)
    size: int = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedEvidence:
    evidence_type: str = field(repr=False)
    identity_json: str = field(repr=False)
    identity_sha256: str = field(repr=False)
    digest_sha256: str = field(repr=False)

    def as_value(self) -> dict[str, Any]:
        return {
            "evidence_type": self.evidence_type,
            "identity": parse_strict_json(self.identity_json),
            "digest_sha256": self.digest_sha256,
        }


def _canonical_binding(binding: ExecutionCheckpointRunBinding) -> str:
    if not isinstance(binding, ExecutionCheckpointRunBinding):
        raise ExecutionCheckpointInvalidMetadata()
    try:
        _validate_identifier(binding.run_id)
        _validate_identifier(binding.workflow_id)
        _validate_identifier(binding.execution_id)
        _validate_identifier(binding.definition_id)
        if type(binding.definition_revision) is not int or binding.definition_revision <= 0:
            raise ValueError
        for digest in (
            binding.source_sha256,
            binding.contract_sha256,
            binding.binding_digest,
            binding.normalized_input_sha256,
        ):
            if not _is_sha256(digest):
                raise ValueError
        return _json(_binding_to_dict(binding))
    except Exception:
        raise ExecutionCheckpointInvalidMetadata() from None


def _binding_to_dict(binding: ExecutionCheckpointRunBinding) -> dict[str, Any]:
    return {
        "run_id": binding.run_id,
        "workflow_id": binding.workflow_id,
        "execution_id": binding.execution_id,
        "definition_id": binding.definition_id,
        "definition_revision": binding.definition_revision,
        "source_sha256": binding.source_sha256,
        "contract_sha256": binding.contract_sha256,
        "binding_digest": binding.binding_digest,
        "normalized_input_sha256": binding.normalized_input_sha256,
    }


def _binding_values(binding: ExecutionCheckpointRunBinding) -> tuple[Any, ...]:
    return (
        binding.run_id,
        binding.workflow_id,
        binding.execution_id,
        binding.definition_id,
        binding.definition_revision,
        binding.source_sha256,
        binding.contract_sha256,
        binding.binding_digest,
        binding.normalized_input_sha256,
    )


def _prepare_invocation(identity: NodeInvocationIdentity) -> _PreparedInvocation:
    try:
        if not isinstance(identity, NodeInvocationIdentity):
            raise ValueError
        for field_value in (
            identity.execution_id,
            identity.definition_id,
            identity.node_pointer,
            identity.invocation_id,
            identity.scope,
        ):
            _validate_identifier(field_value)
        if (
            type(identity.definition_revision) is not int
            or identity.definition_revision <= 0
            or type(identity.ordinal) is not int
            or identity.ordinal < 0
            or type(identity.iteration_vector) is not tuple
            or any(type(item) is not int or item < 0 for item in identity.iteration_vector)
        ):
            raise ValueError
        identity_value: dict[str, Any] = {
            "execution_id": identity.execution_id,
            "definition_id": identity.definition_id,
            "definition_revision": identity.definition_revision,
            "node_pointer": identity.node_pointer,
            "iteration_vector": list(identity.iteration_vector),
            "invocation_id": identity.invocation_id,
            "ordinal": identity.ordinal,
            "scope": identity.scope,
        }
        encoded = _json(identity_value)
    except Exception:
        raise ExecutionCheckpointInvalidMetadata() from None
    digest = _sha256(encoded)
    return _PreparedInvocation(identity, identity_value, encoded, digest, digest)


def _invocation_from_row(row: sqlite3.Row) -> NodeInvocationIdentity:
    try:
        value = parse_strict_json(row["identity_json"])
        if type(value) is not dict or _json(value) != row["identity_json"]:
            raise ValueError
        invocation = NodeInvocationIdentity(
            execution_id=value["execution_id"],
            definition_id=value["definition_id"],
            definition_revision=value["definition_revision"],
            node_pointer=value["node_pointer"],
            iteration_vector=tuple(value["iteration_vector"]),
            invocation_id=value["invocation_id"],
            ordinal=value["ordinal"],
            scope=value["scope"],
        )
        prepared = _prepare_invocation(invocation)
        if (
            row["invocation_key"] != prepared.key
            or row["identity_sha256"] != prepared.digest
            or row["identity_json"] != prepared.json
            or row["execution_id"] != invocation.execution_id
            or row["definition_id"] != invocation.definition_id
            or row["definition_revision"] != invocation.definition_revision
            or row["node_pointer"] != invocation.node_pointer
            or row["iteration_vector_json"] != _json(list(invocation.iteration_vector))
            or row["invocation_id"] != invocation.invocation_id
            or row["ordinal"] != invocation.ordinal
            or row["scope"] != invocation.scope
        ):
            raise ValueError
        return invocation
    except Exception:
        raise ExecutionCheckpointIntegrityError() from None


def _validate_invocation_row(row: sqlite3.Row, expected: _PreparedInvocation) -> None:
    if (
        row["invocation_key"] != expected.key
        or row["identity_json"] != expected.json
        or row["identity_sha256"] != expected.digest
    ):
        raise ExecutionCheckpointConflict()
    _invocation_from_row(row)


def _optional_payload(value: Any) -> _PreparedPayload | None:
    if value is _MISSING:
        return None
    encoded = _json(value)
    size = len(encoded.encode("utf-8", errors="strict"))
    return _PreparedPayload(encoded, _sha256(encoded), size)


def _control_payload(value: VersionedControlPayload | object) -> _PreparedPayload | None:
    if value is _MISSING:
        return None
    if (
        not isinstance(value, VersionedControlPayload)
        or type(value.version) is not int
        or value.version <= 0
    ):
        raise ExecutionCheckpointInvalidMetadata()
    return _optional_payload({"version": value.version, "state": value.state})


def _prepare_evidence(values: Iterable[EvidenceReference]) -> tuple[_PreparedEvidence, ...]:
    try:
        if isinstance(values, (str, bytes, Mapping)):
            raise ValueError
        prepared: list[_PreparedEvidence] = []
        for item in values:
            if not isinstance(item, EvidenceReference):
                raise ValueError
            _validate_identifier(item.evidence_type)
            if not _is_sha256(item.digest_sha256):
                raise ValueError
            identity_json = _json(item.identity)
            prepared.append(
                _PreparedEvidence(
                    evidence_type=item.evidence_type,
                    identity_json=identity_json,
                    identity_sha256=_sha256(identity_json),
                    digest_sha256=item.digest_sha256,
                )
            )
        return tuple(prepared)
    except Exception:
        raise ExecutionCheckpointInvalidMetadata() from None


def _evidence_list_digest(values: tuple[_PreparedEvidence, ...]) -> str:
    return _sha256(_json([item.as_value() for item in values]))


def _validate_origin(value: object) -> None:
    if type(value) is not str or value not in _VALUE_ORIGINS:
        raise ExecutionCheckpointInvalidMetadata()


def _validate_checkpoint_kind(value: object) -> None:
    if type(value) is not str or value not in _CHECKPOINT_KINDS:
        raise ExecutionCheckpointInvalidMetadata()


def _validate_identifier(value: object) -> None:
    if type(value) is not str or not value or len(value) > 4_096 or value.strip() != value:
        raise ValueError
    value.encode("utf-8", errors="strict")


def _validate_page(limit: int, offset: int) -> None:
    if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_SIZE:
        raise ExecutionCheckpointInvalidMetadata()
    if type(offset) is not int or offset < 0:
        raise ExecutionCheckpointInvalidMetadata()


def _checkpoint_digest(
    invocation_digest: str,
    kind: CheckpointKind,
    payload_hashes: Mapping[str, str | None],
    input_origin: ValueOrigin | None,
    output_origin: ValueOrigin | None,
    evidence_digest: str,
) -> str:
    return _sha256(
        _json(
            {
                "invocation_sha256": invocation_digest,
                "kind": kind,
                "payload_sha256": dict(payload_hashes),
                "input_origin": input_origin,
                "output_origin": output_origin,
                "evidence_sha256": evidence_digest,
            }
        )
    )


def _read_checkpoint_row(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    expected: _PreparedInvocation,
) -> ExecutionCheckpointRecord:
    try:
        actual_invocation = _invocation_from_row(row)
        actual = _prepare_invocation(actual_invocation)
        if actual.key != expected.key or actual.json != expected.json:
            raise ValueError
        kind = row["checkpoint_kind"]
        _validate_checkpoint_kind(kind)
        input_origin = row["input_origin"]
        output_origin = row["output_origin"]
        if kind == "PRE":
            _validate_origin(input_origin)
            if output_origin is not None:
                raise ValueError
        else:
            _validate_origin(output_origin)
            if input_origin is not None:
                raise ValueError

        payload_names = (
            "input_payload_sha256",
            "output_payload_sha256",
            "variables_payload_sha256",
            "control_payload_sha256",
            "next_position_payload_sha256",
        )
        payload_values: dict[str, Any] = {}
        for column in payload_names:
            digest = row[column]
            payload_values[column] = (
                None
                if digest is None
                else _read_payload_by_digest(connection, row["run_id"], digest)
            )
        evidence = _read_evidence_refs(connection, int(row["checkpoint_id"]))
        evidence_digest = _evidence_list_digest(_prepare_evidence(evidence))
        if row["evidence_sha256"] != evidence_digest:
            raise ValueError
        checkpoint_digest = _checkpoint_digest(
            actual.digest,
            cast(CheckpointKind, kind),
            {
                "input": row["input_payload_sha256"],
                "output": row["output_payload_sha256"],
                "variables": row["variables_payload_sha256"],
                "control": row["control_payload_sha256"],
                "next_position": row["next_position_payload_sha256"],
            },
            cast(ValueOrigin | None, input_origin),
            cast(ValueOrigin | None, output_origin),
            evidence_digest,
        )
        if (
            row["checkpoint_sha256"] != checkpoint_digest
            or not _is_sha256(row["checkpoint_sha256"])
            or (kind == "PRE" and evidence)
            or (
                kind == "PRE"
                and (
                    row["output_payload_sha256"] is not None
                    or row["next_position_payload_sha256"] is not None
                )
            )
            or (kind == "POST" and row["input_payload_sha256"] is not None)
        ):
            raise ValueError
        control_value = payload_values["control_payload_sha256"]
        if control_value is None:
            control = VersionedControlSnapshot(None, False, None)
        else:
            if (
                type(control_value) is not dict
                or set(control_value) != {"version", "state"}
                or type(control_value["version"]) is not int
                or control_value["version"] <= 0
            ):
                raise ValueError
            control = VersionedControlSnapshot(
                control_value["version"], True, control_value["state"]
            )
        return ExecutionCheckpointRecord(
            checkpoint_id=int(row["checkpoint_id"]),
            invocation=actual_invocation,
            kind=cast(CheckpointKind, kind),
            effective_input=(
                _checkpoint_value_for_column("input_payload_sha256", row, payload_values)
                if kind == "PRE"
                else None
            ),
            effective_output=(
                _checkpoint_value_for_column("output_payload_sha256", row, payload_values)
                if kind == "POST"
                else None
            ),
            variables=_checkpoint_value_for_column("variables_payload_sha256", row, payload_values),
            control=control,
            next_position=(
                _checkpoint_value_for_column("next_position_payload_sha256", row, payload_values)
                if kind == "POST"
                else None
            ),
            input_origin=cast(ValueOrigin | None, input_origin),
            output_origin=cast(ValueOrigin | None, output_origin),
            evidence_refs=evidence,
            checkpoint_sha256=checkpoint_digest,
        )
    except ExecutionCheckpointIntegrityError:
        raise
    except Exception:
        raise ExecutionCheckpointIntegrityError() from None


def _checkpoint_value_for_column(
    column: str, row: sqlite3.Row, payload_values: Mapping[str, Any]
) -> CheckpointValue:
    if row[column] is None:
        return CheckpointValue(False, None)
    return CheckpointValue(True, payload_values[column])


def _read_evidence_refs(
    connection: sqlite3.Connection, checkpoint_id: int
) -> tuple[EvidenceReference, ...]:
    rows = connection.execute(
        "SELECT * FROM evidence_refs WHERE checkpoint_id = ? ORDER BY ordinal",
        (checkpoint_id,),
    ).fetchall()
    result: list[EvidenceReference] = []
    for expected_ordinal, row in enumerate(rows):
        try:
            identity = parse_strict_json(row["identity_json"])
            identity_json = _json(identity)
            if (
                row["ordinal"] != expected_ordinal
                or identity_json != row["identity_json"]
                or row["identity_sha256"] != _sha256(identity_json)
                or not _is_sha256(row["digest_sha256"])
            ):
                raise ValueError
            _validate_identifier(row["evidence_type"])
            result.append(
                EvidenceReference(
                    evidence_type=row["evidence_type"],
                    identity=identity,
                    digest_sha256=row["digest_sha256"],
                )
            )
        except Exception:
            raise ExecutionCheckpointIntegrityError() from None
    return tuple(result)


def _insert_payload(
    connection: sqlite3.Connection,
    run_id: str,
    payload: _PreparedPayload,
    limits: _ExecutionCheckpointLimits,
) -> None:
    if payload.size > limits.max_payload_bytes:
        raise ExecutionCheckpointCapacityExceeded()
    existing = connection.execute(
        "SELECT * FROM payloads WHERE run_id = ? AND payload_sha256 = ?",
        (run_id, payload.digest),
    ).fetchone()
    if existing is not None:
        raw = _read_payload_row(existing, limits)
        if existing["payload_json"] != payload.json or _json(raw) != payload.json:
            raise ExecutionCheckpointIntegrityError()
        return
    connection.execute(
        "INSERT INTO payloads VALUES (?, ?, ?, ?)",
        (run_id, payload.digest, payload.json, payload.size),
    )


def _check_payload_capacity(
    connection: sqlite3.Connection,
    run_id: str,
    payloads: Mapping[str, _PreparedPayload | None],
    limits: _ExecutionCheckpointLimits,
) -> None:
    new_payloads: dict[str, _PreparedPayload] = {}
    for payload in payloads.values():
        if payload is None:
            continue
        if payload.size > limits.max_payload_bytes:
            raise ExecutionCheckpointCapacityExceeded()
        existing = connection.execute(
            "SELECT * FROM payloads WHERE run_id = ? AND payload_sha256 = ?",
            (run_id, payload.digest),
        ).fetchone()
        if existing is not None:
            raw = _read_payload_row(existing, limits)
            if existing["payload_json"] != payload.json or _json(raw) != payload.json:
                raise ExecutionCheckpointIntegrityError()
        else:
            new_payloads[payload.digest] = payload
    row = connection.execute(
        "SELECT COALESCE(SUM(payload_bytes), 0) FROM payloads WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    current = 0 if row is None else int(row[0])
    additional = sum(payload.size for payload in new_payloads.values())
    if current + additional > limits.max_unique_payload_bytes:
        raise ExecutionCheckpointCapacityExceeded()


def _read_payload_by_digest(connection: sqlite3.Connection, run_id: str, digest: str) -> Any:
    if not _is_sha256(digest):
        raise ExecutionCheckpointIntegrityError()
    row = connection.execute(
        "SELECT * FROM payloads WHERE run_id = ? AND payload_sha256 = ?",
        (run_id, digest),
    ).fetchone()
    if row is None:
        raise ExecutionCheckpointIntegrityError()
    return _read_payload_row(row, _ExecutionCheckpointLimits())


def _read_payload_row(row: sqlite3.Row, limits: _ExecutionCheckpointLimits) -> Any:
    try:
        raw = row["payload_json"]
        if type(raw) is not str:
            raise ValueError
        data = raw.encode("utf-8", errors="strict")
        if (
            row["payload_sha256"] != _sha256(raw)
            or row["payload_bytes"] != len(data)
            or len(data) > limits.max_payload_bytes
            or _json(parse_strict_json(raw)) != raw
        ):
            raise ValueError
        return parse_strict_json(raw)
    except Exception:
        raise ExecutionCheckpointIntegrityError() from None


def _validate_binding(
    connection: sqlite3.Connection,
    expected: ExecutionCheckpointRunBinding,
    expected_json: str,
    expected_digest: str,
) -> None:
    try:
        meta = connection.execute("SELECT * FROM store_meta").fetchall()
        rows = connection.execute("SELECT * FROM run_binding").fetchall()
        if len(meta) != 1 or len(rows) != 1:
            raise ValueError
        if (
            meta[0]["singleton"] != 1
            or meta[0]["schema_version"] != _SCHEMA_VERSION
            or meta[0]["binding_sha256"] != expected_digest
            or rows[0]["binding_json"] != expected_json
            or rows[0]["binding_sha256"] != expected_digest
            or _sha256(rows[0]["binding_json"]) != rows[0]["binding_sha256"]
            or _json(parse_strict_json(rows[0]["binding_json"])) != rows[0]["binding_json"]
            or tuple(
                rows[0][key]
                for key in (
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
            )
            != _binding_values(expected)
            or meta[0]["created_at"] == ""
        ):
            raise ValueError
    except Exception:
        raise ExecutionCheckpointBindingMismatch() from None


def _validate_lineage_row(row: sqlite3.Row, run_id: str) -> None:
    try:
        identity_json = row["source_checkpoint_identity_json"]
        identity = parse_strict_json(identity_json)
        if (
            row["run_id"] != run_id
            or row["source_run_id"] == run_id
            or _json(identity) != identity_json
            or row["source_checkpoint_identity_sha256"] != _sha256(identity_json)
            or row["lineage_sha256"]
            != _sha256(
                _json(
                    {
                        "source_run_id": row["source_run_id"],
                        "source_binding_digest": row["source_binding_digest"],
                        "source_checkpoint_identity": identity,
                        "source_checkpoint_kind": row["source_checkpoint_kind"],
                        "source_checkpoint_sha256": row["source_checkpoint_sha256"],
                    }
                )
            )
            or row["lineage_id"] != row["lineage_sha256"]
            or not _is_sha256(row["source_binding_digest"])
            or not _is_sha256(row["source_checkpoint_sha256"])
            or row["source_checkpoint_kind"] not in _CHECKPOINT_KINDS
        ):
            raise ValueError
    except Exception:
        raise ExecutionCheckpointIntegrityError() from None


def _lineage_from_row(row: sqlite3.Row) -> ExecutionCheckpointLineageRecord:
    return ExecutionCheckpointLineageRecord(
        lineage_id=row["lineage_id"],
        source_run_id=row["source_run_id"],
        source_checkpoint_kind=cast(CheckpointKind, row["source_checkpoint_kind"]),
        source_checkpoint_sha256=row["source_checkpoint_sha256"],
    )


def _check_schema(connection: sqlite3.Connection) -> None:
    try:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int or version[0] != _SCHEMA_VERSION:
            raise ValueError
        expected = {
            (_object_type(statement), _object_name(statement), _normalize_sql(statement))
            for statement in _ALL_CREATE_STATEMENTS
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
        for table_name, expected_rows in _EXPECTED_TABLE_INFO.items():
            rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
            actual_rows = tuple(
                (
                    row["cid"],
                    row["name"],
                    row["type"],
                    row["notnull"],
                    row["dflt_value"],
                    row["pk"],
                )
                for row in rows
            )
            if actual_rows != expected_rows:
                raise ValueError
        mode = connection.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).casefold() != "wal":
            raise ValueError
    except Exception:
        raise ExecutionCheckpointSchemaError() from None


_EXPECTED_TABLE_INFO: dict[str, tuple[tuple[Any, ...], ...]] = {
    "store_meta": (
        (0, "singleton", "INTEGER", 0, None, 1),
        (1, "schema_version", "INTEGER", 1, None, 0),
        (2, "binding_sha256", "TEXT", 1, None, 0),
        (3, "created_at", "TEXT", 1, None, 0),
    ),
    "run_binding": (
        (0, "run_id", "TEXT", 0, None, 1),
        (1, "workflow_id", "TEXT", 1, None, 0),
        (2, "execution_id", "TEXT", 1, None, 0),
        (3, "definition_id", "TEXT", 1, None, 0),
        (4, "definition_revision", "INTEGER", 1, None, 0),
        (5, "source_sha256", "TEXT", 1, None, 0),
        (6, "contract_sha256", "TEXT", 1, None, 0),
        (7, "binding_digest", "TEXT", 1, None, 0),
        (8, "normalized_input_sha256", "TEXT", 1, None, 0),
        (9, "binding_json", "TEXT", 1, None, 0),
        (10, "binding_sha256", "TEXT", 1, None, 0),
    ),
    "node_invocations": (
        (0, "run_id", "TEXT", 1, None, 1),
        (1, "invocation_key", "TEXT", 1, None, 2),
        (2, "identity_json", "TEXT", 1, None, 0),
        (3, "identity_sha256", "TEXT", 1, None, 0),
        (4, "execution_id", "TEXT", 1, None, 0),
        (5, "definition_id", "TEXT", 1, None, 0),
        (6, "definition_revision", "INTEGER", 1, None, 0),
        (7, "node_pointer", "TEXT", 1, None, 0),
        (8, "iteration_vector_json", "TEXT", 1, None, 0),
        (9, "invocation_id", "TEXT", 1, None, 0),
        (10, "ordinal", "INTEGER", 1, None, 0),
        (11, "scope", "TEXT", 1, None, 0),
    ),
    "payloads": (
        (0, "run_id", "TEXT", 1, None, 1),
        (1, "payload_sha256", "TEXT", 1, None, 2),
        (2, "payload_json", "TEXT", 1, None, 0),
        (3, "payload_bytes", "INTEGER", 1, None, 0),
    ),
    "checkpoints": (
        (0, "checkpoint_id", "INTEGER", 0, None, 1),
        (1, "run_id", "TEXT", 1, None, 0),
        (2, "invocation_key", "TEXT", 1, None, 0),
        (3, "checkpoint_kind", "TEXT", 1, None, 0),
        (4, "input_origin", "TEXT", 0, None, 0),
        (5, "output_origin", "TEXT", 0, None, 0),
        (6, "input_payload_sha256", "TEXT", 0, None, 0),
        (7, "output_payload_sha256", "TEXT", 0, None, 0),
        (8, "variables_payload_sha256", "TEXT", 0, None, 0),
        (9, "control_payload_sha256", "TEXT", 0, None, 0),
        (10, "next_position_payload_sha256", "TEXT", 0, None, 0),
        (11, "evidence_sha256", "TEXT", 1, None, 0),
        (12, "checkpoint_sha256", "TEXT", 1, None, 0),
        (13, "created_at", "TEXT", 1, None, 0),
    ),
    "evidence_refs": (
        (0, "checkpoint_id", "INTEGER", 1, None, 1),
        (1, "ordinal", "INTEGER", 1, None, 2),
        (2, "evidence_type", "TEXT", 1, None, 0),
        (3, "identity_json", "TEXT", 1, None, 0),
        (4, "identity_sha256", "TEXT", 1, None, 0),
        (5, "digest_sha256", "TEXT", 1, None, 0),
    ),
    "run_lineage": (
        (0, "lineage_id", "TEXT", 0, None, 1),
        (1, "run_id", "TEXT", 1, None, 0),
        (2, "source_run_id", "TEXT", 1, None, 0),
        (3, "source_binding_digest", "TEXT", 1, None, 0),
        (4, "source_checkpoint_identity_json", "TEXT", 1, None, 0),
        (5, "source_checkpoint_identity_sha256", "TEXT", 1, None, 0),
        (6, "source_checkpoint_kind", "TEXT", 1, None, 0),
        (7, "source_checkpoint_sha256", "TEXT", 1, None, 0),
        (8, "lineage_sha256", "TEXT", 1, None, 0),
        (9, "created_at", "TEXT", 1, None, 0),
    ),
}


def _object_type(statement: str) -> str:
    return "trigger" if statement.lstrip().upper().startswith("CREATE TRIGGER") else "table"


def _object_name(statement: str) -> str:
    match = re.search(
        r"CREATE\s+(?:TABLE|TRIGGER)\s+([A-Za-z_][A-Za-z0-9_]*)",
        statement,
        re.IGNORECASE,
    )
    if match is None:
        raise ExecutionCheckpointSchemaError()
    return match.group(1)


def _normalize_sql(value: str | None) -> str | None:
    return None if value is None else re.sub(r"\s+", "", value).casefold()


def _json(value: Any) -> str:
    try:
        return canonical_json(value)
    except Exception:
        raise ExecutionCheckpointInvalidMetadata() from None


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="strict")).hexdigest()


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _fault_checkpoint(injector: _FaultInjector | None, stage: str) -> None:
    if injector is not None:
        injector(stage)


def _remove_created_files(paths: tuple[Path, Path, Path]) -> None:
    for path in paths:
        try:
            if not _is_symlink_or_junction(path) and path.is_file():
                path.unlink(missing_ok=True)
        except OSError:
            pass
