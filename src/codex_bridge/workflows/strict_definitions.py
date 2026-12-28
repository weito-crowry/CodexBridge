"""Opt-in definitions.sqlite v2 storage for isolated strict-contract work.

Nothing in the legacy application constructs this store. Callers must explicitly
initialize a new v2 database or migrate an isolated v1 database before using CRUD.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from .contracts import (
    CompiledContract,
    ContractError,
    canonical_json,
    compile_contract,
    parse_strict_json,
)
from .definition_contract import compile_definition_contract
from .definitions import (
    _DATABASE_NAME,
    _MUTATION_REQUEST_ID,
    _SHA256,
    DefinitionError,
    DefinitionInvalid,
    DefinitionMutationConflict,
    DefinitionNotFound,
    DefinitionPage,
    DefinitionPreconditionFailed,
    DefinitionRepositoryUnavailable,
    DefinitionRevision,
    DefinitionSummary,
    DefinitionValidation,
    WorkflowContractRequired,
    WorkflowDefinitionRepository,
    _canonical_json,
    _decode_cursor,
    _encode_cursor,
    _is_canonical_utc_timestamp,
    _is_canonical_uuid,
    _is_symlink_or_junction,
    _mutation_digest,
    _strong_etag,
    _utc_now,
    _validate_definition_id,
    _validate_mutation_request_id,
    _validate_revision,
    _validate_source_fields,
)
from .interpreter import parse_workflow_text

_STRICT_DATABASE_SCHEMA_VERSION = 3
_BUSY_TIMEOUT_MS = 10_000
_STRICT_ETAG_DOMAIN = "codexbridge-workflow-definition-etag-v2"
_STRICT_MUTATION_DOMAIN = "codexbridge-workflow-definition-mutation-v2"
_STRICT_ETAG = re.compile(r'"workflow-definition-v2-[0-9a-f]{64}"\Z', re.ASCII)
_LEGACY_ETAG = re.compile(r'"workflow-definition-v1-[0-9a-f]{64}"\Z', re.ASCII)
_MISSING = object()
_UNAVAILABLE = "workflow definition storage is unavailable"

_CREATE_DEFINITIONS = """
CREATE TABLE workflow_definitions (
    definition_id TEXT PRIMARY KEY,
    latest_revision INTEGER NOT NULL CHECK (latest_revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""
_CREATE_REVISIONS_V2 = """
CREATE TABLE workflow_definition_revisions (
    definition_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    source_yaml TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    canonical_sha256 TEXT NOT NULL,
    max_live_codex_jobs INTEGER NOT NULL
        CHECK (max_live_codex_jobs IN (1, 2, 3)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (definition_id, revision),
    FOREIGN KEY (definition_id)
        REFERENCES workflow_definitions (definition_id)
)
"""
_CREATE_REVISIONS = """
CREATE TABLE workflow_definition_revisions (
    definition_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    source_yaml TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    canonical_sha256 TEXT NOT NULL,
    max_live_codex_jobs INTEGER NOT NULL
        CHECK (max_live_codex_jobs BETWEEN 1 AND 10),
    created_at TEXT NOT NULL,
    PRIMARY KEY (definition_id, revision),
    FOREIGN KEY (definition_id)
        REFERENCES workflow_definitions (definition_id)
)
"""
_CREATE_MUTATIONS = """
CREATE TABLE workflow_definition_mutations (
    mutation_request_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL CHECK (operation IN ('create', 'update')),
    request_digest TEXT NOT NULL,
    definition_id TEXT NOT NULL,
    result_revision INTEGER NOT NULL CHECK (result_revision >= 1),
    result_etag TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""
_CREATE_CONTRACTS = """
CREATE TABLE workflow_definition_contracts (
    definition_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    contract_json_canonical TEXT NOT NULL,
    contract_sha256 TEXT NOT NULL CHECK (length(contract_sha256) = 64),
    binding_digest TEXT NOT NULL CHECK (length(binding_digest) = 64),
    created_at TEXT NOT NULL,
    PRIMARY KEY (definition_id, revision),
    FOREIGN KEY (definition_id, revision)
        REFERENCES workflow_definition_revisions (definition_id, revision)
        ON DELETE RESTRICT
)
"""


def _normalize_sql(sql: object) -> str | None:
    if not isinstance(sql, str):
        return None
    return re.sub(r"\s+", "", sql).casefold()


def _expected_objects(
    *, include_contracts: bool, revisions_sql: str = _CREATE_REVISIONS
) -> set[tuple[str, str, str, str]]:
    statements = [
        ("table", "workflow_definitions", "workflow_definitions", _CREATE_DEFINITIONS),
        (
            "table",
            "workflow_definition_revisions",
            "workflow_definition_revisions",
            revisions_sql,
        ),
        (
            "table",
            "workflow_definition_mutations",
            "workflow_definition_mutations",
            _CREATE_MUTATIONS,
        ),
    ]
    if include_contracts:
        statements.append(
            (
                "table",
                "workflow_definition_contracts",
                "workflow_definition_contracts",
                _CREATE_CONTRACTS,
            )
        )
    return {
        (kind, name, table_name, normalized)
        for kind, name, table_name, sql in statements
        if (normalized := _normalize_sql(sql)) is not None
    }


_EXPECTED_TABLE_INFO: dict[str, tuple[tuple[int, str, str, int, None, int], ...]] = {
    "workflow_definitions": (
        (0, "definition_id", "TEXT", 0, None, 1),
        (1, "latest_revision", "INTEGER", 1, None, 0),
        (2, "created_at", "TEXT", 1, None, 0),
        (3, "updated_at", "TEXT", 1, None, 0),
    ),
    "workflow_definition_revisions": (
        (0, "definition_id", "TEXT", 1, None, 1),
        (1, "revision", "INTEGER", 1, None, 2),
        (2, "source_yaml", "TEXT", 1, None, 0),
        (3, "source_sha256", "TEXT", 1, None, 0),
        (4, "canonical_sha256", "TEXT", 1, None, 0),
        (5, "max_live_codex_jobs", "INTEGER", 1, None, 0),
        (6, "created_at", "TEXT", 1, None, 0),
    ),
    "workflow_definition_mutations": (
        (0, "mutation_request_id", "TEXT", 0, None, 1),
        (1, "operation", "TEXT", 1, None, 0),
        (2, "request_digest", "TEXT", 1, None, 0),
        (3, "definition_id", "TEXT", 1, None, 0),
        (4, "result_revision", "INTEGER", 1, None, 0),
        (5, "result_etag", "TEXT", 1, None, 0),
        (6, "created_at", "TEXT", 1, None, 0),
    ),
    "workflow_definition_contracts": (
        (0, "definition_id", "TEXT", 1, None, 1),
        (1, "revision", "INTEGER", 1, None, 2),
        (2, "contract_json_canonical", "TEXT", 1, None, 0),
        (3, "contract_sha256", "TEXT", 1, None, 0),
        (4, "binding_digest", "TEXT", 1, None, 0),
        (5, "created_at", "TEXT", 1, None, 0),
    ),
}


@dataclass(frozen=True, slots=True)
class StrictDefinitionRevision:
    """A validated definition revision and its optional strict contract."""

    definition_id: str
    revision: int
    source_yaml: str = field(repr=False)
    source_sha256: str
    canonical_sha256: str
    max_live_codex_jobs: int
    created_at: str
    etag: str
    definition: dict[str, Any] = field(repr=False)
    contract: CompiledContract | None = field(repr=False)
    contract_json_canonical: str | None = field(repr=False)
    contract_sha256: str | None
    binding_digest: str | None

    @property
    def is_strict(self) -> bool:
        return self.contract_json_canonical is not None


@dataclass(frozen=True, slots=True, repr=False)
class _StrictDefinitionRawIdentity:
    """Typed raw revision and contract values from one read-only lookup."""

    revision_values: tuple[tuple[type[Any], Any], ...] = field(repr=False)
    contract_values: tuple[tuple[type[Any], Any], ...] = field(repr=False)

    def __repr__(self) -> str:
        return "_StrictDefinitionRawIdentity(<verified>)"


@dataclass(frozen=True, slots=True, repr=False)
class _CheckedStrictDefinitionRevision:
    """A fully validated strict revision and its same-read raw identity."""

    definition: StrictDefinitionRevision = field(repr=False)
    raw_identity: _StrictDefinitionRawIdentity = field(repr=False)

    def __repr__(self) -> str:
        return "_CheckedStrictDefinitionRevision(<verified>)"


@dataclass(frozen=True, slots=True)
class _LegacyIdentity:
    digest: str
    definition_count: int
    revision_count: int
    mutation_count: int


class StrictWorkflowDefinitionStore:
    """Internal CRUD store for an explicitly prepared definitions database."""

    def __init__(self, state_root: Path, *, schema_version: int = 3) -> None:
        if schema_version not in {2, 3}:
            raise ValueError("unsupported workflow definition schema version")
        self._state_root = Path(state_root)
        self._schema_version = schema_version
        # Reuse the existing root and source validation boundary. No legacy
        # repository method is called for database initialization or migration.
        self._validator = WorkflowDefinitionRepository(self._state_root)

    def initialize_new_database(self) -> None:
        """Explicitly create a new, empty definitions.sqlite schema."""
        root = self._validator._resolve_state_root(create=True)
        if root is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        database = root / _DATABASE_NAME
        if _is_symlink_or_junction(database) or database.exists():
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

        connection: sqlite3.Connection | None = None
        created_by_call = False
        initialized = False
        try:
            with database.open("xb"):
                pass
            created_by_call = True
            connection = sqlite3.connect(
                database,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            self._configure_writable_connection(connection)
            connection.execute("BEGIN IMMEDIATE")
            _expect_empty_database(connection)
            if self._schema_version == 2:
                _create_v2_schema(connection)
                connection.execute("PRAGMA user_version=2")
                _check_v2_schema(connection)
            else:
                _create_v3_schema(connection)
                connection.execute("PRAGMA user_version=3")
                _check_v3_schema(connection)
            _check_integrity(connection)
            connection.execute("COMMIT")
            initialized = True
        except DefinitionError:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise
        except Exception:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        finally:
            if connection is not None:
                connection.close()
            if created_by_call and not initialized:
                # An empty/rolled-back database created here can be retried.
                for suffix in ("", "-wal", "-shm"):
                    candidate = Path(f"{database}{suffix}")
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError:
                        pass

    def migrate_v1_to_v2(self, *, backup_path: Path) -> None:
        """Verify, online-backup, and explicitly migrate a v1 database to v2."""
        database = self._database_path(create=False, required=True)
        if database is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        backup_identity = self.create_verified_backup(backup_path)

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                database,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            self._configure_writable_connection(connection)
            connection.execute("BEGIN IMMEDIATE")
            _check_v1_schema(connection)
            before = _legacy_identity(connection, self._validator)
            if before != backup_identity:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

            connection.execute(_CREATE_CONTRACTS)
            _migration_checkpoint("after_create")
            connection.execute("PRAGMA user_version=2")
            _migration_checkpoint("after_user_version")
            _check_v2_schema(connection)
            _check_integrity(connection)
            after = _legacy_identity(connection, self._validator)
            if after != before:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            if (
                connection.execute("SELECT COUNT(*) FROM workflow_definition_contracts").fetchone()[
                    0
                ]
                != 0
            ):
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            _migration_checkpoint("before_commit")
            connection.execute("COMMIT")
        except DefinitionError:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise
        except Exception:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        finally:
            if connection is not None:
                connection.close()

        # Read back after commit to verify the durable state, including the
        # legacy identity that must remain byte-for-byte stable.
        with self._read_connection(required=True, version=2) as read_connection:
            if read_connection is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            _check_v2_schema(read_connection)
            _check_integrity(read_connection)
            if _legacy_identity(read_connection, self._validator) != backup_identity:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            if (
                read_connection.execute(
                    "SELECT COUNT(*) FROM workflow_definition_contracts"
                ).fetchone()[0]
                != 0
            ):
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        self._schema_version = 2

    def migrate_v1_to_v3(self, *, backup_path: Path) -> None:
        """Back up and widen an isolated legacy definitions v1 database to v3."""
        self._migrate_to_v3(source_version=1, backup_path=backup_path)

    def migrate_v2_to_v3(self, *, backup_path: Path) -> None:
        """Back up and widen an isolated strict definitions v2 database to v3."""
        self._migrate_to_v3(source_version=2, backup_path=backup_path)

    def _migrate_to_v3(self, *, source_version: int, backup_path: Path) -> None:
        database = self._database_path(create=False, required=True)
        if database is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        backup_identity = self.create_verified_backup(backup_path, version=source_version)

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                database,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            self._configure_writable_connection(connection)
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            _check_schema(connection, version=source_version)
            before = _legacy_identity(connection, self._validator)
            if before != backup_identity:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

            if source_version == 1:
                connection.execute(_CREATE_CONTRACTS)
            _widen_revision_job_limit(connection)
            connection.execute("PRAGMA user_version=3")
            _check_v3_schema(connection)
            _check_integrity(connection)
            if _legacy_identity(connection, self._validator) != before:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            connection.execute("COMMIT")
        except DefinitionError:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise
        except Exception:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        finally:
            if connection is not None:
                try:
                    connection.execute("PRAGMA foreign_keys=ON")
                except sqlite3.Error:
                    pass
                connection.close()

        with _readonly_connection(database) as read_connection:
            _check_v3_schema(read_connection)
            _check_integrity(read_connection)
            if _legacy_identity(read_connection, self._validator) != backup_identity:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        self._schema_version = 3

    def create_verified_backup(self, destination: Path, *, version: int = 1) -> _LegacyIdentity:
        """Create and validate a consistent online backup of a definitions DB."""
        if version not in {1, 2, 3}:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        database = self._database_path(create=False, required=True)
        if database is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        root = database.parent
        backup = _contained_file_path(root, destination)
        if backup.exists():
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

        with self._read_connection(required=True, version=version) as source:
            if source is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            identity = _legacy_identity(source, self._validator)
            target: sqlite3.Connection | None = None
            try:
                with backup.open("xb"):
                    pass
                target = sqlite3.connect(
                    backup,
                    timeout=_BUSY_TIMEOUT_MS / 1000,
                    isolation_level=None,
                )
                target.row_factory = sqlite3.Row
                source.backup(target)
            except Exception:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
            finally:
                if target is not None:
                    target.close()

        try:
            with _readonly_connection(backup) as restored:
                _check_schema(restored, version=version)
                _check_integrity(restored)
                if _legacy_identity(restored, self._validator) != identity:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        except DefinitionError:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        return identity

    def restore_verified_backup(
        self,
        backup_path: Path,
        *,
        destination_state_root: Path,
    ) -> None:
        """Restore a verified v1 online backup into a new, empty isolated root."""
        source_database = self._database_path(create=False, required=True)
        if source_database is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        source = _contained_file_path(source_database.parent, backup_path)
        if not source.is_file():
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        destination_store = StrictWorkflowDefinitionStore(destination_state_root)
        destination_root = destination_store._validator._resolve_state_root(create=True)
        if destination_root is None or destination_root == source_database.parent:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        destination_database = destination_root / _DATABASE_NAME
        if _is_symlink_or_junction(destination_database) or destination_database.exists():
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

        with _readonly_connection(source) as backup:
            _check_v1_schema(backup)
            _check_integrity(backup)
            identity = _legacy_identity(backup, self._validator)
            target: sqlite3.Connection | None = None
            try:
                with destination_database.open("xb"):
                    pass
                target = sqlite3.connect(
                    destination_database,
                    timeout=_BUSY_TIMEOUT_MS / 1000,
                    isolation_level=None,
                )
                target.row_factory = sqlite3.Row
                backup.backup(target)
            except Exception:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
            finally:
                if target is not None:
                    target.close()

        try:
            with _readonly_connection(destination_database) as restored:
                _check_v1_schema(restored)
                _check_integrity(restored)
                if _legacy_identity(restored, destination_store._validator) != identity:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        except DefinitionError:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None

    def create(
        self,
        *,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object | None = None,
    ) -> StrictDefinitionRevision:
        return self._create_revision(
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            d6_resolver=None,
        )

    def create_d6(
        self,
        *,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object,
        resolver: Any,
    ) -> StrictDefinitionRevision:
        """Save a statically verified D6 caller through the private opt-in path."""
        if not callable(resolver):
            raise DefinitionInvalid("D6 revision resolver is invalid")
        return self._create_revision(
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            d6_resolver=resolver,
        )

    def _create_revision(
        self,
        *,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object | None = None,
        d6_resolver: Any | None,
    ) -> StrictDefinitionRevision:
        request_id = _validate_mutation_request_id(mutation_request_id)
        compiled = _compile_request_contract(contract) if contract is not None else None
        try:
            request_digest = (
                _strict_mutation_digest(
                    operation="create",
                    definition_id=None,
                    expected_revision=None,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                    contract=compiled,
                )
                if compiled is not None
                else _mutation_digest(
                    operation="create",
                    definition_id=None,
                    expected_revision=None,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                )
            )
        except (TypeError, ValueError):
            raise DefinitionInvalid("mutation request is invalid") from None

        if d6_resolver is not None:
            if compiled is None:
                raise DefinitionInvalid("D6 definitions require a strict contract")
            request_digest = _d6_mutation_digest(request_digest)

        replay = self._read_mutation_replay(
            request_id, "create", request_digest, allow_d6=d6_resolver is not None
        )
        if replay is not None:
            if d6_resolver is not None:
                self._validate_d6_graph(replay, d6_resolver)
            return replay
        _validate_source_fields(source_yaml, max_live_codex_jobs)
        definition_id = str(uuid.uuid4())
        created_at = _utc_now()
        validated = self._validate_source_for_save(
            source_yaml,
            max_live_codex_jobs,
            compiled,
            allow_d6=d6_resolver is not None,
        )
        contract_values = (
            _contract_binding(
                definition_id,
                1,
                validated.source_sha256,
                validated.canonical_sha256,
                validated.max_live_codex_jobs,
                compiled,
            )
            if compiled is not None
            else None
        )
        etag = (
            _strict_etag(
                definition_id,
                1,
                validated.source_sha256,
                validated.canonical_sha256,
                validated.max_live_codex_jobs,
                contract_values[0],
                contract_values[1],
            )
            if contract_values is not None
            else _strong_etag(
                definition_id,
                1,
                validated.source_sha256,
                validated.max_live_codex_jobs,
            )
        )
        if d6_resolver is not None:
            candidate = _strict_revision_from_validation(
                definition_id,
                1,
                created_at,
                validated,
                compiled,
                contract_values,
                etag,
            )
            self._validate_d6_graph(candidate, d6_resolver)

        with self._write_transaction() as connection:
            replay = self._mutation_replay(
                connection,
                request_id,
                "create",
                request_digest,
                allow_d6=d6_resolver is not None,
            )
            if replay is not None:
                if d6_resolver is not None:
                    self._validate_d6_graph(replay, d6_resolver)
                return replay
            connection.execute(
                """
                INSERT INTO workflow_definitions (
                    definition_id, latest_revision, created_at, updated_at
                ) VALUES (?, 1, ?, ?)
                """,
                (definition_id, created_at, created_at),
            )
            self._insert_revision(connection, definition_id, 1, validated, created_at)
            if compiled is not None and contract_values is not None:
                self._insert_contract(
                    connection,
                    definition_id,
                    1,
                    compiled,
                    contract_values[0],
                    contract_values[1],
                    created_at,
                )
            self._insert_mutation(
                connection,
                request_id,
                "create",
                request_digest,
                definition_id,
                1,
                etag,
                created_at,
            )
            return self._get_revision(
                connection, definition_id, 1, allow_d6_calls=d6_resolver is not None
            )

    def update(
        self,
        *,
        definition_id: str,
        expected_revision: int,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object = _MISSING,
    ) -> StrictDefinitionRevision:
        return self._update_revision(
            definition_id=definition_id,
            expected_revision=expected_revision,
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            d6_resolver=None,
        )

    def update_d6(
        self,
        *,
        definition_id: str,
        expected_revision: int,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object,
        resolver: Any,
    ) -> StrictDefinitionRevision:
        """Update a D6 caller through the private pinned-graph validation path."""
        if not callable(resolver):
            raise DefinitionInvalid("D6 revision resolver is invalid")
        return self._update_revision(
            definition_id=definition_id,
            expected_revision=expected_revision,
            mutation_request_id=mutation_request_id,
            source_yaml=source_yaml,
            max_live_codex_jobs=max_live_codex_jobs,
            contract=contract,
            d6_resolver=resolver,
        )

    def _update_revision(
        self,
        *,
        definition_id: str,
        expected_revision: int,
        mutation_request_id: str,
        source_yaml: str,
        max_live_codex_jobs: int,
        contract: object = _MISSING,
        d6_resolver: Any | None,
    ) -> StrictDefinitionRevision:
        request_id = _validate_mutation_request_id(mutation_request_id)
        has_contract = contract is not _MISSING and contract is not None
        compiled = _compile_request_contract(contract) if has_contract else None
        try:
            request_digest = (
                _strict_mutation_digest(
                    operation="update",
                    definition_id=definition_id,
                    expected_revision=expected_revision,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                    contract=compiled,
                )
                if compiled is not None
                else _mutation_digest(
                    operation="update",
                    definition_id=definition_id,
                    expected_revision=expected_revision,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                )
            )
        except (TypeError, ValueError):
            raise DefinitionInvalid("mutation request is invalid") from None

        if d6_resolver is not None:
            if compiled is None:
                raise DefinitionInvalid("D6 definitions require a strict contract")
            request_digest = _d6_mutation_digest(request_digest)

        replay = self._read_mutation_replay(
            request_id, "update", request_digest, allow_d6=d6_resolver is not None
        )
        if replay is not None:
            if replay.is_strict and compiled is None:
                raise DefinitionMutationConflict(
                    "mutation request ID was already used for a different request"
                )
            if d6_resolver is not None:
                self._validate_d6_graph(replay, d6_resolver)
            return replay

        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(expected_revision)
        _validate_source_fields(source_yaml, max_live_codex_jobs)
        try:
            validated = self._validate_source_for_save(
                source_yaml,
                max_live_codex_jobs,
                compiled,
                allow_d6=d6_resolver is not None,
            )
        except DefinitionInvalid as validation_error:
            if compiled is None:
                try:
                    current = self.get(canonical_id)
                except DefinitionNotFound:
                    raise validation_error from None
                if current.revision != expected_revision:
                    raise DefinitionPreconditionFailed(
                        "workflow definition revision precondition failed"
                    ) from None
                if current.is_strict:
                    raise WorkflowContractRequired("workflow contract is required") from None
            raise validation_error from None
        updated_at = _utc_now()

        with self._write_transaction() as connection:
            replay = self._mutation_replay(
                connection,
                request_id,
                "update",
                request_digest,
                allow_d6=d6_resolver is not None,
            )
            if replay is not None:
                if replay.is_strict and compiled is None:
                    raise DefinitionMutationConflict(
                        "mutation request ID was already used for a different request"
                    )
                if d6_resolver is not None:
                    self._validate_d6_graph(replay, d6_resolver)
                return replay
            definition_row = connection.execute(
                """
                SELECT latest_revision
                FROM workflow_definitions
                WHERE definition_id = ?
                """,
                (canonical_id,),
            ).fetchone()
            if definition_row is None:
                raise DefinitionNotFound("workflow definition was not found")
            latest_revision = definition_row["latest_revision"]
            if type(latest_revision) is not int or latest_revision < 1:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            if latest_revision != expected_revision:
                raise DefinitionPreconditionFailed(
                    "workflow definition revision precondition failed"
                )

            current = self._get_revision(
                connection,
                canonical_id,
                latest_revision,
                allow_d6_calls=d6_resolver is not None,
            )
            if current.is_strict and compiled is None:
                raise WorkflowContractRequired("workflow contract is required") from None
            if (
                current.is_strict == (compiled is not None)
                and current.source_yaml == validated.source_yaml
                and current.max_live_codex_jobs == validated.max_live_codex_jobs
                and (compiled is None or current.contract_sha256 == compiled.contract_sha256)
            ):
                result = current
                if d6_resolver is not None:
                    self._validate_d6_graph(result, d6_resolver)
            else:
                next_revision = latest_revision + 1
                contract_values = (
                    _contract_binding(
                        canonical_id,
                        next_revision,
                        validated.source_sha256,
                        validated.canonical_sha256,
                        validated.max_live_codex_jobs,
                        compiled,
                    )
                    if compiled is not None
                    else None
                )
                next_etag = (
                    _strict_etag(
                        canonical_id,
                        next_revision,
                        validated.source_sha256,
                        validated.canonical_sha256,
                        validated.max_live_codex_jobs,
                        contract_values[0],
                        contract_values[1],
                    )
                    if contract_values is not None
                    else _strong_etag(
                        canonical_id,
                        next_revision,
                        validated.source_sha256,
                        validated.max_live_codex_jobs,
                    )
                )
                if d6_resolver is not None:
                    candidate = _strict_revision_from_validation(
                        canonical_id,
                        next_revision,
                        updated_at,
                        validated,
                        compiled,
                        contract_values,
                        next_etag,
                    )
                    self._validate_d6_graph(candidate, d6_resolver)
                self._insert_revision(
                    connection,
                    canonical_id,
                    next_revision,
                    validated,
                    updated_at,
                )
                if compiled is not None and contract_values is not None:
                    self._insert_contract(
                        connection,
                        canonical_id,
                        next_revision,
                        compiled,
                        contract_values[0],
                        contract_values[1],
                        updated_at,
                    )
                cursor = connection.execute(
                    """
                    UPDATE workflow_definitions
                    SET latest_revision = ?, updated_at = ?
                    WHERE definition_id = ? AND latest_revision = ?
                    """,
                    (next_revision, updated_at, canonical_id, expected_revision),
                )
                if cursor.rowcount != 1:
                    raise DefinitionPreconditionFailed(
                        "workflow definition revision precondition failed"
                    )
                result = self._get_revision(
                    connection,
                    canonical_id,
                    next_revision,
                    allow_d6_calls=d6_resolver is not None,
                )
                if result.etag != next_etag:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

            self._insert_mutation(
                connection,
                request_id,
                "update",
                request_digest,
                canonical_id,
                result.revision,
                result.etag,
                updated_at,
            )
            return result

    def _validate_source_for_save(
        self,
        source_yaml: str,
        max_live_codex_jobs: int,
        compiled: CompiledContract | None,
        *,
        allow_d6: bool,
    ) -> DefinitionValidation:
        if not allow_d6:
            return self._validator.validate(
                source_yaml,
                max_live_codex_jobs,
                strict_contract=compiled,
            )
        if compiled is None:
            raise DefinitionInvalid("D6 definitions require a strict contract")
        source_bytes = _validate_source_fields(source_yaml, max_live_codex_jobs)
        try:
            definition = parse_workflow_text(source_yaml)
        except Exception:
            raise DefinitionInvalid("workflow definition is invalid") from None
        try:
            from .interpreter import _validate_workflow_for_d6

            _validate_workflow_for_d6(
                definition,
                max_live_codex_jobs=max_live_codex_jobs,
                strict_contract=compiled,
            )
            canonical_source = _canonical_json(definition)
        except DefinitionError:
            raise
        except Exception:
            raise DefinitionInvalid("workflow definition is invalid") from None
        return DefinitionValidation(
            source_yaml=source_yaml,
            definition=definition,
            source_sha256=hashlib.sha256(source_bytes).hexdigest(),
            canonical_sha256=hashlib.sha256((canonical_source + "\n").encode("utf-8")).hexdigest(),
            max_live_codex_jobs=max_live_codex_jobs,
            contract_version=compiled.contract_version,
            contract_sha256=compiled.contract_sha256,
        )

    @staticmethod
    def _validate_d6_graph(
        revision: StrictDefinitionRevision,
        resolver: Any,
    ) -> None:
        from .child_workflow_graph import ChildWorkflowGraphError, validate_d6_definition

        try:
            plan = validate_d6_definition(revision, resolver)
        except ChildWorkflowGraphError:
            raise DefinitionInvalid("D6 child Workflow graph is invalid") from None
        from .task_tree import definition_has_call_target

        if not plan.edges and definition_has_call_target(
            revision.definition, "codexbridge-workflow"
        ):
            raise DefinitionInvalid("D6 save requires at least one pinned child reference")

    def get(
        self,
        definition_id: str,
        revision: int | None = None,
        *,
        allow_d6_calls: bool = False,
    ) -> StrictDefinitionRevision:
        canonical_id = _validate_definition_id(definition_id)
        if revision is not None:
            _validate_revision(revision)
        with self._read_connection(required=False) as connection:
            if connection is None:
                raise DefinitionNotFound("workflow definition was not found")
            if revision is None:
                row = connection.execute(
                    "SELECT latest_revision FROM workflow_definitions WHERE definition_id = ?",
                    (canonical_id,),
                ).fetchone()
                if row is None:
                    raise DefinitionNotFound("workflow definition was not found")
                latest = row["latest_revision"]
                if type(latest) is not int or latest < 1:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                revision = latest
            revision_row, contract_row = self._read_exact_revision_rows(
                connection, canonical_id, revision
            )
            return self._revision_from_row(
                connection,
                revision_row,
                contract_values=self._contract_values(contract_row),
                allow_d6_calls=allow_d6_calls,
            )

    def get_d6_exact(self, definition_id: str, revision: int) -> StrictDefinitionRevision:
        """Read one exact strict revision for the private D6 graph resolver."""
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(revision)
        with self._read_connection(required=False) as connection:
            if connection is None:
                raise DefinitionNotFound("workflow definition was not found")
            revision_row, contract_row = self._read_exact_revision_rows(
                connection, canonical_id, revision
            )
            result = self._revision_from_row(
                connection,
                revision_row,
                contract_values=self._contract_values(contract_row),
                allow_d6_calls=True,
            )
            if not result.is_strict or result.contract is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            return result

    def _get_strict_revision_with_identity(
        self,
        definition_id: str,
        revision: int,
    ) -> _CheckedStrictDefinitionRevision:
        """Fully validate an exact strict revision and retain its raw row identity."""
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(revision)
        with self._read_connection(required=False) as connection:
            if connection is None:
                raise DefinitionNotFound("workflow definition was not found")
            revision_row, contract_row = self._read_exact_revision_rows(
                connection, canonical_id, revision
            )
            if contract_row is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            definition = self._revision_from_row(
                connection,
                revision_row,
                contract_values=self._contract_values(contract_row),
            )
            if not definition.is_strict or definition.contract is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            return _CheckedStrictDefinitionRevision(
                definition=definition,
                raw_identity=self._raw_identity(revision_row, contract_row),
            )

    def _read_strict_revision_raw_identity(
        self,
        definition_id: str,
        revision: int,
    ) -> _StrictDefinitionRawIdentity:
        """Freshly read exact strict rows without recompiling validated content."""
        canonical_id = _validate_definition_id(definition_id)
        _validate_revision(revision)
        with self._read_connection(required=False) as connection:
            if connection is None:
                raise DefinitionNotFound("workflow definition was not found")
            revision_row, contract_row = self._read_exact_revision_rows(
                connection, canonical_id, revision
            )
            if contract_row is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            return self._raw_identity(revision_row, contract_row)

    def _read_exact_revision_rows(
        self,
        connection: sqlite3.Connection,
        definition_id: str,
        revision: int,
    ) -> tuple[sqlite3.Row, sqlite3.Row | None]:
        definition_row = connection.execute(
            "SELECT latest_revision FROM workflow_definitions WHERE definition_id = ?",
            (definition_id,),
        ).fetchone()
        revision_row = connection.execute(
            """
            SELECT definition_id, revision, source_yaml, source_sha256,
                   canonical_sha256, max_live_codex_jobs, created_at
            FROM workflow_definition_revisions
            WHERE definition_id = ? AND revision = ?
            """,
            (definition_id, revision),
        ).fetchone()
        if definition_row is None:
            if revision_row is not None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            raise DefinitionNotFound("workflow definition was not found")
        if revision_row is None:
            raise DefinitionNotFound("workflow definition was not found")
        latest = definition_row["latest_revision"]
        if type(latest) is not int or latest < revision:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        contract_row = connection.execute(
            """
            SELECT definition_id, revision, contract_json_canonical,
                   contract_sha256, binding_digest, created_at
            FROM workflow_definition_contracts
            WHERE definition_id = ? AND revision = ?
            """,
            (definition_id, revision),
        ).fetchone()
        return revision_row, contract_row

    @staticmethod
    def _contract_values(
        contract_row: sqlite3.Row | None,
    ) -> tuple[object, object, object, object] | None:
        if contract_row is None:
            return None
        return (
            contract_row["contract_json_canonical"],
            contract_row["contract_sha256"],
            contract_row["binding_digest"],
            contract_row["created_at"],
        )

    @staticmethod
    def _raw_identity(
        revision_row: sqlite3.Row,
        contract_row: sqlite3.Row,
    ) -> _StrictDefinitionRawIdentity:
        return _StrictDefinitionRawIdentity(
            revision_values=tuple((type(value), value) for value in revision_row),
            contract_values=tuple((type(value), value) for value in contract_row),
        )

    def get_d5_isolated(self, definition_id: str, revision: int) -> StrictDefinitionRevision:
        """Compatibility wrapper over the ordinary exact-revision reader."""
        result = self.get(definition_id, revision)
        if not result.is_strict or result.contract is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        return result

    def revision_for_etag(
        self,
        definition_id: str,
        etag: str,
        *,
        allow_d6_calls: bool = False,
    ) -> int | None:
        """Resolve a recorded v1/v2 strong ETag through verified immutable rows."""
        canonical_id = _validate_definition_id(definition_id)
        if not isinstance(etag, str) or not (
            _LEGACY_ETAG.fullmatch(etag) or _STRICT_ETAG.fullmatch(etag)
        ):
            raise DefinitionInvalid("workflow definition ETag is invalid")

        with self._read_connection(required=False) as connection:
            if connection is None:
                raise DefinitionNotFound("workflow definition was not found")
            definition_row = connection.execute(
                "SELECT 1 FROM workflow_definitions WHERE definition_id = ?",
                (canonical_id,),
            ).fetchone()
            if definition_row is None:
                raise DefinitionNotFound("workflow definition was not found")
            rows = connection.execute(
                """
                SELECT result_revision, result_etag
                FROM workflow_definition_mutations
                WHERE definition_id = ? AND result_etag = ?
                """,
                (canonical_id, etag),
            ).fetchall()
            if not rows:
                return None

            revisions: set[int] = set()
            for row in rows:
                revision = row["result_revision"]
                if type(revision) is not int or revision < 1 or row["result_etag"] != etag:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                revisions.add(revision)
            if len(revisions) != 1:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            revision = next(iter(revisions))
            resolved = self._get_revision(
                connection,
                canonical_id,
                revision,
                allow_d6_calls=allow_d6_calls,
            )
            if resolved.etag != etag:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            return revision

    def list(
        self,
        limit: int = 50,
        cursor: str | None = None,
        *,
        allow_d6_calls: bool = False,
        project_id: str | None = None,
        unassigned: bool = False,
        known_project_ids: tuple[str, ...] = (),
    ) -> DefinitionPage:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DefinitionInvalid("workflow definition list limit is invalid")
        after = _decode_cursor(cursor)

        with self._read_connection(required=False) as connection:
            if connection is None:
                return DefinitionPage(items=(), next_cursor=None)
            from .definition_metadata import attach_metadata_database, metadata_filter_clause

            metadata_attached = attach_metadata_database(connection, self._state_root)
            try:
                metadata_filter, filter_params = metadata_filter_clause(
                    attached=metadata_attached,
                    project_id=project_id,
                    unassigned=unassigned,
                    known_project_ids=known_project_ids,
                )
            except ValueError as error:
                raise DefinitionInvalid(str(error)) from None
            metadata_projection = (
                "metadata.project_id AS metadata_project_id, "
                "metadata.title AS metadata_title, "
                "metadata.metadata_version AS metadata_version, "
                "metadata.updated_at AS metadata_updated_at"
                if metadata_attached
                else "NULL AS metadata_project_id, NULL AS metadata_title, "
                "0 AS metadata_version, NULL AS metadata_updated_at"
            )
            metadata_join = (
                "LEFT JOIN definition_metadata.workflow_definition_metadata AS metadata "
                "ON metadata.definition_id = d.definition_id"
                if metadata_attached
                else ""
            )
            query = f"""
                SELECT d.definition_id, d.latest_revision,
                       d.created_at AS definition_created_at,
                       d.updated_at AS definition_updated_at,
                       r.definition_id AS revision_definition_id,
                       r.revision, r.source_yaml, r.source_sha256,
                       r.canonical_sha256, r.max_live_codex_jobs, r.created_at,
                       c.definition_id AS strict_contract_definition_id,
                       c.contract_json_canonical AS strict_contract_json_canonical,
                       c.contract_sha256 AS strict_contract_sha256,
                       c.binding_digest AS strict_binding_digest,
                       c.created_at AS strict_contract_created_at,
                       {metadata_projection}
                FROM workflow_definitions AS d
                LEFT JOIN workflow_definition_revisions AS r
                  ON r.definition_id = d.definition_id
                 AND r.revision = d.latest_revision
                LEFT JOIN workflow_definition_contracts AS c
                  ON c.definition_id = r.definition_id AND c.revision = r.revision
                {metadata_join}
            """
            items: list[DefinitionSummary] = []
            scan_after = after
            batch_size = max(100, limit + 1)
            while len(items) <= limit:
                if scan_after is None:
                    predicates = []
                    parameters: list[object] = list(filter_params)
                    if metadata_filter is not None:
                        predicates.append(metadata_filter)
                    where = f" WHERE {' AND '.join(predicates)}" if predicates else ""
                    rows = connection.execute(
                        query + where + " ORDER BY d.created_at DESC, d.definition_id DESC LIMIT ?",
                        (*parameters, batch_size),
                    ).fetchall()
                else:
                    last_created_at, last_definition_id = scan_after
                    predicates = []
                    parameters = list(filter_params)
                    if metadata_filter is not None:
                        predicates.append(metadata_filter)
                    predicates.append(
                        "(d.created_at < ? OR (d.created_at = ? AND d.definition_id < ?))"
                    )
                    parameters.extend((last_created_at, last_created_at, last_definition_id))
                    where = f" WHERE {' AND '.join(predicates)}"
                    rows = connection.execute(
                        query + where + " ORDER BY d.created_at DESC, d.definition_id DESC LIMIT ?",
                        (*parameters, batch_size),
                    ).fetchall()
                if not rows:
                    break

                for row in rows:
                    scan_after = (row["definition_created_at"], row["definition_id"])
                    if row["revision_definition_id"] is None:
                        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                    latest = row["latest_revision"]
                    if type(latest) is not int or row["revision"] != latest:
                        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                    contract_values = (
                        (
                            row["strict_contract_json_canonical"],
                            row["strict_contract_sha256"],
                            row["strict_binding_digest"],
                            row["strict_contract_created_at"],
                        )
                        if row["strict_contract_definition_id"] is not None
                        else None
                    )
                    try:
                        revision = self._revision_from_row(
                            connection,
                            row,
                            contract_values=contract_values,
                            allow_d6_calls=allow_d6_calls,
                        )
                    except DefinitionRepositoryUnavailable:
                        # Hide a valid D6 caller from the pre-C2 repository surface,
                        # while keeping unrelated legacy rows listable.
                        self._revision_from_row(
                            connection,
                            row,
                            contract_values=contract_values,
                            allow_d6_calls=True,
                        )
                        continue
                    if allow_d6_calls:
                        from .task_tree import definition_has_d6_runtime_call

                        if definition_has_d6_runtime_call(revision.definition):
                            self._validate_d6_graph(revision, self.get_d6_exact)
                    document = revision.definition.get("document")
                    document_name = document.get("name") if isinstance(document, dict) else None
                    created_at = row["definition_created_at"]
                    updated_at = row["definition_updated_at"]
                    if (
                        not isinstance(document_name, str)
                        or not isinstance(created_at, str)
                        or not _is_canonical_utc_timestamp(created_at)
                        or not isinstance(updated_at, str)
                    ):
                        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                    items.append(
                        DefinitionSummary(
                            definition_id=revision.definition_id,
                            latest_revision=revision.revision,
                            document_name=document_name,
                            source_sha256=revision.source_sha256,
                            canonical_sha256=revision.canonical_sha256,
                            max_live_codex_jobs=revision.max_live_codex_jobs,
                            created_at=created_at,
                            updated_at=updated_at,
                            etag=revision.etag,
                            contract_version=(1 if revision.is_strict else None),
                            contract_sha256=revision.contract_sha256,
                            binding_digest=revision.binding_digest,
                            project_id=row["metadata_project_id"],
                            title=row["metadata_title"],
                            metadata_version=(
                                row["metadata_version"]
                                if type(row["metadata_version"]) is int
                                else 0
                            ),
                            metadata_updated_at=row["metadata_updated_at"],
                        )
                    )
                    if len(items) > limit:
                        break
                if len(rows) < batch_size or len(items) > limit:
                    break

            has_more = len(items) > limit
            page_items = items[:limit]
            next_cursor = (
                _encode_cursor(page_items[-1].created_at, page_items[-1].definition_id)
                if has_more and page_items
                else None
            )
            return DefinitionPage(items=tuple(page_items), next_cursor=next_cursor)

    def list_gui_summaries(
        self,
        limit: int = 50,
        cursor: str | None = None,
        *,
        project_id: str | None = None,
        unassigned: bool = False,
        known_project_ids: tuple[str, ...] = (),
    ) -> tuple[tuple[dict[str, object], ...], str | None]:
        """Return compact GUI labels without validating revision or D6 graph content.

        Every returned row is marked unverified. The selected detail endpoint remains
        the authority for source, contract, ETag, and graph validity.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DefinitionInvalid("workflow definition list limit is invalid")
        after = _decode_cursor(cursor)
        with self._read_connection(required=False) as connection:
            if connection is None:
                return (), None
            from .definition_metadata import attach_metadata_database, metadata_filter_clause

            metadata_attached = attach_metadata_database(connection, self._state_root)
            try:
                metadata_filter, filter_params = metadata_filter_clause(
                    attached=metadata_attached,
                    project_id=project_id,
                    unassigned=unassigned,
                    known_project_ids=known_project_ids,
                )
            except ValueError as error:
                raise DefinitionInvalid(str(error)) from None
            metadata_projection = (
                "metadata.project_id AS metadata_project_id, "
                "metadata.title AS metadata_title, "
                "metadata.metadata_version AS metadata_version, "
                "metadata.updated_at AS metadata_updated_at"
                if metadata_attached
                else "NULL AS metadata_project_id, NULL AS metadata_title, "
                "0 AS metadata_version, NULL AS metadata_updated_at"
            )
            metadata_join = (
                "LEFT JOIN definition_metadata.workflow_definition_metadata AS metadata "
                "ON metadata.definition_id = d.definition_id"
                if metadata_attached
                else ""
            )
            query = f"""
                SELECT d.definition_id, d.latest_revision,
                       d.created_at AS definition_created_at,
                       d.updated_at AS definition_updated_at,
                       r.revision AS revision_number,
                       r.source_yaml,
                       {metadata_projection}
                FROM workflow_definitions AS d
                LEFT JOIN workflow_definition_revisions AS r
                  ON r.definition_id = d.definition_id
                 AND r.revision = d.latest_revision
                {metadata_join}
            """
            predicates: list[str] = []
            parameters: list[object] = list(filter_params)
            if metadata_filter is not None:
                predicates.append(metadata_filter)
            if after is not None:
                last_created_at, last_definition_id = after
                predicates.append(
                    "(d.created_at < ? OR (d.created_at = ? AND d.definition_id < ?))"
                )
                parameters.extend((last_created_at, last_created_at, last_definition_id))
            where = f" WHERE {' AND '.join(predicates)}" if predicates else ""
            rows = connection.execute(
                query + where + " ORDER BY d.created_at DESC, d.definition_id DESC LIMIT ?",
                (*parameters, limit + 1),
            ).fetchall()

        items: list[dict[str, object]] = []
        for row in rows:
            definition_id = _validate_definition_id(row["definition_id"])
            latest = row["latest_revision"]
            if type(latest) is not int or latest < 1:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            created_at = row["definition_created_at"]
            updated_at = row["definition_updated_at"]
            if not isinstance(created_at, str) or not isinstance(updated_at, str):
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            document_name: str | None = None
            source_yaml = row["source_yaml"]
            if (
                row["revision_number"] == latest
                and isinstance(source_yaml, str)
                and len(source_yaml.encode("utf-8", errors="strict")) <= 64 * 1024
            ):
                try:
                    definition = parse_workflow_text(source_yaml)
                    document = definition.get("document")
                    candidate = document.get("name") if isinstance(document, dict) else None
                    if isinstance(candidate, str) and len(candidate) <= 256:
                        document_name = candidate
                except Exception:
                    document_name = None
            items.append(
                {
                    "definition_id": definition_id,
                    "latest_revision": latest,
                    "document_name": document_name,
                    "created_at": created_at,
                    "updated_at": updated_at,
                    "project_id": row["metadata_project_id"],
                    "title": row["metadata_title"],
                    "metadata_version": row["metadata_version"] or 0,
                    "metadata_updated_at": row["metadata_updated_at"],
                    "verification_status": "unverified",
                }
            )

        page_items = items[:limit]
        next_cursor = (
            _encode_cursor(
                cast(str, page_items[-1]["created_at"]),
                cast(str, page_items[-1]["definition_id"]),
            )
            if len(items) > limit and page_items
            else None
        )
        return tuple(page_items), next_cursor

    def _revision_from_row(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        contract_values: tuple[object, object, object, object] | None | object = _MISSING,
        allow_d6_calls: bool = False,
    ) -> StrictDefinitionRevision:
        if contract_values is _MISSING:
            contract_row = connection.execute(
                """
                SELECT contract_json_canonical, contract_sha256, binding_digest, created_at
                FROM workflow_definition_contracts
                WHERE definition_id = ? AND revision = ?
                """,
                (row["definition_id"], row["revision"]),
            ).fetchone()
            contract_values = (
                (
                    contract_row["contract_json_canonical"],
                    contract_row["contract_sha256"],
                    contract_row["binding_digest"],
                    contract_row["created_at"],
                )
                if contract_row is not None
                else None
            )
        contract_values = cast(tuple[object, object, object, object] | None, contract_values)
        if contract_values is None:
            strict_mutation = connection.execute(
                """
                SELECT 1
                FROM workflow_definition_mutations
                WHERE definition_id = ? AND result_revision = ?
                  AND result_etag GLOB '"workflow-definition-v2-*'
                LIMIT 1
                """,
                (row["definition_id"], row["revision"]),
            ).fetchone()
            if strict_mutation is not None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            try:
                base = self._validator._revision_from_row(row)
            except DefinitionError:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
            return _strict_revision(base, None, None, None, None, base.etag)
        canonical, stored_sha, stored_binding, created_at = contract_values
        if (
            not isinstance(canonical, str)
            or not isinstance(stored_sha, str)
            or not _SHA256.fullmatch(stored_sha)
            or not isinstance(stored_binding, str)
            or not _SHA256.fullmatch(stored_binding)
            or created_at != row["created_at"]
        ):
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        try:
            parsed = parse_strict_json(canonical)
            compiled = compile_contract(parsed)
            if canonical_json(parsed) != canonical or compiled.contract_sha256 != stored_sha:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        except DefinitionError:
            raise
        except ContractError:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        except Exception:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        try:
            base = self._validator._revision_from_row(row, strict_contract=compiled)
        except DefinitionError:
            if not allow_d6_calls:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
            base = _d6_caller_revision_base(row, compiled)
        expected_binding = _binding_digest(
            base.definition_id,
            base.revision,
            base.source_sha256,
            base.canonical_sha256,
            base.max_live_codex_jobs,
            compiled.contract_version,
            compiled.contract_sha256,
        )
        if expected_binding != stored_binding:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        etag = _strict_etag(
            base.definition_id,
            base.revision,
            base.source_sha256,
            base.canonical_sha256,
            base.max_live_codex_jobs,
            compiled.contract_sha256,
            expected_binding,
        )
        return _strict_revision(
            base,
            compiled,
            canonical,
            compiled.contract_sha256,
            expected_binding,
            etag,
        )

    def _insert_revision(
        self,
        connection: sqlite3.Connection,
        definition_id: str,
        revision: int,
        validated: Any,
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO workflow_definition_revisions (
                definition_id, revision, source_yaml, source_sha256,
                canonical_sha256, max_live_codex_jobs, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                definition_id,
                revision,
                validated.source_yaml,
                validated.source_sha256,
                validated.canonical_sha256,
                validated.max_live_codex_jobs,
                created_at,
            ),
        )

    def _insert_contract(
        self,
        connection: sqlite3.Connection,
        definition_id: str,
        revision: int,
        contract: CompiledContract,
        contract_sha256: str,
        binding_digest: str,
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO workflow_definition_contracts (
                definition_id, revision, contract_json_canonical,
                contract_sha256, binding_digest, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                definition_id,
                revision,
                contract.contract_json_canonical,
                contract_sha256,
                binding_digest,
                created_at,
            ),
        )

    def _insert_mutation(
        self,
        connection: sqlite3.Connection,
        request_id: str,
        operation: str,
        request_digest: str,
        definition_id: str,
        result_revision: int,
        result_etag: str,
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO workflow_definition_mutations (
                mutation_request_id, operation, request_digest, definition_id,
                result_revision, result_etag, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                operation,
                request_digest,
                definition_id,
                result_revision,
                result_etag,
                created_at,
            ),
        )

    @contextmanager
    def _read_connection(
        self, *, required: bool, version: int | None = None
    ) -> Iterator[sqlite3.Connection | None]:
        expected_version = self._schema_version if version is None else version
        try:
            database = self._database_path(create=False, required=required)
            if database is None:
                yield None
                return
            with _readonly_connection(database) as connection:
                _check_schema(connection, version=expected_version)
                yield connection
        except DefinitionError:
            raise
        except Exception:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            database = self._database_path(create=False, required=True)
            if database is None:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            connection = sqlite3.connect(
                database,
                timeout=_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            self._configure_writable_connection(connection)
            connection.execute("BEGIN IMMEDIATE")
            _check_schema(connection, version=self._schema_version)
            yield connection
            connection.execute("COMMIT")
        except DefinitionError:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise
        except Exception:
            if connection is not None and connection.in_transaction:
                _rollback(connection)
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
        finally:
            if connection is not None:
                connection.close()

    def _configure_writable_connection(self, connection: sqlite3.Connection) -> None:
        connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        journal_mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()
        if journal_mode is None or str(journal_mode[0]).lower() != "wal":
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

    def _database_path(self, *, create: bool, required: bool) -> Path | None:
        root = self._validator._resolve_state_root(create=create)
        if root is None:
            if required:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            return None
        database = root / _DATABASE_NAME
        if _is_symlink_or_junction(database):
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        if not database.exists():
            if required:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            return None
        if not database.is_file():
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        return database

    def _read_mutation_replay(
        self,
        request_id: str,
        operation: str,
        request_digest: str,
        *,
        allow_d6: bool = False,
    ) -> StrictDefinitionRevision | None:
        with self._read_connection(required=False) as connection:
            if connection is None:
                return None
            return self._mutation_replay(
                connection,
                request_id,
                operation,
                request_digest,
                allow_d6=allow_d6,
            )

    def _mutation_replay(
        self,
        connection: sqlite3.Connection,
        request_id: str,
        operation: str,
        request_digest: str,
        *,
        allow_d6: bool = False,
    ) -> StrictDefinitionRevision | None:
        row = connection.execute(
            """
            SELECT operation, request_digest, definition_id,
                   result_revision, result_etag
            FROM workflow_definition_mutations
            WHERE mutation_request_id = ?
            """,
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["request_digest"] != request_digest:
            raise DefinitionMutationConflict(
                "mutation request ID was already used for a different request"
            )
        definition_id = row["definition_id"]
        revision = row["result_revision"]
        if not _is_canonical_uuid(definition_id) or type(revision) is not int or revision < 1:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        result = self._get_revision(connection, definition_id, revision, allow_d6_calls=allow_d6)
        if row["result_etag"] != result.etag:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        return result

    def _get_revision(
        self,
        connection: sqlite3.Connection,
        definition_id: str,
        revision: int,
        *,
        allow_d6_calls: bool = False,
    ) -> StrictDefinitionRevision:
        row = connection.execute(
            """
            SELECT definition_id, revision, source_yaml, source_sha256,
                   canonical_sha256, max_live_codex_jobs, created_at
            FROM workflow_definition_revisions
            WHERE definition_id = ? AND revision = ?
            """,
            (definition_id, revision),
        ).fetchone()
        if row is None:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        return self._revision_from_row(
            connection,
            row,
            allow_d6_calls=allow_d6_calls,
        )


def _strict_revision(
    base: DefinitionRevision,
    contract: CompiledContract | None,
    canonical: str | None,
    contract_sha256: str | None,
    binding_digest: str | None,
    etag: str,
) -> StrictDefinitionRevision:
    return StrictDefinitionRevision(
        definition_id=base.definition_id,
        revision=base.revision,
        source_yaml=base.source_yaml,
        source_sha256=base.source_sha256,
        canonical_sha256=base.canonical_sha256,
        max_live_codex_jobs=base.max_live_codex_jobs,
        created_at=base.created_at,
        etag=etag,
        definition=base.definition,
        contract=contract,
        contract_json_canonical=canonical,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
    )


def _strict_revision_from_validation(
    definition_id: str,
    revision: int,
    created_at: str,
    validated: DefinitionValidation,
    contract: CompiledContract | None,
    contract_values: tuple[str, str] | None,
    etag: str,
) -> StrictDefinitionRevision:
    if contract is None or contract_values is None:
        raise DefinitionInvalid("D6 definitions require a strict contract")
    base = DefinitionRevision(
        definition_id=definition_id,
        revision=revision,
        source_yaml=validated.source_yaml,
        source_sha256=validated.source_sha256,
        canonical_sha256=validated.canonical_sha256,
        max_live_codex_jobs=validated.max_live_codex_jobs,
        created_at=created_at,
        etag=etag,
        definition=validated.definition,
        contract_version=contract.contract_version,
        contract_sha256=contract_values[0],
        binding_digest=contract_values[1],
        contract=parse_strict_json(contract.contract_json_canonical),
    )
    return _strict_revision(
        base,
        contract,
        contract.contract_json_canonical,
        contract_values[0],
        contract_values[1],
        etag,
    )


def _d6_caller_revision_base(
    row: sqlite3.Row,
    contract: CompiledContract,
) -> DefinitionRevision:
    try:
        definition_id = _validate_definition_id(row["definition_id"])
        revision = row["revision"]
        source_yaml = row["source_yaml"]
        source_sha256 = row["source_sha256"]
        canonical_sha256 = row["canonical_sha256"]
        max_live_codex_jobs = row["max_live_codex_jobs"]
        created_at = row["created_at"]
        if (
            type(revision) is not int
            or revision < 1
            or type(source_yaml) is not str
            or type(source_sha256) is not str
            or not _SHA256.fullmatch(source_sha256)
            or type(canonical_sha256) is not str
            or not _SHA256.fullmatch(canonical_sha256)
            or type(max_live_codex_jobs) is not int
            or not 1 <= max_live_codex_jobs <= 10
            or type(created_at) is not str
        ):
            raise ValueError
        source_bytes = _validate_source_fields(source_yaml, max_live_codex_jobs)
        if hashlib.sha256(source_bytes).hexdigest() != source_sha256:
            raise ValueError
        definition = parse_workflow_text(source_yaml)
        from .task_tree import definition_has_d6_runtime_call

        if not definition_has_d6_runtime_call(definition):
            raise ValueError
        from .interpreter import _validate_workflow_for_d6

        _validate_workflow_for_d6(
            definition,
            max_live_codex_jobs=max_live_codex_jobs,
            strict_contract=contract,
        )
        canonical = _canonical_json(definition)
        if hashlib.sha256((canonical + "\n").encode("utf-8")).hexdigest() != canonical_sha256:
            raise ValueError
        return DefinitionRevision(
            definition_id=definition_id,
            revision=revision,
            source_yaml=source_yaml,
            source_sha256=source_sha256,
            canonical_sha256=canonical_sha256,
            max_live_codex_jobs=max_live_codex_jobs,
            created_at=created_at,
            etag=_strong_etag(
                definition_id,
                revision,
                source_sha256,
                max_live_codex_jobs,
            ),
            definition=definition,
        )
    except DefinitionError:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
    except Exception:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None


def _d6_mutation_digest(underlying_digest: str) -> str:
    return hashlib.sha256(
        canonical_json(
            {
                "domain": "codexbridge-workflow-definition-mutation-d6-v1",
                "mutation_digest": underlying_digest,
            }
        ).encode("utf-8")
    ).hexdigest()


def _compile_request_contract(raw: object) -> CompiledContract:
    return compile_definition_contract(raw)


def _contract_binding(
    definition_id: str,
    revision: int,
    source_sha256: str,
    canonical_sha256: str,
    max_live_codex_jobs: int,
    contract: CompiledContract,
) -> tuple[str, str]:
    contract_sha = contract.contract_sha256
    binding = _binding_digest(
        definition_id,
        revision,
        source_sha256,
        canonical_sha256,
        max_live_codex_jobs,
        contract.contract_version,
        contract_sha,
    )
    return contract_sha, binding


def _binding_digest(
    definition_id: str,
    revision: int,
    source_sha256: str,
    canonical_sha256: str,
    max_live_codex_jobs: int,
    contract_version: int,
    contract_sha256: str,
) -> str:
    payload = {
        "definition_id": definition_id,
        "revision": revision,
        "source_sha256": source_sha256,
        "canonical_sha256": canonical_sha256,
        "max_live_codex_jobs": max_live_codex_jobs,
        "contract_version": contract_version,
        "contract_sha256": contract_sha256,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _strict_etag(
    definition_id: str,
    revision: int,
    source_sha256: str,
    canonical_sha256: str,
    max_live_codex_jobs: int,
    contract_sha256: str,
    binding_digest: str,
) -> str:
    payload = {
        "domain": _STRICT_ETAG_DOMAIN,
        "definition_id": definition_id,
        "revision": revision,
        "source_sha256": source_sha256,
        "canonical_sha256": canonical_sha256,
        "max_live_codex_jobs": max_live_codex_jobs,
        "contract_version": 1,
        "contract_sha256": contract_sha256,
        "binding_digest": binding_digest,
    }
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return f'"workflow-definition-v2-{digest}"'


def _strict_mutation_digest(
    *,
    operation: str,
    definition_id: str | None,
    expected_revision: int | None,
    source_yaml: str,
    max_live_codex_jobs: int,
    contract: CompiledContract,
) -> str:
    payload = {
        "domain": _STRICT_MUTATION_DOMAIN,
        "mode": "strict",
        "operation": operation,
        "definition_id": definition_id,
        "expected_revision": expected_revision,
        "source_yaml": source_yaml,
        "max_live_codex_jobs": max_live_codex_jobs,
        "contract_json_canonical": contract.contract_json_canonical,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


@contextmanager
def _readonly_connection(database: Path) -> Iterator[sqlite3.Connection]:
    connection: sqlite3.Connection | None = None
    try:
        if _is_symlink_or_junction(database) or not database.is_file():
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        uri = database.resolve(strict=True).as_uri() + "?mode=ro"
        connection = sqlite3.connect(
            uri,
            uri=True,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA query_only=ON")
        yield connection
    except DefinitionError:
        raise
    except Exception:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
    finally:
        if connection is not None:
            connection.close()


def _contained_file_path(root: Path, path: Path) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        parent = candidate.parent.resolve(strict=True)
    except OSError:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
    if parent != root or _is_symlink_or_junction(candidate):
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
    return parent / candidate.name


def _check_schema(connection: sqlite3.Connection, *, version: int) -> None:
    if version == 1:
        _check_v1_schema(connection)
    elif version == 2:
        _check_v2_schema(connection)
    elif version == 3:
        _check_v3_schema(connection)
    else:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)


def _check_v1_schema(connection: sqlite3.Connection) -> None:
    _check_schema_objects(connection, version=1, include_contracts=False)


def _check_v2_schema(connection: sqlite3.Connection) -> None:
    _check_schema_objects(connection, version=2, include_contracts=True)


def _check_v3_schema(connection: sqlite3.Connection) -> None:
    _check_schema_objects(connection, version=3, include_contracts=True)


def _check_schema_objects(
    connection: sqlite3.Connection, *, version: int, include_contracts: bool
) -> None:
    version_row = connection.execute("PRAGMA user_version").fetchone()
    if version_row is None or type(version_row[0]) is not int or version_row[0] != version:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
    actual_objects = {
        (row["type"], row["name"], row["tbl_name"], _normalize_sql(row["sql"]))
        for row in connection.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
            ORDER BY type, name
            """
        ).fetchall()
    }
    allowed_objects = [_expected_objects(include_contracts=include_contracts)]
    if version in {1, 2}:
        allowed_objects.append(
            _expected_objects(
                include_contracts=include_contracts,
                revisions_sql=_CREATE_REVISIONS_V2,
            )
        )
    if not any(actual_objects == expected for expected in allowed_objects):
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

    table_names = [
        "workflow_definitions",
        "workflow_definition_revisions",
        "workflow_definition_mutations",
    ]
    if include_contracts:
        table_names.append("workflow_definition_contracts")
    for table_name in table_names:
        info = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        actual_info = tuple(
            (
                row["cid"],
                row["name"],
                row["type"],
                row["notnull"],
                row["dflt_value"],
                row["pk"],
            )
            for row in info
        )
        if actual_info != _EXPECTED_TABLE_INFO[table_name]:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

    _check_foreign_keys(connection, "workflow_definitions", ())
    _check_foreign_keys(
        connection,
        "workflow_definition_revisions",
        (
            (
                0,
                0,
                "workflow_definitions",
                "definition_id",
                "definition_id",
                "NO ACTION",
                "NO ACTION",
                "NONE",
            ),
        ),
    )
    _check_foreign_keys(connection, "workflow_definition_mutations", ())
    if include_contracts:
        _check_foreign_keys(
            connection,
            "workflow_definition_contracts",
            (
                (
                    0,
                    0,
                    "workflow_definition_revisions",
                    "definition_id",
                    "definition_id",
                    "NO ACTION",
                    "RESTRICT",
                    "NONE",
                ),
                (
                    0,
                    1,
                    "workflow_definition_revisions",
                    "revision",
                    "revision",
                    "NO ACTION",
                    "RESTRICT",
                    "NONE",
                ),
            ),
        )

    _check_primary_key_index(connection, "workflow_definitions", ("definition_id",))
    _check_primary_key_index(
        connection, "workflow_definition_revisions", ("definition_id", "revision")
    )
    _check_primary_key_index(connection, "workflow_definition_mutations", ("mutation_request_id",))
    if include_contracts:
        _check_primary_key_index(
            connection, "workflow_definition_contracts", ("definition_id", "revision")
        )

    journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
    if journal_mode is None or str(journal_mode[0]).lower() != "wal":
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)


def _check_foreign_keys(
    connection: sqlite3.Connection,
    table_name: str,
    expected: tuple[tuple[object, ...], ...],
) -> None:
    rows = connection.execute(f"PRAGMA foreign_key_list({table_name})").fetchall()
    actual = tuple(
        (
            row["id"],
            row["seq"],
            row["table"],
            row["from"],
            row["to"],
            row["on_update"],
            row["on_delete"],
            row["match"],
        )
        for row in rows
    )
    if actual != expected:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)


def _check_primary_key_index(
    connection: sqlite3.Connection, table_name: str, expected_columns: tuple[str, ...]
) -> None:
    indexes = connection.execute(f"PRAGMA index_list({table_name})").fetchall()
    if (
        len(indexes) != 1
        or indexes[0]["unique"] != 1
        or indexes[0]["origin"] != "pk"
        or indexes[0]["partial"] != 0
    ):
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
    name = str(indexes[0]["name"]).replace('"', '""')
    columns = connection.execute(f'PRAGMA index_info("{name}")').fetchall()
    if tuple(row["name"] for row in columns) != expected_columns:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)


def _check_integrity(connection: sqlite3.Connection) -> None:
    rows = connection.execute("PRAGMA integrity_check").fetchall()
    if len(rows) != 1 or rows[0][0] != "ok":
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)


def _expect_empty_database(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()
    objects = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
    ).fetchone()
    if version is None or version[0] != 0 or objects is not None:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)


def _create_v2_schema(connection: sqlite3.Connection) -> None:
    for statement in (
        _CREATE_DEFINITIONS,
        _CREATE_REVISIONS_V2,
        _CREATE_MUTATIONS,
        _CREATE_CONTRACTS,
    ):
        connection.execute(statement)


def _create_v3_schema(connection: sqlite3.Connection) -> None:
    for statement in (
        _CREATE_DEFINITIONS,
        _CREATE_REVISIONS,
        _CREATE_MUTATIONS,
        _CREATE_CONTRACTS,
    ):
        connection.execute(statement)


def _widen_revision_job_limit(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' "
        "AND name = 'workflow_definition_revisions'"
    ).fetchone()
    if row is None:
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
    actual_sql = _normalize_sql(row[0])
    wide_sql = _normalize_sql(_CREATE_REVISIONS)
    if actual_sql == wide_sql:
        return
    if actual_sql != _normalize_sql(_CREATE_REVISIONS_V2):
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
    widened_table_sql = _CREATE_REVISIONS.replace(
        "workflow_definition_revisions", "workflow_definition_revisions_widened", 1
    )
    connection.execute(widened_table_sql)
    connection.execute(
        "INSERT INTO workflow_definition_revisions_widened "
        "(definition_id, revision, source_yaml, source_sha256, canonical_sha256, "
        "max_live_codex_jobs, created_at) "
        "SELECT definition_id, revision, source_yaml, source_sha256, canonical_sha256, "
        "max_live_codex_jobs, created_at FROM workflow_definition_revisions"
    )
    connection.execute("DROP TABLE workflow_definition_revisions")
    connection.execute(_CREATE_REVISIONS)
    connection.execute(
        "INSERT INTO workflow_definition_revisions "
        "(definition_id, revision, source_yaml, source_sha256, canonical_sha256, "
        "max_live_codex_jobs, created_at) "
        "SELECT definition_id, revision, source_yaml, source_sha256, canonical_sha256, "
        "max_live_codex_jobs, created_at FROM workflow_definition_revisions_widened"
    )
    connection.execute("DROP TABLE workflow_definition_revisions_widened")


def _legacy_identity(
    connection: sqlite3.Connection, validator: WorkflowDefinitionRepository
) -> _LegacyIdentity:
    _check_integrity(connection)
    contract_rows: dict[tuple[str, int], tuple[CompiledContract, str, str, str, str]] = {}
    contract_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'workflow_definition_contracts'"
    ).fetchone()
    if contract_table is not None:
        contract_raw_rows = connection.execute(
            "SELECT definition_id, revision, contract_json_canonical, contract_sha256, "
            "binding_digest, created_at FROM workflow_definition_contracts "
            "ORDER BY definition_id, revision"
        ).fetchall()
        for row in contract_raw_rows:
            definition_id = row["definition_id"]
            revision = row["revision"]
            canonical = row["contract_json_canonical"]
            contract_sha = row["contract_sha256"]
            binding = row["binding_digest"]
            created_at = row["created_at"]
            if (
                not _is_canonical_uuid(definition_id)
                or type(revision) is not int
                or revision < 1
                or not isinstance(canonical, str)
                or not isinstance(contract_sha, str)
                or not _SHA256.fullmatch(contract_sha)
                or not isinstance(binding, str)
                or not _SHA256.fullmatch(binding)
                or not isinstance(created_at, str)
            ):
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            try:
                parsed = parse_strict_json(canonical)
                compiled = compile_contract(parsed)
            except (ContractError, TypeError, ValueError):
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
            if canonical_json(parsed) != canonical or compiled.contract_sha256 != contract_sha:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            contract_rows[(definition_id, revision)] = (
                compiled,
                canonical,
                contract_sha,
                binding,
                created_at,
            )
    definitions = connection.execute(
        """
        SELECT definition_id, latest_revision, created_at, updated_at
        FROM workflow_definitions
        ORDER BY definition_id
        """
    ).fetchall()
    revisions_by_key: dict[tuple[str, int], DefinitionRevision] = {}
    revision_etags: dict[tuple[str, int], str] = {}
    strict_contracts: dict[tuple[str, int], CompiledContract] = {}
    digest = hashlib.sha256()
    revision_count = 0

    for definition_row in definitions:
        definition_id = definition_row["definition_id"]
        latest = definition_row["latest_revision"]
        if (
            not _is_canonical_uuid(definition_id)
            or type(latest) is not int
            or latest < 1
            or not isinstance(definition_row["created_at"], str)
            or not isinstance(definition_row["updated_at"], str)
        ):
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        rows = connection.execute(
            """
            SELECT definition_id, revision, source_yaml, source_sha256,
                   canonical_sha256, max_live_codex_jobs, created_at
            FROM workflow_definition_revisions
            WHERE definition_id = ?
            ORDER BY revision
            """,
            (definition_id,),
        ).fetchall()
        if len(rows) != latest:
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        definition_revisions: list[DefinitionRevision] = []
        for expected_revision, row in enumerate(rows, start=1):
            if row["revision"] != expected_revision:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            key = (definition_id, expected_revision)
            contract_record = contract_rows.get(key)
            try:
                base = validator._revision_from_row(
                    row,
                    strict_contract=contract_record[0] if contract_record is not None else None,
                )
            except DefinitionError:
                if contract_record is None:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
                try:
                    base = _d6_caller_revision_base(row, contract_record[0])
                except DefinitionError:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE) from None
            if contract_record is None:
                checked = base
                expected_etag = base.etag
            else:
                contract, _, contract_sha, stored_binding, contract_created_at = contract_record
                if contract_created_at != base.created_at:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                expected_binding = _binding_digest(
                    base.definition_id,
                    base.revision,
                    base.source_sha256,
                    base.canonical_sha256,
                    base.max_live_codex_jobs,
                    contract.contract_version,
                    contract_sha,
                )
                if expected_binding != stored_binding:
                    raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
                checked = base
                expected_etag = _strict_etag(
                    base.definition_id,
                    base.revision,
                    base.source_sha256,
                    base.canonical_sha256,
                    base.max_live_codex_jobs,
                    contract_sha,
                    expected_binding,
                )
                strict_contracts[key] = contract
            revision_etags[key] = expected_etag
            revisions_by_key[(definition_id, expected_revision)] = checked
            definition_revisions.append(checked)
            revision_count += 1
        _update_identity_digest(
            digest,
            (
                definition_row["definition_id"],
                definition_row["latest_revision"],
                definition_row["created_at"],
                definition_row["updated_at"],
            ),
        )
        for checked in definition_revisions:
            _update_identity_digest(
                digest,
                (
                    checked.definition_id,
                    checked.revision,
                    checked.source_yaml,
                    checked.source_sha256,
                    checked.canonical_sha256,
                    checked.max_live_codex_jobs,
                    checked.created_at,
                    revision_etags[(checked.definition_id, checked.revision)],
                ),
            )

    if any(key not in revisions_by_key for key in contract_rows):
        raise DefinitionRepositoryUnavailable(_UNAVAILABLE)

    mutations = connection.execute(
        """
        SELECT mutation_request_id, operation, request_digest, definition_id,
               result_revision, result_etag, created_at
        FROM workflow_definition_mutations
        ORDER BY mutation_request_id
        """
    ).fetchall()
    for row in mutations:
        request_id = row["mutation_request_id"]
        operation = row["operation"]
        request_digest = row["request_digest"]
        definition_id = row["definition_id"]
        revision = row["result_revision"]
        created_at = row["created_at"]
        if (
            not isinstance(request_id, str)
            or not _MUTATION_REQUEST_ID.fullmatch(request_id)
            or operation not in {"create", "update"}
            or not isinstance(request_digest, str)
            or not _SHA256.fullmatch(request_digest)
            or not _is_canonical_uuid(definition_id)
            or type(revision) is not int
            or not isinstance(created_at, str)
        ):
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        mutation_revision = revisions_by_key.get((definition_id, revision))
        key = (definition_id, revision)
        if mutation_revision is None or row["result_etag"] != revision_etags.get(key):
            raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        mutation_contract = strict_contracts.get(key)
        if operation == "create":
            if revision != 1:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            expected_digests = {
                _mutation_digest(
                    operation="create",
                    definition_id=None,
                    expected_revision=None,
                    source_yaml=mutation_revision.source_yaml,
                    max_live_codex_jobs=mutation_revision.max_live_codex_jobs,
                )
            }
            if mutation_contract is not None:
                strict_digest = _strict_mutation_digest(
                    operation="create",
                    definition_id=None,
                    expected_revision=None,
                    source_yaml=mutation_revision.source_yaml,
                    max_live_codex_jobs=mutation_revision.max_live_codex_jobs,
                    contract=mutation_contract,
                )
                expected_digests.update({strict_digest, _d6_mutation_digest(strict_digest)})
            if request_digest not in expected_digests:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        else:
            candidate_digests: set[str] = set()
            for candidate_revision in {revision, max(1, revision - 1)}:
                candidate_digests.add(
                    _mutation_digest(
                        operation="update",
                        definition_id=definition_id,
                        expected_revision=candidate_revision,
                        source_yaml=mutation_revision.source_yaml,
                        max_live_codex_jobs=mutation_revision.max_live_codex_jobs,
                    )
                )
                if mutation_contract is not None:
                    strict_digest = _strict_mutation_digest(
                        operation="update",
                        definition_id=definition_id,
                        expected_revision=candidate_revision,
                        source_yaml=mutation_revision.source_yaml,
                        max_live_codex_jobs=mutation_revision.max_live_codex_jobs,
                        contract=mutation_contract,
                    )
                    candidate_digests.update({strict_digest, _d6_mutation_digest(strict_digest)})
            if request_digest not in candidate_digests:
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
        _update_identity_digest(
            digest,
            (
                request_id,
                operation,
                request_digest,
                definition_id,
                revision,
                row["result_etag"],
                created_at,
            ),
        )
    if contract_table is not None:
        for row in contract_raw_rows:
            if any(
                not isinstance(row[key], str) for key in ("contract_json_canonical", "created_at")
            ):
                raise DefinitionRepositoryUnavailable(_UNAVAILABLE)
            _update_identity_digest(
                digest,
                (
                    "contract",
                    row["definition_id"],
                    row["revision"],
                    row["contract_json_canonical"],
                    row["contract_sha256"],
                    row["binding_digest"],
                    row["created_at"],
                ),
            )
    return _LegacyIdentity(
        digest=digest.hexdigest(),
        definition_count=len(definitions),
        revision_count=revision_count,
        mutation_count=len(mutations),
    )


def _update_identity_digest(digest: Any, value: object) -> None:
    digest.update(_canonical_json(value).encode("utf-8"))
    digest.update(b"\n")


def _migration_checkpoint(_stage: str) -> None:
    """Private test seam for transaction rollback boundary coverage."""
    return


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        return


__all__ = [
    "StrictDefinitionRevision",
    "StrictWorkflowDefinitionStore",
]
