from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .definitions import (
    DefinitionMetadataConflict,
    DefinitionRepositoryUnavailable,
    _is_symlink_or_junction,
    _utc_now,
    _validate_definition_id,
)

_DATABASE_NAME = "definition_metadata.sqlite"
_TABLE = "workflow_definition_metadata"
_COLUMNS = {"definition_id", "project_id", "title", "metadata_version", "updated_at"}


@dataclass(frozen=True, slots=True)
class DefinitionMetadata:
    definition_id: str
    project_id: str | None = None
    title: str | None = None
    version: int = 0
    updated_at: str | None = None


class WorkflowDefinitionMetadataStore:
    """Persist editable labels separately from immutable definition revisions."""

    def __init__(self, state_root: Path) -> None:
        self._state_root = Path(state_root)

    def get(self, definition_id: str) -> DefinitionMetadata:
        canonical_id = _validate_definition_id(definition_id)
        database = self._database_path(create=False)
        if database is None or not database.exists():
            return DefinitionMetadata(canonical_id)
        self._check_database_file(database)
        connection = self._connect_read(database)
        try:
            self._check_schema(connection)
            row = connection.execute(
                f"SELECT project_id, title, metadata_version, updated_at FROM {_TABLE} "
                "WHERE definition_id = ?",
                (canonical_id,),
            ).fetchone()
            if row is None:
                return DefinitionMetadata(canonical_id)
            return _metadata_from_row(canonical_id, row)
        except DefinitionRepositoryUnavailable:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition metadata is unavailable"
            ) from None
        finally:
            connection.close()

    def update(
        self,
        definition_id: str,
        *,
        project_id: str | None,
        title: str | None,
        expected_version: int,
    ) -> DefinitionMetadata:
        canonical_id = _validate_definition_id(definition_id)
        if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
            raise ValueError("project_id must be a non-empty ID or null")
        if title is not None and not isinstance(title, str):
            raise ValueError("title must be a string or null")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("expected metadata version is invalid")
        normalized_title = title.strip() if isinstance(title, str) else None
        if normalized_title == "":
            normalized_title = None

        database = self._database_path(create=True)
        if database is None:
            raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")
        self._check_database_file(database)
        connection = sqlite3.connect(database, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            if not database.exists():
                raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")
            if os.name != "nt":
                database.chmod(0o600)
            connection.execute("BEGIN IMMEDIATE")
            self._initialize_or_check_schema(connection)
            row = connection.execute(
                f"SELECT project_id, title, metadata_version, updated_at FROM {_TABLE} "
                "WHERE definition_id = ?",
                (canonical_id,),
            ).fetchone()
            current_version = 0 if row is None else row["metadata_version"]
            if type(current_version) is not int or current_version != expected_version:
                raise DefinitionMetadataConflict("workflow definition metadata changed")
            next_version = current_version + 1
            updated_at = _utc_now()
            connection.execute(
                f"INSERT INTO {_TABLE} "
                "(definition_id, project_id, title, metadata_version, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(definition_id) DO UPDATE SET "
                "project_id=excluded.project_id, title=excluded.title, "
                "metadata_version=excluded.metadata_version, updated_at=excluded.updated_at",
                (canonical_id, project_id, normalized_title, next_version, updated_at),
            )
            connection.execute("COMMIT")
            return DefinitionMetadata(
                canonical_id, project_id, normalized_title, next_version, updated_at
            )
        except DefinitionMetadataConflict:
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
                "workflow definition metadata is unavailable"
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
                "workflow definition metadata is unavailable"
            ) from None

    @staticmethod
    def _check_database_file(database: Path) -> None:
        if _is_symlink_or_junction(database) or (database.exists() and not database.is_file()):
            raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")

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
            raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")

    @classmethod
    def _initialize_or_check_schema(cls, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int:
            raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")
        if version[0] == 0:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if tables:
                raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")
            connection.execute(
                f"CREATE TABLE {_TABLE} ("
                "definition_id TEXT PRIMARY KEY, project_id TEXT NULL, title TEXT NULL, "
                "metadata_version INTEGER NOT NULL CHECK(metadata_version >= 1), "
                "updated_at TEXT NOT NULL)"
            )
            connection.execute("PRAGMA user_version=1")
        cls._check_schema(connection)


def attach_metadata_database(connection: sqlite3.Connection, state_root: Path) -> bool:
    database = Path(state_root) / _DATABASE_NAME
    if not database.exists():
        return False
    WorkflowDefinitionMetadataStore._check_database_file(database)
    connection.execute(
        "ATTACH DATABASE ? AS definition_metadata",
        (database.resolve(strict=True).as_uri() + "?mode=ro",),
    )
    version = connection.execute("PRAGMA definition_metadata.user_version").fetchone()
    table = connection.execute(
        "SELECT name FROM definition_metadata.sqlite_master WHERE type='table' AND name=?",
        (_TABLE,),
    ).fetchone()
    columns = {
        row[1]
        for row in connection.execute(f"PRAGMA definition_metadata.table_info({_TABLE})").fetchall()
    }
    if version is None or version[0] != 1 or table is None or columns != _COLUMNS:
        raise DefinitionRepositoryUnavailable("workflow definition metadata is unavailable")
    return True


def metadata_filter_clause(
    *,
    attached: bool,
    project_id: str | None,
    unassigned: bool,
    known_project_ids: tuple[str, ...],
) -> tuple[str | None, tuple[object, ...]]:
    if project_id is not None and unassigned:
        raise ValueError("project_id and unassigned cannot be combined")
    if project_id is not None:
        return ("metadata.project_id = ?", (project_id,)) if attached else ("0", ())
    if not unassigned or not attached or not known_project_ids:
        return None, ()
    placeholders = ", ".join("?" for _ in known_project_ids)
    return (
        f"(metadata.project_id IS NULL OR metadata.project_id NOT IN ({placeholders}))",
        known_project_ids,
    )


def _metadata_from_row(definition_id: str, row: sqlite3.Row) -> DefinitionMetadata:
    project_id = row["project_id"]
    title = row["title"]
    version = row["metadata_version"]
    updated_at = row["updated_at"]
    if (
        project_id is not None
        and not isinstance(project_id, str)
        or title is not None
        and not isinstance(title, str)
        or type(version) is not int
        or version < 1
        or not isinstance(updated_at, str)
    ):
        raise DefinitionRepositoryUnavailable("workflow definition metadata is invalid")
    return DefinitionMetadata(definition_id, project_id, title, version, updated_at)
