from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from codex_bridge.config import BridgeConfig
from codex_bridge.server import create_app


class FakeBridge:
    pass


class FakeRuntime:
    def __init__(self) -> None:
        self.bridge = FakeBridge()

    async def start(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass


def _config(tmp_path) -> BridgeConfig:
    return BridgeConfig(
        host="127.0.0.1",
        port=8000,
        ui_port=8001,
        allowed_roots=(str(tmp_path),),
        allowed_hosts=(),
        allowed_origins=(),
        codex_executable="codex",
        wait_default_seconds=18.0,
        wait_max_seconds=30.0,
        shutdown_grace_seconds=3.0,
    )


@pytest.mark.asyncio
async def test_server_lifecycle_persists_observability_events(tmp_path, monkeypatch) -> None:
    local_app_data = tmp_path / "local-app-data"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    runtime = FakeRuntime()
    app = create_app(_config(tmp_path), runtime_factory=lambda _: runtime)

    async with app.router.lifespan_context(app):
        pass

    log_path = local_app_data / "CodexBridge" / "logs" / "bridge-observability.jsonl"
    console_log_path = local_app_data / "CodexBridge" / "logs" / "console-observability.jsonl"
    assert log_path.exists()
    assert not console_log_path.exists()
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]

    assert [record["event"] for record in records] == [
        "server.start",
        "server.shutdown",
    ]


def test_windows_local_app_data_resolves_separate_bridge_and_console_paths(tmp_path) -> None:
    from codex_bridge.observability import bridge_log_path, console_log_path

    local_app_data = tmp_path / "local-app-data"

    bridge_path = bridge_log_path(
        {"LOCALAPPDATA": str(local_app_data)},
        platform="win32",
    )
    console_path = console_log_path(
        {"LOCALAPPDATA": str(local_app_data)},
        platform="win32",
    )

    assert bridge_path == local_app_data / "CodexBridge" / "logs" / "bridge-observability.jsonl"
    assert console_path == local_app_data / "CodexBridge" / "logs" / "console-observability.jsonl"
    assert bridge_path != console_path


def test_console_thread_list_diagnostics_are_opt_in_and_metadata_only(
    tmp_path, monkeypatch
) -> None:
    from codex_bridge.console.thread_list_diagnostics import (
        THREAD_LIST_DIAGNOSTICS_ENV,
        log_thread_list_diagnostic,
    )
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    monkeypatch.delenv(THREAD_LIST_DIAGNOSTICS_ENV, raising=False)
    log_thread_list_diagnostic(
        "http.response",
        observer=observer,
        request_id="a" * 32,
        list_kind="active",
        running_only=True,
        active_rows=({"thread_id": "thread-off", "state": "in_progress"},),
    )
    assert log_path.read_text(encoding="utf-8") == ""

    monkeypatch.setenv(THREAD_LIST_DIAGNOSTICS_ENV, "1")
    log_thread_list_diagnostic(
        "http.response",
        observer=observer,
        request_id="a" * 32,
        path="/ui-api/threads",
        list_kind="active",
        running_only=True,
        row_count=1,
        active_rows=(
            {
                "thread_id": "thread-on",
                "turn_id": "turn-on",
                "state": "in_progress",
                "preview": "sensitive preview text",
            },
        ),
        preview="sensitive preview text",
        command="sensitive command text",
        authorization="sensitive token text",
    )

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["event"] == "console.thread_list"
    assert records[0]["phase"] == "http.response"
    assert records[0]["request_id"] == "a" * 32
    assert records[0]["active_rows"] == [
        {"thread_id": "thread-on", "turn_id": "turn-on", "state": "in_progress"}
    ]
    text = log_path.read_text(encoding="utf-8")
    assert "sensitive preview text" not in text
    assert "sensitive command text" not in text
    assert "sensitive token text" not in text


def test_windows_runtime_log_paths_share_existing_log_directory(tmp_path) -> None:
    from codex_bridge.observability import (
        bridge_runtime_stderr_log_path,
        bridge_runtime_stdout_log_path,
    )

    local_app_data = tmp_path / "local-app-data"
    environ = {"LOCALAPPDATA": str(local_app_data)}

    stdout_path = bridge_runtime_stdout_log_path(environ, platform="win32")
    stderr_path = bridge_runtime_stderr_log_path(environ, platform="win32")

    log_directory = local_app_data / "CodexBridge" / "logs"
    assert stdout_path == log_directory / "bridge-runtime-stdout.log"
    assert stderr_path == log_directory / "bridge-runtime-stderr.log"


