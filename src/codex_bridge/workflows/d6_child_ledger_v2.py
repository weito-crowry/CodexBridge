"""I4 isolated prepared-input ledger extension for private D6 native execution."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    MAX_INPUT_BYTES,
    MAX_VALUE_DEPTH,
    _check_json_tree,
    canonical_json,
    parse_strict_json,
    sha256_json,
)
from .d6_child_bindings import ChildInvocationBindingV1, verify_child_invocation_binding_v1
from .d6_child_ledger import (
    _CREATE_STATEMENTS,
    _EXPECTED_SCHEMA,
    _TABLE_COLUMNS,
    ChildInvocationLedgerV1,
    D6ChildLedgerConflict,
    D6ChildLedgerError,
    D6ChildLedgerUnavailable,
    _binding_json,
    _normalize_sql,
    _rollback,
    _utc_timestamp,
    _validate_binding_size,
)
from .strict_manifest import _parse_manifest_timestamp, _validate_sha256
from .strict_variables import (
    _check_integrity,
    _configure_write_connection,
    _database_related_paths,
    _is_symlink_or_junction,
    _read_connection,
)

_SCHEMA_VERSION_V2 = 2
_child_invocations_v2 = _CREATE_STATEMENTS[1].replace(
    "binding_sha256 TEXT NOT NULL UNIQUE,\n        created_at TEXT NOT NULL",
    "binding_sha256 TEXT NOT NULL UNIQUE,\n"
    "        normalized_input_json TEXT NOT NULL,\n"
    "        parent_eval_sha256 TEXT NOT NULL,\n"
    "        jq_variables_sha256 TEXT NOT NULL,\n"
    "        created_at TEXT NOT NULL",
)
if _child_invocations_v2 == _CREATE_STATEMENTS[1]:
    raise RuntimeError("I4 child-ledger schema extension did not apply")
_CREATE_STATEMENTS_V2 = (
    _CREATE_STATEMENTS[0],
    _child_invocations_v2,
    *_CREATE_STATEMENTS[2:],
)
_EXPECTED_SCHEMA_V2 = dict(_EXPECTED_SCHEMA)
_EXPECTED_SCHEMA_V2["child_invocations"] = _child_invocations_v2
_TABLE_COLUMNS_V2 = dict(_TABLE_COLUMNS)
_TABLE_COLUMNS_V2["child_invocations"] = (
    *_TABLE_COLUMNS["child_invocations"][:9],
    (9, "normalized_input_json", "TEXT", 1, None, 0),
    (10, "parent_eval_sha256", "TEXT", 1, None, 0),
    (11, "jq_variables_sha256", "TEXT", 1, None, 0),
    (12, "created_at", "TEXT", 1, None, 0),
)


@dataclass(frozen=True, slots=True, repr=False)
class PreparedChildInputRecordV2:
    binding: ChildInvocationBindingV1 = field(repr=False)
    created_at: str = field(repr=False)
    normalized_input_json: str = field(repr=False)
    parent_eval_sha256: str = field(repr=False)
    jq_variables_sha256: str = field(repr=False)

    @property
    def normalized_input(self) -> dict[str, Any]:
        value = parse_strict_json(self.normalized_input_json)
        if type(value) is not dict:
            raise D6ChildLedgerUnavailable()
        return value

    def __repr__(self) -> str:
        return "PreparedChildInputRecordV2(<verified>)"


class ChildInvocationLedgerV2(ChildInvocationLedgerV1):
    """New-only v2 ledger that commits normalized input with its binding."""

    _schema_version = _SCHEMA_VERSION_V2
    _create_statements = _CREATE_STATEMENTS_V2
    _expected_schema = _EXPECTED_SCHEMA_V2
    _table_columns = _TABLE_COLUMNS_V2

    def prepare_child(self, *args: Any, **kwargs: Any) -> ChildInvocationBindingV1:
        """Reject the I1-B digest-only seam for native v2 ledgers."""
        del args, kwargs
        raise D6ChildLedgerConflict()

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
                timeout=10.0,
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
                for path in related:
                    try:
                        if (
                            not _is_symlink_or_junction(path)
                            and path.parent.resolve(strict=True) == root
                        ):
                            path.unlink(missing_ok=True)
                    except OSError:
                        pass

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

    def find_child_by_execution_id(self, execution_id: str) -> ChildInvocationBindingV1 | None:
        """Read one verified child binding without materializing sibling inputs or receipts."""
        try:
            _root, database = self._database_path(required=True)
            connection = _read_connection(database)
            try:
                connection.execute("BEGIN")
                self._verify_database(connection)
                self._verify_root_binding(connection)
                row = connection.execute(
                    "SELECT * FROM child_invocations WHERE child_execution_id = ?",
                    (execution_id,),
                ).fetchone()
                binding = None if row is None else self._decode_invocation_row(connection, row)
                connection.execute("COMMIT")
                return binding
            finally:
                connection.close()
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    def find_prepared_child(
        self,
        *,
        parent_execution_id: str,
        parent_workflow_id: str,
        parent: ChildInvocationBindingV1 | None,
        node_pointer: str,
        iteration_vector: tuple[int, ...] | list[int],
    ) -> PreparedChildInputRecordV2 | None:
        try:
            vector_json = _vector_json(iteration_vector)
            _root, database = self._database_path(required=True)
            connection = _read_connection(database)
            try:
                connection.execute("BEGIN")
                self._verify_database(connection)
                self._verify_root_binding(connection)
                row = connection.execute(
                    """SELECT * FROM child_invocations
                       WHERE parent_execution_id = ? AND node_pointer = ?
                         AND iteration_vector_json = ?""",
                    (parent_execution_id, node_pointer, vector_json),
                ).fetchone()
                if row is None:
                    connection.execute("COMMIT")
                    return None
                binding = self._decode_invocation_row(connection, row)
                self._verify_parent_row(connection, binding, parent)
                if (
                    binding.parent_execution_id != parent_execution_id
                    or binding.parent_workflow_id != parent_workflow_id
                    or binding.node_pointer != node_pointer
                    or binding.iteration_vector != tuple(iteration_vector)
                ):
                    raise D6ChildLedgerConflict()
                record = _decode_prepared_input_row(row, binding)
                connection.execute("COMMIT")
                return record
            finally:
                connection.close()
        except D6ChildLedgerError:
            raise
        except Exception:
            raise D6ChildLedgerUnavailable() from None

    def prepare_child_input(
        self,
        binding: ChildInvocationBindingV1,
        *,
        parent: ChildInvocationBindingV1 | None,
        normalized_input_json: str,
        parent_eval_sha256: str,
        jq_variables_sha256: str,
    ) -> PreparedChildInputRecordV2:
        try:
            _validate_sha256(parent_eval_sha256)
            _validate_sha256(jq_variables_sha256)
            value = parse_strict_json(normalized_input_json)
            _check_json_tree(value, max_depth=MAX_VALUE_DEPTH)
            if (
                type(value) is not dict
                or canonical_json(value) != normalized_input_json
                or len(normalized_input_json.encode("utf-8", errors="strict")) > MAX_INPUT_BYTES
                or sha256_json(value) != binding.normalized_input_sha256
            ):
                raise D6ChildLedgerConflict()
            _validate_binding_size(binding)
            verify_child_invocation_binding_v1(binding, self._context, parent)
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
            self._verify_parent_row(connection, binding, parent)
            row = connection.execute(
                """SELECT * FROM child_invocations
                   WHERE parent_execution_id = ? AND node_pointer = ?
                     AND iteration_vector_json = ?""",
                (
                    binding.parent_execution_id,
                    binding.node_pointer,
                    _vector_json(binding.iteration_vector),
                ),
            ).fetchone()
            if row is not None:
                stored_binding = self._decode_invocation_row(connection, row)
                stored = _decode_prepared_input_row(row, stored_binding)
                if (
                    stored_binding != binding
                    or stored.normalized_input_json != normalized_input_json
                    or stored.parent_eval_sha256 != parent_eval_sha256
                    or stored.jq_variables_sha256 != jq_variables_sha256
                ):
                    raise D6ChildLedgerConflict()
                connection.execute("COMMIT")
                return stored
            timestamp = _utc_timestamp()
            connection.execute(
                """INSERT INTO child_invocations (
                    invocation_sha256, child_execution_id, child_workflow_id,
                    parent_execution_id, parent_workflow_id, node_pointer,
                    iteration_vector_json, binding_json, binding_sha256,
                    normalized_input_json, parent_eval_sha256,
                    jq_variables_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                    normalized_input_json,
                    parent_eval_sha256,
                    jq_variables_sha256,
                    timestamp,
                ),
            )
            connection.execute("COMMIT")
            return PreparedChildInputRecordV2(
                binding, timestamp, normalized_input_json, parent_eval_sha256, jq_variables_sha256
            )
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

    def _decode_invocation_row(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> ChildInvocationBindingV1:
        binding = super()._decode_invocation_row(connection, row)
        _decode_prepared_input_row(row, binding)
        return binding


def _decode_prepared_input_row(
    row: sqlite3.Row,
    binding: ChildInvocationBindingV1,
) -> PreparedChildInputRecordV2:
    try:
        input_json = row["normalized_input_json"]
        parent_eval_digest = row["parent_eval_sha256"]
        variables_digest = row["jq_variables_sha256"]
        created_at = row["created_at"]
        _validate_sha256(parent_eval_digest)
        _validate_sha256(variables_digest)
        value = parse_strict_json(input_json)
        _check_json_tree(value, max_depth=MAX_VALUE_DEPTH)
        if (
            type(input_json) is not str
            or type(value) is not dict
            or canonical_json(value) != input_json
            or len(input_json.encode("utf-8", errors="strict")) > MAX_INPUT_BYTES
            or sha256_json(value) != binding.normalized_input_sha256
        ):
            raise ValueError
        _parse_manifest_timestamp(created_at)
        return PreparedChildInputRecordV2(
            binding,
            created_at,
            input_json,
            parent_eval_digest,
            variables_digest,
        )
    except Exception:
        raise D6ChildLedgerUnavailable() from None


def _vector_json(vector: tuple[int, ...] | list[int]) -> str:
    if type(vector) not in {tuple, list} or any(
        type(value) is not int or value < 0 for value in vector
    ):
        raise D6ChildLedgerConflict()
    return canonical_json(list(vector))


__all__ = ["ChildInvocationLedgerV2", "PreparedChildInputRecordV2"]
