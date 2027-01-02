from __future__ import annotations

import json
import re
from typing import Any

import pytest
from PySide6.QtNetwork import QNetworkReply
from PySide6.QtWidgets import QApplication

from codex_bridge.console.api_client import ApiClient


class Signal:
    def __init__(self) -> None:
        self._slots: list[Any] = []

    def connect(self, slot: Any) -> None:
        self._slots.append(slot)

    def emit(self, *args: Any) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class FakeReply:
    def __init__(self, body: bytes = b"", status: int = 200, error: int = 0) -> None:
        self.finished = Signal()
        self.readyRead = Signal()
        self._body = body
        self._status = status
        self._error = error
        self.aborted = False
        self.deleted = False

    def read(self, size: int) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def readAll(self) -> bytes:
        return self.read(len(self._body))

    def attribute(self, _attribute: object) -> int:
        return self._status

    def error(self) -> int:
        return self._error

    def abort(self) -> None:
        self.aborted = True

    def deleteLater(self) -> None:
        self.deleted = True


class FakeManager:
    def __init__(self, replies: list[FakeReply]) -> None:
        self.replies = replies
        self.requests: list[Any] = []
        self.post_bodies: list[bytes] = []
        self.put_bodies: list[bytes] = []
        self.custom_requests: list[tuple[Any, bytes, bytes]] = []

    def get(self, request: Any) -> FakeReply:
        self.requests.append(request)
        return self.replies.pop(0)

    def post(self, request: Any, body: bytes) -> FakeReply:
        self.requests.append(request)
        self.post_bodies.append(body)
        return self.replies.pop(0)

    def put(self, request: Any, body: bytes) -> FakeReply:
        self.requests.append(request)
        self.put_bodies.append(body)
        return self.replies.pop(0)

    def sendCustomRequest(self, request: Any, method: bytes, body: bytes) -> FakeReply:
        self.requests.append(request)
        self.custom_requests.append((request, method, body))
        return self.replies.pop(0)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, b'{"error":"forbidden"}', "forbidden"),
        (404, b'{"error":"workflow_not_found"}', "workflow_not_found"),
        (409, b'{"error":"workflow_needs_reconciliation"}', "workflow_needs_reconciliation"),
        (503, b'{"error":"workflow_service_unavailable"}', "workflow_service_unavailable"),
        (500, b"raw secret response", "http_error"),
    ],
)
def test_workflow_client_reports_http_status_and_safe_error_code(
    status: int, body: bytes, expected: str
) -> None:
    _app()
    reply = FakeReply(body, status)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflows("safe-token", key="list")
    reply.finished.emit()

    assert failures == [("list", status, expected)]
    assert reply.deleted
    assert "safe-token" not in repr(failures)
    assert b"raw secret" not in repr(failures).encode()


@pytest.mark.parametrize(
    ("status", "body", "network_error", "expected"),
    [
        (
            403,
            b'{"error":"forbidden"}',
            QNetworkReply.NetworkError.ContentAccessDenied.value,
            "forbidden",
        ),
        (
            404,
            b'{"error":"workflow_not_found"}',
            QNetworkReply.NetworkError.ContentNotFoundError.value,
            "workflow_not_found",
        ),
        (
            500,
            b'{"error":"internal_error"}',
            QNetworkReply.NetworkError.InternalServerError.value,
            "internal_error",
        ),
    ],
)
def test_workflow_summary_preserves_qt_http_errors(
    status: int, body: bytes, network_error: int, expected: str
) -> None:
    _app()
    reply = FakeReply(body, status, network_error)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflows("safe-token", key="list")
    reply.finished.emit()

    assert failures == [("list", status, expected)]


def test_workflow_summary_keeps_qt_timeout_as_timeout() -> None:
    _app()
    reply = FakeReply(b"", 0, QNetworkReply.NetworkError.TimeoutError.value)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflows("safe-token", key="list")
    reply.finished.emit()

    assert failures == [("list", 0, "timeout")]


