from __future__ import annotations

import base64
import hashlib
import json
import os
import pickle
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows import debug_runtime as debug_runtime_module
from codex_bridge.workflows.debug_runtime import (
    DebugRuntimeError,
    WorkflowDebugBoundary,
    _send_debug_permission_command,
    close_debug_session_after_success,
    debug_session_store_exists,
    open_debug_boundary_if_enabled,
)
from codex_bridge.workflows.debug_session_store import (
    DebugSessionConflict,
    DebugSessionStorageUnavailable,
    DebugSessionStore,
    PermissionKind,
)
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointRunBinding
from codex_bridge.workflows.interpreter import Interpreter

_ROOT_ID = "r4-b-debug-root"
_CHILD_ID = "r4-b-debug-child"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _binding(workflow_id: str = _ROOT_ID) -> ExecutionCheckpointRunBinding:
    run_id = "run-" + _digest(workflow_id)[:32]
    return ExecutionCheckpointRunBinding(
        run_id=run_id,
        workflow_id=workflow_id,
        execution_id=run_id,
        definition_id="33333333-3333-4333-8333-333333333333",
        definition_revision=4,
        source_sha256=_digest("source"),
        contract_sha256=_digest("contract"),
        binding_digest=_digest("binding"),
        normalized_input_sha256=_digest("input"),
    )


def _payload(index: int = 0) -> dict[str, Any]:
    return {
        "task_identity": f"do[{index}].agent",
        "operation": "call",
        "node_pointer": f"/do/{index}/agent",
        "iteration_vector": [],
        "ordinal": index + 1,
        "scope": "do",
        "effective_input": {},
        "variables": {"scope": {}, "context": {}, "input": {}, "phases": {}},
        "control": {"state": "before_action"},
    }


def _store(
    run_directory: Path,
    *,
    binding: ExecutionCheckpointRunBinding | None = None,
    target_workflow_id: str = _ROOT_ID,
) -> DebugSessionStore:
    return DebugSessionStore.initialize_new_database(
        run_directory,
        _binding() if binding is None else binding,
        target_workflow_id=target_workflow_id,
    )


def _send_for_current_visit(
    store: DebugSessionStore,
    binding: ExecutionCheckpointRunBinding,
    *,
    command: PermissionKind,
    request_key: str,
    sent: list[dict[str, Any]],
) -> dict[str, Any]:
    session = store.read_session()
    assert session.current_visit_key is not None

    def send(
        target_workflow_id: str,
        payload: dict[str, Any],
        *,
        topic: str,
        idempotency_key: str,
    ) -> None:
        assert target_workflow_id == binding.workflow_id
        sent.append(
            {
                "target_workflow_id": target_workflow_id,
                "payload": payload,
                "topic": topic,
                "idempotency_key": idempotency_key,
            }
        )

    _send_debug_permission_command(
        store._run_directory,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=session.current_visit_key,
        command=command,
        expected_revision=session.revision,
        idempotency_key=request_key,
        send=send,
    )
    return sent[-1]["payload"]


def test_non_debug_run_does_not_open_store_or_add_recv_hook(tmp_path: Path) -> None:
    binding = _binding()
    assert not debug_session_store_exists(tmp_path)
    assert (
        open_debug_boundary_if_enabled(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            current_workflow_id=binding.workflow_id,
        )
        is None
    )
    assert not (tmp_path / "debug_session.sqlite").exists()


def test_boundary_step_continue_and_visit_identity_are_durable(tmp_path: Path) -> None:
    binding = _binding()
    store = _store(tmp_path, binding=binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    sent: list[dict[str, Any]] = []
    recv_count = 0
    commands = iter(("STEP", "CONTINUE"))

    def recv(*, topic: str, timeout_seconds: float) -> Any:
        nonlocal recv_count
        recv_count += 1
        assert topic.startswith("codexbridge.debug.boundary.v1:")
        if recv_count % 2 == 1:
            assert timeout_seconds == 0.001
            return None
        command = next(commands)
        return _send_for_current_visit(
            store,
            binding,
            command=command,
            request_key=f"request-{recv_count}",
            sent=sent,
        )

    boundary = WorkflowDebugBoundary(
        store, binding, target_workflow_id=binding.workflow_id, recv=recv
    )
    boundary.before_node(_payload(0))
    first_visit = store.read_session().current_visit_key
    assert first_visit is not None
    assert store.read_session().state == "PERMIT_RECORDED"

    boundary.before_node(_payload(1))
    second_visit = store.read_session().current_visit_key
    assert second_visit is not None and second_visit != first_visit
    assert store.read_boundary_visit(first_visit).status == "PASSED"
    assert store.read_session().state == "PERMIT_RECORDED"

    boundary.before_node(_payload(2))
    assert store.read_boundary_visit(second_visit).status == "PASSED"
    assert store.read_session().state == "ACTIVE"
    assert recv_count == 5
    assert [call["payload"]["command"] for call in sent] == ["STEP", "CONTINUE"]
    assert sent[0]["idempotency_key"] != sent[1]["idempotency_key"]
    assert sent[0]["topic"] != sent[1]["topic"]


def test_terminal_success_reconciliation_passes_active_visit_and_keeps_paused_open(
    tmp_path: Path,
) -> None:
    binding = _binding()
    (tmp_path / "active").mkdir()
    active_store = _store(
        tmp_path / "active", binding=binding, target_workflow_id=binding.workflow_id
    )
    active_visit = active_store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload()),
        expected_revision=0,
    )
    closed = active_store.close_after_success(expected_revision=active_visit.session_revision)
    assert closed.state == "CLOSED"
    assert active_store.read_boundary_visit(active_visit.visit_key).status == "PASSED"

    paused_directory = tmp_path / "paused"
    paused_directory.mkdir()
    paused_store = _store(paused_directory, binding=binding, target_workflow_id=binding.workflow_id)
    paused_store.add_breakpoint("/do/0/agent", expected_revision=0)
    paused_visit = paused_store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload()),
        expected_revision=1,
    )
    with pytest.raises(DebugSessionConflict):
        paused_store.close_after_success(expected_revision=paused_visit.session_revision)
    assert paused_store.read_session().state == "PAUSED"
    assert paused_store.read_boundary_visit(paused_visit.visit_key).status == "PAUSED"


