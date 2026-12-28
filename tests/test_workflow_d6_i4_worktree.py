from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_bridge.workflows import service as workflow_service_module
from codex_bridge.workflows.d6_git_branch_runtime import run_d6_git_branch_action
from codex_bridge.workflows.git_worktree import (
    WorktreeClaimStore,
    WorktreeFailure,
    prepare_worktree_operation,
    release_worktree_claims_after_terminal,
)
from codex_bridge.workflows.service import _RequestRow, _RunInspection


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--initial-branch=main", os.fspath(repository)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "init", "--bare", os.fspath(remote)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _git(repository, "config", "user.name", "Workflow Test")
    _git(repository, "config", "user.email", "workflow-test@example.invalid")
    (repository / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repository, "add", "--", "base.txt")
    _git(repository, "commit", "-m", "base")
    _git(repository, "remote", "add", "origin", os.fspath(remote))
    _git(repository, "push", "-u", "origin", "main")
    _git(repository, "fetch", "origin")
    (tmp_path / "worktrees").mkdir()
    return repository, _git(repository, "rev-parse", "HEAD")


def _identity(
    run_id: str = "worktree-run-1", workflow_id: str = "worktree-workflow-1"
) -> dict[str, str]:
    return {
        "execution_kind": "d6-root-v1",
        "run_id": run_id,
        "workflow_id": workflow_id,
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "binding_digest": "3" * 64,
        "graph_sha256": "4" * 64,
    }


def _runtime_args(
    repo: Path,
    state_root: Path,
    *,
    run_id: str = "worktree-run-1",
    workflow_id: str = "worktree-workflow-1",
    worktree_path: Path | None = None,
    branch_ref: str = "refs/heads/topic/worktree",
) -> dict[str, object]:
    path = worktree_path or repo.parent / "worktrees" / "topic-worktree"
    arguments = {
        "operation": "prepare_worktree",
        "worktree_path": os.fspath(path),
        "branch_ref": branch_ref,
        "base_ref": "refs/remotes/origin/main",
    }
    return {
        "execution_identity": _identity(run_id, workflow_id),
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "binding_digest": "3" * 64,
        "graph_sha256": "4" * 64,
        "node_pointer": "/do/0",
        "iteration_vector": (),
        "task_name": "prepare-worktree",
        "task_identity": "$[0].prepare-worktree",
        "task_spec": {"call": "codexbridge-git", "with": arguments},
        "arguments": arguments,
        "workspace_root": os.fspath(repo),
        "allowed_roots": (os.fspath(repo.parent),),
        "state_root": os.fspath(state_root),
    }


