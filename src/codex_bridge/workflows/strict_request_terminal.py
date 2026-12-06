"""Private compare-and-set writer for verified terminal request projections."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from .strict_requests import (
    _BUSY_TIMEOUT_MS,
    _CONFLICT,
    _UNAVAILABLE,
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestError,
    StrictWorkflowRequestReservation,
    _check_schema,
    _rollback,
)


def _promote_terminal_state_cas(
    database: Path,
    *,
    client_request_id: str,
    workflow_id: str,
    run_id: str,
    request_digest: str,
    created_at: str,
    observed_state: str,
    observed_updated_at: str,
    terminal_state: str,
    expected_user_version: int,
    expected_binding: StrictWorkflowRequestReservation | None,
) -> bool:
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_existing_write(database)
        connection.execute("BEGIN IMMEDIATE")
        version_row = connection.execute("PRAGMA user_version").fetchone()
        if version_row is None or version_row[0] != expected_user_version:
            raise StrictWorkflowRequestError(_UNAVAILABLE)
        _check_schema(
            connection,
            version=expected_user_version,
            include_bindings=True,
            binding_schema_version=expected_user_version,
        )

        current = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests "
            "WHERE client_request_id = ?",
            (client_request_id,),
        ).fetchone()
        if current is None or any(
            current[name] != expected
            for name, expected in (
                ("client_request_id", client_request_id),
                ("workflow_id", workflow_id),
                ("run_id", run_id),
                ("request_digest", request_digest),
                ("created_at", created_at),
            )
        ):
            raise StrictWorkflowRequestConflict(_CONFLICT)

        graph_select = ", graph_sha256" if expected_user_version == 2 else ""
        binding = connection.execute(
            "SELECT run_id, workflow_id, definition_id, definition_revision, "
            "run_format_version, contract_version, contract_sha256, binding_digest, "
            "normalized_input_sha256, request_digest, created_at"
            f"{graph_select} FROM workflow_request_contract_bindings WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if expected_binding is None:
            if binding is not None:
                raise StrictWorkflowRequestConflict(_CONFLICT)
        else:
            source = connection.execute(
                "SELECT definition_id, revision, source_sha256 "
                "FROM workflow_request_sources WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            expected_values = (
                ("run_id", expected_binding.run_id),
                ("workflow_id", expected_binding.workflow_id),
                ("definition_id", expected_binding.definition_id),
                ("definition_revision", expected_binding.definition_revision),
                ("run_format_version", expected_binding.run_format_version),
                ("contract_version", expected_binding.contract_version),
                ("contract_sha256", expected_binding.contract_sha256),
                ("binding_digest", expected_binding.binding_digest),
                ("normalized_input_sha256", expected_binding.normalized_input_sha256),
                ("request_digest", expected_binding.request_digest),
                ("created_at", expected_binding.created_at),
            )
            if (
                binding is None
                or source is None
                or any(binding[name] != value for name, value in expected_values)
                or source["definition_id"] != expected_binding.definition_id
                or source["revision"] != expected_binding.definition_revision
                or source["source_sha256"] != expected_binding.source_sha256
                or (
                    expected_user_version == 2
                    and binding["graph_sha256"] != expected_binding.graph_sha256
                )
            ):
                raise StrictWorkflowRequestConflict(_CONFLICT)

        if current["state"] == terminal_state:
            connection.execute("COMMIT")
            return False
        if current["state"] != observed_state or current["updated_at"] != observed_updated_at:
            raise StrictWorkflowRequestConflict(_CONFLICT)

        updated_at = datetime.now(UTC).isoformat()
        cursor = connection.execute(
            "UPDATE workflow_requests SET state = ?, updated_at = ? "
            "WHERE client_request_id = ? AND workflow_id = ? AND run_id = ? "
            "AND request_digest = ? AND created_at = ? AND state = ? AND updated_at = ?",
            (
                terminal_state,
                updated_at,
                client_request_id,
                workflow_id,
                run_id,
                request_digest,
                created_at,
                observed_state,
                observed_updated_at,
            ),
        )
        if cursor.rowcount != 1:
            raise StrictWorkflowRequestConflict(_CONFLICT)
        connection.execute("COMMIT")
        return True
    except StrictWorkflowRequestError:
        if connection is not None and connection.in_transaction:
            _rollback(connection)
        raise
    except Exception:
        if connection is not None and connection.in_transaction:
            _rollback(connection)
        raise StrictWorkflowRequestError(_UNAVAILABLE) from None
    finally:
        if connection is not None:
            connection.close()


def _connect_existing_write(database: Path) -> sqlite3.Connection:
    """Open the existing WAL database without changing its persistent mode."""
    if database.is_symlink() or not database.is_file():
        raise StrictWorkflowRequestError(_UNAVAILABLE)
    connection: sqlite3.Connection | None = None
    try:
        uri = database.resolve(strict=True).as_uri() + "?mode=rw"
        connection = sqlite3.connect(
            uri,
            uri=True,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        mode = connection.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).casefold() != "wal":
            raise StrictWorkflowRequestError(_UNAVAILABLE)
        connection.execute("PRAGMA synchronous=FULL")
        return connection
    except StrictWorkflowRequestError:
        if connection is not None:
            connection.close()
        raise
    except Exception:
        if connection is not None:
            connection.close()
        raise StrictWorkflowRequestError(_UNAVAILABLE) from None
