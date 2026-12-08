from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from codex_bridge.workflows.contracts import DRAFT_2020_12, canonical_json, compile_contract
from codex_bridge.workflows.d6_git_commit_runtime import (
    D6GitCommitRuntimeError,
    _load_envelope,
    _make_envelope,
    _operation_identity_digest,
    _prepare_step_body,
    _verify_apply_result,
)
from codex_bridge.workflows.git_commit import inspect_staged_index
from codex_bridge.workflows.interpreter import (
    OwsError,
    _validate_workflow_for_d6,
    validate_workflow,
)
from tests.test_workflow_d6_i3a_native_child_execution import (
    _make_fixture,
    _read_dbos_rows,
    _run_worker,
)


def _definition(wire: dict[str, object]) -> dict[str, object]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "git-commit-leaf",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"git": {"call": "codexbridge-git", "with": wire}}],
    }


def _contract():
    schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    return compile_contract(
        {
            "contract_version": 1,
            "input_schema": schema,
            "output_schema": schema,
            "variables": [],
        }
    )


def _validate(wire: dict[str, object]) -> None:
    _validate_workflow_for_d6(_definition(wire), strict_contract=_contract())


def test_git_index_and_commit_wire_is_strict_d6_only_and_observe_stays_valid() -> None:
    _validate({"operation": "observe", "base_commit": None})
    _validate({"operation": "inspect_index"})
    _validate(
        {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/work",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/a.py", "src/b.py"],
            "message": "Update workflow",
        }
    )
    _validate(
        {
            "operation": "commit_staged",
            "branch_ref": "${ .branch_ref }",
            "expected_head": "${ .head }",
            "index_fingerprint": "${ .index_fingerprint }",
            "staged_paths": "${ .staged_paths }",
            "message": "${ .message }",
        }
    )

    with pytest.raises(OwsError, match="unsupported call target 'codexbridge-git'"):
        validate_workflow(_definition({"operation": "inspect_index"}))


@pytest.mark.parametrize(
    "wire",
    [
        {"operation": "inspect_index", "branch_ref": "refs/heads/main"},
        {"operation": "commit_staged", "branch_ref": "refs/heads/main"},
        {
            "operation": "commit_staged",
            "branch_ref": "main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/a.py"],
            "message": "message",
        },
        {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 39,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/a.py"],
            "message": "message",
        },
        {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/b.py", "src/a.py"],
            "message": "message",
        },
        {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/a.py", "src/a.py"],
            "message": "message",
        },
        {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/a.py"],
            "message": 7,
        },
        {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "staged_paths": ["src/a.py"],
            "message": "${ .missing + }",
        },
        {"operation": "commit"},
    ],
)
def test_git_index_and_commit_wire_rejects_unknown_keys_and_invalid_shapes(
    wire: dict[str, object],
) -> None:
    with pytest.raises(OwsError):
        _validate(wire)


def _checkpoint_context():
    execution_identity = {
        "execution_kind": "d6-child-v1",
        "run_id": "run-test",
        "workflow_id": "workflow-test",
        "source_sha256": "a" * 64,
        "contract_sha256": "b" * 64,
        "binding_digest": "c" * 64,
        "graph_sha256": "d" * 64,
    }
    logical_identity = {
        "execution_kind": execution_identity["execution_kind"],
        "run_id": execution_identity["run_id"],
        "workflow_id": execution_identity["workflow_id"],
        "node_pointer": "/do/1/commit",
        "iteration_vector": [],
    }
    return {
        "execution_identity_json": canonical_json(execution_identity),
        "source_sha256": execution_identity["source_sha256"],
        "contract_sha256": execution_identity["contract_sha256"],
        "binding_digest": execution_identity["binding_digest"],
        "graph_sha256": execution_identity["graph_sha256"],
        "node_pointer": logical_identity["node_pointer"],
        "iteration_vector": [],
        "task_name": "commit",
        "task_identity": "do[1].commit",
        "task_spec_sha256": "e" * 64,
        "arguments": {
            "operation": "commit_staged",
            "branch_ref": "refs/heads/main",
            "expected_head": "f" * 40,
            "index_fingerprint": "1" * 64,
            "staged_paths": ["a.txt"],
            "message": "C2-A test\n",
        },
        "workspace_root": "C:\\fixture\\workspace",
        "roots": ("C:\\fixture",),
        "operation_identity_digest": _operation_identity_digest(logical_identity),
    }


