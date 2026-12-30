from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx2 as httpx
import pytest
import yaml
from mcp import ClientSession

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.data_inspector import DataInspector, InspectionTarget
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointBindingMismatch
from codex_bridge.workflows.manager import (
    WorkflowManagerError,
    WorkflowWorkerManager,
    WorkflowWorkerStatus,
)
from codex_bridge.workflows.recovery_analyzer import RecoveryChildEvidence
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowService,
    WorkflowStartFailed,
)
from codex_bridge.workflows.strict_definition_repository import (
    StrictWorkflowDefinitionRepository,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore

_TOKEN = "d6-i5c2-test-token"
_DEFINITIONS = "/ui-api/control/workflow-definitions"
_WORKFLOWS = "/ui-api/control/workflows"
_I6_RECIPE = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d6-i6-acceptance-recipe"
)


def _sqlite_logical_snapshot(path: Path) -> tuple[str, dict[str, tuple[int, str]]]:
    source_uri = f"{path.resolve().as_uri()}?mode=ro"
    source = sqlite3.connect(source_uri, uri=True)
    snapshot = sqlite3.connect(":memory:")
    try:
        source.execute("PRAGMA query_only = ON")
        source.execute("BEGIN")
        source.backup(snapshot)
        schema = snapshot.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name, tbl_name"
        ).fetchall()
        table_snapshots: dict[str, tuple[int, str]] = {}
        for (table_name,) in snapshot.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ):
            quoted_name = '"' + table_name.replace('"', '""') + '"'
            rows = snapshot.execute(f"SELECT * FROM {quoted_name}").fetchall()
            encoded_rows = []
            for row in rows:
                encoded_row = []
                for value in row:
                    if isinstance(value, bytes):
                        encoded_row.append(
                            {
                                "type": "blob",
                                "length": len(value),
                                "sha256": hashlib.sha256(value).hexdigest(),
                            }
                        )
                    else:
                        encoded_row.append({"type": type(value).__name__, "value": value})
                encoded_rows.append(
                    json.dumps(
                        encoded_row,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                )
            encoded_rows.sort()
            rows_digest = hashlib.sha256("\n".join(encoded_rows).encode("utf-8")).hexdigest()
            table_snapshots[table_name] = (len(rows), rows_digest)
        logical_snapshot = {
            "schema": schema,
            "tables": [
                (name, row_count, rows_digest)
                for name, (row_count, rows_digest) in sorted(table_snapshots.items())
            ],
        }
        logical_digest = hashlib.sha256(
            json.dumps(
                logical_snapshot,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return logical_digest, table_snapshots
    finally:
        snapshot.close()
        source.close()


def _is_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-shm", "-journal"):
        if not path.name.endswith(suffix):
            continue
        database_path = Path(str(path)[: -len(suffix)])
        if not database_path.is_file():
            return False
        with database_path.open("rb") as database_file:
            return database_file.read(16) == b"SQLite format 3\x00"
    return False


def _projection_state_snapshot(
    state_root: Path,
) -> tuple[dict[str, str], dict[str, tuple[str, str, dict[str, tuple[int, str]]]]]:
    file_digests: dict[str, str] = {}
    sqlite_digests: dict[str, tuple[str, str, dict[str, tuple[int, str]]]] = {}
    for path in sorted(state_root.rglob("*")):
        if not path.is_file() or _is_sqlite_sidecar(path):
            continue
        relative_path = path.relative_to(state_root).as_posix()
        with path.open("rb") as file_handle:
            header = file_handle.read(16)
        raw_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if header == b"SQLite format 3\x00":
            logical_digest, table_snapshots = _sqlite_logical_snapshot(path)
            sqlite_digests[relative_path] = (raw_digest, logical_digest, table_snapshots)
        else:
            file_digests[relative_path] = raw_digest
    return file_digests, sqlite_digests


def _ped_checkpoint_snapshots(
    state_root: Path,
) -> dict[str, dict[str, tuple[int, str]]]:
    snapshots: dict[str, dict[str, tuple[int, str]]] = {}
    for path in sorted(state_root.rglob("execution_checkpoints.sqlite")):
        logical_digest, table_snapshots = _sqlite_logical_snapshot(path)
        assert logical_digest
        snapshots[path.relative_to(state_root).as_posix()] = {
            table_name: table_snapshots[table_name]
            for table_name in ("node_invocations", "checkpoints", "evidence_refs", "payloads")
        }
    return snapshots


def _i6_recipe_source(variant: str, filename: str, *, child_id: str | None = None) -> str:
    source = (_I6_RECIPE / variant / filename).read_text(encoding="utf-8")
    if child_id is not None:
        source = source.replace("__CHILD_DEFINITION_ID__", child_id)
    return source


def _i6_recipe_contract(variant: str, filename: str) -> dict[str, Any]:
    return json.loads((_I6_RECIPE / variant / filename).read_text(encoding="utf-8"))


class _ReadyBridge:
    app_server_ready = True
    app_server_os_pid = 12345


class _TaskMcpRuntime:
    def __init__(self, workflow_service: WorkflowService) -> None:
        self.workflow_service = workflow_service
        self.bridge = SimpleNamespace()

    async def start(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


@asynccontextmanager
async def _task_mcp_client(app: Any) -> AsyncIterator[ClientSession]:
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


def _assert_ped_inspection(
    inspector: DataInspector, target: InspectionTarget, children: tuple[RecoveryChildEvidence, ...]
) -> None:
    # The latest saved revision is 2, but this run pinned the original graph.
    (summary,) = inspector.list_invocations(target, node_pointer="/do/3/summarize_revision_one")
    assert summary.definition_revision == 1
    result = inspector.inspect(target, summary)
    assert result.post is not None
    assert result.post.value.value["verdicts"] == ["NG", "OK"]
    calls = inspector.list_invocations(target, node_pointer="/do/2/repair-loop/do/1/repair-child")
    assert [call.iteration_vector for call in calls] == [(0,), (1,)]
    outputs = [inspector.inspect(target, call).post for call in calls]
    assert [post.value.value["verdict"] for post in outputs if post is not None] == ["NG", "OK"]

    verdicts = {}
    for child in children:
        selected = replace(target, execution_id=child.child_execution_id)
        (node,) = inspector.list_invocations(selected, node_pointer="/do/2/result")
        data = inspector.inspect(selected, node)
        assert data.post is not None
        assert data.post.source.binding.workflow_id == child.child_workflow_id
        assert data.post.source.binding.run_id == target.run_id
        assert data.post.source.invocation.execution_id == child.child_execution_id
        assert data.pre.value.value["optional"] == "default"
        verdicts[data.pre.value.value["attempt"]] = data.post.value.value["verdict"]
        assert inspector.read_source(data.post.source) == data.post
        sibling = next(item for item in children if item != child)
        with pytest.raises(ExecutionCheckpointBindingMismatch):
            inspector.inspect(replace(target, execution_id=sibling.child_execution_id), node)
        with pytest.raises(ExecutionCheckpointBindingMismatch):
            inspector.inspect(target, node)
    assert verdicts == {1: "NG", 2: "OK"}
    with pytest.raises(ExecutionCheckpointBindingMismatch):
        inspector.list_invocations(replace(target, execution_id="unknown-child"))


async def _assert_child_profile_imports(
    service: WorkflowService,
    root_id: str,
    child_id: str,
    workflow_id: str,
    run_id: str,
    children: tuple[RecoveryChildEvidence, ...],
) -> None:
    profile = {"definition_id": root_id, "profile_id": "child-fixtures"}
    for index, child in enumerate(children):
        target = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "execution_id": child.child_execution_id,
        }
        listed = await service.workflow_debug(
            "invocations", {**target, "node_pointer": "/do/2/result"}
        )
        assert listed["definition_id"] == root_id
        assert listed["definition_revision"] == 1
        (invocation,) = listed["items"]
        inspected = await service.workflow_debug("inspect", {**target, "invocation": invocation})
        assert "error" not in inspected, inspected
        saved = await service.workflow_debug(
            "save",
            {
                **profile,
                "definition_revision": 1,
                "expected_revision": index,
                "mutation_id": f"child-pin-{index}",
                "change": {"action": "import", "source": inspected["post"]["source"]},
            },
        )
        assert "error" not in saved, saved
        assert saved["revision"] == index + 1

    result = await service.workflow_debug("profile", profile)
    assert len(result["pins"]) == 2
    verdicts = {}
    for pin in result["pins"].values():
        assert pin["definition_id"] == child_id
        assert pin["definition_revision"] == 1
        assert pin["source"]["target"]["run_id"] == run_id
        assert pin["address"]["kind"] == "POST"
        assert pin["address"]["node_pointer"] == "/do/2/result"
        (call,) = pin["address"]["calls"]
        assert call["node_pointer"] == "/do/2/repair-loop/do/1/repair-child"
        (iteration,) = call["iteration_vector"]
        verdicts[iteration] = pin["value"]["verdict"]
    assert verdicts == {0: "NG", 1: "OK"}

    for child in children:
        selected_target = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "execution_id": child.child_execution_id,
        }
        listed = await service.workflow_debug(
            "invocations", {**selected_target, "node_pointer": "/do/2/result"}
        )
        (invocation,) = listed["items"]
        preview = await service.workflow_debug(
            "preview",
            {
                **selected_target,
                "profile_id": "child-fixtures",
                "profile_revision": len(children),
                "mode": "single",
                "invocation": invocation,
            },
        )
        assert "error" not in preview, preview
        (planned,) = preview["items"]
        assert planned["action"] == "skip_candidate"
        (call,) = planned["call_path"]
        assert call["node_pointer"] == "/do/2/repair-loop/do/1/repair-child"
        assert call["iteration_vector"] in ([0], [1])

    root_target = {"workflow_id": workflow_id, "run_id": run_id}
    parent_calls = await service.workflow_debug(
        "invocations",
        {**root_target, "node_pointer": "/do/2/repair-loop/do/1/repair-child"},
    )
    assert len(parent_calls["items"]) == len(children)
    parent_preview = await service.workflow_debug(
        "preview",
        {
            **root_target,
            "profile_id": "child-fixtures",
            "profile_revision": len(children),
            "mode": "single",
            "invocation": parent_calls["items"][0],
        },
    )
    assert "error" not in parent_preview, parent_preview
    (parent_call,) = parent_preview["items"]
    assert parent_call["action"] == "reuse"
    assert parent_call["state_evidence"]["checks"]["side_effect"]["status"] == "verified"


def _contract(*, child: bool = False) -> dict[str, Any]:
    from codex_bridge.workflows.contracts import DRAFT_2020_12

    if child:
        return {
            "contract_version": 1,
            "input_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "optional": {"type": "string", "default": "default"},
                },
                "required": ["item"],
                "additionalProperties": False,
            },
            "output_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "properties": {
                    "accepted": {"type": "boolean"},
                    "item": {"type": "string"},
                    "optional": {"type": "string"},
                },
                "required": ["accepted", "item", "optional"],
                "additionalProperties": False,
            },
            "variables": [],
        }
    return {
        "contract_version": 1,
        "input_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}}},
            "required": ["items"],
            "additionalProperties": False,
        },
        "output_schema": {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"accepted": {"type": "boolean"}, "seen": {"type": "integer"}},
            "required": ["accepted", "seen"],
            "additionalProperties": False,
        },
        "variables": [],
    }


