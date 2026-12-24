from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from .definitions import (
    DefinitionFlowDirectionConflict,
    DefinitionRepositoryUnavailable,
    _is_symlink_or_junction,
    _utc_now,
    _validate_definition_id,
)

FlowDirection = Literal["top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top"]
_DATABASE_NAME = "definition_flow_directions.sqlite"
_TABLE = "workflow_definition_flow_directions"
_COLUMNS = {"definition_id", "flow_direction", "flow_direction_version", "updated_at"}
_DIRECTIONS = frozenset({"top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top"})


@dataclass(frozen=True, slots=True)
class DefinitionFlowDirection:
    definition_id: str
    flow_direction: FlowDirection = "top_to_bottom"
    version: int = 0
    updated_at: str | None = None


class WorkflowDefinitionFlowDirectionStore:
    """Persist display direction independently from definitions and layout snapshots."""

    def __init__(self, state_root: Path) -> None:
        self._state_root = Path(state_root)

    def get(self, definition_id: str) -> DefinitionFlowDirection:
        canonical_id = _validate_definition_id(definition_id)
        database = self._database_path(create=False)
        if database is None or not database.exists():
            return DefinitionFlowDirection(canonical_id)
        self._check_database_file(database)
        connection = self._connect_read(database)
        try:
            self._check_schema(connection)
            row = connection.execute(
                f"SELECT flow_direction, flow_direction_version, updated_at FROM {_TABLE} "
                "WHERE definition_id = ?",
                (canonical_id,),
            ).fetchone()
            if row is None:
                return DefinitionFlowDirection(canonical_id)
            return _flow_direction_from_row(canonical_id, row)
        except DefinitionRepositoryUnavailable:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            ) from None
        finally:
            connection.close()

    def update(
        self,
        definition_id: str,
        *,
        flow_direction: FlowDirection,
        expected_version: int,
    ) -> DefinitionFlowDirection:
        canonical_id = _validate_definition_id(definition_id)
        if not isinstance(flow_direction, str) or flow_direction not in _DIRECTIONS:
            raise ValueError("workflow definition flow direction is invalid")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("workflow definition flow direction version is invalid")

        database = self._database_path(create=True)
        if database is None:
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            )
        self._check_database_file(database)
        connection = sqlite3.connect(database, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            if not database.exists():
                raise DefinitionRepositoryUnavailable(
                    "workflow definition flow direction is unavailable"
                )
            if os.name != "nt":
                database.chmod(0o600)
            connection.execute("BEGIN IMMEDIATE")
            self._initialize_or_check_schema(connection)
            row = connection.execute(
                f"SELECT flow_direction, flow_direction_version, updated_at FROM {_TABLE} "
                "WHERE definition_id = ?",
                (canonical_id,),
            ).fetchone()
            current = (
                DefinitionFlowDirection(canonical_id)
                if row is None
                else _flow_direction_from_row(canonical_id, row)
            )
            if current.version != expected_version:
                raise DefinitionFlowDirectionConflict("workflow definition flow direction changed")
            if current.flow_direction == flow_direction:
                connection.execute("COMMIT")
                return current

            next_version = current.version + 1
            updated_at = _utc_now()
            connection.execute(
                f"INSERT INTO {_TABLE} "
                "(definition_id, flow_direction, flow_direction_version, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(definition_id) DO UPDATE SET "
                "flow_direction=excluded.flow_direction, "
                "flow_direction_version=excluded.flow_direction_version, "
                "updated_at=excluded.updated_at",
                (canonical_id, flow_direction, next_version, updated_at),
            )
            connection.execute("COMMIT")
            return DefinitionFlowDirection(canonical_id, flow_direction, next_version, updated_at)
        except DefinitionFlowDirectionConflict:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        except DefinitionRepositoryUnavailable:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            ) from None
        finally:
            connection.close()

    def _database_path(self, *, create: bool) -> Path | None:
        try:
            if _is_symlink_or_junction(self._state_root):
                raise DefinitionRepositoryUnavailable("workflow definition state root is invalid")
            if create:
                self._state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self._state_root.exists():
                return None
            root = self._state_root.resolve(strict=True)
            if not root.is_dir():
                raise DefinitionRepositoryUnavailable("workflow definition state root is invalid")
            return root / _DATABASE_NAME
        except DefinitionRepositoryUnavailable:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            ) from None

    @staticmethod
    def _check_database_file(database: Path) -> None:
        if _is_symlink_or_junction(database) or (database.exists() and not database.is_file()):
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            )

    @staticmethod
    def _connect_read(database: Path) -> sqlite3.Connection:
        uri = database.resolve(strict=True).as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA query_only=ON")
        return connection

    @staticmethod
    def _check_schema(connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)
        ).fetchone()
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({_TABLE})").fetchall()}
        if version is None or version[0] != 1 or table is None or columns != _COLUMNS:
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            )

    @classmethod
    def _initialize_or_check_schema(cls, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int:
            raise DefinitionRepositoryUnavailable(
                "workflow definition flow direction is unavailable"
            )
        if version[0] == 0:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if tables:
                raise DefinitionRepositoryUnavailable(
                    "workflow definition flow direction is unavailable"
                )
            connection.execute(
                f"CREATE TABLE {_TABLE} ("
                "definition_id TEXT PRIMARY KEY, "
                "flow_direction TEXT NOT NULL CHECK(flow_direction IN "
                "('top_to_bottom', 'left_to_right', 'right_to_left', 'bottom_to_top')), "
                "flow_direction_version INTEGER NOT NULL CHECK(flow_direction_version >= 1), "
                "updated_at TEXT NOT NULL)"
            )
            connection.execute("PRAGMA user_version=1")
        cls._check_schema(connection)


def _flow_direction_from_row(definition_id: str, row: sqlite3.Row) -> DefinitionFlowDirection:
    direction = row["flow_direction"]
    version = row["flow_direction_version"]
    updated_at = row["updated_at"]
    if (
        not isinstance(direction, str)
        or direction not in _DIRECTIONS
        or type(version) is not int
        or version < 1
        or not isinstance(updated_at, str)
    ):
        raise DefinitionRepositoryUnavailable("workflow definition flow direction is invalid")
    return DefinitionFlowDirection(
        definition_id, cast(FlowDirection, direction), version, updated_at
    )
