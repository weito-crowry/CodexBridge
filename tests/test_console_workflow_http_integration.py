from __future__ import annotations

import hashlib
import json
import socket
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from codex_bridge.console.api_client import ApiClient
from codex_bridge.observability import ObservabilityLogger

_DEFINITION_ID = "00000000-0000-4000-8000-000000000001"
_TOKEN = "A" * 32
_ETAG_V2 = '"workflow-definition-v2-' + "a" * 64 + '"'


def _application() -> QApplication:
    application = QApplication.instance() or QApplication([])
    assert application is not None
    return application


def _wait_for_workflow_result(
    client: ApiClient,
    key: str,
    start_request: Callable[[], bool],
) -> tuple[str, int, object] | tuple[str, int, str]:
    loop = QEventLoop()
    result: list[tuple[str, int, object] | tuple[str, int, str]] = []

    def succeeded(request_key: str, status: int, payload: object) -> None:
        if request_key == key:
            result.append((request_key, status, payload))
            loop.quit()

    def failed(request_key: str, status: int, error: str) -> None:
        if request_key == key:
            result.append((request_key, status, error))
            loop.quit()

    client.workflow_succeeded.connect(succeeded)
    client.workflow_failed.connect(failed)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    try:
        assert start_request()
        timer.start(3000)
        loop.exec()
    finally:
        timer.stop()
        client.workflow_succeeded.disconnect(succeeded)
        client.workflow_failed.disconnect(failed)
    assert result, f"Qt HTTP request {key} did not complete before the fixture timeout"
    return result[0]


def _server(
    handler_factory: Callable[[], type[BaseHTTPRequestHandler]],
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _close_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_real_qt_http_definition_saves_log_cas_and_response_shape(tmp_path: Path) -> None:
    _application()
    recorded: list[dict[str, Any]] = []
    metadata_version = 2
    revision = 2
    etag = _ETAG_V2

    def make_handler() -> type[BaseHTTPRequestHandler]:
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, _format: str, *args: object) -> None:
                return

            def _json(self, status: int, payload: dict[str, object]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict[str, object]:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                value = json.loads(body.decode("utf-8"))
                assert isinstance(value, dict)
                recorded.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "request_id": self.headers.get("X-CodexBridge-Request-ID"),
                        "if_match": self.headers.get("If-Match"),
                        "body": value,
                    }
                )
                return value

            def do_PATCH(self) -> None:
                nonlocal metadata_version
                value = self._body()
                if value.get("expected_version") != metadata_version:
                    self._json(409, {"error": "metadata_conflict"})
                    return
                metadata_version += 1
                self._json(
                    200,
                    {
                        "definition_id": _DEFINITION_ID,
                        "project_id": value.get("project_id"),
                        "title": value.get("title"),
                        "version": metadata_version,
                        "updated_at": "2026-12-28T00:00:00Z",
                    },
                )

            def do_PUT(self) -> None:
                nonlocal revision, etag
                self._body()
                if self.headers.get("If-Match") != etag:
                    self._json(412, {"error": "definition_precondition_failed"})
                    return
                revision += 1
                etag = (
                    '"workflow-definition-v2-'
                    + hashlib.sha256(str(revision).encode("ascii")).hexdigest()
                    + '"'
                )
                self._json(
                    200,
                    {"definition_id": _DEFINITION_ID, "revision": revision, "etag": etag},
                )

        return Handler

    server, thread = _server(make_handler)
    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path=log_path)
    client = ApiClient(f"http://127.0.0.1:{server.server_port}", observer=observer)
    try:
        metadata = _wait_for_workflow_result(
            client,
            "metadata-save",
            lambda: client.update_control_workflow_definition_metadata(
                _DEFINITION_ID,
                _TOKEN,
                {
                    "project_id": "codexbridge",
                    "title": "日本語の保存タイトル",
                    "expected_version": 2,
                },
                key="metadata-save",
            ),
        )
        assert metadata[0:2] == ("metadata-save", 200)
        assert isinstance(metadata[2], dict)
        assert metadata[2]["version"] == 3

        saved_revision = _wait_for_workflow_result(
            client,
            "revision-save",
            lambda: client.update_control_workflow_definition(
                _DEFINITION_ID,
                _TOKEN,
                {
                    "mutation_request_id": "isolated-qt-http-save",
                    "source_yaml": "document:\n  name: isolated-qt-http-save\n",
                    "max_live_codex_jobs": 1,
                },
                etag=_ETAG_V2,
                key="revision-save",
            ),
        )
        assert saved_revision[0:2] == ("revision-save", 200)
        assert isinstance(saved_revision[2], dict)
        assert saved_revision[2]["revision"] == 3

        stale_metadata = _wait_for_workflow_result(
            client,
            "metadata-stale",
            lambda: client.update_control_workflow_definition_metadata(
                _DEFINITION_ID,
                _TOKEN,
                {"title": "再送を想定した古い版", "expected_version": 2},
                key="metadata-stale",
            ),
        )
        assert stale_metadata == ("metadata-stale", 409, "metadata_conflict")

        stale_revision = _wait_for_workflow_result(
            client,
            "revision-stale",
            lambda: client.update_control_workflow_definition(
                _DEFINITION_ID,
                _TOKEN,
                {
                    "mutation_request_id": "isolated-qt-http-stale",
                    "source_yaml": "document:\n  name: stale\n",
                    "max_live_codex_jobs": 1,
                },
                etag=_ETAG_V2,
                key="revision-stale",
            ),
        )
        assert stale_revision == (
            "revision-stale",
            412,
            "definition_precondition_failed",
        )
    finally:
        client.deleteLater()
        _close_server(server, thread)

    assert [entry["method"] for entry in recorded] == ["PATCH", "PUT", "PATCH", "PUT"]
    assert recorded[0]["path"].endswith(f"/{_DEFINITION_ID}/metadata")
    assert recorded[0]["authorization"] == f"Bearer {_TOKEN}"
    assert recorded[0]["body"] == {
        "project_id": "codexbridge",
        "title": "日本語の保存タイトル",
        "expected_version": 2,
    }
    assert recorded[1]["if_match"] == _ETAG_V2

    fingerprint = hashlib.sha256(_DEFINITION_ID.encode("utf-8")).hexdigest()[:16]
    observations = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    starts = [
        event for event in observations if event["event"] == "workflow.ui.client.request.start"
    ]
    completed = [event for event in observations if event["event"] == "workflow.ui.client.request"]
    assert len(starts) == len(completed) == 4
    for start, done in zip(starts, completed, strict=True):
        assert start["request_id"] == done["request_id"]
        assert start["definition_id_fingerprint"] == fingerprint
        assert done["definition_id_fingerprint"] == fingerprint
    assert starts[0]["expected_version"] == 2
    assert completed[0]["response_fields"] == [
        "definition_id",
        "project_id",
        "title",
        "updated_at",
        "version",
    ]
    assert completed[0]["response_metadata_version"] == 3
    assert completed[0]["response_definition_matches"] is True
    assert starts[1]["if_match_version"] == "v2"
    assert completed[1]["response_revision"] == 3
    assert completed[1]["response_etag_version"] == "v2"
    assert completed[2]["status"] == 409
    assert completed[2]["error_kind"] == "http_error"
    assert completed[3]["status"] == 412
    assert completed[3]["error_kind"] == "http_error"
    log_text = log_path.read_text(encoding="utf-8")
    assert "日本語の保存タイトル" not in log_text


