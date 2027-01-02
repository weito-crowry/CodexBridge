from __future__ import annotations

import asyncio
import json
import logging
import ntpath
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..config import WorkflowProjectConfig
from ..observability import (
    run_workflow_ui_server_worker_stage,
    workflow_ui_server_stage_timer,
)
from .api import (
    WorkflowPayloadTooLarge,
    _authorization_error,
    _json_payload,
    _workflow_start_json,
)
from .debug_control_service import DebugControlError, parse_debug_start_options
from .definition_contract import (
    CONTRACT_MISSING,
    compile_definition_contract,
    compiled_contract_for_revision,
    validate_definition_source,
)
from .definition_layout_carry_forward import carry_forward_definition_layout
from .definition_layout_projection import (
    definition_layout_edge_display_endpoints_by_scope,
)
from .definition_layouts import (
    DefinitionLayoutPage,
    DefinitionLayoutRevision,
    WorkflowDefinitionLayoutStore,
)
from .definitions import (
    DefinitionError,
    DefinitionFlowDirectionConflict,
    DefinitionInvalid,
    DefinitionLayoutConflict,
    DefinitionMetadataConflict,
    DefinitionMutationConflict,
    DefinitionNotFound,
    DefinitionPage,
    DefinitionPreconditionFailed,
    DefinitionRepositoryUnavailable,
    DefinitionRevision,
    DefinitionRevisionNotLatest,
    DefinitionSummary,
    DefinitionValidation,
    WorkflowContractInvalid,
    WorkflowContractRequired,
    WorkflowContractUnavailable,
    WorkflowDefinitionRepository,
)
from .graph import _project_workflow_graph_for_d6, project_workflow_graph
from .service import (
    WorkflowConcurrencyConflict,
    WorkflowInputInvalid,
    WorkflowReconciliationRequired,
    WorkflowRequestConflict,
    WorkflowRequestError,
    WorkflowResourceLimit,
    WorkflowService,
    WorkflowServiceUnavailable,
    WorkflowStartFailed,
)
from .service import (
    WorkflowContractUnavailable as WorkflowRunContractUnavailable,
)

_MAX_SOURCE_YAML_BYTES = 64 * 1024
_MAX_HTTP_RESPONSE_BYTES = 1024 * 1024
_STRONG_ETAG = re.compile(r'"workflow-definition-v[12]-[0-9a-f]{64}"\Z', re.ASCII)
_LOGGER = logging.getLogger(__name__)


