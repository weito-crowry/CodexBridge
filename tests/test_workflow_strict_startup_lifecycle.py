from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import anyio
import httpx2 as httpx
import pytest
from mcp import ClientSession

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.debug_control_service import parse_debug_start_options
from codex_bridge.workflows.diagnostic_log import append_lifecycle_event, read_lifecycle_events
from codex_bridge.workflows.manager import WorkflowWorkerStatus
from codex_bridge.workflows.service import (
    WorkflowRequestConflict,
    WorkflowService,
    WorkflowStartFailed,
    _assert_strict_admission_capacity,
    _inspect_run,
    _RequestRow,
    _RunInspection,
    _StrictRunMetadata,
)
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
from tests.test_workflow_d4_i1_recipe import _prepare_saved_run, _read_recipe

_TOKEN = "issue206-startup-test-token"
_WORKFLOW_RUN_START = "workflow_run_start"


class _FakeBridge:
    app_server_ready = True


class _ControlledWorkerManager:
    def __init__(self, state_root: Path, workspace: Path) -> None:
        self.state_root = state_root
        self.allowed_roots = (str(workspace.resolve()),)
        self.enable_strict_agent = True
        self.enable_isolated_strict_runtime = True
        self.enable_strict_child_workflows = True
        self._enable_isolated_strict_codex_jobs = False
        self.start_calls: list[Path] = []
        self.before_dispatch: Callable[[Path], None] | None = None
        self._statuses: dict[str, WorkflowWorkerStatus] = {}
        self.initial_dbos_state = "absent"

    def create_run_directory(self) -> Path:
        self.state_root.mkdir(parents=True, exist_ok=True)
        run_dir = self.state_root / f"run-{uuid4().hex}"
        run_dir.mkdir()
        return run_dir

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: str,
        workspace_root: Path | None = None,
        max_live_codex_jobs: int = 1,
        strict_runtime: bool = False,
        strict_child_workflows: bool = False,
        codex_bridge_port: int | None = None,
    ) -> object:
        assert mode == "start"
        assert strict_runtime is True
        assert workspace_root is not None
        assert max_live_codex_jobs == 1
        if self.before_dispatch is not None:
            self.before_dispatch(run_dir)
        self.start_calls.append(run_dir)
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        launch_id = uuid4().hex
        config = {
            "version": 2,
            "mode": "start",
            "workspace_root": str(workspace_root),
            "allowed_roots": list(self.allowed_roots),
            "shutdown_file": f"worker-shutdown-{launch_id}.request",
            "strict_runtime": True,
            "strict_child_workflows": strict_child_workflows,
            "execution_mode": "authorized_agent",
            "codex_bridge_port": codex_bridge_port,
            "strict_agent_enabled": True,
        }
        (run_dir / f"worker-config-{launch_id}.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        assert append_lifecycle_event(
            run_dir,
            source="bridge",
            event="worker_launch_requested",
            run_id=run_dir.name,
            workflow_id=manifest["workflow_id"],
            launch_id=launch_id,
            mode="start",
        )
        assert append_lifecycle_event(
            run_dir,
            source="bridge",
            event="worker_spawn_succeeded",
            run_id=run_dir.name,
            workflow_id=manifest["workflow_id"],
            launch_id=launch_id,
            mode="start",
            pid=25371,
        )
        (run_dir / "worker-entry-status.json").write_text(
            '{"state":"running","exit_code":null,"error_code":null}',
            encoding="utf-8",
        )
        self._statuses[run_dir.name] = WorkflowWorkerStatus(
            run_id=run_dir.name,
            state="running",
            pid=25371,
            returncode=None,
            workflow_id=manifest["workflow_id"],
            launch_id=launch_id,
        )
        if self.initial_dbos_state == "empty_schema":
            with sqlite3.connect(run_dir / "dbos.sqlite"):
                pass
        elif self.initial_dbos_state == "empty_workflow_status":
            with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
                connection.execute(
                    "CREATE TABLE workflow_status "
                    "(workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
                )
        return SimpleNamespace(pid=25371)

    def get_status(self, run_id: str) -> WorkflowWorkerStatus | None:
        return self._statuses.get(run_id)

    def write_running_evidence(self, run_dir: Path, workflow_id: str) -> None:
        status = self._statuses[run_dir.name]
        assert status.pid is not None
        (run_dir / "start-worker.json").write_text(
            json.dumps(
                {
                    "workflow_id": workflow_id,
                    "run_dir": str(run_dir),
                    "mode": "start",
                    "pid": status.pid,
                    "creation_time_100ns": 123456,
                    "image_path": "isolated-worker.exe",
                }
            ),
            encoding="utf-8",
        )
        with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS workflow_status "
                "(workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO workflow_status VALUES (?, 'PENDING')", (workflow_id,))

    def write_failed_terminal(self, run_dir: Path, workflow_id: str) -> None:
        status = self._statuses[run_dir.name]
        self._statuses[run_dir.name] = replace(status, state="failed", returncode=1)
        (run_dir / "worker-entry-status.json").write_text(
            '{"state":"failed","exit_code":1,"error_code":"OwsError"}',
            encoding="utf-8",
        )
        with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
            connection.execute(
                "UPDATE workflow_status SET status='ERROR' WHERE workflow_uuid=?",
                (workflow_id,),
            )
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        terminal = {
            "format_version": 1,
            "status": "failed",
            "reason_code": "strict_operation_invalid",
            "run_id": run_dir.name,
            "workflow_id": workflow_id,
            "binding_identity": {
                name: manifest[name]
                for name in (
                    "run_id",
                    "workflow_id",
                    "definition_id",
                    "definition_revision",
                    "request_digest",
                    "source_sha256",
                    "contract_sha256",
                    "binding_digest",
                    "normalized_input_sha256",
                )
            },
        }
        (run_dir / "strict-terminal.json").write_text(json.dumps(terminal), encoding="utf-8")


