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
    active = await registry.status(accepted["thread_id"], accepted["turn_id"])
    assert active["current_execution"] == {
        "thread_id": accepted["thread_id"],
        "turn_id": accepted["turn_id"],
        "status": active["native_task"]["status"],
        "state": "in_progress",
        "evidence": "live",
        "observed_at": active["last_turn"]["observed_at"],
        "needs_attention": False,
        "task_kind": "workflow_definition_validation",
    }
    assert active["last_turn"]["evidence"] == "live"
    release.set()
    completed = await registry.wait(accepted["thread_id"], accepted["turn_id"], timeout_seconds=2)

    assert completed["state"] == "completed"
    assert completed["current_execution"]["state"] == "completed"
    assert completed["current_execution"]["evidence"] == "persisted"
    assert completed["current_execution"]["observed_at"] == completed["native_task"]["completed_at"]
    assert completed["current_execution"]["turn_id"] == accepted["turn_id"]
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
    assert snapshot["current_execution"]["evidence"] == "persisted"
    assert "terminal_verified" not in snapshot
    assert "terminal_evidence_source" not in snapshot
    assert "terminal_verified" not in snapshot["current_execution"]
    assert snapshot["native_task"]["result"] is None
    release.set()
    await restarted.close()


@pytest.mark.asyncio
async def test_native_task_wait_rejects_unknown_id_without_retaining_condition(
    tmp_path: Path,
) -> None:
    registry = NativeTaskRegistry(tmp_path / "native-tasks.sqlite")
    registry.initialize()
    unknown_thread = registry.thread_id("a" * 32)

    with pytest.raises(ValueError, match="not found"):
        await registry.wait(unknown_thread, registry.turn_id("a" * 32), timeout_seconds=1)

    assert registry._conditions == {}
    assert registry._condition_waiters == {}
    await registry.close()


@pytest.mark.asyncio
async def test_native_task_multiple_waiters_release_condition_after_timeout_and_completion(
    tmp_path: Path,
) -> None:
    registry = NativeTaskRegistry(tmp_path / "native-tasks.sqlite")
    registry.initialize()
    started = asyncio.Event()
    release = asyncio.Event()

    async def operation() -> dict[str, object]:
        started.set()
        await release.wait()
        return {"valid": True}

    accepted = await registry.submit("workflow_definition_validation", operation)
    await started.wait()
    short_waiter = asyncio.create_task(
        registry.wait(accepted["thread_id"], accepted["turn_id"], timeout_seconds=0.02)
    )
    long_waiter = asyncio.create_task(
        registry.wait(accepted["thread_id"], accepted["turn_id"], timeout_seconds=2)
    )
    await asyncio.sleep(0)
    task_id = registry.task_id_from_thread(accepted["thread_id"])
    assert task_id is not None
    assert registry._condition_waiters[task_id] == 2

    timed_out = await short_waiter
    assert timed_out["state"] == "in_progress"
    assert registry._condition_waiters[task_id] == 1
    release.set()
    completed = await long_waiter

    assert completed["state"] == "completed"
    assert registry._conditions == {}
    assert registry._condition_waiters == {}
    await registry.close()