def test_workflow_client_gets_exact_layout_revision_zero() -> None:
    _app()
    reply = FakeReply(b'{"layout_revision":0}', 200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.get_control_workflow_definition_layout_revision(
        "00000000-0000-4000-8000-000000000011",
        2,
        0,
        "safe-token",
        key="layout",
    )
    assert manager.requests[0].url().path() == (
        "/ui-api/control/workflow-definitions/00000000-0000-4000-8000-000000000011/"
        "revisions/2/layouts/0"
    )
    reply.finished.emit()
    assert successes and successes[0][0] == "layout"


@pytest.mark.parametrize("layout_revision", [-1, True])
def test_workflow_client_rejects_invalid_exact_layout_revision(layout_revision: object) -> None:
    _app()
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert not client.get_control_workflow_definition_layout_revision(
        "00000000-0000-4000-8000-000000000011",
        2,
        layout_revision,  # type: ignore[arg-type]
        "safe-token",
        key="layout-invalid",
    )
    assert failures == [("layout-invalid", 0, "invalid_request")]


def test_workflow_client_logs_safe_correlatable_request_outcomes(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    _app()
    detail_reply = FakeReply(b'{"workflow_id":"safe"}', 200)
    timeout_reply = FakeReply(b"", 0, QNetworkReply.NetworkError.TimeoutError.value)
    error_reply = FakeReply(b'{"error":"private_error_payload"}', 500)
    start_reply = FakeReply(b'{"workflow_id":"safe"}', 202)
    manager = FakeManager([detail_reply, timeout_reply, error_reply, start_reply])
    log_path = tmp_path / "console-observability.jsonl"
    client = ApiClient(
        "http://127.0.0.1:8001",
        manager=manager,
        observer=ObservabilityLogger(log_path),
    )

    assert client.get_control_workflow_detail(
        "private-path-value", "private-token-value", key="detail"
    )
    detail_reply.finished.emit()
    assert client.get_control_workflows("private-token-value", key="timeout")
    timeout_reply.finished.emit()
    assert client.get_control_workflow_definitions(
        "private-token-value", key="definitions", project_id="private-query-value"
    )
    error_reply.finished.emit()
    assert client.post_control_workflow(
        "private-token-value",
        {"workflow_yaml": "private-payload-value"},
        key="start",
    )
    start_reply.finished.emit()

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    completed = [record for record in records if record["event"] == "workflow.ui.client.request"]
    started = [
        record for record in records if record["event"] == "workflow.ui.client.request.start"
    ]
    assert len(completed) == 4
    assert len(started) == 1
    expected = [
        ("/ui-api/control/workflows/{workflow_id}", 200, None),
        ("/ui-api/control/workflows-summary", 0, "timeout"),
        ("/ui-api/control/workflow-definitions-summary", 500, "http_error"),
        ("/ui-api/control/workflows", 202, None),
    ]
    for request, record, (route_template, status, error_kind) in zip(
        manager.requests, completed, expected, strict=True
    ):
        request_id = bytes(request.rawHeader("X-CodexBridge-Request-ID")).decode("ascii")
        assert re.fullmatch(r"[0-9a-f]{32}", request_id)
        assert record["event"] == "workflow.ui.client.request"
        assert record["request_id"] == request_id
        assert record["route_template"] == route_template
        assert record["method"] in {"GET", "POST"}
        assert record["status"] == status
        assert record["elapsed_ms"] >= 0
        assert record.get("error_kind") == error_kind

    definition_request_id = bytes(manager.requests[2].rawHeader("X-CodexBridge-Request-ID")).decode(
        "ascii"
    )
    assert started[0]["request_id"] == definition_request_id
    assert started[0]["route_template"] == "/ui-api/control/workflow-definitions-summary"

    log_text = log_path.read_text(encoding="utf-8")
    for secret in (
        "private-path-value",
        "private-token-value",
        "private-query-value",
        "private-payload-value",
        "private_error_payload",
    ):
        assert secret not in log_text


def test_workflow_client_authenticates_and_accepts_only_expected_success_status() -> None:
    _app()
    reply = FakeReply(b'{"workflows":[],"limit":50,"truncated":false}', 200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.get_control_workflows("safe-token", key="list")
    request = manager.requests[0]
    assert request.url().toString() == (
        "http://127.0.0.1:8001/ui-api/control/workflows-summary?limit=50"
    )
    assert bytes(request.rawHeader("Authorization")) == b"Bearer safe-token"
    assert bytes(request.rawHeader("Accept")) == b"application/json"
    assert reply.error() == QNetworkReply.NetworkError.NoError.value
    reply.finished.emit()

    assert successes == [("list", 200, {"workflows": [], "limit": 50, "truncated": False})]


def test_workflow_execution_reads_negotiate_schema_two_without_changing_v1_urls() -> None:
    _app()
    manager = FakeManager([FakeReply(b"{}"), FakeReply(b"{}"), FakeReply(b"{}")])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)

    assert client.get_control_workflow_tasks("workflow-1", "safe-token", key="tasks-v1")
    assert client.get_control_workflow_tasks(
        "workflow-1", "safe-token", key="tasks-v2", projection_version=2
    )
    assert client.get_control_workflow_task_events(
        "workflow-1", "safe-token", after_id=7, limit=50, key="events-v2", projection_version=2
    )

    assert manager.requests[0].url().toString() == (
        "http://127.0.0.1:8001/ui-api/control/workflows/workflow-1/tasks"
    )
    assert manager.requests[1].url().toString() == (
        "http://127.0.0.1:8001/ui-api/control/workflows/workflow-1/tasks?projection_version=2"
    )
    assert manager.requests[2].url().toString() == (
        "http://127.0.0.1:8001/ui-api/control/workflows/workflow-1/task-events"
        "?after_id=7&limit=50&projection_version=2"
    )


@pytest.mark.parametrize(
    ("kind", "network_error"),
    [
        ("tasks", QNetworkReply.NetworkError.ContentAccessDenied.value),
        ("events", QNetworkReply.NetworkError.ProtocolInvalidOperationError.value),
    ],
)
def test_workflow_v2_maps_qt_http_error_status_for_unknown_projection_query(
    kind: str, network_error: int
) -> None:
    _app()
    reply = FakeReply(b'{"error":"invalid_query"}', 400, network_error)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    if kind == "tasks":
        assert client.get_control_workflow_tasks(
            "workflow-1", "safe-token", key="v2", projection_version=2
        )
    else:
        assert client.get_control_workflow_task_events(
            "workflow-1",
            "safe-token",
            key="v2",
            projection_version=2,
        )
    reply.finished.emit()

    assert failures == [("v2", 400, "invalid_query")]


@pytest.mark.parametrize(
    ("kind", "status", "network_error", "body", "expected"),
    [
        (
            "tasks",
            403,
            QNetworkReply.NetworkError.ContentAccessDenied.value,
            b'{"error":"forbidden"}',
            "forbidden",
        ),
        (
            "events",
            0,
            QNetworkReply.NetworkError.TimeoutError.value,
            b"",
            "timeout",
        ),
    ],
)
def test_workflow_v2_does_not_hide_authorization_or_timeout_as_http_query_error(
    kind: str, status: int, network_error: int, body: bytes, expected: str
) -> None:
    _app()
    reply = FakeReply(body, status, network_error)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    if kind == "tasks":
        assert client.get_control_workflow_tasks(
            "workflow-1", "safe-token", key="v2", projection_version=2
        )
    else:
        assert client.get_control_workflow_task_events(
            "workflow-1", "safe-token", key="v2", projection_version=2
        )
    reply.finished.emit()

    assert failures == [("v2", status, expected)]


def test_workflow_v1_keeps_existing_http_network_error_mapping() -> None:
    _app()
    reply = FakeReply(
        b'{"error":"invalid_query"}', 400, QNetworkReply.NetworkError.ContentAccessDenied.value
    )
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflow_tasks("workflow-1", "safe-token", key="v1")
    reply.finished.emit()

    assert failures == [("v1", 400, "network_error")]


@pytest.mark.parametrize("version", [True, False, 0, 3, "2"])
def test_workflow_execution_reads_reject_invalid_projection_version(version: object) -> None:
    _app()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert not client.get_control_workflow_tasks(
        "workflow-1",
        "safe-token",
        key="bad-tasks",
        projection_version=version,  # type: ignore[arg-type]
    )
    assert not client.get_control_workflow_task_events(
        "workflow-1",
        "safe-token",
        key="bad-events",
        projection_version=version,  # type: ignore[arg-type]
    )

    assert failures == [
        ("bad-tasks", 0, "invalid_request"),
        ("bad-events", 0, "invalid_request"),
    ]
    assert manager.requests == []


def test_workflow_child_graph_reads_exact_saved_revision() -> None:
    _app()
    manager = FakeManager([FakeReply(b"{}")])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)

    assert client.get_control_workflow_definition_graph(
        "definition-1", 7, "safe-token", key="child-graph"
    )

    assert manager.requests[0].url().toString() == (
        "http://127.0.0.1:8001/ui-api/control/workflow-definitions/definition-1/graph?revision=7"
    )


def test_workflow_client_posts_json_once_and_returns_202_payload() -> None:
    _app()
    payload = {
        "client_request_id": "request-1",
        "workflow_yaml": "name: test\n",
        "input": {},
        "workspace_root": "C:/workspace",
    }
    reply = FakeReply(b'{"workflow_id":"workflow-1","status":"queued"}', 202)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.post_control_workflow("safe-token", payload, key="start-1")
    request = manager.requests[0]
    assert request.url().toString() == "http://127.0.0.1:8001/ui-api/control/workflows"
    assert bytes(request.rawHeader("Authorization")) == b"Bearer safe-token"
    assert bytes(request.rawHeader("Content-Type")) == b"application/json"
    assert json.loads(manager.post_bodies[0]) == payload
    assert b"safe-token" not in manager.post_bodies[0]
    reply.finished.emit()

    assert successes == [("start-1", 202, {"workflow_id": "workflow-1", "status": "queued"})]


def test_workflow_client_uses_longer_timeout_for_post_than_get() -> None:
    _app()
    manager = FakeManager([FakeReply(), FakeReply()])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    payload = {
        "client_request_id": "request-1",
        "workflow_yaml": "name: test\n",
        "input": {},
        "workspace_root": "C:/workspace",
    }

    assert client.post_control_workflow("safe-token", payload, key="start")
    assert manager.requests[0].transferTimeout() == 25_000
    assert client.get_control_workflows("safe-token", key="list")
    assert manager.requests[1].transferTimeout() == 10_000


def test_workflow_client_does_not_automatically_retry_timed_out_post() -> None:
    _app()
    timeout = FakeReply(error=QNetworkReply.NetworkError.TimeoutError.value)
    manager = FakeManager([timeout, FakeReply(b'{"workflow_id":"unexpected"}', 202)])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))
    payload = {
        "client_request_id": "request-1",
        "workflow_yaml": "name: test\n",
        "input": {},
        "workspace_root": "C:/workspace",
    }

    assert client.post_control_workflow("safe-token", payload, key="start")
    timeout.finished.emit()

    assert failures == [("start", 200, "timeout")]
    assert len(manager.requests) == 1
    assert len(manager.post_bodies) == 1
    assert json.loads(manager.post_bodies[0]) == payload


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (QNetworkReply.NetworkError.TimeoutError.value, "timeout"),
        (QNetworkReply.NetworkError.ConnectionRefusedError.value, "network_error"),
    ],
)
@pytest.mark.parametrize(
    "body",
    [b"", b"not-json", b'{"workflow_id":'],
    ids=["empty", "invalid", "truncated"],
)
def test_workflow_client_classifies_timeout_and_connection_errors(
    error: int, expected: str, body: bytes
) -> None:
    _app()
    reply = FakeReply(body=body, status=200, error=error)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflows("safe-token", key="list")
    reply.finished.emit()

    assert failures == [("list", 200, expected)]