class _McpRuntime:
    def __init__(self, repository, service) -> None:
        self.bridge = _FakeBridge()
        self.workflow_definitions = repository
        self.workflow_service = service

    async def start(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


@asynccontextmanager
async def _mcp_client(app) -> AsyncIterator[ClientSession]:
    async with app.router.lifespan_context(app):
        lowlevel = app.state.mcp_lowlevel_server
        client_send, client_receive = anyio.create_memory_object_stream(0)
        server_send, server_receive = anyio.create_memory_object_stream(0)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                lowlevel.run,
                client_receive,
                server_send,
                lowlevel.create_initialization_options(),
            )
            try:
                async with ClientSession(server_receive, client_send) as client:
                    await client.initialize()
                    yield client
            finally:
                task_group.cancel_scope.cancel()


def _strict_state(tmp_path: Path, *, request_schema_version: int = 1):
    source, _definition, contract, input_example = _read_recipe()
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir(parents=True)
    workspace.mkdir()
    requests = StrictWorkflowRequestStore(state_root)
    requests.initialize_new_database(schema_version=request_schema_version)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    repository.validate(source, 1, contract=contract)
    revision = repository.create(
        mutation_request_id="issue206-strict-definition-0001",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract,
    )
    return state_root, workspace, repository, revision, copy.deepcopy(input_example)


def _service_settings(tmp_path: Path, *, mcp: bool = False) -> BridgeConfig:
    return replace(
        BridgeConfig.from_sources(
            explicit_allowed_roots=(str(tmp_path),), environ={}, config_data={}
        ),
        workflow_mcp_permissions=("read", "execute") if mcp else (),
        ui_port=18001,
        control_token=_TOKEN,
    )


def _input_for_saved_run(input_example: dict[str, object]) -> dict[str, object]:
    input_example["fixture"]["operator_workspace_id"] = "issue206-startup-lifecycle"
    input_example["agents"] = {
        "repair": {"model": "repair-model", "reasoning_effort": "high", "timeout_seconds": None},
        "verification": {
            "model": "verification-model",
            "reasoning_effort": "medium",
            "timeout_seconds": None,
        },
        "review": {"model": "review-model", "reasoning_effort": "low", "timeout_seconds": None},
    }
    return input_example


