from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows.debug_api import WorkflowDebugService
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.derived_execution import (
    DerivedExecutionError,
    prepare_derived_execution,
    project_derived_definition,
)
from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    VersionedControlPayload,
)
from codex_bridge.workflows.manager import WorkflowWorkerStatus
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_executor import _execute_verified_run, _verified_adapter
from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotVerifier
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from tests.test_workflow_data_inspector import _invocation
from tests.test_workflow_recovery_analyzer import (
    _logical_snapshot,
    _ped_binding,
    _strict_run,
    _write_dbos,
)
from tests.test_workflows_api import FakeWorkerManager


def _identity(run: Any, index: int) -> NodeInvocationIdentity:
    source = _invocation(run)
    return replace(
        source,
        node_pointer=f"/do/{index}/task{index}",
        invocation_id=f"task-{index}",
        ordinal=index + 1,
        scope="do",
    )


def _control(identity: NodeInvocationIdentity, next_position: dict[str, Any]) -> dict[str, Any]:
    return {
        "state": "after_branch",
        "scope": identity.scope,
        "scope_node_pointer": "/do",
        "task_index": int(identity.node_pointer.split("/")[2]),
        "node_pointer": identity.node_pointer,
        "task_ordinal": identity.ordinal,
        "branch": "continue",
        "next_position": next_position,
    }


def _add_checkpoints(run: Any) -> list[NodeInvocationIdentity]:
    identities = [_identity(run, index) for index in range(3)]
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    for index, identity in enumerate(identities):
        value = None if index == 0 else {"upstream": index - 1}
        store.append_pre(
            identity,
            effective_input=value,
            variables={"scope": {}, "context": None, "input": value, "phases": {}},
            control=VersionedControlPayload(
                1,
                {
                    "state": "before_action",
                    "scope": "do",
                    "scope_node_pointer": "/do",
                    "task_index": index,
                    "node_pointer": identity.node_pointer,
                    "task_ordinal": identity.ordinal,
                },
            ),
            input_origin="EXECUTED",
        )
        terminal = index == len(identities) - 1
        next_position = {
            "scope_node_pointer": "/do",
            "task_index": None if terminal else index + 1,
            "node_pointer": None if terminal else identities[index + 1].node_pointer,
            "scope_terminal": terminal,
        }
        output = {"result": index}
        store.append_post(
            identity,
            effective_output=output,
            variables={
                "scope": {},
                "context": None,
                "input": value,
                "output": output,
                "phases": {},
            },
            control=VersionedControlPayload(1, _control(identity, next_position)),
            next_position=next_position,
            output_origin="EXECUTED",
        )
    return identities


def _profile(run: Any, identity: NodeInvocationIdentity, *, value: Any = None) -> None:
    DebugProfileStore(run.state_root, (str(run.workspace),)).save(
        identity.definition_id,
        identity.definition_revision,
        "derived-test",
        0,
        "derived-profile-0",
        {
            "action": "pin",
            "address": {
                "calls": [],
                "node_pointer": identity.node_pointer,
                "iteration_vector": list(identity.iteration_vector),
                "scope": identity.scope,
                "ordinal": identity.ordinal,
                "kind": "PRE",
            },
            "value": value,
        },
    )


def _explicit_input(identity: NodeInvocationIdentity, value: Any = None) -> dict[str, Any]:
    return {
        "address": {
            "calls": [],
            "node_pointer": identity.node_pointer,
            "iteration_vector": list(identity.iteration_vector),
            "scope": identity.scope,
            "ordinal": identity.ordinal,
            "kind": "PRE",
        },
        "value": value,
    }


class _Inspector:
    def __init__(self, identities: list[NodeInvocationIdentity], records: dict[str, Any]) -> None:
        self.identities = identities
        self.records = records

    def list_invocations(self, _target: Any, *, limit: int, offset: int) -> list[Any]:
        return self.identities[offset : offset + limit]

    def inspect_records(
        self, _target: Any, identity: NodeInvocationIdentity
    ) -> tuple[Any, Any, Any]:
        pre, post = self.records[identity.node_pointer]
        return None, pre, post


