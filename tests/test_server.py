from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
import uvicorn
from mcp import ClientSession, MCPError, types
from mcp.server.lowlevel import Server as LowLevelServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from starlette.datastructures import Headers

import codex_bridge.server as server_module
from codex_bridge.allowed_roots import AllowedRootsRegistry
from codex_bridge.config import (
    BridgeConfig,
    ConfigurationError,
    ExecutionTargetConfig,
    GitHubMcpConfig,
    McpEventsConfig,
)
from codex_bridge.paths import PathPolicyError
from codex_bridge.server import build_runtime, create_app, prepare_config
from codex_bridge.workflows.manager import WorkflowShutdownReport, WorkflowWorkerManager


@dataclass
class FakeBridge:
    error: Exception | None = None
    start_count: int = 0
    start_options: dict[str, Any] | None = None
    thread_options: dict[str, Any] | None = None

    async def start(
        self,
        _cwd: str,
        _prompt: str,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox_mode: str | None = None,
        approvals_reviewer: str = "auto_review",
        title: str | None = None,
    ) -> dict[str, Any]:
        self.start_count += 1
        self.start_options = {
            "model": model,
            "reasoning_effort": reasoning_effort,
            "sandbox_mode": sandbox_mode,
            "approvals_reviewer": approvals_reviewer,
            "title": title,
        }
        if self.error is not None:
            raise self.error
        return {"ok": True}

    async def model_capabilities(self) -> dict[str, Any]:
        return {
            "models": [
                {
                    "model": "test-model",
                    "display_name": "Test model",
                    "description": None,
                    "reasoning_efforts": [{"id": "effort-a", "description": None}],
                    "default_reasoning_effort": "effort-a",
                }
            ],
            "defaults": {"model": "test-model", "reasoning_effort": "effort-a"},
            "execution_modes": [
                {"id": "inherit", "display_name": "Default"},
                {"id": "danger-full-access", "display_name": "Full access"},
            ],
        }

    async def threads(
        self,
        thread_id: str | None = None,
        *,
        include_history: bool = False,
        limit: int = 20,
        cursor: str | None = None,
        running_only: bool = False,
    ) -> dict[str, Any]:
        self.thread_options = {
            "thread_id": thread_id,
            "include_history": include_history,
            "limit": limit,
            "cursor": cursor,
            "running_only": running_only,
        }
        return {"threads": [], "next_cursor": None}


class FakeRuntime:
    def __init__(self) -> None:
        self.bridge = FakeBridge()
        self.start_count = 0
        self.shutdown_count = 0

    async def start(self) -> None:
        self.start_count += 1

    async def shutdown(self) -> None:
        self.shutdown_count += 1


class FakeWorkflowService:
    def __init__(self) -> None:
        self.terminal_publisher = None

    def set_terminal_publisher(self, publisher) -> None:
        self.terminal_publisher = publisher


class FakeRemoteProvider:
    def __init__(self, settings: GitHubMcpConfig) -> None:
        self.config = settings
        self.upstream_tools = (
            types.Tool(name="get_file_contents", inputSchema={"type": "object"}),
        )
        self.start_count = 0
        self.close_count = 0

    async def start(self) -> None:
        self.start_count += 1

    async def close(self) -> None:
        self.close_count += 1

    async def call_tool(self, _name: str, _arguments: dict[str, Any]):
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])


class ProbeSession:
    def __init__(self, client_capabilities: types.ClientCapabilities | None = None) -> None:
        self.protocol_version = "2026-07-28"
        self.client_capabilities = client_capabilities
        self.progress_attempts: list[tuple[float, float | None, str | None]] = []

    async def report_progress(
        self, progress: float, total: float | None, message: str | None
    ) -> None:
        self.progress_attempts.append((progress, total, message))


def probe_context(
    meta: dict[str, Any] | None = None,
    client_capabilities: types.ClientCapabilities | None = None,
    request: Any = None,
) -> tuple[Context, ProbeSession]:
    session = ProbeSession(client_capabilities)
    request_context = SimpleNamespace(
        meta=meta,
        protocol_version="2026-07-28",
        session=session,
        request=request,
    )
    return Context(request_context=request_context), session


def config(tmp_path) -> BridgeConfig:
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


def test_server_shutdown_budget_replaces_the_manager_grace_slot(tmp_path) -> None:
    settings = config(tmp_path)

    assert server_module._shutdown_budget(settings) == 76.5
    assert (
        server_module._shutdown_budget(
            replace(settings, shutdown_grace_seconds=7.0),
            manager_budget_seconds=23.0,
        )
        == 79.0
    )


def test_prepare_config_keeps_cli_codex_before_process_environment(tmp_path, monkeypatch) -> None:
    cli_executable = tmp_path / "cli-codex.exe"
    env_executable = tmp_path / "env-codex.exe"
    cli_executable.write_bytes(b"")
    env_executable.write_bytes(b"")
    monkeypatch.setenv("CODEX_BRIDGE_CODEX_EXECUTABLE", str(env_executable))

    settings = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),),
        explicit_codex_executable=str(cli_executable),
        environ={},
        config_data={},
    )

    prepared = prepare_config(settings)

    assert prepared.codex_executable == str(cli_executable)


@pytest.mark.asyncio
async def test_run_server_uses_configured_graceful_timeout_and_shared_log_format(
    tmp_path, monkeypatch
) -> None:
    settings = config(tmp_path)
    captured: dict[str, Any] = {}

    class FakeServer:
        def __init__(self, uvicorn_config: uvicorn.Config) -> None:
            self.config = uvicorn_config
            self.should_exit = False

        async def serve(self) -> None:
            return None

    monkeypatch.setattr(server_module, "prepare_config", lambda value: value)
    monkeypatch.setattr(
        server_module,
        "create_app",
        lambda _config, shutdown_callback, lifespan_failure_callback=None: captured.setdefault(
            "callback", shutdown_callback
        ),
    )
    monkeypatch.setattr(server_module, "configure_logging", lambda: None, raising=False)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    original_init = uvicorn.Config.__init__

    def capture_config(self: uvicorn.Config, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        captured["config"] = self

    monkeypatch.setattr(uvicorn.Config, "__init__", capture_config)

    await server_module.run_server(settings)

    config_used = captured["config"]
    assert config_used.timeout_graceful_shutdown == settings.shutdown_grace_seconds
    assert config_used.log_config is None


@pytest.mark.asyncio
async def test_run_server_raises_after_lifespan_failure_requests_exit(
    tmp_path, monkeypatch
) -> None:
    settings = config(tmp_path)
    captured: dict[str, Any] = {}

    class FakeServer:
        def __init__(self, _uvicorn_config: uvicorn.Config) -> None:
            self.should_exit = False

        async def serve(self) -> None:
            captured["failure_callback"]("active", "RuntimeError")

    def capture_app(
        _config: BridgeConfig,
        *,
        shutdown_callback,
        lifespan_failure_callback,
    ) -> object:
        captured["shutdown_callback"] = shutdown_callback
        captured["failure_callback"] = lifespan_failure_callback
        return object()

    monkeypatch.setattr(server_module, "prepare_config", lambda value: value)
    monkeypatch.setattr(server_module, "create_app", capture_app)
    monkeypatch.setattr(server_module, "configure_logging", lambda: None, raising=False)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)

    with pytest.raises(RuntimeError, match="lifespan failed"):
        await server_module.run_server(settings)


def test_server_registers_twenty_native_tools_plus_local_probe_tools(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)

    names = {tool.name for tool in app.state.mcp_server._tool_manager.list_tools()}

    probe_names = names & {
        "mcp_tasks_probe",
        "mcp_long_wait_probe",
        "mcp_long_wait_progress_probe",
        "mcp_progress_token_probe",
        "mcp_request_headers_probe",
        "command_execute_probe",
    }
    assert len(probe_names) == 6
    assert len(names - probe_names) == 20
    assert names - probe_names == {
        "codex_targets",
        "codex_start",
        "codex_continue",
        "codex_wait",
        "codex_steer",
        "codex_approval",
        "codex_user_input",
        "codex_interrupt",
        "codex_threads",
        "codex_status",
        "codex_final_answer",
        "codex_setup",
        "codex_setup_capabilities",
        "codex_setup_confirm",
        "file_read",
        "directory_list",
        "file_search",
        "git_status",
        "git_diff",
        "file_put",
    }


