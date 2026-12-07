"""Prepared, replayable non-forced Git pushes for verified Workflow workspaces."""

from __future__ import annotations

import hashlib
import re
from typing import cast
from urllib.parse import urlsplit

from ..git_tools import MAX_GIT_OUTPUT_BYTES, _GitOutput, _run_git
from .contracts import MAX_OUTPUT_BYTES, canonical_json
from .git_commit import (
    _branch_ref,
    _CommitPrimitiveFailure,
    _read_oid,
    _validate_identity_digest,
    _validate_oid,
    _validate_ref,
    _workspace_and_repo,
    _workspace_digest,
)
from .git_observation import _GIT_NETWORK_DISABLED_ENV, _GIT_REDIRECT_ENV

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_SCP_REMOTE = re.compile(r"(?:[^/@:\s]+@)?[^/:\s]+:.+\Z", re.ASCII)
_PREPARED_DOMAIN = b"codexbridge.workflow.git-prepared-push.v1\0"
_URL_DOMAIN = b"codexbridge.workflow.git-push-url.v1\0"
_NO_REMOTE_ENV = {**_GIT_NETWORK_DISABLED_ENV, "GIT_NO_REPLACE_OBJECTS": "1"}
_REMOTE_PROTOCOL_ENV = {
    **_NO_REMOTE_ENV,
    "GIT_ALLOW_PROTOCOL": "file:https:ssh",
}
_UNCERTAIN_REASONS = frozenset(
    {
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "output_truncated",
        "push_failed",
        "remote_configuration_changed_after_push",
        "remote_head_changed",
        "remote_response_invalid",
        "remote_unavailable",
        "state_changed",
    }
)
_PREPARED_KEYS = frozenset(
    {
        "version",
        "ok",
        "status",
        "operation",
        "operation_identity_digest",
        "workspace_digest",
        "remote",
        "remote_url_digest",
        "branch_ref",
        "expected_head",
        "expected_remote_head",
        "observed_remote_head",
        "candidate_oid",
        "prepared_digest",
        "error",
    }
)


class _PushFailure(Exception):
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


def _run(
    args: list[str],
    *,
    cwd: str,
    output_limit: int = MAX_GIT_OUTPUT_BYTES,
    remote_operation: bool = False,
    timeout_seconds: float = 8.0,
) -> _GitOutput:
    return _run_git(
        ["--no-pager", *args],
        cwd=cwd,
        output_limit=output_limit,
        unset_env=_GIT_REDIRECT_ENV,
        env_overrides=dict(_REMOTE_PROTOCOL_ENV if remote_operation else _NO_REMOTE_ENV),
        timeout_seconds=timeout_seconds,
    )


def _output_error(output: _GitOutput) -> str | None:
    if output.timed_out:
        return "git_timeout"
    if output.truncated:
        return "output_truncated"
    if output.launch_failed:
        return "git_unavailable"
    return None


def _decode_lines(raw: bytes) -> list[str]:
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _PushFailure("remote_configuration_unsupported") from None
    if "\x00" in text:
        raise _PushFailure("remote_configuration_unsupported")
    lines = text.splitlines()
    if any("\r" in line or "\n" in line for line in lines):
        raise _PushFailure("remote_configuration_unsupported")
    return lines


def _validate_remote_name(value: object) -> str:
    if (
        type(value) is not str
        or _REMOTE_NAME.fullmatch(value) is None
        or value in {".", ".."}
        or value.endswith(".")
        or ".." in value
    ):
        raise _PushFailure("remote_invalid")
    return value


def _validate_remote_url(value: str) -> None:
    if not value or "\x00" in value or value.startswith("-"):
        raise _PushFailure("remote_configuration_unsupported")
    if re.match(r"^[A-Za-z]:[\\/]", value, re.ASCII):
        return
    parsed = urlsplit(value)
    if parsed.scheme:
        if parsed.scheme.lower() not in {"https", "ssh", "file"}:
            raise _PushFailure("remote_transport_unsupported")
        if parsed.scheme.lower() != "file" and not parsed.netloc:
            raise _PushFailure("remote_configuration_unsupported")
        return
    if _SCP_REMOTE.fullmatch(value) is not None:
        return
    if value.startswith(("/", "./", "../")) or ":" not in value:
        return
    raise _PushFailure("remote_configuration_unsupported")


