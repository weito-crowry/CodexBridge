from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointCapacityExceeded,
    ExecutionCheckpointConflict,
    ExecutionCheckpointStore,
    VersionedControlPayload,
)
from codex_bridge.workflows.interpreter import Interpreter
from codex_bridge.workflows.strict_executor import (
    _execution_checkpoint_binding,
    _initialize_execution_checkpoint_store_for_new_strict_run,
)
from tests.test_workflow_d1_i7b_variable_runtime import _call, _reserved_adapter
from tests.test_workflow_d2_i4b_runtime import _agent_task, _agent_wire, _reserved_agent_run


def test_interpreter_optional_checkpoint_hook_observes_pre_and_post() -> None:
    definition = {
        "document": {"dsl": "1.0.3", "namespace": "test", "name": "hook", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"finish": {"set": '${ {"ok": true} }', "then": "exit"}}],
    }
    events: list[tuple[str, Any]] = []

    def hook(phase: str, payload: Any) -> bool:
        events.append((phase, payload))
        return True

    assert Interpreter(definition).run({}) == {"ok": True}
    assert Interpreter(definition, execution_checkpoint_hook=hook).run({}) == {"ok": True}
    assert [phase for phase, _payload in events] == ["PRE", "POST"]


def test_interpreter_checkpoint_hook_skips_loop_owner_and_iterations() -> None:
    definition = {
        "document": {"dsl": "1.0.3", "namespace": "test", "name": "loop", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "loop": {
                    "for": {"in": "${ [1, 2] }", "each": "item"},
                    "do": [{"inside": {"set": "${ $item }"}}],
                }
            },
            {"tail": {"set": '${ "done" }', "then": "exit"}},
        ],
    }
    events: list[tuple[str, Any]] = []

    def hook(phase: str, payload: Any) -> bool:
        events.append((phase, payload))
        return True

    assert Interpreter(definition, execution_checkpoint_hook=hook).run({}) == "done"
    assert [phase for phase, _payload in events] == ["PRE", "POST"]
    assert {payload["node_pointer"] for _phase, payload in events} == {"/do/1/tail"}


def test_interpreter_action_exception_does_not_emit_checkpoint_post() -> None:
    definition = {
        "document": {"dsl": "1.0.3", "namespace": "test", "name": "failure", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"broken": {"set": '${ "valid input" }'}}],
    }
    events: list[str] = []

    def hook(phase: str, _payload: Any) -> bool:
        events.append(phase)
        return True

    def fail_action(*_args: Any) -> Any:
        raise RuntimeError("synthetic action failure")

    with pytest.raises(RuntimeError, match="synthetic action failure"):
        Interpreter(
            definition,
            step_runner=fail_action,
            execution_checkpoint_hook=hook,
        ).run({})
    assert events == ["PRE"]


def _run_strict(
    adapter: Any,
    run_dir: Path,
    allowed_roots: tuple[str, ...],
    *,
    execution_mode: str = "isolated",
) -> dict[str, Any]:
    from dbos import DBOS, SetWorkflowID

    from codex_bridge.workflows import strict_executor, worker

    DBOS(config=worker._dbos_config(run_dir / "dbos.sqlite"))
    DBOS.launch()
    try:
        with SetWorkflowID(str(adapter.checkpoint_identity["workflow_id"])):
            handle = DBOS.start_workflow(
                strict_executor.execute_strict_ows_workflow,
                run_dir.name,
                str(run_dir.parent),
                list(allowed_roots),
                execution_mode,
            )
        return handle.get_result()
    finally:
        DBOS.destroy()


def _initialize_ped(adapter: Any, run_dir: Path) -> None:
    manifest = adapter._verified_manifest
    assert manifest is not None
    assert _initialize_execution_checkpoint_store_for_new_strict_run(run_dir, manifest)


