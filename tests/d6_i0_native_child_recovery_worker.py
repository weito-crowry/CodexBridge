"""Subprocess worker for the isolated D6 native-child DBOS feasibility test."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows.worker import _dbos_config


@DBOS.workflow()
def _child_workflow(call_name: str, value: dict[str, int]) -> dict[str, Any]:
    return {
        "call_name": call_name,
        "value": value,
        "workflow_id": DBOS.workflow_id,
    }


@DBOS.workflow()
def _parent_workflow(
    root_id: str,
    child_ids: list[str],
    marker_path: str,
) -> dict[str, Any]:
    calls = (
        ("first", {"value": 11}),
        ("second", {"value": 23}),
    )
    results: list[dict[str, Any]] = []
    for child_id, (call_name, value) in zip(child_ids, calls, strict=True):
        with SetWorkflowID(child_id):
            handle = DBOS.start_workflow(_child_workflow, call_name, value)
        if handle.workflow_id != child_id:
            raise RuntimeError("DBOS returned an unexpected child workflow ID")
        results.append(handle.get_result())

    if os.environ.get("D6_I0_CRASH_AFTER_CHILD_RESULTS") == "1":
        Path(marker_path).write_text(
            json.dumps(
                {
                    "root_id": root_id,
                    "child_ids": child_ids,
                    "results": results,
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        os._exit(86)

    return {
        "root_id": root_id,
        "child_ids": child_ids,
        "results": results,
    }


def _main() -> None:
    mode, database_text, root_id, child_a, child_b, marker_text = sys.argv[1:]
    DBOS(config=_dbos_config(Path(database_text)))
    try:
        DBOS.launch()
        if mode == "start-crash":
            with SetWorkflowID(root_id):
                handle = DBOS.start_workflow(
                    _parent_workflow,
                    root_id,
                    [child_a, child_b],
                    marker_text,
                )
            if handle.workflow_id != root_id:
                raise RuntimeError("DBOS returned an unexpected root workflow ID")
            handle.get_result()
            raise RuntimeError("the configured crash point was not reached")
        if mode == "recover":
            result = DBOS.retrieve_workflow(root_id).get_result()
            print(
                "D6_I0_CHILD_RESULT=" + json.dumps(result, separators=(",", ":")),
                flush=True,
            )
            return
        raise ValueError("unsupported D6-I0 worker mode")
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
