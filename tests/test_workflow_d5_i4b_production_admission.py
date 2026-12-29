from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
import yaml
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication
from starlette.applications import Starlette

from codex_bridge.console.workflow_execution_v2_widget import WorkflowExecutionV2Widget
from codex_bridge.console.workflow_graph_widget import WorkflowExecutionGraphWidget
from codex_bridge.ui_api import _authorized_control_request
from codex_bridge.workflows.api import create_workflow_routes
from codex_bridge.workflows.contracts import DRAFT_2020_12
from codex_bridge.workflows.definition_api import create_workflow_definition_routes
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import (
    WorkflowRequestConflict,
    WorkflowService,
    WorkflowServiceUnavailable,
)
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore


def _d5_pure_source_contract(name: str = "d5-i4b-pure-admission") -> tuple[str, dict[str, Any]]:
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": name,
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ [2, 4] }", "each": "item", "at": "index"},
                    "do": [
                        {"double": {"set": "${ $item * 2 }"}},
                        {
                            "continue-loop": {
                                "call": "codexbridge-loop-control",
                                "with": {"operation": "continue"},
                            }
                        },
                    ],
                    "export": {"as": "${ $context + {values: $output} }"},
                }
            }
        ],
        "output": {"as": "${ $context }"},
    }
    contract = {
        "contract_version": 1,
        "input_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"seed": {"type": "integer"}},
            "additionalProperties": False,
        },
        "output_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"values": {"type": "array", "items": {"type": "integer"}}},
            "required": ["values"],
            "additionalProperties": False,
        },
        "variables": [],
    }
    return yaml.safe_dump(definition, sort_keys=False, allow_unicode=True), contract


def _saved_d5_pure_definition(state_root: Path) -> Any:
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    source_yaml, contract = _d5_pure_source_contract()
    return store.create(
        mutation_request_id="d5-i4b-pure-definition-create-0001",
        source_yaml=source_yaml,
        max_live_codex_jobs=1,
        contract=contract,
    )


def _manager(
    state_root: Path,
    workspace: Path,
    *,
    enabled: bool,
    agent_enabled: bool = False,
) -> WorkflowWorkerManager:
    return WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace.resolve()),),
        control_token="test-control-token" if agent_enabled else None,
        python_executable=sys.executable,
        frozen=False,
        graceful_shutdown_seconds=0.5,
        enable_isolated_strict_runtime=enabled,
        enable_strict_agent=agent_enabled,
    )