def test_failed_send_retries_persisted_envelope_with_fixed_key(tmp_path: Path) -> None:
    binding = _binding()
    store = _store(tmp_path, binding=binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    visit = store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload()),
        expected_revision=1,
    )
    assert visit.should_pause

    failed_calls: list[dict[str, Any]] = []

    def failed_send(
        target_workflow_id: str,
        payload: dict[str, Any],
        *,
        topic: str,
        idempotency_key: str,
    ) -> None:
        failed_calls.append(
            {
                "target_workflow_id": target_workflow_id,
                "payload": payload,
                "topic": topic,
                "idempotency_key": idempotency_key,
            }
        )
        raise OSError("simulated send response loss")

    with pytest.raises(OSError, match="response loss"):
        _send_debug_permission_command(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            visit_key=visit.visit_key,
            command="CONTINUE",
            expected_revision=visit.session_revision,
            idempotency_key="request-retry-fixed",
            send=failed_send,
        )

    retried: list[dict[str, Any]] = []

    def successful_send(
        target_workflow_id: str,
        payload: dict[str, Any],
        *,
        topic: str,
        idempotency_key: str,
    ) -> None:
        retried.append(
            {
                "target_workflow_id": target_workflow_id,
                "payload": payload,
                "topic": topic,
                "idempotency_key": idempotency_key,
            }
        )

    _send_debug_permission_command(
        tmp_path,
        binding,
        target_workflow_id=binding.workflow_id,
        visit_key=visit.visit_key,
        command="CONTINUE",
        expected_revision=visit.session_revision,
        idempotency_key="request-retry-fixed",
        send=successful_send,
    )
    assert failed_calls[0] == retried[0]
    assert store.read_session().state == "PERMIT_RECORDED"

    with pytest.raises(DebugSessionConflict):
        _send_debug_permission_command(
            tmp_path,
            binding,
            target_workflow_id=binding.workflow_id,
            visit_key=visit.visit_key,
            command="CONTINUE",
            expected_revision=store.read_session().revision,
            idempotency_key="different-request-key",
            send=successful_send,
        )


def test_persisted_permission_does_not_release_boundary_before_dbos_receive(
    tmp_path: Path,
) -> None:
    binding = _binding()
    store = _store(tmp_path, binding=binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    visit = store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload()),
        expected_revision=1,
    )
    command = store.record_permission_command(
        visit.visit_key,
        "CONTINUE",
        expected_revision=visit.session_revision,
        idempotency_key="request-persist-before-send",
    )
    received: list[tuple[str, float]] = []

    def recv(*, topic: str, timeout_seconds: float) -> Any:
        received.append((topic, timeout_seconds))
        if len(received) < 3:
            return None
        return json.loads(command.payload_json)

    boundary = WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=binding.workflow_id,
        recv=recv,
    )
    boundary.before_node(_payload())

    assert len(received) == 3
    assert received[0][1] == 0.001
    assert received[1][1] == 60.0
    assert all(topic.endswith(visit.visit_key) for topic, _timeout in received)


def test_receive_rejects_message_without_exact_persisted_command(tmp_path: Path) -> None:
    binding = _binding()
    store = _store(tmp_path, binding=binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    identity = debug_runtime_module._node_invocation_identity(binding, _payload())
    visit = store.record_boundary_visit(identity, expected_revision=1)
    assert visit.should_pause
    store.record_permission_command(
        visit.visit_key,
        "CONTINUE",
        expected_revision=visit.session_revision,
        idempotency_key="request-valid-command",
    )

    boundary = WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=binding.workflow_id,
        recv=lambda **_kwargs: {"visit_key": visit.visit_key, "command": "CONTINUE"},
    )
    with pytest.raises(DebugRuntimeError):
        boundary.before_node(_payload())


def test_receive_rejects_persisted_command_from_an_older_visit(tmp_path: Path) -> None:
    binding = _binding()
    store = _store(tmp_path, binding=binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    first_visit = store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload(0)),
        expected_revision=1,
    )
    assert first_visit.should_pause
    stale_message = _send_for_current_visit(
        store,
        binding,
        command="CONTINUE",
        request_key="request-first-visit",
        sent=[],
    )
    boundary = WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=binding.workflow_id,
        recv=lambda **_kwargs: stale_message,
    )
    boundary.before_node(_payload(0))
    with pytest.raises(DebugRuntimeError):
        boundary.before_node(_payload(1))


def test_child_store_uses_child_binding_and_rejects_root_target(tmp_path: Path) -> None:
    binding = _binding(_CHILD_ID)
    store = _store(tmp_path, binding=binding, target_workflow_id=_CHILD_ID)
    boundary = open_debug_boundary_if_enabled(
        tmp_path,
        binding,
        target_workflow_id=_CHILD_ID,
        current_workflow_id=_CHILD_ID,
    )
    assert boundary is not None
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    visit = store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload()),
        expected_revision=1,
    )
    sent: list[dict[str, Any]] = []

    def send(
        target_workflow_id: str,
        payload: dict[str, Any],
        *,
        topic: str,
        idempotency_key: str,
    ) -> None:
        sent.append(
            {
                "target_workflow_id": target_workflow_id,
                "payload": payload,
                "topic": topic,
                "idempotency_key": idempotency_key,
            }
        )

    command = _send_debug_permission_command(
        tmp_path,
        binding,
        target_workflow_id=_CHILD_ID,
        visit_key=visit.visit_key,
        command="CONTINUE",
        expected_revision=visit.session_revision,
        idempotency_key="request-child-continue",
        send=send,
    )
    assert sent[0]["target_workflow_id"] == _CHILD_ID
    assert sent[0]["payload"]["target_workflow_id"] == _CHILD_ID
    assert sent[0]["topic"].endswith(visit.visit_key)
    assert sent[0]["idempotency_key"] == command.send_idempotency_key
    with pytest.raises(DebugRuntimeError):
        open_debug_boundary_if_enabled(
            tmp_path,
            binding,
            target_workflow_id=_ROOT_ID,
            current_workflow_id=_ROOT_ID,
        )


