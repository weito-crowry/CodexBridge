"""Expose run-bound R4 Workflow debug controls as permission-scoped MCP tools."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Literal, cast

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from ..config import BridgeConfig
from .debug_control_service import (
    DebugControlError,
    DebugControlSendFailed,
    WorkflowDebugControlService,
)
from .debug_session_store import PermissionKind
from .mcp import _bounded_response

_MAX_SAFE_INTEGER = 2**53 - 1
_Permission = Literal["read", "write", "execute"]


def register_workflow_debug_control_tools(
    mcp: MCPServer,
    config: BridgeConfig,
    runtime_lookup: Callable[[], object | None],
) -> None:
    """Register the R4-E1 control service under existing MCP permissions."""

    def control_service() -> WorkflowDebugControlService | None:
        try:
            runtime = runtime_lookup()
            service = getattr(runtime, "workflow_service", None)
            control = getattr(service, "debug_control", None)
        except Exception:
            return None
        return cast(WorkflowDebugControlService, control) if control is not None else None

    async def invoke(
        permission: _Permission,
        ctx: Context,
        allowed_arguments: set[str],
        validate: Callable[[], bool],
        operation: Callable[[WorkflowDebugControlService], dict[str, Any]],
    ) -> dict[str, Any]:
        if permission not in config.workflow_mcp_permissions:
            return {"error": "workflow_permission_denied"}
        if _has_unexpected_arguments(ctx, allowed_arguments) or not validate():
            return {"error": "debug_invalid"}
        service = control_service()
        if service is None:
            return {"error": "debug_unavailable"}
        try:
            return _bounded_response(await asyncio.to_thread(operation, service))
        except DebugControlSendFailed as error:
            return _bounded_response(
                {
                    "error": error.error_code,
                    "command_state": "PERMIT_RECORDED",
                    "recorded_revision": error.recorded_revision,
                    "retryable_with_same_idempotency_key": True,
                }
            )
        except DebugControlError as error:
            return {"error": error.error_code}
        except Exception:
            return {"error": "debug_unavailable"}

    if "read" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_debug_state_get(
            ctx: Context,
            run_id: str,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Read root or ledger-confirmed child debug state and breakpoints."""
            return await invoke(
                "read",
                ctx,
                {"run_id", "execution_id"},
                lambda: _valid_target(run_id, execution_id),
                lambda service: service.read_state(run_id, execution_id=execution_id).to_json(),
            )

        @mcp.tool()
        async def workflow_debug_inspect(
            ctx: Context,
            run_id: str,
            visit_key: str,
            expected_revision: int,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Read one exact paused PRE snapshot for a root or confirmed child visit."""
            return await invoke(
                "read",
                ctx,
                {"run_id", "visit_key", "expected_revision", "execution_id"},
                lambda: (
                    _valid_target(run_id, execution_id)
                    and type(visit_key) is str
                    and _valid_revision(expected_revision)
                ),
                lambda service: service.inspect(
                    run_id,
                    visit_key=visit_key,
                    expected_revision=expected_revision,
                    execution_id=execution_id,
                ),
            )

        @mcp.tool()
        async def workflow_debug_preview(
            ctx: Context,
            run_id: str,
            visit_key: str,
            expected_revision: int,
            expression: str,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Evaluate a bounded jq preview against one exact paused visit snapshot."""
            return await invoke(
                "read",
                ctx,
                {"run_id", "visit_key", "expected_revision", "expression", "execution_id"},
                lambda: (
                    _valid_target(run_id, execution_id)
                    and type(visit_key) is str
                    and type(expression) is str
                    and _valid_revision(expected_revision)
                ),
                lambda service: service.preview(
                    run_id,
                    visit_key=visit_key,
                    expected_revision=expected_revision,
                    expression=expression,
                    execution_id=execution_id,
                ),
            )

    if "write" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_debug_breakpoint_add(
            ctx: Context,
            run_id: str,
            node_pointer: str,
            expected_revision: int,
            scope: str | None = None,
            enabled: bool = True,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Add a run-local breakpoint using the expected session revision."""
            return await invoke(
                "write",
                ctx,
                {
                    "run_id",
                    "node_pointer",
                    "expected_revision",
                    "scope",
                    "enabled",
                    "execution_id",
                },
                lambda: (
                    _valid_target(run_id, execution_id)
                    and type(node_pointer) is str
                    and (scope is None or type(scope) is str)
                    and type(enabled) is bool
                    and _valid_revision(expected_revision)
                ),
                lambda service: service.add_breakpoint(
                    run_id,
                    node_pointer,
                    scope=scope,
                    enabled=enabled,
                    expected_revision=expected_revision,
                    execution_id=execution_id,
                ),
            )

        @mcp.tool()
        async def workflow_debug_breakpoint_remove(
            ctx: Context,
            run_id: str,
            breakpoint_id: str,
            expected_revision: int,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Remove a run-local breakpoint using the expected session revision."""
            return await invoke(
                "write",
                ctx,
                {"run_id", "breakpoint_id", "expected_revision", "execution_id"},
                lambda: (
                    _valid_target(run_id, execution_id)
                    and type(breakpoint_id) is str
                    and _valid_revision(expected_revision)
                ),
                lambda service: service.remove_breakpoint(
                    run_id,
                    breakpoint_id,
                    expected_revision=expected_revision,
                    execution_id=execution_id,
                ),
            )

        @mcp.tool()
        async def workflow_debug_breakpoint_set_enabled(
            ctx: Context,
            run_id: str,
            breakpoint_id: str,
            enabled: bool,
            expected_revision: int,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Set a run-local breakpoint's enabled state with revision CAS."""
            return await invoke(
                "write",
                ctx,
                {"run_id", "breakpoint_id", "enabled", "expected_revision", "execution_id"},
                lambda: (
                    _valid_target(run_id, execution_id)
                    and type(breakpoint_id) is str
                    and type(enabled) is bool
                    and _valid_revision(expected_revision)
                ),
                lambda service: service.set_breakpoint_enabled(
                    run_id,
                    breakpoint_id,
                    enabled,
                    expected_revision=expected_revision,
                    execution_id=execution_id,
                ),
            )

    if "execute" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_debug_command_send(
            ctx: Context,
            run_id: str,
            command: PermissionKind,
            visit_key: str,
            expected_revision: int,
            idempotency_key: str,
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Persist and send one STEP or CONTINUE command for an exact visit."""
            return await invoke(
                "execute",
                ctx,
                {
                    "run_id",
                    "command",
                    "visit_key",
                    "expected_revision",
                    "idempotency_key",
                    "execution_id",
                },
                lambda: (
                    _valid_target(run_id, execution_id)
                    and type(command) is str
                    and command in {"STEP", "CONTINUE"}
                    and type(visit_key) is str
                    and type(idempotency_key) is str
                    and _valid_revision(expected_revision)
                ),
                lambda service: service.send_permission(
                    run_id,
                    command,
                    visit_key=visit_key,
                    expected_revision=expected_revision,
                    idempotency_key=idempotency_key,
                    execution_id=execution_id,
                ),
            )


def _valid_target(run_id: object, execution_id: object) -> bool:
    return type(run_id) is str and (execution_id is None or type(execution_id) is str)


def _valid_revision(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_SAFE_INTEGER


def _has_unexpected_arguments(ctx: Context, allowed: set[str]) -> bool:
    try:
        params = ctx.request_context.params
    except Exception:
        return False
    if not isinstance(params, dict):
        return False
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        return False
    return any(not isinstance(key, str) or key not in allowed for key in arguments)