def _install_memory_steps(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from codex_bridge.workflows import d6_git_branch_runtime

    journal: dict[str, str] = {}

    def memory_step(step_name: str):
        def invoke(**kwargs: object) -> str:
            if step_name not in journal:
                journal[step_name] = d6_git_branch_runtime._git_branch_step_body(**kwargs)
            return journal[step_name]

        return invoke

    monkeypatch.setattr(d6_git_branch_runtime, "_git_branch_step", memory_step)
    return journal


def _direct_prepare(
    repo: Path,
    state_root: Path,
    *,
    run_id: str,
    workflow_id: str,
    worktree_path: Path,
    branch_ref: str,
    operation_digest: str = "a" * 64,
) -> dict[str, object]:
    return prepare_worktree_operation(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        state_root=state_root,
        run_id=run_id,
        workflow_id=workflow_id,
        operation_identity_digest=operation_digest,
        arguments={
            "operation": "prepare_worktree",
            "worktree_path": os.fspath(worktree_path),
            "branch_ref": branch_ref,
            "base_ref": "refs/remotes/origin/main",
        },
    )


def test_worktree_claim_keys_are_atomic_and_distinct_claims_can_run_in_parallel(
    tmp_path: Path,
) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    worktrees = tmp_path / "worktrees"

    def claim(run_id: str, path: Path, branch: str) -> dict[str, object]:
        return _direct_prepare(
            repository,
            state_root,
            run_id=run_id,
            workflow_id=f"workflow-{run_id}",
            worktree_path=path,
            branch_ref=branch,
        )

    shared_path = worktrees / "shared"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(
            pool.map(
                lambda pair: claim(*pair),
                (
                    ("claim-run-a", shared_path, "refs/heads/topic/shared"),
                    ("claim-run-b", shared_path, "refs/heads/topic/shared"),
                ),
            )
        )
    assert sum(result["ok"] is True for result in outcomes) == 1
    assert sum(result["status"] == "blocked" for result in outcomes) == 1

    same_branch_other_path = claim(
        "claim-run-c", worktrees / "different-path", "refs/heads/topic/shared"
    )
    same_path_other_branch = claim("claim-run-d", shared_path, "refs/heads/topic/other")
    assert same_branch_other_path["status"] == "blocked"
    assert same_path_other_branch["status"] == "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        distinct = tuple(
            pool.map(
                lambda pair: claim(*pair),
                (
                    ("parallel-run-a", worktrees / "parallel-a", "refs/heads/topic/a"),
                    ("parallel-run-b", worktrees / "parallel-b", "refs/heads/topic/b"),
                ),
            )
        )
    assert all(result["ok"] is True for result in distinct)


def test_worktree_claim_replay_is_idempotent_and_same_run_different_request_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    worktree_path = tmp_path / "worktrees" / "topic"
    _install_memory_steps(monkeypatch)
    arguments = _runtime_args(repository, state_root, worktree_path=worktree_path)

    first = run_d6_git_branch_action(**arguments)
    replay = run_d6_git_branch_action(**arguments)

    assert first["ok"] is True
    assert first["status"] == "prepared"
    assert first["worktree_path"] == os.fspath(worktree_path.resolve())
    assert replay == first
    assert _git(worktree_path, "branch", "--show-current") == "topic/worktree"

    different = _direct_prepare(
        repository,
        state_root,
        run_id="worktree-run-1",
        workflow_id="worktree-workflow-1",
        worktree_path=tmp_path / "worktrees" / "different",
        branch_ref="refs/heads/topic/different",
        operation_digest="a" * 64,
    )
    assert different["status"] == "blocked"


def test_existing_matching_worktree_is_reused_without_moving_its_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base_oid = _repository(tmp_path)
    worktree_path = tmp_path / "worktrees" / "existing"
    _git(
        repository,
        "worktree",
        "add",
        "-b",
        "topic/existing",
        "--",
        os.fspath(worktree_path),
        "refs/remotes/origin/main",
    )
    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)

    result = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            worktree_path=worktree_path,
            branch_ref="refs/heads/topic/existing",
        )
    )

    assert result["ok"] is True
    assert result["status"] == "reused"
    assert result["head"] == base_oid
    assert _git(repository, "rev-parse", "refs/heads/topic/existing") == base_oid


def test_prunable_worktree_record_is_blocked_without_recreating_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    worktree_path = tmp_path / "worktrees" / "prunable"
    _git(
        repository,
        "worktree",
        "add",
        "-b",
        "topic/prunable",
        "--",
        os.fspath(worktree_path),
        "refs/remotes/origin/main",
    )
    shutil.rmtree(worktree_path)
    listing = subprocess.run(
        ["git", "-C", os.fspath(repository), "worktree", "list", "--porcelain", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    assert b"prunable\0" in listing

    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)
    result = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            worktree_path=worktree_path,
            branch_ref="refs/heads/topic/prunable",
        )
    )

    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert not worktree_path.exists()


