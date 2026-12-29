"""Pinned admission contract for dedicated D6 Git worktrees."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .contracts import sha256_json
from .git_commit import _CommitPrimitiveFailure, _workspace_and_repo
from .git_worktree import (
    WorktreeClaim,
    WorktreeClaimStore,
    WorktreeFailure,
    _canonical_worktree_path,
    _common_dir,
    _path_key,
    _request_digest,
    _validated_base_ref,
    _validated_branch_ref,
)
from .task_tree import TaskTreeClassificationError, classify_task_tree

_OPERATION_DOMAIN = "codexbridge-d6-git-branch-operation-v1"
_PREPARE_WORKTREE_ARGUMENTS = frozenset({"operation", "worktree_path", "branch_ref", "base_ref"})


class WorktreeAdmissionError(ValueError):
    """The pinned definition does not prove a dedicated-worktree execution mode."""


@dataclass(frozen=True, slots=True, repr=False)
class WorktreeAdmissionV1:
    node_pointer: str = field(repr=False)
    taskhub_id: int = field(repr=False)
    repository_root: str = field(repr=False)
    repository_common_dir: str = field(repr=False)
    worktree_path: str = field(repr=False)
    branch_ref: str = field(repr=False)
    base_ref: str = field(repr=False)

    def __repr__(self) -> str:
        return "WorktreeAdmissionV1(<verified>)"


def prepare_worktree_admission(
    contract: dict[str, Any],
    definition: dict[str, Any],
    normalized_input: dict[str, Any],
    workspace_root: str,
    allowed_roots: tuple[str, ...],
) -> WorktreeAdmissionV1:
    """Verify the pinned node and input contract, then canonicalize its reservation."""
    try:
        if type(contract) is not dict or type(definition) is not dict:
            raise WorktreeAdmissionError
        if type(normalized_input) is not dict or type(workspace_root) is not str:
            raise WorktreeAdmissionError
        node_pointer = contract.get("node_pointer")
        taskhub_id_field = contract.get("taskhub_id_field")
        worktree_path_field = contract.get("worktree_path_field")
        branch_ref_field = contract.get("branch_ref_field")
        base_ref_value = contract.get("base_ref")
        if (
            type(node_pointer) is not str
            or type(taskhub_id_field) is not str
            or type(worktree_path_field) is not str
            or type(branch_ref_field) is not str
            or type(base_ref_value) is not str
            or contract.get("version") != 1
            or contract.get("mode") != "dedicated_git_worktree"
        ):
            raise WorktreeAdmissionError

        taskhub_id = normalized_input.get(taskhub_id_field)
        raw_worktree_path = normalized_input.get(worktree_path_field)
        raw_branch_ref = normalized_input.get(branch_ref_field)
        if (
            type(taskhub_id) is not int
            or taskhub_id < 1
            or type(raw_worktree_path) is not str
            or type(raw_branch_ref) is not str
        ):
            raise WorktreeAdmissionError

        canonical_workspace, repository_root = _workspace_and_repo(
            workspace_root,
            allowed_roots,
        )
        if _path_key(canonical_workspace) != _path_key(repository_root):
            raise WorktreeAdmissionError
        worktree_path = _canonical_worktree_path(raw_worktree_path, allowed_roots)
        branch_ref = _validated_branch_ref(raw_branch_ref, cwd=repository_root)
        base_ref = _validated_base_ref(base_ref_value, cwd=repository_root)
        task_suffix = f"task-{taskhub_id}"
        if (
            Path(worktree_path).name.casefold() != task_suffix.casefold()
            or branch_ref.rsplit("/", 1)[-1].casefold() != task_suffix.casefold()
            or _path_key(worktree_path) == _path_key(repository_root)
        ):
            raise WorktreeAdmissionError

        try:
            classification = classify_task_tree(definition, strict_contract=True)
        except TaskTreeClassificationError as error:
            raise WorktreeAdmissionError from error
        calls = classification.calls
        worktree_calls = tuple(
            call
            for call in calls
            if call.target == "codexbridge-git"
            and type(call.task_spec.get("with")) is dict
            and call.task_spec["with"].get("operation") == "prepare_worktree"
        )
        if (
            len(worktree_calls) != 1
            or worktree_calls[0].node_pointer != node_pointer
            or _top_level_index(node_pointer) is None
        ):
            raise WorktreeAdmissionError
        prepare_index = _top_level_index(node_pointer)
        assert prepare_index is not None
        prepare_call = worktree_calls[0]
        arguments = prepare_call.task_spec.get("with")
        if (
            type(arguments) is not dict
            or set(arguments) != _PREPARE_WORKTREE_ARGUMENTS
            or arguments.get("operation") != "prepare_worktree"
            or arguments.get("worktree_path") != f"${{ .{worktree_path_field} }}"
            or arguments.get("branch_ref") != f"${{ .{branch_ref_field} }}"
            or arguments.get("base_ref") != base_ref
        ):
            raise WorktreeAdmissionError

        for call in calls:
            if call.target == "codexbridge-git":
                wire = call.task_spec.get("with")
                operation = wire.get("operation") if type(wire) is dict else None
                if operation not in {"fetch", "inspect_branch", "prepare_worktree"}:
                    raise WorktreeAdmissionError
                if operation == "prepare_worktree" and call is not prepare_call:
                    raise WorktreeAdmissionError
            elif call.target == "codexbridge-agent":
                wire = call.task_spec.get("with")
                options = wire.get("options") if type(wire) is dict else None
                if (
                    type(options) is not dict
                    or options.get("cwd") != f"${{ .{worktree_path_field} }}"
                    or (_top_level_index(call.node_pointer) or -1) <= prepare_index
                ):
                    raise WorktreeAdmissionError
            elif call.target == "codexbridge-command":
                wire = call.task_spec.get("with")
                if (
                    type(wire) is not dict
                    or wire.get("operation") != "execute"
                    or wire.get("cwd") != f"${{ .{worktree_path_field} }}"
                    or (_top_level_index(call.node_pointer) or -1) <= prepare_index
                ):
                    raise WorktreeAdmissionError
            elif call.target == "codexbridge-workflow":
                raise WorktreeAdmissionError
            else:
                raise WorktreeAdmissionError

        return WorktreeAdmissionV1(
            node_pointer=node_pointer,
            taskhub_id=taskhub_id,
            repository_root=repository_root,
            repository_common_dir=_common_dir(repository_root),
            worktree_path=worktree_path,
            branch_ref=branch_ref,
            base_ref=base_ref,
        )
    except WorktreeAdmissionError:
        raise
    except (WorktreeFailure, _CommitPrimitiveFailure, OSError, TypeError, ValueError):
        raise WorktreeAdmissionError from None
    except Exception:
        raise WorktreeAdmissionError from None


def reserve_admission_claim(
    state_root: Path,
    admission: WorktreeAdmissionV1,
    *,
    run_id: str,
    workflow_id: str,
) -> WorktreeClaim:
    operation_identity_digest = _operation_identity_digest(
        admission.node_pointer,
        run_id=run_id,
        workflow_id=workflow_id,
    )
    request_digest = _request_digest(
        operation_identity_digest=operation_identity_digest,
        repository_common_dir=admission.repository_common_dir,
        worktree_path=admission.worktree_path,
        branch_ref=admission.branch_ref,
        base_ref=admission.base_ref,
    )
    return WorktreeClaimStore(state_root).claim(
        run_id=run_id,
        workflow_id=workflow_id,
        repository_common_dir=admission.repository_common_dir,
        worktree_path=admission.worktree_path,
        branch_ref=admission.branch_ref,
        base_ref=admission.base_ref,
        base_oid="",
        request_digest=request_digest,
    )


def verify_admission_claim(
    state_root: Path,
    admission: WorktreeAdmissionV1,
    *,
    run_id: str,
    workflow_id: str,
) -> WorktreeClaim:
    operation_identity_digest = _operation_identity_digest(
        admission.node_pointer,
        run_id=run_id,
        workflow_id=workflow_id,
    )
    request_digest = _request_digest(
        operation_identity_digest=operation_identity_digest,
        repository_common_dir=admission.repository_common_dir,
        worktree_path=admission.worktree_path,
        branch_ref=admission.branch_ref,
        base_ref=admission.base_ref,
    )
    claim = WorktreeClaimStore(state_root).verify_claim(
        run_id=run_id,
        workflow_id=workflow_id,
        request_digest=request_digest,
    )
    if (
        _path_key(claim.repository_common_dir) != _path_key(admission.repository_common_dir)
        or _path_key(claim.worktree_path) != _path_key(admission.worktree_path)
        or os.path.normcase(claim.branch_ref) != os.path.normcase(admission.branch_ref)
        or claim.base_ref != admission.base_ref
    ):
        raise WorktreeAdmissionError
    return claim


def _operation_identity_digest(
    node_pointer: str,
    *,
    run_id: str,
    workflow_id: str,
) -> str:
    logical_identity = {
        "execution_kind": "d6-root-v1",
        "run_id": run_id,
        "workflow_id": workflow_id,
        "node_pointer": node_pointer,
        "iteration_vector": [],
    }
    return sha256_json({"domain": _OPERATION_DOMAIN, "identity": logical_identity})


def _top_level_index(node_pointer: str) -> int | None:
    parts = node_pointer.split("/")
    if len(parts) != 4 or parts[:2] != ["", "do"] or not parts[3]:
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


__all__ = [
    "WorktreeAdmissionError",
    "WorktreeAdmissionV1",
    "prepare_worktree_admission",
    "reserve_admission_claim",
    "verify_admission_claim",
]
