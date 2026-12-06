"""Prepared and compare-and-swap local Git commit primitives for D7."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO, cast

from ..git_tools import MAX_GIT_OUTPUT_BYTES, _GitOutput, _run_git
from .contracts import MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, canonical_json
from .git_observation import (
    _GIT_NETWORK_DISABLED_ENV,
    _GIT_REDIRECT_ENV,
    _canonical_workspace,
    _ObservationFailure,
    _parse_nul_paths,
    _parse_status,
    _repo_root,
)

_OID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_INDEX_DOMAIN = b"codexbridge.workflow.git-staged-index.v1\0"
_PREPARED_DOMAIN = b"codexbridge.workflow.git-prepared-commit.v1\0"
_MESSAGE_DOMAIN = b"codexbridge.workflow.git-commit-message.v1\0"
_WORKSPACE_DOMAIN = b"codexbridge.workflow.git-workspace.v1\0"
_NO_NETWORK_ENV = {**_GIT_NETWORK_DISABLED_ENV, "GIT_NO_REPLACE_OBJECTS": "1"}
_UNCERTAIN_REASONS = frozenset(
    {"git_timeout", "output_truncated", "git_unavailable", "git_failed", "state_changed"}
)
_PREPARED_KEYS = frozenset(
    {
        "version",
        "ok",
        "status",
        "operation",
        "operation_identity_digest",
        "workspace_digest",
        "branch_ref",
        "expected_head",
        "index_fingerprint",
        "staged_paths",
        "tree_oid",
        "candidate_oid",
        "message_digest",
        "prepared_digest",
        "error",
    }
)
_IN_PROGRESS_GIT_PATHS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-apply",
    "rebase-merge",
    "BISECT_LOG",
    "SQUASH_MSG",
    "sequencer",
    "index.lock",
)


class _CommitPrimitiveFailure(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _run(
    args: list[str],
    *,
    cwd: str,
    output_limit: int = MAX_GIT_OUTPUT_BYTES,
    env_overrides: dict[str, str] | None = None,
    stdin_file: BinaryIO | None = None,
) -> _GitOutput:
    environment = dict(_NO_NETWORK_ENV)
    if env_overrides is not None:
        environment.update(env_overrides)
    return _run_git(
        ["--no-pager", *args],
        cwd=cwd,
        output_limit=output_limit,
        unset_env=_GIT_REDIRECT_ENV,
        env_overrides=environment,
        stdin_file=stdin_file,
    )


def _stdout(
    args: list[str],
    *,
    cwd: str,
    output_limit: int = MAX_GIT_OUTPUT_BYTES,
    env_overrides: dict[str, str] | None = None,
    failure_reason: str = "git_failed",
) -> bytes:
    output = _run(
        args,
        cwd=cwd,
        output_limit=output_limit,
        env_overrides=env_overrides,
    )
    if output.timed_out:
        raise _CommitPrimitiveFailure("git_timeout")
    if output.truncated:
        raise _CommitPrimitiveFailure("output_truncated")
    if output.launch_failed:
        raise _CommitPrimitiveFailure("git_unavailable")
    if output.returncode != 0:
        raise _CommitPrimitiveFailure(failure_reason)
    return output.stdout


def _single_line(raw: bytes) -> str:
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    else:
        raise _CommitPrimitiveFailure("output_invalid")
    if not raw or b"\r" in raw or b"\n" in raw:
        raise _CommitPrimitiveFailure("output_invalid")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _CommitPrimitiveFailure("output_invalid") from None


def _read_oid(expression: str, *, cwd: str, failure_reason: str) -> str:
    raw = _stdout(
        ["rev-parse", "--verify", "--end-of-options", expression],
        cwd=cwd,
        output_limit=128,
        failure_reason=failure_reason,
    )
    oid = _single_line(raw)
    if _OID.fullmatch(oid) is None:
        raise _CommitPrimitiveFailure("output_invalid")
    return oid


def _branch_ref(*, cwd: str) -> str:
    output = _run(["symbolic-ref", "--quiet", "HEAD"], cwd=cwd, output_limit=4096)
    if output.timed_out:
        raise _CommitPrimitiveFailure("git_timeout")
    if output.truncated:
        raise _CommitPrimitiveFailure("output_truncated")
    if output.launch_failed:
        raise _CommitPrimitiveFailure("git_unavailable")
    if output.returncode == 1:
        raise _CommitPrimitiveFailure("detached_head")
    if output.returncode != 0:
        raise _CommitPrimitiveFailure("git_failed")
    branch_ref = _single_line(output.stdout)
    if not branch_ref.startswith("refs/heads/"):
        raise _CommitPrimitiveFailure("branch_ref_invalid")
    check = _run(["check-ref-format", branch_ref], cwd=cwd, output_limit=128)
    if check.timed_out:
        raise _CommitPrimitiveFailure("git_timeout")
    if check.truncated:
        raise _CommitPrimitiveFailure("output_truncated")
    if check.launch_failed:
        raise _CommitPrimitiveFailure("git_unavailable")
    if check.returncode != 0:
        raise _CommitPrimitiveFailure("branch_ref_invalid")
    return branch_ref


def _ensure_no_git_operation(*, cwd: str) -> None:
    for git_path in _IN_PROGRESS_GIT_PATHS:
        raw = _stdout(
            ["rev-parse", "--git-path", git_path],
            cwd=cwd,
            output_limit=4096,
        )
        reported = _single_line(raw)
        path = Path(reported)
        if not path.is_absolute():
            path = Path(cwd) / path
        if path.exists():
            raise _CommitPrimitiveFailure("operation_in_progress")


def _validate_repo_path(path: object) -> str:
    if type(path) is not str or not path or "\x00" in path or "\\" in path:
        raise _CommitPrimitiveFailure("path_invalid")
    if path.startswith("/") or ":" in path:
        raise _CommitPrimitiveFailure("path_invalid")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise _CommitPrimitiveFailure("path_invalid")
    try:
        encoded = path.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise _CommitPrimitiveFailure("path_invalid") from None
    if len(encoded) > 4096:
        raise _CommitPrimitiveFailure("path_invalid")
    return path


def _parse_index_entries(raw: bytes) -> tuple[tuple[str, str, str], ...]:
    if raw and not raw.endswith(b"\0"):
        raise _CommitPrimitiveFailure("output_invalid")
    seen: set[tuple[str, int]] = set()
    entries: list[tuple[str, str, str]] = []
    for record in raw[:-1].split(b"\0") if raw else ():
        metadata, separator, path_bytes = record.partition(b"\t")
        fields = metadata.split(b" ")
        if not separator or len(fields) != 3 or not path_bytes:
            raise _CommitPrimitiveFailure("output_invalid")
        mode, oid, stage_bytes = fields
        if (
            mode not in {b"100644", b"100755", b"120000", b"160000", b"040000"}
            or re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) is None
            or stage_bytes not in {b"0", b"1", b"2", b"3"}
        ):
            raise _CommitPrimitiveFailure("output_invalid")
        if mode == b"040000" or path_bytes.endswith(b"/"):
            raise _CommitPrimitiveFailure("sparse_index_unsupported")
        if oid == b"0" * len(oid):
            raise _CommitPrimitiveFailure("intent_to_add_unsupported")
        try:
            path = path_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise _CommitPrimitiveFailure("output_invalid") from None
        _validate_repo_path(path)
        stage = int(stage_bytes)
        if stage != 0:
            raise _CommitPrimitiveFailure("index_conflicted")
        entry = (path, stage)
        if entry in seen:
            raise _CommitPrimitiveFailure("output_invalid")
        seen.add(entry)
        entries.append((path, mode.decode("ascii"), oid.decode("ascii")))
    return tuple(entries)


def _capture_staged_index(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
) -> dict[str, object]:
    try:
        policy, canonical_workspace = _canonical_workspace(workspace_root, allowed_roots)
        repository_root = _repo_root(policy, canonical_workspace)
    except _ObservationFailure as error:
        raise _CommitPrimitiveFailure(error.reason) from None

    _ensure_no_git_operation(cwd=repository_root)
    shared_index = _optional_line(["rev-parse", "--shared-index-path"], cwd=repository_root)
    if shared_index:
        raise _CommitPrimitiveFailure("split_index_unsupported")
    branch_ref = _branch_ref(cwd=repository_root)
    head = _read_oid("HEAD^{commit}", cwd=repository_root, failure_reason="unborn_head")

    status_raw = _stdout(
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
    try:
        staged, unstaged, untracked, conflicted = _parse_status(status_raw)
    except _ObservationFailure as error:
        raise _CommitPrimitiveFailure(error.reason) from None
    if conflicted:
        raise _CommitPrimitiveFailure("index_conflicted")

    index_raw = _stdout(["ls-files", "--stage", "-z"], cwd=repository_root)
    _parse_index_entries(index_raw)
    index_fingerprint = hashlib.sha256(_INDEX_DOMAIN + index_raw).hexdigest()
    try:
        staged_from_diff = _parse_nul_paths(
            _stdout(
                [
                    "diff",
                    "--cached",
                    "--name-only",
                    "-z",
                    "--no-renames",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--ignore-submodules=none",
                    "--ita-visible-in-index",
                    head,
                    "--",
                ],
                cwd=repository_root,
            )
        )
    except _ObservationFailure as error:
        raise _CommitPrimitiveFailure(error.reason) from None
    if staged_from_diff != staged:
        try:
            ordinary_staged = _parse_nul_paths(
                _stdout(
                    [
                        "diff",
                        "--cached",
                        "--name-only",
                        "-z",
                        "--no-renames",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--ignore-submodules=none",
                        head,
                        "--",
                    ],
                    cwd=repository_root,
                )
            )
        except _ObservationFailure as error:
            raise _CommitPrimitiveFailure(error.reason) from None
        if ordinary_staged == staged and staged_from_diff != ordinary_staged:
            raise _CommitPrimitiveFailure("intent_to_add_unsupported")
        raise _CommitPrimitiveFailure("output_invalid")

    result: dict[str, object] = {
        "version": 1,
        "ok": True,
        "error": None,
        "branch_ref": branch_ref,
        "head": head,
        "index_fingerprint": index_fingerprint,
        "staged_paths": staged_from_diff,
        "unstaged_paths": unstaged,
        "untracked_paths": untracked,
        "conflicted_paths": conflicted,
    }
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _CommitPrimitiveFailure("result_too_large")
    return result


def inspect_staged_index(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
) -> dict[str, object]:
    """Return bounded staged-index evidence without changing repository files."""
    try:
        return _capture_staged_index(workspace_root, allowed_roots=allowed_roots)
    except _CommitPrimitiveFailure as error:
        return {"version": 1, "ok": False, "error": error.reason}


def _optional_line(args: list[str], *, cwd: str) -> str:
    raw = _stdout(args, cwd=cwd, output_limit=4096)
    if raw in {b"", b"\n", b"\r\n"}:
        return ""
    return _single_line(raw)


def _workspace_and_repo(
    workspace_root: str,
    allowed_roots: tuple[str, ...],
) -> tuple[str, str]:
    try:
        policy, canonical_workspace = _canonical_workspace(workspace_root, allowed_roots)
        repository_root = _repo_root(policy, canonical_workspace)
    except _ObservationFailure as error:
        raise _CommitPrimitiveFailure(error.reason) from None
    return canonical_workspace, repository_root


def _workspace_digest(canonical_workspace: str) -> str:
    return hashlib.sha256(_WORKSPACE_DOMAIN + os.fsencode(canonical_workspace)).hexdigest()


def _validate_identity_digest(value: object) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise _CommitPrimitiveFailure("operation_identity_invalid")
    return value


def _validate_ref(value: object, *, cwd: str) -> str:
    if type(value) is not str or not value.startswith("refs/heads/") or "\x00" in value:
        raise _CommitPrimitiveFailure("branch_ref_invalid")
    check = _run(["check-ref-format", value], cwd=cwd, output_limit=128)
    if check.timed_out:
        raise _CommitPrimitiveFailure("git_timeout")
    if check.truncated:
        raise _CommitPrimitiveFailure("output_truncated")
    if check.launch_failed:
        raise _CommitPrimitiveFailure("git_unavailable")
    if check.returncode != 0:
        raise _CommitPrimitiveFailure("branch_ref_invalid")
    return value


def _validate_oid(value: object, *, reason: str) -> str:
    if type(value) is not str or _OID.fullmatch(value) is None:
        raise _CommitPrimitiveFailure(reason)
    return value.lower()


def _validate_staged_paths(value: object) -> list[str]:
    if type(value) is not list or len(value) > 10_000:
        raise _CommitPrimitiveFailure("staged_paths_invalid")
    paths = [_validate_repo_path(path) for path in value]
    if paths != sorted(set(paths)):
        raise _CommitPrimitiveFailure("staged_paths_invalid")
    return paths


def _git_index_path(*, cwd: str) -> Path:
    reported = _single_line(
        _stdout(["rev-parse", "--git-path", "index"], cwd=cwd, output_limit=4096)
    )
    path = Path(reported)
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise _CommitPrimitiveFailure("index_unavailable") from None


def _write_tree_from_current_index(*, cwd: str) -> str:
    index_path = _git_index_path(cwd=cwd)
    try:
        with tempfile.TemporaryDirectory(prefix="cbg-") as temp_root:
            temp_index = Path(temp_root) / "index"
            shutil.copyfile(index_path, temp_index)
            tree = _single_line(
                _stdout(
                    ["write-tree"],
                    cwd=cwd,
                    output_limit=128,
                    env_overrides={"GIT_INDEX_FILE": os.fspath(temp_index)},
                )
            )
    except _CommitPrimitiveFailure:
        raise
    except OSError:
        raise _CommitPrimitiveFailure("index_unavailable") from None
    if _OID.fullmatch(tree) is None:
        raise _CommitPrimitiveFailure("output_invalid")
    return tree


def _verify_commit_encoding_and_identity(*, cwd: str) -> None:
    signing = _run(["config", "--bool", "--get", "commit.gpgsign"], cwd=cwd, output_limit=128)
    if signing.timed_out:
        raise _CommitPrimitiveFailure("git_timeout")
    if signing.truncated:
        raise _CommitPrimitiveFailure("output_truncated")
    if signing.launch_failed:
        raise _CommitPrimitiveFailure("git_unavailable")
    if signing.returncode == 0:
        if _single_line(signing.stdout).lower() == "true":
            raise _CommitPrimitiveFailure("signing_unsupported")
    elif signing.returncode != 1:
        raise _CommitPrimitiveFailure("git_failed")

    encoding = _run(["config", "--get", "i18n.commitEncoding"], cwd=cwd, output_limit=256)
    if encoding.timed_out:
        raise _CommitPrimitiveFailure("git_timeout")
    if encoding.truncated:
        raise _CommitPrimitiveFailure("output_truncated")
    if encoding.launch_failed:
        raise _CommitPrimitiveFailure("git_unavailable")
    if encoding.returncode == 0 and _single_line(encoding.stdout).casefold() not in {
        "utf-8",
        "utf8",
    }:
        raise _CommitPrimitiveFailure("commit_encoding_unsupported")
    if encoding.returncode not in {0, 1}:
        raise _CommitPrimitiveFailure("git_failed")

    for identity in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        _single_line(
            _stdout(
                ["var", identity], cwd=cwd, output_limit=4096, failure_reason="identity_unavailable"
            )
        )


def _commit_evidence(
    candidate_oid: str,
    *,
    expected_head: str,
    tree_oid: str,
    message_digest: str,
    cwd: str,
) -> bool:
    raw = _stdout(
        ["cat-file", "commit", candidate_oid],
        cwd=cwd,
        output_limit=MAX_INPUT_BYTES + 8192,
        failure_reason="candidate_invalid",
    )
    headers, separator, message = raw.partition(b"\n\n")
    if not separator:
        return False
    tree_headers = [line[5:] for line in headers.splitlines() if line.startswith(b"tree ")]
    parent_headers = [line[7:] for line in headers.splitlines() if line.startswith(b"parent ")]
    if (
        len(tree_headers) != 1
        or len(parent_headers) != 1
        or tree_headers[0].decode("ascii", errors="ignore") != tree_oid
        or parent_headers[0].decode("ascii", errors="ignore") != expected_head
    ):
        return False
    observed_message_digest = hashlib.sha256(_MESSAGE_DOMAIN + message).hexdigest()
    if observed_message_digest != message_digest:
        return False
    tree_type = _stdout(["cat-file", "-t", tree_oid], cwd=cwd, output_limit=128)
    return _single_line(tree_type) == "tree"


def _prepared_payload(prepared: dict[str, object]) -> dict[str, object]:
    payload = dict(prepared)
    payload.pop("prepared_digest", None)
    return payload


def _seal_prepared(prepared: dict[str, object]) -> dict[str, object]:
    digest = hashlib.sha256(_PREPARED_DOMAIN + canonical_json(prepared).encode("utf-8")).hexdigest()
    result = {**prepared, "prepared_digest": digest}
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _CommitPrimitiveFailure("result_too_large")
    return result


def _prepare_matches_snapshot(
    snapshot: dict[str, object],
    *,
    branch_ref: str,
    expected_head: str,
    index_fingerprint: str,
    staged_paths: list[str],
) -> bool:
    return (
        snapshot.get("ok") is True
        and snapshot.get("branch_ref") == branch_ref
        and snapshot.get("head") == expected_head
        and snapshot.get("index_fingerprint") == index_fingerprint
        and snapshot.get("staged_paths") == staged_paths
    )


def _mutation_failure(reason: str) -> dict[str, object]:
    status = "unknown" if reason in _UNCERTAIN_REASONS else "precondition_failed"
    return {"version": 1, "ok": False, "status": status, "error": reason}


def prepare_staged_commit(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    branch_ref: str,
    expected_head: str,
    index_fingerprint: str,
    staged_paths: list[str],
    message: str,
) -> dict[str, object]:
    """Create an unreachable commit candidate from the exact current index tree."""
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        branch_ref = _validate_ref(branch_ref, cwd=repository_root)
        expected_head = _validate_oid(expected_head, reason="head_invalid")
        if type(index_fingerprint) is not str or _SHA256.fullmatch(index_fingerprint) is None:
            raise _CommitPrimitiveFailure("index_fingerprint_invalid")
        staged_paths = _validate_staged_paths(staged_paths)
        if type(message) is not str or "\x00" in message:
            raise _CommitPrimitiveFailure("message_invalid")
        try:
            message_bytes = message.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise _CommitPrimitiveFailure("message_invalid") from None
        if not message_bytes or len(message_bytes) > MAX_INPUT_BYTES:
            raise _CommitPrimitiveFailure("message_invalid")
        request_bytes = canonical_json({"staged_paths": staged_paths, "message": message}).encode(
            "utf-8"
        )
        if len(request_bytes) > MAX_INPUT_BYTES:
            raise _CommitPrimitiveFailure("input_too_large")

        before = _capture_staged_index(workspace_root, allowed_roots=allowed_roots)
        if before.get("branch_ref") != branch_ref:
            raise _CommitPrimitiveFailure("branch_mismatch")
        if before.get("head") != expected_head:
            raise _CommitPrimitiveFailure("head_mismatch")
        if before.get("index_fingerprint") != index_fingerprint:
            raise _CommitPrimitiveFailure("index_fingerprint_mismatch")
        if before.get("staged_paths") != staged_paths:
            raise _CommitPrimitiveFailure("staged_paths_mismatch")
        if not staged_paths:
            raise _CommitPrimitiveFailure("empty_staged_set")
        _verify_commit_encoding_and_identity(cwd=repository_root)
        tree_oid = _write_tree_from_current_index(cwd=repository_root)
        after_tree = _capture_staged_index(workspace_root, allowed_roots=allowed_roots)
        if not _prepare_matches_snapshot(
            after_tree,
            branch_ref=branch_ref,
            expected_head=expected_head,
            index_fingerprint=index_fingerprint,
            staged_paths=staged_paths,
        ):
            raise _CommitPrimitiveFailure("state_changed")

        message_digest = hashlib.sha256(_MESSAGE_DOMAIN + message_bytes).hexdigest()
        with tempfile.TemporaryDirectory(prefix="cbg-") as temp_root:
            message_path = Path(temp_root) / "message"
            message_path.write_bytes(message_bytes)
            candidate_oid = _single_line(
                _stdout(
                    [
                        "commit-tree",
                        tree_oid,
                        "-p",
                        expected_head,
                        "-F",
                        os.fspath(message_path),
                    ],
                    cwd=repository_root,
                    output_limit=128,
                )
            )
        if _OID.fullmatch(candidate_oid) is None:
            raise _CommitPrimitiveFailure("output_invalid")
        if not _commit_evidence(
            candidate_oid,
            expected_head=expected_head,
            tree_oid=tree_oid,
            message_digest=message_digest,
            cwd=repository_root,
        ):
            raise _CommitPrimitiveFailure("candidate_invalid")

        after_candidate = _capture_staged_index(workspace_root, allowed_roots=allowed_roots)
        if not _prepare_matches_snapshot(
            after_candidate,
            branch_ref=branch_ref,
            expected_head=expected_head,
            index_fingerprint=index_fingerprint,
            staged_paths=staged_paths,
        ):
            raise _CommitPrimitiveFailure("state_changed")
        payload: dict[str, object] = {
            "version": 1,
            "ok": True,
            "status": "prepared",
            "operation": "commit_staged",
            "operation_identity_digest": operation_identity_digest,
            "workspace_digest": _workspace_digest(canonical_workspace),
            "branch_ref": branch_ref,
            "expected_head": expected_head,
            "index_fingerprint": index_fingerprint,
            "staged_paths": staged_paths,
            "tree_oid": tree_oid,
            "candidate_oid": candidate_oid,
            "message_digest": message_digest,
            "error": None,
        }
        return _seal_prepared(payload)
    except _CommitPrimitiveFailure as error:
        return _mutation_failure(error.reason)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _mutation_failure("input_invalid")


def _validate_prepared(
    value: object,
    *,
    canonical_workspace: str,
    operation_identity_digest: str,
) -> dict[str, object]:
    if type(value) is not dict or frozenset(value) != _PREPARED_KEYS:
        raise _CommitPrimitiveFailure("prepared_invalid")
    prepared = cast(dict[str, object], value)
    if (
        prepared.get("version") != 1
        or prepared.get("ok") is not True
        or prepared.get("status") != "prepared"
        or prepared.get("operation") != "commit_staged"
        or prepared.get("error") is not None
    ):
        raise _CommitPrimitiveFailure("prepared_invalid")
    try:
        if len(canonical_json(prepared).encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise _CommitPrimitiveFailure("prepared_invalid")
    except (TypeError, ValueError, RecursionError):
        raise _CommitPrimitiveFailure("prepared_invalid") from None
    if prepared.get("operation_identity_digest") != operation_identity_digest:
        raise _CommitPrimitiveFailure("operation_identity_mismatch")
    if prepared.get("workspace_digest") != _workspace_digest(canonical_workspace):
        raise _CommitPrimitiveFailure("workspace_identity_mismatch")
    for key in (
        "operation_identity_digest",
        "workspace_digest",
        "index_fingerprint",
        "message_digest",
    ):
        if (
            type(prepared.get(key)) is not str
            or _SHA256.fullmatch(cast(str, prepared[key])) is None
        ):
            raise _CommitPrimitiveFailure("prepared_invalid")
    if type(prepared.get("prepared_digest")) is not str:
        raise _CommitPrimitiveFailure("prepared_invalid")
    if _SHA256.fullmatch(cast(str, prepared["prepared_digest"])) is None:
        raise _CommitPrimitiveFailure("prepared_invalid")
    expected_digest = hashlib.sha256(
        _PREPARED_DOMAIN + canonical_json(_prepared_payload(prepared)).encode("utf-8")
    ).hexdigest()
    if prepared["prepared_digest"] != expected_digest:
        raise _CommitPrimitiveFailure("prepared_digest_mismatch")
    _validate_oid(prepared.get("expected_head"), reason="prepared_invalid")
    _validate_oid(prepared.get("tree_oid"), reason="prepared_invalid")
    _validate_oid(prepared.get("candidate_oid"), reason="prepared_invalid")
    _validate_staged_paths(prepared.get("staged_paths"))
    if not prepared["staged_paths"]:
        raise _CommitPrimitiveFailure("prepared_invalid")
    return prepared


def verify_prepared_commit_binding(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    branch_ref: object,
    expected_head: object,
    index_fingerprint: object,
    staged_paths: object,
    message: object,
) -> dict[str, object]:
    """Validate a sealed receipt and bind it to the original evaluated request."""
    operation_identity_digest = _validate_identity_digest(operation_identity_digest)
    canonical_workspace, _repository_root = _workspace_and_repo(workspace_root, allowed_roots)
    sealed = _validate_prepared(
        prepared,
        canonical_workspace=canonical_workspace,
        operation_identity_digest=operation_identity_digest,
    )
    expected_head = _validate_oid(expected_head, reason="head_invalid")
    if type(message) is not str or "\x00" in message:
        raise _CommitPrimitiveFailure("prepared_request_mismatch")
    try:
        message_bytes = message.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise _CommitPrimitiveFailure("prepared_request_mismatch") from None
    message_digest = hashlib.sha256(_MESSAGE_DOMAIN + message_bytes).hexdigest()
    if (
        sealed.get("branch_ref") != branch_ref
        or sealed.get("expected_head") != expected_head
        or sealed.get("index_fingerprint") != index_fingerprint
        or sealed.get("staged_paths") != staged_paths
        or sealed.get("message_digest") != message_digest
    ):
        raise _CommitPrimitiveFailure("prepared_request_mismatch")
    return dict(sealed)


def _read_current_ref_and_head(*, cwd: str) -> tuple[str, str]:
    return _branch_ref(cwd=cwd), _read_oid("HEAD^{commit}", cwd=cwd, failure_reason="unborn_head")


def _applied_result(
    *,
    branch_ref: str,
    candidate_oid: str,
    expected_head: str,
    tree_oid: str,
    message_digest: str,
    cwd: str,
) -> bool:
    current_branch, head = _read_current_ref_and_head(cwd=cwd)
    return (
        current_branch == branch_ref
        and head == candidate_oid
        and _commit_evidence(
            candidate_oid,
            expected_head=expected_head,
            tree_oid=tree_oid,
            message_digest=message_digest,
            cwd=cwd,
        )
    )


def _apply_success(status: str) -> dict[str, object]:
    return {"version": 1, "ok": True, "status": status, "error": None}


def apply_prepared_commit(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
) -> dict[str, object]:
    """CAS the current attached branch to the exact prepared candidate commit."""
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        sealed = _validate_prepared(
            prepared,
            canonical_workspace=canonical_workspace,
            operation_identity_digest=operation_identity_digest,
        )
        branch_ref = _validate_ref(sealed["branch_ref"], cwd=repository_root)
        expected_head = cast(str, sealed["expected_head"])
        candidate_oid = cast(str, sealed["candidate_oid"])
        tree_oid = cast(str, sealed["tree_oid"])
        message_digest = cast(str, sealed["message_digest"])

        current_branch, current_head = _read_current_ref_and_head(cwd=repository_root)
        if current_branch != branch_ref:
            raise _CommitPrimitiveFailure("branch_changed")
        if current_head == candidate_oid:
            if _commit_evidence(
                candidate_oid,
                expected_head=expected_head,
                tree_oid=tree_oid,
                message_digest=message_digest,
                cwd=repository_root,
            ):
                return _apply_success("already_applied")
            raise _CommitPrimitiveFailure("candidate_invalid")
        if current_head != expected_head:
            raise _CommitPrimitiveFailure("head_changed")

        snapshot = _capture_staged_index(workspace_root, allowed_roots=allowed_roots)
        if snapshot.get("branch_ref") != branch_ref or snapshot.get("head") != expected_head:
            raise _CommitPrimitiveFailure("state_changed")
        if snapshot.get("index_fingerprint") != sealed["index_fingerprint"]:
            raise _CommitPrimitiveFailure("index_fingerprint_mismatch")
        if snapshot.get("staged_paths") != sealed["staged_paths"]:
            raise _CommitPrimitiveFailure("staged_paths_mismatch")
        observed_tree = _write_tree_from_current_index(cwd=repository_root)
        if observed_tree != tree_oid:
            raise _CommitPrimitiveFailure("tree_mismatch")
        if not _commit_evidence(
            candidate_oid,
            expected_head=expected_head,
            tree_oid=tree_oid,
            message_digest=message_digest,
            cwd=repository_root,
        ):
            raise _CommitPrimitiveFailure("candidate_invalid")
        final_snapshot = _capture_staged_index(workspace_root, allowed_roots=allowed_roots)
        if not _prepare_matches_snapshot(
            final_snapshot,
            branch_ref=branch_ref,
            expected_head=expected_head,
            index_fingerprint=cast(str, sealed["index_fingerprint"]),
            staged_paths=cast(list[str], sealed["staged_paths"]),
        ):
            raise _CommitPrimitiveFailure("state_changed")

        update = _run(
            ["update-ref", "--no-deref", branch_ref, candidate_oid, expected_head],
            cwd=repository_root,
            output_limit=4096,
        )
        if update.returncode == 0 and not update.timed_out and not update.truncated:
            try:
                if _applied_result(
                    branch_ref=branch_ref,
                    candidate_oid=candidate_oid,
                    expected_head=expected_head,
                    tree_oid=tree_oid,
                    message_digest=message_digest,
                    cwd=repository_root,
                ):
                    return _apply_success("applied")
            except _CommitPrimitiveFailure:
                pass
            return _mutation_failure("state_changed")

        try:
            if _applied_result(
                branch_ref=branch_ref,
                candidate_oid=candidate_oid,
                expected_head=expected_head,
                tree_oid=tree_oid,
                message_digest=message_digest,
                cwd=repository_root,
            ):
                return _apply_success("already_applied")
        except _CommitPrimitiveFailure:
            return _mutation_failure("state_changed")
        if update.timed_out or update.truncated or update.launch_failed:
            raise _CommitPrimitiveFailure("git_timeout" if update.timed_out else "state_changed")
        raise _CommitPrimitiveFailure("ref_compare_failed")
    except _CommitPrimitiveFailure as error:
        return _mutation_failure(error.reason)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _mutation_failure("input_invalid")
