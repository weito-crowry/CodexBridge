"""Prepared and replayable explicit Git index staging for D7."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO, cast

from ..git_tools import MAX_GIT_OUTPUT_BYTES
from .contracts import MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, canonical_json
from .git_commit import (
    _INDEX_DOMAIN,
    _CommitPrimitiveFailure,
    _git_index_path,
    _parse_index_entries,
    _run,
    _stdout,
    _validate_identity_digest,
    _validate_oid,
    _validate_ref,
    _validate_repo_path,
    _validate_staged_paths,
    _workspace_and_repo,
    _workspace_digest,
    inspect_staged_index,
)
from .git_observation import _ObservationFailure, _parse_nul_paths

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_PREPARED_DOMAIN = b"codexbridge.workflow.git-prepared-stage.v1\0"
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
        "before_index_fingerprint",
        "after_index_fingerprint",
        "paths",
        "delta",
        "prepared_digest",
        "error",
    }
)
_DELTA_KEYS = frozenset({"path", "deleted", "mode", "oid"})
_UNCERTAIN_REASONS = frozenset(
    {"git_timeout", "output_truncated", "git_unavailable", "git_failed", "state_changed"}
)


class _StageFailure(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _failure(reason: str, *, unknown: bool | None = None) -> dict[str, object]:
    uncertain = reason in _UNCERTAIN_REASONS if unknown is None else unknown
    return {
        "version": 1,
        "ok": False,
        "status": "unknown" if uncertain else "precondition_failed",
        "error": reason,
    }


def _capture(workspace_root: str, allowed_roots: tuple[str, ...]) -> dict[str, object]:
    snapshot = inspect_staged_index(workspace_root, allowed_roots=allowed_roots)
    if type(snapshot) is not dict or snapshot.get("ok") is not True:
        reason = snapshot.get("error") if type(snapshot) is dict else None
        raise _StageFailure(reason if type(reason) is str else "output_invalid")
    return snapshot


def _read_index(
    *, cwd: str, index_file: str | None = None
) -> tuple[bytes, dict[str, tuple[str, str]]]:
    overrides = None if index_file is None else {"GIT_INDEX_FILE": index_file}
    raw = _stdout(["ls-files", "--stage", "-z"], cwd=cwd, env_overrides=overrides)
    try:
        records = _parse_index_entries(raw)
    except _CommitPrimitiveFailure as error:
        raise _StageFailure(error.reason) from None
    return raw, {path: (mode, oid) for path, mode, oid in records}


def _fingerprint(raw: bytes) -> str:
    return hashlib.sha256(_INDEX_DOMAIN + raw).hexdigest()


def _validate_paths(value: object) -> list[str]:
    try:
        paths = _validate_staged_paths(value)
    except _CommitPrimitiveFailure as error:
        raise _StageFailure(
            "paths_invalid" if error.reason == "staged_paths_invalid" else error.reason
        ) from None
    if not paths:
        raise _StageFailure("empty_paths")
    if len(canonical_json(paths).encode("utf-8")) > MAX_INPUT_BYTES:
        raise _StageFailure("input_too_large")
    for path in paths:
        if any(part.casefold() == ".git" for part in path.split("/")):
            raise _StageFailure("path_invalid")
    return paths


def _reject_symlink_components(repository_root: str, path: str) -> None:
    current = Path(repository_root)
    parts = path.split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            entry = current.lstat()
        except FileNotFoundError:
            return
        except (OSError, RuntimeError):
            raise _StageFailure("path_invalid") from None
        if stat.S_ISLNK(entry.st_mode):
            raise _StageFailure("symlink_unsupported")
        if index < len(parts) - 1 and not stat.S_ISDIR(entry.st_mode):
            raise _StageFailure("path_invalid")
    if stat.S_ISDIR(entry.st_mode):
        raise _StageFailure("directory_path_unsupported")


def _check_scope(
    paths: list[str],
    snapshot: dict[str, object],
    entries: dict[str, tuple[str, str]],
    repository_root: str,
) -> None:
    changed_paths = set(cast(list[str], snapshot["unstaged_paths"])) | set(
        cast(list[str], snapshot["untracked_paths"])
    )
    for path in paths:
        if any(item.startswith(path + "/") for item in changed_paths):
            raise _StageFailure("directory_path_unsupported")
        if path not in changed_paths:
            raise _StageFailure("path_not_changed")
        _reject_symlink_components(repository_root, path)
        current = entries.get(path)
        if current is not None and current[0] not in {"100644", "100755"}:
            raise _StageFailure("file_mode_unsupported")


def _index_diff_paths(*, cwd: str, head: str, index_file: str) -> list[str]:
    raw = _stdout(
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
        cwd=cwd,
        env_overrides={"GIT_INDEX_FILE": index_file},
        output_limit=MAX_GIT_OUTPUT_BYTES,
    )
    try:
        return _parse_nul_paths(raw)
    except _ObservationFailure as error:
        raise _StageFailure(error.reason) from None


def _verify_blob(oid: str, *, cwd: str) -> None:
    object_type = _stdout(["cat-file", "-t", oid], cwd=cwd, output_limit=128)
    if object_type not in {b"blob\n", b"blob\r\n"}:
        raise _StageFailure("candidate_invalid")


def _make_delta(
    before: dict[str, tuple[str, str]],
    after: dict[str, tuple[str, str]],
    paths: list[str],
    *,
    oid_length: int,
    cwd: str,
) -> list[dict[str, object]]:
    changed_entries = {
        path for path in before.keys() | after.keys() if before.get(path) != after.get(path)
    }
    if changed_entries != set(paths):
        raise _StageFailure("stage_delta_mismatch")
    delta: list[dict[str, object]] = []
    for path in paths:
        entry = after.get(path)
        if entry is None:
            if path not in before:
                raise _StageFailure("stage_delta_mismatch")
            delta.append({"path": path, "deleted": True, "mode": "0", "oid": "0" * oid_length})
            continue
        mode, oid = entry
        if mode not in {"100644", "100755"} or _OID.fullmatch(oid) is None:
            raise _StageFailure("file_mode_unsupported")
        if len(oid) != oid_length:
            raise _StageFailure("output_invalid")
        _verify_blob(oid, cwd=cwd)
        delta.append({"path": path, "deleted": False, "mode": mode, "oid": oid})
    return delta


def _seal(prepared: dict[str, object]) -> dict[str, object]:
    digest = hashlib.sha256(_PREPARED_DOMAIN + canonical_json(prepared).encode("utf-8")).hexdigest()
    sealed = {**prepared, "prepared_digest": digest}
    if len(canonical_json(sealed).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _StageFailure("result_too_large")
    return sealed


def _prepared_payload(prepared: dict[str, object]) -> dict[str, object]:
    payload = dict(prepared)
    payload.pop("prepared_digest", None)
    return payload


def prepare_stage_paths(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    branch_ref: str,
    expected_head: str,
    index_fingerprint: str,
    paths: list[str],
) -> dict[str, object]:
    """Prepare an exact staged index delta on a disposable copy of the index."""
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        branch_ref = _validate_ref(branch_ref, cwd=repository_root)
        expected_head = _validate_oid(expected_head, reason="head_invalid")
        if type(index_fingerprint) is not str or _SHA256.fullmatch(index_fingerprint) is None:
            raise _StageFailure("index_fingerprint_invalid")
        paths = _validate_paths(paths)
        request = {"operation": "stage_paths", "paths": paths}
        if len(canonical_json(request).encode("utf-8")) > MAX_INPUT_BYTES:
            raise _StageFailure("input_too_large")

        before_snapshot = _capture(workspace_root, allowed_roots)
        if before_snapshot["branch_ref"] != branch_ref:
            raise _StageFailure("branch_mismatch")
        if before_snapshot["head"] != expected_head:
            raise _StageFailure("head_mismatch")
        if before_snapshot["index_fingerprint"] != index_fingerprint:
            raise _StageFailure("index_fingerprint_mismatch")
        if before_snapshot["staged_paths"]:
            raise _StageFailure("index_not_empty")

        before_raw, before_entries = _read_index(cwd=repository_root)
        if _fingerprint(before_raw) != index_fingerprint:
            raise _StageFailure("state_changed")
        _check_scope(paths, before_snapshot, before_entries, repository_root)
        index_path = _git_index_path(cwd=repository_root)

        with tempfile.TemporaryDirectory(prefix="cbs-") as temp_root:
            temp_index = Path(temp_root) / "index"
            pathspec_file = Path(temp_root) / "paths.nul"
            shutil.copyfile(index_path, temp_index)
            pathspec_file.write_bytes(b"".join(path.encode("utf-8") + b"\0" for path in paths))
            copied_raw, copied_entries = _read_index(
                cwd=repository_root, index_file=os.fspath(temp_index)
            )
            if copied_raw != before_raw or copied_entries != before_entries:
                raise _StageFailure("state_changed")

            output = _run(
                [
                    "--literal-pathspecs",
                    "add",
                    "-A",
                    f"--pathspec-from-file={pathspec_file}",
                    "--pathspec-file-nul",
                ],
                cwd=repository_root,
                output_limit=4096,
                env_overrides={"GIT_INDEX_FILE": os.fspath(temp_index)},
            )
            if output.timed_out:
                raise _StageFailure("git_timeout")
            if output.truncated:
                raise _StageFailure("output_truncated")
            if output.launch_failed:
                raise _StageFailure("git_unavailable")
            if output.returncode != 0:
                raise _StageFailure("git_failed")

            after_raw, after_entries = _read_index(
                cwd=repository_root, index_file=os.fspath(temp_index)
            )
            diff_paths = _index_diff_paths(
                cwd=repository_root,
                head=expected_head,
                index_file=os.fspath(temp_index),
            )
            if diff_paths != paths:
                raise _StageFailure("stage_delta_mismatch")
            delta = _make_delta(
                before_entries,
                after_entries,
                paths,
                oid_length=len(expected_head),
                cwd=repository_root,
            )

        current = _capture(workspace_root, allowed_roots)
        if (
            current.get("branch_ref") != branch_ref
            or current.get("head") != expected_head
            or current.get("index_fingerprint") != index_fingerprint
            or current.get("staged_paths") != []
        ):
            raise _StageFailure("state_changed")
        prepared: dict[str, object] = {
            "version": 1,
            "ok": True,
            "status": "prepared",
            "operation": "stage_paths",
            "operation_identity_digest": operation_identity_digest,
            "workspace_digest": _workspace_digest(canonical_workspace),
            "branch_ref": branch_ref,
            "expected_head": expected_head,
            "before_index_fingerprint": index_fingerprint,
            "after_index_fingerprint": _fingerprint(after_raw),
            "paths": paths,
            "delta": delta,
            "error": None,
        }
        return _seal(prepared)
    except _StageFailure as error:
        return _failure(error.reason)
    except _CommitPrimitiveFailure as error:
        return _failure(error.reason)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _failure("input_invalid")


def _validate_prepared_stage(
    value: object,
    *,
    canonical_workspace: str,
    operation_identity_digest: str,
) -> dict[str, object]:
    if type(value) is not dict or frozenset(value) != _PREPARED_KEYS:
        raise _StageFailure("prepared_invalid")
    prepared = cast(dict[str, object], value)
    if (
        type(prepared.get("version")) is not int
        or prepared.get("version") != 1
        or prepared.get("ok") is not True
        or prepared.get("status") != "prepared"
        or prepared.get("operation") != "stage_paths"
        or prepared.get("error") is not None
    ):
        raise _StageFailure("prepared_invalid")
    if len(canonical_json(prepared).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _StageFailure("prepared_invalid")
    if prepared.get("operation_identity_digest") != operation_identity_digest:
        raise _StageFailure("operation_identity_mismatch")
    if prepared.get("workspace_digest") != _workspace_digest(canonical_workspace):
        raise _StageFailure("workspace_identity_mismatch")
    for key in ("operation_identity_digest", "workspace_digest", "prepared_digest"):
        if (
            type(prepared.get(key)) is not str
            or _SHA256.fullmatch(cast(str, prepared[key])) is None
        ):
            raise _StageFailure("prepared_invalid")
    for key in ("before_index_fingerprint", "after_index_fingerprint"):
        if (
            type(prepared.get(key)) is not str
            or _SHA256.fullmatch(cast(str, prepared[key])) is None
        ):
            raise _StageFailure("prepared_invalid")
    if prepared["before_index_fingerprint"] == prepared["after_index_fingerprint"]:
        raise _StageFailure("prepared_invalid")
    try:
        expected_head = _validate_oid(prepared.get("expected_head"), reason="prepared_invalid")
        paths = _validate_paths(prepared.get("paths"))
    except _CommitPrimitiveFailure as error:
        raise _StageFailure("prepared_invalid") from error
    if expected_head != prepared.get("expected_head"):
        raise _StageFailure("prepared_invalid")
    if type(prepared.get("branch_ref")) is not str or not cast(
        str, prepared["branch_ref"]
    ).startswith("refs/heads/"):
        raise _StageFailure("prepared_invalid")
    delta = prepared.get("delta")
    if type(delta) is not list or len(delta) != len(paths):
        raise _StageFailure("prepared_invalid")
    if [entry.get("path") for entry in delta if type(entry) is dict] != paths:
        raise _StageFailure("prepared_invalid")
    zero_oid = "0" * len(expected_head)
    for entry in delta:
        if type(entry) is not dict or frozenset(entry) != _DELTA_KEYS:
            raise _StageFailure("prepared_invalid")
        path = _validate_repo_path(entry.get("path"))
        if path not in paths or type(entry.get("deleted")) is not bool:
            raise _StageFailure("prepared_invalid")
        mode = entry.get("mode")
        oid = entry.get("oid")
        if entry["deleted"]:
            if mode != "0" or oid != zero_oid:
                raise _StageFailure("prepared_invalid")
        elif (
            mode not in {"100644", "100755"}
            or type(oid) is not str
            or _OID.fullmatch(oid) is None
            or len(oid) != len(expected_head)
        ):
            raise _StageFailure("prepared_invalid")
    expected_digest = hashlib.sha256(
        _PREPARED_DOMAIN + canonical_json(_prepared_payload(prepared)).encode("utf-8")
    ).hexdigest()
    if prepared["prepared_digest"] != expected_digest:
        raise _StageFailure("prepared_digest_mismatch")
    return prepared


def verify_prepared_stage_binding(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    branch_ref: object,
    expected_head: object,
    index_fingerprint: object,
    paths: object,
) -> dict[str, object]:
    operation_identity_digest = _validate_identity_digest(operation_identity_digest)
    canonical_workspace, _repository_root = _workspace_and_repo(workspace_root, allowed_roots)
    sealed = _validate_prepared_stage(
        prepared,
        canonical_workspace=canonical_workspace,
        operation_identity_digest=operation_identity_digest,
    )
    expected_head = _validate_oid(expected_head, reason="head_invalid")
    normalized_paths = _validate_paths(paths)
    if (
        sealed.get("branch_ref") != branch_ref
        or sealed.get("expected_head") != expected_head
        or sealed.get("before_index_fingerprint") != index_fingerprint
        or sealed.get("paths") != normalized_paths
    ):
        raise _StageFailure("prepared_request_mismatch")
    return dict(sealed)


def _matches_before(snapshot: dict[str, object], prepared: dict[str, object]) -> bool:
    return (
        snapshot.get("branch_ref") == prepared["branch_ref"]
        and snapshot.get("head") == prepared["expected_head"]
        and snapshot.get("index_fingerprint") == prepared["before_index_fingerprint"]
        and snapshot.get("staged_paths") == []
    )


def _matches_after(
    snapshot: dict[str, object],
    entries: dict[str, tuple[str, str]],
    prepared: dict[str, object],
) -> bool:
    if (
        snapshot.get("branch_ref") != prepared["branch_ref"]
        or snapshot.get("head") != prepared["expected_head"]
        or snapshot.get("index_fingerprint") != prepared["after_index_fingerprint"]
        or snapshot.get("staged_paths") != prepared["paths"]
    ):
        return False
    for delta in cast(list[dict[str, object]], prepared["delta"]):
        path = cast(str, delta["path"])
        entry = entries.get(path)
        if delta["deleted"]:
            if entry is not None:
                return False
        elif entry != (delta["mode"], delta["oid"]):
            return False
    return True


def _index_info_bytes(prepared: dict[str, object]) -> bytes:
    delta = cast(list[dict[str, object]], prepared["delta"])
    deletions = [entry for entry in delta if entry["deleted"]]
    additions = [entry for entry in delta if not entry["deleted"]]
    records = bytearray()
    for entry in (*deletions, *additions):
        path = cast(str, entry["path"]).encode("utf-8", errors="strict")
        record = f"{entry['mode']} {entry['oid']}\t".encode("ascii") + path + b"\0"
        records.extend(record)
    if len(records) > MAX_INPUT_BYTES:
        raise _StageFailure("input_too_large")
    return bytes(records)


def _after_apply(
    workspace_root: str,
    allowed_roots: tuple[str, ...],
    prepared: dict[str, object],
) -> tuple[bool, dict[str, object] | None]:
    try:
        snapshot = _capture(workspace_root, allowed_roots)
        _canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        _raw, entries = _read_index(cwd=repository_root)
    except (_StageFailure, _CommitPrimitiveFailure) as error:
        reason = error.reason if isinstance(error, _StageFailure) else error.reason
        return False, _failure(reason, unknown=True)
    return _matches_after(snapshot, entries, prepared), snapshot


def apply_prepared_stage(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
) -> dict[str, object]:
    """Apply only the sealed entry delta through Git's standard index lock."""
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        sealed = _validate_prepared_stage(
            prepared,
            canonical_workspace=canonical_workspace,
            operation_identity_digest=operation_identity_digest,
        )
        branch_ref = _validate_ref(sealed["branch_ref"], cwd=repository_root)
        snapshot = _capture(workspace_root, allowed_roots)
        raw, entries = _read_index(cwd=repository_root)
        if _matches_after(snapshot, entries, sealed):
            return {"version": 1, "ok": True, "status": "already_applied", "error": None}
        if not _matches_before(snapshot, sealed):
            raise _StageFailure("state_changed")
        if _fingerprint(raw) != sealed["before_index_fingerprint"]:
            raise _StageFailure("state_changed")
        if snapshot.get("branch_ref") != branch_ref:
            raise _StageFailure("branch_changed")

        for entry in cast(list[dict[str, object]], sealed["delta"]):
            if entry["deleted"] is False:
                _verify_blob(cast(str, entry["oid"]), cwd=repository_root)
        index_info = _index_info_bytes(sealed)
        with tempfile.TemporaryDirectory(prefix="cbs-") as temp_root:
            index_info_path = Path(temp_root) / "index-info.nul"
            index_info_path.write_bytes(index_info)
            with index_info_path.open("rb") as index_info_file:
                output = _run(
                    ["update-index", "-z", "--index-info"],
                    cwd=repository_root,
                    output_limit=4096,
                    stdin_file=cast(BinaryIO, index_info_file),
                )
        if output.timed_out or output.truncated or output.launch_failed:
            reconciled, _snapshot = _after_apply(workspace_root, allowed_roots, sealed)
            if reconciled:
                return {"version": 1, "ok": True, "status": "already_applied", "error": None}
            reason = (
                "git_timeout"
                if output.timed_out
                else "output_truncated"
                if output.truncated
                else "git_unavailable"
            )
            raise _StageFailure(reason)
        if output.returncode != 0:
            reconciled, _snapshot = _after_apply(workspace_root, allowed_roots, sealed)
            if reconciled:
                return {"version": 1, "ok": True, "status": "already_applied", "error": None}
            raise _StageFailure("git_failed")

        reconciled, after_snapshot = _after_apply(workspace_root, allowed_roots, sealed)
        if not reconciled or after_snapshot is None:
            raise _StageFailure("state_changed")
        return {"version": 1, "ok": True, "status": "applied", "error": None}
    except _StageFailure as error:
        return _failure(error.reason)
    except _CommitPrimitiveFailure as error:
        return _failure(error.reason)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _failure("input_invalid")


__all__ = [
    "apply_prepared_stage",
    "prepare_stage_paths",
    "verify_prepared_stage_binding",
]