def test_interpreter_calls_debug_pre_hook_before_agent_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import interpreter as interpreter_module
    from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract

    definition = {
        "document": {"dsl": "1.0.3", "namespace": "test", "name": "debug", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [{"agent": {"call": "codexbridge-agent", "with": {}}}],
    }
    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "additionalProperties": True,
            },
            "output_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "additionalProperties": True,
            },
            "variables": [],
        }
    )
    monkeypatch.setattr(interpreter_module, "validate_agent_wire", lambda *_args: object())
    boundaries: list[dict[str, Any]] = []
    dispatches: list[str] = []

    def dispatch(
        identity: str,
        _task_name: str,
        _task_spec: dict[str, Any],
        _task_input: Any,
        _variables: dict[str, Any],
        node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> Any:
        assert boundaries[-1]["task_identity"] == identity
        assert boundaries[-1]["node_pointer"] == node_pointer
        assert boundaries[-1]["iteration_vector"] == list(iteration_vector)
        dispatches.append(node_pointer)
        return {"accepted": True}

    result = Interpreter(
        definition,
        _strict_contract_override=contract,
        _d6_agent_action_handler=dispatch,
        _allow_d6_calls=True,
        debug_boundary_hook=boundaries.append,
    ).run({})
    assert result == {"accepted": True}
    assert dispatches == ["/do/0/agent"]
    assert [boundary["node_pointer"] for boundary in boundaries] == ["/do/0/agent"]


def test_debug_node_identity_is_stable_across_loop_replay_and_selected_switch_branch() -> None:
    from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
    from codex_bridge.workflows.structured_loops import compile_structured_loop_plan

    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "additionalProperties": True,
            },
            "output_schema": {
                "$schema": DRAFT_2020_12,
                "type": "object",
                "additionalProperties": True,
            },
            "variables": [],
        }
    )
    definitions = [
        (
            {
                "document": {
                    "dsl": "1.0.3",
                    "namespace": "test",
                    "name": "for",
                    "version": "1.0.0",
                },
                "evaluate": {"language": "jq", "mode": "strict"},
                "do": [
                    {
                        "loop": {
                            "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                            "for": {"in": "${ .items }", "each": "item", "at": "item_index"},
                            "do": [{"body": {"set": "${ {item: $item, index: $item_index} }"}}],
                        }
                    }
                ],
            },
            {"items": ["a", "b"]},
            "/do/0/loop/do/0/body",
            [[0], [1]],
        ),
        (
            {
                "document": {
                    "dsl": "1.0.3",
                    "namespace": "test",
                    "name": "while",
                    "version": "1.0.0",
                },
                "evaluate": {"language": "jq", "mode": "strict"},
                "do": [
                    {
                        "loop": {
                            "metadata": {
                                "codexbridge-loop": {
                                    "version": 1,
                                    "mode": "while",
                                    "condition": "${ .again }",
                                    "max_iterations": 3,
                                }
                            },
                            "do": [{"body": {"set": "${ {again: ($index < 1), n: $index} }"}}],
                        }
                    }
                ],
            },
            {"again": True},
            "/do/0/loop/do/0/body",
            [[0], [1]],
        ),
    ]

    for definition, input_data, body_pointer, expected_vectors in definitions:
        plan = compile_structured_loop_plan(definition, strict_contract=contract)

        def run_trace(
            current_definition: dict[str, Any] = definition,
            current_plan: Any = plan,
            current_input: Any = input_data,
        ) -> tuple[dict[str, Any], ...]:
            trace: list[dict[str, Any]] = []
            Interpreter(
                current_definition,
                _structured_loop_plan=current_plan,
                _strict_contract_override=contract,
                debug_boundary_hook=trace.append,
            ).run(current_input)
            return tuple(trace)

        first_trace = run_trace()
        second_trace = run_trace()
        assert first_trace == second_trace
        body_visits = [item for item in first_trace if item["node_pointer"] == body_pointer]
        assert [item["iteration_vector"] for item in body_visits] == expected_vectors
        identities = [
            debug_runtime_module._node_invocation_identity(_binding(), item) for item in body_visits
        ]
        assert len({identity.invocation_id for identity in identities}) == len(expected_vectors)

    switch_definition = {
        "document": {"dsl": "1.0.3", "namespace": "test", "name": "switch", "version": "1.0.0"},
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "choose": {
                    "switch": [
                        {"selected": {"when": "${ .selected }", "then": "selected-action"}},
                        {"default": {"then": "fallback-action"}},
                    ]
                }
            },
            {"selected-action": {"set": {"chosen": True}, "then": "finish"}},
            {"fallback-action": {"set": {"fallback": True}, "then": "finish"}},
            {"finish": {"set": {"done": True}}},
        ],
    }
    switch_trace: list[dict[str, Any]] = []
    Interpreter(switch_definition, debug_boundary_hook=switch_trace.append).run({"selected": True})
    pointers = [item["node_pointer"] for item in switch_trace]
    assert "/do/1/selected-action" in pointers
    assert "/do/2/fallback-action" not in pointers

    root_identity = debug_runtime_module._node_invocation_identity(_binding(_ROOT_ID), _payload(0))
    child_identity = debug_runtime_module._node_invocation_identity(
        _binding(_CHILD_ID), _payload(0)
    )
    assert root_identity != child_identity


