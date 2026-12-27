from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import httpx2 as httpx
import pytest
import yaml

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.contracts import DRAFT_2020_12, canonical_json, compile_contract
from codex_bridge.workflows.d6_git_runtime import (
    _OBSERVATION_DOMAIN,
    D6GitObservationRuntimeError,
    _verify_execution_identity,
    _verify_observation_result,
)
from codex_bridge.workflows.definitions import DefinitionRepositoryUnavailable
from codex_bridge.workflows.interpreter import (
    OwsError,
    _validate_workflow_for_d6,
    validate_workflow,
)
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from tests.test_workflow_d6_i3a_native_child_execution import (
    _make_fixture,
    _read_dbos_rows,
    _read_receipts,
    _run_worker,
)

_TOKEN = "d7-i3b-definition-test-token"
_BASE = "/ui-api/control/workflow-definitions"


class _ReadyBridge:
    app_server_ready = True
    app_server_os_pid = 4321


def _api_app(tmp_path, repository: StrictWorkflowDefinitionRepository):
    config = replace(
        BridgeConfig.from_sources(
            explicit_allowed_roots=(str(tmp_path),),
            environ={},
            config_data={},
        ),
        ui_port=18001,
        control_token=_TOKEN,
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )
    return create_ui_app(
        _ReadyBridge(),
        ActivityStore(),
        config,
        workflow_definitions=repository,
    )


def _auth() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


def _contract() -> dict[str, object]:
    schema: dict[str, object] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    return {
        "contract_version": 1,
        "input_schema": schema,
        "output_schema": schema,
        "variables": [],
    }


def _git_call(wire: dict[str, object]) -> dict[str, object]:
    return {"observe-git": {"call": "codexbridge-git", "with": wire}}


def _source(name: str, wire: dict[str, object]) -> str:
    return yaml.safe_dump(_definition(name, [_git_call(wire)]), sort_keys=False)


def _valid_wire(base_commit: object = None) -> dict[str, object]:
    return {"operation": "observe", "base_commit": base_commit}


def test_git_observation_wire_is_private_to_d6_and_validates_base_expression() -> None:
    contract = _contract()
    definition = _definition("git-leaf", [_git_call(_valid_wire("${ .base_commit }"))])

    with pytest.raises(OwsError, match="unsupported call target 'codexbridge-git'"):
        validate_workflow(definition)

    _validate_workflow_for_d6(definition, strict_contract=compile_contract(contract))


@pytest.mark.parametrize(
    "wire",
    [
        {"operation": "diff", "base_commit": None},
        {"operation": "observe", "base_commit": None, "repo_path": "."},
        {"operation": "observe", "base_commit": "main"},
    ],
)
def test_git_observation_wire_rejects_noncanonical_operations_and_base_revisions(
    wire: dict[str, object],
) -> None:
    with pytest.raises(OwsError):
        _validate_workflow_for_d6(
            _definition("invalid-git-leaf", [_git_call(wire)]),
            strict_contract=compile_contract(_contract()),
        )


@pytest.mark.parametrize(
    "wire",
    [
        {"operation": "fetch", "remote": "origin"},
        {
            "operation": "inspect_branch",
            "remote": "origin",
            "branch_ref": "refs/heads/topic",
        },
        {
            "operation": "create_branch",
            "branch_ref": "refs/heads/topic",
            "base_oid": "a" * 40,
        },
        {
            "operation": "switch_branch",
            "branch_ref": "refs/heads/topic",
            "expected_head": "a" * 40,
        },
    ],
)
def test_git_branch_wire_accepts_only_the_strict_d6_contract(wire: dict[str, object]) -> None:
    _validate_workflow_for_d6(
        _definition("git-branch-leaf", [_git_call(wire)]),
        strict_contract=compile_contract(_contract()),
    )
    with pytest.raises(OwsError):
        _validate_workflow_for_d6(
            _definition("git-branch-extra-key", [_git_call({**wire, "force": True})]),
            strict_contract=compile_contract(_contract()),
        )


