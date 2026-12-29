from __future__ import annotations

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

from codex_bridge.workflows.contracts import ContractInvalid, compile_contract
from codex_bridge.workflows.git_worktree import (
    WorktreeClaimStore,
    WorktreeFailure,
    apply_prepared_worktree_operation,
    prepare_worktree_operation,
    release_worktree_claims_after_terminal,
)
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowService,
    _assert_strict_admission_capacity,
    _PreparedRequest,
    _reserve_request,
)
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.worktree_admission import (
    WorktreeAdmissionError,
    _operation_identity_digest,
    prepare_worktree_admission,
    reserve_admission_claim,
)


def _fixture() -> tuple[dict[str, Any], dict[str, Any]]:
    fixture_root = Path(__file__).parent / "fixtures"
    definition = yaml.safe_load(
        (fixture_root / "workflow_w6_b_dedicated_worktree.yaml").read_text(encoding="utf-8")
    )
    contract = json.loads(
        (fixture_root / "workflow_w6_b_dedicated_worktree.contract.json").read_text(
            encoding="utf-8"
        )
    )
    return definition, contract


def _rev7_fixture() -> tuple[dict[str, Any], dict[str, Any]]:
    fixture_root = Path(__file__).parent / "fixtures"
    definition = yaml.safe_load(
        (fixture_root / "workflow_w6_b_codexbridge_development_rev7.yaml").read_text(
            encoding="utf-8"
        )
    )
    contract = json.loads(
        (fixture_root / "workflow_w6_b_codexbridge_development_rev7.contract.json").read_text(
            encoding="utf-8"
        )
    )
    return definition, contract


def _task_input(tmp_path: Path, taskhub_id: int, *, path: Path | None = None) -> dict[str, Any]:
    worktree_parent = tmp_path / ".codexbridge-staging" / "worktrees"
    worktree_parent.mkdir(parents=True, exist_ok=True)
    selected_path = path or worktree_parent / f"task-{taskhub_id}"
    return {
        "taskhub_id": taskhub_id,
        "worktree_path": os.fspath(selected_path),
        "branch_ref": f"refs/heads/codex/task-{taskhub_id}",
    }


def _rev7_input(workspace: Path, taskhub_id: int, branch_name: str) -> dict[str, Any]:
    (workspace / ".codexbridge-staging" / "worktrees").mkdir(parents=True, exist_ok=True)
    return {
        "taskhub_id": taskhub_id,
        "github_issue_id": 405,
        "working_directory": os.fspath(workspace),
        "base_branch": "main",
        "git_branch": branch_name,
    }


def _named_task(definition: dict[str, Any], name: str) -> dict[str, Any]:
    pending = [definition["do"]]
    while pending:
        tasks = pending.pop()
        for task in tasks:
            if name in task:
                return task[name]
            task_spec = next(iter(task.values()))
            if type(task_spec.get("do")) is list:
                pending.append(task_spec["do"])
    raise AssertionError(f"task not found: {name}")


def _git_repository(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", os.fspath(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", os.fspath(path), "config", "user.name", "W6-B Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", os.fspath(path), "config", "user.email", "w6b@example.invalid"],
        check=True,
        capture_output=True,
    )
    (path / "README.md").write_text("worktree admission fixture\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", os.fspath(path), "add", "README.md"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", os.fspath(path), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", os.fspath(path), "update-ref", "refs/remotes/origin/main", "HEAD"],
        check=True,
        capture_output=True,
    )
    return path.resolve()


