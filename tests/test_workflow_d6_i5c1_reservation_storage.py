from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from codex_bridge.workflows.contracts import DRAFT_2020_12
from codex_bridge.workflows.manager import WorkflowWorkerManager
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_definitions import (
    DefinitionInvalid,
    DefinitionRepositoryUnavailable,
    StrictWorkflowDefinitionStore,
)
from codex_bridge.workflows.strict_requests import (
    StrictWorkflowRequestConflict,
    StrictWorkflowRequestError,
    StrictWorkflowRequestInput,
    StrictWorkflowRequestStore,
)


def _request(**overrides: object) -> StrictWorkflowRequestInput:
    values: dict[str, object] = {
        "client_request_id": "d6-i5c1-request-0001",
        "workflow_id": "11111111-1111-4111-8111-111111111111",
        "run_id": "run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "request_digest": "a" * 64,
        "definition_id": "22222222-2222-4222-8222-222222222222",
        "definition_revision": 1,
        "source_sha256": "b" * 64,
        "contract_sha256": "c" * 64,
        "binding_digest": "d" * 64,
        "normalized_input_sha256": "e" * 64,
        "created_at": "2025-12-04T00:00:00.000000Z",
    }
    values.update(overrides)
    return StrictWorkflowRequestInput(**values)  # type: ignore[arg-type]


def test_requests_v1_migrates_to_v2_and_reserves_v2_and_v3(tmp_path: Path) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "requests")
    store.initialize_new_database()
    old = store.reserve_strict(_request())
    legacy_run_id = "run-" + "1" * 32
    legacy_workflow_id = "55555555-5555-4555-8555-555555555555"
    with sqlite3.connect(tmp_path / "requests" / "requests.sqlite") as connection:
        connection.execute(
            "INSERT INTO workflow_requests ("
            "client_request_id, workflow_id, run_id, request_digest, state, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-i5c1-request-01",
                legacy_workflow_id,
                legacy_run_id,
                "6" * 64,
                "running",
                "2026-12-04T00:00:00.000000Z",
                "2026-12-04T00:00:00.000000Z",
            ),
        )
    backup = tmp_path / "requests-v1.backup"

    store.migrate_v1_to_v2(backup_path=backup)

    assert backup.is_file()
    assert store.inspect().user_version == 2
    assert store.read_binding(old.run_id) == old
    assert store.update_state(old.run_id, "running").state == "running"
    with sqlite3.connect(tmp_path / "requests" / "requests.sqlite") as connection:
        legacy_row = connection.execute(
            "SELECT client_request_id, workflow_id, run_id, request_digest, state "
            "FROM workflow_requests WHERE run_id = ?",
            (legacy_run_id,),
        ).fetchone()
    assert legacy_row == (
        "legacy-i5c1-request-01",
        legacy_workflow_id,
        legacy_run_id,
        "6" * 64,
        "running",
    )

    from codex_bridge.workflows.strict_reader_gate import (
        StrictReaderGateError,
        classify_readonly,
    )

    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            tmp_path / "requests",
            legacy_run_id,
            b"{}",
            expected_workflow_id=legacy_workflow_id,
            expected_request_digest="6" * 64,
        )

    v3 = _request(
        client_request_id="d6-i5c1-request-0002",
        workflow_id="33333333-3333-4333-8333-333333333333",
        run_id="run-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        request_digest="f" * 64,
        definition_id="44444444-4444-4444-8444-444444444444",
        run_format_version=3,
        graph_sha256="9" * 64,
    )
    reserved = store.reserve_strict(v3)
    assert reserved.run_format_version == 3
    assert reserved.graph_sha256 == "9" * 64
    assert store.read_binding(v3.run_id) == reserved
    assert store.reserve_strict(v3).replayed

    changed_graph = replace(v3, graph_sha256="8" * 64)
    with pytest.raises(StrictWorkflowRequestConflict):
        store.reserve_strict(changed_graph)
    assert store.read_by_client_request_id(v3.client_request_id) == reserved


