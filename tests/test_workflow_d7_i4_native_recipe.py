from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import yaml

from codex_bridge.workflows.contracts import canonical_json

_SUPPORT_NAME = "test_workflow_d6_i3a_native_child_execution"
_SUPPORT_PATH = Path(__file__).with_name(f"{_SUPPORT_NAME}.py")
_support = sys.modules.get(_SUPPORT_NAME)
if _support is None:
    _spec = spec_from_file_location(_SUPPORT_NAME, _SUPPORT_PATH)
    if _spec is None or _spec.loader is None:
        raise RuntimeError("D6 native test support could not be loaded")
    _support = module_from_spec(_spec)
    sys.modules[_SUPPORT_NAME] = _support
    _spec.loader.exec_module(_support)

_definition = _support._definition
_make_fixture = _support._make_fixture
_read_child_bindings = _support._read_child_bindings
_read_dbos_rows = _support._read_dbos_rows
_read_receipts = _support._read_receipts
_run_worker = _support._run_worker
_RECIPE = (
    Path(__file__).resolve().parents[1] / "docs/workflow-design/phases/d7-i4-multi-issue-git-recipe"
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False, shell=False
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def _seed_repository(directory: Path) -> tuple[Path, str]:
    seed = directory / "seed"
    remote = directory / "origin.git"
    seed.mkdir(parents=True)
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.name", "D7 I4 Fixture")
    _git(seed, "config", "user.email", "d7-i4@example.invalid")
    (seed / "src").mkdir()
    (seed / "tests").mkdir()
    for issue_id in ("issue-a", "issue-b", "issue-c"):
        source = seed / "src" / (issue_id.replace("-", "_") + ".py")
        source.write_text("original\n", encoding="utf-8")
    verify_source = Path(__file__).with_name("d7_i4_verify_fixture.py")
    shutil.copy2(verify_source, seed / "tests" / verify_source.name)
    _git(seed, "add", "--all")
    _git(seed, "commit", "-m", "D7-I4 fixture baseline")
    initial_head = _git(seed, "rev-parse", "HEAD")
    _git(directory, "init", "--bare", str(remote))
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "origin", "main")
    _git(directory, "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/main")
    return remote, initial_head


def _definitions(root_id: str, child_id: str, _unused_id: str) -> tuple[dict[str, Any], ...]:
    root = yaml.safe_load((_RECIPE / "root.yaml").read_text(encoding="utf-8"))
    child = yaml.safe_load((_RECIPE / "child.yaml").read_text(encoding="utf-8"))

    def pin(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: pin(item) for key, item in value.items()}
        if isinstance(value, list):
            return [pin(item) for item in value]
        if isinstance(value, str):
            return value.replace("__D7_CHILD_DEFINITION_ID__", child_id)
        return value

    root = pin(root)
    root["document"]["name"] = f"d7-i4-root-{root_id[:8]}"
    child["document"]["name"] = f"d7-i4-child-{child_id[:8]}"
    grandchild = _definition("d7-i4-unused-grandchild", [{"result": {"set": {"unused": True}}}])
    return root, child, grandchild


def _input(name: str, initial_head: str) -> dict[str, Any]:
    value = json.loads((_RECIPE / name).read_text(encoding="utf-8"))
    value["expected_branch_ref"] = "refs/heads/main"
    value["expected_initial_head"] = initial_head
    value["push_enabled"] = True
    value["remote"] = "origin"
    value["expected_remote_head"] = initial_head
    return value


