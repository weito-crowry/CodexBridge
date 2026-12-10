from __future__ import annotations

import asyncio
import gc
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, ClassVar

import pytest
from mcp import MCPError, types
from mcp.client.streamable_http import create_mcp_http_client

from codex_bridge.config import GitHubMcpConfig
from codex_bridge.mcp_remote import RemoteMcpError, RemoteMcpProvider


@dataclass
class FakeHttpClient:
    headers: dict[str, str]
    closed: bool = False
    instances: ClassVar[list[FakeHttpClient]] = []

    def __post_init__(self) -> None:
        self.__class__.instances.append(self)

    async def __aenter__(self) -> FakeHttpClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.closed = True


class FakeSession:
    instances: list[FakeSession] = []
    pages: list[types.ListToolsResult] = []
    call_error: Exception | None = None
    initialize_error: Exception | None = None
    list_error: Exception | None = None
    call_result: types.CallToolResult | types.InputRequiredResult | None = None

    def __init__(self, _read: object, _write: object, **kwargs: object) -> None:
        self.initialized = False
        self.closed = False
        self.calls: list[tuple[str, dict[str, Any] | None, dict[str, Any]]] = []
        self.list_call_count = 0
        self.initialize_count = 0
        self.message_handler = kwargs["message_handler"]
        self.__class__.instances.append(self)

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.closed = True

    async def initialize(self) -> types.InitializeResult:
        self.initialize_count += 1
        if self.__class__.initialize_error is not None:
            raise self.__class__.initialize_error
        self.initialized = True
        return types.InitializeResult(
            protocolVersion="2025-11-25",
            capabilities=types.ServerCapabilities(),
            serverInfo=types.Implementation(name="fake", version="1"),
        )

    async def list_tools(self, *, params=None) -> types.ListToolsResult:
        self.list_call_count += 1
        if self.__class__.list_error is not None:
            raise self.__class__.list_error
        index = 0 if params is None or params.cursor is None else 1
        return self.__class__.pages[index]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        **kwargs: Any,
    ) -> types.CallToolResult | types.InputRequiredResult:
        self.calls.append((name, arguments, kwargs))
        if self.__class__.call_error is not None:
            raise self.__class__.call_error
        if self.__class__.call_result is not None:
            return self.__class__.call_result
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])


class FakeClient:
    instances: list[FakeClient] = []
    protocol_version: ClassVar[str] = "2026-07-28"

    def __init__(self, transport: object, **kwargs: object) -> None:
        self.transport = transport
        self.kwargs = kwargs
        self.session = FakeSession(
            object(), object(), message_handler=kwargs.get("message_handler")
        )
        self.session.protocol_version = self.__class__.protocol_version
        self.__class__.instances.append(self)

    async def __aenter__(self) -> FakeClient:
        await self.session.initialize()
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.session.__aexit__()


@asynccontextmanager
async def fake_transport(_url: str, **_kwargs: object):
    yield object(), object()


def settings(**overrides: object) -> GitHubMcpConfig:
    values: dict[str, object] = {"enabled": True, "pat": "secret-pat"}
    values.update(overrides)
    return GitHubMcpConfig(**values)


def setup_function() -> None:
    FakeHttpClient.instances = []
    FakeSession.instances = []
    FakeClient.instances = []
    FakeClient.protocol_version = "2026-07-28"
    FakeSession.pages = [
        types.ListToolsResult(
            tools=[types.Tool(name="a", inputSchema={"type": "object"})],
            nextCursor="page-2",
        ),
        types.ListToolsResult(
            tools=[types.Tool(name="b", inputSchema={"type": "object"})],
        ),
    ]
    FakeSession.call_error = None
    FakeSession.call_result = None
    FakeSession.initialize_error = None
    FakeSession.list_error = None