def test_workflow_client_rejects_invalid_json_and_oversized_body() -> None:
    _app()
    invalid = FakeReply(b"not-json", 200)
    oversized = FakeReply(b" " * (64 * 1024 + 1), 200)
    manager = FakeManager([invalid, oversized])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflows("safe-token", key="invalid")
    invalid.finished.emit()
    assert client.get_control_workflows("safe-token", key="large")
    oversized.readyRead.emit()

    assert failures == [("invalid", 200, "invalid_json"), ("large", 200, "response_too_large")]
    assert oversized.aborted and oversized.deleted


def test_workflow_client_aborts_old_selection_request_without_emitting_stale_reply() -> None:
    _app()
    pending = FakeReply(b'{"status":"running"}', 202)
    later = FakeReply(b'{"workflow_id":"next","status":"running"}', 200)
    manager = FakeManager([pending, later])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.get_control_workflow_result("one", "safe-token", key="result:old")
    client.abort_workflow_request("result:old")
    assert pending.aborted and pending.deleted
    assert client.get_control_workflow_detail("next", "safe-token", key="detail:new")
    pending.finished.emit()
    later.finished.emit()

    assert successes == [("detail:new", 200, {"workflow_id": "next", "status": "running"})]


def test_workflow_client_accepts_202_for_result_polling() -> None:
    _app()
    reply = FakeReply(b'{"workflow_id":"workflow-one","status":"running"}', 202)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.get_control_workflow_result("workflow-one", "safe-token", key="result")
    reply.finished.emit()

    assert successes == [("result", 202, {"workflow_id": "workflow-one", "status": "running"})]