def test_locked_missing_worktree_registration_is_blocked_without_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    worktree_path = tmp_path / "worktrees" / "locked-missing"
    _git(
        repository,
        "worktree",
        "add",
        "-b",
        "topic/locked-missing",
        "--",
        os.fspath(worktree_path),
        "refs/remotes/origin/main",
    )
    _git(repository, "worktree", "lock", os.fspath(worktree_path))
    shutil.rmtree(worktree_path)
    listing = subprocess.run(
        ["git", "-C", os.fspath(repository), "worktree", "list", "--porcelain", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    assert b"locked" in listing

    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)
    arguments = _runtime_args(
        repository,
        state_root,
        run_id="locked-missing-run",
        workflow_id="locked-missing-workflow",
        worktree_path=worktree_path,
        branch_ref="refs/heads/topic/locked-missing",
    )
    result = run_d6_git_branch_action(**arguments)

    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert not worktree_path.exists()
    assert WorktreeClaimStore(state_root).find_run("locked-missing-run") is None


def test_registered_path_replaced_by_foreign_repository_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    worktree_path = tmp_path / "worktrees" / "replaced"
    _git(
        repository,
        "worktree",
        "add",
        "-b",
        "topic/replaced",
        "--",
        os.fspath(worktree_path),
        "refs/remotes/origin/main",
    )
    foreign_repository, _ = _repository(tmp_path / "foreign")
    shutil.rmtree(worktree_path)
    shutil.copytree(foreign_repository, worktree_path)

    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)
    result = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            run_id="replaced-run",
            workflow_id="replaced-workflow",
            worktree_path=worktree_path,
            branch_ref="refs/heads/topic/replaced",
        )
    )

    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert _git(worktree_path, "rev-parse", "--git-common-dir") == ".git"
    assert WorktreeClaimStore(state_root).find_run("replaced-run") is None


def test_blocked_preflight_leaves_no_claim_for_another_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)
    worktree_path = tmp_path / "worktrees" / "temporarily-occupied"
    worktree_path.mkdir()
    occupied_file = worktree_path / "keep-until-preflight.txt"
    occupied_file.write_text("occupied\n", encoding="utf-8")

    blocked = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            run_id="preflight-blocked-run",
            workflow_id="preflight-blocked-workflow",
            worktree_path=worktree_path,
            branch_ref="refs/heads/topic/preflight-retry",
        )
    )

    assert blocked["ok"] is False
    assert blocked["status"] == "blocked"
    assert WorktreeClaimStore(state_root).find_run("preflight-blocked-run") is None
    occupied_file.unlink()
    worktree_path.rmdir()

    retried = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            run_id="preflight-retry-run",
            workflow_id="preflight-retry-workflow",
            worktree_path=worktree_path,
            branch_ref="refs/heads/topic/preflight-retry",
        )
    )

    assert retried["ok"] is True
    assert retried["status"] == "prepared"
    assert WorktreeClaimStore(state_root).find_run("preflight-retry-run") is not None


def test_apply_unknown_claim_is_persisted_and_not_released_at_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)
    from codex_bridge.workflows import git_worktree

    original_list = git_worktree._list_worktrees
    list_calls = 0

    def unknown_during_apply(repository_root: str):
        nonlocal list_calls
        list_calls += 1
        if list_calls == 2:
            raise WorktreeFailure("worktree_state_unavailable", "unknown")
        return original_list(repository_root)

    monkeypatch.setattr(git_worktree, "_list_worktrees", unknown_during_apply)
    result = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            run_id="apply-unknown-run",
            workflow_id="apply-unknown-workflow",
        )
    )

    assert result["ok"] is False
    assert result["status"] == "unknown"
    claim = WorktreeClaimStore(state_root).find_run("apply-unknown-run")
    assert claim is not None
    assert claim.state == "unknown"
    assert (
        release_worktree_claims_after_terminal(
            state_root, ("apply-unknown-workflow", "apply-unknown-run")
        )
        is False
    )


