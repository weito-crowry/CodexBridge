"""Prepared, replayable Git fetch and branch operations for verified workspaces."""

from __future__ import annotations

import hashlib
import re
from typing import Any, cast

from ..git_tools import MAX_GIT_OUTPUT_BYTES, _GitOutput
from .contracts import MAX_OUTPUT_BYTES, canonical_json
from .git_commit import (
    _branch_ref,
    _CommitPrimitiveFailure,
    _ensure_no_git_operation,
    _read_oid,
    _run,
    _stdout,
    _validate_identity_digest,
    _validate_oid,
    _validate_ref,
    _workspace_and_repo,
    _workspace_digest,
)
from .git_push import (
    _output_error,
    _PushFailure,
    _resolve_remote,
    _validate_remote_name,
)
from .git_push import (
    _run as _remote_run,
)

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_PREPARED_DOMAIN = b"codexbridge.workflow.git-prepared-branch.v1\0"
_REMOTE_REFS_DOMAIN = b"codexbridge.workflow.git-remote-refs.v1\0"
_UNCERTAIN_REASONS = frozenset(
    {
        "fetch_failed",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "output_truncated",
        "remote_configuration_changed_after_fetch",
        "state_changed",
    }
)


class _BranchFailure(Exception):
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


def _apply_failure(reason: str, prepared: dict[str, object]) -> dict[str, object]:
    result = _failure(reason)
    result.update(
        {
            "operation": prepared["operation"],
            "operation_identity_digest": prepared["operation_identity_digest"],
            "prepared_digest": prepared["prepared_digest"],
        }
    )
    return result


def _checked_run(
    args: list[str], *, cwd: str, output_limit: int = MAX_GIT_OUTPUT_BYTES
) -> _GitOutput:
    output = _run(args, cwd=cwd, output_limit=output_limit)
    if output.timed_out:
        raise _BranchFailure("git_timeout")
    if output.truncated:
        raise _BranchFailure("output_truncated")
    if output.launch_failed:
        raise _BranchFailure("git_unavailable")
    return output


def _read_local_ref(branch_ref: str, *, cwd: str) -> str | None:
    output = _checked_run(
        [
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{branch_ref}^{{commit}}",
        ],
        cwd=cwd,
        output_limit=128,
    )
    if output.returncode == 1 and output.stdout == b"":
        return None
    if output.returncode != 0:
        raise _BranchFailure("git_failed")
    raw = output.stdout
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    else:
        raise _BranchFailure("output_invalid")
    try:
        oid = raw.decode("ascii", errors="strict").lower()
    except UnicodeDecodeError:
        raise _BranchFailure("output_invalid") from None
    if _OID.fullmatch(oid) is None:
        raise _BranchFailure("output_invalid")
    return oid


def _require_commit(oid: str, *, cwd: str, missing_reason: str) -> str:
    normalized = _validate_oid(oid, reason="base_invalid")
    actual = _read_oid(normalized, cwd=cwd, failure_reason=missing_reason)
    if actual != normalized:
        raise _BranchFailure("base_invalid")
    try:
        object_type = _stdout(["cat-file", "-t", normalized], cwd=cwd, output_limit=128)
    except _CommitPrimitiveFailure as error:
        raise _BranchFailure(error.reason) from None
    if object_type not in {b"commit\n", b"commit\r\n"}:
        raise _BranchFailure("base_not_commit")
    return normalized


def _current_head(*, cwd: str) -> tuple[str | None, str]:
    try:
        branch = _branch_ref(cwd=cwd)
    except _CommitPrimitiveFailure as error:
        if error.reason != "detached_head":
            raise _BranchFailure(error.reason) from None
        branch = None
    try:
        head = _read_oid("HEAD^{commit}", cwd=cwd, failure_reason="unborn_head")
    except _CommitPrimitiveFailure as error:
        raise _BranchFailure(error.reason) from None
    return branch, head.lower()


def _remote_refs_digest(remote: str, *, cwd: str) -> str:
    output = _checked_run(
        [
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            f"refs/remotes/{remote}",
        ],
        cwd=cwd,
    )
    if output.returncode != 0:
        raise _BranchFailure("git_failed")
    return hashlib.sha256(_REMOTE_REFS_DOMAIN + output.stdout).hexdigest()