@pytest.mark.parametrize(
    "wire",
    [
        {"operation": "fetch", "remote": "-origin"},
        {
            "operation": "inspect_branch",
            "remote": "origin",
            "branch_ref": "refs/heads/../topic",
        },
        {
            "operation": "create_branch",
            "branch_ref": "refs/heads/topic",
            "base_oid": "main",
        },
        {
            "operation": "switch_branch",
            "branch_ref": "topic",
            "expected_head": "a" * 40,
        },
    ],
)
def test_git_branch_wire_rejects_invalid_remote_ref_and_oid(wire: dict[str, object]) -> None:
    with pytest.raises(OwsError):
        _validate_workflow_for_d6(
            _definition("invalid-git-branch", [_git_call(wire)]),
            strict_contract=compile_contract(_contract()),
        )


def test_git_only_leaf_is_available_only_through_the_d6_repository_surface(tmp_path) -> None:
    store = StrictWorkflowDefinitionStore(tmp_path / "state")
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(tmp_path / "state", store=store)
    contract = _contract()
    source = _source("git-leaf", _valid_wire())

    created = repository.create_d6(
        mutation_request_id="git-leaf-create",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )

    assert created.revision == 1
    assert repository.get_d6(created.definition_id, 1).etag == created.etag
    assert (
        repository.revision_for_etag(
            created.definition_id,
            created.etag,
            allow_d6_calls=True,
        )
        == 1
    )
    assert [item.definition_id for item in repository.list_d6().items] == [created.definition_id]
    assert repository.list().items == ()
    with pytest.raises(DefinitionRepositoryUnavailable):
        repository.get(created.definition_id, 1)
    with pytest.raises(DefinitionRepositoryUnavailable):
        repository.revision_for_etag(created.definition_id, created.etag)

    updated_source = _source("git-leaf-updated", _valid_wire())
    updated = repository.update_d6(
        definition_id=created.definition_id,
        expected_revision=1,
        mutation_request_id="git-leaf-update",
        source_yaml=updated_source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    replayed = repository.update_d6(
        definition_id=created.definition_id,
        expected_revision=1,
        mutation_request_id="git-leaf-update",
        source_yaml=updated_source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    assert updated.revision == replayed.revision == 2
    assert updated.etag == replayed.etag


@pytest.mark.asyncio
async def test_d6_definition_http_routes_save_read_list_update_and_replay_git_calls(
    tmp_path,
) -> None:
    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    app = _api_app(tmp_path, repository)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 2222))
    contract = _contract()
    child_source = _source("git-observation-leaf", _valid_wire("${ .base_commit }"))
    root_source_template = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "git-observation-root",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "observe_child": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": "__CHILD__",
                        "revision": 1,
                        "input": "${ $input }",
                    },
                    "output": {"as": "${ . }"},
                }
            }
        ],
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        validation = await client.post(
            f"{_BASE}/validate",
            headers=_auth(),
            json={
                "source_yaml": child_source,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
        child_response = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "git-leaf-http-create",
                "source_yaml": child_source,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
        assert validation.status_code == 200, validation.text
        assert child_response.status_code == 201, child_response.text
        child = child_response.json()

        root_source = yaml.safe_dump(
            {
                **root_source_template,
                "do": [
                    {
                        "observe_child": {
                            **root_source_template["do"][0]["observe_child"],
                            "with": {
                                "definition_id": child["definition_id"],
                                "revision": 1,
                                "input": "${ $input }",
                            },
                        }
                    }
                ],
            },
            sort_keys=False,
        )
        root_response = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "git-root-http-create",
                "source_yaml": root_source,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
        assert root_response.status_code == 201, root_response.text
        root = root_response.json()

        listed = await client.get(_BASE, headers=_auth())
        detail = await client.get(f"{_BASE}/{child['definition_id']}", headers=_auth())
        graph = await client.get(
            f"{_BASE}/{child['definition_id']}/graph?revision=1",
            headers=_auth(),
        )
        assert listed.status_code == detail.status_code == graph.status_code == 200
        assert {item["definition_id"] for item in listed.json()["definitions"]} == {
            child["definition_id"],
            root["definition_id"],
        }
        assert detail.headers["etag"] == child["etag"]
        assert graph.json()["revision"] == 1
        assert any(
            node["attributes"].get("call") == "codexbridge-git"
            for node in graph.json()["graph"]["nodes"]
        )

        updated_source = _source("git-observation-leaf-v2", _valid_wire())
        update_payload = {
            "mutation_request_id": "git-leaf-http-update",
            "source_yaml": updated_source,
            "max_live_codex_jobs": 1,
            "contract": contract,
        }
        updated = await client.put(
            f"{_BASE}/{child['definition_id']}",
            headers={**_auth(), "if-match": child["etag"]},
            json=update_payload,
        )
        replayed = await client.put(
            f"{_BASE}/{child['definition_id']}",
            headers={**_auth(), "if-match": child["etag"]},
            json=update_payload,
        )
        revision_two = await client.get(
            f"{_BASE}/{child['definition_id']}/revisions/2",
            headers=_auth(),
        )

    assert updated.status_code == replayed.status_code == revision_two.status_code == 200
    assert updated.json()["revision"] == replayed.json()["revision"] == 2
    assert updated.headers["etag"] == replayed.headers["etag"]
    assert revision_two.json()["source_yaml"] == updated_source


@pytest.mark.asyncio
async def test_git_only_definition_uses_standalone_d6_saved_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    class NoStartManager:
        def __init__(self) -> None:
            self.state_root = tmp_path / "state"
            self.allowed_roots = (str(tmp_path),)
            self.enable_isolated_strict_runtime = True
            self.enable_strict_child_workflows = True

        def set_lifecycle_handler(self, _handler) -> None:
            return None

        async def start_worker(self, *_args, **_kwargs):
            raise AssertionError("a Git-only definition must not start a worker")

    store = StrictWorkflowDefinitionStore(tmp_path / "state")
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(tmp_path / "state", store=store)
    saved = repository.create_d6(
        mutation_request_id="git-only-start-create",
        source_yaml=_source("standalone-git-leaf", _valid_wire()),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    service = WorkflowService(
        NoStartManager(),
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    admitted: list[str] = []

    async def admit(_prepared, *, client_request_id):
        admitted.append(client_request_id)
        return "admitted"

    monkeypatch.setattr(service, "_admit_d6_saved_run", admit)
    result = await service.start_saved_workflow(
        repository=repository,
        definition_id=saved.definition_id,
        revision=1,
        client_request_id="git-only-start-request-01",
        input_data={},
        workspace_root=str(workspace),
    )
    assert result == "admitted"
    assert admitted == ["git-only-start-request-01"]


@pytest.mark.asyncio
async def test_command_only_definition_uses_standalone_d6_saved_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    class NoStartManager:
        def __init__(self) -> None:
            self.state_root = tmp_path / "state"
            self.allowed_roots = (str(tmp_path),)
            self.enable_isolated_strict_runtime = True
            self.enable_strict_child_workflows = True

        def set_lifecycle_handler(self, _handler) -> None:
            return None

    store = StrictWorkflowDefinitionStore(tmp_path / "state")
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(tmp_path / "state", store=store)
    source = yaml.safe_dump(
        _definition(
            "standalone-command",
            [
                {
                    "run-command": {
                        "call": "codexbridge-command",
                        "with": {"operation": "execute", "argv": ["python", "-V"]},
                    }
                }
            ],
        ),
        sort_keys=False,
    )
    saved = repository.create_d6(
        mutation_request_id="command-only-start-create",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    service = WorkflowService(
        NoStartManager(),
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    admitted: list[str] = []

    async def admit(_prepared, *, client_request_id):
        admitted.append(client_request_id)
        return "admitted"

    monkeypatch.setattr(service, "_admit_d6_saved_run", admit)
    result = await service.start_saved_workflow(
        repository=repository,
        definition_id=saved.definition_id,
        revision=1,
        client_request_id="command-only-start-request-01",
        input_data={},
        workspace_root=str(workspace),
    )
    assert result == "admitted"
    assert admitted == ["command-only-start-request-01"]


def test_git_checkpoint_identity_and_failure_dto_are_strictly_verified() -> None:
    digests = {name: str(index) * 64 for index, name in enumerate("abcd", 1)}
    identity = {
        "execution_kind": "d6-root-v1",
        "run_id": "run-fixture",
        "workflow_id": "workflow-fixture",
        "source_sha256": digests["a"],
        "contract_sha256": digests["b"],
        "binding_digest": digests["c"],
        "graph_sha256": digests["d"],
    }
    identity_json = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    assert (
        _verify_execution_identity(
            identity_json,
            source_sha256=digests["a"],
            contract_sha256=digests["b"],
            binding_digest=digests["c"],
            graph_sha256=digests["d"],
        )
        == identity
    )
    with pytest.raises(D6GitObservationRuntimeError):
        _verify_execution_identity(
            identity_json,
            source_sha256=digests["a"],
            contract_sha256=digests["b"],
            binding_digest=digests["c"],
            graph_sha256=digests["a"],
        )
    assert (
        _verify_observation_result({"version": 1, "ok": False, "error": "base_invalid"})["ok"]
        is False
    )
    with pytest.raises(D6GitObservationRuntimeError):
        _verify_observation_result({"version": 1, "ok": False, "error": "unknown"})
    success = {
        "version": 1,
        "ok": True,
        "error": None,
        "head": "a" * 40,
        "branch": "main",
        "base_commit": "a" * 40,
        "base_is_ancestor": True,
        "staged_paths": [],
        "unstaged_paths": [],
        "untracked_paths": [],
        "conflicted_paths": [],
        "base_to_head_paths": [],
        "base_to_worktree_paths": [],
        "clean": True,
        "observation_digest": "",
    }
    success["observation_digest"] = hashlib.sha256(
        _OBSERVATION_DOMAIN
        + canonical_json(
            {key: value for key, value in success.items() if key != "observation_digest"}
        ).encode("utf-8")
    ).hexdigest()
    assert _verify_observation_result(success)["ok"] is True
    tampered = {**success, "clean": False}
    with pytest.raises(D6GitObservationRuntimeError):
        _verify_observation_result(tampered)


def _definition(name: str, tasks: list[dict]) -> dict:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": name,
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": tasks,
    }


def _d7_git_d5_definitions(root_id: str, child_id: str, grandchild_id: str):
    root = _definition(
        "git-native-root",
        [
            {
                "invoke-child": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": child_id,
                        "revision": 1,
                        "input": {"item": "${ .items[0] }"},
                    },
                }
            },
            {"summary": {"set": {"accepted": "${ .accepted }", "seen": 1}}},
        ],
    )
    child = _definition(
        "git-native-child",
        [
            {
                "observe-loop": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {
                        "in": "${ [{item: .item}, {item: .item}, {item: .item}] }",
                        "each": "observation",
                        "at": "observation_index",
                    },
                    "do": [
                        {
                            "observe-git": {
                                "call": "codexbridge-git",
                                "with": {
                                    "operation": "observe",
                                    "base_commit": (
                                        '${ if $observation_index == 2 then "main" else null end }'
                                    ),
                                },
                                "output": {"as": "${ {item: $input.item, observation: .} }"},
                            }
                        }
                    ],
                }
            },
            {
                "summary": {
                    "set": {
                        "accepted": True,
                        "item": "${ .[0].item }",
                        "optional": "default",
                        "observations": "${ map(.observation) }",
                    }
                }
            },
        ],
    )
    grandchild = _definition("unused-grandchild", [{"result": {"set": True}}])
    return root, child, grandchild


def _d7_git_contracts() -> dict[str, dict]:
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    child_input = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {"item": {"type": "string"}},
        "required": ["item"],
        "additionalProperties": False,
    }
    child_output = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "properties": {
            "accepted": {"type": "boolean"},
            "item": {"type": "string"},
            "optional": {"type": "string"},
            "observations": {
                "type": "array",
                "items": object_schema,
            },
        },
        "required": ["accepted", "item", "optional", "observations"],
        "additionalProperties": False,
    }
    return {
        "root": _contract(),
        "child": {
            "contract_version": 1,
            "input_schema": child_input,
            "output_schema": child_output,
            "variables": [],
        },
        "grandchild": _contract(),
    }


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
    )
    return result.stdout.strip()