def test_real_qt_http_noop_definition_put_returns_current_revision_ack(tmp_path: Path) -> None:
    _application()
    recorded: list[dict[str, Any]] = []

    def make_handler() -> type[BaseHTTPRequestHandler]:
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, _format: str, *args: object) -> None:
                return

            def do_PUT(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                recorded.append(
                    {
                        "path": self.path,
                        "if_match": self.headers.get("If-Match"),
                        "request_id": self.headers.get("X-CodexBridge-Request-ID"),
                        "body": json.loads(body.decode("utf-8")),
                    }
                )
                if self.headers.get("If-Match") != _ETAG_V2:
                    response = {
                        "error": "definition_precondition_failed",
                    }
                    status = 412
                else:
                    response = {
                        "definition_id": _DEFINITION_ID,
                        "revision": 2,
                        "etag": _ETAG_V2,
                    }
                    status = 200
                response_body = json.dumps(response).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)

        return Handler

    server, thread = _server(make_handler)
    observer = ObservabilityLogger(log_path=tmp_path / "console-observability.jsonl")
    client = ApiClient(f"http://127.0.0.1:{server.server_port}", observer=observer)
    try:
        result = _wait_for_workflow_result(
            client,
            "revision-noop",
            lambda: client.update_control_workflow_definition(
                _DEFINITION_ID,
                _TOKEN,
                {
                    "mutation_request_id": "isolated-qt-http-noop-save",
                    "source_yaml": "document:\n  name: unchanged\n",
                    "max_live_codex_jobs": 1,
                },
                etag=_ETAG_V2,
                key="revision-noop",
            ),
        )
    finally:
        client.deleteLater()
        _close_server(server, thread)

    assert result[0:2] == ("revision-noop", 200)
    assert isinstance(result[2], dict)
    assert result[2] == {
        "definition_id": _DEFINITION_ID,
        "revision": 2,
        "etag": _ETAG_V2,
    }
    assert len(recorded) == 1
    assert recorded[0]["path"].endswith(f"/{_DEFINITION_ID}")
    assert recorded[0]["if_match"] == _ETAG_V2
    assert isinstance(recorded[0]["request_id"], str)

    observations = [
        json.loads(line)
        for line in (tmp_path / "console-observability.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    completed = [event for event in observations if event["event"] == "workflow.ui.client.request"]
    assert len(completed) == 1
    assert completed[0]["status"] == 200
    assert completed[0]["response_revision"] == 2
    assert completed[0]["response_etag_version"] == "v2"


def test_real_qt_http_incomplete_success_body_keeps_transport_error(tmp_path: Path) -> None:
    _application()

    def make_handler() -> type[BaseHTTPRequestHandler]:
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, _format: str, *args: object) -> None:
                return

            def do_PATCH(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "128")
                self.end_headers()
                self.wfile.write(b'{"definition_id":')
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

        return Handler

    server, thread = _server(make_handler)
    observer = ObservabilityLogger(log_path=tmp_path / "console-observability.jsonl")
    client = ApiClient(f"http://127.0.0.1:{server.server_port}", observer=observer)
    try:
        result = _wait_for_workflow_result(
            client,
            "metadata-partial",
            lambda: client.update_control_workflow_definition_metadata(
                _DEFINITION_ID,
                _TOKEN,
                {"title": "isolation", "expected_version": 2},
                key="metadata-partial",
            ),
        )
    finally:
        client.deleteLater()
        _close_server(server, thread)

    assert result[0:2] == ("metadata-partial", 200)
    assert result[2] in {"network_error", "timeout"}
