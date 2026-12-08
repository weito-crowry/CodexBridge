from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

import codex_bridge.workflows.git_commit as git_commit
from codex_bridge.git_tools import _GitOutput
from tests.test_workflow_git_observation import _git, _repo


def _commit_api() -> Any:
    spec = importlib.util.find_spec("codex_bridge.workflows.git_commit")
    assert spec is not None, "the isolated local commit primitive has not been implemented"
    return importlib.import_module("codex_bridge.workflows.git_commit")


def test_staged_index_observation_exposes_exact_fingerprint_without_writing(
    tmp_path: Path,
) -> None:
    repo, head = _repo(tmp_path)
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()

    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
    )

    assert evidence == {
        "version": 1,
        "ok": True,
        "error": None,
        "branch_ref": "refs/heads/main",
        "head": head,
        "index_fingerprint": evidence["index_fingerprint"],
        "staged_paths": [],
        "unstaged_paths": [],
        "untracked_paths": [],
        "conflicted_paths": [],
    }
    assert len(evidence["index_fingerprint"]) == 64
    assert _git(repo, "rev-parse", "HEAD") == head
    assert index_path.read_bytes() == index_before


def _index_path(repo: Path) -> Path:
    reported = Path(_git(repo, "rev-parse", "--git-path", "index"))
    return reported if reported.is_absolute() else (repo / reported).resolve()


def _prepare(repo: Path, head: str, evidence: dict[str, object], paths: list[str], message: str):
    return _commit_api().prepare_staged_commit(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        branch_ref="refs/heads/main",
        expected_head=head,
        index_fingerprint=str(evidence["index_fingerprint"]),
        staged_paths=paths,
        message=message,
    )


def _apply(repo: Path, prepared: dict[str, object]) -> dict[str, object]:
    return _commit_api().apply_prepared_commit(
        prepared,
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
    )


