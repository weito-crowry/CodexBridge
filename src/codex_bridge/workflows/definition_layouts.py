from __future__ import annotations

import json
import math
import os
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, cast
from uuid import UUID

from .definitions import (
    DefinitionInvalid,
    DefinitionLayoutConflict,
    DefinitionNotFound,
    DefinitionRepositoryUnavailable,
    _is_symlink_or_junction,
    _utc_now,
    _validate_definition_id,
    _validate_revision,
)
from .layout_types import (
    WORKFLOW_NODE_SHAPES,
    is_standard_workflow_port_key,
    parse_workflow_edge_key,
)

_DATABASE_NAME = "definition_layouts.sqlite"
_TABLE = "workflow_definition_layout_revisions"
_COLUMNS = (
    "definition_id",
    "definition_revision",
    "layout_revision",
    "created_at",
    "schema_version",
    "payload_json",
)
_TABLE_DDL_V1 = (
    f"CREATE TABLE {_TABLE} ("
    "definition_id TEXT NOT NULL, "
    "definition_revision INTEGER NOT NULL CHECK(definition_revision >= 1), "
    "layout_revision INTEGER NOT NULL CHECK(layout_revision >= 1), "
    "created_at TEXT NOT NULL, "
    "schema_version INTEGER NOT NULL CHECK(schema_version = 1), "
    "payload_json TEXT NOT NULL, "
    "PRIMARY KEY(definition_id, definition_revision, layout_revision))"
)
_TABLE_DDL = (
    f"CREATE TABLE {_TABLE} ("
    "definition_id TEXT NOT NULL, "
    "definition_revision INTEGER NOT NULL CHECK(definition_revision >= 1), "
    "layout_revision INTEGER NOT NULL CHECK(layout_revision >= 1), "
    "created_at TEXT NOT NULL, "
    "schema_version INTEGER NOT NULL CHECK(schema_version IN (1, 2)), "
    "payload_json TEXT NOT NULL, "
    "PRIMARY KEY(definition_id, definition_revision, layout_revision))"
)
_EMPTY_LAYOUT: dict[str, Any] = {
    "schema_version": 2,
    "scopes": {},
    "custom_ports_by_scope": {},
    "edge_endpoint_overrides_by_scope": {},
}
_EMPTY_LAYOUT_V1: dict[str, Any] = {"schema_version": 1, "scopes": {}}
_MAX_COORDINATE = 10_000_000
_MAX_SQLITE_INTEGER = 9_223_372_036_854_775_807
_DEFAULT_HISTORY_LIMIT = 50
_MAX_HISTORY_LIMIT = 100
_JOURNAL_MODE_LOCK = Lock()
_DisplayEndpointMap = Mapping[str, Mapping[str, Collection[tuple[str, str]]]]


@dataclass(frozen=True, slots=True)
class DefinitionLayoutRevision:
    definition_id: str
    definition_revision: int
    layout_revision: int
    created_at: str | None
    schema_version: int
    layout: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DefinitionLayoutPage:
    items: tuple[DefinitionLayoutRevision, ...]
    next_cursor: int | None