def test_get_observer_uses_console_log_path(tmp_path, monkeypatch) -> None:
    from codex_bridge import observability as observability_module

    local_app_data = tmp_path / "local-app-data"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(observability_module, "_observer", None)

    observer = observability_module.get_observer()

    assert observer.log_path == (
        local_app_data / "CodexBridge" / "logs" / "console-observability.jsonl"
    )


def test_emit_writes_safe_jsonl_record(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    observer = ObservabilityLogger(tmp_path / "observability.jsonl")
    observer.server_start()

    record = json.loads((tmp_path / "observability.jsonl").read_text(encoding="utf-8").strip())

    assert isinstance(record["timestamp"], str)
    assert record["timestamp"].endswith("Z")
    assert record["event"] == "server.start"
    assert isinstance(record["pid"], int)
    assert set(record) == {"timestamp", "event", "pid"}


def test_console_language_startup_is_persisted_early_with_bounded_fields(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    observer.console_language_startup(
        stored_language="ja-JP",
        resolved_language="ja-JP",
        settings_organization="CodexBridge",
        settings_application="Console",
        settings_format="NativeFormat",
        settings_scope="UserScope",
        ui_version="v2",
        build_version="0.1.0",
    )

    record = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert record["event"] == "console.language.startup"
    assert record["stored_language"] == "ja-JP"
    assert record["resolved_language"] == "ja-JP"
    assert record["settings_organization"] == "CodexBridge"
    assert record["settings_application"] == "Console"
    assert record["settings_format"] == "NativeFormat"
    assert record["settings_scope"] == "UserScope"
    assert record["ui_version"] == "v2"
    assert record["build_version"] == "0.1.0"
    assert isinstance(record["pid"], int)
    assert isinstance(record["timestamp"], str)

    observer.console_language_startup(
        stored_language="private-setting-value",
        resolved_language="ja-JP",
        settings_organization="CodexBridge",
        settings_application="Console",
        settings_format="NativeFormat",
        settings_scope="UserScope",
        ui_version="v2",
        build_version="0.1.0",
    )
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 1


def test_workflow_ui_observability_uses_fixed_route_templates_and_request_ids(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger, workflow_ui_route_template

    log_path = tmp_path / "workflow-ui.jsonl"
    observer = ObservabilityLogger(log_path)
    request_id = "a" * 32

    assert (
        workflow_ui_route_template(
            "/ui-api/control/workflow-definitions/private-definition-id/graph", "GET"
        )
        == "/ui-api/control/workflow-definitions/{definition_id}/graph"
    )
    for method in ("GET", "PUT"):
        assert (
            workflow_ui_route_template(
                "/ui-api/control/workflow-definitions/private-definition-id/flow-direction",
                method,
            )
            == "/ui-api/control/workflow-definitions/{definition_id}/flow-direction"
        )
    assert (
        workflow_ui_route_template("/ui-api/control/workflow-definitions/validate", "POST")
        == "/ui-api/control/workflow-definitions/validate"
    )
    assert (
        workflow_ui_route_template("/ui-api/control/workflow-definitions/validate", "GET")
        == "/ui-api/control/workflow-definitions/{definition_id}"
    )
    assert (
        workflow_ui_route_template(
            "/ui-api/control/workflow-runs/run-private/debug/executions/child-private/preview",
            "POST",
        )
        == "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}/preview"
    )

    observer.workflow_ui_request(
        "client",
        request_id=request_id,
        route_template="/ui-api/control/workflows/{workflow_id}",
        method="GET",
        elapsed_ms=4.25,
        status=200,
    )
    observer.workflow_ui_request(
        "client",
        request_id="private-request-id",
        route_template="/ui-api/control/workflows/private-workflow-id",
        method="GET",
        elapsed_ms=4.25,
        status=200,
    )

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["event"] == "workflow.ui.client.request"
    assert records[0]["request_id"] == request_id
    assert records[0]["route_template"] == "/ui-api/control/workflows/{workflow_id}"
    assert records[0]["method"] == "GET"
    assert records[0]["status"] == 200
    assert records[0]["elapsed_ms"] == 4.25


def test_tunnel_observability_records_lifecycle_fields_and_rejects_unlisted_data(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "tunnel.jsonl"
    observer = ObservabilityLogger(log_path)
    supervisor_id = "a" * 32
    observer.tunnel_start(
        supervisor_id=supervisor_id,
        attempt_id=2,
        reason="recovery_timeout",
    )
    observer.tunnel_started(
        supervisor_id=supervisor_id,
        attempt_id=2,
        reason="recovery",
        tunnel_pid=4321,
    )
    observer.tunnel_exit(
        0,
        supervisor_id=supervisor_id,
        attempt_id=2,
        reason="unexpected_exit",
        tunnel_pid=4321,
        process_error="Crashed",
        exit_status="CrashExit",
    )
    observer.tunnel_recovery(
        supervisor_id=supervisor_id,
        attempt_id=2,
        reason="unexpected_exit",
        recovery_delay_ms=1_000,
    )
    observer._emit("tunnel.start", token="private-token", command="private command")

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [record["event"] for record in records] == [
        "tunnel.start",
        "tunnel.started",
        "tunnel.exit",
        "tunnel.recovery",
        "tunnel.start",
    ]
    assert records[0]["supervisor_id"] == supervisor_id
    assert records[0]["attempt_id"] == 2
    assert records[0]["reason"] == "recovery_timeout"
    assert records[1]["tunnel_pid"] == 4321
    assert records[2]["exit_code"] == 0
    assert records[2]["process_error"] == "Crashed"
    assert records[2]["exit_status"] == "CrashExit"
    assert records[3]["recovery_delay_ms"] == 1_000
    assert "token" not in records[4]
    assert "command" not in records[4]


def test_tunnel_observability_omits_invalid_field_types(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "invalid-tunnel.jsonl"
    observer = ObservabilityLogger(log_path)
    observer.tunnel_recovery(
        supervisor_id="bad\nidentifier",
        attempt_id=True,
        reason="unexpected_exit",
        recovery_delay_ms=False,
    )

    record = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert record["event"] == "tunnel.recovery"
    assert "supervisor_id" not in record
    assert "attempt_id" not in record
    assert "recovery_delay_ms" not in record


def test_bridge_recovery_observability_records_identity_endpoints_and_result(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "recovery.jsonl"
    observer = ObservabilityLogger(log_path)
    observer.bridge_recovery_observation(
        "bridge.recovery.terminate_requested",
        reason="managed_process_unresponsive",
        bridge_pid=4321,
        creation_time_100ns=133_800_000_000_000_000,
        launch_generation=7,
        mcp_host="127.0.0.1",
        mcp_port=39101,
        ui_host="127.0.0.1",
        ui_port=39102,
        mcp_listener_state="owned",
        ui_listener_state="owned",
        mcp_listener_pid=4321,
        ui_listener_pid=4321,
        recovery_state="recovering",
        grace_seconds=0.4,
        kill_result="requested",
    )

    record = json.loads(log_path.read_text(encoding="utf-8").strip())

    assert record["event"] == "bridge.recovery.terminate_requested"
    assert record["reason"] == "managed_process_unresponsive"
    assert record["bridge_pid"] == 4321
    assert record["creation_time_100ns"] == 133_800_000_000_000_000
    assert record["launch_generation"] == 7
    assert record["mcp_host"] == "127.0.0.1"
    assert record["mcp_port"] == 39101
    assert record["ui_port"] == 39102
    assert record["mcp_listener_state"] == "owned"
    assert record["kill_result"] == "requested"
    assert not any("token" in key for key in record)


@pytest.mark.asyncio
async def test_mcp_request_records_status_duration_and_protocol_without_payloads(tmp_path) -> None:
    from codex_bridge.observability import MCPObservabilityMiddleware, ObservabilityLogger

    observer = ObservabilityLogger(tmp_path / "observability.jsonl")
    receive_calls = 0

    async def downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope, receive
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": b"prompt body tool args token session_id",
            }
        )

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return {
            "type": "http.request",
            "body": b"request body prompt tool args authorization cookie token",
        }

    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    middleware = MCPObservabilityMiddleware(downstream, observer=observer)
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"prompt=private&session_id=private",
            "headers": [
                (b"mcp-protocol-version", b"2025-06-18"),
                (b"authorization", b"Bearer private-token"),
                (b"cookie", b"private-cookie"),
            ],
        },
        receive,
        send,
    )

    records = [
        json.loads(line)
        for line in (tmp_path / "observability.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    start, end = records
    serialized = json.dumps(records)

    assert receive_calls == 0
    assert messages[0]["status"] == 204
    assert start == {
        "timestamp": start["timestamp"],
        "event": "mcp.request.start",
        "pid": start["pid"],
        "method": "POST",
        "path": "/mcp",
        "protocol_version": "2025-06-18",
    }
    assert end["event"] == "mcp.request.end"
    assert end["status"] == 204
    assert isinstance(end["duration_ms"], (int, float))
    assert "private" not in serialized
    assert "prompt" not in serialized
    assert "tool args" not in serialized
    assert "authorization" not in serialized
    assert "cookie" not in serialized
    assert "token" not in serialized
    assert "session" not in serialized
    assert "body" not in serialized


def test_bridge_status_observations_validate_fixed_fields(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    observer.bridge_status_observation(
        "bridge.status.unavailable",
        reason="app_server_unavailable",
        consecutive_failures=1,
        health_ok=True,
        bridge_ready=True,
        app_server_ready=False,
        managed=True,
        bridge_pid=4321,
    )
    observer.bridge_status_observation(
        "bridge.status.unavailable",
        reason="private reason",
        consecutive_failures=1,
        health_ok=True,
        bridge_ready=False,
        app_server_ready=False,
        managed=True,
        bridge_pid=4321,
    )
    observer.bridge_status_observation(
        "bridge.status.unavailable",
        reason="app_server_unavailable",
        consecutive_failures=True,
        health_ok=False,
        bridge_ready=False,
        app_server_ready=False,
        managed=True,
        bridge_pid=True,
    )

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["event"] == "bridge.status.unavailable"
    assert records[0]["reason"] == "app_server_unavailable"
    assert records[0]["consecutive_failures"] == 1
    assert records[0]["health_ok"] is True
    assert records[0]["bridge_ready"] is True
    assert records[0]["app_server_ready"] is False
    assert records[0]["managed"] is True
    assert records[0]["bridge_pid"] == 4321
    serialized = json.dumps(records)
    assert "private reason" not in serialized
    assert '"prompt"' not in serialized
    assert '"token"' not in serialized


def test_bridge_launch_observation_logs_only_safe_lifecycle_identity(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    observer.bridge_launch_observation(
        "bridge.launch.readiness_soft_timeout",
        reason="readiness_timeout",
        launch_generation=3,
        bridge_pid=4321,
    )
    observer.bridge_launch_observation(
        "bridge.launch.readiness_soft_timeout",
        reason="unlisted detail",
        launch_generation=3,
        bridge_pid=4321,
    )

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]

    assert len(records) == 1
    assert records[0]["event"] == "bridge.launch.readiness_soft_timeout"
    assert records[0]["reason"] == "readiness_timeout"
    assert records[0]["launch_generation"] == 3
    assert records[0]["bridge_pid"] == 4321


@pytest.mark.asyncio
async def test_mcp_exception_and_cancel_are_distinct_and_do_not_log_messages(tmp_path) -> None:
    from codex_bridge.observability import MCPObservabilityMiddleware, ObservabilityLogger

    async def run(failure: BaseException) -> list[dict[str, Any]]:
        observer = ObservabilityLogger(tmp_path / f"{type(failure).__name__}.jsonl")

        async def downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
            del scope, receive, send
            raise failure

        async def send(_message: dict[str, Any]) -> None:
            pass

        middleware = MCPObservabilityMiddleware(downstream, observer=observer)
        with pytest.raises(type(failure)):
            await middleware(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/mcp",
                    "query_string": b"secret=private",
                    "headers": [],
                },
                lambda: {"type": "http.request", "body": b"secret body"},
                send,
            )
        return [
            json.loads(line)
            for line in (tmp_path / f"{type(failure).__name__}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]

    exception_records = await run(RuntimeError("prompt secret-token"))
    cancel_records = await run(asyncio.CancelledError("tool args secret-token"))

    exception_end = exception_records[-1]
    cancel_end = cancel_records[-1]
    assert exception_end["event"] == "mcp.request.end"
    assert exception_end["exception_type"] == "RuntimeError"
    assert "message" not in exception_end
    assert exception_end.get("cancelled") is not True
    assert cancel_end["event"] == "mcp.request.end"
    assert cancel_end["cancelled"] is True
    assert "exception_type" not in cancel_end
    assert "prompt" not in json.dumps(exception_records + cancel_records)
    assert "secret-token" not in json.dumps(exception_records + cancel_records)


def test_observability_storage_failures_are_swallowed(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    def raising_factory(*args: Any, **kwargs: Any) -> logging.Handler:
        del args, kwargs
        raise OSError("cannot create handler")

    observer = ObservabilityLogger(
        tmp_path / "handler-failure.jsonl",
        handler_factory=raising_factory,
    )
    observer.server_start()

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("blocker", encoding="utf-8")
    directory_observer = ObservabilityLogger(blocker / "observability.jsonl")
    directory_observer.server_shutdown()

    class FailingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            del record
            raise OSError("cannot write")

    write_observer = ObservabilityLogger(
        tmp_path / "write-failure.jsonl",
        handler_factory=lambda *args, **kwargs: FailingHandler(),
    )
    write_observer.server_start()


def test_observability_rotates_with_injected_small_limit(tmp_path) -> None:
    from codex_bridge.observability import ObservabilityLogger

    log_path = tmp_path / "observability.jsonl"
    observer = ObservabilityLogger(log_path, max_bytes=100, backup_count=2)

    for _ in range(20):
        observer.server_start()

    rotated = sorted(tmp_path.glob("observability.jsonl*"))
    assert log_path.exists()
    assert (tmp_path / "observability.jsonl.1").exists()
    assert len(rotated) <= 3