def _saved_d6_service(
    tmp_path: Path,
    *,
    fixture: tuple[dict[str, Any], dict[str, Any]] | None = None,
    enable_strict_agent: bool = False,
) -> tuple[WorkflowService, Any, Any, Path]:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = _git_repository(tmp_path / "repository")
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    definition, contract = _fixture() if fixture is None else fixture
    root = repository.create_d6(
        mutation_request_id="w6b-dedicated-definition-01",
        source_yaml=yaml.safe_dump(definition, sort_keys=False),
        max_live_codex_jobs=1,
        contract=contract,
    )
    from codex_bridge.workflows.manager import WorkflowWorkerManager

    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(os.fspath(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_agent=enable_strict_agent,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=enable_strict_agent,
        enable_strict_child_workflows=True,
    )
    return service, manager, root, workspace


def test_worktree_contract_pins_task_node_and_rejects_shared_root_writes(
    tmp_path: Path,
) -> None:
    definition, contract = _fixture()
    repository = _git_repository(tmp_path / "repository")
    normalized_input = _task_input(tmp_path, 965)
    admission = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        normalized_input,
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    assert admission.taskhub_id == 965
    assert admission.repository_root == os.fspath(repository)
    assert admission.worktree_path == os.fspath(Path(normalized_input["worktree_path"]).resolve())

    wrong_pointer = {**contract["worktree_admission"], "node_pointer": "/do/1/result"}
    with pytest.raises(WorktreeAdmissionError):
        prepare_worktree_admission(
            wrong_pointer,
            definition,
            normalized_input,
            os.fspath(repository),
            (os.fspath(tmp_path),),
        )

    shared_root_write = json.loads(json.dumps(definition))
    shared_root_write["do"].append(
        {
            "write-root": {
                "call": "codexbridge-git",
                "with": {
                    "operation": "create_branch",
                    "branch_ref": "refs/heads/codex/task-965",
                    "base_oid": "1" * 40,
                },
            }
        }
    )
    with pytest.raises(WorktreeAdmissionError):
        prepare_worktree_admission(
            contract["worktree_admission"],
            shared_root_write,
            normalized_input,
            os.fspath(repository),
            (os.fspath(tmp_path),),
        )

    shared_root_agent = json.loads(json.dumps(definition))
    shared_root_agent["do"][1] = {
        "agent": {
            "call": "codexbridge-agent",
            "with": {"options": {"cwd": "${ .workspace_root }"}},
        }
    }
    with pytest.raises(WorktreeAdmissionError):
        prepare_worktree_admission(
            contract["worktree_admission"],
            shared_root_agent,
            normalized_input,
            os.fspath(repository),
            (os.fspath(tmp_path),),
        )

    shared_root_command = json.loads(json.dumps(definition))
    shared_root_command["do"][1]["inspect-worktree"]["with"]["cwd"] = "${ .workspace_root }"
    with pytest.raises(WorktreeAdmissionError):
        prepare_worktree_admission(
            contract["worktree_admission"],
            shared_root_command,
            normalized_input,
            os.fspath(repository),
            (os.fspath(tmp_path),),
        )

    unsupported_call = json.loads(json.dumps(definition))
    unsupported_call["do"].append(
        {"unverified-job": {"call": "codex-job", "with": {"task": "write"}}}
    )
    with pytest.raises(WorktreeAdmissionError):
        prepare_worktree_admission(
            contract["worktree_admission"],
            unsupported_call,
            normalized_input,
            os.fspath(repository),
            (os.fspath(tmp_path),),
        )

    no_mode_contract = {
        key: value for key, value in contract.items() if key != "worktree_admission"
    }
    assert compile_contract(no_mode_contract).worktree_admission is None
    invalid_contract = json.loads(json.dumps(contract))
    invalid_contract["worktree_admission"]["branch_ref_field"] = "undefined_branch"
    with pytest.raises(ContractInvalid):
        compile_contract(invalid_contract)


def test_rev7_profile_admits_variable_fetch_and_collect_loop_fixture(tmp_path: Path) -> None:
    definition, contract = _rev7_fixture()
    compiled = compile_contract(contract)
    assert compiled.worktree_admission == contract["worktree_admission"]
    missing_original_input = json.loads(json.dumps(contract))
    missing_original_input["input_schema"]["required"].remove("github_issue_id")
    with pytest.raises(ContractInvalid):
        compile_contract(missing_original_input)
    repository = _git_repository(tmp_path / "repository")
    normalized_input = _rev7_input(repository, 965, "codex/w6-b-review-fix")

    admission = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        normalized_input,
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )

    assert admission.repository_root == os.fspath(repository)
    assert admission.worktree_path == os.fspath(
        repository / ".codexbridge-staging" / "worktrees" / "task-965"
    )
    assert admission.branch_ref == "refs/heads/codex/w6-b-review-fix"
    assert admission.base_ref == "refs/remotes/origin/main"
    dash_branch = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        _rev7_input(repository, 966, "-w6-arbitrary-branch"),
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    assert dash_branch.branch_ref == "refs/heads/-w6-arbitrary-branch"
    loop = _named_task(definition, "implementation_loop")
    loop_task_names = {next(iter(task)) for task in loop["do"]}
    assert {
        "route_session",
        "implement",
        "repair",
        "store_work",
        "judge",
        "normalize_review",
        "store_review",
    } <= loop_task_names


