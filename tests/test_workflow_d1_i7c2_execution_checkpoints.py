from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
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
from codex_bridge.workflows.structured_loops import compile_structured_loop_plan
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


def test_interpreter_checkpoint_hook_records_standard_for_owner_and_iterations() -> None:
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
    assert [
        (phase, payload["node_pointer"], tuple(payload["iteration_vector"]))
        for phase, payload in events
    ] == [
        ("PRE", "/do/0/loop", ()),
        ("PRE", "/do/0/loop/do/0/inside", (0,)),
        ("POST", "/do/0/loop/do/0/inside", (0,)),
        ("PRE", "/do/0/loop/do/0/inside", (1,)),
        ("POST", "/do/0/loop/do/0/inside", (1,)),
        ("POST", "/do/0/loop", ()),
        ("PRE", "/do/1/tail", ()),
        ("POST", "/do/1/tail", ()),
    ]
    assert events[0][1]["ordinal"] == 1
    assert events[1][1]["ordinal"] != events[3][1]["ordinal"]
    assert events[1][1]["scope"] == "do[0].loop.iteration[0].do"
    assert events[3][1]["scope"] == "do[0].loop.iteration[1].do"
    assert events[5][1]["control_version"] == 2
    assert events[5][1]["control"]["loop_owner"] == {
        "mode": "for",
        "termination": "exhausted",
        "signals": [],
        "iteration_result_count": 2,
    }


