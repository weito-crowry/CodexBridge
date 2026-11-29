from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import threading
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx2 as httpx
import psutil
import pytest
import yaml

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.contracts import compile_contract
from codex_bridge.workflows.interpreter import validate_workflow
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.startup_diagnostics import (
    WorkflowStartupDiagnostic,
    startup_diagnostic_scope,
)
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from codex_bridge.workflows.task_tree import StrictTaskTreeKind, classify_task_tree
from tests.test_workflow_d2_i3_codex_provider import _APIState, _FakeHTTPServer, _Handler
from tests.test_workflow_d2_i4b_runtime import _reserved_agent_run
from tests.test_workflows_api import FakeBridge

_ASSET_ROOT = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d2-i6b-agent-acceptance"
)
_CONTROL_TOKEN = "d2-i6a-isolated-loopback-control-token"
_MODEL_CATALOG = {"models": [{"model": "model-a", "reasoning_efforts": [{"id": "high"}]}]}


def test_saved_agent_acceptance_definition_is_strict_and_has_four_static_agent_nodes() -> None:
    source_yaml = (_ASSET_ROOT / "definition.yaml").read_text(encoding="utf-8")
    contract: Any = json.loads((_ASSET_ROOT / "contract.json").read_text(encoding="utf-8"))
    input_example: Any = json.loads(
        (_ASSET_ROOT / "input.example.json").read_text(encoding="utf-8")
    )

    definition = yaml.safe_load(source_yaml)
    strict_contract = compile_contract(contract)
    validate_workflow(definition, strict_contract=strict_contract, max_live_codex_jobs=1)

    classified = classify_task_tree(definition, strict_contract=True)
    operations = {
        call.task_spec.get("with", {}).get("operation", "invoke") for call in classified.agent_calls
    }

    assert isinstance(input_example, dict)
    assert classified.kind is StrictTaskTreeKind.STRICT_AGENT
    assert len(classified.agent_calls) >= 4
    assert operations >= {"invoke", "observe", "wait"}


class _I6APIState(_APIState):
    def __init__(self) -> None:
        super().__init__()
        self.capabilities_body = _MODEL_CATALOG
        self.post_specs: list[dict[str, Any]] = []
        self.active_spec: dict[str, Any] | None = None
        self.post_count = 0
        self.status_count = 0
        self.lock = threading.Lock()
        self.post_entered: threading.Event | None = None
        self.post_release: threading.Event | None = None
        self.status_entered: threading.Event | None = None
        self.status_release: threading.Event | None = None
        self._post_barrier_used = False
        self._status_barrier_used = False


