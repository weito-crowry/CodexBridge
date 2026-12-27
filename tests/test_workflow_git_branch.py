from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from codex_bridge.workflows.git_branch import (
    apply_prepared_branch_operation,
    inspect_remote_branch,
    prepare_branch_operation,
)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _init_repo(repo: Path, *, branch: str = "main") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch", branch, os.fspath(repo)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _git(repo, "config", "user.name", "Workflow Test")
    _git(repo, "config", "user.email", "workflow-test@example.invalid")


def _commit(repo: Path, path: str, content: str, message: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _remote_fixture(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    bare = tmp_path / "remote.git"
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "init", "--bare", os.fspath(bare)], check=True, capture_output=True)
    _init_repo(source)
    base = _commit(source, "base.txt", "base\n", "base")
    _git(source, "remote", "add", "origin", os.fspath(bare))
    _git(source, "push", "origin", "main")
    subprocess.run(
        ["git", "clone", os.fspath(bare), os.fspath(checkout)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _git(checkout, "config", "user.name", "Workflow Test")
    _git(checkout, "config", "user.email", "workflow-test@example.invalid")
    return bare, source, checkout, base


def _prepare(
    repo: Path,
    roots: tuple[str, ...],
    arguments: dict[str, object],
) -> dict[str, object]:
    return prepare_branch_operation(
        os.fspath(repo),
        allowed_roots=roots,
        operation_identity_digest="a" * 64,
        arguments=arguments,
    )


def _apply(
    repo: Path,
    roots: tuple[str, ...],
    arguments: dict[str, object],
    prepared: dict[str, object],
) -> dict[str, object]:
    return apply_prepared_branch_operation(
        prepared,
        os.fspath(repo),
        allowed_roots=roots,
        operation_identity_digest="a" * 64,
        arguments=arguments,
    )


def test_fetch_and_inspect_use_explicit_remote_and_refresh_remote_tracking_refs(
    tmp_path: Path,
) -> None:
    _, source, checkout, _ = _remote_fixture(tmp_path)
    roots = (os.fspath(tmp_path),)
    remote_head = _commit(source, "next.txt", "next\n", "next")
    _git(source, "push", "origin", "main")

    before = _git(checkout, "rev-parse", "refs/remotes/origin/main").stdout.strip()
    assert before != remote_head
    prepared = _prepare(checkout, roots, {"operation": "fetch", "remote": "origin"})
    fetched = _apply(checkout, roots, {"operation": "fetch", "remote": "origin"}, prepared)
    assert fetched["ok"] is True
    assert fetched["status"] == "fetched"
    assert _git(checkout, "rev-parse", "refs/remotes/origin/main").stdout.strip() == remote_head

    inspected = inspect_remote_branch(
        os.fspath(checkout),
        allowed_roots=roots,
        remote="origin",
        branch_ref="refs/heads/main",
    )
    assert inspected["ok"] is True
    assert inspected["exists"] is True
    assert inspected["head"] == remote_head
    missing = inspect_remote_branch(
        os.fspath(checkout),
        allowed_roots=roots,
        remote="origin",
        branch_ref="refs/heads/missing",
    )
    assert missing["ok"] is True
    assert missing["exists"] is False
    assert missing["head"] is None


def test_fetch_reconciles_lost_response_without_running_fetch_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, source, checkout, _ = _remote_fixture(tmp_path)
    roots = (os.fspath(tmp_path),)
    _commit(source, "next.txt", "next\n", "next")
    _git(source, "push", "origin", "main")
    arguments: dict[str, object] = {"operation": "fetch", "remote": "origin"}
    prepared = _prepare(checkout, roots, arguments)
    from codex_bridge.workflows import git_branch

    original = git_branch._remote_run
    calls = 0

    def lost_response(*args, **kwargs):
        nonlocal calls
        result = original(*args, **kwargs)
        if args[0][0] == "fetch":
            calls += 1
        if args[0][0] == "fetch" and calls == 1:
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(git_branch, "_remote_run", lost_response)
    with pytest.raises(KeyboardInterrupt):
        _apply(checkout, roots, arguments, prepared)
    recovered = _apply(checkout, roots, arguments, prepared)
    assert recovered["ok"] is False
    assert recovered["status"] == "unknown"
    assert recovered["error"] == "state_changed"
    assert calls == 1


def test_fetch_external_ref_change_is_unknown_and_does_not_skip_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, checkout, _ = _remote_fixture(tmp_path)
    roots = (os.fspath(tmp_path),)
    external_oid = _commit(checkout, "external.txt", "external\n", "external")
    arguments: dict[str, object] = {"operation": "fetch", "remote": "origin"}
    prepared = _prepare(checkout, roots, arguments)
    _git(checkout, "update-ref", "refs/remotes/origin/main", external_oid)

    from codex_bridge.workflows import git_branch

    original = git_branch._remote_run
    fetch_calls = 0

    def count_fetches(args, **kwargs):
        nonlocal fetch_calls
        if args[0][0] == "fetch":
            fetch_calls += 1
        return original(args, **kwargs)

    monkeypatch.setattr(git_branch, "_remote_run", count_fetches)
    result = _apply(checkout, roots, arguments, prepared)

    assert result["ok"] is False
    assert result["status"] == "unknown"
    assert result["error"] == "state_changed"
    assert result["operation"] == "fetch"
    assert result["prepared_digest"] == prepared["prepared_digest"]
    assert fetch_calls == 0


def test_fetch_with_unchanged_tracking_refs_executes_and_succeeds(tmp_path: Path) -> None:
    _, _, checkout, _ = _remote_fixture(tmp_path)
    roots = (os.fspath(tmp_path),)
    arguments: dict[str, object] = {"operation": "fetch", "remote": "origin"}
    prepared = _prepare(checkout, roots, arguments)
    before = _git(checkout, "rev-parse", "refs/remotes/origin/main").stdout.strip()

    result = _apply(checkout, roots, arguments, prepared)
    after = _git(checkout, "rev-parse", "refs/remotes/origin/main").stdout.strip()

    assert result["ok"] is True
    assert result["status"] == "fetched"
    assert before == after


def test_fetch_never_prunes_even_when_remote_config_enables_pruning(tmp_path: Path) -> None:
    _, _, checkout, base_oid = _remote_fixture(tmp_path)
    roots = (os.fspath(tmp_path),)
    stale_ref = "refs/remotes/origin/stale"
    _git(checkout, "update-ref", stale_ref, base_oid)
    _git(checkout, "config", "remote.origin.prune", "true")
    arguments: dict[str, object] = {"operation": "fetch", "remote": "origin"}

    prepared = _prepare(checkout, roots, arguments)
    fetched = _apply(checkout, roots, arguments, prepared)

    assert fetched["ok"] is True
    assert fetched["status"] == "fetched"
    assert _git(checkout, "rev-parse", stale_ref).stdout.strip() == base_oid


def test_create_branch_is_compare_and_set_and_same_intent_reuses_existing_ref(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base_oid = _commit(repo, "base.txt", "base\n", "base")
    roots = (os.fspath(tmp_path),)
    arguments: dict[str, object] = {
        "operation": "create_branch",
        "branch_ref": "refs/heads/topic/new",
        "base_oid": base_oid,
    }
    prepared = _prepare(repo, roots, arguments)
    created = _apply(repo, roots, arguments, prepared)
    assert created["ok"] is True
    assert created["status"] == "created"
    assert _git(repo, "rev-parse", "refs/heads/topic/new").stdout.strip() == base_oid

    repeat = _prepare(repo, roots, arguments)
    assert repeat["ok"] is True
    assert repeat["status"] == "already_exists"
    assert _git(repo, "rev-parse", "refs/heads/topic/new").stdout.strip() == base_oid

    conflict_oid = _commit(repo, "other.txt", "other\n", "other")
    _git(repo, "update-ref", "refs/heads/topic/conflict", conflict_oid)
    conflict = _prepare(
        repo,
        roots,
        {**arguments, "branch_ref": "refs/heads/topic/conflict"},
    )
    assert conflict["ok"] is False
    assert conflict["error"] == "branch_conflict"
    assert _git(repo, "rev-parse", "refs/heads/topic/conflict").stdout.strip() == conflict_oid


def test_create_branch_reconciles_ref_created_before_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base_oid = _commit(repo, "base.txt", "base\n", "base")
    roots = (os.fspath(tmp_path),)
    arguments: dict[str, object] = {
        "operation": "create_branch",
        "branch_ref": "refs/heads/recovered",
        "base_oid": base_oid,
    }
    prepared = _prepare(repo, roots, arguments)
    from codex_bridge.workflows import git_branch

    original = git_branch._run
    crashed = False

    def lost_response(args, **kwargs):
        nonlocal crashed
        result = original(args, **kwargs)
        if args[0] == "update-ref" and result.returncode == 0 and not crashed:
            crashed = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(git_branch, "_run", lost_response)
    with pytest.raises(KeyboardInterrupt):
        _apply(repo, roots, arguments, prepared)
    recovered = _apply(repo, roots, arguments, prepared)
    assert recovered["ok"] is True
    assert recovered["status"] == "already_applied"
    assert _git(repo, "rev-parse", "refs/heads/recovered").stdout.strip() == base_oid


def test_switch_uses_normal_git_switch_and_preserves_nonconflicting_dirty_and_untracked_files(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _commit(repo, "shared.txt", "base\n", "base")
    target_oid = _commit(repo, "target.txt", "target\n", "target")
    _git(repo, "branch", "topic")
    _git(repo, "switch", "main")
    (repo / "shared.txt").write_text("local edit\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("keep me\n", encoding="utf-8")
    roots = (os.fspath(tmp_path),)
    arguments: dict[str, object] = {
        "operation": "switch_branch",
        "branch_ref": "refs/heads/topic",
        "expected_head": target_oid,
    }

    prepared = _prepare(repo, roots, arguments)
    switched = _apply(repo, roots, arguments, prepared)
    assert switched["ok"] is True
    assert switched["status"] == "switched"
    assert _git(repo, "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/topic"
    assert (repo / "shared.txt").read_text(encoding="utf-8") == "local edit\n"
    assert (repo / "untracked.txt").read_text(encoding="utf-8") == "keep me\n"

    repeated = _prepare(repo, roots, arguments)
    assert repeated["ok"] is True
    assert repeated["status"] == "already_on_branch"


def test_switch_reports_overlap_conflict_and_reconciles_lost_success_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _commit(repo, "same.txt", "base\n", "base")
    _git(repo, "branch", "topic")
    _git(repo, "switch", "topic")
    target_oid = _commit(repo, "same.txt", "target\n", "target")
    _git(repo, "switch", "main")
    (repo / "same.txt").write_text("local edit\n", encoding="utf-8")
    roots = (os.fspath(tmp_path),)
    arguments: dict[str, object] = {
        "operation": "switch_branch",
        "branch_ref": "refs/heads/topic",
        "expected_head": target_oid,
    }
    prepared = _prepare(repo, roots, arguments)
    failed = _apply(repo, roots, arguments, prepared)
    assert failed["ok"] is False
    assert failed["status"] == "precondition_failed"
    assert failed["error"] == "switch_conflict"
    assert _git(repo, "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/main"
    assert (repo / "same.txt").read_text(encoding="utf-8") == "local edit\n"

    _git(repo, "checkout", "--", "same.txt")
    retry_prepared = _prepare(repo, roots, arguments)
    from codex_bridge.workflows import git_branch

    original = git_branch._run
    crashed = False

    def lost_response(args, **kwargs):
        nonlocal crashed
        result = original(args, **kwargs)
        if args[:2] == ["switch", "--"] and result.returncode == 0 and not crashed:
            crashed = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(git_branch, "_run", lost_response)
    with pytest.raises(KeyboardInterrupt):
        _apply(repo, roots, arguments, retry_prepared)
    recovered = _apply(repo, roots, arguments, retry_prepared)
    assert recovered["ok"] is True
    assert recovered["status"] == "already_applied"
    assert _git(repo, "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/topic"


def test_invalid_refs_and_workspace_outside_allowed_roots_are_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base_oid = _commit(repo, "base.txt", "base\n", "base")
    outside = tmp_path / "outside"
    outside.mkdir()
    invalid = _prepare(
        repo,
        (os.fspath(tmp_path),),
        {
            "operation": "create_branch",
            "branch_ref": "refs/heads/../escape",
            "base_oid": base_oid,
        },
    )
    assert invalid["ok"] is False
    assert invalid["error"] == "branch_ref_invalid"
    denied = prepare_branch_operation(
        os.fspath(repo),
        allowed_roots=(os.fspath(outside),),
        operation_identity_digest=hashlib.sha256(b"scope").hexdigest(),
        arguments={
            "operation": "create_branch",
            "branch_ref": "refs/heads/allowed-check",
            "base_oid": base_oid,
        },
    )
    assert denied["ok"] is False
    assert denied["error"] == "workspace_outside_allowed_roots"