@pytest.mark.parametrize(
    ("inner_operation", "outer_operation", "expected_outer_iterations", "inner_signals"),
    [("break", "continue", 2, 1), ("continue", "break", 1, 2)],
)
def test_d5_checkpoint_controls_distinguish_nested_consumption_from_switch(
    inner_operation: str,
    outer_operation: str,
    expected_outer_iterations: int,
    inner_signals: int,
) -> None:
    def marker(mode: str) -> dict[str, Any]:
        return {"version": 1, "mode": mode}

    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "test",
            "name": "d5-controls",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "outer": {
                    "metadata": {"codexbridge-loop": marker("for")},
                    "for": {"in": "${ [1, 2] }", "each": "outer_item", "at": "outer_index"},
                    "do": [
                        {
                            "inner": {
                                "metadata": {"codexbridge-loop": marker("for")},
                                "for": {
                                    "in": "${ [10, 20] }",
                                    "each": "inner_item",
                                    "at": "inner_index",
                                },
                                "do": [
                                    {
                                        "choose": {
                                            "switch": [
                                                {
                                                    "keep_going": {
                                                        "when": "${ true }",
                                                        "then": "continue",
                                                    }
                                                },
                                                {"default": {"then": "exit"}},
                                            ]
                                        }
                                    },
                                    {
                                        "inner_signal": {
                                            "call": "codexbridge-loop-control",
                                            "with": {"operation": inner_operation},
                                        }
                                    },
                                    {"unreachable": {"set": "${ 99 }"}},
                                ],
                            }
                        },
                        {
                            "outer_signal": {
                                "call": "codexbridge-loop-control",
                                "with": {"operation": outer_operation},
                            }
                        },
                        {"after_signal": {"set": "${ $outer_item }"}},
                    ],
                }
            }
        ],
    }
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": object_schema,
            "output_schema": object_schema,
            "variables": [],
        }
    )
    plan = compile_structured_loop_plan(definition, strict_contract=contract)
    events: list[tuple[str, Any]] = []

    def hook(phase: str, payload: Any) -> bool:
        events.append((phase, payload))
        return True

    result = Interpreter(
        definition,
        strict_variable_runtime=None,
        execution_checkpoint_hook=hook,
        _structured_loop_plan=plan,
        _strict_contract_override=contract,
    ).run({})

    assert len(result) == expected_outer_iterations
    inner_owner_posts = [
        payload
        for phase, payload in events
        if phase == "POST" and payload["node_pointer"] == "/do/0/outer/do/0/inner"
    ]
    assert len(inner_owner_posts) == expected_outer_iterations
    assert all(payload["control_version"] == 2 for payload in inner_owner_posts)
    assert all(
        len(payload["control"]["loop_owner"]["signals"]) == inner_signals
        for payload in inner_owner_posts
    )
    assert all(
        signal["operation"] == inner_operation
        and signal["target_loop_pointer"] == "/do/0/outer/do/0/inner"
        and signal["consumed_by_loop_pointer"] == "/do/0/outer/do/0/inner"
        and signal["propagated"] is False
        for payload in inner_owner_posts
        for signal in payload["control"]["loop_owner"]["signals"]
    )
    outer_owner_post = next(
        payload
        for phase, payload in events
        if phase == "POST" and payload["node_pointer"] == "/do/0/outer"
    )
    outer_signals = outer_owner_post["control"]["loop_owner"]["signals"]
    assert len(outer_signals) == expected_outer_iterations
    assert all(signal["operation"] == outer_operation for signal in outer_signals)
    assert all(
        signal["target_loop_pointer"] == "/do/0/outer"
        and signal["consumed_by_loop_pointer"] == "/do/0/outer"
        and signal["propagated"] is False
        for signal in outer_signals
    )

    control_nodes = {"/do/0/outer/do/0/inner/do/1/inner_signal", "/do/0/outer/do/1/outer_signal"}
    control_events = [
        (phase, payload) for phase, payload in events if payload["node_pointer"] in control_nodes
    ]
    assert control_events
    assert all(phase == "PRE" for phase, _payload in control_events)
    assert all(
        payload["control"]["loop_control_signal"]["post_unavailable_reason"]
        == "loop_control_transfer"
        for _phase, payload in control_events
    )
    assert all(
        payload["control"]["loop_control_signal"]["target_loop_pointer"]
        == (
            "/do/0/outer/do/0/inner"
            if payload["node_pointer"] == "/do/0/outer/do/0/inner/do/1/inner_signal"
            else "/do/0/outer"
        )
        for _phase, payload in control_events
    )
    switch_posts = [
        payload
        for phase, payload in events
        if phase == "POST" and payload["node_pointer"] == "/do/0/outer/do/0/inner/do/0/choose"
    ]
    assert switch_posts
    assert all(payload["control"]["branch"] == "continue" for payload in switch_posts)
    assert all("loop_control_signal" not in payload["control"] for payload in switch_posts)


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
@pytest.mark.parametrize("d5", [False, True])
async def test_service_initializes_ped_once_at_new_verified_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    d5: bool,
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
    d5_tasks = (
        [
            {
                "empty_loop": {
                    "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                    "for": {"in": "${ [] }", "each": "item"},
                    "do": [{"never": {"set": "${ $item }"}}],
                }
            }
        ]
        if d5
        else None
    )
    _definitions, revision, _contract_value = _prepared_definition(state_root, tasks=d5_tasks)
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


def test_non_d5_strict_runtime_checkpoints_standard_for_scope(tmp_path: Path) -> None:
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
    records = store.list_checkpoints(limit=20)
    assert [
        (item.kind, item.invocation.node_pointer, item.invocation.iteration_vector)
        for item in records
    ] == [
        ("PRE", "/do/0/loop", ()),
        ("PRE", "/do/0/loop/do/0/inside", (0,)),
        ("POST", "/do/0/loop/do/0/inside", (0,)),
        ("PRE", "/do/0/loop/do/0/inside", (1,)),
        ("POST", "/do/0/loop/do/0/inside", (1,)),
        ("POST", "/do/0/loop", ()),
        ("PRE", "/do/1/tail", ()),
        ("POST", "/do/1/tail", ()),
    ]
    loop_post = records[5]
    assert loop_post.control.version == 2
    assert loop_post.control.state["loop_owner"]["termination"] == "exhausted"
    assert loop_post.next_position is not None
    assert loop_post.next_position.value["node_pointer"] == "/do/1/tail"