@pytest.mark.asyncio
async def test_saved_d5_pure_run_uses_standard_admission_worker_dbos_and_result_reader(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    revision = _saved_d5_pure_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    arguments = {
        "repository": StrictWorkflowDefinitionRepository(state_root),
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "client_request_id": "d5-i4b-pure-request-0001",
        "input_data": {},
        "workspace_root": str(workspace.resolve()),
    }
    try:
        started = await service.start_saved_workflow(**arguments)
        current = started
        for _ in range(240):
            current = await service.get_workflow(started.workflow_id)
            if current.terminal:
                break
            await asyncio.sleep(0.25)

        assert current.status == "succeeded"
        assert current.worker_state == "completed"
        run_directory = state_root / started.run_id
        assert (run_directory / "dbos.sqlite").is_file()
        result = await service.get_result(started.workflow_id)
        assert result.result == {
            "workflow_id": started.workflow_id,
            "run_id": started.run_id,
            "status": "succeeded",
            "result": {"values": [4, 8]},
            "run_format_version": 2,
            "contract_version": 1,
            "contract_sha256": revision.contract_sha256,
            "binding_digest": revision.binding_digest,
        }
        listed = await service.list_workflows(limit=20)
        assert any(item.workflow_id == started.workflow_id for item in listed)

        token = "d5-execution-history-test-token"
        ui_app = Starlette(
            routes=[
                *create_workflow_routes(
                    service,
                    token=token,
                    ui_port=18001,
                    authorize=_authorized_control_request,
                    ready=lambda: True,
                ),
                *create_workflow_definition_routes(
                    arguments["repository"],
                    token=token,
                    ui_port=18001,
                    authorize=_authorized_control_request,
                ),
            ]
        )
        workflow_path = f"/ui-api/control/workflows/{started.workflow_id}"
        definition_path = f"/ui-api/control/workflow-definitions/{revision.definition_id}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui_app, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:18001",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            tasks = await client.get(f"{workflow_path}/tasks?projection_version=2")
            events = await client.get(
                f"{workflow_path}/task-events?projection_version=2&after_id=0"
            )
            graph = await client.get(f"{definition_path}/graph?revision=1")
            legacy_tasks = await client.get(f"{workflow_path}/tasks")
        payload = tasks.raise_for_status().json()
        assert payload["schema_version"] == 2
        assert payload["run_format_version"] == 2

        qt_app = QApplication.instance() or QApplication([])
        widget = WorkflowExecutionV2Widget()
        legacy = WorkflowExecutionGraphWidget()
        try:
            assert widget.set_snapshot(started.workflow_id, payload)
            snapshot = widget.snapshot
            assert snapshot is not None
            assert snapshot.run_id == started.run_id
            assert (snapshot.root_definition_id, snapshot.root_definition_revision) == (
                revision.definition_id,
                1,
            )
            assert snapshot.workflow_status == "succeeded"
            assert snapshot.execution_coverage == "partial"
            assert snapshot.diagnostic_coverage_reason == "journal_missing"
            assert sorted(
                item.iteration_vector
                for item in snapshot.occurrences
                if item.node_pointer == "/do/0/loop/do/0/double"
            ) == [(0,), (1,)]
            assert widget.set_root_graph(revision.definition_id, 1, graph.raise_for_status().json())
            assert "/do/0/loop" in widget.graph_widget.node_items
            assert widget.graph_widget.edge_items
            assert widget.occurrence_table.rowCount() > 0
            assert widget.event_cursor == 0
            page = widget.set_events(0, events.raise_for_status().json())
            assert page is not None and page.events
            assert widget.event_cursor == page.next_after_id == snapshot.latest_event_id
            legacy_payload = legacy_tasks.raise_for_status().json()
            assert legacy_payload["schema_version"] == 1
            assert legacy.set_snapshot(started.workflow_id, legacy_payload)
        finally:
            widget.deleteLater()
            legacy.deleteLater()
            qt_app.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
            qt_app.sendPostedEvents(legacy, QEvent.Type.DeferredDelete)

        replayed = await service.start_saved_workflow(**arguments)
        assert replayed.run_id == started.run_id
        assert replayed.workflow_id == started.workflow_id
        with pytest.raises(WorkflowRequestConflict):
            await service.start_saved_workflow(**{**arguments, "input_data": {"seed": 2}})
        print(
            "D5_I4B_PURE_EVIDENCE "
            f"workflow_id={started.workflow_id} run_id={started.run_id} "
            "entry=WorkflowService.start_saved_workflow>WorkflowWorkerManager>"
            "worker_entry>execute_strict_ows_workflow "
            f"status={current.status} result={result.result['result']} dbos_sqlite=true "
            "idempotent_replay=true request_digest_conflict=true"
        )
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_saved_d5_pure_admission_still_requires_existing_strict_runtime_flag(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    revision = _saved_d5_pure_definition(state_root)
    manager = _manager(state_root, workspace, enabled=False)
    service = WorkflowService(manager, codex_bridge_port=18001)

    try:
        with pytest.raises(WorkflowServiceUnavailable):
            await service.start_saved_workflow(
                repository=StrictWorkflowDefinitionRepository(state_root),
                definition_id=revision.definition_id,
                revision=revision.revision,
                client_request_id="d5-i4b-pure-disabled-0001",
                input_data={},
                workspace_root=str(workspace.resolve()),
            )
        assert not tuple(state_root.glob("run-*"))
    finally:
        await manager.shutdown()


def _d5_agent_source_contract(
    name: str = "d5-i4b-agent-admission",
) -> tuple[str, dict[str, Any]]:
    response_schema = {
        "type": "object",
        "properties": {
            "verdict": {"type": "string"},
            "attempt": {"type": "integer"},
            "issue": {"type": "string"},
        },
        "required": ["verdict", "attempt", "issue"],
        "additionalProperties": False,
    }
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": name,
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "issues": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ $input.items }", "each": "issue", "at": "index"},
                    "do": [
                        {
                            "review": {
                                "call": "codexbridge-agent",
                                "with": {
                                    "operation": "invoke",
                                    "provider": "codex",
                                    "target": "default",
                                    "session": {"mode": "new"},
                                    "prompt": (
                                        "issue={{issue}};attempt={{attempt}};input={{input_source}};"
                                        "context={{context_tenant}};root={{root}};previous={{previous}}"
                                    ),
                                    "bindings": {
                                        "issue": {"from": "${ $issue }", "format": "json"},
                                        "attempt": {"from": "${ 1 }", "format": "json"},
                                        "input_source": {
                                            "from": "${ $input.source }",
                                            "format": "json",
                                        },
                                        "context_tenant": {
                                            "from": "${ $context.tenant }",
                                            "format": "json",
                                        },
                                        "root": {"from": "${ 7 }", "format": "json"},
                                        "previous": {
                                            "from": '${ "PENDING" }',
                                            "format": "json",
                                        },
                                    },
                                    "options": {},
                                    "response": {"format": "json", "schema": response_schema},
                                    "wait": True,
                                },
                            }
                        },
                        {
                            "stop-loop": {
                                "call": "codexbridge-loop-control",
                                "with": {"operation": "break"},
                            }
                        },
                    ],
                }
            }
        ],
        "output": {"as": "${ $context }"},
    }
    contract = {
        "contract_version": 1,
        "input_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "string"}},
                "source": {"type": "string"},
                "tenant": {"type": "string"},
            },
            "required": ["items", "source", "tenant"],
            "additionalProperties": False,
        },
        "output_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "additionalProperties": True,
        },
        "variables": [],
    }
    return yaml.safe_dump(definition, sort_keys=False, allow_unicode=True), contract


