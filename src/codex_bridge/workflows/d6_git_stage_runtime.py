"""Durable D6 prepare/apply steps for explicit Git index staging."""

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
from .git_stage import (
    apply_prepared_stage,
    prepare_stage_paths,
    verify_prepared_stage_binding,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_OPERATION_DOMAIN = b"codexbridge.d6.git-stage-operation.v1\0"
_PREPARE_DOMAIN = "codexbridge-d6-git-stage-prepare-step-v1"
_APPLY_DOMAIN = "codexbridge-d6-git-stage-apply-step-v1"
_STAGE_ERRORS = frozenset(
    {
        "branch_changed",
        "branch_mismatch",
        "branch_ref_invalid",
        "candidate_invalid",
        "cwd_outside_allowed_root",
        "detached_head",
        "directory_path_unsupported",
        "empty_paths",
        "file_mode_unsupported",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "head_invalid",
        "head_mismatch",
        "index_conflicted",
        "index_fingerprint_invalid",
        "index_fingerprint_mismatch",
        "index_not_empty",
        "index_unavailable",
        "input_invalid",
        "input_too_large",
        "intent_to_add_unsupported",
        "operation_identity_invalid",
        "operation_identity_mismatch",
        "operation_in_progress",
        "output_invalid",
        "output_truncated",
        "path_invalid",
        "path_not_changed",
        "paths_invalid",
        "prepared_digest_mismatch",
        "prepared_invalid",
        "prepared_request_mismatch",
        "repository_root_mismatch",
        "repository_unavailable",
        "result_too_large",
        "split_index_unsupported",
        "sparse_index_unsupported",
        "stage_delta_mismatch",
        "state_changed",
        "symlink_unsupported",
        "unborn_head",
        "workspace_identity_mismatch",
        "workspace_invalid",
        "workspace_outside_allowed_roots",
    }
)
_MUTATION_FAILURE_KEYS = frozenset({"version", "ok", "status", "error"})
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
        "before_index_fingerprint",
        "after_index_fingerprint",
        "paths",
        "delta",
        "prepared_digest",
        "error",
    }
)
_ENVELOPE_KEYS = frozenset(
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
        "after_index_fingerprint",
        "result_json",
        "result_sha256",
    }
)


