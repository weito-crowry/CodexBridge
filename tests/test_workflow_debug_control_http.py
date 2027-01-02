from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from starlette.applications import Starlette

from codex_bridge.workflows import debug_runtime as debug_runtime_module
from codex_bridge.workflows.debug_control_api import create_workflow_debug_routes
from codex_bridge.workflows.debug_control_service import (
    DebugControlError,
    DebugRunContext,
    WorkflowDebugControlService,
)
from codex_bridge.workflows.debug_inspection import record_pre_inspection_snapshot
from codex_bridge.workflows.debug_session_store import (
    DebugSessionStore,
    InitialDebugBreakpoint,
)
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointRunBinding

_TOKEN = "r4-e1-debug-control-test-token"
_TARGET_WORKFLOW_ID = "22222222-2222-4222-8222-222222222222"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _binding() -> ExecutionCheckpointRunBinding:
    run_id = "run-" + "a" * 32
    return ExecutionCheckpointRunBinding(
        run_id=run_id,
        workflow_id=_TARGET_WORKFLOW_ID,
        execution_id=run_id,
        definition_id="33333333-3333-4333-8333-333333333333",
        definition_revision=4,
        source_sha256=_digest("source"),
        contract_sha256=_digest("contract"),
        binding_digest=_digest("binding"),
        normalized_input_sha256=_digest("input"),
    )


def _context(run_directory: Path, binding: ExecutionCheckpointRunBinding) -> DebugRunContext:
    return DebugRunContext(
        run_id=binding.run_id,
        execution_id=binding.execution_id,
        run_directory=run_directory,
        binding=binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
    )


def _service_for(context: DebugRunContext) -> WorkflowDebugControlService:
    def resolve(run_id: str, execution_id: str | None) -> DebugRunContext:
        if run_id != context.run_id or (
            execution_id is not None and execution_id != context.execution_id
        ):
            raise DebugControlError("debug_not_found")
        return context

    return WorkflowDebugControlService(resolve)


def _app(service: WorkflowDebugControlService) -> Starlette:
    return Starlette(
        routes=create_workflow_debug_routes(
            service,
            token=_TOKEN,
            ui_port=18001,
            authorize=lambda request, token: (
                request.headers.get("authorization") == f"Bearer {token}"
            ),
        )
    )


def _headers() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


def _create_paused_run(tmp_path: Path) -> tuple[WorkflowDebugControlService, str, int]:
    binding = _binding()
    run_directory = tmp_path / binding.run_id
    run_directory.mkdir()
    store = DebugSessionStore.initialize_new_database(
        run_directory,
        binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
        initial_breakpoints=(InitialDebugBreakpoint("/do/0/agent"),),
    )
    payload: dict[str, Any] = {
        "task_identity": "do[0].agent",
        "operation": "call",
        "node_pointer": "/do/0/agent",
        "iteration_vector": [],
        "ordinal": 1,
        "scope": "do",
        "control_version": 1,
        "effective_input": {"value": 2},
        "variables": {
            "scope": {"count": 3},
            "context": {"prior": "kept"},
            "input": {"value": 2},
            "phases": {"operation": {"count": 3}},
        },
        "control": {"state": "before_action", "scope": "do", "node_pointer": "/do/0/agent"},
    }
    invocation = debug_runtime_module._node_invocation_identity(binding, payload)
    plan = store.prepare_boundary_visit(invocation)
    assert plan.should_pause and plan.capture_snapshot
    record_pre_inspection_snapshot(
        run_directory,
        binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
        visit_key=plan.visit_key,
        identity_sha256=plan.identity_sha256,
        session_revision=plan.recorded_revision,
        invocation=invocation,
        payload=payload,
    )
    visit = store.record_boundary_visit(invocation, expected_revision=plan.expected_revision)
    assert visit.should_pause
    return _service_for(_context(run_directory, binding)), visit.visit_key, visit.session_revision