def test_d5_strict_runtime_records_nested_for_while_and_zero_iteration_checkpoints(
    tmp_path: Path,
) -> None:
    tasks = [
        {
            "outer": {
                "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                "for": {"in": "${ [3, 4] }", "each": "item", "at": "outer_index"},
                "do": [
                    {
                        "inner": {
                            "metadata": {
                                "codexbridge-loop": {
                                    "version": 1,
                                    "mode": "while",
                                    "condition": "${ $inner_index < 2 }",
                                    "max_iterations": 3,
                                    "at": "inner_index",
                                }
                            },
                            "do": [{"inside": {"set": "${ $inner_index }"}}],
                        }
                    },
                    {
                        "empty": {
                            "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                            "for": {"in": "${ [] }", "each": "empty_item"},
                            "do": [{"never": {"set": "${ $empty_item }"}}],
                        }
                    },
                ],
                "output": {"as": "${ . }"},
                "export": {"as": "${ {loop_done: true} }"},
            }
        },
        {
            "zero": {
                "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                "for": {"in": "${ [] }", "each": "item"},
                "do": [{"never": {"set": "${ $item }"}}],
            }
        },
    ]
    adapter, run_dir = _reserved_adapter(tmp_path, tasks=tasks, output="${ {} }")
    _initialize_ped(adapter, run_dir)
    workspace = run_dir.parent.parent / "workspace"

    result = _run_strict(adapter, run_dir, (str(workspace.resolve()),))

    assert result["status"] == "succeeded"
    store = ExecutionCheckpointStore.open_read_only(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    records = store.list_checkpoints(limit=100)
    identities = {
        (item.kind, item.invocation.node_pointer, item.invocation.iteration_vector): item
        for item in records
    }
    assert {
        item.invocation.iteration_vector
        for item in records
        if item.invocation.node_pointer == "/do/0/outer"
    } == {()}
    assert {
        item.invocation.iteration_vector
        for item in records
        if item.invocation.node_pointer == "/do/0/outer/do/0/inner"
    } == {(0,), (1,)}
    assert {
        item.invocation.iteration_vector
        for item in records
        if item.invocation.node_pointer == "/do/0/outer/do/0/inner/do/0/inside"
    } == {(0, 0), (0, 1), (1, 0), (1, 1)}
    assert ("PRE", "/do/0/outer/do/1/empty", (0,)) in identities
    assert ("POST", "/do/0/outer/do/1/empty", (0,)) in identities
    assert ("PRE", "/do/1/zero", ()) in identities
    assert ("POST", "/do/1/zero", ()) in identities
    assert not any(item.invocation.node_pointer.endswith("/never") for item in records)

    invocation_by_id = {item.invocation.invocation_id: item.invocation for item in records}
    assert all(item.ordinal > 0 and item.scope for item in invocation_by_id.values())
    assert len({item.ordinal for item in invocation_by_id.values()}) == len(invocation_by_id)
    assert {
        item.invocation.scope
        for item in records
        if item.invocation.node_pointer == "/do/0/outer/do/0/inner"
    } == {
        "do[0].outer.iteration[0].do",
        "do[0].outer.iteration[1].do",
    }
    assert {
        item.invocation.scope
        for item in records
        if item.invocation.node_pointer == "/do/0/outer/do/0/inner/do/0/inside"
    } == {
        f"do[0].outer.iteration[{outer}].do[0].inner.iteration[{inner}].do"
        for outer in range(2)
        for inner in range(2)
    }
    sequence = {
        (item.kind, item.invocation.node_pointer, item.invocation.iteration_vector): index
        for index, item in enumerate(records)
    }
    assert sequence[("PRE", "/do/0/outer", ())] < sequence[("PRE", "/do/0/outer/do/0/inner", (0,))]
    assert (
        sequence[("POST", "/do/0/outer/do/0/inner", (0,))] < sequence[("POST", "/do/0/outer", ())]
    )
    for _kind, pointer, vector in identities:
        if ("PRE", pointer, vector) in sequence and ("POST", pointer, vector) in sequence:
            assert sequence[("PRE", pointer, vector)] < sequence[("POST", pointer, vector)]

    outer_post = identities[("POST", "/do/0/outer", ())]
    assert outer_post.control.version == 2
    assert outer_post.control.state["loop_owner"]["mode"] == "for"
    assert outer_post.control.state["loop_owner"]["termination"] == "exhausted"
    assert outer_post.variables.value["phases"]["output"] is not None
    assert outer_post.variables.value["phases"]["export"] is not None
    assert outer_post.next_position is not None
    assert outer_post.next_position.value["node_pointer"] == "/do/1/zero"
    inner_posts = [identities[("POST", "/do/0/outer/do/0/inner", (outer,))] for outer in range(2)]
    condition_step_names = [
        [
            ref.identity.get("action_identity")
            for ref in item.evidence_refs
            if type(ref.identity.get("action_identity")) is str
            and '"action":"condition"' in ref.identity["action_identity"]
        ]
        for item in inner_posts
    ]
    assert [len(names) for names in condition_step_names] == [3, 3], condition_step_names

    # The immutable identity and exact payload remain idempotent on append replay.
    outer_pre = identities[("PRE", "/do/0/outer", ())]
    writable_store = ExecutionCheckpointStore.open_existing(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    assert (
        writable_store.append_pre(
            outer_pre.invocation,
            effective_input=outer_pre.effective_input.value
            if outer_pre.effective_input is not None and outer_pre.effective_input.present
            else None,
            variables=outer_pre.variables.value if outer_pre.variables.present else None,
            control=VersionedControlPayload(
                outer_pre.control.version or 1, outer_pre.control.state
            ),
            input_origin=outer_pre.input_origin or "EXECUTED",
        )
        == outer_pre
    )
    assert (
        writable_store.append_post(
            outer_post.invocation,
            effective_output=outer_post.effective_output.value
            if outer_post.effective_output is not None and outer_post.effective_output.present
            else None,
            variables=outer_post.variables.value if outer_post.variables.present else None,
            control=VersionedControlPayload(
                outer_post.control.version or 1, outer_post.control.state
            ),
            next_position=outer_post.next_position.value
            if outer_post.next_position is not None and outer_post.next_position.present
            else None,
            output_origin=outer_post.output_origin or "EXECUTED",
            evidence_refs=outer_post.evidence_refs,
        )
        == outer_post
    )

    old_adapter, old_run_dir = _reserved_adapter(
        tmp_path / "old",
        tasks=tasks,
        output="${ {} }",
    )
    old_workspace = old_run_dir.parent.parent / "workspace"
    assert not (old_run_dir / "execution_checkpoints.sqlite").exists()
    old_result = _run_strict(old_adapter, old_run_dir, (str(old_workspace.resolve()),))
    assert old_result["status"] == "succeeded"
    assert not (old_run_dir / "execution_checkpoints.sqlite").exists()


def test_d5_checkpoints_keep_verified_variable_mutation_and_historical_projection(
    tmp_path: Path,
) -> None:
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    contract = {
        "contract_version": 1,
        "input_schema": object_schema,
        "output_schema": object_schema,
        "variables": [
            {
                "declaration_id": "count",
                "name": "count",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            }
        ],
    }
    tasks = [
        {
            "loop": {
                "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                "for": {"in": "${ [2, 3] }", "each": "item", "at": "index"},
                "do": [
                    {
                        "update": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "assign",
                                "declaration_id": "count",
                                "scope": "workflow",
                                "value": "${ $item }",
                            },
                        }
                    },
                    {"read": {"set": '${ $cbvars.workflow["count"] }'}},
                ],
            }
        }
    ]
    adapter, run_dir = _reserved_adapter(
        tmp_path,
        tasks=tasks,
        output="${ {} }",
        contract=contract,
    )
    _initialize_ped(adapter, run_dir)
    workspace = run_dir.parent.parent / "workspace"

    result = _run_strict(adapter, run_dir, (str(workspace.resolve()),))

    assert result["status"] == "succeeded"
    store = ExecutionCheckpointStore.open_read_only(
        run_dir,
        _execution_checkpoint_binding(adapter._verified_manifest),
    )
    records = store.list_checkpoints(limit=50)
    update_posts = [
        item
        for item in records
        if item.kind == "POST" and item.invocation.node_pointer == "/do/0/loop/do/0/update"
    ]
    read_pres = [
        item
        for item in records
        if item.kind == "PRE" and item.invocation.node_pointer == "/do/0/loop/do/1/read"
    ]
    assert [item.invocation.iteration_vector for item in update_posts] == [(0,), (1,)]
    assert [
        item.variables.value["durable_mutation"]["after"]["value"] for item in update_posts
    ] == [2, 3]
    assert all(
        "variable-mutation" in {ref.evidence_type for ref in item.evidence_refs}
        for item in update_posts
    )
    assert [
        item.variables.value["phases"]["operation"]["cbvars"]["workflow"]["count"]
        for item in read_pres
    ] == [2, 3]
    assert len({item.invocation.invocation_id for item in update_posts}) == 2