def test_prepared_commit_binding_normalizes_an_uppercase_expected_head(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "uppercase oid.txt"
    (repo / path).write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    message = "uppercase expected head\n"
    prepared = _prepare(repo, head, evidence, [path], message)
    assert prepared["ok"] is True

    bound = git_commit.verify_prepared_commit_binding(
        prepared,
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        branch_ref="refs/heads/main",
        expected_head=head.upper(),
        index_fingerprint=evidence["index_fingerprint"],
        staged_paths=[path],
        message=message,
    )

    assert bound == prepared


def _reseal(prepared: dict[str, object], **changes: object) -> dict[str, object]:
    payload = {key: value for key, value in prepared.items() if key != "prepared_digest"}
    payload.update(changes)
    return git_commit._seal_prepared(payload)


def test_prepare_and_apply_commit_only_the_exact_staged_tree(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    old_path = "tracked file 日本語.txt"
    renamed_path = "renamed path [x] 日本語.txt"
    staged_path = "new staged & file.txt"
    untracked_path = "untracked file 日本語.txt"
    _git(repo, "mv", "--", old_path, renamed_path)
    staged_content = (repo / renamed_path).read_bytes()
    (repo / renamed_path).write_bytes(b"later unstaged edit\n")
    (repo / staged_path).write_bytes(b"staged bytes\n")
    _git(repo, "add", "--", staged_path)
    (repo / untracked_path).write_bytes(b"untracked bytes\n")

    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    expected_paths = sorted([old_path, renamed_path, staged_path])
    assert evidence["staged_paths"] == expected_paths
    assert evidence["unstaged_paths"] == [renamed_path]
    assert evidence["untracked_paths"] == [untracked_path]
    index_path = _index_path(repo)
    index_before = index_path.read_bytes()
    worktree_before = {
        renamed_path: (repo / renamed_path).read_bytes(),
        untracked_path: (repo / untracked_path).read_bytes(),
    }
    message = "D7 isolated commit 日本語\n"

    prepared = _prepare(repo, head, evidence, expected_paths, message)

    assert prepared["ok"] is True
    assert prepared["status"] == "prepared"
    assert prepared["expected_head"] == head
    assert prepared["staged_paths"] == expected_paths
    assert (
        prepared["message_digest"]
        == hashlib.sha256(
            b"codexbridge.workflow.git-commit-message.v1\0" + message.encode("utf-8")
        ).hexdigest()
    )
    candidate = str(prepared["candidate_oid"])
    assert _git(repo, "rev-parse", "HEAD") == head
    assert index_path.read_bytes() == index_before
    assert {path: (repo / path).read_bytes() for path in worktree_before} == worktree_before

    commit_object = (
        __import__("subprocess")
        .run(
            ["git", "cat-file", "commit", candidate],
            cwd=repo,
            check=True,
            capture_output=True,
            shell=False,
        )
        .stdout
    )
    headers, separator, stored_message = commit_object.partition(b"\n\n")
    assert separator
    assert f"tree {prepared['tree_oid']}".encode() in headers.splitlines()
    assert f"parent {head}".encode() in headers.splitlines()
    assert stored_message == message.encode("utf-8")

    applied = _apply(repo, prepared)
    assert applied == {"version": 1, "ok": True, "status": "applied", "error": None}
    assert _git(repo, "rev-parse", "HEAD") == candidate
    assert _git(repo, "show", f"HEAD:{renamed_path}") == staged_content.decode().strip()
    assert _git(repo, "show", f"HEAD:{staged_path}") == "staged bytes"
    assert not (repo / old_path).exists()
    assert (repo / renamed_path).read_bytes() == b"later unstaged edit\n"
    assert (repo / untracked_path).read_bytes() == b"untracked bytes\n"
    assert _git(repo, "status", "--porcelain")


def test_apply_is_idempotent_after_index_changes_and_does_not_recommit(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    staged_path = "staged.txt"
    (repo / staged_path).write_text("committed\n", encoding="utf-8")
    _git(repo, "add", "--", staged_path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    prepared = _prepare(repo, head, evidence, [staged_path], "commit staged file\n")
    candidate = str(prepared["candidate_oid"])
    first = _apply(repo, prepared)
    assert first["status"] == "applied"

    extra_path = "after-commit.txt"
    (repo / extra_path).write_text("later staged change\n", encoding="utf-8")
    _git(repo, "add", "--", extra_path)
    changed_index = _index_path(repo).read_bytes()
    replay = _apply(repo, prepared)

    assert replay == {"version": 1, "ok": True, "status": "already_applied", "error": None}
    assert _git(repo, "rev-parse", "HEAD") == candidate
    assert _git(repo, "rev-list", "--count", "HEAD") == "2"
    assert _index_path(repo).read_bytes() == changed_index
    assert "after-commit.txt" in _git(repo, "status", "--porcelain")


def test_prepare_rejects_staged_set_or_index_fingerprint_mismatch(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "staged.txt"
    (repo / path).write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )

    wrong_paths = _prepare(repo, head, evidence, [], "message\n")
    wrong_fingerprint = _commit_api().prepare_staged_commit(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        branch_ref="refs/heads/main",
        expected_head=head,
        index_fingerprint="b" * 64,
        staged_paths=[path],
        message="message\n",
    )

    assert wrong_paths["ok"] is False
    assert wrong_paths["error"] == "staged_paths_mismatch"
    assert wrong_fingerprint["ok"] is False
    assert wrong_fingerprint["error"] == "index_fingerprint_mismatch"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_apply_reconciles_update_ref_timeout_when_exact_candidate_is_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, head = _repo(tmp_path)
    path = "timeout staged.txt"
    (repo / path).write_text("content\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    prepared = _prepare(repo, head, evidence, [path], "timeout reconciliation\n")
    original_run = git_commit._run
    timed_out_after_update = False

    def run_with_lost_response(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal timed_out_after_update
        result = original_run(args, **kwargs)  # type: ignore[arg-type]
        if args and args[0] == "update-ref" and result.returncode == 0:
            timed_out_after_update = True
            return _GitOutput(result.returncode, b"", b"", False, True)
        return result

    monkeypatch.setattr(git_commit, "_run", run_with_lost_response)
    result = _apply(repo, prepared)

    assert timed_out_after_update
    assert result == {"version": 1, "ok": True, "status": "already_applied", "error": None}
    assert _git(repo, "rev-parse", "HEAD") == prepared["candidate_oid"]


def test_apply_does_not_overwrite_a_competing_ref_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, head = _repo(tmp_path)
    path = "staged.txt"
    (repo / path).write_text("candidate content\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    prepared = _prepare(repo, head, evidence, [path], "candidate\n")
    tree = _git(repo, "rev-parse", f"{head}^{{tree}}")
    competing = _git(repo, "commit-tree", tree, "-p", head, "-m", "competing")
    original_run = git_commit._run
    raced = False

    def race_before_update(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal raced
        if args and args[0] == "update-ref" and not raced:
            _git(repo, "update-ref", "refs/heads/main", competing, head)
            raced = True
        return original_run(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git_commit, "_run", race_before_update)
    result = _apply(repo, prepared)

    assert raced
    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert _git(repo, "rev-parse", "HEAD") == competing
    assert _git(repo, "rev-parse", f"{prepared['candidate_oid']}^") == head


def test_prepare_rejects_commit_signing_requirement_and_split_index(
    tmp_path: Path,
) -> None:
    repo, head = _repo(tmp_path)
    path = "staged.txt"
    (repo / path).write_text("content\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    _git(repo, "config", "commit.gpgsign", "true")
    signing = _prepare(repo, head, evidence, [path], "signed commit\n")
    assert signing["ok"] is False
    assert signing["error"] == "signing_unsupported"
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "update-index", "--split-index")
    split = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    assert split == {"version": 1, "ok": False, "error": "split_index_unsupported"}


def test_apply_rejects_tampered_receipt_and_changed_index_without_ref_write(
    tmp_path: Path,
) -> None:
    repo, head = _repo(tmp_path)
    path = "staged.txt"
    (repo / path).write_text("first snapshot\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    prepared = _prepare(repo, head, evidence, [path], "prepared snapshot\n")
    tampered = dict(prepared)
    tampered["tree_oid"] = head

    tampered_result = _apply(repo, tampered)
    assert tampered_result["ok"] is False
    assert tampered_result["error"] == "prepared_digest_mismatch"
    assert _git(repo, "rev-parse", "HEAD") == head

    (repo / path).write_text("second snapshot\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    changed_result = _apply(repo, prepared)
    assert changed_result["ok"] is False
    assert changed_result["error"] == "index_fingerprint_mismatch"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_observation_rejects_detached_unborn_and_in_progress_repositories(
    tmp_path: Path,
) -> None:
    detached_root = tmp_path / "detached"
    detached_root.mkdir()
    detached_repo, detached_head = _repo(detached_root)
    _git(detached_repo, "checkout", "--quiet", "--detach", detached_head)
    detached = _commit_api().inspect_staged_index(
        os.fspath(detached_repo), allowed_roots=(os.fspath(detached_repo.parent),)
    )
    assert detached == {"version": 1, "ok": False, "error": "detached_head"}

    unborn_repo = tmp_path / "unborn" / "repo"
    unborn_repo.mkdir(parents=True)
    _git(unborn_repo, "init", "--quiet")
    unborn = _commit_api().inspect_staged_index(
        os.fspath(unborn_repo), allowed_roots=(os.fspath(unborn_repo.parent),)
    )
    assert unborn == {"version": 1, "ok": False, "error": "unborn_head"}

    active_root = tmp_path / "active"
    active_root.mkdir()
    active_repo, _head = _repo(active_root)
    merge_head = Path(_git(active_repo, "rev-parse", "--git-path", "MERGE_HEAD"))
    if not merge_head.is_absolute():
        merge_head = active_repo / merge_head
    merge_head.write_text("fixture marker\n", encoding="ascii")
    in_progress = _commit_api().inspect_staged_index(
        os.fspath(active_repo), allowed_roots=(os.fspath(active_repo.parent),)
    )
    assert in_progress == {"version": 1, "ok": False, "error": "operation_in_progress"}


def test_prepare_ignores_redirect_environment_and_keeps_git_transport_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_root = tmp_path / "target"
    target_root.mkdir()
    redirect_root = tmp_path / "redirect"
    redirect_root.mkdir()
    repo, head = _repo(target_root)
    redirect_repo, redirect_head = _repo(redirect_root)
    path = "target staged.txt"
    (repo / path).write_text("target only\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    monkeypatch.setenv("GIT_DIR", os.fspath(redirect_repo / ".git"))
    captured: list[dict[str, object]] = []
    original_runner = git_commit._run_git

    def capture_runner(args: list[str], **kwargs: object) -> _GitOutput:
        captured.append(kwargs)
        return original_runner(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git_commit, "_run_git", capture_runner)
    prepared = _prepare(repo, head, evidence, [path], "target only\n")
    monkeypatch.delenv("GIT_DIR")
    assert prepared["ok"] is True
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(redirect_repo, "rev-parse", "HEAD") == redirect_head
    overrides = [item.get("env_overrides") for item in captured]
    assert any(
        isinstance(item, dict)
        and item.get("GIT_ALLOW_PROTOCOL") == ""
        and item.get("GIT_NO_LAZY_FETCH") == "1"
        and item.get("GIT_NO_REPLACE_OBJECTS") == "1"
        for item in overrides
    )
    assert all("GIT_DIR" in item.get("unset_env", ()) for item in captured)


def test_update_ref_timeout_without_visible_apply_is_unknown_and_not_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, head = _repo(tmp_path)
    path = "timeout.txt"
    (repo / path).write_text("content\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    prepared = _prepare(repo, head, evidence, [path], "uncertain update\n")
    original_run = git_commit._run
    update_calls = 0

    def timeout_before_update(args: list[str], **kwargs: object) -> _GitOutput:
        nonlocal update_calls
        if args and args[0] == "update-ref":
            update_calls += 1
            return _GitOutput(1, b"", b"", False, True)
        return original_run(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git_commit, "_run", timeout_before_update)
    result = _apply(repo, prepared)

    assert result == {"version": 1, "ok": False, "status": "unknown", "error": "git_timeout"}
    assert update_calls == 1
    assert _git(repo, "rev-parse", "HEAD") == head


def test_prepare_rejects_empty_commit_and_missing_git_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, head = _repo(tmp_path)
    clean = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    empty = _prepare(repo, head, clean, [], "empty commit\n")
    assert empty["ok"] is False
    assert empty["error"] == "empty_staged_set"

    path = "identity staged.txt"
    (repo / path).write_text("content\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    original_run = git_commit._run

    def missing_author(args: list[str], **kwargs: object) -> _GitOutput:
        if args[:2] == ["var", "GIT_AUTHOR_IDENT"]:
            return _GitOutput(1, b"", b"", False, False)
        return original_run(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git_commit, "_run", missing_author)
    missing = _prepare(repo, head, evidence, [path], "identity failure\n")
    assert missing["ok"] is False
    assert missing["error"] == "identity_unavailable"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_inspect_rejects_intent_to_add_index_entries(tmp_path: Path) -> None:
    repo, _head = _repo(tmp_path)
    path = "intent to add.txt"
    (repo / path).write_text("not staged content\n", encoding="utf-8")
    _git(repo, "add", "--intent-to-add", "--", path)

    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )

    assert evidence == {
        "version": 1,
        "ok": False,
        "error": "intent_to_add_unsupported",
    }


def test_apply_rechecks_candidate_tree_and_parent_evidence(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "staged.txt"
    (repo / path).write_text("candidate content\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = _commit_api().inspect_staged_index(
        os.fspath(repo), allowed_roots=(os.fspath(repo.parent),)
    )
    prepared = _prepare(repo, head, evidence, [path], "valid candidate\n")

    wrong_tree = _reseal(prepared, tree_oid=head)
    tree_result = _apply(repo, wrong_tree)
    assert tree_result["ok"] is False
    assert tree_result["error"] == "tree_mismatch"

    head_tree = _git(repo, "rev-parse", f"{head}^{{tree}}")
    wrong_parent = _git(repo, "commit-tree", head_tree, "-m", "other parent")
    wrong_candidate = _git(
        repo,
        "commit-tree",
        str(prepared["tree_oid"]),
        "-p",
        wrong_parent,
        "-m",
        "wrong parent",
    )
    parent_result = _apply(repo, _reseal(prepared, candidate_oid=wrong_candidate))
    assert parent_result["ok"] is False
    assert parent_result["error"] == "candidate_invalid"
    assert _git(repo, "rev-parse", "HEAD") == head