def _environment() -> tuple[Path, dict[str, str]]:
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    paths = [str(repository_root / "src")]
    inherited_path = environment.get("PYTHONPATH")
    if inherited_path:
        paths.append(inherited_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    return repository_root, environment


def _start_worker(
    worker: Path,
    mode: str,
    database: Path,
    *arguments: str,
    crash_stage: str | None = None,
    crash_marker: Path | None = None,
) -> subprocess.Popen[str]:
    repository_root, environment = _environment()
    if (crash_stage is None) != (crash_marker is None):
        raise ValueError("a crash stage and marker must be supplied together")
    if crash_stage is not None and crash_marker is not None:
        environment["R4_C_DEBUG_CRASH_STAGE"] = crash_stage
        environment["R4_C_DEBUG_CRASH_MARKER"] = str(crash_marker)
    return subprocess.Popen(
        [sys.executable, str(worker), mode, str(database), *arguments],
        cwd=repository_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for_debug_recv_count(
    process: subprocess.Popen[str], database: Path, workflow_id: str, expected: int
) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"debug worker exited before {expected} receive records: {process.returncode}\n"
                f"{stdout}\n{stderr}"
            )
        with sqlite3.connect(database, timeout=2.0) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM operation_outputs WHERE workflow_uuid = ? "
                "AND function_name = 'DBOS.recv'",
                (workflow_id,),
            ).fetchone()[0]
        if count >= expected:
            return
        time.sleep(0.02)
    raise AssertionError(f"debug workflow {workflow_id} did not record {expected} receives")


def _wait_for_crash_gate(process: subprocess.Popen[str], marker: Path, stage: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if marker.exists():
            try:
                marker_value = marker.read_text(encoding="ascii")
            except OSError:
                marker_value = ""
            if marker_value == stage:
                return
            if marker_value:
                raise AssertionError(f"unexpected {stage} crash gate marker: {marker_value}")
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"debug worker exited before the {stage} crash boundary: "
                f"{process.returncode}\n{stdout}\n{stderr}"
            )
        time.sleep(0.02)
    raise AssertionError(f"debug workflow did not reach the {stage} crash boundary")


def _wait_for_paused_node(
    process: subprocess.Popen[str],
    store: DebugSessionStore,
    node_pointer: str,
) -> str:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"debug worker exited before {node_pointer}: {process.returncode}\n"
                f"{stdout}\n{stderr}"
            )
        session = store.read_session()
        if session.state == "PAUSED" and session.current_visit_key is not None:
            with sqlite3.connect(store._run_directory / "debug_session.sqlite") as connection:
                row = connection.execute(
                    "SELECT identity_json FROM boundary_visits WHERE visit_key = ?",
                    (session.current_visit_key,),
                ).fetchone()
            if row is not None and json.loads(row[0])["node_pointer"] == node_pointer:
                return session.current_visit_key
        time.sleep(0.05)
    process.terminate()
    stdout, stderr = process.communicate(timeout=10)
    raise AssertionError(f"debug worker did not pause at {node_pointer}: {stdout}\n{stderr}")


