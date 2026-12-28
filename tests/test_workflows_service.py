from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_bridge.workflows import service as workflow_service_module
from codex_bridge.workflows import task_projection as task_projection_module
from codex_bridge.workflows import workflow_child_origins
from codex_bridge.workflows.codex_job_adapter import CodexJobAdapter
from codex_bridge.workflows.interpreter import SAFE_CODEX_JOB_PROMPT
from codex_bridge.workflows.monitoring import (
    build_workflow_lifecycle_status,
    build_workflow_status,
    workflow_status_to_codex,
)
from codex_bridge.workflows.service import (
    WorkflowConcurrencyConflict,
    WorkflowJobSnapshot,
    WorkflowListSummary,
    WorkflowReconciliationRequired,
    WorkflowRequestConflict,
    WorkflowRequestError,
    WorkflowService,
    WorkflowSnapshot,
    WorkflowStartFailed,
    _mark_terminal_evidence_verified,
    _RequestRow,
    _RunInspection,
    _StrictRunMetadata,
    _verified_terminal_evidence_identity,
    _WorkflowMonitoringCacheEntry,
)


class FakeWorkerManager:
    def __init__(
        self,
        state_root: Path,
        workspace: Path,
        *,
        allowed_roots: tuple[Path, ...] | None = None,
    ) -> None:
        self.state_root = state_root
        self.allowed_roots = tuple(
            str(root) for root in (allowed_roots if allowed_roots is not None else (workspace,))
        )
        self.start_calls: list[tuple[Path, Path | None, int]] = []
        self.start_error: Exception | None = None

    def create_run_directory(self) -> Path:
        self.state_root.mkdir(parents=True, exist_ok=True)
        run_dir = self.state_root / f"run-{uuid.uuid4().hex}"
        run_dir.mkdir()
        return run_dir

    async def start_worker(
        self,
        run_dir: Path,
        *,
        mode: str,
        workspace_root: Path | None = None,
        max_live_codex_jobs: int = 1,
    ) -> object:
        assert mode == "start"
        self.start_calls.append((run_dir, workspace_root, max_live_codex_jobs))
        if self.start_error is not None:
            raise self.start_error
        (run_dir / "worker-entry-status.json").write_text(
            json.dumps({"state": "running", "exit_code": None, "error_code": None}),
            encoding="utf-8",
        )
        return object()


def _workflow_yaml(prompt: str = SAFE_CODEX_JOB_PROMPT) -> str:
    prompt_value = json.dumps(prompt, ensure_ascii=False)
    return "\n".join(
        (
            "document:",
            '  dsl: "1.0.3"',
            "  namespace: codexbridge",
            "  name: fixed-codex-job",
            '  version: "1.0.0"',
            "evaluate:",
            "  language: jq",
            "  mode: strict",
            "do:",
            "  - calculate:",
            "      call: codex-job",
            "      with:",
            f"        prompt: {prompt_value}",
            "",
        )
    )


def _two_job_workflow_yaml() -> str:
    return "\n".join(
        (
            "document:",
            '  dsl: "1.0.3"',
            "  namespace: codexbridge",
            "  name: two-sequential-jobs",
            '  version: "1.0.0"',
            "evaluate:",
            "  language: jq",
            "  mode: strict",
            "do:",
            "  - first:",
            "      call: codex-job",
            "      with:",
            '        prompt: "first prompt"',
            "  - second:",
            "      call: codex-job",
            "      with:",
            '        prompt: "translate: "',
            "        prompt_from: '${ .result.final_text }'",
            "",
        )
    )


