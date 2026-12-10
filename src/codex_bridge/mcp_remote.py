from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, suppress
from contextvars import Context
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, cast

from mcp import Client, MCPError, types
from mcp.client.streamable_http import (  # type: ignore[attr-defined]
    create_mcp_http_client,
    streamable_http_client,
)

from .config import GitHubMcpConfig
from .logging_utils import log_event


class RemoteMcpError(RuntimeError):
    """Raised for a safe, user-facing Remote MCP lifecycle or call failure."""

    def __init__(
        self,
        message: str,
        *,
        error_code: int | None = None,
        error_data: Any = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.error_data = error_data


_CALL_CANCELLED = object()
_CALL_CLOSED = object()


@dataclass(slots=True)
class _OwnerRequest:
    action: str
    future: asyncio.Future[Any]
    payload: dict[str, Any] = field(default_factory=dict)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    phase: str = "queued"


def _redact_secret(value: Any, secret: str | None) -> Any:
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, Mapping):
        return {
            _redact_secret(key, secret): _redact_secret(item, secret) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_secret(item, secret) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_secret(item, secret) for item in value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value).replace(secret, "[redacted]")


class RemoteMcpProvider:
    """One persistent Streamable HTTP MCP client for the configured GitHub server."""

    def __init__(
        self,
        config: GitHubMcpConfig,
        *,
        http_client_factory: Callable[..., Any] | None = None,
        transport_factory: Callable[..., Any] = streamable_http_client,
        client_factory: Callable[..., Any] | None = None,
        shutdown_timeout: float = 3.0,
    ) -> None:
        if shutdown_timeout <= 0:
            raise ValueError("shutdown_timeout must be positive")
        self.config = config
        self._http_client_factory = http_client_factory or create_mcp_http_client
        self._transport_factory = transport_factory
        self._client_factory = client_factory or Client
        self._stack: AsyncExitStack | None = None
        self._client: Any | None = None
        self._session: Any | None = None
        self._upstream_tools: tuple[types.Tool, ...] = ()
        self._connected = False
        self._disconnect_logged = False
        self._closed = False
        self._state_lock = asyncio.Lock()
        self._owner_task: asyncio.Task[None] | None = None
        self._owner_queue: asyncio.Queue[_OwnerRequest] | None = None
        self._owner_generation = 0
        self._active_request: _OwnerRequest | None = None
        self._close_requested = asyncio.Event()
        self._close_future: asyncio.Future[Any] | None = None
        self._shutdown_timeout = shutdown_timeout
        self._owner_cleanup_failed_generation: int | None = None
        self._connection_generation = 0

    @property
    def upstream_tools(self) -> tuple[types.Tool, ...]:
        return self._upstream_tools

    @property
    def connected(self) -> bool:
        return self._connected

    async def start(self) -> None:
        if not self.config.enabled:
            return
        deadline = asyncio.get_running_loop().time() + self._shutdown_timeout
        while True:
            wait_for: set[asyncio.Future[Any] | asyncio.Task[None]] = set()
            owner: asyncio.Task[None] | None = None
            owner_generation = self._owner_generation
            owner_queue = self._owner_queue
            async with self._state_lock:
                owner = self._owner_task
                owner_generation = self._owner_generation
                owner_queue = self._owner_queue
                if owner is not None and owner.done():
                    self._owner_finished(owner, owner_generation, owner_queue)
                    owner = self._owner_task
                    owner_queue = self._owner_queue
                if self._closed and owner is not None and not owner.done():
                    wait_for.add(owner)
                    if self._close_future is not None and not self._close_future.done():
                        wait_for.add(self._close_future)
                else:
                    if self._closed:
                        if self._owner_cleanup_failed_generation == owner_generation:
                            raise RemoteMcpError("GitHub Remote MCP shutdown failed")
                        if self._close_future is not None and self._close_future.done():
                            try:
                                self._close_future.result()
                            except BaseException:
                                raise RemoteMcpError("GitHub Remote MCP shutdown failed") from None
                        self._closed = False
                        self._close_future = None
                        self._close_requested = asyncio.Event()
                    if self._connected:
                        return
                    request = self._new_request("start")
                    queue = self._ensure_owner_locked()
                    queue.put_nowait(request)
                    owner = self._owner_task
                    break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0 or not wait_for:
                log_event(
                    "mcp.mount.start.wait_timeout",
                    provider="github",
                    owner_generation=owner_generation,
                )
                raise RemoteMcpError("GitHub Remote MCP shutdown is still in progress")
            done, _ = await asyncio.wait(wait_for, timeout=remaining)
            if not done and owner is not None and not owner.done():
                log_event(
                    "mcp.mount.start.wait_timeout",
                    provider="github",
                    owner_generation=owner_generation,
                )
                raise RemoteMcpError("GitHub Remote MCP shutdown is still in progress")
            if owner is not None and owner.done():
                self._owner_finished(owner, owner_generation, owner_queue)

        try:
            await self._wait_for_request(request)
        except RemoteMcpError:
            if owner is not None:
                cleanup_deadline = asyncio.get_running_loop().time() + self._shutdown_timeout
                remaining = cleanup_deadline - asyncio.get_running_loop().time()
                done, _ = await asyncio.wait({owner}, timeout=max(0.0, remaining))
                if not done:
                    owner.cancel()
                    log_event(
                        "mcp.mount.start.cleanup_timeout",
                        provider="github",
                        owner_generation=self._owner_generation,
                    )
                    raise RemoteMcpError("GitHub Remote MCP startup cleanup timed out") from None
                self._owner_finished(owner, self._owner_generation, self._owner_queue)
            raise

    def _new_request(self, action: str, **payload: Any) -> _OwnerRequest:
        return _OwnerRequest(
            action=action,
            future=asyncio.get_running_loop().create_future(),
            payload=payload,
        )

    def _ensure_owner_locked(self) -> asyncio.Queue[_OwnerRequest]:
        owner = self._owner_task
        queue = self._owner_queue
        if owner is not None and owner.done():
            self._owner_finished(owner, self._owner_generation, queue)
            owner = None
            queue = None
        if owner is None or queue is None:
            self._owner_generation += 1
            generation = self._owner_generation
            self._owner_cleanup_failed_generation = None
            queue = asyncio.Queue()
            self._owner_queue = queue
            owner = asyncio.create_task(
                self._run_owner(generation, queue),
                name=f"remote-mcp-owner-{generation}",
            )
            self._owner_task = owner

            def owner_done(completed: asyncio.Task[None]) -> None:
                self._owner_finished(completed, generation, queue)

            owner.add_done_callback(owner_done)
        return queue

    async def _wait_for_request(self, request: _OwnerRequest) -> Any:
        try:
            return await request.future
        except asyncio.CancelledError:
            request.cancelled.set()
            if request.future.done():
                if not request.future.cancelled():
                    request.future.exception()
            else:
                request.future.cancel()
            raise

    @staticmethod
    def _set_result(request: _OwnerRequest, result: Any = None) -> None:
        if not request.future.done():
            request.future.set_result(result)

    @staticmethod
    def _set_error(request: _OwnerRequest, error: BaseException) -> None:
        if not request.future.done():
            request.future.set_exception(error)

    async def _run_owner(
        self,
        owner_generation: int,
        queue: asyncio.Queue[_OwnerRequest],
    ) -> None:
        outcome = "stopped"
        log_event(
            "mcp.mount.owner.start",
            provider="github",
            owner_generation=owner_generation,
        )
        try:
            while True:
                request = await queue.get()
                self._active_request = request
                try:
                    if request.cancelled.is_set() and request.action != "close":
                        request.future.cancel()
                        continue
                    if self._closed and request.action != "close":
                        self._set_error(
                            request, RemoteMcpError("GitHub Remote MCP is disconnected")
                        )
                        continue
                    if request.action == "start":
                        if not self._connected:
                            connection_generation = self._connection_generation + 1
                            request.phase = "connecting"
                            log_event(
                                "mcp.mount.connect",
                                provider="github",
                                owner_generation=owner_generation,
                                connection_generation=connection_generation,
                            )
                            try:
                                await self._open(
                                    fetch_tools=True,
                                    owner_generation=owner_generation,
                                )
                            except Exception as exc:
                                self._mark_disconnected(type(exc).__name__)
                                log_event(
                                    "mcp.mount.connect.end",
                                    provider="github",
                                    owner_generation=owner_generation,
                                    connection_generation=connection_generation,
                                    outcome="failed",
                                    error_category=type(exc).__name__,
                                )
                                outcome = "startup_failed"
                                self._set_error(
                                    request,
                                    RemoteMcpError("GitHub Remote MCP startup failed"),
                                )
                                return
                        self._set_result(request)
                    elif request.action == "call":
                        result = await self._call_tool_owned(request, owner_generation)
                        if result is _CALL_CANCELLED:
                            request.future.cancel()
                        else:
                            self._set_result(request, result)
                    elif request.action == "disconnect":
                        self._mark_disconnected(request.payload["error_category"])
                        self._set_result(request)
                    elif request.action == "close":
                        self._mark_disconnected("shutdown")
                        closed = await self._close_stack(owner_generation=owner_generation)
                        if closed:
                            self._set_result(request)
                        else:
                            self._set_error(
                                request, RemoteMcpError("GitHub Remote MCP shutdown failed")
                            )
                            outcome = "close_error"
                            return
                        outcome = "closed"
                        return
                    else:
                        self._set_error(
                            request, RemoteMcpError("GitHub Remote MCP is disconnected")
                        )
                except asyncio.CancelledError:
                    if self._closed:
                        outcome = "closed"
                        break
                    outcome = "cancelled"
                    raise
                except Exception as exc:
                    self._set_error(request, exc)
                finally:
                    if self._active_request is request and request.future.done():
                        self._active_request = None
        except asyncio.CancelledError:
            if self._closed:
                outcome = "closed"
            else:
                raise
        except Exception:
            outcome = "failed"
            raise
        finally:
            try:
                closed = await self._close_stack(owner_generation=owner_generation)
                if not closed:
                    outcome = "close_error"
            except BaseException as exc:
                self._owner_cleanup_failed_generation = owner_generation
                log_event(
                    "mcp.mount.disconnect",
                    provider="github",
                    owner_generation=owner_generation,
                    error_category="close_error",
                )
                if not isinstance(exc, asyncio.CancelledError):
                    outcome = "failed"
            log_event(
                "mcp.mount.owner.stop",
                provider="github",
                owner_generation=owner_generation,
                outcome=outcome,
            )

    def _owner_finished(
        self,
        owner: asyncio.Task[None],
        owner_generation: int,
        queue: asyncio.Queue[_OwnerRequest] | None,
    ) -> None:
        if self._owner_task is not owner or self._owner_generation != owner_generation:
            return
        self._owner_task = None
        self._owner_queue = None
        failure: BaseException | None = None
        try:
            failure = owner.exception()
        except asyncio.CancelledError as exc:
            failure = exc
        cleanup_failed = self._owner_cleanup_failed_generation == owner_generation
        if failure is not None and not self._closed:
            self._connection_generation += 1
            self._mark_disconnected(type(failure).__name__)
            log_event(
                "mcp.mount.owner.error",
                provider="github",
                owner_generation=owner_generation,
                error_category=type(failure).__name__,
            )
        elif failure is not None and not isinstance(failure, asyncio.CancelledError):
            log_event(
                "mcp.mount.owner.error",
                provider="github",
                owner_generation=owner_generation,
                error_category=type(failure).__name__,
            )

        active = self._active_request
        if active is not None:
            if active.action == "close":
                if failure is not None or cleanup_failed:
                    self._set_error(active, RemoteMcpError("GitHub Remote MCP shutdown failed"))
                else:
                    self._set_result(active)
            elif active.action == "start":
                log_event(
                    "mcp.mount.connect.end",
                    provider="github",
                    owner_generation=owner_generation,
                    connection_generation=self._connection_generation,
                    outcome="failed",
                    error_category=(
                        type(failure).__name__ if failure is not None else "owner_stopped"
                    ),
                )
                self._set_error(active, RemoteMcpError("GitHub Remote MCP startup failed"))
            elif active.action == "call":
                if active.phase == "possibly_sent":
                    category = "outcome_unknown"
                    error = RemoteMcpError(
                        "GitHub Remote MCP call outcome unknown; the request was not retried"
                    )
                else:
                    category = "disconnected"
                    error = RemoteMcpError("GitHub Remote MCP is disconnected")
                log_event(
                    "mcp.mount.call.error",
                    provider="github",
                    tool_name=active.payload["upstream_name"],
                    owner_generation=owner_generation,
                    connection_generation=self._connection_generation,
                    error_category=category,
                )
                self._set_error(active, error)
            else:
                self._set_error(active, RemoteMcpError("GitHub Remote MCP is disconnected"))
            self._active_request = None

        if queue is not None:
            while True:
                try:
                    pending = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if pending.action == "close":
                    if failure is not None or cleanup_failed:
                        self._set_error(
                            pending, RemoteMcpError("GitHub Remote MCP shutdown failed")
                        )
                    else:
                        self._set_result(pending)
                elif pending.action == "start":
                    self._set_error(pending, RemoteMcpError("GitHub Remote MCP startup failed"))
                elif pending.action == "call":
                    self._set_error(pending, RemoteMcpError("GitHub Remote MCP is disconnected"))
                else:
                    self._set_result(pending)

    async def _open(self, *, fetch_tools: bool, owner_generation: int) -> None:
        if not await self._close_stack(owner_generation=owner_generation):
            raise RemoteMcpError("GitHub Remote MCP could not close its previous connection")
        stack = AsyncExitStack()
        self._stack = stack
        connection_generation = self._connection_generation
        try:
            headers = {"Authorization": f"Bearer {self.config.pat}"}
            if self.config.toolsets:
                headers["X-MCP-Toolsets"] = ",".join(self.config.toolsets)
            http_client = await stack.enter_async_context(
                self._http_client_factory(
                    headers=headers,
                )
            )
            transport = self._transport_factory(
                self.config.url,
                http_client=http_client,
                terminate_on_close=True,
            )
            client = self._client_factory(
                transport,
                mode="auto",
                message_handler=lambda message: self._on_message(message, connection_generation),
                cache=None,
            )
            await stack.enter_async_context(client)
            session = client.session
            if fetch_tools:
                self._upstream_tools = await self._fetch_all_tools(session)
            self._stack = stack
            self._client = client
            self._session = session
            self._connected = True
            self._disconnect_logged = False
            log_event(
                "mcp.mount.connect.end",
                provider="github",
                owner_generation=owner_generation,
                connection_generation=connection_generation,
                outcome="connected",
            )
        except BaseException:
            try:
                await self._close_stack(owner_generation=owner_generation)
            except Exception:
                log_event(
                    "mcp.mount.disconnect",
                    provider="github",
                    owner_generation=owner_generation,
                    error_category="close_error",
                )
            raise

    async def _fetch_all_tools(self, session: Any) -> tuple[types.Tool, ...]:
        tools: list[types.Tool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        page = 0
        while True:
            if cursor is None:
                result = await session.list_tools()
            else:
                result = await session.list_tools(
                    params=types.PaginatedRequestParams(cursor=cursor)
                )
            page += 1
            page_tools = tuple(result.tools)
            tools.extend(page_tools)
            log_event(
                "mcp.tools.list",
                provider="github",
                page=page,
                upstream_tool_count=len(page_tools),
            )
            next_cursor = result.next_cursor
            if next_cursor is None:
                return tuple(tools)
            if next_cursor in seen_cursors:
                raise RemoteMcpError("GitHub Remote MCP returned a pagination cycle")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    async def call_tool(
        self,
        upstream_name: str,
        arguments: dict[str, Any] | None,
        *,
        input_responses: types.InputResponses | None = None,
        request_state: str | None = None,
        meta: types.RequestParamsMeta | None = None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        if not self.config.enabled:
            raise RemoteMcpError("GitHub Remote MCP is disabled")
        async with self._state_lock:
            if self._closed:
                raise RemoteMcpError("GitHub Remote MCP is disconnected")
            request = self._new_request(
                "call",
                upstream_name=upstream_name,
                arguments=arguments,
                input_responses=input_responses,
                request_state=request_state,
                meta=meta,
            )
            queue = self._ensure_owner_locked()
            queue.put_nowait(request)
        return cast(
            types.CallToolResult | types.InputRequiredResult, await self._wait_for_request(request)
        )

    async def _call_tool_owned(
        self,
        request: _OwnerRequest,
        owner_generation: int,
    ) -> types.CallToolResult | types.InputRequiredResult | object:
        upstream_name = request.payload["upstream_name"]
        if not self._connected:
            request.phase = "connecting"
            next_generation = self._connection_generation + 1
            log_event(
                "mcp.mount.connect",
                provider="github",
                owner_generation=owner_generation,
                connection_generation=next_generation,
                reconnect=True,
            )
            try:
                await self._open(fetch_tools=False, owner_generation=owner_generation)
            except Exception as exc:
                self._mark_disconnected(type(exc).__name__)
                log_event(
                    "mcp.mount.connect.end",
                    provider="github",
                    owner_generation=owner_generation,
                    connection_generation=next_generation,
                    outcome="failed",
                    error_category=type(exc).__name__,
                )
                raise RemoteMcpError("GitHub Remote MCP is disconnected") from None
            log_event(
                "mcp.mount.reconnect",
                provider="github",
                owner_generation=owner_generation,
                connection_generation=self._connection_generation,
                outcome="connected",
            )

        if request.cancelled.is_set():
            request.future.cancel()
            return _CALL_CANCELLED
        if self._closed or self._close_requested.is_set():
            raise RemoteMcpError("GitHub Remote MCP is disconnected")

        session = self._session
        if session is None:
            raise RemoteMcpError("GitHub Remote MCP is disconnected")

        started = perf_counter()
        connection_generation = self._connection_generation
        log_event(
            "mcp.mount.call.start",
            provider="github",
            tool_name=upstream_name,
            owner_generation=owner_generation,
            connection_generation=connection_generation,
        )

        async def call_if_admitted() -> object:
            if request.cancelled.is_set():
                return _CALL_CANCELLED
            if self._closed or self._close_requested.is_set():
                return _CALL_CLOSED
            request.phase = "possibly_sent"
            return cast(
                types.CallToolResult | types.InputRequiredResult,
                await session.call_tool(
                    upstream_name,
                    request.payload["arguments"],
                    input_responses=request.payload["input_responses"],
                    request_state=request.payload["request_state"],
                    meta=request.payload["meta"],
                    allow_input_required=True,
                ),
            )

        call_task = asyncio.create_task(
            call_if_admitted(),
            name=f"remote-mcp-call-{owner_generation}",
            context=Context(),
        )
        cancel_task = asyncio.create_task(request.cancelled.wait(), context=Context())
        close_task = asyncio.create_task(self._close_requested.wait(), context=Context())
        try:
            done, _ = await asyncio.wait(
                {call_task, cancel_task, close_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if call_task not in done:
                call_task.cancel()
                with suppress(BaseException):
                    await call_task
                if request.cancelled.is_set():
                    request.future.cancel()
                    return _CALL_CANCELLED
                if request.phase != "possibly_sent":
                    raise RemoteMcpError("GitHub Remote MCP is disconnected")
                log_event(
                    "mcp.mount.call.error",
                    provider="github",
                    tool_name=upstream_name,
                    duration=perf_counter() - started,
                    owner_generation=owner_generation,
                    connection_generation=connection_generation,
                    error_category="outcome_unknown",
                )
                raise RemoteMcpError(
                    "GitHub Remote MCP call outcome unknown; the request was not retried"
                )
            try:
                result = call_task.result()
                if result is _CALL_CANCELLED:
                    request.future.cancel()
                    return _CALL_CANCELLED
                if result is _CALL_CLOSED:
                    log_event(
                        "mcp.mount.call.error",
                        provider="github",
                        tool_name=upstream_name,
                        duration=perf_counter() - started,
                        owner_generation=owner_generation,
                        connection_generation=connection_generation,
                        error_category="disconnected",
                    )
                    raise RemoteMcpError("GitHub Remote MCP is disconnected")
            except MCPError as exc:
                if exc.code == types.CONNECTION_CLOSED:
                    self._mark_disconnected("connection_closed", connection_generation)
                    log_event(
                        "mcp.mount.call.error",
                        provider="github",
                        tool_name=upstream_name,
                        duration=perf_counter() - started,
                        error_category="outcome_unknown",
                    )
                    raise RemoteMcpError(
                        "GitHub Remote MCP call outcome unknown; the request was not retried"
                    ) from None
                if exc.code == types.REQUEST_TIMEOUT:
                    log_event(
                        "mcp.mount.call.error",
                        provider="github",
                        tool_name=upstream_name,
                        duration=perf_counter() - started,
                        error_category="outcome_unknown",
                    )
                    raise RemoteMcpError(
                        "GitHub Remote MCP call outcome unknown; the request was not retried"
                    ) from None

                safe_message = _redact_secret(exc.message, self.config.pat)
                safe_data = _redact_secret(exc.data, self.config.pat)
                log_event(
                    "mcp.mount.call.error",
                    provider="github",
                    tool_name=upstream_name,
                    duration=perf_counter() - started,
                    error_category="upstream_error",
                )
                raise RemoteMcpError(
                    f"GitHub Remote MCP error ({exc.code}): {safe_message}",
                    error_code=exc.code,
                    error_data=safe_data,
                ) from None
            except RemoteMcpError:
                raise
            except asyncio.CancelledError:
                if request.cancelled.is_set():
                    request.future.cancel()
                    return _CALL_CANCELLED
                raise
            except Exception:
                self._mark_disconnected("outcome_unknown", connection_generation)
                log_event(
                    "mcp.mount.call.error",
                    provider="github",
                    tool_name=upstream_name,
                    duration=perf_counter() - started,
                    error_category="outcome_unknown",
                )
                raise RemoteMcpError(
                    "GitHub Remote MCP call outcome unknown; the request was not retried"
                ) from None
            log_event(
                "mcp.mount.call.end",
                provider="github",
                tool_name=upstream_name,
                duration=perf_counter() - started,
                owner_generation=owner_generation,
                connection_generation=connection_generation,
            )
            return cast(types.CallToolResult | types.InputRequiredResult, result)
        except asyncio.CancelledError:
            call_task.cancel()
            with suppress(BaseException):
                await call_task
            raise
        finally:
            cancel_task.cancel()
            close_task.cancel()
            await asyncio.gather(cancel_task, close_task, return_exceptions=True)

    async def handle_transport_failure(self, error: Exception | None = None) -> None:
        error_category = type(error).__name__ if error is not None else "transport"
        async with self._state_lock:
            if self._closed:
                return
            if self._owner_task is None:
                self._mark_disconnected(error_category)
                return
            request = self._new_request("disconnect", error_category=error_category)
            queue = self._ensure_owner_locked()
            queue.put_nowait(request)
        await self._wait_for_request(request)

    async def _on_message(self, message: object, connection_generation: int) -> None:
        if connection_generation != self._connection_generation:
            return
        if isinstance(message, Exception):
            self._mark_disconnected(type(message).__name__, connection_generation)
            return
        if getattr(message, "method", None) == "notifications/tools/list_changed":
            log_event("mcp.tools.list", provider="github", notification="list_changed")

    def _mark_disconnected(
        self,
        error_category: str,
        connection_generation: int | None = None,
    ) -> None:
        if (
            connection_generation is not None
            and connection_generation != self._connection_generation
        ):
            return
        self._connected = False
        if not self._disconnect_logged:
            logged_generation = (
                connection_generation
                if connection_generation is not None
                else self._connection_generation
            )
            log_event(
                "mcp.mount.disconnect",
                provider="github",
                error_category=error_category,
                connection_generation=logged_generation,
            )
            self._disconnect_logged = True

    async def _close_stack(self, *, owner_generation: int | None = None) -> bool:
        stack = self._stack
        self._stack = None
        self._client = None
        self._session = None
        self._connected = False
        self._connection_generation += 1
        if stack is not None:
            try:
                await stack.aclose()
            except asyncio.CancelledError:
                if owner_generation is not None:
                    self._owner_cleanup_failed_generation = owner_generation
                log_event(
                    "mcp.mount.disconnect",
                    provider="github",
                    owner_generation=owner_generation,
                    connection_generation=self._connection_generation - 1,
                    error_category="close_error",
                )
                raise
            except Exception:
                if owner_generation is not None:
                    self._owner_cleanup_failed_generation = owner_generation
                log_event(
                    "mcp.mount.disconnect",
                    provider="github",
                    owner_generation=owner_generation,
                    connection_generation=self._connection_generation - 1,
                    error_category="close_error",
                )
                return False
        return True

    @staticmethod
    def _consume_future_exception(future: asyncio.Future[Any]) -> None:
        if not future.cancelled():
            future.exception()

    def _resolve_requests_on_shutdown_timeout(
        self,
        owner_generation: int,
        queue: asyncio.Queue[_OwnerRequest] | None,
    ) -> None:
        active = self._active_request
        if active is not None and active.action != "close":
            if active.action == "call":
                if active.phase == "possibly_sent":
                    error = RemoteMcpError(
                        "GitHub Remote MCP call outcome unknown; the request was not retried"
                    )
                    category = "outcome_unknown"
                else:
                    error = RemoteMcpError("GitHub Remote MCP is disconnected")
                    category = "disconnected"
                log_event(
                    "mcp.mount.call.error",
                    provider="github",
                    tool_name=active.payload["upstream_name"],
                    owner_generation=owner_generation,
                    connection_generation=self._connection_generation,
                    error_category=category,
                )
            elif active.action == "start":
                error = RemoteMcpError("GitHub Remote MCP startup failed")
            else:
                error = RemoteMcpError("GitHub Remote MCP is disconnected")
            self._set_error(active, error)

        if queue is None:
            return
        close_requests: list[_OwnerRequest] = []
        while True:
            try:
                pending = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if pending.action == "close":
                close_requests.append(pending)
            elif pending.action == "start":
                self._set_error(pending, RemoteMcpError("GitHub Remote MCP startup failed"))
            elif pending.action == "call":
                self._set_error(pending, RemoteMcpError("GitHub Remote MCP is disconnected"))
            else:
                self._set_result(pending)
        for request in close_requests:
            queue.put_nowait(request)

    async def close(self) -> None:
        if not self.config.enabled:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._shutdown_timeout
        close_future: asyncio.Future[Any] | None
        owner: asyncio.Task[None] | None
        owner_generation: int
        queue: asyncio.Queue[_OwnerRequest] | None
        async with self._state_lock:
            if not self._closed:
                self._closed = True
                self._close_requested.set()
                self._mark_disconnected("shutdown")
            owner = self._owner_task
            queue = self._owner_queue
            owner_generation = self._owner_generation
            if owner is not None and owner.done():
                self._owner_finished(owner, owner_generation, queue)
                owner = self._owner_task
                queue = self._owner_queue
            close_future = self._close_future
            if owner is None:
                self._mark_disconnected("shutdown")
                if close_future is None:
                    return
            elif close_future is None:
                request = self._new_request("close")
                request.future.add_done_callback(self._consume_future_exception)
                self._close_future = request.future
                if queue is None:
                    self._set_error(request, RemoteMcpError("GitHub Remote MCP shutdown failed"))
                else:
                    queue.put_nowait(request)
                close_future = request.future
            active = self._active_request
            if owner is not None and active is not None and active.phase == "connecting":
                owner.cancel()

        wait_for: set[asyncio.Future[Any] | asyncio.Task[None]] = set()
        if close_future is not None and not close_future.done():
            wait_for.add(close_future)
        if owner is not None and not owner.done():
            wait_for.add(owner)
        remaining = deadline - loop.time()
        done, _ = (
            await asyncio.wait(wait_for, timeout=max(0.0, remaining))
            if wait_for
            else (set(), set())
        )
        if wait_for and not wait_for.issubset(done):
            if owner is not None and not owner.done():
                owner.cancel()
            self._resolve_requests_on_shutdown_timeout(owner_generation, queue)
            log_event(
                "mcp.mount.close.timeout",
                provider="github",
                owner_generation=owner_generation,
            )
            raise RemoteMcpError("GitHub Remote MCP shutdown timed out")
        if owner is not None and owner.done():
            self._owner_finished(owner, owner_generation, queue)
        if close_future is not None and close_future.done():
            try:
                close_future.result()
            except BaseException:
                log_event(
                    "mcp.mount.close.error",
                    provider="github",
                    owner_generation=owner_generation,
                    error_category="close_error",
                )
                raise RemoteMcpError("GitHub Remote MCP shutdown failed") from None