def _yaml(name: str, tasks: list[dict[str, Any]]) -> str:
    return yaml.safe_dump(
        {
            "document": {
                "dsl": "1.0.3",
                "namespace": "codexbridge",
                "name": name,
                "version": "1.0.0",
            },
            "evaluate": {"language": "jq", "mode": "strict"},
            "do": tasks,
        },
        sort_keys=False,
        allow_unicode=True,
    )


def _child_yaml(name: str = "i5c2-child") -> str:
    return _yaml(
        name,
        [
            {
                "result": {
                    "set": {
                        "accepted": True,
                        "item": "${ .item }",
                        "optional": "${ .optional }",
                    }
                }
            }
        ],
    )


def _root_yaml(child_id: str, *, name: str = "i5c2-root") -> str:
    call = {
        "call": "codexbridge-workflow",
        "with": {
            "definition_id": child_id,
            "revision": 1,
            "input": {"item": "${ $item }"},
        },
    }
    return _yaml(
        name,
        [
            {
                "items_loop": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [
                        {"invoke_child": call},
                        {"invoke_child_again": call},
                    ],
                }
            },
            {
                "summarize": {
                    "set": {
                        "accepted": '${ all(.[]; .accepted and .optional == "default") }',
                        "seen": "${ length }",
                    }
                }
            },
        ],
    )


def _agent_task(name: str) -> dict[str, Any]:
    return {
        name: {
            "call": "codexbridge-agent",
            "with": {
                "operation": "invoke",
                "provider": "codex",
                "target": "default",
                "session": {"mode": "new"},
                "prompt": f"Fake request for {name}.",
                "bindings": {},
                "options": {},
                "response": {"format": "text"},
                "wait": True,
            },
        }
    }


def _config(tmp_path: Path, *, enable_d6: bool) -> BridgeConfig:
    config = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),),
        environ={},
        config_data={},
    )
    return replace(
        config,
        ui_port=18001,
        control_token=_TOKEN,
        workflow_strict_runtime_enabled=True,
        workflow_strict_child_workflows_enabled=enable_d6,
    )


def _authorized() -> dict[str, str]:
    return {"authorization": f"Bearer {_TOKEN}"}