@pytest.fixture
def service_fixture(tmp_path: Path) -> tuple[WorkflowService, FakeWorkerManager, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = FakeWorkerManager(tmp_path / "workflow-state", workspace)
    return WorkflowService(manager, codex_bridge_port=18001), manager, workspace


def test_terminal_evidence_verification_rejects_active_jobs_and_agents() -> None:
    active_job = _RunInspection(
        "failed",
        "completed",
        None,
        None,
        None,
        "2026-12-18T00:00:00Z",
        jobs=(WorkflowJobSnapshot("job-active", "nodes.first", "RUNNING", "thread", "turn"),),
    )
    active_agent = _RunInspection(
        "failed",
        "completed",
        None,
        None,
        None,
        "2026-12-18T00:00:00Z",
        _strict_verified=True,
        _strict_candidate=True,
        _strict_metadata=_StrictRunMetadata(run_format_version=3),
        _d6_agent_invocations=(
            SimpleNamespace(
                dispatch_state="ACCEPTED",
                result_status="RUNNING",
                agent_state="running",
            ),
        ),
    )

    assert _mark_terminal_evidence_verified(active_job)._terminal_evidence_verified is False
    assert _mark_terminal_evidence_verified(active_agent)._terminal_evidence_verified is False


@pytest.mark.parametrize("worker_state", ["not_started", "unknown", None, "running"])
def test_terminal_evidence_requires_explicit_worker_exit(worker_state: str | None) -> None:
    workflow_id = "03cdbf21-70e2-49f6-8894-161f326297f1"
    run_id = "run-0123456789abcdef0123456789abcdef"
    row = _RequestRow(
        client_request_id="issue295-worker-proof",
        workflow_id=workflow_id,
        run_id=run_id,
        request_digest="a" * 64,
        state="failed",
        created_at="2026-12-18T00:00:00Z",
        updated_at="2026-12-18T00:00:01Z",
    )
    inspection = _RunInspection(
        "failed",
        worker_state,
        None,
        None,
        None,
        "2026-12-18T00:00:01Z",
    )
    already_marked = _RunInspection(
        "failed",
        worker_state,
        None,
        None,
        None,
        "2026-12-18T00:00:01Z",
        _terminal_evidence_verified=True,
    )

    assert _mark_terminal_evidence_verified(inspection)._terminal_evidence_verified is False
    assert _verified_terminal_evidence_identity(row, already_marked) is None


def test_cached_workflow_child_turns_use_complete_exact_projection_pairs(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, _manager, _workspace = service_fixture
    snapshot = WorkflowSnapshot(
        workflow_id="parent-workflow",
        run_id="parent-run",
        status="running",
        created_at="2026-12-01T00:00:00.000Z",
        updated_at="2026-12-18T00:00:00.000Z",
        worker_state="running",
        terminal=False,
        jobs=(
            WorkflowJobSnapshot(
                job_id="job-one",
                task_identity="nodes.job",
                state="RUNNING",
                thread_id="job-thread",
                turn_id="job-turn",
            ),
        ),
    )
    cache_entry = _WorkflowMonitoringCacheEntry(
        run_id="parent-run",
        updated_at=snapshot.updated_at,
        ledger_identity="parent-request-digest",
        evidence_signature=(),
        expires_at=time.monotonic() + 30,
        summary_retry_after=0.0,
        snapshot=snapshot,
        tasks={
            "agent_invocations": [
                {
                    "operation": "invoke",
                    "dispatch_state": "ACCEPTED",
                    "agent_thread_id": "agent-thread",
                    "agent_turn_id": "agent-turn",
                    "workflow_id": "nested-workflow",
                    "execution_id": "nested-run",
                    "invocation_id": "invocation-one",
                },
                {
                    "operation": "invoke",
                    "dispatch_state": "ACCEPTED",
                    "agent_thread_id": "missing-thread",
                    "agent_turn_id": None,
                    "workflow_id": "nested-workflow",
                    "execution_id": "nested-run",
                    "invocation_id": "invocation-missing",
                },
            ],
            "record_counts": {"agent_invocations": {"truncated": False}},
        },
    )
    service._workflow_monitoring_cache["parent-workflow"] = cache_entry

    assert service.cached_workflow_child_turns() == (
        ("job-thread", "job-turn", "parent-workflow", "parent-run", "codex_job", "job-one"),
        (
            "agent-thread",
            "agent-turn",
            "nested-workflow",
            "nested-run",
            "agent_invocation",
            "invocation-one",
        ),
    )
    service._workflow_monitoring_cache.clear()
    service._workflow_monitoring_cache["different-workflow"] = cache_entry
    assert service.cached_workflow_child_turns() == ()


@pytest.mark.asyncio
async def test_old_verified_monitor_snapshots_lazily_backfill_child_origins_and_conflicts(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, manager, _workspace = service_fixture
    manager.state_root.mkdir(parents=True, exist_ok=True)
    workflow_a = str(uuid.uuid4())
    workflow_b = str(uuid.uuid4())
    run_a = f"run-{uuid.uuid4().hex}"
    run_b = f"run-{uuid.uuid4().hex}"

    def snapshot(workflow_id: str, run_id: str, job_id: str) -> WorkflowSnapshot:
        return WorkflowSnapshot(
            workflow_id=workflow_id,
            run_id=run_id,
            status="succeeded",
            created_at="2026-12-01T00:00:00.000Z",
            updated_at="2026-12-18T00:00:00.000Z",
            worker_state="completed",
            terminal=True,
            jobs=(
                WorkflowJobSnapshot(
                    job_id=job_id,
                    task_identity="nodes.job",
                    state="SUCCEEDED",
                    thread_id="shared-thread",
                    turn_id="shared-turn",
                ),
            ),
        )

    snapshots = {
        workflow_a: snapshot(workflow_a, run_a, "job-a"),
        workflow_b: snapshot(workflow_b, run_b, "job-b"),
    }
    rows = {
        workflow_a: SimpleNamespace(
            workflow_id=workflow_a,
            run_id=run_a,
            request_digest="a" * 64,
            updated_at="2026-12-18T00:00:00.000Z",
        ),
        workflow_b: SimpleNamespace(
            workflow_id=workflow_b,
            run_id=run_b,
            request_digest="b" * 64,
            updated_at="2026-12-18T00:00:00.000Z",
        ),
    }
    task_data = {
        workflow_a: {
            "agent_invocations": [
                {
                    "operation": "invoke",
                    "dispatch_state": "ACCEPTED",
                    "agent_thread_id": "shared-thread",
                    "agent_turn_id": "shared-turn",
                    "workflow_id": workflow_a,
                    "execution_id": run_a,
                    "invocation_id": "invocation-duplicate",
                },
                {
                    "operation": "invoke",
                    "dispatch_state": "ACCEPTED",
                    "agent_thread_id": "agent-thread",
                    "agent_turn_id": "agent-turn",
                    "workflow_id": workflow_a,
                    "execution_id": run_a,
                    "invocation_id": "invocation-agent",
                },
            ],
            "record_counts": {"agent_invocations": {"truncated": False}},
        },
        workflow_b: {
            "agent_invocations": [],
            "record_counts": {"agent_invocations": {"truncated": False}},
        },
    }

    monkeypatch.setattr(
        workflow_service_module,
        "_find_workflow",
        lambda _state_root, workflow_id: rows.get(workflow_id),
    )
    monkeypatch.setattr(
        workflow_service_module,
        "_workflow_monitoring_evidence_signature",
        lambda _run_directory: ("verified-evidence",),
    )
    monkeypatch.setattr(
        workflow_service_module,
        "_inspect_run",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        workflow_service_module,
        "_snapshot_from_inspection",
        lambda row, _inspection, **_kwargs: snapshots[row.workflow_id],
    )
    monkeypatch.setattr(
        task_projection_module,
        "project_workflow_tasks",
        lambda _root, row, _inspection, **_kwargs: task_data[row.workflow_id],
    )

    await service.get_workflow_monitoring_snapshot(workflow_a)
    database = manager.state_root / "workflow_child_origins.sqlite"
    with sqlite3.connect(database) as connection:
        shared = connection.execute(
            "SELECT evidence_source, evidence_id, state FROM workflow_child_origins "
            "WHERE thread_id = ? AND turn_id = ?",
            ("shared-thread", "shared-turn"),
        ).fetchone()
        assert shared == ("codex_job", "job-a", "resolved")
        assert connection.execute(
            "SELECT COUNT(*) FROM workflow_child_origins WHERE thread_id = ? AND turn_id = ?",
            ("shared-thread", "shared-turn"),
        ).fetchone() == (1,)

    await service.get_workflow_monitoring_snapshot(workflow_b)
    for key, entry in tuple(service._workflow_monitoring_cache.items()):
        service._workflow_monitoring_cache[key] = _WorkflowMonitoringCacheEntry(
            run_id=entry.run_id,
            updated_at=entry.updated_at,
            ledger_identity=entry.ledger_identity,
            evidence_signature=entry.evidence_signature,
            expires_at=time.monotonic() - 1,
            summary_retry_after=entry.summary_retry_after,
            snapshot=entry.snapshot,
            tasks=entry.tasks,
        )
    assert service.cached_workflow_child_turns() == ()

    recreated = WorkflowService(manager, codex_bridge_port=18001)
    origins = await recreated.lookup_workflow_child_origins(
        (("shared-thread", "shared-turn"), ("agent-thread", "agent-turn"))
    )
    assert origins == {
        ("shared-thread", "shared-turn"): None,
        ("agent-thread", "agent-turn"): (workflow_a, run_a),
    }
    with sqlite3.connect(database) as connection:
        agent = connection.execute(
            "SELECT evidence_source, evidence_id, observed_at FROM workflow_child_origins "
            "WHERE thread_id = ? AND turn_id = ?",
            ("agent-thread", "agent-turn"),
        ).fetchone()
    assert agent[0:2] == ("agent_invocation", "invocation-agent")
    assert isinstance(agent[2], str) and agent[2]


@pytest.mark.asyncio
async def test_workflow_child_origin_lookup_batches_one_hundred_pairs(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, manager, _workspace = service_fixture
    candidates = tuple(
        (
            f"thread-{index}",
            f"turn-{index}",
            "parent-workflow",
            "parent-run",
            "codex_job",
            f"job-{index}",
        )
        for index in range(100)
    )
    await asyncio.to_thread(
        workflow_child_origins.record_workflow_child_origins,
        manager.state_root,
        candidates,
    )

    statements: list[str] = []
    connect_read = workflow_child_origins._connect_read

    def traced_connect(database: Path) -> sqlite3.Connection:
        connection = connect_read(database)
        connection.set_trace_callback(
            lambda statement: (
                statements.append(statement)
                if "FROM workflow_child_origins AS origins" in statement
                else None
            )
        )
        return connection

    monkeypatch.setattr(workflow_child_origins, "_connect_read", traced_connect)
    pairs = tuple((candidate[0], candidate[1]) for candidate in candidates)
    origins = await service.lookup_workflow_child_origins(pairs)

    assert len(origins) == 100
    assert len(statements) == 1


@pytest.mark.asyncio
async def test_workflow_child_origin_lookup_ignores_missing_and_corrupt_indexes(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, _workspace = service_fixture
    pair = (("thread", "turn"),)
    assert await service.lookup_workflow_child_origins(pair) == {}

    manager.state_root.mkdir(parents=True, exist_ok=True)
    (manager.state_root / "workflow_child_origins.sqlite").write_bytes(b"not a sqlite database")
    assert await service.lookup_workflow_child_origins(pair) == {}


def test_child_origin_write_failure_is_not_cached_as_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "workflow-state"
    candidate = ("thread-retry", "turn-retry", "workflow", "run", "codex_job", "job-retry")
    connect_write = workflow_child_origins._connect_write

    def unavailable(_database: Path) -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(workflow_child_origins, "_connect_write", unavailable)
    assert not workflow_child_origins.try_record_verified_workflow_child_origin(
        state_root,
        candidate,
    )

    monkeypatch.setattr(workflow_child_origins, "_connect_write", connect_write)
    assert workflow_child_origins.try_record_verified_workflow_child_origin(
        state_root,
        candidate,
    )
    assert workflow_child_origins.lookup_workflow_child_origins(
        state_root,
        ((candidate[0], candidate[1]),),
    ) == {(candidate[0], candidate[1]): (candidate[2], candidate[3])}


@pytest.mark.asyncio
async def test_workflow_child_origin_index_initializes_under_concurrent_first_writes(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    writes = tuple(
        asyncio.to_thread(
            workflow_child_origins.record_workflow_child_origins,
            state_root,
            ((f"thread-{index}", f"turn-{index}", "workflow", "run", "codex_job", f"job-{index}"),),
        )
        for index in range(8)
    )
    await asyncio.gather(*writes)

    origins = workflow_child_origins.lookup_workflow_child_origins(
        state_root,
        tuple((f"thread-{index}", f"turn-{index}") for index in range(8)),
    )
    assert len(origins) == 8


def test_workflow_child_origin_index_capacity_keeps_conflict_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "workflow-state"
    monkeypatch.setattr(workflow_child_origins, "_MAX_INDEXED_ORIGINS", 2)
    workflow_child_origins.record_workflow_child_origins(
        state_root,
        (
            ("thread-0", "turn-0", "workflow-a", "run-a", "codex_job", "job-a"),
            ("thread-1", "turn-1", "workflow-a", "run-a", "codex_job", "job-b"),
        ),
    )
    workflow_child_origins.record_workflow_child_origins(
        state_root,
        (
            ("thread-0", "turn-0", "workflow-b", "run-b", "codex_job", "job-c"),
            ("thread-2", "turn-2", "workflow-c", "run-c", "codex_job", "job-d"),
        ),
    )

    origins = workflow_child_origins.lookup_workflow_child_origins(
        state_root,
        (("thread-0", "turn-0"), ("thread-1", "turn-1"), ("thread-2", "turn-2")),
    )
    assert origins == {
        ("thread-0", "turn-0"): None,
        ("thread-1", "turn-1"): ("workflow-a", "run-a"),
    }


@pytest.mark.asyncio
async def test_same_request_id_reuses_durable_run_after_service_recreation(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    prompt = "日本の首都を一語で答えて"
    arguments = {
        "client_request_id": "phase5c-request-0001",
        "workflow_yaml": _workflow_yaml(prompt),
        "input_data": {"answer": 4},
        "workspace_root": str(workspace),
    }

    accepted = await service.start_workflow(**arguments)
    recreated_manager = FakeWorkerManager(manager.state_root, workspace)
    recreated = WorkflowService(recreated_manager, codex_bridge_port=18001)
    replay_arguments = {
        **arguments,
        "workflow_yaml": "# semantically identical\n" + _workflow_yaml(prompt),
    }
    replayed = await recreated.start_workflow(**replay_arguments)

    assert replayed.workflow_id == accepted.workflow_id
    assert replayed.run_id == accepted.run_id
    assert replayed.status == "running"
    assert len(manager.start_calls) == 1
    assert recreated_manager.start_calls == []


@pytest.mark.asyncio
async def test_lifecycle_log_tracks_reservation_state_and_replay_without_poll_records(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    arguments = {
        "client_request_id": "phase5f2b-lifecycle-0001",
        "workflow_yaml": _workflow_yaml(),
        "input_data": {"answer": 4},
        "workspace_root": str(workspace),
    }

    accepted = await service.start_workflow(**arguments)
    log_path = manager.state_root / accepted.run_id / "bridge-lifecycle.jsonl"
    events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [event["event"] for event in events] == [
        "request_reserved",
        "workflow_state_changed",
        "workflow_state_changed",
    ]
    with sqlite3.connect(manager.state_root / "requests.sqlite") as connection:
        reserved_digest = connection.execute(
            "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
            (accepted.run_id,),
        ).fetchone()[0]
    assert events[0]["request_digest"] == reserved_digest
    assert [(event.get("previous_state"), event.get("state")) for event in events[1:]] == [
        ("queued", "starting"),
        ("starting", "running"),
    ]
    assert all(event["run_id"] == accepted.run_id for event in events)
    assert all(event["workflow_id"] == accepted.workflow_id for event in events)

    before_reads = log_path.read_bytes()
    assert (await service.get_workflow(accepted.workflow_id)).status == "running"
    await service.list_workflows()
    assert log_path.read_bytes() == before_reads

    run_dir = manager.state_root / accepted.run_id
    job_adapter = CodexJobAdapter(run_dir / "codex_jobs.sqlite")
    prepared_job = job_adapter.prepare_job(
        accepted.workflow_id,
        "do[0].calculate",
        SAFE_CODEX_JOB_PROMPT,
        run_dir,
        port=18001,
    )
    assert job_adapter.claim_post(prepared_job["job_id"])
    with sqlite3.connect(run_dir / "codex_jobs.sqlite") as connection:
        job_trace = connection.execute(
            "SELECT j.workflow_id, j.job_id, j.request_key, j.task_identity, "
            "e.event_id, e.state FROM jobs AS j JOIN job_events AS e USING (job_id) "
            "WHERE j.workflow_id = ? ORDER BY e.event_id",
            (accepted.workflow_id,),
        ).fetchall()
    assert [row[5] for row in job_trace] == ["PREPARED", "MAYBE_SENT"]
    assert [row[4] for row in job_trace] == sorted(row[4] for row in job_trace)
    assert all(row[0] == events[0]["workflow_id"] for row in job_trace)
    assert all(row[1] == prepared_job["job_id"] for row in job_trace)

    replay_manager = FakeWorkerManager(manager.state_root, workspace)
    replay_service = WorkflowService(replay_manager, codex_bridge_port=18001)
    replayed = await replay_service.start_workflow(**arguments)
    assert replayed.run_id == accepted.run_id
    assert replay_manager.start_calls == []
    replay_events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert replay_events[-1]["event"] == "request_replayed"
    assert replay_events[-1]["reason_code"] == "same_request_id"


@pytest.mark.asyncio
async def test_lifecycle_write_failure_does_not_change_workflow_acceptance(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import diagnostic_log

    service, manager, workspace = service_fixture

    def fail_open(_run_dir: Path, _log_path: Path) -> int:
        raise PermissionError("test-only diagnostic failure")

    monkeypatch.setattr(diagnostic_log, "_open_append_file", fail_open)
    accepted = await service.start_workflow(
        client_request_id="phase5f2b-write-failure-0001",
        workflow_yaml=_workflow_yaml(),
        input_data={"answer": 4},
        workspace_root=str(workspace),
    )

    assert accepted.status == "running"
    assert len(manager.start_calls) == 1
    assert not (manager.state_root / accepted.run_id / "bridge-lifecycle.jsonl").exists()
    with sqlite3.connect(manager.state_root / "requests.sqlite") as connection:
        state = connection.execute(
            "SELECT state FROM workflow_requests WHERE run_id = ?", (accepted.run_id,)
        ).fetchone()[0]
    assert state == "running"


@pytest.mark.asyncio
async def test_queued_reservation_after_service_interruption_is_not_respawned(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, manager, workspace = service_fixture
    arguments = {
        "client_request_id": "phase5f2a-queued-interruption",
        "workflow_yaml": _workflow_yaml(),
        "input_data": {"answer": 4},
        "workspace_root": str(workspace),
    }

    async def interrupt_before_manager(
        _row: object, _prepared: object, _diagnostic: object
    ) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(service, "_start_reserved_workflow", interrupt_before_manager)
    with pytest.raises(asyncio.CancelledError):
        await service.start_workflow(**arguments)

    with sqlite3.connect(manager.state_root / "requests.sqlite") as connection:
        reserved_state = connection.execute(
            "SELECT state FROM workflow_requests WHERE client_request_id = ?",
            (arguments["client_request_id"],),
        ).fetchone()
    assert reserved_state == ("queued",)
    assert manager.start_calls == []

    restarted_manager = FakeWorkerManager(manager.state_root, workspace)
    replay = await WorkflowService(restarted_manager, codex_bridge_port=18001).start_workflow(
        **arguments
    )

    assert replay.status == "failed_to_start"
    assert restarted_manager.start_calls == []
    events = [
        json.loads(line)
        for line in (manager.state_root / replay.run_id / "bridge-lifecycle.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [event["event"] for event in events] == [
        "request_reserved",
        "request_replayed",
        "workflow_state_changed",
    ]
    assert events[1]["state"] == "queued"
    assert events[1]["reason_code"] == "queued_replay_failed_to_start"
    assert events[2]["previous_state"] == "queued"
    assert events[2]["state"] == "failed_to_start"


@pytest.mark.asyncio
async def test_request_id_with_different_payload_conflicts_without_second_spawn(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    await service.start_workflow(
        client_request_id="phase5c-request-0002",
        workflow_yaml=_workflow_yaml(),
        input_data={"answer": 4},
        workspace_root=str(workspace),
    )

    with pytest.raises(WorkflowRequestConflict):
        await service.start_workflow(
            client_request_id="phase5c-request-0002",
            workflow_yaml=_workflow_yaml("同じrequest IDで別promptへ変更"),
            input_data={"answer": 4},
            workspace_root=str(workspace),
        )

    assert len(manager.start_calls) == 1
    run_dir = manager.start_calls[0][0]
    events = [
        json.loads(line)
        for line in (run_dir / "bridge-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    conflict = events[-1]
    assert conflict["event"] == "request_conflict"
    assert conflict["state"] == "running"
    assert conflict["reason_code"] == "request_digest_mismatch"


@pytest.mark.asyncio
async def test_whitespace_only_codex_prompt_is_rejected_before_creating_run(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture

    with pytest.raises(WorkflowRequestError):
        await service.start_workflow(
            client_request_id="phase5c-request-0003",
            workflow_yaml=_workflow_yaml(" \n\t"),
            input_data={},
            workspace_root=str(workspace),
        )

    assert manager.start_calls == []
    assert not manager.state_root.exists()


@pytest.mark.asyncio
async def test_concurrent_identical_requests_start_exactly_one_worker(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    arguments = {
        "client_request_id": "phase5c-request-concurrent",
        "workflow_yaml": _workflow_yaml(),
        "input_data": {},
        "workspace_root": str(workspace),
    }

    first, second = await asyncio.gather(
        service.start_workflow(**arguments),
        service.start_workflow(**arguments),
    )

    assert first.workflow_id == second.workflow_id
    assert first.run_id == second.run_id
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
async def test_different_live_request_ids_cannot_share_one_workspace(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture

    async def start(request_id: str):
        return await service.start_workflow(
            client_request_id=request_id,
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspace),
        )

    outcomes = await asyncio.gather(
        start("phase5c-request-slot-01"),
        start("phase5c-request-slot-02"),
        return_exceptions=True,
    )

    assert sum(not isinstance(value, BaseException) for value in outcomes) == 1
    assert sum(isinstance(value, WorkflowConcurrencyConflict) for value in outcomes) == 1
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
async def test_five_independent_workspaces_run_and_sixth_workflow_is_rejected(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace_a = service_fixture
    workspaces = [workspace_a]
    for index in range(2, 7):
        workspace = workspace_a.parent / f"workspace-{index}"
        workspace.mkdir()
        workspaces.append(workspace)
    manager.allowed_roots = (str(workspace_a.parent),)
    service = WorkflowService(manager, codex_bridge_port=18001)

    accepted = [
        await service.start_workflow(
            client_request_id=f"w6a-workspace-{index:02d}",
            workflow_yaml=_workflow_yaml(),
            input_data={"answer": workspace.name},
            workspace_root=str(workspace),
        )
        for index, workspace in enumerate(workspaces[:5], start=1)
    ]

    assert all(snapshot.status == "running" for snapshot in accepted)
    assert len({snapshot.workflow_id for snapshot in accepted}) == 5
    assert len({snapshot.run_id for snapshot in accepted}) == 5
    assert len(manager.start_calls) == 5
    assert {call[1] for call in manager.start_calls} == set(workspaces[:5])

    replayed = await service.start_workflow(
        client_request_id="w6a-workspace-01",
        workflow_yaml=_workflow_yaml(),
        input_data={"answer": workspace_a.name},
        workspace_root=str(workspace_a),
    )
    assert (replayed.workflow_id, replayed.run_id) == (
        accepted[0].workflow_id,
        accepted[0].run_id,
    )
    with pytest.raises(WorkflowRequestConflict):
        await service.start_workflow(
            client_request_id="w6a-workspace-01",
            workflow_yaml=_workflow_yaml(),
            input_data={"answer": "changed"},
            workspace_root=str(workspace_a),
        )
    assert {snapshot.workflow_id for snapshot in await service.list_workflows()} == {
        snapshot.workflow_id for snapshot in accepted
    }
    for snapshot in accepted:
        assert (await service.get_workflow(snapshot.workflow_id)).run_id == snapshot.run_id

    with pytest.raises(WorkflowConcurrencyConflict) as capacity_error:
        await service.start_workflow(
            client_request_id="w6a-workspace-06",
            workflow_yaml=_workflow_yaml(),
            input_data={"answer": workspace.name},
            workspace_root=str(workspaces[5]),
        )
    assert capacity_error.value.reason_code == "workflow_count_limit"
    assert len(manager.start_calls) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_is_child", "second_kind"),
    [
        (False, "same"),
        (False, "child"),
        (True, "parent"),
        pytest.param(
            False, "case", marks=pytest.mark.skipif(os.name != "nt", reason="Windows path case")
        ),
    ],
)
async def test_active_workspace_identity_and_parent_child_roots_conflict(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    first_is_child: bool,
    second_kind: str,
) -> None:
    _service, manager, workspace = service_fixture
    child = workspace / "child"
    child.mkdir()
    manager.allowed_roots = (str(workspace.parent),)
    service = WorkflowService(manager, codex_bridge_port=18001)
    first_workspace = child if first_is_child else workspace
    second_workspace = {
        "same": first_workspace,
        "child": child,
        "parent": workspace,
        "case": Path(str(workspace).upper()),
    }[second_kind]

    await service.start_workflow(
        client_request_id="phase5f4-workspace-overlap-01",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(first_workspace),
    )
    with pytest.raises(WorkflowConcurrencyConflict) as workspace_error:
        await service.start_workflow(
            client_request_id="phase5f4-workspace-overlap-02",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(second_workspace),
        )
    assert workspace_error.value.reason_code == "workspace_conflict"
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_target", ["missing", "state_root"])
async def test_active_workspace_path_that_cannot_be_safely_isolated_fails_closed(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    workspace_target: str,
) -> None:
    _service, manager, workspace = service_fixture
    manager.allowed_roots = (str(workspace.parent),)
    service = WorkflowService(manager, codex_bridge_port=18001)
    workspace_c = workspace.parent / "workspace-c"
    workspace_c.mkdir()
    accepted = await service.start_workflow(
        client_request_id="phase5f4-workspace-unknown-01",
        workflow_yaml=_workflow_yaml(),
        input_data={"value": 1},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["workspace_root"] = str(
        manager.state_root if workspace_target == "state_root" else workspace.parent / "missing"
    )
    definition = json.loads((run_dir / "workflow.yaml").read_text(encoding="utf-8"))
    input_data = json.loads((run_dir / "input.json").read_text(encoding="utf-8"))
    digest_payload = {
        "workflow": definition,
        "input": input_data,
        "workspace_root": manifest["workspace_root"],
    }
    manifest["request_digest"] = hashlib.sha256(
        json.dumps(
            digest_payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with sqlite3.connect(manager.state_root / "requests.sqlite") as connection:
        connection.execute(
            "UPDATE workflow_requests SET request_digest = ? WHERE run_id = ?",
            (manifest["request_digest"], accepted.run_id),
        )

    manifest_before = manifest_path.read_bytes()
    with pytest.raises(WorkflowConcurrencyConflict) as state_error:
        await service.start_workflow(
            client_request_id="phase5f4-workspace-unknown-02",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspace_c),
        )

    assert state_error.value.reason_code == "state_inconsistent"
    assert manifest_path.read_bytes() == manifest_before
    assert len(manager.start_calls) == 1


@pytest.mark.asyncio
async def test_two_service_instances_enforce_capacity_five_atomically(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _service, manager, workspace_a = service_fixture
    workspaces = [workspace_a]
    for index in range(2, 7):
        workspace = workspace_a.parent / f"workspace-{index}"
        workspace.mkdir()
        workspaces.append(workspace)
    manager.allowed_roots = (str(workspace_a.parent),)
    manager_two = FakeWorkerManager(
        manager.state_root,
        workspace_a,
        allowed_roots=(workspace_a.parent,),
    )
    service_one = WorkflowService(manager, codex_bridge_port=18001)
    service_two = WorkflowService(manager_two, codex_bridge_port=18001)

    original_connect = sqlite3.connect
    connection_labels: dict[int, str] = {}
    sqlite_stages: dict[str, list[str]] = {}
    connect_failures: list[str] = []

    def stage_for_statement(statement: str) -> str:
        normalized = " ".join(statement.strip().split()).upper()
        if normalized.startswith("PRAGMA "):
            pragma_name = normalized.split(maxsplit=1)[1].split("=", maxsplit=1)[0].strip()
            return f"PRAGMA_{pragma_name}"
        if normalized.startswith("CREATE TABLE"):
            return "DDL_CREATE_TABLE"
        if normalized.startswith("CREATE INDEX"):
            return "DDL_CREATE_INDEX"
        if normalized.startswith("BEGIN IMMEDIATE"):
            return "BEGIN_IMMEDIATE"
        if normalized.startswith("COMMIT"):
            return "COMMIT"
        if normalized.startswith("ROLLBACK"):
            return "ROLLBACK"
        return f"SQL_{normalized.split(maxsplit=1)[0]}" if normalized else "SQL_EMPTY"

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        try:
            connection = original_connect(*args, **kwargs)
        except sqlite3.Error as error:
            connect_failures.append(type(error).__name__)
            raise
        label = f"connection-{len(connection_labels) + 1}"
        connection_labels[id(connection)] = label
        sqlite_stages[label] = []
        connection.set_trace_callback(
            lambda statement: sqlite_stages[label].append(stage_for_statement(statement))
        )
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)

    async def start(service: WorkflowService, request_id: str, path: Path):
        return await service.start_workflow(
            client_request_id=request_id,
            workflow_yaml=_workflow_yaml(),
            input_data={"workspace": path.name},
            workspace_root=str(path),
        )

    outcomes = await asyncio.gather(
        *(
            start(
                service_one if index % 2 == 0 else service_two,
                f"w6a-atomic-slot-{index:02d}",
                workspace,
            )
            for index, workspace in enumerate(workspaces, start=1)
        ),
        return_exceptions=True,
    )
    accepted = [value for value in outcomes if not isinstance(value, BaseException)]

    def safe_message(error: BaseException) -> str:
        message = " ".join(str(error).split())
        for path in (manager.state_root, workspace_a.parent, workspace_a):
            message = message.replace(str(path), "<isolated-path>")
        return message[:180]

    def outcome_diagnostics(value: object) -> dict[str, object]:
        if not isinstance(value, BaseException):
            return {
                "kind": "accepted",
                "type": type(value).__name__,
                "status": getattr(value, "status", None),
            }
        exception_chain: list[BaseException] = []
        current: BaseException | None = value
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            exception_chain.append(current)
            current = current.__cause__ or current.__context__
        frames: list[str] = []
        stages: list[str] = []
        for error in exception_chain:
            traceback = error.__traceback__
            while traceback is not None:
                frame = traceback.tb_frame
                frames.append(
                    f"{Path(frame.f_code.co_filename).name}:{traceback.tb_lineno}:"
                    f"{frame.f_code.co_name}"
                )
                connection = frame.f_locals.get("connection")
                label = connection_labels.get(id(connection)) if connection is not None else None
                if label is not None:
                    stages.append(f"{label}:{sqlite_stages[label][-1:]}")
                traceback = traceback.tb_next
        return {
            "kind": "exception",
            "type": type(value).__name__,
            "message": safe_message(value),
            "exception_chain": [
                {"type": type(error).__name__, "message": safe_message(error)}
                for error in exception_chain
            ],
            "sqlite_stage": stages[-1:] or ["unmatched"],
            "frames": frames[-8:],
        }

    diagnostics = {
        "outcomes": [outcome_diagnostics(value) for value in outcomes],
        "sqlite_trace_stages": sqlite_stages,
        "sqlite_connect_failures": connect_failures,
    }

    assert len(accepted) == 5, f"capacity outcomes: {diagnostics}"
    conflicts = [value for value in outcomes if isinstance(value, WorkflowConcurrencyConflict)]
    assert len(conflicts) == 1, f"capacity outcomes: {diagnostics}"
    assert conflicts[0].reason_code == "workflow_count_limit"
    assert len(manager.start_calls) + len(manager_two.start_calls) == 5
    assert len({snapshot.run_id for snapshot in accepted}) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("effective_state", ["queued", "needs_reconciliation", "unknown"])
async def test_nonterminal_effective_states_keep_a_workflow_slot(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
    effective_state: str,
) -> None:
    _service, manager, workspace_a = service_fixture
    workspaces = [workspace_a]
    for index in range(2, 7):
        workspace = workspace_a.parent / f"workspace-{index}"
        workspace.mkdir()
        workspaces.append(workspace)
    manager.allowed_roots = (str(workspace_a.parent),)
    service_one = WorkflowService(manager, codex_bridge_port=18001)

    if effective_state == "queued":

        async def interrupt_before_start(
            _row: object, _prepared: object, _diagnostic: object
        ) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(service_one, "_start_reserved_workflow", interrupt_before_start)
        with pytest.raises(asyncio.CancelledError):
            await service_one.start_workflow(
                client_request_id="phase5f4-queued-active-01",
                workflow_yaml=_workflow_yaml(),
                input_data={},
                workspace_root=str(workspace_a),
            )
    elif effective_state == "needs_reconciliation":
        manager.start_error = RuntimeError("uncertain test start")
        with pytest.raises(WorkflowReconciliationRequired):
            await service_one.start_workflow(
                client_request_id="phase5f4-reconcile-active-01",
                workflow_yaml=_workflow_yaml(),
                input_data={},
                workspace_root=str(workspace_a),
            )
        manager.start_error = None
    else:
        accepted = await service_one.start_workflow(
            client_request_id="phase5f4-unknown-active-01",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspace_a),
        )
        (manager.state_root / accepted.run_id / "worker-entry-status.json").write_text(
            json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
            encoding="utf-8",
        )
        assert (await service_one.get_workflow(accepted.workflow_id)).status == "unknown"

    service_two = WorkflowService(manager, codex_bridge_port=18001)
    for index, path in enumerate(workspaces[1:5], start=2):
        second = await service_two.start_workflow(
            client_request_id=f"w6a-nonterminal-{index:02d}",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(path),
        )
        assert second.status == "running"
    with pytest.raises(WorkflowConcurrencyConflict):
        await service_two.start_workflow(
            client_request_id="w6a-nonterminal-06",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspaces[5]),
        )


@pytest.mark.asyncio
async def test_failed_to_start_is_terminal_and_does_not_consume_capacity(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    _service, manager, workspace_a = service_fixture
    workspaces = []
    for index in range(2, 8):
        workspace = workspace_a.parent / f"workspace-{index}"
        workspace.mkdir()
        workspaces.append(workspace)
    manager.allowed_roots = (str(workspace_a.parent),)
    service = WorkflowService(manager, codex_bridge_port=18001)
    from codex_bridge.workflows.manager import WorkflowManagerError

    manager.start_error = WorkflowManagerError("worker not started")
    with pytest.raises(WorkflowStartFailed):
        await service.start_workflow(
            client_request_id="phase5f4-failed-to-start-01",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspace_a),
        )
    manager.start_error = None

    accepted = [
        await service.start_workflow(
            client_request_id=f"w6a-after-failed-start-{index:02d}",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspace),
        )
        for index, workspace in enumerate(workspaces[:5], start=1)
    ]
    assert all(snapshot.status == "running" for snapshot in accepted)
    with sqlite3.connect(manager.state_root / "requests.sqlite") as connection:
        failed_workflow_id, failed_state = connection.execute(
            "SELECT workflow_id, state FROM workflow_requests WHERE client_request_id = ?",
            ("phase5f4-failed-to-start-01",),
        ).fetchone()
    assert failed_state == "failed_to_start"
    failed_snapshot = await service.get_workflow(failed_workflow_id)
    failed_status = await build_workflow_lifecycle_status(
        service,
        failed_workflow_id,
        snapshot=failed_snapshot,
    )
    assert failed_snapshot.terminal is True
    assert workflow_status_to_codex(failed_status)["terminal_verified"] is False
    with pytest.raises(WorkflowConcurrencyConflict) as capacity_error:
        await service.start_workflow(
            client_request_id="w6a-after-failed-start-06",
            workflow_yaml=_workflow_yaml(),
            input_data={},
            workspace_root=str(workspaces[5]),
        )
    assert capacity_error.value.reason_code == "workflow_count_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("template", ["one", "two", "three", "items"])
async def test_external_five_run_capacity_is_independent_of_sequential_job_template(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    template: str,
) -> None:
    _service, manager, workspace_a = service_fixture
    workspaces = [workspace_a]
    for index in range(2, 7):
        workspace = workspace_a.parent / f"workspace-{index}"
        workspace.mkdir()
        workspaces.append(workspace)
    manager.allowed_roots = (str(workspace_a.parent),)
    service = WorkflowService(manager, codex_bridge_port=18001)

    if template == "one":
        definition, input_data, job_limit = _workflow_yaml(), {}, 1
    elif template == "two":
        definition, input_data, job_limit = _two_job_workflow_yaml(), {}, 2
    elif template == "three":
        definition = (
            Path(__file__).parents[1]
            / "poc"
            / "ows"
            / "fixtures"
            / "three_codex_job_loop_workflow.yaml"
        ).read_text(encoding="utf-8")
        input_data = {
            "issues": [
                {"number": 17, "enabled": True},
                {"number": 5, "enabled": False},
                {"number": 9, "enabled": True},
                {"number": 21, "enabled": True},
            ]
        }
        job_limit = 3
    else:
        definition = (
            Path(__file__).parents[1]
            / "poc"
            / "ows"
            / "fixtures"
            / "conditional_items_codex_workflow.yaml"
        ).read_text(encoding="utf-8")
        input_data = {
            "items": [
                {"id": "gamma", "enabled": True, "prompt": "reply gamma"},
                {"id": "beta", "enabled": False, "prompt": "reply beta"},
                {"id": "alpha", "enabled": True, "prompt": "reply alpha"},
            ]
        }
        job_limit = 3

    accepted = [
        await service.start_workflow(
            client_request_id=f"w6a-{template}-capacity-{index:02d}",
            workflow_yaml=definition,
            input_data=input_data,
            workspace_root=str(workspace),
            max_live_codex_jobs=job_limit,
        )
        for index, workspace in enumerate(workspaces[:5], start=1)
    ]

    assert all(snapshot.status == "running" for snapshot in accepted)
    assert len(manager.start_calls) == 5
    assert [call[2] for call in manager.start_calls] == [job_limit] * 5
    for snapshot in accepted:
        manifest = json.loads(
            (manager.state_root / snapshot.run_id / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["request_digest"]
        assert manifest["control"].get("max_live_codex_jobs", 1) == job_limit
        with sqlite3.connect(manager.state_root / "requests.sqlite") as connection:
            ledger_digest = connection.execute(
                "SELECT request_digest FROM workflow_requests WHERE run_id = ?",
                (snapshot.run_id,),
            ).fetchone()[0]
        assert manifest["request_digest"] == ledger_digest

    with pytest.raises(WorkflowConcurrencyConflict) as capacity_error:
        await service.start_workflow(
            client_request_id=f"w6a-{template}-capacity-06",
            workflow_yaml=definition,
            input_data=input_data,
            workspace_root=str(workspaces[5]),
            max_live_codex_jobs=job_limit,
        )
    assert capacity_error.value.reason_code == "workflow_count_limit"
    assert len(manager.start_calls) == 5


class WorkflowStartTestError(RuntimeError):
    pass


@pytest.mark.asyncio
async def test_uncertain_worker_start_is_persisted_and_never_retried(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    manager.start_error = WorkflowStartTestError("fake uncertain start")
    arguments = {
        "client_request_id": "phase5c-request-uncertain",
        "workflow_yaml": _workflow_yaml(),
        "input_data": {},
        "workspace_root": str(workspace),
    }

    with pytest.raises(WorkflowReconciliationRequired):
        await service.start_workflow(**arguments)
    manager.start_error = None
    restarted_manager = FakeWorkerManager(manager.state_root, workspace)
    replay = await WorkflowService(restarted_manager, codex_bridge_port=18001).start_workflow(
        **arguments
    )

    assert replay.status == "needs_reconciliation"
    assert len(manager.start_calls) == 1
    assert restarted_manager.start_calls == []
    events = [
        json.loads(line)
        for line in (manager.state_root / replay.run_id / "bridge-lifecycle.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    failure = next(event for event in events if event["event"] == "request_start_failed")
    assert failure["state"] == "needs_reconciliation"
    assert failure["reason_code"] == "unexpected_start_failure"
    assert failure["exception_class"] == "WorkflowStartTestError"
    transition = next(
        event
        for event in events
        if event["event"] == "workflow_state_changed" and event["state"] == "needs_reconciliation"
    )
    assert transition["previous_state"] == "starting"


@pytest.mark.asyncio
async def test_confirmed_manager_failure_is_durable_without_retry(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    from codex_bridge.workflows.manager import WorkflowManagerError

    manager.start_error = WorkflowManagerError("worker process could not be started")
    arguments = {
        "client_request_id": "phase5c-request-not-started",
        "workflow_yaml": _workflow_yaml(),
        "input_data": {},
        "workspace_root": str(workspace),
    }

    with pytest.raises(WorkflowStartFailed):
        await service.start_workflow(**arguments)
    manager.start_error = None
    replay = await WorkflowService(manager, codex_bridge_port=18001).start_workflow(**arguments)

    assert replay.status == "failed_to_start"
    assert len(manager.start_calls) == 1
    events = [
        json.loads(line)
        for line in (manager.state_root / replay.run_id / "bridge-lifecycle.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    failure = next(event for event in events if event["event"] == "request_start_failed")
    assert failure["state"] == "failed_to_start"
    assert failure["reason_code"] == "manager_start_failed"
    assert failure["exception_class"] == "WorkflowManagerError"


@pytest.mark.asyncio
async def test_manifest_matches_existing_live_worker_contract(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    tmp_path: Path,
) -> None:
    service, manager, workspace = service_fixture
    prompt = "東京ではなく日本の首都を一語で答えて"
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-manifest",
        workflow_yaml=_workflow_yaml(prompt),
        input_data={"value": 4},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    from codex_bridge.workflows.worker import load_run_request

    loaded_manifest, definition_text, input_data = load_run_request(run_dir)

    assert manifest == loaded_manifest
    assert manifest["workflow_id"] == accepted.workflow_id
    assert manifest["mode"] == "codex-job-live"
    assert manifest["control"]["codex_job_live"] is True
    assert set(manifest["control"]) == {
        "codex_job_live",
        "codex_bridge_port",
        "codex_job_max_polls",
        "codex_job_poll_interval_seconds",
    }
    assert manifest["control"]["codex_bridge_port"] == 18001
    assert manifest["definition_sha256"]
    assert manifest["input_sha256"]
    assert manifest["max_tasks"] == 10_000
    assert manifest["control"]["codex_job_max_polls"] == 600
    assert manifest["control"]["codex_job_poll_interval_seconds"] == 0.2
    assert definition_text.endswith("\n")
    assert input_data == {"value": 4}
    definition = json.loads(definition_text)
    assert definition["do"][0]["calculate"]["with"]["prompt"] == prompt

    reference_manager = FakeWorkerManager(tmp_path / "reference-state", workspace)
    await WorkflowService(reference_manager, codex_bridge_port=18001).start_workflow(
        client_request_id="phase5c-request-manifest-reference",
        workflow_yaml=_workflow_yaml(),
        input_data={"value": 4},
        workspace_root=str(workspace),
    )
    reference_manifest = json.loads(
        (reference_manager.start_calls[0][0] / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["definition_sha256"] != reference_manifest["definition_sha256"]


@pytest.mark.asyncio
async def test_profile_ten_manifest_round_trips_through_worker_loader(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="w6a-profile-ten-worker-restore",
        workflow_yaml=_two_job_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
        max_live_codex_jobs=10,
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))

    from codex_bridge.workflows.worker import load_run_request

    restored_manifest, definition_text, restored_input = load_run_request(run_dir)

    assert accepted.max_live_codex_jobs == 10
    assert restored_manifest == manifest
    assert manifest["control"]["max_live_codex_jobs"] == 10
    from codex_bridge.workflows.interpreter import parse_workflow_text

    assert (
        parse_workflow_text(definition_text)["do"]
        == parse_workflow_text(_two_job_workflow_yaml())["do"]
    )
    assert restored_input == {}


@pytest.mark.asyncio
async def test_status_and_result_use_read_only_sqlite_and_verify_saved_result(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-result",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (accepted.workflow_id,)
        )
    result_body = {
        "workflow_id": accepted.workflow_id,
        "result": {"final_text": "4"},
        "definition_sha256": manifest["definition_sha256"],
        "input_sha256": manifest["input_sha256"],
    }
    (run_dir / "result.json").write_text(json.dumps(result_body), encoding="utf-8")

    def writes_are_forbidden(*_args, **_kwargs):
        raise AssertionError("GET status/result must not write SQLite")

    monkeypatch.setattr("codex_bridge.workflows.service._connect_write", writes_are_forbidden)
    status = await service.get_workflow(accepted.workflow_id)
    saved = await service.get_result(accepted.workflow_id)
    listed = await service.list_workflows()

    assert status.status == "succeeded"
    assert status.terminal is True
    assert saved.result == result_body
    assert listed[0].workflow_id == accepted.workflow_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "inner_business_status",
        "identity_case",
        "expected_lifecycle_status",
        "expected_business_status",
        "expected_state",
    ),
    [
        ("BLOCKED", "valid", "succeeded", "BLOCKED", "failed"),
        ("READY_FOR_REVIEW", "valid", "succeeded", "READY_FOR_REVIEW", "completed"),
        ("BLOCKED", "missing_workflow_id", "unknown", None, "unknown"),
        ("BLOCKED", "mismatched_workflow_id", "unknown", None, "unknown"),
        ("BLOCKED", "mismatched_run_id", "succeeded", None, "completed"),
        ("BLOCKED", "missing_run_id_value", "succeeded", None, "completed"),
        ("UNRECOGNIZED_VALUE", "valid", "succeeded", None, "completed"),
    ],
)
async def test_combined_monitoring_uses_only_verified_inner_business_status(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    inner_business_status: str,
    identity_case: str,
    expected_lifecycle_status: str,
    expected_business_status: str | None,
    expected_state: str,
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id=f"issue283-{inner_business_status.lower()}-{identity_case}",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (accepted.workflow_id,)
        )
    result_envelope = {
        "workflow_id": accepted.workflow_id,
        "status": "succeeded",
        "result": {"business_status": inner_business_status},
        "definition_sha256": manifest["definition_sha256"],
        "input_sha256": manifest["input_sha256"],
    }
    if identity_case == "missing_workflow_id":
        result_envelope.pop("workflow_id")
    elif identity_case == "mismatched_workflow_id":
        result_envelope["workflow_id"] = "00000000-0000-0000-0000-000000000000"
    elif identity_case == "mismatched_run_id":
        result_envelope["run_id"] = "run-from-another-execution"
    elif identity_case == "missing_run_id_value":
        result_envelope["run_id"] = None
    (run_dir / "result.json").write_text(json.dumps(result_envelope), encoding="utf-8")

    snapshot, tasks = await service.get_workflow_monitoring_snapshot(accepted.workflow_id)
    status = await build_workflow_status(
        service,
        accepted.workflow_id,
        snapshot=snapshot,
        tasks=tasks,
    )
    codex_status = workflow_status_to_codex(status)

    assert snapshot.status == expected_lifecycle_status
    assert status["lifecycle_status"] == snapshot.status
    assert status["business_status"] == expected_business_status
    assert status["status"] == expected_state
    assert codex_status["state"] == expected_state
    assert codex_status["current_execution"]["state"] == expected_state


@pytest.mark.asyncio
async def test_workflow_summary_enrichment_is_nonblocking_bounded_and_fair(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    summaries = [
        WorkflowListSummary(
            workflow_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"summary-{index}")),
            run_id=f"run-{index:032x}",
            status="unknown",
            created_at=f"created-{index}",
            updated_at=f"ledger-{index}",
            ledger_identity=f"request-{index}",
        )
        for index in range(8)
    ]
    by_id = {summary.workflow_id: summary for summary in summaries}
    calls: list[str] = []
    monkeypatch.setattr(
        service_module,
        "_list_workflow_summaries",
        lambda _root, limit: summaries[:limit],
    )
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signatures",
        lambda _root, rows: {workflow_id: ("evidence-v1",) for workflow_id, _run_id in rows},
    )

    async def enrich(workflow_id: str) -> tuple[WorkflowSnapshot, dict[str, object]]:
        calls.append(workflow_id)
        row = by_id[workflow_id]
        snapshot = WorkflowSnapshot(
            workflow_id=workflow_id,
            run_id=row.run_id,
            status="succeeded",
            created_at=row.created_at,
            updated_at="detail-time",
            worker_state="completed",
            terminal=True,
            business_status="READY_FOR_REVIEW",
        )
        task_projection: dict[str, object] = {
            "nodes": [{"node_id": workflow_id, "status": "succeeded"}],
            "active_agents": [{"invocation_id": f"invoke-{workflow_id}"}],
            "recent_failures": [],
            "coverage": {"observed": 1, "total": 1},
        }
        now = time.monotonic()
        service._workflow_monitoring_cache[workflow_id] = (
            service_module._WorkflowMonitoringCacheEntry(
                run_id=row.run_id,
                updated_at=row.updated_at,
                ledger_identity=row.ledger_identity or "",
                evidence_signature=("evidence-v1",),
                expires_at=now + 1,
                summary_retry_after=0,
                snapshot=snapshot,
                tasks=task_projection,
            )
        )
        return snapshot, task_projection

    monkeypatch.setattr(service._workflow_summary_status_projection, "_inspect", enrich)

    with pytest.raises(WorkflowRequestError):
        await service.list_workflow_summaries(limit=51)

    first = await service.list_workflow_summaries(limit=8)
    assert all(row.status_verified is False for row in first)
    first_task = service._workflow_summary_status_projection.task
    assert first_task is not None
    await first_task
    assert calls == [row.workflow_id for row in summaries[:3]]

    second = await service.list_workflow_summaries(limit=8)
    assert [row.status_verified for row in second] == [
        True,
        True,
        True,
        False,
        False,
        False,
        False,
        False,
    ]
    second_task = service._workflow_summary_status_projection.task
    assert second_task is not None
    await second_task
    assert calls == [row.workflow_id for row in summaries[:6]]

    third = await service.list_workflow_summaries(limit=8)
    assert [row.status_verified for row in third] == [
        True,
        True,
        True,
        True,
        True,
        True,
        False,
        False,
    ]
    third_task = service._workflow_summary_status_projection.task
    assert third_task is not None
    await third_task
    assert calls == [row.workflow_id for row in summaries]

    fourth = await service.list_workflow_summaries(limit=8)
    assert all(row.status_verified for row in fourth)
    assert calls == [row.workflow_id for row in summaries]
    assert all(
        service._workflow_monitoring_cache[row.workflow_id].tasks["nodes"]
        == [{"node_id": row.workflow_id, "status": "succeeded"}]
        for row in summaries
    )
    assert all(row.status_version for row in fourth)


@pytest.mark.asyncio
async def test_workflow_summary_invalidates_on_ledger_or_evidence_change(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "summary-invalidation"))
    summary = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id="run-summary-invalidation",
        status="unknown",
        created_at="created",
        updated_at="ledger-v1",
        ledger_identity="request-v1",
    )
    signature = [
        ("evidence-v1",),
    ]
    monkeypatch.setattr(
        service_module,
        "_list_workflow_summaries",
        lambda _root, _limit: [summary],
    )
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signatures",
        lambda _root, rows: {candidate_id: signature[0] for candidate_id, _run_id in rows},
    )
    snapshot = WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id=summary.run_id,
        status="failed",
        created_at="created",
        updated_at="detail-time",
        worker_state="failed",
        terminal=True,
    )
    now = time.monotonic()
    service._workflow_monitoring_cache[workflow_id] = service_module._WorkflowMonitoringCacheEntry(
        run_id=summary.run_id,
        updated_at=summary.updated_at,
        ledger_identity=summary.ledger_identity or "",
        evidence_signature=signature[0],
        expires_at=now + 1,
        summary_retry_after=0,
        snapshot=snapshot,
        tasks={},
    )
    monkeypatch.setattr(service, "_run_directory", lambda _run_id: Path("unused"))

    current = await service.list_workflow_summaries(limit=1)
    assert current[0].status == "failed"
    assert current[0].status_verified is True
    first_version = current[0].status_version
    assert first_version is not None

    signature[0] = ("evidence-v2",)
    changed_evidence = await service.list_workflow_summaries(limit=1)
    assert changed_evidence[0].status == "unknown"
    assert changed_evidence[0].status_verified is False
    assert changed_evidence[0].status_version != first_version
    evidence_version = changed_evidence[0].status_version
    task = service._workflow_summary_status_projection.task
    if task is not None:
        await task
    summary = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id="run-summary-invalidation",
        status="unknown",
        created_at="created",
        updated_at="ledger-v2",
        ledger_identity="request-v2",
    )
    changed_ledger = await service.list_workflow_summaries(limit=1)
    assert changed_ledger[0].status == "unknown"
    assert changed_ledger[0].status_verified is False
    assert changed_ledger[0].status_version != evidence_version
    task = service._workflow_summary_status_projection.task
    if task is not None:
        await task


@pytest.mark.asyncio
async def test_workflow_summary_keeps_unknown_unverified_without_reinspection(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "summary-unknown"))
    summary = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id="run-summary-unknown",
        status="unknown",
        created_at="created",
        updated_at="ledger-v1",
        ledger_identity="request-v1",
    )
    calls: list[str] = []
    monkeypatch.setattr(
        service_module,
        "_list_workflow_summaries",
        lambda _root, _limit: [summary],
    )
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signatures",
        lambda _root, rows: {candidate_id: ("evidence-v1",) for candidate_id, _run_id in rows},
    )

    async def inspect_unknown(candidate_id: str) -> tuple[WorkflowSnapshot, dict[str, object]]:
        calls.append(candidate_id)
        snapshot = WorkflowSnapshot(
            workflow_id=candidate_id,
            run_id=summary.run_id,
            status="unknown",
            created_at="created",
            updated_at="detail-time",
            worker_state="unknown",
            terminal=False,
        )
        now = time.monotonic()
        service._workflow_monitoring_cache[candidate_id] = (
            service_module._WorkflowMonitoringCacheEntry(
                run_id=summary.run_id,
                updated_at=summary.updated_at,
                ledger_identity=summary.ledger_identity or "",
                evidence_signature=("evidence-v1",),
                expires_at=now + 1,
                summary_retry_after=now + 10,
                snapshot=snapshot,
                tasks={},
            )
        )
        return snapshot, {}

    monkeypatch.setattr(
        service._workflow_summary_status_projection,
        "_inspect",
        inspect_unknown,
    )
    initial = await service.list_workflow_summaries(limit=1)
    assert initial[0].status_verified is False
    assert initial[0].status == "unknown"
    task = service._workflow_summary_status_projection.task
    assert task is not None
    await task

    repeated = await service.list_workflow_summaries(limit=1)
    assert repeated[0].status_verified is False
    assert repeated[0].status_version == initial[0].status_version
    assert calls == [workflow_id]


@pytest.mark.asyncio
async def test_summary_negative_cache_preserves_matching_monitoring_tasks(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "summary-cache-task-preservation"))
    row = service_module._RequestRow(
        client_request_id="summary-cache-task-preservation",
        workflow_id=workflow_id,
        run_id="run-summary-cache-task-preservation",
        request_digest="request-cache-generation",
        state="completed",
        created_at="created",
        updated_at="ledger-generation",
    )
    signature = ("evidence-generation",)
    monkeypatch.setattr(service_module, "_find_workflow", lambda _root, _id: row)
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signature",
        lambda _root, _run_id: signature,
    )
    monkeypatch.setattr(service, "_run_directory", lambda _run_id: Path("unused"))
    monkeypatch.setattr(
        service_module,
        "_workflow_monitoring_evidence_signature",
        lambda _run_directory: signature,
    )
    snapshot = WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id=row.run_id,
        status="failed",
        created_at=row.created_at,
        updated_at="monitoring-time",
        worker_state="failed",
        terminal=True,
    )
    tasks: dict[str, object] = {
        "nodes": [{"node_id": "agent-1", "status": "failed"}],
        "active_agents": [{"invocation_id": "invoke-1", "node_id": "agent-1"}],
        "recent_failures": [{"node_id": "agent-1", "error_code": "OUTPUT_INVALID"}],
        "coverage": {"observed": 1, "total": 1},
    }
    now = time.monotonic()
    service._workflow_monitoring_cache[workflow_id] = service_module._WorkflowMonitoringCacheEntry(
        run_id=row.run_id,
        updated_at=row.updated_at,
        ledger_identity=row.request_digest,
        evidence_signature=signature,
        expires_at=now + 1,
        summary_retry_after=0,
        snapshot=snapshot,
        tasks=tasks,
    )
    candidate = service_module._WorkflowSummaryCandidate(
        workflow_id=workflow_id,
        run_id=row.run_id,
        updated_at=row.updated_at,
        ledger_identity=row.request_digest,
        evidence_signature=signature,
    )
    unverified_snapshot = WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id=row.run_id,
        status="unknown",
        created_at=row.created_at,
        updated_at="summary-time",
        worker_state="unknown",
        terminal=False,
    )

    await service._cache_unverified_summary_candidate(candidate, unverified_snapshot)
    projected_snapshot, projected_tasks = await service.get_workflow_monitoring_snapshot(
        workflow_id
    )

    assert projected_snapshot is snapshot
    assert projected_snapshot.status == "failed"
    assert projected_tasks == tasks
    assert service._workflow_monitoring_cache[workflow_id].tasks == tasks


@pytest.mark.asyncio
async def test_summary_does_not_cache_enrichment_after_evidence_changes(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "summary-evidence-race"))
    row = service_module._RequestRow(
        client_request_id="summary-evidence-race",
        workflow_id=workflow_id,
        run_id="run-summary-evidence-race",
        request_digest="request-evidence-race",
        state="completed",
        created_at="created",
        updated_at="ledger-generation",
    )
    summary = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id=row.run_id,
        status="unknown",
        created_at=row.created_at,
        updated_at=row.updated_at,
        ledger_identity=row.request_digest,
    )
    signature = [("evidence-v1",)]
    inspect_calls: list[str] = []
    monkeypatch.setattr(service_module, "_find_workflow", lambda _root, _id: row)
    monkeypatch.setattr(
        service_module,
        "_list_workflow_summaries",
        lambda _root, _limit: [summary],
    )
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signature",
        lambda _root, _run_id: signature[0],
    )

    async def inspect_with_generation_change(
        candidate_id: str,
    ) -> tuple[WorkflowSnapshot, dict[str, object]]:
        inspect_calls.append(candidate_id)
        signature[0] = ("evidence-v2",)
        return (
            WorkflowSnapshot(
                workflow_id=candidate_id,
                run_id=row.run_id,
                status="unknown",
                created_at=row.created_at,
                updated_at="monitoring-time",
                worker_state="unknown",
                terminal=False,
            ),
            {},
        )

    monkeypatch.setattr(
        service._workflow_summary_status_projection,
        "_inspect",
        inspect_with_generation_change,
    )

    first = await service.list_workflow_summaries(limit=1)
    first_task = service._workflow_summary_status_projection.task
    assert first_task is not None
    await first_task
    assert first[0].status_verified is False
    assert workflow_id not in service._workflow_monitoring_cache

    second = await service.list_workflow_summaries(limit=1)
    second_task = service._workflow_summary_status_projection.task
    assert second_task is not None
    await second_task
    assert second[0].status_verified is False
    assert inspect_calls == [workflow_id, workflow_id]
    entry = service._workflow_monitoring_cache[workflow_id]
    assert entry.evidence_signature == ("evidence-v2",)
    assert entry.snapshot.status == "unknown"


@pytest.mark.asyncio
async def test_workflow_summary_caches_unknown_after_inspection_exception(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "summary-inspection-exception"))
    row = service_module._RequestRow(
        client_request_id="summary-inspection-exception",
        workflow_id=workflow_id,
        run_id="run-summary-inspection-exception",
        request_digest="request-exception-generation",
        state="completed",
        created_at="created",
        updated_at="ledger-generation",
    )
    summary = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id=row.run_id,
        status="unknown",
        created_at=row.created_at,
        updated_at=row.updated_at,
        ledger_identity=row.request_digest,
    )
    signature = ("evidence-generation",)
    calls: list[str] = []
    monkeypatch.setattr(service_module, "_find_workflow", lambda _root, _id: row)
    monkeypatch.setattr(
        service_module,
        "_list_workflow_summaries",
        lambda _root, _limit: [summary],
    )
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signature",
        lambda _root, _run_id: signature,
    )

    async def inspect_unavailable(candidate_id: str) -> tuple[WorkflowSnapshot, dict[str, object]]:
        calls.append(candidate_id)
        raise OSError("inspection unavailable")

    monkeypatch.setattr(
        service._workflow_summary_status_projection,
        "_inspect",
        inspect_unavailable,
    )

    first = await service.list_workflow_summaries(limit=1)
    first_task = service._workflow_summary_status_projection.task
    assert first_task is not None
    await first_task
    entry = service._workflow_monitoring_cache[workflow_id]
    assert first[0].status_verified is False
    assert entry.evidence_signature == signature
    assert entry.snapshot.status == "unknown"
    assert entry.summary_retry_after > time.monotonic()

    repeated = await service.list_workflow_summaries(limit=1)
    assert repeated[0].status_verified is False
    assert service._workflow_summary_status_projection.task is None
    assert calls == [workflow_id]


@pytest.mark.asyncio
async def test_workflow_summary_rechecks_ledger_after_evidence_signature_read(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "summary-ledger-race"))
    first = WorkflowListSummary(
        workflow_id=workflow_id,
        run_id="run-ledger-race",
        status="unknown",
        created_at="created",
        updated_at="ledger-v1",
        ledger_identity="request-v1",
    )
    changed = service_module.replace(first, updated_at="ledger-v2", ledger_identity="request-v2")
    rows = iter(([first], [changed]))
    monkeypatch.setattr(
        service_module,
        "_list_workflow_summaries",
        lambda _root, _limit: next(rows),
    )
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signatures",
        lambda _root, signatures: {
            candidate_id: ("evidence-v1",) for candidate_id, _run_id in signatures
        },
    )
    snapshot = WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id=first.run_id,
        status="failed",
        created_at="created",
        updated_at="detail-time",
        worker_state="failed",
        terminal=True,
    )
    now = time.monotonic()
    service._workflow_monitoring_cache[workflow_id] = service_module._WorkflowMonitoringCacheEntry(
        run_id=first.run_id,
        updated_at=first.updated_at,
        ledger_identity=first.ledger_identity or "",
        evidence_signature=("evidence-v1",),
        expires_at=now + 1,
        summary_retry_after=0,
        snapshot=snapshot,
        tasks={},
    )

    result = await service.list_workflow_summaries(limit=1)
    assert result[0].updated_at == "ledger-v2"
    assert result[0].status == "unknown"
    assert result[0].status_verified is False
    assert result[0].status_version is None
    task = service._workflow_summary_status_projection.task
    if task is not None:
        await task


