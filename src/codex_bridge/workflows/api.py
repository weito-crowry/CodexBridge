from __future__ import annotations

import base64
import json
import re
import uuid
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..observability import workflow_ui_server_stage_timer
from ..ui_control import _valid_origin
from .monitoring import (
    _business_status,
    build_workflow_status,
    workflow_thread_id,
    workflow_turn_id,
)
from .service import (
    WorkflowConcurrencyConflict,
    WorkflowNotFoundError,
    WorkflowReconciliationRequired,
    WorkflowRequestConflict,
    WorkflowRequestError,
    WorkflowService,
    WorkflowServiceUnavailable,
    WorkflowSnapshot,
    WorkflowStartFailed,
    strict_run_metadata_json,
)

_MAX_BODY_BYTES = 128 * 1024
_MAX_WORKFLOW_YAML_BYTES = 64 * 1024
_MAX_TASK_EVENT_QUERY_LIMIT = 100
_MAX_STATUS_RESPONSE_BYTES = 64 * 1024


class WorkflowPayloadTooLarge(WorkflowRequestError):
    """A request body exceeded the shared Workflow JSON parser limit."""


class WorkflowTaskQueryError(WorkflowRequestError):
    def __init__(self, error_code: str) -> None:
        super().__init__("workflow task query is invalid")
        self.error_code = error_code


class WorkflowAgentQueryError(WorkflowRequestError):
    def __init__(self, error_code: str) -> None:
        super().__init__("Agent invocation query is invalid")
        self.error_code = error_code


class WorkflowHistoryQueryError(WorkflowRequestError):
    """A definition revision history filter is invalid."""