@pytest.mark.asyncio
async def test_mcp_tasks_probe_reports_capability_advertisements_without_starting_codex(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_tasks_probe"
    )
    absent_context, _ = probe_context()

    absent = await tool.fn(absent_context)

    assert absent["protocol_version"] == "2026-07-28"
    assert absent["tasks_extension_id"] == "io.modelcontextprotocol/tasks"
    assert absent["tasks_extension_advertised"] is False
    assert type(absent["tasks_extension_advertised"]) is bool
    assert absent["legacy_tasks_capability_advertised"] is False
    assert type(absent["legacy_tasks_capability_advertised"]) is bool
    assert absent["client_capabilities"] is None

    capabilities = types.ClientCapabilities(
        extensions={"io.modelcontextprotocol/tasks": {}},
        tasks=types.ClientTasksCapability(),
    )
    advertised_context, _ = probe_context(client_capabilities=capabilities)
    advertised = await tool.fn(advertised_context)

    assert advertised["tasks_extension_advertised"] is True
    assert advertised["legacy_tasks_capability_advertised"] is True
    assert advertised["client_capabilities"]["extensions"] == {"io.modelcontextprotocol/tasks": {}}
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_command_execute_probe_runs_only_fixed_bounded_command_without_codex(
    tmp_path, monkeypatch
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "command_execute_probe"
    )
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args[0], 0, "git version 2.50.0\n", "")

    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    result = await tool.fn()

    assert calls == [
        (
            (["git", "--version"],),
            {"capture_output": True, "text": True, "timeout": 5, "check": False},
        )
    ]
    assert result["command"] == ["git", "--version"]
    assert result["returncode"] == 0
    assert result["stdout"] == "git version 2.50.0\n"
    assert result["stderr"] == ""
    assert result["timed_out"] is False
    assert result["codex_invoked"] is False
    assert 0 <= result["elapsed_seconds"] <= 5
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_command_execute_probe_reports_nonzero_and_caps_output(tmp_path, monkeypatch) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "command_execute_probe"
    )

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(args[0], 7, "x" * 10000, "failed")

    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    result = await tool.fn()

    assert result["returncode"] == 7
    assert len(result["stdout"]) <= 4096
    assert result["stdout_truncated"] is True
    assert result["stderr"] == "failed"
    assert result["timed_out"] is False
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_command_execute_probe_reports_timeout_without_codex(tmp_path, monkeypatch) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "command_execute_probe"
    )

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        raise subprocess.TimeoutExpired(args[0], timeout=5, output="started", stderr="")

    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    result = await tool.fn()

    assert result["returncode"] is None
    assert result["stdout"] == "started"
    assert result["timed_out"] is True
    assert result["codex_invoked"] is False
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_long_wait_probe_completes_without_starting_codex(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_long_wait_probe"
    )

    result = await tool.fn(seconds=1)

    assert result["probe"] == "mcp_long_wait_probe"
    assert result["status"] == "completed"
    assert result["requested_seconds"] == 1
    assert result["elapsed_seconds"] >= 1
    assert result["codex_invoked"] is False
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_long_wait_progress_probe_completes_without_progress_token_or_codex(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_long_wait_progress_probe"
    )
    context, session = probe_context(meta={})

    result = await tool.fn(seconds=1, interval_seconds=1, ctx=context)

    assert result["status"] == "completed"
    assert result["requested_seconds"] == 1
    assert result["interval_seconds"] == 1
    assert result["elapsed_seconds"] >= 1
    assert result["progress_token_present"] is False
    assert result["progress_token_type"] is None
    assert result["notifications_attempted"] == 2
    assert len(session.progress_attempts) == 2
    assert result["codex_invoked"] is False
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_progress_token_probe_omits_raw_request_metadata_values(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_progress_token_probe"
    )
    capabilities = types.ClientCapabilities(extensions={"example-safe-capability": {}})
    context, _ = probe_context(
        meta={
            "io.modelcontextprotocol/clientInfo": {
                "name": "openai-mcp",
                "version": "1.0.0",
                "secret": "DO_NOT_LEAK",
            },
            "progress_token": "secret-progress-token",
            "openai/session": "secret-session",
            "openai/subject": "secret-subject",
            "openai/organization": "secret-org",
            "openai/userLocation": {
                "city": "Secret City",
                "country": "Secret Country",
                "coordinates": "SECRET_COORDINATES",
            },
            "user/custom": "secret-custom-value",
            "locale": "ja-JP",
            "timezone": "Asia/Tokyo",
            "timezone_offset_minutes": 540,
        },
        client_capabilities=capabilities,
    )

    result = await tool.fn(context)
    serialized = json.dumps(result, sort_keys=True)

    assert set(result) == {
        "probe",
        "progress_token_present",
        "progress_token_type",
        "request_meta_keys",
        "protocol_version",
        "client_info",
        "client_capabilities",
        "locale",
        "timezone",
        "timezone_offset_minutes",
        "codex_invoked",
    }
    assert result["probe"] == "mcp_progress_token_probe"
    assert result["progress_token_present"] is True
    assert result["progress_token_type"] == "str"
    assert result["request_meta_keys"] == [
        "io.modelcontextprotocol/clientInfo",
        "locale",
        "openai/organization",
        "openai/session",
        "openai/subject",
        "openai/userLocation",
        "progress_token",
        "timezone",
        "timezone_offset_minutes",
        "user/custom",
    ]
    assert result["protocol_version"] == "2026-07-28"
    assert result["client_info"] == {"name": "openai-mcp", "version": "1.0.0"}
    assert result["client_capabilities"]["extensions"] == {"example-safe-capability": {}}
    assert result["locale"] == "ja-JP"
    assert result["timezone"] == "Asia/Tokyo"
    assert result["timezone_offset_minutes"] == 540
    assert result["codex_invoked"] is False
    for sensitive_value in (
        "secret-progress-token",
        "secret-session",
        "secret-subject",
        "secret-org",
        "Secret City",
        "Secret Country",
        "SECRET_COORDINATES",
        "secret-custom-value",
        "DO_NOT_LEAK",
    ):
        assert sensitive_value not in serialized
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_progress_token_probe_omits_absent_or_malformed_client_info(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_progress_token_probe"
    )
    client_info_values = (
        None,
        "invalid",
        {"name": 123, "version": ["x"]},
        {"name": "openai-mcp", "version": 1},
    )

    for client_info in client_info_values:
        meta = {} if client_info is None else {"io.modelcontextprotocol/clientInfo": client_info}
        context, _ = probe_context(meta=meta)

        result = await tool.fn(context)

        assert result["client_info"] is None


