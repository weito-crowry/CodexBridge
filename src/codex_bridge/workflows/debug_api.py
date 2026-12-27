"""One command surface for authenticated Workflow debug HTTP and MCP adapters."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from .contracts import canonical_json
from .data_inspector import (
    DataInspector,
    InspectedPhase,
    InspectionTarget,
    UnsupportedInspectionRun,
)
from .debug_pins import DebugPins, Json, parse_invocation, source_json
from .debug_profiles import DebugProfileError, DebugProfileStore, ProfileConflict, ProfileMissing
from .definitions import DefinitionError, DefinitionNotFound, DefinitionRepositoryUnavailable
from .execution_checkpoints import (
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointDatabaseMissing,
    ExecutionCheckpointError,
    ExecutionCheckpointIntegrityError,
    ExecutionCheckpointInvalidMetadata,
    ExecutionCheckpointNotFound,
)
from .strict_requests import StrictWorkflowRequestStore

READ_OPERATIONS = frozenset({"invocations", "inspect", "profiles", "profile"})
WRITE_OPERATIONS = frozenset({"save"})
ERROR_STATUS = {
    "debug_not_found": 404,
    "debug_unsupported": 422,
    "debug_binding_mismatch": 409,
    "debug_revision_conflict": 409,
    "debug_invalid": 400,
    "debug_integrity": 409,
    "debug_unavailable": 503,
    "response_too_large": 413,
}


def _phase(data: InspectedPhase, variables: bool) -> Json:
    result: Json = {
        "source": source_json(data.source),
        "origin": data.origin,
        "present": data.value.present,
    }
    if data.value.present:
        result["value"] = data.value.value
    if variables:
        result["variables"] = asdict(data.variables)
    return result


class WorkflowDebugService:
    def __init__(self, root: Path, allowed_roots: tuple[str, ...]) -> None:
        self._requests = StrictWorkflowRequestStore(root)
        self._inspector = DataInspector(root, allowed_roots)
        self._profiles = DebugProfileStore(root, allowed_roots)
        self._pins = DebugPins(root, allowed_roots)

    def request(self, operation: str, payload: Json) -> Json:
        try:
            if operation not in READ_OPERATIONS | WRITE_OPERATIONS or type(payload) is not dict:
                raise ValueError
            if len(canonical_json(payload).encode("utf-8")) > 128 * 1024:
                raise ValueError
            if operation == "save":
                # A write-only client receives no stored values.
                result = self._profiles.save(**payload).metadata()
            elif operation == "profiles":
                result = {"items": self._profiles.history(**payload)}
            elif operation == "profile":
                profile = self._profiles.get(**payload)
                result = {**profile.metadata(), **profile.data}
            else:
                result = self._inspect(operation, **payload)
            if len(canonical_json(result).encode("utf-8")) > 256 * 1024:
                return {"error": "response_too_large"}
            return result
        except (
            ProfileMissing,
            ExecutionCheckpointNotFound,
            ExecutionCheckpointDatabaseMissing,
            DefinitionNotFound,
        ):
            return {"error": "debug_not_found"}
        except UnsupportedInspectionRun:
            return {"error": "debug_unsupported"}
        except ExecutionCheckpointBindingMismatch:
            return {"error": "debug_binding_mismatch"}
        except ProfileConflict:
            return {"error": "debug_revision_conflict"}
        except ExecutionCheckpointIntegrityError:
            return {"error": "debug_integrity"}
        except (DefinitionRepositoryUnavailable, DebugProfileError):
            return {"error": "debug_unavailable"}
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
            ExecutionCheckpointInvalidMetadata,
            DefinitionError,
        ):
            return {"error": "debug_invalid"}
        except ExecutionCheckpointError:
            return {"error": "debug_unavailable"}
        except Exception:
            return {"error": "debug_unavailable"}

    def _inspect(
        self,
        operation: str,
        *,
        workflow_id: str,
        run_id: str,
        execution_id: str | None = None,
        **params: Any,
    ) -> Json:
        reservation = self._requests.read_binding(run_id)
        if reservation is None:
            raise UnsupportedInspectionRun()
        if workflow_id != reservation.workflow_id:
            raise ExecutionCheckpointBindingMismatch()
        target = InspectionTarget(
            run_id,
            workflow_id,
            reservation.request_digest,
            run_id if execution_id is None else execution_id,
        )
        if operation == "invocations":
            identities = self._inspector.list_invocations(target, **params)
            items = [
                {**asdict(row), "iteration_vector": list(row.iteration_vector)}
                for row in identities
            ]
            return {
                "items": items,
                "definition_id": reservation.definition_id,
                "definition_revision": reservation.definition_revision,
            }
        invocation = parse_invocation(params.pop("invocation"))
        variables = params.pop("include_variables", False)
        if params or type(variables) is not bool:
            raise ValueError
        data = self._inspector.inspect(target, invocation)
        return {
            "address": self._pins.address(data.pre.source),
            "pre": _phase(data.pre, variables),
            "post": _phase(data.post, variables) if data.post else None,
        }
