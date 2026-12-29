"""Explicit cleanup for merged, dedicated Workflow worktrees."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..git_tools import _GitOutput
from .git_commit import _CommitPrimitiveFailure, _workspace_and_repo
from .git_commit import _run as _git_run
from .git_worktree import (
    WorktreeClaimStore,
    WorktreeFailure,
    _common_dir,
    _entry_at_path,
    _list_worktrees,
    _path_key,
    _read_local_ref,
    _verify_registered_worktree,
)
from .service import (
    _find_request_lifecycle_by_run_id,
    _inspect_run,
    _RequestRow,
    _RunInspection,
    _strict_json,
    _verified_terminal_evidence_identity,
)
from .strict_reader_gate import verify_strict_reserved_readonly
from .strict_variables import _is_symlink_or_junction
from .worktree_admission import (
    WorktreeAdmissionV1,
    prepare_worktree_admission,
)

_RUN_DIRECTORY = re.compile(r"run-[0-9a-f]{32}\Z", re.ASCII)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_OID_IN_TEXT = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{40}|[0-9a-f]{64})(?![0-9a-f])", re.ASCII)
_TERMINAL_STATES = frozenset({"succeeded", "failed", "interrupted", "timed_out", "failed_to_start"})
_REGENERABLE_DIRECTORIES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"})
_GIT_DIAGNOSTIC_LIMIT = 1024
_BEARER_SECRET = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@")
_NAMED_SECRET = re.compile(
    r"(?i)\b(authorization|token|password|secret|api[_-]?key|pat)\b(\s*[:=]\s*)[^\s,;]+"
)
_KNOWN_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b"
)


@dataclass(frozen=True, slots=True)
class RunEvidence:
    """Run binding and terminal output needed by the cleanup decision."""

    task_id: int
    run_id: str
    workflow_id: str | None
    worktree_path: str | None
    branch_ref: str | None
    repository_common_dir: str | None
    status: str
    terminal_verified: bool
    binding_verified: bool
    worktree_preparation_verified: bool
    result_workspace_path: str | None
    result_worktree_path: str | None
    result_branch_ref: str | None
    verdict: str | None
    base_commit: str | None
    implementation_commit: str | None


@dataclass(frozen=True, slots=True)
class _Evaluation:
    public: dict[str, object]
    evidence: RunEvidence | None = None
    force_required: bool = False
    target_commit: str | None = None
    integration_merge: str | None = None
    orphan_empty_directory: bool = False


class CleanupFailure(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class WorktreeCleanup:
    """Plan and optionally perform native Git worktree removal."""

    def __init__(
        self,
        repo_root: Path,
        state_root: Path,
        integration_ref: str = "origin/dev",
        *,
        evidence_loader: Callable[[int], Sequence[RunEvidence]] | None = None,
    ) -> None:
        try:
            canonical_workspace, canonical_repo = _workspace_and_repo(
                os.fspath(repo_root), (os.fspath(repo_root),)
            )
            if _path_key(canonical_workspace) != _path_key(canonical_repo):
                raise CleanupFailure("repository_root_mismatch")
            self.repo_root = Path(canonical_repo)
            self.repository_common_dir = _common_dir(canonical_repo)
            self.state_root = Path(state_root).resolve(strict=True)
            if not self.state_root.is_dir() or _is_symlink_or_junction(self.state_root):
                raise CleanupFailure("state_root_unavailable")
            self.integration_ref = integration_ref
            self._evidence_loader = evidence_loader or self._load_run_evidence
        except CleanupFailure:
            raise
        except (_CommitPrimitiveFailure, OSError, ValueError):
            raise CleanupFailure("repository_or_state_root_unavailable") from None

    def cleanup_task(self, task_id: int, *, apply: bool) -> dict[str, object]:
        initial = self._evaluate(task_id)
        if initial.public["status"] != "candidate" or not apply:
            return initial.public

        evidence = initial.evidence
        if evidence is None or evidence.worktree_path is None or evidence.branch_ref is None:
            return self._retained(task_id, "run_binding_unverified")

        claims = WorktreeClaimStore(self.state_root)
        try:
            with claims.cleanup_guard(
                repository_common_dir=evidence.repository_common_dir or self.repository_common_dir,
                worktree_path=evidence.worktree_path,
                branch_ref=evidence.branch_ref,
            ):
                fresh = self._evaluate(task_id)
                if fresh.public["status"] != "candidate" or not self._same_candidate(
                    initial, fresh
                ):
                    return self._retained(task_id, "revalidation_changed")
                if fresh.orphan_empty_directory:
                    return self._remove_empty_unregistered_directory(
                        task_id,
                        fresh,
                        warning="git_worktree_registration_already_missing",
                    )
                command = ["worktree", "remove"]
                if fresh.force_required:
                    command.append("--force")
                command.extend(["--", evidence.worktree_path])
                result = _git_run(command, cwd=os.fspath(self.repo_root), output_limit=4096)
                if (
                    result.timed_out
                    or result.truncated
                    or result.launch_failed
                    or result.returncode != 0
                ):
                    return self._resolve_failed_remove(
                        task_id,
                        fresh,
                        result,
                    )
                entries = _list_worktrees(os.fspath(self.repo_root))
                if _entry_at_path(entries, evidence.worktree_path) is not None:
                    return self._retained(task_id, "worktree_removal_unverified", evidence=evidence)
                if Path(evidence.worktree_path).exists() or _is_symlink_or_junction(
                    Path(evidence.worktree_path)
                ):
                    return self._retained(task_id, "worktree_removal_unverified", evidence=evidence)
                branch_head = _read_local_ref(evidence.branch_ref, cwd=os.fspath(self.repo_root))
                if branch_head != fresh.public.get("implementation_commit"):
                    return self._retained(
                        task_id, "branch_changed_after_removal", evidence=evidence
                    )
                return {
                    **fresh.public,
                    "status": "removed",
                    "reason": "removed",
                    "force_used": fresh.force_required,
                }
        except WorktreeFailure as error:
            reason = {
                "worktree_claim_present": "claim_present",
                "worktree_claim_store_unavailable": "claim_store_unavailable",
            }.get(error.reason, "worktree_state_unavailable")
            return self._retained(task_id, reason, evidence=evidence)

    def _evaluate(self, task_id: int) -> _Evaluation:
        evidence_rows = tuple(self._evidence_loader(task_id))
        expected_path = self._expected_worktree_path(task_id)
        expected_ref: str | None = None
        matching = tuple(
            item
            for item in evidence_rows
            if item.task_id == task_id
            and item.worktree_path is not None
            and _path_key(item.worktree_path) == _path_key(os.fspath(expected_path))
        )
        if not matching:
            return _Evaluation(self._retained(task_id, "run_evidence_missing"))

        if any(
            not item.terminal_verified or item.status not in _TERMINAL_STATES for item in matching
        ):
            return _Evaluation(
                self._retained(task_id, "run_active_or_unknown", evidence=matching[0])
            )

        valid_bindings = tuple(item for item in matching if item.binding_verified)
        if not valid_bindings:
            return _Evaluation(
                self._retained(task_id, "run_binding_unverified", evidence=matching[0])
            )
        successful = tuple(
            item for item in valid_bindings if item.terminal_verified and item.status == "succeeded"
        )
        if not successful:
            return _Evaluation(
                self._retained(task_id, "run_not_successful", evidence=valid_bindings[0])
            )
        aligned = tuple(
            item
            for item in successful
            if item.worktree_preparation_verified
            and item.worktree_path is not None
            and item.branch_ref is not None
            and item.result_workspace_path is not None
            and item.result_worktree_path is not None
            and item.result_branch_ref == item.branch_ref
            and _path_key(item.result_workspace_path) == _path_key(item.worktree_path)
            and _path_key(item.result_worktree_path) == _path_key(item.worktree_path)
        )
        if not aligned:
            return _Evaluation(
                self._retained(task_id, "run_path_branch_mismatch", evidence=successful[0])
            )
        successful = aligned
        base_only = next(
            (
                item
                for item in successful
                if item.base_commit is not None
                and item.implementation_commit is not None
                and item.base_commit == item.implementation_commit
            ),
            None,
        )
        if base_only is not None:
            return _Evaluation(
                self._retained(task_id, "implementation_commit_is_base", evidence=base_only)
            )
        passed = tuple(item for item in successful if item.verdict == "PASS")
        if not passed:
            return _Evaluation(self._retained(task_id, "run_not_passed", evidence=successful[0]))

        implementation_rows = tuple(
            item for item in passed if item.implementation_commit is not None
        )
        if not implementation_rows:
            return _Evaluation(
                self._retained(task_id, "implementation_commit_missing", evidence=passed[0])
            )
        try:
            self._check_managed_path(expected_path)
            entries = _list_worktrees(os.fspath(self.repo_root))
        except WorktreeFailure as error:
            reason = (
                "worktree_path_reparse_point"
                if error.reason == "worktree_path_conflict"
                else "worktree_state_unavailable"
            )
            return _Evaluation(self._retained(task_id, reason))

        try:
            entry = _entry_at_path(entries, os.fspath(expected_path))
        except WorktreeFailure:
            return _Evaluation(self._retained(task_id, "worktree_state_unavailable"))
        orphan_empty_directory = False
        if entry is None:
            try:
                orphan_empty_directory = self._is_empty_ordinary_directory(expected_path)
            except CleanupFailure as error:
                return _Evaluation(self._retained(task_id, error.reason))
            if not orphan_empty_directory:
                return _Evaluation(self._retained(task_id, "worktree_unregistered"))

        selected: RunEvidence | None = None
        for item in implementation_rows:
            if item.branch_ref is None or item.repository_common_dir is None:
                continue
            if _path_key(item.repository_common_dir) != _path_key(self.repository_common_dir):
                continue
            if expected_ref is not None and item.branch_ref != expected_ref:
                continue
            try:
                if entry is None:
                    candidate_head = _read_local_ref(item.branch_ref, cwd=os.fspath(self.repo_root))
                else:
                    candidate_head = _verify_registered_worktree(
                        entry,
                        repository_common_dir=self.repository_common_dir,
                        worktree_path=os.fspath(expected_path),
                        branch_ref=item.branch_ref,
                        allowed_roots=(os.fspath(self.repo_root),),
                    )
            except WorktreeFailure:
                continue
            if candidate_head == item.implementation_commit:
                selected = item
                expected_ref = item.branch_ref
                break
        if selected is None:
            if any(item.base_commit == item.implementation_commit for item in implementation_rows):
                return _Evaluation(self._retained(task_id, "implementation_commit_is_base"))
            return _Evaluation(self._retained(task_id, "implementation_head_mismatch"))
        if selected.base_commit == selected.implementation_commit:
            return _Evaluation(self._retained(task_id, "implementation_commit_is_base"))
        if selected.base_commit is None or selected.implementation_commit is None:
            return _Evaluation(self._retained(task_id, "implementation_commit_missing"))
        try:
            if not self._is_ancestor(selected.base_commit, selected.implementation_commit):
                return _Evaluation(
                    self._retained(task_id, "implementation_not_descended_from_base")
                )
            target_commit = self._resolve_integration_target()
        except CleanupFailure as error:
            return _Evaluation(self._retained(task_id, error.reason))
        try:
            integration_merge = self._find_integration_merge(
                selected.implementation_commit, target_commit
            )
        except CleanupFailure as error:
            return _Evaluation(self._retained(task_id, error.reason))
        if integration_merge is None:
            return _Evaluation(
                self._retained(task_id, "integration_evidence_missing", evidence=selected)
            )

        try:
            claim_store = WorktreeClaimStore(self.state_root)
            if claim_store.matching_cleanup_claims(
                repository_common_dir=self.repository_common_dir,
                worktree_path=os.fspath(expected_path),
                branch_ref=selected.branch_ref or "",
            ):
                return _Evaluation(self._retained(task_id, "claim_present", evidence=selected))
        except WorktreeFailure:
            return _Evaluation(
                self._retained(task_id, "claim_store_unavailable", evidence=selected)
            )

        if orphan_empty_directory:
            cache_present = False
        else:
            try:
                cache_present = self._check_worktree_inventory(expected_path)
            except CleanupFailure as error:
                return _Evaluation(self._retained(task_id, error.reason, evidence=selected))
        public = {
            "task_id": task_id,
            "status": "candidate",
            "reason": "ready",
            "run_id": selected.run_id,
            "workflow_id": selected.workflow_id,
            "worktree_path": os.fspath(expected_path),
            "branch_ref": selected.branch_ref,
            "implementation_commit": selected.implementation_commit,
            "integration_ref": self.integration_ref,
            "integration_commit": target_commit,
            "integration_merge": integration_merge,
            "force_used": cache_present,
        }
        return _Evaluation(
            public,
            selected,
            force_required=cache_present,
            target_commit=target_commit,
            integration_merge=integration_merge,
            orphan_empty_directory=orphan_empty_directory,
        )

    def _resolve_failed_remove(
        self,
        task_id: int,
        evaluation: _Evaluation,
        result: _GitOutput,
    ) -> dict[str, object]:
        evidence = evaluation.evidence
        if evidence is None or evidence.worktree_path is None or evidence.branch_ref is None:
            return {
                **self._retained(task_id, "worktree_remove_failed"),
                **self._git_diagnostic(result),
            }
        details = self._git_diagnostic(result)
        path = Path(evidence.worktree_path)
        try:
            entries = _list_worktrees(os.fspath(self.repo_root))
            registered = _entry_at_path(entries, evidence.worktree_path) is not None
            path_exists = os.path.lexists(os.fspath(path))
            is_reparse = _is_symlink_or_junction(path)
            branch_head = _read_local_ref(evidence.branch_ref, cwd=os.fspath(self.repo_root))
        except (OSError, WorktreeFailure):
            return {
                **evaluation.public,
                "status": "unknown",
                "reason": "post_remove_state_unavailable",
                **details,
            }

        expected_commit = evaluation.public.get("implementation_commit")
        if registered:
            if not path_exists or is_reparse or branch_head != expected_commit:
                return {
                    **evaluation.public,
                    "status": "unknown",
                    "reason": "post_remove_state_inconsistent",
                    **details,
                }
            return {
                **evaluation.public,
                "status": "retained",
                "reason": "worktree_remove_failed",
                **details,
            }

        if branch_head != expected_commit:
            return {
                **evaluation.public,
                "status": "partial_removed",
                "reason": "branch_changed_after_removal",
                **details,
            }
        if not path_exists:
            return {
                **evaluation.public,
                "status": "removed",
                "reason": "removed_after_git_failure",
                "warning": "git_reported_failure_after_worktree_disappeared",
                **details,
            }
        if is_reparse:
            return {
                **evaluation.public,
                "status": "partial_removed",
                "reason": "worktree_path_reparse_point",
                **details,
            }
        if not path.is_dir():
            return {
                **evaluation.public,
                "status": "partial_removed",
                "reason": "unregistered_path_remains",
                **details,
            }
        try:
            if not self._is_empty_ordinary_directory(path):
                return {
                    **evaluation.public,
                    "status": "partial_removed",
                    "reason": "unregistered_nonempty_directory_remains",
                    **details,
                }
        except CleanupFailure:
            return {
                **evaluation.public,
                "status": "unknown",
                "reason": "post_remove_state_unavailable",
                **details,
            }

        fresh = self._evaluate(task_id)
        if (
            fresh.public.get("status") != "candidate"
            or not fresh.orphan_empty_directory
            or not self._same_candidate(evaluation, fresh)
        ):
            return {
                **evaluation.public,
                "status": "partial_removed",
                "reason": "revalidation_changed",
                **details,
            }
        return self._remove_empty_unregistered_directory(
            task_id,
            fresh,
            warning="git_reported_failure_after_registration_disappeared",
            git_diagnostic=details,
        )

    def _remove_empty_unregistered_directory(
        self,
        task_id: int,
        evaluation: _Evaluation,
        *,
        warning: str,
        git_diagnostic: dict[str, object] | None = None,
    ) -> dict[str, object]:
        evidence = evaluation.evidence
        if evidence is None or evidence.worktree_path is None or evidence.branch_ref is None:
            result = self._retained(task_id, "run_binding_unverified")
            return {**result, **(git_diagnostic or {})}
        path = Path(evidence.worktree_path)
        details = git_diagnostic or {}
        try:
            self._check_managed_path(path)
            entries = _list_worktrees(os.fspath(self.repo_root))
            if _entry_at_path(entries, evidence.worktree_path) is not None:
                return {
                    **evaluation.public,
                    "status": "retained",
                    "reason": "worktree_registration_reappeared",
                    **details,
                }
            if _read_local_ref(evidence.branch_ref, cwd=os.fspath(self.repo_root)) != (
                evaluation.public.get("implementation_commit")
            ):
                return {
                    **evaluation.public,
                    "status": "partial_removed",
                    "reason": "branch_changed_after_removal",
                    **details,
                }
            if not self._is_empty_ordinary_directory(path):
                return {
                    **evaluation.public,
                    "status": "partial_removed",
                    "reason": "unregistered_directory_changed",
                    **details,
                }
            path.rmdir()
        except OSError as error:
            return {
                **evaluation.public,
                "status": "partial_removed",
                "reason": "empty_directory_cleanup_failed",
                "cleanup_error": self._os_error_summary(error),
                **details,
            }
        except (CleanupFailure, WorktreeFailure):
            return {
                **evaluation.public,
                "status": "unknown",
                "reason": "post_remove_state_unavailable",
                **details,
            }

        if os.path.lexists(os.fspath(path)) or _is_symlink_or_junction(path):
            return {
                **evaluation.public,
                "status": "partial_removed",
                "reason": "empty_directory_removal_unverified",
                **details,
            }
        try:
            if (
                _entry_at_path(_list_worktrees(os.fspath(self.repo_root)), evidence.worktree_path)
                is not None
            ):
                return {
                    **evaluation.public,
                    "status": "partial_removed",
                    "reason": "worktree_registration_reappeared",
                    **details,
                }
            if _read_local_ref(evidence.branch_ref, cwd=os.fspath(self.repo_root)) != (
                evaluation.public.get("implementation_commit")
            ):
                return {
                    **evaluation.public,
                    "status": "partial_removed",
                    "reason": "branch_changed_after_removal",
                    **details,
                }
        except WorktreeFailure:
            return {
                **evaluation.public,
                "status": "unknown",
                "reason": "post_remove_state_unavailable",
                **details,
            }
        return {
            **evaluation.public,
            "status": "removed",
            "reason": "removed_after_git_failure"
            if git_diagnostic
            else "orphan_empty_directory_recovered",
            "warning": warning,
            **details,
        }

    @staticmethod
    def _is_empty_ordinary_directory(path: Path) -> bool:
        if _is_symlink_or_junction(path):
            return False
        try:
            if not path.is_dir():
                return False
            with os.scandir(path) as entries:
                return next(entries, None) is None
        except OSError:
            raise CleanupFailure("worktree_state_unavailable") from None

    @staticmethod
    def _git_diagnostic(result: _GitOutput) -> dict[str, object]:
        return {
            "git_returncode": result.returncode,
            "git_timed_out": result.timed_out,
            "git_output_truncated": result.truncated,
            "git_launch_failed": result.launch_failed,
            "git_stderr": WorktreeCleanup._sanitize_git_stderr(result.stderr),
        }

    @staticmethod
    def _sanitize_git_stderr(stderr: bytes) -> str:
        message = stderr.decode("utf-8", errors="replace")
        message = "".join(character if character.isprintable() else " " for character in message)
        message = _BEARER_SECRET.sub("Bearer [REDACTED]", message)
        message = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", message)
        message = _NAMED_SECRET.sub(r"\1\2[REDACTED]", message)
        message = _KNOWN_TOKEN.sub("[REDACTED]", message).strip()
        if len(message) > _GIT_DIAGNOSTIC_LIMIT:
            return message[:_GIT_DIAGNOSTIC_LIMIT] + "..."
        return message

    @staticmethod
    def _os_error_summary(error: OSError) -> str:
        error_type = type(error).__name__
        codes = [f"errno={error.errno}"] if error.errno is not None else []
        winerror = getattr(error, "winerror", None)
        if winerror is not None:
            codes.append(f"winerror={winerror}")
        return f"{error_type} ({', '.join(codes)})" if codes else error_type

    def _expected_worktree_path(self, task_id: int) -> Path:
        if type(task_id) is not int or task_id < 1:
            raise CleanupFailure("invalid_task_id")
        return self.repo_root / ".codexbridge-staging" / "worktrees" / f"task-{task_id}"

    def _check_managed_path(self, path: Path) -> None:
        current = self.repo_root
        if _is_symlink_or_junction(current):
            raise WorktreeFailure("worktree_path_conflict", "blocked")
        for component in (".codexbridge-staging", "worktrees", path.name):
            current = current / component
            if _is_symlink_or_junction(current):
                raise WorktreeFailure("worktree_path_conflict", "blocked")
        if _path_key(os.fspath(current)) != _path_key(os.fspath(path)):
            raise WorktreeFailure("worktree_path_conflict", "blocked")

    def _check_worktree_inventory(self, path: Path) -> bool:
        if self._contains_reparse_point(path):
            raise CleanupFailure("worktree_path_reparse_point")
        output = _git_run(
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
                "--no-renames",
                "--ignore-submodules=none",
            ],
            cwd=os.fspath(path),
        )
        if output.timed_out or output.truncated or output.launch_failed or output.returncode != 0:
            raise CleanupFailure("worktree_state_unavailable")
        force_required = False
        for record in output.stdout.split(b"\x00"):
            if not record:
                continue
            if len(record) < 4 or record[2:3] != b" ":
                raise CleanupFailure("worktree_state_unavailable")
            status = record[:2].decode("ascii", errors="strict")
            raw_path = record[3:]
            try:
                relative_path = raw_path.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                raise CleanupFailure("worktree_state_unavailable") from None
            if status not in {"??", "!!"}:
                raise CleanupFailure("tracked_dirty")
            if not self._is_regenerable_path(path, relative_path):
                raise CleanupFailure("unknown_ignored" if status == "!!" else "unknown_untracked")
            force_required = True
        tracked_flags = _git_run(["ls-files", "-v", "-z"], cwd=os.fspath(path))
        if (
            tracked_flags.timed_out
            or tracked_flags.truncated
            or tracked_flags.launch_failed
            or tracked_flags.returncode != 0
        ):
            raise CleanupFailure("worktree_state_unavailable")
        for record in tracked_flags.stdout.split(b"\x00"):
            if not record:
                continue
            if len(record) < 3 or record[1:2] != b" ":
                raise CleanupFailure("worktree_state_unavailable")
            tag = record[:1]
            if tag.islower() or tag == b"S":
                raise CleanupFailure("tracked_index_flags")
        return force_required

    @staticmethod
    def _is_regenerable_path(root: Path, relative_path: str) -> bool:
        normalized = relative_path.replace("\\", "/").rstrip("/")
        path = PurePosixPath(normalized)
        if path.is_absolute() or not path.parts or any(part in {".", ".."} for part in path.parts):
            return False
        if path.parts[0] == ".venv":
            return len(path.parts) > 1 or (root / ".venv").is_dir()
        return any(component in _REGENERABLE_DIRECTORIES for component in path.parts)

    @staticmethod
    def _contains_reparse_point(root: Path) -> bool:
        pending = [root]
        try:
            while pending:
                current = pending.pop()
                if _is_symlink_or_junction(current):
                    return True
                with os.scandir(current) as entries:
                    for entry in entries:
                        entry_path = Path(entry.path)
                        info = entry.stat(follow_symlinks=False)
                        attributes = getattr(info, "st_file_attributes", 0)
                        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                        if entry.is_symlink() or attributes & reparse_flag:
                            return True
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry_path)
        except OSError:
            raise CleanupFailure("worktree_inventory_unavailable") from None
        return False

    def _resolve_integration_target(self) -> str:
        output = _git_run(
            [
                "rev-parse",
                "--verify",
                "--quiet",
                "--end-of-options",
                f"{self.integration_ref}^{{commit}}",
            ],
            cwd=os.fspath(self.repo_root),
            output_limit=128,
        )
        if output.timed_out or output.truncated or output.launch_failed or output.returncode != 0:
            raise CleanupFailure("integration_ref_unavailable")
        value = output.stdout.decode("ascii", errors="strict").strip().lower()
        if _OID.fullmatch(value) is None:
            raise CleanupFailure("integration_ref_unavailable")
        return value

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        output = _git_run(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            cwd=os.fspath(self.repo_root),
            output_limit=128,
        )
        if (
            output.timed_out
            or output.truncated
            or output.launch_failed
            or output.returncode not in {0, 1}
        ):
            raise CleanupFailure("integration_state_unavailable")
        return output.returncode == 0

    def _find_integration_merge(self, implementation: str, target: str) -> str | None:
        if not self._is_ancestor(implementation, target):
            return None
        output = _git_run(
            ["rev-list", "--first-parent", "--merges", "--parents", target],
            cwd=os.fspath(self.repo_root),
        )
        if output.timed_out or output.truncated or output.launch_failed or output.returncode != 0:
            raise CleanupFailure("integration_state_unavailable")
        try:
            lines = output.stdout.decode("ascii", errors="strict").splitlines()
        except UnicodeDecodeError:
            raise CleanupFailure("integration_state_unavailable") from None
        for line in lines:
            fields = line.split()
            if len(fields) < 3 or _OID.fullmatch(fields[0]) is None:
                continue
            for side_parent in fields[2:]:
                if _OID.fullmatch(side_parent) is not None and self._is_ancestor(
                    implementation, side_parent
                ):
                    return fields[0].lower()
        return None

    def _load_run_evidence(self, task_id: int) -> Sequence[RunEvidence]:
        records: list[RunEvidence] = []
        try:
            run_dirs = tuple(sorted(self.state_root.iterdir(), key=lambda item: item.name))
        except OSError:
            raise CleanupFailure("run_state_unavailable") from None
        for run_dir in run_dirs:
            if not _RUN_DIRECTORY.fullmatch(run_dir.name) or _is_symlink_or_junction(run_dir):
                continue
            hint = self._legacy_input_hint(run_dir)
            if hint[0] != task_id:
                continue
            try:
                row, _ = _find_request_lifecycle_by_run_id(self.state_root, run_dir.name)
            except Exception:
                continue
            if row is None:
                continue
            admission, hint = self._verified_admission(run_dir, row, hint)
            record_task_id = admission.taskhub_id if admission is not None else hint[0]
            if record_task_id != task_id:
                continue
            path: str | None
            branch: str | None
            if admission is not None:
                path = admission.worktree_path
                branch = admission.branch_ref
                common_dir = admission.repository_common_dir
            else:
                _, path, branch = hint
                common_dir = None
            try:
                inspection = _inspect_run(
                    self.state_root,
                    row,
                    allowed_roots=(os.fspath(self.repo_root),),
                    include_execution_evidence=True,
                    release_terminal_claims=False,
                )
                terminal_verified = (
                    _verified_terminal_evidence_identity(row, inspection) is not None
                )
                (
                    worktree_preparation_verified,
                    result_workspace_path,
                    result_worktree_path,
                    result_branch_ref,
                    verdict,
                    base_commit,
                    implementation_commit,
                ) = self._result_evidence(inspection)
                records.append(
                    RunEvidence(
                        task_id,
                        row.run_id,
                        row.workflow_id,
                        path,
                        branch,
                        common_dir,
                        inspection.status,
                        terminal_verified,
                        admission is not None,
                        worktree_preparation_verified,
                        result_workspace_path,
                        result_worktree_path,
                        result_branch_ref,
                        verdict,
                        base_commit,
                        implementation_commit,
                    )
                )
            except Exception:
                records.append(
                    RunEvidence(
                        task_id,
                        row.run_id,
                        row.workflow_id,
                        path,
                        branch,
                        common_dir,
                        "unknown",
                        False,
                        admission is not None,
                        False,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    )
                )
        return tuple(records)

    def _verified_admission(
        self,
        run_dir: Path,
        row: _RequestRow,
        hint: tuple[int | None, str | None, str | None],
    ) -> tuple[WorktreeAdmissionV1 | None, tuple[int | None, str | None, str | None]]:
        try:
            manifest_path = run_dir / "manifest.json"
            if _is_symlink_or_junction(manifest_path):
                return None, hint
            manifest_bytes = manifest_path.read_bytes()
            manifest = _strict_json(manifest_bytes)
            if not isinstance(manifest, dict):
                return None, hint
            if manifest.get("run_format_version") == 3:
                from .d6_reservation import D6RootReservationCoordinator

                reserved = D6RootReservationCoordinator(
                    self.state_root, (os.fspath(self.repo_root),)
                ).verify_reserved_d6(row.run_id, historical_readonly=True)
                saved_manifest = reserved.context.manifest
                revision = reserved.snapshot.revision(
                    saved_manifest.definition_id,
                    saved_manifest.definition_revision,
                )
                contract = revision.contract.worktree_admission if revision.contract else None
                if contract is None:
                    return None, hint
                admission = prepare_worktree_admission(
                    contract,
                    revision.definition,
                    reserved.snapshot.root_input,
                    saved_manifest.workspace_root,
                    (os.fspath(self.repo_root),),
                )
                return admission, hint

            verification = verify_strict_reserved_readonly(
                self.state_root,
                row.run_id,
                manifest_bytes,
                expected_workflow_id=row.workflow_id,
                expected_request_digest=row.request_digest,
                allowed_roots=(os.fspath(self.repo_root),),
            )
            if verification is None or verification._definition is None:
                return None, hint
            revision = verification._definition
            contract = revision.contract.worktree_admission if revision.contract else None
            normalized_input = verification._normalized_input
            if contract is None or normalized_input is None:
                return None, hint
            admission = prepare_worktree_admission(
                contract,
                revision.definition,
                normalized_input,
                verification.manifest.workspace_root,
                (os.fspath(self.repo_root),),
            )
            return admission, hint
        except Exception:
            return None, hint

    def _legacy_input_hint(self, run_dir: Path) -> tuple[int | None, str | None, str | None]:
        paths = (run_dir / "input.json", run_dir / "d6-pinned-snapshot-v1" / "input.json")
        for path in paths:
            if not path.exists() or _is_symlink_or_junction(path):
                continue
            try:
                raw = path.read_bytes()
                if len(raw) > 1_048_576:
                    continue
                value = _strict_json(raw)
                if not isinstance(value, dict):
                    continue
                task_id = value.get("taskhub_id", value.get("task_id"))
                if type(task_id) is not int or task_id < 1:
                    continue
                working_directory = value.get("working_directory")
                git_branch = value.get("git_branch")
                if type(working_directory) is not str:
                    return task_id, None, None
                path_value = os.fspath(
                    Path(working_directory)
                    / ".codexbridge-staging"
                    / "worktrees"
                    / f"task-{task_id}"
                )
                branch_ref = f"refs/heads/{git_branch}" if type(git_branch) is str else None
                return task_id, path_value, branch_ref
            except Exception:
                continue
        return None, None, None

    @staticmethod
    def _result_evidence(
        inspection: _RunInspection,
    ) -> tuple[bool, str | None, str | None, str | None, str | None, str | None, str | None]:
        envelope = inspection.result
        if not isinstance(envelope, dict):
            return False, None, None, None, None, None, None
        result = envelope.get("result")
        if not isinstance(result, dict):
            result = envelope
        verdict_value = result.get("verdict")
        verdict = verdict_value if type(verdict_value) is str else None
        workspace = result.get("workspace")
        workspace_result = workspace.get("result") if isinstance(workspace, dict) else None
        base = workspace_result.get("head") if isinstance(workspace_result, dict) else None
        base_commit = base.lower() if type(base) is str and _OID.fullmatch(base.lower()) else None
        workspace_path_value = workspace.get("path") if isinstance(workspace, dict) else None
        workspace_path = workspace_path_value if type(workspace_path_value) is str else None
        prepared_path_value = (
            workspace_result.get("worktree_path") if isinstance(workspace_result, dict) else None
        )
        prepared_path = prepared_path_value if type(prepared_path_value) is str else None
        branch_value = (
            workspace_result.get("branch_ref") if isinstance(workspace_result, dict) else None
        )
        result_branch = branch_value if type(branch_value) is str else None
        preparation_verified = (
            isinstance(workspace_result, dict)
            and workspace_result.get("ok") is True
            and workspace_result.get("operation") == "prepare_worktree"
            and workspace_result.get("status") in {"prepared", "reused"}
        )
        work = result.get("work")
        if not isinstance(work, dict) or work.get("status") != "SUCCEEDED":
            return (
                preparation_verified,
                workspace_path,
                prepared_path,
                result_branch,
                verdict,
                base_commit,
                None,
            )
        data = work.get("data")
        summary = data.get("summary") if isinstance(data, dict) else None
        final_text = work.get("final_text")
        summary_oids = set(_OID_IN_TEXT.findall(summary)) if type(summary) is str else set()
        final_oids = set(_OID_IN_TEXT.findall(final_text)) if type(final_text) is str else set()
        if summary_oids and final_oids and summary_oids != final_oids:
            return (
                preparation_verified,
                workspace_path,
                prepared_path,
                result_branch,
                verdict,
                base_commit,
                None,
            )
        candidates = summary_oids or final_oids
        if len(candidates) != 1:
            return (
                preparation_verified,
                workspace_path,
                prepared_path,
                result_branch,
                verdict,
                base_commit,
                None,
            )
        implementation_commit = next(iter(candidates)).lower()
        return (
            preparation_verified,
            workspace_path,
            prepared_path,
            result_branch,
            verdict,
            base_commit,
            implementation_commit,
        )

    @staticmethod
    def _same_candidate(initial: _Evaluation, fresh: _Evaluation) -> bool:
        return (
            initial.evidence is not None
            and fresh.evidence is not None
            and initial.evidence.run_id == fresh.evidence.run_id
            and initial.evidence.worktree_path == fresh.evidence.worktree_path
            and initial.evidence.branch_ref == fresh.evidence.branch_ref
            and initial.evidence.implementation_commit == fresh.evidence.implementation_commit
            and initial.target_commit == fresh.target_commit
            and initial.integration_merge == fresh.integration_merge
        )

    @staticmethod
    def _retained(
        task_id: int,
        reason: str,
        *,
        evidence: RunEvidence | None = None,
        target_commit: str | None = None,
        integration_merge: str | None = None,
        force_used: bool = False,
    ) -> dict[str, object]:
        return {
            "task_id": task_id,
            "status": "retained",
            "reason": reason,
            "run_id": evidence.run_id if evidence else None,
            "workflow_id": evidence.workflow_id if evidence else None,
            "worktree_path": evidence.worktree_path if evidence else None,
            "branch_ref": evidence.branch_ref if evidence else None,
            "implementation_commit": evidence.implementation_commit if evidence else None,
            "integration_commit": target_commit,
            "integration_merge": integration_merge,
            "force_used": force_used,
        }


def _positive_task_id(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("task id must be a positive integer") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError("task id must be a positive integer")
    return parsed


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Plan or remove merged CodexBridge Workflow worktrees"
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--integration-ref", default="origin/dev")
    parser.add_argument("--task-id", action="append", type=_positive_task_id, required=True)
    parser.add_argument("--apply", action="store_true", help="perform native Git worktree removal")
    args = parser.parse_args(None if argv is None else list(argv))
    try:
        if args.state_root is None:
            from .manager import default_workflow_state_root

            state_root = default_workflow_state_root()
        else:
            state_root = args.state_root
        cleanup = WorktreeCleanup(args.repo_root, state_root, args.integration_ref)
        decisions = [
            cleanup.cleanup_task(task_id, apply=args.apply)
            for task_id in dict.fromkeys(args.task_id)
        ]
        print(
            json.dumps(
                {"mode": "apply" if args.apply else "dry-run", "decisions": decisions},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2 if args.apply and any(item["status"] != "removed" for item in decisions) else 0
    except CleanupFailure as error:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry-run",
                    "status": "error",
                    "reason": error.reason,
                },
                sort_keys=True,
            )
        )
        return 2
    except Exception:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry-run",
                    "status": "error",
                    "reason": "cleanup_state_unavailable",
                },
                sort_keys=True,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