@pytest.mark.asyncio
async def test_workflow_detail_and_summary_share_only_same_ledger_evidence_version(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import service as service_module

    service, _manager, _workspace = service_fixture
    workflow_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "detail-status-version"))
    row = service_module._RequestRow(
        client_request_id="detail-status-version",
        workflow_id=workflow_id,
        run_id="run-detail-status-version",
        request_digest="request-digest-v1",
        state="completed",
        created_at="created",
        updated_at="ledger-v1",
    )
    signature = ("evidence-v1",)
    stable_snapshot = WorkflowSnapshot(
        workflow_id=workflow_id,
        run_id=row.run_id,
        status="failed",
        created_at="created",
        updated_at="detail-time-differs-from-ledger",
        worker_state="failed",
        terminal=True,
    )
    monkeypatch.setattr(service_module, "_find_workflow", lambda _root, _id: row)
    monkeypatch.setattr(
        service_module,
        "_workflow_summary_evidence_signature",
        lambda _root, _run_id: signature,
    )
    monkeypatch.setattr(service_module, "_snapshot", lambda *_args, **_kwargs: stable_snapshot)

    detail = await service.get_workflow_detail_snapshot(workflow_id)
    expected_version = service_module._workflow_status_version(
        row.workflow_id,
        row.run_id,
        row.updated_at,
        row.request_digest,
        signature,
    )
    assert detail.updated_at == "detail-time-differs-from-ledger"
    assert detail.status_version == expected_version

    newer_row = service_module.replace(row, updated_at="ledger-v2")
    row_reads = iter((row, newer_row))
    monkeypatch.setattr(service_module, "_find_workflow", lambda _root, _id: next(row_reads))
    stale = await service.get_workflow_detail_snapshot(workflow_id)
    assert stale.status_version is None


