"""Isolated DBOS durable boundary worker used by the R4-I0 feasibility test."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from dbos import DBOS, DBOSConfig, SetWorkflowID
from sqlalchemy.engine import URL


def _topic(boundary: str) -> str:
    return f"r4-i0-boundary:{boundary}"


def _write_waiting_marker(directory: str, boundary: str, workflow_id: str) -> None:
    target = Path(directory) / f"{boundary}.waiting.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {"boundary": boundary, "workflow_id": workflow_id},
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


@DBOS.step()
def _record_effect(ledger_path: str, workflow_id: str, boundary: str) -> str:
    with sqlite3.connect(ledger_path) as connection:
        connection.execute(
            "INSERT INTO effect_invocations (workflow_id, boundary) VALUES (?, ?)",
            (workflow_id, boundary),
        )
    return boundary


def _receive_boundary(boundary: str) -> dict[str, Any]:
    while True:
        message = DBOS.recv(topic=_topic(boundary), timeout_seconds=86400)
        if message is None:
            continue
        if (
            not isinstance(message, dict)
            or message.get("boundary") != boundary
            or not isinstance(message.get("command_id"), str)
        ):
            raise RuntimeError("boundary permission message is invalid")
        return message


@DBOS.workflow()
def _two_boundary_workflow(
    expected_workflow_id: str,
    ledger_path: str,
    marker_directory: str,
    crash_once_path: str,
) -> dict[str, Any]:
    workflow_id = DBOS.workflow_id
    if workflow_id != expected_workflow_id:
        raise RuntimeError("unexpected root workflow ID")

    completed: list[str] = []
    for boundary in ("root-0", "root-1"):
        _write_waiting_marker(marker_directory, boundary, workflow_id)
        _receive_boundary(boundary)
        if boundary == "root-0":
            try:
                with Path(crash_once_path).open("x", encoding="utf-8") as marker:
                    marker.write("permission received before forced process exit")
            except FileExistsError:
                pass
            else:
                os._exit(86)
        completed.append(_record_effect(ledger_path, workflow_id, boundary))

    return {"workflow_id": workflow_id, "completed": completed}


@DBOS.workflow()
def _child_boundary_workflow(
    expected_child_id: str,
    ledger_path: str,
    marker_directory: str,
) -> dict[str, Any]:
    workflow_id = DBOS.workflow_id
    if workflow_id != expected_child_id:
        raise RuntimeError("unexpected child workflow ID")
    _write_waiting_marker(marker_directory, "child", workflow_id)
    _receive_boundary("child")
    effect = _record_effect(ledger_path, workflow_id, "child")
    return {"workflow_id": workflow_id, "effect": effect}


@DBOS.workflow()
def _root_with_child_workflow(
    expected_root_id: str,
    child_id: str,
    ledger_path: str,
    marker_directory: str,
) -> dict[str, Any]:
    root_id = DBOS.workflow_id
    if root_id != expected_root_id:
        raise RuntimeError("unexpected parent workflow ID")
    with SetWorkflowID(child_id):
        child = DBOS.start_workflow(
            _child_boundary_workflow,
            child_id,
            ledger_path,
            marker_directory,
        )
    child_result = child.get_result()
    root_effect = _record_effect(ledger_path, root_id, "root-after-child")
    return {
        "root_id": root_id,
        "child_id": child.workflow_id,
        "child_result": child_result,
        "root_effect": root_effect,
    }


def _send_permission(
    destination_id: str,
    boundary: str,
    command_id: str,
) -> None:
    DBOS.send(
        destination_id,
        {"boundary": boundary, "command_id": command_id},
        topic=_topic(boundary),
        idempotency_key=command_id,
    )


def _main() -> None:
    mode, database_text, *arguments = sys.argv[1:]
    config: DBOSConfig = {
        "name": "codexbridge-r4-i0-durable-boundary-poc",
        "application_version": "r4-i0",
        "executor_id": "r4-i0-worker",
        "system_database_url": URL.create(
            "sqlite",
            database=Path(database_text).resolve().as_posix(),
        ).render_as_string(hide_password=False),
        "log_level": "ERROR",
        "console_log_level": "ERROR",
    }
    if mode == "send":
        config["executor_id"] = f"r4-i0-sender-{os.getpid()}"
    DBOS(config=config)
    try:
        DBOS.launch()
        if mode == "start-root":
            root_id, ledger, marker_directory, crash_once_path = arguments
            with SetWorkflowID(root_id):
                handle = DBOS.start_workflow(
                    _two_boundary_workflow,
                    root_id,
                    ledger,
                    marker_directory,
                    crash_once_path,
                )
        elif mode == "recover-root":
            (root_id,) = arguments
            handle = DBOS.retrieve_workflow(root_id)
        elif mode == "start-child":
            root_id, child_id, ledger, marker_directory = arguments
            with SetWorkflowID(root_id):
                handle = DBOS.start_workflow(
                    _root_with_child_workflow,
                    root_id,
                    child_id,
                    ledger,
                    marker_directory,
                )
        elif mode == "send":
            destination_id, boundary, command_id = arguments
            _send_permission(destination_id, boundary, command_id)
            return
        else:
            raise ValueError("unsupported R4-I0 worker mode")

        result = handle.get_result()
        print("R4_I0_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
