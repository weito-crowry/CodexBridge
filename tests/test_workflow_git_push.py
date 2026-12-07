from __future__ import annotations

import importlib
import importlib.util
import os
from pathlib import Path

import pytest

from codex_bridge.git_tools import _GitOutput
from tests.test_workflow_git_observation import _git, _repo


def _push_api():
    spec = importlib.util.find_spec("codex_bridge.workflows.git_push")
    assert spec is not None, "the isolated Git push primitive has not been implemented"
    return importlib.import_module("codex_bridge.workflows.git_push")


def _fixture(tmp_path: Path, *, seed_remote: bool = True) -> tuple[Path, Path, str]:
    repo, base = _repo(tmp_path)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "--quiet", os.fspath(remote))
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    _git(repo, "config", "core.hooksPath", os.fspath(hooks))
    _git(remote, "config", "core.hooksPath", os.fspath(hooks))
    _git(repo, "remote", "add", "origin", os.fspath(remote))
    if seed_remote:
        _git(repo, "push", "--quiet", "origin", f"{base}:refs/heads/main")
    return repo, remote, base


def _candidate(repo: Path) -> tuple[str, bytes, bytes, str]:
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()
    status_before = _git(repo, "status", "--porcelain=v1", input_bytes=None)
    path = repo / "candidate.txt"
    path.write_text("candidate commit\n", encoding="utf-8")
    _git(repo, "add", "--", path.name)
    _git(repo, "commit", "--quiet", "-m", "push candidate")
    head = _git(repo, "rev-parse", "HEAD")
    return head, index_before, index_path.read_bytes(), status_before


def _prepare(repo: Path, head: str, expected_remote_head: str | None):
    return _push_api().prepare_push_commit(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        remote="origin",
        branch_ref="refs/heads/main",
        expected_head=head,
        expected_remote_head=expected_remote_head,
    )


def _apply(repo: Path, prepared: dict[str, object]):
    return _push_api().apply_prepared_push(
        prepared,
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
    )