def _native_case(
    tmp_path: Path, input_name: str, *, unauthorized: bool
) -> tuple[Path, Path, Path, str, str, subprocess.CompletedProcess[str]]:
    remote, initial_head = _seed_repository(tmp_path / "git-seed")
    input_value = _input(input_name, initial_head)
    contracts = {
        "root": json.loads((_RECIPE / "root-contract.json").read_text(encoding="utf-8")),
        "child": json.loads((_RECIPE / "child-contract.json").read_text(encoding="utf-8")),
    }
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / ("unauthorized" if unauthorized else "accepted"),
        definition_factory=_definitions,
        contract_overrides=contracts,
        root_input_override=input_value,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    manifest = json.loads(bootstrap["manifest_json"])
    workspace = Path(manifest["workspace_root"])
    _git(tmp_path, "clone", "--no-hardlinks", str(remote), str(workspace))
    _git(workspace, "config", "user.name", "D7 I4 Fixture")
    _git(workspace, "config", "user.email", "d7-i4@example.invalid")
    assert _git(workspace, "rev-parse", "HEAD") == initial_head
    bootstrap["agent_authority_json"] = canonical_json(
        {
            "version": 1,
            "root_run_id": manifest["run_id"],
            "root_workflow_id": manifest["workflow_id"],
            "root_request_digest": manifest["request_digest"],
            "graph_sha256": manifest["graph_sha256"],
            "workspace_root": manifest["workspace_root"],
            "allowed_roots": [manifest["workspace_root"]],
            "port": 18000,
        }
    )
    bootstrap["allowed_roots"] = [manifest["workspace_root"]]
    bootstrap["git_push_test"] = {}
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    fake_state = root / "d7-i4-fake-provider.sqlite"
    process = _run_worker(
        root_text,
        str(bootstrap_path),
        "start-agent-d7-i4-unauthorized" if unauthorized else "start-agent-d7-i4",
        agent_state_path=str(fake_state),
        timeout_seconds=480,
    )
    return root, workspace, remote, str(fake_state), initial_head, process


