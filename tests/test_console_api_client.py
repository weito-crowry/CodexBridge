from __future__ import annotations

import json
from typing import Any

import pytest
from PySide6.QtNetwork import QNetworkReply
from PySide6.QtWidgets import QApplication

from codex_bridge.console.api_client import ApiClient, ApiClientError, parse_json_reply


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
        self.metaDataChanged = Signal()
        self._body = body
        self._status = status
        self._error = error
        self.aborted = False
        self.deleted = False

    def readAll(self) -> bytes:
        body, self._body = self._body, b""
        return body

    def read(self, max_bytes: int) -> bytes:
        body, self._body = self._body[:max_bytes], self._body[max_bytes:]
        return body

    def attribute(self, attribute: object) -> int:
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
        self.custom_requests: list[tuple[bytes, bytes]] = []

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

    def sendCustomRequest(self, request: Any, verb: bytes, body: bytes) -> FakeReply:
        self.requests.append(request)
        self.custom_requests.append((verb, body))
        return self.replies.pop(0)


def _application() -> QApplication:
    application = QApplication.instance()
    return application if application is not None else QApplication([])


def _activity() -> bytes:
    return (
        b"event: activity\n"
        b"data: "
        + json.dumps(
            {
                "activity_id": "activity-1",
                "timestamp": "2026-08-28T00:00:00Z",
                "thread_id": "thread-1",
                "turn_id": "turn-1",
                "type": "error",
                "status": "failed",
                "summary": "safe",
                "details": {},
            }
        ).encode()
        + b"\n\n"
    )


def test_parse_json_reply_allows_2xx_and_rejects_raw_http_failures() -> None:
    assert parse_json_reply(200, b'{"ok":true}') == {"ok": True}

    for status, message in ((404, "Thread not found"), (500, "Request failed")):
        try:
            parse_json_reply(status, b"secret raw body")
        except ApiClientError as exc:
            assert str(exc) == message
        else:
            raise AssertionError("expected ApiClientError")


def test_debug_workflow_preserves_capacity_error_and_requests_recovery_metadata() -> None:
    _application()
    rejected = FakeReply(b'{"error":"debug_profile_too_large"}', status=413, error=299)
    metadata = FakeReply(b'{"revision":4,"pin_keys":[]}')
    manager = FakeManager([rejected, metadata])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures = []
    results = []
    client.workflow_failed.connect(lambda *args: failures.append(args))
    client.workflow_succeeded.connect(lambda *args: results.append(args))

    profile = {"definition_id": "definition", "profile_id": "main"}
    assert client.post_workflow_debug("save", "test", profile, key="save")
    rejected.finished.emit()
    assert failures == [("save", 413, "debug_profile_too_large")]
    assert client.post_workflow_debug("profile_metadata", "test", profile, key="recovery")
    assert manager.requests[-1].url().path() == "/ui-api/control/workflow-debug/profile_metadata"
    metadata.finished.emit()
    assert results == [("recovery", 200, {"revision": 4, "pin_keys": []})]


def test_debug_workflow_client_posts_preview_reparse_and_start_operations() -> None:
    _application()
    replies = [FakeReply(b'{"ok":true}') for _ in range(3)]
    manager = FakeManager(replies)
    client = ApiClient("http://127.0.0.1:8001", manager=manager)

    for operation in ("preview", "reparse", "start"):
        reply = manager.replies[0]
        assert client.post_workflow_debug(
            operation,
            "test",
            {"workflow_id": "workflow", "run_id": "run"},
            key=f"debug-{operation}",
        )
        assert manager.requests[-1].url().path() == f"/ui-api/control/workflow-debug/{operation}"
        reply.finished.emit()


