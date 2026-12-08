from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sqlite3
from pathlib import Path

import pytest

from codex_bridge.git_tools import _GitOutput
from codex_bridge.workflows.contracts import DRAFT_2020_12, canonical_json, compile_contract
from codex_bridge.workflows.d6_git_stage_runtime import (
    D6GitStageRuntimeError,
    _load_envelope,
    _make_envelope,
    _operation_identity_digest,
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
from tests.test_workflow_git_observation import _git, _repo


def _stage_api():
    spec = importlib.util.find_spec("codex_bridge.workflows.git_stage")
    assert spec is not None, "the isolated Git stage primitive has not been implemented"
    return importlib.import_module("codex_bridge.workflows.git_stage")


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


def _validate_stage_wire(wire: dict[str, object]) -> None:
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "git-stage-leaf",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"stage": {"call": "codexbridge-git", "with": wire}}],
    }
    _validate_workflow_for_d6(definition, strict_contract=_contract())


def _prepare(repo: Path, head: str, paths: list[str], evidence: dict[str, object]):
    return _stage_api().prepare_stage_paths(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        branch_ref="refs/heads/main",
        expected_head=head,
        index_fingerprint=str(evidence["index_fingerprint"]),
        paths=paths,
    )


def _apply(repo: Path, prepared: dict[str, object]):
    return _stage_api().apply_prepared_stage(
        prepared,
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
    )


def test_stage_paths_wire_is_static_strict_and_d6_only() -> None:
    _validate_stage_wire(
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": ["literal [name].txt", "src/a.py"],
        }
    )
    _validate_stage_wire(
        {
            "operation": "stage_paths",
            "branch_ref": "${ .branch_ref }",
            "expected_head": "${ .head }",
            "index_fingerprint": "${ .index_fingerprint }",
            "paths": "${ .paths }",
        }
    )
    _validate_stage_wire(
        {
            "operation": "stage_paths",
            "branch_ref": "${ .branch_ref }",
            "expected_head": "${ .head }",
            "index_fingerprint": "${ .index_fingerprint }",
            "paths": ["${ .delete_path }", "src/a.py"],
        }
    )

    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "legacy-git-stage",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "stage": {
                    "call": "codexbridge-git",
                    "with": {
                        "operation": "stage_paths",
                        "branch_ref": "refs/heads/main",
                        "expected_head": "a" * 40,
                        "index_fingerprint": "b" * 64,
                        "paths": ["src/a.py"],
                    },
                }
            }
        ],
    }
    with pytest.raises(OwsError, match="unsupported call target 'codexbridge-git'"):
        validate_workflow(definition)


@pytest.mark.parametrize(
    "wire",
    [
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": ["src/a.py"],
            "repo_path": "C:/repo",
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": ["src/b.py", "src/a.py"],
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": ["src/a.py", "src/a.py"],
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": ["../outside.txt"],
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": [".git/index"],
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 64,
            "paths": "${ .paths + }",
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "a" * 39,
            "paths": ["src/a.py"],
        },
        {
            "operation": "stage_paths",
            "branch_ref": "refs/heads/main",
            "expected_head": "a" * 40,
            "index_fingerprint": "b" * 63,
            "paths": ["src/a.py"],
        },
    ],
)
def test_stage_paths_wire_rejects_invalid_shape_and_scope(wire: dict[str, object]) -> None:
    with pytest.raises(OwsError):
        _validate_stage_wire(wire)


def _stage_checkpoint_context(workspace: Path) -> dict[str, object]:
    identity = {
        "execution_kind": "d6-child-v1",
        "run_id": "stage-test-run",
        "workflow_id": "stage-test-workflow",
        "source_sha256": "a" * 64,
        "contract_sha256": "b" * 64,
        "binding_digest": "c" * 64,
        "graph_sha256": "d" * 64,
    }
    logical = {
        "execution_kind": identity["execution_kind"],
        "run_id": identity["run_id"],
        "workflow_id": identity["workflow_id"],
        "node_pointer": "/do/1/stage",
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
        "task_name": "stage",
        "task_identity": "do[1].stage",
        "task_spec_sha256": "e" * 64,
        "workspace_root": str(workspace.resolve()),
        "roots": (str(workspace.parent.resolve()),),
        "operation_identity_digest": _operation_identity_digest(logical),
    }


