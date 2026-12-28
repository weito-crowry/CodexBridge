"""Durable, authority-bound D6 Git fetch and branch actions."""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

from dbos import DBOS

from .contracts import MAX_OUTPUT_BYTES, canonical_json, parse_strict_json, sha256_json
from .d6_git_runtime import (
    D6GitObservationRuntimeError,
    _verify_execution_identity,
    verify_d6_git_workspace_authority,
)
from .git_branch import (
    apply_prepared_branch_operation,
    inspect_remote_branch,
    prepare_branch_operation,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_OPERATIONS = frozenset(
    {"fetch", "inspect_branch", "create_branch", "switch_branch", "prepare_worktree"}
)
_STEP_DOMAIN = "codexbridge-d6-git-branch-step-v1"
_OPERATION_DOMAIN = "codexbridge-d6-git-branch-operation-v1"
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
        "arguments_json",
        "arguments_sha256",
        "workspace_sha256",
        "allowed_roots_sha256",
        "operation_identity_digest",
        "prepared_digest",
        "result_json",
        "result_sha256",
    }
)
_FAILURE_ERRORS = frozenset(
    {
        "arguments_invalid",
        "base_invalid",
        "base_not_commit",
        "base_unavailable",
        "branch_conflict",
        "branch_not_found",
        "branch_ref_invalid",
        "detached_head",
        "fetch_failed",
        "fetch_state_unavailable",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "head_invalid",
        "head_mismatch",
        "head_unavailable",
        "input_invalid",
        "cwd_outside_allowed_root",
        "operation_in_progress",
        "operation_identity_invalid",
        "output_invalid",
        "output_truncated",
        "prepared_digest_mismatch",
        "prepared_invalid",
        "ref_compare_failed",
        "remote_configuration_changed",
        "remote_configuration_changed_after_fetch",
        "remote_configuration_unsupported",
        "remote_invalid",
        "remote_not_configured",
        "remote_response_invalid",
        "remote_transport_unsupported",
        "remote_unavailable",
        "repository_root_mismatch",
        "repository_unavailable",
        "result_too_large",
        "state_changed",
        "switch_conflict",
        "unborn_head",
        "workspace_invalid",
        "workspace_outside_allowed_roots",
        "worktree_base_ref_invalid",
        "worktree_base_unavailable",
        "worktree_branch_changed",
        "worktree_branch_conflict",
        "worktree_branch_invalid",
        "worktree_claim_conflict",
        "worktree_claim_store_unavailable",
        "worktree_claim_unknown",
        "worktree_creation_failed",
        "worktree_path_conflict",
        "worktree_path_invalid",
        "worktree_state_unavailable",
    }
)


