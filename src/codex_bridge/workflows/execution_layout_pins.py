"""Display-only layout revision pins for durable Workflow executions."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .definition_layouts import WorkflowDefinitionLayoutStore
from .definitions import (
    DefinitionRepositoryUnavailable,
    _is_symlink_or_junction,
    _utc_now,
    _validate_definition_id,
    _validate_revision,
)

_DATABASE_NAME = "workflow_execution_layout_pins.sqlite"
_TABLE = "workflow_execution_layout_pins"
_COLUMNS = (
    "execution_id",
    "workflow_id",
    "definition_id",
    "definition_revision",
    "pin_state",
    "layout_revision",
    "created_at",
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}\Z", re.ASCII)
_TABLE_DDL = (
    f"CREATE TABLE {_TABLE} ("
    "execution_id TEXT PRIMARY KEY, "
    "workflow_id TEXT NOT NULL, "
    "definition_id TEXT NOT NULL, "
    "definition_revision INTEGER NOT NULL CHECK(definition_revision >= 1), "
    "pin_state TEXT NOT NULL CHECK(pin_state IN ('pinned', 'unavailable')), "
    "layout_revision INTEGER CHECK(layout_revision IS NULL OR layout_revision >= 0), "
    "created_at TEXT NOT NULL, "
    "CHECK((pin_state = 'pinned' AND layout_revision IS NOT NULL) OR "
    "(pin_state = 'unavailable' AND layout_revision IS NULL)))"
)


@dataclass(frozen=True, slots=True)
class ExecutionLayoutPin:
    execution_id: str
    workflow_id: str
    definition_id: str
    definition_revision: int
    state: str
    layout_revision: int | None


class WorkflowExecutionLayoutPinStore:
    """Persist a one-time display revision choice independently from run identity."""

    def __init__(self, state_root: Path) -> None:
        self._state_root = Path(state_root)

    def pin_latest(
        self,
        *,
        execution_id: str,
        workflow_id: str,
        definition_id: str,
        definition_revision: int,
    ) -> ExecutionLayoutPin:
        identity = _validated_identity(
            execution_id, workflow_id, definition_id, definition_revision
        )
        database = self._database_path(create=True)
        if database is None:
            return _unavailable(*identity)
        self._check_database_file(database)
        connection = sqlite3.connect(database, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            self._initialize_or_check_schema(connection)
            row = connection.execute(
                f"SELECT workflow_id, definition_id, definition_revision, pin_state, "
                f"layout_revision FROM {_TABLE} WHERE execution_id = ?",
                (identity[0],),
            ).fetchone()
            if row is not None:
                result = _pin_from_row(identity, row)
                connection.execute("COMMIT")
                return result

            try:
                layout_revision = WorkflowDefinitionLayoutStore(
                    self._state_root
                ).latest_revision_number(identity[2], identity[3])
                pin_state = "pinned"
            except Exception:
                layout_revision = None
                pin_state = "unavailable"
            created_at = _utc_now()
            connection.execute(
                f"INSERT INTO {_TABLE} "
                "(execution_id, workflow_id, definition_id, definition_revision, "
                "pin_state, layout_revision, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (*identity, pin_state, layout_revision, created_at),
            )
            connection.execute("COMMIT")
            return ExecutionLayoutPin(
                *identity,
                state=pin_state,
                layout_revision=layout_revision,
            )
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            return _unavailable(*identity)
        finally:
            connection.close()

    def get(
        self,
        *,
        execution_id: str,
        workflow_id: str,
        definition_id: str,
        definition_revision: int,
    ) -> ExecutionLayoutPin | None:
        identity = _validated_identity(
            execution_id, workflow_id, definition_id, definition_revision
        )
        database = self._database_path(create=False)
        if database is None or not database.exists():
            return None
        self._check_database_file(database)
        connection = self._connect_read(database)
        try:
            self._check_schema(connection)
            row = connection.execute(
                f"SELECT workflow_id, definition_id, definition_revision, pin_state, "
                f"layout_revision FROM {_TABLE} WHERE execution_id = ?",
                (identity[0],),
            ).fetchone()
            return None if row is None else _pin_from_row(identity, row)
        except DefinitionRepositoryUnavailable:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow execution layout pin storage is unavailable"
            ) from None
        finally:
            connection.close()

    def _database_path(self, *, create: bool) -> Path | None:
        try:
            if _is_symlink_or_junction(self._state_root):
                raise DefinitionRepositoryUnavailable(
                    "workflow execution layout pin state root is invalid"
                )
            if create:
                self._state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self._state_root.exists():
                return None
            root = self._state_root.resolve(strict=True)
            if not root.is_dir():
                raise DefinitionRepositoryUnavailable(
                    "workflow execution layout pin state root is invalid"
                )
            return root / _DATABASE_NAME
        except DefinitionRepositoryUnavailable:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow execution layout pin storage is unavailable"
            ) from None

    @staticmethod
    def _check_database_file(database: Path) -> None:
        if _is_symlink_or_junction(database) or (database.exists() and not database.is_file()):
            raise DefinitionRepositoryUnavailable(
                "workflow execution layout pin storage is unavailable"
            )

    @staticmethod
    def _connect_read(database: Path) -> sqlite3.Connection:
        try:
            uri = database.resolve(strict=True).as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA query_only=ON")
            return connection
        except Exception:
            if "connection" in locals():
                connection.close()
            raise DefinitionRepositoryUnavailable(
                "workflow execution layout pin storage is unavailable"
            ) from None

    @classmethod
    def _initialize_or_check_schema(cls, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int:
            raise DefinitionRepositoryUnavailable(
                "workflow execution layout pin storage is unavailable"
            )
        if version[0] == 0:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if tables:
                raise DefinitionRepositoryUnavailable(
                    "workflow execution layout pin storage is unavailable"
                )
            connection.execute(_TABLE_DDL)
            connection.execute("PRAGMA user_version=1")
        cls._check_schema(connection)

    @staticmethod
    def _check_schema(connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        table = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)
        ).fetchone()
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        columns = tuple(
            row[1] for row in connection.execute(f"PRAGMA table_info({_TABLE})").fetchall()
        )
        auxiliary = connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if (
            version is None
            or version[0] != 1
            or table is None
            or tables != {_TABLE}
            or columns != _COLUMNS
            or " ".join(str(table[0]).split()).casefold() != " ".join(_TABLE_DDL.split()).casefold()
            or auxiliary
        ):
            raise DefinitionRepositoryUnavailable(
                "workflow execution layout pin storage is unavailable"
            )


def _validated_identity(
    execution_id: str,
    workflow_id: str,
    definition_id: str,
    definition_revision: int,
) -> tuple[str, str, str, int]:
    if not isinstance(execution_id, str) or _IDENTIFIER.fullmatch(execution_id) is None:
        raise ValueError("execution_id is invalid")
    if not isinstance(workflow_id, str) or _IDENTIFIER.fullmatch(workflow_id) is None:
        raise ValueError("workflow_id is invalid")
    canonical_definition_id = _validate_definition_id(definition_id)
    _validate_revision(definition_revision)
    return execution_id, workflow_id, canonical_definition_id, definition_revision


def _pin_from_row(identity: tuple[str, str, str, int], row: sqlite3.Row) -> ExecutionLayoutPin:
    stored_identity = (
        row["workflow_id"],
        row["definition_id"],
        row["definition_revision"],
    )
    if stored_identity != identity[1:]:
        return _unavailable(*identity)
    pin_state = row["pin_state"]
    layout_revision = row["layout_revision"]
    if pin_state == "pinned" and type(layout_revision) is int and layout_revision >= 0:
        return ExecutionLayoutPin(*identity, state="pinned", layout_revision=layout_revision)
    if pin_state == "unavailable" and layout_revision is None:
        return _unavailable(*identity)
    return _unavailable(*identity)


def _unavailable(
    execution_id: str,
    workflow_id: str,
    definition_id: str,
    definition_revision: int,
) -> ExecutionLayoutPin:
    return ExecutionLayoutPin(
        execution_id,
        workflow_id,
        definition_id,
        definition_revision,
        "unavailable",
        None,
    )


__all__ = ["ExecutionLayoutPin", "WorkflowExecutionLayoutPinStore"]
