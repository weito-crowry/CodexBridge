"""Revisioned debug fixtures stored independently of saved definitions and runs."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import canonical_json, parse_strict_json, sha256_json
from .debug_pins import DebugPins, Json
from .definitions import _utc_now
from .mcp_response import MAX_MCP_RESPONSE_BYTES, compact_response_size, structured_response_size
from .strict_variables import _database_related_paths, _is_symlink_or_junction

_TABLE = """CREATE TABLE profiles (
    definition_id TEXT NOT NULL, profile_id TEXT NOT NULL, revision INTEGER NOT NULL,
    mutation_id TEXT NOT NULL, mutation_sha256 TEXT NOT NULL,
    digest TEXT NOT NULL, created_at TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(definition_id,profile_id,revision),
    UNIQUE(definition_id,profile_id,mutation_id)
)"""


class DebugProfileError(RuntimeError):
    pass


class ProfileConflict(DebugProfileError):
    pass


class ProfileMissing(DebugProfileError):
    pass


class ProfileTooLarge(DebugProfileError):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class DebugProfile:
    profile_id: str
    revision: int
    digest: str
    created_at: str
    _body: str

    @property
    def data(self) -> Json:
        result: Json = parse_strict_json(self._body)
        return result

    def metadata(self) -> Json:
        return dict(
            profile_id=self.profile_id,
            revision=self.revision,
            digest=self.digest,
            created_at=self.created_at,
        )

    def response(self, data: Json) -> Json:
        return {**self.metadata(), **data}

    def response_size(self, data: Json) -> int:
        response = self.response(data)
        return max(compact_response_size(response), structured_response_size(response))


def _identity(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("Invalid profile identity.")


def _revision(value: int, *, initial: bool = False) -> None:
    if type(value) is not int or not (0 if initial else 1) <= value < 2**63:
        raise ValueError("Invalid profile revision.")


def _decode(row: sqlite3.Row | None) -> DebugProfile:
    if row is None:
        raise ProfileMissing()
    result = DebugProfile(
        row["profile_id"], row["revision"], row["digest"], row["created_at"], row["body"]
    )
    data = result.data
    if (
        sha256_json([result.profile_id, result.revision, data]) != result.digest
        or data["definition_id"] != row["definition_id"]
    ):
        raise DebugProfileError()
    return result


class DebugProfileStore:
    def __init__(self, state_root: Path, allowed_roots: tuple[str, ...]) -> None:
        self._database = state_root / "debug_profiles.sqlite"
        self._pins = DebugPins(state_root, allowed_roots)

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = self._database
        if _is_symlink_or_junction(db.parent) or any(
            _is_symlink_or_junction(p)
            for p in (*_database_related_paths(db), Path(f"{db}-journal"))
        ):
            raise DebugProfileError()
        if not write and not db.exists():
            raise ProfileMissing()
        connection = None
        try:
            mode = "rwc" if write else "ro"
            connection = sqlite3.connect(db.resolve().as_uri() + "?mode=" + mode, uri=True)
            connection.row_factory = sqlite3.Row
            if write:
                connection.execute("BEGIN IMMEDIATE")
                exists = connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                if exists is None:
                    connection.execute(_TABLE)
                    for op in ("UPDATE", "DELETE"):
                        connection.execute(
                            f"CREATE TRIGGER immutable_{op} BEFORE {op} ON profiles "
                            "BEGIN SELECT RAISE(ABORT, 'immutable'); END"
                        )
                    connection.execute("PRAGMA user_version=1")
            else:
                connection.execute("PRAGMA query_only=ON")
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise DebugProfileError()
            yield connection
            if write:
                connection.commit()
        except sqlite3.Error:
            raise DebugProfileError() from None
        finally:
            if connection is not None:
                connection.close()

    def get(self, definition_id: str, profile_id: str, revision: int | None = None) -> DebugProfile:
        _identity(profile_id)
        if revision is not None:
            _revision(revision)
        with self._connect() as conn:
            return _decode(
                conn.execute(
                    "SELECT * FROM profiles WHERE definition_id=? AND profile_id=? "
                    "AND (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1",
                    (definition_id, profile_id, revision, revision),
                ).fetchone()
            )

    def history(
        self, definition_id: str, profile_id: str | None = None, *, limit: int = 50, offset: int = 0
    ) -> list[Json]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid page size.")
        _revision(offset, initial=True)
        try:
            with self._connect() as conn:
                return [
                    dict(row)
                    for row in conn.execute(
                        "SELECT profile_id,revision,digest,created_at FROM profiles "
                        "WHERE definition_id=? AND (? IS NULL OR profile_id=?) "
                        "ORDER BY rowid DESC LIMIT ? OFFSET ?",
                        (definition_id, profile_id, profile_id, limit, offset),
                    )
                ]
        except ProfileMissing:
            return []

    @staticmethod
    def _replayed(
        conn: sqlite3.Connection, key: tuple[str, str], mutation_id: str, mutation: str
    ) -> DebugProfile | None:
        duplicate = conn.execute(
            "SELECT * FROM profiles WHERE definition_id=? AND profile_id=? AND mutation_id=?",
            (*key, mutation_id),
        ).fetchone()
        if duplicate is None:
            return None
        if duplicate["mutation_sha256"] != mutation:
            raise ProfileConflict()
        return _decode(duplicate)

    def save(
        self,
        definition_id: str,
        definition_revision: int,
        profile_id: str,
        expected_revision: int,
        mutation_id: str,
        change: dict[str, Any],
    ) -> DebugProfile:
        _identity(mutation_id)
        _identity(profile_id)
        _revision(expected_revision, initial=True)
        _revision(definition_revision)
        key = (definition_id, profile_id)
        mutation = sha256_json([definition_revision, expected_revision, change])
        if self._database.exists():
            with self._connect() as conn:
                replay = self._replayed(conn, key, mutation_id, mutation)
                if replay is not None:
                    return replay
        previous = self.get(*key, expected_revision) if expected_revision else None
        # Resolve historical values before acquiring the profile writer lock.
        body = self._pins.apply(
            previous.data if previous else None, definition_id, definition_revision, change
        )
        revision = expected_revision + 1
        digest = sha256_json([profile_id, revision, body])
        created = _utc_now()
        encoded = canonical_json(body)
        profile = DebugProfile(profile_id, revision, digest, created, encoded)
        size = profile.response_size(body)
        # Old profiles may need more than one edit or removal to fit.
        if size > MAX_MCP_RESPONSE_BYTES and not (
            previous
            and change.get("action") in ("remove", "edit")
            and size < previous.response_size(previous.data)
        ):
            raise ProfileTooLarge()
        with self._connect(write=True) as conn:
            replay = self._replayed(conn, key, mutation_id, mutation)
            if replay is not None:
                return replay
            latest = conn.execute(
                "SELECT MAX(revision) FROM profiles WHERE definition_id=? AND profile_id=?", key
            ).fetchone()[0]
            if (latest or 0) != expected_revision:
                raise ProfileConflict()
            conn.execute(
                "INSERT INTO profiles VALUES (?,?,?,?,?,?,?,?)",
                (*key, revision, mutation_id, mutation, digest, created, encoded),
            )
        return profile