@pytest.mark.asyncio
async def test_start_initializes_and_fetches_all_tool_pages() -> None:
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )

    await provider.start()

    assert len(FakeSession.instances) == 1
    assert FakeSession.instances[0].initialized is True
    assert FakeSession.instances[0].initialize_count == 1
    assert FakeClient.instances[0].kwargs["mode"] == "auto"
    assert FakeHttpClient.instances[0].headers == {"Authorization": "Bearer secret-pat"}
    assert "X-MCP-Toolsets" not in FakeHttpClient.instances[0].headers
    assert [item.name for item in provider.upstream_tools] == ["a", "b"]

    await provider.close()
    assert FakeSession.instances[0].closed is True


@pytest.mark.asyncio
async def test_start_adds_configured_toolsets_to_http_headers() -> None:
    provider = RemoteMcpProvider(
        settings(toolsets=("context", "repos", "issues")),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )

    await provider.start()

    assert FakeHttpClient.instances[0].headers == {
        "Authorization": "Bearer secret-pat",
        "X-MCP-Toolsets": "context,repos,issues",
    }

    await provider.close()


@pytest.mark.asyncio
async def test_disabled_provider_does_not_connect() -> None:
    calls = 0

    def client_factory(**_kwargs):
        nonlocal calls
        calls += 1
        return FakeHttpClient({})

    provider = RemoteMcpProvider(
        settings(enabled=False),
        http_client_factory=client_factory,
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )

    await provider.start()

    assert calls == 0
    assert provider.upstream_tools == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_version", ["2026-07-28", "2025-11-25"])
async def test_client_uses_sdk_auto_negotiation_for_modern_and_legacy(
    protocol_version: str,
) -> None:
    FakeClient.protocol_version = protocol_version
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )

    await provider.start()

    assert FakeClient.instances[0].kwargs["mode"] == "auto"
    assert FakeSession.instances[0].initialized is True
    assert provider.upstream_tools
    await provider.close()


@pytest.mark.asyncio
async def test_mcp_http_client_uses_recommended_timeouts_and_auth_header() -> None:
    client = create_mcp_http_client(headers={"Authorization": "Bearer secret-pat"})
    try:
        assert client.timeout.connect == 30.0
        assert client.timeout.write == 30.0
        assert client.timeout.pool == 30.0
        assert client.timeout.read == 300.0
        assert client.headers["Authorization"] == "Bearer secret-pat"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_initialize_failure_is_fail_fast_and_does_not_echo_pat(
    caplog: pytest.LogCaptureFixture,
) -> None:
    FakeSession.initialize_error = RuntimeError("upstream rejected authentication")
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )

    with pytest.raises(RemoteMcpError, match="startup failed") as exc_info:
        await provider.start()

    assert "secret-pat" not in str(exc_info.value)
    assert "secret-pat" not in caplog.text
    assert provider.connected is False


@pytest.mark.asyncio
async def test_tools_list_failure_is_fail_fast() -> None:
    FakeSession.list_error = RuntimeError("listing failed")
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )

    with pytest.raises(RemoteMcpError, match="startup failed"):
        await provider.start()


@pytest.mark.asyncio
async def test_call_forwards_original_name_and_arguments_without_result_rewrite() -> None:
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    result = await provider.call_tool("get_file_contents", {"path": "README.md"})

    assert result.content[0].text == "ok"
    assert FakeSession.instances[0].calls[0][:2] == (
        "get_file_contents",
        {"path": "README.md"},
    )
    assert FakeSession.instances[0].calls[0][2] == {
        "input_responses": None,
        "request_state": None,
        "meta": None,
        "allow_input_required": True,
    }

    await provider.close()


@pytest.mark.asyncio
async def test_input_required_result_is_forwarded_without_disconnect_or_unknown() -> None:
    input_required = types.InputRequiredResult(
        inputRequests={},
        requestState="upstream-state",
    )
    FakeSession.call_result = input_required
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    result = await provider.call_tool(
        "needs_input",
        {"path": "README.md"},
        input_responses={},
        request_state="prior-state",
        meta={"request": "metadata"},
    )

    assert result is input_required
    assert provider.connected is True
    assert FakeSession.instances[0].calls == [
        (
            "needs_input",
            {"path": "README.md"},
            {
                "input_responses": {},
                "request_state": "prior-state",
                "meta": {"request": "metadata"},
                "allow_input_required": True,
            },
        )
    ]
    await provider.close()


