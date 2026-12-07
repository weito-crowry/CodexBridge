"""Durable D6 prepare/apply steps for explicit ordinary Git pushes."""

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
from .git_push import apply_prepared_push, prepare_push_commit, verify_prepared_push_binding

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_OPERATION_DOMAIN = b"codexbridge.d6.git-push-operation.v1\0"
_PREPARE_DOMAIN = "codexbridge-d6-git-push-prepare-step-v1"
_APPLY_DOMAIN = "codexbridge-d6-git-push-apply-step-v1"
_ERRORS = frozenset(
    {
        "branch_changed",
        "branch_mismatch",
        "branch_ref_invalid",
        "candidate_invalid",
        "detached_head",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "head_changed",
        "head_invalid",
        "head_mismatch",
        "input_invalid",
        "operation_identity_invalid",
        "operation_identity_mismatch",
        "output_invalid",
        "output_truncated",
        "prepared_digest_mismatch",
        "prepared_invalid",
        "prepared_request_mismatch",
        "remote_configuration_changed",
        "remote_configuration_changed_after_push",
        "remote_configuration_unsupported",
        "remote_head_changed",
        "remote_head_invalid",
        "remote_head_mismatch",
        "remote_head_not_ancestor",
        "remote_invalid",
        "remote_not_configured",
        "remote_response_invalid",
        "remote_transport_unsupported",
        "remote_unavailable",
        "result_too_large",
        "repository_root_mismatch",
        "repository_unavailable",
        "state_changed",
        "unborn_head",
        "workspace_identity_mismatch",
        "workspace_invalid",
        "workspace_outside_allowed_roots",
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
        "candidate_oid",
        "result_json",
        "result_sha256",
    }
)
_MUTATION_FAILURE_KEYS = frozenset({"version", "ok", "status", "error"})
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


