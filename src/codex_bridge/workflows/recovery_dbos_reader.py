"""Bounded read-only access to one run's DBOS status and operation rows."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .strict_variables import _is_symlink_or_junction

_DATABASE_NAME = "dbos.sqlite"
_MAX_PAGE_SIZE = 1000
_WORKFLOW_COLUMNS = frozenset(
    {"workflow_uuid", "status", "name", "parent_workflow_id", "serialization"}
)
_WORKFLOW_OUTPUT_COLUMNS = frozenset({"workflow_uuid", "output", "error"})
_OPERATION_COLUMNS = frozenset(
    {
        "workflow_uuid",
        "function_id",
        "function_name",
        "output",
        "error",
        "child_workflow_id",
        "serialization",
    }
)


class RecoveryDBOSError(RuntimeError):
    """Value-free failure while reading the exact run's DBOS database."""

    def __init__(self, reason_code: str) -> None:
        super().__init__("DBOS recovery evidence is unavailable")
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryDBOSWorkflowStatus:
    workflow_id: str = field(repr=False)
    status: str = field(repr=False)
    name: str = field(repr=False)
    parent_workflow_id: str | None = field(repr=False)
    serialization: str | None = field(repr=False)
    output_present: bool = field(repr=False)
    output_sha256: str | None = field(repr=False)
    error_present: bool = field(repr=False)

    def __repr__(self) -> str:
        return "RecoveryDBOSWorkflowStatus(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryDBOSOperation:
    workflow_id: str = field(repr=False)
    function_id: int = field(repr=False)
    function_name: str = field(repr=False)
    child_workflow_id: str | None = field(repr=False)
    serialization: str | None = field(repr=False)
    output_present: bool = field(repr=False)
    output_sha256: str | None = field(repr=False)
    error_present: bool = field(repr=False)

    def __repr__(self) -> str:
        return "RecoveryDBOSOperation(<metadata-only>)"


