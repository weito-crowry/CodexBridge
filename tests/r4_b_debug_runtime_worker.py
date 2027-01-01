from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from dbos import DBOS, DBOSConfig, SetWorkflowID
from sqlalchemy.engine import URL

from codex_bridge.workflows.debug_runtime import (
    WorkflowDebugBoundary,
    _send_debug_permission_command,
)
from codex_bridge.workflows.debug_session_store import DebugSessionStore
from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointRunBinding


def _binding(workflow_id: str) -> ExecutionCheckpointRunBinding:
    run_id = "run-" + hashlib.sha256(workflow_id.encode("utf-8")).hexdigest()[:32]

    def digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    return ExecutionCheckpointRunBinding(
        run_id=run_id,
        workflow_id=workflow_id,
        execution_id=run_id,
        definition_id="33333333-3333-4333-8333-333333333333",
        definition_revision=4,
        source_sha256=digest("source"),
        contract_sha256=digest("contract"),
        binding_digest=digest("binding"),
        normalized_input_sha256=digest("input"),
    )


def _node_payload(index: int) -> dict[str, Any]:
    return {
        "task_identity": f"workflow.node[{index}]",
        "operation": "call",
        "node_pointer": f"/do/{index}/agent",
        "iteration_vector": [],
        "ordinal": index + 1,
        "scope": "do",
    }


def _crash_gate(stage: str) -> None:
    if os.environ.get("R4_C_DEBUG_CRASH_STAGE") != stage:
        return
    marker_text = os.environ.get("R4_C_DEBUG_CRASH_MARKER")
    if type(marker_text) is not str or not marker_text:
        raise RuntimeError("debug crash gate marker is unavailable")
    marker = Path(marker_text)
    if marker.exists():
        return
    marker.write_text(stage, encoding="ascii")
    while True:
        time.sleep(0.05)


@DBOS.step()
def _record_effect(database_text: str, workflow_id: str, index: int) -> int:
    with sqlite3.connect(database_text) as connection:
        cursor = connection.execute(
            "INSERT INTO effect_invocations (workflow_id, node_index) VALUES (?, ?)",
            (workflow_id, index),
        )
        return int(cursor.lastrowid)


@DBOS.workflow()
def _debug_workflow(
    expected_workflow_id: str,
    run_directory_text: str,
    effect_database_text: str,
) -> dict[str, Any]:
    workflow_id = DBOS.workflow_id
    if workflow_id != expected_workflow_id:
        raise RuntimeError("unexpected workflow identity")
    binding = _binding(workflow_id)
    store = DebugSessionStore.open_existing(
        Path(run_directory_text),
        binding,
        target_workflow_id=workflow_id,
    )
    current_index = 0

    def receive(*, topic: str, timeout_seconds: float) -> Any:
        if current_index == 0:
            _crash_gate("after_pause")
        elif current_index == 1:
            _crash_gate("after_next_visit")
        message = DBOS.recv(topic=topic, timeout_seconds=timeout_seconds)
        if current_index == 0 and message is not None:
            _crash_gate("after_receive")
        return message

    boundary = WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=workflow_id,
        recv=receive,
        recv_poll_seconds=60.0,
        recv_preflight_seconds=0.001,
    )
    effects: list[int] = []
    for index in range(2):
        current_index = index
        boundary.before_node(_node_payload(index))
        effects.append(_record_effect(effect_database_text, workflow_id, index))
        if index == 0:
            _crash_gate("after_effect")
    return {"workflow_id": workflow_id, "effects": effects}


@DBOS.workflow()
def _debug_child_workflow(
    expected_workflow_id: str,
    run_directory_text: str,
    effect_database_text: str,
) -> dict[str, Any]:
    workflow_id = DBOS.workflow_id
    if workflow_id != expected_workflow_id:
        raise RuntimeError("unexpected child workflow identity")
    binding = _binding(workflow_id)
    store = DebugSessionStore.open_existing(
        Path(run_directory_text),
        binding,
        target_workflow_id=workflow_id,
    )
    boundary = WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=workflow_id,
        recv_poll_seconds=60.0,
        recv_preflight_seconds=0.001,
    )
    effects: list[int] = []
    for index in range(2):
        boundary.before_node(_node_payload(index))
        effects.append(_record_effect(effect_database_text, workflow_id, index))
    return {"workflow_id": workflow_id, "effects": effects}