def _run_sender(
    worker: Path,
    database: Path,
    run_directory: Path,
    workflow_id: str,
    command: str,
    request_key: str,
) -> str:
    repository_root, environment = _environment()
    result = subprocess.run(
        [
            sys.executable,
            str(worker),
            "send",
            str(database),
            str(run_directory),
            workflow_id,
            command,
            request_key,
        ],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return next(
        line.partition("=")[2]
        for line in result.stdout.splitlines()
        if line.startswith("R4_B_SEND=")
    )


def test_dbos_restart_step_continue_and_duplicate_send_keep_one_effect(tmp_path: Path) -> None:
    database = tmp_path / "dbos.sqlite"
    effect_database = tmp_path / "effects.sqlite"
    run_directory = tmp_path / "run"
    run_directory.mkdir()
    workflow_id = "r4-b-debug-runtime-replay"
    binding = _binding(workflow_id)
    store = _store(run_directory, binding=binding, target_workflow_id=workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    with sqlite3.connect(effect_database) as connection:
        connection.execute(
            "CREATE TABLE effect_invocations ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT, node_index INTEGER)"
        )
    worker = Path(__file__).with_name("r4_b_debug_runtime_worker.py")

    pause_marker = tmp_path / "after-pause.marker"
    first = _start_worker(
        worker,
        "start",
        database,
        workflow_id,
        str(run_directory),
        str(effect_database),
        crash_stage="after_pause",
        crash_marker=pause_marker,
    )
    _wait_for_crash_gate(first, pause_marker, "after_pause")
    first_visit = store.read_session().current_visit_key
    assert first_visit is not None
    assert store.read_boundary_visit(first_visit).status == "PAUSED"
    first.terminate()
    first.communicate(timeout=10)
    with sqlite3.connect(database) as connection:
        status = connection.execute(
            "SELECT status FROM workflow_status WHERE workflow_uuid = ?", (workflow_id,)
        ).fetchone()
    assert status == ("PENDING",)
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute("SELECT * FROM effect_invocations").fetchall() == []

    for mismatch_mode in (
        "probe_executor_mismatch",
        "probe_application_version_mismatch",
    ):
        ready_marker = tmp_path / f"{mismatch_mode}.ready"
        stop_marker = tmp_path / f"{mismatch_mode}.stop"
        mismatch_probe = _start_worker(
            worker,
            mismatch_mode,
            database,
            workflow_id,
            str(ready_marker),
            str(stop_marker),
        )
        _wait_for_crash_gate(mismatch_probe, ready_marker, mismatch_mode)
        with sqlite3.connect(database) as connection:
            assert connection.execute(
                "SELECT status FROM workflow_status WHERE workflow_uuid = ?",
                (workflow_id,),
            ).fetchone() == ("PENDING",)
            assert connection.execute(
                "SELECT COUNT(*) FROM operation_outputs WHERE workflow_uuid = ? "
                "AND function_name = 'DBOS.recv'",
                (workflow_id,),
            ).fetchone() == (0,)
        stop_marker.write_text("stop", encoding="ascii")
        probe_stdout, probe_stderr = mismatch_probe.communicate(timeout=15)
        assert mismatch_probe.returncode == 0, probe_stdout + probe_stderr

    pending_session = store.read_session()
    permission = store.record_permission_command(
        first_visit,
        "STEP",
        expected_revision=pending_session.revision,
        idempotency_key="request-step-first-node",
    )
    assert store.read_session().state == "PERMIT_RECORDED"

    recovered_unsent = _start_worker(worker, "recover", database, workflow_id)
    _wait_for_debug_recv_count(recovered_unsent, database, workflow_id, 1)
    assert recovered_unsent.poll() is None
    assert store.read_session().state == "PERMIT_RECORDED"
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute("SELECT * FROM effect_invocations").fetchall() == []
    recovered_unsent.terminate()
    recovered_unsent.communicate(timeout=10)

    receive_marker = tmp_path / "after-receive.marker"
    recovered_receive = _start_worker(
        worker,
        "recover",
        database,
        workflow_id,
        crash_stage="after_receive",
        crash_marker=receive_marker,
    )
    first_send_key = _run_sender(
        worker, database, run_directory, workflow_id, "STEP", "request-step-first-node"
    )
    assert first_send_key == permission.send_idempotency_key
    _wait_for_crash_gate(recovered_receive, receive_marker, "after_receive")
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute("SELECT * FROM effect_invocations").fetchall() == []
    recovered_receive.terminate()
    recovered_receive.communicate(timeout=10)

    effect_marker = tmp_path / "after-effect.marker"
    recovered_effect = _start_worker(
        worker,
        "recover",
        database,
        workflow_id,
        crash_stage="after_effect",
        crash_marker=effect_marker,
    )
    _wait_for_crash_gate(recovered_effect, effect_marker, "after_effect")
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute(
            "SELECT workflow_id, node_index FROM effect_invocations ORDER BY seq"
        ).fetchall() == [(workflow_id, 0)]
    recovered_effect.terminate()
    recovered_effect.communicate(timeout=10)

    next_visit_marker = tmp_path / "after-next-visit.marker"
    recovered_next_visit = _start_worker(
        worker,
        "recover",
        database,
        workflow_id,
        crash_stage="after_next_visit",
        crash_marker=next_visit_marker,
    )
    _wait_for_crash_gate(recovered_next_visit, next_visit_marker, "after_next_visit")
    second_visit = _wait_for_paused_node(recovered_next_visit, store, "/do/1/agent")
    assert second_visit == store.read_session().current_visit_key
    assert store.read_boundary_visit(first_visit).status == "PASSED"
    assert store.read_boundary_visit(second_visit).status == "PAUSED"
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute(
            "SELECT workflow_id, node_index FROM effect_invocations ORDER BY seq"
        ).fetchall() == [(workflow_id, 0)]

    recovered_next_visit.terminate()
    recovered_next_visit.communicate(timeout=10)

    recovered = _start_worker(worker, "recover", database, workflow_id)
    assert _wait_for_paused_node(recovered, store, "/do/1/agent") == second_visit
    _wait_for_debug_recv_count(recovered, database, workflow_id, 3)

    second_send_key = _run_sender(
        worker, database, run_directory, workflow_id, "CONTINUE", "request-continue-second-node"
    )
    stdout, stderr = recovered.communicate(timeout=30)
    returncode = recovered.returncode
    assert returncode == 0, stdout + stderr
    result = next(
        line.partition("=")[2] for line in stdout.splitlines() if line.startswith("R4_B_RESULT=")
    )
    assert json.loads(result)["workflow_id"] == workflow_id
    assert first_send_key != second_send_key
    assert store.read_boundary_visit(second_visit).status == "PERMIT_RECORDED"

    duplicate_send_key = _run_sender(
        worker,
        database,
        run_directory,
        workflow_id,
        "CONTINUE",
        "request-continue-second-node",
    )
    assert duplicate_send_key == second_send_key
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute(
            "SELECT workflow_id, node_index FROM effect_invocations ORDER BY seq"
        ).fetchall() == [(workflow_id, 0), (workflow_id, 1)]
    current_session = store.read_session()
    assert current_session.state == "PERMIT_RECORDED"

    def fail_terminal_write(stage: str) -> None:
        if stage == "after_session_update":
            raise RuntimeError("simulated worker exit before terminal write")

    with pytest.raises(DebugSessionStorageUnavailable):
        store.close_after_success(
            expected_revision=current_session.revision,
            _fault_injector=fail_terminal_write,
        )
    assert store.read_session().state == "PERMIT_RECORDED"
    assert store.read_boundary_visit(second_visit).status == "PERMIT_RECORDED"

    assert close_debug_session_after_success(
        run_directory,
        binding,
        target_workflow_id=workflow_id,
    )
    assert store.read_session().state == "CLOSED"
    assert store.read_boundary_visit(second_visit).status == "PASSED"
    # A worker recovery after the close but before terminal-file persistence is idempotent.
    assert close_debug_session_after_success(
        run_directory,
        binding,
        target_workflow_id=workflow_id,
    )
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM notifications WHERE destination_uuid = ? "
            "AND topic LIKE 'codexbridge.debug.boundary.v1:%'",
            (workflow_id,),
        ).fetchone() == (2,)
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM operation_outputs WHERE workflow_uuid = ? "
                "AND function_name = 'DBOS.recv'",
                (workflow_id,),
            ).fetchone()[0]
            == 4
        )
        receive_outputs = connection.execute(
            "SELECT output FROM operation_outputs WHERE workflow_uuid = ? "
            "AND function_name = 'DBOS.recv' ORDER BY function_id",
            (workflow_id,),
        ).fetchall()
    received_messages = [
        pickle.loads(base64.b64decode(row[0], validate=True)) for row in receive_outputs
    ]
    assert [None if message is None else message["command"] for message in received_messages] == [
        None,
        "STEP",
        None,
        "CONTINUE",
    ]


