"""Private root-local D6 child invocation ledger for isolated I1-B tests.

This module is deliberately not imported by production admission, readers, or
workers. It creates only the dedicated child-invocations.sqlite database.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contracts import (
    MAX_OUTPUT_BYTES,
    MAX_VALUE_DEPTH,
    _check_json_tree,
    _serialize_json,
    canonical_json,
    parse_strict_json,
    sha256_json,
)
from .d6_child_bindings import (
    ChildInvocationBindingV1,
    D6VerifiedRootContextV1,
    _verify_child_binding_self,
    _verify_context_shape,
    verify_child_invocation_binding_v1,
)
from .strict_manifest import _parse_manifest_timestamp, _validate_sha256
from .strict_variables import (
    _check_integrity,
    _configure_write_connection,
    _database_related_paths,
    _is_symlink_or_junction,
    _read_connection,
)

_DATABASE_NAME = "child-invocations.sqlite"
_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 10_000
_CREATE_STATEMENTS = (
    """
    CREATE TABLE root_binding (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        version INTEGER NOT NULL CHECK (version = 1),
        root_run_id TEXT NOT NULL UNIQUE,
        root_workflow_id TEXT NOT NULL UNIQUE,
        root_request_digest TEXT NOT NULL,
        graph_sha256 TEXT NOT NULL,
        root_definition_id TEXT NOT NULL,
        root_definition_revision INTEGER NOT NULL CHECK (root_definition_revision >= 1),
        root_binding_digest TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE child_invocations (
        invocation_sha256 TEXT PRIMARY KEY,
        child_execution_id TEXT NOT NULL UNIQUE,
        child_workflow_id TEXT NOT NULL UNIQUE,
        parent_execution_id TEXT NOT NULL,
        parent_workflow_id TEXT NOT NULL,
        node_pointer TEXT NOT NULL,
        iteration_vector_json TEXT NOT NULL,
        binding_json TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        UNIQUE (parent_execution_id, node_pointer, iteration_vector_json)
    )
    """,
    """
    CREATE TABLE child_receipts (
        invocation_sha256 TEXT PRIMARY KEY,
        binding_sha256 TEXT NOT NULL,
        result_json TEXT NOT NULL,
        result_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (invocation_sha256)
            REFERENCES child_invocations (invocation_sha256) ON DELETE RESTRICT
    )
    """,
    """CREATE TRIGGER root_binding_immutable_update
       BEFORE UPDATE ON root_binding
       BEGIN SELECT RAISE(ABORT, 'immutable'); END""",
    """CREATE TRIGGER root_binding_immutable_delete
       BEFORE DELETE ON root_binding
       BEGIN SELECT RAISE(ABORT, 'immutable'); END""",
    """CREATE TRIGGER child_invocations_immutable_update
       BEFORE UPDATE ON child_invocations
       BEGIN SELECT RAISE(ABORT, 'immutable'); END""",
    """CREATE TRIGGER child_invocations_immutable_delete
       BEFORE DELETE ON child_invocations
       BEGIN SELECT RAISE(ABORT, 'immutable'); END""",
    """CREATE TRIGGER child_receipts_immutable_update
       BEFORE UPDATE ON child_receipts
       BEGIN SELECT RAISE(ABORT, 'immutable'); END""",
    """CREATE TRIGGER child_receipts_immutable_delete
       BEFORE DELETE ON child_receipts
       BEGIN SELECT RAISE(ABORT, 'immutable'); END""",
)
_EXPECTED_SCHEMA: dict[str, str] = {
    "root_binding": _CREATE_STATEMENTS[0],
    "child_invocations": _CREATE_STATEMENTS[1],
    "child_receipts": _CREATE_STATEMENTS[2],
    "root_binding_immutable_update": _CREATE_STATEMENTS[3],
    "root_binding_immutable_delete": _CREATE_STATEMENTS[4],
    "child_invocations_immutable_update": _CREATE_STATEMENTS[5],
    "child_invocations_immutable_delete": _CREATE_STATEMENTS[6],
    "child_receipts_immutable_update": _CREATE_STATEMENTS[7],
    "child_receipts_immutable_delete": _CREATE_STATEMENTS[8],
}
_TABLE_COLUMNS: dict[str, tuple[tuple[object, ...], ...]] = {
    "root_binding": (
        (0, "singleton", "INTEGER", 0, None, 1),
        (1, "version", "INTEGER", 1, None, 0),
        (2, "root_run_id", "TEXT", 1, None, 0),
        (3, "root_workflow_id", "TEXT", 1, None, 0),
        (4, "root_request_digest", "TEXT", 1, None, 0),
        (5, "graph_sha256", "TEXT", 1, None, 0),
        (6, "root_definition_id", "TEXT", 1, None, 0),
        (7, "root_definition_revision", "INTEGER", 1, None, 0),
        (8, "root_binding_digest", "TEXT", 1, None, 0),
        (9, "created_at", "TEXT", 1, None, 0),
    ),
    "child_invocations": (
        (0, "invocation_sha256", "TEXT", 0, None, 1),
        (1, "child_execution_id", "TEXT", 1, None, 0),
        (2, "child_workflow_id", "TEXT", 1, None, 0),
        (3, "parent_execution_id", "TEXT", 1, None, 0),
        (4, "parent_workflow_id", "TEXT", 1, None, 0),
        (5, "node_pointer", "TEXT", 1, None, 0),
        (6, "iteration_vector_json", "TEXT", 1, None, 0),
        (7, "binding_json", "TEXT", 1, None, 0),
        (8, "binding_sha256", "TEXT", 1, None, 0),
        (9, "created_at", "TEXT", 1, None, 0),
    ),
    "child_receipts": (
        (0, "invocation_sha256", "TEXT", 0, None, 1),
        (1, "binding_sha256", "TEXT", 1, None, 0),
        (2, "result_json", "TEXT", 1, None, 0),
        (3, "result_sha256", "TEXT", 1, None, 0),
        (4, "created_at", "TEXT", 1, None, 0),
    ),
}


class D6ChildLedgerError(RuntimeError):
    """Base class with no persisted values in its message."""

    def __init__(self) -> None:
        super().__init__("D6 child invocation ledger is unavailable")


class D6ChildLedgerConflict(D6ChildLedgerError):
    """An immutable identity or receipt conflicts with a prior value."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "D6 child invocation binding conflict")


class D6ChildLedgerUnavailable(D6ChildLedgerError):
    """The dedicated ledger path or schema cannot be trusted."""


@dataclass(frozen=True, slots=True, repr=False)
class ChildInvocationReceiptV1:
    invocation_sha256: str = field(repr=False)
    binding_sha256: str = field(repr=False)
    result_json: str = field(repr=False)
    result_sha256: str = field(repr=False)
    created_at: str = field(repr=False)

    def __repr__(self) -> str:
        return "ChildInvocationReceiptV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class ChildInvocationRecordV1:
    """Prepared binding and its original timestamp, read from the ledger."""

    binding: ChildInvocationBindingV1 = field(repr=False)
    created_at: str = field(repr=False)

    def __repr__(self) -> str:
        return "ChildInvocationRecordV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class ChildInvocationTreeSnapshotV1:
    """One read transaction of every prepared invocation and persisted receipt."""

    records: tuple[ChildInvocationRecordV1, ...] = field(repr=False)
    receipts: tuple[ChildInvocationReceiptV1, ...] = field(repr=False)

    def __repr__(self) -> str:
        return "ChildInvocationTreeSnapshotV1(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class _VerifiedChildOutputV1:
    invocation_sha256: str = field(repr=False)
    binding_sha256: str = field(repr=False)
    result_json: str = field(repr=False)
    result_sha256: str = field(repr=False)

    def __repr__(self) -> str:
        return "_VerifiedChildOutputV1(<isolated>)"


def _verified_child_output_for_isolated_test(
    binding: ChildInvocationBindingV1,
    value: Any,
) -> _VerifiedChildOutputV1:
    """Test-only seam; production must supply a D1-validated output in I2."""
    try:
        _validate_sha256(binding.invocation_sha256)
        _validate_sha256(binding.binding_sha256)
        _check_json_tree(value, max_depth=MAX_VALUE_DEPTH)
        result_json = _serialize_json(value, max_bytes=MAX_OUTPUT_BYTES)
        isolated = parse_strict_json(result_json)
        return _VerifiedChildOutputV1(
            binding.invocation_sha256,
            binding.binding_sha256,
            result_json,
            sha256_json(isolated),
        )
    except Exception:
        raise D6ChildLedgerConflict() from None


class ChildInvocationLedgerV1:
    """Explicitly initialized isolated ledger rooted at one verified D6 context."""

    _schema_version = _SCHEMA_VERSION
    _create_statements = _CREATE_STATEMENTS
    _expected_schema = _EXPECTED_SCHEMA
    _table_columns = _TABLE_COLUMNS

    def __init__(self, root_run_directory: Path, context: D6VerifiedRootContextV1) -> None:
        try:
            _verify_context_shape(context)
            self._root_directory = Path(root_run_directory).expanduser()
            self._context = context
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    @property
    def root_run_directory(self) -> Path:
        """Return the configured root directory for private I2 path binding."""
        return self._root_directory

    def initialize_new_database(self) -> None:
        root, database = self._database_path(required=False)
        related = _database_related_paths(database)
        if any(_is_symlink_or_junction(path) or path.exists() for path in related):
            raise D6ChildLedgerConflict()

        connection: sqlite3.Connection | None = None
        created = False
        initialized = False
        try:
            with database.open("xb"):
                pass
            created = True
            connection = sqlite3.connect(
                database.resolve(strict=True).as_uri() + "?mode=rw",
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            _configure_write_connection(connection)
            connection.execute("BEGIN IMMEDIATE")
            self._expect_empty_database(connection)
            for statement in self._create_statements:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version={self._schema_version}")
            manifest = self._context.manifest
            connection.execute(
                """INSERT INTO root_binding (
                    singleton, version, root_run_id, root_workflow_id,
                    root_request_digest, graph_sha256, root_definition_id,
                    root_definition_revision, root_binding_digest, created_at
                ) VALUES (1, 1, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    manifest.run_id,
                    manifest.workflow_id,
                    manifest.request_digest,
                    manifest.graph_sha256,
                    manifest.definition_id,
                    manifest.definition_revision,
                    manifest.binding_digest,
                    manifest.created_at,
                ),
            )
            self._verify_schema(connection, check_integrity=True)
            self._verify_root_binding(connection)
            connection.execute("COMMIT")
            initialized = True
        except D6ChildLedgerError:
            raise
        except sqlite3.IntegrityError:
            raise D6ChildLedgerConflict() from None
        except Exception:
            raise D6ChildLedgerUnavailable() from None
        finally:
            if connection is not None:
                _rollback(connection)
                connection.close()
            if created and not initialized:
                _remove_owned_database(database, root)

    def verify_root_binding_readonly(self) -> None:
        """Verify the existing ledger schema and its root anchor without writing."""
        try:
            _root, database = self._database_path(required=True)
            connection = _read_connection(database)
            try:
                self._verify_database(connection)
                self._verify_root_binding(connection)
            finally:
                connection.close()
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    def read_tree_snapshot(self) -> ChildInvocationTreeSnapshotV1:
        """Read and verify all child bindings and receipts under one SQLite snapshot."""
        connection: sqlite3.Connection | None = None
        try:
            _root, database = self._database_path(required=True)
            connection = _read_connection(database)
            connection.execute("BEGIN")
            self._verify_database(connection)
            self._verify_root_binding(connection)
            rows = connection.execute(
                "SELECT * FROM child_invocations ORDER BY created_at, invocation_sha256"
            ).fetchall()
            records: list[ChildInvocationRecordV1] = []
            records_by_invocation: dict[str, ChildInvocationBindingV1] = {}
            records_by_execution: dict[str, ChildInvocationBindingV1] = {}
            for row in rows:
                binding = self._decode_invocation_row(connection, row)
                created_at = row["created_at"]
                _parse_manifest_timestamp(created_at)
                if (
                    binding.invocation_sha256 in records_by_invocation
                    or binding.child_execution_id in records_by_execution
                ):
                    raise D6ChildLedgerUnavailable()
                records_by_invocation[binding.invocation_sha256] = binding
                records_by_execution[binding.child_execution_id] = binding
                records.append(ChildInvocationRecordV1(binding, created_at))

            receipt_rows = connection.execute(
                "SELECT * FROM child_receipts ORDER BY invocation_sha256"
            ).fetchall()
            receipts: list[ChildInvocationReceiptV1] = []
            for row in receipt_rows:
                receipt_binding = records_by_invocation.get(row["invocation_sha256"])
                if receipt_binding is None:
                    raise D6ChildLedgerUnavailable()
                receipts.append(_decode_receipt_row(row, receipt_binding))

            connection.execute("COMMIT")
            return ChildInvocationTreeSnapshotV1(tuple(records), tuple(receipts))
        except D6ChildLedgerError:
            if connection is not None:
                _rollback(connection)
            raise
        except Exception:
            if connection is not None:
                _rollback(connection)
            raise D6ChildLedgerUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

    def prepare_child(
        self,
        binding: ChildInvocationBindingV1,
        *,
        parent: ChildInvocationBindingV1 | None = None,
        created_at: str | None = None,
    ) -> ChildInvocationBindingV1:
        try:
            verify_child_invocation_binding_v1(binding, self._context, parent)
            timestamp = _utc_timestamp() if created_at is None else created_at
            _parse_manifest_timestamp(timestamp)
            _validate_binding_size(binding)
            root, database = self._database_path(required=True)
            connection = self._write_connection(database)
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerConflict() from None

        try:
            connection.execute("BEGIN IMMEDIATE")
            self._verify_database(connection)
            self._verify_root_binding(connection)
            self._verify_parent_row(connection, binding, parent)
            existing = connection.execute(
                "SELECT * FROM child_invocations WHERE invocation_sha256 = ?",
                (binding.invocation_sha256,),
            ).fetchone()
            if existing is not None:
                stored = self._decode_invocation_row(connection, existing)
                if stored != binding:
                    raise D6ChildLedgerConflict()
                connection.execute("COMMIT")
                return stored
            natural = connection.execute(
                """SELECT * FROM child_invocations
                   WHERE parent_execution_id = ? AND node_pointer = ?
                     AND iteration_vector_json = ?""",
                (
                    binding.parent_execution_id,
                    binding.node_pointer,
                    _vector_json(binding.iteration_vector),
                ),
            ).fetchone()
            if natural is not None:
                raise D6ChildLedgerConflict()
            connection.execute(
                """INSERT INTO child_invocations (
                    invocation_sha256, child_execution_id, child_workflow_id,
                    parent_execution_id, parent_workflow_id, node_pointer,
                    iteration_vector_json, binding_json, binding_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    binding.invocation_sha256,
                    binding.child_execution_id,
                    binding.child_workflow_id,
                    binding.parent_execution_id,
                    binding.parent_workflow_id,
                    binding.node_pointer,
                    _vector_json(binding.iteration_vector),
                    _binding_json(binding),
                    binding.binding_sha256,
                    timestamp,
                ),
            )
            connection.execute("COMMIT")
            return binding
        except D6ChildLedgerError:
            _rollback(connection)
            raise
        except sqlite3.IntegrityError:
            _rollback(connection)
            raise D6ChildLedgerConflict() from None
        except Exception:
            _rollback(connection)
            raise D6ChildLedgerUnavailable() from None
        finally:
            connection.close()

    def read_child(self, invocation_sha256: str) -> ChildInvocationBindingV1:
        return self.read_child_record(invocation_sha256).binding

    def read_child_record(self, invocation_sha256: str) -> ChildInvocationRecordV1:
        """Read a verified prepared row without losing its first-write time."""
        try:
            _validate_sha256(invocation_sha256)
            _root, database = self._database_path(required=True)
            connection = _read_connection(database)
            try:
                self._verify_database(connection)
                self._verify_root_binding(connection)
                row = connection.execute(
                    "SELECT * FROM child_invocations WHERE invocation_sha256 = ?",
                    (invocation_sha256,),
                ).fetchone()
                if row is None:
                    raise D6ChildLedgerConflict()
                binding = self._decode_invocation_row(connection, row)
                created_at = row["created_at"]
                _parse_manifest_timestamp(created_at)
                return ChildInvocationRecordV1(binding, created_at)
            finally:
                connection.close()
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    def record_verified_receipt(
        self,
        binding: ChildInvocationBindingV1,
        verified_output: _VerifiedChildOutputV1,
        *,
        created_at: str | None = None,
    ) -> ChildInvocationReceiptV1:
        try:
            _verify_child_binding_self(binding, self._context)
            if (
                type(verified_output) is not _VerifiedChildOutputV1
                or verified_output.invocation_sha256 != binding.invocation_sha256
                or verified_output.binding_sha256 != binding.binding_sha256
            ):
                raise D6ChildLedgerConflict()
            value = parse_strict_json(verified_output.result_json)
            _check_json_tree(value, max_depth=MAX_VALUE_DEPTH)
            if (
                _serialize_json(value, max_bytes=MAX_OUTPUT_BYTES) != verified_output.result_json
                or sha256_json(value) != verified_output.result_sha256
            ):
                raise D6ChildLedgerConflict()
            timestamp = _utc_timestamp() if created_at is None else created_at
            _parse_manifest_timestamp(timestamp)
            _root, database = self._database_path(required=True)
            connection = self._write_connection(database)
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerConflict() from None

        try:
            connection.execute("BEGIN IMMEDIATE")
            self._verify_database(connection)
            self._verify_root_binding(connection)
            stored = self._read_binding_for_receipt(connection, binding.invocation_sha256)
            if stored != binding:
                raise D6ChildLedgerConflict()
            existing = connection.execute(
                "SELECT * FROM child_receipts WHERE invocation_sha256 = ?",
                (binding.invocation_sha256,),
            ).fetchone()
            receipt = ChildInvocationReceiptV1(
                binding.invocation_sha256,
                binding.binding_sha256,
                verified_output.result_json,
                verified_output.result_sha256,
                timestamp,
            )
            if existing is not None:
                prior = _decode_receipt_row(existing, binding)
                if (
                    prior.binding_sha256 != receipt.binding_sha256
                    or prior.result_json != receipt.result_json
                    or prior.result_sha256 != receipt.result_sha256
                ):
                    raise D6ChildLedgerConflict()
                connection.execute("COMMIT")
                return prior
            connection.execute(
                """INSERT INTO child_receipts (
                    invocation_sha256, binding_sha256, result_json,
                    result_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?)""",
                (
                    receipt.invocation_sha256,
                    receipt.binding_sha256,
                    receipt.result_json,
                    receipt.result_sha256,
                    receipt.created_at,
                ),
            )
            connection.execute("COMMIT")
            return receipt
        except D6ChildLedgerError:
            _rollback(connection)
            raise
        except sqlite3.IntegrityError:
            _rollback(connection)
            raise D6ChildLedgerConflict() from None
        except Exception:
            _rollback(connection)
            raise D6ChildLedgerUnavailable() from None
        finally:
            connection.close()

    def read_receipt(self, invocation_sha256: str) -> ChildInvocationReceiptV1 | None:
        try:
            _validate_sha256(invocation_sha256)
            _root, database = self._database_path(required=True)
            connection = _read_connection(database)
            try:
                self._verify_database(connection)
                self._verify_root_binding(connection)
                binding = self._read_binding_for_receipt(connection, invocation_sha256)
                row = connection.execute(
                    "SELECT * FROM child_receipts WHERE invocation_sha256 = ?",
                    (invocation_sha256,),
                ).fetchone()
                return None if row is None else _decode_receipt_row(row, binding)
            finally:
                connection.close()
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    def _database_path(self, *, required: bool) -> tuple[Path, Path]:
        candidate = self._root_directory
        if _is_symlink_or_junction(candidate):
            raise D6ChildLedgerUnavailable()
        try:
            if not candidate.exists() or not candidate.is_dir():
                raise D6ChildLedgerUnavailable()
            root = candidate.resolve(strict=True)
            if not root.is_dir():
                raise D6ChildLedgerUnavailable()
            database = root / _DATABASE_NAME
            if _is_symlink_or_junction(database):
                raise D6ChildLedgerUnavailable()
            if required and (not database.exists() or not database.is_file()):
                raise D6ChildLedgerUnavailable()
            if database.exists() and not database.is_file():
                raise D6ChildLedgerUnavailable()
            if database.parent.resolve(strict=True) != root:
                raise D6ChildLedgerUnavailable()
            if database.exists() and database.resolve(strict=True).parent != root:
                raise D6ChildLedgerUnavailable()
            return root, database
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    def _write_connection(self, database: Path) -> sqlite3.Connection:
        connection: sqlite3.Connection | None = None
        try:
            if _is_symlink_or_junction(database) or not database.is_file():
                raise D6ChildLedgerUnavailable()
            connection = sqlite3.connect(
                database.resolve(strict=True).as_uri() + "?mode=rw",
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA synchronous=FULL")
            mode = connection.execute("PRAGMA journal_mode").fetchone()
            if mode is None or str(mode[0]).casefold() != "wal":
                raise D6ChildLedgerUnavailable()
            return connection
        except Exception:
            if connection is not None:
                connection.close()
            raise D6ChildLedgerUnavailable() from None

    def _expect_empty_database(self, connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
        version = connection.execute("PRAGMA user_version").fetchone()
        if row is not None or version is None or version[0] != 0:
            raise D6ChildLedgerConflict()

    def _verify_schema(
        self,
        connection: sqlite3.Connection,
        *,
        check_integrity: bool = False,
    ) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int or version[0] != self._schema_version:
            raise D6ChildLedgerUnavailable()
        objects = connection.execute(
            """SELECT type, name, sql FROM sqlite_master
               WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"""
        ).fetchall()
        if len(objects) != len(self._expected_schema):
            raise D6ChildLedgerUnavailable()
        for row in objects:
            expected = self._expected_schema.get(row["name"])
            if (
                expected is None
                or row["type"] != ("table" if row["name"] in self._table_columns else "trigger")
                or _normalize_sql(row["sql"]) != _normalize_sql(expected)
            ):
                raise D6ChildLedgerUnavailable()
        for table, expected_columns in self._table_columns.items():
            actual = tuple(tuple(row) for row in connection.execute(f"PRAGMA table_info({table})"))
            if actual != expected_columns:
                raise D6ChildLedgerUnavailable()
        if check_integrity:
            _check_integrity(connection)

    def _verify_database(self, connection: sqlite3.Connection) -> None:
        self._verify_schema(connection)

    def _verify_root_binding(self, connection: sqlite3.Connection) -> None:
        rows = connection.execute("SELECT * FROM root_binding").fetchall()
        manifest = self._context.manifest
        expected = (
            1,
            1,
            manifest.run_id,
            manifest.workflow_id,
            manifest.request_digest,
            manifest.graph_sha256,
            manifest.definition_id,
            manifest.definition_revision,
            manifest.binding_digest,
            manifest.created_at,
        )
        if len(rows) != 1 or tuple(rows[0]) != expected:
            raise D6ChildLedgerUnavailable()

    def _verify_parent_row(
        self,
        connection: sqlite3.Connection,
        binding: ChildInvocationBindingV1,
        parent: ChildInvocationBindingV1 | None,
    ) -> None:
        manifest = self._context.manifest
        if parent is None:
            if (
                binding.parent_execution_id != manifest.run_id
                or binding.parent_workflow_id != manifest.workflow_id
                or binding.parent_definition_id != manifest.definition_id
                or binding.parent_definition_revision != manifest.definition_revision
            ):
                raise D6ChildLedgerConflict()
            return
        row = connection.execute(
            "SELECT * FROM child_invocations WHERE child_execution_id = ?",
            (parent.child_execution_id,),
        ).fetchone()
        if row is None:
            raise D6ChildLedgerConflict()
        stored_parent = self._decode_invocation_row(connection, row)
        if stored_parent != parent:
            raise D6ChildLedgerConflict()
        verify_child_invocation_binding_v1(binding, self._context, stored_parent)

    def _decode_invocation_row(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
    ) -> ChildInvocationBindingV1:
        binding = _binding_from_json(row["binding_json"])
        if (
            row["invocation_sha256"] != binding.invocation_sha256
            or row["child_execution_id"] != binding.child_execution_id
            or row["child_workflow_id"] != binding.child_workflow_id
            or row["parent_execution_id"] != binding.parent_execution_id
            or row["parent_workflow_id"] != binding.parent_workflow_id
            or row["node_pointer"] != binding.node_pointer
            or row["iteration_vector_json"] != _vector_json(binding.iteration_vector)
            or row["binding_sha256"] != binding.binding_sha256
        ):
            raise D6ChildLedgerUnavailable()
        if row["parent_execution_id"] == self._context.manifest.run_id:
            parent = None
        else:
            parent_row = connection.execute(
                "SELECT * FROM child_invocations WHERE child_execution_id = ?",
                (row["parent_execution_id"],),
            ).fetchone()
            if parent_row is None:
                raise D6ChildLedgerUnavailable()
            parent = _binding_from_json(parent_row["binding_json"])
            _verify_child_binding_self(parent, self._context)
            if (
                parent.child_workflow_id != row["parent_workflow_id"]
                or parent.child_definition_id != binding.parent_definition_id
                or parent.child_definition_revision != binding.parent_definition_revision
            ):
                raise D6ChildLedgerUnavailable()
            self._verify_indexed_binding_columns(parent_row, parent)
        try:
            verify_child_invocation_binding_v1(binding, self._context, parent)
        except Exception:
            raise D6ChildLedgerUnavailable() from None
        _parse_manifest_timestamp(row["created_at"])
        return binding

    def _verify_indexed_binding_columns(
        self,
        row: sqlite3.Row,
        binding: ChildInvocationBindingV1,
    ) -> None:
        if (
            row["invocation_sha256"] != binding.invocation_sha256
            or row["child_execution_id"] != binding.child_execution_id
            or row["child_workflow_id"] != binding.child_workflow_id
            or row["parent_execution_id"] != binding.parent_execution_id
            or row["parent_workflow_id"] != binding.parent_workflow_id
            or row["node_pointer"] != binding.node_pointer
            or row["iteration_vector_json"] != _vector_json(binding.iteration_vector)
            or row["binding_sha256"] != binding.binding_sha256
        ):
            raise D6ChildLedgerUnavailable()

    def _read_binding_for_receipt(
        self,
        connection: sqlite3.Connection,
        invocation_sha256: str,
    ) -> ChildInvocationBindingV1:
        row = connection.execute(
            "SELECT * FROM child_invocations WHERE invocation_sha256 = ?",
            (invocation_sha256,),
        ).fetchone()
        if row is None:
            raise D6ChildLedgerConflict()
        return self._decode_invocation_row(connection, row)


def _binding_from_json(source: object) -> ChildInvocationBindingV1:
    try:
        if type(source) is not str:
            raise ValueError
        value = parse_strict_json(source)
        expected_fields = {item.name for item in fields(ChildInvocationBindingV1)}
        if type(value) is not dict or set(value) != expected_fields:
            raise ValueError
        if type(value["iteration_vector"]) is not list:
            raise ValueError
        value["iteration_vector"] = tuple(value["iteration_vector"])
        binding = ChildInvocationBindingV1(**value)
        if _binding_json(binding) != source:
            raise ValueError
        return binding
    except Exception:
        raise D6ChildLedgerUnavailable() from None


def _binding_json(binding: ChildInvocationBindingV1) -> str:
    value = {item.name: getattr(binding, item.name) for item in fields(binding)}
    value["iteration_vector"] = list(binding.iteration_vector)
    return canonical_json(value)


def _vector_json(vector: tuple[int, ...]) -> str:
    return canonical_json(list(vector))


def _validate_binding_size(binding: ChildInvocationBindingV1) -> None:
    if len(_binding_json(binding).encode("utf-8", errors="strict")) > MAX_OUTPUT_BYTES:
        raise D6ChildLedgerConflict()


def _decode_receipt_row(
    row: sqlite3.Row, binding: ChildInvocationBindingV1
) -> ChildInvocationReceiptV1:
    try:
        receipt = ChildInvocationReceiptV1(
            invocation_sha256=row["invocation_sha256"],
            binding_sha256=row["binding_sha256"],
            result_json=row["result_json"],
            result_sha256=row["result_sha256"],
            created_at=row["created_at"],
        )
        _validate_sha256(receipt.result_sha256)
        value = parse_strict_json(receipt.result_json)
        _check_json_tree(value, max_depth=MAX_VALUE_DEPTH)
        if (
            receipt.invocation_sha256 != binding.invocation_sha256
            or receipt.binding_sha256 != binding.binding_sha256
            or canonical_json(value) != receipt.result_json
            or sha256_json(value) != receipt.result_sha256
            or len(receipt.result_json.encode("utf-8")) > MAX_OUTPUT_BYTES
        ):
            raise ValueError
        _parse_manifest_timestamp(receipt.created_at)
        return receipt
    except Exception:
        raise D6ChildLedgerUnavailable() from None


def _normalize_sql(value: object) -> str:
    if type(value) is not str:
        return ""
    return " ".join(value.split()).casefold()


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _remove_owned_database(database: Path, root: Path) -> None:
    for path in _database_related_paths(database):
        try:
            if not _is_symlink_or_junction(path) and path.parent.resolve(strict=True) == root:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


__all__ = [
    "ChildInvocationLedgerV1",
    "ChildInvocationReceiptV1",
    "ChildInvocationTreeSnapshotV1",
    "D6ChildLedgerConflict",
    "D6ChildLedgerError",
    "D6ChildLedgerUnavailable",
]
