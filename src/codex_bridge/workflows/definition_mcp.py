from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from typing import Any, cast

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from ..config import BridgeConfig
from ..native_tasks import NativeTaskError
from .definition_api import (
    _create_definition_revision,
    _get_definition_revision,
    _list_definition_page,
    _metadata_json,
    _project_definition_graph,
    _project_json,
    _revision_detail_json,
    _revision_metadata,
    _summary_json,
    _update_definition_revision,
    _validate_definition_revision,
)
from .definition_contract import CONTRACT_MISSING
from .definitions import (
    DefinitionError,
    DefinitionInvalid,
    DefinitionMetadataConflict,
    DefinitionMutationConflict,
    DefinitionNotFound,
    DefinitionPreconditionFailed,
    DefinitionRepositoryUnavailable,
    WorkflowContractInvalid,
    WorkflowContractRequired,
    WorkflowContractUnavailable,
    WorkflowDefinitionRepository,
)

_MAX_DEFINITION_RESPONSE_BYTES = 256 * 1024
_CONTRACT_ARGUMENT_FIELD: Any = Field(default_factory=lambda: CONTRACT_MISSING)


def register_workflow_definition_tools(
    mcp: MCPServer,
    config: BridgeConfig,
    runtime_lookup: Callable[[], object | None],
) -> None:
    """Register definition tools only for their configured MCP permissions."""

    def repository_for_request(
        permission: str,
    ) -> tuple[WorkflowDefinitionRepository | None, dict[str, str] | None]:
        if permission not in config.workflow_mcp_permissions:
            return None, {"error": "workflow_permission_denied"}
        try:
            runtime = runtime_lookup()
            repository = getattr(runtime, "workflow_definitions", None)
        except Exception:
            repository = None
        if repository is None:
            return None, {"error": "workflow_definition_service_unavailable"}
        return cast(WorkflowDefinitionRepository, repository), None

    if "read" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_projects_list(ctx: Context) -> dict[str, Any]:
            """List configured Workflow projects and named workspace IDs."""
            _, permission_error = repository_for_request("read")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, set()):
                return {"error": "workflow_definition_invalid"}
            return _bounded_definition_response(
                {
                    "projects": [
                        _project_json(project, include_paths=False) for project in config.projects
                    ]
                }
            )

        @mcp.tool()
        async def workflow_definitions_list(
            ctx: Context,
            limit: int = 50,
            cursor: str | None = None,
            project_id: str | None = None,
            unassigned: bool = False,
        ) -> dict[str, Any]:
            """List bounded metadata for saved Workflow definitions."""
            repository, permission_error = repository_for_request("read")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, {"limit", "cursor", "project_id", "unassigned"}):
                return {"error": "workflow_definition_invalid"}
            if type(limit) is not int or not 1 <= limit <= 100:
                return {"error": "invalid_limit"}
            if cursor is not None and not isinstance(cursor, str):
                return {"error": "invalid_cursor"}
            if (
                project_id is not None
                and (not isinstance(project_id, str) or not project_id or unassigned)
            ) or type(unassigned) is not bool:
                return {"error": "invalid_project_filter"}
            assert repository is not None
            try:
                enable_d6 = (
                    config.workflow_strict_child_workflows_enabled
                    and config.workflow_strict_runtime_enabled
                )
                page = await asyncio.to_thread(
                    _list_definition_page,
                    repository,
                    limit,
                    cursor,
                    enable_d6=enable_d6,
                    project_id=project_id,
                    unassigned=unassigned,
                    known_project_ids=tuple(project.id for project in config.projects),
                )
                return _bounded_definition_response(
                    {
                        "definitions": [
                            _summary_json(item, include_contract=True) for item in page.items
                        ],
                        "limit": limit,
                        "next_cursor": page.next_cursor,
                    }
                )
            except DefinitionError as definition_error:
                return _definition_error(definition_error)
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_definition_metadata_get(
            ctx: Context, definition_id: str
        ) -> dict[str, Any]:
            """Read editable project and title metadata for one saved definition."""
            repository, permission_error = repository_for_request("read")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, {"definition_id"}):
                return {"error": "workflow_definition_invalid"}
            if not isinstance(definition_id, str):
                return {"error": "invalid_definition_id"}
            assert repository is not None
            try:
                metadata = await asyncio.to_thread(repository.get_metadata, definition_id)
                return _bounded_definition_response(_metadata_json(metadata))
            except DefinitionError as error:
                return _definition_error(error)
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_definition_get(
            ctx: Context, definition_id: str, revision: int | None = None
        ) -> dict[str, Any]:
            """Read one immutable Workflow definition revision, including source YAML."""
            repository, permission_error = repository_for_request("read")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, {"definition_id", "revision"}):
                return {"error": "workflow_definition_invalid"}
            if not isinstance(definition_id, str):
                return {"error": "invalid_definition_id"}
            if revision is not None and (type(revision) is not int or revision < 1):
                return {"error": "invalid_revision"}
            assert repository is not None
            try:
                enable_d6 = (
                    config.workflow_strict_child_workflows_enabled
                    and config.workflow_strict_runtime_enabled
                )
                saved = await asyncio.to_thread(
                    _get_definition_revision,
                    repository,
                    definition_id,
                    revision,
                    enable_d6=enable_d6,
                )
                return _bounded_definition_response(
                    _revision_detail_json(saved, include_contract=True)
                )
            except DefinitionError as definition_error:
                return _definition_error(definition_error)
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_graph_get(
            ctx: Context, definition_id: str, revision: int | None = None
        ) -> dict[str, Any]:
            """Project a saved Workflow definition into a static graph without executing it."""
            repository, permission_error = repository_for_request("read")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, {"definition_id", "revision"}):
                return {"error": "workflow_definition_invalid"}
            if not isinstance(definition_id, str):
                return {"error": "invalid_definition_id"}
            if revision is not None and (type(revision) is not int or revision < 1):
                return {"error": "invalid_revision"}
            assert repository is not None
            try:
                enable_d6 = (
                    config.workflow_strict_child_workflows_enabled
                    and config.workflow_strict_runtime_enabled
                )
                saved, graph = await asyncio.to_thread(
                    _project_definition_graph,
                    repository,
                    definition_id,
                    revision,
                    enable_d6=enable_d6,
                )
                response = {
                    "definition_id": saved.definition_id,
                    "revision": saved.revision,
                    "etag": saved.etag,
                    "graph": graph,
                }
                if saved.contract_version is not None:
                    response.update(
                        {
                            key: value
                            for key, value in _revision_metadata(
                                saved, include_contract=True
                            ).items()
                            if key in {"contract_version", "contract_sha256", "binding_digest"}
                        }
                    )
                return _bounded_definition_response(response)
            except DefinitionError as definition_error:
                return _definition_error(definition_error)
            except Exception:
                return {"error": "internal_error"}

    if "write" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_definition_metadata_update(
            ctx: Context,
            definition_id: str,
            project_id: str | None,
            title: str | None,
            expected_version: int,
        ) -> dict[str, Any]:
            """Compare-and-swap editable project and title metadata."""
            repository, permission_error = repository_for_request("write")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(
                ctx, {"definition_id", "project_id", "title", "expected_version"}
            ):
                return {"error": "workflow_definition_invalid"}
            if (
                not isinstance(definition_id, str)
                or (project_id is not None and not isinstance(project_id, str))
                or (title is not None and not isinstance(title, str))
                or type(expected_version) is not int
                or expected_version < 0
            ):
                return {"error": "invalid_workflow_definition_metadata"}
            assert repository is not None
            try:
                metadata = await asyncio.to_thread(
                    repository.update_metadata,
                    definition_id,
                    project_id=project_id,
                    title=title,
                    expected_version=expected_version,
                )
                return _bounded_definition_response(_metadata_json(metadata))
            except DefinitionError as error:
                return _definition_error(error)
            except ValueError:
                return {"error": "invalid_workflow_definition_metadata"}
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_definition_validate(
            ctx: Context,
            source_yaml: str,
            max_live_codex_jobs: int = 1,
            contract: dict[str, Any] | None = _CONTRACT_ARGUMENT_FIELD,
        ) -> dict[str, Any]:
            """Validate source YAML and return safe metadata without saving or executing it."""
            repository, permission_error = repository_for_request("write")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, {"source_yaml", "max_live_codex_jobs", "contract"}):
                return {"error": "workflow_definition_invalid"}
            if not isinstance(source_yaml, str):
                return {"error": "invalid_workflow_definition"}
            if type(max_live_codex_jobs) is not int or max_live_codex_jobs not in {1, 2, 3}:
                return {"error": "invalid_workflow_definition"}
            assert repository is not None
            try:
                enable_d6 = (
                    config.workflow_strict_child_workflows_enabled
                    and config.workflow_strict_runtime_enabled
                )
                validation = await asyncio.to_thread(
                    _validate_definition_revision,
                    repository,
                    source_yaml,
                    max_live_codex_jobs,
                    contract=contract,
                    enable_d6=enable_d6,
                )
                result = {
                    "valid": True,
                    "source_sha256": validation.source_sha256,
                    "canonical_sha256": validation.canonical_sha256,
                    "max_live_codex_jobs": validation.max_live_codex_jobs,
                }
                if validation.contract_version is not None:
                    result["contract_version"] = validation.contract_version
                    result["contract_sha256"] = validation.contract_sha256
                return _bounded_definition_response(result)
            except DefinitionError as definition_error:
                return _definition_error(definition_error)
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_definition_validate_start(
            ctx: Context,
            source_yaml: str,
            max_live_codex_jobs: int = 1,
            contract: dict[str, Any] | None = _CONTRACT_ARGUMENT_FIELD,
        ) -> dict[str, Any]:
            """Start an asynchronous machine validation without creating an App Server turn."""
            repository, permission_error = repository_for_request("write")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(ctx, {"source_yaml", "max_live_codex_jobs", "contract"}):
                return {"error": "workflow_definition_invalid"}
            if not isinstance(source_yaml, str):
                return {"error": "invalid_workflow_definition"}
            if type(max_live_codex_jobs) is not int or max_live_codex_jobs not in {1, 2, 3}:
                return {"error": "invalid_workflow_definition"}
            assert repository is not None
            try:
                runtime = runtime_lookup()
                registry = getattr(runtime, "native_task_registry", None)
            except Exception:
                registry = None
            if registry is None:
                return {"error": "workflow_service_unavailable"}
            submit = getattr(registry, "submit", None)
            if not callable(submit):
                return {"error": "workflow_service_unavailable"}
            enable_d6 = (
                config.workflow_strict_child_workflows_enabled
                and config.workflow_strict_runtime_enabled
            )

            async def validate() -> dict[str, Any]:
                try:
                    validation = await asyncio.to_thread(
                        _validate_definition_revision,
                        repository,
                        source_yaml,
                        max_live_codex_jobs,
                        contract=contract,
                        enable_d6=enable_d6,
                    )
                except DefinitionInvalid as error:
                    return {
                        "valid": False,
                        "validation_error": _definition_error(error)["error"],
                    }
                except DefinitionError as error:
                    raise NativeTaskError(_definition_error(error)["error"]) from None
                result: dict[str, Any] = {
                    "valid": True,
                    "source_sha256": validation.source_sha256,
                    "canonical_sha256": validation.canonical_sha256,
                    "max_live_codex_jobs": validation.max_live_codex_jobs,
                }
                if validation.contract_version is not None:
                    result["contract_version"] = validation.contract_version
                    result["contract_sha256"] = validation.contract_sha256
                return result

            try:
                accepted = await submit("workflow_definition_validation", validate)
                return _bounded_definition_response(accepted)
            except (RuntimeError, ValueError):
                return {"error": "workflow_service_unavailable"}
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_definition_create(
            ctx: Context,
            mutation_request_id: str,
            source_yaml: str,
            max_live_codex_jobs: int = 1,
            contract: dict[str, Any] | None = _CONTRACT_ARGUMENT_FIELD,
        ) -> dict[str, Any]:
            """Save a new immutable Workflow definition revision."""
            repository, permission_error = repository_for_request("write")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(
                ctx, {"mutation_request_id", "source_yaml", "max_live_codex_jobs", "contract"}
            ):
                return {"error": "workflow_definition_invalid"}
            if (
                not isinstance(mutation_request_id, str)
                or not isinstance(source_yaml, str)
                or type(max_live_codex_jobs) is not int
                or max_live_codex_jobs not in {1, 2, 3}
            ):
                return {"error": "invalid_workflow_definition"}
            assert repository is not None
            try:
                enable_d6 = (
                    config.workflow_strict_child_workflows_enabled
                    and config.workflow_strict_runtime_enabled
                )
                saved = await asyncio.to_thread(
                    _create_definition_revision,
                    repository,
                    mutation_request_id=mutation_request_id,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                    contract=contract,
                    enable_d6=enable_d6,
                )
                return _bounded_definition_response(
                    _revision_metadata(saved, include_contract=True)
                )
            except DefinitionError as definition_error:
                return _definition_error(definition_error)
            except Exception:
                return {"error": "internal_error"}

        @mcp.tool()
        async def workflow_definition_update(
            ctx: Context,
            definition_id: str,
            expected_revision: int,
            mutation_request_id: str,
            source_yaml: str,
            max_live_codex_jobs: int = 1,
            contract: dict[str, Any] | None = _CONTRACT_ARGUMENT_FIELD,
        ) -> dict[str, Any]:
            """Compare-and-swap a saved Workflow definition to a new revision."""
            repository, permission_error = repository_for_request("write")
            if permission_error is not None:
                return permission_error
            if _has_unexpected_arguments(
                ctx,
                {
                    "definition_id",
                    "expected_revision",
                    "mutation_request_id",
                    "source_yaml",
                    "max_live_codex_jobs",
                    "contract",
                },
            ):
                return {"error": "workflow_definition_invalid"}
            if (
                not isinstance(definition_id, str)
                or type(expected_revision) is not int
                or expected_revision < 1
                or not isinstance(mutation_request_id, str)
                or not isinstance(source_yaml, str)
                or type(max_live_codex_jobs) is not int
                or max_live_codex_jobs not in {1, 2, 3}
            ):
                return {"error": "invalid_workflow_definition"}
            assert repository is not None
            try:
                enable_d6 = (
                    config.workflow_strict_child_workflows_enabled
                    and config.workflow_strict_runtime_enabled
                )
                original = await asyncio.to_thread(
                    _get_definition_revision,
                    repository,
                    definition_id,
                    expected_revision,
                    enable_d6=enable_d6,
                )
                saved = await asyncio.to_thread(
                    _update_definition_revision,
                    repository,
                    definition_id=definition_id,
                    expected_revision=expected_revision,
                    original=original,
                    mutation_request_id=mutation_request_id,
                    source_yaml=source_yaml,
                    max_live_codex_jobs=max_live_codex_jobs,
                    contract=contract,
                    enable_d6=enable_d6,
                )
                return _bounded_definition_response(
                    _revision_metadata(saved, include_contract=True)
                )
            except DefinitionError as definition_error:
                return _definition_error(definition_error)
            except Exception:
                return {"error": "internal_error"}