class _StrictWorkerManager(FakeWorkerManager):
    enable_isolated_strict_runtime = True

    def __init__(self, state_root: Path, workspace: Path) -> None:
        super().__init__(state_root, workspace)
        self._statuses: dict[str, WorkflowWorkerStatus] = {}

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: str,
        workspace_root: Path | None = None,
        max_live_codex_jobs: int = 1,
        strict_runtime: bool = False,
        codex_bridge_port: int | None = None,
    ) -> object:
        del max_live_codex_jobs, codex_bridge_port
        assert strict_runtime is True
        result = await super().start_worker(
            run_dir,
            mode=mode,
            workspace_root=workspace_root,
        )
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self._statuses[run_dir.name] = WorkflowWorkerStatus(
            run_id=run_dir.name,
            state="running",
            pid=12345,
            returncode=None,
            workflow_id=manifest["workflow_id"],
            launch_id="derived-test-worker",
        )
        return result

    def get_status(self, run_id: str) -> WorkflowWorkerStatus | None:
        return self._statuses.get(run_id)


@pytest.mark.parametrize(
    ("mode", "indices", "expected_length"),
    [
        ("single", [1], 2),
        ("to", [0, 1], 2),
        ("from", [1, 2], 3),
        ("resume", [2], 3),
    ],
)
def test_derived_projection_fixes_each_mode_and_preserves_json_null(
    tmp_path: Path, mode: str, indices: list[int], expected_length: int
) -> None:
    run = _strict_run(tmp_path)
    identities = _add_checkpoints(run)
    store = ExecutionCheckpointStore.open_read_only(run.run_directory, _ped_binding(run))
    records = {
        identity.node_pointer: (
            store.get_checkpoint(identity, "PRE"),
            store.get_checkpoint(identity, "POST"),
        )
        for identity in identities
    }
    items = []
    for index in indices:
        items.append(
            {
                "identity": {
                    **asdict(identities[index]),
                    "iteration_vector": [],
                },
                "input": (
                    {"status": "planned", "source": "explicit", "present": True, "value": None}
                    if index == 1
                    else {"status": "planned", "source": "evaluation", "present": False}
                ),
                "action": "execute",
                "task_kind": "set",
            }
        )
    selected = identities[1]
    plan = {
        "mode": mode,
        "profile": {
            "profile_id": "derived-test",
            "revision": 1,
            "digest": "a" * 64,
            "definition_id": selected.definition_id,
            "definition_revision": selected.definition_revision,
        },
        "target": {
            "run_id": run.manifest["run_id"],
            "workflow_id": run.manifest["workflow_id"],
            "execution_id": run.manifest["run_id"],
            "selected": {
                **asdict(selected),
                "iteration_vector": [],
            },
        },
        "dynamic": False,
        "truncated": False,
        "unresolved": [],
        "items": items,
    }
    target = SimpleNamespace(
        run_id=run.manifest["run_id"],
        workflow_id=run.manifest["workflow_id"],
        execution_id=run.manifest["run_id"],
    )
    binding = SimpleNamespace(
        definition_id=selected.definition_id,
        definition_revision=selected.definition_revision,
        contract_sha256=run.manifest["contract_sha256"],
        binding_digest=run.manifest["binding_digest"],
        normalized_input_sha256=run.manifest["normalized_input_sha256"],
    )
    execution = prepare_derived_execution(
        plan=plan,
        inspector=_Inspector(identities, records),
        target=target,
        selected=selected,
        binding=binding,
    )
    definition = {
        "do": [
            {f"task{index}": {"set": {"result": index}, "export": {"as": "${ . }"}}}
            for index in range(3)
        ]
    }
    projected, replays = project_derived_definition(definition, execution, records)
    assert len(projected["do"]) == expected_length
    assert projected["do"][0]["task0"]["export"] == {"as": "${ . }"}
    if 1 in indices:
        assert projected["do"][1]["task1"]["input"] == {"from": "${null}"}
    else:
        assert projected["do"][1]["task1"]["input"] == {"from": '${{"upstream":0}}'}
    assert ("/do/0/task0" in replays) is (indices[0] > 0)