@pytest.mark.asyncio
async def test_mcp_request_headers_probe_reports_standard_headers_without_starting_codex(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_request_headers_probe"
    )
    context, _ = probe_context(
        request=SimpleNamespace(
            headers=Headers(
                {
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": "mcp_request_headers_probe",
                }
            )
        )
    )

    result = await tool.fn(context)

    assert result["probe"] == "mcp_request_headers_probe"
    assert result["transport_request_available"] is True
    assert result["mcp_protocol_version_header"] == "2026-07-28"
    assert result["mcp_method_header"] == "tools/call"
    assert result["mcp_name_header"] == "mcp_request_headers_probe"
    assert result["mcp_session_id_present"] is False
    assert result["protocol_version_from_context"] == "2026-07-28"
    assert result["protocol_version_matches_context"] is True
    assert result["method_matches_tools_call"] is True
    assert result["name_matches_probe"] is True
    assert result["codex_invoked"] is False
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_request_headers_probe_matches_header_names_case_insensitively(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_request_headers_probe"
    )
    context, _ = probe_context(
        request=SimpleNamespace(
            headers=Headers(
                {
                    "mCp-pRoToCoL-vErSiOn": "2026-07-28",
                    "MCP-METHOD": "tools/call",
                    "mCp-NaMe": "mcp_request_headers_probe",
                }
            )
        )
    )

    result = await tool.fn(context)

    assert result["mcp_protocol_version_header"] == "2026-07-28"
    assert result["mcp_method_header"] == "tools/call"
    assert result["mcp_name_header"] == "mcp_request_headers_probe"
    assert result["protocol_version_matches_context"] is True
    assert result["method_matches_tools_call"] is True
    assert result["name_matches_probe"] is True
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_request_headers_probe_reports_session_header_presence_without_value(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_request_headers_probe"
    )
    context, _ = probe_context(
        request=SimpleNamespace(headers=Headers({"Mcp-Session-Id": "SECRET_SESSION_VALUE"}))
    )

    result = await tool.fn(context)
    serialized = json.dumps(result, sort_keys=True)

    assert result["transport_request_available"] is True
    assert result["mcp_session_id_present"] is True
    assert "SECRET_SESSION_VALUE" not in serialized
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_request_headers_probe_omits_unrelated_sensitive_headers(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_request_headers_probe"
    )
    context, _ = probe_context(
        request=SimpleNamespace(
            headers=Headers(
                {
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": "mcp_request_headers_probe",
                    "Authorization": "Bearer SUPER_SECRET",
                    "Cookie": "SECRET_COOKIE",
                    "X-Forwarded-For": "1.2.3.4",
                    "OpenAI-Secret-Test": "DO_NOT_LEAK",
                    "Host": "secret.example",
                    "Origin": "https://secret.example",
                    "User-Agent": "secret-agent",
                    "Cloudflare-Trace-Id": "SECRET_CF_ID",
                }
            )
        )
    )

    result = await tool.fn(context)
    serialized = json.dumps(result, sort_keys=True)

    for sensitive_value in (
        "SUPER_SECRET",
        "SECRET_COOKIE",
        "1.2.3.4",
        "DO_NOT_LEAK",
        "secret.example",
        "secret-agent",
        "SECRET_CF_ID",
    ):
        assert sensitive_value not in serialized
    assert "authorization" not in serialized.lower()
    assert "cookie" not in serialized.lower()
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_request_headers_probe_returns_empty_observations_without_request(
    tmp_path,
) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_request_headers_probe"
    )

    for request in (None, SimpleNamespace(), SimpleNamespace(headers=None)):
        context, _ = probe_context(request=request)

        result = await tool.fn(context)

        assert result["transport_request_available"] is False
        assert result["mcp_protocol_version_header"] is None
        assert result["mcp_method_header"] is None
        assert result["mcp_name_header"] is None
        assert result["mcp_session_id_present"] is False
        assert result["protocol_version_from_context"] == "2026-07-28"
        assert result["protocol_version_matches_context"] is None
        assert result["method_matches_tools_call"] is None
        assert result["name_matches_probe"] is None
        assert result["codex_invoked"] is False

    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_mcp_request_headers_probe_sanitizes_malformed_values(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "mcp_request_headers_probe"
    )
    context, _ = probe_context(
        request=SimpleNamespace(
            headers={
                "MCP-Protocol-Version": "v" * 129,
                "Mcp-Method": "tools/call\r\nAuthorization: Bearer NEVER_ECHO",
                "Mcp-Name": "mcp_request_headers_probe\x00bad",
            }
        )
    )

    result = await tool.fn(context)
    serialized = json.dumps(result, sort_keys=True)

    assert result["transport_request_available"] is True
    assert result["mcp_protocol_version_header"] is None
    assert result["mcp_method_header"] is None
    assert result["mcp_name_header"] is None
    assert result["protocol_version_matches_context"] is False
    assert result["method_matches_tools_call"] is False
    assert result["name_matches_probe"] is False
    assert "NEVER_ECHO" not in serialized
    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_server_uses_low_level_router_for_wire_tools_list(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)

    assert app.state.mcp_lowlevel_server.get_request_handler("tools/list") is not None
    assert app.state.mcp_lowlevel_server.get_request_handler("tools/call") is not None

    async with app.router.lifespan_context(app):
        result = await app.state.mcp_router.list_tools(None, None)

    native_names = [tool.name for tool in app.state.mcp_server._tool_manager.list_tools()]
    assert [tool.name for tool in result.tools] == native_names


def test_mcp_events_disabled_does_not_register_handlers_or_initialize_database(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())

    assert app.state.mcp_events is None
    assert app.state.mcp_lowlevel_server.get_request_handler("events/list") is None
    assert app.state.mcp_lowlevel_server.get_request_handler("events/subscribe") is None
    assert app.state.mcp_lowlevel_server.get_request_handler("events/unsubscribe") is None
    assert not (tmp_path / "events.sqlite3").exists()


@pytest.mark.asyncio
async def test_mcp_events_discovery_adds_capability_without_replacing_tools(tmp_path) -> None:
    settings = replace(
        config(tmp_path),
        mcp_events=McpEventsConfig(enabled=True, db_path=tmp_path / "events.sqlite3"),
    )
    app = create_app(settings, runtime_factory=lambda _: FakeRuntime())
    wire = app.state.mcp_lowlevel_server
    event_methods = ("events/list", "events/subscribe", "events/unsubscribe")
    assert all(wire.get_request_handler(method) is not None for method in event_methods)

    discovery_entry = wire.get_request_handler("server/discover")
    assert discovery_entry is not None and discovery_entry.handler is not None
    result = await discovery_entry.handler(
        SimpleNamespace(protocol_version="2026-07-28"), types.RequestParams()
    )
    serialized = result.model_dump(mode="json", by_alias=True, exclude_none=True)

    assert serialized["resultType"] == "complete"
    assert "2026-07-28" in serialized["supportedVersions"]
    assert serialized["capabilities"]["events"] == {}
    assert serialized["capabilities"]["tools"] == {"listChanged": False}
    assert app.state.mcp_events is not None
    assert not (tmp_path / "events.sqlite3").exists()


@pytest.mark.asyncio
async def test_mcp_events_lifecycle_initializes_database_and_stops_worker(tmp_path) -> None:
    settings = replace(
        config(tmp_path),
        mcp_events=McpEventsConfig(enabled=True, db_path=tmp_path / "events.sqlite3"),
    )
    runtime = FakeRuntime()
    runtime.workflow_service = FakeWorkflowService()
    app = create_app(settings, runtime_factory=lambda _: runtime)
    native_tools = {tool.name for tool in app.state.mcp_server._tool_manager.list_tools()}

    assert not (tmp_path / "events.sqlite3").exists()
    async with app.router.lifespan_context(app):
        events = app.state.mcp_events
        assert events is not None
        assert (tmp_path / "events.sqlite3").exists()
        assert events.worker._task is not None
        assert callable(runtime.workflow_service.terminal_publisher)
        published: list[tuple[str, str, str, str]] = []
        events.publish_terminal = lambda target_id, thread_id, turn_id, status: published.append(
            (target_id, thread_id, turn_id, status)
        )
        runtime.workflow_service.terminal_publisher(
            "codexbridge-workflow-run:v1:workflow-id",
            "codexbridge-workflow-turn:v1:run-id",
            "failed",
        )
        local_target_id = next(target.id for target in settings.targets if target.kind == "local")
        assert published == [
            (
                local_target_id,
                "codexbridge-workflow-run:v1:workflow-id",
                "codexbridge-workflow-turn:v1:run-id",
                "failed",
            )
        ]
        result = await app.state.mcp_router.list_tools(None, None)
        assert {tool.name for tool in result.tools} == native_tools
        assert not {"events/list", "events/subscribe", "events/unsubscribe"} & native_tools

    assert events.worker._task is None
    assert runtime.shutdown_count == 1