def test_service_unknown_keeps_claim_and_verified_terminal_releases_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "workflow-state"
    state_root.mkdir()
    workflow_id = "03cdbf21-70e2-49f6-8894-161f326297f1"
    run_id = "run-0123456789abcdef0123456789abcdef"
    run_directory = state_root / run_id
    run_directory.mkdir()
    (run_directory / "manifest.json").write_text('{"run_format_version":3}\n', encoding="utf-8")
    claims = WorktreeClaimStore(state_root)
    claims.claim(
        run_id=run_id,
        workflow_id=workflow_id,
        repository_common_dir=os.fspath(tmp_path / "repo" / ".git"),
        worktree_path=os.fspath(tmp_path / "worktrees" / "terminal-release"),
        branch_ref="refs/heads/topic/terminal-release",
        base_ref="refs/remotes/origin/main",
        base_oid="1" * 40,
        request_digest="2" * 64,
    )
    row = _RequestRow(
        client_request_id="worktree-terminal-release",
        workflow_id=workflow_id,
        run_id=run_id,
        request_digest="3" * 64,
        state="failed",
        created_at="2026-12-28T00:00:00Z",
        updated_at="2026-12-28T00:00:01Z",
    )
    inspected = {
        "value": _RunInspection(
            "needs_reconciliation",
            "unknown",
            None,
            None,
            None,
            row.updated_at,
        )
    }
    monkeypatch.setattr(
        workflow_service_module,
        "_inspect_d6_reserved_run",
        lambda *args, **kwargs: inspected["value"],
    )

    unknown = workflow_service_module._inspect_run(state_root, row)
    assert unknown._terminal_evidence_verified is False
    assert claims.find_run(run_id) is not None

    inspected["value"] = _RunInspection("failed", "failed", None, None, None, row.updated_at)
    terminal = workflow_service_module._inspect_run(state_root, row)

    assert terminal._terminal_evidence_verified is True
    assert WorktreeClaimStore(state_root).find_run(run_id) is None

    for suffix, persistent_state, mark_state in (
        ("a", "applying", claims.mark_applying),
        ("b", "unknown", claims.mark_unknown),
    ):
        uncertain_run_id = f"run-{suffix * 32}"
        uncertain_workflow_id = (
            "03cdbf21-70e2-49f6-8894-161f326297a1"
            if suffix == "a"
            else "03cdbf21-70e2-49f6-8894-161f326297b2"
        )
        uncertain_directory = state_root / uncertain_run_id
        uncertain_directory.mkdir()
        (uncertain_directory / "manifest.json").write_text(
            '{"run_format_version":3}\n', encoding="utf-8"
        )
        request_digest = f"{suffix}" * 64
        claims.claim(
            run_id=uncertain_run_id,
            workflow_id=uncertain_workflow_id,
            repository_common_dir=os.fspath(tmp_path / f"repo-{suffix}" / ".git"),
            worktree_path=os.fspath(tmp_path / "worktrees" / f"uncertain-{suffix}"),
            branch_ref=f"refs/heads/topic/uncertain-{suffix}",
            base_ref="refs/remotes/origin/main",
            base_oid="1" * 40,
            request_digest=request_digest,
        )
        mark_state(
            run_id=uncertain_run_id,
            workflow_id=uncertain_workflow_id,
            request_digest=request_digest,
        )
        uncertain_row = _RequestRow(
            client_request_id=f"worktree-terminal-uncertain-{suffix}",
            workflow_id=uncertain_workflow_id,
            run_id=uncertain_run_id,
            request_digest="4" * 64,
            state="failed",
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
        retained = workflow_service_module._inspect_run(state_root, uncertain_row)
        assert retained._terminal_evidence_verified is True
        retained_claim = WorktreeClaimStore(state_root).find_run(uncertain_run_id)
        assert retained_claim is not None
        assert retained_claim.state == persistent_state


def test_foreign_repository_path_and_branch_checked_out_elsewhere_are_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    foreign, _ = _repository(tmp_path / "foreign")
    state_root = tmp_path / "runs"
    state_root.mkdir()
    _install_memory_steps(monkeypatch)

    foreign_result = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            worktree_path=foreign,
            branch_ref="refs/heads/topic/foreign",
        )
    )
    active_branch_result = run_d6_git_branch_action(
        **_runtime_args(
            repository,
            state_root,
            run_id="worktree-run-main",
            workflow_id="worktree-workflow-main",
            worktree_path=tmp_path / "worktrees" / "main",
            branch_ref="refs/heads/main",
        )
    )

    assert foreign_result["ok"] is False
    assert foreign_result["status"] == "blocked"
    assert active_branch_result["ok"] is False
    assert active_branch_result["status"] == "blocked"
    assert _git(repository, "branch", "--show-current") == "main"
    assert not (tmp_path / "worktrees" / "main").exists()