class D6GitStageRuntimeError(D6GitObservationRuntimeError):
    """A stage operation checkpoint or sealed request binding is invalid."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "D6 Git stage checkpoint is invalid or unavailable")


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
    prefix = "d6-git-stage-prepare" if domain == _PREPARE_DOMAIN else "d6-git-stage-apply"
    return f"{prefix}-{sha256_json({'domain': domain, 'identity': logical_identity})}"


@cache
def _prepare_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_prepare_step_body)


@cache
def _apply_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_apply_step_body)


def _verify_context(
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
) -> tuple[dict[str, Any], dict[str, Any], tuple[str, ...]]:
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
        raise D6GitStageRuntimeError()
    arguments = _parse_canonical_json(arguments_json)
    if (
        type(arguments) is not dict
        or len(arguments_json.encode("utf-8")) > MAX_INPUT_BYTES
        or set(arguments)
        != {"operation", "branch_ref", "expected_head", "index_fingerprint", "paths"}
        or arguments.get("operation") != "stage_paths"
    ):
        raise D6GitStageRuntimeError()
    roots_value = _parse_canonical_json(allowed_roots_json)
    if type(roots_value) is not list or any(type(root) is not str for root in roots_value):
        raise D6GitStageRuntimeError()
    roots = verify_d6_git_workspace_authority(workspace_root, roots_value)
    logical = _logical_identity(identity, node_pointer, iteration_vector)
    if _operation_identity_digest(logical) != operation_identity_digest:
        raise D6GitStageRuntimeError()
    return identity, arguments, roots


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
        "after_index_fingerprint": None
        if prepared is None
        else prepared["after_index_fingerprint"],
        "result_json": canonical_json(result),
        "result_sha256": sha256_json(result),
    }
    encoded = canonical_json(envelope)
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise D6GitStageRuntimeError()
    return encoded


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
        _identity, arguments, roots = _verify_context(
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
        result = prepare_stage_paths(
            workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_identity_digest,
            branch_ref=cast(str, arguments["branch_ref"]),
            expected_head=cast(str, arguments["expected_head"]),
            index_fingerprint=cast(str, arguments["index_fingerprint"]),
            paths=cast(list[str], arguments["paths"]),
        )
        result = _verify_prepare_result(
            result,
            workspace_root=workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_identity_digest,
            arguments=arguments,
        )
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
            roots_value=cast(list[str], _parse_canonical_json(allowed_roots_json)),
            operation_identity_digest=operation_identity_digest,
            result=result,
            prepared=prepared,
        )
    except D6GitObservationRuntimeError:
        raise D6GitStageRuntimeError() from None
    except Exception:
        raise D6GitStageRuntimeError() from None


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
        _identity, arguments, roots = _verify_context(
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
        sealed = verify_prepared_stage_binding(
            prepared,
            workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_identity_digest,
            branch_ref=arguments.get("branch_ref"),
            expected_head=arguments.get("expected_head"),
            index_fingerprint=arguments.get("index_fingerprint"),
            paths=arguments.get("paths"),
        )
        result = _verify_apply_result(
            apply_prepared_stage(
                sealed,
                workspace_root,
                allowed_roots=roots,
                operation_identity_digest=operation_identity_digest,
            ),
            sealed,
            operation_identity_digest,
        )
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
            operation_identity_digest=operation_identity_digest,
            result=result,
            prepared=sealed,
        )
    except D6GitObservationRuntimeError:
        raise D6GitStageRuntimeError() from None
    except Exception:
        raise D6GitStageRuntimeError() from None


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
        raise D6GitStageRuntimeError()
    if value["ok"] is False:
        if (
            set(value) != _MUTATION_FAILURE_KEYS
            or value.get("status") not in {"precondition_failed", "unknown"}
            or value.get("error") not in _STAGE_ERRORS
        ):
            raise D6GitStageRuntimeError()
        return cast(dict[str, object], value)
    if set(value) != _PREPARED_SUCCESS_KEYS:
        raise D6GitStageRuntimeError()
    try:
        return verify_prepared_stage_binding(
            value,
            workspace_root,
            allowed_roots=allowed_roots,
            operation_identity_digest=operation_identity_digest,
            branch_ref=arguments.get("branch_ref"),
            expected_head=arguments.get("expected_head"),
            index_fingerprint=arguments.get("index_fingerprint"),
            paths=arguments.get("paths"),
        )
    except Exception:
        raise D6GitStageRuntimeError() from None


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
        raise D6GitStageRuntimeError()
    if value["ok"] is False:
        if (
            set(value) != _MUTATION_FAILURE_KEYS
            or value.get("status") not in {"precondition_failed", "unknown"}
            or value.get("error") not in _STAGE_ERRORS
        ):
            raise D6GitStageRuntimeError()
        return cast(dict[str, object], value)
    if (
        set(value) != _MUTATION_FAILURE_KEYS
        or value.get("status") not in {"applied", "already_applied"}
        or value.get("error") is not None
    ):
        raise D6GitStageRuntimeError()
    result: dict[str, object] = {
        "version": 1,
        "ok": True,
        "status": value["status"],
        "error": None,
        "operation": "stage_paths",
        "branch_ref": prepared["branch_ref"],
        "head": prepared["expected_head"],
        "index_fingerprint": prepared["after_index_fingerprint"],
        "staged_paths": prepared["paths"],
        "operation_identity_digest": operation_identity_digest,
        "prepared_digest": prepared["prepared_digest"],
    }
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise D6GitStageRuntimeError()
    return result


def _load_envelope(
    checkpoint_json: str,
    *,
    phase: str,
    common: tuple[Any, ...],
    arguments: dict[str, Any],
    workspace_root: str,
    roots: tuple[str, ...],
    operation_identity_digest: str,
    prepared: dict[str, object] | None = None,
) -> dict[str, object]:
    (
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
        _arguments_json,
        _workspace_root,
        _roots_json,
        _operation_digest,
    ) = common
    checkpoint = _parse_canonical_json(checkpoint_json)
    if (
        type(checkpoint) is not dict
        or set(checkpoint) != _ENVELOPE_KEYS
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
        raise D6GitStageRuntimeError()
    result = _parse_canonical_json(checkpoint["result_json"])
    if (
        type(result) is not dict
        or checkpoint.get("result_sha256") != sha256_json(result)
        or len(checkpoint_json.encode("utf-8")) > MAX_OUTPUT_BYTES
    ):
        raise D6GitStageRuntimeError()
    if phase == "prepare" and result.get("ok") is True:
        expected_prepared_digest = result.get("prepared_digest")
        expected_after_fingerprint = result.get("after_index_fingerprint")
    elif prepared is not None:
        expected_prepared_digest = prepared.get("prepared_digest")
        expected_after_fingerprint = prepared.get("after_index_fingerprint")
    else:
        expected_prepared_digest = None
        expected_after_fingerprint = None
    if (
        checkpoint.get("prepared_digest") != expected_prepared_digest
        or checkpoint.get("after_index_fingerprint") != expected_after_fingerprint
    ):
        raise D6GitStageRuntimeError()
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
            raise D6GitStageRuntimeError()
        expected_result = _verify_apply_result(
            {key: result[key] for key in ("version", "ok", "status", "error")},
            prepared,
            operation_identity_digest,
        )
        if expected_result != result:
            raise D6GitStageRuntimeError()
        return expected_result
    raise D6GitStageRuntimeError()


def run_d6_git_stage_action(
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
        if len(arguments_json.encode("utf-8")) > MAX_INPUT_BYTES:
            raise D6GitStageRuntimeError()
        roots_json = canonical_json(list(roots))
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
            sha256_json(task_spec),
            arguments_json,
            workspace_root,
            roots_json,
            operation_digest,
        )
        if (
            set(arguments)
            != {
                "operation",
                "branch_ref",
                "expected_head",
                "index_fingerprint",
                "paths",
            }
            or arguments.get("operation") != "stage_paths"
        ):
            raise D6GitStageRuntimeError()
        prepare_json = _prepare_step(_step_name(_PREPARE_DOMAIN, logical))(*common)
        prepared_result = _load_envelope(
            prepare_json,
            phase="prepare",
            common=common,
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
            common=common,
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
            prepared=prepared,
        )
    except D6GitObservationRuntimeError:
        raise D6GitStageRuntimeError() from None
    except D6GitStageRuntimeError:
        raise
    except Exception:
        raise D6GitStageRuntimeError() from None


def _parse_canonical_json(value: object) -> Any:
    if type(value) is not str:
        raise D6GitStageRuntimeError()
    try:
        parsed = parse_strict_json(value)
        if canonical_json(parsed) != value:
            raise D6GitStageRuntimeError()
        return parsed
    except D6GitStageRuntimeError:
        raise
    except Exception:
        raise D6GitStageRuntimeError() from None


__all__ = ["D6GitStageRuntimeError", "run_d6_git_stage_action"]
