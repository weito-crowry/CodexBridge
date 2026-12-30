"""Expose selected debug values only under the existing Workflow permissions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer

from ..config import BridgeConfig
from .debug_api import WRITE_OPERATIONS
from .mcp import _bounded_response


def register_debug_tools(
    mcp: MCPServer, config: BridgeConfig, runtime_lookup: Callable[[], object | None]
) -> None:
    async def request(operation: str, **payload: Any) -> dict[str, Any]:
        permission = (
            "execute"
            if operation == "start"
            else "write"
            if operation in WRITE_OPERATIONS
            else "read"
        )
        if permission not in config.workflow_mcp_permissions:
            return {"error": "workflow_permission_denied"}
        try:
            service = getattr(runtime_lookup(), "workflow_service", None)
            if service is None:
                return {"error": "workflow_service_unavailable"}
            return _bounded_response(await service.workflow_debug(operation, payload))
        except Exception:
            return {"error": "debug_unavailable"}

    if "read" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_invocations_list(
            workflow_id: str,
            run_id: str,
            execution_id: str | None = None,
            node_pointer: str | None = None,
            iteration_vector: list[int] | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> dict[str, Any]:
            """List PRE identities for an exact saved run or child, without payloads."""
            return await request(
                "invocations",
                workflow_id=workflow_id,
                run_id=run_id,
                execution_id=execution_id,
                node_pointer=node_pointer,
                iteration_vector=iteration_vector,
                limit=limit,
                offset=offset,
            )

        @mcp.tool()
        async def workflow_invocation_get(
            workflow_id: str,
            run_id: str,
            invocation: dict[str, Any],
            execution_id: str | None = None,
            include_variables: bool = False,
            address_only: bool = False,
        ) -> dict[str, Any]:
            """Read effective I/O of one identity from workflow_invocations_list."""
            return await request(
                "inspect",
                workflow_id=workflow_id,
                run_id=run_id,
                execution_id=execution_id,
                invocation=invocation,
                include_variables=include_variables,
                address_only=address_only,
            )

        @mcp.tool()
        async def workflow_execution_preview(
            workflow_id: str,
            run_id: str,
            profile_id: str,
            profile_revision: int,
            mode: str,
            invocation: dict[str, Any],
            execution_id: str | None = None,
            explicit_inputs: list[dict[str, Any]] | None = None,
        ) -> dict[str, Any]:
            """Preview one exact debug execution range without starting a worker."""
            return await request(
                "preview",
                workflow_id=workflow_id,
                run_id=run_id,
                profile_id=profile_id,
                profile_revision=profile_revision,
                mode=mode,
                invocation=invocation,
                execution_id=execution_id,
                explicit_inputs=explicit_inputs,
            )

        @mcp.tool()
        async def workflow_agent_saved_text_reparse(
            workflow_id: str,
            run_id: str,
            invocation: dict[str, Any],
            execution_id: str | None = None,
        ) -> dict[str, Any]:
            """Reparse the exact saved Agent result against its stored contract."""
            return await request(
                "reparse",
                workflow_id=workflow_id,
                run_id=run_id,
                execution_id=execution_id,
                invocation=invocation,
            )

        @mcp.tool()
        async def workflow_debug_profiles_list(
            definition_id: str,
            profile_id: str | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> dict[str, Any]:
            """Page immutable debug profile revisions without values."""
            return await request(
                "profiles",
                definition_id=definition_id,
                profile_id=profile_id,
                limit=limit,
                offset=offset,
            )

        @mcp.tool()
        async def workflow_debug_profile_get(
            definition_id: str,
            profile_id: str,
            revision: int | None = None,
        ) -> dict[str, Any]:
            """Read a saved profile, including fixture values and provenance."""
            return await request(
                "profile", definition_id=definition_id, profile_id=profile_id, revision=revision
            )

        @mcp.tool()
        async def workflow_debug_profile_metadata(
            definition_id: str,
            profile_id: str,
            revision: int | None = None,
            offset: int = 0,
            pin_keys: list[str] | None = None,
        ) -> dict[str, Any]:
            """Read revision metadata and page pin keys, or look up two keys without values."""
            return await request(
                "profile_metadata",
                definition_id=definition_id,
                profile_id=profile_id,
                revision=revision,
                offset=offset,
                pin_keys=pin_keys,
            )

    if "write" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_debug_profile_save(
            definition_id: str,
            definition_revision: int,
            profile_id: str,
            expected_revision: int,
            mutation_id: str,
            change: dict[str, Any],
        ) -> dict[str, Any]:
            """Append a pin/import/edit/remove/migrate change. Use expected_revision 0 to create."""
            return await request(
                "save",
                definition_id=definition_id,
                definition_revision=definition_revision,
                profile_id=profile_id,
                expected_revision=expected_revision,
                mutation_id=mutation_id,
                change=change,
            )

    if "execute" in config.workflow_mcp_permissions:

        @mcp.tool()
        async def workflow_execution_start(
            workflow_id: str,
            run_id: str,
            client_request_id: str,
            profile_id: str,
            profile_revision: int,
            mode: str,
            invocation: dict[str, Any],
            execution_id: str | None = None,
            explicit_inputs: list[dict[str, Any]] | None = None,
            expected_preview_digest: str | None = None,
        ) -> dict[str, Any]:
            """Start the derived run represented by one exact current preview."""
            return await request(
                "start",
                client_request_id=client_request_id,
                workflow_id=workflow_id,
                run_id=run_id,
                profile_id=profile_id,
                profile_revision=profile_revision,
                expected_preview_digest=expected_preview_digest,
                mode=mode,
                invocation=invocation,
                execution_id=execution_id,
                explicit_inputs=explicit_inputs,
            )