def test_checkpoint_replay_preserves_apply_success_and_unknown_and_rejects_tampering() -> None:
    context = _checkpoint_context()
    prepared = {
        "prepared_digest": "2" * 64,
        "candidate_oid": "3" * 40,
        "tree_oid": "4" * 40,
        "branch_ref": "refs/heads/main",
        "expected_head": "f" * 40,
    }
    for apply_result in (
        {"version": 1, "ok": True, "status": "applied", "error": None},
        {"version": 1, "ok": False, "status": "unknown", "error": "git_timeout"},
    ):
        result = {
            "version": 1,
            "ok": apply_result["ok"],
            "status": apply_result["status"],
            "error": apply_result["error"],
            "operation": "commit_staged",
            "candidate_oid": prepared["candidate_oid"],
            "tree_oid": prepared["tree_oid"],
            "branch_ref": prepared["branch_ref"],
            "previous_head": prepared["expected_head"],
            "operation_identity_digest": context["operation_identity_digest"],
            "prepared_digest": prepared["prepared_digest"],
        }
        encoded = _make_envelope(
            phase="apply",
            execution_identity_json=context["execution_identity_json"],
            source_sha256=context["source_sha256"],
            contract_sha256=context["contract_sha256"],
            binding_digest=context["binding_digest"],
            graph_sha256=context["graph_sha256"],
            node_pointer=context["node_pointer"],
            iteration_vector=context["iteration_vector"],
            task_name=context["task_name"],
            task_identity=context["task_identity"],
            task_spec_sha256=context["task_spec_sha256"],
            arguments=context["arguments"],
            workspace_root=context["workspace_root"],
            roots_value=list(context["roots"]),
            operation_identity_digest=context["operation_identity_digest"],
            result=result,
            prepared=prepared,
        )
        assert (
            _load_envelope(
                encoded,
                phase="apply",
                execution_identity_json=context["execution_identity_json"],
                source_sha256=context["source_sha256"],
                contract_sha256=context["contract_sha256"],
                binding_digest=context["binding_digest"],
                graph_sha256=context["graph_sha256"],
                node_pointer=context["node_pointer"],
                iteration_vector=context["iteration_vector"],
                task_name=context["task_name"],
                task_identity=context["task_identity"],
                task_spec_sha256=context["task_spec_sha256"],
                arguments=context["arguments"],
                workspace_root=context["workspace_root"],
                roots=context["roots"],
                operation_identity_digest=context["operation_identity_digest"],
                prepared=prepared,
            )
            == result
        )
        with pytest.raises(D6GitCommitRuntimeError):
            _load_envelope(
                encoded,
                phase="apply",
                execution_identity_json=context["execution_identity_json"],
                source_sha256=context["source_sha256"],
                contract_sha256=context["contract_sha256"],
                binding_digest=context["binding_digest"],
                graph_sha256=context["graph_sha256"],
                node_pointer=context["node_pointer"],
                iteration_vector=context["iteration_vector"],
                task_name=context["task_name"],
                task_identity=context["task_identity"],
                task_spec_sha256=context["task_spec_sha256"],
                arguments={**context["arguments"], "message": "changed"},
                workspace_root=context["workspace_root"],
                roots=context["roots"],
                operation_identity_digest=context["operation_identity_digest"],
                prepared=prepared,
            )


@pytest.mark.parametrize("ok", [0, 1, None, "true"])
def test_apply_result_rejects_non_boolean_ok(ok: object) -> None:
    prepared = {
        "prepared_digest": "2" * 64,
        "candidate_oid": "3" * 40,
        "tree_oid": "4" * 40,
        "branch_ref": "refs/heads/main",
        "expected_head": "f" * 40,
    }
    with pytest.raises(D6GitCommitRuntimeError):
        _verify_apply_result(
            {"version": 1, "ok": ok, "status": "applied", "error": None},
            prepared,
            "5" * 64,
        )