def _seal(prepared: dict[str, object]) -> dict[str, object]:
    payload = {key: value for key, value in prepared.items() if key != "prepared_digest"}
    prepared["prepared_digest"] = hashlib.sha256(
        _PREPARED_DOMAIN + canonical_json(payload).encode("utf-8")
    ).hexdigest()
    return prepared


def _validate_workspace_and_identity(
    workspace_root: str,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
) -> tuple[str, str, str]:
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
    except _CommitPrimitiveFailure as error:
        raise _BranchFailure(error.reason) from None
    return canonical_workspace, repository_root, operation_identity_digest


def inspect_remote_branch(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    remote: str,
    branch_ref: str,
) -> dict[str, object]:
    """Read the exact remote branch ref without changing local refs or files."""
    try:
        _, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        remote = _validate_remote_name(remote)
        branch_ref = _validate_ref(branch_ref, cwd=repository_root)
        _resolve_remote(remote, cwd=repository_root)
        head = _read_remote_head_any_oid(remote, branch_ref, cwd=repository_root)
        result: dict[str, object] = {
            "version": 1,
            "ok": True,
            "status": "found" if head is not None else "not_found",
            "operation": "inspect_branch",
            "remote": remote,
            "branch_ref": branch_ref,
            "exists": head is not None,
            "head": head,
            "error": None,
        }
        _ensure_result_size(result)
        return result
    except (_BranchFailure, _PushFailure, _CommitPrimitiveFailure) as error:
        return _failure(error.reason)
    except Exception:
        return _failure("input_invalid")


def _read_remote_head_any_oid(remote: str, branch_ref: str, *, cwd: str) -> str | None:
    try:
        output = _remote_run(
            ["ls-remote", "--exit-code", "--refs", "--", remote, branch_ref],
            cwd=cwd,
            output_limit=8192,
            remote_operation=True,
            timeout_seconds=20.0,
        )
    except _PushFailure as push_error:
        raise _BranchFailure(push_error.reason) from None
    output_error = _output_error(output)
    if output_error is not None:
        raise _BranchFailure(output_error)
    if output.returncode == 2 and output.stdout == b"":
        return None
    if output.returncode != 0:
        raise _BranchFailure("remote_unavailable")
    if not output.stdout.endswith(b"\n") or output.stdout.count(b"\n") != 1:
        raise _BranchFailure("remote_response_invalid")
    try:
        oid, separator, reported_ref = (
            output.stdout[:-1].decode("utf-8", errors="strict").partition("\t")
        )
    except UnicodeDecodeError:
        raise _BranchFailure("remote_response_invalid") from None
    if not separator or reported_ref != branch_ref or _OID.fullmatch(oid) is None:
        raise _BranchFailure("remote_response_invalid")
    return oid


