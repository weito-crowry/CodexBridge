from __future__ import annotations

import asyncio
import base64
import binascii
import json
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from copy import deepcopy
from datetime import UTC, datetime
from inspect import isawaitable
from typing import Any, Protocol, cast

from mcp import Client, MCPError, types
from mcp.client.streamable_http import (  # type: ignore[attr-defined]
    create_mcp_http_client,
    streamable_http_client,
)

from .config import ExecutionTargetConfig
from .final_answers import (
    FINAL_ANSWER_SOURCE,
    MAX_FINAL_ANSWER_UTF16_CODE_UNITS,
    is_valid_final_answer_identifier,
)
from .logging_utils import log_event
from .models import (
    ApprovalDecision,
    ApprovalsReviewer,
    RequestId,
    SandboxMode,
    validate_approvals_reviewer,
    validate_sandbox_mode,
)
from .native_tasks import is_native_task_thread_id
from .setup_capabilities import project_public_capabilities

_REQUIRED_TARGET_TOOLS = frozenset(
    {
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
    }
)

_WORKFLOW_CHILD_JOB_STATES = frozenset({"ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED"})
_WORKFLOW_CHILD_ACTIVE_STATES = frozenset({"in_progress", "running"})
_WORKFLOW_CHILD_TERMINAL_STATES = frozenset(
    {"completed", "failed", "interrupted", "succeeded", "timed_out"}
)


def _mapping_value(value: object, key: str) -> object:
    return value.get(key) if isinstance(value, Mapping) else None


_WRITE_TOOLS = frozenset(
    {
        "codex_start",
        "codex_continue",
        "codex_steer",
        "codex_approval",
        "codex_user_input",
        "codex_interrupt",
    }
)
_CONNECT_TIMEOUT_SECONDS = 3.0
_MAX_RUNNING_NATIVE_THREADS = 100
_MAX_RUNNING_NATIVE_TASKS = 100
_MAX_RUNNING_WORKFLOW_ROOTS = 100
_MAX_RUNNING_VIRTUAL_THREADS = _MAX_RUNNING_NATIVE_TASKS + _MAX_RUNNING_WORKFLOW_ROOTS
_MAX_RUNNING_THREAD_ROWS = _MAX_RUNNING_NATIVE_THREADS + _MAX_RUNNING_VIRTUAL_THREADS
_MAX_WORKFLOW_CHILD_ORIGINS = 4096
_WORKFLOW_WAIT_POLL_SECONDS = 0.5


class ExecutionTargetError(ValueError):
    """An execution target failed with a safe, user-facing message."""


class BridgePort(Protocol):
    def has_pending_request(self, request_id: RequestId) -> bool: ...

    async def start(
        self,
        cwd: str,
        prompt: str,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox_mode: SandboxMode | None = None,
        approvals_reviewer: ApprovalsReviewer = "auto_review",
        title: str | None = None,
    ) -> dict[str, Any]: ...

    async def model_capabilities(self) -> dict[str, Any]: ...

    async def continue_thread(self, thread_id: str, prompt: str) -> dict[str, Any]: ...

    async def wait(
        self, thread_id: str, turn_id: str, timeout_seconds: float | None = None
    ) -> dict[str, Any]: ...

    async def steer(self, thread_id: str, turn_id: str, prompt: str) -> dict[str, Any]: ...

    async def approve(
        self, request_id: RequestId, decision: ApprovalDecision
    ) -> dict[str, Any]: ...

    async def answer_user_input(
        self, request_id: RequestId, answers: dict[str, list[str]]
    ) -> dict[str, Any]: ...

    async def interrupt(self, thread_id: str, turn_id: str) -> dict[str, Any]: ...

    async def threads(
        self,
        thread_id: str | None = None,
        *,
        include_history: bool = False,
        limit: int = 20,
        cursor: str | None = None,
        running_only: bool = False,
    ) -> dict[str, Any]: ...

    async def status(
        self, thread_id: str, turn_id: str | None = None, activity_limit: int = 20
    ) -> dict[str, Any]: ...

    async def final_answer_async(self, thread_id: str, turn_id: str) -> dict[str, object]: ...

    def final_answer(self, thread_id: str, turn_id: str) -> dict[str, object]: ...