def test_requests_can_explicitly_initialize_new_v2_database(tmp_path: Path) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "requests-v2")
    store.initialize_new_database(schema_version=2)
    assert store.inspect().user_version == 2


def test_v1_rejects_v3_reservation_without_creating_rows(tmp_path: Path) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "requests-v1")
    store.initialize_new_database()
    request = _request(run_format_version=3, graph_sha256="9" * 64)

    with pytest.raises(StrictWorkflowRequestError):
        store.reserve_strict(request)

    assert store.inspect().request_count == 0


def test_unknown_request_database_version_is_rejected(tmp_path: Path) -> None:
    store = StrictWorkflowRequestStore(tmp_path / "unknown-version")
    store.initialize_new_database(schema_version=2)
    with sqlite3.connect(tmp_path / "unknown-version" / "requests.sqlite") as connection:
        connection.execute("PRAGMA user_version=99")

    with pytest.raises(StrictWorkflowRequestError):
        store.inspect()


def test_v1_to_v2_migration_rolls_back_and_keeps_verified_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import strict_requests

    store = StrictWorkflowRequestStore(tmp_path / "rollback")
    store.initialize_new_database()
    old = store.reserve_strict(_request())
    backup = tmp_path / "rollback-v1.backup"

    def stop_after_swap(stage: str) -> None:
        if stage == "v1_to_v2_after_swap":
            raise RuntimeError("test fault")

    monkeypatch.setattr(strict_requests, "_migration_checkpoint", stop_after_swap)
    with pytest.raises(strict_requests.StrictWorkflowRequestError):
        store.migrate_v1_to_v2(backup_path=backup)

    assert backup.is_file()
    assert store.inspect().user_version == 1
    assert store.read_binding(old.run_id) == old


def _strict_contract() -> dict[str, Any]:
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    return {
        "contract_version": 1,
        "input_schema": object_schema,
        "output_schema": object_schema,
        "variables": [],
    }


def _strict_contract_with_value() -> dict[str, Any]:
    contract = _strict_contract()
    input_schema = contract["input_schema"]
    assert isinstance(input_schema, dict)
    input_schema["properties"] = {"value": {"type": "integer"}}
    return contract


def _definition(name: str, tasks: list[dict[str, Any]]) -> str:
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


def test_private_definition_save_resolves_exact_revisions_and_keeps_default_closed(
    tmp_path: Path,
) -> None:
    store = StrictWorkflowDefinitionStore(tmp_path / "definitions")
    store.initialize_new_database()
    child = store.create(
        mutation_request_id="d6-child-save-0001",
        source_yaml=_definition("child", [{"done": {"set": {"ok": True}}}]),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
    )
    root_source = _definition(
        "root",
        [
            {
                "invoke-child": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": child.definition_id,
                        "revision": child.revision,
                        "input": {},
                    },
                }
            }
        ],
    )

    with pytest.raises(DefinitionInvalid):
        store.create(
            mutation_request_id="d6-root-save-0001",
            source_yaml=root_source,
            max_live_codex_jobs=1,
            contract=_strict_contract(),
        )

    root = store.create_d6(
        mutation_request_id="d6-root-save-0002",
        source_yaml=root_source,
        max_live_codex_jobs=1,
        contract=_strict_contract(),
        resolver=store.get_d6_exact,
    )
    assert root.revision == 1
    assert store.get_d6_exact(root.definition_id, 1).source_sha256 == root.source_sha256
    with pytest.raises(DefinitionRepositoryUnavailable):
        store.get(root.definition_id, 1)

    page = store.list(limit=10)
    assert [item.definition_id for item in page.items] == [child.definition_id]


