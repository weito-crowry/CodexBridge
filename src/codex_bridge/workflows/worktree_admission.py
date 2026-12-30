"""Pinned admission contract for dedicated D6 Git worktrees."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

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
from .task_tree import TaskCall, TaskTreeClassificationError, classify_task_tree

_OPERATION_DOMAIN = "codexbridge-d6-git-branch-operation-v1"
_PREPARE_WORKTREE_ARGUMENTS = frozenset({"operation", "worktree_path", "branch_ref", "base_ref"})
_REV7_PROFILE = "codexbridge_development_v1"
_REV7_WORKSPACE_PATH_EXPRESSION = (
    '${ {path:($cbvars.workflow.args.working_directory + "/.codexbridge-staging/worktrees/task-" '
    "+ ($cbvars.workflow.args.taskhub_id|tostring))} }"
)
_REV7_WORKSPACE_RESULT_EXPRESSION = (
    "${ if .ok == true then {path:.worktree_path,result:.} else "
    "($cbvars.workflow.workspace + {result:.}) end }"
)
_REV7_ROOT_CWD_EXPRESSION = "${ $cbvars.workflow.args.working_directory }"
_REV7_WORKTREE_CWD_EXPRESSION = "${ $cbvars.workflow.workspace.path }"
_REV7_FETCH_ARGV = ("git", "fetch", "--no-prune", "origin")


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
        if contract.get("version") == 2:
            return _prepare_codexbridge_development_admission(
                contract,
                definition,
                normalized_input,
                workspace_root,
                allowed_roots,
            )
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


def _prepare_codexbridge_development_admission(
    contract: dict[str, Any],
    definition: dict[str, Any],
    normalized_input: dict[str, Any],
    workspace_root: str,
    allowed_roots: tuple[str, ...],
) -> WorktreeAdmissionV1:
    if contract.get("profile") != _REV7_PROFILE:
        raise WorktreeAdmissionError
    field_names = tuple(
        contract.get(name)
        for name in (
            "taskhub_id_field",
            "working_directory_field",
            "branch_name_field",
            "base_branch_field",
        )
    )
    if any(type(name) is not str for name in field_names):
        raise WorktreeAdmissionError
    taskhub_id_field, working_directory_field, branch_name_field, base_branch_field = cast(
        tuple[str, str, str, str],
        field_names,
    )
    taskhub_id = normalized_input.get(taskhub_id_field)
    input_workspace = normalized_input.get(working_directory_field)
    branch_name = normalized_input.get(branch_name_field)
    base_branch = normalized_input.get(base_branch_field)
    if (
        type(taskhub_id) is not int
        or taskhub_id < 1
        or type(input_workspace) is not str
        or type(branch_name) is not str
        or not branch_name
        or type(base_branch) is not str
        or not base_branch
    ):
        raise WorktreeAdmissionError

    canonical_workspace, repository_root = _workspace_and_repo(workspace_root, allowed_roots)
    input_canonical_workspace, input_repository_root = _workspace_and_repo(
        input_workspace,
        allowed_roots,
    )
    if (
        _path_key(canonical_workspace) != _path_key(repository_root)
        or _path_key(input_canonical_workspace) != _path_key(input_repository_root)
        or _path_key(canonical_workspace) != _path_key(input_canonical_workspace)
    ):
        raise WorktreeAdmissionError
    worktree_path = _canonical_worktree_path(
        os.fspath(
            Path(repository_root) / ".codexbridge-staging" / "worktrees" / f"task-{taskhub_id}"
        ),
        allowed_roots,
    )
    branch_ref = _validated_branch_ref(f"refs/heads/{branch_name}", cwd=repository_root)
    base_ref = _validated_base_ref(
        f"refs/remotes/origin/{base_branch}",
        cwd=repository_root,
    )

    try:
        classification = classify_task_tree(definition, strict_contract=True)
    except TaskTreeClassificationError as error:
        raise WorktreeAdmissionError from error
    calls = classification.calls
    node_pointer = contract.get("node_pointer")
    fetch_node_pointer = contract.get("fetch_node_pointer")
    loop_node_pointer = contract.get("loop_node_pointer")
    prepare_calls = tuple(
        call
        for call in calls
        if call.target == "codexbridge-git"
        and _call_wire(call).get("operation") == "prepare_worktree"
    )
    fetch_calls = tuple(call for call in calls if call.node_pointer == fetch_node_pointer)
    if (
        type(node_pointer) is not str
        or type(fetch_node_pointer) is not str
        or type(loop_node_pointer) is not str
        or not _is_top_level_pointer(node_pointer)
        or not _is_top_level_pointer(fetch_node_pointer)
        or len(prepare_calls) != 1
        or prepare_calls[0].node_pointer != node_pointer
        or len(fetch_calls) != 1
        or fetch_calls[0].target != "codexbridge-command"
    ):
        raise WorktreeAdmissionError
    prepare_call = prepare_calls[0]
    fetch_call = fetch_calls[0]
    prepare_index = _top_level_index(node_pointer)
    fetch_index = _top_level_index(fetch_node_pointer)
    loop_index = _top_level_index(loop_node_pointer)
    tasks = definition.get("do")
    if (
        prepare_index is None
        or fetch_index is None
        or loop_index is None
        or fetch_index >= prepare_index
        or loop_index <= prepare_index
        or type(tasks) is not list
        or loop_index >= len(tasks)
        or type(tasks[loop_index]) is not dict
        or len(tasks[loop_index]) != 1
    ):
        raise WorktreeAdmissionError
    loop_name, loop_spec = next(iter(tasks[loop_index].items()))
    loop_metadata = loop_spec.get("metadata") if type(loop_spec) is dict else None
    loop_contract = loop_metadata.get("codexbridge-loop") if type(loop_metadata) is dict else None
    escaped_loop_name = loop_name.replace("~", "~0").replace("/", "~1")
    if (
        loop_node_pointer != f"/do/{loop_index}/{escaped_loop_name}"
        or type(loop_spec) is not dict
        or type(loop_spec.get("do")) is not list
        or type(loop_contract) is not dict
        or loop_contract.get("version") != 1
        or loop_contract.get("mode") != "repeat-until"
    ):
        raise WorktreeAdmissionError
    loop_prefix = f"{loop_node_pointer}/do/"
    loop_tasks = loop_spec["do"]
    loop_task_names = tuple(next(iter(task)) for task in loop_tasks)
    if loop_task_names != (
        "route_session",
        "implement",
        "repair",
        "store_work",
        "judge",
        "normalize_review",
        "store_review",
    ):
        raise WorktreeAdmissionError
    route_session = loop_tasks[0]["route_session"]
    route_switch = route_session.get("switch") if type(route_session) is dict else None
    if (
        type(route_switch) is not list
        or len(route_switch) != 2
        or type(route_switch[0]) is not dict
        or set(route_switch[0]) != {"first"}
        or type(route_switch[0]["first"]) is not dict
        or set(route_switch[0]["first"]) != {"when", "then"}
        or route_switch[0]["first"].get("when")
        != "${ $cbvars.workflow.work.handle.thread_id==null }"
        or route_switch[0]["first"].get("then") != "implement"
        or type(route_switch[1]) is not dict
        or set(route_switch[1]) != {"later"}
        or type(route_switch[1]["later"]) is not dict
        or set(route_switch[1]["later"]) != {"then"}
        or route_switch[1]["later"].get("then") != "repair"
    ):
        raise WorktreeAdmissionError
    top_level_names = {
        next(iter(task)): index for index, task in enumerate(tasks) if type(task) is dict and task
    }
    terminal_index = top_level_names.get("result")
    if terminal_index is None or terminal_index != len(tasks) - 1:
        raise WorktreeAdmissionError
    terminal_spec = tasks[terminal_index]["result"]
    if (
        type(terminal_spec) is not dict
        or "set" not in terminal_spec
        or set(terminal_spec) - {"set", "metadata"}
    ):
        raise WorktreeAdmissionError
    for task in tasks[: prepare_index + 1]:
        task_spec = next(iter(task.values()))
        for target_name in _then_targets(task_spec):
            if type(target_name) is not str:
                raise WorktreeAdmissionError
            target_index = top_level_names.get(target_name)
            if target_index is None or (
                target_index > prepare_index and target_index != terminal_index
            ):
                raise WorktreeAdmissionError

    prepare_wire = _call_wire(prepare_call)
    if (
        set(prepare_wire) != _PREPARE_WORKTREE_ARGUMENTS
        or prepare_wire.get("operation") != "prepare_worktree"
        or prepare_wire.get("worktree_path") != _REV7_WORKTREE_CWD_EXPRESSION
        or prepare_wire.get("branch_ref") != '${ "refs/heads/" + $cbvars.workflow.args.git_branch }'
        or prepare_wire.get("base_ref")
        != '${ "refs/remotes/origin/" + $cbvars.workflow.args.base_branch }'
    ):
        raise WorktreeAdmissionError

    fetch_wire = _call_wire(fetch_call)
    allowed_command_keys = {
        "operation",
        "argv",
        "cwd",
        "timeout_seconds",
        "output_limit_bytes",
    }
    if (
        set(fetch_wire) != allowed_command_keys
        or fetch_wire.get("operation") != "execute"
        or fetch_wire.get("argv") != list(_REV7_FETCH_ARGV)
        or fetch_wire.get("cwd") != _REV7_ROOT_CWD_EXPRESSION
        or fetch_wire.get("timeout_seconds") != 120
        or fetch_wire.get("output_limit_bytes") != 4096
    ):
        raise WorktreeAdmissionError

    variable_calls: dict[str, list[TaskCall]] = {
        "args": [],
        "prep": [],
        "work": [],
        "review": [],
        "workspace": [],
    }
    for call in calls:
        index = _top_level_index(call.node_pointer)
        wire = _call_wire(call)
        if call.target == "codexbridge-variable":
            declaration_id = wire.get("declaration_id")
            operation = wire.get("operation")
            if (
                declaration_id not in variable_calls
                or wire.get("scope") != "workflow"
                or operation not in {"initialize", "assign"}
                or set(wire) != {"operation", "declaration_id", "scope", "value"}
                or index is None
            ):
                raise WorktreeAdmissionError
            variable_calls[declaration_id].append(call)
            continue
        if call.target == "codexbridge-git":
            if call is not prepare_call:
                raise WorktreeAdmissionError
            continue
        if call.target == "codexbridge-command":
            if call is fetch_call:
                continue
            if (
                index is None
                or index <= prepare_index
                or wire.get("operation") != "execute"
                or wire.get("cwd") != _REV7_WORKTREE_CWD_EXPRESSION
                or set(wire) - allowed_command_keys
            ):
                raise WorktreeAdmissionError
            continue
        if call.target == "codexbridge-agent":
            session = wire.get("session")
            options = wire.get("options")
            if (
                index is None
                or index <= prepare_index
                or wire.get("operation") != "invoke"
                or type(session) is not dict
                or type(session.get("mode")) is not str
            ):
                raise WorktreeAdmissionError
            if session["mode"] == "continue":
                # Continue has no cwd field; its native thread was opened by a pinned worktree call.
                if (
                    not call.node_pointer.startswith(loop_prefix)
                    or set(session) != {"mode", "thread_id"}
                    or session.get("thread_id") != "${ $cbvars.workflow.work.handle.thread_id }"
                    or options not in (None, {})
                ):
                    raise WorktreeAdmissionError
            elif (
                session["mode"] != "new"
                or type(options) is not dict
                or options.get("cwd") != _REV7_WORKTREE_CWD_EXPRESSION
            ):
                raise WorktreeAdmissionError
            continue
        raise WorktreeAdmissionError

    args_calls = variable_calls["args"]
    if len(args_calls) != 1:
        raise WorktreeAdmissionError
    args_call = args_calls[0]
    args_index = _top_level_index(args_call.node_pointer)
    if (
        _call_wire(args_call).get("operation") != "initialize"
        or _call_wire(args_call).get("value") != "${ . }"
        or not _is_top_level_pointer(args_call.node_pointer)
        or args_index is None
        or args_index >= prepare_index
    ):
        raise WorktreeAdmissionError

    variable_initializers: dict[str, TaskCall] = {}
    variable_assignments: dict[str, TaskCall] = {}
    for declaration_id in ("prep", "work", "review"):
        variable_items = variable_calls[declaration_id]
        initializers = [
            call for call in variable_items if _call_wire(call).get("operation") == "initialize"
        ]
        assignments = [
            call for call in variable_items if _call_wire(call).get("operation") == "assign"
        ]
        if (
            len(initializers) != 1
            or _call_wire(initializers[0]).get("value") != {}
            or not _is_top_level_pointer(initializers[0].node_pointer)
            or len(assignments) != 1
            or _call_wire(assignments[0]).get("value") != "${ . }"
        ):
            raise WorktreeAdmissionError
        variable_initializers[declaration_id] = initializers[0]
        variable_assignments[declaration_id] = assignments[0]

    work_assignment = variable_assignments["work"]
    review_assignment = variable_assignments["review"]
    if (
        work_assignment.task_name != "store_work"
        or review_assignment.task_name != "store_review"
        or not _is_top_level_pointer(variable_assignments["prep"].node_pointer)
        or not work_assignment.node_pointer.startswith(loop_prefix)
        or not review_assignment.node_pointer.startswith(loop_prefix)
    ):
        raise WorktreeAdmissionError
    loop_agents = tuple(
        call
        for call in calls
        if call.target == "codexbridge-agent" and call.node_pointer.startswith(loop_prefix)
    )
    work_agent_calls = tuple(
        call
        for call in loop_agents
        if _call_wire(call).get("session", {}).get("mode") in {"new", "continue"}
        and call.task_spec.get("then") == work_assignment.task_name
    )
    if not any(
        _call_wire(call).get("session", {}).get("mode") == "new" for call in work_agent_calls
    ) or not any(
        _call_wire(call).get("session", {}).get("mode") == "continue" for call in work_agent_calls
    ):
        raise WorktreeAdmissionError

    workspace_calls = variable_calls["workspace"]
    workspace_initializers = [
        call for call in workspace_calls if _call_wire(call).get("operation") == "initialize"
    ]
    workspace_plans = [
        call
        for call in workspace_calls
        if _call_wire(call).get("operation") == "assign"
        and _call_wire(call).get("value") == _REV7_WORKSPACE_PATH_EXPRESSION
    ]
    workspace_results = [
        call
        for call in workspace_calls
        if _call_wire(call).get("operation") == "assign"
        and _call_wire(call).get("value") == _REV7_WORKSPACE_RESULT_EXPRESSION
    ]
    if (
        len(workspace_calls) != 3
        or len(workspace_initializers) != 1
        or any(not _is_top_level_pointer(call.node_pointer) for call in workspace_calls)
        or _call_wire(workspace_initializers[0]).get("value") != {}
        or len(workspace_plans) != 1
        or len(workspace_results) != 1
    ):
        raise WorktreeAdmissionError
    workspace_init_index = _top_level_index(workspace_initializers[0].node_pointer)
    workspace_plan_index = _top_level_index(workspace_plans[0].node_pointer)
    workspace_result_index = _top_level_index(workspace_results[0].node_pointer)
    initialized_data_indices = [
        _top_level_index(variable_initializers[name].node_pointer)
        for name in ("prep", "work", "review")
    ]
    if (
        workspace_init_index is None
        or workspace_plan_index is None
        or workspace_result_index is None
        or any(index is None for index in initialized_data_indices)
        or not (
            args_index < workspace_plan_index
            and workspace_init_index < workspace_plan_index
            and all(
                index < workspace_plan_index
                for index in initialized_data_indices
                if index is not None
            )
            and workspace_plan_index < fetch_index < prepare_index < workspace_result_index
        )
    ):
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


def _call_wire(call: Any) -> dict[str, Any]:
    value = call.task_spec.get("with")
    if type(value) is not dict:
        raise WorktreeAdmissionError
    return value


def _then_targets(value: object) -> tuple[Any, ...]:
    targets: list[Any] = []
    pending: list[object] = [value]
    while pending:
        current = pending.pop()
        if type(current) is dict:
            for key, child in current.items():
                if key == "then":
                    targets.append(child)
                else:
                    pending.append(child)
        elif type(current) is list:
            pending.extend(current)
    return tuple(targets)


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
    read_only: bool = False,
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
    store = WorktreeClaimStore(state_root)
    if read_only:
        claim = store.verify_claim_readonly(
            run_id=run_id,
            workflow_id=workflow_id,
            request_digest=request_digest,
        )
    else:
        claim = store.verify_claim(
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
    if len(parts) < 4 or parts[:2] != ["", "do"] or not parts[3]:
        return None
    if not parts[2].isdigit() or (len(parts[2]) > 1 and parts[2].startswith("0")):
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


def _is_top_level_pointer(node_pointer: str) -> bool:
    parts = node_pointer.split("/")
    return (
        len(parts) == 4 and parts[:2] == ["", "do"] and _top_level_index(node_pointer) is not None
    )


__all__ = [
    "WorktreeAdmissionError",
    "WorktreeAdmissionV1",
    "prepare_worktree_admission",
    "reserve_admission_claim",
    "verify_admission_claim",
]