def prepare_branch_operation(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    arguments: dict[str, Any],
) -> dict[str, object]:
    """Validate a mutation and seal the exact local/remote precondition."""
    try:
        canonical_workspace, repository_root, operation_identity_digest = (
            _validate_workspace_and_identity(
                workspace_root, allowed_roots, operation_identity_digest
            )
        )
        if type(arguments) is not dict:
            raise _BranchFailure("arguments_invalid")
        operation = arguments.get("operation")
        base: dict[str, object] = {
            "version": 1,
            "ok": True,
            "status": "prepared",
            "operation": operation,
            "operation_identity_digest": operation_identity_digest,
            "workspace_digest": _workspace_digest(canonical_workspace),
            "arguments_sha256": hashlib.sha256(
                canonical_json(arguments).encode("utf-8")
            ).hexdigest(),
            "error": None,
        }
        if operation == "fetch" and set(arguments) == {"operation", "remote"}:
            remote = _validate_remote_name(arguments["remote"])
            remote_digest = _resolve_remote(remote, cwd=repository_root)
            base.update(
                {
                    "remote": remote,
                    "remote_url_digest": remote_digest,
                    "remote_refs_digest_before": _remote_refs_digest(remote, cwd=repository_root),
                }
            )
        elif operation == "create_branch" and set(arguments) == {
            "operation",
            "branch_ref",
            "base_oid",
        }:
            branch_ref = _validate_ref(arguments["branch_ref"], cwd=repository_root)
            base_oid = _require_commit(
                arguments["base_oid"], cwd=repository_root, missing_reason="base_unavailable"
            )
            current = _read_local_ref(branch_ref, cwd=repository_root)
            if current is not None:
                if current != base_oid:
                    raise _BranchFailure("branch_conflict")
                base.update(
                    {
                        "status": "already_exists",
                        "branch_ref": branch_ref,
                        "base_oid": base_oid,
                        "prepared_digest": None,
                    }
                )
                return base
            base.update({"branch_ref": branch_ref, "base_oid": base_oid})
        elif operation == "switch_branch" and set(arguments) == {
            "operation",
            "branch_ref",
            "expected_head",
        }:
            branch_ref = _validate_ref(arguments["branch_ref"], cwd=repository_root)
            expected_head = _require_commit(
                arguments["expected_head"], cwd=repository_root, missing_reason="head_unavailable"
            )
            target_head = _read_local_ref(branch_ref, cwd=repository_root)
            if target_head is None:
                raise _BranchFailure("branch_not_found")
            if target_head != expected_head:
                raise _BranchFailure("head_mismatch")
            current_branch, current_head = _current_head(cwd=repository_root)
            if current_branch == branch_ref and current_head == expected_head:
                base.update(
                    {
                        "status": "already_on_branch",
                        "branch_ref": branch_ref,
                        "expected_head": expected_head,
                        "prepared_digest": None,
                    }
                )
                return base
            base.update(
                {
                    "branch_ref": branch_ref,
                    "expected_head": expected_head,
                    "previous_branch_ref": current_branch,
                    "previous_head": current_head,
                }
            )
        else:
            raise _BranchFailure("arguments_invalid")
        return _seal(base)
    except (_BranchFailure, _PushFailure, _CommitPrimitiveFailure) as error:
        return _failure(error.reason)
    except Exception:
        return _failure("input_invalid")


def apply_prepared_branch_operation(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    arguments: dict[str, Any],
) -> dict[str, object]:
    """Apply one mutation with compare-and-set and state-based replay reconciliation."""
    sealed: dict[str, object] | None = None
    try:
        canonical_workspace, repository_root, operation_identity_digest = (
            _validate_workspace_and_identity(
                workspace_root, allowed_roots, operation_identity_digest
            )
        )
        sealed = _validate_prepared(
            prepared,
            canonical_workspace=canonical_workspace,
            operation_identity_digest=operation_identity_digest,
            arguments=arguments,
        )
        operation = cast(str, sealed["operation"])
        result: dict[str, object]
        if operation == "fetch":
            remote = cast(str, sealed["remote"])
            if _resolve_remote(remote, cwd=repository_root) != sealed["remote_url_digest"]:
                raise _BranchFailure("remote_configuration_changed")
            if (
                _remote_refs_digest(remote, cwd=repository_root)
                != sealed["remote_refs_digest_before"]
            ):
                raise _BranchFailure("state_changed")
            else:
                fetch = _remote_run(
                    ["fetch", "--no-prune", "--", remote],
                    cwd=repository_root,
                    output_limit=MAX_GIT_OUTPUT_BYTES,
                    remote_operation=True,
                    timeout_seconds=120.0,
                )
                fetch_error = _output_error(fetch)
                if fetch_error is not None:
                    raise _BranchFailure(fetch_error)
                if fetch.returncode != 0:
                    raise _BranchFailure("fetch_failed")
                if _resolve_remote(remote, cwd=repository_root) != sealed["remote_url_digest"]:
                    raise _BranchFailure("remote_configuration_changed_after_fetch")
                result = _success(sealed, "fetched")
        elif operation == "create_branch":
            branch_ref = cast(str, sealed["branch_ref"])
            base_oid = cast(str, sealed["base_oid"])
            current = _read_local_ref(branch_ref, cwd=repository_root)
            if current == base_oid:
                result = _success(sealed, "already_applied")
            elif current is not None:
                raise _BranchFailure("branch_conflict")
            else:
                zero_oid = "0" * len(base_oid)
                output = _checked_run(
                    ["update-ref", branch_ref, base_oid, zero_oid],
                    cwd=repository_root,
                    output_limit=256,
                )
                if output.returncode != 0:
                    current_after = _read_local_ref(branch_ref, cwd=repository_root)
                    if current_after == base_oid:
                        result = _success(sealed, "already_applied")
                    elif current_after is not None:
                        raise _BranchFailure("branch_conflict")
                    else:
                        raise _BranchFailure("ref_compare_failed")
                else:
                    if _read_local_ref(branch_ref, cwd=repository_root) != base_oid:
                        raise _BranchFailure("state_changed")
                    result = _success(sealed, "created")
        elif operation == "switch_branch":
            branch_ref = cast(str, sealed["branch_ref"])
            expected_head = cast(str, sealed["expected_head"])
            current_branch, current_head = _current_head(cwd=repository_root)
            if current_branch == branch_ref and current_head == expected_head:
                result = _success(sealed, "already_applied")
            else:
                if (
                    current_branch != sealed["previous_branch_ref"]
                    or current_head != sealed["previous_head"]
                ):
                    raise _BranchFailure("state_changed")
                if _read_local_ref(branch_ref, cwd=repository_root) != expected_head:
                    raise _BranchFailure("head_mismatch")
                try:
                    _ensure_no_git_operation(cwd=repository_root)
                except _CommitPrimitiveFailure as error:
                    raise _BranchFailure(error.reason) from None
                short_name = branch_ref.removeprefix("refs/heads/")
                switch = _checked_run(["switch", "--", short_name], cwd=repository_root)
                if switch.returncode != 0:
                    branch_after, head_after = _current_head(cwd=repository_root)
                    if branch_after == branch_ref and head_after == expected_head:
                        result = _success(sealed, "already_applied")
                    else:
                        raise _BranchFailure("switch_conflict")
                else:
                    branch_after, head_after = _current_head(cwd=repository_root)
                    if branch_after != branch_ref or head_after != expected_head:
                        raise _BranchFailure("state_changed")
                    result = _success(sealed, "switched")
        else:
            raise _BranchFailure("prepared_invalid")
        _ensure_result_size(result)
        return result
    except (_BranchFailure, _PushFailure, _CommitPrimitiveFailure) as error:
        if sealed is not None:
            return _apply_failure(error.reason, sealed)
        return _failure(error.reason)
    except Exception:
        if sealed is not None:
            return _apply_failure("input_invalid", sealed)
        return _failure("input_invalid")