def test_d6_definition_save_rejects_missing_target_before_mutation(tmp_path: Path) -> None:
    store = StrictWorkflowDefinitionStore(tmp_path / "definitions")
    store.initialize_new_database()
    source = _definition(
        "missing-target",
        [
            {
                "invoke-child": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": "99999999-9999-4999-8999-999999999999",
                        "revision": 1,
                        "input": {},
                    },
                }
            }
        ],
    )

    with pytest.raises(DefinitionInvalid):
        store.create_d6(
            mutation_request_id="d6-missing-target-0001",
            source_yaml=source,
            max_live_codex_jobs=1,
            contract=_strict_contract(),
            resolver=store.get_d6_exact,
        )

    assert store.list().items == ()


def test_private_d6_update_pins_new_revision_and_legacy_update_stays_closed(
    tmp_path: Path,
) -> None:
    store = StrictWorkflowDefinitionStore(tmp_path / "definitions")
    store.initialize_new_database()
    child = store.create(
        mutation_request_id="d6-i5c1-update-child-0001",
        source_yaml=_definition("child", [{"result": {"set": {"ok": True}}}]),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
    )

    def source(name: str) -> str:
        return _definition(
            name,
            [
                {
                    "invoke-child": {
                        "call": "codexbridge-workflow",
                        "with": {
                            "definition_id": child.definition_id,
                            "revision": child.revision,
                            "input": {},
                        },
                    }
                },
                {"result": {"set": {"version": name}}},
            ],
        )

    root = store.create_d6(
        mutation_request_id="d6-i5c1-update-root-0001",
        source_yaml=source("root-v1"),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
        resolver=store.get_d6_exact,
    )
    updated = store.update_d6(
        definition_id=root.definition_id,
        expected_revision=1,
        mutation_request_id="d6-i5c1-update-root-0002",
        source_yaml=source("root-v2"),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
        resolver=store.get_d6_exact,
    )

    assert updated.revision == 2
    assert store.get_d6_exact(root.definition_id, 1).source_sha256 == root.source_sha256
    assert store.get_d6_exact(root.definition_id, 2).source_sha256 == updated.source_sha256
    with pytest.raises(DefinitionRepositoryUnavailable):
        store.get(root.definition_id)
    with pytest.raises(DefinitionInvalid):
        store.update(
            definition_id=root.definition_id,
            expected_revision=2,
            mutation_request_id="d6-i5c1-update-legacy-0001",
            source_yaml=source("legacy-update"),
            max_live_codex_jobs=1,
            contract=_strict_contract(),
        )


def _save_pure_d6_graph(state_root: Path) -> tuple[StrictWorkflowDefinitionStore, str]:
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    child = definitions.create(
        mutation_request_id="d6-i5c1-child-save-0001",
        source_yaml=_definition("child", [{"done": {"set": {"ok": True}}}]),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
    )
    root_source = _definition(
        "root",
        [
            {
                "invoke-child": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": child.definition_id,
                        "revision": child.revision,
                        "input": {},
                    },
                }
            }
        ],
    )
    root = definitions.create_d6(
        mutation_request_id="d6-i5c1-root-save-0001",
        source_yaml=root_source,
        max_live_codex_jobs=1,
        contract=_strict_contract_with_value(),
        resolver=definitions.get_d6_exact,
    )
    return definitions, root.definition_id


def _save_agent_child_graph(state_root: Path) -> tuple[StrictWorkflowDefinitionStore, str]:
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    child = definitions.create(
        mutation_request_id="d6-i5c1-agent-child-0001",
        source_yaml=_definition(
            "agent-child",
            [
                {
                    "agent": {
                        "call": "codexbridge-agent",
                        "with": {
                            "provider": "codex",
                            "target": "default",
                            "session": {"mode": "new"},
                            "prompt": "Return a short result",
                            "bindings": {},
                            "response": {
                                "format": "json",
                                "schema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                },
                            },
                            "wait": False,
                        },
                    }
                }
            ],
        ),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
    )
    root_source = _definition(
        "agent-root",
        [
            {
                "invoke-child": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": child.definition_id,
                        "revision": child.revision,
                        "input": {},
                    },
                }
            }
        ],
    )
    root = definitions.create_d6(
        mutation_request_id="d6-i5c1-agent-root-0001",
        source_yaml=root_source,
        max_live_codex_jobs=1,
        contract=_strict_contract(),
        resolver=definitions.get_d6_exact,
    )
    return definitions, root.definition_id