class WorkflowDefinitionLayoutStore:
    """Store immutable layout snapshots independently from definition revisions."""

    def __init__(self, state_root: Path) -> None:
        self._state_root = Path(state_root)

    def get(
        self,
        definition_id: str,
        definition_revision: int,
        *,
        valid_nodes_by_scope: Mapping[str, Collection[str]],
        valid_edges_by_scope: Mapping[str, Collection[str]] | None = None,
        edge_display_endpoints_by_scope: Mapping[str, Mapping[str, Collection[tuple[str, str]]]]
        | None = None,
        layout_revision: int | None = None,
    ) -> DefinitionLayoutRevision:
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(definition_revision)
        if layout_revision is not None:
            _validate_layout_revision(layout_revision)
        database = self._database_path(create=False)
        if database is None:
            if layout_revision not in (None, 0):
                raise DefinitionNotFound("workflow definition layout was not found")
            return _empty_revision(canonical_id, definition_revision)
        self._check_database_file(database)
        if not database.exists():
            if layout_revision not in (None, 0):
                raise DefinitionNotFound("workflow definition layout was not found")
            return _empty_revision(canonical_id, definition_revision)
        connection = self._connect_read(database)
        try:
            self._check_schema(connection)
            selected_revision = layout_revision
            if selected_revision is None:
                row = connection.execute(
                    f"SELECT MAX(layout_revision) FROM {_TABLE} "
                    "WHERE definition_id = ? AND definition_revision = ?",
                    (canonical_id, definition_revision),
                ).fetchone()
                selected_revision = 0 if row is None or row[0] is None else row[0]
                if type(selected_revision) is not int or selected_revision < 0:
                    raise DefinitionRepositoryUnavailable(
                        "workflow definition layout storage is unavailable"
                    )
            if selected_revision == 0:
                return _empty_revision(canonical_id, definition_revision)
            row = connection.execute(
                f"SELECT layout_revision, created_at, schema_version, payload_json "
                f"FROM {_TABLE} WHERE definition_id = ? AND definition_revision = ? "
                "AND layout_revision = ?",
                (canonical_id, definition_revision, selected_revision),
            ).fetchone()
            if row is None:
                raise DefinitionNotFound("workflow definition layout was not found")
            return _layout_from_row(
                canonical_id,
                definition_revision,
                row,
                valid_nodes_by_scope=valid_nodes_by_scope,
                valid_edges_by_scope=valid_edges_by_scope,
                edge_display_endpoints_by_scope=edge_display_endpoints_by_scope,
            )
        except (DefinitionNotFound, DefinitionInvalid, DefinitionRepositoryUnavailable):
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            ) from None
        finally:
            connection.close()

    def latest_revision_number(self, definition_id: str, definition_revision: int) -> int:
        """Read the latest layout revision without loading or creating the layout database."""
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(definition_revision)
        database = self._database_path(create=False)
        if database is None or not database.exists():
            return 0
        self._check_database_file(database)
        connection = self._connect_read(database)
        try:
            self._check_schema(connection)
            row = connection.execute(
                f"SELECT MAX(layout_revision) FROM {_TABLE} "
                "WHERE definition_id = ? AND definition_revision = ?",
                (canonical_id, definition_revision),
            ).fetchone()
            revision = 0 if row is None or row[0] is None else row[0]
            if type(revision) is not int or revision < 0:
                raise DefinitionRepositoryUnavailable(
                    "workflow definition layout storage is unavailable"
                )
            return revision
        except DefinitionRepositoryUnavailable:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            ) from None
        finally:
            connection.close()

    def list_history(
        self,
        definition_id: str,
        definition_revision: int,
        *,
        valid_nodes_by_scope: Mapping[str, Collection[str]],
        valid_edges_by_scope: Mapping[str, Collection[str]] | None = None,
        edge_display_endpoints_by_scope: Mapping[str, Mapping[str, Collection[tuple[str, str]]]]
        | None = None,
        limit: int = _DEFAULT_HISTORY_LIMIT,
        cursor: int | None = None,
    ) -> DefinitionLayoutPage:
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(definition_revision)
        if type(limit) is not int or not 1 <= limit <= _MAX_HISTORY_LIMIT:
            raise DefinitionInvalid("workflow definition layout history limit is invalid")
        if cursor is not None:
            _validate_layout_revision(cursor)
            if cursor == 0:
                raise DefinitionInvalid("workflow definition layout cursor is invalid")
        database = self._database_path(create=False)
        if database is None:
            return DefinitionLayoutPage((), None)
        self._check_database_file(database)
        if not database.exists():
            return DefinitionLayoutPage((), None)
        connection = self._connect_read(database)
        try:
            self._check_schema(connection)
            sql = (
                f"SELECT layout_revision, created_at, schema_version, payload_json "
                f"FROM {_TABLE} WHERE definition_id = ? AND definition_revision = ? "
            )
            parameters: tuple[object, ...] = (canonical_id, definition_revision)
            if cursor is not None:
                sql += "AND layout_revision < ? "
                parameters += (cursor,)
            sql += "ORDER BY layout_revision DESC LIMIT ?"
            parameters += (limit + 1,)
            rows = connection.execute(sql, parameters).fetchall()
            selected = rows[:limit]
            items = tuple(
                _layout_from_row(
                    canonical_id,
                    definition_revision,
                    row,
                    valid_nodes_by_scope=valid_nodes_by_scope,
                    valid_edges_by_scope=valid_edges_by_scope,
                    edge_display_endpoints_by_scope=edge_display_endpoints_by_scope,
                )
                for row in selected
            )
            next_cursor = items[-1].layout_revision if len(rows) > limit and items else None
            return DefinitionLayoutPage(items, next_cursor)
        except (DefinitionInvalid, DefinitionRepositoryUnavailable):
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            ) from None
        finally:
            connection.close()

    def save(
        self,
        definition_id: str,
        definition_revision: int,
        *,
        expected_layout_revision: int,
        layout: object,
        valid_nodes_by_scope: Mapping[str, Collection[str]],
        valid_edges_by_scope: Mapping[str, Collection[str]] | None = None,
        edge_display_endpoints_by_scope: Mapping[str, Mapping[str, Collection[tuple[str, str]]]]
        | None = None,
    ) -> DefinitionLayoutRevision:
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(definition_revision)
        _validate_layout_revision(expected_layout_revision)
        legacy_input = isinstance(layout, Mapping) and layout.get("schema_version") == 1
        canonical_layout = _canonicalize_write_layout(
            layout,
            valid_nodes_by_scope,
            valid_edges_by_scope,
            edge_display_endpoints_by_scope,
        )
        payload_json = _canonical_json(canonical_layout)

        database = self._database_path(create=True)
        if database is None:
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            )
        self._check_database_file(database)
        try:
            connection = sqlite3.connect(database, timeout=10.0, isolation_level=None)
        except Exception:
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            ) from None
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=10000")
            with _JOURNAL_MODE_LOCK:
                journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
                if journal_mode is None or str(journal_mode[0]).lower() != "wal":
                    connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            if not database.exists():
                raise DefinitionRepositoryUnavailable(
                    "workflow definition layout storage is unavailable"
                )
            if os.name != "nt":
                database.chmod(0o600)
            connection.execute("BEGIN IMMEDIATE")
            self._initialize_or_check_schema(connection)
            row = connection.execute(
                f"SELECT layout_revision, created_at, schema_version, payload_json FROM {_TABLE} "
                "WHERE definition_id = ? AND definition_revision = ? "
                "ORDER BY layout_revision DESC LIMIT 1",
                (canonical_id, definition_revision),
            ).fetchone()
            current_revision = 0 if row is None else row["layout_revision"]
            current_payload = _canonical_json(_EMPTY_LAYOUT) if row is None else row["payload_json"]
            if type(current_revision) is not int or current_revision < 0:
                raise DefinitionRepositoryUnavailable(
                    "workflow definition layout storage is unavailable"
                )
            if row is not None:
                _layout_from_row(
                    canonical_id,
                    definition_revision,
                    row,
                    valid_nodes_by_scope=valid_nodes_by_scope,
                    valid_edges_by_scope=valid_edges_by_scope,
                    edge_display_endpoints_by_scope=edge_display_endpoints_by_scope,
                )
                if legacy_input and row["schema_version"] == 2:
                    existing_layout = _layout_from_row(
                        canonical_id,
                        definition_revision,
                        row,
                        valid_nodes_by_scope=valid_nodes_by_scope,
                        valid_edges_by_scope=valid_edges_by_scope,
                        edge_display_endpoints_by_scope=edge_display_endpoints_by_scope,
                    ).layout
                    canonical_layout["custom_ports_by_scope"] = existing_layout[
                        "custom_ports_by_scope"
                    ]
                    canonical_layout["edge_endpoint_overrides_by_scope"] = existing_layout[
                        "edge_endpoint_overrides_by_scope"
                    ]
                    canonical_layout = _canonicalize_layout(
                        canonical_layout,
                        valid_nodes_by_scope,
                        valid_edges_by_scope,
                        edge_display_endpoints_by_scope,
                    )
                    payload_json = _canonical_json(canonical_layout)
            if current_revision != expected_layout_revision:
                raise DefinitionLayoutConflict("workflow definition layout changed")

            if current_payload == payload_json:
                connection.execute("COMMIT")
                if row is None:
                    return _empty_revision(canonical_id, definition_revision)
                saved = connection.execute(
                    f"SELECT layout_revision, created_at, schema_version, payload_json "
                    f"FROM {_TABLE} WHERE definition_id = ? AND definition_revision = ? "
                    "AND layout_revision = ?",
                    (canonical_id, definition_revision, current_revision),
                ).fetchone()
                if saved is None:
                    raise DefinitionRepositoryUnavailable(
                        "workflow definition layout storage is unavailable"
                    )
                return _layout_from_row(
                    canonical_id,
                    definition_revision,
                    saved,
                    valid_nodes_by_scope=valid_nodes_by_scope,
                    valid_edges_by_scope=valid_edges_by_scope,
                    edge_display_endpoints_by_scope=edge_display_endpoints_by_scope,
                )

            next_revision = current_revision + 1
            created_at = _utc_now()
            connection.execute(
                f"INSERT INTO {_TABLE} "
                "(definition_id, definition_revision, layout_revision, created_at, "
                "schema_version, payload_json) VALUES (?, ?, ?, ?, 2, ?)",
                (canonical_id, definition_revision, next_revision, created_at, payload_json),
            )
            connection.execute("COMMIT")
            return DefinitionLayoutRevision(
                canonical_id,
                definition_revision,
                next_revision,
                created_at,
                2,
                canonical_layout,
            )
        except (DefinitionInvalid, DefinitionLayoutConflict, DefinitionRepositoryUnavailable):
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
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
                "workflow definition layout storage is unavailable"
            ) from None

    @staticmethod
    def _check_database_file(database: Path) -> None:
        if _is_symlink_or_junction(database) or (database.exists() and not database.is_file()):
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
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
                "workflow definition layout storage is unavailable"
            ) from None

    @staticmethod
    def _check_schema(connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        table = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)
        ).fetchone()
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        column_info = connection.execute(f"PRAGMA table_info({_TABLE})").fetchall()
        columns = tuple(row[1] for row in column_info)
        column_schema = tuple((row[1], str(row[2]).upper(), row[3], row[5]) for row in column_info)
        expected_column_schema = (
            ("definition_id", "TEXT", 1, 1),
            ("definition_revision", "INTEGER", 1, 2),
            ("layout_revision", "INTEGER", 1, 3),
            ("created_at", "TEXT", 1, 0),
            ("schema_version", "INTEGER", 1, 0),
            ("payload_json", "TEXT", 1, 0),
        )
        auxiliary_objects = connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        expected_ddl = _TABLE_DDL_V1 if version is not None and version[0] == 1 else _TABLE_DDL
        if (
            version is None
            or version[0] not in {1, 2}
            or table is None
            or tables != {_TABLE}
            or columns != _COLUMNS
            or column_schema != expected_column_schema
            or " ".join(str(table[1]).split()).casefold()
            != " ".join(expected_ddl.split()).casefold()
            or auxiliary_objects
        ):
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            )

    @classmethod
    def _initialize_or_check_schema(cls, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or type(version[0]) is not int:
            raise DefinitionRepositoryUnavailable(
                "workflow definition layout storage is unavailable"
            )
        if version[0] == 0:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if tables:
                raise DefinitionRepositoryUnavailable(
                    "workflow definition layout storage is unavailable"
                )
            connection.execute(_TABLE_DDL)
            connection.execute("PRAGMA user_version=2")
        elif version[0] == 1:
            cls._check_schema(connection)
            legacy_table = f"{_TABLE}_v1_migration"
            connection.execute(f"ALTER TABLE {_TABLE} RENAME TO {legacy_table}")
            connection.execute(_TABLE_DDL)
            connection.execute(
                f"INSERT INTO {_TABLE} ({', '.join(_COLUMNS)}) "
                f"SELECT {', '.join(_COLUMNS)} FROM {legacy_table}"
            )
            connection.execute(f"DROP TABLE {legacy_table}")
            connection.execute("PRAGMA user_version=2")
        cls._check_schema(connection)


def _empty_revision(definition_id: str, definition_revision: int) -> DefinitionLayoutRevision:
    return DefinitionLayoutRevision(
        definition_id,
        definition_revision,
        0,
        None,
        1,
        dict(_EMPTY_LAYOUT_V1),
    )


def _validate_layout_revision(revision: object) -> None:
    if type(revision) is not int or revision < 0 or revision > _MAX_SQLITE_INTEGER:
        raise DefinitionInvalid("workflow definition layout revision is invalid")


def _canonicalize_layout(
    value: object,
    valid_nodes_by_scope: Mapping[str, Collection[str]],
    valid_edges_by_scope: Mapping[str, Collection[str]] | None = None,
    edge_display_endpoints_by_scope: _DisplayEndpointMap | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DefinitionInvalid("workflow definition layout is invalid")
    schema_version = value.get("schema_version")
    if type(schema_version) is not int or schema_version not in {1, 2}:
        raise DefinitionInvalid("workflow definition layout schema is invalid")
    expected_keys = (
        {"schema_version", "scopes"}
        if schema_version == 1
        else {
            "schema_version",
            "scopes",
            "custom_ports_by_scope",
            "edge_endpoint_overrides_by_scope",
        }
    )
    if set(value) != expected_keys:
        raise DefinitionInvalid("workflow definition layout is invalid")
    scopes_value = value.get("scopes")
    if not isinstance(scopes_value, Mapping):
        raise DefinitionInvalid("workflow definition layout scopes are invalid")

    scopes: dict[str, Any] = {}
    for scope_pointer, nodes_value in scopes_value.items():
        if not isinstance(scope_pointer, str) or scope_pointer not in valid_nodes_by_scope:
            raise DefinitionInvalid("workflow definition layout scope pointer is invalid")
        if not isinstance(nodes_value, Mapping):
            raise DefinitionInvalid("workflow definition layout nodes are invalid")
        nodes: dict[str, Any] = {}
        for node_pointer, node_value in nodes_value.items():
            if (
                not isinstance(node_pointer, str)
                or node_pointer not in valid_nodes_by_scope[scope_pointer]
            ):
                raise DefinitionInvalid("workflow definition layout node pointer is invalid")
            if not isinstance(node_value, Mapping) or set(node_value) - {"x", "y", "shape"}:
                raise DefinitionInvalid("workflow definition layout node is invalid")
            if not {"x", "y"} <= set(node_value):
                raise DefinitionInvalid("workflow definition layout coordinates are invalid")
            if node_pointer.startswith("@scope:") and "shape" in node_value:
                raise DefinitionInvalid("workflow definition layout shape is invalid")
            x = _coordinate(node_value["x"])
            y = _coordinate(node_value["y"])
            normalized: dict[str, Any] = {"x": x, "y": y}
            if "shape" in node_value:
                shape = node_value["shape"]
                if not isinstance(shape, str) or shape not in WORKFLOW_NODE_SHAPES:
                    raise DefinitionInvalid("workflow definition layout shape is invalid")
                normalized["shape"] = shape
            nodes[node_pointer] = normalized
        for node_pointer in tuple(nodes):
            if node_pointer.startswith("@loop:") and node_pointer.endswith(":start"):
                legacy_pointer = node_pointer[len("@loop:") : -len(":start")]
                if legacy_pointer in nodes:
                    raise DefinitionInvalid("workflow definition layout has duplicate loop start")
        scopes[scope_pointer] = nodes
    if schema_version == 1:
        return {"schema_version": 1, "scopes": scopes}

    custom_ports = _canonicalize_custom_ports(
        value.get("custom_ports_by_scope"), valid_nodes_by_scope
    )
    edge_overrides = _canonicalize_edge_overrides(
        value.get("edge_endpoint_overrides_by_scope"),
        valid_nodes_by_scope,
        valid_edges_by_scope or {},
        custom_ports,
        edge_display_endpoints_by_scope,
    )
    return {
        "schema_version": 2,
        "scopes": scopes,
        "custom_ports_by_scope": custom_ports,
        "edge_endpoint_overrides_by_scope": edge_overrides,
    }


def _canonicalize_write_layout(
    value: object,
    valid_nodes_by_scope: Mapping[str, Collection[str]],
    valid_edges_by_scope: Mapping[str, Collection[str]] | None,
    edge_display_endpoints_by_scope: _DisplayEndpointMap | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DefinitionInvalid("workflow definition layout is invalid")
    if value.get("schema_version") == 1:
        v1_layout = _canonicalize_layout(
            value,
            valid_nodes_by_scope,
            valid_edges_by_scope,
            edge_display_endpoints_by_scope,
        )
        value = {
            "schema_version": 2,
            "scopes": v1_layout["scopes"],
            "custom_ports_by_scope": {},
            "edge_endpoint_overrides_by_scope": {},
        }
    return _canonicalize_layout(
        value,
        valid_nodes_by_scope,
        valid_edges_by_scope,
        edge_display_endpoints_by_scope,
    )


def _canonicalize_custom_ports(
    value: object,
    valid_nodes_by_scope: Mapping[str, Collection[str]],
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DefinitionInvalid("workflow definition custom ports are invalid")
    result: dict[str, Any] = {}
    seen_ids: set[str] = set()
    for scope_pointer, nodes_value in value.items():
        if not isinstance(scope_pointer, str) or scope_pointer not in valid_nodes_by_scope:
            raise DefinitionInvalid("workflow definition custom port scope is invalid")
        if not isinstance(nodes_value, Mapping):
            raise DefinitionInvalid("workflow definition custom port nodes are invalid")
        nodes: dict[str, Any] = {}
        for node_pointer, ports_value in nodes_value.items():
            if (
                not isinstance(node_pointer, str)
                or node_pointer not in valid_nodes_by_scope[scope_pointer]
            ):
                raise DefinitionInvalid("workflow definition custom port node is invalid")
            if not isinstance(ports_value, Mapping):
                raise DefinitionInvalid("workflow definition custom ports are invalid")
            ports: dict[str, Any] = {}
            for port_id, coordinates in ports_value.items():
                if not isinstance(port_id, str) or _canonical_uuid(port_id) is None:
                    raise DefinitionInvalid("workflow definition custom port UUID is invalid")
                if port_id in seen_ids:
                    raise DefinitionInvalid("workflow definition custom port UUID is duplicated")
                if not isinstance(coordinates, Mapping) or set(coordinates) != {"u", "v"}:
                    raise DefinitionInvalid(
                        "workflow definition custom port coordinates are invalid"
                    )
                u = _normalized_fraction(coordinates["u"])
                v = _normalized_fraction(coordinates["v"])
                if u == 0.5 and v == 0.5:
                    raise DefinitionInvalid("workflow definition custom port cannot be at center")
                seen_ids.add(port_id)
                ports[port_id] = {"u": u, "v": v}
            if ports:
                nodes[node_pointer] = ports
        if nodes:
            result[scope_pointer] = nodes
    return result


def _canonicalize_edge_overrides(
    value: object,
    valid_nodes_by_scope: Mapping[str, Collection[str]],
    valid_edges_by_scope: Mapping[str, Collection[str]],
    custom_ports: Mapping[str, Any],
    edge_display_endpoints_by_scope: _DisplayEndpointMap | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DefinitionInvalid("workflow definition edge overrides are invalid")
    result: dict[str, Any] = {}
    for scope_pointer, edges_value in value.items():
        if not isinstance(scope_pointer, str) or scope_pointer not in valid_nodes_by_scope:
            raise DefinitionInvalid("workflow definition edge override scope is invalid")
        if not isinstance(edges_value, Mapping):
            raise DefinitionInvalid("workflow definition edge overrides are invalid")
        edges: dict[str, Any] = {}
        for edge_key, override_value in edges_value.items():
            selection = parse_workflow_edge_key(edge_key)
            scope_display_edges = (
                edge_display_endpoints_by_scope.get(scope_pointer, {})
                if edge_display_endpoints_by_scope is not None
                else None
            )
            valid_edge_keys = (
                scope_display_edges
                if scope_display_edges is not None
                else valid_edges_by_scope.get(scope_pointer, ())
            )
            if selection is None or edge_key not in valid_edge_keys:
                raise DefinitionInvalid("workflow definition edge key is invalid")
            if (
                not isinstance(override_value, Mapping)
                or not set(override_value) <= {"source", "target"}
                or not override_value
            ):
                raise DefinitionInvalid("workflow definition edge override is invalid")
            normalized: dict[str, str] = {}
            for side in ("source", "target"):
                if side not in override_value:
                    continue
                endpoint = override_value[side]
                if not isinstance(endpoint, str):
                    raise DefinitionInvalid("workflow definition edge endpoint is invalid")
                if endpoint.startswith("standard:"):
                    if not is_standard_workflow_port_key(endpoint[len("standard:") :]):
                        raise DefinitionInvalid("workflow definition standard port is invalid")
                elif endpoint.startswith("custom:"):
                    port_id = endpoint[len("custom:") :]
                    if scope_display_edges is None:
                        endpoint_nodes = {
                            selection.source if side == "source" else selection.target
                        }
                    else:
                        side_index = 0 if side == "source" else 1
                        endpoint_nodes = {
                            endpoints[side_index] for endpoints in scope_display_edges[edge_key]
                        }
                    if (
                        _canonical_uuid(port_id) is None
                        or not endpoint_nodes
                        or any(
                            endpoint_node not in valid_nodes_by_scope[scope_pointer]
                            for endpoint_node in endpoint_nodes
                        )
                        or not any(
                            port_id in custom_ports.get(scope_pointer, {}).get(endpoint_node, {})
                            for endpoint_node in endpoint_nodes
                        )
                    ):
                        raise DefinitionInvalid("workflow definition custom endpoint is invalid")
                else:
                    raise DefinitionInvalid("workflow definition edge endpoint is invalid")
                normalized[side] = endpoint
            edges[edge_key] = normalized
        if edges:
            result[scope_pointer] = edges
    return result


def _canonical_uuid(value: str) -> str | None:
    try:
        normalized = str(UUID(value))
    except (ValueError, AttributeError):
        return None
    return normalized if normalized == value else None


def _normalized_fraction(value: object) -> float:
    if type(value) not in {int, float}:
        raise DefinitionInvalid("workflow definition custom port coordinate is invalid")
    try:
        coordinate = float(cast(int | float, value))
    except (OverflowError, ValueError):
        raise DefinitionInvalid("workflow definition custom port coordinate is invalid") from None
    if not math.isfinite(coordinate) or not 0.0 <= coordinate <= 1.0:
        raise DefinitionInvalid("workflow definition custom port coordinate is invalid")
    return 0.0 if coordinate == 0 else coordinate


def _coordinate(value: object) -> float:
    if type(value) not in {int, float}:
        raise DefinitionInvalid("workflow definition layout coordinate is invalid")
    if isinstance(value, int) and abs(value) > _MAX_COORDINATE:
        raise DefinitionInvalid("workflow definition layout coordinate is invalid")
    try:
        coordinate = float(cast(int | float, value))
    except (OverflowError, ValueError):
        raise DefinitionInvalid("workflow definition layout coordinate is invalid") from None
    if not math.isfinite(coordinate) or abs(coordinate) > _MAX_COORDINATE:
        raise DefinitionInvalid("workflow definition layout coordinate is invalid")
    return 0.0 if coordinate == 0 else coordinate


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _layout_from_row(
    definition_id: str,
    definition_revision: int,
    row: sqlite3.Row,
    *,
    valid_nodes_by_scope: Mapping[str, Collection[str]],
    valid_edges_by_scope: Mapping[str, Collection[str]] | None = None,
    edge_display_endpoints_by_scope: _DisplayEndpointMap | None = None,
) -> DefinitionLayoutRevision:
    layout_revision = row["layout_revision"]
    created_at = row["created_at"]
    schema_version = row["schema_version"]
    payload_json = row["payload_json"]
    if (
        type(layout_revision) is not int
        or layout_revision < 1
        or not isinstance(created_at, str)
        or type(schema_version) is not int
        or schema_version not in {1, 2}
        or not isinstance(payload_json, str)
    ):
        raise DefinitionRepositoryUnavailable("workflow definition layout row is invalid")
    try:
        value = json.loads(payload_json, parse_constant=_reject_json_constant)
        layout = _canonicalize_layout(
            value,
            valid_nodes_by_scope,
            valid_edges_by_scope,
            edge_display_endpoints_by_scope,
        )
        if layout.get("schema_version") != schema_version:
            raise DefinitionInvalid("workflow definition layout schema is invalid")
    except DefinitionInvalid:
        raise DefinitionRepositoryUnavailable("workflow definition layout row is invalid") from None
    except Exception:
        raise DefinitionRepositoryUnavailable("workflow definition layout row is invalid") from None
    if _canonical_json(layout) != payload_json:
        raise DefinitionRepositoryUnavailable("workflow definition layout row is invalid")
    return DefinitionLayoutRevision(
        definition_id,
        definition_revision,
        layout_revision,
        created_at,
        schema_version,
        layout,
    )


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON number")