@pytest.mark.parametrize("failure_kind", ["pre", "post", "evidence"])
def test_d5_ped_failure_preserves_loop_control_and_workflow_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    from codex_bridge.workflows import strict_executor

    tasks = [
        {
            "loop": {
                "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                "for": {"in": "${ [1, 2] }", "each": "item"},
                "do": [
                    {
                        "stop": {
                            "call": "codexbridge-loop-control",
                            "with": {"operation": "break"},
                        }
                    },
                    {"unreachable": {"set": "${ 99 }"}},
                ],
            }
        },
        {"tail": {"set": '${ {"done": true} }', "then": "exit"}},
    ]
    object_schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    contract = {
        "contract_version": 1,
        "input_schema": object_schema,
        "output_schema": {
            **object_schema,
            "properties": {"done": {"type": "boolean"}},
            "required": ["done"],
        },
        "variables": [],
    }
    adapter, run_dir = _reserved_adapter(tmp_path, tasks=tasks, output="${ . }", contract=contract)
    _initialize_ped(adapter, run_dir)
    workspace = run_dir.parent.parent / "workspace"
    dispatch_calls = 0

    def fail_if_dispatched(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal dispatch_calls
        dispatch_calls += 1
        raise AssertionError("unexpected external dispatch")

    monkeypatch.setattr(strict_executor, "_execute_d5_agent_action", fail_if_dispatched)
    if failure_kind == "evidence":

        def fail_evidence_construction(*_args: Any, **_kwargs: Any) -> Any:
            raise TypeError("synthetic evidence construction failure")

        monkeypatch.setattr(strict_executor, "EvidenceReference", fail_evidence_construction)
    else:
        failure_type = (
            ExecutionCheckpointCapacityExceeded
            if failure_kind == "pre"
            else ExecutionCheckpointConflict
        )

        def fail_append(*_args: Any, **_kwargs: Any) -> Any:
            raise failure_type()

        monkeypatch.setattr(
            ExecutionCheckpointStore,
            "append_pre" if failure_kind == "pre" else "append_post",
            fail_append,
        )

    result = _run_strict(adapter, run_dir, (str(workspace.resolve()),))

    assert result["status"] == "succeeded"
    assert result["result"] == {"done": True}
    assert dispatch_calls == 0


def test_d5_checkpoint_evidence_serialization_failure_is_diagnostic_only() -> None:
    from codex_bridge.workflows import strict_executor

    class Recorder:
        def __init__(self) -> None:
            self.unavailable_records: list[tuple[str | None, tuple[int, ...] | None]] = []
            self.evidence: list[Any] = []

        def unavailable(
            self,
            node_pointer: str | None = None,
            iteration_vector: tuple[int, ...] | None = None,
        ) -> None:
            self.unavailable_records.append((node_pointer, iteration_vector))

        def add_evidence(
            self, _node_pointer: str, _iteration_vector: tuple[int, ...], evidence: Any
        ) -> None:
            self.evidence.append(evidence)

    recorder = Recorder()
    strict_executor._record_verified_d5_checkpoint_evidence(
        recorder,
        action="loop_entry",
        payload={"node_id": "/do/0/loop", "iteration_vector": [], "unserializable": object()},
        result={},
        identity={},
        plan_sha256="0" * 64,
    )

    assert recorder.unavailable_records == [("/do/0/loop", ())]
    assert recorder.evidence == []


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