def _root_run_directories(state_root: Path) -> list[Path]:
    return [path for path in state_root.iterdir() if path.is_dir() and path.name.startswith("run-")]


def test_private_d6_reservation_materializes_and_reopens_without_worker_start(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.d6_child_snapshot import _SNAPSHOT_DIRECTORY
    from codex_bridge.workflows.d6_reservation import (
        D6ReservationConflict,
        D6ReservationNeedsReconciliation,
        D6RootReservationCoordinator,
    )
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
    from codex_bridge.workflows.strict_executor import _d6_execution_checkpoint_binding

    state_root = tmp_path / "state"
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions, root_id = _save_pure_d6_graph(state_root)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    worker_manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace),),
        enable_isolated_strict_runtime=True,
    )
    service = WorkflowService(
        worker_manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
    )

    reserved = service._reserve_d6_root(
        definition_id=root_id,
        revision=1,
        client_request_id="d6-i5c1-reserve-0001",
        input_data={},
        workspace_root=str(workspace),
    )

    assert reserved.reservation.run_format_version == 3
    assert reserved.reservation.graph_sha256 == reserved.context.manifest.graph_sha256
    assert reserved.reservation.run_id == reserved.snapshot.context.manifest.run_id
    assert (reserved.run_directory / "manifest.json").is_file()
    assert (reserved.run_directory / _SNAPSHOT_DIRECTORY / "child-workflow-graph.json").is_file()
    assert (reserved.run_directory / _SNAPSHOT_DIRECTORY / "input.json").is_file()
    assert (reserved.run_directory / "variables.sqlite").is_file()
    assert (reserved.run_directory / "child-invocations.sqlite").is_file()
    ped_database = reserved.run_directory / "execution_checkpoints.sqlite"
    assert ped_database.is_file()
    ped_store = ExecutionCheckpointStore.open_existing(
        reserved.run_directory,
        _d6_execution_checkpoint_binding(reserved.context.manifest),
    )
    assert ped_store.read_binding().execution_id == reserved.reservation.run_id
    assert not (reserved.run_directory / "dbos.sqlite").exists()
    assert worker_manager._records == {}
    assert (
        ChildInvocationLedgerV2(
            reserved.run_directory, reserved.context
        ).verify_root_binding_readonly()
        is None
    )

    coordinator = D6RootReservationCoordinator(
        state_root,
        (str(workspace),),
        definition_store=definitions,
    )
    reopened = coordinator.verify_reserved_d6(reserved.reservation.run_id)
    assert reopened.reservation == reserved.reservation
    assert reopened.context.graph_plan.graph_sha256 == reserved.context.graph_plan.graph_sha256

    # Idempotent request replay must not restore a missing optional PED store.
    ped_database.unlink()

    replay = service._reserve_d6_root(
        definition_id=root_id,
        revision=1,
        client_request_id="d6-i5c1-reserve-0001",
        input_data={},
        workspace_root=str(workspace),
    )
    assert replay.replayed is True
    assert replay.reservation.run_id == reserved.reservation.run_id
    assert not ped_database.exists()
    assert len(_root_run_directories(state_root)) == 1

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_request_contract_bindings SET graph_sha256 = ? WHERE run_id = ?",
            ("9" * 64, reserved.reservation.run_id),
        )
    with pytest.raises(D6ReservationNeedsReconciliation):
        coordinator.verify_reserved_d6(reserved.reservation.run_id)
    assert StrictWorkflowRequestStore(state_root).inspect().request_count == 1

    with pytest.raises(D6ReservationConflict):
        service._reserve_d6_root(
            definition_id=root_id,
            revision=1,
            client_request_id="d6-i5c1-reserve-0001",
            input_data={"value": 1},
            workspace_root=str(workspace),
        )
    assert len(_root_run_directories(state_root)) == 1