def create_workflow_routes(
    service: WorkflowService,
    *,
    token: str,
    ui_port: int,
    authorize: Callable[[Request, str | None], bool],
    ready: Callable[[], bool],
    definition_repository: object | None = None,
) -> list[Route]:
    async def start(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _json_payload(request)
            if set(payload) - {
                "client_request_id",
                "workflow_yaml",
                "input",
                "workspace_root",
                "max_live_codex_jobs",
            }:
                raise WorkflowRequestError("request contains unsupported fields")
            if not {"client_request_id", "workflow_yaml", "workspace_root"} <= set(payload):
                raise WorkflowRequestError("request is missing required fields")
            client_request_id = payload["client_request_id"]
            workflow_yaml = payload["workflow_yaml"]
            workspace_root = payload["workspace_root"]
            if not isinstance(client_request_id, str):
                raise WorkflowRequestError("client_request_id must be a string")
            if not isinstance(workflow_yaml, str):
                raise WorkflowRequestError("workflow_yaml must be a string")
            try:
                yaml_size = len(workflow_yaml.encode("utf-8"))
            except UnicodeEncodeError:
                raise WorkflowRequestError("workflow_yaml is invalid UTF-8") from None
            if yaml_size > _MAX_WORKFLOW_YAML_BYTES:
                raise WorkflowRequestError("workflow_yaml exceeds 64 KiB")
            if not isinstance(workspace_root, str):
                raise WorkflowRequestError("workspace_root must be an absolute path")
            max_live_codex_jobs = payload.get("max_live_codex_jobs", 1)
            if type(max_live_codex_jobs) is not int or not 1 <= max_live_codex_jobs <= 10:
                raise WorkflowRequestError("max_live_codex_jobs must be an integer from 1 to 10")
            if not ready():
                return JSONResponse({"error": "bridge_not_ready"}, status_code=503)
            snapshot = await service.start_workflow(
                client_request_id=client_request_id,
                workflow_yaml=workflow_yaml,
                input_data=payload.get("input", {}),
                workspace_root=workspace_root,
                max_live_codex_jobs=max_live_codex_jobs,
            )
            return JSONResponse(_workflow_start_json(snapshot), status_code=202)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_workflow_request"}, status_code=400)
        except WorkflowRequestConflict:
            return JSONResponse({"error": "request_id_conflict"}, status_code=409)
        except WorkflowConcurrencyConflict as error:
            return JSONResponse(
                {"error": "workflow_capacity_reached", "reason_code": error.reason_code},
                status_code=409,
            )
        except WorkflowStartFailed as error:
            return JSONResponse(
                {
                    "error": "workflow_worker_not_ready",
                    **_workflow_start_json(error.snapshot),
                },
                status_code=503,
            )
        except WorkflowReconciliationRequired as error:
            return JSONResponse(
                {
                    "error": "workflow_needs_reconciliation",
                    **_workflow_start_json(error.snapshot),
                },
                status_code=409,
            )
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def list_workflows(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            limit, definition_id, revision, unassigned = _parse_history_query(request)
            workflows = (
                await service.list_workflows(limit=limit)
                if definition_id is None and not unassigned
                else await service.list_workflows(limit=limit, unassigned=True)
                if unassigned
                else await service.list_workflows(
                    limit=limit,
                    definition_id=definition_id,
                    revision=revision,
                )
            )
            return JSONResponse(
                {
                    "workflows": [_list_item_json(snapshot) for snapshot in workflows],
                    "limit": limit,
                    "truncated": len(workflows) == limit,
                }
            )
        except WorkflowHistoryQueryError:
            return JSONResponse({"error": "invalid_workflow_filter"}, status_code=400)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_limit"}, status_code=400)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def list_workflow_summaries(request: Request) -> Response:
        """Fast GUI-only header list with only current cached status observations."""
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            limit, definition_id, revision, unassigned = _parse_history_query(request)
            summaries = (
                await service.list_workflow_summaries(limit=limit)
                if definition_id is None and not unassigned
                else await service.list_workflow_summaries(limit=limit, unassigned=True)
                if unassigned
                else await service.list_workflow_summaries(
                    limit=limit,
                    definition_id=definition_id,
                    revision=revision,
                )
            )
            with workflow_ui_server_stage_timer("history.response_projection"):
                response = JSONResponse(
                    {
                        "workflows": [
                            {
                                "workflow_id": summary.workflow_id,
                                "run_id": summary.run_id,
                                "status": summary.status,
                                "business_status": _public_business_status(summary.business_status),
                                "created_at": summary.created_at,
                                "updated_at": summary.updated_at,
                                "status_verified": summary.status_verified,
                                **(
                                    {"status_version": summary.status_version}
                                    if summary.status_version is not None
                                    else {}
                                ),
                            }
                            for summary in summaries
                        ],
                        "limit": limit,
                        "truncated": len(summaries) == limit,
                        "projection": "workflow_summary",
                    }
                )
            return response
        except WorkflowHistoryQueryError:
            return JSONResponse({"error": "invalid_workflow_filter"}, status_code=400)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_limit"}, status_code=400)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def workflow_detail(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            snapshot = await service.get_workflow_detail_snapshot(
                request.path_params["workflow_id"]
            )
            return JSONResponse(_snapshot_json(snapshot))
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def workflow_status(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            status = await build_workflow_status(
                service,
                request.path_params["workflow_id"],
                definition_repository=definition_repository,
            )
            encoded = json.dumps(
                status,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > _MAX_STATUS_RESPONSE_BYTES:
                return JSONResponse({"error": "response_too_large"}, status_code=413)
            return JSONResponse(status)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def workflow_result(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            result = await service.get_result(request.path_params["workflow_id"])
            status = result.workflow.status
            if status == "succeeded" and result.result is not None:
                return JSONResponse(result.result)
            if status in {"queued", "starting", "running"}:
                pending_response: dict[str, object] = {
                    "workflow_id": result.workflow.workflow_id,
                    "status": status,
                }
                strict_metadata = strict_run_metadata_json(result.workflow)
                if strict_metadata:
                    pending_response["run_id"] = result.workflow.run_id
                    pending_response.update(strict_metadata)
                return JSONResponse(pending_response, status_code=202)
            if status == "needs_reconciliation":
                strict_metadata = strict_run_metadata_json(result.workflow)
                error_code = (
                    "workflow_execution_uncertain"
                    if (
                        strict_metadata.get("reason_code") == "strict_execution_uncertain"
                        and result.workflow.worker_state != "unknown"
                    )
                    else "workflow_needs_reconciliation"
                )
                reconciliation_response: dict[str, object] = {"error": error_code}
                if strict_metadata:
                    reconciliation_response.update(
                        {
                            "workflow_id": result.workflow.workflow_id,
                            "run_id": result.workflow.run_id,
                            "status": status,
                            **strict_metadata,
                        }
                    )
                return JSONResponse(reconciliation_response, status_code=409)
            if status == "failed_to_start":
                strict_metadata = strict_run_metadata_json(result.workflow)
                if strict_metadata:
                    return JSONResponse(
                        {
                            "error": "workflow_failed_to_start",
                            "workflow_id": result.workflow.workflow_id,
                            "run_id": result.workflow.run_id,
                            "status": status,
                            **strict_metadata,
                        },
                        status_code=409,
                    )
                return JSONResponse({"error": "workflow_failed_to_start"}, status_code=409)
            if status == "failed":
                strict_metadata = strict_run_metadata_json(result.workflow)
                if strict_metadata:
                    reason_code = strict_metadata.get("reason_code")
                    strict_error = {
                        "output_contract_violation": "workflow_output_invalid",
                        "resource_limit_exceeded": "workflow_resource_limit",
                    }.get(
                        reason_code if isinstance(reason_code, str) else "",
                        "workflow_failed",
                    )
                    return JSONResponse(
                        {
                            "error": strict_error,
                            "workflow_id": result.workflow.workflow_id,
                            "run_id": result.workflow.run_id,
                            "status": status,
                            **strict_metadata,
                        },
                        status_code=409,
                    )
                return JSONResponse({"error": "workflow_failed"}, status_code=409)
            return JSONResponse({"error": "workflow_state_unknown"}, status_code=409)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def workflow_tasks(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            projection_version = _parse_projection_query(request)
            if projection_version == 2:
                projection = await service.get_workflow_tasks(
                    request.path_params["workflow_id"], projection_version=2
                )
            else:
                projection = await service.get_workflow_tasks(request.path_params["workflow_id"])
            return JSONResponse(projection)
        except WorkflowTaskQueryError as error:
            return JSONResponse({"error": error.error_code}, status_code=400)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_query"}, status_code=400)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def workflow_task_events(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            after_id, limit, projection_version = _parse_task_event_query(request)
            if projection_version == 2:
                projection = await service.get_workflow_task_events(
                    request.path_params["workflow_id"],
                    after_id=after_id,
                    limit=limit,
                    projection_version=2,
                )
            else:
                projection = await service.get_workflow_task_events(
                    request.path_params["workflow_id"],
                    after_id=after_id,
                    limit=limit,
                )
            return JSONResponse(projection)
        except WorkflowTaskQueryError as error:
            return JSONResponse({"error": error.error_code}, status_code=400)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_query"}, status_code=400)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def agent_invocations(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            limit, after = _parse_agent_invocation_query(request)
            result = await service.list_agent_invocations(
                request.path_params["workflow_id"],
                limit=limit,
                after=after,
            )
            after_value = result.pop("next_after")
            result["next_cursor"] = (
                None if after_value is None else _encode_agent_cursor(after_value)
            )
            return JSONResponse(result)
        except WorkflowAgentQueryError as error:
            return JSONResponse({"error": error.error_code}, status_code=400)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowReconciliationRequired as error:
            return JSONResponse(
                {"error": "workflow_needs_reconciliation", **_snapshot_json(error.snapshot)},
                status_code=409,
            )
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def agent_invocation_detail(request: Request) -> Response:
        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        invocation_id = request.path_params["invocation_id"]
        if (
            type(invocation_id) is not str
            or re.fullmatch(r"[0-9a-f]{64}", invocation_id, re.ASCII) is None
        ):
            return JSONResponse({"error": "invalid_invocation_id"}, status_code=400)
        try:
            value = await service.get_agent_invocation(
                request.path_params["workflow_id"],
                invocation_id,
            )
            return JSONResponse(value)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowRequestError:
            return JSONResponse({"error": "invalid_workflow_id"}, status_code=400)
        except WorkflowNotFoundError:
            return JSONResponse({"error": "workflow_not_found"}, status_code=404)
        except WorkflowReconciliationRequired as error:
            return JSONResponse(
                {"error": "workflow_needs_reconciliation", **_snapshot_json(error.snapshot)},
                status_code=409,
            )
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except Exception:
            return JSONResponse({"error": "internal_error"}, status_code=500)

    async def debug(request: Request) -> Response:
        from .debug_api import ERROR_STATUS

        forbidden = _authorization_error(request, token, ui_port, authorize)
        if forbidden is not None:
            return forbidden
        try:
            payload = await _json_payload(request)
        except WorkflowPayloadTooLarge:
            return JSONResponse({"error": "request_too_large"}, status_code=413)
        except WorkflowRequestError:
            return JSONResponse({"error": "debug_invalid"}, status_code=400)
        result = await service.workflow_debug(request.path_params["operation"], payload)
        return JSONResponse(
            result,
            status_code=ERROR_STATUS.get(result.get("error", ""), 200),
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route("/ui-api/control/workflows", start, methods=["POST"]),
        Route("/ui-api/control/workflow-debug/{operation}", debug, methods=["POST"]),
        Route("/ui-api/control/workflows", list_workflows, methods=["GET"]),
        Route(
            "/ui-api/control/workflows-summary",
            list_workflow_summaries,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflows/{workflow_id}/tasks",
            workflow_tasks,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflows/{workflow_id}/status",
            workflow_status,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflows/{workflow_id}/task-events",
            workflow_task_events,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflows/{workflow_id}/agent-invocations",
            agent_invocations,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflows/{workflow_id}/agent-invocations/{invocation_id}",
            agent_invocation_detail,
            methods=["GET"],
        ),
        Route("/ui-api/control/workflows/{workflow_id}/result", workflow_result, methods=["GET"]),
        Route("/ui-api/control/workflows/{workflow_id}", workflow_detail, methods=["GET"]),
    ]


def _authorization_error(
    request: Request,
    token: str,
    ui_port: int,
    authorize: Callable[[Request, str | None], bool],
) -> JSONResponse | None:
    if not _valid_origin(request, ui_port) or not authorize(request, token):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return None


async def _json_payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise WorkflowRequestError("content type must be application/json")
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            raise WorkflowRequestError("content length is invalid") from None
        if declared_length < 0:
            raise WorkflowRequestError("content length is invalid")
        if declared_length > _MAX_BODY_BYTES:
            raise WorkflowPayloadTooLarge("request body exceeds 128 KiB")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > _MAX_BODY_BYTES:
            raise WorkflowPayloadTooLarge("request body exceeds 128 KiB")
    try:
        value = json.loads(
            body,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_object,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
        raise WorkflowRequestError("request body is invalid JSON") from None
    if not isinstance(value, dict):
        raise WorkflowRequestError("request body must be an object")
    return value


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _parse_limit(request: Request) -> int:
    values = request.query_params.getlist("limit")
    if not values:
        return 50
    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
        raise WorkflowRequestError("limit is invalid")
    limit = int(values[0])
    if not 1 <= limit <= 100:
        raise WorkflowRequestError("limit is invalid")
    return limit


def _parse_history_query(
    request: Request,
) -> tuple[int, str | None, int | None, bool]:
    items = list(request.query_params.multi_items())
    keys = [key for key, _value in items]
    if any(key not in {"limit", "definition_id", "revision", "unassigned"} for key in keys):
        raise WorkflowHistoryQueryError("workflow history query is invalid")
    if len(keys) != len(set(keys)):
        raise WorkflowHistoryQueryError("workflow history query is duplicated")
    limit = _parse_limit(request)
    definition_id = request.query_params.get("definition_id")
    raw_revision = request.query_params.get("revision")
    raw_unassigned = request.query_params.get("unassigned", "false")
    if raw_unassigned not in {"true", "false"}:
        raise WorkflowHistoryQueryError("unassigned filter is invalid")
    unassigned = raw_unassigned == "true"
    if (definition_id is None) != (raw_revision is None) or (
        unassigned and definition_id is not None
    ):
        raise WorkflowHistoryQueryError("definition history requires both ID and revision")
    if definition_id is None:
        return limit, None, None, unassigned
    if (
        not definition_id
        or raw_revision is None
        or not raw_revision.isascii()
        or not raw_revision.isdecimal()
    ):
        raise WorkflowHistoryQueryError("definition history filter is invalid")
    revision = int(raw_revision)
    if revision < 1 or str(revision) != raw_revision:
        raise WorkflowHistoryQueryError("definition history filter is invalid")
    try:
        if str(uuid.UUID(definition_id)) != definition_id:
            raise ValueError
    except (ValueError, AttributeError):
        raise WorkflowHistoryQueryError("definition history filter is invalid") from None
    return limit, definition_id, revision, unassigned


def _parse_agent_invocation_query(request: Request) -> tuple[int, tuple[int, str] | None]:
    items = list(request.query_params.multi_items())
    if any(key not in {"limit", "cursor"} for key, _value in items):
        raise WorkflowAgentQueryError("invalid_query")
    values: dict[str, list[str]] = {"limit": [], "cursor": []}
    for key, value in items:
        values[key].append(value)
    if len(values["limit"]) > 1:
        raise WorkflowAgentQueryError("invalid_limit")
    if len(values["cursor"]) > 1:
        raise WorkflowAgentQueryError("invalid_cursor")
    limit = 50
    if values["limit"]:
        raw_limit = values["limit"][0]
        if not raw_limit.isascii() or not raw_limit.isdigit():
            raise WorkflowAgentQueryError("invalid_limit")
        limit = int(raw_limit)
        if not 1 <= limit <= 100:
            raise WorkflowAgentQueryError("invalid_limit")
    after = _decode_agent_cursor(values["cursor"][0]) if values["cursor"] else None
    return limit, after


def _encode_agent_cursor(value: tuple[int, str]) -> str:
    payload = json.dumps([value[0], value[1]], separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_agent_cursor(value: str) -> tuple[int, str]:
    if (
        type(value) is not str
        or not value
        or re.fullmatch(r"[A-Za-z0-9_-]{1,512}", value, re.ASCII) is None
    ):
        raise WorkflowAgentQueryError("invalid_cursor")
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        item = json.loads(decoded)
        if (
            type(item) is not list
            or len(item) != 2
            or type(item[0]) is not int
            or not 0 <= item[0] <= 2**63 - 1
            or type(item[1]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", item[1], re.ASCII) is None
            or _encode_agent_cursor((item[0], item[1])) != value
        ):
            raise ValueError
        return item[0], item[1]
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        raise WorkflowAgentQueryError("invalid_cursor") from None


def _parse_projection_query(request: Request) -> int:
    items = list(request.query_params.multi_items())
    if any(key != "projection_version" for key, _value in items):
        raise WorkflowTaskQueryError("invalid_query")
    values = [value for _key, value in items]
    if not values:
        return 1
    return _parse_projection_version(values)


def _parse_projection_version(values: list[str]) -> int:
    if len(values) != 1:
        raise WorkflowTaskQueryError("invalid_version")
    raw_version = values[0]
    if not raw_version.isascii() or not raw_version.isdigit() or len(raw_version) > 3:
        raise WorkflowTaskQueryError("invalid_version")
    version = int(raw_version)
    if version not in {1, 2}:
        raise WorkflowTaskQueryError("invalid_version")
    return version


def _parse_task_event_query(request: Request) -> tuple[int, int, int]:
    items = list(request.query_params.multi_items())
    if any(key not in {"after_id", "limit", "projection_version"} for key, _value in items):
        raise WorkflowTaskQueryError("invalid_query")
    values: dict[str, list[str]] = {"after_id": [], "limit": [], "projection_version": []}
    for key, value in items:
        values[key].append(value)
    if len(values["after_id"]) > 1:
        raise WorkflowTaskQueryError("invalid_cursor")
    if len(values["limit"]) > 1:
        raise WorkflowTaskQueryError("invalid_limit")
    projection_version = _parse_projection_version(values["projection_version"] or ["1"])
    after_id = 0
    if values["after_id"]:
        raw_after_id = values["after_id"][0]
        if not raw_after_id.isascii() or not raw_after_id.isdigit():
            raise WorkflowTaskQueryError("invalid_cursor")
        try:
            after_id = int(raw_after_id)
        except ValueError:
            raise WorkflowTaskQueryError("invalid_cursor") from None
        if after_id > 2**63 - 1:
            raise WorkflowTaskQueryError("invalid_cursor")
    limit = 100
    if values["limit"]:
        raw_limit = values["limit"][0]
        if not raw_limit.isascii() or not raw_limit.isdigit():
            raise WorkflowTaskQueryError("invalid_limit")
        try:
            limit = int(raw_limit)
        except ValueError:
            raise WorkflowTaskQueryError("invalid_limit") from None
        if not 1 <= limit <= _MAX_TASK_EVENT_QUERY_LIMIT:
            raise WorkflowTaskQueryError("invalid_limit")
    return after_id, limit, projection_version


def _snapshot_json(snapshot: WorkflowSnapshot) -> dict[str, object]:
    result: dict[str, object] = {
        "workflow_id": snapshot.workflow_id,
        "run_id": snapshot.run_id,
        "status": snapshot.status,
        "business_status": _public_business_status(snapshot.business_status),
        "created_at": snapshot.created_at,
        "updated_at": snapshot.updated_at,
        "worker_state": snapshot.worker_state,
        "terminal": snapshot.terminal,
    }
    if snapshot.status_version is not None:
        result["status_version"] = snapshot.status_version
    if snapshot.job_id is not None:
        result["job_id"] = snapshot.job_id
    if snapshot.thread_id is not None:
        result["thread_id"] = snapshot.thread_id
    if snapshot.max_live_codex_jobs > 1:
        result["max_live_codex_jobs"] = snapshot.max_live_codex_jobs
        result["jobs"] = [
            {
                "job_id": job.job_id,
                "task_identity": job.task_identity,
                "state": job.state,
                "thread_id": job.thread_id,
                "turn_id": job.turn_id,
            }
            for job in snapshot.jobs
        ]
    result.update(strict_run_metadata_json(snapshot))
    return result


def _public_business_status(value: object) -> str | None:
    return _business_status({"business_status": value})


def _workflow_start_json(snapshot: WorkflowSnapshot) -> dict[str, object]:
    return {
        **_snapshot_json(snapshot),
        "monitor_thread_id": workflow_thread_id(snapshot.workflow_id),
        "monitor_turn_id": workflow_turn_id(snapshot.run_id),
        "task_kind": "workflow_root",
    }


def _list_item_json(snapshot: WorkflowSnapshot) -> dict[str, object]:
    result: dict[str, object] = {
        "workflow_id": snapshot.workflow_id,
        "status": snapshot.status,
        "created_at": snapshot.created_at,
        "updated_at": snapshot.updated_at,
    }
    if snapshot.job_id is not None:
        result["job_id"] = snapshot.job_id
    if snapshot.thread_id is not None:
        result["thread_id"] = snapshot.thread_id
    result.update(strict_run_metadata_json(snapshot))
    return result