@pytest.mark.asyncio
async def test_http_breakpoint_cas_and_rejects_client_target_and_wrong_run(tmp_path: Path) -> None:
    binding = _binding()
    run_directory = tmp_path / binding.run_id
    run_directory.mkdir()
    DebugSessionStore.initialize_new_database(
        run_directory,
        binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
    )
    app = _app(_service_for(_context(run_directory, binding)))
    path = f"/ui-api/control/workflow-runs/{binding.run_id}/debug"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
        base_url="http://localhost:18001",
    ) as client:
        initial = await client.get(path, headers=_headers())
        wrong_run = await client.get(
            "/ui-api/control/workflow-runs/run-" + "b" * 32 + "/debug",
            headers=_headers(),
        )
        add = await client.post(
            path + "/breakpoints",
            headers=_headers(),
            json={"node_pointer": "/do/0/agent", "expected_revision": 0},
        )
        stale_update = await client.patch(
            path + "/breakpoints/" + add.json()["breakpoint_id"],
            headers=_headers(),
            json={"enabled": False, "expected_revision": 0},
        )
        disabled = await client.patch(
            path + "/breakpoints/" + add.json()["breakpoint_id"],
            headers=_headers(),
            json={"enabled": False, "expected_revision": 1},
        )
        removed = await client.request(
            "DELETE",
            path + "/breakpoints/" + add.json()["breakpoint_id"],
            headers=_headers(),
            json={"expected_revision": 2},
        )
        client_target = await client.post(
            path + "/breakpoints",
            headers=_headers(),
            json={
                "node_pointer": "/do/1/agent",
                "expected_revision": 3,
                "target_workflow_id": "forged-target",
            },
        )

    assert initial.status_code == 200
    assert initial.json()["state"] == "ACTIVE"
    assert initial.json()["revision"] == 0
    assert wrong_run.status_code == 404
    assert wrong_run.json() == {"error": "debug_not_found"}
    assert add.status_code == 200
    assert add.json()["revision"] == 1
    assert stale_update.status_code == 409
    assert stale_update.json() == {"error": "debug_revision_conflict"}
    assert disabled.status_code == 200
    assert disabled.json()["revision"] == 2
    assert disabled.json()["enabled"] is False
    assert removed.status_code == 200
    assert removed.json()["revision"] == 3
    assert removed.json()["changed"] is True
    assert client_target.status_code == 400
    assert client_target.json() == {"error": "debug_invalid"}


@pytest.mark.asyncio
@pytest.mark.parametrize("command_kind", ["STEP", "CONTINUE"])
async def test_http_inspect_preview_and_permission_retry_keep_recorded_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_kind: str,
) -> None:
    service, visit_key, revision = _create_paused_run(tmp_path)
    binding = _binding()
    path = f"/ui-api/control/workflow-runs/{binding.run_id}/debug"
    app = _app(service)
    sent: list[tuple[str, str]] = []

    def failed_send(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("private transport detail")

    monkeypatch.setattr(debug_runtime_module.DBOS, "send", failed_send)
    command = {
        "command": command_kind,
        "visit_key": visit_key,
        "expected_revision": revision,
        "idempotency_key": "client-retry-key-001",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
        base_url="http://localhost:18001",
    ) as client:
        inspection = await client.post(
            path + "/inspect",
            headers=_headers(),
            json={"visit_key": visit_key, "expected_revision": revision},
        )
        preview = await client.post(
            path + "/preview",
            headers=_headers(),
            json={"visit_key": visit_key, "expected_revision": revision, "expression": ".value"},
        )
        syntax_error = await client.post(
            path + "/preview",
            headers=_headers(),
            json={"visit_key": visit_key, "expected_revision": revision, "expression": "["},
        )
        stale_visit = await client.post(
            path + "/inspect",
            headers=_headers(),
            json={"visit_key": "0" * 64, "expected_revision": revision},
        )
        stale_revision = await client.post(
            path + "/inspect",
            headers=_headers(),
            json={"visit_key": visit_key, "expected_revision": revision - 1},
        )
        wrong_command_visit = await client.post(
            path + "/commands",
            headers=_headers(),
            json={
                **command,
                "visit_key": "0" * 64,
                "idempotency_key": "wrong-visit-key-001",
            },
        )
        send_failed = await client.post(path + "/commands", headers=_headers(), json=command)
        pending = await client.get(path, headers=_headers())
        monkeypatch.setattr(
            debug_runtime_module.DBOS,
            "send",
            lambda target, _payload, *, topic, idempotency_key: sent.append(
                (target, idempotency_key)
            ),
        )
        retried = await client.post(path + "/commands", headers=_headers(), json=command)
        duplicate = await client.post(path + "/commands", headers=_headers(), json=command)

    assert inspection.status_code == 200
    assert inspection.json()["available"] is True
    assert inspection.json()["data"]["effective_input"] == {"value": 2}
    assert preview.status_code == 200
    assert preview.json()["status"] == "ok"
    assert preview.json()["outputs"] == [2]
    assert syntax_error.status_code == 200
    assert syntax_error.json() == {
        "status": "error",
        "error_code": "syntax_error",
        "outputs": [],
        "input_binding": "effective_input",
        "variables_binding": "variables.phases.operation",
    }
    assert stale_visit.status_code == 409
    assert stale_visit.json() == {"error": "debug_preview_stale"}
    assert stale_revision.status_code == 409
    assert stale_revision.json() == {"error": "debug_preview_stale"}
    assert wrong_command_visit.status_code == 404
    assert wrong_command_visit.json() == {"error": "debug_not_found"}
    assert send_failed.status_code == 503
    assert "private transport detail" not in send_failed.text
    assert send_failed.json() == {
        "error": "debug_send_failed",
        "command_state": "PERMIT_RECORDED",
        "recorded_revision": revision + 1,
        "retryable_with_same_idempotency_key": True,
    }
    assert pending.json()["state"] == "PERMIT_RECORDED"
    assert retried.status_code == 200
    assert retried.json()["command_state"] == "PERMIT_RECORDED"
    assert retried.json()["send_status"] == "accepted"
    assert "resumed" not in retried.json()
    assert duplicate.status_code == 200
    assert len(sent) == 2
    assert all(target == _TARGET_WORKFLOW_ID for target, _key in sent)


@pytest.mark.asyncio
async def test_http_resolves_store_target_from_run_binding(tmp_path: Path) -> None:
    binding = _binding()
    run_directory = tmp_path / binding.run_id
    run_directory.mkdir()
    DebugSessionStore.initialize_new_database(
        run_directory,
        binding,
        target_workflow_id=_TARGET_WORKFLOW_ID,
    )
    context = _context(run_directory, binding)
    wrong_target_context = DebugRunContext(
        run_id=context.run_id,
        execution_id=context.execution_id,
        run_directory=context.run_directory,
        binding=context.binding,
        target_workflow_id="55555555-5555-4555-8555-555555555555",
    )
    app = _app(_service_for(wrong_target_context))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
        base_url="http://localhost:18001",
    ) as client:
        response = await client.get(
            f"/ui-api/control/workflow-runs/{binding.run_id}/debug", headers=_headers()
        )

    assert response.status_code == 409
    assert response.json() == {"error": "debug_binding_mismatch"}