def _config_values(key: str, *, cwd: str, boolean: bool = False) -> list[str]:
    args = ["config"]
    if boolean:
        args.append("--bool")
    args.extend(["--null", "--get-all", key])
    output = _run(args, cwd=cwd, output_limit=4096)
    error = _output_error(output)
    if error is not None:
        raise _PushFailure(error)
    if output.returncode == 1 and output.stdout == b"":
        return []
    if output.returncode != 0 or not output.stdout.endswith(b"\0"):
        raise _PushFailure("remote_configuration_unsupported")
    records = output.stdout[:-1].split(b"\0")
    try:
        return [record.decode("utf-8", errors="strict") for record in records]
    except UnicodeDecodeError:
        raise _PushFailure("remote_configuration_unsupported") from None


def _resolve_remote(remote: str, *, cwd: str) -> str:
    fetch = _run(["remote", "get-url", "--all", remote], cwd=cwd, output_limit=8192)
    error = _output_error(fetch)
    if error is not None:
        raise _PushFailure(error)
    if fetch.returncode != 0:
        raise _PushFailure("remote_not_configured")
    fetch_urls = _decode_lines(fetch.stdout)

    push = _run(["remote", "get-url", "--all", "--push", remote], cwd=cwd, output_limit=8192)
    error = _output_error(push)
    if error is not None:
        raise _PushFailure(error)
    if push.returncode != 0:
        raise _PushFailure("remote_not_configured")
    push_urls = _decode_lines(push.stdout)
    if len(fetch_urls) != 1 or len(push_urls) != 1 or fetch_urls != push_urls:
        raise _PushFailure("remote_configuration_unsupported")
    _validate_remote_url(fetch_urls[0])

    mirror_values = _config_values(f"remote.{remote}.mirror", cwd=cwd, boolean=True)
    if any(value == "true" for value in mirror_values):
        raise _PushFailure("remote_configuration_unsupported")
    for key in ("push.pushOption", f"remote.{remote}.pushOption"):
        if _config_values(key, cwd=cwd):
            raise _PushFailure("remote_configuration_unsupported")
    digest = hashlib.sha256(
        _URL_DOMAIN + fetch_urls[0].encode("utf-8", errors="strict")
    ).hexdigest()
    return digest


def _read_remote_head(remote: str, branch_ref: str, *, cwd: str, oid_length: int) -> str | None:
    output = _run(
        ["ls-remote", "--exit-code", "--refs", "--", remote, branch_ref],
        cwd=cwd,
        output_limit=8192,
        remote_operation=True,
        timeout_seconds=20.0,
    )
    error = _output_error(output)
    if error is not None:
        raise _PushFailure(error)
    if output.returncode == 2 and output.stdout == b"":
        return None
    if output.returncode != 0:
        raise _PushFailure("remote_unavailable")
    try:
        text = output.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _PushFailure("remote_response_invalid") from None
    if not text.endswith("\n") or text.count("\n") != 1:
        raise _PushFailure("remote_response_invalid")
    oid, separator, reported_ref = text[:-1].partition("\t")
    if (
        not separator
        or reported_ref != branch_ref
        or _OID.fullmatch(oid) is None
        or len(oid) != oid_length
    ):
        raise _PushFailure("remote_response_invalid")
    return oid


def _local_branch_and_head(*, cwd: str) -> tuple[str, str]:
    try:
        branch = _branch_ref(cwd=cwd)
        head = _read_oid("HEAD^{commit}", cwd=cwd, failure_reason="unborn_head")
    except _CommitPrimitiveFailure as error:
        raise _PushFailure(error.reason) from None
    return branch, head