def _definition_error(error: DefinitionError) -> dict[str, str]:
    if isinstance(error, DefinitionMetadataConflict):
        return {"error": "metadata_conflict"}
    if isinstance(error, WorkflowContractInvalid):
        return {"error": "workflow_contract_invalid"}
    if isinstance(error, WorkflowContractRequired):
        return {"error": "workflow_contract_required"}
    if isinstance(error, WorkflowContractUnavailable):
        return {"error": "workflow_contract_unavailable"}
    if isinstance(error, DefinitionInvalid):
        return {"error": "workflow_definition_invalid"}
    if isinstance(error, DefinitionNotFound):
        return {"error": "workflow_definition_not_found"}
    if isinstance(error, DefinitionMutationConflict):
        return {"error": "workflow_definition_mutation_conflict"}
    if isinstance(error, DefinitionPreconditionFailed):
        return {"error": "workflow_definition_precondition_failed"}
    if isinstance(error, DefinitionRepositoryUnavailable):
        return {"error": "workflow_definition_service_unavailable"}
    return {"error": "internal_error"}


def _has_unexpected_arguments(ctx: Context, allowed: set[str]) -> bool:
    try:
        params = ctx.request_context.params
    except Exception:
        return False
    if not isinstance(params, Mapping):
        return False
    arguments = params.get("arguments")
    if not isinstance(arguments, Mapping):
        return False
    return any(not isinstance(key, str) or key not in allowed for key in arguments)


def _bounded_definition_response(response: dict[str, Any]) -> dict[str, Any]:
    try:
        encoded = json.dumps(
            response,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return {"error": "internal_error"}
    if len(encoded) > _MAX_DEFINITION_RESPONSE_BYTES:
        return {"error": "response_too_large"}
    return response