@pytest.mark.asyncio
async def test_native_task_queued_shutdown_publishes_terminal_and_restart_state(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "native-tasks.sqlite"
    registry = NativeTaskRegistry(database_path)
    registry.initialize()
    terminal_events: list[tuple[str, str, str]] = []
    registry.set_terminal_publisher(
        lambda thread_id, turn_id, status: terminal_events.append((thread_id, turn_id, status))
    )

    accepted = await registry.submit("workflow_definition_validation", lambda: _never_run())
    await registry.close()

    assert terminal_events == [(accepted["thread_id"], accepted["turn_id"], "interrupted")]
    restarted = NativeTaskRegistry(database_path)
    restarted.initialize()
    status = await restarted.status(accepted["thread_id"], accepted["turn_id"])
    assert status["state"] == "interrupted"
    await restarted.close()


async def _never_run() -> dict[str, object]:
    await asyncio.Event().wait()
    return {"valid": True}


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
    assert status["active_nodes"] == []
    assert status["active_agents"] == []
    assert status["coverage"] == "partial"
    assert status["coverage_reason"] == "terminal_root_has_active_evidence"
    assert status["active_node_count"] is None
    assert status["child_runs"][0]["workflow_id"] == "child-workflow-1"
    assert status["recent_failures"][0]["reason_code"] == "schema_mismatch"
    assert service.task_calls == [("workflow-123", 2)]
    assert "SECRET" not in repr(status)
    assert "DO-NOT-RETURN" not in repr(status)


@pytest.mark.parametrize(
    (
        "result_workflow_id",
        "envelope_workflow_id",
        "envelope_run_id",
        "result_shape",
        "expected_business_status",
        "expected_state",
    ),
    [
        ("workflow-123", "workflow-123", None, "envelope", "BLOCKED", "failed"),
        ("workflow-123", None, None, "flat", "BLOCKED", "failed"),
        ("workflow-123", "workflow-123", "run-456", "envelope", "BLOCKED", "failed"),
        ("different-workflow", "workflow-123", None, "envelope", None, "completed"),
        ("workflow-123", None, None, "envelope", None, "completed"),
        ("workflow-123", "different-workflow", None, "envelope", None, "completed"),
        ("workflow-123", "workflow-123", "different-run", "envelope", None, "completed"),
    ],
)
@pytest.mark.asyncio
async def test_workflow_status_result_fallback_requires_identity_and_unwraps_status(
    result_workflow_id: str,
    envelope_workflow_id: str | None,
    envelope_run_id: str | None,
    result_shape: str,
    expected_business_status: str | None,
    expected_state: str,
) -> None:
    class ResultEnvelopeService(_WorkflowStatusService):
        def __init__(self) -> None:
            super().__init__()
            self.snapshot = WorkflowSnapshot(
                workflow_id="workflow-123",
                run_id="run-456",
                status="succeeded",
                created_at="2026-12-17T00:00:00.000Z",
                updated_at="2026-12-17T00:00:02.000Z",
                worker_state="completed",
                terminal=True,
                jobs=(),
            )

        async def get_result(self, workflow_id: str) -> WorkflowResultSnapshot:
            assert workflow_id == self.snapshot.workflow_id
            result_workflow = WorkflowSnapshot(
                workflow_id=result_workflow_id,
                run_id=self.snapshot.run_id,
                status="succeeded",
                created_at=self.snapshot.created_at,
                updated_at=self.snapshot.updated_at,
                worker_state="completed",
                terminal=True,
                jobs=(),
            )
            result_envelope: dict[str, object]
            if result_shape == "flat":
                result_envelope = {"business_status": "BLOCKED"}
            else:
                result_envelope = {
                    "status": "succeeded",
                    "result": {"business_status": "BLOCKED"},
                }
                if envelope_workflow_id is not None:
                    result_envelope["workflow_id"] = envelope_workflow_id
                if envelope_run_id is not None:
                    result_envelope["run_id"] = envelope_run_id
            return WorkflowResultSnapshot(result_workflow, result_envelope)

    service = ResultEnvelopeService()

    status = await build_workflow_status(service, "workflow-123")

    assert status["lifecycle_status"] == "succeeded"
    assert status["business_status"] == expected_business_status
    assert status["status"] == expected_state


@pytest.mark.asyncio
async def test_workflow_status_deduplicates_and_bounds_node_failure_diagnostics() -> None:
    service = _WorkflowStatusService()
    service.snapshot = WorkflowSnapshot(
        workflow_id="workflow-123",
        run_id="run-456",
        status="failed",
        created_at="2026-12-17T00:00:00.000Z",
        updated_at="2026-12-17T00:00:08.000Z",
        worker_state="failed",
        terminal=True,
        jobs=(),
    )
    failed_executions = [
        {
            "execution_id": f"execution-{index}",
            "node_pointer": f"/do/0/failing-{index}",
            "observed_state": "observed_failed",
            "failure_phase": "operation",
            "terminal_observed_at": f"2026-12-17T00:00:0{index}.000Z",
        }
        for index in range(7)
    ]
    latest = failed_executions[-1]
    tasks: dict[str, object] = {
        "schema_version": 2,
        "workflow_id": service.snapshot.workflow_id,
        "run_id": service.snapshot.run_id,
        "coverage": "partial",
        "coverage_reason": "workflow_not_confirmed",
        "execution_coverage": "partial",
        "execution_coverage_reason": "workflow_not_confirmed",
        "counts": {"nodes": 7},
        "record_counts": {"node_executions": {"total": 7, "truncated": False}},
        "truncated": False,
        "nodes": [],
        "node_executions": failed_executions,
        "diagnostics": [
            {
                "execution_id": latest["execution_id"],
                "stage": "workflow_task",
                "reason_code": "workflow_task_failed",
                "node_pointer": latest["node_pointer"],
                "failure_phase": "operation",
                "occurred_at": latest["terminal_observed_at"],
            }
        ],
    }

    status = await build_workflow_status(
        service,
        service.snapshot.workflow_id,
        snapshot=service.snapshot,
        tasks=tasks,
    )

    failures = status["recent_failures"]
    pointers = [item["node_pointer"] for item in failures]
    assert len(failures) == 5
    assert len(set(pointers)) == 5
    assert pointers == [
        "/do/0/failing-6",
        "/do/0/failing-5",
        "/do/0/failing-4",
        "/do/0/failing-3",
        "/do/0/failing-2",
    ]
    assert all(item["failure_phase"] == "operation" for item in failures)
    assert all(item["reason_code"] in {"node_failed", "workflow_task_failed"} for item in failures)
    assert status["coverage"] == "partial"
    assert status["coverage_reason"] == "workflow_not_confirmed"


@pytest.mark.asyncio
async def test_schema2_monitoring_uses_scope_attempt_and_remote_agent_state() -> None:
    service = _WorkflowStatusService()
    snapshot = service.snapshot
    service.snapshot = WorkflowSnapshot(
        workflow_id=snapshot.workflow_id,
        run_id=snapshot.run_id,
        status="running",
        created_at=snapshot.created_at,
        updated_at=snapshot.updated_at,
        worker_state="running",
        terminal=False,
    )
    tasks = {
        "schema_version": 2,
        "workflow_id": snapshot.workflow_id,
        "run_id": snapshot.run_id,
        "execution_coverage": "complete",
        "execution_coverage_reason": None,
        "truncated": False,
        "counts": {"nodes": 3},
        "record_counts": {"node_executions": {"total": 5, "truncated": False}},
        "attempts": [
            {"attempt_id": "root-open", "state": "open"},
            {"attempt_id": "child-open", "state": "open"},
            {"attempt_id": "prior-closed", "state": "observed_raised"},
        ],
        "node_executions": [
            {
                "attempt_id": "prior-closed",
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/same",
                "iteration_vector": [1],
                "observed_state": "observed_started",
                "started_event_id": 4,
            },
            {
                "attempt_id": "root-open",
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/repeat",
                "iteration_vector": [2],
                "observed_state": "observed_started",
                "started_event_id": 8,
            },
            {
                "attempt_id": "root-open",
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/repeat",
                "iteration_vector": [2],
                "observed_state": "observed_completed",
                "started_event_id": 9,
            },
            {
                "attempt_id": "root-open",
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/same",
                "iteration_vector": [1],
                "observed_state": "observed_started",
                "started_event_id": 10,
            },
            {
                "attempt_id": "child-open",
                "execution_id": "child-run-1",
                "workflow_id": "child-workflow-1",
                "node_pointer": "/same",
                "iteration_vector": [1],
                "observed_state": "observed_started",
                "started_event_id": 3,
            },
        ],
        "execution_scopes": [
            {
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "kind": "root",
                "state": None,
                "native_status": "RUNNING",
            },
            {
                "execution_id": "child-run-1",
                "workflow_id": "child-workflow-1",
                "kind": "child",
                "state": "active",
                "native_status": "RUNNING",
                "scope_state": "wrong-source",
                "status": "wrong-source",
            },
        ],
        "agent_invocations": [
            {
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/same",
                "iteration_vector": [1],
                "invocation_id": "invoke-terminal",
                "dispatch_state": "ACCEPTED",
                "result_status": "SUCCEEDED",
                "agent_state": "in_progress",
                "agent_thread_id": "thread-terminal",
                "agent_turn_id": "turn-terminal",
            },
            {
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/same",
                "iteration_vector": [1],
                "invocation_id": "invoke-root",
                "dispatch_state": "ACCEPTED",
                "result_status": "RUNNING",
                "agent_state": "in_progress",
                "agent_thread_id": "thread-root",
                "agent_turn_id": "turn-root",
            },
            {
                "execution_id": "child-run-1",
                "workflow_id": "child-workflow-1",
                "node_pointer": "/same",
                "iteration_vector": [1],
                "invocation_id": "invoke-child",
                "dispatch_state": "ACCEPTED",
                "result_status": "RUNNING",
                "agent_state": "in_progress",
                "agent_thread_id": "thread-child",
                "agent_turn_id": "turn-child",
            },
            {
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/unknown",
                "iteration_vector": [],
                "invocation_id": "invoke-unknown",
                "dispatch_state": "ACCEPTED",
                "result_status": "UNKNOWN",
                "agent_state": "unknown",
                "agent_thread_id": "thread-unknown",
                "agent_turn_id": "turn-unknown",
            },
            {
                "execution_id": snapshot.run_id,
                "workflow_id": snapshot.workflow_id,
                "node_pointer": "/maybe",
                "iteration_vector": [],
                "invocation_id": "invoke-maybe",
                "dispatch_state": "MAYBE_SENT",
                "result_status": None,
                "agent_state": "in_progress",
                "agent_thread_id": "thread-maybe",
                "agent_turn_id": "turn-maybe",
            },
        ],
    }

    status = await build_workflow_status(
        service, snapshot.workflow_id, snapshot=service.snapshot, tasks=tasks
    )

    assert [
        (node.get("execution_id"), node["node_pointer"]) for node in status["active_nodes"]
    ] == [
        (snapshot.run_id, "/same"),
        ("child-run-1", "/same"),
    ]
    assert {
        (agent["execution_id"], agent["invocation_id"]) for agent in status["active_agents"]
    } == {
        (snapshot.run_id, "invoke-root"),
        ("child-run-1", "invoke-child"),
    }
    assert status["child_runs"] == [
        {
            "workflow_id": "child-workflow-1",
            "run_id": "child-run-1",
            "definition_id": None,
            "definition_revision": None,
            "status": "running",
            "coverage": "active",
        }
    ]
    assert status["coverage"] == "partial"
    assert status["coverage_reason"] == "agent_state_unconfirmed"
    assert status["needs_attention"] is True