def test_dbos_nested_root_and_child_step_use_independent_debug_targets(tmp_path: Path) -> None:
    database = tmp_path / "dbos.sqlite"
    effect_database = tmp_path / "effects.sqlite"
    root_directory = tmp_path / "root"
    child_directory = tmp_path / "child"
    root_directory.mkdir()
    child_directory.mkdir()
    root_workflow_id = "r4-c-debug-nested-root"
    child_workflow_id = "r4-c-debug-nested-child"
    root_binding = _binding(root_workflow_id)
    child_binding = _binding(child_workflow_id)
    root_store = _store(
        root_directory,
        binding=root_binding,
        target_workflow_id=root_workflow_id,
    )
    child_store = _store(
        child_directory,
        binding=child_binding,
        target_workflow_id=child_workflow_id,
    )
    root_store.add_breakpoint("/do/0/agent", expected_revision=0)
    child_store.add_breakpoint("/do/0/agent", expected_revision=0)
    with sqlite3.connect(effect_database) as connection:
        connection.execute(
            "CREATE TABLE effect_invocations ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT, node_index INTEGER)"
        )
    worker = Path(__file__).with_name("r4_b_debug_runtime_worker.py")

    process = _start_worker(
        worker,
        "nested",
        database,
        root_workflow_id,
        child_workflow_id,
        str(root_directory),
        str(child_directory),
        str(effect_database),
    )
    root_first_visit = _wait_for_paused_node(process, root_store, "/do/0/agent")
    _wait_for_debug_recv_count(process, database, root_workflow_id, 1)
    root_step_key = _run_sender(
        worker,
        database,
        root_directory,
        root_workflow_id,
        "STEP",
        "request-nested-root-step",
    )

    child_first_visit = _wait_for_paused_node(process, child_store, "/do/0/agent")
    _wait_for_debug_recv_count(process, database, child_workflow_id, 1)
    assert root_store.read_session().state == "PERMIT_RECORDED"
    assert child_store.read_session().current_visit_key == child_first_visit
    assert root_store.read_binding().target_workflow_id == root_workflow_id
    assert child_store.read_binding().target_workflow_id == child_workflow_id

    child_step_key = _run_sender(
        worker,
        database,
        child_directory,
        child_workflow_id,
        "STEP",
        "request-nested-child-step",
    )
    child_second_visit = _wait_for_paused_node(process, child_store, "/do/1/agent")
    assert child_store.read_boundary_visit(child_first_visit).status == "PASSED"
    child_continue_key = _run_sender(
        worker,
        database,
        child_directory,
        child_workflow_id,
        "CONTINUE",
        "request-nested-child-continue",
    )

    root_second_visit = _wait_for_paused_node(process, root_store, "/do/1/agent")
    assert root_store.read_boundary_visit(root_first_visit).status == "PASSED"
    root_continue_key = _run_sender(
        worker,
        database,
        root_directory,
        root_workflow_id,
        "CONTINUE",
        "request-nested-root-continue",
    )
    stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, stdout + stderr
    result = next(
        line.partition("=")[2] for line in stdout.splitlines() if line.startswith("R4_B_RESULT=")
    )
    assert json.loads(result)["child"]["workflow_id"] == child_workflow_id
    assert len({root_step_key, child_step_key, child_continue_key, root_continue_key}) == 4
    assert root_store.read_boundary_visit(root_second_visit).status == "PERMIT_RECORDED"
    assert child_store.read_boundary_visit(child_second_visit).status == "PERMIT_RECORDED"
    with sqlite3.connect(effect_database) as connection:
        assert connection.execute(
            "SELECT workflow_id, node_index FROM effect_invocations ORDER BY seq"
        ).fetchall() == [
            (child_workflow_id, 0),
            (child_workflow_id, 1),
            (root_workflow_id, 1),
        ]


def test_non_debug_dbos_workflow_adds_no_receive_history(tmp_path: Path) -> None:
    database = tmp_path / "dbos.sqlite"
    effect_database = tmp_path / "effects.sqlite"
    workflow_id = "r4-c-normal-without-debug"
    with sqlite3.connect(effect_database) as connection:
        connection.execute(
            "CREATE TABLE effect_invocations ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT, node_index INTEGER)"
        )
    worker = Path(__file__).with_name("r4_b_debug_runtime_worker.py")
    process = _start_worker(worker, "normal", database, workflow_id, str(effect_database))
    stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, stdout + stderr

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM operation_outputs WHERE workflow_uuid = ? "
            "AND function_name = 'DBOS.recv'",
            (workflow_id,),
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT COUNT(*) FROM operation_outputs WHERE workflow_uuid = ? "
            "AND function_name = '_record_effect'",
            (workflow_id,),
        ).fetchone() == (2,)


