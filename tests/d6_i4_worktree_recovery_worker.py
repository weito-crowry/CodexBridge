"""Subprocess worker for durable D6 worktree reconciliation tests."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows import git_worktree
from codex_bridge.workflows.d6_git_branch_runtime import run_d6_git_branch_action
from codex_bridge.workflows.worker import _dbos_config


@DBOS.workflow()
def _prepare_worktree(arguments_json: str) -> dict[str, Any]:
    arguments = json.loads(arguments_json)
    arguments["allowed_roots"] = tuple(arguments["allowed_roots"])
    arguments["iteration_vector"] = tuple(arguments["iteration_vector"])
    return run_d6_git_branch_action(**arguments)


def _main() -> None:
    mode, database_text, workflow_id, arguments_path, marker_text = sys.argv[1:]
    arguments_json = Path(arguments_path).read_text(encoding="utf-8")
    if mode == "crash":
        original_run = git_worktree._git_run

        def crash_after_add(args: list[str], **kwargs: Any) -> Any:
            result = original_run(args, **kwargs)
            if args[:2] == ["worktree", "add"] and result.returncode == 0:
                Path(marker_text).write_text("git worktree add completed\n", encoding="utf-8")
                os._exit(86)
            return result

        git_worktree._git_run = crash_after_add

    DBOS(config=_dbos_config(Path(database_text)))
    try:
        DBOS.launch()
        if mode == "recover":
            result = DBOS.retrieve_workflow(workflow_id).get_result()
        elif mode in {"crash", "start"}:
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(_prepare_worktree, arguments_json)
            if handle.workflow_id != workflow_id:
                raise RuntimeError("DBOS returned an unexpected worktree workflow ID")
            result = handle.get_result()
        else:
            raise ValueError("unsupported worktree DBOS mode")
        print("D6_WORKTREE_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