def _service_args(revision, workspace: Path, input_example: dict[str, object]):
    return {
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "client_request_id": "issue206-startup-request-0001",
        "workspace_root": str(workspace),
        "input_data": _input_for_saved_run(copy.deepcopy(input_example)),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("dbos_initial_state", ["absent", "empty_schema", "empty_workflow_status"])
async def test_strict_http_start_accepts_pending_and_get_tracks_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dbos_initial_state: str,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root, workspace, repository, revision, input_example = _strict_state(tmp_path)
    manager = _ControlledWorkerManager(state_root, workspace)
    manager.initial_dbos_state = dbos_initial_state
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    app = create_ui_app(
        _FakeBridge(),
        ActivityStore(),
        _service_settings(tmp_path),
        workflow_service=service,
        workflow_definitions=repository,
    )
    body = _service_args(revision, workspace, input_example)
    body["input"] = body.pop("input_data")
    body.pop("definition_id")
    headers = {"authorization": f"Bearer {_TOKEN}"}
    run_dir: Path

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
        base_url="http://localhost",
    ) as client:
        started = await client.post(
            f"/ui-api/control/workflow-definitions/{revision.definition_id}/runs",
            headers=headers,
            json=body,
        )
        assert started.status_code == 202, started.text
        assert started.json()["status"] == "starting"
        workflow_id = started.json()["workflow_id"]
        run_dir = manager.start_calls[0]

        pending = await client.get(
            f"/ui-api/control/workflows/{workflow_id}/result", headers=headers
        )
        assert pending.status_code == 202
        assert pending.json()["status"] == "starting"
        debug_off = await client.get(
            f"/ui-api/control/workflow-runs/{run_dir.name}/debug", headers=headers
        )
        assert debug_off.status_code == 404
        assert debug_off.json() == {"error": "debug_not_found"}
        assert not (run_dir / "debug_session.sqlite").exists()

        replay = await client.post(
            f"/ui-api/control/workflow-definitions/{revision.definition_id}/runs",
            headers=headers,
            json=body,
        )
        assert replay.status_code == 202
        assert replay.json()["run_id"] == started.json()["run_id"]
        assert len(manager.start_calls) == 1
        assert not (run_dir / "startup-diagnostic.json").exists()

        manager.write_running_evidence(run_dir, workflow_id)
        running = await client.get(
            f"/ui-api/control/workflows/{workflow_id}/result", headers=headers
        )
        assert running.status_code == 202
        assert running.json()["status"] == "running"

        manager.write_failed_terminal(run_dir, workflow_id)
        terminal = await client.get(
            f"/ui-api/control/workflows/{workflow_id}/result", headers=headers
        )
        assert terminal.status_code == 409, terminal.text
        assert terminal.json()["error"] == "workflow_failed"
        assert terminal.json()["status"] == "failed"

    reservation = StrictWorkflowRequestStore(state_root).read_binding(run_dir.name)
    assert reservation is not None
    assert reservation.state == "starting"
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
async def test_strict_debug_start_persists_initial_breakpoints_before_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root, workspace, repository, revision, input_example = _strict_state(tmp_path)
    manager = _ControlledWorkerManager(state_root, workspace)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    pre_dispatch_states: list[dict[str, object]] = []

    def inspect_before_dispatch(run_directory: Path) -> None:
        state = service.debug_control.read_state(run_directory.name).to_json()
        pre_dispatch_states.append(state)

    manager.before_dispatch = inspect_before_dispatch
    app = create_ui_app(
        _FakeBridge(),
        ActivityStore(),
        _service_settings(tmp_path),
        workflow_service=service,
        workflow_definitions=repository,
    )
    body = _service_args(revision, workspace, input_example)
    body["input"] = body.pop("input_data")
    body.pop("definition_id")
    body["debug"] = {
        "enabled": True,
        "initial_breakpoints": [{"node_pointer": "/do/0/agent", "scope": "do", "enabled": True}],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
        base_url="http://localhost",
    ) as client:
        started = await client.post(
            f"/ui-api/control/workflow-definitions/{revision.definition_id}/runs",
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=body,
        )
        assert started.status_code == 202, started.text
        state_response = await client.get(
            f"/ui-api/control/workflow-runs/{started.json()['run_id']}/debug",
            headers={"authorization": f"Bearer {_TOKEN}"},
        )
        replay = await client.post(
            f"/ui-api/control/workflow-definitions/{revision.definition_id}/runs",
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=body,
        )
        changed_debug = dict(body)
        changed_debug["debug"] = {
            "enabled": True,
            "initial_breakpoints": [{"node_pointer": "/do/1/agent"}],
        }
        conflicting_replay = await client.post(
            f"/ui-api/control/workflow-definitions/{revision.definition_id}/runs",
            headers={"authorization": f"Bearer {_TOKEN}"},
            json=changed_debug,
        )

    assert len(pre_dispatch_states) == 1
    assert pre_dispatch_states[0]["state"] == "ACTIVE"
    assert pre_dispatch_states[0]["revision"] == 0
    assert len(pre_dispatch_states[0]["breakpoints"]) == 1
    assert pre_dispatch_states[0]["breakpoints"][0]["node_pointer"] == "/do/0/agent"
    assert state_response.status_code == 200
    assert state_response.json()["breakpoints"] == pre_dispatch_states[0]["breakpoints"]
    assert replay.status_code == 202
    assert replay.json()["run_id"] == started.json()["run_id"]
    assert conflicting_replay.status_code == 409
    assert conflicting_replay.json() == {"error": "request_id_conflict"}
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_kind", "initial_debug", "replay_mode", "conflict"),
    [
        ("strict", False, "enabled", True),
        ("strict", True, "omitted", True),
        ("strict", True, "disabled", True),
        ("strict", True, "enabled", False),
        ("strict", False, "omitted", False),
        ("d6", False, "enabled", True),
        ("d6", True, "omitted", True),
        ("d6", True, "disabled", True),
        ("d6", True, "enabled", False),
        ("d6", False, "omitted", False),
    ],
)
async def test_saved_workflow_replay_requires_same_debug_start_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_kind: str,
    initial_debug: bool,
    replay_mode: str,
    conflict: bool,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root, workspace, repository, revision, input_example = _strict_state(
        tmp_path,
        request_schema_version=2 if run_kind == "d6" else 1,
    )
    input_data: dict[str, object]
    if run_kind == "d6":
        from tests.test_workflow_d6_i5c2_production_integration import (
            _child_yaml,
            _contract,
            _root_yaml,
        )

        child = repository.create(
            mutation_request_id="debug-replay-child-create-01",
            source_yaml=_child_yaml("debug-replay-child"),
            max_live_codex_jobs=1,
            contract=_contract(child=True),
        )
        root = repository.create_d6(
            mutation_request_id="debug-replay-root-create-01",
            source_yaml=_root_yaml(child.definition_id, name="debug-replay-root"),
            max_live_codex_jobs=1,
            contract=_contract(),
        )
        definition_id = root.definition_id
        definition_revision = root.revision
        input_data = {"items": []}
    else:
        definition_id = revision.definition_id
        definition_revision = revision.revision
        input_data = _input_for_saved_run(copy.deepcopy(input_example))

    manager = _ControlledWorkerManager(state_root, workspace)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=run_kind == "d6",
    )

    def options_for(mode: str):
        if mode == "omitted":
            return None
        return parse_debug_start_options({"enabled": mode == "enabled", "initial_breakpoints": []})

    request = {
        "repository": repository,
        "definition_id": definition_id,
        "revision": definition_revision,
        "client_request_id": "debug-replay-mode-request-01",
        "input_data": input_data,
        "workspace_root": str(workspace),
    }
    initial_options = options_for("enabled" if initial_debug else "disabled")
    if run_kind == "d6":
        from codex_bridge.workflows.checkpoint_readers import checkpoint_binding

        reserved = service._reserve_d6_root(
            definition_id=definition_id,
            revision=definition_revision,
            client_request_id=request["client_request_id"],
            input_data=input_data,
            workspace_root=str(workspace),
            debug_options=initial_options,
        )
        assert not reserved.replayed
        run_directory = reserved.run_directory
        run_id = reserved.reservation.run_id
        if initial_options is not None:
            service.debug_control.initialize_run(
                run_directory,
                checkpoint_binding(reserved.context.manifest),
                target_workflow_id=reserved.context.manifest.workflow_id,
                options=initial_options,
            )
    else:
        started = await service.start_saved_workflow(
            **request,
            debug_options=initial_options,
        )
        run_directory = manager.start_calls[0]
        run_id = started.run_id
        manager.write_running_evidence(run_directory, started.workflow_id)
    if initial_debug:
        service.debug_control.add_breakpoint(
            run_id,
            "/do/0/replay-only-breakpoint",
            scope="do",
            enabled=True,
            expected_revision=0,
        )
    manifest_path = run_directory / "manifest.json"
    initial_request_digest = json.loads(manifest_path.read_text(encoding="utf-8"))["request_digest"]

    if conflict:
        with pytest.raises(WorkflowRequestConflict):
            await service.start_saved_workflow(
                **request,
                debug_options=options_for(replay_mode),
            )
        if run_kind == "d6":
            existing = service_module._find_request_base(
                state_root,
                request["client_request_id"],
            )
            assert existing is not None
            assert existing.state == "queued"
    else:
        replay = await service.start_saved_workflow(
            **request,
            debug_options=options_for(replay_mode),
        )
        assert replay.run_id == run_id

    assert len(manager.start_calls) == (0 if run_kind == "d6" else 1)
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["request_digest"] == (
        initial_request_digest
    )


