from __future__ import annotations

import asyncio
import json
import math
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from codex_bridge.observability import (
    ObservabilityLogger,
    WorkflowUiObservabilityMiddleware,
    run_workflow_ui_server_worker_stage,
)


def _scope(path: str, request_id: str) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": b"private=query-value",
        "headers": [(b"x-codexbridge-request-id", request_id.encode("ascii"))],
    }


async def _receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: dict[str, Any]) -> None:
    return None


async def _read_records(path: Path) -> list[dict[str, Any]]:
    for _ in range(100):
        if path.exists():
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            if any(record.get("event") == "workflow.ui.server.stage" for record in records):
                return records
        await asyncio.sleep(0.01)
    return []


def test_workflow_ui_stage_logger_accepts_only_fixed_safe_fields(tmp_path: Path) -> None:
    log_path = tmp_path / "workflow-stage-safe.jsonl"
    observer = ObservabilityLogger(log_path)
    request_id = "a" * 32
    route = "/ui-api/control/workflows-summary"

    observer.workflow_ui_server_stage(
        request_id=request_id,
        route_template=route,
        stage="history.ledger_read_initial",
        executor_wait_ms=1.25,
        worker_elapsed_ms=2.5,
        stage_elapsed_ms=3.75,
    )
    observer.workflow_ui_server_stage(
        request_id=request_id,
        route_template=route,
        stage="private-query-value",
        executor_wait_ms=0,
        worker_elapsed_ms=0,
    )
    observer.workflow_ui_server_stage(
        request_id=request_id,
        route_template="/ui-api/control/workflows/private-path",
        stage="history.ledger_read_initial",
        executor_wait_ms=0,
        worker_elapsed_ms=0,
    )
    observer.workflow_ui_server_stage(
        request_id=request_id,
        route_template=route,
        stage="history.ledger_read_initial",
        executor_wait_ms=math.nan,
        worker_elapsed_ms=0,
    )

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert records == [
        {
            "timestamp": records[0]["timestamp"],
            "event": "workflow.ui.server.stage",
            "pid": records[0]["pid"],
            "request_id": request_id,
            "route_template": route,
            "stage": "history.ledger_read_initial",
            "executor_wait_ms": 1.25,
            "worker_elapsed_ms": 2.5,
            "stage_elapsed_ms": 3.75,
        }
    ]
    assert "private-query-value" not in log_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_workflow_ui_worker_stage_separates_executor_wait(
    tmp_path: Path, monkeypatch
) -> None:
    log_path = tmp_path / "workflow-stage-queue.jsonl"
    observer = ObservabilityLogger(log_path)
    request_id = "b" * 32
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    blocker_started = Event()
    release_blocker = Event()

    def block_executor() -> None:
        blocker_started.set()
        release_blocker.wait(timeout=2)

    async def one_worker_to_thread(function: Any, /, *args: Any, **kwargs: Any) -> Any:
        return await loop.run_in_executor(executor, partial(function, *args, **kwargs))

    async def downstream(_scope: dict[str, Any], _receive: Any, send: Any) -> None:
        await run_workflow_ui_server_worker_stage("history.ledger_read_initial", lambda: 7)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"7"})

    blocker = loop.run_in_executor(executor, block_executor)
    monkeypatch.setattr(asyncio, "to_thread", one_worker_to_thread)
    middleware = WorkflowUiObservabilityMiddleware(downstream, observer=observer)
    try:
        for _ in range(100):
            if blocker_started.is_set():
                break
            await asyncio.sleep(0.005)
        assert blocker_started.is_set()

        request = asyncio.create_task(
            middleware(_scope("/ui-api/control/workflows-summary", request_id), _receive, _send)
        )
        await asyncio.sleep(0.04)
        release_blocker.set()
        await blocker
        await request
    finally:
        release_blocker.set()
        await blocker
        executor.shutdown(wait=True)

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    stage = next(record for record in records if record.get("event") == "workflow.ui.server.stage")
    assert stage["request_id"] == request_id
    assert stage["stage"] == "history.ledger_read_initial"
    assert stage["executor_wait_ms"] >= 30
    assert stage["worker_elapsed_ms"] >= 0
    assert stage["stage_elapsed_ms"] >= stage["executor_wait_ms"]


@pytest.mark.asyncio
async def test_workflow_ui_worker_exception_and_client_cancel_are_recorded_safely(
    tmp_path: Path,
) -> None:
    exception_path = tmp_path / "workflow-stage-exception.jsonl"
    exception_observer = ObservabilityLogger(exception_path)
    exception_id = "c" * 32

    def fail() -> None:
        raise RuntimeError("private-exception-payload")

    async def failing_downstream(_scope: dict[str, Any], _receive: Any, send: Any) -> None:
        try:
            await run_workflow_ui_server_worker_stage("definition.revision_read", fail)
        except RuntimeError:
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"internal_error"})

    await WorkflowUiObservabilityMiddleware(failing_downstream, observer=exception_observer)(
        _scope(
            "/ui-api/control/workflow-definitions/private-definition-id",
            exception_id,
        ),
        _receive,
        _send,
    )
    exception_records = [
        json.loads(line) for line in exception_path.read_text(encoding="utf-8").splitlines()
    ]
    failed_stage = next(
        record for record in exception_records if record.get("event") == "workflow.ui.server.stage"
    )
    assert failed_stage["request_id"] == exception_id
    assert failed_stage["stage"] == "definition.revision_read"
    assert failed_stage["error_kind"] == "worker_error"
    assert "private-definition-id" not in exception_path.read_text(encoding="utf-8")
    assert "private-exception-payload" not in exception_path.read_text(encoding="utf-8")

    cancel_path = tmp_path / "workflow-stage-cancel.jsonl"
    cancel_observer = ObservabilityLogger(cancel_path)
    cancel_id = "f" * 32
    worker_started = Event()
    release_worker = Event()

    def slow_worker() -> str:
        worker_started.set()
        release_worker.wait(timeout=2)
        return "completed"

    async def slow_downstream(_scope: dict[str, Any], _receive: Any, send: Any) -> None:
        await run_workflow_ui_server_worker_stage("history.ledger_read_initial", slow_worker)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"completed"})

    middleware = WorkflowUiObservabilityMiddleware(slow_downstream, observer=cancel_observer)
    request = asyncio.create_task(
        middleware(_scope("/ui-api/control/workflows-summary", cancel_id), _receive, _send)
    )
    try:
        for _ in range(100):
            if worker_started.is_set():
                break
            await asyncio.sleep(0.005)
        assert worker_started.is_set()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        release_worker.set()

    cancel_records = await _read_records(cancel_path)
    server_cancel = next(
        record for record in cancel_records if record.get("event") == "workflow.ui.server.request"
    )
    late_stage = next(
        record for record in cancel_records if record.get("event") == "workflow.ui.server.stage"
    )
    assert server_cancel["request_id"] == cancel_id
    assert server_cancel["error_kind"] == "cancelled"
    assert late_stage["request_id"] == cancel_id
    assert late_stage["stage"] == "history.ledger_read_initial"
    assert "private-query-value" not in cancel_path.read_text(encoding="utf-8")