def test_apply_checkpoint_replay_preserves_result_and_rejects_digest_or_argument_changes(
    tmp_path: Path,
) -> None:
    context = _stage_checkpoint_context(tmp_path)
    arguments = {
        "operation": "stage_paths",
        "branch_ref": "refs/heads/main",
        "expected_head": "f" * 40,
        "index_fingerprint": "1" * 64,
        "paths": ["a.txt"],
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
        "after_index_fingerprint": "3" * 64,
        "branch_ref": "refs/heads/main",
        "expected_head": "f" * 40,
        "paths": ["a.txt"],
    }
    for result in (
        {
            "version": 1,
            "ok": True,
            "status": "applied",
            "error": None,
            "operation": "stage_paths",
            "branch_ref": prepared["branch_ref"],
            "head": prepared["expected_head"],
            "index_fingerprint": prepared["after_index_fingerprint"],
            "staged_paths": prepared["paths"],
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
        loaded = _load_envelope(
            encoded,
            phase="apply",
            common=common,
            arguments=arguments,
            workspace_root=context["workspace_root"],
            roots=context["roots"],
            operation_identity_digest=context["operation_identity_digest"],
            prepared=prepared,
        )
        assert loaded == result
        with pytest.raises(D6GitStageRuntimeError):
            _load_envelope(
                encoded,
                phase="apply",
                common=common,
                arguments={**arguments, "expected_head": "a" * 40},
                workspace_root=context["workspace_root"],
                roots=context["roots"],
                operation_identity_digest=context["operation_identity_digest"],
                prepared=prepared,
            )
        envelope = json.loads(encoded)
        envelope["after_index_fingerprint"] = "4" * 64
        with pytest.raises(D6GitStageRuntimeError):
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


def test_prepare_failure_is_checkpointed_without_running_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import d6_git_stage_runtime

    repo, _head = _repo(tmp_path)
    inspection = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(tmp_path),))
    assert inspection["ok"] is True
    arguments = {
        "operation": "stage_paths",
        "branch_ref": inspection["branch_ref"],
        "expected_head": inspection["head"],
        "index_fingerprint": inspection["index_fingerprint"],
        "paths": ["not-changed.txt"],
    }
    context = _stage_checkpoint_context(repo)
    called_apply = False

    def forbidden_apply(_step_name: str):
        nonlocal called_apply
        called_apply = True
        raise AssertionError("apply must not run after a failed stage prepare")

    monkeypatch.setattr(
        d6_git_stage_runtime, "_prepare_step", lambda _name: d6_git_stage_runtime._prepare_step_body
    )
    monkeypatch.setattr(d6_git_stage_runtime, "_apply_step", forbidden_apply)
    result = d6_git_stage_runtime.run_d6_git_stage_action(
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

    assert result == {
        "version": 1,
        "ok": False,
        "status": "precondition_failed",
        "error": "path_not_changed",
    }
    assert not called_apply


def test_prepare_apply_stages_only_explicit_paths_with_temp_index(tmp_path: Path) -> None:
    repo, _initial_head = _repo(tmp_path)
    deleted = "deleted file.txt"
    rename_old = "rename old.txt"
    unselected = "unselected.txt"
    _git(repo, "add", "--", "tracked file 日本語.txt")
    for path in (deleted, rename_old, unselected):
        (repo / path).write_text(f"base {path}\n", encoding="utf-8")
        _git(repo, "add", "--", path)
    _git(repo, "commit", "--quiet", "-m", "stage fixture files")
    head = _git(repo, "rev-parse", "HEAD")

    (repo / "tracked file 日本語.txt").write_text("selected snapshot\n", encoding="utf-8")
    (repo / deleted).unlink()
    rename_new = "rename [literal].txt"
    (repo / rename_old).rename(repo / rename_new)
    new_path = "new [literal].txt"
    (repo / new_path).write_text("new selected\n", encoding="utf-8")
    (repo / unselected).write_text("leave unstaged\n", encoding="utf-8")
    keep_untracked = "keep untracked.txt"
    (repo / keep_untracked).write_text("keep untracked\n", encoding="utf-8")
    paths = sorted([deleted, rename_old, rename_new, "tracked file 日本語.txt", new_path])
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    assert evidence["ok"] is True
    assert evidence["staged_paths"] == []
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()

    prepared = _prepare(repo, head, paths, evidence)

    assert prepared["ok"] is True
    assert prepared["operation"] == "stage_paths"
    assert prepared["paths"] == paths
    assert prepared["before_index_fingerprint"] == evidence["index_fingerprint"]
    assert prepared["after_index_fingerprint"] != prepared["before_index_fingerprint"]
    assert {entry["path"] for entry in prepared["delta"]} == set(paths)
    assert next(entry for entry in prepared["delta"] if entry["path"] == deleted)["deleted"] is True
    assert index_path.read_bytes() == index_before
    assert _git(repo, "rev-parse", "HEAD") == head

    applied = _apply(repo, prepared)

    assert applied == {"version": 1, "ok": True, "status": "applied", "error": None}
    after = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    assert after["staged_paths"] == paths
    assert _git(repo, "show", ":tracked file 日本語.txt") == "selected snapshot"
    assert _git(repo, "show", f":{rename_new}") == "base rename old.txt"
    assert _git(repo, "show", f":{new_path}") == "new selected"
    assert (repo / unselected).read_text(encoding="utf-8") == "leave unstaged\n"
    assert (repo / keep_untracked).read_text(encoding="utf-8") == "keep untracked\n"
    assert after["unstaged_paths"] == [unselected]
    assert after["untracked_paths"] == [keep_untracked]


def test_apply_uses_prepared_blob_after_worktree_edit_without_restaging(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "snapshot [literal].txt"
    (repo / path).write_text("prepared content\n", encoding="utf-8")
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    prepared = _prepare(repo, head, [path], evidence)
    assert prepared["ok"] is True

    (repo / path).write_text("later edit, never staged by recovery\n", encoding="utf-8")
    result = _apply(repo, prepared)

    assert result["status"] == "applied"
    assert _git(repo, "show", f":{path}") == "prepared content"
    assert (repo / path).read_text(encoding="utf-8") == "later edit, never staged by recovery\n"
    after = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    assert after["staged_paths"] == [path]
    assert after["unstaged_paths"] == [path]


def test_prepare_stage_rejects_existing_staged_paths_without_changing_index(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "already staged.txt"
    (repo / path).write_text("already staged\n", encoding="utf-8")
    _git(repo, "add", "--", path)
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()

    result = _prepare(repo, head, [path], evidence)

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert index_path.read_bytes() == index_before
    assert _git(repo, "rev-parse", "HEAD") == head


def test_prepare_stage_rejects_directory_expansion_and_preserves_index(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    nested = repo / "folder" / "changed.txt"
    nested.parent.mkdir()
    nested.write_text("changed\n", encoding="utf-8")
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()

    result = _prepare(repo, head, ["folder"], evidence)

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert result["error"] == "directory_path_unsupported"
    assert index_path.read_bytes() == index_before


@pytest.mark.parametrize("precondition", ["branch_ref", "expected_head", "index_fingerprint"])
def test_prepare_stage_rejects_changed_identity_preconditions(
    tmp_path: Path,
    precondition: str,
) -> None:
    repo, head = _repo(tmp_path)
    path = "selected.txt"
    (repo / path).write_text("selected\n", encoding="utf-8")
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(tmp_path),))
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()
    if precondition == "branch_ref":
        _git(repo, "branch", "other")
    arguments = {
        "branch_ref": "refs/heads/other" if precondition == "branch_ref" else "refs/heads/main",
        "expected_head": "0" * 40 if precondition == "expected_head" else head,
        "index_fingerprint": "0" * 64
        if precondition == "index_fingerprint"
        else evidence["index_fingerprint"],
    }

    result = _stage_api().prepare_stage_paths(
        os.fspath(repo),
        allowed_roots=(os.fspath(repo.parent),),
        operation_identity_digest="a" * 64,
        **arguments,
        paths=[path],
    )

    assert result["ok"] is False
    assert result["status"] == "precondition_failed"
    assert index_path.read_bytes() == index_before
    assert _git(repo, "rev-parse", "HEAD") == head


def test_apply_rejects_tampered_prepared_delta_without_index_change(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "selected.txt"
    (repo / path).write_text("selected\n", encoding="utf-8")
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(tmp_path),))
    prepared = _prepare(repo, head, [path], evidence)
    assert prepared["ok"] is True
    tampered = {
        **prepared,
        "delta": [{**prepared["delta"][0], "oid": "0" * 40}],
    }
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()

    result = _apply(repo, tampered)

    assert result["ok"] is False
    assert result["error"] == "prepared_digest_mismatch"
    assert index_path.read_bytes() == index_before
    assert _git(repo, "rev-parse", "HEAD") == head


def test_apply_reconciles_same_stage_and_refuses_a_changed_index(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path)
    path = "selected.txt"
    (repo / path).write_text("selected\n", encoding="utf-8")
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    prepared = _prepare(repo, head, [path], evidence)
    assert prepared["ok"] is True
    first = _apply(repo, prepared)
    assert first["status"] == "applied"
    second = _apply(repo, prepared)
    assert second["status"] == "already_applied"

    other = "later staged.txt"
    (repo / other).write_text("separate change\n", encoding="utf-8")
    _git(repo, "add", "--", other)
    index_after_other_stage = (repo / ".git" / "index").read_bytes()
    changed = _apply(repo, prepared)

    assert changed["ok"] is False
    assert changed["status"] in {"precondition_failed", "unknown"}
    assert (repo / ".git" / "index").read_bytes() == index_after_other_stage
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("command_applied", [False, True])
def test_apply_timeout_reconciles_only_when_exact_after_index_is_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_applied: bool,
) -> None:
    from codex_bridge.workflows import git_stage

    repo, head = _repo(tmp_path)
    path = "selected.txt"
    (repo / path).write_text("selected\n", encoding="utf-8")
    evidence = inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))
    prepared = _prepare(repo, head, [path], evidence)
    assert prepared["ok"] is True
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()
    original_run = git_stage._run

    def timeout_update_index(args: list[str], **kwargs: object) -> _GitOutput:
        if args and args[0] == "update-index":
            if command_applied:
                output = original_run(args, **kwargs)
                assert output.returncode == 0
                return _GitOutput(0, output.stdout, output.stderr, False, True)
            return _GitOutput(-1, b"", b"", False, True)
        return original_run(args, **kwargs)

    monkeypatch.setattr(git_stage, "_run", timeout_update_index)
    result = _apply(repo, prepared)

    if command_applied:
        assert result["ok"] is True
        assert result["status"] == "already_applied"
        assert inspect_staged_index(os.fspath(repo), allowed_roots=(os.fspath(repo.parent),))[
            "staged_paths"
        ] == [path]
    else:
        assert result == {
            "version": 1,
            "ok": False,
            "status": "unknown",
            "error": "git_timeout",
        }
        assert index_path.read_bytes() == index_before
    assert _git(repo, "rev-parse", "HEAD") == head