def _saved_d5_agent_definition(state_root: Path) -> Any:
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    source_yaml, contract = _d5_agent_source_contract()
    return store.create(
        mutation_request_id="d5-i4b-agent-definition-create-0001",
        source_yaml=source_yaml,
        max_live_codex_jobs=1,
        contract=contract,
    )


@pytest.mark.asyncio
async def test_saved_d5_agent_uses_standard_admission_worker_adapter_and_dbos_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from dbos import DBOS, SetWorkflowID

    from codex_bridge.workflows import manager as manager_module
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows import strict_executor
    from codex_bridge.workflows import worker as worker_module
    from codex_bridge.workflows.agent_contracts import ProviderRegistry
    from codex_bridge.workflows.agent_runtime import (
        canonical_agent_target_context,
        open_agent_ledger_for_manifest,
    )
    from codex_bridge.workflows.interpreter import OwsError
    from codex_bridge.workflows.strict_executor import execute_strict_ows_workflow
    from codex_bridge.workflows.worker import _dbos_config
    from tests.test_workflow_d5_i4a_agent_integration import _LoopFakeAgentProvider

    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    revision = _saved_d5_agent_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True, agent_enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    context = canonical_agent_target_context(18001, str(workspace.resolve()))
    provider = _LoopFakeAgentProvider(context)
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})

    def fake_runtime(**kwargs: Any) -> tuple[Any, Any, Any]:
        assert kwargs["port"] == 18001
        assert Path(kwargs["workspace_root"]).resolve() == workspace.resolve()
        return provider, registry, context

    monkeypatch.setattr(service_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(manager_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(worker_module, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setattr(strict_executor, "build_codex_agent_runtime", fake_runtime)
    monkeypatch.setenv(worker_module.CONTROL_TOKEN_ENV, "test-control-token")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")
    process_calls: list[dict[str, Any]] = []

    class FakeWorkerProcess:
        pid = 100_001
        returncode: int | None = None

        def __init__(self) -> None:
            self._finished = asyncio.Event()

        async def wait(self) -> int:
            await self._finished.wait()
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self._finished.set()

    async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> FakeWorkerProcess:
        process_calls.append({"command": command, **kwargs})
        return FakeWorkerProcess()

    async def inspect_starting_run(row: Any, **_kwargs: Any) -> Any:
        return service_module._RunInspection(
            "starting",
            "not_started",
            None,
            None,
            None,
            row.updated_at,
            max_live_codex_jobs=1,
            _strict_verified=True,
            _strict_candidate=True,
        )

    monkeypatch.setattr(service, "_wait_for_worker_start", inspect_starting_run)
    arguments = {
        "repository": StrictWorkflowDefinitionRepository(state_root),
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "client_request_id": "d5-i4b-agent-request-0001",
        "input_data": {
            "items": ["alpha", "ignored-after-break"],
            "source": "task-input",
            "tenant": "tenant-a",
        },
        "workspace_root": str(workspace.resolve()),
    }
    dbos_started = False
    try:
        with monkeypatch.context() as spawn_patch:
            spawn_patch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
            started = await service.start_saved_workflow(**arguments)
        assert started.status == "starting"

        run_dir = state_root / started.run_id
        config_paths = tuple(run_dir.glob("worker-config-*.json"))
        assert len(config_paths) == 1
        worker_config = json.loads(config_paths[0].read_text(encoding="utf-8"))
        assert worker_config["strict_runtime"] is True
        assert worker_config["execution_mode"] == "authorized_agent"
        assert worker_config["strict_agent_enabled"] is True
        assert worker_config["codex_bridge_port"] == 18001
        assert process_calls[0]["env"]["CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED"] == "1"
        assert process_calls[0]["env"][worker_module.CONTROL_TOKEN_ENV] == "test-control-token"
        worker_args = argparse.Namespace(
            strict_runtime_mode="isolated",
            allowed_root=[str(workspace.resolve())],
            workspace_root=workspace,
            codex_bridge_port=18001,
        )
        with pytest.raises(OwsError, match="strict workflow request binding is invalid"):
            worker_module._strict_worker_adapter(worker_args, run_dir)
        worker_args.strict_runtime_mode = "authorized_agent"
        verified_adapter = worker_module._strict_worker_adapter(worker_args, run_dir)
        assert verified_adapter._scope_plan is not None

        DBOS(config=_dbos_config(run_dir / "dbos.sqlite"))
        DBOS.launch()
        dbos_started = True
        with SetWorkflowID(started.workflow_id):
            handle = DBOS.start_workflow(
                execute_strict_ows_workflow,
                started.run_id,
                str(state_root),
                list(manager.allowed_roots),
                "authorized_agent",
            )
        outcome = handle.get_result()
        assert outcome["status"] == "succeeded"
        assert len(provider.posts) == 1
        assert [(item["issue"], item["attempt"]) for item in provider.posts] == [("alpha", 1)]
        manifest = verified_adapter._verified_manifest
        assert manifest is not None
        ledger = open_agent_ledger_for_manifest(run_dir, manifest, expected_port=18001)
        ledger_records = ledger.list_invocations(limit=20)
        ledger_vectors = [record.iteration_vector for record in ledger_records]
        assert ledger_vectors == [[0]]
        assert ledger_records[0].result_json is not None

        (run_dir / "start-worker.json").write_text(
            json.dumps(
                {
                    "workflow_id": started.workflow_id,
                    "run_dir": str(run_dir),
                    "mode": "start",
                    "pid": 100_001,
                    "creation_time_100ns": 123456,
                    "image_path": sys.executable,
                }
            ),
            encoding="utf-8",
        )
        (run_dir / "worker-entry-status.json").write_text(
            '{"state":"completed","exit_code":0,"error_code":null}',
            encoding="utf-8",
        )
        worker_module._write_strict_terminal(
            run_dir,
            worker_module._strict_terminal_envelope(
                verified_adapter,
                run_id=started.run_id,
                status="succeeded",
                reason_code=None,
                result=outcome["result"],
            ),
        )
        row = service_module._find_workflow(state_root, started.workflow_id)
        assert row is not None
        inspection = service_module._inspect_run(
            state_root,
            row,
            allowed_roots=manager.allowed_roots,
        )
        assert inspection.status == "succeeded"
        assert inspection.worker_state == "completed"
        assert inspection.result is not None
        assert inspection.result["result"] == outcome["result"]
        monkeypatch.setattr(service_module, "_MAX_ACTIVE_WORKFLOWS", 1)
        terminal_path = run_dir / "strict-terminal.json"
        terminal_bytes = terminal_path.read_bytes()
        terminal_path.unlink()
        try:
            incomplete = service_module._inspect_run(
                state_root,
                row,
                allowed_roots=manager.allowed_roots,
            )
            assert incomplete.status == "needs_reconciliation"
            assert incomplete._strict_metadata is not None
            assert incomplete._strict_metadata.reason_code == "strict_execution_uncertain"
            with pytest.raises(service_module.WorkflowConcurrencyConflict):
                service_module._assert_strict_admission_capacity(
                    state_root,
                    str(tmp_path / "separate-workspace"),
                    manager.allowed_roots,
                )
        finally:
            terminal_path.write_bytes(terminal_bytes)
        inspection = service_module._inspect_run(
            state_root,
            row,
            allowed_roots=manager.allowed_roots,
        )
        assert inspection.status == "succeeded"
        service_module._assert_strict_admission_capacity(
            state_root,
            str(workspace.resolve()),
            manager.allowed_roots,
        )
        print(
            "D5_I4B_AGENT_EVIDENCE "
            f"workflow_id={started.workflow_id} run_id={started.run_id} "
            "entry=WorkflowService.start_saved_workflow>"
            "WorkflowWorkerManager.start_worker(authorized_agent)>_strict_worker_adapter>"
            "DBOS.start_workflow(execute_strict_ows_workflow) "
            f"status={outcome['status']} result={outcome['result']} "
            f"vectors={ledger_vectors} ledger_invocations={len(ledger_records)} "
            f"posts={len(provider.posts)} "
            "strict_agent_flag=true codex_job_flag=false"
        )
    finally:
        if dbos_started:
            DBOS.destroy(workflow_completion_timeout_sec=5)
        await manager.shutdown()


@pytest.mark.asyncio
async def test_saved_d5_agent_admission_still_requires_existing_strict_agent_flag(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    revision = _saved_d5_agent_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True, agent_enabled=False)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    try:
        with pytest.raises(WorkflowServiceUnavailable):
            await service.start_saved_workflow(
                repository=StrictWorkflowDefinitionRepository(state_root),
                definition_id=revision.definition_id,
                revision=revision.revision,
                client_request_id="d5-i4b-agent-disabled-0001",
                input_data={
                    "items": ["alpha"],
                    "source": "task-input",
                    "tenant": "tenant-a",
                },
                workspace_root=str(workspace.resolve()),
            )
        assert not tuple(state_root.glob("run-*"))
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_d5_normal_definition_handler_and_mcp_dispatcher_use_saved_revision_paths(
    tmp_path: Path,
) -> None:
    import httpx2 as httpx

    from codex_bridge.server import create_app
    from tests.test_workflow_definition_api import (
        _BASE,
        _auth,
        _transport,
    )
    from tests.test_workflow_definition_api import (
        _app as http_app,
    )
    from tests.test_workflow_definition_mcp import FakeRuntime, _config, _mcp_client

    state_root = tmp_path / "state"
    store = StrictWorkflowDefinitionStore(state_root)
    store.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=store)
    source_yaml, contract = _d5_pure_source_contract("d5-i4b-handler-v1")
    updated_source, _same_contract = _d5_pure_source_contract("d5-i4b-handler-v2")
    ui = http_app(tmp_path, repository=repository)
    mcp = create_app(
        _config(tmp_path, ("read", "write")),
        runtime_factory=lambda _config: FakeRuntime(repository),
    )

    async with httpx.AsyncClient(transport=_transport(ui), base_url="http://localhost") as client:
        validation = await client.post(
            f"{_BASE}/validate",
            headers=_auth(),
            json={"source_yaml": source_yaml, "max_live_codex_jobs": 1, "contract": contract},
        )
        created = await client.post(
            _BASE,
            headers=_auth(),
            json={
                "mutation_request_id": "d5-i4b-http-create-0001",
                "source_yaml": source_yaml,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
        detail = await client.get(f"{_BASE}/{created.json()['definition_id']}", headers=_auth())
        listing = await client.get(_BASE, headers=_auth())

    assert validation.status_code == 200
    assert validation.json()["valid"] is True
    assert created.status_code == 201
    assert detail.json()["contract_version"] == 1
    assert any(
        item["definition_id"] == created.json()["definition_id"]
        for item in listing.json()["definitions"]
    )

    async with _mcp_client(mcp) as client:
        mcp_validation = await client.call_tool(
            "workflow_definition_validate",
            {"source_yaml": source_yaml, "contract": contract},
        )
        mcp_detail = await client.call_tool(
            "workflow_definition_get",
            {"definition_id": created.json()["definition_id"]},
        )
        mcp_update = await client.call_tool(
            "workflow_definition_update",
            {
                "definition_id": created.json()["definition_id"],
                "expected_revision": 1,
                "mutation_request_id": "d5-i4b-mcp-update-0001",
                "source_yaml": updated_source,
                "max_live_codex_jobs": 1,
                "contract": contract,
            },
        )
        mcp_listing = await client.call_tool("workflow_definitions_list", {})

    assert mcp_validation.structured_content["valid"] is True
    assert mcp_detail.structured_content["revision"] == 1
    assert mcp_update.structured_content["revision"] == 2
    assert any(
        item["definition_id"] == created.json()["definition_id"] and item["latest_revision"] == 2
        for item in mcp_listing.structured_content["definitions"]
    )
    assert repository.get(created.json()["definition_id"], revision=1).source_yaml == source_yaml
    assert (
        repository.get(created.json()["definition_id"], revision=1).etag == created.json()["etag"]
    )


def test_public_strict_validator_rejects_d5_without_contract_bad_control_scope_or_jobs() -> None:
    from codex_bridge.workflows.interpreter import OwsError, validate_workflow

    source_yaml, pure_contract = _d5_pure_source_contract("d5-i4b-invalid-public-validation")
    pure_definition = yaml.safe_load(source_yaml)
    with pytest.raises(OwsError):
        validate_workflow(pure_definition)

    invalid_control = yaml.safe_load(source_yaml)
    invalid_control["do"][0]["loop"]["do"][1]["continue-loop"]["with"]["operation"] = "rewind"
    with pytest.raises(OwsError):
        validate_workflow(invalid_control, strict_contract=pure_contract)

    agent_source, agent_contract = _d5_agent_source_contract("d5-i4b-invalid-scope")
    invalid_scope = yaml.safe_load(agent_source)
    agent_contract["variables"].append(
        {
            "declaration_id": "future-value",
            "name": "future-value",
            "owner_scope": "/do/0/issues/do/999/do",
            "value_schema": {"$schema": DRAFT_2020_12, "type": "string"},
            "sensitivity": "public",
        }
    )
    with pytest.raises(OwsError):
        validate_workflow(invalid_scope, strict_contract=agent_contract)

    mixed_jobs = yaml.safe_load(agent_source)
    mixed_jobs["do"][0]["issues"]["do"].extend(
        [
            {"codex": {"call": "codex-job", "with": {}}},
            {"mock": {"call": "mock-job", "with": {}}},
        ]
    )
    with pytest.raises(OwsError):
        validate_workflow(mixed_jobs, strict_contract=agent_contract)