def test_workflow_definition_client_lists_reads_revision_and_validates() -> None:
    _app()
    replies = [
        FakeReply(b'{"definitions":[],"next_cursor":"v1:next"}', 200),
        FakeReply(b'{"definition_id":"definition-id","revision":1}', 200),
        FakeReply(b'{"definition_id":"definition-id","revision":2}', 200),
        FakeReply(b'{"valid":true,"source_sha256":"a","canonical_sha256":"b"}', 200),
    ]
    manager = FakeManager(list(replies))
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))
    definition_id = "00000000-0000-4000-8000-000000000001"

    assert client.get_control_workflow_definitions(
        "safe-token", key="definitions:list", cursor="v1:cursor"
    )
    assert client.get_control_workflow_definition(definition_id, "safe-token", key="latest")
    assert client.get_control_workflow_definition(
        definition_id, "safe-token", key="revision", revision=2
    )
    assert client.validate_control_workflow_definition(
        "safe-token",
        {"source_yaml": "document: {}\n", "max_live_codex_jobs": 1},
        key="validate",
    )

    assert (
        manager.requests[0]
        .url()
        .toString()
        .endswith("/workflow-definitions-summary?limit=50&cursor=v1:cursor")
    )
    assert manager.requests[1].url().toString().endswith(f"/workflow-definitions/{definition_id}")
    assert (
        manager.requests[2]
        .url()
        .toString()
        .endswith(f"/workflow-definitions/{definition_id}/revisions/2")
    )
    assert manager.requests[3].url().toString().endswith("/workflow-definitions/validate")
    for reply in replies:
        reply.finished.emit()