@pytest.mark.asyncio
async def test_debug_initialization_failure_never_dispatches_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    state_root, workspace, repository, revision, input_example = _strict_state(tmp_path)
    manager = _ControlledWorkerManager(state_root, workspace)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )

    def fail_initialization(*_args: object, **_kwargs: object) -> None:
        raise OSError("private storage detail")

    monkeypatch.setattr(service.debug_control, "initialize_run", fail_initialization)
    args = _service_args(revision, workspace, input_example)
    options = parse_debug_start_options({"enabled": True, "initial_breakpoints": []})
    assert options is not None

    with pytest.raises(WorkflowStartFailed):
        await service.start_saved_workflow(repository=repository, **args, debug_options=options)

    assert manager.start_calls == []


@pytest.mark.asyncio
async def test_mcp_saved_start_returns_accepted_starting_without_respawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root, workspace, repository, revision, input_example = _strict_state(tmp_path)
    manager = _ControlledWorkerManager(state_root, workspace)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    runtime = _McpRuntime(repository, service)
    app = create_app(
        _service_settings(tmp_path, mcp=True),
        runtime_factory=lambda _settings: runtime,
    )
    arguments = _service_args(revision, workspace, input_example)
    arguments["input"] = arguments.pop("input_data")

    async with _mcp_client(app) as client:
        accepted = await client.call_tool(_WORKFLOW_RUN_START, arguments)
        replayed = await client.call_tool(_WORKFLOW_RUN_START, arguments)

    assert accepted.structured_content["status"] == "starting"
    assert replayed.structured_content["run_id"] == accepted.structured_content["run_id"]
    assert len(manager.start_calls) == 1
    assert not (manager.start_calls[0] / "startup-diagnostic.json").exists()