@pytest.mark.asyncio
async def test_rev7_profile_allows_distinct_tasks_but_rejects_branch_and_shared_root_conflicts(
    tmp_path: Path,
) -> None:
    service, manager, root, workspace = _saved_d6_service(
        tmp_path,
        fixture=_rev7_fixture(),
        enable_strict_agent=True,
    )
    first_input = _rev7_input(workspace, 965, "codex/w6-b-review-fix")
    second_input = _rev7_input(workspace, 966, "codex/w6-b-review-fix-two")
    try:
        first = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="w6b-rev7-task-965",
            input_data=first_input,
            workspace_root=os.fspath(workspace),
        )
        second = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="w6b-rev7-task-966",
            input_data=second_input,
            workspace_root=os.fspath(workspace),
        )
        claims = WorktreeClaimStore(manager.state_root)
        first_claim = claims.find_run(first.reservation.run_id)
        second_claim = claims.find_run(second.reservation.run_id)
        assert first_claim is not None
        assert first_claim.branch_ref == "refs/heads/codex/w6-b-review-fix"
        assert second_claim is not None
        assert second_claim.branch_ref == "refs/heads/codex/w6-b-review-fix-two"

        with pytest.raises(WorkflowConcurrencyConflict) as same_branch:
            service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-rev7-task-967-same-branch",
                input_data=_rev7_input(workspace, 967, "codex/w6-b-review-fix"),
                workspace_root=os.fspath(workspace),
            )
        assert same_branch.value.reason_code == "workspace_conflict"

        with pytest.raises(WorkflowConcurrencyConflict) as shared_root:
            _assert_strict_admission_capacity(
                manager.state_root,
                os.fspath(workspace),
                manager.allowed_roots,
            )
        assert shared_root.value.reason_code == "workspace_conflict"
    finally:
        await manager.shutdown()


