from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows import d6_child_preparation, d6_native_executor, d6_variable_runtime
from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
from codex_bridge.workflows.d6_native_executor import (
    execute_d6_native_child_workflow,
    execute_d6_native_root_workflow,
)
from codex_bridge.workflows.worker import _dbos_config


def _install_fault_injection(mode: str, marker_path: str) -> None:
    if mode not in {
        "start-crash",
        "start-crash-prepared",
        "recover-count-prepared",
        "start-crash-mutation",
        "start-crash-receipt",
        "start-crash-after-receipt",
    }:
        return
    marker = Path(marker_path)

    if mode in {"start-crash", "start-crash-prepared", "recover-count-prepared"}:
        count_path = marker.with_name("child-input-evaluation-count.txt")
        original_evaluate = d6_child_preparation._evaluate_child_input

        def count_evaluations(*args: Any, **kwargs: Any) -> Any:
            count = int(count_path.read_text(encoding="ascii")) if count_path.exists() else 0
            count += 1
            count_path.write_text(str(count), encoding="ascii")
            result = original_evaluate(*args, **kwargs)
            if mode in {"start-crash-prepared", "recover-count-prepared"}:
                return {"item": f"prepared-{count}"}
            return result

        d6_child_preparation._evaluate_child_input = count_evaluations

    if mode == "start-crash":
        original_body = d6_native_executor._execute_d6_native_root_body

        def crash_after_root_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_body(*args, **kwargs)
            marker.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
            os._exit(86)

        d6_native_executor._execute_d6_native_root_body = crash_after_root_result
    elif mode == "start-crash-prepared":
        original_prepare = D6ChildWorkflowPreparer.prepare_child_input

        def crash_after_prepare(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = original_prepare(self, *args, **kwargs)
            if not marker.exists():
                marker.write_text("prepared", encoding="ascii")
                os._exit(86)
            return result

        D6ChildWorkflowPreparer.prepare_child_input = crash_after_prepare
    elif mode == "start-crash-mutation":
        original_apply = d6_variable_runtime._apply_step_body

        def crash_after_child_apply(
            checkpoint_context_json: str,
            payload: dict[str, Any],
            node_id: str,
            iteration_vector: list[int],
            execution_key: str,
        ) -> dict[str, Any]:
            result = original_apply(
                checkpoint_context_json, payload, node_id, iteration_vector, execution_key
            )
            context = json.loads(checkpoint_context_json)
            if (
                context["checkpoint_identity"].get("execution_kind") == "d6-child-v1"
                and not marker.exists()
            ):
                marker.write_text("mutation-applied", encoding="ascii")
                os._exit(86)
            return result

        d6_variable_runtime._apply_step_body = crash_after_child_apply
    elif mode == "start-crash-receipt":
        original_factory = d6_native_executor._receipt_step

        def crash_before_receipt(step_name: str) -> Any:
            step = original_factory(step_name)

            def invoke(*args: Any, **kwargs: Any) -> Any:
                if not marker.exists():
                    marker.write_text("child-result-joined", encoding="ascii")
                    os._exit(86)
                return step(*args, **kwargs)

            return invoke

        d6_native_executor._receipt_step = crash_before_receipt
    elif mode == "start-crash-after-receipt":
        original_factory = d6_native_executor._receipt_step
        receipt_count = 0

        def crash_after_receipt(step_name: str) -> Any:
            step = original_factory(step_name)

            def invoke(*args: Any, **kwargs: Any) -> Any:
                nonlocal receipt_count
                result = step(*args, **kwargs)
                receipt_count += 1
                if receipt_count == 2:
                    marker.write_text("child-receipt-committed", encoding="ascii")
                    os._exit(86)
                return result

            return invoke

        d6_native_executor._receipt_step = crash_after_receipt


def _read_bootstrap(path: Path) -> tuple[str, str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    return value["manifest_json"], value["anchor_json"]


def _main() -> None:
    mode, root_directory_text, bootstrap_text, *extra = sys.argv[1:]
    root_directory = Path(root_directory_text)
    manifest_json, anchor_json = _read_bootstrap(Path(bootstrap_text))
    manifest = json.loads(manifest_json)
    database = root_directory / "dbos.sqlite"
    _install_fault_injection(mode, extra[0] if extra else "")
    DBOS(config=_dbos_config(database))
    try:
        DBOS.launch()
        if mode == "initialize-only":
            return
        if mode in {
            "start",
            "start-crash",
            "start-crash-prepared",
            "start-crash-mutation",
            "start-crash-receipt",
            "start-crash-after-receipt",
            "start-wrong-root-id",
        }:
            requested_root_id = manifest["workflow_id"]
            if mode == "start-wrong-root-id":
                if not extra:
                    raise ValueError("wrong workflow id is required")
                requested_root_id = extra[0]
            with SetWorkflowID(requested_root_id):
                handle = DBOS.start_workflow(
                    execute_d6_native_root_workflow,
                    str(root_directory),
                    manifest_json,
                    anchor_json,
                )
            if handle.workflow_id != requested_root_id:
                raise RuntimeError("DBOS returned an unexpected root workflow ID")
            result = handle.get_result()
            print("D6_I3A_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
            return
        if mode in {"recover", "recover-count-prepared"}:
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