@pytest.mark.asyncio
async def test_mcp_saved_start_debug_opt_in_and_replay_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "missing_workflow_dependencies", lambda: [])
    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root, workspace, repository, revision, input_example = _strict_state(tmp_path)
    manager = _ControlledWorkerManager(state_root, workspace)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    dispatch_debug_states: list[dict[str, object]] = []
    manager.before_dispatch = lambda run_dir: dispatch_debug_states.append(
        service.debug_control.read_state(run_dir.name).to_json()
    )
    runtime = _McpRuntime(repository, service)
    app = create_app(
        _service_settings(tmp_path, mcp=True),
        runtime_factory=lambda _settings: runtime,
    )
    arguments = _service_args(revision, workspace, input_example)
    arguments["input"] = arguments.pop("input_data")
    arguments["debug"] = {
        "enabled": True,
        "initial_breakpoints": [{"node_pointer": "/do/0/replay-only-breakpoint", "scope": "do"}],
    }

    async with _mcp_client(app) as client:
        catalog = await client.list_tools()
        started = await client.call_tool(_WORKFLOW_RUN_START, arguments)
        same_debug_replay = await client.call_tool(_WORKFLOW_RUN_START, arguments)
        no_debug_replay = await client.call_tool(
            _WORKFLOW_RUN_START, {key: value for key, value in arguments.items() if key != "debug"}
        )
        disabled_debug_replay = await client.call_tool(
            _WORKFLOW_RUN_START,
            {**arguments, "debug": {"enabled": False}},
        )

    start_tool = next(tool for tool in catalog.tools if tool.name == _WORKFLOW_RUN_START)
    start_schema = start_tool.input_schema
    assert "debug" in start_schema["properties"]
    assert "debug" not in start_schema.get("required", [])
    assert started.structured_content["status"] == "starting"
    assert same_debug_replay.structured_content == started.structured_content
    assert no_debug_replay.structured_content == {"error": "request_id_conflict"}
    assert disabled_debug_replay.structured_content == {"error": "request_id_conflict"}
    assert len(manager.start_calls) == 1
    assert len(dispatch_debug_states) == 1
    assert dispatch_debug_states[0]["state"] == "ACTIVE"
    assert [item["node_pointer"] for item in dispatch_debug_states[0]["breakpoints"]] == [
        "/do/0/replay-only-breakpoint"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "worker_state", "strict_verified", "inspection_error"),
    [
        ("needs_reconciliation", "failed", True, False),
        ("needs_reconciliation", "running", True, False),
        ("starting", "running", False, False),
        ("starting", "running", True, True),
    ],
)
async def test_startup_wait_never_promotes_failure_or_uncertain_inspection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    worker_state: str,
    strict_verified: bool,
    inspection_error: bool,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = _ControlledWorkerManager(tmp_path / "state", workspace)
    manager._statuses["run-" + "a" * 32] = WorkflowWorkerStatus(
        run_id="run-" + "a" * 32,
        state="failed" if worker_state == "failed" else "running",
        pid=25371,
        returncode=1 if worker_state == "failed" else None,
        workflow_id="11111111-2222-4333-8444-555555555555",
        launch_id="1" * 32,
    )
    service = WorkflowService(manager, codex_bridge_port=18001)
    row = _RequestRow(
        client_request_id="issue206-wait-request-0001",
        workflow_id="11111111-2222-4333-8444-555555555555",
        run_id="run-" + "a" * 32,
        request_digest="a" * 64,
        state="starting",
        created_at="2026-11-29T00:00:00Z",
        updated_at="2026-11-29T00:00:00Z",
    )

    def inspect(*_args, **_kwargs) -> _RunInspection:
        if inspection_error:
            raise ValueError("inspection failure sentinel")
        return _RunInspection(
            status,
            worker_state,
            None,
            None,
            None,
            row.updated_at,
            _strict_verified=strict_verified,
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)
    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda *_args: (row, 1),
    )

    result = await service._wait_for_worker_start(row, accept_starting_timeout=True)

    assert result.status != "starting"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change_on_read", "expected_status", "expected_updated_at", "expected_reason"),
    [
        (2, "running", "ledger-generation-2", "readiness_timeout"),
        (3, "needs_reconciliation", "ledger-generation-1", "strict_execution_uncertain"),
    ],
)
async def test_readiness_deadline_reprojects_request_generation_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change_on_read: int,
    expected_status: str,
    expected_updated_at: str,
    expected_reason: str,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = _ControlledWorkerManager(state_root, workspace)
    row = _RequestRow(
        client_request_id="readiness-generation-request-0001",
        workflow_id="11111111-2222-4333-8444-555555555555",
        run_id="run-" + "b" * 32,
        request_digest="b" * 64,
        state="starting",
        created_at="2026-12-06T00:00:00Z",
        updated_at="ledger-generation-1",
    )
    changed_row = replace(row, updated_at="ledger-generation-2")
    run_dir = state_root / row.run_id
    run_dir.mkdir()
    launch = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=25371,
        returncode=None,
        workflow_id=row.workflow_id,
        launch_id="a" * 32,
    )
    manager._statuses[row.run_id] = launch
    service = WorkflowService(manager, codex_bridge_port=18001)
    row_reads = 0
    projected_rows: list[_RequestRow] = []

    def read_row(*_args: object) -> tuple[_RequestRow, int]:
        nonlocal row_reads
        row_reads += 1
        return (changed_row if row_reads >= change_on_read else row), 2

    def inspect(_root: Path, candidate: _RequestRow, **_kwargs: object) -> _RunInspection:
        projected_rows.append(candidate)
        state = "starting" if len(projected_rows) == 1 else "running"
        return _RunInspection(
            state,
            "running",
            None,
            None,
            None,
            "projection-file-time",
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=_StrictRunMetadata(run_format_version=2),
        )

    monkeypatch.setattr(service_module, "_find_request_lifecycle_by_run_id", read_row)
    monkeypatch.setattr(service_module, "_inspect_run", inspect)

    result = await service._wait_for_worker_start(row, accept_starting_timeout=True)

    assert result.status == expected_status
    assert [candidate.updated_at for candidate in projected_rows] == [
        row.updated_at,
        expected_updated_at,
    ]
    events = read_lifecycle_events(run_dir, source="bridge", expected_run_id=row.run_id)
    assert events is not None
    assert events[-1]["reason_code"] == expected_reason
    assert events[-1]["same_request_generation"] is False