def _native_stage_contracts() -> dict[str, dict[str, object]]:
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

    def contract(input_schema: dict[str, object], output_schema: dict[str, object]):
        return {
            "contract_version": 1,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "variables": [],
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
    return {
        "root": contract(root_input, root_output),
        "child": contract(object_schema, child_output),
    }


def _native_stage_definitions(root_id: str, child_id: str, _grandchild_id: str):
    paths = ["new [literal].txt", "tracked.txt"]
    root = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "c2b-root",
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
            "name": "c2b-child",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "stage": {
                    "call": "codexbridge-git",
                    "with": {
                        "operation": "stage_paths",
                        "branch_ref": "${ .branch_ref }",
                        "expected_head": "${ .head }",
                        "index_fingerprint": "${ .index_fingerprint }",
                        "paths": paths,
                    },
                    "output": {"as": "${ . }"},
                }
            },
            {
                "commit": {
                    "call": "codexbridge-git",
                    "with": {
                        "operation": "commit_staged",
                        "branch_ref": "${ .branch_ref }",
                        "expected_head": "${ .head }",
                        "index_fingerprint": "${ .index_fingerprint }",
                        "staged_paths": "${ .staged_paths }",
                        "message": "D7 C2-B staged snapshot\n",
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
            "name": "c2b-unused-grandchild",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"result": {"set": {"accepted": True}}}],
    }
    return root, child, grandchild