@pytest.mark.parametrize("waiting_state", ["PAUSED", "PERMIT_RECORDED"])
def test_worker_timeout_allows_matching_root_debug_wait_to_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waiting_state: str
) -> None:
    from codex_bridge.workflows import worker as worker_module

    run_directory = tmp_path / "root"
    run_directory.mkdir()
    binding = _binding()
    store = _store(run_directory, binding=binding, target_workflow_id=binding.workflow_id)
    store.add_breakpoint("/do/0/agent", expected_revision=0)
    visit = store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(binding, _payload()),
        expected_revision=1,
    )
    if waiting_state == "PERMIT_RECORDED":
        store.record_permission_command(
            visit.visit_key,
            "CONTINUE",
            expected_revision=visit.session_revision,
            idempotency_key="request-root-timeout",
        )

    status_reads = 0

    def read_status(_database: Path, workflow_id: str) -> str | None:
        nonlocal status_reads
        assert workflow_id == _ROOT_ID
        status_reads += 1
        return "PENDING" if status_reads == 1 else "SUCCESS"

    class _Handle:
        @staticmethod
        def get_result() -> dict[str, str]:
            return {"status": "done"}

    monkeypatch.setattr(worker_module, "_read_workflow_status", read_status)
    monkeypatch.setattr(worker_module.DBOS, "retrieve_workflow", lambda _workflow_id: _Handle())
    monkeypatch.setattr(worker_module.time, "sleep", lambda _duration: None)
    assert worker_module._wait_for_strict_result(
        tmp_path / "dbos.sqlite",
        _ROOT_ID,
        0,
        None,
        debug_run_directory=run_directory,
        debug_run_binding=binding,
    ) == ({"status": "done"}, None)
    assert status_reads == 2


def test_worker_timeout_resumes_after_debug_pause_before_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import worker as worker_module

    clock = [0.0]
    sleep_steps = iter((1.0, 20.0, 1.0))
    status_reads = 0

    def active_debug_wait(*_args: object, **_kwargs: object) -> bool:
        return 1.0 <= clock[0] < 21.0

    def sleep(_duration: float) -> None:
        clock[0] += next(sleep_steps)

    def read_status(_database: Path, _workflow_id: str) -> str:
        nonlocal status_reads
        status_reads += 1
        return "PENDING"

    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker_module.time, "sleep", sleep)
    monkeypatch.setattr(worker_module, "_has_active_debug_wait", active_debug_wait)
    monkeypatch.setattr(worker_module, "_read_workflow_status", read_status)

    with pytest.raises(TimeoutError):
        worker_module._wait_for_strict_result(
            tmp_path / "dbos.sqlite",
            _ROOT_ID,
            1.0,
            None,
            debug_run_directory=tmp_path,
            debug_run_binding=_binding(),
        )

    assert clock[0] == 22.0
    assert status_reads == 3


def test_worker_timeout_allows_success_after_debug_pause_overrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import worker as worker_module

    clock = [0.0]
    sleep_steps = iter((1.0, 20.0))
    status_reads = 0

    def active_debug_wait(*_args: object, **_kwargs: object) -> bool:
        return 1.0 <= clock[0] < 21.0

    def sleep(_duration: float) -> None:
        clock[0] += next(sleep_steps)

    def read_status(_database: Path, _workflow_id: str) -> str:
        nonlocal status_reads
        status_reads += 1
        return "SUCCESS" if status_reads == 3 else "PENDING"

    class _Handle:
        @staticmethod
        def get_result() -> dict[str, str]:
            return {"status": "done"}

    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker_module.time, "sleep", sleep)
    monkeypatch.setattr(worker_module, "_has_active_debug_wait", active_debug_wait)
    monkeypatch.setattr(worker_module, "_read_workflow_status", read_status)
    monkeypatch.setattr(worker_module.DBOS, "retrieve_workflow", lambda _id: _Handle())

    assert worker_module._wait_for_strict_result(
        tmp_path / "dbos.sqlite",
        _ROOT_ID,
        1.0,
        None,
        debug_run_directory=tmp_path,
        debug_run_binding=_binding(),
    ) == ({"status": "done"}, None)
    assert clock[0] == 21.0
    assert status_reads == 3


def test_worker_shutdown_still_interrupts_a_suspended_debug_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import worker as worker_module

    clock = [0.0]
    sleep_steps = iter((1.0, 20.0))
    shutdown_file = tmp_path / "shutdown"

    def active_debug_wait(*_args: object, **_kwargs: object) -> bool:
        return 1.0 <= clock[0] <= 21.0

    def sleep(_duration: float) -> None:
        clock[0] += next(sleep_steps)
        if clock[0] == 21.0:
            shutdown_file.write_text("shutdown", encoding="utf-8")

    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker_module.time, "sleep", sleep)
    monkeypatch.setattr(worker_module, "_has_active_debug_wait", active_debug_wait)
    monkeypatch.setattr(worker_module, "_read_workflow_status", lambda *_args: "PENDING")

    with pytest.raises(worker_module.WorkerShutdownRequested):
        worker_module._wait_for_strict_result(
            tmp_path / "dbos.sqlite",
            _ROOT_ID,
            1.0,
            shutdown_file,
            debug_run_directory=tmp_path,
            debug_run_binding=_binding(),
        )


@pytest.mark.parametrize(
    "invalid_state", ["missing", "active", "closed", "wrong_binding", "corrupt"]
)
def test_worker_timeout_keeps_deadline_without_matching_root_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_state: str
) -> None:
    from codex_bridge.workflows import worker as worker_module

    run_directory = tmp_path / "root"
    run_directory.mkdir()
    binding = _binding()
    if invalid_state != "missing":
        if invalid_state == "wrong_binding":
            store_binding = _binding("unrelated-workflow")
            store_target = store_binding.workflow_id
        else:
            store_binding = binding
            store_target = binding.workflow_id
        store = _store(run_directory, binding=store_binding, target_workflow_id=store_target)
        if invalid_state == "closed":
            store.close(expected_revision=0)
        elif invalid_state == "active":
            store.record_boundary_visit(
                debug_runtime_module._node_invocation_identity(store_binding, _payload()),
                expected_revision=0,
            )
        elif invalid_state == "corrupt":
            (run_directory / "debug_session.sqlite").write_bytes(b"not a sqlite database")

    clock = [0.0]
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker_module.time, "sleep", lambda _seconds: clock.__setitem__(0, 1.0))
    monkeypatch.setattr(worker_module, "_read_workflow_status", lambda *_args: "PENDING")
    with pytest.raises(TimeoutError):
        worker_module._wait_for_strict_result(
            tmp_path / "dbos.sqlite",
            _ROOT_ID,
            1.0,
            None,
            debug_run_directory=run_directory,
            debug_run_binding=binding,
        )
    assert clock[0] == 1.0