def _extract_dict_result(result: object) -> dict[str, Any]:
    if isinstance(result, types.InputRequiredResult):
        raise ExecutionTargetError(
            "execution target returned an incompatible input-required result"
        )
    if not isinstance(result, types.CallToolResult):
        raise ExecutionTargetError("execution target returned an incompatible result")
    if result.is_error:
        raise ExecutionTargetError("execution target returned an upstream tool error")
    structured = result.structured_content
    if isinstance(structured, dict):
        return structured
    if len(result.content) == 1 and isinstance(result.content[0], types.TextContent):
        try:
            parsed = json.loads(result.content[0].text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    raise ExecutionTargetError("execution target returned a malformed result")


def _bounded_wait_seconds(bridge: object, requested: float | None) -> float:
    default = getattr(bridge, "_wait_default_seconds", 30.0)
    maximum = getattr(bridge, "_wait_max_seconds", 300.0)
    if not isinstance(default, (int, float)):
        default = 30.0
    if not isinstance(maximum, (int, float)):
        maximum = 300.0
    timeout = default if requested is None else requested
    if timeout < 0:
        raise ExecutionTargetError("timeout_seconds must not be negative")
    return float(min(timeout, maximum))


class ExecutionTargetClient:
    """Persistent MCP connection for one remote leaf CodexBridge."""

    def __init__(
        self,
        config: ExecutionTargetConfig,
        *,
        http_client_factory: Any = create_mcp_http_client,
        transport_factory: Any = streamable_http_client,
        client_factory: Any = Client,
    ) -> None:
        if config.kind != "remote" or config.url is None:
            raise ValueError("execution target client requires a remote target")
        self.config = config
        self._http_client_factory = http_client_factory
        self._transport_factory = transport_factory
        self._client_factory = client_factory
        self._connect_lock = asyncio.Lock()
        self._stack: AsyncExitStack | None = None
        self._session: Any | None = None
        self._connected = False
        self._leaf_target_id: str | None = None
        self._supported_tools: frozenset[str] = frozenset()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def leaf_target_id(self) -> str | None:
        return self._leaf_target_id

    def supports_tool(self, name: str) -> bool:
        return name in self._supported_tools

    async def start(self) -> None:
        try:
            async with asyncio.timeout(_CONNECT_TIMEOUT_SECONDS):
                async with self._connect_lock:
                    if self._connected:
                        return
                    await self._close_stack()
                    await self._open()
                    await self._validate_leaf()
                    self._connected = True
            log_event("target.connect", target_id=self.config.id)
        except Exception:
            async with self._connect_lock:
                await self._close_stack()
            self._connected = False
            log_event("target.disconnect", target_id=self.config.id, error_category="unavailable")
            raise ExecutionTargetError("execution target is unavailable") from None

    async def _open(self) -> None:
        stack = AsyncExitStack()
        try:
            http_client = await stack.enter_async_context(self._http_client_factory())
            transport = self._transport_factory(
                self.config.url,
                http_client=http_client,
                terminate_on_close=True,
            )
            client = self._client_factory(transport, mode="auto", cache=None)
            await stack.enter_async_context(client)
            self._session = client.session
            self._stack = stack
        except BaseException:
            await stack.aclose()
            raise

    async def _list_tools(self, session: Any) -> set[str]:
        names: set[str] = set()
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            if cursor is None:
                page = await session.list_tools()
            else:
                page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
            names.update(tool.name for tool in page.tools)
            next_cursor = page.next_cursor
            if next_cursor is None:
                return names
            if next_cursor in seen:
                raise ExecutionTargetError("execution target returned a tool-list pagination cycle")
            seen.add(next_cursor)
            cursor = next_cursor

    async def _validate_leaf(self) -> None:
        session = self._session
        if session is None:
            raise ExecutionTargetError("execution target is unavailable")
        tool_names = await self._list_tools(session)
        if not _REQUIRED_TARGET_TOOLS.issubset(tool_names):
            raise ExecutionTargetError("execution target is protocol-incompatible")
        targets = _extract_dict_result(await session.call_tool("codex_targets", {}))
        rows = targets.get("targets")
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or targets.get("selection_required") is not False
            or not isinstance(rows[0], dict)
            or not isinstance(rows[0].get("id"), str)
            or not rows[0]["id"]
        ):
            raise ExecutionTargetError("execution target must be a single-target leaf")
        self._leaf_target_id = rows[0]["id"]
        self._supported_tools = frozenset(tool_names)

    async def _close_stack(self) -> None:
        stack = self._stack
        self._stack = None
        self._session = None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:
                pass

    async def _session_for_call(self) -> Any:
        if not self._connected:
            await self.start()
        session = self._session
        if not self._connected or session is None:
            raise ExecutionTargetError("execution target is unavailable")
        return session

    async def probe(self) -> bool:
        try:
            session = await self._session_for_call()
            async with asyncio.timeout(_CONNECT_TIMEOUT_SECONDS):
                result = _extract_dict_result(await session.call_tool("codex_targets", {}))
            rows = result.get("targets")
            available = (
                isinstance(rows, list)
                and len(rows) == 1
                and result.get("selection_required") is False
            )
            self._connected = available
            return available
        except Exception:
            self._connected = False
            log_event("target.disconnect", target_id=self.config.id, error_category="unavailable")
            return False

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        session = await self._session_for_call()
        if name == "codex_final_answer" and not self.supports_tool(name):
            raise ExecutionTargetError("execution target does not support final-answer retrieval")
        try:
            result = await session.call_tool(name, arguments)
            return _extract_dict_result(result)
        except ExecutionTargetError:
            raise
        except Exception as exc:
            self._connected = False
            if isinstance(exc, MCPError) and exc.code not in {
                types.CONNECTION_CLOSED,
                types.REQUEST_TIMEOUT,
            }:
                raise ExecutionTargetError("execution target returned an upstream error") from None
            if name in _WRITE_TOOLS:
                raise ExecutionTargetError(
                    "execution target call outcome unknown; request was not retried"
                ) from None
            raise ExecutionTargetError("execution target call failed") from None

    async def setup_capabilities(self) -> dict[str, Any]:
        session = await self._session_for_call()
        target_id = self._leaf_target_id
        if target_id is None:
            targets = _extract_dict_result(await session.call_tool("codex_targets", {}))
            rows = targets.get("targets")
            if (
                not isinstance(rows, list)
                or len(rows) != 1
                or not isinstance(rows[0], dict)
                or not isinstance(rows[0].get("id"), str)
            ):
                raise ExecutionTargetError("execution target is unavailable")
            target_id = rows[0]["id"]
            self._leaf_target_id = target_id
        return await self.call_tool("codex_setup_capabilities", {"target_id": target_id})

    async def close(self) -> None:
        async with self._connect_lock:
            was_connected = self._connected
            self._connected = False
            await self._close_stack()
        if was_connected:
            log_event("target.disconnect", target_id=self.config.id, error_category="shutdown")


def _public_thread_id(target: ExecutionTargetConfig, native_thread_id: str) -> str:
    return native_thread_id if target.kind == "local" else f"{target.id}::{native_thread_id}"


