from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_bridge.workflows.contracts import canonical_json, parse_strict_json, sha256_json
from codex_bridge.workflows.d6_git_branch_runtime import (
    _logical_identity,
    _operation_identity_digest,
    _step_name,
    run_d6_git_branch_action,
)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--initial-branch", "main", os.fspath(repo)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _git(repo, "config", "user.name", "Workflow Test")
    _git(repo, "config", "user.email", "workflow-test@example.invalid")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "--", "base.txt")
    subprocess.run(
        ["git", "-C", os.fspath(repo), "commit", "-m", "base"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return repo, _git(repo, "rev-parse", "HEAD")


def _identity() -> dict[str, str]:
    return {
        "execution_kind": "d6-root-v1",
        "run_id": "branch-run-1",
        "workflow_id": "branch-workflow-1",
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "binding_digest": "3" * 64,
        "graph_sha256": "4" * 64,
    }


def _runtime_args(repo: Path, base_oid: str) -> dict[str, object]:
    arguments = {
        "operation": "create_branch",
        "branch_ref": "refs/heads/topic/runtime",
        "base_oid": base_oid,
    }
    task_spec = {"call": "codexbridge-git", "with": arguments}
    return {
        "execution_identity": _identity(),
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "binding_digest": "3" * 64,
        "graph_sha256": "4" * 64,
        "node_pointer": "/do/0",
        "iteration_vector": (),
        "task_name": "create-topic",
        "task_identity": "$[0].create-topic",
        "task_spec": task_spec,
        "arguments": arguments,
        "workspace_root": os.fspath(repo),
        "allowed_roots": (os.fspath(repo.parent),),
    }


def test_d6_branch_runtime_reconciles_ref_created_before_apply_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_oid = _repo(tmp_path)
    from codex_bridge.workflows import d6_git_branch_runtime, git_branch

    journal: dict[str, str] = {}

    def memory_step(step_name: str):
        def invoke(**kwargs: object) -> str:
            if step_name not in journal:
                journal[step_name] = d6_git_branch_runtime._git_branch_step_body(**kwargs)
            return journal[step_name]

        return invoke

    monkeypatch.setattr(d6_git_branch_runtime, "_git_branch_step", memory_step)
    original_run = git_branch._run
    crashed = False

    def lose_create_response(args, **kwargs):
        nonlocal crashed
        result = original_run(args, **kwargs)
        if args[0] == "update-ref" and result.returncode == 0 and not crashed:
            crashed = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(git_branch, "_run", lose_create_response)
    arguments = _runtime_args(repo, base_oid)
    with pytest.raises(KeyboardInterrupt):
        run_d6_git_branch_action(**arguments)
    recovered = run_d6_git_branch_action(**arguments)

    assert recovered["ok"] is True
    assert recovered["status"] == "already_applied"
    assert _git(repo, "rev-parse", "refs/heads/topic/runtime") == base_oid
    assert len(journal) == 2


def test_git_branch_checkpoint_projects_into_execution_history(tmp_path: Path) -> None:
    repo, base_oid = _repo(tmp_path)
    from codex_bridge.console.workflow_execution_projection import _checkpoint_operations
    from codex_bridge.workflows.d6_checkpoint_evidence import (
        _CheckpointScope,
        _decode_git_branch,
    )
    from codex_bridge.workflows.d6_execution_projection import _checkpoint_json

    arguments = {
        "operation": "create_branch",
        "branch_ref": "refs/heads/topic/ped",
        "base_oid": base_oid,
    }
    task_name = "create-topic"
    task_identity = "$[0].create-topic"
    task_spec = {"call": "codexbridge-git", "with": arguments}
    identity = _identity()
    vector: list[int] = []
    logical = _logical_identity(identity, "/do/0", vector)
    operation_digest = _operation_identity_digest(logical)
    from codex_bridge.workflows.d6_git_branch_runtime import _step_body

    envelope_json = _step_body(
        phase="prepare",
        execution_identity_json=canonical_json(identity),
        source_sha256=identity["source_sha256"],
        contract_sha256=identity["contract_sha256"],
        binding_digest=identity["binding_digest"],
        graph_sha256=identity["graph_sha256"],
        node_pointer="/do/0",
        iteration_vector=vector,
        task_name=task_name,
        task_identity=task_identity,
        task_spec_sha256=sha256_json(task_spec),
        arguments_json=canonical_json(arguments),
        workspace_root=os.fspath(repo),
        allowed_roots_json=canonical_json([os.fspath(repo.parent)]),
        operation_identity_digest=operation_digest,
    )
    envelope = parse_strict_json(envelope_json)
    assert type(envelope) is dict
    revision = SimpleNamespace(
        source_sha256=identity["source_sha256"],
        contract_sha256=identity["contract_sha256"],
        binding_digest=identity["binding_digest"],
    )
    loop_plan = SimpleNamespace(
        is_d5_revision=True,
        task_scopes=(SimpleNamespace(node_pointer="/do/0", enclosing_loop_pointers=()),),
    )
    scope = _CheckpointScope(
        execution_identity=identity,
        execution_identity_json=canonical_json(identity),
        execution_id=identity["run_id"],
        workflow_id=identity["workflow_id"],
        definition_id="00000000-0000-4000-8000-000000000001",
        definition_revision=1,
        revision=revision,
        task_map={"/do/0": (task_name, "call", task_spec)},
        loop_plan=loop_plan,
        workspace_root=os.fspath(repo),
        max_tasks=10,
    )
    step_name = _step_name("create_branch", "prepare", logical)
    row = SimpleNamespace(function_id=7, function_name=step_name)
    evidence = _decode_git_branch(row, scope, "git_branch_create", envelope)
    assert evidence.operation_kind == "git_branch_create"
    assert evidence.phase == "prepare"
    assert evidence.operation == "call"
    assert evidence.operation_ok is True

    projected = _checkpoint_json(evidence)
    console_checkpoint = _checkpoint_operations([projected], identity["run_id"], {})
    assert console_checkpoint is not None
    assert len(console_checkpoint) == 1
    assert console_checkpoint[0].operation_kind == "git_branch_create"
    assert console_checkpoint[0].phase == "prepare"
    assert console_checkpoint[0].operation_ok is True

    (repo / "conflict.txt").write_text("conflict\n", encoding="utf-8")
    _git(repo, "add", "--", "conflict.txt")
    _git(repo, "commit", "-m", "conflict")
    _git(repo, "update-ref", "refs/heads/topic/ped", _git(repo, "rev-parse", "HEAD"))
    prepared_result = parse_strict_json(envelope["result_json"])
    assert type(prepared_result) is dict
    apply_envelope_json = _step_body(
        phase="apply",
        execution_identity_json=canonical_json(identity),
        source_sha256=identity["source_sha256"],
        contract_sha256=identity["contract_sha256"],
        binding_digest=identity["binding_digest"],
        graph_sha256=identity["graph_sha256"],
        node_pointer="/do/0",
        iteration_vector=vector,
        task_name=task_name,
        task_identity=task_identity,
        task_spec_sha256=sha256_json(task_spec),
        arguments_json=canonical_json(arguments),
        workspace_root=os.fspath(repo),
        allowed_roots_json=canonical_json([os.fspath(repo.parent)]),
        operation_identity_digest=operation_digest,
        prepared_json=canonical_json(prepared_result),
    )
    apply_envelope = parse_strict_json(apply_envelope_json)
    assert type(apply_envelope) is dict
    apply_row = SimpleNamespace(
        function_id=8,
        function_name=_step_name("create_branch", "apply", logical),
    )
    apply_evidence = _decode_git_branch(apply_row, scope, "git_branch_create", apply_envelope)
    assert apply_evidence.phase == "apply"
    assert apply_evidence.operation_ok is False
    assert apply_envelope["prepared_digest"] == prepared_result["prepared_digest"]
    apply_projected = _checkpoint_json(apply_evidence)
    apply_console_checkpoint = _checkpoint_operations([apply_projected], identity["run_id"], {})
    assert apply_console_checkpoint is not None
    assert apply_console_checkpoint[0].phase == "apply"
    assert apply_console_checkpoint[0].operation_ok is False

    for kind, phase in (
        ("git_fetch", "prepare"),
        ("git_branch_inspect", "observe"),
        ("git_branch_switch", "apply"),
    ):
        accepted = _checkpoint_operations(
            [{**projected, "operation_kind": kind, "phase": phase}],
            identity["run_id"],
            {},
        )
        assert accepted is not None
        assert accepted[0].operation_kind == kind
        assert accepted[0].phase == phase