def test_rev7_profile_rejects_workspace_invariant_and_cwd_mismatches(tmp_path: Path) -> None:
    definition, contract = _rev7_fixture()
    repository = _git_repository(tmp_path / "repository")
    normalized_input = _rev7_input(repository, 965, "codex/w6-b-review-fix")
    cases: list[dict[str, Any]] = []

    changed_workspace = json.loads(json.dumps(definition))
    _named_task(changed_workspace, "plan_workspace")["with"]["value"] = "${ . }"
    cases.append(changed_workspace)

    changed_fetch_cwd = json.loads(json.dumps(definition))
    _named_task(changed_fetch_cwd, "fetch_base")["with"]["cwd"] = (
        "${ $cbvars.workflow.workspace.path }"
    )
    cases.append(changed_fetch_cwd)

    changed_fetch_argv = json.loads(json.dumps(definition))
    _named_task(changed_fetch_argv, "fetch_base")["with"]["argv"] = ["git", "status"]
    cases.append(changed_fetch_argv)

    changed_command_cwd = json.loads(json.dumps(definition))
    _named_task(changed_command_cwd, "verify_worktree")["with"]["cwd"] = (
        "${ $cbvars.workflow.args.working_directory }"
    )
    cases.append(changed_command_cwd)

    changed_agent_cwd = json.loads(json.dumps(definition))
    _named_task(changed_agent_cwd, "collect")["with"]["options"]["cwd"] = (
        "${ $cbvars.workflow.args.working_directory }"
    )
    cases.append(changed_agent_cwd)

    bypass_prepare = json.loads(json.dumps(definition))
    _named_task(bypass_prepare, "route_branch")["switch"][0]["fetch"]["then"] = "collect"
    cases.append(bypass_prepare)

    bypass_work_agent = json.loads(json.dumps(definition))
    _named_task(bypass_work_agent, "route_session")["switch"][0]["first"]["then"] = "store_work"
    cases.append(bypass_work_agent)

    injected_loop_set = json.loads(json.dumps(definition))
    loop = _named_task(injected_loop_set, "implementation_loop")
    loop["do"].insert(3, {"injected_set": {"set": "${ {handle:{thread_id:$input.thread_id}} }"}})
    cases.append(injected_loop_set)

    changed_continue_thread = json.loads(json.dumps(definition))
    _named_task(changed_continue_thread, "repair")["with"]["session"]["thread_id"] = (
        "${ $cbvars.workflow.args.thread_id }"
    )
    cases.append(changed_continue_thread)

    for candidate in cases:
        with pytest.raises(WorktreeAdmissionError):
            prepare_worktree_admission(
                contract["worktree_admission"],
                candidate,
                normalized_input,
                os.fspath(repository),
                (os.fspath(tmp_path),),
            )


def test_pre_admission_claim_is_reused_by_native_prepare_and_parent_overlap_is_rejected(
    tmp_path: Path,
) -> None:
    definition, contract = _fixture()
    repository = _git_repository(tmp_path / "repository")
    normalized_input = _task_input(tmp_path, 965)
    admission = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        normalized_input,
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    state_root = tmp_path / "state"
    state_root.mkdir()
    run_id = "run-11111111111111111111111111111111"
    workflow_id = "00000000-0000-4000-8000-000000000001"
    admission_claim = reserve_admission_claim(
        state_root,
        admission,
        run_id=run_id,
        workflow_id=workflow_id,
    )
    arguments = {
        "operation": "prepare_worktree",
        "worktree_path": admission.worktree_path,
        "branch_ref": admission.branch_ref,
        "base_ref": admission.base_ref,
    }
    operation_identity_digest = _operation_identity_digest(
        admission.node_pointer,
        run_id=run_id,
        workflow_id=workflow_id,
    )
    prepared = prepare_worktree_operation(
        os.fspath(repository),
        allowed_roots=(os.fspath(tmp_path),),
        state_root=state_root,
        run_id=run_id,
        workflow_id=workflow_id,
        operation_identity_digest=operation_identity_digest,
        arguments=arguments,
    )
    assert prepared["ok"] is True
    claim_after_prepare = WorktreeClaimStore(state_root).find_run(run_id)
    assert claim_after_prepare is not None
    assert claim_after_prepare.request_digest == admission_claim.request_digest
    assert claim_after_prepare.base_oid

    applied = apply_prepared_worktree_operation(
        prepared,
        os.fspath(repository),
        allowed_roots=(os.fspath(tmp_path),),
        state_root=state_root,
        run_id=run_id,
        workflow_id=workflow_id,
        operation_identity_digest=operation_identity_digest,
        arguments=arguments,
    )
    assert applied["ok"] is True
    assert Path(applied["worktree_path"]).is_dir()
    prepared_claim = WorktreeClaimStore(state_root).find_run(run_id)
    assert prepared_claim is not None and prepared_claim.state == "prepared"
    assert release_worktree_claims_after_terminal(state_root, None) is False
    assert WorktreeClaimStore(state_root).find_run(run_id) is not None
    assert release_worktree_claims_after_terminal(state_root, (workflow_id, run_id)) is True
    assert WorktreeClaimStore(state_root).find_run(run_id) is None

    parent_claim_store = WorktreeClaimStore(state_root)
    parent_claim_store.claim(
        run_id="parent-path-run",
        workflow_id="parent-path-workflow",
        repository_common_dir=os.fspath(repository / ".git"),
        worktree_path=os.fspath(tmp_path / "parent-worktree"),
        branch_ref="refs/heads/topic/parent",
        base_ref="refs/remotes/origin/main",
        base_oid="1" * 40,
        request_digest="2" * 64,
    )
    with pytest.raises(WorktreeFailure) as child_conflict:
        parent_claim_store.claim(
            run_id="child-path-run",
            workflow_id="child-path-workflow",
            repository_common_dir=os.fspath(tmp_path / "another-repository" / ".git"),
            worktree_path=os.fspath(tmp_path / "parent-worktree" / "nested"),
            branch_ref="refs/heads/topic/child",
            base_ref="refs/remotes/origin/main",
            base_oid="1" * 40,
            request_digest="3" * 64,
        )
    assert child_conflict.value.reason == "worktree_claim_conflict"