@pytest.mark.asyncio
async def test_readiness_deadline_accepts_fresh_verified_live_starting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = _ControlledWorkerManager(state_root, workspace)
    row = _RequestRow(
        client_request_id="readiness-starting-request-0001",
        workflow_id="11111111-2222-4333-8444-555555555555",
        run_id="run-" + "c" * 32,
        request_digest="c" * 64,
        state="starting",
        created_at="2026-12-06T00:00:00Z",
        updated_at="ledger-generation-1",
    )
    (state_root / row.run_id).mkdir()
    manager._statuses[row.run_id] = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=25371,
        returncode=None,
        workflow_id=row.workflow_id,
        launch_id="c" * 32,
    )
    service = WorkflowService(manager, codex_bridge_port=18001)
    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda *_args: (row, 2),
    )
    inspected = 0

    def inspect(_root: Path, _candidate: _RequestRow, **_kwargs: object) -> _RunInspection:
        nonlocal inspected
        inspected += 1
        return _RunInspection(
            "starting",
            "running",
            None,
            None,
            None,
            "projection-file-time",
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=_StrictRunMetadata(run_format_version=3),
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)

    result = await service._wait_for_worker_start(row, accept_starting_timeout=True)

    assert result.status == "starting"
    assert inspected == 2


@pytest.mark.asyncio
async def test_readiness_deadline_uses_fresh_terminal_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = _ControlledWorkerManager(state_root, workspace)
    row = _RequestRow(
        client_request_id="readiness-terminal-request-0001",
        workflow_id="11111111-2222-4333-8444-555555555555",
        run_id="run-" + "e" * 32,
        request_digest="e" * 64,
        state="starting",
        created_at="2026-12-06T00:00:00Z",
        updated_at="ledger-generation-1",
    )
    (state_root / row.run_id).mkdir()
    running = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=25371,
        returncode=None,
        workflow_id=row.workflow_id,
        launch_id="e" * 32,
    )
    completed = replace(running, state="completed", returncode=0)
    manager._statuses[row.run_id] = running
    service = WorkflowService(manager, codex_bridge_port=18001)
    worker_statuses = iter((running, completed, completed))
    monkeypatch.setattr(
        service,
        "_worker_status_for_run",
        lambda _run_id: next(worker_statuses),
    )
    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda *_args: (row, 2),
    )
    inspected = 0

    def inspect(_root: Path, _candidate: _RequestRow, **_kwargs: object) -> _RunInspection:
        nonlocal inspected
        inspected += 1
        return _RunInspection(
            "starting" if inspected == 1 else "succeeded",
            "running" if inspected == 1 else "completed",
            None,
            None,
            {} if inspected == 2 else None,
            "projection-file-time",
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=_StrictRunMetadata(run_format_version=2),
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)

    result = await service._wait_for_worker_start(row, accept_starting_timeout=True)

    assert result.status == "succeeded"
    assert inspected == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reason_code", ["strict_execution_invalid", "run_integrity_invalid"])
async def test_readiness_deadline_keeps_final_integrity_failure_uncertain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason_code: str,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = _ControlledWorkerManager(state_root, workspace)
    row = _RequestRow(
        client_request_id="readiness-integrity-request-0001",
        workflow_id="11111111-2222-4333-8444-555555555555",
        run_id="run-" + "f" * 32,
        request_digest="f" * 64,
        state="starting",
        created_at="2026-12-06T00:00:00Z",
        updated_at="ledger-generation-1",
    )
    run_dir = state_root / row.run_id
    run_dir.mkdir()
    manager._statuses[row.run_id] = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=25371,
        returncode=None,
        workflow_id=row.workflow_id,
        launch_id="f" * 32,
    )
    service = WorkflowService(manager, codex_bridge_port=18001)
    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda *_args: (row, 2),
    )
    inspected = 0

    def inspect(_root: Path, _candidate: _RequestRow, **_kwargs: object) -> _RunInspection:
        nonlocal inspected
        inspected += 1
        if inspected == 1:
            return _RunInspection(
                "starting",
                "running",
                None,
                None,
                None,
                "projection-file-time",
                _strict_verified=True,
                _strict_candidate=True,
                _strict_metadata=_StrictRunMetadata(run_format_version=2),
            )
        return _RunInspection(
            "needs_reconciliation",
            "running",
            None,
            None,
            None,
            "projection-file-time",
            _strict_metadata=_StrictRunMetadata(
                run_format_version=2,
                reason_code=reason_code,
            ),
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)

    result = await service._wait_for_worker_start(row, accept_starting_timeout=True)

    assert result.status == "needs_reconciliation"
    assert inspected == 2
    events = read_lifecycle_events(run_dir, source="bridge", expected_run_id=row.run_id)
    assert events is not None
    assert events[-1]["reason_code"] == reason_code
    assert events[-1]["inspection_reason"] == reason_code