@pytest.mark.asyncio
async def test_wire_server_lists_file_tools_and_calls_fixed_probe(tmp_path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    readable_file = tmp_path / "hello.txt"
    readable_file.write_bytes("日本語 file read\n".encode())
    runtime = FakeRuntime()
    settings = replace(config(tmp_path), file_put_dir=str(inbox))
    app = create_app(settings, runtime_factory=lambda _: runtime)
    lowlevel = app.state.mcp_lowlevel_server
    initialization = lowlevel.create_initialization_options()

    async with app.router.lifespan_context(app):
        client_to_server_send, client_to_server_receive = anyio.create_memory_object_stream(0)
        server_to_client_send, server_to_client_receive = anyio.create_memory_object_stream(0)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                lowlevel.run,
                client_to_server_receive,
                server_to_client_send,
                initialization,
            )
            async with ClientSession(server_to_client_receive, client_to_server_send) as client:
                await client.initialize()
                listed = await client.list_tools()
                names = {tool.name for tool in listed.tools}
                assert {
                    "file_read",
                    "directory_list",
                    "file_search",
                    "git_status",
                    "git_diff",
                    "file_put",
                    "command_execute_probe",
                } <= names

                read_result = await client.call_tool("file_read", {"path": str(readable_file)})
                assert read_result.is_error is False
                assert read_result.structured_content["text"] == "日本語 file read\n"

                put_result = await client.call_tool(
                    "file_put", {"filename": "転送.txt", "content": "UTF-8 inbox\n"}
                )
                assert put_result.is_error is False
                assert put_result.structured_content["ok"] is True
                assert (inbox / "転送.txt").read_text(encoding="utf-8") == "UTF-8 inbox\n"

                result = await client.call_tool("command_execute_probe", {})

                assert result.is_error is False
                assert result.structured_content["returncode"] == 0
                assert result.structured_content["stdout"].startswith("git version ")
                assert result.structured_content["codex_invoked"] is False
            task_group.cancel_scope.cancel()

    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_unknown_tool_is_invalid_params_at_low_level_client_boundary(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)

    async with app.router.lifespan_context(app):
        client_to_server_send, client_to_server_receive = anyio.create_memory_object_stream(0)
        server_to_client_send, server_to_client_receive = anyio.create_memory_object_stream(0)
        wire_server: LowLevelServer = app.state.mcp_lowlevel_server

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                wire_server.run,
                client_to_server_receive,
                server_to_client_send,
                wire_server.create_initialization_options(),
            )
            async with ClientSession(server_to_client_receive, client_to_server_send) as client:
                await client.initialize()
                with pytest.raises(MCPError) as exc_info:
                    await client.call_tool("missing", {})

                assert exc_info.value.code == types.INVALID_PARAMS
                assert exc_info.value.code != types.INTERNAL_ERROR
                assert "missing" in exc_info.value.message
            task_group.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_enabled_github_mount_starts_before_runtime_and_closes_afterwards(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakeRuntime()
    settings = replace(
        config(tmp_path),
        github_mcp=GitHubMcpConfig(enabled=True, pat="secret"),
    )
    provider = FakeRemoteProvider(settings.github_mcp)
    shutdown_timeouts: list[float] = []

    def remote_provider_factory(_settings, *, shutdown_timeout: float) -> FakeRemoteProvider:
        shutdown_timeouts.append(shutdown_timeout)
        return provider

    monkeypatch.setattr("codex_bridge.server.RemoteMcpProvider", remote_provider_factory)
    app = create_app(settings, runtime_factory=lambda _: runtime)
    assert shutdown_timeouts == [settings.shutdown_grace_seconds]

    async with app.router.lifespan_context(app):
        assert provider.start_count == 1
        assert runtime.start_count == 1
        result = await app.state.mcp_router.list_tools(None, None)
        assert "github_get_file_contents" in {tool.name for tool in result.tools}

    assert provider.close_count == 1
    assert runtime.shutdown_count == 1


@pytest.mark.asyncio
async def test_lifespan_closes_remote_provider_after_runtime_shutdown_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = replace(
        config(tmp_path),
        github_mcp=GitHubMcpConfig(enabled=True, pat="fixture-secret"),
    )
    provider = FakeRemoteProvider(settings.github_mcp)

    class BrokenRuntime(FakeRuntime):
        async def shutdown(self) -> None:
            self.shutdown_count += 1
            raise RuntimeError("runtime shutdown fixture failure")

    runtime = BrokenRuntime()
    monkeypatch.setattr(
        "codex_bridge.server.RemoteMcpProvider",
        lambda _settings, *, shutdown_timeout: provider,
    )
    app = create_app(settings, runtime_factory=lambda _: runtime)

    with pytest.raises(BaseExceptionGroup) as error_group:
        async with app.router.lifespan_context(app):
            pass

    assert error_group.value.subgroup(RuntimeError) is not None
    assert provider.start_count == 1
    assert provider.close_count == 1
    assert runtime.shutdown_count == 1
    assert app.state.runtime is None
    assert app.state.bridge is None


def test_server_publishes_codex_delegation_instructions(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)

    instructions = app.state.mcp_server.instructions

    assert instructions is not None
    for anchor in (
        "delegation interface",
        "codex_start",
        "codex_wait",
        "state=in_progress",
        "codex_continue",
        "codex_steer",
        "approved specification",
        "final review",
        "codex_targets",
        "Never infer a target",
        "thread_id carries routing affinity",
        "ユーザーに選択を求めて",
        "codex_setup",
        "confirmed target/model/reasoning",
        "approvals_reviewer",
        "Auto-review",
    ):
        assert anchor in instructions

    initialization_options = app.state.mcp_server._lowlevel_server.create_initialization_options()
    assert initialization_options.instructions == instructions


@pytest.mark.asyncio
async def test_execution_target_tool_schemas_are_explicit_and_optional(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())
    tools = {tool.name: tool for tool in await app.state.mcp_server.list_tools()}

    assert "codex_targets" in tools
    assert "target_id" in tools["codex_start"].input_schema["properties"]
    assert "target_id" not in tools["codex_start"].input_schema.get("required", [])
    assert tools["codex_start"].input_schema["properties"]["title"]["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]
    assert "title" not in tools["codex_start"].input_schema.get("required", [])
    assert tools["codex_start"].input_schema["properties"]["approvals_reviewer"]["enum"] == [
        "auto_review",
        "user",
    ]
    assert tools["codex_setup_confirm"].input_schema["properties"]["approvals_reviewer"][
        "enum"
    ] == ["auto_review", "user"]
    assert "target_id" in tools["codex_threads"].input_schema["properties"]
    assert "target_id" not in tools["codex_threads"].input_schema.get("required", [])
    assert tools["codex_threads"].input_schema["properties"]["running_only"]["type"] == "boolean"
    assert "running_only" not in tools["codex_threads"].input_schema.get("required", [])
    limit_schema = tools["codex_threads"].input_schema["properties"]["limit"]
    assert "minimum" not in limit_schema
    assert "maximum" not in limit_schema
    assert "running_only" in limit_schema["description"]
    assert "1-100" in limit_schema["description"]
    assert "does not cap" in limit_schema["description"]
    assert tools["codex_threads"].description is not None
    assert "overflow" in tools["codex_threads"].description.casefold()


@pytest.mark.asyncio
async def test_codex_threads_forwards_running_only_to_local_bridge(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_threads"
    )

    async with app.router.lifespan_context(app):
        result = await tool.fn(running_only=True)

    assert result["threads"] == []
    assert runtime.bridge.thread_options == {
        "thread_id": None,
        "include_history": False,
        "limit": 100,
        "cursor": None,
        "running_only": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("history_mode_field", ["historyMode", "history_mode"])
async def test_codex_threads_mcp_history_cursor_round_trips_without_changing_list_cursors(
    tmp_path, monkeypatch, history_mode_field
) -> None:
    runtime = FakeRuntime()
    turn_cursor = json.dumps({"opaque": "turn-page-two"}, separators=(",", ":"))
    backwards_cursor = json.dumps({"opaque": "turn-page-one"}, separators=(",", ":"))
    item_cursor = json.dumps({"opaque": "item-page-two"}, separators=(",", ":"))
    history_calls: list[str | None] = []
    list_calls: list[str | None] = []

    async def paginated_threads(
        thread_id: str | None = None,
        *,
        include_history: bool = False,
        limit: int = 20,
        cursor: str | None = None,
        running_only: bool = False,
    ) -> dict[str, Any]:
        del limit, running_only
        if not include_history:
            list_calls.append(cursor)
            return {"threads": [], "next_cursor": "normal-list-next", "backwards_cursor": None}
        history_calls.append(cursor)
        return {
            "thread": {
                "id": thread_id,
                history_mode_field: "paginated",
                "turns": [
                    {
                        "id": "turn-page-two" if cursor else "turn-page-one",
                        "items_next_cursor": item_cursor,
                    }
                ],
            },
            "next_cursor": None if cursor else turn_cursor,
            "backwards_cursor": None if cursor else backwards_cursor,
            "truncated": cursor is None,
        }

    monkeypatch.setattr(runtime.bridge, "threads", paginated_threads)
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    lowlevel = app.state.mcp_lowlevel_server
    initialization = lowlevel.create_initialization_options()

    async with app.router.lifespan_context(app):
        client_to_server_send, client_to_server_receive = anyio.create_memory_object_stream(0)
        server_to_client_send, server_to_client_receive = anyio.create_memory_object_stream(0)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                lowlevel.run,
                client_to_server_receive,
                server_to_client_send,
                initialization,
            )
            async with ClientSession(server_to_client_receive, client_to_server_send) as client:
                await client.initialize()
                first = await client.call_tool(
                    "codex_threads",
                    {"thread_id": "paginated-thread", "include_history": True, "limit": 1},
                )
                assert first.is_error is False
                first_data = first.structured_content
                next_cursor = first_data["next_cursor"]
                assert isinstance(next_cursor, str)
                assert next_cursor.startswith(server_module._MCP_HISTORY_CURSOR_PREFIX)
                assert first_data["backwards_cursor"] == backwards_cursor
                assert first_data["thread"]["turns"][0]["items_next_cursor"] == item_cursor

                second = await client.call_tool(
                    "codex_threads",
                    {
                        "thread_id": "paginated-thread",
                        "include_history": True,
                        "limit": 1,
                        "cursor": next_cursor,
                    },
                )
                assert second.is_error is False
                assert second.structured_content["thread"]["turns"][0]["id"] == "turn-page-two"

                normal = await client.call_tool(
                    "codex_threads", {"limit": 1, "cursor": "normal-list-cursor"}
                )
                assert normal.is_error is False
                assert normal.structured_content["next_cursor"] == "normal-list-next"
            task_group.cancel_scope.cancel()

    assert history_calls == [None, turn_cursor]
    assert list_calls == ["normal-list-cursor"]


def test_setup_tools_bind_the_app_resource_and_app_only_visibility(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())
    tools = {tool.name: tool for tool in app.state.mcp_server._tool_manager.list_tools()}

    assert tools["codex_setup"].meta["ui"]["resourceUri"] == "ui://codexbridge/setup/app.html"
    assert tools["codex_setup"].meta["ui"].get("visibility") is None
    for name in ("codex_setup_capabilities", "codex_setup_confirm"):
        assert tools[name].meta["ui"]["visibility"] == ["app"]
    assert all(
        "ui" not in (tool.meta or {})
        for name, tool in tools.items()
        if name not in {"codex_setup", "codex_setup_capabilities", "codex_setup_confirm"}
    )


@pytest.mark.asyncio
async def test_wire_server_advertises_apps_and_reads_setup_html_resource(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())
    lowlevel = app.state.mcp_lowlevel_server
    initialization = lowlevel.create_initialization_options()
    assert "io.modelcontextprotocol/ui" in initialization.capabilities.extensions

    async with app.router.lifespan_context(app):
        client_to_server_send, client_to_server_receive = anyio.create_memory_object_stream(0)
        server_to_client_send, server_to_client_receive = anyio.create_memory_object_stream(0)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                lowlevel.run,
                client_to_server_receive,
                server_to_client_send,
                initialization,
            )
            async with ClientSession(server_to_client_receive, client_to_server_send) as client:
                discover_result = await client.discover()
                assert "io.modelcontextprotocol/ui" in discover_result.capabilities.extensions
                result = await client.read_resource("ui://codexbridge/setup/app.html")
                assert result.contents[0].mime_type == "text/html;profile=mcp-app"
                assert "CodexBridge Setup" in result.contents[0].text
                assert "cdn.jsdelivr.net" not in result.contents[0].text
                assert "unpkg.com" not in result.contents[0].text
                capabilities = await client.call_tool(
                    "codex_setup_capabilities", {"target_id": "local"}
                )
                assert capabilities.structured_content["models"][0]["model"] == "test-model"
                confirmed = await client.call_tool(
                    "codex_setup_confirm",
                    {
                        "target_id": "local",
                        "model": "test-model",
                        "reasoning_effort": "effort-a",
                    },
                )
                assert confirmed.structured_content["confirmed"] is True
            task_group.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_text_only_codex_setup_returns_target_ids_and_selection_guidance(
    tmp_path, monkeypatch
) -> None:
    settings = replace(
        config(tmp_path),
        targets=(
            ExecutionTargetConfig("main-pc", "Main PC", "local"),
            ExecutionTargetConfig(
                "notebook", "Notebook", "remote", "https://notebook.example.test/mcp"
            ),
        ),
    )

    class FakeSetupRouter:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def target_list(self) -> dict[str, Any]:
            return {
                "targets": [
                    {"id": "main-pc", "name": "Main PC", "kind": "local", "available": True},
                    {
                        "id": "notebook",
                        "name": "Notebook",
                        "kind": "remote",
                        "available": False,
                    },
                ],
                "selection_required": True,
            }

    monkeypatch.setattr("codex_bridge.server.ExecutionTargetRouter", FakeSetupRouter)
    app = create_app(settings, runtime_factory=lambda _: FakeRuntime())
    lowlevel = app.state.mcp_lowlevel_server
    initialization = lowlevel.create_initialization_options()

    async with app.router.lifespan_context(app):
        client_to_server_send, client_to_server_receive = anyio.create_memory_object_stream(0)
        server_to_client_send, server_to_client_receive = anyio.create_memory_object_stream(0)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                lowlevel.run,
                client_to_server_receive,
                server_to_client_send,
                initialization,
            )
            async with ClientSession(server_to_client_receive, client_to_server_send) as client:
                await client.initialize()
                result = await client.call_tool("codex_setup", {})
                content = result.structured_content
                assert content["selection_required"] is True
                assert "main-pc" in content["message"]
                assert "notebook" in content["message"]
                assert "selection" in content["message"].lower()
                assert "MCP Apps support" in content["message"]
                assert "notebook.example.test" not in str(content)
            task_group.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_setup_confirm_tool_returns_explicit_validated_selection(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_setup_confirm"
    )

    async with app.router.lifespan_context(app):
        result = await tool.fn("local", "test-model", "effort-a")

    assert result == {
        "confirmed": True,
        "selection": {
            "target_id": "local",
            "target_name": "Local PC",
            "model": "test-model",
            "reasoning_effort": "effort-a",
            "sandbox_mode": "inherit",
            "approvals_reviewer": "auto_review",
        },
    }