def _commit_exists(commit_oid: str, *, cwd: str) -> bool:
    output = _run(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit_oid}^{{commit}}"],
        cwd=cwd,
        output_limit=256,
    )
    error = _output_error(output)
    if error is not None:
        raise _PushFailure(error)
    if output.returncode == 0:
        raw = output.stdout
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith(b"\n"):
            raw = raw[:-1]
        else:
            raise _PushFailure("git_failed")
        try:
            reported_oid = raw.decode("ascii", errors="strict")
        except UnicodeDecodeError:
            raise _PushFailure("git_failed") from None
        if reported_oid != commit_oid:
            raise _PushFailure("git_failed")
        return True
    if output.returncode == 1:
        return False
    raise _PushFailure("git_failed")


def _is_ancestor(ancestor_oid: str, candidate_oid: str, *, cwd: str) -> bool:
    if not _commit_exists(ancestor_oid, cwd=cwd):
        return False
    output = _run(
        ["merge-base", "--is-ancestor", ancestor_oid, candidate_oid],
        cwd=cwd,
        output_limit=256,
    )
    error = _output_error(output)
    if error is not None:
        raise _PushFailure(error)
    if output.returncode == 0:
        return True
    if output.returncode == 1:
        return False
    raise _PushFailure("git_failed")


def _validate_remote_precondition(
    *,
    actual: str | None,
    expected: str | None,
    candidate_oid: str,
    cwd: str,
) -> None:
    if actual != expected:
        if expected == candidate_oid and actual == candidate_oid:
            return
        raise _PushFailure("remote_head_mismatch")
    if actual is not None and actual != candidate_oid:
        if not _is_ancestor(actual, candidate_oid, cwd=cwd):
            raise _PushFailure("remote_head_not_ancestor")