def _validate_prepared(
    prepared: object,
    *,
    canonical_workspace: str,
    operation_identity_digest: str,
    arguments: dict[str, Any],
) -> dict[str, object]:
    if type(prepared) is not dict:
        raise _BranchFailure("prepared_invalid")
    value = cast(dict[str, object], prepared)
    digest = value.get("prepared_digest")
    payload = {key: item for key, item in value.items() if key != "prepared_digest"}
    expected_digest = hashlib.sha256(
        _PREPARED_DOMAIN + canonical_json(payload).encode("utf-8")
    ).hexdigest()
    if (
        value.get("version") != 1
        or value.get("ok") is not True
        or value.get("status") != "prepared"
        or value.get("operation") not in {"fetch", "create_branch", "switch_branch"}
        or value.get("operation_identity_digest") != operation_identity_digest
        or value.get("workspace_digest") != _workspace_digest(canonical_workspace)
        or value.get("arguments_sha256")
        != hashlib.sha256(canonical_json(arguments).encode("utf-8")).hexdigest()
        or type(value.get("arguments_sha256")) is not str
        or _SHA256.fullmatch(cast(str, value["arguments_sha256"])) is None
        or digest != expected_digest
    ):
        raise _BranchFailure("prepared_digest_mismatch")
    return value


def _success(prepared: dict[str, object], status: str) -> dict[str, object]:
    result: dict[str, object] = {
        "version": 1,
        "ok": True,
        "status": status,
        "operation": prepared["operation"],
        "operation_identity_digest": prepared["operation_identity_digest"],
        "prepared_digest": prepared["prepared_digest"],
        "error": None,
    }
    for key in (
        "remote",
        "branch_ref",
        "base_oid",
        "expected_head",
        "previous_branch_ref",
        "previous_head",
    ):
        if key in prepared:
            result[key] = prepared[key]
    _ensure_result_size(result)
    return result


def _ensure_result_size(result: dict[str, object]) -> None:
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _BranchFailure("result_too_large")


__all__ = [
    "apply_prepared_branch_operation",
    "inspect_remote_branch",
    "prepare_branch_operation",
]