@pytest.mark.asyncio
async def test_call_error_after_send_is_not_retried() -> None:
    FakeSession.call_error = TimeoutError("network timeout")
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    with pytest.raises(RemoteMcpError, match="outcome unknown"):
        await provider.call_tool("write_tool", {})

    assert len(FakeSession.instances) == 1
    assert len(FakeSession.instances[0].calls) == 1
    await provider.close()


@pytest.mark.asyncio
async def test_normal_mcp_error_is_known_failure_without_disconnect_or_unknown() -> None:
    FakeSession.call_error = MCPError(
        code=types.INVALID_PARAMS,
        message="invalid request secret-pat",
        data={"detail": "secret-pat"},
    )
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    with pytest.raises(RemoteMcpError) as exc_info:
        await provider.call_tool("read_tool", {})

    error = exc_info.value
    assert error.error_code == types.INVALID_PARAMS
    assert error.error_data == {"detail": "[redacted]"}
    assert "outcome unknown" not in str(error)
    assert "secret-pat" not in str(error)
    assert provider.connected is True
    await provider.close()


@pytest.mark.asyncio
async def test_request_timeout_is_outcome_unknown_without_retry_or_disconnect() -> None:
    FakeSession.call_error = MCPError(
        code=types.REQUEST_TIMEOUT,
        message="request timed out",
    )
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    with pytest.raises(RemoteMcpError, match="outcome unknown"):
        await provider.call_tool("read_tool", {})

    assert provider.connected is True
    assert len(FakeSession.instances[0].calls) == 1
    await provider.close()


@pytest.mark.asyncio
async def test_connection_closed_is_outcome_unknown_and_disconnects_without_retry() -> None:
    FakeSession.call_error = MCPError(
        code=types.CONNECTION_CLOSED,
        message="connection closed",
    )
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    with pytest.raises(RemoteMcpError, match="outcome unknown"):
        await provider.call_tool("read_tool", {})

    assert provider.connected is False
    assert len(FakeSession.instances[0].calls) == 1
    await provider.close()


@pytest.mark.asyncio
async def test_disconnect_keeps_provider_reconnectable_before_next_call() -> None:
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()
    await provider.handle_transport_failure(ConnectionError("closed"))

    await provider.call_tool("read_tool", {})

    assert len(FakeSession.instances) == 2
    assert FakeSession.instances[0].list_call_count == 2
    assert FakeSession.instances[1].list_call_count == 0
    assert FakeSession.instances[1].calls[0][:2] == ("read_tool", {})
    await provider.close()


@pytest.mark.asyncio
async def test_cancelled_caller_during_reconnect_is_not_sent() -> None:
    reconnect_entered = asyncio.Event()
    release_reconnect = asyncio.Event()
    factory_calls = 0

    class ReconnectGateHttpClient:
        def __init__(self, headers: dict[str, str], *, gated: bool) -> None:
            self.client = FakeHttpClient(headers)
            self.gated = gated

        async def __aenter__(self) -> ReconnectGateHttpClient:
            if self.gated:
                reconnect_entered.set()
                await release_reconnect.wait()
            await self.client.__aenter__()
            return self

        async def __aexit__(self, *_args: object) -> None:
            await self.client.__aexit__()

    def http_client_factory(**kwargs: Any) -> ReconnectGateHttpClient:
        nonlocal factory_calls
        factory_calls += 1
        return ReconnectGateHttpClient(kwargs["headers"], gated=factory_calls == 2)

    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=http_client_factory,
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    try:
        await provider.start()
        await provider.handle_transport_failure(ConnectionError("closed"))
        abandoned = asyncio.create_task(provider.call_tool("must_not_send", {}))
        await asyncio.wait_for(reconnect_entered.wait(), timeout=2)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned

        release_reconnect.set()
        result = await asyncio.wait_for(provider.call_tool("next_call", {}), timeout=2)

        assert result.content[0].text == "ok"
        assert [call[0] for call in FakeSession.instances[-1].calls] == ["next_call"]
        assert provider._owner_task is not None and not provider._owner_task.done()
    finally:
        release_reconnect.set()
        await asyncio.wait_for(provider.close(), timeout=2)