def test_service_resolves_child_execution_only_from_verified_d6_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from codex_bridge.workflows import checkpoint_readers, d6_child_ledger_v2
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.d6_reservation import D6ReservedRootV1
    from codex_bridge.workflows.service import WorkflowService

    root_run_id = "run-" + "c" * 32
    child_execution_id = "run-" + "d" * 32
    root_workflow_id = "66666666-6666-4666-8666-666666666666"
    child_workflow_id = "77777777-7777-4777-8777-777777777777"
    state_root = tmp_path / "state"
    root_directory = state_root / root_run_id
    child_directory = root_directory / "children" / child_execution_id
    child_directory.mkdir(parents=True)
    root_binding = _binding()
    root_binding = ExecutionCheckpointRunBinding(
        run_id=root_run_id,
        workflow_id=root_workflow_id,
        execution_id=root_run_id,
        definition_id=root_binding.definition_id,
        definition_revision=root_binding.definition_revision,
        source_sha256=root_binding.source_sha256,
        contract_sha256=root_binding.contract_sha256,
        binding_digest=root_binding.binding_digest,
        normalized_input_sha256=root_binding.normalized_input_sha256,
    )
    child_binding = ExecutionCheckpointRunBinding(
        run_id=root_run_id,
        workflow_id=child_workflow_id,
        execution_id=child_execution_id,
        definition_id="88888888-8888-4888-8888-888888888888",
        definition_revision=6,
        source_sha256=_digest("child-source"),
        contract_sha256=_digest("child-contract"),
        binding_digest=_digest("child-binding"),
        normalized_input_sha256=_digest("child-input"),
    )
    ledger_child = SimpleNamespace(
        child_execution_id=child_execution_id,
        child_workflow_id=child_workflow_id,
        root_run_id=root_run_id,
        root_workflow_id=root_workflow_id,
    )
    root_manifest = SimpleNamespace(run_id=root_run_id, workflow_id=root_workflow_id)
    root_context = SimpleNamespace(manifest=root_manifest)
    verified = D6ReservedRootV1(
        reservation=SimpleNamespace(),
        context=root_context,
        snapshot=SimpleNamespace(),
        run_directory=root_directory,
        replayed=False,
    )
    ledger_queries: list[str] = []

    class FakeChildLedger:
        def __init__(self, run_directory: Path, context: object) -> None:
            assert run_directory == root_directory
            assert context is root_context

        def find_child_by_execution_id(self, execution_id: str):
            ledger_queries.append(execution_id)
            return ledger_child if execution_id == child_execution_id else None

    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda _root, _run: (
            SimpleNamespace(
                run_id=root_run_id,
                workflow_id=root_workflow_id,
                request_digest=_digest("request"),
            ),
            2,
        ),
    )
    monkeypatch.setattr(checkpoint_readers, "read_checkpoint_manifest", lambda *_args: b"manifest")
    monkeypatch.setattr(
        checkpoint_readers,
        "verify_checkpoint_run",
        lambda *_args, **_kwargs: verified,
    )
    monkeypatch.setattr(
        checkpoint_readers,
        "checkpoint_binding",
        lambda _manifest, child=None: root_binding if child is None else child_binding,
    )
    monkeypatch.setattr(d6_child_ledger_v2, "ChildInvocationLedgerV2", FakeChildLedger)

    service = object.__new__(WorkflowService)
    service._state_root = state_root
    service._worker_manager = SimpleNamespace(allowed_roots=())
    context = service._resolve_debug_run(root_run_id, child_execution_id)

    assert context.run_id == root_run_id
    assert context.execution_id == child_execution_id
    assert context.run_directory == child_directory
    assert context.binding == child_binding
    assert context.target_workflow_id == child_workflow_id
    assert ledger_queries == [child_execution_id]
