from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows.d6_native_executor import (
    _execute_d6_native_root_body,
    execute_d6_native_child_workflow,
    execute_d6_native_root_workflow,
)
from codex_bridge.workflows.worker import _dbos_config


@DBOS.workflow()
def _crash_after_native_root_result(
    root_directory: str,
    manifest_json: str,
    anchor_json: str,
    marker_path: str,
) -> dict[str, Any]:
    result = _execute_d6_native_root_body(root_directory, manifest_json, anchor_json)
    marker = Path(marker_path)
    if marker.exists():
        return result
    marker.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    os._exit(86)


def _read_bootstrap(path: Path) -> tuple[str, str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    return value["manifest_json"], value["anchor_json"]


def _main() -> None:
    mode, root_directory_text, bootstrap_text, *extra = sys.argv[1:]
    root_directory = Path(root_directory_text)
    manifest_json, anchor_json = _read_bootstrap(Path(bootstrap_text))
    manifest = json.loads(manifest_json)
    database = root_directory / "dbos.sqlite"
    DBOS(config=_dbos_config(database))
    try:
        DBOS.launch()
        if mode == "initialize-only":
            return
        if mode in {"start", "start-crash", "start-wrong-root-id"}:
            requested_root_id = manifest["workflow_id"]
            if mode == "start-wrong-root-id":
                if not extra:
                    raise ValueError("wrong workflow id is required")
                requested_root_id = extra[0]
            with SetWorkflowID(requested_root_id):
                function = (
                    _crash_after_native_root_result
                    if mode == "start-crash"
                    else execute_d6_native_root_workflow
                )
                arguments = (
                    str(root_directory),
                    manifest_json,
                    anchor_json,
                    extra[0] if mode == "start-crash" and extra else "",
                )
                if mode == "start-crash":
                    handle = DBOS.start_workflow(function, *arguments)
                else:
                    handle = DBOS.start_workflow(
                        function,
                        str(root_directory),
                        manifest_json,
                        anchor_json,
                    )
            if handle.workflow_id != requested_root_id:
                raise RuntimeError("DBOS returned an unexpected root workflow ID")
            result = handle.get_result()
            print("D6_I3A_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
            return
        if mode == "recover":
            result = DBOS.retrieve_workflow(manifest["workflow_id"]).get_result()
            print("D6_I3A_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
            return
        if mode == "start-child-top-level":
            if not extra:
                raise ValueError("prepared input path is required")
            prepared_json = Path(extra[0]).read_text(encoding="utf-8")
            prepared = json.loads(prepared_json)
            binding = prepared["binding"]
            with SetWorkflowID(binding["child_workflow_id"]):
                handle = DBOS.start_workflow(
                    execute_d6_native_child_workflow,
                    str(root_directory),
                    manifest_json,
                    anchor_json,
                    prepared_json,
                )
            if handle.workflow_id != binding["child_workflow_id"]:
                raise RuntimeError("DBOS returned an unexpected child workflow ID")
            handle.get_result()
            raise RuntimeError("top-level child unexpectedly passed parent verification")
        raise ValueError("unsupported worker mode")
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