@pytest.mark.asyncio
async def test_setup_confirm_tool_echoes_manual_reviewer_choice(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_setup_confirm"
    )

    async with app.router.lifespan_context(app):
        result = await tool.fn("local", "test-model", "effort-a", approvals_reviewer="user")

    assert result["selection"]["approvals_reviewer"] == "user"


@pytest.mark.asyncio
async def test_legacy_start_without_target_uses_existing_local_bridge(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    start = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_start"
    )

    async with app.router.lifespan_context(app):
        result = await start.fn(str(tmp_path), "legacy prompt")

    assert result["target_id"] == "local"
    assert runtime.bridge.start_count == 1


@pytest.mark.asyncio
async def test_start_tool_passes_full_access_without_model(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    start = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_start"
    )

    async with app.router.lifespan_context(app):
        result = await start.fn(str(tmp_path), "prompt", sandbox_mode="danger-full-access")

    assert runtime.bridge.start_options == {
        "model": None,
        "reasoning_effort": None,
        "sandbox_mode": "danger-full-access",
        "approvals_reviewer": "auto_review",
        "title": None,
    }
    assert result["execution_config"] == {
        "target_id": "local",
        "model": None,
        "reasoning_effort": None,
        "sandbox_mode": "danger-full-access",
        "approvals_reviewer": "auto_review",
    }


@pytest.mark.asyncio
async def test_start_tool_forwards_manual_reviewer_to_local_bridge(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    start = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_start"
    )

    async with app.router.lifespan_context(app):
        await start.fn(str(tmp_path), "prompt", approvals_reviewer="user")

    assert runtime.bridge.start_options["approvals_reviewer"] == "user"


@pytest.mark.asyncio
async def test_start_tool_forwards_explicit_title_to_local_bridge(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    start = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_start"
    )

    async with app.router.lifespan_context(app):
        await start.fn(str(tmp_path), "prompt", title="Review startup")

    assert runtime.bridge.start_options["title"] == "Review startup"


@pytest.mark.asyncio
async def test_start_tool_rejects_invalid_reviewer_as_a_tool_error(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    start = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_start"
    )

    async with app.router.lifespan_context(app):
        with pytest.raises(ToolError, match="approvals_reviewer"):
            await start.fn(str(tmp_path), "prompt", approvals_reviewer="guardian_subagent")

    assert runtime.bridge.start_count == 0


@pytest.mark.asyncio
async def test_codex_targets_returns_local_identity_without_connection_details(tmp_path) -> None:
    app = create_app(config(tmp_path), runtime_factory=lambda _: FakeRuntime())
    targets_tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_targets"
    )

    result = await targets_tool.fn()

    assert result == {
        "targets": [{"id": "local", "name": "Local PC", "kind": "local", "available": True}],
        "selection_required": False,
    }
    assert "url" not in result["targets"][0]


@pytest.mark.asyncio
async def test_multiple_target_start_selection_error_is_a_tool_error(tmp_path) -> None:
    settings = replace(
        config(tmp_path),
        targets=(
            ExecutionTargetConfig("main-pc", "Main PC", "local"),
            ExecutionTargetConfig(
                "notebook", "Notebook", "remote", "https://notebook.example.test/mcp"
            ),
        ),
    )
    app = create_app(settings, runtime_factory=lambda _: FakeRuntime())
    start = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_start"
    )

    with pytest.raises(ToolError, match="target_id is required.*codex_targets"):
        await start.fn("Z:/notebook/repo", "prompt")


def test_codex_wait_description_explains_bounded_long_poll(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_wait"
    )

    description = tool.description

    assert description is not None
    description = description.casefold()
    assert "long-poll" in description
    assert "terminal" in description
    assert "intervention" in description
    assert "in_progress" in description