def _request_handle(target_id: str, request_id: object) -> str:
    if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
        raise ExecutionTargetError("remote pending request id is malformed")
    payload = json.dumps({"request_id": request_id}, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{target_id}::request::{encoded}"


def _running_thread_timestamp(row: Mapping[str, Any]) -> float:
    value = (
        row.get("updatedAt")
        or row.get("updated_at")
        or row.get("createdAt")
        or row.get("created_at")
    )
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        timestamp = float(value)
        return timestamp / 1000 if timestamp > 100_000_000_000 else timestamp
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        timestamp = float(value)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return timestamp / 1000 if timestamp > 100_000_000_000 else timestamp


def _parse_request_handle(value: RequestId) -> tuple[str, RequestId] | None:
    if not isinstance(value, str) or "::request::" not in value:
        return None
    parts = value.split("::")
    if len(parts) != 3 or parts[1] != "request" or not parts[0] or not parts[2]:
        raise ExecutionTargetError("request handle is malformed")
    encoded = parts[2]
    if any(
        character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for character in encoded
    ):
        raise ExecutionTargetError("request handle is malformed")
    try:
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        decoded = json.loads(raw)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise ExecutionTargetError("request handle is malformed") from None
    request_id = (
        decoded.get("request_id")
        if isinstance(decoded, dict) and set(decoded) == {"request_id"}
        else None
    )
    if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
        raise ExecutionTargetError("request handle is malformed")
    return parts[0], request_id


class ExecutionTargetRouter:
    """Route public MCP execution tools to a local bridge or configured remote leaf."""

    def __init__(
        self,
        targets: tuple[ExecutionTargetConfig, ...],
        local_bridge: Any,
        *,
        remote_clients: Mapping[str, Any] | None = None,
        runtime_lookup: Callable[[], object | None] | None = None,
    ) -> None:
        self.targets = targets
        self._local_bridge = local_bridge
        supplied = {} if remote_clients is None else dict(remote_clients)
        self._remote_clients = {
            target.id: supplied.get(target.id, ExecutionTargetClient(target))
            for target in targets
            if target.kind == "remote"
        }
        self._by_id = {target.id: target for target in targets}
        self._local = next(target for target in targets if target.kind == "local")
        self._runtime_lookup = runtime_lookup
        self._terminal_publisher: Callable[[str, str, str], None] | None = None
        self._workflow_child_origins: dict[tuple[str, str], tuple[str, str] | None] = {}

    def set_terminal_publisher(self, publisher: Callable[[str, str, str], None] | None) -> None:
        self._terminal_publisher = publisher

    def _runtime(self) -> object | None:
        if self._runtime_lookup is None:
            return None
        try:
            return self._runtime_lookup()
        except Exception:
            return None

    def _remember_workflow_child_origin(
        self,
        thread_id: object,
        turn_id: object,
        parent_workflow_id: object,
        parent_run_id: object,
    ) -> None:
        values = (thread_id, turn_id, parent_workflow_id, parent_run_id)
        if any(type(value) is not str or not value for value in values):
            return
        assert isinstance(thread_id, str)
        assert isinstance(turn_id, str)
        assert isinstance(parent_workflow_id, str)
        assert isinstance(parent_run_id, str)
        key = (thread_id, turn_id)
        if key not in self._workflow_child_origins:
            if len(self._workflow_child_origins) >= _MAX_WORKFLOW_CHILD_ORIGINS:
                return
            self._workflow_child_origins[key] = (parent_workflow_id, parent_run_id)
        elif self._workflow_child_origins[key] not in (
            None,
            (parent_workflow_id, parent_run_id),
        ):
            self._workflow_child_origins[key] = None

    def _remember_workflow_snapshot_child_origins(self, snapshot: object) -> None:
        workflow_id = getattr(snapshot, "workflow_id", None)
        run_id = getattr(snapshot, "run_id", None)
        jobs = getattr(snapshot, "jobs", None)
        if (
            type(workflow_id) is not str
            or not workflow_id
            or type(run_id) is not str
            or not run_id
            or not isinstance(jobs, (tuple, list))
        ):
            return
        for job in jobs:
            state = getattr(job, "state", None)
            if state not in _WORKFLOW_CHILD_JOB_STATES:
                continue
            job_id = getattr(job, "job_id", None)
            if type(job_id) is not str or not job_id:
                continue
            self._remember_workflow_child_origin(
                getattr(job, "thread_id", None),
                getattr(job, "turn_id", None),
                workflow_id,
                run_id,
            )

    def _refresh_cached_workflow_child_origins(self, service: object | None = None) -> None:
        if service is None:
            runtime = self._runtime()
            service = getattr(runtime, "workflow_service", None)
        read_candidates = getattr(service, "cached_workflow_child_turns", None)
        if not callable(read_candidates):
            return
        try:
            candidates = read_candidates()
        except Exception:
            return
        if not isinstance(candidates, (tuple, list)):
            return
        for candidate in candidates:
            if not isinstance(candidate, (tuple, list)) or len(candidate) != 6:
                continue
            thread_id, turn_id, workflow_id, run_id, source, _candidate_id = candidate
            if (
                type(source) is not str
                or source not in {"codex_job", "agent_invocation"}
                or type(_candidate_id) is not str
                or not _candidate_id
            ):
                continue
            self._remember_workflow_child_origin(
                thread_id,
                turn_id,
                workflow_id,
                run_id,
            )

    def _workflow_child_origin(
        self,
        thread_id: str,
        turn_id: str,
        origins: Mapping[tuple[str, str], tuple[str, str] | None] | None = None,
    ) -> tuple[str, str] | None:
        key = (thread_id, turn_id)
        if origins is not None and key in origins:
            return origins[key]
        return self._workflow_child_origins.get(key)

    def _remember_persisted_workflow_child_origin(
        self,
        key: tuple[str, str],
        origin: tuple[str, str] | None,
    ) -> None:
        if key not in self._workflow_child_origins:
            if len(self._workflow_child_origins) >= _MAX_WORKFLOW_CHILD_ORIGINS:
                return
            self._workflow_child_origins[key] = origin
        elif origin is None or self._workflow_child_origins[key] not in (None, origin):
            self._workflow_child_origins[key] = None

    async def _load_persisted_workflow_child_origins(
        self,
        pairs: tuple[tuple[str, str], ...] | list[tuple[str, str]],
        service: object | None = None,
    ) -> dict[tuple[str, str], tuple[str, str] | None]:
        if service is None:
            runtime = self._runtime()
            service = getattr(runtime, "workflow_service", None)
        lookup = getattr(service, "lookup_workflow_child_origins", None)
        if not callable(lookup) or not pairs:
            return {}
        try:
            origins = lookup(tuple(pairs))
            if isawaitable(origins):
                origins = await origins
        except Exception:
            return {}
        if not isinstance(origins, Mapping):
            return {}
        loaded: dict[tuple[str, str], tuple[str, str] | None] = {}
        for key, origin in origins.items():
            if (
                not isinstance(key, (tuple, list))
                or len(key) != 2
                or type(key[0]) is not str
                or not key[0]
                or type(key[1]) is not str
                or not key[1]
            ):
                continue
            normalized_key = (key[0], key[1])
            if origin is None:
                loaded[normalized_key] = None
                self._remember_persisted_workflow_child_origin(normalized_key, None)
                continue
            if (
                isinstance(origin, (tuple, list))
                and len(origin) == 2
                and type(origin[0]) is str
                and origin[0]
                and type(origin[1]) is str
                and origin[1]
            ):
                normalized_origin = (origin[0], origin[1])
                self._remember_persisted_workflow_child_origin(normalized_key, normalized_origin)
                loaded[normalized_key] = self._workflow_child_origins.get(
                    normalized_key, normalized_origin
                )
        return loaded

    def _annotate_workflow_child_turn_metadata(
        self,
        metadata: object,
        thread_id: str,
        *,
        origins: Mapping[tuple[str, str], tuple[str, str] | None] | None = None,
    ) -> tuple[str, str] | None:
        if not isinstance(metadata, dict):
            return None
        nested_thread_id = metadata.get("thread_id")
        turn_id = metadata.get("turn_id")
        if nested_thread_id not in (None, thread_id) or type(turn_id) is not str or not turn_id:
            return None
        origin = self._workflow_child_origin(thread_id, turn_id, origins)
        if (
            origin is None
            or metadata.get("task_kind") not in (None, "workflow_child")
            or metadata.get("parent_workflow_id") not in (None, origin[0])
            or metadata.get("parent_run_id") not in (None, origin[1])
        ):
            return None
        metadata["task_kind"] = "workflow_child"
        metadata["parent_workflow_id"], metadata["parent_run_id"] = origin
        return origin

    def _annotate_workflow_child_row(
        self,
        row: object,
        origins: Mapping[tuple[str, str], tuple[str, str] | None] | None = None,
        *,
        allow_unknown_terminal_row: bool = False,
    ) -> None:
        if not isinstance(row, dict) or row.get("task_kind") is not None:
            return
        if row.get("category") not in (None, "workflow_child"):
            return
        for field in ("current_execution", "last_turn"):
            metadata = row.get(field)
            if not isinstance(metadata, Mapping):
                continue
            task_kind = metadata.get("task_kind")
            if task_kind not in (None, "workflow_child"):
                return
        thread_id = row.get("id", row.get("thread_id"))
        if type(thread_id) is not str or not thread_id:
            return
        alternate_thread_id = row.get("thread_id")
        if alternate_thread_id is not None and alternate_thread_id != thread_id:
            return

        last_turn = row.get("last_turn")
        current = row.get("current_execution")
        self._annotate_workflow_child_turn_metadata(current, thread_id, origins=origins)
        self._annotate_workflow_child_turn_metadata(last_turn, thread_id, origins=origins)

        row_turn_id = row.get("turn_id")
        if isinstance(current, Mapping):
            current_turn_id = current.get("turn_id")
            state = current.get("state")
            state = state.casefold() if isinstance(state, str) else None
            if state in _WORKFLOW_CHILD_ACTIVE_STATES:
                if type(current_turn_id) is not str or not current_turn_id:
                    return
                if type(row_turn_id) is str and row_turn_id != current_turn_id:
                    return
                selected_turn_id = current_turn_id
            elif state in _WORKFLOW_CHILD_TERMINAL_STATES:
                if type(current_turn_id) is not str or not current_turn_id:
                    return
                if type(row_turn_id) is str and row_turn_id != current_turn_id:
                    return
                last_turn_id = _mapping_value(last_turn, "turn_id")
                if type(last_turn_id) is str and last_turn_id != current_turn_id:
                    return
                selected_turn_id = current_turn_id
            elif state == "unknown":
                last_turn_id = _mapping_value(last_turn, "turn_id")
                if type(current_turn_id) is str and current_turn_id:
                    if type(row_turn_id) is str and row_turn_id != current_turn_id:
                        return
                    if type(last_turn_id) is str and last_turn_id != current_turn_id:
                        return
                    selected_turn_id = current_turn_id
                elif type(row_turn_id) is str and row_turn_id:
                    if type(last_turn_id) is str and last_turn_id != row_turn_id:
                        return
                    selected_turn_id = row_turn_id
                elif (
                    allow_unknown_terminal_row
                    and current.get("source") == "rollout_unmatched_start"
                ):
                    last_turn_status = _mapping_value(last_turn, "status")
                    if (
                        type(last_turn_id) is not str
                        or not last_turn_id
                        or not isinstance(last_turn_status, str)
                        or last_turn_status.casefold() not in _WORKFLOW_CHILD_TERMINAL_STATES
                    ):
                        return
                    selected_turn_id = last_turn_id
                else:
                    return
            else:
                return
        elif type(row_turn_id) is str and row_turn_id:
            selected_turn_id = row_turn_id
        else:
            last_turn_id = _mapping_value(last_turn, "turn_id")
            last_turn_status = _mapping_value(last_turn, "status")
            if (
                type(last_turn_id) is not str
                or not last_turn_id
                or not isinstance(last_turn_status, str)
                or last_turn_status.casefold() not in _WORKFLOW_CHILD_TERMINAL_STATES
            ):
                return
            selected_turn_id = last_turn_id

        origin = self._workflow_child_origin(thread_id, selected_turn_id, origins)
        if origin is None:
            return
        parent_workflow_id, parent_run_id = origin
        for metadata in (current, last_turn):
            if not isinstance(metadata, Mapping) or metadata.get("turn_id") != selected_turn_id:
                continue
            if metadata.get("parent_workflow_id") not in (None, parent_workflow_id) or metadata.get(
                "parent_run_id"
            ) not in (None, parent_run_id):
                return
        if row.get("parent_workflow_id") not in (None, parent_workflow_id) or row.get(
            "parent_run_id"
        ) not in (None, parent_run_id):
            return
        row["task_kind"] = "workflow_child"
        row["parent_workflow_id"] = parent_workflow_id
        row["parent_run_id"] = parent_run_id

    async def _annotate_workflow_child_threads(
        self, result: dict[str, Any], *, service: object | None = None
    ) -> None:
        if service is None:
            runtime = self._runtime()
            service = getattr(runtime, "workflow_service", None)
        self._refresh_cached_workflow_child_origins(service)
        rows = result.get("threads")
        pairs: list[tuple[str, str]] = []
        if isinstance(rows, list):
            candidate_rows = rows
        else:
            candidate_rows = []
        thread_row = result.get("thread")
        if thread_row is not None:
            candidate_rows = [*candidate_rows, thread_row]
        for row in candidate_rows:
            if not isinstance(row, Mapping):
                continue
            thread_id = row.get("id", row.get("thread_id"))
            alternate_thread_id = row.get("thread_id")
            if (
                type(thread_id) is not str
                or not thread_id
                or (alternate_thread_id is not None and alternate_thread_id != thread_id)
            ):
                continue
            turn_ids = [row.get("turn_id")]
            turn_ids.extend(
                _mapping_value(row.get(field), "turn_id")
                for field in ("current_execution", "last_turn")
            )
            pairs.extend(
                (thread_id, turn_id) for turn_id in turn_ids if type(turn_id) is str and turn_id
            )
        origins = await self._load_persisted_workflow_child_origins(pairs, service)
        external_execution = result.get("external_execution")
        external_threads = result.get("external_threads")
        external_snapshot_ready = (
            _mapping_value(external_execution, "state") == "ready"
            and _mapping_value(external_execution, "source") == "rollout_unmatched_start"
            and isinstance(external_threads, list)
        )
        unresolved_external_thread_ids: set[str] = set()
        if isinstance(external_threads, list):
            for external_thread in external_threads:
                if not isinstance(external_thread, Mapping):
                    continue
                external_thread_id = external_thread.get("id")
                if type(external_thread_id) is str:
                    unresolved_external_thread_ids.add(external_thread_id)
        if isinstance(rows, list):
            for row in rows:
                row_thread_id = (
                    row.get("id", row.get("thread_id")) if isinstance(row, Mapping) else None
                )
                self._annotate_workflow_child_row(
                    row,
                    origins,
                    allow_unknown_terminal_row=(
                        external_snapshot_ready
                        and type(row_thread_id) is str
                        and row_thread_id not in unresolved_external_thread_ids
                    ),
                )
        thread = result.get("thread")
        thread_id = (
            thread.get("id", thread.get("thread_id")) if isinstance(thread, Mapping) else None
        )
        self._annotate_workflow_child_row(
            thread,
            origins,
            allow_unknown_terminal_row=(
                external_snapshot_ready
                and type(thread_id) is str
                and thread_id not in unresolved_external_thread_ids
            ),
        )

    async def _annotate_workflow_child_status(
        self,
        result: dict[str, Any],
        thread_id: str,
        turn_id: str | None,
    ) -> None:
        result_thread_id = result.get("thread_id")
        if result_thread_id is not None and result_thread_id != thread_id:
            return
        resolved_turn_id = result.get("turn_id")
        if turn_id is not None and (
            type(resolved_turn_id) is not str or turn_id != resolved_turn_id
        ):
            return
        pairs = [(thread_id, resolved_turn_id)] if type(resolved_turn_id) is str else []
        for metadata in (result.get("current_execution"), result.get("last_turn")):
            metadata_turn_id = _mapping_value(metadata, "turn_id")
            if type(metadata_turn_id) is str and metadata_turn_id:
                pairs.append((thread_id, metadata_turn_id))
        origins = await self._load_persisted_workflow_child_origins(pairs)
        last_turn = result.get("last_turn")
        current = result.get("current_execution")
        self._annotate_workflow_child_turn_metadata(last_turn, thread_id, origins=origins)
        self._annotate_workflow_child_turn_metadata(current, thread_id, origins=origins)
        if (
            type(turn_id) is not str
            or not turn_id
            or result_thread_id != thread_id
            or resolved_turn_id != turn_id
        ):
            return
        origin = self._workflow_child_origin(thread_id, turn_id, origins)
        if (
            origin is None
            or result.get("task_kind") not in (None, "workflow_child")
            or result.get("parent_workflow_id") not in (None, origin[0])
            or result.get("parent_run_id") not in (None, origin[1])
        ):
            return
        result["task_kind"] = "workflow_child"
        result["parent_workflow_id"], result["parent_run_id"] = origin

    async def _annotate_workflow_child_wait(
        self, result: dict[str, Any], thread_id: str, turn_id: str
    ) -> None:
        result_thread_id = result.get("thread_id")
        if result_thread_id is not None and result_thread_id != thread_id:
            return
        if type(result.get("turn_id")) is not str or result.get("turn_id") != turn_id:
            return
        origins = await self._load_persisted_workflow_child_origins([(thread_id, turn_id)])
        origin = self._workflow_child_origin(thread_id, turn_id, origins)
        if (
            origin is None
            or result.get("task_kind") not in (None, "workflow_child")
            or result.get("parent_workflow_id") not in (None, origin[0])
            or result.get("parent_run_id") not in (None, origin[1])
        ):
            return
        result["task_kind"] = "workflow_child"
        result["parent_workflow_id"], result["parent_run_id"] = origin

    def _virtual_target(
        self, thread_id: str, target_id: str | None
    ) -> ExecutionTargetConfig | None:
        from .workflows.monitoring import is_workflow_thread_id

        if not is_native_task_thread_id(thread_id) and not is_workflow_thread_id(thread_id):
            return None
        if target_id is not None and target_id != self._local.id:
            raise ExecutionTargetError("virtual thread does not match target_id")
        return self._local

    async def _virtual_status(self, thread_id: str, turn_id: str | None = None) -> dict[str, Any]:
        if is_native_task_thread_id(thread_id):
            runtime = self._runtime()
            registry = getattr(runtime, "native_task_registry", None)
            if registry is None:
                raise ExecutionTargetError("native task service is unavailable")
            try:
                return cast(dict[str, Any], await registry.status(thread_id, turn_id))
            except (RuntimeError, ValueError):
                raise ExecutionTargetError("native task status is unavailable") from None

        from .workflows.monitoring import (
            build_workflow_lifecycle_status,
            is_workflow_thread_id,
            workflow_status_to_codex,
        )

        if not is_workflow_thread_id(thread_id):
            raise ExecutionTargetError("virtual thread id is invalid")
        runtime = self._runtime()
        service = getattr(runtime, "workflow_service", None)
        if service is None:
            raise ExecutionTargetError("workflow monitor is unavailable")
        workflow_id = thread_id.removeprefix("codexbridge-workflow-run:v1:")
        try:
            status = await build_workflow_lifecycle_status(service, workflow_id)
        except Exception:
            raise ExecutionTargetError("workflow monitor is unavailable") from None
        if turn_id is not None and status["turn_id"] != turn_id:
            raise ExecutionTargetError("workflow turn id does not match")
        result = workflow_status_to_codex(status)
        self._publish_workflow_terminal(status)
        return result

    async def validate_virtual_target(self, thread_id: str, turn_id: str | None) -> bool:
        try:
            if self._virtual_target(thread_id, None) is None:
                return False
            await self._virtual_status(thread_id, turn_id)
        except (ExecutionTargetError, ValueError):
            return False
        return True

    def _publish_workflow_terminal(self, status: Mapping[str, Any]) -> None:
        publisher = self._terminal_publisher
        if publisher is None:
            return
        status_value = status.get("status")
        if not isinstance(status_value, str):
            return
        event_status = {
            "completed": "completed",
            "failed": "failed",
            "interrupted": "interrupted",
        }.get(status_value)
        if event_status is None:
            return
        try:
            publisher(str(status["thread_id"]), str(status["turn_id"]), event_status)
        except Exception:
            return

    async def start(self) -> None:
        await asyncio.gather(
            *(client.start() for client in self._remote_clients.values()),
            return_exceptions=True,
        )

    async def close(self) -> None:
        await asyncio.gather(
            *(client.close() for client in self._remote_clients.values()),
            return_exceptions=True,
        )

    async def target_list(self) -> dict[str, Any]:
        remote_ids = tuple(self._remote_clients)
        availability = await asyncio.gather(
            *(self._remote_clients[target_id].probe() for target_id in remote_ids),
            return_exceptions=True,
        )
        states = {
            target_id: result is True
            for target_id, result in zip(remote_ids, availability, strict=True)
        }
        return {
            "targets": [
                {
                    "id": target.id,
                    "name": target.name,
                    "kind": target.kind,
                    "available": True if target.kind == "local" else states[target.id],
                }
                for target in self.targets
            ],
            "selection_required": len(self.targets) > 1,
        }

    @staticmethod
    def _capability_error(target: dict[str, Any]) -> dict[str, Any]:
        return {
            "target": target,
            "models": [],
            "defaults": {"model": None, "reasoning_effort": None},
            "execution_modes": [{"id": "inherit", "display_name": "Default"}],
            "error": {
                "code": "capabilities_unavailable",
                "message": "Model capabilities are unavailable for this target.",
            },
        }

    async def setup_capabilities(self, target_id: str) -> dict[str, Any]:
        target = self._select_target(target_id)
        public_target = {
            "id": target.id,
            "name": target.name,
            "kind": target.kind,
            "available": True,
        }
        try:
            if target.kind == "local":
                capabilities = await self._bridge().model_capabilities()
            else:
                client = self._remote_clients[target.id]
                if not await client.probe():
                    public_target["available"] = False
                    return self._capability_error(public_target)
                capabilities = await client.setup_capabilities()
            if capabilities.get("error") is not None:
                return self._capability_error(public_target)
            return {"target": public_target, **project_public_capabilities(capabilities)}
        except Exception:
            return self._capability_error(public_target)

    async def confirm_setup(
        self,
        target_id: str,
        model: str,
        reasoning_effort: str,
        sandbox_mode: SandboxMode = "inherit",
        approvals_reviewer: ApprovalsReviewer = "auto_review",
    ) -> dict[str, Any]:
        try:
            sandbox_mode = validate_sandbox_mode(sandbox_mode) or "inherit"
        except ValueError as exc:
            raise ExecutionTargetError(str(exc)) from None
        try:
            approvals_reviewer = validate_approvals_reviewer(approvals_reviewer)
        except ValueError as exc:
            raise ExecutionTargetError(str(exc)) from None
        capabilities = await self.setup_capabilities(target_id)
        target = capabilities["target"]
        if not target["available"]:
            raise ExecutionTargetError("execution target is unavailable")
        if "error" in capabilities:
            raise ExecutionTargetError("model capabilities are unavailable for this target")
        selected = next(
            (
                entry
                for entry in capabilities["models"]
                if isinstance(entry, dict) and entry.get("model") == model
            ),
            None,
        )
        if selected is None:
            raise ExecutionTargetError("selected model is no longer available on this target")
        efforts = selected.get("reasoning_efforts")
        if not isinstance(efforts, list) or not any(
            isinstance(entry, dict) and entry.get("id") == reasoning_effort for entry in efforts
        ):
            raise ExecutionTargetError("selected reasoning effort is not supported by this model")
        if not any(
            isinstance(entry, dict) and entry.get("id") == sandbox_mode
            for entry in capabilities.get("execution_modes", [])
        ):
            raise ExecutionTargetError("selected sandbox_mode is not supported by this target")
        return {
            "confirmed": True,
            "selection": {
                "target_id": target["id"],
                "target_name": target["name"],
                "model": model,
                "reasoning_effort": reasoning_effort,
                "sandbox_mode": sandbox_mode,
                "approvals_reviewer": approvals_reviewer,
            },
        }

    def _select_target(self, target_id: str | None) -> ExecutionTargetConfig:
        if target_id is None:
            if len(self.targets) != 1:
                raise ExecutionTargetError(
                    "target_id is required because multiple execution targets are configured; "
                    "call codex_targets and ask the user which machine to use"
                )
            return self.targets[0]
        target = self._by_id.get(target_id)
        if target is None:
            raise ExecutionTargetError("unknown execution target")
        return target

    def _thread_target(
        self, thread_id: str, target_id: str | None = None
    ) -> tuple[ExecutionTargetConfig, str]:
        if "::" in thread_id:
            target_prefix, native_id = thread_id.split("::", 1)
            target = self._by_id.get(target_prefix)
            if target is None or target.kind != "remote" or not native_id:
                raise ExecutionTargetError("thread id contains an unknown execution target")
            if target_id is not None and target_id != target.id:
                raise ExecutionTargetError("thread id does not match target_id")
            return target, native_id
        target = self._local if target_id is None else self._select_target(target_id)
        return target, thread_id

    def _bridge(self) -> BridgePort:
        value = self._local_bridge()
        if value is None:
            raise RuntimeError("CodexBridge runtime is not started")
        return cast(BridgePort, value)

    async def _call(
        self,
        target: ExecutionTargetConfig,
        name: str,
        arguments: dict[str, Any],
        local_call: Any,
    ) -> dict[str, Any]:
        if target.kind == "local":
            result = await local_call()
            return self._rewrite_result(target, result)
        log_event("target.route", target_id=target.id, tool_name=name)
        result = await self._remote_clients[target.id].call_tool(name, arguments)
        return self._rewrite_result(target, result)

    def _rewrite_result(
        self, target: ExecutionTargetConfig, value: Mapping[str, Any]
    ) -> dict[str, Any]:
        result = deepcopy(dict(value))
        result["target_id"] = target.id

        def rewrite_thread_field(obj: object) -> None:
            if not isinstance(obj, dict):
                return
            native = obj.get("thread_id")
            if isinstance(native, str):
                obj["native_thread_id"] = native
                obj["thread_id"] = _public_thread_id(target, native)
                obj["target_id"] = target.id

        rewrite_thread_field(result)
        pending = result.get("pending_request")
        if isinstance(pending, dict):
            rewrite_thread_field(pending)
            request_id = pending.get("request_id")
            if target.kind == "remote" and request_id is not None:
                pending["request_id"] = _request_handle(target.id, request_id)
        rewrite_thread_field(result.get("latest_activity"))
        recent = result.get("recent_activities")
        if isinstance(recent, list):
            for activity in recent:
                rewrite_thread_field(activity)

        for key in ("thread",):
            row = result.get(key)
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                native = row["id"]
                row["native_thread_id"] = native
                row["id"] = _public_thread_id(target, native)
                row["target_id"] = target.id
        for key in ("threads", "external_threads"):
            rows = result.get(key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("id"), str):
                        native = row["id"]
                        row["native_thread_id"] = native
                        row["id"] = _public_thread_id(target, native)
                        row["target_id"] = target.id
        return result

    async def codex_start(
        self,
        cwd: str,
        prompt: str,
        target_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox_mode: SandboxMode | None = None,
        approvals_reviewer: ApprovalsReviewer = "auto_review",
        title: str | None = None,
    ) -> dict[str, Any]:
        try:
            sandbox_mode = validate_sandbox_mode(sandbox_mode)
        except ValueError as exc:
            raise ExecutionTargetError(str(exc)) from None
        try:
            approvals_reviewer = validate_approvals_reviewer(approvals_reviewer)
        except ValueError as exc:
            raise ExecutionTargetError(str(exc)) from None
        if reasoning_effort is not None and model is None:
            raise ExecutionTargetError("reasoning_effort requires an explicit model")
        target = self._select_target(target_id)
        capabilities: dict[str, Any] | None = None
        if model is not None:
            capabilities = await self.setup_capabilities(target.id)
            if not capabilities["target"]["available"]:
                raise ExecutionTargetError("execution target is unavailable")
            if "error" in capabilities:
                raise ExecutionTargetError("model capabilities are unavailable for this target")
            selected = next(
                (
                    entry
                    for entry in capabilities["models"]
                    if isinstance(entry, dict) and entry.get("model") == model
                ),
                None,
            )
            if selected is None:
                raise ExecutionTargetError("selected model is no longer available on this target")
            if reasoning_effort is not None:
                efforts = selected.get("reasoning_efforts")
                if not isinstance(efforts, list) or not any(
                    isinstance(entry, dict) and entry.get("id") == reasoning_effort
                    for entry in efforts
                ):
                    raise ExecutionTargetError(
                        "selected reasoning effort is not supported by this model"
                    )

        if target.kind == "remote" and sandbox_mode == "danger-full-access":
            if capabilities is None:
                capabilities = await self.setup_capabilities(target.id)
            if not any(
                isinstance(entry, dict) and entry.get("id") == sandbox_mode
                for entry in capabilities.get("execution_modes", [])
            ):
                raise ExecutionTargetError("selected sandbox_mode is not supported by this target")

        arguments: dict[str, Any] = {"cwd": cwd, "prompt": prompt}
        if model is not None:
            arguments["model"] = model
        if reasoning_effort is not None:
            arguments["reasoning_effort"] = reasoning_effort
        arguments["approvals_reviewer"] = approvals_reviewer
        if title is not None:
            arguments["title"] = title
        if sandbox_mode == "danger-full-access":
            arguments["sandbox_mode"] = sandbox_mode
        bridge = self._bridge() if target.kind == "local" else None

        async def local_start() -> dict[str, Any] | None:
            if bridge is None:
                return None
            local_arguments: dict[str, Any] = {
                "model": model,
                "reasoning_effort": reasoning_effort,
                "approvals_reviewer": approvals_reviewer,
            }
            if sandbox_mode is not None:
                local_arguments["sandbox_mode"] = sandbox_mode
            if title is not None:
                local_arguments["title"] = title
            return await bridge.start(cwd, prompt, **local_arguments)

        result = await self._call(
            target,
            "codex_start",
            arguments,
            local_start,
        )
        if model is not None or sandbox_mode is not None or approvals_reviewer != "auto_review":
            execution_config: dict[str, Any] = {
                "target_id": target.id,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "approvals_reviewer": approvals_reviewer,
            }
            if sandbox_mode is not None:
                execution_config["sandbox_mode"] = sandbox_mode
            result["execution_config"] = execution_config
        return result

    async def _thread_call(
        self,
        name: str,
        thread_id: str,
        arguments: dict[str, Any],
        local_call: Any,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        if self._virtual_target(thread_id, target_id) is not None:
            raise ExecutionTargetError("operation is not supported for virtual threads")
        target, native_id = self._thread_target(thread_id, target_id)
        args = dict(arguments)
        args["thread_id"] = native_id
        return await self._call(target, name, args, local_call(native_id))

    async def codex_continue(
        self, thread_id: str, prompt: str, target_id: str | None = None
    ) -> dict[str, Any]:
        return await self._thread_call(
            "codex_continue",
            thread_id,
            {"prompt": prompt},
            lambda native: lambda: self._bridge().continue_thread(native, prompt),
            target_id,
        )

    async def codex_wait(
        self,
        thread_id: str,
        turn_id: str,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        if self._virtual_target(thread_id, None) is not None:
            target = self._local
            bridge = self._bridge()
            timeout = _bounded_wait_seconds(bridge, timeout_seconds)
            if is_native_task_thread_id(thread_id):
                registry = getattr(self._runtime(), "native_task_registry", None)
                if registry is None:
                    raise ExecutionTargetError("native task service is unavailable")
                try:
                    result = await registry.wait(thread_id, turn_id, timeout)
                except (RuntimeError, ValueError):
                    raise ExecutionTargetError("native task status is unavailable") from None
                return self._rewrite_result(target, result)
            return self._rewrite_result(
                target, await self._wait_workflow(thread_id, turn_id, timeout)
            )
        args: dict[str, Any] = {"turn_id": turn_id}
        if timeout_seconds is not None:
            args["timeout_seconds"] = timeout_seconds
        target, native_id = self._thread_target(thread_id)
        if target.kind == "local":
            self._refresh_cached_workflow_child_origins()
        result = await self._thread_call(
            "codex_wait",
            thread_id,
            args,
            lambda native: lambda: self._bridge().wait(native, turn_id, timeout_seconds),
        )
        if target.kind == "local":
            await self._annotate_workflow_child_wait(result, native_id, turn_id)
        return result

    async def codex_steer(self, thread_id: str, turn_id: str, prompt: str) -> dict[str, Any]:
        return await self._thread_call(
            "codex_steer",
            thread_id,
            {"turn_id": turn_id, "prompt": prompt},
            lambda native: lambda: self._bridge().steer(native, turn_id, prompt),
        )

    async def codex_interrupt(self, thread_id: str, turn_id: str) -> dict[str, Any]:
        return await self._thread_call(
            "codex_interrupt",
            thread_id,
            {"turn_id": turn_id},
            lambda native: lambda: self._bridge().interrupt(native, turn_id),
        )

    async def codex_status(
        self, thread_id: str, turn_id: str | None = None, activity_limit: int = 20
    ) -> dict[str, Any]:
        if self._virtual_target(thread_id, None) is not None:
            if (
                isinstance(activity_limit, bool)
                or not isinstance(activity_limit, int)
                or not 1 <= activity_limit <= 100
            ):
                raise ExecutionTargetError("activity_limit must be between 1 and 100")
            return self._rewrite_result(self._local, await self._virtual_status(thread_id, turn_id))
        target, native_id = self._thread_target(thread_id)
        if target.kind == "local":
            self._refresh_cached_workflow_child_origins()
        result = await self._thread_call(
            "codex_status",
            thread_id,
            {"turn_id": turn_id, "activity_limit": activity_limit},
            lambda native: lambda: self._bridge().status(native, turn_id, activity_limit),
        )
        if target.kind == "local":
            await self._annotate_workflow_child_status(result, native_id, turn_id)
        return result

    async def _wait_workflow(
        self, thread_id: str, turn_id: str, timeout_seconds: float
    ) -> dict[str, Any]:
        from .workflows.monitoring import (
            build_workflow_lifecycle_status,
            is_workflow_thread_id,
            workflow_status_to_codex,
        )

        if not is_workflow_thread_id(thread_id):
            raise ExecutionTargetError("virtual thread id is invalid")
        runtime = self._runtime()
        service = getattr(runtime, "workflow_service", None)
        if service is None:
            raise ExecutionTargetError("workflow monitor is unavailable")
        workflow_id = thread_id.removeprefix("codexbridge-workflow-run:v1:")
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            try:
                snapshot = await service.get_workflow(workflow_id)
            except Exception:
                raise ExecutionTargetError("workflow monitor is unavailable") from None
            remaining = deadline - asyncio.get_running_loop().time()
            if snapshot.status not in {"queued", "starting", "running"} or remaining <= 0:
                try:
                    status = await build_workflow_lifecycle_status(
                        service, workflow_id, snapshot=snapshot
                    )
                except Exception:
                    raise ExecutionTargetError("workflow monitor is unavailable") from None
                if status["turn_id"] != turn_id:
                    raise ExecutionTargetError("workflow turn id does not match")
                self._publish_workflow_terminal(status)
                return workflow_status_to_codex(status)
            await asyncio.sleep(min(_WORKFLOW_WAIT_POLL_SECONDS, remaining))

    @staticmethod
    def _final_answer_result(
        value: object,
        *,
        thread_id: str,
        turn_id: str,
        expected_target_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if not isinstance(value, Mapping):
            return None, "remote_response_invalid"
        if value.get("thread_id") != thread_id or value.get("turn_id") != turn_id:
            return None, "remote_response_identity_mismatch"
        if expected_target_id is not None and value.get("target_id") != expected_target_id:
            return None, "remote_response_identity_mismatch"
        status = value.get("status")
        if not isinstance(status, str) or status not in {
            "retrieved",
            "pending",
            "incomplete",
            "unavailable",
        }:
            return None, "remote_response_invalid"
        result: dict[str, Any] = {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "status": status,
        }
        if expected_target_id is not None:
            result["target_id"] = expected_target_id
        if status == "retrieved":
            answer_text = value.get("text")
            item_id = value.get("item_id")
            if (
                value.get("source") != FINAL_ANSWER_SOURCE
                or not is_valid_final_answer_identifier(item_id)
                or not isinstance(answer_text, str)
                or not answer_text.strip()
            ):
                return None, "remote_response_invalid"
            try:
                units = len(answer_text.encode("utf-16-le", errors="strict")) // 2
                answer_text.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                return None, "remote_response_invalid"
            if units > MAX_FINAL_ANSWER_UTF16_CODE_UNITS:
                return None, "remote_response_invalid"
            result.update(
                {
                    "item_id": item_id,
                    "source": FINAL_ANSWER_SOURCE,
                    "text": answer_text,
                }
            )
        else:
            reason = value.get("reason")
            if (
                not isinstance(reason, str)
                or not reason
                or len(reason) > 128
                or not reason.isascii()
                or not all(character.isalnum() or character == "_" for character in reason)
            ):
                return None, "remote_response_invalid"
            result["reason"] = reason
        return result, None

    async def codex_final_answer(
        self,
        thread_id: str,
        turn_id: str,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        if self._virtual_target(thread_id, target_id) is not None:
            raise ExecutionTargetError(
                "final-answer retrieval is not supported for virtual threads"
            )
        if target_id is not None and not is_valid_final_answer_identifier(target_id):
            raise ExecutionTargetError("target_id is malformed")
        if not is_valid_final_answer_identifier(thread_id) or not is_valid_final_answer_identifier(
            turn_id
        ):
            raise ExecutionTargetError("thread_id or turn_id is malformed")
        target, native_thread_id = self._thread_target(thread_id, target_id)
        if not is_valid_final_answer_identifier(native_thread_id):
            raise ExecutionTargetError("thread_id is malformed")
        public_thread_id = _public_thread_id(target, native_thread_id)
        if target.kind == "local":
            try:
                bridge = self._bridge()
                read_async = getattr(bridge, "final_answer_async", None)
                if callable(read_async):
                    value = await read_async(native_thread_id, turn_id)
                else:
                    value = await asyncio.to_thread(bridge.final_answer, native_thread_id, turn_id)
            except Exception:
                value = {
                    "thread_id": native_thread_id,
                    "turn_id": turn_id,
                    "status": "unavailable",
                    "reason": "storage_unavailable",
                }
            checked, reason = self._final_answer_result(
                value, thread_id=native_thread_id, turn_id=turn_id
            )
            if checked is None:
                checked = {
                    "thread_id": native_thread_id,
                    "turn_id": turn_id,
                    "status": "incomplete",
                    "reason": reason or "local_response_invalid",
                }
            return self._rewrite_result(target, checked)

        client = self._remote_clients[target.id]
        supports = getattr(client, "supports_tool", None)
        explicit_support = callable(supports) and supports("codex_final_answer") is True
        if not explicit_support:
            connected = getattr(client, "connected", True)
            reason = "remote_tool_unsupported" if connected else "remote_target_unavailable"
            return {
                "target_id": target.id,
                "thread_id": public_thread_id,
                "turn_id": turn_id,
                "status": "unavailable",
                "reason": reason,
            }
        leaf_target_id = getattr(client, "leaf_target_id", None)
        if not is_valid_final_answer_identifier(leaf_target_id):
            return {
                "target_id": target.id,
                "thread_id": public_thread_id,
                "turn_id": turn_id,
                "status": "unavailable",
                "reason": "remote_target_identity_unavailable",
            }
        try:
            value = await client.call_tool(
                "codex_final_answer",
                {
                    "thread_id": native_thread_id,
                    "turn_id": turn_id,
                    "target_id": leaf_target_id,
                },
            )
        except Exception:
            return {
                "target_id": target.id,
                "thread_id": public_thread_id,
                "turn_id": turn_id,
                "status": "unavailable",
                "reason": "remote_target_unavailable",
            }
        checked, reason = self._final_answer_result(
            value,
            thread_id=native_thread_id,
            turn_id=turn_id,
            expected_target_id=leaf_target_id,
        )
        if checked is None:
            return {
                "target_id": target.id,
                "thread_id": public_thread_id,
                "turn_id": turn_id,
                "status": "incomplete",
                "reason": reason or "remote_response_invalid",
            }
        return self._rewrite_result(target, checked)

    async def codex_threads(
        self,
        thread_id: str | None = None,
        *,
        target_id: str | None = None,
        include_history: bool = False,
        limit: int = 20,
        cursor: str | None = None,
        running_only: bool = False,
    ) -> dict[str, Any]:
        if running_only:
            if thread_id is not None:
                raise ExecutionTargetError("running_only cannot be combined with thread_id")
            if include_history:
                raise ExecutionTargetError("running_only cannot be combined with include_history")
            if cursor is not None:
                raise ExecutionTargetError("running_only cannot be combined with cursor")
        virtual_target = None if thread_id is None else self._virtual_target(thread_id, target_id)
        if virtual_target is not None:
            assert thread_id is not None
            if include_history:
                raise ExecutionTargetError("history is not supported for virtual threads")
            status = await self._virtual_status(thread_id)
            row = {
                "id": thread_id,
                "name": "Workflow definition validation"
                if is_native_task_thread_id(thread_id)
                else "Workflow run",
                "state": status["state"],
                "current_execution": status["current_execution"],
                "last_turn": status["last_turn"],
                "needs_attention": status["last_turn"].get("needs_attention", False),
                "task_kind": "native_task"
                if is_native_task_thread_id(thread_id)
                else "workflow_root",
            }
            return self._rewrite_result(virtual_target, {"thread": row})
        if thread_id is None:
            target = self._select_target(target_id)
            native_id = None
        else:
            target, native_id = self._thread_target(thread_id, target_id)
        arguments: dict[str, Any] = {
            "thread_id": native_id,
            "include_history": include_history,
            "limit": limit,
            "cursor": cursor,
        }
        if running_only:
            arguments["running_only"] = True
        if target.kind == "remote":
            result = await self._remote_clients[target.id].call_tool("codex_threads", arguments)
            return self._rewrite_result(target, result)
        bridge = self._bridge()
        if running_only:
            if type(limit) is not int or not 1 <= limit <= 100:
                raise ExecutionTargetError("limit must be between 1 and 100")
            result = await bridge.threads(
                native_id,
                include_history=include_history,
                limit=_MAX_RUNNING_NATIVE_THREADS,
                cursor=cursor,
                running_only=True,
            )
            runtime = self._runtime()
            if runtime is not None:
                result = await self._merge_virtual_running_threads(result, runtime)
            else:
                rows = result.get("threads")
                native_count = len(rows) if isinstance(rows, list) else 0
                native_threads = (
                    [row for row in rows if isinstance(row, dict)][:_MAX_RUNNING_NATIVE_THREADS]
                    if isinstance(rows, list)
                    else []
                )
                overflow = (
                    result.get("next_cursor") is not None
                    or native_count >= _MAX_RUNNING_NATIVE_THREADS
                )
                result["threads"] = native_threads
                returned_ids = {
                    row.get("id") for row in native_threads if isinstance(row.get("id"), str)
                }
                external = result.get("external_threads")
                if isinstance(external, list):
                    result["external_threads"] = [
                        row
                        for row in external
                        if isinstance(row, dict) and row.get("id") in returned_ids
                    ]
                result["truncated"] = overflow
                result["overflow"] = overflow
                result["overflow_reason"] = "running_threads_limit_reached" if overflow else None
                result["next_cursor"] = None
                result["backwards_cursor"] = None
        else:
            result = await bridge.threads(
                native_id,
                include_history=include_history,
                limit=limit,
                cursor=cursor,
            )
        await self._annotate_workflow_child_threads(result)
        return self._rewrite_result(target, result)

    async def _merge_virtual_running_threads(
        self, result: dict[str, Any], runtime: object
    ) -> dict[str, Any]:
        from .workflows.monitoring import workflow_thread_summary

        rows = result.get("threads")
        native_count = len(rows) if isinstance(rows, list) else 0
        native_threads = (
            [row for row in rows if isinstance(row, dict)][:_MAX_RUNNING_NATIVE_THREADS]
            if isinstance(rows, list)
            else []
        )
        virtual_threads: list[dict[str, Any]] = []
        overflow = (
            result.get("next_cursor") is not None or native_count >= _MAX_RUNNING_NATIVE_THREADS
        )
        registry = getattr(runtime, "native_task_registry", None)
        if registry is not None:
            try:
                native_tasks = await registry.list_running(limit=_MAX_RUNNING_NATIVE_TASKS + 1)
                overflow = overflow or len(native_tasks) > _MAX_RUNNING_NATIVE_TASKS
                virtual_threads.extend(native_tasks[:_MAX_RUNNING_NATIVE_TASKS])
            except (RuntimeError, ValueError):
                pass
        service = getattr(runtime, "workflow_service", None)
        if service is not None:
            try:
                list_running = getattr(service, "list_running_workflows", None)
                if callable(list_running):
                    workflows = await list_running(limit=_MAX_RUNNING_WORKFLOW_ROOTS + 1)
                    workflow_overflow = len(workflows) > _MAX_RUNNING_WORKFLOW_ROOTS
                else:
                    workflows = await service.list_workflows(limit=_MAX_RUNNING_WORKFLOW_ROOTS)
                    workflow_overflow = len(workflows) >= _MAX_RUNNING_WORKFLOW_ROOTS
            except Exception:
                workflows = []
                workflow_overflow = False
            overflow = overflow or workflow_overflow
            for snapshot in workflows[:_MAX_RUNNING_WORKFLOW_ROOTS]:
                self._remember_workflow_snapshot_child_origins(snapshot)
                if (
                    snapshot.status
                    in {
                        "queued",
                        "starting",
                        "running",
                        "needs_reconciliation",
                        "unknown",
                    }
                    and getattr(snapshot, "_execution_occupied", True) is not False
                ):
                    virtual_threads.append(workflow_thread_summary(snapshot))
        virtual_threads.sort(key=_running_thread_timestamp, reverse=True)
        virtual_limit = min(
            _MAX_RUNNING_VIRTUAL_THREADS,
            max(0, _MAX_RUNNING_THREAD_ROWS - len(native_threads)),
        )
        overflow = overflow or len(virtual_threads) > virtual_limit
        threads = [*native_threads, *virtual_threads[:virtual_limit]]
        threads.sort(key=_running_thread_timestamp, reverse=True)
        result["threads"] = threads
        returned_ids = {
            row.get("id") for row in result["threads"] if isinstance(row.get("id"), str)
        }
        external = result.get("external_threads")
        if isinstance(external, list):
            result["external_threads"] = [
                row for row in external if isinstance(row, dict) and row.get("id") in returned_ids
            ]
        result["truncated"] = overflow
        result["overflow"] = overflow
        result["overflow_reason"] = "running_threads_limit_reached" if overflow else None
        result["next_cursor"] = None
        result["backwards_cursor"] = None
        return result

    async def _request_call(
        self, name: str, request_id: RequestId, values: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            raise ExecutionTargetError("request id is malformed")
        if isinstance(request_id, str) and self._virtual_target(request_id, None) is not None:
            raise ExecutionTargetError("operation is not supported for virtual threads")
        bridge = self._bridge()
        if bridge.has_pending_request(request_id):
            target = self._local
            native_request_id = request_id
        else:
            handle = _parse_request_handle(request_id)
            if handle is None:
                target = self._local
                native_request_id = request_id
            else:
                target_id, native_request_id = handle
                selected_target = self._by_id.get(target_id)
                if selected_target is None or selected_target.kind != "remote":
                    raise ExecutionTargetError("request handle references an unknown target")
                target = selected_target
        arguments = {"request_id": native_request_id, **values}
        if target.kind == "remote":
            result = await self._remote_clients[target.id].call_tool(name, arguments)
        elif name == "codex_approval":
            result = await bridge.approve(
                native_request_id, cast(ApprovalDecision, values["decision"])
            )
        else:
            result = await bridge.answer_user_input(
                native_request_id, cast(dict[str, list[str]], values["answers"])
            )
        return self._rewrite_result(target, result)

    async def codex_approval(
        self, request_id: RequestId, decision: ApprovalDecision
    ) -> dict[str, Any]:
        return await self._request_call("codex_approval", request_id, {"decision": decision})

    async def codex_user_input(
        self, request_id: RequestId, answers: dict[str, list[str]]
    ) -> dict[str, Any]:
        return await self._request_call("codex_user_input", request_id, {"answers": answers})