def test_workflow_definition_create_update_use_json_put_and_safe_http_errors() -> None:
    _app()
    definition_id = "00000000-0000-4000-8000-000000000001"
    etag = '"workflow-definition-v2-' + "a" * 64 + '"'
    created = FakeReply(b'{"definition_id":"new-id","revision":1}', 201)
    conflict = FakeReply(b'{"error":"precondition_failed"}', 412, error=1)
    manager = FakeManager([created, conflict])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    failures: list[tuple[str, int, str]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))
    client.workflow_failed.connect(lambda *args: failures.append(args))
    create_payload = {
        "mutation_request_id": "00000000-0000-4000-8000-000000000002",
        "source_yaml": "document:\n  name: original text\n",
        "max_live_codex_jobs": 2,
        "contract": {"future_field": "kept"},
    }
    update_payload = {
        **create_payload,
        "mutation_request_id": "00000000-0000-4000-8000-000000000003",
    }

    assert client.create_control_workflow_definition("safe-token", create_payload, key="create")
    assert client.update_control_workflow_definition(
        definition_id, "safe-token", update_payload, etag=etag, key="update"
    )
    assert json.loads(manager.post_bodies[0]) == create_payload
    request = manager.requests[1]
    assert request.url().toString().endswith(f"/workflow-definitions/{definition_id}")
    assert bytes(request.rawHeader("If-Match")) == etag.encode("ascii")
    assert json.loads(manager.put_bodies[0]) == update_payload
    created.finished.emit()
    conflict.finished.emit()

    assert successes == [("create", 201, {"definition_id": "new-id", "revision": 1})]
    assert failures == [("update", 412, "precondition_failed")]


