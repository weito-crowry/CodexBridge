"""Durable, authority-bound D6 Git observation steps."""

from __future__ import annotations

import hashlib
import os
import re
from functools import cache
from typing import Any

from dbos import DBOS

from ..paths import AllowedPathPolicy, PathPolicyError
from .contracts import MAX_OUTPUT_BYTES, canonical_json, parse_strict_json, sha256_json
from .git_observation import observe_git_state

_STEP_DOMAIN = "codexbridge-d6-git-observation-step-v1"
_OBSERVATION_DOMAIN = b"codexbridge.workflow.git-observation.v1\0"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_ERRORS = frozenset(
    {
        "base_invalid",
        "base_not_commit",
        "base_unavailable",
        "git_failed",
        "git_timeout",
        "git_unavailable",
        "observation_changed",
        "output_invalid",
        "output_truncated",
        "repository_root_mismatch",
        "repository_unavailable",
        "result_too_large",
        "workspace_invalid",
        "workspace_outside_allowed_roots",
    }
)
_SUCCESS_KEYS = frozenset(
    {
        "version",
        "ok",
        "error",
        "head",
        "branch",
        "base_commit",
        "base_is_ancestor",
        "staged_paths",
        "unstaged_paths",
        "untracked_paths",
        "conflicted_paths",
        "base_to_head_paths",
        "base_to_worktree_paths",
        "clean",
        "observation_digest",
    }
)


class D6GitObservationRuntimeError(RuntimeError):
    """A D6 Git checkpoint or pinned workspace authority is invalid."""

    def __init__(self) -> None:
        super().__init__("D6 Git observation checkpoint is invalid or unavailable")


def verify_d6_git_workspace_authority(
    workspace_root: str,
    allowed_roots: list[str] | tuple[str, ...] | None,
) -> tuple[str, ...]:
    if (
        type(workspace_root) is not str
        or type(allowed_roots) not in {list, tuple}
        or not allowed_roots
        or any(type(root) is not str for root in allowed_roots)
    ):
        raise D6GitObservationRuntimeError()
    roots = tuple(allowed_roots)
    try:
        canonical_workspace = AllowedPathPolicy(roots).validate_cwd(workspace_root)
    except (OSError, RuntimeError, PathPolicyError, TypeError, ValueError):
        raise D6GitObservationRuntimeError() from None
    if os.path.normcase(canonical_workspace) != os.path.normcase(workspace_root):
        raise D6GitObservationRuntimeError()
    return roots


def _step_name(identity: dict[str, Any], node_pointer: str, vector: list[int]) -> str:
    logical_identity = {
        "execution_kind": identity["execution_kind"],
        "run_id": identity["run_id"],
        "workflow_id": identity["workflow_id"],
        "node_pointer": node_pointer,
        "iteration_vector": vector,
    }
    digest = sha256_json({"domain": _STEP_DOMAIN, "identity": logical_identity})
    return f"d6-git-observe-{digest}"


@cache
def _git_observation_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_git_observation_step_body)


def _parse_canonical_json(value: object) -> Any:
    if type(value) is not str:
        raise D6GitObservationRuntimeError()
    try:
        parsed = parse_strict_json(value)
        if canonical_json(parsed) != value:
            raise D6GitObservationRuntimeError()
        return parsed
    except D6GitObservationRuntimeError:
        raise
    except Exception:
        raise D6GitObservationRuntimeError() from None


def _verify_execution_identity(
    identity_json: str,
    *,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
) -> dict[str, Any]:
    identity = _parse_canonical_json(identity_json)
    if (
        type(identity) is not dict
        or identity.get("execution_kind") not in {"d6-root-v1", "d6-child-v1"}
        or type(identity.get("run_id")) is not str
        or type(identity.get("workflow_id")) is not str
        or identity.get("source_sha256") != source_sha256
        or identity.get("contract_sha256") != contract_sha256
        or identity.get("binding_digest") != binding_digest
        or identity.get("graph_sha256") != graph_sha256
        or not all(
            type(value) is str and _SHA256.fullmatch(value) is not None
            for value in (source_sha256, contract_sha256, binding_digest, graph_sha256)
        )
    ):
        raise D6GitObservationRuntimeError()
    return identity


