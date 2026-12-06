from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

import codex_bridge.git_tools as git_tools
import codex_bridge.workflows.git_observation as observation
from codex_bridge.git_tools import _GitOutput
from codex_bridge.workflows.contracts import MAX_OUTPUT_BYTES, canonical_json


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_bytes,
        check=True,
        capture_output=True,
        text=input_bytes is None,
        encoding="utf-8" if input_bytes is None else None,
        shell=False,
    )
    if input_bytes is not None:
        return result.stdout.decode("ascii").strip()
    return result.stdout.strip()


def _repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo with 日本語"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True, shell=False)
    _git(repo, "config", "user.name", "Workflow Git Test")
    _git(repo, "config", "user.email", "git-observation@example.invalid")
    _git(repo, "branch", "-M", "main")
    (repo / "tracked file 日本語.txt").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "--", "tracked file 日本語.txt")
    _git(repo, "commit", "--quiet", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _observe(repo: Path, *, base_commit: str | None = None, roots: tuple[str, ...] | None = None):
    return observation.observe_git_state(
        os.fspath(repo),
        allowed_roots=roots or (os.fspath(repo.parent),),
        base_commit=base_commit,
    )


def _assert_error(result: dict[str, object], reason: str) -> None:
    assert result == {"version": 1, "ok": False, "error": reason}


def _stdout_output(stdout: bytes, *, truncated: bool = False) -> _GitOutput:
    return _GitOutput(0, stdout, b"", truncated, False)


def test_observe_clean_head_branch_and_domain_separated_digest(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)

    result = _observe(repo)

    assert result["version"] == 1
    assert result["ok"] is True
    assert result["error"] is None
    assert result["head"] == head
    assert result["branch"] == "main"
    assert result["base_commit"] == head
    assert result["base_is_ancestor"] is True
    assert result["clean"] is True
    for name in (
        "staged_paths",
        "unstaged_paths",
        "untracked_paths",
        "conflicted_paths",
        "base_to_head_paths",
        "base_to_worktree_paths",
    ):
        assert result[name] == []

    digest = result["observation_digest"]
    digest_input = dict(result)
    digest_input.pop("observation_digest")
    expected = hashlib.sha256(
        b"codexbridge.workflow.git-observation.v1\0" + canonical_json(digest_input).encode("utf-8")
    ).hexdigest()
    assert digest == expected
    assert str(tmp_path) not in canonical_json(result)
    assert len(canonical_json(result).encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_observe_staged_unstaged_and_untracked_paths_without_path_rewriting(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    tracked = "tracked file 日本語.txt"
    staged = "space 日本語 [x] & staged.txt"
    untracked = "space 日本語 [x] & untracked.txt"
    (repo / tracked).write_text("unstaged edit\n", encoding="utf-8")
    (repo / staged).write_text("staged content\n", encoding="utf-8")
    _git(repo, "add", "--", staged)
    (repo / untracked).write_text("untracked content\n", encoding="utf-8")

    result = _observe(repo, base_commit=base)

    assert result["staged_paths"] == [staged]
    assert result["unstaged_paths"] == [tracked]
    assert result["untracked_paths"] == [untracked]
    assert result["conflicted_paths"] == []
    assert result["base_to_head_paths"] == []
    assert result["base_to_worktree_paths"] == sorted([staged, tracked])
    assert result["clean"] is False


def test_observe_rename_without_rename_detection_keeps_both_paths(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    old_path = "tracked file 日本語.txt"
    new_path = "renamed path 日本語 [x].txt"
    _git(repo, "mv", "--", old_path, new_path)

    result = _observe(repo, base_commit=base)

    assert result["staged_paths"] == sorted([old_path, new_path])
    assert result["unstaged_paths"] == []
    assert result["base_to_head_paths"] == []
    assert result["base_to_worktree_paths"] == sorted([old_path, new_path])


def test_observe_committed_change_and_non_ancestor_base(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / "committed change.txt").write_text("new\n", encoding="utf-8")
    _git(repo, "add", "--", "committed change.txt")
    _git(repo, "commit", "--quiet", "-m", "change")

    ancestor_result = _observe(repo, base_commit=base)
    assert ancestor_result["base_is_ancestor"] is True
    assert ancestor_result["base_to_head_paths"] == ["committed change.txt"]
    assert ancestor_result["base_to_worktree_paths"] == ["committed change.txt"]
    assert ancestor_result["clean"] is True

    _git(repo, "branch", "sibling")
    _git(repo, "checkout", "--quiet", "main")
    _git(repo, "checkout", "--quiet", "--orphan", "orphan")
    _git(repo, "rm", "-rf", "--", ".")
    (repo / "sibling change.txt").write_text("sibling\n", encoding="utf-8")
    _git(repo, "add", "--", "sibling change.txt")
    _git(repo, "commit", "--quiet", "-m", "orphan root")
    sibling_base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "--quiet", "main")

    non_ancestor = _observe(repo, base_commit=sibling_base)
    assert non_ancestor["base_is_ancestor"] is False


def test_observe_detached_head_and_linked_worktree(tmp_path: Path) -> None:
    repo, _head = _repo(tmp_path)
    _git(repo, "checkout", "--quiet", "--detach")
    detached = _observe(repo)
    assert detached["ok"] is True
    assert detached["branch"] is None

    linked_path = tmp_path / "linked worktree 日本語"
    _git(repo, "worktree", "add", "--quiet", "-b", "linked-branch", os.fspath(linked_path))
    linked = _observe(linked_path)
    assert linked["ok"] is True
    assert linked["branch"] == "linked-branch"
    assert linked["head"] == detached["head"]


def test_observe_conflict_paths_are_separate_from_other_status(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "--", "conflict.txt")
    _git(repo, "commit", "--quiet", "-m", "add conflict fixture")
    _git(repo, "branch", "right")
    _git(repo, "checkout", "--quiet", "-b", "left")
    (repo / "conflict.txt").write_text("left\n", encoding="utf-8")
    _git(repo, "commit", "--quiet", "-am", "left")
    _git(repo, "checkout", "--quiet", "right")
    (repo / "conflict.txt").write_text("right\n", encoding="utf-8")
    _git(repo, "commit", "--quiet", "-am", "right")
    merge = subprocess.run(
        ["git", "merge", "left"],
        cwd=repo,
        check=False,
        capture_output=True,
        shell=False,
    )
    assert merge.returncode != 0

    result = _observe(repo, base_commit=base)

    assert result["conflicted_paths"] == ["conflict.txt"]
    assert result["clean"] is False


@pytest.mark.parametrize("kind", ["nonrepo", "bare", "unborn"])
def test_observe_unavailable_repository_shapes(tmp_path: Path, kind: str) -> None:
    repo = tmp_path / kind
    repo.mkdir()
    if kind == "bare":
        subprocess.run(["git", "init", "--bare", "--quiet"], cwd=repo, check=True, shell=False)
    elif kind == "unborn":
        subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True, shell=False)

    _assert_error(_observe(repo), "repository_unavailable")


def test_observe_rejects_outside_and_nested_workspace_roots(tmp_path: Path) -> None:
    repo, _base = _repo(tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    _assert_error(
        _observe(repo, roots=(os.fspath(allowed),)),
        "workspace_outside_allowed_roots",
    )

    nested = repo / "nested"
    nested.mkdir()
    _assert_error(_observe(nested), "repository_root_mismatch")


@pytest.mark.parametrize(
    ("base_commit", "expected_error"),
    [
        ("HEAD", "base_invalid"),
        ("f" * 39, "base_invalid"),
        ("0" * 40, "base_unavailable"),
        ("f" * 64, "base_unavailable"),
    ],
)
def test_observe_rejects_invalid_and_unavailable_base_oids(
    tmp_path: Path,
    base_commit: str,
    expected_error: str,
) -> None:
    repo, _base = _repo(tmp_path)
    _assert_error(_observe(repo, base_commit=base_commit), expected_error)


def test_observe_rejects_full_oid_that_is_not_a_commit(tmp_path: Path) -> None:
    repo, _base = _repo(tmp_path)
    object_oid = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"blob\n")

    _assert_error(_observe(repo, base_commit=object_oid), "base_not_commit")


def test_observe_ignores_git_repository_redirect_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, head = _repo(tmp_path)
    decoy_root = tmp_path / "decoy-root"
    decoy_root.mkdir()
    decoy, _decoy_head = _repo(decoy_root)
    monkeypatch.setenv("GIT_DIR", os.fspath(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", os.fspath(decoy))
    monkeypatch.setenv("GIT_INDEX_FILE", os.fspath(tmp_path / "decoy-index"))
    monkeypatch.setenv("GIT_COMMON_DIR", os.fspath(decoy / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", os.fspath(decoy / ".git" / "objects"))
    monkeypatch.setenv(
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        os.fspath(decoy / ".git" / "objects"),
    )
    monkeypatch.setenv("GIT_QUARANTINE_PATH", os.fspath(tmp_path / "quarantine"))
    monkeypatch.setenv("GIT_DISCOVERY_ACROSS_FILESYSTEM", "1")
    monkeypatch.setenv("GIT_REPLACE_REF_BASE", "refs/replace/decoy/")

    result = _observe(repo)

    assert result["ok"] is True
    assert result["head"] == head
    assert result["branch"] == "main"


def test_observation_disables_lazy_fetch_and_git_transports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _head = _repo(tmp_path)
    original_popen = git_tools.subprocess.Popen
    environments: list[dict[str, str]] = []

    def inspect_environment(*args: object, **kwargs: object):
        environment = kwargs.get("env")
        assert isinstance(environment, dict)
        environments.append(environment)
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(git_tools.subprocess, "Popen", inspect_environment)

    result = _observe(repo)

    assert result["ok"] is True
    assert environments
    assert all(environment.get("GIT_NO_LAZY_FETCH") == "1" for environment in environments)
    assert all(environment.get("GIT_ALLOW_PROTOCOL") == "" for environment in environments)


def test_observe_does_not_write_head_or_index(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "--", "staged.txt")
    head_file = repo / ".git" / "HEAD"
    index_file = repo / ".git" / "index"
    head_before = head_file.read_bytes()
    index_before = index_file.read_bytes()
    status_before = _git(repo, "status", "--porcelain=v1", "-z", "--no-renames")

    result = _observe(repo, base_commit=base)

    assert result["ok"] is True
    assert head_file.read_bytes() == head_before
    assert index_file.read_bytes() == index_before
    assert _git(repo, "status", "--porcelain=v1", "-z", "--no-renames") == status_before


@pytest.mark.parametrize(
    ("fault", "expected_error"),
    [
        ("truncated", "output_truncated"),
        ("timeout", "git_timeout"),
        ("porcelain", "output_invalid"),
        ("path_encoding", "output_invalid"),
    ],
)
def test_observe_fails_closed_for_runner_and_porcelain_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    expected_error: str,
) -> None:
    repo, _head = _repo(tmp_path)
    real_run = observation._run_git

    def injected(
        args: list[str],
        *,
        cwd: str,
        output_limit: int,
        unset_env: tuple[str, ...],
        env_overrides: dict[str, str] | None = None,
    ) -> _GitOutput:
        if args[:2] == ["--no-pager", "status"]:
            if fault == "truncated":
                return _stdout_output(b"?? partial\0", truncated=True)
            if fault == "timeout":
                return _GitOutput(-15, b"", b"", False, True)
            if fault == "porcelain":
                return _stdout_output(b"??bad\0")
            if fault == "path_encoding":
                return _stdout_output(b"?? \xff\0")
        return real_run(
            args,
            cwd=cwd,
            output_limit=output_limit,
            unset_env=unset_env,
            env_overrides=env_overrides,
        )

    monkeypatch.setattr(observation, "_run_git", injected)

    result = _observe(repo)

    _assert_error(result, expected_error)


def test_observe_rejects_oversize_result_without_truncating_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _head = _repo(tmp_path)
    real_run = observation._run_git
    raw = b"".join(f"?? file-{index:04d}-".encode() + b"x" * 100 + b"\0" for index in range(900))

    def oversized_status(
        args: list[str],
        *,
        cwd: str,
        output_limit: int,
        unset_env: tuple[str, ...],
        env_overrides: dict[str, str] | None = None,
    ) -> _GitOutput:
        if args[:2] == ["--no-pager", "status"]:
            return _stdout_output(raw)
        return real_run(
            args,
            cwd=cwd,
            output_limit=output_limit,
            unset_env=unset_env,
            env_overrides=env_overrides,
        )

    monkeypatch.setattr(observation, "_run_git", oversized_status)

    _assert_error(_observe(repo), "result_too_large")


def test_observe_rechecks_head_before_returning_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, original_head = _repo(tmp_path)
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(repo, "add", "--", "later.txt")
    _git(repo, "commit", "--quiet", "-m", "later")
    real_run = observation._run_git
    head_reads = 0

    def change_head_on_final_read(
        args: list[str],
        *,
        cwd: str,
        output_limit: int,
        unset_env: tuple[str, ...],
        env_overrides: dict[str, str] | None = None,
    ) -> _GitOutput:
        nonlocal head_reads
        if (
            args[:4] == ["--no-pager", "rev-parse", "--verify", "--end-of-options"]
            and args[4] == "HEAD^{commit}"
        ):
            head_reads += 1
            if head_reads == 2:
                return _stdout_output((original_head + "\n").encode("ascii"))
        return real_run(
            args,
            cwd=cwd,
            output_limit=output_limit,
            unset_env=unset_env,
            env_overrides=env_overrides,
        )

    monkeypatch.setattr(observation, "_run_git", change_head_on_final_read)

    _assert_error(_observe(repo), "observation_changed")


def test_observe_rechecks_branch_before_returning_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _head = _repo(tmp_path)
    real_run = observation._run_git
    branch_reads = 0

    def change_branch_on_final_read(
        args: list[str],
        *,
        cwd: str,
        output_limit: int,
        unset_env: tuple[str, ...],
        env_overrides: dict[str, str] | None = None,
    ) -> _GitOutput:
        nonlocal branch_reads
        if args[:2] == ["--no-pager", "symbolic-ref"]:
            branch_reads += 1
            if branch_reads == 2:
                return _stdout_output(b"changed-branch\n")
        return real_run(
            args,
            cwd=cwd,
            output_limit=output_limit,
            unset_env=unset_env,
            env_overrides=env_overrides,
        )

    monkeypatch.setattr(observation, "_run_git", change_branch_on_final_read)

    _assert_error(_observe(repo), "observation_changed")


def test_observe_supports_sha256_repository_oids(tmp_path: Path) -> None:
    repo = tmp_path / "sha256 repository"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", "--object-format=sha256"],
        cwd=repo,
        check=True,
        shell=False,
    )
    _git(repo, "config", "user.name", "Workflow Git Test")
    _git(repo, "config", "user.email", "git-observation@example.invalid")
    _git(repo, "branch", "-M", "main")
    (repo / "tracked.txt").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "--", "tracked.txt")
    _git(repo, "commit", "--quiet", "-m", "initial")
    head = _git(repo, "rev-parse", "HEAD")

    result = _observe(repo, base_commit=head)

    assert result["ok"] is True
    assert result["head"] == head
    assert len(head) == len(str(result["base_commit"])) == 64