@pytest.mark.asyncio
async def test_success_projects_running_until_worker_entry_completes(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-success-transition",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (accepted.workflow_id,)
        )

    before_result = await service.get_workflow(accepted.workflow_id)
    assert before_result.status == "running"

    result_body = {
        "workflow_id": accepted.workflow_id,
        "result": {"final_text": "4"},
        "definition_sha256": manifest["definition_sha256"],
        "input_sha256": manifest["input_sha256"],
    }
    (run_dir / "result.json").write_text(json.dumps(result_body), encoding="utf-8")
    after_result = await service.get_workflow(accepted.workflow_id)
    assert after_result.status == "running"

    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    completed = await service.get_workflow(accepted.workflow_id)

    assert completed.status == "succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("worker_state", "dbos_status", "job_state", "expected", "expected_verified"),
    [
        ("running", "SUCCESS", "FAILED", "failed", False),
        ("running", "ERROR", None, "failed", False),
        ("not_started", "SUCCESS", "FAILED", "failed", False),
        ("not_started", "ERROR", None, "failed", False),
        ("failed", "SUCCESS", None, "failed_to_start", False),
        ("failed", "FAILED", None, "failed", True),
        ("completed", "FAILED", None, "failed", True),
    ],
    ids=[
        "failed_job_running_worker",
        "dbos_error_running_worker",
        "failed_job_without_worker_exit",
        "dbos_error_without_worker_exit",
        "failed_to_start",
        "persisted_worker_failure",
        "completed_worker_failure",
    ],
)
async def test_explicit_failure_states_are_not_overridden_by_saved_result(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    worker_state: str,
    dbos_status: str,
    job_state: str | None,
    expected: str,
    expected_verified: bool,
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-failed-job",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, ?)", (accepted.workflow_id, dbos_status)
        )
    if job_state is not None:
        with sqlite3.connect(run_dir / "codex_jobs.sqlite") as connection:
            connection.execute(
                "CREATE TABLE jobs (job_id TEXT, workflow_id TEXT, state TEXT, "
                "thread_id TEXT, turn_id TEXT)"
            )
            connection.execute(
                "INSERT INTO jobs VALUES ('job-1', ?, ?, NULL, NULL)",
                (accepted.workflow_id, job_state),
            )
    if worker_state in {"failed", "completed"}:
        (run_dir / "worker-entry-status.json").write_text(
            json.dumps(
                {
                    "state": worker_state,
                    "exit_code": 1 if worker_state == "failed" else 0,
                    "error_code": "worker_failed" if worker_state == "failed" else None,
                }
            ),
            encoding="utf-8",
        )
    elif worker_state == "not_started":
        (run_dir / "worker-entry-status.json").unlink()
    (run_dir / "result.json").write_text(
        json.dumps(
            {
                "workflow_id": accepted.workflow_id,
                "result": {"final_text": "4"},
                "definition_sha256": manifest["definition_sha256"],
                "input_sha256": manifest["input_sha256"],
            }
        ),
        encoding="utf-8",
    )

    snapshot = await service.get_workflow(accepted.workflow_id)
    lifecycle = await build_workflow_lifecycle_status(
        service,
        accepted.workflow_id,
        snapshot=snapshot,
    )
    observation = workflow_status_to_codex(lifecycle)

    assert snapshot.status == expected
    assert observation["terminal_verified"] is expected_verified
    assert observation["current_execution"]["evidence"] == "persisted"