@pytest.mark.asyncio
async def test_readiness_deadline_rejects_a_different_worker_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WORKER_START_TIMEOUT_SECONDS", 0.0)
    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = _ControlledWorkerManager(state_root, workspace)
    row = _RequestRow(
        client_request_id="readiness-launch-request-0001",
        workflow_id="11111111-2222-4333-8444-555555555555",
        run_id="run-" + "d" * 32,
        request_digest="d" * 64,
        state="starting",
        created_at="2026-12-06T00:00:00Z",
        updated_at="ledger-generation-1",
    )
    (state_root / row.run_id).mkdir()
    first_launch = WorkflowWorkerStatus(
        run_id=row.run_id,
        state="running",
        pid=25371,
        returncode=None,
        workflow_id=row.workflow_id,
        launch_id="d" * 32,
    )
    second_launch = replace(first_launch, pid=25372, launch_id="e" * 32)
    manager._statuses[row.run_id] = first_launch
    service = WorkflowService(manager, codex_bridge_port=18001)
    status_reads = iter((first_launch, second_launch, second_launch))
    monkeypatch.setattr(service, "_worker_status_for_run", lambda _run_id: next(status_reads))
    monkeypatch.setattr(
        service_module,
        "_find_request_lifecycle_by_run_id",
        lambda *_args: (row, 2),
    )
    inspections = 0

    def inspect(_root: Path, _candidate: _RequestRow, **_kwargs: object) -> _RunInspection:
        nonlocal inspections
        inspections += 1
        return _RunInspection(
            "starting",
            "running",
            None,
            None,
            None,
            "projection-file-time",
            _strict_verified=True,
            _strict_candidate=True,
            _strict_metadata=_StrictRunMetadata(run_format_version=2),
        )

    monkeypatch.setattr(service_module, "_inspect_run", inspect)

    result = await service._wait_for_worker_start(row, accept_starting_timeout=True)

    assert result.status == "needs_reconciliation"
    assert inspections == 1


@pytest.mark.parametrize("ledger_signal", ["invocation", "owned_handle"])
def test_pre_dbos_pending_rejects_agent_invocation_and_owned_handle_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ledger_signal: str,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root, workspace, _repository, revision, input_example = _strict_state(tmp_path)
    allowed_roots = (str(workspace.resolve()),)
    _adapter, run_dir, workflow_id, _context = _prepare_saved_run(
        state_root=state_root,
        workspace=workspace,
        allowed_roots=allowed_roots,
        revision=revision,
        input_data=_input_for_saved_run(copy.deepcopy(input_example)),
        port=18001,
        ordinal=1,
    )
    reservation = StrictWorkflowRequestStore(state_root).read_binding(run_dir.name)
    assert reservation is not None
    StrictWorkflowRequestStore(state_root).update_state(run_dir.name, "starting")
    row = _RequestRow(
        client_request_id=reservation.client_request_id,
        workflow_id=workflow_id,
        run_id=run_dir.name,
        request_digest=reservation.request_digest,
        state="starting",
        created_at=reservation.created_at,
        updated_at=reservation.created_at,
    )
    (run_dir / "worker-entry-status.json").write_text(
        '{"state":"running","exit_code":null,"error_code":null}',
        encoding="utf-8",
    )
    worker_status = WorkflowWorkerStatus(
        run_id=run_dir.name,
        state="running",
        pid=25371,
        returncode=None,
    )
    if ledger_signal == "invocation":
        monkeypatch.setattr(
            service_module,
            "_read_verified_agent_invocations",
            lambda *_args, **_kwargs: (SimpleNamespace(),),
        )
    else:
        monkeypatch.setattr(
            service_module.AgentInvocationLedger,
            "list_owned_handles",
            lambda self, **_kwargs: (SimpleNamespace(),),
        )

    inspection = _inspect_run(
        state_root,
        row,
        allowed_roots=allowed_roots,
        worker_status=worker_status,
    )

    assert inspection.status == "needs_reconciliation"


