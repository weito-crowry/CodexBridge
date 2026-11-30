"""Subprocess worker used to exercise isolated D5 DBOS recovery boundaries."""

from __future__ import annotations

import json
import os
import sys
import time
from functools import wraps
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows import interpreter as interpreter_module
from codex_bridge.workflows import strict_executor
from codex_bridge.workflows.strict_executor import _execute_d5_isolated_ows_workflow
from codex_bridge.workflows.strict_variable_runtime import (
    StrictWorkflowVariableRuntimeAdapter,
)
from codex_bridge.workflows.worker import _dbos_config


def _pause_after_fault(
    marker_path: Path,
    *,
    fault: str,
    label: str,
) -> None:
    temporary_path = marker_path.with_name(marker_path.name + ".tmp")
    temporary_path.write_text(
        json.dumps(
            {
                "fault": fault,
                "label": label,
                "pid": os.getpid(),
                "commit_boundary_reached": True,
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(temporary_path, marker_path)
    print(f"D5_I3C_PAUSED={fault}:{label}", flush=True)
    time.sleep(120)


def _install_fault(
    fault: str,
    marker_path: Path,
    target_loop_pointer: str,
) -> None:
    if fault == "frame_enter_initial":
        original = StrictWorkflowVariableRuntimeAdapter.enter_scope_frame

        @wraps(original)
        def after_enter(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = original(self, *args, **kwargs)
            node_id, frame_kind, phase = args[:3]
            if node_id == target_loop_pointer and frame_kind == "loop" and phase == "entry":
                _pause_after_fault(marker_path, fault=fault, label="frame+initial")
            return result

        StrictWorkflowVariableRuntimeAdapter.enter_scope_frame = after_enter
    elif fault == "scoped_mutation":
        original = StrictWorkflowVariableRuntimeAdapter.apply_scoped_prepared

        @wraps(original)
        def after_mutation(self: Any, prepared: Any) -> Any:
            result = original(self, prepared)
            if prepared.operation == "increment" and prepared.context.node_path.startswith(
                f"{target_loop_pointer}/do/"
            ):
                _pause_after_fault(marker_path, fault=fault, label="mutation")
            return result

        StrictWorkflowVariableRuntimeAdapter.apply_scoped_prepared = after_mutation
    elif fault == "frame_close":
        original = StrictWorkflowVariableRuntimeAdapter.close_scope_frame

        @wraps(original)
        def after_close(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = original(self, *args, **kwargs)
            node_id, frame_kind, phase = args[:3]
            if node_id == target_loop_pointer and frame_kind == "loop" and phase == "output":
                _pause_after_fault(marker_path, fault=fault, label="frame-close")
            return result

        StrictWorkflowVariableRuntimeAdapter.close_scope_frame = after_close
    elif fault == "condition":
        original = strict_executor._run_d5_checkpoint_step

        @wraps(original)
        def after_condition(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            action = args[5]
            payload = args[6]
            if (
                action == "condition"
                and payload.get("node_id") == target_loop_pointer
                and payload.get("phase") == "condition_pre"
                and payload.get("iteration_vector") == [0]
            ):
                _pause_after_fault(marker_path, fault=fault, label="condition-step")
            return result

        strict_executor._run_d5_checkpoint_step = after_condition
    else:
        raise ValueError("unsupported D5 recovery fault boundary")


def _install_condition_replay_guards(
    condition_expression: str,
    condition_at_name: str,
    target_loop_pointer: str,
) -> None:
    original_evaluate = interpreter_module.evaluate_jq_single_result

    @wraps(original_evaluate)
    def reject_condition_recompute(
        expression: str,
        input_data: Any,
        variables: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if (
            expression == condition_expression
            and type(variables) is dict
            and variables.get(condition_at_name) == 0
        ):
            raise RuntimeError("completed D5 condition was recomputed during replay")
        return original_evaluate(expression, input_data, variables, *args, **kwargs)

    interpreter_module.evaluate_jq_single_result = reject_condition_recompute

    original_body = strict_executor._d5_checkpoint_body

    @wraps(original_body)
    def reject_condition_step_replay(*args: Any, **kwargs: Any) -> Any:
        action = args[5]
        payload = args[7]
        if (
            action in {"condition", "scoped_projection"}
            and payload.get("node_id") == target_loop_pointer
            and payload.get("phase") == "condition_pre"
            and payload.get("iteration_vector") == [0]
        ):
            raise RuntimeError("completed D5 condition/projection checkpoint body ran again")
        return original_body(*args, **kwargs)

    strict_executor._d5_checkpoint_body = reject_condition_step_replay


def _main() -> None:
    (
        _script,
        mode,
        fault,
        state_root_text,
        run_id,
        workflow_id,
        roots_json,
        database_path_text,
        marker_path_text,
        target_loop_pointer,
        condition_expression,
        condition_at_name,
    ) = sys.argv
    state_root = Path(state_root_text)
    database_path = Path(database_path_text)
    marker_path = Path(marker_path_text)
    allowed_roots = json.loads(roots_json)
    if mode not in {"start", "recover"} or type(allowed_roots) is not list:
        raise ValueError("invalid D5 recovery worker arguments")
    print(f"D5_I3C_CHILD=arguments:{mode}:{fault}", flush=True)
    if fault != "none":
        _install_fault(fault, marker_path, target_loop_pointer)
    if mode == "recover" and fault in {"scoped_mutation", "frame_close", "none"}:
        _install_condition_replay_guards(
            condition_expression,
            condition_at_name,
            target_loop_pointer,
        )

    DBOS(config=_dbos_config(database_path))
    print("D5_I3C_CHILD=dbos-constructed", flush=True)
    try:
        DBOS.launch()
        print("D5_I3C_CHILD=dbos-launched", flush=True)
        if mode == "start":
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(
                    _execute_d5_isolated_ows_workflow,
                    run_id,
                    str(state_root),
                    allowed_roots,
                )
            print("D5_I3C_CHILD=workflow-started", flush=True)
        else:
            handle = DBOS.retrieve_workflow(workflow_id)
        if handle.workflow_id != workflow_id:
            raise RuntimeError("DBOS returned an unexpected workflow ID")
        result = handle.get_result()
        print("D5_I3C_CHILD=workflow-result", flush=True)
        step_count = len(DBOS.list_workflow_steps(workflow_id, load_output=False))
        print(
            "D5_I3C_RESULT="
            + json.dumps(
                {"result": result, "step_count": step_count},
                separators=(",", ":"),
            ),
            flush=True,
        )
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
