"""One command surface for authenticated Workflow debug HTTP and MCP adapters."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .contracts import canonical_json, sha256_json
from .data_inspector import (
    DataInspector,
    InspectedPhase,
    InspectionTarget,
    UnsupportedInspectionRun,
)
from .debug_pins import DebugPins, Json, parse_invocation, source_json
from .debug_profiles import (
    DebugProfileError,
    DebugProfileStore,
    ProfileConflict,
    ProfileMissing,
    ProfileTooLarge,
)
from .definitions import DefinitionError, DefinitionNotFound, DefinitionRepositoryUnavailable
from .derived_execution import DerivedExecutionError, prepare_derived_execution
from .execution_checkpoints import (
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointDatabaseMissing,
    ExecutionCheckpointError,
    ExecutionCheckpointIntegrityError,
    ExecutionCheckpointInvalidMetadata,
    ExecutionCheckpointNotFound,
)
from .execution_plan import WorkflowExecutionPlanner
from .mcp_response import MAX_MCP_RESPONSE_BYTES
from .recovery_analyzer import RecoveryAnalyzer
from .strict_manifest import StrictWorkflowSnapshotVerifier
from .strict_requests import StrictWorkflowRequestStore

READ_OPERATIONS = frozenset(
    {
        "invocations",
        "inspect",
        "profiles",
        "profile",
        "profile_metadata",
        "preview",
        "reparse",
    }
)
WRITE_OPERATIONS = frozenset({"save"})
ERROR_STATUS = {
    "debug_not_found": 404,
    "debug_checkpoint_missing": 404,
    "debug_unsupported": 422,
    "debug_binding_mismatch": 409,
    "debug_revision_conflict": 409,
    "debug_invalid": 400,
    "debug_integrity": 409,
    "debug_plan_unresolved": 409,
    "debug_preview_stale": 409,
    "debug_request_conflict": 409,
    "debug_needs_reconciliation": 409,
    "debug_unavailable": 503,
    "debug_profile_too_large": 413,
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


def _valid_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _invocation_json(invocation: Any) -> Json:
    value = asdict(invocation)
    value["iteration_vector"] = list(invocation.iteration_vector)
    return value


@dataclass(frozen=True, slots=True, repr=False)
class PreparedDerivedExecution:
    client_request_id: str
    source_definition: Any = field(repr=False)
    source_input: Json = field(repr=False)
    workspace_root: str
    execution: Json = field(repr=False)

    def __repr__(self) -> str:
        return "PreparedDerivedExecution(<verified>)"


class StaleExecutionPreview(DerivedExecutionError):
    """The saved-run preview no longer matches the current exact request."""


class WorkflowDebugService:
    def __init__(self, root: Path, allowed_roots: tuple[str, ...]) -> None:
        self._root = Path(root)
        self._allowed_roots = tuple(allowed_roots)
        self._requests = StrictWorkflowRequestStore(root)
        self._inspector = DataInspector(root, allowed_roots)
        self._profiles = DebugProfileStore(root, allowed_roots)
        self._pins = DebugPins(root, allowed_roots)
        self._planner = WorkflowExecutionPlanner(
            root, self._inspector, self._profiles, self._pins, allowed_roots
        )

    def prepare_derived(self, payload: Json) -> PreparedDerivedExecution:
        """Resolve and freeze one executable subset from an exact strict-v2 source run."""
        if type(payload) is not dict or set(payload) - {
            "client_request_id",
            "workflow_id",
            "run_id",
            "profile_id",
            "profile_revision",
            "mode",
            "invocation",
            "execution_id",
            "explicit_inputs",
            "expected_preview_digest",
        }:
            raise DerivedExecutionError()
        required = {
            "client_request_id",
            "workflow_id",
            "run_id",
            "profile_id",
            "profile_revision",
            "mode",
            "invocation",
        }
        if not required <= set(payload):
            raise DerivedExecutionError()
        client_request_id = payload["client_request_id"]
        workflow_id = payload["workflow_id"]
        run_id = payload["run_id"]
        if (
            type(client_request_id) is not str
            or type(workflow_id) is not str
            or type(run_id) is not str
        ):
            raise DerivedExecutionError()
        reservation = self._requests.read_binding(run_id)
        if reservation is None or reservation.workflow_id != workflow_id:
            raise UnsupportedInspectionRun()
        target = InspectionTarget(
            run_id,
            workflow_id,
            reservation.request_digest,
            run_id if payload.get("execution_id") is None else payload["execution_id"],
        )
        selected = parse_invocation(payload["invocation"])
        preview = self._execution_preview(
            target,
            profile_id=payload["profile_id"],
            profile_revision=payload["profile_revision"],
            mode=payload["mode"],
            invocation=selected,
            explicit_inputs=payload.get("explicit_inputs"),
        )
        expected_preview_digest = payload.get("expected_preview_digest")
        if expected_preview_digest is not None:
            if not _valid_sha256(expected_preview_digest):
                raise ValueError
            if preview["preview_digest"] != expected_preview_digest:
                raise StaleExecutionPreview()
        plan = {key: value for key, value in preview.items() if key != "preview_digest"}
        if plan.get("truncated"):
            raise DerivedExecutionError()
        source = StrictWorkflowSnapshotVerifier(self._root, self._allowed_roots).verify_reserved(
            run_id
        )
        manifest = source.manifest
        if (
            manifest.workflow_id != workflow_id
            or manifest.run_id != run_id
            or source._definition is None
            or source._normalized_input is None
        ):
            raise ExecutionCheckpointBindingMismatch()
        pinned_definition = source._definition
        normalized_input = source._normalized_input
        binding = self._inspector.binding(target)
        prefix_plan: Json | None = None
        if plan.get("items"):
            ordered_invocations = self._planner.invocations(target)
            first_identity = parse_invocation(plan["items"][0]["identity"])
            try:
                first_index = ordered_invocations.index(first_identity)
            except ValueError:
                raise DerivedExecutionError() from None
            if first_index > 0:
                prefix_plan = self._planner.preview(
                    target,
                    profile_id=payload["profile_id"],
                    profile_revision=payload["profile_revision"],
                    mode="to",
                    invocation=ordered_invocations[first_index - 1],
                )
        execution = prepare_derived_execution(
            plan=plan,
            inspector=self._inspector,
            target=target,
            selected=selected,
            binding=binding,
            definition=pinned_definition.definition,
            prefix_plan=prefix_plan,
            call_path_for=lambda identity: self._planner.invocation_call_path(
                target,
                identity,
                pinned_definition,
            ),
        )
        return PreparedDerivedExecution(
            client_request_id=client_request_id,
            source_definition=pinned_definition,
            source_input=normalized_input,
            workspace_root=manifest.workspace_root,
            execution=execution,
        )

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
                result = profile.response(profile.data)
            elif operation == "profile_metadata":
                result = self._profile_metadata(**payload)
            elif operation == "preview":
                result = self._preview(**payload)
            elif operation == "reparse":
                result = self._reparse(**payload)
            else:
                result = self._inspect(operation, **payload)
            response_limit = MAX_MCP_RESPONSE_BYTES if operation == "preview" else 256 * 1024
            if len(canonical_json(result).encode("utf-8")) > response_limit:
                return {"error": "response_too_large"}
            return result
        except (
            ProfileMissing,
            ExecutionCheckpointNotFound,
            DefinitionNotFound,
        ):
            return {"error": "debug_not_found"}
        except ExecutionCheckpointDatabaseMissing:
            return {"error": "debug_checkpoint_missing"}
        except UnsupportedInspectionRun:
            return {"error": "debug_unsupported"}
        except ExecutionCheckpointBindingMismatch:
            return {"error": "debug_binding_mismatch"}
        except ProfileConflict:
            return {"error": "debug_revision_conflict"}
        except ProfileTooLarge:
            return {"error": "debug_profile_too_large"}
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
        except DerivedExecutionError:
            return {"error": "debug_plan_unresolved"}
        except Exception:
            return {"error": "debug_unavailable"}

    def _profile_metadata(
        self,
        definition_id: str,
        profile_id: str,
        revision: int | None = None,
        offset: int = 0,
        pin_keys: list[str] | None = None,
    ) -> Json:
        if type(offset) is not int or offset < 0:
            raise ValueError
        profile = self._profiles.get(definition_id, profile_id, revision)
        data = profile.data
        pins = data["pins"]
        next_offset = None
        if pin_keys is None:
            page = list(pins)[offset : offset + 101]
            keys = page[:100]
            if len(page) > 100:
                next_offset = offset + 100
        else:
            if (
                offset
                or type(pin_keys) is not list
                or len(pin_keys) > 2
                or any(type(key) is not str or len(key) != 64 for key in pin_keys)
            ):
                raise ValueError
            keys = [key for key in pin_keys if key in pins]
        return {
            **profile.metadata(),
            "definition_revision": data["definition_revision"],
            "pin_keys": keys,
            "next_offset": next_offset,
        }

    def _preview(
        self,
        *,
        workflow_id: str,
        run_id: str,
        profile_id: str,
        profile_revision: int,
        mode: str,
        invocation: Json,
        execution_id: str | None = None,
        explicit_inputs: list[Json] | None = None,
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
        selected = parse_invocation(invocation)
        return self._execution_preview(
            target,
            profile_id=profile_id,
            profile_revision=profile_revision,
            mode=mode,
            invocation=selected,
            explicit_inputs=explicit_inputs,
        )

    def _execution_preview(
        self,
        target: InspectionTarget,
        *,
        profile_id: str,
        profile_revision: int,
        mode: str,
        invocation: Any,
        explicit_inputs: list[Json] | None,
    ) -> Json:
        invocation_json = _invocation_json(invocation)
        plan = self._planner.preview(
            target,
            profile_id=profile_id,
            profile_revision=profile_revision,
            mode=mode,
            invocation=invocation,
            explicit_inputs=explicit_inputs,
        )
        digest_input = {
            "workflow_id": target.workflow_id,
            "run_id": target.run_id,
            "execution_id": target.execution_id,
            "profile_id": profile_id,
            "profile_revision": profile_revision,
            "mode": mode,
            "invocation": invocation_json,
            "explicit_inputs": explicit_inputs,
            "plan": plan,
        }
        return {**plan, "preview_digest": sha256_json(digest_input)}

    def _reparse(
        self,
        *,
        workflow_id: str,
        run_id: str,
        invocation: Json,
        execution_id: str | None = None,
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
        selected = parse_invocation(invocation)
        _data, _pre, post = self._inspector.inspect_records(target, selected)
        agent_refs = (
            [
                reference
                for reference in post.evidence_refs
                if reference.evidence_type == "agent-result"
            ]
            if post is not None
            else []
        )
        if not agent_refs:
            return {
                "invocation": _invocation_json(selected),
                "status": "not_applicable",
                "reason_code": "agent_result_evidence_missing",
                "items": [],
            }

        analysis = RecoveryAnalyzer(self._root, self._allowed_roots).analyze(
            run_id,
            expected_workflow_id=workflow_id,
            expected_request_digest=reservation.request_digest,
        )
        reparses = {item.invocation_id: item for item in analysis.agent_reparses}
        items: list[Json] = []
        for reference in agent_refs:
            identity = reference.identity
            invocation_id = identity.get("invocation_id") if type(identity) is dict else None
            findings = [
                finding
                for finding in analysis.evidence
                if finding.evidence_type == "agent_saved_text"
                and finding.execution_id == target.execution_id
                and finding.node_pointer == selected.node_pointer
                and finding.invocation_id == invocation_id
                and finding.digest_sha256 == reference.digest_sha256
            ]
            result = reparses.get(invocation_id) if type(invocation_id) is str else None
            if analysis.binding_status != "verified":
                items.append(
                    {
                        "status": analysis.binding_status,
                        "reason_code": "agent_reparse_binding_unavailable",
                    }
                )
            elif not findings or result is None:
                items.append(
                    {"status": "missing", "reason_code": "agent_saved_text_evidence_missing"}
                )
            else:
                items.append(
                    {
                        "status": result.status,
                        "reason_code": result.reason_code,
                        "response_format": result.response_format,
                        "parse_kind": result.parse_kind,
                        "stored_result_matches": result.stored_result_matches,
                    }
                )
        failures = [item for item in items if item["status"] != "verified"]
        reason_code: str | None = None
        if not failures:
            status = "verified"
        else:
            failure = next(
                (
                    item
                    for candidate in ("mismatch", "unavailable", "unsupported", "missing")
                    for item in failures
                    if item["status"] == candidate
                ),
                None,
            )
            if failure is None:
                status = "unavailable"
                reason_code = "agent_reparse_status_unrecognized"
            else:
                status = failure["status"]
                item_reason = failure.get("reason_code")
                reason_code = item_reason if type(item_reason) is str else None
        response_payload: Json = {
            "invocation": _invocation_json(selected),
            "status": status,
            "items": items,
        }
        if reason_code is not None:
            response_payload["reason_code"] = reason_code
        return response_payload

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
        address_only = params.pop("address_only", False)
        if params or type(variables) is not bool or type(address_only) is not bool:
            raise ValueError
        data = self._inspector.inspect(target, invocation)
        address = self._pins.address(data.pre.source)
        if address_only:
            return {"address": address}
        return {
            "address": address,
            "pre": _phase(data.pre, variables),
            "post": _phase(data.post, variables) if data.post else None,
        }