def test_root_only_mixed_d6_reservation_reopens_and_replays_once(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_snapshot import _SNAPSHOT_DIRECTORY

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    root = definitions.create_d6(
        mutation_request_id="d6-root-only-mixed-create-01",
        source_yaml=_definition(
            "root-only-mixed",
            [
                {
                    "command": {
                        "call": "codexbridge-command",
                        "with": {"operation": "execute", "argv": ["python", "-V"]},
                    }
                },
                {
                    "git": {
                        "call": "codexbridge-git",
                        "with": {"operation": "observe", "base_commit": None},
                    }
                },
                {
                    "agent": {
                        "call": "codexbridge-agent",
                        "with": {
                            "provider": "codex",
                            "target": "default",
                            "session": {"mode": "new"},
                            "prompt": "Return a short result",
                            "bindings": {},
                            "response": {
                                "format": "json",
                                "schema": {"type": "object", "additionalProperties": False},
                            },
                            "wait": False,
                        },
                    }
                },
                {"result": {"set": {"ok": True}}},
            ],
        ),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
        resolver=definitions.get_d6_exact,
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
        enable_strict_agent=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
        enable_strict_agent=True,
    )
    try:
        reserved = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-root-only-mixed-request-01",
            input_data={},
            workspace_root=str(workspace),
        )

        graph = reserved.context.graph_plan
        assert graph.root.definition_id == root.definition_id
        assert len(graph.nodes) == 1
        assert graph.edges == ()
        assert graph.requires_agent is True
        graph_payload = json.loads(
            (reserved.run_directory / _SNAPSHOT_DIRECTORY / "child-workflow-graph.json").read_text(
                encoding="utf-8"
            )
        )
        assert len(graph_payload["nodes"]) == 1
        assert graph_payload["edges"] == []
        assert (reserved.run_directory / "agent-authority.json").is_file()
        assert (reserved.run_directory / "agent-authority.sha256").is_file()

        reopened = manager._verify_d6_run(
            reserved.run_directory,
            historical_readonly=False,
            codex_bridge_port=18000,
        )
        assert reopened.reservation == reserved.reservation
        assert reopened.context.graph_plan.edges == ()
        assert reopened.snapshot.context.graph_plan.graph_sha256 == graph.graph_sha256

        replay = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-root-only-mixed-request-01",
            input_data={},
            workspace_root=str(workspace),
        )
        assert replay.replayed is True
        assert replay.reservation.run_id == reserved.reservation.run_id
        assert StrictWorkflowRequestStore(state_root).inspect().request_count == 1
        assert len(_root_run_directories(state_root)) == 1
    finally:
        import asyncio

        asyncio.run(manager.shutdown())


