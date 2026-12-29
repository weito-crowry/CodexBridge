from __future__ import annotations

import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from codex_bridge.git_tools import _GitOutput
from codex_bridge.workflows import worktree_cleanup as cleanup_module
from codex_bridge.workflows.git_worktree import WorktreeClaimStore, _common_dir
from codex_bridge.workflows.service import _RunInspection
from codex_bridge.workflows.worktree_cleanup import RunEvidence, WorktreeCleanup


@dataclass(frozen=True)
class _Fixture:
    repo: Path
    state: Path
    worktree: Path
    branch: str
    common_dir: str
    base: str
    implementation: str
    integration_merge: str | None


def _git(cwd: Path, *args: str) -> str:
    environment = dict(os.environ)
    environment.update({"GIT_AUTHOR_NAME": "W7 Test", "GIT_AUTHOR_EMAIL": "w7@example.test"})
    environment.update({"GIT_COMMITTER_NAME": "W7 Test", "GIT_COMMITTER_EMAIL": "w7@example.test"})
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _make_fixture(tmp_path: Path, *, merged: bool = True, with_commit: bool = True) -> _Fixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.name", "W7 Test")
    _git(repo, "config", "user.email", "w7@example.test")
    (repo / ".gitignore").write_text(
        ".venv/\n__pycache__/\n.pytest_cache/\n.ruff_cache/\n.mypy_cache/\nignored-user/\n",
        encoding="utf-8",
    )
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "tracked.txt")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/dev", base)

    worktree = repo / ".codexbridge-staging" / "worktrees" / "task-501"
    worktree.parent.mkdir(parents=True)
    branch = "refs/heads/codex/workflow-task-501"
    _git(repo, "worktree", "add", "-b", branch.removeprefix("refs/heads/"), str(worktree), base)
    implementation = base
    if with_commit:
        (worktree / "result.txt").write_text("implemented\n", encoding="utf-8")
        _git(worktree, "add", "result.txt")
        _git(worktree, "commit", "-m", "implementation")
        implementation = _git(worktree, "rev-parse", "HEAD")

    integration_merge = None
    if merged and with_commit:
        _git(repo, "merge", "--no-ff", "-m", "merge task 501", branch.removeprefix("refs/heads/"))
        integration_merge = _git(repo, "rev-parse", "HEAD")
    target = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/dev", target)

    state = tmp_path / "state"
    state.mkdir()
    _initialize_claim_store(state, repo, worktree)
    return _Fixture(
        repo,
        state,
        worktree,
        branch,
        _common_dir(os.fspath(repo)),
        base,
        implementation,
        integration_merge,
    )


def _initialize_claim_store(state: Path, repo: Path, target: Path) -> None:
    store = WorktreeClaimStore(state)
    other_run = "run-" + "a" * 32
    store.claim(
        run_id=other_run,
        workflow_id="w7-schema-init",
        repository_common_dir=_common_dir(os.fspath(repo)),
        worktree_path=os.fspath(target.parent / "task-schema-init"),
        branch_ref="refs/heads/codex/w7-schema-init",
        base_ref="refs/remotes/origin/dev",
        base_oid="0" * 40,
        request_digest="a" * 64,
    )
    assert store.release_terminal_verified(("w7-schema-init", other_run))


def _evidence(fixture: _Fixture, **changes: object) -> RunEvidence:
    fields: dict[str, object] = {
        "task_id": 501,
        "run_id": "run-" + "b" * 32,
        "workflow_id": "w7-run-501",
        "worktree_path": os.fspath(fixture.worktree),
        "branch_ref": fixture.branch,
        "repository_common_dir": fixture.common_dir,
        "status": "succeeded",
        "terminal_verified": True,
        "binding_verified": True,
        "worktree_preparation_verified": True,
        "result_workspace_path": os.fspath(fixture.worktree),
        "result_worktree_path": os.fspath(fixture.worktree),
        "result_branch_ref": fixture.branch,
        "verdict": "PASS",
        "base_commit": fixture.base,
        "implementation_commit": fixture.implementation,
    }
    fields.update(changes)
    return RunEvidence(**fields)  # type: ignore[arg-type]


