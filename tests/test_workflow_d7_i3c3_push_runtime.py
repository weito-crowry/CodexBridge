from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows.contracts import DRAFT_2020_12, canonical_json, compile_contract
from codex_bridge.workflows.d6_git_push_runtime import (
    D6GitPushRuntimeError,
    _load_envelope,
    _make_envelope,
    _operation_identity_digest,
)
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
from tests.test_workflow_git_observation import _git, _repo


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


def _definition(wire: dict[str, object]) -> dict[str, object]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "git-push-leaf",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"push": {"call": "codexbridge-git", "with": wire}}],
    }


def _validate(wire: dict[str, object]) -> None:
    _validate_workflow_for_d6(_definition(wire), strict_contract=_contract())


def test_push_wire_is_static_strict_d6_only_and_existing_observe_stays_valid() -> None:
    _validate(
        {
            "operation": "push_commit",
            "remote": "origin",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "expected_remote_head": None,
        }
    )
    _validate(
        {
            "operation": "push_commit",
            "remote": "${ .remote }",
            "branch_ref": "${ .branch_ref }",
            "expected_head": "${ .expected_head }",
            "expected_remote_head": "${ .expected_remote_head }",
        }
    )
    _validate({"operation": "observe", "base_commit": None})
    with pytest.raises(OwsError, match="unsupported call target 'codexbridge-git'"):
        validate_workflow(_definition({"operation": "push_commit"}))


@pytest.mark.parametrize(
    "wire",
    [
        {
            "operation": "push_commit",
            "remote": "origin",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "expected_remote_head": None,
            "repo_path": "C:/repo",
        },
        {
            "operation": "push_commit",
            "remote": "-origin",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "expected_remote_head": None,
        },
        {
            "operation": "push_commit",
            "remote": "origin",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 39,
            "expected_remote_head": None,
        },
        {
            "operation": "push_commit",
            "remote": "origin",
            "branch_ref": "refs/heads/../main",
            "expected_head": "a" * 40,
            "expected_remote_head": None,
        },
        {
            "operation": "push_commit",
            "remote": "origin",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "expected_remote_head": "0" * 39,
        },
        {
            "operation": "push_commit",
            "remote": "origin",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "expected_remote_head": "${ .missing + }",
        },
    ],
)
def test_push_wire_rejects_unknown_or_invalid_values(wire: dict[str, object]) -> None:
    with pytest.raises(OwsError):
        _validate(wire)


def _checkpoint_context(workspace: Path) -> dict[str, object]:
    identity = {
        "execution_kind": "d6-child-v1",
        "run_id": "push-test-run",
        "workflow_id": "push-test-workflow",
        "source_sha256": "a" * 64,
        "contract_sha256": "b" * 64,
        "binding_digest": "c" * 64,
        "graph_sha256": "d" * 64,
    }
    logical = {
        "execution_kind": identity["execution_kind"],
        "run_id": identity["run_id"],
        "workflow_id": identity["workflow_id"],
        "node_pointer": "/do/1/push",
        "iteration_vector": [],
    }
    return {
        "execution_identity": identity,
        "execution_identity_json": canonical_json(identity),
        "source_sha256": identity["source_sha256"],
        "contract_sha256": identity["contract_sha256"],
        "binding_digest": identity["binding_digest"],
        "graph_sha256": identity["graph_sha256"],
        "node_pointer": logical["node_pointer"],
        "iteration_vector": [],
        "task_name": "push",
        "task_identity": "do[1].push",
        "task_spec_sha256": "e" * 64,
        "workspace_root": str(workspace.resolve()),
        "roots": (str(workspace.parent.resolve()),),
        "operation_identity_digest": _operation_identity_digest(logical),
    }