def test_output_pin_skip_requires_verified_r3a_state_evidence(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    identities = _add_checkpoints(run)
    identity = identities[0]
    store = ExecutionCheckpointStore.open_read_only(run.run_directory, _ped_binding(run))
    records = {
        item.node_pointer: (
            store.get_checkpoint(item, "PRE"),
            store.get_checkpoint(item, "POST"),
        )
        for item in identities
    }
    target = SimpleNamespace(
        run_id=run.manifest["run_id"],
        workflow_id=run.manifest["workflow_id"],
        execution_id=run.manifest["run_id"],
    )
    binding = SimpleNamespace(
        definition_id=identity.definition_id,
        definition_revision=identity.definition_revision,
        contract_sha256=run.manifest["contract_sha256"],
        binding_digest=run.manifest["binding_digest"],
        normalized_input_sha256=run.manifest["normalized_input_sha256"],
    )
    plan = {
        "mode": "single",
        "profile": {
            "profile_id": "derived-test",
            "revision": 1,
            "digest": "a" * 64,
            "definition_id": identity.definition_id,
            "definition_revision": identity.definition_revision,
        },
        "target": {
            "run_id": target.run_id,
            "workflow_id": target.workflow_id,
            "execution_id": target.execution_id,
            "selected": {**asdict(identity), "iteration_vector": []},
        },
        "dynamic": False,
        "truncated": False,
        "unresolved": [],
        "items": [
            {
                "identity": {**asdict(identity), "iteration_vector": []},
                "input": {"source": "evaluation", "present": False, "status": "planned"},
                "action": "skip_candidate",
                "task_kind": "call",
                "output": {"source": "PIN", "present": True, "value": {"result": 0}},
            }
        ],
    }
    with pytest.raises(DerivedExecutionError):
        prepare_derived_execution(
            plan=plan,
            inspector=_Inspector(identities, records),
            target=target,
            selected=identity,
            binding=binding,
        )
    plan["items"][0]["state_evidence"] = {
        "sufficient": True,
        "checkpoint_sha256": records[identity.node_pointer][1].checkpoint_sha256,
        "evidence_count": 0,
        "checks": {
            "output": {"status": "verified"},
            "origin": {"status": "verified"},
            "variables": {"status": "verified"},
            "control": {"status": "verified"},
            "side_effect": {"status": "not_required"},
        },
    }
    derived = prepare_derived_execution(
        plan=plan,
        inspector=_Inspector(identities, records),
        target=target,
        selected=identity,
        binding=binding,
    )
    assert derived["plan"]["items"][0]["state_evidence"]["sufficient"] is True


@pytest.mark.asyncio
async def test_derived_start_persists_plan_preserves_source_and_replays_idempotently(
    tmp_path: Path,
) -> None:
    run = _strict_run(tmp_path)
    identity = replace(_invocation(run), scope="do")
    source_store = ExecutionCheckpointStore.initialize_new_database(
        run.run_directory, _ped_binding(run)
    )
    input_value = None
    output_value = {"ok": True}
    terminal = {
        "scope_node_pointer": "/do",
        "task_index": None,
        "node_pointer": None,
        "scope_terminal": True,
    }
    source_store.append_pre(
        identity,
        effective_input=input_value,
        variables={"scope": {}, "context": None, "input": input_value, "phases": {}},
        input_origin="EXECUTED",
    )
    source_store.append_post(
        identity,
        effective_output=output_value,
        variables={
            "scope": {},
            "context": None,
            "input": input_value,
            "output": output_value,
            "phases": {},
        },
        control=VersionedControlPayload(1, _control(identity, terminal)),
        next_position=terminal,
        output_origin="EXECUTED",
    )
    _write_dbos(run, status="SUCCESS")
    StrictWorkflowRequestStore(run.state_root).update_state(run.manifest["run_id"], "succeeded")
    _profile(run, identity)
    source_before = {
        path.name: _logical_snapshot(path) for path in run.run_directory.glob("*.sqlite")
    }
    manager = _StrictWorkerManager(run.state_root, run.workspace)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    payload = {
        "workflow_id": run.manifest["workflow_id"],
        "run_id": run.manifest["run_id"],
        "client_request_id": "derived-request-0001",
        "profile_id": "derived-test",
        "profile_revision": 1,
        "mode": "single",
        "invocation": {**asdict(identity), "iteration_vector": []},
    }
    preview = WorkflowDebugService(run.state_root, (str(run.workspace),)).request(
        "preview", {key: value for key, value in payload.items() if key != "client_request_id"}
    )
    assert preview.get("unresolved") == [], preview.get("unresolved")[0].get("reason")

    first = await service.workflow_debug("start", payload)
    assert first.get("run_id") != run.manifest["run_id"], (first, preview)
    assert len(manager.start_calls) == 1, (first, preview)
    manifest = (
        StrictWorkflowSnapshotVerifier(run.state_root, (str(run.workspace),))
        .verify_reserved(first["run_id"])
        .manifest
    )
    assert manifest.derived_execution_sha256 is not None
    derived_path = run.state_root / first["run_id"] / "derived_execution.json"
    from codex_bridge.workflows.contracts import parse_strict_json, sha256_json

    fixed_plan = parse_strict_json(derived_path.read_bytes())
    assert sha256_json(fixed_plan) == manifest.derived_execution_sha256
    assert fixed_plan["source"]["run_id"] == run.manifest["run_id"]
    assert first["plan_digest"] == fixed_plan["plan_digest"]
    assert fixed_plan["plan"]["items"][0]["input"] == {
        "source": "PIN",
        "present": True,
        "value": None,
        "status": "planned",
    }
    assert (
        StrictWorkflowSnapshotVerifier(run.state_root, (str(run.workspace),))
        .verify_reserved(first["run_id"])
        .manifest.request_digest
        == manifest.request_digest
    )
    assert {
        path.name: _logical_snapshot(path) for path in run.run_directory.glob("*.sqlite")
    } == source_before

    replay = await service.workflow_debug("start", payload)
    assert replay["run_id"] == first["run_id"]
    assert len(manager.start_calls) == 1

    adapter = _verified_adapter(str(run.state_root), first["run_id"], [str(run.workspace)])
    result = _execute_verified_run(
        adapter,
        state_root=str(run.state_root),
        run_id=first["run_id"],
        allowed_roots=[str(run.workspace)],
    )
    assert result["status"] == "succeeded"
    assert result["result"]["partial"] is True
    assert result["result"]["output"] == output_value


@pytest.mark.asyncio
async def test_unresolved_resume_is_rejected_before_worker_dispatch(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    identity = replace(_invocation(run), scope="do")
    checkpoint_store = ExecutionCheckpointStore.initialize_new_database(
        run.run_directory, _ped_binding(run)
    )
    checkpoint_store.append_pre(
        identity,
        effective_input=None,
        variables={"scope": {}, "context": None, "input": None, "phases": {}},
        input_origin="EXECUTED",
    )
    _profile(run, identity)
    manager = FakeWorkerManager(run.state_root, run.workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    result = await service.workflow_debug(
        "start",
        {
            "workflow_id": run.manifest["workflow_id"],
            "run_id": run.manifest["run_id"],
            "client_request_id": "derived-resume-unresolved",
            "profile_id": "derived-test",
            "profile_revision": 1,
            "mode": "resume",
            "invocation": {**asdict(identity), "iteration_vector": []},
        },
    )
    assert result == {"error": "debug_plan_unresolved"}
    assert manager.start_calls == []