def _cleanup(fixture: _Fixture, evidence: RunEvidence | None = None) -> WorktreeCleanup:
    return WorktreeCleanup(
        fixture.repo,
        fixture.state,
        evidence_loader=lambda task_id: (evidence or _evidence(fixture),),
    )


def _add_claim(fixture: _Fixture) -> None:
    WorktreeClaimStore(fixture.state).claim(
        run_id="run-" + "c" * 32,
        workflow_id="w7-competing-run",
        repository_common_dir=fixture.common_dir,
        worktree_path=os.fspath(fixture.worktree),
        branch_ref=fixture.branch,
        base_ref="refs/remotes/origin/dev",
        base_oid=fixture.base,
        request_digest="c" * 64,
    )


def test_apply_removes_only_native_worktree_and_keeps_branch(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "removed"
    assert result["reason"] == "removed"
    assert not fixture.worktree.exists()
    assert _git(fixture.repo, "rev-parse", fixture.branch) == fixture.implementation
    assert fixture.branch in _git(fixture.repo, "branch", "--list", "--format=%(refname)")


def test_nonzero_remove_after_complete_deletion_reports_removed_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    original_run = cleanup_module._git_run

    def remove_then_fail(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        result = original_run(args, cwd=cwd, output_limit=output_limit)
        if args[:2] == ["worktree", "remove"]:
            assert result.returncode == 0
            return _GitOutput(
                1, b"", b"fatal: remove reported an error after cleanup", False, False
            )
        return result

    monkeypatch.setattr(cleanup_module, "_git_run", remove_then_fail)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "removed"
    assert result["reason"] == "removed_after_git_failure"
    assert result["warning"] == "git_reported_failure_after_worktree_disappeared"
    assert result["git_returncode"] == 1
    assert result["git_stderr"] == "fatal: remove reported an error after cleanup"
    assert not fixture.worktree.exists()
    assert _git(fixture.repo, "rev-parse", fixture.branch) == fixture.implementation


def test_rmdir_failure_is_partial_and_next_apply_recovers_empty_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    original_run = cleanup_module._git_run

    def remove_leave_empty_directory(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        result = original_run(args, cwd=cwd, output_limit=output_limit)
        if args[:2] == ["worktree", "remove"]:
            assert result.returncode == 0
            fixture.worktree.mkdir()
            return _GitOutput(1, b"", b"fatal: simulated post-remove failure", False, False)
        return result

    monkeypatch.setattr(cleanup_module, "_git_run", remove_leave_empty_directory)
    original_rmdir = Path.rmdir

    def fail_target_rmdir(path: Path) -> None:
        if path == fixture.worktree:
            raise PermissionError(5, "simulated access denied", os.fspath(path))
        original_rmdir(path)

    monkeypatch.setattr(Path, "rmdir", fail_target_rmdir)
    cleanup = _cleanup(fixture)

    first = cleanup.cleanup_task(501, apply=True)

    assert first["status"] == "partial_removed"
    assert first["reason"] == "empty_directory_cleanup_failed"
    assert first["cleanup_error"] == "PermissionError (errno=5)"
    assert first["git_returncode"] == 1
    assert fixture.worktree.is_dir()
    assert list(fixture.worktree.iterdir()) == []

    monkeypatch.setattr(Path, "rmdir", original_rmdir)

    def reject_git_remove(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        if args[:2] == ["worktree", "remove"]:
            pytest.fail("recovery must not retry git worktree remove after registration vanished")
        return original_run(args, cwd=cwd, output_limit=output_limit)

    monkeypatch.setattr(cleanup_module, "_git_run", reject_git_remove)
    second = cleanup.cleanup_task(501, apply=True)

    assert second["status"] == "removed"
    assert second["reason"] == "orphan_empty_directory_recovered"
    assert second["warning"] == "git_worktree_registration_already_missing"
    assert not fixture.worktree.exists()
    assert _git(fixture.repo, "rev-parse", fixture.branch) == fixture.implementation


def test_nonempty_orphan_after_nonzero_remove_is_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    original_run = cleanup_module._git_run

    def remove_leave_user_file(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        result = original_run(args, cwd=cwd, output_limit=output_limit)
        if args[:2] == ["worktree", "remove"]:
            assert result.returncode == 0
            fixture.worktree.mkdir()
            (fixture.worktree / "keep.txt").write_text("user data\n", encoding="utf-8")
            return _GitOutput(1, b"", b"fatal: simulated post-remove failure", False, False)
        return result

    monkeypatch.setattr(cleanup_module, "_git_run", remove_leave_user_file)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "partial_removed"
    assert result["reason"] == "unregistered_nonempty_directory_remains"
    assert (fixture.worktree / "keep.txt").read_text(encoding="utf-8") == "user data\n"


def test_reparse_orphan_after_nonzero_remove_is_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    original_run = cleanup_module._git_run
    original_reparse_check = cleanup_module._is_symlink_or_junction
    reparse_active = False

    def remove_leave_reparse_path(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        nonlocal reparse_active
        result = original_run(args, cwd=cwd, output_limit=output_limit)
        if args[:2] == ["worktree", "remove"]:
            assert result.returncode == 0
            fixture.worktree.mkdir()
            reparse_active = True
            return _GitOutput(1, b"", b"fatal: simulated post-remove failure", False, False)
        return result

    def detect_reparse(path: Path) -> bool:
        return (reparse_active and path == fixture.worktree) or original_reparse_check(path)

    monkeypatch.setattr(cleanup_module, "_git_run", remove_leave_reparse_path)
    monkeypatch.setattr(cleanup_module, "_is_symlink_or_junction", detect_reparse)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "partial_removed"
    assert result["reason"] == "worktree_path_reparse_point"
    assert fixture.worktree.is_dir()


def test_claim_blocks_recovery_of_unregistered_empty_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    _git(fixture.repo, "worktree", "remove", "--", os.fspath(fixture.worktree))
    fixture.worktree.mkdir()
    _add_claim(fixture)

    original_run = cleanup_module._git_run

    def reject_git_remove(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        if args[:2] == ["worktree", "remove"]:
            pytest.fail("a held claim must prevent cleanup")
        return original_run(args, cwd=cwd, output_limit=output_limit)

    monkeypatch.setattr(cleanup_module, "_git_run", reject_git_remove)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "retained"
    assert result["reason"] == "claim_present"
    assert fixture.worktree.is_dir()


def test_branch_change_after_nonzero_remove_keeps_orphan_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    original_run = cleanup_module._git_run

    def remove_then_change_branch(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        result = original_run(args, cwd=cwd, output_limit=output_limit)
        if args[:2] == ["worktree", "remove"]:
            assert result.returncode == 0
            fixture.worktree.mkdir()
            _git(fixture.repo, "update-ref", fixture.branch, fixture.base)
            return _GitOutput(1, b"", b"fatal: simulated post-remove failure", False, False)
        return result

    monkeypatch.setattr(cleanup_module, "_git_run", remove_then_change_branch)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "partial_removed"
    assert result["reason"] == "branch_changed_after_removal"
    assert fixture.worktree.is_dir()
    assert _git(fixture.repo, "rev-parse", fixture.branch) == fixture.base


def test_git_failure_diagnostic_is_bounded_and_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    original_run = cleanup_module._git_run
    secret = b"Authorization: Bearer supersecret123 https://user:password@host.example "

    def report_timeout(args: list[str], *, cwd: str, output_limit: int = 256 * 1024):
        if args[:2] == ["worktree", "remove"]:
            return _GitOutput(
                124,
                b"",
                secret + b"diagnostic " * 300,
                True,
                True,
            )
        return original_run(args, cwd=cwd, output_limit=output_limit)

    monkeypatch.setattr(cleanup_module, "_git_run", report_timeout)

    result = _cleanup(fixture).cleanup_task(501, apply=True)
    json_result = cleanup_module.json.dumps(result)

    assert result["status"] == "retained"
    assert result["git_returncode"] == 124
    assert result["git_timed_out"] is True
    assert result["git_output_truncated"] is True
    assert result["git_launch_failed"] is False
    assert len(result["git_stderr"]) <= cleanup_module._GIT_DIAGNOSTIC_LIMIT + 3
    assert "supersecret123" not in json_result
    assert "user:password" not in json_result
    assert "[REDACTED]" in result["git_stderr"]
    assert fixture.worktree.is_dir()


def test_default_plan_is_dry_run(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)

    result = _cleanup(fixture).cleanup_task(501, apply=False)

    assert result["status"] == "candidate"
    assert fixture.worktree.is_dir()


def test_result_evidence_accepts_reused_worktree_preparation(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    inspection = _RunInspection(
        "succeeded",
        "completed",
        None,
        None,
        {
            "result": {
                "workspace": {
                    "path": os.fspath(fixture.worktree),
                    "result": {
                        "ok": True,
                        "operation": "prepare_worktree",
                        "status": "reused",
                        "worktree_path": os.fspath(fixture.worktree),
                        "branch_ref": fixture.branch,
                        "head": fixture.base,
                    },
                },
                "work": {
                    "status": "SUCCEEDED",
                    "data": {"summary": f"Implementation commit {fixture.implementation}"},
                },
                "verdict": "PASS",
            }
        },
        "2026-12-30T00:00:00Z",
    )

    evidence = WorktreeCleanup._result_evidence(inspection)

    assert evidence == (
        True,
        os.fspath(fixture.worktree),
        os.fspath(fixture.worktree),
        fixture.branch,
        "PASS",
        fixture.base,
        fixture.implementation,
    )


def test_unmerged_run_is_retained(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path, merged=False)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "integration_evidence_missing"
    assert fixture.worktree.is_dir()


def test_base_only_run_is_retained(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path, merged=True, with_commit=False)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "implementation_commit_is_base"
    assert fixture.worktree.is_dir()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"status": "running", "terminal_verified": False}, "run_active_or_unknown"),
        ({"status": "needs_reconciliation", "terminal_verified": False}, "run_active_or_unknown"),
        ({"status": "failed"}, "run_not_successful"),
        ({"binding_verified": False}, "run_binding_unverified"),
        ({"result_branch_ref": "refs/heads/codex/other-task"}, "run_path_branch_mismatch"),
    ],
)
def test_ineligible_run_evidence_is_retained(
    tmp_path: Path, changes: dict[str, object], reason: str
) -> None:
    fixture = _make_fixture(tmp_path)

    result = _cleanup(fixture, _evidence(fixture, **changes)).cleanup_task(501, apply=True)

    assert result["reason"] == reason
    assert fixture.worktree.is_dir()


def test_existing_claim_blocks_cleanup(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    _add_claim(fixture)

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "claim_present"
    assert fixture.worktree.is_dir()


def test_claim_added_after_initial_plan_blocks_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    cleanup = _cleanup(fixture)
    original_evaluate = cleanup._evaluate
    calls = 0

    def add_claim_after_plan(task_id: int):
        nonlocal calls
        result = original_evaluate(task_id)
        calls += 1
        if calls == 1:
            _add_claim(fixture)
        return result

    monkeypatch.setattr(cleanup, "_evaluate", add_claim_after_plan)
    result = cleanup.cleanup_task(501, apply=True)

    assert result["reason"] == "claim_present"
    assert fixture.worktree.is_dir()


def test_cleanup_guard_serializes_new_worktree_claim(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    store = WorktreeClaimStore(fixture.state)
    started = threading.Event()

    def acquire_claim():
        started.set()
        return store.claim(
            run_id="run-" + "d" * 32,
            workflow_id="w7-concurrent-run",
            repository_common_dir=fixture.common_dir,
            worktree_path=os.fspath(fixture.worktree),
            branch_ref=fixture.branch,
            base_ref="refs/remotes/origin/dev",
            base_oid=fixture.base,
            request_digest="d" * 64,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.cleanup_guard(
            repository_common_dir=fixture.common_dir,
            worktree_path=os.fspath(fixture.worktree),
            branch_ref=fixture.branch,
        ):
            future = pool.submit(acquire_claim)
            assert started.wait(timeout=2)
            assert not future.done()
        assert future.result(timeout=3).workflow_id == "w7-concurrent-run"


@pytest.mark.parametrize("staged", [False, True])
def test_tracked_dirty_worktree_is_retained(tmp_path: Path, staged: bool) -> None:
    fixture = _make_fixture(tmp_path)
    (fixture.worktree / "tracked.txt").write_text("modified\n", encoding="utf-8")
    if staged:
        _git(fixture.worktree, "add", "tracked.txt")

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "tracked_dirty"
    assert fixture.worktree.is_dir()


def test_assume_unchanged_tracked_file_is_retained(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    _git(fixture.worktree, "update-index", "--assume-unchanged", "tracked.txt")
    (fixture.worktree / "tracked.txt").write_text("hidden modification\n", encoding="utf-8")

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "tracked_index_flags"
    assert fixture.worktree.is_dir()


@pytest.mark.parametrize("ignored", [False, True])
def test_unknown_untracked_or_ignored_asset_is_retained(tmp_path: Path, ignored: bool) -> None:
    fixture = _make_fixture(tmp_path)
    if ignored:
        unknown = fixture.worktree / "ignored-user" / "notes.txt"
        expected_reason = "unknown_ignored"
    else:
        unknown = fixture.worktree / "operator-data.txt"
        expected_reason = "unknown_untracked"
    unknown.parent.mkdir(parents=True, exist_ok=True)
    unknown.write_text("keep\n", encoding="utf-8")

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == expected_reason
    assert unknown.is_file()
    assert fixture.worktree.is_dir()


def test_allowlisted_regenerable_cache_uses_force(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    cache = fixture.worktree / ".pytest_cache" / "v" / "cache" / "nodeids"
    cache.parent.mkdir(parents=True)
    cache.write_text("[]\n", encoding="utf-8")

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["status"] == "removed", result
    assert result["force_used"] is True
    assert not fixture.worktree.exists()
    assert _git(fixture.repo, "rev-parse", fixture.branch) == fixture.implementation


def test_junction_is_retained_without_following_it(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
    junction = fixture.worktree / "linked"
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", f'mklink /J "{junction}" "{outside}"'],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        pytest.skip("junction creation is unavailable")

    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "worktree_path_reparse_point"
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep\n"
    assert fixture.worktree.is_dir()


def test_reparse_point_scan_retains_target_without_descending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    reparse_marker = fixture.worktree / "linked"
    reparse_marker.mkdir()
    (reparse_marker / "keep.txt").write_text("keep\n", encoding="utf-8")
    original_check = cleanup_module._is_symlink_or_junction

    def mark_as_reparse(path: Path) -> bool:
        return Path(path).name == "linked" or original_check(path)

    monkeypatch.setattr(cleanup_module, "_is_symlink_or_junction", mark_as_reparse)
    result = _cleanup(fixture).cleanup_task(501, apply=True)

    assert result["reason"] == "worktree_path_reparse_point"
    assert (reparse_marker / "keep.txt").read_text(encoding="utf-8") == "keep\n"
    assert fixture.worktree.is_dir()


def test_revalidation_catches_asset_added_after_initial_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _make_fixture(tmp_path)
    cleanup = _cleanup(fixture)
    original_evaluate = cleanup._evaluate
    calls = 0

    def add_asset_after_plan(task_id: int):
        nonlocal calls
        result = original_evaluate(task_id)
        calls += 1
        if calls == 1:
            (fixture.worktree / "late-user-asset.txt").write_text("keep\n", encoding="utf-8")
        return result

    monkeypatch.setattr(cleanup, "_evaluate", add_asset_after_plan)
    result = cleanup.cleanup_task(501, apply=True)

    assert result["reason"] == "revalidation_changed"
    assert (fixture.worktree / "late-user-asset.txt").is_file()
    assert fixture.worktree.is_dir()