def test_existing_branch_change_is_not_overwritten_or_switched(tmp_path: Path) -> None:
    repository, base_oid = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    worktree_path = tmp_path / "worktrees" / "existing-branch"
    _git(repository, "branch", "topic/existing", base_oid)
    prepared = _direct_prepare(
        repository,
        state_root,
        run_id="existing-branch-run",
        workflow_id="existing-branch-workflow",
        worktree_path=worktree_path,
        branch_ref="refs/heads/topic/existing",
    )
    assert prepared["ok"] is True
    (repository / "second.txt").write_text("second\n", encoding="utf-8")
    _git(repository, "add", "--", "second.txt")
    _git(repository, "commit", "-m", "second")
    other_oid = _git(repository, "rev-parse", "HEAD")
    _git(repository, "update-ref", "refs/heads/topic/existing", other_oid)
    from codex_bridge.workflows.git_worktree import apply_prepared_worktree_operation

    applied = apply_prepared_worktree_operation(
        prepared,
        os.fspath(repository),
        allowed_roots=(os.fspath(repository.parent),),
        state_root=state_root,
        run_id="existing-branch-run",
        workflow_id="existing-branch-workflow",
        operation_identity_digest="a" * 64,
        arguments={
            "operation": "prepare_worktree",
            "worktree_path": os.fspath(worktree_path),
            "branch_ref": "refs/heads/topic/existing",
            "base_ref": "refs/remotes/origin/main",
        },
    )

    assert applied["ok"] is False
    assert applied["status"] == "blocked"
    assert _git(repository, "rev-parse", "refs/heads/topic/existing") == other_oid
    assert _git(repository, "branch", "--show-current") == "main"
    assert _git(repository, "rev-parse", "HEAD") == other_oid