def test_codex_continue_description_explains_new_turn_on_existing_thread(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tool = next(
        tool
        for tool in app.state.mcp_server._tool_manager.list_tools()
        if tool.name == "codex_continue"
    )

    description = tool.description

    assert description is not None
    description = description.casefold()
    assert "new turn" in description
    assert "existing" in description
    assert "thread" in description
    assert "resum" in description
    assert "additional input" not in description
    assert "active turn" not in description


@pytest.mark.asyncio
async def test_lifespan_starts_and_shutdowns_one_runtime(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    lifecycle_state = app.state.bridge_lifecycle
    assert lifecycle_state.state == "stopped"

    async with app.router.lifespan_context(app):
        assert runtime.start_count == 1
        assert app.state.bridge is runtime.bridge
        assert app.state.lifespan_state == "ready"
        assert lifecycle_state.state == "ready"
    assert runtime.shutdown_count == 1
    assert app.state.lifespan_state == "stopped"
    assert lifecycle_state.state == "stopped"
    assert app.state.lifespan_failure is None


@pytest.mark.asyncio
async def test_create_app_shares_its_lifecycle_state_with_runtime_builder(
    tmp_path, monkeypatch
) -> None:
    runtime = FakeRuntime()
    received: list[object] = []

    def fake_build_runtime(_config, *, shutdown_callback, lifecycle_state, **_kwargs):
        del shutdown_callback
        received.append(lifecycle_state)
        return runtime

    monkeypatch.setattr(server_module, "build_runtime", fake_build_runtime)
    app = create_app(config(tmp_path))

    async with app.router.lifespan_context(app):
        assert received == [app.state.bridge_lifecycle]
        assert app.state.bridge_lifecycle.state == "ready"
        assert app.state.lifespan_state == "ready"

    assert app.state.bridge_lifecycle.state == "stopped"
    assert app.state.lifespan_state == "stopped"


@pytest.mark.asyncio
async def test_real_uvicorn_stops_listener_after_mcp_manager_child_failure(tmp_path) -> None:
    runtime = FakeRuntime()
    settings = replace(config(tmp_path), port=0)
    controller = server_module.UvicornShutdownController()
    app = create_app(
        settings,
        runtime_factory=lambda _: runtime,
        lifespan_failure_callback=controller.request_lifespan_failure,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            lifespan="on",
            log_config=None,
            log_level="critical",
            access_log=False,
            timeout_graceful_shutdown=0.25,
        )
    )
    controller.bind(server)
    server_task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(3):
            while not server.started:
                await asyncio.sleep(0.01)
        assert runtime.start_count == 1
        assert server.servers
        port = server.servers[0].sockets[0].getsockname()[1]
        session_manager = app.state.mcp_lowlevel_server.session_manager
        task_group = session_manager._task_group
        assert task_group is not None

        async def fail_owned_child() -> None:
            raise RuntimeError("fixture child failure")

        task_group.start_soon(fail_owned_child)

        done, _ = await asyncio.wait({server_task}, timeout=0.4)
        if not done:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            payload = (
                b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
                b'{"protocolVersion":"2025-11-25","capabilities":{},'
                b'"clientInfo":{"name":"r2-fixture","version":"1"}}}'
            )
            writer.write(
                b"POST /mcp HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Accept: application/json, text/event-stream\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
            status_line = await asyncio.wait_for(reader.readline(), timeout=1)
            writer.close()
            await writer.wait_closed()
            pytest.fail(
                "Uvicorn listener survived MCP manager failure; "
                f"POST /mcp returned {status_line.decode(errors='replace').strip()}"
            )

        await asyncio.wait_for(asyncio.shield(server_task), timeout=2)
        assert controller.lifespan_failure is not None
        assert controller.lifespan_failure[0] == "active"
        assert server.should_exit is True
        assert server.servers is not None
        assert all(not listener.sockets for listener in server.servers)
        assert app.state.mcp_lowlevel_server.session_manager._task_group is None
        assert runtime.shutdown_count == 1
        assert app.state.runtime is None
        assert app.state.bridge is None
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
    finally:
        if not server_task.done():
            server.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(server_task), timeout=2)
            except TimeoutError:
                server_task.cancel()
                try:
                    await asyncio.wait_for(server_task, timeout=1)
                except (asyncio.CancelledError, TimeoutError):
                    pass


@pytest.mark.asyncio
async def test_lifespan_attempts_later_cleanup_stages_after_failures(tmp_path) -> None:
    calls: list[str] = []

    class BrokenRuntime(FakeRuntime):
        async def shutdown(self) -> None:
            calls.append("runtime")
            raise RuntimeError("runtime cleanup failed")

    runtime = BrokenRuntime()
    app = create_app(
        config(tmp_path),
        runtime_factory=lambda _: runtime,
    )

    async def execution_close() -> None:
        calls.append("execution")
        raise ValueError("execution cleanup failed")

    async def router_shutdown() -> None:
        calls.append("router")
        raise LookupError("router cleanup failed")

    app.state.execution_target_router.close = execution_close
    app.state.mcp_router.shutdown = router_shutdown

    with pytest.raises(BaseExceptionGroup) as error_group:
        async with app.router.lifespan_context(app):
            assert app.state.runtime is runtime

    assert error_group.value.subgroup(ValueError) is not None
    assert calls == ["execution", "runtime", "router"]
    assert app.state.runtime is None
    assert app.state.bridge is None
    assert app.state.lifespan_failure == ("shutdown", "ValueError")
    assert app.state.bridge_lifecycle.state == "failed"


@pytest.mark.asyncio
async def test_lifespan_cleans_runtime_after_partial_start_failure(tmp_path) -> None:
    runtime = FakeRuntime()
    failures: list[tuple[str, str]] = []

    async def fail_start() -> None:
        runtime.start_count += 1
        raise RuntimeError("runtime start failed")

    runtime.start = fail_start
    app = create_app(
        config(tmp_path),
        runtime_factory=lambda _: runtime,
        lifespan_failure_callback=lambda phase, category: failures.append((phase, category)),
    )

    with pytest.raises(BaseExceptionGroup) as error_group:
        async with app.router.lifespan_context(app):
            pytest.fail("a failed runtime startup must not yield")

    assert error_group.value.subgroup(RuntimeError) is not None
    assert runtime.start_count == 1
    assert runtime.shutdown_count == 1
    assert app.state.runtime is None
    assert app.state.bridge is None
    assert failures == [("startup", "RuntimeError")]


@pytest.mark.asyncio
async def test_lifespan_cleanup_stage_timeout_still_runs_later_stages(tmp_path) -> None:
    runtime = FakeRuntime()
    settings = replace(config(tmp_path), shutdown_grace_seconds=0.03)
    app = create_app(settings, runtime_factory=lambda _: runtime)
    blocked = asyncio.Event()

    async def stuck_execution_close() -> None:
        await blocked.wait()

    app.state.execution_target_router.close = stuck_execution_close

    with pytest.raises(BaseExceptionGroup) as error_group:
        async with asyncio.timeout(1):
            async with app.router.lifespan_context(app):
                pass

    assert error_group.value.subgroup(TimeoutError) is not None
    assert runtime.shutdown_count == 1
    assert app.state.runtime is None
    assert app.state.bridge is None
    assert app.state.lifespan_failure == ("shutdown", "TimeoutError")


@pytest.mark.asyncio
async def test_expected_path_errors_are_mcp_tool_errors(tmp_path) -> None:
    runtime = FakeRuntime()
    runtime.bridge.error = PathPolicyError("cwd is outside CODEX_BRIDGE_ALLOWED_ROOTS")
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tools = app.state.mcp_server._tool_manager.list_tools()
    tool = next(tool for tool in tools if tool.name == "codex_start")

    async with app.router.lifespan_context(app):
        with pytest.raises(ToolError, match="CODEX_BRIDGE_ALLOWED_ROOTS"):
            await tool.fn(str(tmp_path), "prompt")


@pytest.mark.asyncio
async def test_unexpected_tool_errors_are_not_silently_downgraded(tmp_path) -> None:
    runtime = FakeRuntime()
    runtime.bridge.error = RuntimeError("unexpected")
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)
    tools = app.state.mcp_server._tool_manager.list_tools()
    tool = next(tool for tool in tools if tool.name == "codex_start")

    async with app.router.lifespan_context(app):
        with pytest.raises(RuntimeError, match="unexpected"):
            await tool.fn(str(tmp_path), "prompt")


def test_configured_host_security_is_exposed_on_app(tmp_path) -> None:
    runtime = FakeRuntime()
    settings = config(tmp_path)
    settings = replace(settings, allowed_hosts=("bridge.example.com", "bridge.example.com:*"))

    app = create_app(settings, runtime_factory=lambda _: runtime)

    security = app.state.transport_security
    assert security.allowed_hosts == ["bridge.example.com", "bridge.example.com:*"]
    assert security.allowed_origins == []


def test_non_loopback_bind_requires_allowed_host(tmp_path) -> None:
    runtime = FakeRuntime()
    settings = replace(config(tmp_path), host="0.0.0.0")

    with pytest.raises(ConfigurationError, match="allowed host"):
        create_app(settings, runtime_factory=lambda _: runtime)


def test_mcp_app_does_not_register_ui_routes(tmp_path) -> None:
    runtime = FakeRuntime()
    app = create_app(config(tmp_path), runtime_factory=lambda _: runtime)

    assert all(
        not getattr(route, "path", "").startswith(("/healthz", "/ui-api")) for route in app.routes
    )