@pytest.mark.asyncio
async def test_close_during_reconnect_reports_unsent_call_as_disconnected() -> None:
    reconnect_entered = asyncio.Event()
    release_reconnect = asyncio.Event()
    factory_calls = 0

    class ReconnectGateHttpClient:
        def __init__(self, headers: dict[str, str], *, gated: bool) -> None:
            self.client = FakeHttpClient(headers)
            self.gated = gated

        async def __aenter__(self) -> ReconnectGateHttpClient:
            if self.gated:
                reconnect_entered.set()
                await release_reconnect.wait()
            await self.client.__aenter__()
            return self

        async def __aexit__(self, *_args: object) -> None:
            await self.client.__aexit__()

    def http_client_factory(**kwargs: Any) -> ReconnectGateHttpClient:
        nonlocal factory_calls
        factory_calls += 1
        return ReconnectGateHttpClient(kwargs["headers"], gated=factory_calls == 2)

    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=http_client_factory,
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    call: asyncio.Task[Any] | None = None
    try:
        await provider.start()
        await provider.handle_transport_failure(ConnectionError("closed"))
        call = asyncio.create_task(provider.call_tool("must_not_send", {}))
        await asyncio.wait_for(reconnect_entered.wait(), timeout=2)

        await asyncio.wait_for(provider.close(), timeout=2)

        with pytest.raises(RemoteMcpError, match="disconnected"):
            await asyncio.wait_for(call, timeout=2)
        assert all(not session.calls for session in FakeSession.instances)
        assert provider._owner_task is None
    finally:
        release_reconnect.set()
        if call is not None and not call.done():
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        await asyncio.wait_for(provider.close(), timeout=2)