def test_worktree_admission_rejects_case_aliases(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("case alias behavior is Windows-specific")
    definition, contract = _fixture()
    repository = _git_repository(tmp_path / "repository")
    real_parent = tmp_path / "real-worktrees"
    real_parent.mkdir()
    real_input = {
        "taskhub_id": 965,
        "worktree_path": os.fspath(real_parent / "task-965"),
        "branch_ref": "refs/heads/codex/task-965",
    }
    first = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        real_input,
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    through_case_alias = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        {**real_input, "worktree_path": os.fspath(real_parent / "TASK-965")},
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    from codex_bridge.workflows.git_worktree import _path_key

    assert _path_key(first.worktree_path) == _path_key(through_case_alias.worktree_path)
    state_root = tmp_path / "state"
    state_root.mkdir()
    reserve_admission_claim(
        state_root,
        first,
        run_id="junction-run-01",
        workflow_id="junction-workflow-01",
    )
    with pytest.raises(WorktreeFailure) as alias_conflict:
        reserve_admission_claim(
            state_root,
            through_case_alias,
            run_id="case-alias-run-01",
            workflow_id="case-alias-workflow-01",
        )
    assert alias_conflict.value.reason == "worktree_claim_conflict"


def test_worktree_admission_rejects_junction_parent_alias(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("junction behavior is Windows-specific")
    definition, contract = _fixture()
    repository = _git_repository(tmp_path / "repository")
    real_parent = tmp_path / "real-worktrees"
    real_parent.mkdir()
    alias_parent = tmp_path / "junction-worktrees"
    result = subprocess.run(
        [
            "cmd.exe",
            "/d",
            "/c",
            f'mklink /J "{alias_parent}" "{real_parent}"',
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("the current Windows account cannot create a directory junction")
    real_input = {
        "taskhub_id": 965,
        "worktree_path": os.fspath(real_parent / "task-965"),
        "branch_ref": "refs/heads/codex/task-965",
    }
    through_junction = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        {**real_input, "worktree_path": os.fspath(alias_parent / "task-965")},
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    first = prepare_worktree_admission(
        contract["worktree_admission"],
        definition,
        real_input,
        os.fspath(repository),
        (os.fspath(tmp_path),),
    )
    from codex_bridge.workflows.git_worktree import _path_key

    assert _path_key(first.worktree_path) == _path_key(through_junction.worktree_path)
    state_root = tmp_path / "state"
    state_root.mkdir()
    reserve_admission_claim(
        state_root,
        first,
        run_id="junction-run-01",
        workflow_id="junction-workflow-01",
    )
    with pytest.raises(WorktreeFailure) as alias_conflict:
        reserve_admission_claim(
            state_root,
            through_junction,
            run_id="junction-alias-run-01",
            workflow_id="junction-alias-workflow-01",
        )
    assert alias_conflict.value.reason == "worktree_claim_conflict"


@pytest.mark.asyncio
async def test_same_repository_distinct_tasks_are_admitted_and_replay_is_idempotent(
    tmp_path: Path,
) -> None:
    service, manager, root, workspace = _saved_d6_service(tmp_path)
    try:
        first_input = _task_input(tmp_path, 965)
        second_input = _task_input(tmp_path, 966)
        first = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="w6b-admit-task-965-01",
            input_data=first_input,
            workspace_root=os.fspath(workspace),
        )
        second = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="w6b-admit-task-966-01",
            input_data=second_input,
            workspace_root=os.fspath(workspace),
        )
        assert first.reservation.run_id != second.reservation.run_id
        claims = WorktreeClaimStore(manager.state_root)
        first_claim = claims.find_run(first.reservation.run_id)
        second_claim = claims.find_run(second.reservation.run_id)
        assert first_claim is not None and first_claim.worktree_path.endswith("task-965")
        assert second_claim is not None and second_claim.worktree_path.endswith("task-966")

        replay = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="w6b-admit-task-965-01",
            input_data=first_input,
            workspace_root=os.fspath(workspace),
        )
        assert replay.replayed is True
        assert replay.reservation.run_id == first.reservation.run_id
        assert claims.find_run(first.reservation.run_id) == first_claim

        with pytest.raises(WorkflowConcurrencyConflict) as same_path:
            service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-admit-task-965-02",
                input_data=first_input,
                workspace_root=os.fspath(workspace),
            )
        assert same_path.value.reason_code == "workspace_conflict"

        alternate_parent = tmp_path / "alternate-worktrees"
        alternate_parent.mkdir()
        same_branch_input = _task_input(
            tmp_path,
            965,
            path=alternate_parent / "task-965",
        )
        with pytest.raises(WorkflowConcurrencyConflict) as same_branch:
            service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-admit-task-965-same-branch",
                input_data=same_branch_input,
                workspace_root=os.fspath(workspace),
            )
        assert same_branch.value.reason_code == "workspace_conflict"

        same_path_different_branch = {
            **first_input,
            "branch_ref": "refs/heads/other/task-965",
        }
        with pytest.raises(WorkflowConcurrencyConflict) as same_path_other_branch:
            service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-admit-task-965-same-path",
                input_data=same_path_different_branch,
                workspace_root=os.fspath(workspace),
            )
        assert same_path_other_branch.value.reason_code == "workspace_conflict"

        with pytest.raises(WorkflowConcurrencyConflict) as shared_root:
            _assert_strict_admission_capacity(
                manager.state_root,
                os.fspath(workspace),
                manager.allowed_roots,
            )
        assert shared_root.value.reason_code == "workspace_conflict"

        legacy_prepared = _PreparedRequest(
            client_request_id="w6b-legacy-shared-root-01",
            definition_text="{}",
            definition_sha256="1" * 64,
            input_text="{}",
            input_sha256="2" * 64,
            input_data={},
            workspace_root=os.fspath(workspace),
            request_digest="3" * 64,
            max_live_codex_jobs=1,
        )
        with pytest.raises(WorkflowConcurrencyConflict) as generic_root:
            _reserve_request(manager, manager.state_root, 18001, legacy_prepared)
        assert generic_root.value.reason_code == "workspace_conflict"

        reopened = WorktreeClaimStore(manager.state_root)
        assert reopened.find_run(first.reservation.run_id) == first_claim
        assert reopened.find_run(second.reservation.run_id) == second_claim

        restarted_manager = type(manager)(
            state_root=manager.state_root,
            allowed_roots=manager.allowed_roots,
            enable_isolated_strict_runtime=True,
            enable_strict_child_workflows=True,
        )
        restarted_service = WorkflowService(
            restarted_manager,
            codex_bridge_port=18001,
            enable_isolated_strict_runtime=True,
            enable_strict_child_workflows=True,
        )
        try:
            restored = restarted_service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-admit-task-967-after-restart",
                input_data=_task_input(tmp_path, 967),
                workspace_root=os.fspath(workspace),
            )
            restored_claim = reopened.find_run(restored.reservation.run_id)
            assert restored_claim is not None
            assert restored_claim.worktree_path.endswith("task-967")
        finally:
            await restarted_manager.shutdown()
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_dedicated_worktree_admission_keeps_unknown_claim_and_five_root_limit(
    tmp_path: Path,
) -> None:
    service, manager, root, workspace = _saved_d6_service(tmp_path)
    try:
        claims = WorktreeClaimStore(manager.state_root)
        reservations = []
        for taskhub_id in range(2001, 2006):
            reserved = service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id=f"w6b-capacity-{taskhub_id}",
                input_data=_task_input(tmp_path, taskhub_id),
                workspace_root=os.fspath(workspace),
            )
            reservations.append(reserved)
        with pytest.raises(WorkflowConcurrencyConflict) as sixth:
            service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-capacity-2006",
                input_data=_task_input(tmp_path, 2006),
                workspace_root=os.fspath(workspace),
            )
        assert sixth.value.reason_code == "workflow_count_limit"

        first_claim = claims.find_run(reservations[0].reservation.run_id)
        assert first_claim is not None
        claims.mark_unknown(
            run_id=first_claim.run_id,
            workflow_id=first_claim.workflow_id,
            request_digest=first_claim.request_digest,
        )
        with pytest.raises(WorkflowConcurrencyConflict):
            service._reserve_d6_root(
                definition_id=root.definition_id,
                revision=1,
                client_request_id="w6b-unknown-hold-01",
                input_data=_task_input(tmp_path, 2010),
                workspace_root=os.fspath(workspace),
            )
        retained = claims.find_run(first_claim.run_id)
        assert retained is not None and retained.state == "unknown"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_failed_worker_start_releases_verified_admission_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.manager import WorkflowManagerError
    from codex_bridge.workflows.service import WorkflowStartFailed

    service, manager, root, workspace = _saved_d6_service(tmp_path)
    repository = StrictWorkflowDefinitionRepository(
        manager.state_root,
        store=StrictWorkflowDefinitionStore(manager.state_root),
    )
    saved = repository.get_d6(root.definition_id, 1)
    request_id = "w6b-start-failure-task-4001"
    prepared = service._prepare_strict_saved_run(
        saved,
        request_id,
        _task_input(tmp_path, 4001),
        os.fspath(workspace),
    )

    async def fail_worker_start(*_args: Any, **_kwargs: Any) -> Any:
        raise WorkflowManagerError("isolated start failure")

    monkeypatch.setattr(manager, "start_worker", fail_worker_start)
    try:
        with pytest.raises(WorkflowStartFailed) as failure:
            await service._admit_d6_saved_run(prepared, client_request_id=request_id)
        assert failure.value.snapshot.status == "failed_to_start"
        row = service_module._find_request_base(manager.state_root, request_id)
        assert row is not None
        inspection = service_module._inspect_run(
            manager.state_root,
            row,
            allowed_roots=manager.allowed_roots,
        )
        assert inspection.status == "failed_to_start"
        assert WorktreeClaimStore(manager.state_root).find_run(row.run_id) is None
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_concurrent_same_worktree_admission_has_one_winner(tmp_path: Path) -> None:
    service, manager, root, workspace = _saved_d6_service(tmp_path)
    same_input = _task_input(tmp_path, 3001)

    def reserve(request_id: str) -> Any:
        return service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id=request_id,
            input_data=same_input,
            workspace_root=os.fspath(workspace),
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(reserve, "w6b-race-task-3001-a")
            second_future = executor.submit(reserve, "w6b-race-task-3001-b")
            outcomes = []
            for future in (first_future, second_future):
                try:
                    outcomes.append(future.result())
                except WorkflowConcurrencyConflict as error:
                    outcomes.append(error)
        successes = [item for item in outcomes if not isinstance(item, Exception)]
        conflicts = [item for item in outcomes if isinstance(item, WorkflowConcurrencyConflict)]
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert conflicts[0].reason_code == "workspace_conflict"
    finally:
        await manager.shutdown()