def _prepare_prestart_failure(
    *,
    state_root: Path,
    workspace: Path,
    revision,
    input_data: dict[str, object],
    ordinal: int,
    include_exit_evidence: bool = True,
    allowed_roots: tuple[str, ...] | None = None,
    saved_allowed_roots: tuple[str, ...] | None = None,
    include_agent_invocation: bool = False,
) -> tuple[Path, _RequestRow]:
    active_roots = (str(workspace.resolve()),) if allowed_roots is None else allowed_roots
    worker_roots = active_roots if saved_allowed_roots is None else saved_allowed_roots
    adapter, run_dir, workflow_id, target_context = _prepare_saved_run(
        state_root=state_root,
        workspace=workspace,
        allowed_roots=active_roots,
        revision=revision,
        input_data=input_data,
        port=18001,
        ordinal=ordinal,
    )
    manifest = adapter._verified_manifest
    assert manifest is not None
    if include_agent_invocation:
        from codex_bridge.workflows.agent_contracts import AgentRequest, PreparedProviderRequest
        from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
        from codex_bridge.workflows.agent_runtime import inspect_agent_ledger_binding

        inspection, ledger_context = inspect_agent_ledger_binding(run_dir, manifest)
        ledger = AgentInvocationLedger.open_existing(
            run_dir,
            inspection.binding_identity,
            ledger_context,
        )
        request = AgentRequest(
            operation="invoke",
            provider="codex",
            target="default",
            target_context=target_context,
            session={"mode": "new"},
            handle=None,
            options={},
            prompt="isolated prestart ledger fixture",
            response={"format": "text"},
            wait=True,
            timeout_seconds=None,
        )
        ledger.prepare_invoke(
            "/do/0/agent",
            [],
            PreparedProviderRequest(request, target_context),
            created_ms=1_800_000_000_000,
        )
    launch_id = f"{ordinal:032x}"
    pid = 26000 + ordinal
    (run_dir / "worker-entry-status.json").write_text(
        '{"state":"failed","exit_code":1,"error_code":"OwsError"}',
        encoding="utf-8",
    )
    (run_dir / f"worker-config-{launch_id}.json").write_text(
        json.dumps(
            {
                "version": 2,
                "mode": "start",
                "workspace_root": manifest.workspace_root,
                "allowed_roots": list(worker_roots),
                "shutdown_file": f"worker-shutdown-{launch_id}.request",
                "strict_runtime": True,
                "execution_mode": "authorized_agent",
                "codex_bridge_port": 18001,
                "strict_agent_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    if include_exit_evidence:
        events = (
            ("worker_launch_requested", {"mode": "start"}),
            ("worker_spawn_succeeded", {"mode": "start", "pid": pid}),
            (
                "worker_exited",
                {
                    "mode": "start",
                    "pid": pid,
                    "returncode": 1,
                    "shutdown_requested": False,
                    "state": "failed",
                },
            ),
        )
        for event, extra in events:
            assert append_lifecycle_event(
                run_dir,
                source="bridge",
                event=event,
                run_id=run_dir.name,
                workflow_id=workflow_id,
                launch_id=launch_id,
                **extra,
            )
    store = StrictWorkflowRequestStore(state_root)
    reservation = store.read_binding(run_dir.name)
    assert reservation is not None
    store.update_state(run_dir.name, "needs_reconciliation")
    row = _RequestRow(
        client_request_id=reservation.client_request_id,
        workflow_id=reservation.workflow_id,
        run_id=reservation.run_id,
        request_digest=reservation.request_digest,
        state="needs_reconciliation",
        created_at=reservation.created_at,
        updated_at=reservation.created_at,
    )
    return run_dir, row


def _agent_input(input_example: dict[str, object], ordinal: int) -> dict[str, object]:
    value = copy.deepcopy(input_example)
    value["fixture"]["operator_workspace_id"] = f"issue206-prestart-{ordinal}"
    value["agents"] = {
        "repair": {"model": "repair-model", "reasoning_effort": "high", "timeout_seconds": None},
        "verification": {
            "model": "verification-model",
            "reasoning_effort": "medium",
            "timeout_seconds": None,
        },
        "review": {"model": "review-model", "reasoning_effort": "low", "timeout_seconds": None},
    }
    return value


def test_two_verified_strict_agent_prestart_failures_release_capacity_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root, workspace, _repository, revision, input_example = _strict_state(tmp_path)
    saved_allowed_roots = [str(workspace.resolve())]
    for index in range(6):
        root = tmp_path / f"saved-allowed-root-{index}"
        root.mkdir()
        saved_allowed_roots.append(str(root.resolve()))
    added_root = tmp_path / "newly-allowed-root"
    added_root.mkdir()
    current_allowed_roots = (*saved_allowed_roots, str(added_root.resolve()))
    failures = [
        _prepare_prestart_failure(
            state_root=state_root,
            workspace=workspace,
            revision=revision,
            input_data=_agent_input(input_example, ordinal),
            ordinal=ordinal,
            allowed_roots=current_allowed_roots,
            saved_allowed_roots=tuple(saved_allowed_roots),
        )
        for ordinal in (1, 2)
    ]

    for _run_dir, row in failures:
        inspection = _inspect_run(
            state_root,
            row,
            allowed_roots=current_allowed_roots,
        )
        assert inspection.status == "failed_to_start"
        assert inspection._strict_metadata is not None
        assert inspection._strict_metadata.reason_code == "strict_execution_invalid"
    monkeypatch.setattr(
        service_module,
        "_verified_active_workspace",
        lambda *_args, **_kwargs: pytest.fail("terminal candidates must not be reverified"),
    )
    _assert_strict_admission_capacity(
        state_root,
        str(workspace.resolve()),
        current_allowed_roots,
    )

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        states = tuple(
            state
            for (state,) in connection.execute(
                "SELECT state FROM workflow_requests ORDER BY client_request_id"
            )
        )
    assert states == ("needs_reconciliation", "needs_reconciliation")
    assert all(run_dir.exists() for run_dir, _row in failures)


def test_missing_strict_exit_evidence_keeps_reconciliation(tmp_path: Path) -> None:
    state_root, workspace, _repository, revision, input_example = _strict_state(tmp_path)
    _run_dir, row = _prepare_prestart_failure(
        state_root=state_root,
        workspace=workspace,
        revision=revision,
        input_data=_agent_input(input_example, 1),
        ordinal=1,
        include_exit_evidence=False,
    )

    inspection = _inspect_run(state_root, row, allowed_roots=(str(workspace.resolve()),))

    assert inspection.status == "needs_reconciliation"


def test_prestart_failure_with_agent_invocation_keeps_reconciliation_when_roots_change(
    tmp_path: Path,
) -> None:
    state_root, workspace, _repository, revision, input_example = _strict_state(tmp_path)
    added_root = tmp_path / "added-root"
    added_root.mkdir()
    active_roots = (str(workspace.resolve()), str(added_root.resolve()))
    _run_dir, row = _prepare_prestart_failure(
        state_root=state_root,
        workspace=workspace,
        revision=revision,
        input_data=_agent_input(input_example, 1),
        ordinal=1,
        allowed_roots=active_roots,
        saved_allowed_roots=(str(workspace.resolve()),),
        include_agent_invocation=True,
    )

    inspection = _inspect_run(state_root, row, allowed_roots=active_roots)

    assert inspection.status == "needs_reconciliation"
