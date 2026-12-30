"""Durable claims and Git operations for D6 Workflow worktrees."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..git_tools import MAX_GIT_OUTPUT_BYTES
from .contracts import sha256_json
from .git_commit import (
    _CommitPrimitiveFailure,
    _validate_ref,
    _workspace_and_repo,
)
from .git_commit import (
    _run as _git_run,
)
from .strict_variables import _is_symlink_or_junction

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_DATABASE_NAME = "worktree-claims.sqlite3"
_SCHEMA_VERSION = 2
_REQUEST_DOMAIN = "codexbridge-d6-worktree-claim-v1"
_PREPARED_DOMAIN = "codexbridge-d6-worktree-prepared-v1"


class WorktreeFailure(RuntimeError):
    def __init__(self, reason: str, status: str = "precondition_failed") -> None:
        self.reason = reason
        self.status = status


@dataclass(frozen=True, slots=True)
class WorktreeClaim:
    run_id: str
    workflow_id: str
    repository_common_dir: str
    worktree_path: str
    branch_ref: str
    base_ref: str
    base_oid: str
    request_digest: str
    state: str
    head_oid: str | None


class WorktreeClaimStore:
    """Cross-run SQLite claims rooted beside D6 run directories."""

    def __init__(self, state_root: Path) -> None:
        try:
            if _is_symlink_or_junction(state_root):
                raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
            self._state_root = state_root.resolve(strict=True)
            if not self._state_root.is_dir():
                raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
            self._database = self._state_root / _DATABASE_NAME
            if _is_symlink_or_junction(self._database):
                raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None

    def find_run(self, run_id: str) -> WorktreeClaim | None:
        if not self._database.exists():
            return None
        with self._connection(create=False) as connection:
            row = connection.execute(
                """SELECT run_id, workflow_id, repository_common_dir, worktree_path,
                          branch_ref, base_ref, base_oid, request_digest, state, head_oid
                   FROM worktree_claims WHERE run_id = ?""",
                (run_id,),
            ).fetchone()
        return None if row is None else _claim_from_row(row)

    def find_run_readonly(self, run_id: str) -> WorktreeClaim | None:
        """Read one claim without schema migration or database creation."""
        if not self._database.exists():
            return None
        with self._connection(create=False, migrate=False, read_only=True) as connection:
            row = connection.execute(
                """SELECT run_id, workflow_id, repository_common_dir, worktree_path,
                          branch_ref, base_ref, base_oid, request_digest, state, head_oid
                   FROM worktree_claims WHERE run_id = ?""",
                (run_id,),
            ).fetchone()
        return None if row is None else _claim_from_row(row)

    def matching_cleanup_claims(
        self,
        *,
        repository_common_dir: str,
        worktree_path: str,
        branch_ref: str,
    ) -> tuple[WorktreeClaim, ...]:
        """Read claims that could overlap one managed worktree cleanup."""
        repository_key = _path_key(repository_common_dir)
        branch_key = os.path.normcase(branch_ref)
        matches: list[WorktreeClaim] = []
        with self._connection(create=False, migrate=False, read_only=True) as connection:
            rows = connection.execute(
                """SELECT run_id, workflow_id, repository_common_dir, worktree_path,
                          branch_ref, base_ref, base_oid, request_digest, state, head_oid
                   FROM worktree_claims"""
            ).fetchall()
        for row in rows:
            claim = _claim_from_row(row)
            if _paths_overlap(worktree_path, claim.worktree_path) or (
                _path_key(claim.repository_common_dir) == repository_key
                and os.path.normcase(claim.branch_ref) == branch_key
            ):
                matches.append(claim)
        return tuple(matches)

    @contextmanager
    def cleanup_guard(
        self,
        *,
        repository_common_dir: str,
        worktree_path: str,
        branch_ref: str,
    ) -> Iterator[None]:
        """Hold the existing claim database write reservation through worktree removal."""
        repository_key = _path_key(repository_common_dir)
        branch_key = os.path.normcase(branch_ref)
        with self._connection(create=False, migrate=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT repository_common_dir, worktree_path, branch_ref
                   FROM worktree_claims"""
            ).fetchall()
            if any(
                _paths_overlap(worktree_path, str(row[1]))
                or (
                    _path_key(str(row[0])) == repository_key
                    and os.path.normcase(str(row[2])) == branch_key
                )
                for row in rows
            ):
                raise WorktreeFailure("worktree_claim_present", "blocked")
            yield
            connection.commit()

    def claim(
        self,
        *,
        run_id: str,
        workflow_id: str,
        repository_common_dir: str,
        worktree_path: str,
        branch_ref: str,
        base_ref: str,
        base_oid: str,
        request_digest: str,
    ) -> WorktreeClaim:
        repository_key = _path_key(repository_common_dir)
        worktree_key = _path_key(worktree_path)
        branch_key = os.path.normcase(branch_ref)
        try:
            with self._connection(create=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """SELECT run_id, workflow_id, repository_common_dir, worktree_path,
                              branch_ref, base_ref, base_oid, request_digest, state, head_oid
                       FROM worktree_claims WHERE run_id = ?""",
                    (run_id,),
                ).fetchone()
                if row is not None:
                    existing = _claim_from_row(row)
                    if (
                        existing.workflow_id != workflow_id
                        or existing.request_digest != request_digest
                        or _path_key(existing.repository_common_dir) != repository_key
                        or _path_key(existing.worktree_path) != worktree_key
                        or os.path.normcase(existing.branch_ref) != branch_key
                        or existing.base_ref != base_ref
                    ):
                        raise WorktreeFailure("worktree_claim_conflict", "blocked")
                    connection.commit()
                    return existing
                existing_paths = connection.execute(
                    "SELECT worktree_path FROM worktree_claims",
                ).fetchall()
                if any(_paths_overlap(worktree_path, str(item[0])) for item in existing_paths):
                    raise WorktreeFailure("worktree_claim_conflict", "blocked")
                try:
                    connection.execute(
                        """INSERT INTO worktree_claims (
                               run_id, workflow_id, repository_common_dir, repository_key,
                               worktree_path, worktree_path_key, branch_ref, branch_key,
                               base_ref, base_oid, request_digest, state, head_oid,
                               created_ms, updated_ms
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claimed', NULL, ?, ?)""",
                        (
                            run_id,
                            workflow_id,
                            repository_common_dir,
                            repository_key,
                            worktree_path,
                            worktree_key,
                            branch_ref,
                            branch_key,
                            base_ref,
                            base_oid,
                            request_digest,
                            int(time.time() * 1000),
                            int(time.time() * 1000),
                        ),
                    )
                except sqlite3.IntegrityError:
                    raise WorktreeFailure("worktree_claim_conflict", "blocked") from None
                connection.commit()
                return WorktreeClaim(
                    run_id,
                    workflow_id,
                    repository_common_dir,
                    worktree_path,
                    branch_ref,
                    base_ref,
                    base_oid,
                    request_digest,
                    "claimed",
                    None,
                )
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None

    def bind_admission_base_oid(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
        base_oid: str,
    ) -> WorktreeClaim:
        """Bind the fetched remote base when a pre-admitted claim is prepared."""
        if not _valid_oid(base_oid):
            raise WorktreeFailure("worktree_base_unavailable")
        try:
            with self._connection(create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """SELECT run_id, workflow_id, repository_common_dir, worktree_path,
                              branch_ref, base_ref, base_oid, request_digest, state, head_oid
                       FROM worktree_claims WHERE run_id = ?""",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise WorktreeFailure("worktree_claim_unknown", "blocked")
                claim = _claim_from_row(row)
                if (
                    claim.workflow_id != workflow_id
                    or claim.request_digest != request_digest
                    or claim.state not in {"claimed", "applying"}
                ):
                    raise WorktreeFailure("worktree_claim_unknown", "blocked")
                if claim.base_oid not in {"", base_oid}:
                    raise WorktreeFailure("worktree_branch_changed", "blocked")
                if claim.base_oid == "":
                    connection.execute(
                        """UPDATE worktree_claims SET base_oid = ?, updated_ms = ?
                           WHERE run_id = ? AND workflow_id = ? AND request_digest = ?
                             AND base_oid = '' AND state IN ('claimed', 'applying')""",
                        (
                            base_oid,
                            int(time.time() * 1000),
                            run_id,
                            workflow_id,
                            request_digest,
                        ),
                    )
                connection.commit()
                return WorktreeClaim(
                    run_id=claim.run_id,
                    workflow_id=claim.workflow_id,
                    repository_common_dir=claim.repository_common_dir,
                    worktree_path=claim.worktree_path,
                    branch_ref=claim.branch_ref,
                    base_ref=claim.base_ref,
                    base_oid=base_oid,
                    request_digest=claim.request_digest,
                    state=claim.state,
                    head_oid=claim.head_oid,
                )
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None

    def release_uncommitted_admission_claim(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
    ) -> bool:
        """Undo a reservation only while it is still an unprepared admission claim."""
        try:
            if not self._database.exists():
                return False
            with self._connection(create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    """DELETE FROM worktree_claims
                       WHERE run_id = ? AND workflow_id = ? AND request_digest = ?
                         AND state = 'claimed' AND base_oid = ''""",
                    (run_id, workflow_id, request_digest),
                )
                connection.commit()
                return cursor.rowcount == 1
        except Exception:
            return False

    def verify_claim(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
    ) -> WorktreeClaim:
        claim = self.find_run(run_id)
        if (
            claim is None
            or claim.workflow_id != workflow_id
            or claim.request_digest != request_digest
        ):
            raise WorktreeFailure("worktree_claim_unknown", "blocked")
        if claim.state == "unknown":
            raise WorktreeFailure("worktree_claim_unknown", "unknown")
        return claim

    def verify_claim_readonly(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
    ) -> WorktreeClaim:
        """Verify one existing claim with a query-only connection."""
        claim = self.find_run_readonly(run_id)
        if (
            claim is None
            or claim.workflow_id != workflow_id
            or claim.request_digest != request_digest
        ):
            raise WorktreeFailure("worktree_claim_unknown", "blocked")
        if claim.state == "unknown":
            raise WorktreeFailure("worktree_claim_unknown", "unknown")
        return claim

    def mark_prepared(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
        head_oid: str,
    ) -> None:
        try:
            with self._connection(create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    """UPDATE worktree_claims
                       SET state = 'prepared', head_oid = ?, updated_ms = ?
                       WHERE run_id = ? AND workflow_id = ? AND request_digest = ?
                         AND state != 'unknown'""",
                    (head_oid, int(time.time() * 1000), run_id, workflow_id, request_digest),
                )
                if cursor.rowcount != 1:
                    raise WorktreeFailure("worktree_claim_unknown", "blocked")
                connection.commit()
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None

    def mark_applying(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
    ) -> None:
        try:
            with self._connection(create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    """UPDATE worktree_claims SET state = 'applying', updated_ms = ?
                       WHERE run_id = ? AND workflow_id = ? AND request_digest = ?
                         AND state IN ('claimed', 'applying')""",
                    (int(time.time() * 1000), run_id, workflow_id, request_digest),
                )
                if cursor.rowcount != 1:
                    raise WorktreeFailure("worktree_claim_unknown", "unknown")
                connection.commit()
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None

    def mark_unknown(
        self,
        *,
        run_id: str,
        workflow_id: str,
        request_digest: str,
    ) -> None:
        try:
            with self._connection(create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    """UPDATE worktree_claims SET state = 'unknown', updated_ms = ?
                       WHERE run_id = ? AND workflow_id = ? AND request_digest = ?""",
                    (int(time.time() * 1000), run_id, workflow_id, request_digest),
                )
                if cursor.rowcount != 1:
                    raise WorktreeFailure("worktree_claim_unknown", "unknown")
                connection.commit()
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None

    def release_terminal_verified(
        self,
        terminal_identity: tuple[str, str] | None,
    ) -> bool:
        """Release only when service inspection supplied its verified workflow/run pair."""
        if terminal_identity is None:
            return False
        workflow_id, run_id = terminal_identity
        if type(workflow_id) is not str or type(run_id) is not str:
            return False
        try:
            if not self._database.exists():
                return False
            with self._connection(create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    """DELETE FROM worktree_claims
                       WHERE workflow_id = ? AND run_id = ?
                         AND state IN ('claimed', 'prepared')""",
                    (workflow_id, run_id),
                )
                connection.commit()
                return cursor.rowcount == 1
        except Exception:
            return False

    @contextmanager
    def _connection(
        self,
        *,
        create: bool,
        migrate: bool = True,
        read_only: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            if _is_symlink_or_junction(self._database):
                raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
            if not create and not self._database.is_file():
                raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
            if read_only:
                connection = sqlite3.connect(
                    f"{self._database.as_uri()}?mode=ro",
                    timeout=10.0,
                    isolation_level=None,
                    uri=True,
                )
            else:
                connection = sqlite3.connect(self._database, timeout=10.0, isolation_level=None)
            connection.execute("PRAGMA busy_timeout = 10000")
            if read_only:
                connection.execute("PRAGMA query_only = ON")
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if not create and version == _SCHEMA_VERSION:
                _verify_schema(connection)
            elif not create and not migrate:
                raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
            else:
                _ensure_schema(connection)
            yield connection
        except WorktreeFailure:
            raise
        except Exception:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None
        finally:
            if connection is not None:
                connection.close()


def prepare_worktree_operation(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    state_root: Path,
    run_id: str,
    workflow_id: str,
    operation_identity_digest: str,
    arguments: dict[str, Any],
) -> dict[str, object]:
    try:
        canonical_workspace, repository_root, operation_identity_digest = _validated_repository(
            workspace_root, allowed_roots, operation_identity_digest
        )
        worktree_path = _canonical_worktree_path(arguments.get("worktree_path"), allowed_roots)
        branch_ref = _validated_branch_ref(arguments.get("branch_ref"), cwd=repository_root)
        base_ref = _validated_base_ref(arguments.get("base_ref"), cwd=repository_root)
        if _path_key(worktree_path) == _path_key(repository_root):
            raise WorktreeFailure("worktree_path_conflict", "blocked")
        repository_common_dir = _common_dir(repository_root)
        request_digest = _request_digest(
            operation_identity_digest=operation_identity_digest,
            repository_common_dir=repository_common_dir,
            worktree_path=worktree_path,
            branch_ref=branch_ref,
            base_ref=base_ref,
        )
        store = WorktreeClaimStore(state_root)
        previous = store.find_run(run_id)
        if previous is not None:
            if previous.state == "unknown":
                raise WorktreeFailure("worktree_claim_unknown", "unknown")
            if (
                previous.workflow_id != workflow_id
                or previous.request_digest != request_digest
                or _path_key(previous.repository_common_dir) != _path_key(repository_common_dir)
                or _path_key(previous.worktree_path) != _path_key(worktree_path)
                or os.path.normcase(previous.branch_ref) != os.path.normcase(branch_ref)
                or previous.base_ref != base_ref
            ):
                raise WorktreeFailure("worktree_claim_conflict", "blocked")
        entries = _list_worktrees(repository_root)
        _preflight_worktree(
            entries,
            repository_common_dir=repository_common_dir,
            worktree_path=worktree_path,
            branch_ref=branch_ref,
            repository_root=repository_root,
            allowed_roots=allowed_roots,
        )
        branch_head = _read_local_ref(branch_ref, cwd=repository_root)
        if previous is not None:
            if previous.base_oid == "":
                resolved_base_oid = _resolve_commit_ref(base_ref, cwd=repository_root)
                claim = store.bind_admission_base_oid(
                    run_id=run_id,
                    workflow_id=workflow_id,
                    request_digest=request_digest,
                    base_oid=resolved_base_oid,
                )
            else:
                claim = previous
        else:
            base_oid = _resolve_commit_ref(base_ref, cwd=repository_root)
            claim = store.claim(
                run_id=run_id,
                workflow_id=workflow_id,
                repository_common_dir=repository_common_dir,
                worktree_path=worktree_path,
                branch_ref=branch_ref,
                base_ref=base_ref,
                base_oid=base_oid,
                request_digest=request_digest,
            )
        prepared: dict[str, object] = {
            "version": 1,
            "ok": True,
            "status": "prepared",
            "operation": "prepare_worktree",
            "operation_identity_digest": operation_identity_digest,
            "workspace_digest": _workspace_digest(canonical_workspace),
            "arguments_sha256": sha256_json(arguments),
            "repository_common_dir": claim.repository_common_dir,
            "worktree_path": claim.worktree_path,
            "branch_ref": claim.branch_ref,
            "base_ref": claim.base_ref,
            "base_oid": claim.base_oid,
            "branch_existed": branch_head is not None,
            "branch_head": branch_head,
            "request_digest": claim.request_digest,
            "error": None,
        }
        prepared["prepared_digest"] = _prepared_digest(prepared)
        return prepared
    except WorktreeFailure as error:
        return _failure(error.reason, error.status)
    except _CommitPrimitiveFailure as error:
        return _failure(error.reason)
    except Exception:
        return _failure("worktree_state_unavailable", "unknown")


def apply_prepared_worktree_operation(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    state_root: Path,
    run_id: str,
    workflow_id: str,
    operation_identity_digest: str,
    arguments: dict[str, Any],
) -> dict[str, object]:
    store: WorktreeClaimStore | None = None
    claim: WorktreeClaim | None = None
    git_side_effect_started = False
    try:
        canonical_workspace, repository_root, operation_identity_digest = _validated_repository(
            workspace_root, allowed_roots, operation_identity_digest
        )
        worktree_path = _canonical_worktree_path(arguments.get("worktree_path"), allowed_roots)
        branch_ref = _validated_branch_ref(arguments.get("branch_ref"), cwd=repository_root)
        base_ref = _validated_base_ref(arguments.get("base_ref"), cwd=repository_root)
        value = _validate_prepared(
            prepared,
            operation_identity_digest=operation_identity_digest,
            workspace_digest=_workspace_digest(canonical_workspace),
            arguments_sha256=sha256_json(arguments),
            repository_common_dir=_common_dir(repository_root),
            worktree_path=worktree_path,
            branch_ref=branch_ref,
            base_ref=base_ref,
        )
        request_digest = str(value["request_digest"])
        store = WorktreeClaimStore(state_root)
        claim = store.verify_claim(
            run_id=run_id,
            workflow_id=workflow_id,
            request_digest=request_digest,
        )
        if (
            _path_key(claim.repository_common_dir) != _path_key(str(value["repository_common_dir"]))
            or _path_key(claim.worktree_path) != _path_key(worktree_path)
            or os.path.normcase(claim.branch_ref) != os.path.normcase(branch_ref)
            or claim.base_oid != value["base_oid"]
        ):
            raise WorktreeFailure("worktree_claim_unknown", "blocked")

        entries = _list_worktrees(repository_root)
        target_entry = _entry_at_path(entries, worktree_path)
        if target_entry is not None:
            if target_entry.branch_ref != branch_ref or target_entry.head_oid is None:
                raise WorktreeFailure("worktree_path_conflict", "blocked")
            actual_head = _verify_registered_worktree(
                target_entry,
                repository_common_dir=str(value["repository_common_dir"]),
                worktree_path=worktree_path,
                branch_ref=branch_ref,
                allowed_roots=allowed_roots,
            )
            expected_head = (
                str(value["branch_head"])
                if value["branch_existed"] is True
                else str(value["base_oid"])
            )
            if actual_head != expected_head:
                raise WorktreeFailure("worktree_branch_changed", "blocked")
            store.mark_prepared(
                run_id=run_id,
                workflow_id=workflow_id,
                request_digest=request_digest,
                head_oid=actual_head,
            )
            return _success(value, "reused", actual_head)
        if any(entry.branch_ref == branch_ref for entry in entries):
            raise WorktreeFailure("worktree_branch_conflict", "blocked")

        current_branch_oid = _read_local_ref(branch_ref, cwd=repository_root)
        if value["branch_existed"] is True:
            if current_branch_oid != value["branch_head"]:
                raise WorktreeFailure("worktree_branch_changed", "blocked")
            branch_name = branch_ref.removeprefix("refs/heads/")
            command = ["worktree", "add", "--", worktree_path, branch_name]
        else:
            if current_branch_oid is not None:
                raise WorktreeFailure("worktree_branch_conflict", "blocked")
            branch_name = branch_ref.removeprefix("refs/heads/")
            command = [
                "worktree",
                "add",
                "-b",
                branch_name,
                "--",
                worktree_path,
                str(value["base_oid"]),
            ]
        _ensure_target_path_available(worktree_path)
        store.mark_applying(
            run_id=run_id,
            workflow_id=workflow_id,
            request_digest=request_digest,
        )
        git_side_effect_started = True
        output = _git_run(command, cwd=repository_root, output_limit=MAX_GIT_OUTPUT_BYTES)
        entries_after = _list_worktrees(repository_root)
        target_after = _entry_at_path(entries_after, worktree_path)
        if target_after is not None and target_after.branch_ref == branch_ref:
            actual_head = _verify_registered_worktree(
                target_after,
                repository_common_dir=str(value["repository_common_dir"]),
                worktree_path=worktree_path,
                branch_ref=branch_ref,
                allowed_roots=allowed_roots,
            )
            expected_head = (
                str(value["branch_head"])
                if value["branch_existed"] is True
                else str(value["base_oid"])
            )
            if actual_head != expected_head:
                raise WorktreeFailure("worktree_branch_changed", "blocked")
            status = "prepared" if output.returncode == 0 and not output.timed_out else "reused"
            store.mark_prepared(
                run_id=run_id,
                workflow_id=workflow_id,
                request_digest=request_digest,
                head_oid=actual_head,
            )
            return _success(value, status, actual_head)
        if output.timed_out or output.truncated or output.launch_failed:
            raise WorktreeFailure("worktree_state_unavailable", "unknown")
        raise WorktreeFailure("worktree_creation_failed", "blocked")
    except WorktreeFailure as error:
        if (
            claim is not None
            and store is not None
            and (error.status == "unknown" or git_side_effect_started)
        ):
            _mark_claim_unknown(store, claim)
        return _apply_failure(error.reason, error.status, prepared)
    except _CommitPrimitiveFailure as error:
        if claim is not None and store is not None:
            _mark_claim_unknown(store, claim)
        return _apply_failure(error.reason, "unknown", prepared)
    except Exception:
        if claim is not None and store is not None:
            _mark_claim_unknown(store, claim)
        return _apply_failure("worktree_state_unavailable", "unknown", prepared)


def release_worktree_claims_after_terminal(
    state_root: Path,
    terminal_identity: tuple[str, str] | None,
) -> bool:
    try:
        return WorktreeClaimStore(state_root).release_terminal_verified(terminal_identity)
    except Exception:
        return False


def _mark_claim_unknown(store: WorktreeClaimStore, claim: WorktreeClaim) -> None:
    try:
        store.mark_unknown(
            run_id=claim.run_id,
            workflow_id=claim.workflow_id,
            request_digest=claim.request_digest,
        )
    except Exception:
        pass


@dataclass(frozen=True, slots=True)
class _WorktreeEntry:
    path: str
    head_oid: str | None
    branch_ref: str | None
    prunable: bool


def _validated_repository(
    workspace_root: str,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
) -> tuple[str, str, str]:
    if (
        type(operation_identity_digest) is not str
        or _SHA256.fullmatch(operation_identity_digest) is None
    ):
        raise WorktreeFailure("operation_identity_invalid")
    try:
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
    except _CommitPrimitiveFailure as error:
        raise WorktreeFailure(error.reason) from None
    return canonical_workspace, repository_root, operation_identity_digest


def _canonical_worktree_path(value: object, allowed_roots: tuple[str, ...]) -> str:
    if type(value) is not str or not value or "\x00" in value or len(value) > 32768:
        raise WorktreeFailure("worktree_path_invalid")
    candidate = Path(value)
    if not candidate.is_absolute() or ".." in candidate.parts or candidate.name in {"", ".", ".."}:
        raise WorktreeFailure("worktree_path_invalid")
    if _is_symlink_or_junction(candidate):
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    try:
        parent = candidate.parent.resolve(strict=True)
        if not parent.is_dir():
            raise WorktreeFailure("worktree_path_invalid")
        from ..paths import AllowedPathPolicy

        canonical_parent = Path(AllowedPathPolicy(allowed_roots).validate_cwd(os.fspath(parent)))
        target = canonical_parent / candidate.name
        if target.exists():
            if not target.is_dir():
                raise WorktreeFailure("worktree_path_conflict", "blocked")
            target = target.resolve(strict=True)
            AllowedPathPolicy(allowed_roots).validate_cwd(os.fspath(target))
        else:
            target = target.resolve(strict=False)
        return os.fspath(target)
    except WorktreeFailure:
        raise
    except Exception:
        raise WorktreeFailure("worktree_path_invalid") from None


def _validated_branch_ref(value: object, *, cwd: str) -> str:
    try:
        return _validate_ref(value, cwd=cwd)
    except _CommitPrimitiveFailure:
        raise WorktreeFailure("worktree_branch_invalid") from None


def _validated_base_ref(value: object, *, cwd: str) -> str:
    if type(value) is not str or not value.startswith("refs/remotes/") or "\x00" in value:
        raise WorktreeFailure("worktree_base_ref_invalid")
    check = _git_run(["check-ref-format", value], cwd=cwd, output_limit=128)
    if check.timed_out or check.truncated or check.launch_failed:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if check.returncode != 0:
        raise WorktreeFailure("worktree_base_ref_invalid")
    return value


def _common_dir(repository_root: str) -> str:
    output = _git_run(["rev-parse", "--git-common-dir"], cwd=repository_root, output_limit=4096)
    if output.timed_out or output.truncated or output.launch_failed or output.returncode != 0:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    value = _single_line(output.stdout)
    path = Path(value)
    if not path.is_absolute():
        path = Path(repository_root) / path
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError
        return os.fspath(resolved)
    except Exception:
        raise WorktreeFailure("worktree_state_unavailable", "unknown") from None


def _resolve_commit_ref(ref: str, *, cwd: str) -> str:
    output = _git_run(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=cwd,
        output_limit=128,
    )
    if output.timed_out or output.truncated or output.launch_failed:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if output.returncode != 0:
        raise WorktreeFailure("worktree_base_unavailable")
    oid = _single_line(output.stdout).lower()
    if _OID.fullmatch(oid) is None:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    kind = _git_run(["cat-file", "-t", oid], cwd=cwd, output_limit=128)
    if kind.timed_out or kind.truncated or kind.launch_failed or kind.returncode != 0:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if kind.stdout.strip() != b"commit":
        raise WorktreeFailure("worktree_base_unavailable")
    return oid


def _read_local_ref(branch_ref: str, *, cwd: str) -> str | None:
    output = _git_run(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{branch_ref}^{{commit}}"],
        cwd=cwd,
        output_limit=128,
    )
    if output.timed_out or output.truncated or output.launch_failed:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if output.returncode == 1 and output.stdout == b"":
        return None
    if output.returncode != 0:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    oid = _single_line(output.stdout).lower()
    if _OID.fullmatch(oid) is None:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    return oid


def _read_head(*, cwd: str) -> str:
    output = _git_run(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}"],
        cwd=cwd,
        output_limit=128,
    )
    if output.timed_out or output.truncated or output.launch_failed or output.returncode != 0:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    oid = _single_line(output.stdout).lower()
    if _OID.fullmatch(oid) is None:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    return oid


def _list_worktrees(repository_root: str) -> tuple[_WorktreeEntry, ...]:
    output = _git_run(
        ["worktree", "list", "--porcelain", "-z"],
        cwd=repository_root,
        output_limit=MAX_GIT_OUTPUT_BYTES,
    )
    if output.timed_out or output.truncated or output.launch_failed or output.returncode != 0:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if output.stdout and not output.stdout.endswith(b"\x00"):
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    entries: list[_WorktreeEntry] = []
    current: dict[str, str | None] = {}
    for raw in output.stdout.split(b"\x00"):
        if not raw:
            if current:
                entries.append(_entry_from_fields(current))
                current = {}
            continue
        try:
            token = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise WorktreeFailure("worktree_state_unavailable", "unknown") from None
        key, separator, value = token.partition(" ")
        if key == "worktree" and separator and value:
            if "path" in current:
                entries.append(_entry_from_fields(current))
                current = {}
            current["path"] = value
        elif key == "HEAD" and separator:
            current["head"] = value
        elif key == "branch" and separator:
            current["branch"] = value
        elif key == "detached":
            current["branch"] = None
        elif key == "bare":
            current["branch"] = None
        elif key in {"locked", "prunable"}:
            if key == "prunable":
                current["prunable"] = "true"
            continue
    if current:
        entries.append(_entry_from_fields(current))
    return tuple(entries)


def _entry_from_fields(fields: dict[str, str | None]) -> _WorktreeEntry:
    path = fields.get("path")
    head_oid = fields.get("head")
    branch_ref = fields.get("branch")
    prunable = fields.get("prunable") is not None
    if (
        type(path) is not str
        or not path
        or (head_oid is not None and _OID.fullmatch(head_oid) is None)
        or (branch_ref is not None and not branch_ref.startswith("refs/heads/"))
    ):
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    return _WorktreeEntry(path, head_oid, branch_ref, prunable)


def _preflight_worktree(
    entries: tuple[_WorktreeEntry, ...],
    *,
    repository_common_dir: str,
    worktree_path: str,
    branch_ref: str,
    repository_root: str,
    allowed_roots: tuple[str, ...],
) -> None:
    target = _entry_at_path(entries, worktree_path)
    if target is not None:
        if target.branch_ref != branch_ref or target.head_oid is None:
            raise WorktreeFailure("worktree_path_conflict", "blocked")
        _verify_registered_worktree(
            target,
            repository_common_dir=repository_common_dir,
            worktree_path=worktree_path,
            branch_ref=branch_ref,
            allowed_roots=allowed_roots,
        )
    other = next(
        (entry for entry in entries if entry.branch_ref == branch_ref and entry != target), None
    )
    if other is not None:
        raise WorktreeFailure("worktree_branch_conflict", "blocked")
    if target is None:
        _ensure_target_path_available(worktree_path)
        if _read_local_ref(branch_ref, cwd=repository_root) is not None:
            # Attach an existing branch only after confirming it is not checked out elsewhere.
            return


def _verify_registered_worktree(
    entry: _WorktreeEntry,
    *,
    repository_common_dir: str,
    worktree_path: str,
    branch_ref: str,
    allowed_roots: tuple[str, ...],
) -> str:
    path = Path(entry.path)
    if entry.prunable or _is_symlink_or_junction(path) or not path.is_dir():
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    try:
        from ..paths import AllowedPathPolicy

        canonical_cwd = AllowedPathPolicy(allowed_roots).validate_cwd(entry.path)
    except Exception:
        raise WorktreeFailure("worktree_path_conflict", "blocked") from None
    if _path_key(canonical_cwd) != _path_key(worktree_path):
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    root_result = _git_run(["rev-parse", "--show-toplevel"], cwd=canonical_cwd, output_limit=4096)
    if root_result.timed_out or root_result.truncated or root_result.launch_failed:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if root_result.returncode != 0:
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    try:
        actual_root = Path(_single_line(root_result.stdout)).resolve(strict=True)
    except Exception:
        raise WorktreeFailure("worktree_state_unavailable", "unknown") from None
    if _path_key(os.fspath(actual_root)) != _path_key(worktree_path):
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    actual_common_dir = _common_dir(os.fspath(actual_root))
    if _path_key(actual_common_dir) != _path_key(repository_common_dir):
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    branch_result = _git_run(
        ["symbolic-ref", "--quiet", "HEAD"], cwd=os.fspath(actual_root), output_limit=4096
    )
    if branch_result.timed_out or branch_result.truncated or branch_result.launch_failed:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    if branch_result.returncode != 0:
        raise WorktreeFailure("worktree_branch_conflict", "blocked")
    actual_branch = _single_line(branch_result.stdout)
    if actual_branch != branch_ref or actual_branch != entry.branch_ref:
        raise WorktreeFailure("worktree_branch_conflict", "blocked")
    head = _read_head(cwd=os.fspath(actual_root))
    branch_head = _read_local_ref(branch_ref, cwd=os.fspath(actual_root))
    if head != entry.head_oid or branch_head != head:
        raise WorktreeFailure("worktree_branch_changed", "blocked")
    return head


def _ensure_target_path_available(worktree_path: str) -> None:
    path = Path(worktree_path)
    if not path.exists():
        if _is_symlink_or_junction(path):
            raise WorktreeFailure("worktree_path_conflict", "blocked")
        return
    if not path.is_dir():
        raise WorktreeFailure("worktree_path_conflict", "blocked")
    try:
        if any(path.iterdir()):
            raise WorktreeFailure("worktree_path_conflict", "blocked")
    except WorktreeFailure:
        raise
    except Exception:
        raise WorktreeFailure("worktree_path_conflict", "blocked") from None


def _entry_at_path(
    entries: tuple[_WorktreeEntry, ...], worktree_path: str
) -> _WorktreeEntry | None:
    wanted = _path_key(worktree_path)
    matches = [entry for entry in entries if _path_key(entry.path) == wanted]
    if len(matches) > 1:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    return None if not matches else matches[0]


def _request_digest(
    *,
    operation_identity_digest: str,
    repository_common_dir: str,
    worktree_path: str,
    branch_ref: str,
    base_ref: str,
) -> str:
    return sha256_json(
        {
            "domain": _REQUEST_DOMAIN,
            "operation_identity_digest": operation_identity_digest,
            "repository_common_dir": _path_key(repository_common_dir),
            "worktree_path": _path_key(worktree_path),
            "branch_ref": os.path.normcase(branch_ref),
            "base_ref": base_ref,
        }
    )


def _prepared_digest(value: dict[str, object]) -> str:
    return sha256_json(
        {
            "domain": _PREPARED_DOMAIN,
            "prepared": {key: item for key, item in value.items() if key != "prepared_digest"},
        }
    )


def _validate_prepared(
    value: object,
    *,
    operation_identity_digest: str,
    workspace_digest: str,
    arguments_sha256: str,
    repository_common_dir: str,
    worktree_path: str,
    branch_ref: str,
    base_ref: str,
) -> dict[str, Any]:
    keys = {
        "version",
        "ok",
        "status",
        "operation",
        "operation_identity_digest",
        "workspace_digest",
        "arguments_sha256",
        "repository_common_dir",
        "worktree_path",
        "branch_ref",
        "base_ref",
        "base_oid",
        "branch_existed",
        "branch_head",
        "request_digest",
        "prepared_digest",
        "error",
    }
    if (
        type(value) is not dict
        or set(value) != keys
        or value.get("version") != 1
        or value.get("ok") is not True
        or value.get("status") != "prepared"
        or value.get("operation") != "prepare_worktree"
        or value.get("operation_identity_digest") != operation_identity_digest
        or value.get("workspace_digest") != workspace_digest
        or value.get("arguments_sha256") != arguments_sha256
        or _path_key(str(value.get("repository_common_dir"))) != _path_key(repository_common_dir)
        or _path_key(str(value.get("worktree_path"))) != _path_key(worktree_path)
        or value.get("branch_ref") != branch_ref
        or value.get("base_ref") != base_ref
        or not _valid_oid(value.get("base_oid"))
        or type(value.get("branch_existed")) is not bool
        or (value.get("branch_head") is not None and not _valid_oid(value.get("branch_head")))
        or (value.get("branch_existed") is True) != (value.get("branch_head") is not None)
        or not _valid_digest(value.get("request_digest"))
        or not _valid_digest(value.get("prepared_digest"))
        or value.get("error") is not None
        or value.get("prepared_digest") != _prepared_digest(value)
    ):
        raise WorktreeFailure("prepared_invalid", "unknown")
    return value


def _success(prepared: dict[str, Any], status: str, head_oid: str) -> dict[str, object]:
    if not _valid_oid(head_oid):
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    return {
        "version": 1,
        "ok": True,
        "status": status,
        "operation": "prepare_worktree",
        "operation_identity_digest": prepared["operation_identity_digest"],
        "prepared_digest": prepared["prepared_digest"],
        "worktree_path": prepared["worktree_path"],
        "branch_ref": prepared["branch_ref"],
        "base_ref": prepared["base_ref"],
        "head": head_oid,
        "error": None,
    }


def _failure(reason: str, status: str = "precondition_failed") -> dict[str, object]:
    return {"version": 1, "ok": False, "status": status, "error": reason}


def _apply_failure(reason: str, status: str, prepared: object) -> dict[str, object]:
    if type(prepared) is dict and _valid_digest(prepared.get("prepared_digest")):
        return {
            "version": 1,
            "ok": False,
            "status": status,
            "error": reason,
            "operation": "prepare_worktree",
            "operation_identity_digest": prepared.get("operation_identity_digest"),
            "prepared_digest": prepared["prepared_digest"],
        }
    return _failure(reason, status)


def _claim_from_row(row: sqlite3.Row | tuple[Any, ...]) -> WorktreeClaim:
    return WorktreeClaim(
        run_id=row[0],
        workflow_id=row[1],
        repository_common_dir=row[2],
        worktree_path=row[3],
        branch_ref=row[4],
        base_ref=row[5],
        base_oid=row[6],
        request_digest=row[7],
        state=row[8],
        head_oid=row[9],
    )


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version == 0:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if tables:
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
        connection.execute(
            """CREATE TABLE worktree_claims (
                   run_id TEXT PRIMARY KEY,
                   workflow_id TEXT NOT NULL,
                   repository_common_dir TEXT NOT NULL,
                   repository_key TEXT NOT NULL,
                   worktree_path TEXT NOT NULL,
                   worktree_path_key TEXT NOT NULL UNIQUE,
                   branch_ref TEXT NOT NULL,
                   branch_key TEXT NOT NULL,
                   base_ref TEXT NOT NULL,
                   base_oid TEXT NOT NULL,
                   request_digest TEXT NOT NULL,
                   state TEXT NOT NULL CHECK (
                       state IN ('claimed', 'applying', 'prepared', 'unknown')
                   ),
                   head_oid TEXT,
                   created_ms INTEGER NOT NULL,
                   updated_ms INTEGER NOT NULL,
                   UNIQUE (repository_key, branch_key)
               )"""
        )
        connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    elif version == 1:
        connection.execute(
            """CREATE TABLE worktree_claims_v2 (
                   run_id TEXT PRIMARY KEY,
                   workflow_id TEXT NOT NULL,
                   repository_common_dir TEXT NOT NULL,
                   repository_key TEXT NOT NULL,
                   worktree_path TEXT NOT NULL,
                   worktree_path_key TEXT NOT NULL UNIQUE,
                   branch_ref TEXT NOT NULL,
                   branch_key TEXT NOT NULL,
                   base_ref TEXT NOT NULL,
                   base_oid TEXT NOT NULL,
                   request_digest TEXT NOT NULL,
                   state TEXT NOT NULL CHECK (
                       state IN ('claimed', 'applying', 'prepared', 'unknown')
                   ),
                   head_oid TEXT,
                   created_ms INTEGER NOT NULL,
                   updated_ms INTEGER NOT NULL,
                   UNIQUE (repository_key, branch_key)
               )"""
        )
        connection.execute(
            """INSERT INTO worktree_claims_v2 (
                   run_id, workflow_id, repository_common_dir, repository_key,
                   worktree_path, worktree_path_key, branch_ref, branch_key,
                   base_ref, base_oid, request_digest, state, head_oid,
                   created_ms, updated_ms
               ) SELECT run_id, workflow_id, repository_common_dir, repository_key,
                        worktree_path, worktree_path_key, branch_ref, branch_key,
                        base_ref, base_oid, request_digest, state, head_oid,
                        created_ms, updated_ms
                 FROM worktree_claims"""
        )
        connection.execute("DROP TABLE worktree_claims")
        connection.execute("ALTER TABLE worktree_claims_v2 RENAME TO worktree_claims")
        connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    elif version != _SCHEMA_VERSION:
        raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
    _verify_schema(connection)
    connection.commit()


def _verify_schema(connection: sqlite3.Connection) -> None:
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(worktree_claims)"))
        expected = (
            "run_id",
            "workflow_id",
            "repository_common_dir",
            "repository_key",
            "worktree_path",
            "worktree_path_key",
            "branch_ref",
            "branch_key",
            "base_ref",
            "base_oid",
            "request_digest",
            "state",
            "head_oid",
            "created_ms",
            "updated_ms",
        )
        indexes = connection.execute("PRAGMA index_list(worktree_claims)").fetchall()
        table_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'worktree_claims'"
        ).fetchone()
        table_sql = "" if table_sql_row is None else "".join(str(table_sql_row[0]).lower().split())
        unique_sets: set[tuple[str, ...]] = set()
        for index in indexes:
            if index[2] == 1:
                name = str(index[1]).replace("'", "''")
                index_columns = tuple(
                    row[2] for row in connection.execute(f"PRAGMA index_info('{name}')").fetchall()
                )
                unique_sets.add(index_columns)
        if (
            version != _SCHEMA_VERSION
            or columns != expected
            or "'applying'" not in table_sql
            or "'unknown'" not in table_sql
            or ("repository_key", "branch_key") not in unique_sets
            or ("worktree_path_key",) not in unique_sets
            or ("run_id",) not in unique_sets
        ):
            raise WorktreeFailure("worktree_claim_store_unavailable", "unknown")
    except WorktreeFailure:
        raise
    except Exception:
        raise WorktreeFailure("worktree_claim_store_unavailable", "unknown") from None


def _single_line(raw: bytes) -> str:
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    else:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    try:
        value = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise WorktreeFailure("worktree_state_unavailable", "unknown") from None
    if not value or "\r" in value or "\n" in value:
        raise WorktreeFailure("worktree_state_unavailable", "unknown")
    return value


def _path_key(value: str) -> str:
    return os.path.normcase(os.path.normpath(value))


def _paths_overlap(first: str, second: str) -> bool:
    first_path = Path(_path_key(first))
    second_path = Path(_path_key(second))
    try:
        return (
            first_path == second_path
            or first_path.is_relative_to(second_path)
            or second_path.is_relative_to(first_path)
        )
    except ValueError:
        return False


def _valid_oid(value: object) -> bool:
    return type(value) is str and _OID.fullmatch(value) is not None


def _valid_digest(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _workspace_digest(canonical_workspace: str) -> str:
    return hashlib.sha256(
        b"codexbridge.workflow.git-workspace.v1\0" + os.fsencode(canonical_workspace)
    ).hexdigest()


__all__ = [
    "WorktreeClaimStore",
    "WorktreeFailure",
    "apply_prepared_worktree_operation",
    "prepare_worktree_operation",
    "release_worktree_claims_after_terminal",
]