def test_dbos_crash_after_git_add_reconciles_and_reacquires_real_worktree(tmp_path: Path) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    worker = Path(__file__).with_name("d6_i4_worktree_recovery_worker.py")
    arguments_path = tmp_path / "worktree-worker-arguments.json"
    crash_marker = tmp_path / "worktree-add-completed.txt"
    run_id = "run-11111111111111111111111111111111"
    workflow_id = "00000000-0000-4000-8000-000000000001"
    run_directory = state_root / run_id
    run_directory.mkdir()
    database = run_directory / "dbos.sqlite"

    def run_dbos_worker(
        mode: str,
        selected_workflow_id: str,
        arguments: dict[str, object],
        selected_database: Path = database,
    ) -> subprocess.CompletedProcess[str]:
        arguments_path.write_text(json.dumps(arguments), encoding="utf-8")
        repository_root = Path(__file__).resolve().parents[1]
        environment = os.environ.copy()
        source_path = os.fspath(repository_root / "src")
        inherited_path = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = os.pathsep.join(
            [source_path, *([inherited_path] if inherited_path else [])]
        )
        return subprocess.run(
            [
                sys.executable,
                os.fspath(worker),
                mode,
                os.fspath(selected_database),
                selected_workflow_id,
                os.fspath(arguments_path),
                os.fspath(crash_marker),
            ],
            cwd=repository_root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
            check=False,
        )

    arguments = _runtime_args(
        repository,
        state_root,
        run_id=run_id,
        workflow_id=workflow_id,
    )
    crashed = run_dbos_worker("crash", workflow_id, arguments)
    assert crashed.returncode == 86, crashed.stdout + crashed.stderr
    assert crash_marker.read_text(encoding="utf-8") == "git worktree add completed\n"
    applying_claim = WorktreeClaimStore(state_root).find_run(run_id)
    assert applying_claim is not None
    assert applying_claim.state == "applying"
    with sqlite3.connect(database) as connection:
        dbos_status = connection.execute(
            "SELECT status FROM workflow_status WHERE workflow_uuid = ?",
            (workflow_id,),
        ).fetchone()
    assert dbos_status == ("PENDING",)

    recovered_process = run_dbos_worker("recover", workflow_id, arguments)
    assert recovered_process.returncode == 0, recovered_process.stdout + recovered_process.stderr
    result_line = next(
        line
        for line in recovered_process.stdout.splitlines()
        if line.startswith("D6_WORKTREE_RESULT=")
    )
    recovered = json.loads(result_line.partition("=")[2])

    assert recovered["ok"] is True
    assert recovered["status"] == "reused"
    recovered_path = Path(recovered["worktree_path"])
    recovered_claim = WorktreeClaimStore(state_root).find_run(run_id)
    assert recovered_claim is not None
    assert recovered_claim.state == "prepared"
    assert _git(recovered_path, "branch", "--show-current") == "topic/worktree"
    dirty_marker = recovered_path / "keep-after-reconcile.txt"
    dirty_marker.write_text("preserve after crash reconciliation\n", encoding="utf-8")
    assert (
        release_worktree_claims_after_terminal(
            state_root,
            (workflow_id, run_id),
        )
        is True
    )
    assert WorktreeClaimStore(state_root).find_run(run_id) is None

    reacquired_run_id = "run-22222222222222222222222222222222"
    reacquired_workflow_id = "00000000-0000-4000-8000-000000000002"
    reacquired_run_directory = state_root / reacquired_run_id
    reacquired_run_directory.mkdir()
    reacquired_database = reacquired_run_directory / "dbos.sqlite"
    reacquire_arguments = _runtime_args(
        repository,
        state_root,
        run_id=reacquired_run_id,
        workflow_id=reacquired_workflow_id,
        worktree_path=recovered_path,
    )
    reacquired_process = run_dbos_worker(
        "start",
        reacquired_workflow_id,
        reacquire_arguments,
        reacquired_database,
    )
    if reacquired_process.returncode != 0:
        pytest.fail(reacquired_process.stdout + reacquired_process.stderr)
    reacquire_line = next(
        line
        for line in reacquired_process.stdout.splitlines()
        if line.startswith("D6_WORKTREE_RESULT=")
    )
    reacquired = json.loads(reacquire_line.partition("=")[2])

    assert reacquired["ok"] is True
    assert reacquired["status"] == "reused"
    assert Path(reacquired["worktree_path"]) == recovered_path
    assert dirty_marker.read_text(encoding="utf-8") == "preserve after crash reconciliation\n"
    assert _git(recovered_path, "branch", "--show-current") == "topic/worktree"
    reacquired_claim = WorktreeClaimStore(state_root).find_run(reacquired_run_id)
    assert reacquired_claim is not None
    assert reacquired_claim.state == "prepared"