class _I6Handler(_Handler):
    @property
    def state(self) -> _I6APIState:
        return self.server.state  # type: ignore[attr-defined, no-any-return]

    def _record_request(self) -> tuple[str, bytes]:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        with self.state.lock:
            self.state.requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": body,
                }
            )
            if self.command == "POST":
                self.state.post_count += 1
                self.state.status_count = 0
                if self.state.post_specs:
                    self.state.active_spec = self.state.post_specs.pop(0)
            parsed = urlsplit(self.path)
            if self.command == "GET" and parsed.path.endswith("/status"):
                self.state.status_count += 1
        return urlsplit(self.path).path, body

    def _dispatch(self) -> None:
        path, _body = self._record_request()
        state = self.state
        if path == "/healthz":
            self._json(200, {"status": "ok"})
            return
        if path == "/ui-api/status":
            self._json(200, {"app_server": "ready"})
            return
        if path == "/ui-api/control/capabilities":
            self._json(state.capabilities_status, state.capabilities_body)
            return
        if self.command == "POST" and path == "/ui-api/control/threads":
            spec = state.active_spec
            if spec is None:
                self._json(500, {"error": "missing_fake_response"})
                return
            response = spec["receipt"]
            if state.post_entered is not None and not state._post_barrier_used:
                state._post_barrier_used = True
                state.post_entered.set()
                if state.post_release is None or not state.post_release.wait(60):
                    self._json(504, {"error": "fake_post_barrier_timeout"})
                    return
            self._json(201, response)
            return
        if self.command == "POST" and path.endswith("/turns"):
            spec = state.active_spec
            if spec is None:
                self._json(500, {"error": "missing_fake_response"})
                return
            if state.post_entered is not None and not state._post_barrier_used:
                state._post_barrier_used = True
                state.post_entered.set()
                if state.post_release is None or not state.post_release.wait(60):
                    self._json(504, {"error": "fake_post_barrier_timeout"})
                    return
            self._json(201, spec["receipt"])
            return
        if self.command == "GET" and path.endswith("/status"):
            spec = state.active_spec
            if spec is None:
                self._json(500, {"error": "missing_fake_response"})
                return
            statuses = spec["statuses"]
            index = min(state.status_count - 1, len(statuses) - 1)
            status = statuses[index]
            if state.status_entered is not None and not state._status_barrier_used:
                state._status_barrier_used = True
                state.status_entered.set()
                if state.status_release is None or not state.status_release.wait(60):
                    self._json(504, {"error": "fake_status_barrier_timeout"})
                    return
            self._json(
                200,
                {
                    "thread_id": spec["receipt"]["thread_id"],
                    "turn_id": spec["receipt"]["turn_id"],
                    "state": status,
                },
            )
            return
        if self.command == "GET" and path.endswith("/turns"):
            spec = state.active_spec
            self._json(200, spec["turns"] if spec is not None else {})
            return
        if self.command == "GET" and path.endswith("/items"):
            spec = state.active_spec
            self._json(200, spec["items"] if spec is not None else {})
            return
        self._json(404, {"error": "not_found"})


def _agent_response_spec(
    thread_id: str,
    turn_id: str,
    final_text: str,
    *,
    initial_state: str = "completed",
    statuses: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "receipt": {"thread_id": thread_id, "turn_id": turn_id, "state": initial_state},
        "statuses": statuses or ["completed"],
        "turns": {
            "thread_id": thread_id,
            "turns": [{"id": turn_id, "status": "completed"}],
            "next_cursor": None,
            "truncated": False,
        },
        "items": {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "items": [
                {
                    "turn_id": turn_id,
                    "item": {
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "text": final_text,
                    },
                }
            ],
            "next_cursor": None,
            "truncated": False,
        },
    }


def _fake_server(state: _I6APIState) -> _FakeHTTPServer:
    server = _FakeHTTPServer(("127.0.0.1", 0), _I6Handler)
    server.state = state  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _readonly_invocation_rows(run_dir: Path) -> list[dict[str, Any]]:
    database = run_dir / "agent_invocations.sqlite"
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            "SELECT invocation_id,operation,client_request_id,dispatch_state,"
            "dispatch_receipt_json,result_json FROM invocations ORDER BY created_ms"
        ).fetchall()
        return [
            {
                "invocation_id": row[0],
                "operation": row[1],
                "client_request_id": row[2],
                "dispatch_state": row[3],
                "dispatch_receipt_json": row[4],
                "result_json": row[5],
            }
            for row in rows
        ]
    finally:
        connection.close()


def _process_identity(manager: WorkflowWorkerManager, run_id: str) -> tuple[float, tuple[str, ...]]:
    record = manager._records[run_id]
    assert record.process is not None
    process = psutil.Process(record.process.pid)
    creation_time = process.create_time()
    command_line = tuple(process.cmdline())
    joined = " ".join(command_line).casefold()
    assert "codex_bridge.workflows.worker_entry" in joined
    assert str(record.run_dir.resolve()).casefold() in joined
    assert "--mode" in joined and record.mode in joined
    return creation_time, command_line


def _assert_same_process_identity(
    manager: WorkflowWorkerManager,
    run_id: str,
    expected: tuple[float, tuple[str, ...]],
) -> None:
    record = manager._records[run_id]
    assert record.process is not None
    process = psutil.Process(record.process.pid)
    assert process.is_running()
    assert process.create_time() == expected[0]
    assert tuple(process.cmdline()) == expected[1]