def test_build_runtime_passes_shutdown_callback_to_ui_app(tmp_path, monkeypatch) -> None:
    import codex_bridge.server as server_module
    import codex_bridge.workflows.manager as manager_module

    monkeypatch.setattr(
        manager_module, "default_workflow_state_root", lambda: tmp_path / "workflow-state"
    )

    captured: list[dict[str, object]] = []

    def fake_create_ui_app(*args, **kwargs):
        captured.append(
            {
                "shutdown_callback": kwargs.get("shutdown_callback"),
                "lifecycle_state": kwargs.get("lifecycle_state"),
                "workflow_service": kwargs.get("workflow_service"),
                "workflow_definitions": kwargs.get("workflow_definitions"),
            }
        )
        return object()

    monkeypatch.setattr(server_module, "create_ui_app", fake_create_ui_app)

    def callback() -> None:
        pass

    lifecycle_state = server_module.BridgeLifecycleState()
    runtime = build_runtime(
        config(tmp_path),
        shutdown_callback=callback,
        lifecycle_state=lifecycle_state,
        final_answer_database_path=tmp_path / "runtime-final-answers.sqlite3",
    )

    assert captured[0]["shutdown_callback"] is callback
    assert captured[0]["lifecycle_state"] is lifecycle_state
    assert captured[0]["workflow_service"] is runtime.workflow_service
    assert captured[0]["workflow_service"]._worker_manager is runtime.workflow_manager
    assert captured[0]["workflow_definitions"] is runtime.workflow_definitions
    assert runtime.workflow_definitions is not None
    assert runtime.workflow_definitions._state_root == runtime.workflow_manager.state_root
    assert runtime.bridge._final_answer_store is not None
    assert runtime.bridge._final_answer_store.database_path == (
        tmp_path / "runtime-final-answers.sqlite3"
    )
    assert runtime.app_server._on_notification == runtime.bridge.handle_notification_async


def test_build_runtime_attaches_inert_workflow_manager(tmp_path, monkeypatch) -> None:
    import codex_bridge.workflows.manager as manager_module

    monkeypatch.setattr(
        manager_module, "default_workflow_state_root", lambda: tmp_path / "workflow-state"
    )
    runtime = build_runtime(
        config(tmp_path), final_answer_database_path=tmp_path / "runtime-final-answers.sqlite3"
    )

    assert isinstance(runtime.workflow_manager, WorkflowWorkerManager)
    assert runtime.workflow_manager.enable_isolated_strict_runtime is False
    assert runtime.workflow_manager._enable_isolated_strict_codex_jobs is False
    assert runtime.workflow_service is not None
    assert runtime.workflow_service._enable_isolated_strict_runtime is False
    assert runtime.workflow_service._enable_isolated_strict_codex_jobs is False
    assert runtime.workflow_manager.get_status("run-0123456789abcdef0123456789abcdef") is None


def test_runtime_services_share_dynamic_allowed_roots_registry(tmp_path, monkeypatch) -> None:
    import codex_bridge.workflows.manager as manager_module

    initial = tmp_path / "initial"
    added = tmp_path / "added"
    initial.mkdir()
    added.mkdir()
    monkeypatch.setattr(
        manager_module, "default_workflow_state_root", lambda: tmp_path / "workflow-state"
    )
    registry = AllowedRootsRegistry((str(initial),), source="cli")
    runtime = build_runtime(
        replace(config(tmp_path), allowed_roots=(str(initial),)),
        allowed_roots_registry=registry,
        final_answer_database_path=tmp_path / "final-answers.sqlite3",
    )

    assert runtime.allowed_roots_registry is registry
    assert runtime.bridge._path_policy._roots_source is registry
    assert runtime.external_monitor is not None
    assert runtime.external_monitor._scanner._policy is not None
    assert runtime.external_monitor._scanner._policy._roots_source is registry
    assert runtime.workflow_manager is not None
    assert runtime.workflow_manager._allowed_roots_source is registry
    assert runtime.workflow_service is not None
    with pytest.raises(PathPolicyError):
        runtime.bridge._path_policy.validate_cwd(str(added))

    registry.add(str(added), source="temporary")

    assert runtime.bridge._path_policy.validate_cwd(str(added)) == str(added)
    assert runtime.workflow_manager.allowed_roots == registry.snapshot.roots
    assert runtime.workflow_service._allowed_roots == registry.snapshot.roots


@pytest.mark.asyncio
async def test_build_runtime_wires_strict_gates_without_preparing_storage(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    import codex_bridge.workflows.manager as manager_module

    state_root = tmp_path / "isolated-workflow-state"
    monkeypatch.setattr(manager_module, "default_workflow_state_root", lambda: state_root)
    settings = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),),
        environ={"CODEX_BRIDGE_CONTROL_TOKEN": "A" * 32},
        config_data={
            "workflow": {
                "strict_runtime_enabled": True,
                "strict_codex_jobs_enabled": True,
            }
        },
    )
    settings = replace(
        settings,
        codex_executable=sys.executable,
        codex_executable_source="explicit",
    )

    runtime = build_runtime(
        settings,
        final_answer_database_path=tmp_path / "runtime-final-answers.sqlite3",
    )
    try:
        assert runtime.workflow_manager is not None
        assert runtime.workflow_service is not None
        assert runtime.workflow_manager.enable_isolated_strict_runtime is True
        assert runtime.workflow_manager._enable_isolated_strict_codex_jobs is True
        assert runtime.workflow_service._enable_isolated_strict_runtime is True
        assert runtime.workflow_service._enable_isolated_strict_codex_jobs is True
        assert not (state_root / "definitions.sqlite").exists()
        assert not (state_root / "requests.sqlite").exists()
        assert not state_root.exists()
    finally:
        await runtime.workflow_manager.shutdown()