def test_apply_checkpoint_replay_preserves_result_and_rejects_args_or_receipt_tampering(
    tmp_path: Path,
) -> None:
    context = _checkpoint_context(tmp_path)
    arguments = {
        "operation": "push_commit",
        "remote": "origin",
        "branch_ref": "refs/heads/main",
        "expected_head": "f" * 40,
        "expected_remote_head": "a" * 40,
    }
    common = (
        context["execution_identity_json"],
        context["source_sha256"],
        context["contract_sha256"],
        context["binding_digest"],
        context["graph_sha256"],
        context["node_pointer"],
        context["iteration_vector"],
        context["task_name"],
        context["task_identity"],
        context["task_spec_sha256"],
        canonical_json(arguments),
        context["workspace_root"],
        canonical_json(list(context["roots"])),
        context["operation_identity_digest"],
    )
    prepared = {
        "prepared_digest": "2" * 64,
        "candidate_oid": "f" * 40,
        "operation_identity_digest": context["operation_identity_digest"],
        "remote": "origin",
        "branch_ref": "refs/heads/main",
        "expected_head": "f" * 40,
        "expected_remote_head": "a" * 40,
    }
    for result in (
        {
            "version": 1,
            "ok": True,
            "status": "applied",
            "error": None,
            "operation": "push_commit",
            "candidate_oid": prepared["candidate_oid"],
            "remote": prepared["remote"],
            "branch_ref": prepared["branch_ref"],
            "previous_remote_head": prepared["expected_remote_head"],
            "operation_identity_digest": context["operation_identity_digest"],
            "prepared_digest": prepared["prepared_digest"],
        },
        {"version": 1, "ok": False, "status": "unknown", "error": "git_timeout"},
    ):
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
            arguments=arguments,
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
                common=common,
                arguments=arguments,
                workspace_root=context["workspace_root"],
                roots=context["roots"],
                operation_identity_digest=context["operation_identity_digest"],
                prepared=prepared,
            )
            == result
        )
        with pytest.raises(D6GitPushRuntimeError):
            _load_envelope(
                encoded,
                phase="apply",
                common=common,
                arguments={**arguments, "expected_head": "0" * 40},
                workspace_root=context["workspace_root"],
                roots=context["roots"],
                operation_identity_digest=context["operation_identity_digest"],
                prepared=prepared,
            )
        envelope = json.loads(encoded)
        envelope["prepared_digest"] = "3" * 64
        with pytest.raises(D6GitPushRuntimeError):
            _load_envelope(
                canonical_json(envelope),
                phase="apply",
                common=common,
                arguments=arguments,
                workspace_root=context["workspace_root"],
                roots=context["roots"],
                operation_identity_digest=context["operation_identity_digest"],
                prepared=prepared,
            )


def test_prepare_failure_is_checkpointed_without_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import d6_git_push_runtime

    repo, _head = _repo(tmp_path)
    context = _checkpoint_context(repo)
    arguments = {
        "operation": "push_commit",
        "remote": "missing-remote",
        "branch_ref": "refs/heads/main",
        "expected_head": _git(repo, "rev-parse", "HEAD"),
        "expected_remote_head": None,
    }
    called_apply = False

    def forbidden_apply(_step_name: str):
        nonlocal called_apply
        called_apply = True
        raise AssertionError("apply must not run after a failed prepare")

    monkeypatch.setattr(
        d6_git_push_runtime,
        "_prepare_step",
        lambda _name: d6_git_push_runtime._prepare_step_body,
    )
    monkeypatch.setattr(d6_git_push_runtime, "_apply_step", forbidden_apply)
    result = d6_git_push_runtime.run_d6_git_push_action(
        execution_identity=context["execution_identity"],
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
        workspace_root=context["workspace_root"],
        allowed_roots=context["roots"],
    )

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "remote_not_configured"
    assert not called_apply


def _native_push_contracts() -> dict[str, dict[str, object]]:
    schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    root_output = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "accepted": {"type": "boolean"},
            "candidate_oid": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": ["accepted", "candidate_oid", "status"],
        "additionalProperties": False,
    }
    child_output = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "pushed": {"type": "boolean"},
            "candidate_oid": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": ["pushed", "candidate_oid", "status"],
        "additionalProperties": False,
    }

    def make_contract(output_schema: dict[str, object]):
        return {
            "contract_version": 1,
            "input_schema": schema,
            "output_schema": output_schema,
            "variables": [],
        }

    return {"root": make_contract(root_output), "child": make_contract(child_output)}


