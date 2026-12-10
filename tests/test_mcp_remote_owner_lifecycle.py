from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

import pytest
import uvicorn
from mcp import Client, types
from mcp.server import MCPServer

import codex_bridge.mcp_remote as remote_module
from codex_bridge.config import GitHubMcpConfig
from codex_bridge.mcp_remote import RemoteMcpProvider
from codex_bridge.mcp_router import ToolRouter


class TrackingClient:
    """Record task ownership around the real SDK client's async context."""

    instances: list[TrackingClient] = []

    def __init__(self, transport: object, **kwargs: Any) -> None:
        self._client = Client(transport, **kwargs)
        self.enter_task: asyncio.Task[Any] | None = None
        self.exit_task: asyncio.Task[Any] | None = None
        self.__class__.instances.append(self)

    @property
    def session(self) -> Any:
        return self._client.session

    async def __aenter__(self) -> TrackingClient:
        self.enter_task = asyncio.current_task()
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.exit_task = asyncio.current_task()
        await self._client.__aexit__(*exc_info)


@pytest.mark.asyncio
async def test_real_sdk_reconnect_stays_within_one_owner_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    TrackingClient.instances = []
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        remote_module,
        "log_event",
        lambda category, **fields: events.append((category, fields)),
    )

    upstream = MCPServer("local-r1-fixture", log_level="CRITICAL")
    native = MCPServer("native-r1-fixture", log_level="CRITICAL")

    @upstream.tool()
    async def fixture_tool() -> str:
        return "ok"

    @native.tool()
    async def native_fixture() -> str:
        return "native-ok"

    app = upstream.streamable_http_app()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_config=None,
            access_log=False,
            log_level="critical",
        )
    )
    server_task = asyncio.create_task(server.serve(), name="r1-local-upstream")
    provider: RemoteMcpProvider | None = None
    router: ToolRouter | None = None
    lifecycle_release = asyncio.Event()
    lifecycle_started = asyncio.Event()
    lifecycle_cancelled = asyncio.Event()

    async def bridge_lifespan_like_task() -> None:
        assert router is not None
        await router.start()
        lifecycle_started.set()
        try:
            await lifecycle_release.wait()
        except asyncio.CancelledError:
            lifecycle_cancelled.set()
            raise

    lifecycle_task: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(8):
            while not server.started:
                if server_task.done():
                    await server_task
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            provider = RemoteMcpProvider(
                GitHubMcpConfig(
                    enabled=True,
                    pat="fixture-token",
                    url=f"http://127.0.0.1:{port}/mcp",
                ),
                client_factory=TrackingClient,
            )
            router = ToolRouter(native, provider)
            lifecycle_task = asyncio.create_task(
                bridge_lifespan_like_task(), name="r1-lifespan-like"
            )
            await lifecycle_started.wait()

            await provider.handle_transport_failure(ConnectionError("fixture disconnect"))
            result = await router.call_tool(
                None,
                types.CallToolRequestParams(
                    name="github_fixture_tool",
                    arguments={},
                ),
            )

            assert isinstance(result, types.CallToolResult)
            assert result.is_error is False
            assert result.content[0].text == "ok"
            assert provider.connected is True
            assert lifecycle_task.done() is False
            assert lifecycle_cancelled.is_set() is False
            native_result = await router.call_tool(
                None,
                types.CallToolRequestParams(name="native_fixture", arguments={}),
            )
            assert isinstance(native_result, types.CallToolResult)
            assert native_result.content[0].text == "native-ok"
            assert len(TrackingClient.instances) == 2
            await router.shutdown()
            assert provider._owner_task is None
            assert all(
                client.enter_task is client.exit_task for client in TrackingClient.instances
            ), [
                (
                    client.enter_task.get_name() if client.enter_task is not None else None,
                    client.exit_task.get_name() if client.exit_task is not None else None,
                    client.enter_task is client.exit_task,
                )
                for client in TrackingClient.instances
            ]

            lifecycle_release.set()
            await lifecycle_task

        assert not [
            fields
            for category, fields in events
            if category == "mcp.mount.disconnect" and fields.get("error_category") == "close_error"
        ]
        assert any(
            category == "mcp.mount.reconnect" and fields.get("outcome") == "connected"
            for category, fields in events
        )
        assert any(
            category == "mcp.mount.owner.stop" and fields.get("outcome") == "closed"
            for category, fields in events
        )
        assert not [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task()
            and task.get_name().startswith(("remote-mcp-owner-", "remote-mcp-call-"))
        ]
    finally:
        lifecycle_release.set()
        if router is not None:
            with suppress(BaseException):
                async with asyncio.timeout(2):
                    await router.shutdown()
        elif provider is not None:
            with suppress(BaseException):
                async with asyncio.timeout(2):
                    await provider.close()
        if lifecycle_task is not None and not lifecycle_task.done():
            lifecycle_task.cancel()
            with suppress(BaseException):
                async with asyncio.timeout(2):
                    await lifecycle_task
        server.should_exit = True
        with suppress(BaseException):
            async with asyncio.timeout(3):
                await server_task