def test_prepare_apply_pushes_exact_branch_and_replays_without_second_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _push_api()
    repo, remote, base = _fixture(tmp_path)
    candidate, _index_before_commit, index_before_push, status_before_push = _candidate(repo)
    head_before = _git(repo, "rev-parse", "HEAD")
    refs_before = _git(remote, "for-each-ref", "--format=%(refname) %(objectname)")
    prepared = _prepare(repo, candidate, base)

    assert prepared["ok"] is True
    assert prepared["status"] == "prepared"
    assert os.fspath(remote) not in str(prepared)
    assert _git(remote, "rev-parse", "refs/heads/main") == base
    assert "url" not in prepared

    push_calls = 0
    original_run = api._run

    def count_push(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal push_calls
        if args and args[0] == "push":
            assert args[1:5] == [
                "--porcelain",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "--",
            ]
            assert args[5:] == ["origin", f"{candidate}:refs/heads/main"]
            assert not any("force" in argument for argument in args)
            push_calls += 1
        return original_run(args, **kwargs)

    monkeypatch.setattr(api, "_run", count_push)
    applied = _apply(repo, prepared)
    replayed = _apply(repo, prepared)

    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert replayed["ok"] is True
    assert replayed["status"] == "already_applied"
    assert os.fspath(remote) not in str(applied)
    assert push_calls == 1
    assert _git(remote, "rev-parse", "refs/heads/main") == candidate
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert (repo / ".git" / "index").read_bytes() == index_before_push
    assert _git(repo, "status", "--porcelain=v1", input_bytes=None) == status_before_push
    assert _git(remote, "for-each-ref", "--format=%(refname) %(objectname)") == (
        f"refs/heads/main {candidate}"
    )
    assert refs_before == f"refs/heads/main {base}"


def test_null_expected_remote_head_creates_only_the_named_branch(tmp_path: Path) -> None:
    repo, remote, _base = _fixture(tmp_path, seed_remote=False)
    candidate, _index_before_commit, index_before_push, _status_before_push = _candidate(repo)
    prepared = _prepare(repo, candidate, None)
    assert prepared["ok"] is True
    assert _git(remote, "for-each-ref", "--format=%(refname)") == ""

    result = _apply(repo, prepared)

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert _git(remote, "rev-parse", "refs/heads/main") == candidate
    assert _git(remote, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    assert (repo / ".git" / "index").read_bytes() == index_before_push


def test_prepare_rejects_expected_remote_mismatch_without_remote_write(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)

    result = _prepare(repo, candidate, "0" * len(base))

    assert result == {
        "version": 1,
        "ok": False,
        "status": "precondition_failed",
        "error": "remote_head_mismatch",
    }
    assert _git(remote, "rev-parse", "refs/heads/main") == base


def test_apply_rejects_unsupported_multiple_push_urls(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _prepare(repo, candidate, base)
    assert prepared["ok"] is True
    _git(repo, "config", "remote.origin.pushurl", os.fspath(tmp_path / "other.git"))

    result = _apply(repo, prepared)

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "remote_configuration_unsupported"
    assert _git(remote, "rev-parse", "refs/heads/main") == base


def test_apply_rejects_changed_remote_url_digest(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _prepare(repo, candidate, base)
    assert prepared["ok"] is True
    other_remote = tmp_path / "replacement.git"
    _git(tmp_path, "init", "--bare", "--quiet", os.fspath(other_remote))
    _git(repo, "remote", "set-url", "origin", os.fspath(other_remote))

    result = _apply(repo, prepared)

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "remote_configuration_changed"
    assert _git(remote, "rev-parse", "refs/heads/main") == base
    assert _git(other_remote, "for-each-ref", "--format=%(refname)") == ""


def test_apply_rejects_changed_local_head(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _prepare(repo, candidate, base)
    assert prepared["ok"] is True
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(repo, "add", "--", "later.txt")
    _git(repo, "commit", "--quiet", "-m", "later")
    later_head = _git(repo, "rev-parse", "HEAD")

    result = _apply(repo, prepared)

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "head_changed"
    assert _git(repo, "rev-parse", "HEAD") == later_head
    assert _git(remote, "rev-parse", "refs/heads/main") == base


def test_prepare_rejects_non_fast_forward_expected_remote_head(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    clone = tmp_path / "divergent"
    _git(tmp_path, "clone", "--quiet", "--branch", "main", os.fspath(remote), os.fspath(clone))
    _git(clone, "config", "user.name", "Push fixture")
    _git(clone, "config", "user.email", "push@example.invalid")
    _git(clone, "config", "core.hooksPath", os.fspath(tmp_path / "empty-hooks"))
    (clone / "divergent.txt").write_text("other history\n", encoding="utf-8")
    _git(clone, "add", "--", "divergent.txt")
    _git(clone, "commit", "--quiet", "-m", "divergent")
    _git(clone, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    divergent = _git(remote, "rev-parse", "refs/heads/main")
    result = _prepare(repo, candidate, divergent)

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "remote_head_not_ancestor"
    assert _git(remote, "rev-parse", "refs/heads/main") == divergent
    assert divergent != base


def test_prepare_rejects_remote_push_options_and_unsafe_remote_names(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    _git(repo, "config", "push.pushOption", "fixture-option")

    result = _prepare(repo, candidate, base)
    invalid_remote = _push_api().prepare_push_commit(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        remote="https://invalid.example/path",
        branch_ref="refs/heads/main",
        expected_head=candidate,
        expected_remote_head=base,
    )

    assert result["ok"] is False
    assert result["error"] == "remote_configuration_unsupported"
    assert invalid_remote["ok"] is False
    assert invalid_remote["error"] == "remote_invalid"
    assert "https://invalid.example" not in str(invalid_remote)
    assert _git(remote, "rev-parse", "refs/heads/main") == base


def test_push_timeout_reconciles_exact_remote_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _push_api()
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _prepare(repo, candidate, base)
    original_run = api._run
    push_calls = 0

    def timeout_after_push(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal push_calls
        result = original_run(args, **kwargs)
        if args and args[0] == "push":
            push_calls += 1
            return _GitOutput(result.returncode, result.stdout, result.stderr, False, True)
        return result

    monkeypatch.setattr(api, "_run", timeout_after_push)
    result = _apply(repo, prepared)
    replayed = _apply(repo, prepared)

    assert result["ok"] is True
    assert result["status"] == "already_applied"
    assert replayed["ok"] is True
    assert replayed["status"] == "already_applied"
    assert push_calls == 1
    assert _git(remote, "rev-parse", "refs/heads/main") == candidate


def test_prepare_classifies_remote_read_timeout_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _push_api()
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    original_run = api._run

    def timeout_ls_remote(args: list[str], **kwargs: object) -> _GitOutput:
        if args and args[0] == "ls-remote":
            return _GitOutput(-1, b"", b"", False, True)
        return original_run(args, **kwargs)

    monkeypatch.setattr(api, "_run", timeout_ls_remote)
    result = _prepare(repo, candidate, base)

    assert result == {
        "version": 1,
        "ok": False,
        "status": "unknown",
        "error": "git_timeout",
    }
    assert _git(remote, "rev-parse", "refs/heads/main") == base


def test_push_reads_back_utf8_branch_ref(tmp_path: Path) -> None:
    repo, remote, base = _fixture(tmp_path)
    branch_ref = "refs/heads/機能/修正"
    _git(repo, "branch", "-m", "機能/修正")
    _git(repo, "push", "--quiet", "origin", f"{base}:{branch_ref}")
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _push_api().prepare_push_commit(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        remote="origin",
        branch_ref=branch_ref,
        expected_head=candidate,
        expected_remote_head=base,
    )

    assert prepared["ok"] is True, prepared
    result = _apply(repo, prepared)

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert _git(remote, "rev-parse", branch_ref) == candidate


def test_apply_rechecks_remote_url_immediately_before_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _push_api()
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _prepare(repo, candidate, base)
    replacement = tmp_path / "replacement.git"
    _git(tmp_path, "init", "--bare", "--quiet", os.fspath(replacement))
    original_run = api._run
    changed = False

    def change_url_after_remote_read(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal changed
        result = original_run(args, **kwargs)
        if args and args[0] == "ls-remote" and not changed:
            _git(repo, "remote", "set-url", "origin", os.fspath(replacement))
            changed = True
        return result

    monkeypatch.setattr(api, "_run", change_url_after_remote_read)
    result = _apply(repo, prepared)

    assert changed
    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "remote_configuration_changed"
    assert _git(remote, "rev-parse", "refs/heads/main") == base
    assert _git(replacement, "for-each-ref", "--format=%(refname)") == ""


def test_apply_reports_unknown_if_remote_url_changes_after_push_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _push_api()
    repo, remote, base = _fixture(tmp_path)
    candidate, _before, _after, _status = _candidate(repo)
    prepared = _prepare(repo, candidate, base)
    original_run = api._run
    changed = False

    def change_url_after_push(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal changed
        result = original_run(args, **kwargs)
        if args and args[0] == "push" and result.returncode == 0:
            _git(repo, "remote", "set-url", "origin", remote.as_uri())
            changed = True
        return result

    monkeypatch.setattr(api, "_run", change_url_after_push)
    result = _apply(repo, prepared)

    assert changed
    assert _git(remote, "rev-parse", "refs/heads/main") == candidate
    assert result["ok"] is False
    assert result["status"] == "unknown"
    assert result["error"] == "remote_configuration_changed_after_push"