def create_workflow_definition_routes(
    repository: WorkflowDefinitionRepository | None,
    *,
    service: WorkflowService | None = None,
    token: str,
    ui_port: int,
    authorize: Callable[[Request, str | None], bool],
    ready: Callable[[], bool] | None = None,
    enable_d6: bool = False,
    projects: Sequence[WorkflowProjectConfig] = (),
) -> list[Route]:
    """Create authenticated, read-only/definition-mutation Control routes."""

    def authorize_request(request: Request) -> Response | None:
        return _authorization_error(request, token, ui_port, authorize)

    async def list_projects(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        try:
            _strict_query(request, set())
            return _bounded_json_response(
                {"projects": [_project_json(project, include_paths=True) for project in projects]}
            )
        except Exception:
            return _internal_error()

    async def list_definitions(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            query = _strict_query(request, {"limit", "cursor", "project_id", "unassigned"})
            limit = _parse_positive_query_integer(query.get("limit", "50"), maximum=100)
            cursor = query.get("cursor")
            project_id = query.get("project_id")
            unassigned = _parse_optional_boolean(query.get("unassigned", "false"))
            if project_id is not None and not project_id:
                raise DefinitionInvalid("workflow project ID is invalid")
            if project_id is not None and unassigned:
                raise DefinitionInvalid("workflow project filter is invalid")
            page = await asyncio.to_thread(
                _list_definition_page,
                repository,
                limit,
                cursor,
                enable_d6=enable_d6,
                project_id=project_id,
                unassigned=unassigned,
                known_project_ids=tuple(project.id for project in projects),
            )
            return _bounded_json_response(
                {
                    "definitions": [
                        _summary_json(item, include_contract=True) for item in page.items
                    ],
                    "limit": limit,
                    "next_cursor": page.next_cursor,
                }
            )
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def list_definition_summaries(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            query = _strict_query(request, {"limit", "cursor", "project_id", "unassigned"})
            limit = _parse_positive_query_integer(query.get("limit", "50"), maximum=100)
            project_id = query.get("project_id")
            unassigned = _parse_optional_boolean(query.get("unassigned", "false"))
            if project_id is not None and (not project_id or unassigned):
                raise DefinitionInvalid("workflow project filter is invalid")
            summaries, next_cursor = await asyncio.to_thread(
                _list_definition_gui_summaries,
                repository,
                limit,
                query.get("cursor"),
                enable_d6=enable_d6,
                project_id=project_id,
                unassigned=unassigned,
                known_project_ids=tuple(project.id for project in projects),
            )
            return _bounded_json_response(
                {
                    "definitions": [_strict_summary_json(item) for item in summaries],
                    "limit": limit,
                    "next_cursor": next_cursor,
                    "projection": "unverified_summary",
                }
            )
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def create_definition(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            payload = await _request_json(request)
            mutation_request_id, source_yaml, profile, contract_value = _mutation_fields(
                payload, allow_contract=True
            )
            created = await asyncio.to_thread(
                _create_definition_revision,
                repository,
                mutation_request_id=mutation_request_id,
                source_yaml=source_yaml,
                max_live_codex_jobs=profile,
                contract=contract_value,
                enable_d6=enable_d6,
            )
            return _bounded_json_response(
                _revision_metadata(created, include_contract=True),
                status_code=201,
                etag=created.etag,
            )
        except WorkflowPayloadTooLarge:
            return _payload_too_large()
        except WorkflowRequestError:
            return _invalid_error()
        except _PayloadTooLarge:
            return _payload_too_large()
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def validate_definition(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            payload = await _request_json(request)
            if set(payload) - {"source_yaml", "max_live_codex_jobs", "contract"} or not {
                "source_yaml",
                "max_live_codex_jobs",
            } <= set(payload):
                raise DefinitionInvalid("workflow validation fields are invalid")
            source_yaml, profile = _source_fields(
                payload.get("source_yaml"), payload.get("max_live_codex_jobs")
            )
            contract_value = payload["contract"] if "contract" in payload else CONTRACT_MISSING
            validation = await asyncio.to_thread(
                _validate_definition_revision,
                repository,
                source_yaml,
                profile,
                contract=contract_value,
                enable_d6=enable_d6,
            )
            validation_json = {
                "valid": True,
                "source_sha256": validation.source_sha256,
                "canonical_sha256": validation.canonical_sha256,
                "max_live_codex_jobs": validation.max_live_codex_jobs,
            }
            if validation.contract_version is not None:
                validation_json["contract_version"] = validation.contract_version
                validation_json["contract_sha256"] = validation.contract_sha256
            return _bounded_json_response(validation_json)
        except WorkflowPayloadTooLarge:
            return _payload_too_large()
        except WorkflowRequestError:
            return _invalid_error()
        except _PayloadTooLarge:
            return _payload_too_large()
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def start_saved_run(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if service is None or repository is None:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        try:
            payload = await _request_json(request)
            if set(payload) - {
                "client_request_id",
                "revision",
                "workspace_root",
                "input",
                "project_id",
                "workspace_id",
                "debug",
            }:
                raise WorkflowRequestError("request contains unsupported fields")
            if not {"client_request_id", "revision"} <= set(payload):
                raise WorkflowRequestError("request is missing required fields")
            client_request_id = payload["client_request_id"]
            revision = payload["revision"]
            if not isinstance(client_request_id, str):
                raise WorkflowRequestError("client_request_id must be a string")
            if type(revision) is not int or revision < 1:
                raise WorkflowRequestError("revision must be a positive integer")
            debug_options = (
                parse_debug_start_options(payload["debug"]) if "debug" in payload else None
            )
            workspace_root_value: object
            has_project_selection = "project_id" in payload or "workspace_id" in payload
            if has_project_selection:
                project_id = payload.get("project_id")
                workspace_id = payload.get("workspace_id")
                if not isinstance(project_id, str) or not isinstance(workspace_id, str):
                    raise WorkflowRequestError("project and workspace IDs are required")
                resolved_workspace_root = _resolve_project_workspace(
                    projects, project_id, workspace_id
                )
                workspace_root_value = resolved_workspace_root
                supplied_root = payload.get("workspace_root")
                if supplied_root is not None and (
                    not isinstance(supplied_root, str)
                    or _normalized_workspace_path(supplied_root)
                    != _normalized_workspace_path(resolved_workspace_root)
                ):
                    raise WorkflowRequestError("workspace does not belong to the project")
                metadata = repository.get_metadata(request.path_params["definition_id"])
                if metadata.project_id != project_id:
                    raise WorkflowRequestError("workflow definition does not belong to the project")
            else:
                workspace_root_value = payload.get("workspace_root")
                if not isinstance(workspace_root_value, str):
                    raise WorkflowRequestError("workspace_root must be a string")
            if not isinstance(workspace_root_value, str):
                raise WorkflowRequestError("workspace_root must be a string")
            workspace_root = workspace_root_value
            if ready is None or not ready():
                return JSONResponse({"error": "bridge_not_ready"}, status_code=503)
            snapshot = await service.start_saved_workflow(
                repository=repository,
                definition_id=request.path_params["definition_id"],
                revision=revision,
                client_request_id=client_request_id,
                input_data=payload.get("input", {}),
                workspace_root=workspace_root,
                debug_options=debug_options,
            )
            return JSONResponse(
                {
                    **_workflow_start_json(snapshot),
                    "definition_id": request.path_params["definition_id"],
                    "revision": revision,
                },
                status_code=202,
            )
        except WorkflowPayloadTooLarge:
            return _payload_too_large()
        except WorkflowResourceLimit:
            return JSONResponse({"error": "workflow_resource_limit"}, status_code=413)
        except WorkflowInputInvalid:
            return JSONResponse({"error": "workflow_input_invalid"}, status_code=400)
        except WorkflowRequestError:
            return _invalid_error()
        except DebugControlError as error:
            return JSONResponse(
                {"error": error.error_code},
                status_code={
                    "debug_invalid": 400,
                    "debug_unsupported": 422,
                }.get(error.error_code, 503),
            )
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
                    "definition_id": request.path_params["definition_id"],
                    "revision": revision,
                },
                status_code=503,
            )
        except WorkflowReconciliationRequired as error:
            return JSONResponse(
                {
                    "error": "workflow_needs_reconciliation",
                    **_workflow_start_json(error.snapshot),
                    "definition_id": request.path_params["definition_id"],
                    "revision": revision,
                },
                status_code=409,
            )
        except WorkflowRunContractUnavailable:
            return JSONResponse({"error": "workflow_contract_unavailable"}, status_code=503)
        except WorkflowServiceUnavailable:
            return JSONResponse({"error": "workflow_service_unavailable"}, status_code=503)
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def get_definition(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            revision = await run_workflow_ui_server_worker_stage(
                "definition.revision_read",
                _get_definition_revision,
                repository,
                request.path_params["definition_id"],
                enable_d6=enable_d6,
            )
            with workflow_ui_server_stage_timer("definition.response_projection"):
                response = _bounded_json_response(
                    _revision_detail_json(revision, include_contract=True), etag=revision.etag
                )
            return response
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def get_definition_metadata(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            metadata = await asyncio.to_thread(
                repository.get_metadata,
                request.path_params["definition_id"],
            )
            return _bounded_json_response(_metadata_json(metadata))
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def update_definition_metadata(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            payload = await _request_json(request)
            if set(payload) - {"project_id", "title", "expected_version"}:
                raise DefinitionInvalid("workflow definition metadata request is invalid")
            if "expected_version" not in payload or type(payload["expected_version"]) is not int:
                raise DefinitionInvalid("workflow definition metadata version is invalid")
            current = await asyncio.to_thread(
                repository.get_metadata,
                request.path_params["definition_id"],
            )
            project_id = payload.get("project_id", current.project_id)
            title = payload.get("title", current.title)
            if project_id is not None and not isinstance(project_id, str):
                raise DefinitionInvalid("workflow project ID is invalid")
            if title is not None and not isinstance(title, str):
                raise DefinitionInvalid("workflow title is invalid")
            metadata = await asyncio.to_thread(
                repository.update_metadata,
                request.path_params["definition_id"],
                project_id=project_id,
                title=title,
                expected_version=payload["expected_version"],
            )
            return _bounded_json_response(_metadata_json(metadata))
        except DefinitionError as error:
            return _definition_error(error)
        except ValueError:
            return _invalid_error()
        except Exception:
            return _internal_error()

    async def get_definition_flow_direction(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            direction = await asyncio.to_thread(
                repository.get_flow_direction,
                request.path_params["definition_id"],
            )
            return _bounded_json_response(_flow_direction_json(direction))
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def update_definition_flow_direction(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            payload = await _request_json(request)
            if set(payload) != {"flow_direction", "expected_version"}:
                raise DefinitionInvalid("workflow definition flow direction request is invalid")
            flow_direction = payload.get("flow_direction")
            expected_version = payload.get("expected_version")
            if (
                not isinstance(flow_direction, str)
                or flow_direction not in {"top_to_bottom", "left_to_right", "right_to_left"}
                or type(expected_version) is not int
                or expected_version < 0
            ):
                raise DefinitionInvalid("workflow definition flow direction request is invalid")
            direction = await asyncio.to_thread(
                repository.update_flow_direction,
                request.path_params["definition_id"],
                flow_direction=flow_direction,
                expected_version=expected_version,
            )
            return _bounded_json_response(_flow_direction_json(direction))
        except DefinitionError as error:
            return _definition_error(error)
        except ValueError:
            return _invalid_error()
        except Exception:
            return _internal_error()

    async def get_revision(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            revision_number = _parse_path_revision(request.path_params["revision"])
            revision = await asyncio.to_thread(
                _get_definition_revision,
                repository,
                request.path_params["definition_id"],
                revision_number,
                enable_d6=enable_d6,
            )
            return _bounded_json_response(
                _revision_detail_json(revision, include_contract=True), etag=revision.etag
            )
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def update_definition(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        if_match_values = request.headers.getlist("if-match")
        if not if_match_values:
            return JSONResponse({"error": "precondition_required"}, status_code=428)
        if len(if_match_values) != 1:
            return _invalid_error()
        etag = if_match_values[0]
        if not _STRONG_ETAG.fullmatch(etag):
            return _invalid_error()
        if etag.startswith('"workflow-definition-v2-') and not _supports_contracts(repository):
            return _definition_error(
                DefinitionPreconditionFailed("workflow definition revision precondition failed")
            )
        try:
            payload = await _request_json(request)
            mutation_request_id, source_yaml, profile, contract_value = _mutation_fields(
                payload, allow_contract=True
            )

            definition_id = request.path_params["definition_id"]

            def update_from_etag() -> DefinitionRevision:
                expected_revision = _definition_revision_for_etag(
                    repository, definition_id, etag, enable_d6=enable_d6
                )
                if expected_revision is None:
                    raise DefinitionPreconditionFailed(
                        "workflow definition revision precondition failed"
                    )
                original = _get_definition_revision(
                    repository,
                    definition_id,
                    expected_revision,
                    enable_d6=enable_d6,
                )
                if original.etag != etag:
                    raise DefinitionPreconditionFailed(
                        "workflow definition revision precondition failed"
                    )
                return _update_definition_revision(
                    repository,
                    definition_id=definition_id,
                    expected_revision=expected_revision,
                    original=original,
                    mutation_request_id=mutation_request_id,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=profile,
                    contract=contract_value,
                    enable_d6=enable_d6,
                )

            updated = await asyncio.to_thread(update_from_etag)
            return _bounded_json_response(
                _revision_metadata(updated, include_contract=True), etag=updated.etag
            )
        except WorkflowPayloadTooLarge:
            return _payload_too_large()
        except WorkflowRequestError:
            return _invalid_error()
        except _PayloadTooLarge:
            return _payload_too_large()
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def get_graph(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            query = _strict_query(request, {"revision"})
            revision_number = (
                _parse_positive_query_integer(query["revision"]) if "revision" in query else None
            )
            definition_id = request.path_params["definition_id"]

            revision, graph = await asyncio.to_thread(
                _project_definition_graph,
                repository,
                definition_id,
                revision_number,
                enable_d6=enable_d6,
            )
            return _bounded_json_response(
                {
                    "definition_id": revision.definition_id,
                    "revision": revision.revision,
                    "etag": revision.etag,
                    **(_contract_metadata(revision) if _has_contract(revision) else {}),
                    "graph": graph,
                },
                etag=revision.etag,
            )
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def get_layout(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            result = await asyncio.to_thread(
                _get_definition_layout,
                repository,
                request.path_params["definition_id"],
                _parse_path_revision(request.path_params["revision"]),
                None,
                enable_d6=enable_d6,
            )
            return _bounded_json_response(_layout_revision_json(result))
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def get_layout_revision(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            result = await asyncio.to_thread(
                _get_definition_layout,
                repository,
                request.path_params["definition_id"],
                _parse_path_revision(request.path_params["revision"]),
                _parse_nonnegative_path_revision(request.path_params["layout_revision"]),
                enable_d6=enable_d6,
            )
            return _bounded_json_response(_layout_revision_json(result))
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def list_layout_revisions(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            query = _strict_query(request, {"limit", "cursor"})
            limit = _parse_positive_query_integer(query.get("limit", "50"), maximum=100)
            cursor = _parse_positive_query_integer(query["cursor"]) if "cursor" in query else None
            page = await asyncio.to_thread(
                _list_definition_layouts,
                repository,
                request.path_params["definition_id"],
                _parse_path_revision(request.path_params["revision"]),
                limit,
                cursor,
                enable_d6=enable_d6,
            )
            return _bounded_json_response(
                {
                    "definition_id": request.path_params["definition_id"],
                    "definition_revision": _parse_path_revision(request.path_params["revision"]),
                    "layouts": [_layout_revision_json(item) for item in page.items],
                    "limit": limit,
                    "next_cursor": page.next_cursor,
                }
            )
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    async def save_layout(request: Request) -> Response:
        forbidden = authorize_request(request)
        if forbidden is not None:
            return forbidden
        if repository is None:
            return _definition_error(DefinitionRepositoryUnavailable("repository unavailable"))
        try:
            _strict_query(request, set())
            payload = await _request_json(request)
            if set(payload) != {"expected_layout_revision", "layout"}:
                raise DefinitionInvalid("workflow definition layout fields are invalid")
            expected_layout_revision = payload["expected_layout_revision"]
            if type(expected_layout_revision) is not int or expected_layout_revision < 0:
                raise DefinitionInvalid("workflow definition layout revision is invalid")
            result = await asyncio.to_thread(
                _save_definition_layout,
                repository,
                request.path_params["definition_id"],
                _parse_path_revision(request.path_params["revision"]),
                expected_layout_revision,
                payload["layout"],
                enable_d6=enable_d6,
            )
            return _bounded_json_response(_layout_revision_json(result))
        except WorkflowPayloadTooLarge:
            return _payload_too_large()
        except WorkflowRequestError:
            return _invalid_error()
        except _PayloadTooLarge:
            return _payload_too_large()
        except DefinitionError as error:
            return _definition_error(error)
        except Exception:
            return _internal_error()

    # Keep the static validation path ahead of the dynamic definition ID route.
    return [
        Route("/ui-api/control/workflow-projects", list_projects, methods=["GET"]),
        Route("/ui-api/control/workflow-definitions", list_definitions, methods=["GET"]),
        Route(
            "/ui-api/control/workflow-definitions-summary",
            list_definition_summaries,
            methods=["GET"],
        ),
        Route("/ui-api/control/workflow-definitions", create_definition, methods=["POST"]),
        Route(
            "/ui-api/control/workflow-definitions/validate",
            validate_definition,
            methods=["POST"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/runs",
            start_saved_run,
            methods=["POST"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/metadata",
            get_definition_metadata,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/metadata",
            update_definition_metadata,
            methods=["PATCH"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/flow-direction",
            get_definition_flow_direction,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/flow-direction",
            update_definition_flow_direction,
            methods=["PUT"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}",
            get_revision,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}/layout",
            get_layout,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}/layout",
            save_layout,
            methods=["PUT"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}/layouts",
            list_layout_revisions,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}/layouts/{layout_revision}",
            get_layout_revision,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}/graph",
            get_graph,
            methods=["GET"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}",
            update_definition,
            methods=["PUT"],
        ),
        Route(
            "/ui-api/control/workflow-definitions/{definition_id}",
            get_definition,
            methods=["GET"],
        ),
    ]


async def _request_json(request: Request) -> dict[str, Any]:
    return await _json_payload(request)


def _supports_d6(repository: WorkflowDefinitionRepository) -> bool:
    return bool(getattr(repository, "supports_d6", False)) and all(
        callable(getattr(repository, name, None))
        for name in ("create_d6", "update_d6", "get_d6", "list_d6", "validate_d6")
    )


def _definition_getter(
    repository: WorkflowDefinitionRepository,
    enable_d6: bool,
) -> Callable[..., DefinitionRevision]:
    getter = getattr(repository, "get_d6", None)
    if enable_d6 and callable(getter):
        return cast(Callable[..., DefinitionRevision], getter)
    return repository.get


def _list_definition_page(
    repository: WorkflowDefinitionRepository,
    limit: int,
    cursor: str | None,
    *,
    enable_d6: bool,
    project_id: str | None = None,
    unassigned: bool = False,
    known_project_ids: tuple[str, ...] = (),
) -> DefinitionPage:
    list_d6 = getattr(repository, "list_d6", None)
    if enable_d6 and _supports_d6(repository) and callable(list_d6):
        return cast(Callable[..., DefinitionPage], list_d6)(
            limit,
            cursor,
            project_id=project_id,
            unassigned=unassigned,
            known_project_ids=known_project_ids,
        )
    if project_id is None and not unassigned:
        return repository.list(limit, cursor)
    return repository.list(
        limit,
        cursor,
        project_id=project_id,
        unassigned=unassigned,
        known_project_ids=known_project_ids,
    )


def _list_definition_gui_summaries(
    repository: WorkflowDefinitionRepository,
    limit: int,
    cursor: str | None,
    *,
    enable_d6: bool,
    project_id: str | None = None,
    unassigned: bool = False,
    known_project_ids: tuple[str, ...] = (),
) -> tuple[tuple[dict[str, object], ...], str | None]:
    summary_getter = getattr(repository, "list_gui_summaries", None)
    if enable_d6 and _supports_d6(repository) and callable(summary_getter):
        typed_summary_getter = cast(
            Callable[
                ...,
                tuple[tuple[dict[str, object], ...], str | None],
            ],
            summary_getter,
        )
        if project_id is None and not unassigned:
            return typed_summary_getter(limit, cursor)
        return typed_summary_getter(
            limit,
            cursor,
            project_id=project_id,
            unassigned=unassigned,
            known_project_ids=known_project_ids,
        )
    page = _list_definition_page(
        repository,
        limit,
        cursor,
        enable_d6=enable_d6,
        project_id=project_id,
        unassigned=unassigned,
        known_project_ids=known_project_ids,
    )
    summaries = tuple(
        {
            **_summary_json(item),
            "verification_status": "verified",
        }
        for item in page.items
    )
    return summaries, page.next_cursor


def _get_definition_revision(
    repository: WorkflowDefinitionRepository,
    definition_id: str,
    revision: int | None = None,
    *,
    enable_d6: bool,
) -> DefinitionRevision:
    getter = _definition_getter(repository, enable_d6)
    if revision is None:
        return getter(definition_id)
    return getter(definition_id, revision)


def _validate_definition_revision(
    repository: WorkflowDefinitionRepository,
    source_yaml: str,
    max_live_codex_jobs: int,
    *,
    contract: object,
    enable_d6: bool,
) -> DefinitionValidation:
    if enable_d6 and _source_contains_d6_call(source_yaml):
        if contract is CONTRACT_MISSING or contract is None:
            raise WorkflowContractRequired("D6 definitions require a strict contract")
        if not _supports_d6(repository):
            raise WorkflowContractUnavailable("D6 workflow definition validation is unavailable")
        return cast(
            DefinitionValidation,
            cast(Any, repository).validate_d6(
                source_yaml,
                max_live_codex_jobs,
                contract=contract,
            ),
        )
    return validate_definition_source(
        repository,
        source_yaml,
        max_live_codex_jobs,
        contract=contract,
    )


def _create_definition_revision(
    repository: WorkflowDefinitionRepository,
    *,
    mutation_request_id: str,
    source_yaml: str,
    max_live_codex_jobs: int,
    contract: object,
    enable_d6: bool,
) -> DefinitionRevision:
    if enable_d6 and _source_contains_d6_call(source_yaml):
        if contract is CONTRACT_MISSING or contract is None:
            raise WorkflowContractRequired("D6 definitions require a strict contract")
        if not _supports_d6(repository):
            raise WorkflowContractUnavailable("D6 workflow definition storage is unavailable")
        return cast(
            DefinitionRevision,
            cast(Any, repository).create_d6(
                mutation_request_id=mutation_request_id,
                source_yaml=source_yaml,
                max_live_codex_jobs=max_live_codex_jobs,
                contract=contract,
            ),
        )

    create_kwargs: dict[str, Any] = {}
    if contract is not CONTRACT_MISSING:
        if not _supports_contracts(repository):
            compile_definition_contract(contract)
            raise WorkflowContractUnavailable("workflow contract storage is unavailable") from None
        if contract is None:
            compile_definition_contract(contract)
        create_kwargs["contract"] = contract
    return repository.create(
        mutation_request_id=mutation_request_id,
        source_yaml=source_yaml,
        max_live_codex_jobs=max_live_codex_jobs,
        **create_kwargs,
    )


def _update_definition_revision(
    repository: WorkflowDefinitionRepository,
    *,
    definition_id: str,
    expected_revision: int,
    original: DefinitionRevision,
    mutation_request_id: str,
    source_yaml: str,
    max_live_codex_jobs: int,
    contract: object,
    enable_d6: bool,
) -> DefinitionRevision:
    update_kwargs: dict[str, Any] = {}
    if contract is not CONTRACT_MISSING:
        if contract is None and _supports_contracts(repository):
            update_kwargs["contract"] = None
        else:
            if not _supports_contracts(repository):
                compile_definition_contract(contract)
                raise WorkflowContractUnavailable(
                    "workflow contract storage is unavailable"
                ) from None
            update_kwargs["contract"] = contract

    update_d6 = enable_d6 and (
        _source_contains_d6_call(source_yaml) or _revision_contains_d6_call(original)
    )
    update_method: Callable[..., DefinitionRevision] = repository.update
    if update_d6:
        if contract is CONTRACT_MISSING or contract is None:
            raise WorkflowContractRequired("D6 definitions require a strict contract")
        if not _supports_d6(repository):
            raise WorkflowContractUnavailable("D6 workflow definition storage is unavailable")
        update_method = cast(Any, repository).update_d6
        update_kwargs = {"contract": contract}

    latest_before_update: int | None = None
    try:
        latest_before_update = _definition_getter(repository, enable_d6)(definition_id).revision
    except Exception as error:
        _LOGGER.warning(
            "workflow layout carry-forward guard could not read the current definition revision "
            "(source_revision=%s error=%s)",
            expected_revision,
            type(error).__name__,
        )

    updated = update_method(
        definition_id=definition_id,
        expected_revision=expected_revision,
        mutation_request_id=mutation_request_id,
        source_yaml=source_yaml,
        max_live_codex_jobs=max_live_codex_jobs,
        **update_kwargs,
    )
    if latest_before_update == expected_revision and updated.revision == expected_revision + 1:
        _carry_forward_layout_after_update(
            repository,
            original=original,
            updated=updated,
            enable_d6=enable_d6,
        )
    return updated


def _project_definition_graph(
    repository: WorkflowDefinitionRepository,
    definition_id: str,
    revision_number: int | None,
    *,
    enable_d6: bool,
) -> tuple[DefinitionRevision, dict[str, Any]]:
    revision = _definition_getter(repository, enable_d6)(definition_id, revision_number)
    return revision, _project_revision_graph(repository, revision, enable_d6=enable_d6)


def _project_revision_graph(
    repository: WorkflowDefinitionRepository,
    revision: DefinitionRevision,
    *,
    enable_d6: bool,
) -> dict[str, Any]:
    strict_contract = compiled_contract_for_revision(revision)
    if enable_d6 and _supports_d6(repository) and _revision_contains_d6_call(revision):
        if strict_contract is None:
            raise WorkflowContractUnavailable("workflow contract storage is unavailable")
        graph = _project_workflow_graph_for_d6(
            revision.definition,
            max_live_codex_jobs=revision.max_live_codex_jobs,
            strict_contract=strict_contract,
        )
    else:
        graph = project_workflow_graph(
            revision.definition,
            codex_job_live=True,
            max_live_codex_jobs=revision.max_live_codex_jobs,
            strict_contract=strict_contract,
        )
    return graph


def _carry_forward_layout_after_update(
    repository: WorkflowDefinitionRepository,
    *,
    original: DefinitionRevision,
    updated: DefinitionRevision,
    enable_d6: bool,
) -> None:
    stage = "projection"
    try:
        previous_graph = _project_revision_graph(repository, original, enable_d6=enable_d6)
        new_graph = _project_revision_graph(repository, updated, enable_d6=enable_d6)
        previous_nodes_by_scope = _layout_nodes_by_scope(previous_graph)
        new_nodes_by_scope = _layout_nodes_by_scope(new_graph)
        previous_display_endpoints = _layout_edge_display_endpoints_by_scope(previous_graph)
        new_display_endpoints = _layout_edge_display_endpoints_by_scope(new_graph)
        previous_edges_by_scope = _layout_edges_by_scope(
            previous_graph, previous_nodes_by_scope, previous_display_endpoints
        )
        new_edges_by_scope = _layout_edges_by_scope(
            new_graph, new_nodes_by_scope, new_display_endpoints
        )
        stage = "source_read"
        store = _layout_store(repository)
        source = store.get(
            original.definition_id,
            original.revision,
            valid_nodes_by_scope=previous_nodes_by_scope,
            valid_edges_by_scope=previous_edges_by_scope,
            edge_display_endpoints_by_scope=previous_display_endpoints,
        )
        if source.layout_revision == 0:
            return
        stage = "semantic_mapping"
        carried = carry_forward_definition_layout(
            source.layout,
            previous_graph,
            new_graph,
            previous_nodes_by_scope=previous_nodes_by_scope,
            new_nodes_by_scope=new_nodes_by_scope,
            previous_edges_by_scope=previous_edges_by_scope,
            new_edges_by_scope=new_edges_by_scope,
            previous_edge_display_endpoints_by_scope=previous_display_endpoints,
            new_edge_display_endpoints_by_scope=new_display_endpoints,
        )
        scopes = carried.get("scopes")
        if not isinstance(scopes, Mapping):
            return
        has_carried_metadata = any(
            isinstance(carried.get(key), Mapping) and bool(carried[key])
            for key in ("custom_ports_by_scope", "edge_endpoint_overrides_by_scope")
        )
        if not scopes and not has_carried_metadata:
            return
        stage = "target_cas_save"
        store.save(
            updated.definition_id,
            updated.revision,
            expected_layout_revision=0,
            layout=carried,
            valid_nodes_by_scope=new_nodes_by_scope,
            valid_edges_by_scope=new_edges_by_scope,
            edge_display_endpoints_by_scope=new_display_endpoints,
        )
    except Exception as error:
        _LOGGER.warning(
            "workflow layout carry-forward did not complete "
            "(source_revision=%s target_revision=%s stage=%s error=%s)",
            original.revision,
            updated.revision,
            stage,
            type(error).__name__,
        )


def _get_definition_layout(
    repository: WorkflowDefinitionRepository,
    definition_id: str,
    definition_revision: int,
    layout_revision: int | None,
    *,
    enable_d6: bool,
) -> DefinitionLayoutRevision:
    revision, graph = _project_definition_graph(
        repository, definition_id, definition_revision, enable_d6=enable_d6
    )
    valid_nodes_by_scope = _layout_nodes_by_scope(graph)
    edge_display_endpoints = _layout_edge_display_endpoints_by_scope(graph)
    return _layout_store(repository).get(
        revision.definition_id,
        revision.revision,
        layout_revision=layout_revision,
        valid_nodes_by_scope=valid_nodes_by_scope,
        valid_edges_by_scope=_layout_edges_by_scope(
            graph, valid_nodes_by_scope, edge_display_endpoints
        ),
        edge_display_endpoints_by_scope=edge_display_endpoints,
    )


def _list_definition_layouts(
    repository: WorkflowDefinitionRepository,
    definition_id: str,
    definition_revision: int,
    limit: int,
    cursor: int | None,
    *,
    enable_d6: bool,
) -> DefinitionLayoutPage:
    revision, graph = _project_definition_graph(
        repository, definition_id, definition_revision, enable_d6=enable_d6
    )
    valid_nodes_by_scope = _layout_nodes_by_scope(graph)
    edge_display_endpoints = _layout_edge_display_endpoints_by_scope(graph)
    return _layout_store(repository).list_history(
        revision.definition_id,
        revision.revision,
        limit=limit,
        cursor=cursor,
        valid_nodes_by_scope=valid_nodes_by_scope,
        valid_edges_by_scope=_layout_edges_by_scope(
            graph, valid_nodes_by_scope, edge_display_endpoints
        ),
        edge_display_endpoints_by_scope=edge_display_endpoints,
    )


def _save_definition_layout(
    repository: WorkflowDefinitionRepository,
    definition_id: str,
    definition_revision: int,
    expected_layout_revision: int,
    layout: object,
    *,
    enable_d6: bool,
) -> DefinitionLayoutRevision:
    revision, graph = _project_definition_graph(
        repository, definition_id, definition_revision, enable_d6=enable_d6
    )
    valid_nodes_by_scope = _layout_nodes_by_scope(graph)
    edge_display_endpoints = _layout_edge_display_endpoints_by_scope(graph)
    with repository.latest_revision_write_guard(revision.definition_id, revision.revision):
        return _layout_store(repository).save(
            revision.definition_id,
            revision.revision,
            expected_layout_revision=expected_layout_revision,
            layout=layout,
            valid_nodes_by_scope=valid_nodes_by_scope,
            valid_edges_by_scope=_layout_edges_by_scope(
                graph, valid_nodes_by_scope, edge_display_endpoints
            ),
            edge_display_endpoints_by_scope=edge_display_endpoints,
        )


def _layout_store(repository: WorkflowDefinitionRepository) -> WorkflowDefinitionLayoutStore:
    state_root = getattr(repository, "_state_root", None)
    if not isinstance(state_root, os.PathLike):
        raise DefinitionRepositoryUnavailable("workflow definition layout storage is unavailable")
    return WorkflowDefinitionLayoutStore(Path(cast(os.PathLike[str], state_root)))


def _layout_nodes_by_scope(graph: Mapping[str, Any]) -> dict[str, set[str]]:
    raw_scopes = graph.get("scopes")
    raw_nodes = graph.get("nodes")
    if not isinstance(raw_scopes, list) or not isinstance(raw_nodes, list):
        raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
    scopes: dict[str, Mapping[str, Any]] = {}
    for scope in raw_scopes:
        if not isinstance(scope, Mapping):
            raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
        pointer = scope.get("scope_pointer")
        if not isinstance(pointer, str) or not pointer or pointer in scopes:
            raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
        if (
            scope.get("entry_node") != f"@scope:{pointer}:entry"
            or scope.get("exit_node") != f"@scope:{pointer}:exit"
        ):
            raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
        scopes[pointer] = scope

    direct_nodes: dict[str, set[str]] = {pointer: set() for pointer in scopes}
    node_values: dict[str, Mapping[str, Any]] = {}
    for node in raw_nodes:
        if not isinstance(node, Mapping):
            raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
        pointer = node.get("node_id")
        scope_pointer = node.get("parent_scope")
        if (
            not isinstance(pointer, str)
            or not pointer
            or not isinstance(scope_pointer, str)
            or scope_pointer not in scopes
            or pointer in node_values
        ):
            raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
        direct_nodes[scope_pointer].add(pointer)
        node_values[pointer] = node

    loop_children: dict[tuple[str, str], str] = {}
    for pointer, scope in scopes.items():
        parent_scope = scope.get("parent_scope")
        owner_node = scope.get("owner_node")
        if parent_scope is None and owner_node is None:
            continue
        if (
            not isinstance(parent_scope, str)
            or parent_scope not in scopes
            or not isinstance(owner_node, str)
            or owner_node not in direct_nodes[parent_scope]
        ):
            raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
        owner = node_values[owner_node]
        if _layout_loop_mode(owner):
            key = (parent_scope, owner_node)
            if key in loop_children:
                raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable")
            loop_children[key] = pointer

    def add_loop_descendants(scope_pointer: str) -> set[str]:
        visible = set(direct_nodes[scope_pointer])
        for node_pointer in direct_nodes[scope_pointer]:
            child_scope = loop_children.get((scope_pointer, node_pointer))
            if child_scope is None:
                continue
            visible.update(
                {
                    f"@loop:{node_pointer}:start",
                    f"@loop:{node_pointer}:end",
                }
            )
            visible.update(add_loop_descendants(child_scope))
        return visible

    result: dict[str, set[str]] = {}
    for scope_pointer, scope in scopes.items():
        visible = add_loop_descendants(scope_pointer)
        if direct_nodes[scope_pointer]:
            visible.add(cast(str, scope["entry_node"]))
            visible.add(cast(str, scope["exit_node"]))
        result[scope_pointer] = visible
    return result


def _layout_edges_by_scope(
    graph: Mapping[str, Any],
    valid_nodes_by_scope: Mapping[str, set[str]],
    edge_display_endpoints_by_scope: Mapping[str, Mapping[str, tuple[tuple[str, str], ...]]]
    | None = None,
) -> dict[str, set[str]]:
    display_endpoints = edge_display_endpoints_by_scope or _layout_edge_display_endpoints_by_scope(
        graph
    )
    return {
        scope_pointer: set(display_endpoints.get(scope_pointer, {}))
        for scope_pointer in valid_nodes_by_scope
    }


def _layout_edge_display_endpoints_by_scope(
    graph: Mapping[str, Any],
) -> dict[str, dict[str, tuple[tuple[str, str], ...]]]:
    try:
        return definition_layout_edge_display_endpoints_by_scope(graph)
    except (TypeError, ValueError):
        raise DefinitionRepositoryUnavailable("workflow definition graph is unavailable") from None


def _layout_loop_mode(node: Mapping[str, Any]) -> bool:
    if node.get("operation") == "for":
        return True
    attributes = node.get("attributes")
    if not isinstance(attributes, Mapping):
        return False
    metadata = attributes.get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    loop = metadata.get("codexbridge-loop")
    return isinstance(loop, Mapping) and loop.get("mode") in {
        "for",
        "while",
        "repeat-until",
    }


def _layout_revision_json(revision: DefinitionLayoutRevision) -> dict[str, Any]:
    return {
        "definition_id": revision.definition_id,
        "definition_revision": revision.definition_revision,
        "layout_revision": revision.layout_revision,
        "created_at": revision.created_at,
        "schema_version": revision.schema_version,
        "layout": revision.layout,
    }


def _definition_revision_for_etag(
    repository: WorkflowDefinitionRepository,
    definition_id: str,
    etag: str,
    *,
    enable_d6: bool,
) -> int | None:
    method = repository.revision_for_etag
    if enable_d6 and _supports_d6(repository):
        return method(definition_id, etag, allow_d6_calls=True)  # type: ignore[call-arg]
    return method(definition_id, etag)


def _source_contains_d6_call(source_yaml: str) -> bool:
    try:
        from .interpreter import parse_workflow_text
        from .task_tree import definition_has_d6_runtime_call

        return definition_has_d6_runtime_call(parse_workflow_text(source_yaml))
    except Exception:
        return False


def _revision_contains_d6_call(revision: DefinitionRevision) -> bool:
    from .task_tree import definition_has_d6_runtime_call

    return definition_has_d6_runtime_call(revision.definition)


def _mutation_fields(
    payload: dict[str, Any], *, allow_contract: bool = False
) -> tuple[str, str, int, object]:
    required = {"mutation_request_id", "source_yaml", "max_live_codex_jobs"}
    allowed = required | ({"contract"} if allow_contract else set())
    if not required <= set(payload) or set(payload) - allowed:
        raise DefinitionInvalid("workflow definition fields are invalid")
    mutation_request_id = payload.get("mutation_request_id")
    if not isinstance(mutation_request_id, str):
        raise DefinitionInvalid("mutation request ID is invalid")
    source_yaml, profile = _source_fields(
        payload.get("source_yaml"), payload.get("max_live_codex_jobs")
    )
    contract = payload["contract"] if "contract" in payload else CONTRACT_MISSING
    return mutation_request_id, source_yaml, profile, contract


def _source_fields(source_yaml: object, profile: object) -> tuple[str, int]:
    if not isinstance(source_yaml, str) or type(profile) is not int or not 1 <= profile <= 10:
        raise DefinitionInvalid("workflow definition fields are invalid")
    try:
        source_size = len(source_yaml.encode("utf-8", errors="strict"))
    except UnicodeEncodeError:
        raise DefinitionInvalid("workflow source YAML is invalid") from None
    if source_size > _MAX_SOURCE_YAML_BYTES:
        raise _PayloadTooLarge
    return source_yaml, profile


def _strict_query(request: Request, allowed: set[str]) -> dict[str, str]:
    items = request.query_params.multi_items()
    keys = [key for key, _ in items]
    if any(key not in allowed for key in keys) or len(keys) != len(set(keys)):
        raise DefinitionInvalid("workflow definition query is invalid")
    return dict(items)


def _parse_positive_query_integer(value: str, *, maximum: int | None = None) -> int:
    if not value or len(value) > 19 or not value.isascii() or not value.isdecimal():
        raise DefinitionInvalid("workflow definition integer is invalid")
    parsed = int(value)
    if parsed < 1 or (maximum is not None and parsed > maximum):
        raise DefinitionInvalid("workflow definition integer is invalid")
    if str(parsed) != value:
        raise DefinitionInvalid("workflow definition integer is invalid")
    return parsed


def _parse_optional_boolean(value: str) -> bool:
    if value == "true":
        return True
    if value == "false":
        return False
    raise DefinitionInvalid("workflow definition list filter is invalid")


def _parse_path_revision(value: str) -> int:
    return _parse_positive_query_integer(value)


def _parse_nonnegative_path_revision(value: str) -> int:
    if not value or len(value) > 19 or not value.isascii() or not value.isdecimal():
        raise DefinitionInvalid("workflow definition layout revision is invalid")
    parsed = int(value)
    if str(parsed) != value:
        raise DefinitionInvalid("workflow definition layout revision is invalid")
    return parsed


def _summary_json(summary: DefinitionSummary, *, include_contract: bool = False) -> dict[str, Any]:
    result = {
        "definition_id": summary.definition_id,
        "latest_revision": summary.latest_revision,
        "document_name": summary.document_name,
        "source_sha256": summary.source_sha256,
        "canonical_sha256": summary.canonical_sha256,
        "max_live_codex_jobs": summary.max_live_codex_jobs,
        "created_at": summary.created_at,
        "updated_at": summary.updated_at,
        "etag": summary.etag,
    }
    if summary.metadata_version > 0 or summary.project_id is not None or summary.title is not None:
        result.update(
            {
                "project_id": summary.project_id,
                "title": summary.title,
                "metadata_version": summary.metadata_version,
                "metadata_updated_at": summary.metadata_updated_at,
            }
        )
    if include_contract and summary.contract_version is not None:
        result.update(
            {
                "contract_version": summary.contract_version,
                "contract_sha256": summary.contract_sha256,
                "binding_digest": summary.binding_digest,
            }
        )
    return result


def _strict_summary_json(summary: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(summary)
    if not (
        result.get("metadata_version", 0) > 0
        or result.get("project_id") is not None
        or result.get("title") is not None
    ):
        for key in ("project_id", "title", "metadata_version", "metadata_updated_at"):
            result.pop(key, None)
    return result


def _project_json(project: WorkflowProjectConfig, *, include_paths: bool) -> dict[str, Any]:
    return {
        "id": project.id,
        "name": project.name,
        "workspaces": [
            {
                "id": workspace.id,
                "name": workspace.name,
                **({"path": workspace.path} if include_paths else {}),
            }
            for workspace in project.workspaces
        ],
    }


def _resolve_project_workspace(
    projects: Sequence[WorkflowProjectConfig], project_id: str, workspace_id: str
) -> str:
    for project in projects:
        if project.id != project_id:
            continue
        for workspace in project.workspaces:
            if workspace.id == workspace_id:
                return workspace.path
    raise WorkflowRequestError("project workspace was not found")


def _normalized_workspace_path(value: str) -> str:
    if ntpath.isabs(value):
        return ntpath.normcase(ntpath.normpath(value))
    return os.path.normcase(os.path.normpath(value))


def _metadata_json(metadata: Any) -> dict[str, Any]:
    return {
        "definition_id": metadata.definition_id,
        "project_id": metadata.project_id,
        "title": metadata.title,
        "version": metadata.version,
        "updated_at": metadata.updated_at,
    }


def _flow_direction_json(direction: Any) -> dict[str, Any]:
    return {
        "definition_id": direction.definition_id,
        "flow_direction": direction.flow_direction,
        "version": direction.version,
        "updated_at": direction.updated_at,
    }


def _revision_metadata(
    revision: DefinitionRevision, *, include_contract: bool = False
) -> dict[str, Any]:
    result = {
        "definition_id": revision.definition_id,
        "revision": revision.revision,
        "source_sha256": revision.source_sha256,
        "canonical_sha256": revision.canonical_sha256,
        "max_live_codex_jobs": revision.max_live_codex_jobs,
        "created_at": revision.created_at,
        "etag": revision.etag,
    }
    if include_contract and _has_contract(revision):
        result.update(_contract_metadata(revision))
    return result


def _revision_detail_json(
    revision: DefinitionRevision, *, include_contract: bool = False
) -> dict[str, Any]:
    document = revision.definition.get("document")
    document_name = document.get("name") if isinstance(document, dict) else None
    result = {
        **_revision_metadata(revision, include_contract=include_contract),
        "document_name": document_name,
        "source_yaml": revision.source_yaml,
    }
    if include_contract and _has_contract(revision):
        result["contract"] = revision.contract
    return result


def _contract_metadata(revision: DefinitionRevision) -> dict[str, Any]:
    return {
        "contract_version": revision.contract_version,
        "contract_sha256": revision.contract_sha256,
        "binding_digest": revision.binding_digest,
    }


def _has_contract(revision: DefinitionRevision) -> bool:
    return revision.contract_version is not None


def _supports_contracts(repository: WorkflowDefinitionRepository) -> bool:
    return bool(getattr(repository, "supports_contracts", False))


def _bounded_json_response(
    payload: dict[str, Any], *, status_code: int = 200, etag: str | None = None
) -> JSONResponse:
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return _internal_error()
    if len(encoded) > _MAX_HTTP_RESPONSE_BYTES:
        return _payload_too_large(response=True)
    headers = {"ETag": etag} if etag is not None else None
    return JSONResponse(payload, status_code=status_code, headers=headers)


def _definition_error(error: DefinitionError) -> JSONResponse:
    if isinstance(error, DefinitionFlowDirectionConflict):
        return JSONResponse({"error": "flow_direction_conflict"}, status_code=409)
    if isinstance(error, WorkflowContractInvalid):
        return JSONResponse({"error": "workflow_contract_invalid"}, status_code=400)
    if isinstance(error, WorkflowContractRequired):
        return JSONResponse({"error": "workflow_contract_required"}, status_code=400)
    if isinstance(error, WorkflowContractUnavailable):
        return JSONResponse({"error": "workflow_contract_unavailable"}, status_code=503)
    if isinstance(error, DefinitionInvalid):
        return JSONResponse({"error": "invalid"}, status_code=400)
    if isinstance(error, DefinitionNotFound):
        return JSONResponse({"error": "not_found"}, status_code=404)
    if isinstance(error, DefinitionLayoutConflict):
        return JSONResponse({"error": "layout_conflict"}, status_code=409)
    if isinstance(error, DefinitionRevisionNotLatest):
        return JSONResponse({"error": "definition_revision_not_latest"}, status_code=409)
    if isinstance(error, DefinitionMetadataConflict):
        return JSONResponse({"error": "metadata_conflict"}, status_code=409)
    if isinstance(error, DefinitionMutationConflict):
        return JSONResponse({"error": "mutation_conflict"}, status_code=409)
    if isinstance(error, DefinitionPreconditionFailed):
        return JSONResponse({"error": "precondition_failed"}, status_code=412)
    if isinstance(error, DefinitionRepositoryUnavailable):
        return JSONResponse({"error": "repository_unavailable"}, status_code=503)
    return _internal_error()


def _invalid_error() -> JSONResponse:
    return JSONResponse({"error": "invalid"}, status_code=400)


def _payload_too_large(*, response: bool = False) -> JSONResponse:
    return JSONResponse(
        {"error": "response_too_large" if response else "payload_too_large"},
        status_code=413,
    )


def _internal_error() -> JSONResponse:
    return JSONResponse({"error": "internal"}, status_code=500)


class _PayloadTooLarge(Exception):
    pass