class RecoveryDBOSReader:
    """Read status and bounded operation pages without decoding DBOS outputs."""

    def __init__(self, run_directory: Path) -> None:
        self._run_directory = Path(run_directory)

    def read_workflow(self, workflow_id: str) -> RecoveryDBOSWorkflowStatus | None:
        _validate_identity(workflow_id)
        with _ReadConnection(self) as connection:
            _validate_schema(connection)
            row = connection.execute(
                """SELECT s.workflow_uuid, s.status, s.name, s.parent_workflow_id,
                          s.serialization, o.output, o.error
                   FROM workflow_status AS s
                   LEFT JOIN workflow_output AS o ON o.workflow_uuid = s.workflow_uuid
                   WHERE s.workflow_uuid = ?""",
                (workflow_id,),
            ).fetchone()
            if row is None:
                return None
            if row["workflow_uuid"] != workflow_id:
                raise RecoveryDBOSError("dbos_identity_mismatch")
            status = _required_text(row["status"])
            name = _required_text(row["name"])
            parent = _optional_text(row["parent_workflow_id"])
            serialization = _optional_text(row["serialization"])
            output = _optional_text(row["output"])
            error = _optional_text(row["error"])
            return RecoveryDBOSWorkflowStatus(
                workflow_id=workflow_id,
                status=status,
                name=name,
                parent_workflow_id=parent,
                serialization=serialization,
                output_present=output is not None,
                output_sha256=_digest(output),
                error_present=error is not None,
            )

    def list_operations(
        self, workflow_id: str, *, limit: int = 100, offset: int = 0
    ) -> tuple[RecoveryDBOSOperation, ...]:
        _validate_identity(workflow_id)
        if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_SIZE:
            raise RecoveryDBOSError("dbos_page_invalid")
        if type(offset) is not int or offset < 0:
            raise RecoveryDBOSError("dbos_page_invalid")
        with _ReadConnection(self) as connection:
            _validate_schema(connection)
            rows = connection.execute(
                """SELECT workflow_uuid, function_id, function_name, output, error,
                          child_workflow_id, serialization
                   FROM operation_outputs
                   WHERE workflow_uuid = ?
                   ORDER BY function_id, function_name
                   LIMIT ? OFFSET ?""",
                (workflow_id, limit, offset),
            ).fetchall()
            result: list[RecoveryDBOSOperation] = []
            seen_ids: set[int] = set()
            for row in rows:
                if row["workflow_uuid"] != workflow_id:
                    raise RecoveryDBOSError("dbos_identity_mismatch")
                function_id = row["function_id"]
                if type(function_id) is not int or function_id < 0 or function_id in seen_ids:
                    raise RecoveryDBOSError("dbos_operation_identity_mismatch")
                seen_ids.add(function_id)
                function_name = _required_text(row["function_name"])
                output = _optional_text(row["output"])
                error = _optional_text(row["error"])
                result.append(
                    RecoveryDBOSOperation(
                        workflow_id=workflow_id,
                        function_id=function_id,
                        function_name=function_name,
                        child_workflow_id=_optional_text(row["child_workflow_id"]),
                        serialization=_optional_text(row["serialization"]),
                        output_present=output is not None,
                        output_sha256=_digest(output),
                        error_present=error is not None,
                    )
                )
            return tuple(result)

    def _connection(self) -> sqlite3.Connection:
        run_directory = self._run_directory
        if _is_symlink_or_junction(run_directory):
            raise RecoveryDBOSError("dbos_path_unavailable")
        try:
            root = run_directory.resolve(strict=True)
        except OSError:
            raise RecoveryDBOSError("dbos_path_unavailable") from None
        database = root / _DATABASE_NAME
        related = tuple(Path(f"{database}{suffix}") for suffix in ("", "-wal", "-shm", "-journal"))
        if any(_is_symlink_or_junction(path) for path in related):
            raise RecoveryDBOSError("dbos_path_unavailable")
        if not database.exists():
            raise RecoveryDBOSError("dbos_database_missing")
        connection: sqlite3.Connection | None = None
        try:
            resolved = database.resolve(strict=True)
            if (
                not resolved.is_file()
                or resolved.parent != root
                or _is_symlink_or_junction(database)
            ):
                raise RecoveryDBOSError("dbos_path_unavailable")
            connection = sqlite3.connect(
                resolved.as_uri() + "?mode=ro",
                uri=True,
                timeout=5.0,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            if tuple(connection.execute("PRAGMA query_only").fetchone() or ()) != (1,):
                raise RecoveryDBOSError("dbos_readonly_unavailable")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN")
            return connection
        except RecoveryDBOSError:
            if connection is not None:
                connection.close()
            raise
        except Exception:
            if connection is not None:
                connection.close()
            raise RecoveryDBOSError("dbos_database_unavailable") from None


class _ReadConnection:
    def __init__(self, reader: RecoveryDBOSReader) -> None:
        self._reader = reader
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        self._connection = self._reader._connection()
        return self._connection

    def __exit__(self, *_: object) -> None:
        if self._connection is not None:
            try:
                self._connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            self._connection.close()


def _validate_schema(connection: sqlite3.Connection) -> None:
    try:
        if not _WORKFLOW_COLUMNS.issubset(_table_columns(connection, "workflow_status")):
            raise RecoveryDBOSError("dbos_schema_unsupported")
        if not _WORKFLOW_OUTPUT_COLUMNS.issubset(_table_columns(connection, "workflow_output")):
            raise RecoveryDBOSError("dbos_schema_unsupported")
        if not _OPERATION_COLUMNS.issubset(_table_columns(connection, "operation_outputs")):
            raise RecoveryDBOSError("dbos_schema_unsupported")
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int or version[0] < 0:
            raise RecoveryDBOSError("dbos_schema_unsupported")
    except RecoveryDBOSError:
        raise
    except Exception:
        raise RecoveryDBOSError("dbos_schema_unsupported") from None


def _table_columns(connection: sqlite3.Connection, table: str) -> frozenset[str]:
    if table not in {"workflow_status", "workflow_output", "operation_outputs"}:
        raise RecoveryDBOSError("dbos_schema_unsupported")
    try:
        objects = connection.execute(
            "SELECT type FROM sqlite_master WHERE name = ? COLLATE BINARY",
            (table,),
        ).fetchall()
        if len(objects) != 1 or objects[0]["type"] != "table":
            raise RecoveryDBOSError("dbos_schema_unsupported")
        return frozenset(
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            if type(row["name"]) is str
        )
    except Exception:
        raise RecoveryDBOSError("dbos_schema_unsupported") from None


def _validate_identity(value: object) -> None:
    if type(value) is not str or not value or len(value) > 256:
        raise RecoveryDBOSError("dbos_identity_invalid")


def _required_text(value: object) -> str:
    if type(value) is not str:
        raise RecoveryDBOSError("dbos_row_invalid")
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise RecoveryDBOSError("dbos_row_invalid")
    return value


def _digest(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="strict")).hexdigest()


__all__ = [
    "RecoveryDBOSError",
    "RecoveryDBOSOperation",
    "RecoveryDBOSReader",
    "RecoveryDBOSWorkflowStatus",
]