class D6GitBranchRuntimeError(D6GitObservationRuntimeError):
    """A D6 Git branch checkpoint or pinned workspace authority is invalid."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "D6 Git branch checkpoint is invalid or unavailable")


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
    return sha256_json({"domain": _OPERATION_DOMAIN, "identity": logical_identity})


def _step_name(operation: str, phase: str, logical_identity: dict[str, Any]) -> str:
    if operation not in _OPERATIONS or phase not in {"observe", "prepare", "apply"}:
        raise D6GitBranchRuntimeError()
    digest = sha256_json(
        {
            "domain": _STEP_DOMAIN,
            "operation": operation,
            "phase": phase,
            "identity": logical_identity,
        }
    )
    slug = operation.replace("_", "-")
    return f"d6-git-{slug}-{phase}-{digest}"


@cache
def _git_branch_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_git_branch_step_body)


def _parse_canonical_json(value: object) -> Any:
    if type(value) is not str:
        raise D6GitBranchRuntimeError()
    try:
        parsed = parse_strict_json(value)
        if canonical_json(parsed) != value:
            raise D6GitBranchRuntimeError()
        return parsed
    except D6GitBranchRuntimeError:
        raise
    except Exception:
        raise D6GitBranchRuntimeError() from None


def _valid_arguments(arguments: object) -> bool:
    if type(arguments) is not dict or arguments.get("operation") not in _OPERATIONS:
        return False
    operation = arguments["operation"]
    if operation == "fetch":
        return set(arguments) == {"operation", "remote"} and type(arguments["remote"]) is str
    if operation == "inspect_branch":
        return (
            set(arguments) == {"operation", "remote", "branch_ref"}
            and type(arguments["remote"]) is str
            and type(arguments["branch_ref"]) is str
        )
    if operation == "create_branch":
        return (
            set(arguments) == {"operation", "branch_ref", "base_oid"}
            and type(arguments["branch_ref"]) is str
            and type(arguments["base_oid"]) is str
        )
    if operation == "prepare_worktree":
        return (
            set(arguments) == {"operation", "worktree_path", "branch_ref", "base_ref"}
            and type(arguments["worktree_path"]) is str
            and type(arguments["branch_ref"]) is str
            and type(arguments["base_ref"]) is str
        )
    return (
        set(arguments) == {"operation", "branch_ref", "expected_head"}
        and type(arguments["branch_ref"]) is str
        and type(arguments["expected_head"]) is str
    )


def _verify_result(value: object, *, operation: str, phase: str) -> dict[str, Any]:
    if (
        type(value) is not dict
        or type(value.get("version")) is not int
        or value.get("version") != 1
    ):
        raise D6GitBranchRuntimeError()
    if value.get("ok") is False:
        expected_failure_keys = {"version", "ok", "status", "error"}
        if phase == "apply":
            expected_failure_keys |= {
                "operation",
                "operation_identity_digest",
                "prepared_digest",
            }
        if (
            set(value) != expected_failure_keys
            or value.get("status") not in {"unknown", "precondition_failed", "blocked"}
            or value.get("error") not in _FAILURE_ERRORS
            or (
                phase == "apply"
                and (
                    value.get("operation") != operation
                    or type(value.get("operation_identity_digest")) is not str
                    or _SHA256.fullmatch(value["operation_identity_digest"]) is None
                    or not _valid_digest(value.get("prepared_digest"))
                )
            )
        ):
            raise D6GitBranchRuntimeError()
        return value
    if value.get("ok") is not True or value.get("error") is not None:
        raise D6GitBranchRuntimeError()
    if phase == "observe":
        if (
            operation != "inspect_branch"
            or set(value)
            != {
                "version",
                "ok",
                "status",
                "operation",
                "remote",
                "branch_ref",
                "exists",
                "head",
                "error",
            }
            or value.get("operation") != operation
            or value.get("status") not in {"found", "not_found"}
            or type(value.get("remote")) is not str
            or type(value.get("branch_ref")) is not str
            or type(value.get("exists")) is not bool
            or (value.get("head") is not None and not _valid_oid(value.get("head")))
            or value.get("exists") != (value.get("head") is not None)
        ):
            raise D6GitBranchRuntimeError()
        if value["status"] != ("found" if value["exists"] else "not_found"):
            raise D6GitBranchRuntimeError()
        return value
    if phase == "prepare":
        status = value.get("status")
        common = {
            "version",
            "ok",
            "status",
            "operation",
            "operation_identity_digest",
            "workspace_digest",
            "arguments_sha256",
            "error",
        }
        if operation == "fetch":
            expected = common | {
                "remote",
                "remote_url_digest",
                "remote_refs_digest_before",
                "prepared_digest",
            }
        elif operation == "prepare_worktree":
            expected = common | {
                "repository_common_dir",
                "worktree_path",
                "branch_ref",
                "base_ref",
                "base_oid",
                "branch_existed",
                "branch_head",
                "request_digest",
                "prepared_digest",
            }
        elif operation == "create_branch":
            expected = common | {"branch_ref", "base_oid", "prepared_digest"}
        else:
            expected = common | {"branch_ref", "expected_head", "prepared_digest"}
            if status == "prepared":
                expected |= {"previous_branch_ref", "previous_head"}
        if (
            set(value) != expected
            or value.get("operation") != operation
            or type(value.get("operation_identity_digest")) is not str
            or _SHA256.fullmatch(value["operation_identity_digest"]) is None
            or type(value.get("workspace_digest")) is not str
            or _SHA256.fullmatch(value["workspace_digest"]) is None
            or type(value.get("arguments_sha256")) is not str
            or _SHA256.fullmatch(value["arguments_sha256"]) is None
            or (status == "prepared" and not _valid_digest(value.get("prepared_digest")))
            or (
                status in {"already_exists", "already_on_branch"}
                and value.get("prepared_digest") is not None
            )
            or status not in {"prepared", "already_exists", "already_on_branch"}
            or (operation == "prepare_worktree" and status != "prepared")
            or (operation == "fetch" and status != "prepared")
            or (operation == "create_branch" and status == "already_on_branch")
            or (operation == "switch_branch" and status == "already_exists")
        ):
            raise D6GitBranchRuntimeError()
        if operation == "fetch":
            if (
                type(value.get("remote")) is not str
                or not _valid_digest(value.get("remote_url_digest"))
                or not _valid_digest(value.get("remote_refs_digest_before"))
            ):
                raise D6GitBranchRuntimeError()
        elif operation == "prepare_worktree":
            if (
                any(
                    type(value.get(key)) is not str or not value.get(key)
                    for key in ("repository_common_dir", "worktree_path", "branch_ref", "base_ref")
                )
                or not value["branch_ref"].startswith("refs/heads/")
                or not value["base_ref"].startswith("refs/remotes/")
                or not _valid_oid(value.get("base_oid"))
                or type(value.get("branch_existed")) is not bool
                or (value.get("branch_head") is not None and not _valid_oid(value["branch_head"]))
                or (value["branch_existed"] != (value.get("branch_head") is not None))
                or not _valid_digest(value.get("request_digest"))
            ):
                raise D6GitBranchRuntimeError()
        elif operation == "create_branch":
            if type(value.get("branch_ref")) is not str or not _valid_oid(value.get("base_oid")):
                raise D6GitBranchRuntimeError()
        elif (
            type(value.get("branch_ref")) is not str
            or not _valid_oid(value.get("expected_head"))
            or (
                status == "prepared"
                and (
                    (
                        value.get("previous_branch_ref") is not None
                        and type(value["previous_branch_ref"]) is not str
                    )
                    or not _valid_oid(value.get("previous_head"))
                )
            )
        ):
            raise D6GitBranchRuntimeError()
        return value
    if phase == "apply":
        expected = {
            "version",
            "ok",
            "status",
            "operation",
            "operation_identity_digest",
            "prepared_digest",
            "error",
        }
        if operation == "fetch":
            expected.add("remote")
            statuses = {"fetched", "already_applied"}
        elif operation == "prepare_worktree":
            expected |= {
                "worktree_path",
                "branch_ref",
                "base_ref",
                "head",
            }
            statuses = {"prepared", "reused"}
        elif operation == "create_branch":
            expected |= {"branch_ref", "base_oid"}
            statuses = {"created", "already_applied"}
        else:
            expected |= {"branch_ref", "expected_head", "previous_branch_ref", "previous_head"}
            statuses = {"switched", "already_applied"}
        if (
            set(value) != expected
            or value.get("operation") != operation
            or value.get("status") not in statuses
            or type(value.get("operation_identity_digest")) is not str
            or _SHA256.fullmatch(value["operation_identity_digest"]) is None
            or not _valid_digest(value.get("prepared_digest"))
        ):
            raise D6GitBranchRuntimeError()
        if operation == "prepare_worktree":
            if (
                any(
                    type(value.get(key)) is not str or not value.get(key)
                    for key in ("worktree_path", "branch_ref", "base_ref")
                )
                or not value["branch_ref"].startswith("refs/heads/")
                or not value["base_ref"].startswith("refs/remotes/")
                or not _valid_oid(value.get("head"))
            ):
                raise D6GitBranchRuntimeError()
        elif operation == "fetch":
            if type(value.get("remote")) is not str:
                raise D6GitBranchRuntimeError()
        elif operation == "create_branch":
            if type(value.get("branch_ref")) is not str or not _valid_oid(value.get("base_oid")):
                raise D6GitBranchRuntimeError()
        elif (
            type(value.get("branch_ref")) is not str
            or not _valid_oid(value.get("expected_head"))
            or (
                value.get("previous_branch_ref") is not None
                and type(value["previous_branch_ref"]) is not str
            )
            or not _valid_oid(value.get("previous_head"))
        ):
            raise D6GitBranchRuntimeError()
        return value
    raise D6GitBranchRuntimeError()


def _valid_oid(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None


def _valid_digest(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _step_body(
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
    arguments_json: str,
    workspace_root: str,
    allowed_roots_json: str,
    operation_identity_digest: str,
    state_root: str | None = None,
    prepared_json: str | None = None,
) -> str:
    try:
        identity = _verify_execution_identity(
            execution_identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
        )
        arguments = _parse_canonical_json(arguments_json)
        roots_value = _parse_canonical_json(allowed_roots_json)
        if (
            not _valid_arguments(arguments)
            or type(roots_value) is not list
            or type(node_pointer) is not str
            or not node_pointer.startswith("/do/")
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
            or type(task_name) is not str
            or not task_name
            or type(task_identity) is not str
            or not task_identity
            or type(task_spec_sha256) is not str
            or _SHA256.fullmatch(task_spec_sha256) is None
        ):
            raise D6GitBranchRuntimeError()
        operation = arguments["operation"]
        logical = _logical_identity(identity, node_pointer, iteration_vector)
        expected_operation_digest = _operation_identity_digest(logical)
        if operation_identity_digest != expected_operation_digest:
            raise D6GitBranchRuntimeError()
        roots = verify_d6_git_workspace_authority(workspace_root, roots_value)
        if phase == "observe":
            result = inspect_remote_branch(
                workspace_root,
                allowed_roots=roots,
                remote=arguments["remote"],
                branch_ref=arguments["branch_ref"],
            )
        elif operation == "prepare_worktree" and phase == "prepare":
            if type(state_root) is not str or not state_root:
                raise D6GitBranchRuntimeError()
            from .git_worktree import prepare_worktree_operation

            result = prepare_worktree_operation(
                workspace_root,
                allowed_roots=roots,
                state_root=Path(state_root),
                run_id=identity["run_id"],
                workflow_id=identity["workflow_id"],
                operation_identity_digest=operation_identity_digest,
                arguments=arguments,
            )
        elif operation == "prepare_worktree" and phase == "apply" and prepared_json is not None:
            if type(state_root) is not str or not state_root:
                raise D6GitBranchRuntimeError()
            from .git_worktree import apply_prepared_worktree_operation

            prepared = _parse_canonical_json(prepared_json)
            result = apply_prepared_worktree_operation(
                prepared,
                workspace_root,
                allowed_roots=roots,
                state_root=Path(state_root),
                run_id=identity["run_id"],
                workflow_id=identity["workflow_id"],
                operation_identity_digest=operation_identity_digest,
                arguments=arguments,
            )
        elif phase == "prepare":
            result = prepare_branch_operation(
                workspace_root,
                allowed_roots=roots,
                operation_identity_digest=operation_identity_digest,
                arguments=arguments,
            )
        elif phase == "apply" and prepared_json is not None:
            prepared = _parse_canonical_json(prepared_json)
            result = apply_prepared_branch_operation(
                prepared,
                workspace_root,
                allowed_roots=roots,
                operation_identity_digest=operation_identity_digest,
                arguments=arguments,
            )
        else:
            raise D6GitBranchRuntimeError()
        result = _verify_result(result, operation=operation, phase=phase)
        result_json = canonical_json(result)
        prepared_digest = (
            result.get("prepared_digest")
            if phase == "prepare" and result.get("status") == "prepared"
            else None
        )
        if phase == "apply" and prepared_json is not None:
            prepared_value = _parse_canonical_json(prepared_json)
            prepared_digest = (
                prepared_value.get("prepared_digest") if type(prepared_value) is dict else None
            )
        envelope = {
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
            "arguments_json": arguments_json,
            "arguments_sha256": sha256_json(arguments),
            "workspace_sha256": sha256_json(workspace_root),
            "allowed_roots_sha256": sha256_json(roots_value),
            "operation_identity_digest": operation_identity_digest,
            "prepared_digest": prepared_digest,
            "result_json": result_json,
            "result_sha256": sha256_json(result),
        }
        encoded = canonical_json(envelope)
        if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise D6GitBranchRuntimeError()
        return encoded
    except D6GitBranchRuntimeError:
        raise
    except Exception:
        raise D6GitBranchRuntimeError() from None


def _git_branch_step_body(*args: Any, **kwargs: Any) -> str:
    return _step_body(*args, **kwargs)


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
    prepared: dict[str, Any] | None = None,
) -> dict[str, Any]:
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
        or checkpoint.get("arguments_json") != canonical_json(arguments)
        or checkpoint.get("arguments_sha256") != sha256_json(arguments)
        or checkpoint.get("workspace_sha256") != sha256_json(workspace_root)
        or checkpoint.get("allowed_roots_sha256") != sha256_json(list(roots))
        or checkpoint.get("operation_identity_digest") != operation_identity_digest
        or type(checkpoint.get("result_json")) is not str
        or len(checkpoint_json.encode("utf-8")) > MAX_OUTPUT_BYTES
    ):
        raise D6GitBranchRuntimeError()
    result = _parse_canonical_json(checkpoint["result_json"])
    operation = arguments["operation"]
    result = _verify_result(result, operation=operation, phase=phase)
    if checkpoint.get("result_sha256") != sha256_json(result):
        raise D6GitBranchRuntimeError()
    if phase == "prepare":
        expected_prepared_digest = (
            result.get("prepared_digest") if result.get("status") == "prepared" else None
        )
    elif phase == "apply" and prepared is not None:
        expected_prepared_digest = prepared.get("prepared_digest")
        if (
            result.get("operation_identity_digest") != operation_identity_digest
            or result.get("prepared_digest") != expected_prepared_digest
        ):
            raise D6GitBranchRuntimeError()
    elif phase == "observe":
        expected_prepared_digest = None
    else:
        raise D6GitBranchRuntimeError()
    if checkpoint.get("prepared_digest") != expected_prepared_digest:
        raise D6GitBranchRuntimeError()
    return result


def run_d6_git_branch_action(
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
    state_root: str | None = None,
) -> dict[str, Any]:
    try:
        if not _valid_arguments(arguments):
            raise D6GitBranchRuntimeError()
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
        operation = arguments["operation"]
        operation_digest = _operation_identity_digest(logical)
        arguments_json = canonical_json(arguments)
        roots_json = canonical_json(list(roots))
        common = {
            "execution_identity_json": identity_json,
            "source_sha256": source_sha256,
            "contract_sha256": contract_sha256,
            "binding_digest": binding_digest,
            "graph_sha256": graph_sha256,
            "node_pointer": node_pointer,
            "iteration_vector": vector,
            "task_name": task_name,
            "task_identity": task_identity,
            "task_spec_sha256": sha256_json(task_spec),
            "arguments_json": arguments_json,
            "workspace_root": workspace_root,
            "allowed_roots_json": roots_json,
            "operation_identity_digest": operation_digest,
        }
        if operation == "prepare_worktree":
            if type(state_root) is not str or not state_root:
                raise D6GitBranchRuntimeError()
            common["state_root"] = state_root
        if operation == "inspect_branch":
            phase = "observe"
            checkpoint_json = _git_branch_step(_step_name(operation, phase, logical))(
                phase=phase, **common
            )
            return _load_envelope(
                checkpoint_json,
                phase=phase,
                execution_identity_json=identity_json,
                source_sha256=source_sha256,
                contract_sha256=contract_sha256,
                binding_digest=binding_digest,
                graph_sha256=graph_sha256,
                node_pointer=node_pointer,
                iteration_vector=vector,
                task_name=task_name,
                task_identity=task_identity,
                task_spec_sha256=sha256_json(task_spec),
                arguments=arguments,
                workspace_root=workspace_root,
                roots=roots,
                operation_identity_digest=operation_digest,
            )
        prepare_phase = "prepare"
        prepare_json = _git_branch_step(_step_name(operation, prepare_phase, logical))(
            phase=prepare_phase, **common
        )
        prepared_result = _load_envelope(
            prepare_json,
            phase=prepare_phase,
            execution_identity_json=identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=sha256_json(task_spec),
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
        )
        if prepared_result.get("ok") is not True or prepared_result.get("status") != "prepared":
            return prepared_result
        prepared_json = canonical_json(prepared_result)
        apply_phase = "apply"
        apply_checkpoint = _git_branch_step(_step_name(operation, apply_phase, logical))(
            phase=apply_phase, prepared_json=prepared_json, **common
        )
        return _load_envelope(
            apply_checkpoint,
            phase=apply_phase,
            execution_identity_json=identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=sha256_json(task_spec),
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
            prepared=prepared_result,
        )
    except D6GitBranchRuntimeError:
        raise
    except D6GitObservationRuntimeError:
        raise D6GitBranchRuntimeError() from None
    except Exception:
        raise D6GitBranchRuntimeError() from None


__all__ = ["D6GitBranchRuntimeError", "run_d6_git_branch_action"]