def test_api_client_uses_fixed_base_url_and_finished_json_callback() -> None:
    _application()
    reply = FakeReply(b'{"threads":[]}', status=200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    received: list[tuple[str, object]] = []
    client.json_succeeded.connect(lambda key, payload: received.append((key, payload)))

    assert client.get_json("/ui-api/threads", key="threads", query={"limit": 100})
    assert manager.requests[0].url().toString() == "http://127.0.0.1:8001/ui-api/threads?limit=100"
    reply.finished.emit()

    assert received == [("threads", {"threads": []})]
    assert reply.deleted


@pytest.mark.parametrize(("running_only", "expected_value"), [(True, "true"), (False, "false")])
def test_api_client_serializes_boolean_query_values_as_lowercase(
    running_only: bool, expected_value: str
) -> None:
    _application()
    manager = FakeManager([FakeReply(b'{"threads":[]}')])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)

    assert client.get_json(
        "/ui-api/threads",
        key="threads",
        query={
            "limit": 100,
            "running_only": running_only,
            "cursor": "a b&c/d",
            "optional": None,
            "legacy": 1,
        },
    )

    assert bytes(manager.requests[0].url().toEncoded()).decode("ascii") == (
        "http://127.0.0.1:8001/ui-api/threads?limit=100"
        f"&running_only={expected_value}&cursor=a%20b%26c/d&legacy=1"
    )


def test_api_client_suppresses_duplicate_key_and_maps_network_error() -> None:
    _application()
    first = FakeReply(b"{}")
    second = FakeReply(error=1)
    manager = FakeManager([first, second])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.json_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.get_json("/healthz", key="health")
    assert not client.get_json("/healthz", key="health")
    first.finished.emit()
    assert client.get_json("/healthz", key="health")
    second.finished.emit()

    assert failures == [("health", "Bridge unavailable")]


def test_api_client_traces_actual_thread_list_http_response_and_failure(
    tmp_path, monkeypatch
) -> None:
    from codex_bridge.observability import ObservabilityLogger

    monkeypatch.setenv("CODEX_BRIDGE_CONSOLE_ACTIVE_LIST_DIAGNOSTICS", "1")
    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    active_id = "01a2b9a7-7327-7a03-ba04-7e3bebf3e603"
    active_turn_id = "01a2d292-1cf0-7493-b243-567096c9dd41"
    response = FakeReply(
        json.dumps(
            {
                "threads": [
                    {
                        "id": active_id,
                        "name": "private title",
                        "preview": "private preview",
                        "cwd": "private cwd",
                        "current_execution": {
                            "turn_id": active_turn_id,
                            "state": "in_progress",
                            "evidence": "live",
                        },
                    }
                ]
            }
        ).encode()
    )
    failure = FakeReply(b"private response body", status=503)
    manager = FakeManager([response, failure])
    client = ApiClient("http://127.0.0.1:8001", manager=manager, observer=observer)

    assert client.get_json(
        "/ui-api/threads",
        key="active-threads",
        query={"limit": 100, "running_only": True},
        diagnostic_request_id="a" * 32,
    )
    response.finished.emit()
    assert client.get_json(
        "/ui-api/threads",
        key="threads",
        query={"limit": 100},
        diagnostic_request_id="b" * 32,
    )
    failure.finished.emit()

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    http_events = [record for record in records if record["phase"].startswith("http.")]
    assert [(record["phase"], record["request_id"]) for record in http_events] == [
        ("http.request", "a" * 32),
        ("http.response", "a" * 32),
        ("http.request", "b" * 32),
        ("http.failed", "b" * 32),
    ]
    assert http_events[1]["running_only"] is True
    assert http_events[1]["active_rows"] == [
        {"thread_id": active_id, "turn_id": active_turn_id, "state": "in_progress"}
    ]
    assert http_events[-1]["reason_code"] == "http_error"
    log_text = log_path.read_text(encoding="utf-8")
    assert "private title" not in log_text
    assert "private preview" not in log_text
    assert "private cwd" not in log_text
    assert "private response body" not in log_text