def test_reserved_d6_root_reopens_after_valid_variable_mutation(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_reservation import (
        D6ReservationNeedsReconciliation,
        D6RootReservationCoordinator,
    )
    from codex_bridge.workflows.d6_variable_runtime import open_d6_root_variable_runtime

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    child = definitions.create(
        mutation_request_id="d6-i5c2-variable-child-01",
        source_yaml=_definition("variable-child", [{"done": {"set": {"ok": True}}}]),
        max_live_codex_jobs=1,
        contract=_strict_contract(),
    )
    root_contract = _strict_contract()
    root_contract["variables"] = [
        {
            "declaration_id": "count",
            "name": "count",
            "owner_scope": "workflow",
            "value_schema": {"type": "integer"},
            "sensitivity": "public",
        }
    ]
    root = definitions.create_d6(
        mutation_request_id="d6-i5c2-variable-root-01",
        source_yaml=_definition(
            "variable-root",
            [
                {
                    "initialize_count": {
                        "call": "codexbridge-variable",
                        "with": {
                            "operation": "initialize",
                            "declaration_id": "count",
                            "scope": "workflow",
                            "value": 0,
                        },
                    }
                },
                {
                    "invoke_child": {
                        "call": "codexbridge-workflow",
                        "with": {
                            "definition_id": child.definition_id,
                            "revision": 1,
                            "input": {},
                        },
                    }
                },
            ],
        ),
        max_live_codex_jobs=1,
        contract=root_contract,
        resolver=definitions.get_d6_exact,
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
        enable_strict_child_workflows=True,
    )
    try:
        reserved = service._reserve_d6_root(
            definition_id=root.definition_id,
            revision=1,
            client_request_id="d6-i5c2-variable-request-01",
            input_data={},
            workspace_root=str(workspace),
        )
        manifest = reserved.context.manifest
        revision = reserved.snapshot.revision(root.definition_id, 1)
        checkpoint_identity = {
            "execution_kind": "d6-root-v1",
            "run_id": manifest.run_id,
            "workflow_id": manifest.workflow_id,
            "definition_id": revision.definition_id,
            "definition_revision": revision.revision,
            "source_sha256": revision.source_sha256,
            "canonical_sha256": revision.canonical_sha256,
            "contract_sha256": revision.contract_sha256,
            "binding_digest": revision.binding_digest,
            "normalized_input_sha256": manifest.normalized_input_sha256,
            "root_request_digest": manifest.request_digest,
            "graph_sha256": manifest.graph_sha256,
        }
        runtime = open_d6_root_variable_runtime(
            reserved.snapshot,
            revision,
            checkpoint_identity,
        ).runtime_adapter
        prepared = runtime.prepare_mutation(
            {
                "operation": "initialize",
                "declaration_id": "count",
                "scope": "workflow",
                "value": 0,
            },
            node_id="/do/0/initialize_count",
            iteration_vector=(),
        )
        assert runtime.apply_prepared(prepared) == {"present": True, "value": 0}

        coordinator = D6RootReservationCoordinator(
            state_root,
            (str(tmp_path),),
            definition_store=definitions,
        )
        try:
            reopened = coordinator.verify_reserved_d6(manifest.run_id)
        except D6ReservationNeedsReconciliation:
            pytest.fail("valid D6 root variable progress was rejected during reservation reopen")
        assert reopened.reservation == reserved.reservation

        with sqlite3.connect(reserved.run_directory / "variables.sqlite") as connection:
            connection.execute("UPDATE variable_mutations SET after_digest = ?", ("0" * 64,))
        with pytest.raises(D6ReservationNeedsReconciliation):
            coordinator.verify_reserved_d6(manifest.run_id)
    finally:
        import asyncio

        asyncio.run(manager.shutdown())


def test_agent_descendant_requires_trusted_root_authority_and_stores_no_provider(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    _definitions, root_id = _save_agent_child_graph(state_root)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace),),
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    denied = WorkflowService(
        manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=False,
    )

    from codex_bridge.workflows.d6_reservation import (
        D6ReservationError,
        D6ReservationNeedsReconciliation,
    )

    with pytest.raises(D6ReservationError):
        denied._reserve_d6_root(
            definition_id=root_id,
            revision=1,
            client_request_id="d6-i5c1-agent-reserve-01",
            input_data={},
            workspace_root=str(workspace),
        )
    assert StrictWorkflowRequestStore(state_root).inspect().request_count == 0
    assert not [
        path for path in state_root.iterdir() if path.is_dir() and path.name.startswith("run-")
    ]

    enabled = WorkflowService(
        manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    reserved = enabled._reserve_d6_root(
        definition_id=root_id,
        revision=1,
        client_request_id="d6-i5c1-agent-reserve-02",
        input_data={},
        workspace_root=str(workspace),
    )

    assert (reserved.run_directory / "agent-authority.json").is_file()
    assert (reserved.run_directory / "agent-authority.sha256").is_file()
    assert not (reserved.run_directory / "agent_invocations.sqlite").exists()
    assert not (reserved.run_directory / "dbos.sqlite").exists()
    assert manager._records == {}

    changed_authority = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
    )
    with pytest.raises(D6ReservationNeedsReconciliation):
        changed_authority._reserve_d6_root(
            definition_id=root_id,
            revision=1,
            client_request_id="d6-i5c1-agent-reserve-02",
            input_data={},
            workspace_root=str(workspace),
        )
    assert StrictWorkflowRequestStore(state_root).inspect().request_count == 1


