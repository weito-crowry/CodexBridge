"""Private compare-and-set writer for verified terminal request projections."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from .strict_requests import (
    _BUSY_TIMEOUT_MS,
    _CONFLICT,
    _INVALID_REQUEST,
    _REQUEST_ID,
    _RUN_ID,
    _UNAVAILABLE,
    _WORKFLOW_STATES,
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestError,
    StrictWorkflowRequestReservation,
    _check_schema,
    _check_v0_database,
    _is_canonical_uuid,
    _is_sha256,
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
        if expected_user_version == 0:
            if expected_binding is not None:
                raise StrictWorkflowRequestConflict(_CONFLICT)
            _check_v0_database(connection)
        else:
            _check_schema(
                connection,
                version=expected_user_version,
                include_bindings=True,
                binding_schema_version=expected_user_version,
            )
        current = _verified_request_row(
            connection,
            client_request_id=client_request_id,
            workflow_id=workflow_id,
            run_id=run_id,
            request_digest=request_digest,
            created_at=created_at,
            expected_user_version=expected_user_version,
            expected_binding=expected_binding,
        )

        if current["state"] == terminal_state:
            connection.execute("COMMIT")
            return False
        if current["state"] != observed_state or current["updated_at"] != observed_updated_at:
            raise StrictWorkflowRequestConflict(_CONFLICT)

        updated_at = _next_updated_at(observed_updated_at)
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


def _transition_state_cas(
    database: Path,
    *,
    client_request_id: str,
    workflow_id: str,
    run_id: str,
    request_digest: str,
    created_at: str,
    observed_state: str,
    observed_updated_at: str,
    target_state: str,
    expected_user_version: int,
    expected_binding: StrictWorkflowRequestReservation | None,
    allow_terminal_reactivation: bool,
    refresh_generation: bool,
) -> bool:
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_existing_write(database)
        connection.execute("BEGIN IMMEDIATE")
        version_row = connection.execute("PRAGMA user_version").fetchone()
        if version_row is None or version_row[0] != expected_user_version:
            raise StrictWorkflowRequestError(_UNAVAILABLE)
        if expected_user_version == 0:
            if expected_binding is not None:
                raise StrictWorkflowRequestConflict(_CONFLICT)
            _check_v0_database(connection)
        else:
            _check_schema(
                connection,
                version=expected_user_version,
                include_bindings=True,
                binding_schema_version=expected_user_version,
            )

        current = _verified_request_row(
            connection,
            client_request_id=client_request_id,
            workflow_id=workflow_id,
            run_id=run_id,
            request_digest=request_digest,
            created_at=created_at,
            expected_user_version=expected_user_version,
            expected_binding=expected_binding,
        )
        if current["state"] != observed_state or current["updated_at"] != observed_updated_at:
            raise StrictWorkflowRequestConflict(_CONFLICT)
        current_is_terminal = current["state"] in {"succeeded", "failed", "failed_to_start"}
        if current_is_terminal and (not allow_terminal_reactivation or target_state != "starting"):
            if current["state"] == target_state and not refresh_generation:
                connection.execute("COMMIT")
                return False
            raise StrictWorkflowRequestConflict(_CONFLICT)
        if allow_terminal_reactivation and target_state != "starting":
            raise StrictWorkflowRequestConflict(_CONFLICT)
        if current["state"] == target_state and not refresh_generation:
            connection.execute("COMMIT")
            return False

        updated_at = _next_updated_at(observed_updated_at)
        cursor = connection.execute(
            "UPDATE workflow_requests SET state = ?, updated_at = ? "
            "WHERE client_request_id = ? AND workflow_id = ? AND run_id = ? "
            "AND request_digest = ? AND created_at = ? AND state = ? AND updated_at = ?",
            (
                target_state,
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


def transition_request_state_cas(
    state_root: Path,
    *,
    client_request_id: str,
    workflow_id: str,
    run_id: str,
    request_digest: str,
    created_at: str,
    observed_state: str,
    observed_updated_at: str,
    target_state: str,
    expected_user_version: int,
    expected_binding: StrictWorkflowRequestReservation | None,
    allow_terminal_reactivation: bool = False,
    refresh_generation: bool = False,
) -> bool:
    """CAS a lifecycle transition against a freshly read request row."""
    if (
        not isinstance(client_request_id, str)
        or _REQUEST_ID.fullmatch(client_request_id) is None
        or not _is_canonical_uuid(workflow_id)
        or not isinstance(run_id, str)
        or _RUN_ID.fullmatch(run_id) is None
        or not _is_sha256(request_digest)
        or not isinstance(created_at, str)
        or not isinstance(observed_updated_at, str)
        or observed_state not in _WORKFLOW_STATES
        or target_state not in _WORKFLOW_STATES - {"unknown"}
        or type(expected_user_version) is not int
        or expected_user_version not in {0, 1, 2}
        or type(allow_terminal_reactivation) is not bool
        or type(refresh_generation) is not bool
        or (allow_terminal_reactivation and target_state != "starting")
        or (
            expected_binding is not None
            and not isinstance(expected_binding, StrictWorkflowRequestReservation)
        )
        or (expected_user_version == 0 and expected_binding is not None)
    ):
        raise StrictWorkflowRequestError(_INVALID_REQUEST)
    if expected_binding is not None and any(
        actual != expected
        for actual, expected in (
            (expected_binding.client_request_id, client_request_id),
            (expected_binding.workflow_id, workflow_id),
            (expected_binding.run_id, run_id),
            (expected_binding.request_digest, request_digest),
            (expected_binding.created_at, created_at),
            (expected_binding.state, observed_state),
        )
    ):
        raise StrictWorkflowRequestConflict(_CONFLICT)

    from .strict_requests import StrictWorkflowRequestStore

    database = StrictWorkflowRequestStore(state_root)._database_path(required=True)
    return _transition_state_cas(
        database,
        client_request_id=client_request_id,
        workflow_id=workflow_id,
        run_id=run_id,
        request_digest=request_digest,
        created_at=created_at,
        observed_state=observed_state,
        observed_updated_at=observed_updated_at,
        target_state=target_state,
        expected_user_version=expected_user_version,
        expected_binding=expected_binding,
        allow_terminal_reactivation=allow_terminal_reactivation,
        refresh_generation=refresh_generation,
    )


def _verified_request_row(
    connection: sqlite3.Connection,
    *,
    client_request_id: str,
    workflow_id: str,
    run_id: str,
    request_digest: str,
    created_at: str,
    expected_user_version: int,
    expected_binding: StrictWorkflowRequestReservation | None,
) -> sqlite3.Row:
    current = cast(
        sqlite3.Row | None,
        connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at FROM workflow_requests WHERE client_request_id = ?",
            (client_request_id,),
        ).fetchone(),
    )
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
    if expected_user_version == 0:
        return current

    graph_select = ", graph_sha256" if expected_user_version == 2 else ""
    binding = cast(
        sqlite3.Row | None,
        connection.execute(
            "SELECT run_id, workflow_id, definition_id, definition_revision, "
            "run_format_version, contract_version, contract_sha256, binding_digest, "
            "normalized_input_sha256, request_digest, created_at"
            f"{graph_select} FROM workflow_request_contract_bindings WHERE run_id = ?",
            (run_id,),
        ).fetchone(),
    )
    if expected_binding is None:
        if binding is not None:
            raise StrictWorkflowRequestConflict(_CONFLICT)
        return current

    source = cast(
        sqlite3.Row | None,
        connection.execute(
            "SELECT definition_id, revision, source_sha256 "
            "FROM workflow_request_sources WHERE run_id = ?",
            (run_id,),
        ).fetchone(),
    )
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
        or (expected_user_version == 2 and binding["graph_sha256"] != expected_binding.graph_sha256)
    ):
        raise StrictWorkflowRequestConflict(_CONFLICT)
    return current


def _next_updated_at(observed_updated_at: str) -> str:
    now = datetime.now(UTC)
    try:
        observed = datetime.fromisoformat(observed_updated_at).astimezone(UTC)
    except (ValueError, OverflowError):
        raise StrictWorkflowRequestError(_UNAVAILABLE) from None
    if now <= observed:
        now = observed + timedelta(microseconds=1)
    return now.isoformat()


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