def test_saved_workflow_client_posts_fixed_revision_input_and_accepts_only_202() -> None:
    _app()
    definition_id = "00000000-0000-4000-8000-000000000001"
    response = {
        "definition_id": definition_id,
        "revision": 2,
        "workflow_id": "00000000-0000-4000-8000-000000000002",
        "run_id": "run-" + "a" * 32,
        "status": "starting",
    }
    reply = FakeReply(json.dumps(response).encode("utf-8"), 202)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))
    payload = {
        "client_request_id": "00000000-0000-4000-8000-000000000003",
        "revision": 2,
        "workspace_root": "C:\\work\\fixture",
        "input": {"items": ["one"]},
    }

    assert client.post_control_saved_workflow(
        definition_id, "safe-token", payload, key="saved-start"
    )
    request = manager.requests[0]
    assert request.url().toString().endswith(f"/workflow-definitions/{definition_id}/runs")
    assert json.loads(manager.post_bodies[0]) == payload
    reply.finished.emit()

    assert successes == [("saved-start", 202, response)]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, b'{"error":"workflow_input_invalid"}', "workflow_input_invalid"),
        (403, b'{"error":"forbidden"}', "forbidden"),
        (409, b'{"error":"request_id_conflict"}', "request_id_conflict"),
        (503, b'{"error":"workflow_worker_not_ready"}', "workflow_worker_not_ready"),
    ],
)
def test_saved_workflow_client_preserves_safe_http_errors(
    status: int, body: bytes, expected: str
) -> None:
    _app()
    reply = FakeReply(body, status)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.post_control_saved_workflow(
        "00000000-0000-4000-8000-000000000001",
        "safe-token",
        {"client_request_id": "request", "revision": 1, "workspace_root": "C:\\work"},
        key="saved-start",
    )
    reply.finished.emit()

    assert failures == [("saved-start", status, expected)]


def test_saved_workflow_client_stops_an_oversized_accepted_response() -> None:
    _app()
    reply = FakeReply(b"x" * (1024 * 1024 + 1), 202)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.post_control_saved_workflow(
        "00000000-0000-4000-8000-000000000001",
        "safe-token",
        {"client_request_id": "request", "revision": 1, "workspace_root": "C:\\work"},
        key="saved-start",
    )
    reply.readyRead.emit()

    assert failures == [("saved-start", 202, "response_too_large")]
    assert reply.aborted and reply.deleted


def test_saved_workflow_client_rejects_an_oversized_request_before_network_send() -> None:
    _app()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    accepted = client.post_control_saved_workflow(
        "00000000-0000-4000-8000-000000000001",
        "safe-token",
        {
            "client_request_id": "request",
            "revision": 1,
            "workspace_root": "C:\\work",
            "input": {"value": "x" * (128 * 1024)},
        },
        key="saved-start",
    )

    assert not accepted
    assert manager.requests == []
    assert failures == [("saved-start", 0, "request_too_large")]


@pytest.mark.parametrize(
    ("kind", "limit"),
    [("detail", 4 * 1024), ("result", 64 * 1024)],
)
def test_workflow_client_applies_detail_and_result_response_limits(kind: str, limit: int) -> None:
    _app()
    reply = FakeReply(b"x" * (limit + 1), 200)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    if kind == "detail":
        assert client.get_control_workflow_detail("workflow-one", "safe-token", key=kind)
    else:
        assert client.get_control_workflow_result("workflow-one", "safe-token", key=kind)
    reply.readyRead.emit()

    assert failures == [(kind, 200, "response_too_large")]
    assert reply.aborted and reply.deleted