def test_reader_classifies_v3_only_with_matching_v2_reservation(tmp_path: Path) -> None:
    from codex_bridge.workflows.strict_reader_gate import (
        RunFormatVersion,
        StrictReaderGateError,
        classify_readonly,
    )

    state_root = tmp_path / "state"
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    _definitions, root_id = _save_pure_d6_graph(state_root)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    worker_manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace),),
        enable_isolated_strict_runtime=True,
    )
    service = WorkflowService(
        worker_manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
    )
    reserved = service._reserve_d6_root(
        definition_id=root_id,
        revision=1,
        client_request_id="d6-i5c2-reader-0001",
        input_data={},
        workspace_root=str(workspace),
    )
    manifest_path = reserved.run_directory / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = reserved.context.manifest

    assert (
        classify_readonly(
            state_root,
            reserved.reservation.run_id,
            manifest_bytes,
            expected_workflow_id=manifest.workflow_id,
            expected_request_digest=manifest.request_digest,
        )
        is RunFormatVersion.STRICT_V3
    )

    with sqlite3.connect(state_root / "requests.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_request_contract_bindings SET graph_sha256 = ? WHERE run_id = ?",
            ("0" * 64, manifest.run_id),
        )
    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            state_root,
            manifest.run_id,
            manifest_bytes,
            expected_workflow_id=manifest.workflow_id,
            expected_request_digest=manifest.request_digest,
        )


def test_reader_rejects_v3_manifest_against_matching_legacy_v0_identity(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.strict_reader_gate import (
        StrictReaderGateError,
        classify_readonly,
    )

    state_root = tmp_path / "state"
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    _definitions, root_id = _save_pure_d6_graph(state_root)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace),),
        enable_isolated_strict_runtime=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
    )
    reserved = service._reserve_d6_root(
        definition_id=root_id,
        revision=1,
        client_request_id="d6-i5c2-reader-0001",
        input_data={},
        workspace_root=str(workspace),
    )
    manifest = reserved.context.manifest

    legacy_root = tmp_path / "legacy-state"
    legacy_store = StrictWorkflowRequestStore(legacy_root)
    legacy_store.initialize_new_database()
    with sqlite3.connect(legacy_root / "requests.sqlite") as connection:
        connection.execute("DROP TABLE workflow_request_contract_bindings")
        connection.execute("PRAGMA user_version=0")
        connection.execute(
            "INSERT INTO workflow_requests (client_request_id, workflow_id, run_id, "
            "request_digest, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-d6-v0-collision-0001",
                manifest.workflow_id,
                manifest.run_id,
                manifest.request_digest,
                "running",
                "2026-12-04T00:00:00.000000Z",
                "2026-12-04T00:00:00.000000Z",
            ),
        )

    with pytest.raises(StrictReaderGateError):
        classify_readonly(
            legacy_root,
            manifest.run_id,
            (reserved.run_directory / "manifest.json").read_bytes(),
            expected_workflow_id=manifest.workflow_id,
            expected_request_digest=manifest.request_digest,
        )


def test_historical_d6_agent_verification_does_not_require_old_workspace_to_exist(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    _definitions, root_id = _save_agent_child_graph(state_root)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(workspace),),
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18000,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=True,
    )
    reserved = service._reserve_d6_root(
        definition_id=root_id,
        revision=1,
        client_request_id="d6-i5c2-historical-workspace-01",
        input_data={},
        workspace_root=str(workspace),
    )

    workspace.rmdir()
    reopened = manager._verify_d6_run(
        reserved.run_directory,
        historical_readonly=True,
    )

    assert reopened.context.manifest.run_id == reserved.reservation.run_id