def test_worker_timeout_requires_d6_ledger_binding_for_child_debug_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import worker as worker_module
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.strict_executor import _d6_execution_checkpoint_binding
    from tests.test_workflow_d6_i3a_native_child_execution import (
        _make_fixture,
        _prepare_root_child,
    )

    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d6-run"
    )
    root_directory = Path(root_text)
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    child_ledger = ChildInvocationLedgerV2(root_directory, snapshot.context)
    root_binding = _d6_execution_checkpoint_binding(snapshot.context.manifest)
    child_binding = _d6_execution_checkpoint_binding(
        snapshot.context.manifest,
        prepared.binding,
    )
    child_store = _store(
        prepared.directory,
        binding=child_binding,
        target_workflow_id=child_binding.workflow_id,
    )
    child_store.add_breakpoint("/do/0/agent", expected_revision=0)
    child_store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(child_binding, _payload()),
        expected_revision=1,
    )

    status_reads = 0

    def read_status(_database: Path, workflow_id: str) -> str | None:
        nonlocal status_reads
        if workflow_id == child_binding.workflow_id:
            return "PENDING"
        assert workflow_id == root_binding.workflow_id
        status_reads += 1
        return "PENDING" if status_reads == 1 else "SUCCESS"

    class _Handle:
        @staticmethod
        def get_result() -> dict[str, str]:
            return {"status": "done"}

    monkeypatch.setattr(worker_module, "_read_workflow_status", read_status)
    monkeypatch.setattr(worker_module.DBOS, "retrieve_workflow", lambda _workflow_id: _Handle())
    monkeypatch.setattr(worker_module.time, "sleep", lambda _duration: None)
    assert worker_module._wait_for_strict_result(
        root_directory / "dbos.sqlite",
        root_binding.workflow_id,
        0,
        None,
        debug_run_directory=root_directory,
        debug_run_binding=root_binding,
        watch_child_debug_sessions=True,
        d6_child_ledger=child_ledger,
    ) == ({"status": "done"}, None)
    child_store.close(expected_revision=child_store.read_session().revision)
    with pytest.raises(TimeoutError):
        worker_module._wait_for_strict_result(
            root_directory / "dbos.sqlite",
            root_binding.workflow_id,
            0,
            None,
            debug_run_directory=root_directory,
            debug_run_binding=root_binding,
            watch_child_debug_sessions=True,
            d6_child_ledger=child_ledger,
        )

    unverified_directory = root_directory / "children" / "unverified-child-directory"
    unverified_directory.mkdir()
    unverified_store = _store(
        unverified_directory,
        binding=child_binding,
        target_workflow_id=child_binding.workflow_id,
    )
    unverified_store.add_breakpoint("/do/0/agent", expected_revision=0)
    unverified_store.record_boundary_visit(
        debug_runtime_module._node_invocation_identity(child_binding, _payload()),
        expected_revision=1,
    )
    with pytest.raises(TimeoutError):
        worker_module._wait_for_strict_result(
            root_directory / "dbos.sqlite",
            root_binding.workflow_id,
            0,
            None,
            debug_run_directory=root_directory,
            debug_run_binding=root_binding,
            watch_child_debug_sessions=True,
            d6_child_ledger=child_ledger,
        )


def test_successful_d6_root_closes_only_successful_ledger_bound_debug_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_bridge.workflows import worker as worker_module
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.strict_executor import _d6_execution_checkpoint_binding
    from tests.test_workflow_d6_i3a_native_child_execution import (
        _make_fixture,
        _prepare_root_child,
    )

    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d6-run"
    )
    root_directory = Path(root_text)
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    child_ledger = ChildInvocationLedgerV2(root_directory, snapshot.context)
    root_binding = _d6_execution_checkpoint_binding(snapshot.context.manifest)
    child_binding = _d6_execution_checkpoint_binding(
        snapshot.context.manifest,
        prepared.binding,
    )

    def paused_store(directory: Path, binding: ExecutionCheckpointRunBinding) -> DebugSessionStore:
        store = _store(directory, binding=binding, target_workflow_id=binding.workflow_id)
        store.add_breakpoint("/do/0/agent", expected_revision=0)
        visit = store.record_boundary_visit(
            debug_runtime_module._node_invocation_identity(binding, _payload()),
            expected_revision=1,
        )
        store.record_permission_command(
            visit.visit_key,
            "CONTINUE",
            expected_revision=visit.session_revision,
            idempotency_key=f"request-{binding.workflow_id}",
        )
        return store

    root_store = paused_store(root_directory, root_binding)
    child_store = paused_store(prepared.directory, child_binding)
    monkeypatch.setattr(worker_module, "_read_workflow_status", lambda *_args: "SUCCESS")
    worker_module._close_successful_d6_debug_sessions(
        root_directory / "dbos.sqlite",
        root_directory,
        root_binding,
        child_ledger,
    )
    root_session = root_store.read_session()
    child_session = child_store.read_session()
    assert root_session.state == "CLOSED" and root_session.current_visit_key is not None
    assert child_session.state == "CLOSED" and child_session.current_visit_key is not None
    assert root_store.read_boundary_visit(root_session.current_visit_key).status == "PASSED"
    assert child_store.read_boundary_visit(child_session.current_visit_key).status == "PASSED"