def test_native_stage_apply_recovers_before_step_checkpoint_and_commits_prepared_blob(
    tmp_path: Path,
) -> None:
    root_items = [{"item": "fixture"}]
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=root_items,
        definition_factory=_native_stage_definitions,
        contract_overrides=_native_stage_contracts(),
        root_input_override={"items": root_items},
    )
    root = Path(root_text)
    workspace = root / "workspace"
    _git(workspace, "init", "--quiet")
    _git(workspace, "config", "user.name", "C2-B Test")
    _git(workspace, "config", "user.email", "c2b@example.invalid")
    (workspace / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    _git(workspace, "add", "--", "tracked.txt")
    _git(workspace, "commit", "--quiet", "-m", "fixture baseline")
    _git(workspace, "branch", "-M", "main")
    baseline_head = _git(workspace, "rev-parse", "HEAD")
    (workspace / "tracked.txt").write_text("prepared tracked snapshot\n", encoding="utf-8")
    (workspace / "new [literal].txt").write_text("prepared new snapshot\n", encoding="utf-8")
    (workspace / "keep untracked.txt").write_text("keep this file\n", encoding="utf-8")

    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    bootstrap["allowed_roots"] = [str(workspace.resolve())]
    bootstrap["git_stage_test"] = {"crash_after_first_apply": True}
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    index_path = workspace / ".git" / "index"
    initial_index = index_path.read_bytes()
    marker = root / "stage-crash.marker"

    first = _run_worker(
        root_text,
        bootstrap_text,
        "start-git-stage-crash-after-apply",
        prepared_path=str(marker),
    )
    assert first.returncode == 86, first.stdout + first.stderr
    assert marker.read_text(encoding="ascii") == "index-updated-before-apply-step-checkpoint"
    assert index_path.read_bytes() != initial_index
    events_path = root / "git-stage-step-events.jsonl"
    first_events = [
        json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [event["phase"] for event in first_events] == ["prepare", "apply"]
    assert first_events[0]["ok"] is True
    assert first_events[1]["ok"] is True
    assert first_events[1]["status"] == "applied"

    (workspace / "tracked.txt").write_text("later worktree edit\n", encoding="utf-8")
    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    result = json.loads(result_line.partition("=")[2])
    candidate_oid = result["candidate_oid"]
    assert result["accepted"] is True
    assert result["status"] == "applied"
    assert _git(workspace, "rev-parse", "HEAD") == candidate_oid
    assert _git(workspace, "rev-list", "--count", "HEAD") == "2"
    assert _git(workspace, "rev-parse", f"{candidate_oid}^") == baseline_head
    assert _git(workspace, "show", "HEAD:tracked.txt") == "prepared tracked snapshot"
    assert _git(workspace, "show", "HEAD:new [literal].txt") == "prepared new snapshot"
    assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "later worktree edit\n"
    assert (workspace / "keep untracked.txt").read_text(encoding="utf-8") == "keep this file\n"
    assert all(row[1] == "SUCCESS" for row in _read_dbos_rows(root / "dbos.sqlite"))

    all_events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert [event["phase"] for event in all_events] == ["prepare", "apply", "apply"]
    assert all_events[0]["prepared_digest"] == all_events[1]["prepared_digest"]
    assert all_events[1]["prepared_digest"] == all_events[2]["prepared_digest"]
    assert all_events[2]["status"] == "already_applied"
    with sqlite3.connect(root / "dbos.sqlite") as connection:
        stage_steps = connection.execute(
            "SELECT workflow_uuid, function_name FROM operation_outputs "
            "WHERE function_name LIKE 'd6-git-stage-%' ORDER BY function_id"
        ).fetchall()
        commit_steps = connection.execute(
            "SELECT workflow_uuid, function_name FROM operation_outputs "
            "WHERE function_name LIKE 'd6-git-commit-%' ORDER BY function_id"
        ).fetchall()
        inspect_steps = connection.execute(
            "SELECT workflow_uuid, function_name FROM operation_outputs "
            "WHERE function_name LIKE 'd6-git-index-inspect-%' ORDER BY function_id"
        ).fetchall()
    assert len(stage_steps) == 2
    assert all(workflow_id != root_workflow_id for workflow_id, _name in stage_steps)
    assert {name.split("-")[3] for _workflow_id, name in stage_steps} == {"prepare", "apply"}
    assert len(commit_steps) == 2
    assert all(workflow_id != root_workflow_id for workflow_id, _name in commit_steps)
    assert {name.split("-")[3] for _workflow_id, name in commit_steps} == {"prepare", "apply"}
    assert len(inspect_steps) == 1
    assert inspect_steps[0][0] == root_workflow_id
    after = inspect_staged_index(os.fspath(workspace), allowed_roots=(os.fspath(workspace),))
    assert after["staged_paths"] == []
    assert after["unstaged_paths"] == ["tracked.txt"]
    assert after["untracked_paths"] == ["keep untracked.txt"]