def _verify_observation_result(value: object) -> dict[str, Any]:
    if (
        type(value) is not dict
        or type(value.get("version")) is not int
        or value.get("version") != 1
        or type(value.get("ok")) is not bool
    ):
        raise D6GitObservationRuntimeError()
    if value["ok"] is False:
        if set(value) != {"version", "ok", "error"} or value.get("error") not in _ERRORS:
            raise D6GitObservationRuntimeError()
        return value
    if set(value) != _SUCCESS_KEYS or value.get("error") is not None:
        raise D6GitObservationRuntimeError()
    if (
        type(value.get("head")) is not str
        or _OID.fullmatch(value["head"]) is None
        or type(value.get("base_commit")) is not str
        or _OID.fullmatch(value["base_commit"]) is None
        or (value.get("branch") is not None and type(value["branch"]) is not str)
        or type(value.get("base_is_ancestor")) is not bool
        or type(value.get("clean")) is not bool
        or type(value.get("observation_digest")) is not str
        or _SHA256.fullmatch(value["observation_digest"]) is None
    ):
        raise D6GitObservationRuntimeError()
    for key in (
        "staged_paths",
        "unstaged_paths",
        "untracked_paths",
        "conflicted_paths",
        "base_to_head_paths",
        "base_to_worktree_paths",
    ):
        paths = value.get(key)
        if (
            type(paths) is not list
            or any(type(path) is not str or not path for path in paths)
            or paths != sorted(set(paths))
        ):
            raise D6GitObservationRuntimeError()
    digest_value = {key: item for key, item in value.items() if key != "observation_digest"}
    expected_digest = hashlib.sha256(
        _OBSERVATION_DOMAIN + canonical_json(digest_value).encode("utf-8")
    ).hexdigest()
    if value["observation_digest"] != expected_digest:
        raise D6GitObservationRuntimeError()
    return value


def _git_observation_step_body(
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
) -> str:
    try:
        _verify_execution_identity(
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
        ):
            raise D6GitObservationRuntimeError()
        arguments = _parse_canonical_json(arguments_json)
        if type(arguments) is not dict or set(arguments) != {"operation", "base_commit"}:
            raise D6GitObservationRuntimeError()
        if arguments["operation"] != "observe":
            raise D6GitObservationRuntimeError()
        roots_value = _parse_canonical_json(allowed_roots_json)
        if type(roots_value) is not list:
            raise D6GitObservationRuntimeError()
        roots = verify_d6_git_workspace_authority(workspace_root, roots_value)
        result = _verify_observation_result(
            observe_git_state(
                workspace_root,
                allowed_roots=roots,
                base_commit=arguments["base_commit"],
            )
        )
        result_json = canonical_json(result)
        if len(result_json.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise D6GitObservationRuntimeError()
        envelope = {
            "version": 1,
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
            "result_json": result_json,
            "result_sha256": sha256_json(result),
        }
        envelope_json = canonical_json(envelope)
        if len(envelope_json.encode("utf-8")) > MAX_OUTPUT_BYTES:
            result = {"version": 1, "ok": False, "error": "result_too_large"}
            result_json = canonical_json(result)
            envelope["result_json"] = result_json
            envelope["result_sha256"] = sha256_json(result)
            envelope_json = canonical_json(envelope)
            if len(envelope_json.encode("utf-8")) > MAX_OUTPUT_BYTES:
                raise D6GitObservationRuntimeError()
        return envelope_json
    except D6GitObservationRuntimeError:
        raise
    except Exception:
        raise D6GitObservationRuntimeError() from None


def run_d6_git_observation(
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
) -> dict[str, Any]:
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
        arguments_json = canonical_json(arguments)
        roots_json = canonical_json(list(roots))
        checkpoint_json = _git_observation_step(_step_name(identity, node_pointer, vector))(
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
        )
        checkpoint = _parse_canonical_json(checkpoint_json)
        expected = {
            "version",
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
            "result_json",
            "result_sha256",
        }
        if (
            type(checkpoint) is not dict
            or set(checkpoint) != expected
            or checkpoint["version"] != 1
            or checkpoint["execution_identity_json"] != identity_json
            or checkpoint["source_sha256"] != source_sha256
            or checkpoint["contract_sha256"] != contract_sha256
            or checkpoint["binding_digest"] != binding_digest
            or checkpoint["graph_sha256"] != graph_sha256
            or checkpoint["node_pointer"] != node_pointer
            or checkpoint["iteration_vector"] != vector
            or checkpoint["task_name"] != task_name
            or checkpoint["task_identity"] != task_identity
            or checkpoint["task_spec_sha256"] != sha256_json(task_spec)
            or checkpoint["arguments_json"] != arguments_json
            or checkpoint["arguments_sha256"] != sha256_json(arguments)
            or checkpoint["workspace_sha256"] != sha256_json(workspace_root)
            or checkpoint["allowed_roots_sha256"] != sha256_json(list(roots))
            or type(checkpoint["result_json"]) is not str
        ):
            raise D6GitObservationRuntimeError()
        result = _verify_observation_result(_parse_canonical_json(checkpoint["result_json"]))
        if checkpoint["result_sha256"] != sha256_json(result):
            raise D6GitObservationRuntimeError()
        return result
    except D6GitObservationRuntimeError:
        raise
    except Exception:
        raise D6GitObservationRuntimeError() from None


__all__ = [
    "D6GitObservationRuntimeError",
    "run_d6_git_observation",
    "verify_d6_git_workspace_authority",
]