def _native_push_definitions(state: dict[str, Any]):
    def factory(root_id: str, child_id: str, _grandchild_id: str):
        workspace = Path(state["workspace"])
        repo = workspace
        _git(repo, "init", "--quiet")
        _git(repo, "config", "user.name", "D7 C3 fixture")
        _git(repo, "config", "user.email", "c3@example.invalid")
        _git(repo, "branch", "-M", "main")
        (repo / "baseline.txt").write_text("baseline\n", encoding="utf-8")
        _git(repo, "add", "--", "baseline.txt")
        _git(repo, "commit", "--quiet", "-m", "baseline")
        base = _git(repo, "rev-parse", "HEAD")
        remote = workspace.parent / "remote.git"
        _git(workspace.parent, "init", "--bare", "--quiet", os.fspath(remote))
        hooks = workspace.parent / "empty-hooks"
        hooks.mkdir()
        _git(repo, "config", "core.hooksPath", os.fspath(hooks))
        _git(remote, "config", "core.hooksPath", os.fspath(hooks))
        _git(repo, "remote", "add", "origin", os.fspath(remote))
        _git(repo, "push", "--quiet", "origin", f"{base}:refs/heads/main")
        (repo / "candidate.txt").write_text("native push candidate\n", encoding="utf-8")
        _git(repo, "add", "--", "candidate.txt")
        _git(repo, "commit", "--quiet", "-m", "native push candidate")
        candidate = _git(repo, "rev-parse", "HEAD")
        state["remote"] = os.fspath(remote)
        state["head"] = candidate
        state["base"] = base
        state["root_input"]["expected_head"] = candidate
        state["root_input"]["expected_remote_head"] = base

        root = {
            "document": {
                "dsl": "1.0.3",
                "namespace": "codexbridge",
                "name": "c3-root",
                "version": "1.0.0",
            },
            "evaluate": {"language": "jq", "mode": "strict"},
            "do": [
                {
                    "invoke": {
                        "call": "codexbridge-workflow",
                        "with": {"definition_id": child_id, "revision": 1, "input": "${ . }"},
                        "output": {"as": "${ . }"},
                    }
                },
                {
                    "summary": {
                        "set": {
                            "accepted": "${ .pushed }",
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
                "name": "c3-child",
                "version": "1.0.0",
            },
            "evaluate": {"language": "jq", "mode": "strict"},
            "do": [
                {
                    "push": {
                        "call": "codexbridge-git",
                        "with": {
                            "operation": "push_commit",
                            "remote": "${ .remote }",
                            "branch_ref": "${ .branch_ref }",
                            "expected_head": "${ .expected_head }",
                            "expected_remote_head": "${ .expected_remote_head }",
                        },
                        "output": {"as": "${ . }"},
                    }
                },
                {
                    "result": {
                        "set": {
                            "pushed": "${ .ok }",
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
                "name": "c3-unused-grandchild",
                "version": "1.0.0",
            },
            "evaluate": {"language": "jq", "mode": "strict"},
            "do": [{"result": {"set": {"unused": True}}}],
        }
        return root, child, grandchild

    return factory


def test_native_push_recovers_after_remote_update_before_apply_checkpoint(tmp_path: Path) -> None:
    run_directory = tmp_path / "run"
    root_input: dict[str, object] = {
        "remote": "origin",
        "branch_ref": "refs/heads/main",
    }
    state: dict[str, object] = {
        "workspace": os.fspath(run_directory / "workspace"),
        "root_input": root_input,
    }
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        run_directory,
        root_items=[],
        definition_factory=_native_push_definitions(state),
        contract_overrides=_native_push_contracts(),
        root_input_override=root_input,
    )
    root = Path(root_text)
    workspace = Path(state["workspace"])
    remote = Path(state["remote"])
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    bootstrap["allowed_roots"] = [os.fspath(workspace.resolve())]
    bootstrap["git_push_test"] = {"crash_after_first_apply": True}
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    marker = root / "push-crash.marker"

    first = _run_worker(
        root_text,
        bootstrap_text,
        "start-git-push-crash-after-apply",
        prepared_path=os.fspath(marker),
    )
    assert first.returncode == 86, first.stdout + first.stderr
    assert marker.read_text(encoding="ascii") == "remote-updated-before-apply-step-checkpoint"
    assert _git(remote, "rev-parse", "refs/heads/main") == state["head"]

    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    result = json.loads(result_line.partition("=")[2])
    assert result == {
        "accepted": True,
        "candidate_oid": state["head"],
        "status": "already_applied",
    }
    assert _git(remote, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    assert all(row[1] == "SUCCESS" for row in _read_dbos_rows(root / "dbos.sqlite"))

    events = [
        json.loads(line)
        for line in (root / "git-push-step-events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    step_events = [event for event in events if event["phase"] != "push-command"]
    assert [event["phase"] for event in step_events] == ["prepare", "apply", "apply"]
    assert step_events[0]["prepared_digest"] == step_events[1]["prepared_digest"]
    assert step_events[1]["prepared_digest"] == step_events[2]["prepared_digest"]
    assert step_events[1]["status"] == "applied"
    assert step_events[2]["status"] == "already_applied"
    push_commands = [event for event in events if event["phase"] == "push-command"]
    assert len(push_commands) == 1
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        rows = connection.execute(
            "SELECT workflow_uuid,function_name FROM operation_outputs "
            "WHERE function_name LIKE 'd6-git-push-%' ORDER BY function_id"
        ).fetchall()
    assert len(rows) == 2
    assert all(workflow_id != root_workflow_id for workflow_id, _name in rows)
