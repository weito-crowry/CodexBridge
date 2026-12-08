"""Durable D6 Git index inspection and prepared-commit steps."""

from __future__ import annotations

import hashlib
import re
from functools import cache
from typing import Any, cast

from dbos import DBOS

from .contracts import (
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    canonical_json,
    parse_strict_json,
    sha256_json,
)
from .d6_git_runtime import (
    D6GitObservationRuntimeError,
    _verify_execution_identity,
    verify_d6_git_workspace_authority,
)
from .git_commit import (
    apply_prepared_commit,
    inspect_staged_index,
    prepare_staged_commit,
    verify_prepared_commit_binding,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_OPERATION_DOMAIN = b"codexbridge.d6.git-commit-operation.v1\0"
_INSPECT_DOMAIN = "codexbridge-d6-git-inspect-index-step-v1"
_PREPARE_DOMAIN = "codexbridge-d6-git-commit-prepare-step-v1"
_APPLY_DOMAIN = "codexbridge-d6-git-commit-apply-step-v1"
_INSPECT_ERRORS = frozenset(
    {
        "branch_ref_invalid",
        "cwd_outside_allowed_root",
        "detached_head",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "index_conflicted",
        "index_fingerprint_invalid",
        "index_fingerprint_mismatch",
        "index_unavailable",
        "intent_to_add_unsupported",
        "operation_in_progress",
        "output_invalid",
        "output_truncated",
        "repository_root_mismatch",
        "repository_unavailable",
        "result_too_large",
        "sparse_index_unsupported",
        "split_index_unsupported",
        "unborn_head",
        "workspace_invalid",
        "workspace_outside_allowed_roots",
    }
)
_COMMIT_ERRORS = frozenset(
    {
        "branch_changed",
        "branch_mismatch",
        "branch_ref_invalid",
        "candidate_invalid",
        "commit_encoding_unsupported",
        "cwd_outside_allowed_root",
        "detached_head",
        "empty_staged_set",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "head_changed",
        "head_invalid",
        "head_mismatch",
        "identity_unavailable",
        "index_conflicted",
        "index_fingerprint_invalid",
        "index_fingerprint_mismatch",
        "index_unavailable",
        "input_invalid",
        "input_too_large",
        "intent_to_add_unsupported",
        "message_invalid",
        "operation_identity_invalid",
        "operation_identity_mismatch",
        "operation_in_progress",
        "output_invalid",
        "output_truncated",
        "path_invalid",
        "repository_root_mismatch",
        "repository_unavailable",
        "prepared_invalid",
        "prepared_digest_mismatch",
        "prepared_request_mismatch",
        "ref_compare_failed",
        "result_too_large",
        "signing_unsupported",
        "sparse_index_unsupported",
        "split_index_unsupported",
        "staged_paths_invalid",
        "staged_paths_mismatch",
        "state_changed",
        "tree_mismatch",
        "unborn_head",
        "workspace_invalid",
        "workspace_identity_mismatch",
        "workspace_outside_allowed_roots",
    }
)
_INSPECT_SUCCESS_KEYS = frozenset(
    {
        "version",
        "ok",
        "error",
        "branch_ref",
        "head",
        "index_fingerprint",
        "staged_paths",
        "unstaged_paths",
        "untracked_paths",
        "conflicted_paths",
    }
)
_PREPARED_SUCCESS_KEYS = frozenset(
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
_MUTATION_FAILURE_KEYS = frozenset({"version", "ok", "status", "error"})
_APPLY_SUCCESS_KEYS = frozenset(
    {
        "version",
        "ok",
        "status",
        "error",
        "operation",
        "candidate_oid",
        "tree_oid",
        "branch_ref",
        "previous_head",
        "operation_identity_digest",
        "prepared_digest",
    }
)
_APPLY_FAILURE_KEYS = _APPLY_SUCCESS_KEYS
_STEP_ENVELOPE_KEYS = frozenset(
    {
        "version",
        "phase",
        "execution_identity_json",
        "source_sha256",
        "contract_sha256",
        "binding_digest",
        "graph_sha256",
        "node_pointer",
        "iteration_vector",
        "task_name",
        "task_identity",
        "task_spec_sha256",
        "arguments_sha256",
        "workspace_sha256",
        "allowed_roots_sha256",
        "operation_identity_digest",
        "prepared_digest",
        "candidate_oid",
        "result_json",
        "result_sha256",
    }
)


class D6GitCommitRuntimeError(D6GitObservationRuntimeError):
    """A D6 Git mutation checkpoint or sealed request binding is invalid."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "D6 Git commit checkpoint is invalid or unavailable")


def _logical_identity(
    identity: dict[str, Any], node_pointer: str, iteration_vector: list[int]
) -> dict[str, Any]:
    return {
        "execution_kind": identity["execution_kind"],
        "run_id": identity["run_id"],
        "workflow_id": identity["workflow_id"],
        "node_pointer": node_pointer,
        "iteration_vector": iteration_vector,
    }


def _operation_identity_digest(logical_identity: dict[str, Any]) -> str:
    return hashlib.sha256(
        _OPERATION_DOMAIN + canonical_json(logical_identity).encode("utf-8")
    ).hexdigest()


def _step_name(domain: str, logical_identity: dict[str, Any]) -> str:
    digest = sha256_json({"domain": domain, "identity": logical_identity})
    prefix = {
        _INSPECT_DOMAIN: "d6-git-index-inspect",
        _PREPARE_DOMAIN: "d6-git-commit-prepare",
        _APPLY_DOMAIN: "d6-git-commit-apply",
    }[domain]
    return f"{prefix}-{digest}"


@cache
def _inspect_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_inspect_step_body)


@cache
def _prepare_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_prepare_step_body)


@cache
def _apply_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_apply_step_body)


def _verify_step_context(
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments_json: str,
    workspace_root: str,
    allowed_roots_json: str,
    operation_identity_digest: str,
) -> tuple[dict[str, Any], dict[str, Any], tuple[str, ...], str]:
    identity = _verify_execution_identity(
        execution_identity_json,
        source_sha256=source_sha256,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
        graph_sha256=graph_sha256,
    )
    if (
        type(node_pointer) is not str
        or not node_pointer.startswith("/do/")
        or type(iteration_vector) is not list
        or any(type(index) is not int or index < 0 for index in iteration_vector)
        or type(task_name) is not str
        or not task_name
        or type(task_identity) is not str
        or not task_identity
        or type(task_spec_sha256) is not str
        or _SHA256.fullmatch(task_spec_sha256) is None
        or type(operation_identity_digest) is not str
        or _SHA256.fullmatch(operation_identity_digest) is None
    ):
        raise D6GitCommitRuntimeError()
    arguments = _parse_canonical_json(arguments_json)
    if type(arguments) is not dict or len(arguments_json.encode("utf-8")) > MAX_INPUT_BYTES:
        raise D6GitCommitRuntimeError()
    roots_value = _parse_canonical_json(allowed_roots_json)
    if type(roots_value) is not list or any(type(root) is not str for root in roots_value):
        raise D6GitCommitRuntimeError()
    roots = verify_d6_git_workspace_authority(workspace_root, roots_value)
    logical = _logical_identity(identity, node_pointer, iteration_vector)
    if _operation_identity_digest(logical) != operation_identity_digest:
        raise D6GitCommitRuntimeError()
    return identity, arguments, roots, operation_identity_digest


def _make_envelope(
    *,
    phase: str,
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments: dict[str, Any],
    workspace_root: str,
    roots_value: list[str],
    operation_identity_digest: str,
    result: dict[str, object],
    prepared: dict[str, object] | None = None,
) -> str:
    envelope: dict[str, Any] = {
        "version": 1,
        "phase": phase,
        "execution_identity_json": execution_identity_json,
        "source_sha256": source_sha256,
        "contract_sha256": contract_sha256,
        "binding_digest": binding_digest,
        "graph_sha256": graph_sha256,
        "node_pointer": node_pointer,
        "iteration_vector": iteration_vector,
        "task_name": task_name,
        "task_identity": task_identity,
        "task_spec_sha256": task_spec_sha256,
        "arguments_sha256": sha256_json(arguments),
        "workspace_sha256": sha256_json(workspace_root),
        "allowed_roots_sha256": sha256_json(roots_value),
        "operation_identity_digest": operation_identity_digest,
        "prepared_digest": None if prepared is None else prepared["prepared_digest"],
        "candidate_oid": None if prepared is None else prepared["candidate_oid"],
        "result_json": canonical_json(result),
        "result_sha256": sha256_json(result),
    }
    encoded = canonical_json(envelope)
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise D6GitCommitRuntimeError()
    return encoded


def _inspect_step_body(
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments_json: str,
    workspace_root: str,
    allowed_roots_json: str,
    operation_identity_digest: str,
) -> str:
    try:
        identity, arguments, roots, operation_digest = _verify_step_context(
            execution_identity_json,
            source_sha256,
            contract_sha256,
            binding_digest,
            graph_sha256,
            node_pointer,
            iteration_vector,
            task_name,
            task_identity,
            task_spec_sha256,
            arguments_json,
            workspace_root,
            allowed_roots_json,
            operation_identity_digest,
        )
        del identity
        if arguments != {"operation": "inspect_index"}:
            raise D6GitCommitRuntimeError()
        result = _verify_index_result(inspect_staged_index(workspace_root, allowed_roots=roots))
        return _make_envelope(
            phase="inspect_index",
            execution_identity_json=execution_identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=iteration_vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=task_spec_sha256,
            arguments=arguments,
            workspace_root=workspace_root,
            roots_value=cast(list[str], _parse_canonical_json(allowed_roots_json)),
            operation_identity_digest=operation_digest,
            result=result,
        )
    except D6GitObservationRuntimeError:
        raise D6GitCommitRuntimeError() from None
    except Exception:
        raise D6GitCommitRuntimeError() from None


def _prepare_step_body(
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments_json: str,
    workspace_root: str,
    allowed_roots_json: str,
    operation_identity_digest: str,
) -> str:
    try:
        _identity, arguments, roots, operation_digest = _verify_step_context(
            execution_identity_json,
            source_sha256,
            contract_sha256,
            binding_digest,
            graph_sha256,
            node_pointer,
            iteration_vector,
            task_name,
            task_identity,
            task_spec_sha256,
            arguments_json,
            workspace_root,
            allowed_roots_json,
            operation_identity_digest,
        )
        if (
            set(arguments)
            != {
                "operation",
                "branch_ref",
                "expected_head",
                "index_fingerprint",
                "staged_paths",
                "message",
            }
            or arguments.get("operation") != "commit_staged"
        ):
            raise D6GitCommitRuntimeError()
        result = prepare_staged_commit(
            workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_digest,
            branch_ref=cast(str, arguments["branch_ref"]),
            expected_head=cast(str, arguments["expected_head"]),
            index_fingerprint=cast(str, arguments["index_fingerprint"]),
            staged_paths=cast(list[str], arguments["staged_paths"]),
            message=cast(str, arguments["message"]),
        )
        result = _verify_prepare_result(
            result,
            workspace_root=workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_digest,
            arguments=arguments,
        )
        roots_value = cast(list[str], _parse_canonical_json(allowed_roots_json))
        prepared = result if result.get("ok") is True else None
        return _make_envelope(
            phase="prepare",
            execution_identity_json=execution_identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=iteration_vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=task_spec_sha256,
            arguments=arguments,
            workspace_root=workspace_root,
            roots_value=roots_value,
            operation_identity_digest=operation_digest,
            result=result,
            prepared=prepared,
        )
    except D6GitObservationRuntimeError:
        raise D6GitCommitRuntimeError() from None
    except Exception:
        raise D6GitCommitRuntimeError() from None


def _apply_step_body(
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments_json: str,
    prepared_json: str,
    workspace_root: str,
    allowed_roots_json: str,
    operation_identity_digest: str,
) -> str:
    try:
        _identity, arguments, roots, operation_digest = _verify_step_context(
            execution_identity_json,
            source_sha256,
            contract_sha256,
            binding_digest,
            graph_sha256,
            node_pointer,
            iteration_vector,
            task_name,
            task_identity,
            task_spec_sha256,
            arguments_json,
            workspace_root,
            allowed_roots_json,
            operation_identity_digest,
        )
        prepared = _parse_canonical_json(prepared_json)
        if type(prepared) is not dict:
            raise D6GitCommitRuntimeError()
        sealed = verify_prepared_commit_binding(
            prepared,
            workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_digest,
            branch_ref=arguments.get("branch_ref"),
            expected_head=arguments.get("expected_head"),
            index_fingerprint=arguments.get("index_fingerprint"),
            staged_paths=arguments.get("staged_paths"),
            message=arguments.get("message"),
        )
        result = apply_prepared_commit(
            sealed,
            workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_digest,
        )
        result = _verify_apply_result(result, sealed, operation_digest)
        return _make_envelope(
            phase="apply",
            execution_identity_json=execution_identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=iteration_vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=task_spec_sha256,
            arguments=arguments,
            workspace_root=workspace_root,
            roots_value=cast(list[str], _parse_canonical_json(allowed_roots_json)),
            operation_identity_digest=operation_digest,
            result=result,
            prepared=sealed,
        )
    except D6GitObservationRuntimeError:
        raise D6GitCommitRuntimeError() from None
    except Exception:
        raise D6GitCommitRuntimeError() from None


def _verify_index_result(value: object) -> dict[str, Any]:
    if type(value) is not dict or value.get("version") != 1 or type(value.get("ok")) is not bool:
        raise D6GitCommitRuntimeError()
    if value["ok"] is False:
        if set(value) != {"version", "ok", "error"} or value.get("error") not in _INSPECT_ERRORS:
            raise D6GitCommitRuntimeError()
        return cast(dict[str, Any], value)
    if set(value) != _INSPECT_SUCCESS_KEYS or value.get("error") is not None:
        raise D6GitCommitRuntimeError()
    if (
        type(value.get("branch_ref")) is not str
        or not value["branch_ref"].startswith("refs/heads/")
        or type(value.get("head")) is not str
        or _OID.fullmatch(value["head"]) is None
        or type(value.get("index_fingerprint")) is not str
        or _SHA256.fullmatch(value["index_fingerprint"]) is None
    ):
        raise D6GitCommitRuntimeError()
    _verify_path_lists(
        value, ("staged_paths", "unstaged_paths", "untracked_paths", "conflicted_paths")
    )
    return cast(dict[str, Any], value)


def _verify_path_lists(value: dict[str, Any], keys: tuple[str, ...]) -> None:
    for key in keys:
        paths = value.get(key)
        if (
            type(paths) is not list
            or any(type(path) is not str or not path for path in paths)
            or paths != sorted(set(paths))
        ):
            raise D6GitCommitRuntimeError()


def _verify_prepare_result(
    value: object,
    *,
    workspace_root: str,
    allowed_roots: tuple[str, ...],
    operation_identity_digest: str,
    arguments: dict[str, Any],
) -> dict[str, object]:
    if (
        type(value) is not dict
        or type(value.get("version")) is not int
        or value.get("version") != 1
        or type(value.get("ok")) is not bool
    ):
        raise D6GitCommitRuntimeError()
    if value.get("ok") is False:
        if (
            set(value) != _MUTATION_FAILURE_KEYS
            or value.get("status") not in {"precondition_failed", "unknown"}
            or value.get("error") not in _COMMIT_ERRORS
        ):
            raise D6GitCommitRuntimeError()
        return cast(dict[str, object], value)
    if set(value) != _PREPARED_SUCCESS_KEYS:
        raise D6GitCommitRuntimeError()
    try:
        return verify_prepared_commit_binding(
            value,
            workspace_root,
            allowed_roots=allowed_roots,
            operation_identity_digest=operation_identity_digest,
            branch_ref=arguments.get("branch_ref"),
            expected_head=arguments.get("expected_head"),
            index_fingerprint=arguments.get("index_fingerprint"),
            staged_paths=arguments.get("staged_paths"),
            message=arguments.get("message"),
        )
    except Exception:
        raise D6GitCommitRuntimeError() from None


def _verify_apply_result(
    value: object,
    prepared: dict[str, object],
    operation_identity_digest: str,
) -> dict[str, object]:
    if (
        type(value) is not dict
        or type(value.get("version")) is not int
        or value.get("version") != 1
        or type(value.get("ok")) is not bool
    ):
        raise D6GitCommitRuntimeError()
    if value.get("ok") is False:
        if (
            set(value) != _MUTATION_FAILURE_KEYS
            or value.get("status") not in {"precondition_failed", "unknown"}
            or value.get("error") not in _COMMIT_ERRORS
        ):
            raise D6GitCommitRuntimeError()
        status = cast(str, value["status"])
        error = cast(str, value["error"])
    else:
        if (
            set(value) != {"version", "ok", "status", "error"}
            or value.get("status") not in {"applied", "already_applied"}
            or value.get("error") is not None
        ):
            raise D6GitCommitRuntimeError()
        status = cast(str, value["status"])
        error = None
    result = {
        "version": 1,
        "ok": value["ok"],
        "status": status,
        "error": error,
        "operation": "commit_staged",
        "candidate_oid": prepared["candidate_oid"],
        "tree_oid": prepared["tree_oid"],
        "branch_ref": prepared["branch_ref"],
        "previous_head": prepared["expected_head"],
        "operation_identity_digest": operation_identity_digest,
        "prepared_digest": prepared["prepared_digest"],
    }
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise D6GitCommitRuntimeError()
    return result


def _load_envelope(
    checkpoint_json: str,
    *,
    phase: str,
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments: dict[str, Any],
    workspace_root: str,
    roots: tuple[str, ...],
    operation_identity_digest: str,
    prepared: dict[str, object] | None = None,
) -> dict[str, object]:
    checkpoint = _parse_canonical_json(checkpoint_json)
    if (
        type(checkpoint) is not dict
        or set(checkpoint) != _STEP_ENVELOPE_KEYS
        or checkpoint.get("version") != 1
        or checkpoint.get("phase") != phase
        or checkpoint.get("execution_identity_json") != execution_identity_json
        or checkpoint.get("source_sha256") != source_sha256
        or checkpoint.get("contract_sha256") != contract_sha256
        or checkpoint.get("binding_digest") != binding_digest
        or checkpoint.get("graph_sha256") != graph_sha256
        or checkpoint.get("node_pointer") != node_pointer
        or checkpoint.get("iteration_vector") != iteration_vector
        or checkpoint.get("task_name") != task_name
        or checkpoint.get("task_identity") != task_identity
        or checkpoint.get("task_spec_sha256") != task_spec_sha256
        or checkpoint.get("arguments_sha256") != sha256_json(arguments)
        or checkpoint.get("workspace_sha256") != sha256_json(workspace_root)
        or checkpoint.get("allowed_roots_sha256") != sha256_json(list(roots))
        or checkpoint.get("operation_identity_digest") != operation_identity_digest
        or type(checkpoint.get("result_json")) is not str
    ):
        raise D6GitCommitRuntimeError()
    result = _parse_canonical_json(checkpoint["result_json"])
    if (
        type(result) is not dict
        or checkpoint.get("result_sha256") != sha256_json(result)
        or len(checkpoint_json.encode("utf-8")) > MAX_OUTPUT_BYTES
    ):
        raise D6GitCommitRuntimeError()
    if phase == "prepare" and result.get("ok") is True:
        expected_prepared_digest = result.get("prepared_digest")
        expected_candidate_oid = result.get("candidate_oid")
    elif prepared is not None:
        expected_prepared_digest = prepared.get("prepared_digest")
        expected_candidate_oid = prepared.get("candidate_oid")
    else:
        expected_prepared_digest = None
        expected_candidate_oid = None
    if (
        checkpoint.get("prepared_digest") != expected_prepared_digest
        or checkpoint.get("candidate_oid") != expected_candidate_oid
    ):
        raise D6GitCommitRuntimeError()
    if phase == "inspect_index":
        return _verify_index_result(result)
    if phase == "prepare":
        return _verify_prepare_result(
            result,
            workspace_root=workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_identity_digest,
            arguments=arguments,
        )
    if phase == "apply":
        if prepared is None:
            raise D6GitCommitRuntimeError()
        expected = _verify_apply_result(
            {key: result[key] for key in ("version", "ok", "status", "error")},
            prepared,
            operation_identity_digest,
        )
        if expected != result:
            raise D6GitCommitRuntimeError()
        return expected
    raise D6GitCommitRuntimeError()


def run_d6_git_commit_action(
    *,
    execution_identity: dict[str, Any],
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: tuple[int, ...],
    task_name: str,
    task_identity: str,
    task_spec: dict[str, Any],
    arguments: dict[str, Any],
    workspace_root: str,
    allowed_roots: tuple[str, ...],
) -> dict[str, object]:
    try:
        roots = verify_d6_git_workspace_authority(workspace_root, allowed_roots)
        identity_json = canonical_json(execution_identity)
        identity = _verify_execution_identity(
            identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
        )
        vector = list(iteration_vector)
        logical = _logical_identity(identity, node_pointer, vector)
        operation_digest = _operation_identity_digest(logical)
        arguments_json = canonical_json(arguments)
        roots_json = canonical_json(list(roots))
        spec_digest = sha256_json(task_spec)
        common = (
            identity_json,
            source_sha256,
            contract_sha256,
            binding_digest,
            graph_sha256,
            node_pointer,
            vector,
            task_name,
            task_identity,
            spec_digest,
            arguments_json,
            workspace_root,
            roots_json,
            operation_digest,
        )
        operation = arguments.get("operation")
        if operation == "inspect_index" and set(arguments) == {"operation"}:
            checkpoint_json = _inspect_step(_step_name(_INSPECT_DOMAIN, logical))(*common)
            result = _load_envelope(
                checkpoint_json,
                phase="inspect_index",
                execution_identity_json=identity_json,
                source_sha256=source_sha256,
                contract_sha256=contract_sha256,
                binding_digest=binding_digest,
                graph_sha256=graph_sha256,
                node_pointer=node_pointer,
                iteration_vector=vector,
                task_name=task_name,
                task_identity=task_identity,
                task_spec_sha256=spec_digest,
                arguments=arguments,
                workspace_root=workspace_root,
                roots=roots,
                operation_identity_digest=operation_digest,
            )
            return result
        if operation != "commit_staged" or set(arguments) != {
            "operation",
            "branch_ref",
            "expected_head",
            "index_fingerprint",
            "staged_paths",
            "message",
        }:
            raise D6GitCommitRuntimeError()

        prepare_json = _prepare_step(_step_name(_PREPARE_DOMAIN, logical))(*common)
        prepared_result = _load_envelope(
            prepare_json,
            phase="prepare",
            execution_identity_json=identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=spec_digest,
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
        )
        if prepared_result.get("ok") is not True:
            return prepared_result
        prepared = prepared_result
        apply_args = (*common[:11], canonical_json(prepared), *common[11:])
        apply_json = _apply_step(_step_name(_APPLY_DOMAIN, logical))(*apply_args)
        return _load_envelope(
            apply_json,
            phase="apply",
            execution_identity_json=identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=spec_digest,
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
            prepared=prepared,
        )
    except D6GitObservationRuntimeError:
        raise D6GitCommitRuntimeError() from None
    except D6GitCommitRuntimeError:
        raise
    except Exception:
        raise D6GitCommitRuntimeError() from None


def _parse_canonical_json(value: object) -> Any:
    if type(value) is not str:
        raise D6GitCommitRuntimeError()
    try:
        parsed = parse_strict_json(value)
        if canonical_json(parsed) != value:
            raise D6GitCommitRuntimeError()
        return parsed
    except D6GitCommitRuntimeError:
        raise
    except Exception:
        raise D6GitCommitRuntimeError() from None


__all__ = ["D6GitCommitRuntimeError", "run_d6_git_commit_action"]