def test_aborted_json_group_cannot_deliver_an_old_reply_to_a_reused_key() -> None:
    _application()
    old_reply = FakeReply(b'{"generation":"old"}')
    new_reply = FakeReply(b'{"generation":"new"}')
    manager = FakeManager([old_reply, new_reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    received: list[tuple[str, object]] = []
    client.json_succeeded.connect(lambda key, payload: received.append((key, payload)))

    assert client.get_json("/ui-api/account/rate-limits", key="usage")
    client.abort_json_group("usage")
    assert old_reply.aborted
    assert client.get_json("/ui-api/account/rate-limits", key="usage")

    old_reply.finished.emit()
    assert received == []
    new_reply.finished.emit()

    assert received == [("usage", {"generation": "new"})]


def test_api_client_streams_safe_activity_and_ignores_stale_reply() -> None:
    _application()
    old_reply = FakeReply()
    new_reply = FakeReply()
    manager = FakeManager([old_reply, new_reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    received: list[tuple[int, dict[str, object]]] = []
    client.activity_received.connect(
        lambda generation, activity: received.append((generation, activity))
    )

    client.start_stream("thread-a", 1)
    client.start_stream("thread-b", 2)
    old_reply._body = _activity()
    old_reply.readyRead.emit()
    new_reply._body = _activity().replace(b"thread-1", b"thread-2")
    new_reply.readyRead.emit()

    expected = json.loads(_activity().split(b"data: ", 1)[1].split(b"\n", 1)[0])
    expected["thread_id"] = "thread-2"
    expected["item_id"] = None
    assert received == [(2, expected)]
    assert old_reply.aborted
    assert old_reply.deleted
    assert manager.requests[1].url().toString().endswith("thread_id=thread-b")


def test_api_client_global_stream_has_no_thread_query_and_does_not_replace_selected_stream() -> (
    None
):
    _application()
    selected_reply = FakeReply()
    global_reply = FakeReply()
    manager = FakeManager([selected_reply, global_reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    selected_events: list[tuple[int, dict[str, object]]] = []
    global_events: list[tuple[int, dict[str, object]]] = []
    client.activity_received.connect(
        lambda generation, activity: selected_events.append((generation, activity))
    )
    client.global_activity_received.connect(
        lambda generation, activity: global_events.append((generation, activity))
    )

    client.start_stream("thread-1", 4)
    client.start_global_stream(8)
    selected_reply._body = _activity()
    global_reply._body = _activity().replace(b"activity-1", b"activity-2")
    selected_reply.readyRead.emit()
    global_reply.readyRead.emit()

    assert manager.requests[0].url().toString().endswith("/ui-api/events?thread_id=thread-1")
    assert manager.requests[1].url().toString() == "http://127.0.0.1:8001/ui-api/events"
    assert selected_events[0][0] == 4
    assert selected_events[0][1]["activity_id"] == "activity-1"
    assert global_events[0][0] == 8
    assert global_events[0][1]["activity_id"] == "activity-2"
    assert not selected_reply.aborted
    assert not global_reply.aborted
    client.abort_all()
    assert selected_reply.aborted and global_reply.aborted


def test_api_client_marks_stream_connected_after_response_headers() -> None:
    _application()
    reply = FakeReply()
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    states: list[str] = []
    client.stream_state_changed.connect(lambda generation, state: states.append(state))

    client.start_stream("thread", 1)
    reply.metaDataChanged.emit()

    assert states == ["reconnecting", "connected"]


def test_api_client_abort_all_aborts_json_and_stream_replies() -> None:
    _application()
    json_reply = FakeReply()
    stream_reply = FakeReply()
    manager = FakeManager([json_reply, stream_reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)

    client.get_json("/healthz", key="health")
    client.start_stream("thread", 1)
    client.abort_all()

    assert json_reply.aborted and json_reply.deleted
    assert stream_reply.aborted and stream_reply.deleted


def test_api_client_posts_authenticated_control_without_token_in_url_or_body() -> None:
    _application()
    token = "A" * 32
    reply = FakeReply(b'{"status":"shutdown_requested"}', status=202)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[str] = []
    failures: list[tuple[str, str]] = []
    client.control_succeeded.connect(lambda key: successes.append(key))
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_shutdown(token, key="control:shutdown")
    request = manager.requests[0]
    assert request.url().toString() == "http://127.0.0.1:8001/ui-api/control/shutdown"
    assert bytes(request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(request.rawHeader("Accept")) == b"application/json"
    assert manager.post_bodies == [b""]
    assert token not in request.url().toString()
    reply.finished.emit()

    assert successes == ["control:shutdown"]
    assert failures == []
    assert reply.deleted


def test_api_client_posts_authenticated_approval_json() -> None:
    _application()
    token = "A" * 32
    reply = FakeReply(b'{"status":"approval_resolved"}', status=200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[str] = []
    failures: list[tuple[str, str]] = []
    client.control_succeeded.connect(lambda key: successes.append(key))
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_approval(
        token, request_id=123, decision="accept", key="approval:123"
    )
    request = manager.requests[0]
    assert request.url().toString() == "http://127.0.0.1:8001/ui-api/control/approval"
    assert bytes(request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(request.rawHeader("Content-Type")) == b"application/json"
    assert manager.post_bodies == [b'{"request_id":123,"decision":"accept"}']
    assert token not in request.url().toString() + manager.post_bodies[0].decode()
    reply.finished.emit()

    assert successes == ["approval:123"]
    assert failures == []
    assert reply.deleted


def test_api_client_reports_already_resolved_approval_conflict() -> None:
    _application()
    reply = FakeReply(b'{"error":"already_resolved"}', status=409)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_approval(
        "A" * 32, request_id="approval-1", decision="acceptForSession", key="approval:1"
    )
    reply.finished.emit()

    assert failures == [("approval:1", "Approval already resolved")]


def test_api_client_rejects_malformed_and_oversized_approval_responses() -> None:
    _application()
    malformed = FakeReply(b"not-json", status=200)
    oversized = FakeReply(b"x" * 4097, status=200)
    manager = FakeManager([malformed, oversized])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_approval(
        "A" * 32, request_id=1, decision="accept", key="approval:malformed"
    )
    malformed.finished.emit()
    assert client.post_control_approval(
        "A" * 32, request_id=2, decision="decline", key="approval:oversized"
    )
    oversized.readyRead.emit()

    assert failures == [
        ("approval:malformed", "Invalid approval response"),
        ("approval:oversized", "Bridge control request failed"),
    ]
    assert oversized.aborted and oversized.deleted


def test_api_client_posts_json_payload() -> None:
    _application()
    reply = FakeReply(b"{}", status=200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    successes: list[tuple[str, object]] = []
    client.json_succeeded.connect(lambda key, payload: successes.append((key, payload)))

    assert client.post_json(
        "/ui-api/threads/thread-b/name", {"name": "Renamed"}, key="rename:thread-b"
    )
    request = manager.requests[0]
    assert request.url().toString() == "http://127.0.0.1:8001/ui-api/threads/thread-b/name"
    assert bytes(request.rawHeader("Content-Type")) == b"application/json"
    assert manager.post_bodies == [b'{"name":"Renamed"}']
    reply.finished.emit()

    assert successes == [("rename:thread-b", {})]


def test_api_client_maps_control_network_and_http_failures_to_fixed_message() -> None:
    _application()
    network_reply = FakeReply(error=1)
    http_reply = FakeReply(b"server secret", status=403)
    manager = FakeManager([network_reply, http_reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_shutdown("A" * 32, key="first")
    network_reply.finished.emit()
    assert client.post_control_shutdown("B" * 32, key="second")
    http_reply.finished.emit()

    assert failures == [
        ("first", "Bridge control request failed"),
        ("second", "Bridge control request failed"),
    ]
    assert b"server secret" not in str(failures).encode()


def test_api_client_abort_all_cleans_up_control_reply() -> None:
    _application()
    reply = FakeReply()
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)

    client.post_control_shutdown("A" * 32, key="control")
    client.abort_all()

    assert reply.aborted and reply.deleted


def test_api_client_rejects_oversized_control_response_without_exposing_body() -> None:
    _application()
    reply = FakeReply(b"secret-control-body" * 512, status=202)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_shutdown("A" * 32, key="control")
    reply.readyRead.emit()

    assert failures == [("control", "Bridge control request failed")]
    assert reply.aborted and reply.deleted
    reply.finished.emit()
    assert failures == [("control", "Bridge control request failed")]


def test_api_client_caps_private_account_auth_response() -> None:
    _application()
    reply = FakeReply(b'{"auth_url":"PRIVATE"}' + b" " * 5_000, status=200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.composer_json_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_json(
        "/ui-api/control/account/auth/login/start",
        {"flow_type": "chatgpt"},
        "control-token",
        key="account-auth:start",
    )
    reply.finished.emit()

    assert failures == [("account-auth:start", "invalid_response")]
    assert reply.deleted
    assert "PRIVATE" not in repr(failures)


def test_api_client_rejects_oversized_http_failure_body_with_fixed_message() -> None:
    _application()
    reply = FakeReply(b"server-secret" * 512, status=403)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:8001", manager=manager)
    failures: list[tuple[str, str]] = []
    client.control_failed.connect(lambda key, message: failures.append((key, message)))

    assert client.post_control_shutdown("A" * 32, key="control")
    reply.readyRead.emit()

    assert failures == [("control", "Bridge control request failed")]
    assert reply.aborted and reply.deleted


def test_api_client_gets_authenticated_bounded_graph_endpoints() -> None:
    _application()
    tasks_reply = FakeReply(b'{"nodes":[],"edges":[]}', status=200)
    events_reply = FakeReply(b'{"events":[]}', status=200)
    manager = FakeManager([tasks_reply, events_reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, object]] = []
    client.workflow_succeeded.connect(
        lambda key, _status, payload: successes.append((key, payload))
    )
    token = "A" * 32

    assert client.get_control_workflow_tasks("workflow-one", token, key="tasks")
    assert client.get_control_workflow_task_events(
        "workflow-one", token, after_id=42, limit=75, key="events"
    )
    task_request, event_request = manager.requests
    assert task_request.url().toString() == (
        "http://127.0.0.1:18001/ui-api/control/workflows/workflow-one/tasks"
    )
    assert event_request.url().toString() == (
        "http://127.0.0.1:18001/ui-api/control/workflows/workflow-one/task-events"
        "?after_id=42&limit=75"
    )
    for request in manager.requests:
        assert bytes(request.rawHeader("Authorization")) == f"Bearer {token}".encode()
        assert bytes(request.rawHeader("Accept")) == b"application/json"
        assert request.transferTimeout() == 10_000
    assert manager.post_bodies == []
    tasks_reply.finished.emit()
    events_reply.finished.emit()
    assert successes == [("tasks", {"nodes": [], "edges": []}), ("events", {"events": []})]


def test_api_client_gets_layout_for_exact_definition_revision() -> None:
    _application()
    payload = b'{"definition_id":"00000000-0000-4000-8000-000000000001"}'
    reply = FakeReply(payload, status=200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, object]] = []
    client.workflow_succeeded.connect(lambda key, _status, body: successes.append((key, body)))
    token = "A" * 32

    assert client.get_control_workflow_definition_layout(
        "00000000-0000-4000-8000-000000000001", 7, token, key="layout"
    )
    request = manager.requests[0]
    assert request.url().toString() == (
        "http://127.0.0.1:18001/ui-api/control/workflow-definitions/"
        "00000000-0000-4000-8000-000000000001/revisions/7/layout"
    )
    assert bytes(request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(request.rawHeader("Accept")) == b"application/json"
    assert manager.post_bodies == []
    reply.finished.emit()
    assert successes == [("layout", {"definition_id": "00000000-0000-4000-8000-000000000001"})]


def test_api_client_rejects_nonpositive_or_boolean_definition_layout_revision() -> None:
    _application()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    for index, revision in enumerate((0, -1, True)):
        assert not client.get_control_workflow_definition_layout(
            "00000000-0000-4000-8000-000000000001",
            revision,
            "token",
            key=f"invalid-layout-{index}",
        )

    assert manager.requests == []
    assert [failure[2] for failure in failures] == ["invalid_request"] * 3


def test_api_client_puts_layout_with_expected_layout_revision() -> None:
    _application()
    response = {
        "definition_id": "00000000-0000-4000-8000-000000000001",
        "definition_revision": 7,
        "layout_revision": 3,
        "schema_version": 1,
        "layout": {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": 20, "y": 40}}}},
    }
    reply = FakeReply(json.dumps(response).encode(), status=200)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, object]] = []
    client.workflow_succeeded.connect(lambda key, _status, body: successes.append((key, body)))
    token = "A" * 32
    layout = {"schema_version": 1, "scopes": {"/do": {"/do/0/first": {"x": 20.0, "y": 40.0}}}}

    assert client.put_control_workflow_definition_layout(
        "00000000-0000-4000-8000-000000000001",
        7,
        token,
        expected_layout_revision=2,
        layout=layout,
        key="layout-save",
    )
    request = manager.requests[0]
    assert request.url().toString() == (
        "http://127.0.0.1:18001/ui-api/control/workflow-definitions/"
        "00000000-0000-4000-8000-000000000001/revisions/7/layout"
    )
    assert bytes(request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(request.rawHeader("Accept")) == b"application/json"
    assert json.loads(manager.put_bodies[0]) == {
        "expected_layout_revision": 2,
        "layout": layout,
    }
    reply.finished.emit()
    assert successes == [("layout-save", response)]


def test_api_client_rejects_invalid_layout_put_revisions_without_request() -> None:
    _application()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    for index, (revision, expected) in enumerate(((0, 0), (1, -1), (1, True))):
        assert not client.put_control_workflow_definition_layout(
            "00000000-0000-4000-8000-000000000001",
            revision,
            "token",
            expected_layout_revision=expected,
            layout={"schema_version": 1, "scopes": {}},
            key=f"invalid-layout-put-{index}",
        )

    assert manager.requests == []
    assert [failure[2] for failure in failures] == ["invalid_request"] * 3


def test_api_client_gets_and_updates_definition_flow_direction() -> None:
    _application()
    response = {
        "definition_id": "00000000-0000-4000-8000-000000000001",
        "flow_direction": "left_to_right",
        "version": 1,
        "updated_at": "2026-12-24T00:00:00Z",
    }
    get_reply = FakeReply(json.dumps(response).encode(), status=200)
    put_reply = FakeReply(json.dumps(response).encode(), status=200)
    manager = FakeManager([get_reply, put_reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, object]] = []
    client.workflow_succeeded.connect(lambda key, _status, body: successes.append((key, body)))
    token = "A" * 32
    definition_id = response["definition_id"]

    assert client.get_control_workflow_definition_flow_direction(
        definition_id, token, key="flow-get"
    )
    assert client.put_control_workflow_definition_flow_direction(
        definition_id,
        token,
        expected_version=0,
        flow_direction="left_to_right",
        key="flow-put",
    )

    get_request, put_request = manager.requests
    expected_url = (
        f"http://127.0.0.1:18001/ui-api/control/workflow-definitions/{definition_id}/flow-direction"
    )
    assert get_request.url().toString() == put_request.url().toString() == expected_url
    assert bytes(get_request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(put_request.rawHeader("Content-Type")) == b"application/json"
    assert json.loads(manager.put_bodies[0]) == {
        "expected_version": 0,
        "flow_direction": "left_to_right",
    }
    for reply in (get_reply, put_reply):
        reply.finished.emit()
    assert [key for key, _payload in successes] == ["flow-get", "flow-put"]


def test_api_client_rejects_internal_bottom_to_top_flow_direction_write() -> None:
    _application()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    assert not client.put_control_workflow_definition_flow_direction(
        "00000000-0000-4000-8000-000000000001",
        "token",
        expected_version=0,
        flow_direction="bottom_to_top",
        key="flow-invalid",
    )
    assert manager.requests == []
    assert failures == [("flow-invalid", 0, "invalid_request")]


@pytest.mark.parametrize(
    "transport_error",
    [
        QNetworkReply.NetworkError.TimeoutError.value,
        QNetworkReply.NetworkError.ConnectionRefusedError.value,
    ],
    ids=["timeout", "connection-refused"],
)
def test_definition_client_accepts_complete_success_payload_with_transport_error(
    transport_error: int,
) -> None:
    _application()
    definition_id = "00000000-0000-4000-8000-000000000001"
    metadata = {
        "definition_id": definition_id,
        "project_id": "codexbridge",
        "title": "日本語のWorkflowタイトル",
        "version": 3,
        "updated_at": "2026-12-28T00:00:00Z",
    }
    etag = '"workflow-definition-v2-' + "a" * 64 + '"'
    revision = {"definition_id": definition_id, "revision": 3, "etag": etag}
    metadata_reply = FakeReply(
        json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
        status=200,
        error=transport_error,
    )
    revision_reply = FakeReply(json.dumps(revision).encode(), status=200, error=transport_error)
    manager = FakeManager([metadata_reply, revision_reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, int, object]] = []
    failures: list[tuple[str, int, str]] = []
    client.workflow_succeeded.connect(
        lambda key, status, payload: successes.append((key, status, payload))
    )
    client.workflow_failed.connect(lambda *failure: failures.append(failure))
    token = "A" * 32

    assert client.update_control_workflow_definition_metadata(
        definition_id,
        token,
        {
            "project_id": "codexbridge",
            "title": "日本語のWorkflowタイトル",
            "expected_version": 2,
        },
        key="metadata-save",
    )
    assert client.update_control_workflow_definition(
        definition_id,
        token,
        {
            "mutation_request_id": "gui-revision-retry",
            "source_yaml": "document:\n  name: isolated\n",
            "max_live_codex_jobs": 1,
        },
        etag='"workflow-definition-v2-' + "b" * 64 + '"',
        key="revision-save",
    )

    assert manager.custom_requests[0][0] == b"PATCH"
    assert json.loads(manager.custom_requests[0][1].decode("utf-8")) == {
        "project_id": "codexbridge",
        "title": "日本語のWorkflowタイトル",
        "expected_version": 2,
    }
    assert json.loads(manager.put_bodies[0]) == {
        "mutation_request_id": "gui-revision-retry",
        "source_yaml": "document:\n  name: isolated\n",
        "max_live_codex_jobs": 1,
    }
    metadata_reply.finished.emit()
    revision_reply.finished.emit()

    assert successes == [
        ("metadata-save", 200, metadata),
        ("revision-save", 200, revision),
    ]
    assert failures == []


def test_definition_client_keeps_incomplete_success_response_unknown() -> None:
    _application()
    reply = FakeReply(b'{"definition_id":', status=200, error=1)
    manager = FakeManager([reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, object]] = []
    failures: list[tuple[str, int, str]] = []
    client.workflow_succeeded.connect(
        lambda key, _status, payload: successes.append((key, payload))
    )
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    assert client.update_control_workflow_definition_metadata(
        "00000000-0000-4000-8000-000000000001",
        "A" * 32,
        {"project_id": "codexbridge", "title": "Title", "expected_version": 2},
        key="metadata-partial-response",
    )
    reply.finished.emit()

    assert successes == []
    assert failures == [("metadata-partial-response", 200, "network_error")]


def test_api_client_gets_and_updates_allowed_roots_with_control_bearer() -> None:
    _application()
    roots_payload = b'{"generation":1,"roots":[],"persistent_add_available":true}'
    refreshed_payload = (
        b'{"generation":2,"roots":[{"path":"C:/work","source":"temporary"}],'
        b'"persistent_add_available":true}'
    )
    get_reply = FakeReply(roots_payload, status=200)
    post_reply = FakeReply(refreshed_payload, status=200)
    manager = FakeManager([get_reply, post_reply])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    successes: list[tuple[str, object]] = []
    client.workflow_succeeded.connect(
        lambda key, _status, payload: successes.append((key, payload))
    )
    token = "C" * 40

    assert client.get_control_allowed_roots(token, key="allowed-roots-list")
    assert client.add_control_allowed_root("C:/work", "temporary", token, key="allowed-roots-add")

    get_request, post_request = manager.requests
    assert get_request.url().toString() == ("http://127.0.0.1:18001/ui-api/control/allowed-roots")
    assert post_request.url().toString() == get_request.url().toString()
    assert bytes(get_request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(post_request.rawHeader("Authorization")) == f"Bearer {token}".encode()
    assert bytes(post_request.rawHeader("Content-Type")) == b"application/json"
    assert json.loads(manager.post_bodies[0]) == {
        "path": "C:/work",
        "persistence": "temporary",
    }
    assert get_request.transferTimeout() == 10_000
    assert post_request.transferTimeout() == 25_000

    get_reply.finished.emit()
    post_reply.finished.emit()
    assert [key for key, _payload in successes] == [
        "allowed-roots-list",
        "allowed-roots-add",
    ]


def test_api_client_rejects_invalid_graph_event_query_without_request() -> None:
    _application()
    manager = FakeManager([])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    for index, (after_id, limit) in enumerate(
        ((True, 1), (-1, 1), (2**63, 1), (0, 0), (0, 101), (0, True))
    ):
        assert not client.get_control_workflow_task_events(
            "workflow-one", "token", after_id=after_id, limit=limit, key=f"invalid-{index}"
        )
    assert not client.get_control_workflow_tasks("../workflow", "token", key="unsafe-id")

    assert manager.requests == []
    assert [failure[2] for failure in failures] == ["invalid_request"] * 7


def test_api_client_caps_graph_responses_and_aborts_inflight_graph_get() -> None:
    _application()
    oversized = FakeReply(b"x" * (256 * 1024 + 1), status=200)
    pending = FakeReply()
    manager = FakeManager([oversized, pending])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    assert client.get_control_workflow_tasks("workflow-one", "token", key="large-tasks")
    oversized.readyRead.emit()
    assert failures == [("large-tasks", 200, "response_too_large")]
    assert oversized.aborted and oversized.deleted
    assert client.get_control_workflow_task_events("workflow-one", "token", key="pending-events")
    client.abort_workflow_request("pending-events")
    assert pending.aborted and pending.deleted


def test_api_client_caps_oversized_graph_event_response() -> None:
    _application()
    oversized = FakeReply(b"x" * (128 * 1024 + 1), status=200)
    manager = FakeManager([oversized])
    client = ApiClient("http://127.0.0.1:18001", manager=manager)
    failures: list[tuple[str, int, str]] = []
    client.workflow_failed.connect(lambda *failure: failures.append(failure))

    assert client.get_control_workflow_task_events("workflow-one", "token", key="large-events")
    oversized.readyRead.emit()

    assert failures == [("large-events", 200, "response_too_large")]
    assert oversized.aborted and oversized.deleted