@pytest.mark.asyncio
async def test_acceptance_assets_validate_register_and_run_through_real_worker_process(
    tmp_path: Path,
) -> None:
    source_yaml = (_ASSET_ROOT / "definition.yaml").read_text(encoding="utf-8")
    contract: Any = json.loads((_ASSET_ROOT / "contract.json").read_text(encoding="utf-8"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_root = tmp_path / "state"
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definition_store = StrictWorkflowDefinitionStore(state_root)
    definition_store.initialize_new_database()
    definitions = StrictWorkflowDefinitionRepository(state_root)
    fake_state = _I6APIState()
    fake_state.post_specs = [
        _agent_response_spec("thread_i6a_sync", "turn_i6a_sync", '{"category":"utility"}'),
        _agent_response_spec(
            "thread_i6a_async",
            "turn_i6a_async",
            "done",
            initial_state="in_progress",
            statuses=["in_progress", "completed"],
        ),
        _agent_response_spec("thread_i6a_external", "turn_i6a_continue", "continued"),
    ]
    fake_server = _fake_server(fake_state)
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()),),
        control_token=_CONTROL_TOKEN,
        python_executable=sys.executable,
        frozen=False,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=fake_server.server_address[1],
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    settings = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),), environ={}, config_data={}
    )
    settings = replace(settings, ui_port=18001, control_token=_CONTROL_TOKEN)
    app = create_ui_app(
        FakeBridge(),
        ActivityStore(),
        settings,
        workflow_service=service,
        workflow_definitions=definitions,
    )
    headers = {"authorization": f"Bearer {_CONTROL_TOKEN}"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1",
        ) as client:
            validation = await client.post(
                "/ui-api/control/workflow-definitions/validate",
                headers=headers,
                json={
                    "source_yaml": source_yaml,
                    "max_live_codex_jobs": 1,
                    "contract": contract,
                },
            )
            assert validation.status_code == 200, validation.text
            assert validation.json()["valid"] is True
            created = await client.post(
                "/ui-api/control/workflow-definitions",
                headers=headers,
                json={
                    "mutation_request_id": "d2-i6a-definition-create-0001",
                    "source_yaml": source_yaml,
                    "max_live_codex_jobs": 1,
                    "contract": contract,
                },
            )
            assert created.status_code == 201, created.text
            registered = created.json()
            run = await client.post(
                f"/ui-api/control/workflow-definitions/{registered['definition_id']}/runs",
                headers=headers,
                json={
                    "client_request_id": "d2-i6a-acceptance-run-0001",
                    "revision": registered["revision"],
                    "workspace_root": str(workspace.resolve()),
                    "input": {
                        "topic": "A short, harmless classification example",
                        "model": "model-a",
                        "reasoning_effort": "high",
                        "continue_thread_id": "thread_i6a_external",
                    },
                },
            )
            assert run.status_code == 202, run.text
            workflow_id = run.json()["workflow_id"]
            managed = next(
                record for record in manager._records.values() if record.workflow_id == workflow_id
            )
            assert managed.exit_task is not None
            await asyncio.wait_for(asyncio.shield(managed.exit_task), timeout=90)

            status = await client.get(f"/ui-api/control/workflows/{workflow_id}", headers=headers)
            result = await client.get(
                f"/ui-api/control/workflows/{workflow_id}/result", headers=headers
            )
            assert status.status_code == 200, status.text
            assert status.json()["status"] == "succeeded", status.text
            assert result.status_code == 200, result.text
            assert result.json()["result"] == {"accepted": True}
            run_dir = managed.run_dir
            ledger_path = run_dir / "agent_invocations.sqlite"
            before_read = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
            prefix = f"/ui-api/control/workflows/{workflow_id}/agent-invocations"
            listed = await client.get(prefix, headers=headers)
            assert listed.status_code == 200, listed.text
            invocations = listed.json()["invocations"]
            assert Counter(item["operation"] for item in invocations) == {
                "invoke": 3,
                "observe": 1,
                "wait": 1,
            }
            assert all(item["usage"] is None for item in invocations)
            invocation_id = invocations[0]["invocation_id"]
            detail = await client.get(f"{prefix}/{invocation_id}", headers=headers)
            assert detail.status_code == 200, detail.text
            assert detail.json()["usage"] is None
            after_read = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
            assert before_read == after_read
            assert "Classify the short text" not in listed.text
            assert "Classify the short text" not in detail.text

        posts = [request for request in fake_state.requests if request["method"] == "POST"]
        assert fake_state.post_count == len(posts) == 3
        continue_post = next(request for request in posts if request["path"].endswith("/turns"))
        assert continue_post["path"] == ("/ui-api/control/threads/thread_i6a_external/turns")
        create_posts = [request for request in posts if request["path"].endswith("/threads")]
        assert len(create_posts) == 2
        topic = "A short, harmless classification example"
        for request in create_posts:
            payload = json.loads(request["body"])
            assert payload["sandbox_mode"] == "inherit"
            assert payload["confirm_full_access"] is False
            assert topic in payload["prompt"]
        assert "Text: " + topic in json.loads(create_posts[0]["body"])["prompt"]
        assert "Context: " + topic in json.loads(create_posts[1]["body"])["prompt"]
        assert "Context: " + topic in json.loads(continue_post["body"])["prompt"]
        assert list(workspace.iterdir()) == []
        assert manager._enable_isolated_strict_codex_jobs is False
    finally:
        await manager.shutdown()
        fake_server.shutdown()
        fake_server.server_close()