def test_dirty_source_checkout_is_preserved_and_worktree_cwd_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    modified = repository / "base.txt"
    modified.write_text("dirty source\n", encoding="utf-8")
    untracked = repository / "untracked source.txt"
    untracked.write_text("keep\n", encoding="utf-8")
    before = _git(repository, "status", "--porcelain=v1", "-z")
    _install_memory_steps(monkeypatch)
    result = run_d6_git_branch_action(**_runtime_args(repository, state_root))
    after = _git(repository, "status", "--porcelain=v1", "-z")

    assert result["ok"] is True
    assert after == before
    assert modified.read_text(encoding="utf-8") == "dirty source\n"
    assert untracked.read_text(encoding="utf-8") == "keep\n"
    assert Path(result["worktree_path"]).is_dir()

    from codex_bridge.workflows.agent_contracts import AgentRequest
    from codex_bridge.workflows.codex_agent_provider import CodexAgentProvider

    provider = CodexAgentProvider(
        port=18001,
        allowed_roots=(os.fspath(tmp_path),),
        workspace_root=os.fspath(repository),
        http_client=SimpleNamespace(port=18001),
    )
    context = provider.capabilities("default").target_context
    request = AgentRequest(
        operation="invoke",
        provider="codex",
        target="default",
        target_context=context,
        session={"mode": "new"},
        handle=None,
        options={"cwd": result["worktree_path"]},
        prompt="inspect the worktree",
        response={"format": "text"},
        wait=False,
        timeout_seconds=None,
    )
    assert provider.prepare(request, context).options == {"cwd": result["worktree_path"]}


def test_claim_survives_store_restart_and_only_verified_terminal_releases_it(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "runs"
    state_root.mkdir()
    database = WorktreeClaimStore(state_root)
    database.claim(
        run_id="terminal-run",
        workflow_id="terminal-workflow",
        repository_common_dir=os.fspath(tmp_path / "repo" / ".git"),
        worktree_path=os.fspath(tmp_path / "worktrees" / "terminal"),
        branch_ref="refs/heads/topic/terminal",
        base_ref="refs/remotes/origin/main",
        base_oid="1" * 40,
        request_digest="2" * 64,
    )

    reopened = WorktreeClaimStore(state_root)
    assert reopened.find_run("terminal-run") is not None
    assert release_worktree_claims_after_terminal(state_root, None) is False
    assert reopened.find_run("terminal-run") is not None
    with pytest.raises(WorktreeFailure) as error:
        reopened.claim(
            run_id="another-run",
            workflow_id="another-workflow",
            repository_common_dir=os.fspath(tmp_path / "repo" / ".git"),
            worktree_path=os.fspath(tmp_path / "worktrees" / "elsewhere"),
            branch_ref="refs/heads/topic/terminal",
            base_ref="refs/remotes/origin/main",
            base_oid="1" * 40,
            request_digest="3" * 64,
        )
    assert error.value.reason == "worktree_claim_conflict"

    assert (
        release_worktree_claims_after_terminal(state_root, ("terminal-workflow", "terminal-run"))
        is True
    )
    assert WorktreeClaimStore(state_root).find_run("terminal-run") is None


def test_v1_claim_store_migrates_without_dropping_persistent_claim(tmp_path: Path) -> None:
    state_root = tmp_path / "runs"
    state_root.mkdir()
    database_path = state_root / "worktree-claims.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """CREATE TABLE worktree_claims (
               run_id TEXT PRIMARY KEY,
               workflow_id TEXT NOT NULL,
               repository_common_dir TEXT NOT NULL,
               repository_key TEXT NOT NULL,
               worktree_path TEXT NOT NULL,
               worktree_path_key TEXT NOT NULL UNIQUE,
               branch_ref TEXT NOT NULL,
               branch_key TEXT NOT NULL,
               base_ref TEXT NOT NULL,
               base_oid TEXT NOT NULL,
               request_digest TEXT NOT NULL,
               state TEXT NOT NULL CHECK (state IN ('claimed', 'prepared')),
               head_oid TEXT,
               created_ms INTEGER NOT NULL,
               updated_ms INTEGER NOT NULL,
               UNIQUE (repository_key, branch_key)
           )"""
    )
    connection.execute("PRAGMA user_version = 1")
    connection.execute(
        """INSERT INTO worktree_claims VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "migration-run",
            "migration-workflow",
            os.fspath(tmp_path / "repo" / ".git"),
            os.path.normcase(os.fspath(tmp_path / "repo" / ".git")),
            os.fspath(tmp_path / "worktrees" / "migration"),
            os.path.normcase(os.fspath(tmp_path / "worktrees" / "migration")),
            "refs/heads/topic/migration",
            "refs/heads/topic/migration",
            "refs/remotes/origin/main",
            "1" * 40,
            "2" * 64,
            "claimed",
            None,
            1,
            1,
        ),
    )
    connection.commit()
    connection.close()

    migrated = WorktreeClaimStore(state_root).find_run("migration-run")

    assert migrated is not None
    assert migrated.workflow_id == "migration-workflow"
    assert migrated.branch_ref == "refs/heads/topic/migration"
    assert migrated.state == "claimed"