@pytest.mark.asyncio
async def test_maybe_sent_and_tampered_snapshot_require_reconciliation(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-maybe-sent",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    jobs_database = run_dir / "codex_jobs.sqlite"
    connection = sqlite3.connect(jobs_database)
    try:
        connection.execute(
            "CREATE TABLE jobs (job_id TEXT, workflow_id TEXT, state TEXT, "
            "thread_id TEXT, turn_id TEXT)"
        )
        connection.execute(
            "INSERT INTO jobs VALUES ('job-1', ?, 'MAYBE_SENT', NULL, NULL)",
            (accepted.workflow_id,),
        )
        connection.commit()
    finally:
        connection.close()

    maybe_sent = await service.get_workflow(accepted.workflow_id)
    assert maybe_sent.status == "needs_reconciliation"
    assert maybe_sent.terminal is False

    jobs_database.unlink()
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["workflow_id"] = str(uuid.uuid4())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    tampered = await service.get_workflow(accepted.workflow_id)

    assert tampered.status == "needs_reconciliation"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_payload",
    [None, "{"],
    ids=["missing", "corrupt"],
)
async def test_completed_worker_without_valid_result_is_not_reported_as_success(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    result_payload: str | None,
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-missing-result",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (accepted.workflow_id,)
        )
    if result_payload is not None:
        (run_dir / "result.json").write_text(result_payload, encoding="utf-8")

    status = await service.get_workflow(accepted.workflow_id)
    result = await service.get_result(accepted.workflow_id)

    assert status.status == "unknown"
    assert result.workflow.status == "unknown"
    assert result.result is None