def test_workflow_client_accepts_two_job_detail_within_four_kibibytes() -> None:
    _app()
    detail = {
        "workflow_id": "12345678-1234-5678-1234-567812345678",
        "run_id": "abcdefgh-1234-5678-1234-abcdefghijkl",
        "status": "running",
        "created_at": "2026-11-11T00:00:00+00:00",
        "updated_at": "2026-11-11T00:00:01+00:00",
        "worker_state": "running",
        "terminal": False,
        "job_id": "job-second-12345678",
        "thread_id": "thread-second-12345678",
        "max_live_codex_jobs": 2,
        "jobs": [
            {
                "job_id": "job-first-12345678",
                "task_identity": "do[0].first",
                "state": "SUCCEEDED",
                "thread_id": "thread-first-12345678",
                "turn_id": "turn-first-12345678",
            },
            {
                "job_id": "job-second-12345678",
                "task_identity": "do[1].second",
                "state": "RUNNING",
                "thread_id": "thread-second-12345678",
                "turn_id": "turn-second-12345678",
            },
        ],
    }
    body = json.dumps(detail, separators=(",", ":")).encode("utf-8")
    assert len(body) < 4 * 1024
    reply = FakeReply(body, 200)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.get_control_workflow_detail(detail["workflow_id"], "safe-token", key="detail")
    reply.finished.emit()

    assert successes == [("detail", 200, detail)]


def test_workflow_client_suppresses_duplicate_key_and_rejects_path_ids() -> None:
    _app()
    reply = FakeReply()
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))

    assert client.get_control_workflows("safe-token", key="list")
    assert not client.get_control_workflows("safe-token", key="list")
    assert not client.get_control_workflow_detail("../secret", "safe-token", key="unsafe")
    assert len(manager.requests) == 1
    assert failures == [("unsafe", 0, "invalid_request")]


def test_workflow_client_rejects_oversized_request_body_without_network_call() -> None:
    _app()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *args: failures.append(args))
    payload = {
        "client_request_id": "request-1",
        "workflow_yaml": "x" * (128 * 1024),
        "workspace_root": "C:/workspace",
    }

    assert not client.post_control_workflow("safe-token", payload, key="start")

    assert failures == [("start", 0, "request_too_large")]
    assert manager.requests == []


def test_workflow_debug_client_uses_only_run_bound_e1_routes() -> None:
    _app()
    responses = [FakeReply(b'{"state":"PAUSED"}', 200) for _ in range(4)]
    manager = FakeManager(list(responses))
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    client.workflow_succeeded.connect(lambda *args: successes.append(args))

    assert client.get_control_workflow_debug_state("run-1", "safe-token", key="debug-state")
    assert client.post_control_workflow_debug(
        "run-1",
        "preview",
        "safe-token",
        {"visit_key": "visit-1", "expected_revision": 3, "expression": "."},
        key="debug-preview",
        execution_id="child-1",
    )
    assert client.patch_control_workflow_debug_breakpoint(
        "run-1",
        "bp-1",
        "safe-token",
        {"enabled": False, "expected_revision": 3},
        key="debug-toggle",
    )
    assert client.delete_control_workflow_debug_breakpoint(
        "run-1",
        "bp-1",
        "safe-token",
        {"expected_revision": 4},
        key="debug-remove",
    )

    assert [request.url().path() for request in manager.requests] == [
        "/ui-api/control/workflow-runs/run-1/debug",
        "/ui-api/control/workflow-runs/run-1/debug/executions/child-1/preview",
        "/ui-api/control/workflow-runs/run-1/debug/breakpoints/bp-1",
        "/ui-api/control/workflow-runs/run-1/debug/breakpoints/bp-1",
    ]
    assert [method for _request, method, _body in manager.custom_requests] == [
        b"PATCH",
        b"DELETE",
    ]
    assert manager.custom_requests[0][2] == b'{"enabled":false,"expected_revision":3}'
    for response in responses:
        response.finished.emit()
    assert [key for key, _status, _payload in successes] == [
        "debug-state",
        "debug-preview",
        "debug-toggle",
        "debug-remove",
    ]
