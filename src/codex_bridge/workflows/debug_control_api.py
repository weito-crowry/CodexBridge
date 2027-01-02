"""Authenticated HTTP routes for the R4 Workflow debug controls."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any, cast

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .api import WorkflowPayloadTooLarge, _authorization_error, _json_payload
from .debug_control_service import (
    DebugControlError,
    DebugControlSendFailed,
    WorkflowDebugControlService,
)
from .debug_session_store import PermissionKind
from .service import WorkflowRequestError

_MAX_HTTP_RESPONSE_BYTES = 1_100_000
_MAX_SAFE_INTEGER = 2**53 - 1


def create_workflow_debug_routes(
    service: WorkflowDebugControlService,
    *,
    token: str,
    ui_port: int,
    authorize: Callable[[Request, str | None], bool],
) -> list[Route]:
    """Build authenticated run-local debug routes with fixed error responses."""

    def authorize_request(request: Request) -> Response | None:
        return _authorization_error(request, token, ui_port, authorize)

    async def state(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if request.query_params:
            return _error("debug_invalid", 400)
        return await _invoke(
            lambda: service.read_state(
                request.path_params["run_id"],
                execution_id=request.path_params.get("execution_id"),
            ).to_json()
        )

    async def add_breakpoint(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _request_payload(request)
            if set(payload) - {"node_pointer", "scope", "enabled", "expected_revision"}:
                raise WorkflowRequestError("unsupported debug breakpoint fields")
            if not {"node_pointer", "expected_revision"} <= set(payload):
                raise WorkflowRequestError("missing debug breakpoint fields")
            node_pointer = payload["node_pointer"]
            scope = payload.get("scope")
            enabled = payload.get("enabled", True)
            expected_revision = _expected_revision(payload["expected_revision"])
            if (
                type(node_pointer) is not str
                or (scope is not None and type(scope) is not str)
                or type(enabled) is not bool
            ):
                raise WorkflowRequestError("invalid debug breakpoint fields")
            result = await asyncio.to_thread(
                service.add_breakpoint,
                request.path_params["run_id"],
                node_pointer,
                scope=scope,
                enabled=enabled,
                expected_revision=expected_revision,
                execution_id=request.path_params.get("execution_id"),
            )
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    async def update_breakpoint(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _request_payload(request)
            if set(payload) != {"enabled", "expected_revision"}:
                raise WorkflowRequestError("debug breakpoint update fields are invalid")
            if type(payload["enabled"]) is not bool:
                raise WorkflowRequestError("debug breakpoint enabled is invalid")
            expected_revision = _expected_revision(payload["expected_revision"])
            result = await asyncio.to_thread(
                service.set_breakpoint_enabled,
                request.path_params["run_id"],
                request.path_params["breakpoint_id"],
                payload["enabled"],
                expected_revision=expected_revision,
                execution_id=request.path_params.get("execution_id"),
            )
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    async def remove_breakpoint(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _request_payload(request)
            if set(payload) != {"expected_revision"}:
                raise WorkflowRequestError("debug breakpoint delete fields are invalid")
            expected_revision = _expected_revision(payload["expected_revision"])
            result = await asyncio.to_thread(
                service.remove_breakpoint,
                request.path_params["run_id"],
                request.path_params["breakpoint_id"],
                expected_revision=expected_revision,
                execution_id=request.path_params.get("execution_id"),
            )
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    async def command(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _request_payload(request)
            if set(payload) != {
                "command",
                "visit_key",
                "expected_revision",
                "idempotency_key",
            }:
                raise WorkflowRequestError("debug command fields are invalid")
            command_value = payload["command"]
            visit_key = payload["visit_key"]
            idempotency_key = payload["idempotency_key"]
            expected_revision = _expected_revision(payload["expected_revision"])
            if (
                type(command_value) is not str
                or command_value not in {"STEP", "CONTINUE"}
                or type(visit_key) is not str
                or type(idempotency_key) is not str
            ):
                raise WorkflowRequestError("debug command values are invalid")
            result = await asyncio.to_thread(
                service.send_permission,
                request.path_params["run_id"],
                cast(PermissionKind, command_value),
                visit_key=visit_key,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                execution_id=request.path_params.get("execution_id"),
            )
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    async def inspect(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _inspection_payload(request, preview=False)
            result = await asyncio.to_thread(
                service.inspect,
                request.path_params["run_id"],
                visit_key=payload["visit_key"],
                expected_revision=payload["expected_revision"],
                execution_id=request.path_params.get("execution_id"),
            )
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    async def preview(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _inspection_payload(request, preview=True)
            result = await asyncio.to_thread(
                service.preview,
                request.path_params["run_id"],
                visit_key=payload["visit_key"],
                expected_revision=payload["expected_revision"],
                expression=payload["expression"],
                execution_id=request.path_params.get("execution_id"),
            )
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    async def _invoke(operation: Callable[[], dict[str, Any]]) -> Response:
        try:
            result = await asyncio.to_thread(operation)
            return _json_response(result)
        except Exception as error:
            return _route_error(error)

    child = "/ui-api/control/workflow-runs/{run_id}/debug/executions/{execution_id}"
    return [
        Route("/ui-api/control/workflow-runs/{run_id}/debug", state, methods=["GET"]),
        Route(child, state, methods=["GET"]),
        Route(
            "/ui-api/control/workflow-runs/{run_id}/debug/breakpoints",
            add_breakpoint,
            methods=["POST"],
        ),
        Route(
            child + "/breakpoints",
            add_breakpoint,
            methods=["POST"],
        ),
        Route(
            "/ui-api/control/workflow-runs/{run_id}/debug/breakpoints/{breakpoint_id}",
            update_breakpoint,
            methods=["PATCH"],
        ),
        Route(
            child + "/breakpoints/{breakpoint_id}",
            update_breakpoint,
            methods=["PATCH"],
        ),
        Route(
            "/ui-api/control/workflow-runs/{run_id}/debug/breakpoints/{breakpoint_id}",
            remove_breakpoint,
            methods=["DELETE"],
        ),
        Route(
            child + "/breakpoints/{breakpoint_id}",
            remove_breakpoint,
            methods=["DELETE"],
        ),
        Route(
            "/ui-api/control/workflow-runs/{run_id}/debug/commands",
            command,
            methods=["POST"],
        ),
        Route(child + "/commands", command, methods=["POST"]),
        Route(
            "/ui-api/control/workflow-runs/{run_id}/debug/inspect",
            inspect,
            methods=["POST"],
        ),
        Route(child + "/inspect", inspect, methods=["POST"]),
        Route(
            "/ui-api/control/workflow-runs/{run_id}/debug/preview",
            preview,
            methods=["POST"],
        ),
        Route(child + "/preview", preview, methods=["POST"]),
    ]


async def _request_payload(request: Request) -> dict[str, Any]:
    if request.query_params:
        raise WorkflowRequestError("debug query fields are not supported")
    return await _json_payload(request)


async def _inspection_payload(request: Request, *, preview: bool) -> dict[str, Any]:
    payload = await _request_payload(request)
    expected_fields = {"visit_key", "expected_revision"}
    if preview:
        expected_fields.add("expression")
    if set(payload) != expected_fields:
        raise WorkflowRequestError("debug inspection fields are invalid")
    visit_key = payload["visit_key"]
    expression = payload.get("expression")
    if type(visit_key) is not str or (preview and type(expression) is not str):
        raise WorkflowRequestError("debug inspection values are invalid")
    return {
        "visit_key": visit_key,
        "expected_revision": _expected_revision(payload["expected_revision"]),
        **({"expression": expression} if preview else {}),
    }


def _expected_revision(value: object) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_SAFE_INTEGER:
        raise WorkflowRequestError("debug expected revision is invalid")
    return value


def _route_error(error: Exception) -> JSONResponse:
    if isinstance(error, DebugControlSendFailed):
        return JSONResponse(
            {
                "error": error.error_code,
                "command_state": "PERMIT_RECORDED",
                "recorded_revision": error.recorded_revision,
                "retryable_with_same_idempotency_key": True,
            },
            status_code=503,
        )
    if isinstance(error, DebugControlError):
        return _error(error.error_code, _ERROR_STATUS.get(error.error_code, 503))
    if isinstance(error, WorkflowPayloadTooLarge):
        return _error("payload_too_large", 413)
    if isinstance(error, WorkflowRequestError):
        return _error("debug_invalid", 400)
    return _error("debug_unavailable", 503)


def _json_response(value: dict[str, Any]) -> JSONResponse:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        return _error("debug_unavailable", 503)
    if len(encoded) > _MAX_HTTP_RESPONSE_BYTES:
        return _error("response_too_large", 413)
    return JSONResponse(value)


def _error(error_code: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": error_code}, status_code=status_code)


_ERROR_STATUS = {
    "debug_invalid": 400,
    "debug_not_found": 404,
    "debug_unsupported": 422,
    "debug_binding_mismatch": 409,
    "debug_revision_conflict": 409,
    "debug_preview_stale": 409,
    "debug_initialization_failed": 503,
    "debug_send_failed": 503,
    "debug_unavailable": 503,
}