def _result(process: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    line = next(line for line in process.stdout.splitlines() if line.startswith("D6_I3A_RESULT="))
    return json.loads(line.partition("=")[2])


def _push_events(root: Path) -> list[dict[str, Any]]:
    path = root / "git-push-step-events.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_d7_i4_native_multi_issue_commit_and_bare_push(tmp_path: Path) -> None:
    root, workspace, remote, fake_state_path, initial_head, process = _native_case(
        tmp_path, "input-all-accepted.example.json", unauthorized=False
    )
    assert process.returncode == 0, process.stdout + process.stderr
    output = _result(process)
    assert (output["business_status"], output["accepted_count"], output["started_issue_count"]) == (
        "ACCEPTED",
        2,
        2,
    )
    assert [item["issue_id"] for item in output["results"]] == ["issue-a", "issue-b"]
    assert [(item["attempt_count"], item["business_status"]) for item in output["results"]] == [
        (2, "ACCEPTED"),
        (1, "ACCEPTED"),
    ]
    first, second = output["results"]
    assert first["previous_head"] == initial_head
    assert second["previous_head"] == first["commit_sha"]
    assert first["commit_sha"] != second["commit_sha"]
    assert all(item["commit_status"] in {"applied", "already_applied"} for item in (first, second))
    assert output["push"]["status"] in {"applied", "already_applied"}
    assert output["push"]["candidate_oid"] == second["commit_sha"]
    assert _git(workspace, "rev-parse", "HEAD") == second["commit_sha"]
    assert (
        _git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/main")
        == second["commit_sha"]
    )
    assert _git(workspace, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(workspace, "show", "-s", "--format=%P", first["commit_sha"]) == initial_head
    assert _git(workspace, "show", "-s", "--format=%P", second["commit_sha"]) == first["commit_sha"]
    assert (
        _git(workspace, "diff-tree", "--no-commit-id", "--name-only", "-r", first["commit_sha"])
        == "src/issue_a.py"
    )
    assert (
        _git(workspace, "diff-tree", "--no-commit-id", "--name-only", "-r", second["commit_sha"])
        == "src/issue_b.py"
    )
    push_events = _push_events(root)
    assert [event["phase"] for event in push_events] == ["prepare", "push-command", "apply"]
    push_command_events = [event for event in push_events if event["phase"] == "push-command"]
    assert len(push_command_events) == 1
    assert push_events[0]["prepared_digest"] == push_events[2]["prepared_digest"]
    with sqlite3.connect(Path(fake_state_path)) as connection:
        dispatch_prompts = connection.execute(
            "SELECT prompt FROM dispatches ORDER BY rowid"
        ).fetchall()
        verification = connection.execute(
            "SELECT issue_id, attempt, command_id, command, "
            "exit_code FROM verification_runs ORDER BY rowid"
        ).fetchall()
        reviews = connection.execute(
            "SELECT issue_id, attempt, command, verdict, status_size, "
            "diff_size FROM review_runs ORDER BY rowid"
        ).fetchall()
    assert len(dispatch_prompts) == 9
    assert [(row[0], row[1], row[4]) for row in verification] == [
        ("issue-a", 1, 1),
        ("issue-a", 2, 0),
        ("issue-b", 1, 0),
    ]
    assert [(row[0], row[1], row[3]) for row in reviews] == [
        ("issue-a", 1, "NG"),
        ("issue-a", 2, "OK"),
        ("issue-b", 1, "OK"),
    ]
    prompts = [row[0] for row in dispatch_prompts]
    assert "TEST_EXIT_NONZERO" in prompts[3]
    assert "REVIEW_INCOMPLETE_CHANGE" in prompts[3]
    assert "TEST_EXIT_NONZERO" not in prompts[6]
    assert len(_read_child_bindings(root / "child-invocations.sqlite")) == 2
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 2
    assert {status for _, status, _ in _read_dbos_rows(root / "dbos.sqlite")} == {"SUCCESS"}


def test_d7_i4_unauthorized_path_stops_batch_without_push(tmp_path: Path) -> None:
    root, workspace, remote, fake_state_path, initial_head, process = _native_case(
        tmp_path, "input-unauthorized-stop.example.json", unauthorized=True
    )
    assert process.returncode == 0, process.stdout + process.stderr
    output = _result(process)
    assert (output["business_status"], output["termination"]) == ("UNKNOWN", "stopped_on_unknown")
    assert (output["accepted_count"], output["unknown_count"], output["not_started_count"]) == (
        1,
        1,
        1,
    )
    assert [
        (item["issue_id"], item["business_status"], item["attempt_count"])
        for item in output["results"]
    ] == [("issue-a", "ACCEPTED", 2), ("issue-b", "UNKNOWN", 1), ("issue-c", "NOT_STARTED", 0)]
    assert output["push"]["status"] == "SKIPPED"
    assert _push_events(root) == []
    assert _git(workspace, "rev-parse", "HEAD") == output["results"][0]["commit_sha"]
    assert _git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/main") == initial_head
    assert (
        _git(workspace, "status", "--porcelain=v1", "--untracked-files=all")
        == "?? src/unauthorized.txt"
    )
    assert (workspace / "src" / "unauthorized.txt").read_text(
        encoding="utf-8"
    ) == "unauthorized change\n"
    assert (workspace / "src" / "issue_b.py").read_text(encoding="utf-8") == "original\n"
    with sqlite3.connect(Path(fake_state_path)) as connection:
        prompts = [
            row[0] for row in connection.execute("SELECT prompt FROM dispatches ORDER BY rowid")
        ]
        verifications = connection.execute("SELECT count(*) FROM verification_runs").fetchone()[0]
        reviews = connection.execute("SELECT count(*) FROM review_runs").fetchone()[0]
    assert len(prompts) == 7
    assert verifications == 2 and reviews == 2
    assert [item["issue_id"] for item in output["results"]] == ["issue-a", "issue-b", "issue-c"]
    assert (
        _git(workspace, "show", "-s", "--format=%P", output["results"][0]["commit_sha"])
        == initial_head
    )
    assert len(_read_child_bindings(root / "child-invocations.sqlite")) == 2
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 2
    assert {status for _, status, _ in _read_dbos_rows(root / "dbos.sqlite")} == {"SUCCESS"}
