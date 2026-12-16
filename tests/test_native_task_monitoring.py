from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from codex_bridge.native_tasks import NativeTaskRegistry
from codex_bridge.workflows.monitoring import (
    build_workflow_status,
    workflow_thread_id,
    workflow_turn_id,
)
from codex_bridge.workflows.service import (
    WorkflowJobSnapshot,
    WorkflowResultSnapshot,
    WorkflowSnapshot,
)


@pytest.mark.asyncio
async def test_native_task_registry_returns_codex_ids_and_bounded_validation_result(
    tmp_path: Path,
) -> None:
    registry = NativeTaskRegistry(tmp_path / "native-tasks.sqlite")
    registry.initialize()
    release = asyncio.Event()
    terminal_events: list[tuple[str, str, str]] = []
    registry.set_terminal_publisher(
        lambda thread_id, turn_id, status: terminal_events.append((thread_id, turn_id, status))
    )

    async def validate() -> dict[str, object]:
        await release.wait()
        return {
            "valid": False,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
            "validation_error": "workflow_definition_invalid",
            "source_yaml": "PRIVATE-SOURCE",
        }

    accepted = await registry.submit("workflow_definition_validation", validate)

    assert accepted["status"] in {"queued", "in_progress"}
    assert accepted["thread_id"].startswith("codexbridge-native-task:v1:")
    assert accepted["turn_id"].startswith("codexbridge-native-task-turn:v1:")
    release.set()
    completed = await registry.wait(accepted["thread_id"], accepted["turn_id"], timeout_seconds=2)

    assert completed["state"] == "completed"
    native_task = completed["native_task"]
    assert native_task["result"]["valid"] is False
    assert native_task["result"]["validation_error"] == "workflow_definition_invalid"
    assert "source_yaml" not in native_task["result"]
    assert "PRIVATE-SOURCE" not in repr(completed)
    assert terminal_events == [(accepted["thread_id"], accepted["turn_id"], "completed")]
    await registry.close()


@pytest.mark.asyncio
async def test_native_task_restart_marks_unfinished_work_unknown_or_interrupted(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "native-tasks.sqlite"
    registry = NativeTaskRegistry(database_path)
    registry.initialize()
    started = asyncio.Event()
    release = asyncio.Event()

    async def never_finished() -> dict[str, object]:
        started.set()
        await release.wait()
        return {"valid": True}

    accepted = await registry.submit("workflow_definition_validation", never_finished)
    await asyncio.wait_for(started.wait(), timeout=1)
    await registry.close()

    restarted = NativeTaskRegistry(database_path)
    restarted.initialize()
    snapshot = await restarted.status(accepted["thread_id"], accepted["turn_id"])

    assert snapshot["state"] in {"interrupted", "unknown"}
    assert snapshot["last_turn"]["status"] in {"interrupted", "unknown"}
    assert snapshot["native_task"]["result"] is None
    release.set()
    await restarted.close()


class _WorkflowStatusService:
    def __init__(self) -> None:
        self.snapshot = WorkflowSnapshot(
            workflow_id="workflow-123",
            run_id="run-456",
            status="succeeded",
            created_at="2026-12-17T00:00:00.000Z",
            updated_at="2026-12-17T00:00:02.000Z",
            worker_state="completed",
            terminal=True,
            business_status="BLOCKED",
            jobs=(
                WorkflowJobSnapshot(
                    job_id="job-active",
                    task_identity="/do/0/agent",
                    state="running",
                    thread_id="codex-thread-1",
                    turn_id="codex-turn-1",
                ),
                WorkflowJobSnapshot(
                    job_id="job-finished",
                    task_identity="/do/1/agent",
                    state="SUCCEEDED",
                    thread_id="codex-thread-2",
                    turn_id="codex-turn-2",
                ),
            ),
        )
        self.task_calls: list[tuple[str, int]] = []

    async def get_workflow(self, workflow_id: str) -> WorkflowSnapshot:
        assert workflow_id == self.snapshot.workflow_id
        return self.snapshot

    async def get_workflow_tasks(
        self, workflow_id: str, *, projection_version: int = 1
    ) -> dict[str, object]:
        self.task_calls.append((workflow_id, projection_version))
        return {
            "workflow_id": workflow_id,
            "run_id": self.snapshot.run_id,
            "workflow_status": "succeeded",
            "coverage": "complete",
            "execution_coverage": "complete",
            "execution_coverage_reason": None,
            "counts": {"nodes": 4},
            "record_counts": {"node_executions": {"total": 3, "truncated": False}},
            "truncated": False,
            "nodes": [],
            "node_executions": [
                {
                    "node_pointer": "/do/0/agent",
                    "node_name": "agent",
                    "iteration_vector": [2, 1],
                    "observed_state": "observed_started",
                }
            ],
            "execution_scopes": [
                {
                    "execution_id": "run-456",
                    "workflow_id": workflow_id,
                    "scope_state": "verified",
                },
                {
                    "execution_id": "child-run-1",
                    "workflow_id": "child-workflow-1",
                    "scope_state": "verified",
                },
            ],
            "agent_invocations": [
                {
                    "execution_id": "run-456",
                    "workflow_id": workflow_id,
                    "node_pointer": "/do/0/agent",
                    "dispatch_state": "ACCEPTED",
                    "result_status": "RUNNING",
                }
            ],
            "diagnostics": [
                {
                    "stage": "workflow_output",
                    "reason_code": "schema_mismatch",
                    "node_pointer": "/do/1/review",
                    "occurred_at": "2026-12-17T00:00:01.000Z",
                    "private_value": "DO-NOT-RETURN",
                }
            ],
        }

    async def get_result(self, workflow_id: str) -> WorkflowResultSnapshot:
        return WorkflowResultSnapshot(self.snapshot, {"verdict": "BLOCKED", "private": "SECRET"})


@pytest.mark.asyncio
async def test_workflow_status_is_bounded_and_keeps_lifecycle_separate_from_business_result() -> (
    None
):
    service = _WorkflowStatusService()

    status = await build_workflow_status(service, "workflow-123")

    assert status["thread_id"] == workflow_thread_id("workflow-123")
    assert status["turn_id"] == workflow_turn_id("run-456")
    assert status["lifecycle_status"] == "succeeded"
    assert status["business_status"] == "BLOCKED"
    assert status["needs_attention"] is True
    assert status["active_nodes"] == [
        {
            "node_pointer": "/do/0/agent",
            "display_name": "agent",
            "iteration_vector": [2, 1],
            "state": "observed_started",
        }
    ]
    assert status["active_agents"][0]["thread_id"] == "codex-thread-1"
    assert len(status["active_agents"]) == 1
    assert status["child_runs"][0]["workflow_id"] == "child-workflow-1"
    assert status["recent_failures"][0]["reason_code"] == "schema_mismatch"
    assert service.task_calls == [("workflow-123", 2)]
    assert "SECRET" not in repr(status)
    assert "DO-NOT-RETURN" not in repr(status)