def test_prepare_failure_is_checkpointed_without_running_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import d6_git_commit_runtime

    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "--quiet")
    _run_git(repo, "config", "user.name", "C2-A Test")
    _run_git(repo, "config", "user.email", "c2a@example.invalid")
    (repo / "baseline.txt").write_text("baseline\n", encoding="utf-8")
    _run_git(repo, "add", "--", "baseline.txt")
    _run_git(repo, "commit", "--quiet", "-m", "baseline")
    context = _checkpoint_context()
    identity = json.loads(context["execution_identity_json"])
    inspection = inspect_staged_index(str(repo), allowed_roots=(str(tmp_path),))
    assert inspection["ok"] is True
    arguments = {
        "operation": "commit_staged",
        "branch_ref": inspection["branch_ref"],
        "expected_head": _run_git(repo, "rev-parse", "HEAD"),
        "index_fingerprint": inspection["index_fingerprint"],
        "staged_paths": [],
        "message": "no staged changes\n",
    }
    called_apply = False

    def forbidden_apply(_step_name: str):
        nonlocal called_apply
        called_apply = True
        raise AssertionError("apply must not run after a failed prepare")

    monkeypatch.setattr(d6_git_commit_runtime, "_prepare_step", lambda _name: _prepare_step_body)
    monkeypatch.setattr(d6_git_commit_runtime, "_apply_step", forbidden_apply)
    result = d6_git_commit_runtime.run_d6_git_commit_action(
        execution_identity=identity,
        source_sha256=context["source_sha256"],
        contract_sha256=context["contract_sha256"],
        binding_digest=context["binding_digest"],
        graph_sha256=context["graph_sha256"],
        node_pointer=context["node_pointer"],
        iteration_vector=(),
        task_name=context["task_name"],
        task_identity=context["task_identity"],
        task_spec={"call": "codexbridge-git", "with": arguments},
        arguments=arguments,
        workspace_root=str(repo),
        allowed_roots=(str(tmp_path),),
    )
    assert result == {
        "version": 1,
        "ok": False,
        "status": "precondition_failed",
        "error": "empty_staged_set",
    }
    assert not called_apply


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        shell=False,
    )
    return result.stdout.strip()


def _native_contracts() -> dict[str, dict[str, object]]:
    object_schema: dict[str, object] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    root_input = {
        **object_schema,
        "properties": {"items": {"type": "array", "items": object_schema}},
        "required": ["items"],
    }
    root_output = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "accepted": {"type": "boolean"},
            "seen": {"type": "integer"},
            "candidate_oid": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": ["accepted", "seen", "candidate_oid", "status"],
        "additionalProperties": False,
    }
    child_output = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "committed": {"type": "boolean"},
            "candidate_oid": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": ["committed", "candidate_oid", "status"],
        "additionalProperties": False,
    }

    def contract(input_schema: dict[str, object], output_schema: dict[str, object]):
        return {
            "contract_version": 1,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "variables": [],
        }

    return {
        "root": contract(root_input, root_output),
        "child": contract(object_schema, child_output),
    }


def _native_commit_definitions(root_id: str, child_id: str, grandchild_id: str):
    root = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "c2a-root",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "inspect": {
                    "call": "codexbridge-git",
                    "with": {"operation": "inspect_index"},
                    "output": {"as": "${ . }"},
                }
            },
            {
                "invoke": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": child_id,
                        "revision": 1,
                        "input": "${ . }",
                    },
                    "output": {"as": "${ . }"},
                }
            },
            {
                "summary": {
                    "set": {
                        "accepted": "${ .committed }",
                        "seen": 1,
                        "candidate_oid": "${ .candidate_oid }",
                        "status": "${ .status }",
                    }
                }
            },
        ],
    }
    child = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "c2a-child",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "commit": {
                    "call": "codexbridge-git",
                    "with": {
                        "operation": "commit_staged",
                        "branch_ref": "${ .branch_ref }",
                        "expected_head": "${ .head }",
                        "index_fingerprint": "${ .index_fingerprint }",
                        "staged_paths": "${ .staged_paths }",
                        "message": "D7 C2-A isolated commit 日本語\n",
                    },
                    "output": {"as": "${ . }"},
                }
            },
            {
                "result": {
                    "set": {
                        "committed": "${ .ok }",
                        "candidate_oid": "${ .candidate_oid }",
                        "status": "${ .status }",
                    }
                }
            },
        ],
    }
    grandchild = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "c2a-unused-grandchild",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"result": {"set": {"accepted": True, "item": "${ .item }", "optional": ""}}}],
    }
    return root, child, grandchild