class D6GitPushRuntimeError(D6GitObservationRuntimeError):
    """A D6 Git push checkpoint or sealed request binding is invalid."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "D6 Git push checkpoint is invalid or unavailable")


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
    prefix = "d6-git-push-prepare" if domain == _PREPARE_DOMAIN else "d6-git-push-apply"
    return f"{prefix}-{sha256_json({'domain': domain, 'identity': logical_identity})}"


@cache
def _prepare_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_prepare_step_body)


@cache
def _apply_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_apply_step_body)


def _parse_canonical_json(value: object) -> Any:
    if type(value) is not str:
        raise D6GitPushRuntimeError()
    try:
        parsed = parse_strict_json(value)
        if canonical_json(parsed) != value:
            raise D6GitPushRuntimeError()
        return parsed
    except D6GitPushRuntimeError:
        raise
    except Exception:
        raise D6GitPushRuntimeError() from None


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
        or any(type(item) is not int or item < 0 for item in iteration_vector)
        or type(task_name) is not str
        or not task_name
        or type(task_identity) is not str
        or not task_identity
        or type(task_spec_sha256) is not str
        or _SHA256.fullmatch(task_spec_sha256) is None
        or type(operation_identity_digest) is not str
        or _SHA256.fullmatch(operation_identity_digest) is None
    ):
        raise D6GitPushRuntimeError()
    arguments = _parse_canonical_json(arguments_json)
    if type(arguments) is not dict or len(arguments_json.encode("utf-8")) > MAX_INPUT_BYTES:
        raise D6GitPushRuntimeError()
    roots_value = _parse_canonical_json(allowed_roots_json)
    if type(roots_value) is not list or any(type(root) is not str for root in roots_value):
        raise D6GitPushRuntimeError()
    roots = verify_d6_git_workspace_authority(workspace_root, roots_value)
    logical = _logical_identity(identity, node_pointer, iteration_vector)
    if _operation_identity_digest(logical) != operation_identity_digest:
        raise D6GitPushRuntimeError()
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
        "prepared_digest": None if prepared is None else prepared.get("prepared_digest"),
        "candidate_oid": None if prepared is None else prepared.get("candidate_oid"),
        "result_json": canonical_json(result),
        "result_sha256": sha256_json(result),
    }
    encoded = canonical_json(envelope)
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise D6GitPushRuntimeError()
    return encoded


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
        raise D6GitPushRuntimeError()
    if value["ok"] is False:
        if (
            set(value) != _MUTATION_FAILURE_KEYS
            or value.get("status") not in {"precondition_failed", "unknown"}
            or value.get("error") not in _ERRORS
        ):
            raise D6GitPushRuntimeError()
        return cast(dict[str, object], value)
    if set(value) != _PREPARED_KEYS:
        raise D6GitPushRuntimeError()
    try:
        return verify_prepared_push_binding(
            value,
            workspace_root,
            allowed_roots=allowed_roots,
            operation_identity_digest=operation_identity_digest,
            remote=arguments.get("remote"),
            branch_ref=arguments.get("branch_ref"),
            expected_head=arguments.get("expected_head"),
            expected_remote_head=arguments.get("expected_remote_head"),
        )
    except Exception:
        raise D6GitPushRuntimeError() from None


def _verify_apply_result(
    value: object, prepared: dict[str, object], operation_identity_digest: str
) -> dict[str, object]:
    if (
        type(value) is not dict
        or type(value.get("version")) is not int
        or value.get("version") != 1
        or type(value.get("ok")) is not bool
    ):
        raise D6GitPushRuntimeError()
    if value["ok"] is False:
        if (
            set(value) != _MUTATION_FAILURE_KEYS
            or value.get("status") not in {"precondition_failed", "unknown"}
            or value.get("error") not in _ERRORS
        ):
            raise D6GitPushRuntimeError()
        result = cast(dict[str, object], value)
    else:
        if (
            set(value)
            != {
                "version",
                "ok",
                "status",
                "error",
                "operation",
                "candidate_oid",
                "remote",
                "branch_ref",
                "previous_remote_head",
                "operation_identity_digest",
                "prepared_digest",
            }
            or value.get("status") not in {"applied", "already_applied"}
            or value.get("error") is not None
            or value.get("operation") != "push_commit"
            or value.get("candidate_oid") != prepared.get("candidate_oid")
            or value.get("remote") != prepared.get("remote")
            or value.get("branch_ref") != prepared.get("branch_ref")
            or value.get("previous_remote_head") != prepared.get("expected_remote_head")
            or value.get("operation_identity_digest") != operation_identity_digest
            or value.get("prepared_digest") != prepared.get("prepared_digest")
        ):
            raise D6GitPushRuntimeError()
        result = cast(dict[str, object], value)
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise D6GitPushRuntimeError()
    return result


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
        _identity, arguments, roots, operation_digest = _verify_context(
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
                "remote",
                "branch_ref",
                "expected_head",
                "expected_remote_head",
            }
            or arguments.get("operation") != "push_commit"
        ):
            raise D6GitPushRuntimeError()
        result = _verify_prepare_result(
            prepare_push_commit(
                workspace_root,
                allowed_roots=roots,
                operation_identity_digest=operation_digest,
                remote=cast(str, arguments["remote"]),
                branch_ref=cast(str, arguments["branch_ref"]),
                expected_head=cast(str, arguments["expected_head"]),
                expected_remote_head=cast(str | None, arguments["expected_remote_head"]),
            ),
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
        raise D6GitPushRuntimeError() from None
    except Exception:
        raise D6GitPushRuntimeError() from None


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
        _identity, arguments, roots, operation_digest = _verify_context(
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
        if type(prepared) is not dict or set(arguments) != {
            "operation",
            "remote",
            "branch_ref",
            "expected_head",
            "expected_remote_head",
        }:
            raise D6GitPushRuntimeError()
        sealed = verify_prepared_push_binding(
            prepared,
            workspace_root,
            allowed_roots=roots,
            operation_identity_digest=operation_digest,
            remote=arguments.get("remote"),
            branch_ref=arguments.get("branch_ref"),
            expected_head=arguments.get("expected_head"),
            expected_remote_head=arguments.get("expected_remote_head"),
        )
        result = _verify_apply_result(
            apply_prepared_push(
                sealed,
                workspace_root,
                allowed_roots=roots,
                operation_identity_digest=operation_digest,
            ),
            sealed,
            operation_digest,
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
            operation_identity_digest=operation_digest,
            result=result,
            prepared=sealed,
        )
    except D6GitObservationRuntimeError:
        raise D6GitPushRuntimeError() from None
    except Exception:
        raise D6GitPushRuntimeError() from None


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
        raise D6GitPushRuntimeError()
    result = _parse_canonical_json(checkpoint["result_json"])
    if (
        type(result) is not dict
        or checkpoint.get("result_sha256") != sha256_json(result)
        or len(checkpoint_json.encode("utf-8")) > MAX_OUTPUT_BYTES
    ):
        raise D6GitPushRuntimeError()
    if phase == "prepare":
        if prepared is not None or checkpoint.get("prepared_digest") != result.get(
            "prepared_digest"
        ):
            raise D6GitPushRuntimeError()
        if result.get("ok") is True:
            result = _verify_prepare_result(
                result,
                workspace_root=workspace_root,
                allowed_roots=roots,
                operation_identity_digest=operation_identity_digest,
                arguments=arguments,
            )
            candidate = result.get("candidate_oid")
        else:
            result = _verify_mutation_failure(result)
            candidate = None
        if checkpoint.get("candidate_oid") != candidate:
            raise D6GitPushRuntimeError()
        return result
    if phase != "apply" or prepared is None:
        raise D6GitPushRuntimeError()
    # The prepare envelope is verified before this call and the apply step
    # verifies the sealed receipt again immediately before any remote write.
    sealed = prepared
    if (
        sealed.get("operation_identity_digest") != operation_identity_digest
        or sealed.get("remote") != arguments.get("remote")
        or sealed.get("branch_ref") != arguments.get("branch_ref")
        or sealed.get("expected_head") != arguments.get("expected_head")
        or sealed.get("expected_remote_head") != arguments.get("expected_remote_head")
        or type(sealed.get("prepared_digest")) is not str
        or type(sealed.get("candidate_oid")) is not str
    ):
        raise D6GitPushRuntimeError()
    if checkpoint.get("prepared_digest") != sealed.get("prepared_digest") or checkpoint.get(
        "candidate_oid"
    ) != sealed.get("candidate_oid"):
        raise D6GitPushRuntimeError()
    return _verify_apply_result(result, sealed, operation_identity_digest)


def _verify_mutation_failure(value: object) -> dict[str, object]:
    if (
        type(value) is not dict
        or set(value) != _MUTATION_FAILURE_KEYS
        or type(value.get("version")) is not int
        or value.get("version") != 1
        or type(value.get("ok")) is not bool
        or value.get("ok") is not False
        or value.get("status") not in {"precondition_failed", "unknown"}
        or value.get("error") not in _ERRORS
    ):
        raise D6GitPushRuntimeError()
    return cast(dict[str, object], value)


def run_d6_git_push_action(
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
        if (
            type(arguments) is not dict
            or len(canonical_json(arguments).encode("utf-8")) > MAX_INPUT_BYTES
        ):
            raise D6GitPushRuntimeError()
        logical = _logical_identity(identity, node_pointer, list(iteration_vector))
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
            list(iteration_vector),
            task_name,
            task_identity,
            spec_digest,
            arguments_json,
            workspace_root,
            roots_json,
            operation_digest,
        )
        if (
            set(arguments)
            != {
                "operation",
                "remote",
                "branch_ref",
                "expected_head",
                "expected_remote_head",
            }
            or arguments.get("operation") != "push_commit"
        ):
            raise D6GitPushRuntimeError()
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
        apply_args = (*common[:11], canonical_json(prepared_result), *common[11:])
        apply_json = _apply_step(_step_name(_APPLY_DOMAIN, logical))(*apply_args)
        return _load_envelope(
            apply_json,
            phase="apply",
            common=common,
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
            prepared=prepared_result,
        )
    except D6GitObservationRuntimeError:
        raise D6GitPushRuntimeError() from None
    except D6GitPushRuntimeError:
        raise
    except Exception:
        raise D6GitPushRuntimeError() from None


__all__ = ["D6GitPushRuntimeError", "run_d6_git_push_action"]