def _recovery_task() -> dict[str, Any]:
    return {
        "invoke": {
            "call": "codexbridge-agent",
            "with": {
                "provider": "codex",
                "target": "default",
                "session": {"mode": "new"},
                "prompt": "Reply with the single word done.",
                "response": {"format": "text"},
                "wait": True,
            },
        }
    }


async def _start_recovery_worker(
    manager: WorkflowWorkerManager,
    run_dir: Path,
    workspace: Path,
    port: int,
    mode: Literal["start", "recover"],
    workflow_id: str,
) -> Any:
    diagnostic = WorkflowStartupDiagnostic(workflow_id, run_dir.name, run_dir)
    with startup_diagnostic_scope(diagnostic):
        return await manager.start_worker(
            run_dir,
            mode=mode,
            workspace_root=workspace,
            max_live_codex_jobs=1,
            strict_runtime=True,
            codex_bridge_port=port,
        )


@pytest.mark.asyncio
async def test_process_kill_after_receipt_recovers_same_handle_without_second_post(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.manager import WorkflowWorkerManager
    from codex_bridge.workflows.service import WorkflowService

    state = _I6APIState()
    state.post_specs = [
        _agent_response_spec(
            "thread_i6a_receipt", "turn_i6a_receipt", "done", initial_state="in_progress"
        )
    ]
    state.status_entered = threading.Event()
    state.status_release = threading.Event()
    server = _fake_server(state)
    _adapter, run_dir, allowed_roots, _context = _reserved_agent_run(
        tmp_path, [_recovery_task()], port=server.server_address[1]
    )
    workflow_id = str(_adapter.checkpoint_identity["workflow_id"])
    workspace = Path(allowed_roots[0])
    manager = WorkflowWorkerManager(
        state_root=run_dir.parent,
        allowed_roots=allowed_roots,
        control_token=_CONTROL_TOKEN,
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=server.server_address[1],
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    try:
        started = await _start_recovery_worker(
            manager, run_dir, workspace, server.server_address[1], "start", workflow_id
        )
        assert await asyncio.to_thread(state.status_entered.wait, 60)
        rows = _readonly_invocation_rows(run_dir)
        assert len(rows) == 1
        row = rows[0]
        assert row["dispatch_state"] == "ACCEPTED"
        assert row["dispatch_receipt_json"] is not None
        assert row["result_json"] is None
        receipt = json.loads(row["dispatch_receipt_json"])
        assert receipt["handle"] == {
            "thread_id": "thread_i6a_receipt",
            "turn_id": "turn_i6a_receipt",
        }
        identity = _process_identity(manager, started.run_id)
        _assert_same_process_identity(manager, started.run_id, identity)
        record = manager._records[started.run_id]
        assert record.process is not None and record.process.pid == started.pid
        record.process.kill()
        assert record.exit_task is not None
        await asyncio.wait_for(asyncio.shield(record.exit_task), timeout=20)
        state.status_release.set()

        recovered = await _start_recovery_worker(
            manager, run_dir, workspace, server.server_address[1], "recover", workflow_id
        )
        await recovered.wait(60)
        after = _readonly_invocation_rows(run_dir)
        assert len(after) == 1
        assert after[0]["dispatch_state"] == "ACCEPTED"
        assert after[0]["dispatch_receipt_json"] == row["dispatch_receipt_json"]
        logical_result = json.loads(after[0]["result_json"])
        assert logical_result["handle"] == receipt["handle"]
        assert logical_result["status"] == "SUCCEEDED"
        assert state.post_count == 1
        assert (await service.get_workflow(workflow_id)).status == "succeeded"
        result = await service.get_result(workflow_id)
        assert result.result is not None
        assert result.result["result"] == {}
        assert (await manager.shutdown()).ownership_complete is True
    finally:
        state.status_release.set()
        if manager._accepting:
            await manager.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_process_kill_after_maybe_sent_claim_recovers_unknown_without_repost(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.manager import WorkflowWorkerManager
    from codex_bridge.workflows.service import WorkflowService

    state = _I6APIState()
    state.post_specs = [
        _agent_response_spec(
            "thread_i6a_maybe", "turn_i6a_maybe", "done", initial_state="in_progress"
        )
    ]
    state.post_entered = threading.Event()
    state.post_release = threading.Event()
    server = _fake_server(state)
    _adapter, run_dir, allowed_roots, _context = _reserved_agent_run(
        tmp_path, [_recovery_task()], port=server.server_address[1]
    )
    workflow_id = str(_adapter.checkpoint_identity["workflow_id"])
    workspace = Path(allowed_roots[0])
    manager = WorkflowWorkerManager(
        state_root=run_dir.parent,
        allowed_roots=allowed_roots,
        control_token=_CONTROL_TOKEN,
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=server.server_address[1],
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    try:
        started = await _start_recovery_worker(
            manager, run_dir, workspace, server.server_address[1], "start", workflow_id
        )
        assert await asyncio.to_thread(state.post_entered.wait, 60)
        rows = _readonly_invocation_rows(run_dir)
        assert len(rows) == 1
        row = rows[0]
        assert row["dispatch_state"] == "MAYBE_SENT"
        assert row["dispatch_receipt_json"] is None
        assert row["result_json"] is None
        identity = _process_identity(manager, started.run_id)
        _assert_same_process_identity(manager, started.run_id, identity)
        record = manager._records[started.run_id]
        assert record.process is not None and record.process.pid == started.pid
        record.process.kill()
        assert record.exit_task is not None
        await asyncio.wait_for(asyncio.shield(record.exit_task), timeout=20)
        state.post_release.set()

        recovered = await _start_recovery_worker(
            manager, run_dir, workspace, server.server_address[1], "recover", workflow_id
        )
        await recovered.wait(60)
        after = _readonly_invocation_rows(run_dir)
        assert len(after) == 1
        logical_result = json.loads(after[0]["result_json"])
        assert after[0]["dispatch_state"] == "MAYBE_SENT"
        assert after[0]["dispatch_receipt_json"] is None
        assert logical_result["status"] == "UNKNOWN"
        assert logical_result["handle"] is None
        assert logical_result["error"]["code"] == "dispatch_uncertain"
        assert state.post_count == 1
        assert (await service.get_workflow(workflow_id)).status == "succeeded"
        result = await service.get_result(workflow_id)
        assert result.result is not None
        assert result.result["result"] == {}
        shutdown = await manager.shutdown()
        assert shutdown.ownership_complete is False
        assert shutdown.owned_turns == frozenset()
    finally:
        state.post_release.set()
        if manager._accepting:
            await manager.shutdown()
        server.shutdown()
        server.server_close()