def test_native_d6_commit_recovers_after_ref_apply_before_apply_checkpoint(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=[{"item": "fixture"}],
        definition_factory=_native_commit_definitions,
        contract_overrides=_native_contracts(),
        root_input_override={"items": [{"item": "fixture"}]},
    )
    root = Path(root_text)
    workspace = root / "workspace"
    _run_git(workspace, "init", "--quiet")
    _run_git(workspace, "config", "user.name", "C2-A Test")
    _run_git(workspace, "config", "user.email", "c2a@example.invalid")
    (workspace / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    _run_git(workspace, "add", "--", "tracked.txt")
    _run_git(workspace, "commit", "--quiet", "-m", "fixture baseline")
    _run_git(workspace, "branch", "-M", "main")
    base_head = _run_git(workspace, "rev-parse", "HEAD")

    (workspace / "tracked.txt").write_text("staged version\n", encoding="utf-8")
    _run_git(workspace, "add", "--", "tracked.txt")
    (workspace / "tracked.txt").write_text("later unstaged version\n", encoding="utf-8")
    (workspace / "staged 日本語.txt").write_text("new staged\n", encoding="utf-8")
    _run_git(workspace, "add", "--", "staged 日本語.txt")
    (workspace / "kept untracked.txt").write_text("keep me\n", encoding="utf-8")
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    bootstrap["allowed_roots"] = [str(workspace.resolve())]
    bootstrap["git_commit_test"] = {"crash_after_first_apply": True}
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")

    inspection = inspect_staged_index(str(workspace), allowed_roots=(str(workspace),))
    assert inspection["ok"] is True
    assert inspection["branch_ref"] == "refs/heads/main"
    assert inspection["staged_paths"] == ["staged 日本語.txt", "tracked.txt"]
    before_status = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=workspace,
        check=True,
        capture_output=True,
        shell=False,
    ).stdout
    before_commit_count = int(_run_git(workspace, "rev-list", "--count", "HEAD"))
    marker = root / "git-commit-crash.marker"

    first = _run_worker(
        root_text, bootstrap_text, "start-git-commit-crash-after-apply", prepared_path=str(marker)
    )
    assert first.returncode == 86, first.stdout + first.stderr
    assert marker.read_text(encoding="ascii") == "ref-applied-before-apply-step-checkpoint"
    events_path = root / "git-commit-step-events.jsonl"
    first_events = [
        json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [event["phase"] for event in first_events] == ["inspect_index", "prepare", "apply"]
    prepared = first_events[1]
    candidate_oid = prepared["candidate_oid"]
    assert prepared["ok"] is True
    assert first_events[2]["candidate_oid"] == candidate_oid
    assert first_events[2]["status"] == "applied"
    assert _run_git(workspace, "rev-parse", "HEAD") == candidate_oid

    commit_object = subprocess.run(
        ["git", "cat-file", "commit", candidate_oid],
        cwd=workspace,
        check=True,
        capture_output=True,
        shell=False,
    ).stdout
    headers, separator, stored_message = commit_object.partition(b"\n\n")
    assert separator
    assert [
        line[7:].decode("ascii") for line in headers.splitlines() if line.startswith(b"parent ")
    ] == [base_head]
    assert stored_message == "D7 C2-A isolated commit 日本語\n".encode()
    assert int(_run_git(workspace, "rev-list", "--count", "HEAD")) == before_commit_count + 1
    assert _run_git(workspace, "show", "HEAD:tracked.txt") == "staged version"
    assert _run_git(workspace, "show", "HEAD:staged 日本語.txt") == "new staged"
    assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "later unstaged version\n"
    assert (workspace / "kept untracked.txt").read_text(encoding="utf-8") == "keep me\n"

    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    result = json.loads(result_line.partition("=")[2])
    assert result == {
        "accepted": True,
        "seen": 1,
        "candidate_oid": candidate_oid,
        "status": "already_applied",
    }
    assert all(row[1] == "SUCCESS" for row in _read_dbos_rows(root / "dbos.sqlite"))
    all_events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert [event["phase"] for event in all_events] == [
        "inspect_index",
        "prepare",
        "apply",
        "apply",
    ]
    assert all_events[1]["candidate_oid"] == all_events[2]["candidate_oid"]
    assert all_events[2]["candidate_oid"] == all_events[3]["candidate_oid"]
    assert all_events[3]["status"] == "already_applied"
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        step_rows = connection.execute(
            "SELECT workflow_uuid, function_name FROM operation_outputs "
            "WHERE function_name LIKE 'd6-git-%' ORDER BY workflow_uuid, function_id"
        ).fetchall()
    root_steps = [name for workflow_id, name in step_rows if workflow_id == root_workflow_id]
    child_steps = [name for workflow_id, name in step_rows if workflow_id != root_workflow_id]
    assert len(root_steps) == 1 and root_steps[0].startswith("d6-git-index-inspect-")
    assert len(child_steps) == 2
    assert {name.split("-")[2] for name in child_steps} == {"commit"}
    assert {name.split("-")[3] for name in child_steps} == {"prepare", "apply"}
    assert int(_run_git(workspace, "rev-list", "--count", "HEAD")) == before_commit_count + 1
    after_status = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=workspace,
        check=True,
        capture_output=True,
        shell=False,
    ).stdout
    staged_path_bytes = "staged 日本語.txt".encode()
    assert staged_path_bytes in before_status
    assert b" M tracked.txt\x00" in after_status
    assert b"?? kept untracked.txt\x00" in after_status
    assert staged_path_bytes not in after_status
