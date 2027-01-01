from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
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


def _main() -> None:
    mode, database_text, *arguments = sys.argv[1:]
    config: DBOSConfig = {
        "name": "codexbridge-r4-b-debug-runtime-test",
        "application_version": "r4-b-test-v1",
        "executor_id": (
            f"r4-b-sender-{os.getpid()}"
            if mode == "send"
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