@DBOS.workflow()
def _debug_nested_workflow(
    expected_workflow_id: str,
    child_workflow_id: str,
    root_directory_text: str,
    child_directory_text: str,
    effect_database_text: str,
) -> dict[str, Any]:
    workflow_id = DBOS.workflow_id
    if workflow_id != expected_workflow_id:
        raise RuntimeError("unexpected root workflow identity")
    binding = _binding(workflow_id)
    store = DebugSessionStore.open_existing(
        Path(root_directory_text),
        binding,
        target_workflow_id=workflow_id,
    )
    boundary = WorkflowDebugBoundary(store, binding, target_workflow_id=workflow_id)
    boundary.before_node(_node_payload(0))
    with SetWorkflowID(child_workflow_id):
        child_handle = DBOS.start_workflow(
            _debug_child_workflow,
            child_workflow_id,
            child_directory_text,
            effect_database_text,
        )
    child_result = child_handle.get_result()
    boundary.before_node(_node_payload(1))
    root_effect = _record_effect(effect_database_text, workflow_id, 1)
    return {
        "workflow_id": workflow_id,
        "child": child_result,
        "root_effect": root_effect,
    }


@DBOS.workflow()
def _normal_workflow(effect_database_text: str) -> list[int]:
    workflow_id = DBOS.workflow_id
    return [
        _record_effect(effect_database_text, workflow_id, 0),
        _record_effect(effect_database_text, workflow_id, 1),
    ]


def _main() -> None:
    mode, database_text, *arguments = sys.argv[1:]
    config: DBOSConfig = {
        "name": "codexbridge-r4-b-debug-runtime-test",
        "application_version": (
            "r4-c-other-version" if mode == "probe_application_version_mismatch" else "r4-b-test-v1"
        ),
        "executor_id": (
            f"r4-b-sender-{os.getpid()}"
            if mode == "send"
            else f"r4-c-other-executor-{os.getpid()}"
            if mode == "probe_executor_mismatch"
            else "codexbridge-r4-b-debug-runtime-test"
        ),
        "system_database_url": URL.create(
            "sqlite",
            database=Path(database_text).resolve().as_posix(),
        ).render_as_string(hide_password=False),
        "log_level": "ERROR",
        "console_log_level": "ERROR",
    }
    DBOS(config=config)
    try:
        DBOS.launch()
        if mode == "start":
            workflow_id, run_directory_text, effect_database_text = arguments
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(
                    _debug_workflow,
                    workflow_id,
                    run_directory_text,
                    effect_database_text,
                )
        elif mode == "nested":
            (
                workflow_id,
                child_workflow_id,
                root_directory_text,
                child_directory_text,
                effect_database_text,
            ) = arguments
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(
                    _debug_nested_workflow,
                    workflow_id,
                    child_workflow_id,
                    root_directory_text,
                    child_directory_text,
                    effect_database_text,
                )
        elif mode == "normal":
            workflow_id, effect_database_text = arguments
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(_normal_workflow, effect_database_text)
        elif mode in {
            "probe_executor_mismatch",
            "probe_application_version_mismatch",
        }:
            workflow_id, ready_marker_text, stop_marker_text = arguments
            if type(workflow_id) is not str or not workflow_id:
                raise ValueError("probe workflow ID is invalid")
            ready_marker = Path(ready_marker_text)
            stop_marker = Path(stop_marker_text)
            ready_marker.write_text(mode, encoding="ascii")
            while not stop_marker.exists():
                time.sleep(0.05)
            return
        elif mode == "recover":
            (workflow_id,) = arguments
            handle = DBOS.retrieve_workflow(workflow_id)
        elif mode == "send":
            run_directory_text, workflow_id, command, request_key = arguments
            binding = _binding(workflow_id)
            store = DebugSessionStore.open_existing(
                Path(run_directory_text), binding, target_workflow_id=workflow_id
            )
            session = store.read_session()
            if session.current_visit_key is None:
                raise RuntimeError("no current visit")
            record = _send_debug_permission_command(
                Path(run_directory_text),
                binding,
                target_workflow_id=workflow_id,
                visit_key=session.current_visit_key,
                command=command,
                expected_revision=session.revision,
                idempotency_key=request_key,
            )
            print("R4_B_SEND=" + record.send_idempotency_key, flush=True)
            return
        else:
            raise ValueError("unsupported R4-B worker mode")

        result = handle.get_result()
        print("R4_B_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