def _seal(prepared: dict[str, object]) -> dict[str, object]:
    digest = hashlib.sha256(_PREPARED_DOMAIN + canonical_json(prepared).encode("utf-8")).hexdigest()
    sealed = {**prepared, "prepared_digest": digest}
    if len(canonical_json(sealed).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _PushFailure("result_too_large")
    return sealed


def _prepared_payload(prepared: dict[str, object]) -> dict[str, object]:
    payload = dict(prepared)
    payload.pop("prepared_digest", None)
    return payload


def _validate_prepared(
    value: object,
    *,
    canonical_workspace: str,
    repository_root: str,
    operation_identity_digest: str,
) -> dict[str, object]:
    if type(value) is not dict or frozenset(value) != _PREPARED_KEYS:
        raise _PushFailure("prepared_invalid")
    prepared = cast(dict[str, object], value)
    if (
        type(prepared.get("version")) is not int
        or prepared.get("version") != 1
        or prepared.get("ok") is not True
        or prepared.get("status") != "prepared"
        or prepared.get("operation") != "push_commit"
        or prepared.get("error") is not None
        or prepared.get("operation_identity_digest") != operation_identity_digest
        or prepared.get("workspace_digest") != _workspace_digest(canonical_workspace)
    ):
        raise _PushFailure("prepared_invalid")
    if len(canonical_json(prepared).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise _PushFailure("prepared_invalid")
    for key in (
        "operation_identity_digest",
        "workspace_digest",
        "remote_url_digest",
        "prepared_digest",
    ):
        if (
            type(prepared.get(key)) is not str
            or _SHA256.fullmatch(cast(str, prepared[key])) is None
        ):
            raise _PushFailure("prepared_invalid")
    remote = _validate_remote_name(prepared.get("remote"))
    if type(prepared.get("branch_ref")) is not str:
        raise _PushFailure("prepared_invalid")
    try:
        branch_ref = _validate_ref(prepared["branch_ref"], cwd=repository_root)
        expected_head = _validate_oid(prepared.get("expected_head"), reason="prepared_invalid")
        candidate_oid = _validate_oid(prepared.get("candidate_oid"), reason="prepared_invalid")
        expected_remote_head = (
            None
            if prepared.get("expected_remote_head") is None
            else _validate_oid(prepared.get("expected_remote_head"), reason="prepared_invalid")
        )
        observed_remote_head = (
            None
            if prepared.get("observed_remote_head") is None
            else _validate_oid(prepared.get("observed_remote_head"), reason="prepared_invalid")
        )
    except _CommitPrimitiveFailure as error:
        raise _PushFailure("prepared_invalid") from error
    del remote
    if (
        branch_ref != prepared["branch_ref"]
        or expected_head != prepared["expected_head"]
        or candidate_oid != expected_head
        or expected_remote_head != prepared.get("expected_remote_head")
        or observed_remote_head != prepared.get("observed_remote_head")
    ):
        raise _PushFailure("prepared_invalid")
    if (expected_remote_head is None) != (observed_remote_head is None):
        raise _PushFailure("prepared_invalid")
    if expected_remote_head != observed_remote_head and expected_remote_head != candidate_oid:
        raise _PushFailure("prepared_invalid")
    expected_digest = hashlib.sha256(
        _PREPARED_DOMAIN + canonical_json(_prepared_payload(prepared)).encode("utf-8")
    ).hexdigest()
    if prepared["prepared_digest"] != expected_digest:
        raise _PushFailure("prepared_digest_mismatch")
    return prepared


def verify_prepared_push_binding(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    remote: object,
    branch_ref: object,
    expected_head: object,
    expected_remote_head: object,
) -> dict[str, object]:
    operation_identity_digest = _validate_identity_digest(operation_identity_digest)
    canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
    sealed = _validate_prepared(
        prepared,
        canonical_workspace=canonical_workspace,
        repository_root=repository_root,
        operation_identity_digest=operation_identity_digest,
    )
    normalized_remote = _validate_remote_name(remote)
    normalized_head = _validate_oid(expected_head, reason="head_invalid")
    normalized_remote_head = (
        None
        if expected_remote_head is None
        else _validate_oid(expected_remote_head, reason="remote_head_invalid")
    )
    if (
        sealed.get("remote") != normalized_remote
        or sealed.get("branch_ref") != branch_ref
        or sealed.get("expected_head") != normalized_head
        or sealed.get("expected_remote_head") != normalized_remote_head
    ):
        raise _PushFailure("prepared_request_mismatch")
    return dict(sealed)


def _push_success_result(prepared: dict[str, object], status: str) -> dict[str, object]:
    return {
        "version": 1,
        "ok": True,
        "status": status,
        "error": None,
        "operation": "push_commit",
        "candidate_oid": prepared["candidate_oid"],
        "remote": prepared["remote"],
        "branch_ref": prepared["branch_ref"],
        "previous_remote_head": prepared["expected_remote_head"],
        "operation_identity_digest": prepared["operation_identity_digest"],
        "prepared_digest": prepared["prepared_digest"],
    }


def prepare_push_commit(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    remote: str,
    branch_ref: str,
    expected_head: str,
    expected_remote_head: str | None,
) -> dict[str, object]:
    """Seal one candidate commit and the exact remote branch observation."""
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        remote = _validate_remote_name(remote)
        branch_ref = _validate_ref(branch_ref, cwd=repository_root)
        expected_head = _validate_oid(expected_head, reason="head_invalid")
        normalized_remote_head = (
            None
            if expected_remote_head is None
            else _validate_oid(expected_remote_head, reason="remote_head_invalid")
        )
        if normalized_remote_head is not None and len(normalized_remote_head) != len(expected_head):
            raise _PushFailure("remote_head_invalid")
        branch, head = _local_branch_and_head(cwd=repository_root)
        if branch != branch_ref:
            raise _PushFailure("branch_mismatch")
        if head != expected_head:
            raise _PushFailure("head_mismatch")
        if not _commit_exists(expected_head, cwd=repository_root):
            raise _PushFailure("candidate_invalid")
        remote_url_digest = _resolve_remote(remote, cwd=repository_root)
        observed_remote_head = _read_remote_head(
            remote, branch_ref, cwd=repository_root, oid_length=len(expected_head)
        )
        _validate_remote_precondition(
            actual=observed_remote_head,
            expected=normalized_remote_head,
            candidate_oid=expected_head,
            cwd=repository_root,
        )
        if _resolve_remote(remote, cwd=repository_root) != remote_url_digest:
            raise _PushFailure("remote_configuration_changed")
        current_branch, current_head = _local_branch_and_head(cwd=repository_root)
        if current_branch != branch_ref or current_head != expected_head:
            raise _PushFailure("state_changed")
        prepared: dict[str, object] = {
            "version": 1,
            "ok": True,
            "status": "prepared",
            "operation": "push_commit",
            "operation_identity_digest": operation_identity_digest,
            "workspace_digest": _workspace_digest(canonical_workspace),
            "remote": remote,
            "remote_url_digest": remote_url_digest,
            "branch_ref": branch_ref,
            "expected_head": expected_head,
            "expected_remote_head": normalized_remote_head,
            "observed_remote_head": observed_remote_head,
            "candidate_oid": expected_head,
            "error": None,
        }
        return _seal(prepared)
    except _PushFailure as error:
        return _failure(error.reason)
    except _CommitPrimitiveFailure as error:
        return _failure(error.reason)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _failure("input_invalid")


def apply_prepared_push(
    prepared: object,
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
) -> dict[str, object]:
    """Perform one ordinary push and independently read back its exact remote ref."""
    try:
        operation_identity_digest = _validate_identity_digest(operation_identity_digest)
        canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
        sealed = _validate_prepared(
            prepared,
            canonical_workspace=canonical_workspace,
            repository_root=repository_root,
            operation_identity_digest=operation_identity_digest,
        )
        remote = cast(str, sealed["remote"])
        branch_ref = cast(str, sealed["branch_ref"])
        expected_head = cast(str, sealed["expected_head"])
        expected_remote_head = cast(str | None, sealed["expected_remote_head"])
        candidate_oid = cast(str, sealed["candidate_oid"])
        remote_url_digest = cast(str, sealed["remote_url_digest"])

        if _resolve_remote(remote, cwd=repository_root) != remote_url_digest:
            raise _PushFailure("remote_configuration_changed")
        current_branch, current_head = _local_branch_and_head(cwd=repository_root)
        if current_branch != branch_ref:
            raise _PushFailure("branch_changed")
        if current_head != expected_head or candidate_oid != expected_head:
            raise _PushFailure("head_changed")
        if not _commit_exists(candidate_oid, cwd=repository_root):
            raise _PushFailure("candidate_invalid")

        current_remote_head = _read_remote_head(
            remote, branch_ref, cwd=repository_root, oid_length=len(candidate_oid)
        )
        if current_remote_head == candidate_oid:
            if _resolve_remote(remote, cwd=repository_root) != remote_url_digest:
                raise _PushFailure("remote_configuration_changed")
            return _push_success_result(sealed, "already_applied")
        if current_remote_head != sealed["observed_remote_head"]:
            raise _PushFailure("remote_head_changed")
        _validate_remote_precondition(
            actual=current_remote_head,
            expected=expected_remote_head,
            candidate_oid=candidate_oid,
            cwd=repository_root,
        )
        if _resolve_remote(remote, cwd=repository_root) != remote_url_digest:
            raise _PushFailure("remote_configuration_changed")

        push = _run(
            [
                "push",
                "--porcelain",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "--",
                remote,
                f"{candidate_oid}:{branch_ref}",
            ],
            cwd=repository_root,
            output_limit=16 * 1024,
            remote_operation=True,
            timeout_seconds=120.0,
        )
        push_error = _output_error(push)
        remote_after = _read_remote_head(
            remote, branch_ref, cwd=repository_root, oid_length=len(candidate_oid)
        )
        if remote_after == candidate_oid:
            if _resolve_remote(remote, cwd=repository_root) != remote_url_digest:
                raise _PushFailure("remote_configuration_changed_after_push")
            return _push_success_result(
                sealed,
                "applied" if push_error is None and push.returncode == 0 else "already_applied",
            )
        if push_error is not None:
            raise _PushFailure(push_error)
        if remote_after != current_remote_head:
            raise _PushFailure("remote_head_changed")
        raise _PushFailure("push_failed")
    except _PushFailure as error:
        return _failure(error.reason)
    except _CommitPrimitiveFailure as error:
        return _failure(error.reason)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _failure("input_invalid")


__all__ = [
    "apply_prepared_push",
    "prepare_push_commit",
    "verify_prepared_push_binding",
]