def test_worktree_operation_is_registered_in_d6_checkpoint_and_console_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _repository(tmp_path)
    state_root = tmp_path / "runs"
    state_root.mkdir()
    journal = _install_memory_steps(monkeypatch)
    arguments = _runtime_args(repository, state_root)
    run_d6_git_branch_action(**arguments)

    from codex_bridge.console.workflow_execution_projection import _checkpoint_operations
    from codex_bridge.workflows.contracts import canonical_json, parse_strict_json
    from codex_bridge.workflows.d6_checkpoint_evidence import _CheckpointScope, _decode_git_branch
    from codex_bridge.workflows.d6_execution_projection import _checkpoint_json
    from codex_bridge.workflows.d6_git_branch_runtime import _logical_identity, _step_name

    identity = arguments["execution_identity"]
    task_spec = arguments["task_spec"]
    assert type(identity) is dict and type(task_spec) is dict
    logical = _logical_identity(identity, "/do/0", [])
    step_name = _step_name("prepare_worktree", "prepare", logical)
    envelope = parse_strict_json(journal[step_name])
    assert type(envelope) is dict
    revision = SimpleNamespace(
        source_sha256=identity["source_sha256"],
        contract_sha256=identity["contract_sha256"],
        binding_digest=identity["binding_digest"],
    )
    scope = _CheckpointScope(
        execution_identity=identity,
        execution_identity_json=canonical_json(identity),
        execution_id=identity["run_id"],
        workflow_id=identity["workflow_id"],
        definition_id="00000000-0000-4000-8000-000000000001",
        definition_revision=1,
        revision=revision,
        task_map={"/do/0": ("prepare-worktree", "call", task_spec)},
        loop_plan=SimpleNamespace(
            is_d5_revision=True,
            task_scopes=(SimpleNamespace(node_pointer="/do/0", enclosing_loop_pointers=()),),
        ),
        workspace_root=os.fspath(repository),
        max_tasks=10,
    )
    evidence = _decode_git_branch(
        SimpleNamespace(function_id=7, function_name=step_name),
        scope,
        "git_worktree_prepare",
        envelope,
    )

    assert evidence.operation_kind == "git_worktree_prepare"
    assert evidence.phase == "prepare"
    assert evidence.operation_ok is True
    projected = _checkpoint_json(evidence)
    console_checkpoint = _checkpoint_operations([projected], identity["run_id"], {})
    assert console_checkpoint is not None
    assert console_checkpoint[0].operation_kind == "git_worktree_prepare"


def test_worktree_definition_requires_an_explicit_remote_base_ref() -> None:
    from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
    from codex_bridge.workflows.interpreter import OwsError, _validate_d6_git_call

    schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": schema,
            "output_schema": schema,
            "variables": [],
        }
    )
    valid = {
        "operation": "prepare_worktree",
        "worktree_path": os.fspath(Path.cwd() / "worktree-test"),
        "branch_ref": "refs/heads/topic/test",
        "base_ref": "refs/remotes/origin/main",
    }
    _validate_d6_git_call(valid, "task", frozenset(), contract)

    with pytest.raises(OwsError):
        _validate_d6_git_call(
            {**valid, "base_ref": "refs/heads/main"},
            "task",
            frozenset(),
            contract,
        )
