"""Bounded read-only Git state observation for verified Workflow workspaces."""

from __future__ import annotations

import hashlib
import os
import re

from ..git_tools import MAX_GIT_OUTPUT_BYTES, _GitOutput, _run_git
from ..paths import AllowedPathPolicy, PathPolicyError
from .contracts import MAX_OUTPUT_BYTES, canonical_json

_GIT_REDIRECT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_OBJECT_DIRECTORY_RELATIVE",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
)
_OID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z", re.ASCII)
_STATUS_CHARS = frozenset(" MADRCUT")
_CONFLICT_CODES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
_OBSERVATION_DOMAIN = b"codexbridge.workflow.git-observation.v1\0"
_GIT_NETWORK_DISABLED_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}


class _ObservationFailure(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _failure(reason: str) -> dict[str, object]:
    return {"version": 1, "ok": False, "error": reason}


def _run(
    args: list[str],
    *,
    cwd: str,
    output_limit: int = MAX_GIT_OUTPUT_BYTES,
) -> _GitOutput:
    output = _run_git(
        ["--no-pager", *args],
        cwd=cwd,
        output_limit=output_limit,
        unset_env=_GIT_REDIRECT_ENV,
        env_overrides=_GIT_NETWORK_DISABLED_ENV,
    )
    if output.timed_out:
        raise _ObservationFailure("git_timeout")
    if output.truncated:
        raise _ObservationFailure("output_truncated")
    if output.launch_failed:
        raise _ObservationFailure("git_unavailable")
    return output


def _successful_stdout(args: list[str], *, cwd: str) -> bytes:
    return _successful_stdout_for(
        args,
        cwd=cwd,
        failure_reason="git_failed",
    )


def _successful_stdout_for(
    args: list[str],
    *,
    cwd: str,
    failure_reason: str,
) -> bytes:
    output = _run(args, cwd=cwd)
    if output.returncode != 0:
        raise _ObservationFailure(failure_reason)
    return output.stdout


def _single_line(raw: bytes) -> str:
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    else:
        raise _ObservationFailure("output_invalid")
    if not raw or b"\r" in raw or b"\n" in raw:
        raise _ObservationFailure("output_invalid")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _ObservationFailure("output_invalid") from None


def _read_oid(expression: str, *, cwd: str, failure_reason: str) -> str:
    output = _run(
        ["rev-parse", "--verify", "--end-of-options", expression],
        cwd=cwd,
        output_limit=128,
    )
    if output.returncode != 0:
        raise _ObservationFailure(failure_reason)
    value = _single_line(output.stdout)
    if _OID.fullmatch(value) is None:
        raise _ObservationFailure("output_invalid")
    return value.lower()


def _read_branch(*, cwd: str) -> str | None:
    output = _run(
        ["symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=cwd,
        output_limit=4096,
    )
    if output.returncode == 1:
        return None
    if output.returncode != 0:
        raise _ObservationFailure("git_failed")
    return _single_line(output.stdout)


def _decode_path(raw: bytes) -> str:
    if not raw:
        raise _ObservationFailure("output_invalid")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _ObservationFailure("output_invalid") from None


def _parse_nul_paths(raw: bytes) -> list[str]:
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise _ObservationFailure("output_invalid")
    paths: list[str] = []
    for item in raw[:-1].split(b"\0"):
        paths.append(_decode_path(item))
    return sorted(set(paths))


def _parse_status(
    raw: bytes,
) -> tuple[list[str], list[str], list[str], list[str]]:
    if not raw:
        return [], [], [], []
    if not raw.endswith(b"\0"):
        raise _ObservationFailure("output_invalid")

    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    conflicted: list[str] = []
    for record in raw[:-1].split(b"\0"):
        if len(record) < 4 or record[2:3] != b" ":
            raise _ObservationFailure("output_invalid")
        try:
            status = record[:2].decode("ascii", errors="strict")
        except UnicodeDecodeError:
            raise _ObservationFailure("output_invalid") from None
        path = _decode_path(record[3:])
        if status == "??":
            untracked.append(path)
            continue
        if (
            status == "!!"
            or any(character not in _STATUS_CHARS for character in status)
            or status == "  "
            or "?" in status
            or "!" in status
            or "R" in status
            or "C" in status
        ):
            raise _ObservationFailure("output_invalid")
        if status[0] != " ":
            staged.append(path)
        if status[1] != " ":
            unstaged.append(path)
        if status in _CONFLICT_CODES:
            conflicted.append(path)

    return (
        sorted(set(staged)),
        sorted(set(unstaged)),
        sorted(set(untracked)),
        sorted(set(conflicted)),
    )


def _diff_paths(args: list[str], *, cwd: str) -> list[str]:
    return _parse_nul_paths(_successful_stdout(args, cwd=cwd))


def _canonical_workspace(
    workspace_root: str,
    allowed_roots: tuple[str, ...],
) -> tuple[AllowedPathPolicy, str]:
    if (
        type(workspace_root) is not str
        or type(allowed_roots) is not tuple
        or not allowed_roots
        or any(type(root) is not str for root in allowed_roots)
    ):
        raise _ObservationFailure("workspace_invalid")
    try:
        policy = AllowedPathPolicy(allowed_roots)
        canonical_workspace = policy.validate_cwd(workspace_root)
    except PathPolicyError as error:
        if error.category == "cwd_outside_allowed_root":
            raise _ObservationFailure("workspace_outside_allowed_roots") from None
        raise _ObservationFailure("workspace_invalid") from None
    except (OSError, RuntimeError, TypeError, ValueError):
        raise _ObservationFailure("workspace_invalid") from None
    return policy, canonical_workspace


def _repo_root(policy: AllowedPathPolicy, workspace_root: str) -> str:
    inside = _single_line(
        _successful_stdout_for(
            ["rev-parse", "--is-inside-work-tree"],
            cwd=workspace_root,
            failure_reason="repository_unavailable",
        )
    )
    if inside != "true":
        raise _ObservationFailure("repository_unavailable")
    reported_root = _single_line(
        _successful_stdout_for(
            ["rev-parse", "--show-toplevel"],
            cwd=workspace_root,
            failure_reason="repository_unavailable",
        )
    )
    try:
        canonical_root = policy.validate_cwd(reported_root)
    except (OSError, RuntimeError, PathPolicyError):
        raise _ObservationFailure("repository_unavailable") from None
    if os.path.normcase(canonical_root) != os.path.normcase(workspace_root):
        raise _ObservationFailure("repository_root_mismatch")
    return canonical_root


def _resolve_base(base_commit: str | None, head: str, *, cwd: str) -> str:
    if base_commit is None:
        return head
    if type(base_commit) is not str or _OID.fullmatch(base_commit) is None:
        raise _ObservationFailure("base_invalid")
    resolved = _read_oid(
        base_commit,
        cwd=cwd,
        failure_reason="base_unavailable",
    )
    if resolved != base_commit.lower():
        raise _ObservationFailure("base_invalid")
    object_type = _single_line(
        _successful_stdout_for(
            ["cat-file", "-t", resolved],
            cwd=cwd,
            failure_reason="base_unavailable",
        )
    )
    if object_type != "commit":
        raise _ObservationFailure("base_not_commit")
    return resolved


def observe_git_state(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    base_commit: str | None = None,
) -> dict[str, object]:
    """Observe Git state under an internally verified, allowed workspace root.

    The caller must supply the saved/verified workspace and its allowed-root
    boundary. This primitive never accepts a repository path from Workflow
    input and never writes to the repository, its index, or its configuration.
    """
    try:
        policy, canonical_workspace = _canonical_workspace(workspace_root, allowed_roots)
        repository_root = _repo_root(policy, canonical_workspace)
        head = _read_oid(
            "HEAD^{commit}",
            cwd=repository_root,
            failure_reason="repository_unavailable",
        )
        branch = _read_branch(cwd=repository_root)
        resolved_base = _resolve_base(base_commit, head, cwd=repository_root)

        base_is_ancestor = True
        if resolved_base != head:
            ancestor = _run(
                ["merge-base", "--is-ancestor", resolved_base, head],
                cwd=repository_root,
                output_limit=128,
            )
            if ancestor.returncode == 0:
                base_is_ancestor = True
            elif ancestor.returncode == 1:
                base_is_ancestor = False
            else:
                raise _ObservationFailure("git_failed")

        status_output = _run(
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--no-renames",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ],
            cwd=repository_root,
        )
        if status_output.returncode != 0:
            raise _ObservationFailure("git_failed")
        staged, unstaged, untracked, conflicted = _parse_status(status_output.stdout)

        diff_options = [
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
        ]
        base_to_head = _diff_paths(
            [*diff_options, resolved_base, head, "--"],
            cwd=repository_root,
        )
        base_to_worktree = _diff_paths(
            [*diff_options, resolved_base, "--"],
            cwd=repository_root,
        )

        final_head = _read_oid(
            "HEAD^{commit}",
            cwd=repository_root,
            failure_reason="repository_unavailable",
        )
        final_branch = _read_branch(cwd=repository_root)
        if final_head != head or final_branch != branch:
            raise _ObservationFailure("observation_changed")

        result: dict[str, object] = {
            "version": 1,
            "ok": True,
            "error": None,
            "head": head,
            "branch": branch,
            "base_commit": resolved_base,
            "base_is_ancestor": base_is_ancestor,
            "staged_paths": staged,
            "unstaged_paths": unstaged,
            "untracked_paths": untracked,
            "conflicted_paths": conflicted,
            "base_to_head_paths": base_to_head,
            "base_to_worktree_paths": base_to_worktree,
            "clean": not (staged or unstaged or untracked or conflicted),
        }
        digest_input = _OBSERVATION_DOMAIN + canonical_json(result).encode("utf-8")
        result["observation_digest"] = hashlib.sha256(digest_input).hexdigest()
        if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise _ObservationFailure("result_too_large")
        return result
    except _ObservationFailure as failure:
        return _failure(failure.reason)
    except Exception:
        return _failure("git_failed")