@pytest.mark.asyncio
async def test_runtime_shutdown_stops_worker_before_interrupting_other_turns(tmp_path) -> None:
    import codex_bridge.server as server_module

    calls: list[object] = []

    class StubBridge:
        async def interrupt_active_turns(self, *, wait_seconds: float, exclude_turns) -> None:
            calls.append(("interrupt", wait_seconds, exclude_turns))

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            assert close
            calls.append("drain_final_answer_writes")

    class StubResource:
        async def start(self) -> None:
            calls.append("start")

        async def shutdown(self, *_args) -> None:
            calls.append("shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("close_subscriptions")

    class StubWorkflowManager:
        async def shutdown(self):
            calls.append("worker_shutdown")
            return WorkflowShutdownReport(frozenset({("workflow-thread", "workflow-turn")}), True)

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    await runtime.start()
    assert "worker_shutdown" not in calls
    await runtime.shutdown()

    assert calls.index("worker_shutdown") < next(
        index
        for index, value in enumerate(calls)
        if isinstance(value, tuple) and value[0] == "interrupt"
    )
    interrupt = next(
        value for value in calls if isinstance(value, tuple) and value[0] == "interrupt"
    )
    assert interrupt[2] == frozenset({("workflow-thread", "workflow-turn")})
    assert calls[-3:] == ["shutdown", "shutdown", "drain_final_answer_writes"]


@pytest.mark.asyncio
async def test_runtime_idle_shutdown_skips_scan_and_never_interrupts_late_turn(tmp_path) -> None:
    from codex_bridge.bridge import Bridge
    from codex_bridge.paths import AllowedPathPolicy
    from codex_bridge.state import StateStore
    from tests.bridge_test_fakes import FakeAppServer

    calls: list[object] = []
    app = FakeAppServer()
    state = StateStore()
    bridge = Bridge(app, state, AllowedPathPolicy((str(tmp_path),)))

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("close_subscriptions")

    class StubWorkflowManager:
        async def shutdown(self, *, ownership_scan_required: bool = True):
            calls.append(("worker_shutdown", ownership_scan_required))
            assert ownership_scan_required is False
            state.ensure_turn("late-thread", "late-turn").state = "in_progress"
            return WorkflowShutdownReport(
                frozenset(),
                False,
                (),
                cleanup_complete=True,
                ownership_scan_skipped=True,
            )

    runtime = server_module.BridgeRuntime(
        bridge=bridge,
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    await runtime.shutdown()

    assert bridge.interrupt_candidates_snapshot() == (("late-thread", "late-turn"),)
    assert ("worker_shutdown", False) in calls
    assert "turn/interrupt" not in app.methods
    assert calls.index("close_subscriptions") < calls.index(("worker_shutdown", False))
    assert calls.count("shutdown") == 2


@pytest.mark.asyncio
async def test_runtime_does_not_treat_unexpected_skipped_report_as_full_ownership(tmp_path) -> None:
    from codex_bridge.bridge import Bridge
    from codex_bridge.paths import AllowedPathPolicy
    from codex_bridge.state import StateStore
    from tests.bridge_test_fakes import FakeAppServer

    app = FakeAppServer()
    state = StateStore()
    state.ensure_turn("active-thread", "active-turn").state = "needs_approval"
    bridge = Bridge(app, state, AllowedPathPolicy((str(tmp_path),)))

    class StubResource:
        async def shutdown(self, *_args) -> None:
            return None

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            return None

    class StubWorkflowManager:
        async def shutdown(self, *, ownership_scan_required: bool = True):
            del ownership_scan_required
            return WorkflowShutdownReport(
                frozenset(),
                False,
                (),
                cleanup_complete=True,
                ownership_scan_skipped=True,
            )

    runtime = server_module.BridgeRuntime(
        bridge=bridge,
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    with pytest.raises(RuntimeError, match="workflow shutdown ownership scan was skipped"):
        await runtime.shutdown()

    assert "turn/interrupt" not in app.methods


@pytest.mark.asyncio
async def test_runtime_idle_skip_preserves_worker_cleanup_failure_and_later_cleanup(
    tmp_path,
) -> None:
    from codex_bridge.bridge import Bridge
    from codex_bridge.paths import AllowedPathPolicy
    from codex_bridge.state import StateStore
    from tests.bridge_test_fakes import FakeAppServer

    calls: list[str] = []
    app = FakeAppServer()
    bridge = Bridge(app, StateStore(), AllowedPathPolicy((str(tmp_path),)))

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("activity")

    class StubWorkflowManager:
        async def shutdown(self, *, ownership_scan_required: bool = True):
            assert ownership_scan_required is False
            calls.append("worker_shutdown")
            return WorkflowShutdownReport(
                frozenset(),
                False,
                ("worker lifecycle sync did not drain",),
                cleanup_complete=False,
                ownership_scan_skipped=True,
            )

    runtime = server_module.BridgeRuntime(
        bridge=bridge,
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    with pytest.raises(RuntimeError, match="workflow manager cleanup is incomplete"):
        await runtime.shutdown()

    assert calls == ["activity", "worker_shutdown", "shutdown", "shutdown"]
    assert "turn/interrupt" not in app.methods


@pytest.mark.asyncio
async def test_runtime_snapshot_failure_falls_back_to_full_ownership_path(tmp_path) -> None:
    calls: list[str] = []

    class StubBridge:
        def interrupt_candidates_snapshot(self) -> tuple[tuple[str, str], ...]:
            raise OSError("snapshot unavailable")

        async def interrupt_active_turns(self, **_kwargs) -> None:
            calls.append("interrupt")

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            assert close

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("activity")

    class StubWorkflowManager:
        async def shutdown(self):
            calls.append("full_scan")
            return WorkflowShutdownReport(frozenset(), True)

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    await runtime.shutdown()

    assert calls.index("full_scan") < calls.index("interrupt")
    assert calls.count("shutdown") == 2


@pytest.mark.asyncio
async def test_runtime_shutdown_skips_interrupts_when_workflow_turn_ownership_is_unknown(
    tmp_path,
) -> None:
    import codex_bridge.server as server_module

    calls: list[object] = []

    class StubBridge:
        async def interrupt_active_turns(self, **_kwargs) -> None:
            calls.append("interrupt")

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            pass

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            pass

    class StubWorkflowManager:
        async def shutdown(self):
            return WorkflowShutdownReport(frozenset(), False, ("ownership unknown",))

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    with pytest.raises(RuntimeError, match="workflow shutdown ownership is incomplete"):
        await runtime.shutdown()

    assert "interrupt" not in calls
    assert calls == ["shutdown", "shutdown"]


@pytest.mark.asyncio
async def test_runtime_manager_stage_uses_manager_shutdown_budget(tmp_path, monkeypatch) -> None:
    import codex_bridge.server as server_module

    captured: dict[str, float] = {}
    original = server_module._run_cleanup_stage

    async def record_budget(stage, operation, timeout):
        if stage == "runtime.workflow_manager":
            captured[stage] = timeout
        return await original(stage, operation, timeout)

    monkeypatch.setattr(server_module, "_run_cleanup_stage", record_budget)

    class StubBridge:
        async def interrupt_active_turns(self, **_kwargs) -> None:
            return None

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            assert close

    class StubResource:
        async def shutdown(self, *_args) -> None:
            return None

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            return None

    class StubWorkflowManager:
        shutdown_budget_seconds = 23.0

        async def shutdown(self):
            return WorkflowShutdownReport(frozenset(), True)

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=replace(config(tmp_path), shutdown_grace_seconds=7.0),
        ui_server=StubResource(),
        workflow_manager=StubWorkflowManager(),
    )

    await runtime.shutdown()

    assert captured == {"runtime.workflow_manager": 23.0}


@pytest.mark.asyncio
async def test_runtime_shutdown_cleans_worker_and_servers_when_monitor_close_fails(
    tmp_path,
) -> None:
    import codex_bridge.server as server_module

    calls: list[str] = []

    class StubBridge:
        async def interrupt_active_turns(self, **_kwargs) -> None:
            calls.append("interrupt")

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            pass

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("server_shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("close_subscriptions")

    class StubMonitor:
        async def close(self) -> None:
            calls.append("monitor_close")
            raise RuntimeError("monitor close failed")

    class StubWorkflowManager:
        async def shutdown(self):
            calls.append("worker_shutdown")
            return WorkflowShutdownReport(frozenset(), False, ("ownership unknown",))

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        external_monitor=StubMonitor(),
        workflow_manager=StubWorkflowManager(),
    )

    with pytest.raises(RuntimeError, match="monitor close failed"):
        await runtime.shutdown()

    assert calls == [
        "close_subscriptions",
        "monitor_close",
        "worker_shutdown",
        "server_shutdown",
        "server_shutdown",
    ]


@pytest.mark.asyncio
async def test_runtime_shutdown_propagates_cancellation_after_later_cleanup(tmp_path) -> None:
    import codex_bridge.server as server_module

    calls: list[str] = []
    monitor_started = asyncio.Event()
    release_monitor = asyncio.Event()

    class StubBridge:
        async def interrupt_active_turns(self, **_kwargs) -> None:
            calls.append("interrupt")

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            calls.append("final_answers")

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("server")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("activity")

    class StubMonitor:
        async def close(self) -> None:
            calls.append("monitor")
            monitor_started.set()
            await release_monitor.wait()

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
        external_monitor=StubMonitor(),
    )
    shutdown_task = asyncio.create_task(runtime.shutdown())
    await asyncio.wait_for(monitor_started.wait(), timeout=1)
    shutdown_task.cancel()
    await asyncio.sleep(0.02)
    release_monitor.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(shutdown_task, timeout=2)

    assert calls == [
        "activity",
        "monitor",
        "interrupt",
        "server",
        "server",
        "final_answers",
    ]


@pytest.mark.asyncio
async def test_runtime_auth_disconnect_failure_does_not_skip_appserver_or_final_answers(
    tmp_path,
) -> None:
    import codex_bridge.server as server_module

    calls: list[str] = []

    class StubBridge:
        def disconnect_account_auth(self) -> None:
            calls.append("auth")
            raise RuntimeError("auth close failed")

        async def interrupt_active_turns(self, **_kwargs) -> None:
            calls.append("interrupt")

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            calls.append("final_answers")

    class StubResource:
        async def shutdown(self, *_args) -> None:
            calls.append("server")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("activity")

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubResource(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=StubResource(),
    )

    with pytest.raises(RuntimeError, match="auth close failed"):
        await runtime.shutdown()

    assert calls == ["activity", "interrupt", "server", "auth", "server", "final_answers"]


@pytest.mark.asyncio
async def test_runtime_start_rollback_retries_only_failed_cleanup_during_shutdown(tmp_path) -> None:
    import codex_bridge.server as server_module

    calls: list[str] = []

    class StubBridge:
        async def interrupt_active_turns(self, **_kwargs) -> None:
            calls.append("interrupt")

        async def drain_final_answer_writes(self, *, close: bool = False) -> None:
            calls.append("final_answers")

    class StubAppServer:
        shutdown_calls = 0

        async def start(self) -> None:
            calls.append("appserver_start")

        async def shutdown(self, *_args) -> None:
            calls.append("appserver_shutdown")
            self.shutdown_calls += 1
            if self.shutdown_calls == 1:
                raise RuntimeError("rollback shutdown failed")

    class BrokenUiServer:
        async def start(self) -> None:
            calls.append("ui_start")
            raise RuntimeError("ui start failed")

        async def shutdown(self, *_args) -> None:
            calls.append("ui_shutdown")

    class StubActivityStore:
        def close_subscriptions(self) -> None:
            calls.append("activity")

    runtime = server_module.BridgeRuntime(
        bridge=StubBridge(),
        app_server=StubAppServer(),
        activity_store=StubActivityStore(),
        config=config(tmp_path),
        ui_server=BrokenUiServer(),
    )

    with pytest.raises(RuntimeError, match="ui start failed"):
        await runtime.start()
    await runtime.shutdown()

    assert calls.count("appserver_shutdown") == 2
    assert calls.count("final_answers") == 1