@pytest.mark.skipif(os.name != "nt", reason="D6 native fixture is Windows-only")
def test_native_git_observation_is_checkpointed_across_d5_iteration_and_recovery(
    tmp_path: Path,
) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d7-git-native-run",
        definition_factory=_d7_git_d5_definitions,
        contract_overrides=_d7_git_contracts(),
        root_input_override={"items": ["item-a"]},
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    manifest = json.loads(bootstrap["manifest_json"])
    workspace = Path(manifest["workspace_root"])
    _git(workspace, "init", "--quiet", "--initial-branch=main")
    _git(workspace, "config", "user.name", "Workflow Git Test")
    _git(workspace, "config", "user.email", "git-observation@example.invalid")
    (workspace / "initial.txt").write_text("initial\n", encoding="utf-8")
    _git(workspace, "add", "--", "initial.txt")
    _git(workspace, "commit", "--quiet", "-m", "initial")
    initial_head = _git(workspace, "rev-parse", "HEAD")
    bootstrap["allowed_roots"] = [str(workspace.resolve())]
    bootstrap["git_observation_test"] = {
        "commit_after_first_observation": True,
        "crash_after_first_checkpoint": True,
    }
    bootstrap_path.write_text(json.dumps(bootstrap, separators=(",", ":")), encoding="utf-8")

    crash_marker = root / "git-step-checkpoint.marker"
    interrupted = _run_worker(
        root_text,
        bootstrap_text,
        "start-git-checkpoint-crash",
        prepared_path=str(crash_marker),
    )
    assert interrupted.returncode == 86, interrupted.stdout + interrupted.stderr
    assert crash_marker.read_text(encoding="ascii") == "checkpoint returned"
    assert int((root / "git-observation-call-count.txt").read_text(encoding="ascii")) == 1
    updated_head = _git(workspace, "rev-parse", "HEAD")
    assert updated_head != initial_head

    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 1}
    assert {row[1] for row in _read_dbos_rows(root / "dbos.sqlite")} == {"SUCCESS"}
    assert int((root / "git-observation-call-count.txt").read_text(encoding="ascii")) == 3
    child_results = [
        json.loads(result_json)
        for _invocation, _binding, result_json in _read_receipts(root / "child-invocations.sqlite")
    ]
    assert len(child_results) == 1
    observations = child_results[0]["observations"]
    assert [item["ok"] for item in observations] == [True, True, False]
    assert observations[0]["head"] == initial_head
    assert observations[1]["head"] == updated_head
    assert observations[2] == {"version": 1, "ok": False, "error": "base_invalid"}

    from codex_bridge.workflows.contracts import sha256_json
    from codex_bridge.workflows.d6_checkpoint_evidence import (
        project_d6_checkpoint_evidence_v1,
    )
    from codex_bridge.workflows.d6_child_preparation import _child_checkpoint_identity
    from codex_bridge.workflows.d6_git_runtime import _step_name
    from codex_bridge.workflows.d6_tree_projection import (
        D6RootWorkerObservationV1,
        _read_tree,
        _validate_child_evidence,
        project_d6_tree_status,
    )
    from codex_bridge.workflows.strict_executor import _pinned_task_map
    from tests.test_workflow_d6_i3a_native_child_execution import _reopen_snapshot_and_ledger

    snapshot, ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
    before_rows = _read_dbos_rows(root / "dbos.sqlite")
    projected = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        include_execution_evidence=True,
    )
    assert projected.status == "succeeded"
    assert projected.result == {"accepted": True, "seen": 1}
    assert projected._execution_evidence is not None
    tree, workflow_rows, operation_rows = _read_tree(snapshot, ledger, root / "dbos.sqlite")
    children = _validate_child_evidence(snapshot, tree, workflow_rows, operation_rows)
    real_action_rows = tuple(
        row for row in operation_rows if row.function_name.startswith("d6-action-")
    )
    git_rows = tuple(
        row for row in operation_rows if row.function_name.startswith("d6-git-observe-")
    )
    assert len(git_rows) == 3
    assert {row.serialization for row in (*real_action_rows, *git_rows)} == {"py_pickle"}
    actual_summary = projected._execution_evidence.checkpoint_summary
    assert actual_summary is not None
    assert actual_summary.checkpoint_count == len(real_action_rows) + len(git_rows)
    assert actual_summary.completed_count == 0
    assert actual_summary.opaque_count == len(real_action_rows) + len(git_rows)

    binding = children[0].record.binding
    child_revision = snapshot.revision(
        binding.child_definition_id,
        binding.child_definition_revision,
    )
    child_task = next(
        (pointer, task)
        for pointer, task in _pinned_task_map(child_revision.definition).items()
        if task[2].get("call") == "codexbridge-git"
    )
    node_pointer, (task_name, _operation, task_spec) = child_task
    vector = [0]
    execution_identity = _child_checkpoint_identity(binding)
    arguments_json = canonical_json({"operation": "observe", "base_commit": "main"})
    result = {"version": 1, "ok": False, "error": "base_invalid"}
    result_json = canonical_json(result)
    envelope = {
        "version": 1,
        "execution_identity_json": canonical_json(execution_identity),
        "source_sha256": child_revision.source_sha256,
        "contract_sha256": child_revision.contract_sha256,
        "binding_digest": child_revision.binding_digest,
        "graph_sha256": snapshot.context.manifest.graph_sha256,
        "node_pointer": node_pointer,
        "iteration_vector": vector,
        "task_name": task_name,
        "task_identity": "$[0].observe-loop[0].observe-git",
        "task_spec_sha256": sha256_json(task_spec),
        "arguments_json": arguments_json,
        "arguments_sha256": sha256_json({"operation": "observe", "base_commit": "main"}),
        "workspace_sha256": sha256_json(snapshot.context.manifest.workspace_root),
        "allowed_roots_sha256": "d" * 64,
        "result_json": result_json,
        "result_sha256": sha256_json(result),
    }
    synthetic_git = replace(
        git_rows[0],
        workflow_id=binding.child_workflow_id,
        function_id=2_000_001,
        function_name=_step_name(execution_identity, node_pointer, vector),
        output=canonical_json(canonical_json(envelope)),
        error=None,
        child_workflow_id=None,
        serialization="portable_json",
    )
    git_evidence, git_summary = project_d6_checkpoint_evidence_v1(
        snapshot,
        children,
        (synthetic_git,),
    )
    assert git_summary.completed_count == 1
    assert git_summary.invalid_count == 0
    assert len(git_evidence) == 1
    observation = git_evidence[0]
    assert observation.operation_kind == "git_observe"
    assert observation.phase == "observe"
    assert observation.state == "checkpoint_completed"
    assert observation.operation == "observe"
    assert observation.operation_ok is False
    assert observation.node_identity.execution_id == binding.child_execution_id
    assert observation.node_identity.workflow_id == binding.child_workflow_id
    assert observation.node_identity.iteration_vector == (0,)
    assert not hasattr(observation, "result_json")
    assert "base_invalid" not in repr(observation)
    assert _read_dbos_rows(root / "dbos.sqlite") == before_rows