@pytest.mark.asyncio
async def test_cancelled_reconnect_future_is_retrieved_when_owner_fails() -> None:
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    reconnect_entered = asyncio.Event()
    release_reconnect = asyncio.Event()
    factory_calls = 0

    class ReconnectGateHttpClient:
        def __init__(self, headers: dict[str, str], *, gated: bool) -> None:
            self.client = FakeHttpClient(headers)
            self.gated = gated

        async def __aenter__(self) -> ReconnectGateHttpClient:
            if self.gated:
                reconnect_entered.set()
                await release_reconnect.wait()
            await self.client.__aenter__()
            return self

        async def __aexit__(self, *_args: object) -> None:
            await self.client.__aexit__()

    def http_client_factory(**kwargs: Any) -> ReconnectGateHttpClient:
        nonlocal factory_calls
        factory_calls += 1
        return ReconnectGateHttpClient(kwargs["headers"], gated=factory_calls == 2)

    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=http_client_factory,
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    abandoned: asyncio.Task[Any] | None = None
    owner: asyncio.Task[None] | None = None
    try:
        await provider.start()
        await provider.handle_transport_failure(ConnectionError("closed"))
        abandoned = asyncio.create_task(provider.call_tool("cancel_then_fail", {}))
        await asyncio.wait_for(reconnect_entered.wait(), timeout=2)
        request = provider._active_request
        assert request is not None
        abandoned_future = request.future
        owner = provider._owner_task
        assert owner is not None

        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, timeout=2)
        await asyncio.sleep(0)
        gc.collect()

        assert abandoned_future.cancelled()
        assert not loop_errors

        result = await asyncio.wait_for(provider.call_tool("next_call", {}), timeout=2)
        assert result.content[0].text == "ok"
        assert [call[0] for call in FakeSession.instances[-1].calls] == ["next_call"]
    finally:
        release_reconnect.set()
        if abandoned is not None and not abandoned.done():
            abandoned.cancel()
            with suppress(asyncio.CancelledError):
                await abandoned
        if owner is not None and not owner.done():
            owner.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=2)
        await asyncio.wait_for(provider.close(), timeout=2)
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_caller_cancel_racing_call_result_leaves_no_unretrieved_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    call_started = asyncio.Event()
    release_call = asyncio.Event()

    async def controlled_call(
        _session: FakeSession,
        _name: str,
        _arguments: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> types.CallToolResult:
        call_started.set()
        await release_call.wait()
        return types.CallToolResult(content=[types.TextContent(type="text", text="raced")])

    monkeypatch.setattr(FakeSession, "call_tool", controlled_call)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    caller: asyncio.Task[Any] | None = None
    try:
        await provider.start()
        caller = asyncio.create_task(provider.call_tool("race", {}))
        await asyncio.wait_for(call_started.wait(), timeout=2)
        request = provider._active_request
        assert request is not None
        request_future = request.future
        release_call.set()
        caller.cancel()
        try:
            await caller
        except asyncio.CancelledError:
            pass
        async with asyncio.timeout(2):
            while not request_future.done():
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        gc.collect()

        assert request_future.done()
        assert not loop_errors
        result = await asyncio.wait_for(provider.call_tool("after_race", {}), timeout=2)
        assert result.content[0].text == "raced"
    finally:
        release_call.set()
        if caller is not None and not caller.done():
            caller.cancel()
            with suppress(asyncio.CancelledError):
                await caller
        await asyncio.wait_for(provider.close(), timeout=2)
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_caller_cancellation_cancels_only_its_remote_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_started = asyncio.Event()
    call_cancelled = asyncio.Event()

    async def controlled_call(
        _session: FakeSession,
        name: str,
        arguments: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> types.CallToolResult:
        if name == "blocked":
            call_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                call_cancelled.set()
                raise
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

    monkeypatch.setattr(FakeSession, "call_tool", controlled_call)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()

    abandoned = asyncio.create_task(provider.call_tool("blocked", {}))
    await asyncio.wait_for(call_started.wait(), timeout=2)
    next_call = asyncio.create_task(provider.call_tool("next", {}))
    async with asyncio.timeout(2):
        while provider._owner_queue is None or provider._owner_queue.qsize() != 1:
            await asyncio.sleep(0)
    abandoned.cancel()
    with pytest.raises(asyncio.CancelledError):
        await abandoned
    await asyncio.wait_for(call_cancelled.wait(), timeout=2)

    result = await asyncio.wait_for(next_call, timeout=2)

    assert result.content[0].text == "ok"
    assert provider.connected is True
    assert provider._owner_task is not None and not provider._owner_task.done()
    await provider.close()
    assert provider._owner_task is None


@pytest.mark.asyncio
async def test_concurrent_calls_remain_serialized(monkeypatch: pytest.MonkeyPatch) -> None:
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    active_calls = 0
    max_active_calls = 0
    call_order: list[str] = []

    async def controlled_call(
        _session: FakeSession,
        name: str,
        _arguments: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> types.CallToolResult:
        nonlocal active_calls, max_active_calls
        active_calls += 1
        max_active_calls = max(max_active_calls, active_calls)
        call_order.append(name)
        try:
            if name == "first":
                first_started.set()
                await release_first.wait()
            return types.CallToolResult(content=[types.TextContent(type="text", text=name)])
        finally:
            active_calls -= 1

    monkeypatch.setattr(FakeSession, "call_tool", controlled_call)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()
    first = asyncio.create_task(provider.call_tool("first", {}))
    await asyncio.wait_for(first_started.wait(), timeout=2)
    second = asyncio.create_task(provider.call_tool("second", {}))
    async with asyncio.timeout(2):
        while provider._owner_queue is None or provider._owner_queue.qsize() != 1:
            await asyncio.sleep(0)
    assert call_order == ["first"]

    release_first.set()
    first_result, second_result = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)

    assert first_result.content[0].text == "first"
    assert second_result.content[0].text == "second"
    assert call_order == ["first", "second"]
    assert max_active_calls == 1
    await provider.close()


@pytest.mark.asyncio
async def test_owner_failure_resolves_active_and_pending_requests_then_recreates_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_started = asyncio.Event()
    call_cancelled = asyncio.Event()

    async def controlled_call(
        _session: FakeSession,
        name: str,
        arguments: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> types.CallToolResult:
        if name == "blocked":
            call_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                call_cancelled.set()
                raise
        return types.CallToolResult(content=[types.TextContent(type="text", text="reconnected")])

    monkeypatch.setattr(FakeSession, "call_tool", controlled_call)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()
    active = asyncio.create_task(provider.call_tool("blocked", {}))
    await asyncio.wait_for(call_started.wait(), timeout=2)
    pending = asyncio.create_task(provider.call_tool("queued", {}))
    async with asyncio.timeout(2):
        while provider._owner_queue is None or provider._owner_queue.qsize() != 1:
            await asyncio.sleep(0)
    owner = provider._owner_task
    assert owner is not None
    owner.cancel()

    with pytest.raises(RemoteMcpError, match="outcome unknown"):
        await asyncio.wait_for(active, timeout=2)
    with pytest.raises(RemoteMcpError, match="disconnected"):
        await asyncio.wait_for(pending, timeout=2)
    await asyncio.wait_for(call_cancelled.wait(), timeout=2)
    assert provider.connected is False

    result = await asyncio.wait_for(provider.call_tool("after_owner_failure", {}), timeout=2)

    assert result.content[0].text == "reconnected"
    assert len(FakeClient.instances) == 2
    await provider.close()


@pytest.mark.asyncio
async def test_stale_connection_callback_cannot_disconnect_replacement() -> None:
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()
    stale_handler = FakeClient.instances[0].kwargs["message_handler"]
    await provider.handle_transport_failure(ConnectionError("closed"))

    await provider.call_tool("read_tool", {})
    await stale_handler(ConnectionError("old connection callback"))

    assert provider.connected is True
    assert len(FakeClient.instances) == 2
    await provider.close()


@pytest.mark.asyncio
async def test_close_resolves_pending_calls_and_only_explicit_start_reopens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_started = asyncio.Event()
    call_cancelled = asyncio.Event()

    async def controlled_call(
        _session: FakeSession,
        name: str,
        arguments: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> types.CallToolResult:
        if name == "blocked":
            call_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                call_cancelled.set()
                raise
        return types.CallToolResult(content=[types.TextContent(type="text", text="restarted")])

    monkeypatch.setattr(FakeSession, "call_tool", controlled_call)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
    )
    await provider.start()
    active = asyncio.create_task(provider.call_tool("blocked", {}))
    await asyncio.wait_for(call_started.wait(), timeout=2)
    pending = asyncio.create_task(provider.call_tool("queued", {}))
    async with asyncio.timeout(2):
        while provider._owner_queue is None or provider._owner_queue.qsize() != 1:
            await asyncio.sleep(0)
    await asyncio.wait_for(provider.close(), timeout=2)

    with pytest.raises(RemoteMcpError, match="outcome unknown"):
        await asyncio.wait_for(active, timeout=2)
    with pytest.raises(RemoteMcpError, match="disconnected"):
        await asyncio.wait_for(pending, timeout=2)
    await asyncio.wait_for(call_cancelled.wait(), timeout=2)
    with pytest.raises(RemoteMcpError, match="disconnected"):
        await provider.call_tool("must_not_reopen", {})

    await provider.close()
    await provider.start()
    result = await provider.call_tool("explicit_restart", {})

    assert result.content[0].text == "restarted"
    assert len(FakeClient.instances) == 2
    await provider.close()


@pytest.mark.asyncio
async def test_close_deadline_keeps_blocked_owner_closed_until_exit_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exit_entered = asyncio.Event()
    release_exit = asyncio.Event()
    original_exit = FakeClient.__aexit__

    async def blocked_exit(self: FakeClient, *args: object) -> None:
        exit_entered.set()
        try:
            await release_exit.wait()
        except asyncio.CancelledError:
            await release_exit.wait()
        await original_exit(self, *args)

    monkeypatch.setattr(FakeClient, "__aexit__", blocked_exit)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
        shutdown_timeout=0.05,
    )
    close_task: asyncio.Task[None] | None = None
    owner: asyncio.Task[None] | None = None
    try:
        await provider.start()
        owner = provider._owner_task
        assert owner is not None
        close_task = asyncio.create_task(provider.close())
        await asyncio.wait_for(exit_entered.wait(), timeout=2)

        done, _ = await asyncio.wait({close_task}, timeout=0.25)
        assert close_task in done, "close must return within its configured shutdown budget"
        with pytest.raises(RemoteMcpError, match="timed out"):
            await close_task
        assert provider._closed is True
        assert provider.connected is False
        assert not owner.done()
        with pytest.raises(RemoteMcpError, match="shutdown"):
            await asyncio.wait_for(provider.start(), timeout=0.25)
        assert len(FakeClient.instances) == 1

        release_exit.set()
        await asyncio.wait_for(owner, timeout=2)
        await asyncio.sleep(0)
        assert provider._owner_task is None

        await provider.start()
        result = await asyncio.wait_for(provider.call_tool("after_close", {}), timeout=2)
        assert result.content[0].text == "ok"
        assert len(FakeClient.instances) == 2
    finally:
        release_exit.set()
        if close_task is not None and not close_task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(close_task, timeout=2)
        if owner is not None and not owner.done():
            owner.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=2)
        await asyncio.wait_for(provider.close(), timeout=2)


@pytest.mark.asyncio
async def test_cancelled_close_waiter_propagates_and_cleanup_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exit_entered = asyncio.Event()
    release_exit = asyncio.Event()
    original_exit = FakeClient.__aexit__

    async def blocked_exit(self: FakeClient, *args: object) -> None:
        exit_entered.set()
        try:
            await release_exit.wait()
        except asyncio.CancelledError:
            await release_exit.wait()
        await original_exit(self, *args)

    monkeypatch.setattr(FakeClient, "__aexit__", blocked_exit)
    provider = RemoteMcpProvider(
        settings(),
        http_client_factory=lambda **kwargs: FakeHttpClient(kwargs["headers"]),
        transport_factory=fake_transport,
        client_factory=FakeClient,
        shutdown_timeout=0.05,
    )
    close_task: asyncio.Task[None] | None = None
    owner: asyncio.Task[None] | None = None
    retry_task: asyncio.Task[None] | None = None
    start_waiter: asyncio.Task[None] | None = None
    try:
        await provider.start()
        owner = provider._owner_task
        assert owner is not None
        close_task = asyncio.create_task(provider.close())
        await asyncio.wait_for(exit_entered.wait(), timeout=2)
        close_task.cancel()

        done, _ = await asyncio.wait({close_task}, timeout=0.2)
        assert close_task in done, "close must propagate caller cancellation promptly"
        with pytest.raises(asyncio.CancelledError):
            await close_task
        assert not owner.done()

        start_waiter = asyncio.create_task(provider.start())
        await asyncio.sleep(0)
        assert not start_waiter.done()
        start_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_waiter
        assert not owner.done()

        retry_task = asyncio.create_task(provider.close())
        done, _ = await asyncio.wait({retry_task}, timeout=0.2)
        assert retry_task in done, "a repeated close must use a finite shutdown budget"
        with pytest.raises(RemoteMcpError, match="timed out"):
            await retry_task

        release_exit.set()
        await asyncio.wait_for(owner, timeout=2)
        await provider.close()
        assert provider._owner_task is None
    finally:
        release_exit.set()
        for task in (close_task, retry_task, start_waiter):
            if task is not None and not task.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=2)
        if owner is not None and not owner.done():
            owner.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=2)
        await asyncio.wait_for(provider.close(), timeout=2)