@pytest.mark.asyncio
async def test_service_initializes_ped_once_at_new_verified_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
    from codex_bridge.workflows.manager import WorkflowManagerError
    from codex_bridge.workflows.service import WorkflowReconciliationRequired, WorkflowService
    from codex_bridge.workflows.strict_definition_repository import (
        StrictWorkflowDefinitionRepository,
    )
    from tests.test_workflow_d1_i7c2_isolated_runtime import _manager, _prepared_definition

    state_root = tmp_path / "state"
    state_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _definitions, revision, _contract_value = _prepared_definition(state_root)
    manager = _manager(state_root, workspace, enabled=True)
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
    )
    initialization_calls = 0
    start_calls = 0
    initialize = ExecutionCheckpointStore.initialize_new_database.__func__

    def capture_initialize(cls: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal initialization_calls
        initialization_calls += 1
        return initialize(cls, *args, **kwargs)

    async def fail_worker_start(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal start_calls
        start_calls += 1
        raise WorkflowManagerError("injected worker start failure")

    monkeypatch.setattr(
        ExecutionCheckpointStore,
        "initialize_new_database",
        classmethod(capture_initialize),
    )
    monkeypatch.setattr(manager, "start_worker", fail_worker_start)
    request = {
        "repository": StrictWorkflowDefinitionRepository(state_root),
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "client_request_id": "ped-r1b-new-reservation-01",
        "input_data": {"value": 1},
        "workspace_root": str(workspace.resolve()),
    }
    try:
        with pytest.raises(WorkflowReconciliationRequired) as first:
            await service.start_saved_workflow(**request)
        run_dir = state_root / first.value.snapshot.run_id
        database = run_dir / "execution_checkpoints.sqlite"
        assert database.is_file()
        with sqlite3.connect(database) as connection:
            binding = connection.execute("SELECT run_id, execution_id FROM run_binding").fetchone()
        assert binding == (first.value.snapshot.run_id, first.value.snapshot.run_id)
        assert (initialization_calls, start_calls) == (1, 1)

        with pytest.raises(WorkflowReconciliationRequired) as replay:
            await service.start_saved_workflow(**request)
        assert replay.value.snapshot.run_id == first.value.snapshot.run_id
        assert (initialization_calls, start_calls) == (1, 1)
    finally:
        await manager.shutdown()


def test_non_d5_strict_runtime_records_effective_boundaries_and_replays_idempotently(
    tmp_path: Path,
) -> None:
    tasks = [
        {
            "make": {
                "set": '${ {"route": "finish", "value": 5} }',
                "output": {"as": '${ {"route": .route, "value": .value + 1} }'},
                "export": {"as": '${ {"seen": .value} }'},
            }
        },
        {
            "initialize": {
                "call": "codexbridge-variable",
                "with": _call("initialize", "count", value="${ .value }"),
                "output": {"as": "${ .value }"},
                "export": {"as": '${ {"seen": .} }'},
            }
        },
        {
            "delete_count": {
                "call": "codexbridge-variable",
                "with": _call("variable_delete", "count"),
            }
        },
        {
            "initialize_nullable": {
                "call": "codexbridge-variable",
                "with": _call("initialize", "nullable", value=None),
            }
        },
        {
            "choose": {
                "switch": [
                    {"complete": {"when": "${ $context.seen == 6 }", "then": "complete"}},
                    {"default": {"then": "exit"}},
                ]
            }
        },
        {"skipped": {"set": '${ "skipped" }'}},
        {"complete": {"set": '${ {"done": true} }', "then": "exit"}},
    ]
    adapter, run_dir = _reserved_adapter(tmp_path, tasks=tasks, output="${ {} }")
    _initialize_ped(adapter, run_dir)
    workspace = run_dir.parent.parent / "workspace"

    result = _run_strict(adapter, run_dir, (str(workspace.resolve()),))

    assert result["status"] == "succeeded"
    assert result["result"] == {}
    assert adapter._store.read_root_projection() == {"nullable": None}
    store = ExecutionCheckpointStore.open_existing(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    records = store.list_checkpoints(limit=100)
    expected_nodes = [
        "/do/0/make",
        "/do/1/initialize",
        "/do/2/delete_count",
        "/do/3/initialize_nullable",
        "/do/4/choose",
        "/do/6/complete",
    ]
    assert [(item.kind, item.invocation.node_pointer) for item in records] == [
        (kind, node) for node in expected_nodes for kind in ("PRE", "POST")
    ]

    make_pre, make_post = records[:2]
    assert make_pre.effective_input is not None and make_pre.effective_input.value == {}
    assert make_post.effective_output is not None
    assert make_post.effective_output.value == {"route": "finish", "value": 6}
    assert make_post.variables.value["context"] == {"seen": 6}
    assert make_post.next_position is not None
    assert make_post.next_position.value["node_pointer"] == "/do/1/initialize"

    mutation_pre, mutation_post = records[2:4]
    assert mutation_pre.effective_input is not None
    assert mutation_pre.effective_input.value == {"route": "finish", "value": 6}
    assert mutation_post.effective_output is not None
    assert mutation_post.effective_output.value == 6
    assert mutation_post.variables.value["durable_mutation"]["after"] == {
        "present": True,
        "value": 6,
    }
    assert {item.evidence_type for item in mutation_post.evidence_refs} >= {
        "dbos-step",
        "variable-mutation",
    }

    missing_post = records[5]
    assert missing_post.effective_output is not None
    assert missing_post.effective_output.present is True
    assert missing_post.effective_output.value == {"present": False}

    null_post = records[7]
    assert null_post.effective_output is not None
    assert null_post.effective_output.present is True
    assert null_post.effective_output.value == {"present": True, "value": None}

    switch_pre, switch_post = records[8:10]
    assert switch_pre.effective_input is not None
    assert switch_pre.effective_input.value == {"present": True, "value": None}
    assert switch_post.next_position is not None
    assert switch_post.next_position.value["node_pointer"] == "/do/6/complete"
    complete_post = records[-1]
    assert complete_post.effective_output is not None
    assert complete_post.effective_output.value == {"done": True}
    assert complete_post.next_position is not None
    assert complete_post.next_position.value["scope_terminal"] is True

    # Replaying the same verified payloads returns the immutable rows unchanged.
    for record in records:
        if record.kind == "PRE":
            replayed = store.append_pre(
                record.invocation,
                effective_input=record.effective_input.value
                if record.effective_input is not None and record.effective_input.present
                else None,
                variables=record.variables.value if record.variables.present else None,
                control=VersionedControlPayload(record.control.version or 1, record.control.state),
                input_origin=record.input_origin or "EXECUTED",
            )
        else:
            replayed = store.append_post(
                record.invocation,
                effective_output=record.effective_output.value
                if record.effective_output is not None and record.effective_output.present
                else None,
                variables=record.variables.value if record.variables.present else None,
                control=VersionedControlPayload(record.control.version or 1, record.control.state),
                next_position=record.next_position.value
                if record.next_position is not None and record.next_position.present
                else None,
                output_origin=record.output_origin or "EXECUTED",
                evidence_refs=record.evidence_refs,
            )
        assert replayed == record
    assert store.inspect().checkpoint_count == 12


def test_null_output_is_present_and_existing_run_missing_ped_is_not_created(tmp_path: Path) -> None:
    adapter, run_dir = _reserved_adapter(
        tmp_path / "null",
        tasks=[{"null_value": {"set": "${ null }"}}, {"tail": {"set": "${ . }"}}],
        output="${ {} }",
    )
    workspace = run_dir.parent.parent / "workspace"
    _initialize_ped(adapter, run_dir)

    result = _run_strict(adapter, run_dir, (str(workspace.resolve()),))

    assert result["status"] == "succeeded"
    store = ExecutionCheckpointStore.open_read_only(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    records = store.list_checkpoints(limit=10)
    assert records[1].effective_output is not None
    assert records[1].effective_output.present is True
    assert records[1].effective_output.value is None
    assert records[2].effective_input is not None
    assert records[2].effective_input.present is True
    assert records[2].effective_input.value is None

    existing_adapter, existing_run_dir = _reserved_adapter(
        tmp_path / "existing",
        tasks=[{"tail": {"set": "${ . }"}}],
        output="${ {} }",
    )
    existing_workspace = existing_run_dir.parent.parent / "workspace"
    assert not (existing_run_dir / "execution_checkpoints.sqlite").exists()

    existing_result = _run_strict(
        existing_adapter,
        existing_run_dir,
        (str(existing_workspace.resolve()),),
    )

    assert existing_result["status"] == "succeeded"
    assert not (existing_run_dir / "execution_checkpoints.sqlite").exists()
    assert (existing_run_dir / "workflow-diagnostics.sqlite").exists()


def test_non_d5_strict_runtime_does_not_checkpoint_standard_for_scope(tmp_path: Path) -> None:
    adapter, run_dir = _reserved_adapter(
        tmp_path,
        tasks=[
            {
                "loop": {
                    "for": {"in": "${ [1, 2] }", "each": "item"},
                    "do": [{"inside": {"set": "${ $item }"}}],
                }
            },
            {"tail": {"set": '${ "done" }', "then": "exit"}},
        ],
        output="${ {} }",
    )
    _initialize_ped(adapter, run_dir)
    workspace = run_dir.parent.parent / "workspace"

    result = _run_strict(adapter, run_dir, (str(workspace.resolve()),))

    assert result["status"] == "succeeded"
    store = ExecutionCheckpointStore.open_read_only(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    assert [
        (item.kind, item.invocation.node_pointer) for item in store.list_checkpoints(limit=10)
    ] == [
        ("PRE", "/do/1/tail"),
        ("POST", "/do/1/tail"),
    ]


@pytest.mark.parametrize(
    ("failure_stage", "failure_type"),
    [
        ("initialize", "storage"),
        ("pre", "capacity"),
        ("post", "conflict"),
        ("none", "none"),
    ],
)
def test_ped_failure_does_not_change_agent_execution_or_dispatch_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    failure_type: str,
) -> None:
    from codex_bridge.workflows import strict_executor
    from codex_bridge.workflows.agent_contracts import (
        DispatchReceipt,
        Observation,
        PreparedProviderRequest,
        ProviderRegistry,
        codex_agent_capabilities,
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger

    tasks = [_agent_task("invoke", _agent_wire(prompt="hello", bindings={}, wait=True))]
    adapter, run_dir, allowed_roots, context = _reserved_agent_run(tmp_path, tasks)
    manifest = adapter._verified_manifest
    assert manifest is not None

    class FakeProvider:
        def __init__(self) -> None:
            self.dispatch_count = 0

        def capabilities(self, target: str) -> Any:
            assert target == "default"
            return codex_agent_capabilities(context)

        def prepare(self, request: Any, target_context: Any) -> PreparedProviderRequest:
            assert target_context == context
            return PreparedProviderRequest(request, target_context)

        def preflight(self, prepared: Any) -> None:
            return None

        def dispatch(self, prepared: Any, client_request_id: str) -> DispatchReceipt:
            assert client_request_id.startswith("cba-")
            self.dispatch_count += 1
            return DispatchReceipt.accepted(
                handle={"thread_id": "thread_12345678", "turn_id": "turn_12345678"},
                remote_state="in_progress",
            )

        def observe(self, handle: object, target_context: Any) -> Observation:
            return Observation(
                "COMPLETED",
                handle={"thread_id": "thread_12345678", "turn_id": "turn_12345678"},
                remote_state="completed",
                final_text='{"call":"ok"}',
            )

        def interrupt(self, *_args: Any) -> DispatchReceipt:
            raise AssertionError("unexpected interrupt")

    provider = FakeProvider()
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    monkeypatch.setattr(
        strict_executor,
        "build_codex_agent_runtime",
        lambda **_kwargs: (provider, registry, context),
    )
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")

    if failure_stage == "initialize":

        def fail_initialize(*_args: Any, **_kwargs: Any) -> Any:
            from codex_bridge.workflows.execution_checkpoints import (
                ExecutionCheckpointStorageUnavailable,
            )

            raise ExecutionCheckpointStorageUnavailable()

        monkeypatch.setattr(ExecutionCheckpointStore, "initialize_new_database", fail_initialize)
        assert not _initialize_execution_checkpoint_store_for_new_strict_run(run_dir, manifest)
    elif failure_stage in {"pre", "post"}:
        _initialize_ped(adapter, run_dir)
        error_type = (
            ExecutionCheckpointCapacityExceeded
            if failure_type == "capacity"
            else ExecutionCheckpointConflict
        )

        def fail_append(*_args: Any, **_kwargs: Any) -> Any:
            raise error_type()

        method = "append_pre" if failure_stage == "pre" else "append_post"
        monkeypatch.setattr(ExecutionCheckpointStore, method, fail_append)
    else:
        _initialize_ped(adapter, run_dir)

    result = _run_strict(adapter, run_dir, allowed_roots, execution_mode="authorized_agent")

    assert result["status"] == "succeeded"
    assert provider.dispatch_count == 1
    if failure_stage != "none":
        diagnostic_path = run_dir / "workflow-diagnostics.sqlite"
        with sqlite3.connect(diagnostic_path) as connection:
            diagnostic_rows = connection.execute(
                "SELECT diagnostic_json FROM diagnostics ORDER BY event_id"
            ).fetchall()
        diagnostic_text = "\n".join(row[0] for row in diagnostic_rows)
        assert '"stage":"execution_checkpoint"' in diagnostic_text
        assert '"reason_code":"observation_unavailable"' in diagnostic_text
        assert "hello" not in diagnostic_text
    ledger = AgentInvocationLedger.open_existing(run_dir, adapter.checkpoint_identity, context)
    records = ledger.list_invocations(limit=10)
    assert len(records) == 1
    assert records[0].result_json is not None
    if failure_stage in {"pre", "post"}:
        store = ExecutionCheckpointStore.open_read_only(
            run_dir,
            _execution_checkpoint_binding(manifest),
        )
        checkpoint_kinds = [item.kind for item in store.list_checkpoints(limit=10)]
        assert checkpoint_kinds == ([] if failure_stage == "pre" else ["PRE"])
    if failure_stage == "none":
        store = ExecutionCheckpointStore.open_read_only(
            run_dir,
            _execution_checkpoint_binding(manifest),
        )
        post = store.get_checkpoint(store.list_checkpoints(limit=1)[0].invocation, "POST")
        assert post.effective_output is not None
        assert post.effective_output.value["status"] == "SUCCEEDED"
        assert {item.evidence_type for item in post.evidence_refs} >= {
            "dbos-step",
            "agent-request",
            "agent-dispatch-receipt",
            "agent-result",
        }


def test_agent_failed_envelope_is_saved_as_effective_output_not_success_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import strict_executor
    from codex_bridge.workflows.agent_contracts import (
        AgentContractError,
        DispatchReceipt,
        PreparedProviderRequest,
        ProviderRegistry,
        codex_agent_capabilities,
    )
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger

    adapter, run_dir, allowed_roots, context = _reserved_agent_run(
        tmp_path,
        [_agent_task("invoke", _agent_wire(prompt="hello", bindings={}, wait=True))],
    )
    _initialize_ped(adapter, run_dir)

    class FailedProvider:
        dispatch_count = 0

        def capabilities(self, target: str) -> Any:
            return codex_agent_capabilities(context)

        def prepare(self, request: Any, target_context: Any) -> PreparedProviderRequest:
            return PreparedProviderRequest(request, target_context)

        def preflight(self, prepared: Any) -> None:
            raise AgentContractError("unsupported_option")

        def dispatch(self, *_args: Any) -> DispatchReceipt:
            self.dispatch_count += 1
            raise AssertionError("preflight failure must not dispatch")

        def observe(self, *_args: Any) -> Any:
            raise AssertionError("preflight failure must not observe")

        def interrupt(self, *_args: Any) -> Any:
            raise AssertionError("preflight failure must not interrupt")

    provider = FailedProvider()
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    monkeypatch.setattr(
        strict_executor,
        "build_codex_agent_runtime",
        lambda **_kwargs: (provider, registry, context),
    )
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_STRICT_AGENT_ENABLED", "1")
    monkeypatch.setenv("CODEXBRIDGE_WORKFLOW_BRIDGE_PORT", "18001")

    result = _run_strict(adapter, run_dir, allowed_roots, execution_mode="authorized_agent")

    assert result["status"] == "succeeded"
    assert provider.dispatch_count == 0
    store = ExecutionCheckpointStore.open_read_only(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    post = store.get_checkpoint(
        store.list_checkpoints(limit=1)[0].invocation,
        "POST",
    )
    assert post.effective_output is not None
    assert post.effective_output.value["status"] == "FAILED"
    result_evidence = next(
        item for item in post.evidence_refs if item.evidence_type == "agent-result"
    )
    assert result_evidence.identity["dispatch_state"] == "PREPARED"
    assert "agent-dispatch-receipt" not in {item.evidence_type for item in post.evidence_refs}
    ledger = AgentInvocationLedger.open_existing(run_dir, adapter.checkpoint_identity, context)
    records = ledger.list_invocations(limit=10)
    assert len(records) == 1
    assert records[0].result_json is not None
    import json

    assert json.loads(records[0].result_json)["status"] == "FAILED"