@pytest.mark.asyncio
async def test_saved_d6_api_runs_native_worker_and_projects_terminal_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.console.workflow_definition_graph_edit import rename_graph_task
    from codex_bridge.console.workflow_definition_graph_model import (
        parse_workflow_definition_graph,
    )
    from codex_bridge.workflows import d6_node_observation_reader as observation_reader_module
    from codex_bridge.workflows import d6_tree_projection as tree_projection_module
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.d6_tree_projection import (
        D6RootWorkerObservationV1,
        project_d6_tree_status,
    )
    from codex_bridge.workflows.task_projection import (
        project_workflow_task_events,
        project_workflow_tasks,
    )

    performance: dict[str, dict[str, float | int]] = {}

    def record_http_sample(name: str, started_at: float, response: httpx.Response) -> None:
        performance[name] = {
            "elapsed_ms": round((time.perf_counter() - started_at) * 1000, 3),
            "response_bytes": len(response.content),
        }

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    app = create_ui_app(
        _ReadyBridge(),
        ActivityStore(),
        _config(tmp_path, enable_d6=True),
        workflow_service=service,
        workflow_definitions=repository,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 2345))
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://localhost",
        ) as client:
            child_response = await client.post(
                _DEFINITIONS,
                headers=_authorized(),
                json={
                    "mutation_request_id": "d6-i5c2-child-create-01",
                    "source_yaml": _i6_recipe_source("pure", "child.yaml"),
                    "max_live_codex_jobs": 1,
                    "contract": _i6_recipe_contract("pure", "child-contract.json"),
                },
            )
            assert child_response.status_code == 201, child_response.text
            child_id = child_response.json()["definition_id"]
            root_source_original = _i6_recipe_source("pure", "root.yaml", child_id=child_id)
            root_contract = _i6_recipe_contract("pure", "root-contract.json")
            root_graph = parse_workflow_definition_graph(root_source_original)
            assert root_graph.error is None
            root_edit = rename_graph_task(
                root_graph,
                "/do/3/summarize",
                "summarize_revision_one",
                current_source=root_source_original,
            )
            assert root_edit.error is None and root_edit.source is not None
            root_source = root_edit.source
            root_validation = await client.post(
                f"{_DEFINITIONS}/validate",
                headers=_authorized(),
                json={
                    "source_yaml": root_source,
                    "max_live_codex_jobs": 1,
                    "contract": root_contract,
                },
            )
            assert root_validation.status_code == 200, root_validation.text
            assert root_validation.json()["valid"] is True
            root_response = await client.post(
                _DEFINITIONS,
                headers=_authorized(),
                json={
                    "mutation_request_id": "d6-i5c2-root-create-01",
                    "source_yaml": root_source,
                    "max_live_codex_jobs": 1,
                    "contract": root_contract,
                },
            )
            assert root_response.status_code == 201, root_response.text
            root = root_response.json()
            root_id = root["definition_id"]

            revision_two_graph = parse_workflow_definition_graph(root_source)
            assert revision_two_graph.error is None
            revision_two_edit = rename_graph_task(
                revision_two_graph,
                "/do/3/summarize_revision_one",
                "summarize_revision_two",
                current_source=root_source,
            )
            assert revision_two_edit.error is None and revision_two_edit.source is not None
            revision_two_validation = await client.post(
                f"{_DEFINITIONS}/validate",
                headers=_authorized(),
                json={
                    "source_yaml": revision_two_edit.source,
                    "max_live_codex_jobs": 1,
                    "contract": root_contract,
                },
            )
            assert revision_two_validation.status_code == 200, revision_two_validation.text
            assert revision_two_validation.json()["valid"] is True
            updated = await client.put(
                f"{_DEFINITIONS}/{root_id}",
                headers={**_authorized(), "if-match": root["etag"]},
                json={
                    "mutation_request_id": "d6-i5c2-root-update-01",
                    "source_yaml": revision_two_edit.source,
                    "max_live_codex_jobs": 1,
                    "contract": root_contract,
                },
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["revision"] == 2

            disabled_manager = WorkflowWorkerManager(
                state_root=state_root,
                allowed_roots=(str(tmp_path),),
                enable_isolated_strict_runtime=True,
                enable_strict_child_workflows=False,
            )
            disabled_service = WorkflowService(
                disabled_manager,
                codex_bridge_port=18001,
                enable_isolated_strict_runtime=True,
                enable_strict_child_workflows=False,
            )
            disabled_app = create_ui_app(
                _ReadyBridge(),
                ActivityStore(),
                _config(tmp_path, enable_d6=False),
                workflow_service=disabled_service,
                workflow_definitions=repository,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=disabled_app, client=("127.0.0.1", 2345)),
                base_url="http://localhost",
            ) as disabled_client:
                denied = await disabled_client.post(
                    _DEFINITIONS,
                    headers=_authorized(),
                    json={
                        "mutation_request_id": "d6-i5c2-default-deny",
                        "source_yaml": _root_yaml(child_id, name="disabled-root"),
                        "max_live_codex_jobs": 1,
                        "contract": _contract(),
                    },
                )
                assert denied.status_code == 400
                disabled_start = await disabled_client.post(
                    f"{_DEFINITIONS}/{root_id}/runs",
                    headers=_authorized(),
                    json={
                        "client_request_id": "d6-i5c2-disabled-start-01",
                        "revision": 1,
                        "workspace_root": str(workspace),
                        "input": {"items": ["must-not-run"]},
                    },
                )
                assert disabled_start.status_code == 503, disabled_start.text
                assert StrictWorkflowRequestStore(state_root).inspect().request_count == 0
                assert len([p for p in state_root.iterdir() if p.name.startswith("run-")]) == 0
            await disabled_manager.shutdown()

            sample_started = time.perf_counter()
            listed = await client.get(_DEFINITIONS, headers=_authorized())
            record_http_sample("definition_list", sample_started, listed)
            sample_started = time.perf_counter()
            graph_response = await client.get(
                f"{_DEFINITIONS}/{root_id}/graph?revision=1",
                headers=_authorized(),
            )
            record_http_sample("definition_graph_revision_1", sample_started, graph_response)
            detail = await client.get(f"{_DEFINITIONS}/{root_id}", headers=_authorized())
            exact = await client.get(f"{_DEFINITIONS}/{root_id}/revisions/1", headers=_authorized())
            assert listed.status_code == graph_response.status_code == 200
            assert detail.status_code == exact.status_code == 200
            assert len(listed.json()["definitions"]) == 2
            assert graph_response.json()["revision"] == 1
            assert graph_response.json()["graph"]["nodes"]
            assert detail.json()["revision"] == 2
            assert exact.json()["revision"] == 1

            # A saved pin must have no effect on a normal Full run.
            address = {
                "calls": [],
                "kind": "PRE",
                "node_pointer": "/do/0/initialize-count",
                "iteration_vector": [],
                "ordinal": 1,
                "scope": "do",
            }
            pin = await service.workflow_debug(
                "save",
                {
                    "definition_id": root_id,
                    "definition_revision": 1,
                    "profile_id": "default",
                    "expected_revision": 0,
                    "mutation_id": "default-pin",
                    "change": {
                        "action": "pin",
                        "address": address,
                        "value": {"items": ["IGNORED"]},
                    },
                },
            )
            assert "error" not in pin, pin
            assert pin["revision"] == 1

            started = await client.post(
                f"{_DEFINITIONS}/{root_id}/runs",
                headers=_authorized(),
                json={
                    "client_request_id": "d6-i5c2-native-run-0001",
                    "revision": 1,
                    "workspace_root": str(workspace),
                    "input": {"items": ["NG", "OK"]},
                },
            )
            assert started.status_code == 202, started.text
            run = started.json()
            workflow_id = run["workflow_id"]
            run_id = run["run_id"]
            result_response = None
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                result_response = await client.get(
                    f"{_WORKFLOWS}/{workflow_id}/result",
                    headers=_authorized(),
                )
                if result_response.status_code != 202:
                    break
                await asyncio.sleep(0.1)
            assert result_response is not None, "result endpoint was not queried"
            assert result_response.status_code == 200, result_response.text
            assert result_response.json()["status"] == "succeeded"
            assert result_response.json()["result"] == {
                "accepted": True,
                "seen": 2,
                "verdicts": ["NG", "OK"],
            }
            ped_database = state_root / run_id / "execution_checkpoints.sqlite"
            assert ped_database.is_file()
            with sqlite3.connect(ped_database) as connection:
                ped_binding = connection.execute(
                    "SELECT run_id, workflow_id, execution_id FROM run_binding"
                ).fetchone()
            assert ped_binding == (run_id, workflow_id, run_id)

            detail_run = await client.get(f"{_WORKFLOWS}/{workflow_id}", headers=_authorized())
            listed_runs = await client.get(_WORKFLOWS, headers=_authorized())
            replay = await client.post(
                f"{_DEFINITIONS}/{root_id}/runs",
                headers=_authorized(),
                json={
                    "client_request_id": "d6-i5c2-native-run-0001",
                    "revision": 1,
                    "workspace_root": str(workspace),
                    "input": {"items": ["NG", "OK"]},
                },
            )
            assert detail_run.status_code == 200
            assert detail_run.json()["status"] == "succeeded"
            assert any(
                item["workflow_id"] == workflow_id for item in listed_runs.json()["workflows"]
            )
            no_agent_invocations = await client.get(
                f"{_WORKFLOWS}/{workflow_id}/agent-invocations",
                headers=_authorized(),
            )
            assert no_agent_invocations.status_code == 404, no_agent_invocations.text
            assert replay.status_code == 202
            assert replay.json()["run_id"] == run_id
            assert len([p for p in state_root.iterdir() if p.name.startswith("run-")]) == 1

        with sqlite3.connect(state_root / run_id / "dbos.sqlite") as connection:
            rows = connection.execute(
                "SELECT workflow_uuid, status, parent_workflow_id "
                "FROM workflow_status ORDER BY workflow_uuid"
            ).fetchall()
        assert len(rows) == 3
        root_rows = [row for row in rows if row[2] is None]
        assert len(root_rows) == 1 and root_rows[0][1] == "SUCCESS"
        assert all(row[1] == "SUCCESS" for row in rows)
        with sqlite3.connect(state_root / run_id / "child-invocations.sqlite") as connection:
            receipt_count = connection.execute("SELECT COUNT(*) FROM child_receipts").fetchone()[0]
        assert receipt_count == 2

        from codex_bridge.workflows.recovery_analyzer import RecoveryAnalyzer

        reservation = StrictWorkflowRequestStore(state_root).read_binding(run_id)
        assert reservation is not None
        recovery_before = _projection_state_snapshot(state_root)
        recovery = RecoveryAnalyzer(state_root, (str(tmp_path),)).analyze(
            run_id,
            expected_workflow_id=workflow_id,
            expected_request_digest=reservation.request_digest,
        )
        _assert_ped_inspection(
            DataInspector(state_root, (str(tmp_path),)),
            InspectionTarget(run_id, workflow_id, reservation.request_digest, run_id),
            recovery.children,
        )
        recovery_after = _projection_state_snapshot(state_root)
        assert recovery_after == recovery_before
        target = {"workflow_id": workflow_id, "run_id": run_id}
        first = await service.workflow_debug("invocations", {**target, "limit": 1})
        data = await service.workflow_debug("inspect", {**target, "invocation": first["items"][0]})
        assert data["address"] == address
        assert data["pre"]["value"] == {"items": ["NG", "OK"]}
        assert data["pre"]["origin"] == "EXECUTED"
        original_run = _projection_state_snapshot(state_root / run_id)
        await _assert_child_profile_imports(
            service, root_id, child_id, workflow_id, run_id, recovery.children
        )
        assert _projection_state_snapshot(state_root / run_id) == original_run
        assert recovery.run_format_version == 3
        assert recovery.binding_status == "verified"
        assert recovery.dbos_status == "SUCCESS"
        assert recovery.existing_run_continuation.status == "NOT_ELIGIBLE"
        assert recovery.derived_checkpoint_restoration.status == "UNKNOWN"
        assert len(recovery.children) == receipt_count
        assert all(child.receipt_status == "verified" for child in recovery.children)
        assert all(child.ped_status == "verified" for child in recovery.children)
        receipt_findings = [
            item for item in recovery.evidence if item.evidence_type == "d6-child-ledger-receipt"
        ]
        dbos_child_findings = [
            item for item in recovery.evidence if item.evidence_type == "d6-child-dbos-workflow"
        ]
        assert len(receipt_findings) == receipt_count
        assert all(item.status == "verified" for item in receipt_findings)
        assert len(dbos_child_findings) == receipt_count
        assert all(item.status == "verified" for item in dbos_child_findings)
        receipt_by_checkpoint = {
            (item.invocation_id, item.node_pointer): item for item in receipt_findings
        }
        dbos_by_checkpoint = {
            (item.invocation_id, item.node_pointer): item for item in dbos_child_findings
        }
        assert receipt_by_checkpoint.keys() == dbos_by_checkpoint.keys()
        assert all(
            receipt_by_checkpoint[key].digest_sha256 != dbos_by_checkpoint[key].digest_sha256
            for key in receipt_by_checkpoint
        )

        original_record = manager._records[run_id]
        assert original_record.exit_task is not None
        await asyncio.wait_for(asyncio.shield(original_record.exit_task), timeout=20)
        initial_sync_tasks = tuple(manager._lifecycle_sync_tasks)
        if initial_sync_tasks:
            await asyncio.wait_for(asyncio.gather(*initial_sync_tasks), timeout=30)
        dbos_database = state_root / run_id / "dbos.sqlite"
        with sqlite3.connect(dbos_database) as connection:
            original_child_outputs = dict(
                connection.execute(
                    "SELECT s.workflow_uuid, o.output "
                    "FROM workflow_status AS s "
                    "JOIN workflow_output AS o ON o.workflow_uuid = s.workflow_uuid "
                    "WHERE s.parent_workflow_id = ?",
                    (workflow_id,),
                ).fetchall()
            )
        assert len(original_child_outputs) == receipt_count
        try:
            for child_workflow_id, replacement in (
                (next(iter(original_child_outputs)), None),
                (next(iter(original_child_outputs)), json.dumps("tampered-native-result")),
            ):
                with sqlite3.connect(dbos_database) as connection:
                    connection.execute(
                        "UPDATE workflow_output SET output = ? WHERE workflow_uuid = ?",
                        (replacement, child_workflow_id),
                    )
                unavailable = RecoveryAnalyzer(state_root, (str(tmp_path),)).analyze(
                    run_id,
                    expected_workflow_id=workflow_id,
                    expected_request_digest=reservation.request_digest,
                )
                unavailable_dbos = [
                    item
                    for item in unavailable.evidence
                    if item.evidence_type == "d6-child-dbos-workflow"
                ]
                independently_verified_receipts = [
                    item
                    for item in unavailable.evidence
                    if item.evidence_type == "d6-child-ledger-receipt"
                ]
                assert len(unavailable_dbos) == receipt_count
                assert all(item.status != "verified" for item in unavailable_dbos)
                assert any(item.status == "unavailable" for item in unavailable_dbos)
                assert len(independently_verified_receipts) == receipt_count
                assert all(item.status == "verified" for item in independently_verified_receipts)
                with sqlite3.connect(dbos_database) as connection:
                    connection.execute(
                        "UPDATE workflow_output SET output = ? WHERE workflow_uuid = ?",
                        (original_child_outputs[child_workflow_id], child_workflow_id),
                    )
        finally:
            with sqlite3.connect(dbos_database) as connection:
                for child_workflow_id, output in original_child_outputs.items():
                    connection.execute(
                        "UPDATE workflow_output SET output = ? WHERE workflow_uuid = ?",
                        (output, child_workflow_id),
                    )
        with sqlite3.connect(state_root / "requests.sqlite") as connection:
            initial_request_state = connection.execute(
                "SELECT state FROM workflow_requests WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        assert initial_request_state == "succeeded"

        files_before_projection = _projection_state_snapshot(state_root)
        ped_before_projection = _ped_checkpoint_snapshots(state_root)

        def assert_projection_state_unchanged(
            after: tuple[
                dict[str, str],
                dict[str, tuple[str, str, dict[str, tuple[int, str]]]],
            ],
        ) -> None:
            before_files, before_sqlite = files_before_projection
            after_files, after_sqlite = after
            assert after_files == before_files
            assert after_sqlite.keys() == before_sqlite.keys()
            for relative_path, (
                before_bytes,
                before_logical,
                before_tables,
            ) in before_sqlite.items():
                after_bytes, after_logical, after_tables = after_sqlite[relative_path]
                # A WAL checkpoint may rewrite the main file while preserving all SQL contents.
                if before_bytes != after_bytes:
                    assert before_logical == after_logical, relative_path
                assert after_logical == before_logical, relative_path
                assert after_tables == before_tables, relative_path
            assert _ped_checkpoint_snapshots(state_root) == ped_before_projection

        original_reader = observation_reader_module.read_d6_node_observation_journal_v1
        reader_calls = 0

        def count_journal_reads(*args: Any, **kwargs: Any) -> Any:
            nonlocal reader_calls
            reader_calls += 1
            return original_reader(*args, **kwargs)

        monkeypatch.setattr(
            observation_reader_module,
            "read_d6_node_observation_journal_v1",
            count_journal_reads,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 2345)),
            base_url="http://localhost",
        ) as task_client:
            sample_started = time.perf_counter()
            tasks_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/tasks",
                headers=_authorized(),
            )
            record_http_sample("tasks_v1", sample_started, tasks_response)
            files_after_first_tasks = _projection_state_snapshot(state_root)
            repeated_tasks_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/tasks",
                headers=_authorized(),
            )
            files_after_second_tasks = _projection_state_snapshot(state_root)
            events_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/task-events?after_id=9&limit=7",
                headers=_authorized(),
            )
            assert reader_calls == 0
            sample_started = time.perf_counter()
            tasks_v2_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/tasks?projection_version=2",
                headers=_authorized(),
            )
            record_http_sample("tasks_v2_first", sample_started, tasks_v2_response)
            sample_started = time.perf_counter()
            repeated_tasks_v2_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/tasks?projection_version=2",
                headers=_authorized(),
            )
            record_http_sample("tasks_v2_repeat", sample_started, repeated_tasks_v2_response)
            sample_started = time.perf_counter()
            events_v2_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/task-events?projection_version=2&after_id=0&limit=7",
                headers=_authorized(),
            )
            record_http_sample("events_v2_first_page", sample_started, events_v2_response)
            events_v2_first = events_v2_response.json()
            sample_started = time.perf_counter()
            events_v2_next_response = await task_client.get(
                f"{_WORKFLOWS}/{workflow_id}/task-events?projection_version=2"
                f"&after_id={events_v2_first['next_after_id']}&limit=7",
                headers=_authorized(),
            )
            record_http_sample("events_v2_next_page", sample_started, events_v2_next_response)
            files_after_events = _projection_state_snapshot(state_root)

        assert tasks_response.status_code == 200, tasks_response.text
        assert repeated_tasks_response.status_code == 200, repeated_tasks_response.text
        assert events_response.status_code == 200, events_response.text
        assert tasks_v2_response.status_code == 200, tasks_v2_response.text
        assert events_v2_response.status_code == 200, events_v2_response.text
        assert events_v2_next_response.status_code == 200, events_v2_next_response.text
        assert repeated_tasks_v2_response.status_code == 200
        assert reader_calls == 4
        assert_projection_state_unchanged(files_after_first_tasks)
        assert_projection_state_unchanged(files_after_second_tasks)
        assert_projection_state_unchanged(files_after_events)
        tasks_v2 = tasks_v2_response.json()
        repeated_tasks_v2 = repeated_tasks_v2_response.json()
        events_v2 = events_v2_response.json()
        events_v2_next = events_v2_next_response.json()
        assert tasks_v2["snapshot_version"] == repeated_tasks_v2["snapshot_version"]
        assert tasks_v2["schema_version"] == 2
        assert tasks_v2["root_definition_id"] == root_id
        assert tasks_v2["root_definition_revision"] == 1
        assert tasks_v2["workflow_status"] == "succeeded"
        assert tasks_v2["nodes"] and tasks_v2["edges"]
        assert all(node["state"] == "unknown" for node in tasks_v2["nodes"])
        assert len(tasks_v2["execution_scopes"]) == 3
        assert tasks_v2["execution_scopes"][0]["execution_id"] == run_id
        child_scopes = [scope for scope in tasks_v2["execution_scopes"] if scope["kind"] == "child"]
        assert len(child_scopes) == 2
        assert all(scope["state"] == "receipt_verified" for scope in child_scopes)
        assert all(scope["parent"]["execution_id"] == run_id for scope in child_scopes)
        assert tasks_v2["execution_coverage"] == "partial"
        assert tasks_v2["record_counts"]["attempts"]["total"] == 3
        assert tasks_v2["record_counts"]["node_executions"]["returned"] == 22
        assert (
            len(json.dumps(tasks_v2, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            <= 256 * 1024
        )
        assert "attributes" not in json.dumps(tasks_v2)
        assert events_v2["schema_version"] == 2
        assert len(events_v2["events"]) == 7
        assert events_v2["events"][0]["source"] == "node_observation"
        assert events_v2["journal_summary"]["accepted_event_count"] == 57
        assert events_v2["journal_summary"]["accepted_attempt_count"] == 3
        assert events_v2["next_after_id"] == events_v2["events"][-1]["event_id"]
        assert events_v2["has_more"] is True
        assert events_v2_next["schema_version"] == 2
        assert len(events_v2_next["events"]) == 7
        assert events_v2_next["next_after_id"] == events_v2_next["events"][-1]["event_id"]
        assert events_v2_next["next_after_id"] > events_v2["next_after_id"]
        performance["dataset"] = {
            "definition_count": len(listed.json()["definitions"]),
            "definition_graph_nodes": len(graph_response.json()["graph"]["nodes"]),
            "tasks_v1_nodes": len(tasks_response.json()["nodes"]),
            "tasks_v2_occurrences": tasks_v2["record_counts"]["node_executions"]["total"],
            "attempts": tasks_v2["record_counts"]["attempts"]["total"],
            "events_total": events_v2["journal_summary"]["accepted_event_count"],
            "events_v2_page_1": len(events_v2["events"]),
            "events_v2_page_2": len(events_v2_next["events"]),
        }
        (tmp_path / "d8-i7-performance.json").write_text(
            json.dumps(performance, sort_keys=True),
            encoding="utf-8",
        )
        from codex_bridge.console.workflow_execution_projection import (
            normalize_execution_events_page,
            normalize_execution_snapshot,
        )

        execution_snapshot = normalize_execution_snapshot(workflow_id, tasks_v2)
        assert execution_snapshot is not None
        assert len(execution_snapshot.attempts) == 3
        assert len(execution_snapshot.occurrences) == 22
        parsed_events = normalize_execution_events_page(execution_snapshot, 0, events_v2)
        assert parsed_events is not None
        assert len(parsed_events.events) == 7
        assert not any(value in json.dumps(tasks_v2) for value in ('"NG"', '"OK"'))
        assert not any(value in json.dumps(events_v2) for value in ('"NG"', '"OK"'))
        mcp_app = create_app(
            replace(_config(tmp_path, enable_d6=True), workflow_mcp_permissions=("read",)),
            runtime_factory=lambda _config: _TaskMcpRuntime(service),
        )
        async with _task_mcp_client(mcp_app) as mcp_client:
            mcp_tasks = await mcp_client.call_tool(
                "workflow_run_tasks",
                {"workflow_id": workflow_id, "projection_version": 2},
            )
            mcp_events = await mcp_client.call_tool(
                "workflow_run_events",
                {
                    "workflow_id": workflow_id,
                    "projection_version": 2,
                    "after_id": 0,
                    "limit": 7,
                },
            )
        assert mcp_tasks.structured_content == tasks_v2
        assert mcp_events.structured_content == events_v2
        wire_fixture = tmp_path / "d8-i7-execution-wire.json"
        wire_fixture.write_text(
            json.dumps(
                {"workflow_id": workflow_id, "tasks": tasks_v2, "events": events_v2},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        qt_reader = textwrap.dedent(
            """
            import json
            import sys
            from pathlib import Path
            from PySide6.QtWidgets import QApplication
            from codex_bridge.console.workflow_execution_v2_widget import (
                WorkflowExecutionV2Widget,
            )

            fixture = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
            app = QApplication([])
            widget = WorkflowExecutionV2Widget()
            assert widget.set_snapshot(fixture["workflow_id"], fixture["tasks"])
            page = widget.set_events(0, fixture["events"])
            assert page is not None
            widget.show()
            app.processEvents()
            snapshot = widget.snapshot
            assert snapshot is not None
            print("I7A_UI_RENDER=" + json.dumps({
                "attempts": len(snapshot.attempts),
                "occurrences": len(snapshot.occurrences),
                "events": widget.event_list.count(),
            }))
            widget.close()
            app.processEvents()
            """
        )
        qt_env = os.environ.copy()
        qt_env["QT_QPA_PLATFORM"] = "offscreen"
        source_path = str(Path(__file__).resolve().parents[1] / "src")
        qt_env["PYTHONPATH"] = os.pathsep.join(
            path for path in (source_path, qt_env.get("PYTHONPATH", "")) if path
        )
        qt_process = subprocess.run(
            [sys.executable, "-c", qt_reader, str(wire_fixture)],
            cwd=Path(__file__).resolve().parents[1],
            env=qt_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert qt_process.returncode == 0, qt_process.stdout + qt_process.stderr
        rendered = next(
            json.loads(line.removeprefix("I7A_UI_RENDER="))
            for line in qt_process.stdout.splitlines()
            if line.startswith("I7A_UI_RENDER=")
        )
        assert rendered == {"attempts": 3, "occurrences": 22, "events": 7}
        assert reader_calls == 6
        assert_projection_state_unchanged(_projection_state_snapshot(state_root))
        tasks = tasks_response.json()
        assert tasks["schema_version"] == 1
        assert tasks["coverage"] == "partial"
        assert tasks["coverage_reason"] == "workflow_not_confirmed"
        assert tasks["run_format_version"] == 3
        assert tasks["contract_version"] == 1
        assert tasks["reason_code"] == "workflow_not_confirmed"
        assert tasks["nodes"] and tasks["edges"]
        assert "/do/3/summarize_revision_one" in {node["node_id"] for node in tasks["nodes"]}
        assert "/do/3/summarize_revision_two" not in {node["node_id"] for node in tasks["nodes"]}
        assert all(
            node["state"] == "unknown"
            and node["completion_observed"] is False
            and node["executions"] == []
            for node in tasks["nodes"]
        )
        assert "attributes" not in json.dumps(tasks)
        assert tasks["snapshot_version"] == repeated_tasks_response.json()["snapshot_version"]

        events = events_response.json()
        assert events["schema_version"] == 1
        assert events["coverage"] == "partial"
        assert events["coverage_reason"] == "workflow_not_confirmed"
        assert events["reason_code"] == "workflow_not_confirmed"
        assert events["events"] == []
        assert events["next_after_id"] == 9
        assert events["has_more"] is False
        assert events["latest_event_id"] == 0
        assert_projection_state_unchanged(_projection_state_snapshot(state_root))

        recovered_handle = await manager.start_worker(
            state_root / run_id,
            mode="recover",
            workspace_root=workspace,
            max_live_codex_jobs=1,
            strict_runtime=True,
            strict_child_workflows=True,
        )
        recovered_status = await recovered_handle.wait(timeout_seconds=20)
        assert recovered_status.state == "completed"
        assert recovered_status.returncode == 0
        assert (state_root / run_id / "recovery-worker.json").is_file()
        recovery_sync_tasks = tuple(manager._lifecycle_sync_tasks)
        if recovery_sync_tasks:
            await asyncio.wait_for(asyncio.gather(*recovery_sync_tasks), timeout=30)
        with sqlite3.connect(state_root / "requests.sqlite") as connection:
            recovered_request_state = connection.execute(
                "SELECT state FROM workflow_requests WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        assert recovered_request_state == "succeeded"
        with sqlite3.connect(state_root / run_id / "dbos.sqlite") as connection:
            recovered_rows = connection.execute(
                "SELECT workflow_uuid, status, parent_workflow_id "
                "FROM workflow_status ORDER BY workflow_uuid"
            ).fetchall()
        assert recovered_rows == rows
        with sqlite3.connect(state_root / run_id / "child-invocations.sqlite") as connection:
            recovered_receipt_count = connection.execute(
                "SELECT COUNT(*) FROM child_receipts"
            ).fetchone()[0]
        assert recovered_receipt_count == receipt_count
        recovered_tasks_v2 = await service.get_workflow_tasks(workflow_id, projection_version=2)
        assert recovered_tasks_v2["workflow_status"] == "succeeded"
        # This second recovery happens after every root/child workflow has
        # checkpointed SUCCESS, so no Interpreter re-entry is expected.
        assert (
            recovered_tasks_v2["record_counts"]["attempts"]["total"]
            == tasks_v2["record_counts"]["attempts"]["total"]
        )
        recovered_attempt_ids = {item["attempt_id"] for item in recovered_tasks_v2["attempts"]}
        assert len(recovered_attempt_ids) == len(recovered_tasks_v2["attempts"])

        reopened_root = manager._verify_d6_run(
            state_root / run_id,
            historical_readonly=True,
            codex_bridge_port=None,
        )
        assert reopened_root.context.manifest.run_id == run_id

        request_row = service_module._find_request_base(state_root, "d6-i5c2-native-run-0001")
        assert request_row is not None
        run_dir = state_root / run_id
        status_path = run_dir / "worker-entry-status.json"
        terminal_path = run_dir / "d6-terminal.json"
        completed_status = status_path.read_bytes()
        terminal_bytes = terminal_path.read_bytes()
        fake_live_manager_status = WorkflowWorkerStatus(
            run_id=run_id,
            state="running",
            pid=os.getpid(),
            returncode=None,
            workflow_id=workflow_id,
        )

        def no_live_dbos_child(*_args: Any, **_kwargs: Any) -> D6RootWorkerObservationV1:
            return D6RootWorkerObservationV1(ownership_verified=False, alive=None)

        def live_root_worker(*_args: Any, **_kwargs: Any) -> D6RootWorkerObservationV1:
            return D6RootWorkerObservationV1(ownership_verified=True, alive=True)

        try:
            terminal_path.unlink()
            status_path.write_text(
                '{"state":"running","exit_code":null,"error_code":null}\n',
                encoding="utf-8",
            )
            physical_observation = service_module._d6_root_worker_observation(
                run_dir,
                request_row,
                fake_live_manager_status,
            )
            assert physical_observation.ownership_verified is False
            stale_status_inspection = service_module._inspect_d6_reserved_run(
                state_root,
                run_dir,
                request_row,
                (run_dir / "manifest.json").read_bytes(),
                updated_at=request_row.updated_at,
                worker_status=fake_live_manager_status,
            )
            assert stale_status_inspection.status == "needs_reconciliation"
            assert stale_status_inspection.result is None
            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    live_root_worker,
                )
                dbos_success_window = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=fake_live_manager_status,
                )
            assert dbos_success_window.status == "running"
            assert dbos_success_window.result is None
            assert dbos_success_window._strict_metadata is not None
            assert dbos_success_window._strict_metadata.reason_code is None

            terminal_path.write_bytes(terminal_bytes)
            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    live_root_worker,
                )
                terminal_published_window = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=fake_live_manager_status,
                )
            assert terminal_published_window.status == "running"
            assert terminal_published_window.result is None
            assert terminal_published_window._strict_metadata is not None
            assert terminal_published_window._strict_metadata.reason_code is None

            terminal_path.unlink()
            status_path.write_text(
                '{"state":"running","exit_code":null,"error_code":null}\n',
                encoding="utf-8",
            )
            project_tree = project_d6_tree_status

            def publish_terminal_during_projection(*args: Any, **kwargs: Any) -> Any:
                projection = project_tree(*args, **kwargs)
                terminal_path.write_bytes(terminal_bytes)
                status_path.write_bytes(completed_status)
                return projection

            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    live_root_worker,
                )
                isolated_patch.setattr(
                    tree_projection_module,
                    "project_d6_tree_status",
                    publish_terminal_during_projection,
                )
                raced_success = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=fake_live_manager_status,
                )
            assert raced_success.status == "succeeded"
            assert raced_success.result is not None
            assert raced_success.result["workflow_id"] == workflow_id
            assert raced_success.result["run_id"] == run_id
            assert raced_success.result["status"] == "succeeded"
            assert raced_success.result["result"] == {
                "accepted": True,
                "seen": 2,
                "verdicts": ["NG", "OK"],
            }
            assert raced_success.result["run_format_version"] == 3
            assert raced_success._strict_metadata is not None
            assert raced_success._strict_metadata.reason_code is None

            invalid_terminal = json.loads(terminal_bytes)
            invalid_terminal["reason_code"] = "unexpected_failure_reason"
            terminal_path.write_text(
                json.dumps(invalid_terminal, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    live_root_worker,
                )
                invalid_success_reason = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=fake_live_manager_status,
                )
            assert invalid_success_reason.status == "needs_reconciliation"
            assert invalid_success_reason.result is None
            terminal_path.write_bytes(terminal_bytes)

            terminal_path.unlink()
            status_path.write_text(
                '{"state":"running","exit_code":null,"error_code":null}\n',
                encoding="utf-8",
            )
            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    no_live_dbos_child,
                )
                dead_worker_window = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=None,
                )
            assert dead_worker_window.status == "needs_reconciliation"
            assert dead_worker_window.result is None

            status_path.write_text(
                '{"state":"running","exit_code":null,"error_code":null}\n',
                encoding="utf-8",
            )
            with monkeypatch.context() as isolated_patch:
                isolated_patch.setattr(
                    service_module,
                    "_d6_root_worker_observation",
                    no_live_dbos_child,
                )
                publication_window = service_module._inspect_d6_reserved_run(
                    state_root,
                    run_dir,
                    request_row,
                    (run_dir / "manifest.json").read_bytes(),
                    updated_at=request_row.updated_at,
                    worker_status=fake_live_manager_status,
                )
        finally:
            status_path.write_bytes(completed_status)
            terminal_path.write_bytes(terminal_bytes)
        assert publication_window.status == "needs_reconciliation"
        assert publication_window.result is None

        child_ledger_path = run_dir / "child-invocations.sqlite"
        original_child_ledger = child_ledger_path.read_bytes()
        try:
            with sqlite3.connect(child_ledger_path) as connection:
                receipt = connection.execute(
                    "SELECT invocation_sha256 FROM child_receipts "
                    "ORDER BY invocation_sha256 LIMIT 1"
                ).fetchone()
                delete_trigger = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' "
                    "AND name='child_receipts_immutable_delete'"
                ).fetchone()
                assert receipt is not None and delete_trigger is not None
                connection.execute("DROP TRIGGER child_receipts_immutable_delete")
                connection.execute(
                    "DELETE FROM child_receipts WHERE invocation_sha256 = ?",
                    (receipt[0],),
                )
                connection.execute(delete_trigger[0])
            tree_tampered_inspection = service_module._inspect_d6_reserved_run(
                state_root,
                run_dir,
                request_row,
                (run_dir / "manifest.json").read_bytes(),
                updated_at=request_row.updated_at,
                worker_status=None,
            )
            assert tree_tampered_inspection.status == "needs_reconciliation"
            assert (
                tree_tampered_inspection._strict_metadata is not None
                and tree_tampered_inspection._strict_metadata.reason_code
                == "strict_execution_uncertain"
            )
            uncertain_tasks = project_workflow_tasks(
                state_root,
                request_row,
                tree_tampered_inspection,
                allowed_roots=(str(tmp_path),),
            )
            assert uncertain_tasks["coverage"] == "partial"
            assert uncertain_tasks["coverage_reason"] == "strict_execution_uncertain"
            assert uncertain_tasks["reason_code"] == "strict_execution_uncertain"
            assert uncertain_tasks["workflow_status"] == "needs_reconciliation"
            assert all(node["state"] == "unknown" for node in uncertain_tasks["nodes"])
        finally:
            child_ledger_path.write_bytes(original_child_ledger)

        def assert_run_integrity_unavailable() -> None:
            tasks = project_workflow_tasks(
                state_root,
                request_row,
                raced_success,
                allowed_roots=(str(tmp_path),),
            )
            events = project_workflow_task_events(
                state_root,
                request_row,
                raced_success,
                after_id=17,
                limit=4,
                allowed_roots=(str(tmp_path),),
            )
            tasks_v2 = project_workflow_tasks(
                state_root,
                request_row,
                raced_success,
                allowed_roots=(str(tmp_path),),
                projection_version=2,
            )
            events_v2 = project_workflow_task_events(
                state_root,
                request_row,
                raced_success,
                after_id=17,
                limit=4,
                allowed_roots=(str(tmp_path),),
                projection_version=2,
            )
            assert tasks["coverage"] == "unavailable"
            assert tasks["coverage_reason"] == "run_integrity_invalid"
            assert tasks["reason_code"] == "run_integrity_invalid"
            assert tasks["nodes"] == [] and tasks["edges"] == []
            assert "run_format_version" not in tasks
            assert events["coverage"] == "unavailable"
            assert events["coverage_reason"] == "run_integrity_invalid"
            assert events["reason_code"] == "run_integrity_invalid"
            assert events["events"] == []
            assert events["next_after_id"] == 17
            assert events["has_more"] is False
            assert tasks_v2["schema_version"] == 2
            assert tasks_v2["coverage"] == "unavailable"
            assert tasks_v2["coverage_reason"] == "run_integrity_invalid"
            assert tasks_v2["nodes"] == [] and tasks_v2["edges"] == []
            assert events_v2["schema_version"] == 2
            assert events_v2["coverage"] == "unavailable"
            assert events_v2["coverage_reason"] == "run_integrity_invalid"
            assert events_v2["events"] == []
            assert events_v2["next_after_id"] == 17
            assert events_v2["has_more"] is False

        manifest_path = run_dir / "manifest.json"
        original_manifest = manifest_path.read_bytes()
        manifest_value = json.loads(original_manifest)
        original_binding_digest = manifest_value["binding_digest"]
        manifest_value["binding_digest"] = (
            "0" * 64 if original_binding_digest != "0" * 64 else "1" * 64
        )
        try:
            manifest_path.write_text(
                service_module._canonical_json(manifest_value),
                encoding="utf-8",
            )
            assert_run_integrity_unavailable()
        finally:
            manifest_path.write_bytes(original_manifest)

        pinned_root = run_dir / "d6-pinned-snapshot-v1"
        graph_path = pinned_root / "child-workflow-graph.json"
        original_graph = graph_path.read_bytes()
        try:
            graph_path.write_bytes(original_graph + b" ")
            assert_run_integrity_unavailable()
        finally:
            graph_path.write_bytes(original_graph)

        pinned_revision = reopened_root.context.manifest
        revision_path = (
            pinned_root
            / "pinned-revisions"
            / pinned_revision.definition_id
            / str(pinned_revision.definition_revision)
            / "workflow.yaml"
        )
        original_revision = revision_path.read_bytes()
        try:
            revision_path.write_bytes(original_revision + b"\n# tampered\n")
            assert_run_integrity_unavailable()
        finally:
            revision_path.write_bytes(original_revision)

        request_database = state_root / "requests.sqlite"
        with sqlite3.connect(request_database) as connection:
            original_graph_digest = connection.execute(
                "SELECT graph_sha256 FROM workflow_request_contract_bindings WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
        changed_graph_digest = "0" * 64 if original_graph_digest != "0" * 64 else "1" * 64
        try:
            with sqlite3.connect(request_database) as connection:
                connection.execute(
                    "UPDATE workflow_request_contract_bindings SET graph_sha256 = ? "
                    "WHERE run_id = ?",
                    (changed_graph_digest, run_id),
                )
            assert_run_integrity_unavailable()
        finally:
            with sqlite3.connect(request_database) as connection:
                connection.execute(
                    "UPDATE workflow_request_contract_bindings SET graph_sha256 = ? "
                    "WHERE run_id = ?",
                    (original_graph_digest, run_id),
                )
    finally:
        await manager.shutdown()


@pytest.mark.skipif(os.name != "nt", reason="Windows process identity is part of the contract")
def test_d6_root_worker_observation_requires_matching_live_process_identity(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.process_identity import get_process_identity
    from codex_bridge.workflows.service import _d6_root_worker_observation

    run_id = "run-11111111111111111111111111111111"
    workflow_id = "22222222-3333-4333-8333-444444444444"
    run_dir = tmp_path / run_id
    run_dir.mkdir()
    child_pid_path = tmp_path / "child.pid"
    stop_path = tmp_path / "stop-child"
    child_stopped_path = tmp_path / "child.stopped"
    current_identity = get_process_identity(os.getpid())
    assert current_identity is not None
    python_executable = current_identity["image_path"]
    assert type(python_executable) is str
    wrapper_code = (
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.argv[4], '-c', 'import time; time.sleep(30)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        "stop = pathlib.Path(sys.argv[2])\n"
        "while not stop.exists():\n    time.sleep(0.01)\n"
        "child.terminate()\n"
        "child.wait(timeout=10)\n"
        "pathlib.Path(sys.argv[3]).write_text('done')\n"
    )
    manager_process = subprocess.Popen(
        [
            python_executable,
            "-c",
            wrapper_code,
            str(child_pid_path),
            str(stop_path),
            str(child_stopped_path),
            python_executable,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not child_pid_path.is_file() and manager_process.poll() is None:
            if time.monotonic() >= deadline:
                pytest.fail("isolated worker child did not start")
            time.sleep(0.01)
        child_pid = int(child_pid_path.read_text(encoding="utf-8"))
        identity = get_process_identity(child_pid)
        assert identity is not None
        assert identity["active"] is True
        assert identity["parent_pid"] == manager_process.pid
        assert type(identity["creation_time_100ns"]) is int
        assert type(identity["image_path"]) is str
        row = SimpleNamespace(run_id=run_id, workflow_id=workflow_id)
        status = WorkflowWorkerStatus(
            run_id=run_id,
            state="running",
            pid=manager_process.pid,
            returncode=None,
            workflow_id=workflow_id,
        )
        marker = {
            "mode": "start",
            "pid": child_pid,
            "parent_pid": manager_process.pid,
            "run_dir": str(run_dir),
            "workflow_id": workflow_id,
            "creation_time_100ns": identity["creation_time_100ns"],
            "image_path": identity["image_path"],
        }
        marker_path = run_dir / "start-worker.json"
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        live = _d6_root_worker_observation(run_dir, row, status)
        assert live.ownership_verified is True
        assert live.alive is True

        marker["pid"] = child_pid + 1
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        mismatched = _d6_root_worker_observation(run_dir, row, status)
        assert mismatched.ownership_verified is False
        assert mismatched.alive is None

        marker["pid"] = child_pid
        marker["parent_pid"] = child_pid
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        wrong_parent = _d6_root_worker_observation(run_dir, row, status)
        assert wrong_parent.ownership_verified is False
        assert wrong_parent.alive is None

        marker["parent_pid"] = manager_process.pid
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        stop_path.write_text("stop", encoding="utf-8")
        deadline = time.monotonic() + 10
        while not child_stopped_path.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child_stopped_path.is_file()
        assert manager_process.wait(timeout=10) == 0
        stale_status = _d6_root_worker_observation(run_dir, row, status)
        assert stale_status.ownership_verified is False
        assert stale_status.alive is None
        exited_manager = replace(
            status,
            state="completed",
            returncode=manager_process.returncode,
        )
        verified_stopped = _d6_root_worker_observation(run_dir, row, exited_manager)
        assert verified_stopped.ownership_verified is True
        assert verified_stopped.alive is False
        recovered_without_manager = _d6_root_worker_observation(run_dir, row, None)
        assert recovered_without_manager.ownership_verified is False
        assert recovered_without_manager.alive is None
        empty_run_dir = run_dir.parent / "empty-run"
        empty_run_dir.mkdir()
        no_identity = _d6_root_worker_observation(empty_run_dir, row, exited_manager)
        assert no_identity.ownership_verified is False
        assert no_identity.alive is None
    finally:
        stop_path.write_text("stop", encoding="utf-8")
        if manager_process.poll() is None:
            manager_process.terminate()
            manager_process.wait(timeout=10)


def test_d6_root_worker_observation_requires_aligned_terminal_manager_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import process_identity
    from codex_bridge.workflows.diagnostic_log import append_lifecycle_event
    from codex_bridge.workflows.service import _d6_root_worker_observation

    run_id = "run-11111111111111111111111111111111"
    workflow_id = "22222222-3333-4333-8333-444444444444"
    parent_pid = 5678
    worker_pid = 1234
    run_dir = tmp_path / run_id
    run_dir.mkdir()
    row = SimpleNamespace(run_id=run_id, workflow_id=workflow_id)
    identity = {
        "mode": "start",
        "pid": worker_pid,
        "parent_pid": parent_pid,
        "run_dir": str(run_dir),
        "workflow_id": workflow_id,
        "creation_time_100ns": 123456789,
        "image_path": r"C:\Python\python.exe",
    }
    (run_dir / "start-worker.json").write_text(json.dumps(identity), encoding="utf-8")
    terminal = WorkflowWorkerStatus(
        run_id=run_id,
        state="failed",
        pid=parent_pid,
        returncode=1,
        workflow_id=workflow_id,
    )

    monkeypatch.setattr(process_identity, "get_process_identity", lambda _pid: None)
    vanished_with_manager = _d6_root_worker_observation(run_dir, row, terminal)
    assert vanished_with_manager.ownership_verified is True
    assert vanished_with_manager.alive is False
    no_pid_without_manager = _d6_root_worker_observation(run_dir, row, None)
    assert no_pid_without_manager.ownership_verified is False
    assert no_pid_without_manager.alive is None

    no_identity_dir = tmp_path / "legacy-run"
    no_identity_dir.mkdir()
    no_identity = _d6_root_worker_observation(no_identity_dir, row, terminal)
    assert no_identity.ownership_verified is False
    assert no_identity.alive is None

    mismatch = _d6_root_worker_observation(
        run_dir,
        row,
        replace(terminal, workflow_id="33333333-3333-4333-8333-444444444444"),
    )
    assert mismatch.ownership_verified is False
    assert mismatch.alive is None

    manager_pid_mismatch = _d6_root_worker_observation(
        run_dir,
        row,
        replace(terminal, pid=parent_pid + 1),
    )
    assert manager_pid_mismatch.ownership_verified is False
    assert manager_pid_mismatch.alive is None

    monkeypatch.setattr(
        process_identity,
        "get_process_identity",
        lambda _pid: {
            "creation_time_100ns": identity["creation_time_100ns"],
            "active": False,
            "parent_pid": None,
            "image_path": None,
            "exit_code": 1,
        },
    )
    closed_without_manager = _d6_root_worker_observation(run_dir, row, None)
    assert closed_without_manager.ownership_verified is False
    assert closed_without_manager.alive is None
    closed_handle = _d6_root_worker_observation(run_dir, row, terminal)
    assert closed_handle.ownership_verified is True
    assert closed_handle.alive is False

    monkeypatch.setattr(
        process_identity,
        "get_process_identity",
        lambda _pid: {
            "creation_time_100ns": identity["creation_time_100ns"] + 1,
            "active": False,
            "parent_pid": None,
            "image_path": None,
            "exit_code": 0,
        },
    )
    pid_reuse = _d6_root_worker_observation(run_dir, row, terminal)
    assert pid_reuse.ownership_verified is False
    assert pid_reuse.alive is None

    def permission_error(_pid: int) -> None:
        raise PermissionError("access denied")

    monkeypatch.setattr(process_identity, "get_process_identity", permission_error)
    denied = _d6_root_worker_observation(run_dir, row, terminal)
    assert denied.ownership_verified is False
    assert denied.alive is None

    monkeypatch.setattr(process_identity, "get_process_identity", lambda _pid: None)
    launch_id = "0123456789abcdef0123456789abcdef"
    assert append_lifecycle_event(
        run_dir,
        source="bridge",
        event="worker_launch_requested",
        run_id=run_id,
        workflow_id=workflow_id,
        launch_id=launch_id,
        mode="start",
    )
    assert append_lifecycle_event(
        run_dir,
        source="bridge",
        event="worker_spawn_succeeded",
        run_id=run_id,
        workflow_id=workflow_id,
        launch_id=launch_id,
        mode="start",
        pid=parent_pid,
    )
    assert append_lifecycle_event(
        run_dir,
        source="bridge",
        event="worker_exited",
        run_id=run_id,
        workflow_id=workflow_id,
        launch_id=launch_id,
        mode="start",
        pid=parent_pid,
        returncode=1,
        shutdown_requested=False,
        state="failed",
    )
    persisted_manager = _d6_root_worker_observation(run_dir, row, None)
    assert persisted_manager.ownership_verified is True
    assert persisted_manager.alive is False

    wrong_status = _d6_root_worker_observation(
        run_dir,
        row,
        replace(terminal, state="running", returncode=None),
    )
    assert wrong_status.ownership_verified is False
    assert wrong_status.alive is None


def test_request_v2_migration_command_requires_explicit_stopped_confirmation(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "requests"
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    backup = tmp_path / "requests-v1.backup"
    script = Path(__file__).resolve().parents[1] / "scripts" / "migrate_workflow_requests_v2.py"
    common = [
        sys.executable,
        str(script),
        "--state-root",
        str(state_root),
        "--backup-path",
        str(backup),
    ]

    denied = subprocess.run(common, capture_output=True, text=True, check=False)
    assert denied.returncode == 2
    assert StrictWorkflowRequestStore(state_root).inspect().user_version == 1

    migrated = subprocess.run(
        [*common, "--workers-stopped"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert migrated.returncode == 0, migrated.stderr
    assert backup.is_file()
    assert StrictWorkflowRequestStore(state_root).inspect().user_version == 2


@pytest.mark.asyncio
async def test_d6_manager_start_failure_remains_failed_to_start_in_status_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child = repository.create(
        mutation_request_id="d6-i5c2-start-failure-child-01",
        source_yaml=_child_yaml("start-failure-child"),
        max_live_codex_jobs=1,
        contract=_contract(child=True),
    )
    root = repository.create_d6(
        mutation_request_id="d6-i5c2-start-failure-root-01",
        source_yaml=_root_yaml(child.definition_id, name="start-failure-root"),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )

    async def fail_worker_start(*_args: Any, **_kwargs: Any) -> Any:
        raise WorkflowManagerError("isolated start failure")

    monkeypatch.setattr(manager, "start_worker", fail_worker_start)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    try:
        with pytest.raises(WorkflowStartFailed) as failure:
            await service.start_saved_workflow(
                repository=repository,
                definition_id=root.definition_id,
                revision=1,
                client_request_id="d6-i5c2-start-failure-request-01",
                input_data={"items": ["one"]},
                workspace_root=str(workspace),
            )
        assert failure.value.snapshot.status == "failed_to_start"
        row = service_module._find_request_base(
            state_root,
            "d6-i5c2-start-failure-request-01",
        )
        assert row is not None
        inspection = service_module._inspect_run(
            state_root,
            row,
            allowed_roots=(str(tmp_path),),
            worker_status=None,
        )
        assert inspection.status == "failed_to_start"
        assert inspection.result is None
        diagnostic = json.loads(
            (state_root / row.run_id / "startup-diagnostic.json").read_text(encoding="utf-8")
        )
        assert diagnostic["failure"]["stage"] == "manager_validation"
        assert diagnostic["failure"]["reason"] == "worker_failed"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_root_only_command_runs_from_pinned_snapshot_to_terminal(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    marker = workspace / "command-runs.txt"
    state_root.mkdir()
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    command_script = "import sys; open(sys.argv[1], 'a', encoding='utf-8').write('x')"
    command_source = _yaml(
        "root-only-command",
        [
            {
                "run-command": {
                    "call": "codexbridge-command",
                    "with": {
                        "operation": "execute",
                        "argv": [
                            sys.executable,
                            "-c",
                            command_script,
                            str(marker),
                        ],
                    },
                }
            },
            {"result": {"set": {"accepted": True, "seen": 1}}},
        ],
    )
    root = repository.create_d6(
        mutation_request_id="d6-root-only-command-create-01",
        source_yaml=command_source,
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    request = {
        "repository": repository,
        "definition_id": root.definition_id,
        "revision": 1,
        "client_request_id": "d6-root-only-command-start-01",
        "input_data": {"items": []},
        "workspace_root": str(workspace),
    }
    try:
        started = await service.start_saved_workflow(**request)
        run_directory = state_root / started.run_id
        graph = json.loads(
            (run_directory / "d6-pinned-snapshot-v1" / "child-workflow-graph.json").read_text(
                encoding="utf-8"
            )
        )
        assert len(graph["nodes"]) == 1
        assert graph["edges"] == []

        result = None
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            result = await service.get_result(started.workflow_id)
            if result.workflow.terminal:
                break
            await asyncio.sleep(0.1)
        assert result is not None
        assert result.workflow.status == "succeeded"
        assert result.result is not None
        assert result.result["result"] == {"accepted": True, "seen": 1}
        assert marker.read_text(encoding="utf-8") == "x"
        assert (run_directory / "manifest.json").is_file()
        assert (run_directory / "execution_checkpoints.sqlite").is_file()
        assert (run_directory / "d6-terminal.json").is_file()
        with sqlite3.connect(run_directory / "dbos.sqlite") as connection:
            rows = connection.execute(
                "SELECT workflow_uuid, status, parent_workflow_id FROM workflow_status"
            ).fetchall()
        assert rows == [(started.workflow_id, "SUCCESS", None)]

        replay = await service.start_saved_workflow(**request)
        assert replay.workflow_id == started.workflow_id
        assert replay.run_id == started.run_id
        assert marker.read_text(encoding="utf-8") == "x"
        assert len([path for path in state_root.iterdir() if path.name.startswith("run-")]) == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_d6_native_full_switch_records_post_checkpoint_after_pre(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    source = _yaml(
        "d6-full-switch-checkpoint",
        [
            {
                "route_branch": {
                    "switch": [
                        {
                            "select_nonempty": {
                                "when": "${ true }",
                                "then": "accepted",
                            }
                        },
                        {"select_empty": {"then": "loop_trigger"}},
                    ]
                }
            },
            {"accepted": {"set": {"branch_seen": True}}},
            {
                "run_command": {
                    "call": "codexbridge-command",
                    "with": {
                        "operation": "execute",
                        "argv": [sys.executable, "-c", "pass"],
                    },
                }
            },
            {
                "loop_trigger": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ [1] }", "each": "item", "at": "index"},
                    "do": [{"capture_item": {"set": {"captured": "${ .item }"}}}],
                }
            },
            {"result": {"set": {"accepted": True, "seen": 1}}},
        ],
    )
    root = repository.create_d6(
        mutation_request_id="d6-full-switch-create-01",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    try:
        started = await service.start_saved_workflow(
            repository=repository,
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-full-switch-start-01",
            input_data={"items": ["one"]},
            workspace_root=str(workspace),
        )
        run_directory = state_root / started.run_id
        manifest = json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["run_format_version"] == 3
        result = None
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            result = await service.get_result(started.workflow_id)
            if result.workflow.terminal:
                break
            await asyncio.sleep(0.1)
        assert result is not None
        assert result.workflow.status == "succeeded"
        assert result.result is not None
        assert result.result["result"] == {"accepted": True, "seen": 1}

        checkpoint_path = run_directory / "execution_checkpoints.sqlite"
        with sqlite3.connect(f"{checkpoint_path.as_uri()}?mode=ro", uri=True) as connection:
            connection.execute("PRAGMA query_only = ON")
            checkpoint_kinds = [
                row[0]
                for row in connection.execute(
                    "SELECT c.checkpoint_kind "
                    "FROM checkpoints AS c "
                    "JOIN node_invocations AS n "
                    "ON n.run_id = c.run_id AND n.invocation_key = c.invocation_key "
                    "WHERE n.run_id = ? AND n.node_pointer = ? "
                    "ORDER BY CASE c.checkpoint_kind WHEN 'PRE' THEN 0 ELSE 1 END",
                    (started.run_id, "/do/0/route_branch"),
                ).fetchall()
            ]
        assert checkpoint_kinds == ["PRE", "POST"]
        with sqlite3.connect(
            f"{(run_directory / 'dbos.sqlite').as_uri()}?mode=ro", uri=True
        ) as connection:
            connection.execute("PRAGMA query_only = ON")
            workflow_name = connection.execute(
                "SELECT name FROM workflow_status WHERE workflow_uuid = ?",
                (started.workflow_id,),
            ).fetchone()[0]
        assert workflow_name == "d6.native.root.v1"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_d6_manager_flag_and_root_admission_keep_workspace_and_capacity_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.d6_reservation import D6RootReservationCoordinator

    # Exercise the generic capacity gate at a compact boundary. The W6-B
    # regression separately checks the production five/six-root boundary.
    monkeypatch.setattr(service_module, "_MAX_ACTIVE_WORKFLOWS", 2)

    state_root = tmp_path / "state"
    workspaces = [tmp_path / f"workspace-{index}" for index in range(1, 4)]
    for workspace in workspaces:
        workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child = repository.create(
        mutation_request_id="d6-i5c2-cap-child-01",
        source_yaml=_child_yaml("capacity-child"),
        max_live_codex_jobs=1,
        contract=_contract(child=True),
    )
    root = repository.create_d6(
        mutation_request_id="d6-i5c2-cap-root-01",
        source_yaml=_root_yaml(child.definition_id, name="capacity-root"),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    try:
        first = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-i5c2-cap-request-01",
            input_data={"items": ["one"]},
            workspace_root=str(workspaces[0]),
        )
        first_row = service_module._find_request_base(
            state_root,
            "d6-i5c2-cap-request-01",
        )
        assert first_row is not None
        first_inspection = service_module._inspect_run(
            state_root,
            first_row,
            allowed_roots=manager.allowed_roots,
        )
        assert first_inspection._verified_workspace == workspaces[0].resolve()
        invalid_identity = service_module._inspect_run(
            state_root,
            replace(first_row, request_digest="f" * 64),
            allowed_roots=manager.allowed_roots,
        )
        assert invalid_identity._verified_workspace is None

        request_database = state_root / "requests.sqlite"
        request_database_bytes = request_database.read_bytes()
        verification_calls = 0
        verify_reserved_d6 = D6RootReservationCoordinator.verify_reserved_d6

        def count_reserved_verification(
            coordinator: D6RootReservationCoordinator,
            run_id: str,
            **kwargs: Any,
        ) -> Any:
            nonlocal verification_calls
            verification_calls += 1
            return verify_reserved_d6(coordinator, run_id, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(
                D6RootReservationCoordinator,
                "verify_reserved_d6",
                count_reserved_verification,
            )
            for expected_calls in (1, 2):
                with pytest.raises(WorkflowConcurrencyConflict):
                    service_module._assert_strict_admission_capacity(
                        state_root,
                        str(workspaces[0]),
                        manager.allowed_roots,
                    )
                assert verification_calls == expected_calls
        assert request_database.read_bytes() == request_database_bytes

        verified_without_agent_port = manager._verify_d6_run(
            first.run_directory,
            historical_readonly=False,
            codex_bridge_port=None,
        )
        assert verified_without_agent_port.context.graph_plan.requires_agent is False
        disabled_manager = WorkflowWorkerManager(
            state_root=state_root,
            allowed_roots=(str(tmp_path),),
            enable_isolated_strict_runtime=True,
            enable_strict_child_workflows=False,
        )
        with pytest.raises(WorkflowManagerError):
            await disabled_manager.start_worker(
                first.run_directory,
                mode="start",
                workspace_root=workspaces[0],
                max_live_codex_jobs=1,
                strict_runtime=True,
                strict_child_workflows=True,
            )
        assert disabled_manager._records == {}
        await disabled_manager.shutdown()

        capacity_options: list[dict[str, Any]] = []
        original_capacity_check = service_module._assert_strict_admission_capacity

        def record_capacity_options(*args: Any, **kwargs: Any) -> None:
            if kwargs.get("promote_terminal_states") is True:
                capacity_options.append(dict(kwargs))
            original_capacity_check(*args, **kwargs)

        monkeypatch.setattr(
            service_module,
            "_assert_strict_admission_capacity",
            record_capacity_options,
        )

        with pytest.raises(WorkflowConcurrencyConflict):
            await service.start_saved_workflow(
                repository=repository,
                definition_id=root.definition_id,
                revision=1,
                client_request_id="d6-i5c2-cap-overlap-01",
                input_data={"items": ["one"]},
                workspace_root=str(workspaces[0]),
            )

        service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-i5c2-cap-request-02",
            input_data={"items": ["two"]},
            workspace_root=str(workspaces[1]),
        )
        request_database_bytes = request_database.read_bytes()
        verification_calls = 0
        with monkeypatch.context() as scoped:
            scoped.setattr(
                D6RootReservationCoordinator,
                "verify_reserved_d6",
                count_reserved_verification,
            )
            with pytest.raises(WorkflowConcurrencyConflict):
                service_module._assert_strict_admission_capacity(
                    state_root,
                    str(workspaces[2]),
                    manager.allowed_roots,
                )
            assert verification_calls == 2
        assert request_database.read_bytes() == request_database_bytes
        with pytest.raises(WorkflowConcurrencyConflict):
            await service.start_saved_workflow(
                repository=repository,
                definition_id=root.definition_id,
                revision=1,
                client_request_id="d6-i5c2-cap-full-01",
                input_data={"items": ["three"]},
                workspace_root=str(workspaces[2]),
            )

        assert len(capacity_options) == 2
        assert all(option["promote_terminal_states"] is True for option in capacity_options)
        assert all(option["request_schema_version"] == 2 for option in capacity_options)
        assert all(option["worker_manager"] is manager for option in capacity_options)
        assert StrictWorkflowRequestStore(state_root).inspect().request_count == 2
        assert len([path for path in state_root.iterdir() if path.name.startswith("run-")]) == 2
        assert manager._records == {}
        shutdown_report = await manager.shutdown()
        assert shutdown_report.ownership_complete is True
        assert shutdown_report.owned_turns == frozenset()
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_r1d_analyzer_verifies_format3_binding_read_only(tmp_path: Path) -> None:
    from codex_bridge.workflows.recovery_analyzer import RecoveryAnalyzer

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child = repository.create(
        mutation_request_id="r1d-format3-child-01",
        source_yaml=_child_yaml("r1d-format3-child"),
        max_live_codex_jobs=1,
        contract=_contract(child=True),
    )
    root = repository.create_d6(
        mutation_request_id="r1d-format3-root-01",
        source_yaml=_root_yaml(child.definition_id, name="r1d-format3-root"),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    try:
        reserved = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="r1d-format3-request-01",
            input_data={"items": ["one"]},
            workspace_root=str(workspace),
        )
        manifest = reserved.context.manifest
        database_paths = (
            state_root / "requests.sqlite",
            state_root / "definitions.sqlite",
            reserved.run_directory / "variables.sqlite",
            reserved.run_directory / "child-invocations.sqlite",
            reserved.run_directory / "execution_checkpoints.sqlite",
        )
        before = tuple(_sqlite_logical_snapshot(path) for path in database_paths)

        analyzer = RecoveryAnalyzer(state_root, (str(tmp_path),))
        verified = analyzer.analyze(
            manifest.run_id,
            expected_workflow_id=manifest.workflow_id,
            expected_request_digest=manifest.request_digest,
        )
        mismatch = analyzer.analyze(
            manifest.run_id,
            expected_workflow_id="00000000-0000-4000-8000-000000000001",
            expected_request_digest=manifest.request_digest,
        )

        assert verified.run_format_version == 3
        assert verified.binding_status == "verified"
        assert verified.dbos_status is None
        assert verified.derived_checkpoint_restoration.status == "UNKNOWN"
        assert mismatch.run_format_version == 3
        assert mismatch.binding_status == "mismatch"
        assert mismatch.derived_checkpoint_restoration.status == "UNKNOWN"
        assert any(
            item.reason_code == "checkpoint_binding_unverified" for item in mismatch.evidence
        )
        assert tuple(_sqlite_logical_snapshot(path) for path in database_paths) == before
    finally:
        await manager.shutdown()


def test_i6_agent_recipe_is_static_validated_without_starting_a_worker(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child = repository.create(
        mutation_request_id="d6-i6-agent-child-static-01",
        source_yaml=_i6_recipe_source("agent", "repair-child.yaml"),
        max_live_codex_jobs=1,
        contract=_i6_recipe_contract("agent", "repair-child-contract.json"),
    )
    root = repository.create_d6(
        mutation_request_id="d6-i6-agent-root-static-01",
        source_yaml=_i6_recipe_source("agent", "root.yaml", child_id=child.definition_id),
        max_live_codex_jobs=1,
        contract=_i6_recipe_contract("agent", "root-contract.json"),
    )
    saved = definitions.get_d6_exact(root.definition_id, root.revision)
    from codex_bridge.workflows.child_workflow_graph import validate_d6_definition

    plan = validate_d6_definition(saved, definitions.get_d6_exact)
    assert plan.requires_agent is True
    assert len(plan.edges) == 1
    assert not [path for path in state_root.iterdir() if path.name.startswith("run-")]


@pytest.mark.asyncio
async def test_d6_shutdown_keeps_verified_agent_owners_when_scope_has_uncertainty(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.agent_contracts import (
        AgentError,
        AgentRequest,
        AgentResult,
        DispatchReceipt,
        PreparedProviderRequest,
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
    from codex_bridge.workflows.agent_runtime import canonical_agent_target_context
    from codex_bridge.workflows.d6_agent_runtime import (
        _agent_ledger_identity,
        d6_child_agent_request_digest_v1,
    )
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
    from codex_bridge.workflows.task_tree import classify_task_tree

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child = repository.create(
        mutation_request_id="d6-i5c2-owner-child-01",
        source_yaml=_yaml("owner-child", [_agent_task("child-agent")]),
        max_live_codex_jobs=1,
        contract=_contract(child=True),
    )
    tasks = [
        _agent_task("owner-unique"),
        _agent_task("owner-duplicate-a"),
        _agent_task("owner-uncertain"),
        _agent_task("owner-unknown-result"),
        {
            "invoke-child-materialized": {
                "call": "codexbridge-workflow",
                "with": {
                    "definition_id": child.definition_id,
                    "revision": 1,
                    "input": {"item": "one"},
                },
            }
        },
        {
            "invoke-child-corrupt-scope": {
                "call": "codexbridge-workflow",
                "with": {
                    "definition_id": child.definition_id,
                    "revision": 1,
                    "input": {"item": "two"},
                },
            }
        },
        {
            "invoke-child-unstarted": {
                "call": "codexbridge-workflow",
                "with": {
                    "definition_id": child.definition_id,
                    "revision": 1,
                    "input": {"item": "three"},
                },
            }
        },
        {"summary": {"set": {"accepted": True, "seen": 1}}},
    ]
    root = repository.create_d6(
        mutation_request_id="d6-i5c2-owner-root-01",
        source_yaml=_yaml("owner-root", tasks),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=True,
    )
    reserved = service._reserve_d6_root(
        definition_id=root.definition_id,
        revision=1,
        client_request_id="d6-i5c2-owner-request-01",
        input_data={"items": ["one"]},
        workspace_root=str(workspace),
    )
    authority_json = (reserved.run_directory / "agent-authority.json").read_text(encoding="utf-8")
    manifest = reserved.context.manifest
    revision = reserved.snapshot.revision(root.definition_id, 1)
    target_context = canonical_agent_target_context(18001, str(workspace))
    agent_ledger = AgentInvocationLedger.open_existing(
        reserved.run_directory,
        _agent_ledger_identity(
            manifest.run_id,
            manifest.workflow_id,
            manifest.request_digest,
            revision,
            manifest.normalized_input_sha256,
        ),
        target_context,
    )
    agent_calls = classify_task_tree(
        reserved.snapshot.revision(root.definition_id, 1).definition,
        strict_contract=True,
    ).agent_calls
    assert len(agent_calls) == 4

    def prepare_agent_invocation(
        ledger: AgentInvocationLedger,
        call: Any,
        target: Any,
        prompt: str,
    ) -> Any:
        request = AgentRequest(
            operation="invoke",
            provider="codex",
            target="default",
            target_context=target,
            session={"mode": "new"},
            handle=None,
            options={},
            prompt=prompt,
            response={"format": "text"},
            wait=True,
            timeout_seconds=None,
        )
        return ledger.prepare_invoke(
            call.node_pointer,
            [],
            PreparedProviderRequest(request, target),
        )

    def accept(
        ledger: AgentInvocationLedger,
        call: Any,
        target: Any,
        prompt: str,
        handle: dict[str, str],
    ) -> None:
        record = prepare_agent_invocation(ledger, call, target, prompt)
        assert ledger.claim_dispatch(record.invocation_id, record.request_sha256)
        ledger.save_dispatch_receipt(
            record.invocation_id,
            DispatchReceipt.accepted(handle=handle, remote_state="in_progress"),
        )

    accept(
        agent_ledger,
        agent_calls[0],
        target_context,
        "inventory unique owner",
        {"thread_id": "thread-unique", "turn_id": "turn-unique"},
    )
    duplicate_handle = {"thread_id": "thread-duplicate", "turn_id": "turn-duplicate"}
    accept(
        agent_ledger,
        agent_calls[1],
        target_context,
        "inventory duplicate owner",
        duplicate_handle,
    )
    uncertain = prepare_agent_invocation(
        agent_ledger,
        agent_calls[2],
        target_context,
        "inventory uncertain same scope",
    )
    assert agent_ledger.claim_dispatch(uncertain.invocation_id, uncertain.request_sha256)
    unknown = prepare_agent_invocation(
        agent_ledger,
        agent_calls[3],
        target_context,
        "inventory accepted owner with uncertain result",
    )
    assert agent_ledger.claim_dispatch(unknown.invocation_id, unknown.request_sha256)
    unknown_handle = {"thread_id": "thread-unknown", "turn_id": "turn-unknown"}
    agent_ledger.save_dispatch_receipt(
        unknown.invocation_id,
        DispatchReceipt.accepted(handle=unknown_handle, remote_state="in_progress"),
    )
    agent_ledger.save_result(
        unknown.invocation_id,
        AgentResult(
            invocation_id=unknown.invocation_id,
            operation="invoke",
            provider="codex",
            target="default",
            status="UNKNOWN",
            handle=unknown_handle,
            remote_state="in_progress",
            error=AgentError("observation_unavailable"),
        ),
    )

    child_edges = reserved.context.graph_plan.edges
    assert len(child_edges) == 3
    child_ledger = ChildInvocationLedgerV2(reserved.run_directory, reserved.context)
    prepared_child = D6ChildWorkflowPreparer(reserved.snapshot, child_ledger).prepare_child(
        None,
        child_edges[0].node_pointer,
        (),
        parent_eval_data={"items": ["one"]},
        jq_variables={},
    )
    child_revision = reserved.snapshot.revision(
        prepared_child.binding.child_definition_id,
        prepared_child.binding.child_definition_revision,
    )
    child_agent_ledger = AgentInvocationLedger.initialize_new_database(
        prepared_child.directory,
        _agent_ledger_identity(
            prepared_child.binding.child_execution_id,
            prepared_child.binding.child_workflow_id,
            d6_child_agent_request_digest_v1(manifest, prepared_child.binding),
            child_revision,
            prepared_child.binding.normalized_input_sha256,
        ),
        target_context,
    )
    child_agent_call = classify_task_tree(
        child_revision.definition,
        strict_contract=True,
    ).agent_calls[0]
    accept(
        child_agent_ledger,
        child_agent_call,
        target_context,
        "child duplicate owner",
        duplicate_handle,
    )

    preparer = D6ChildWorkflowPreparer(reserved.snapshot, child_ledger)
    corrupt_child = D6ChildWorkflowPreparer(reserved.snapshot, child_ledger).prepare_child(
        None,
        child_edges[1].node_pointer,
        (),
        parent_eval_data={"items": ["one"]},
        jq_variables={},
    )
    (corrupt_child.directory / "agent_invocations.sqlite").write_bytes(b"not a database")
    unstarted_child = preparer.prepare_child(
        None,
        child_edges[2].node_pointer,
        (),
        parent_eval_data={"items": ["one"]},
        jq_variables={},
    )

    from codex_bridge.workflows.d6_agent_runtime import inspect_d6_owned_agent_handles_v1

    inventory = inspect_d6_owned_agent_handles_v1(
        reserved.snapshot,
        child_ledger,
        authority_json,
    )
    assert inventory.complete is False
    assert {(item.handle["thread_id"], item.handle["turn_id"]) for item in inventory.handles} == {
        ("thread-unique", "turn-unique"),
        ("thread-unknown", "turn-unknown"),
    }
    assert set(inventory.uncertain_execution_ids) == {
        manifest.run_id,
        prepared_child.binding.child_execution_id,
        corrupt_child.binding.child_execution_id,
    }
    assert unstarted_child.binding.child_execution_id not in inventory.uncertain_execution_ids

    report = await manager.shutdown()

    assert report.owned_turns == frozenset(
        {
            ("thread-unique", "turn-unique"),
            ("thread-unknown", "turn-unknown"),
        }
    )
    assert report.ownership_complete is False
    assert "strict Agent turn ownership is incomplete" in report.errors