def test_interrupted_atomic_result_write_preserves_existing_result(tmp_path: Path) -> None:
    from codex_bridge.workflows.worker import _write_json

    result_path = tmp_path / "result.json"
    saved_result = '{"result":{"final_text":"saved"}}\n'
    result_path.write_text(saved_result, encoding="utf-8")

    with pytest.raises(TypeError):
        _write_json(
            result_path,
            {"first": "partial write", "unserializable": object()},
        )

    assert result_path.read_text(encoding="utf-8") == saved_result
    assert result_path.with_suffix(".json.tmp").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", ["codex_job", "dbos"])
async def test_run_local_ledgers_from_another_workflow_require_reconciliation(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
    ledger: str,
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-cross-mix",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    other_workflow_id = str(uuid.uuid4())
    database_name = "codex_jobs.sqlite" if ledger == "codex_job" else "dbos.sqlite"
    connection = sqlite3.connect(run_dir / database_name)
    try:
        if ledger == "codex_job":
            connection.execute(
                "CREATE TABLE jobs (job_id TEXT, workflow_id TEXT, state TEXT, "
                "thread_id TEXT, turn_id TEXT)"
            )
            connection.execute(
                "INSERT INTO jobs VALUES ('job-other', ?, 'SUCCEEDED', NULL, NULL)",
                (other_workflow_id,),
            )
        else:
            connection.execute(
                "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, "
                "status TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (other_workflow_id,)
            )
        connection.commit()
    finally:
        connection.close()

    status = await service.get_workflow(accepted.workflow_id)

    assert status.status == "needs_reconciliation"


@pytest.mark.asyncio
async def test_oversized_result_is_unknown_and_not_returned(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    accepted = await service.start_workflow(
        client_request_id="phase5c-request-large-result",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspace),
    )
    run_dir = manager.start_calls[0][0]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    (run_dir / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    with sqlite3.connect(run_dir / "dbos.sqlite") as connection:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (accepted.workflow_id,)
        )
    result_body = {
        "workflow_id": accepted.workflow_id,
        "result": "x" * (64 * 1024),
        "definition_sha256": manifest["definition_sha256"],
        "input_sha256": manifest["input_sha256"],
    }
    (run_dir / "result.json").write_text(json.dumps(result_body), encoding="utf-8")

    result = await service.get_result(accepted.workflow_id)

    assert result.workflow.status == "unknown"
    assert result.result is None


@pytest.mark.asyncio
async def test_list_is_newest_first_and_bounded_and_terminal_runs_release_slot(
    service_fixture: tuple[WorkflowService, FakeWorkerManager, Path],
) -> None:
    service, manager, workspace = service_fixture
    workspaces = [workspace]
    for index in range(2, 7):
        next_workspace = workspace.parent / f"workspace-{index}"
        next_workspace.mkdir()
        workspaces.append(next_workspace)
    manager.allowed_roots = (str(workspace.parent),)
    first = await service.start_workflow(
        client_request_id="phase5c-request-list-first",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspaces[0]),
    )
    first_run = manager.start_calls[0][0]
    manifest = json.loads((first_run / "manifest.json").read_text(encoding="utf-8"))
    (first_run / "worker-entry-status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "error_code": None}),
        encoding="utf-8",
    )
    connection = sqlite3.connect(first_run / "dbos.sqlite")
    try:
        connection.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (first.workflow_id,)
        )
        connection.commit()
    finally:
        connection.close()
    (first_run / "result.json").write_text(
        json.dumps(
            {
                "workflow_id": first.workflow_id,
                "result": {"final_text": "4"},
                "definition_sha256": manifest["definition_sha256"],
                "input_sha256": manifest["input_sha256"],
            }
        ),
        encoding="utf-8",
    )

    active = [first]
    for index, next_workspace in enumerate(workspaces[1:5], start=2):
        active.append(
            await service.start_workflow(
                client_request_id=f"w6a-terminal-release-fill-{index}",
                workflow_yaml=_workflow_yaml(),
                input_data={},
                workspace_root=str(next_workspace),
            )
        )
    released_slot = await service.start_workflow(
        client_request_id="w6a-terminal-release-next",
        workflow_yaml=_workflow_yaml(),
        input_data={},
        workspace_root=str(workspaces[5]),
    )
    newest = await service.list_workflows(limit=1)
    all_workflows = await service.list_workflows(limit=100)

    assert len(manager.start_calls) == 6
    assert len(newest) == 1
    assert newest[0].workflow_id == released_slot.workflow_id
    assert {record.workflow_id for record in all_workflows} == {
        run.workflow_id for run in (*active, released_slot)
    }
    with pytest.raises(WorkflowRequestError):
        await service.list_workflows(limit=101)
