"""Run-bound service shared by the HTTP and future Workflow debug adapters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .contracts import sha256_json
from .debug_inspection import (
    DebugInspectionAccessDenied,
    DebugInspectionError,
    inspect_paused_debug_visit,
)
from .debug_jq_preview import preview_paused_debug_visit
from .debug_session_store import (
    DebugBreakpoint,
    DebugSessionBindingMismatch,
    DebugSessionClosed,
    DebugSessionConflict,
    DebugSessionDatabaseMissing,
    DebugSessionError,
    DebugSessionInvalidMetadata,
    DebugSessionNotFound,
    DebugSessionSnapshot,
    DebugSessionStaleRevision,
    DebugSessionStorageUnavailable,
    DebugSessionStore,
    InitialDebugBreakpoint,
    PermissionCommandRecord,
    PermissionKind,
    _debug_session_id,
    _validate_initial_breakpoints,
)
from .execution_checkpoints import ExecutionCheckpointRunBinding


@dataclass(frozen=True, slots=True, repr=False)
class DebugStartOptions:
    initial_breakpoints: tuple[InitialDebugBreakpoint, ...] = field(repr=False)

    def __repr__(self) -> str:
        return "DebugStartOptions(<redacted>)"

    def request_identity(self) -> dict[str, object]:
        return {
            "enabled": True,
            "initial_breakpoints": [
                {
                    "node_pointer": item.node_pointer,
                    "scope": item.scope,
                    "enabled": item.enabled,
                }
                for item in self.initial_breakpoints
            ],
        }


@dataclass(frozen=True, slots=True, repr=False)
class DebugRunContext:
    run_id: str = field(repr=False)
    execution_id: str = field(repr=False)
    run_directory: Path = field(repr=False)
    binding: ExecutionCheckpointRunBinding = field(repr=False)
    target_workflow_id: str = field(repr=False)

    def __repr__(self) -> str:
        return "DebugRunContext(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class DebugControlState:
    run_id: str = field(repr=False)
    execution_id: str = field(repr=False)
    target_workflow_id: str = field(repr=False)
    session: DebugSessionSnapshot = field(repr=False)
    breakpoints: tuple[DebugBreakpoint, ...] = field(repr=False)

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "target_workflow_id": self.target_workflow_id,
            "state": self.session.state,
            "revision": self.session.revision,
            "current_visit_key": self.session.current_visit_key,
            "breakpoints": [
                {
                    "breakpoint_id": item.breakpoint_id,
                    "node_pointer": item.node_pointer,
                    "scope": item.scope,
                    "enabled": item.enabled,
                }
                for item in self.breakpoints
            ],
        }

    def __repr__(self) -> str:
        return "DebugControlState(<redacted>)"


class DebugControlError(RuntimeError):
    """A fixed, safe Workflow debug control error."""

    def __init__(self, error_code: str) -> None:
        self.error_code = error_code
        super().__init__(error_code)

    def __repr__(self) -> str:
        return f"DebugControlError({self.error_code!r})"


class DebugControlSendFailed(DebugControlError):
    def __init__(self, recorded_revision: int) -> None:
        self.recorded_revision = recorded_revision
        super().__init__("debug_send_failed")

    def __repr__(self) -> str:
        return "DebugControlSendFailed(<persisted>)"


DebugContextResolver = Callable[[str, str | None], DebugRunContext]


def parse_debug_start_options(value: object) -> DebugStartOptions | None:
    if type(value) is not dict or set(value) - {"enabled", "initial_breakpoints"}:
        raise DebugControlError("debug_invalid")
    if "enabled" not in value or type(value["enabled"]) is not bool:
        raise DebugControlError("debug_invalid")
    breakpoints_value = value.get("initial_breakpoints", [])
    if type(breakpoints_value) is not list:
        raise DebugControlError("debug_invalid")
    if not value["enabled"]:
        if breakpoints_value:
            raise DebugControlError("debug_invalid")
        return None

    breakpoints: list[InitialDebugBreakpoint] = []
    for item in breakpoints_value:
        if (
            type(item) is not dict
            or set(item) - {"node_pointer", "scope", "enabled"}
            or "node_pointer" not in item
        ):
            raise DebugControlError("debug_invalid")
        node_pointer = item["node_pointer"]
        scope = item.get("scope")
        enabled = item.get("enabled", True)
        if (
            type(node_pointer) is not str
            or (scope is not None and type(scope) is not str)
            or type(enabled) is not bool
        ):
            raise DebugControlError("debug_invalid")
        breakpoints.append(InitialDebugBreakpoint(node_pointer, scope, enabled))
    initial_breakpoints = tuple(
        sorted(breakpoints, key=lambda item: (item.node_pointer, item.scope or ""))
    )
    try:
        _validate_initial_breakpoints(initial_breakpoints)
    except DebugSessionError:
        raise DebugControlError("debug_invalid") from None
    return DebugStartOptions(initial_breakpoints)


class WorkflowDebugControlService:
    """Resolve run identity server-side and delegate to R4-A/B/D internals."""

    def __init__(self, resolve_context: DebugContextResolver) -> None:
        self._resolve_context = resolve_context

    @staticmethod
    def initialize_run(
        run_directory: Path,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
        options: DebugStartOptions,
    ) -> None:
        try:
            DebugSessionStore.initialize_new_database(
                run_directory,
                binding,
                target_workflow_id=target_workflow_id,
                initial_breakpoints=options.initial_breakpoints,
                initialization_identity=_debug_start_identity(options),
            )
        except DebugSessionError:
            raise DebugControlError("debug_initialization_failed") from None
        except Exception:
            raise DebugControlError("debug_initialization_failed") from None

    def require_initialized(
        self,
        run_id: str,
        options: DebugStartOptions,
        *,
        execution_id: str | None = None,
    ) -> None:
        context, store = self._open(run_id, execution_id)
        try:
            session, _breakpoints = store.read_state()
        except DebugSessionError as error:
            raise _store_error(error) from None
        expected_session_id = _debug_session_id(
            context.binding,
            context.target_workflow_id,
            _debug_start_identity(options),
        )
        if session.session_id != expected_session_id:
            raise DebugControlError("debug_binding_mismatch")

    def has_initialized_root_session(self, run_id: str) -> bool:
        """Read whether a run has a valid root debug session without creating it."""
        context = self._resolve(run_id, None)
        try:
            DebugSessionStore.open_read_only(
                context.run_directory,
                context.binding,
                target_workflow_id=context.target_workflow_id,
            )
        except DebugSessionDatabaseMissing:
            return False
        except DebugSessionError as error:
            raise _store_error(error) from None
        return True

    def read_state(self, run_id: str, *, execution_id: str | None = None) -> DebugControlState:
        context, store = self._open(run_id, execution_id)
        try:
            session, breakpoints = store.read_state()
        except DebugSessionError as error:
            raise _store_error(error) from None
        return DebugControlState(
            context.run_id,
            context.execution_id,
            context.target_workflow_id,
            session,
            breakpoints,
        )

    def add_breakpoint(
        self,
        run_id: str,
        node_pointer: str,
        *,
        scope: str | None,
        enabled: bool,
        expected_revision: int,
        execution_id: str | None = None,
    ) -> dict[str, object]:
        _context, store = self._open(run_id, execution_id)
        try:
            result = store.add_breakpoint(
                node_pointer,
                scope=scope,
                enabled=enabled,
                expected_revision=expected_revision,
            )
        except DebugSessionError as error:
            raise _store_error(error) from None
        return _breakpoint_mutation_json(
            result.breakpoint_id,
            result.session_revision,
            result.changed,
            result.enabled,
        )

    def remove_breakpoint(
        self,
        run_id: str,
        breakpoint_id: str,
        *,
        expected_revision: int,
        execution_id: str | None = None,
    ) -> dict[str, object]:
        _context, store = self._open(run_id, execution_id)
        try:
            result = store.remove_breakpoint(
                breakpoint_id,
                expected_revision=expected_revision,
            )
        except DebugSessionError as error:
            raise _store_error(error) from None
        return _breakpoint_mutation_json(
            result.breakpoint_id,
            result.session_revision,
            result.changed,
            result.enabled,
        )

    def set_breakpoint_enabled(
        self,
        run_id: str,
        breakpoint_id: str,
        enabled: bool,
        *,
        expected_revision: int,
        execution_id: str | None = None,
    ) -> dict[str, object]:
        _context, store = self._open(run_id, execution_id)
        try:
            result = store.set_breakpoint_enabled(
                breakpoint_id,
                enabled,
                expected_revision=expected_revision,
            )
        except DebugSessionError as error:
            raise _store_error(error) from None
        return _breakpoint_mutation_json(
            result.breakpoint_id,
            result.session_revision,
            result.changed,
            result.enabled,
        )

    def send_permission(
        self,
        run_id: str,
        command: PermissionKind,
        *,
        visit_key: str,
        expected_revision: int,
        idempotency_key: str,
        execution_id: str | None = None,
        send: Callable[..., Any] | None = None,
    ) -> dict[str, object]:
        context, store = self._open(run_id, execution_id)
        try:
            from .debug_runtime import _send_debug_permission_command

            record = _send_debug_permission_command(
                context.run_directory,
                context.binding,
                target_workflow_id=context.target_workflow_id,
                visit_key=visit_key,
                command=command,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                send=send,
            )
        except DebugSessionError as error:
            raise _store_error(error) from None
        except Exception:
            try:
                retry_record = store.read_permission_command_for_visit(
                    visit_key,
                    idempotency_key=idempotency_key,
                )
            except DebugSessionError as error:
                raise _store_error(error) from None
            if retry_record is None or retry_record.command != command:
                raise DebugControlError("debug_unavailable") from None
            raise DebugControlSendFailed(retry_record.recorded_revision) from None
        return _permission_command_json(record, "accepted")

    def inspect(
        self,
        run_id: str,
        *,
        visit_key: str,
        expected_revision: int,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        context, _store = self._open(run_id, execution_id)
        try:
            result = inspect_paused_debug_visit(
                context.run_directory,
                context.binding,
                target_workflow_id=context.target_workflow_id,
                visit_key=visit_key,
                expected_revision=expected_revision,
            )
        except DebugInspectionAccessDenied:
            raise DebugControlError("debug_preview_stale") from None
        except DebugInspectionError:
            raise DebugControlError("debug_unavailable") from None
        if result.snapshot is None:
            return {
                "available": False,
                "reason": result.unavailable_reason or "snapshot_unavailable",
            }
        snapshot = result.snapshot
        return {
            "available": True,
            "run_id": snapshot.run_id,
            "execution_id": context.execution_id,
            "target_workflow_id": snapshot.target_workflow_id,
            "visit_key": snapshot.visit_key,
            "identity_sha256": snapshot.identity_sha256,
            "session_revision": snapshot.session_revision,
            "snapshot_sha256": snapshot.snapshot_sha256,
            "data": snapshot.data,
        }

    def preview(
        self,
        run_id: str,
        *,
        visit_key: str,
        expected_revision: int,
        expression: str,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        context, _store = self._open(run_id, execution_id)
        result = preview_paused_debug_visit(
            context.run_directory,
            context.binding,
            target_workflow_id=context.target_workflow_id,
            visit_key=visit_key,
            expected_revision=expected_revision,
            expression=expression,
        )
        if result.error_code == "visit_not_paused":
            raise DebugControlError("debug_preview_stale")
        return {
            "status": result.status,
            "error_code": result.error_code,
            "outputs": list(result.outputs),
            "input_binding": result.input_binding,
            "variables_binding": result.variables_binding,
        }

    def _open(
        self, run_id: str, execution_id: str | None
    ) -> tuple[DebugRunContext, DebugSessionStore]:
        context = self._resolve(run_id, execution_id)
        try:
            store = DebugSessionStore.open_existing(
                context.run_directory,
                context.binding,
                target_workflow_id=context.target_workflow_id,
            )
            stored = store.read_binding()
        except DebugSessionError as error:
            raise _store_error(error) from None
        if (
            stored.run_binding != context.binding
            or stored.target_workflow_id != context.target_workflow_id
        ):
            raise DebugControlError("debug_binding_mismatch")
        return context, store

    def _resolve(self, run_id: str, execution_id: str | None) -> DebugRunContext:
        if type(run_id) is not str or not run_id:
            raise DebugControlError("debug_invalid")
        try:
            return self._resolve_context(run_id, execution_id)
        except DebugControlError:
            raise
        except Exception:
            raise DebugControlError("debug_unavailable") from None


def _store_error(error: DebugSessionError) -> DebugControlError:
    if isinstance(error, (DebugSessionDatabaseMissing, DebugSessionNotFound)):
        return DebugControlError("debug_not_found")
    if isinstance(error, DebugSessionInvalidMetadata):
        return DebugControlError("debug_invalid")
    if isinstance(error, DebugSessionStaleRevision):
        return DebugControlError("debug_revision_conflict")
    if isinstance(error, (DebugSessionClosed, DebugSessionConflict)):
        return DebugControlError("debug_revision_conflict")
    if isinstance(error, DebugSessionBindingMismatch):
        return DebugControlError("debug_binding_mismatch")
    if isinstance(error, DebugSessionStorageUnavailable):
        return DebugControlError("debug_unavailable")
    return DebugControlError("debug_unavailable")


def _debug_start_identity(options: DebugStartOptions) -> str:
    return sha256_json(
        {
            "domain": "codexbridge.workflow-debug-start-options.v1",
            "options": options.request_identity(),
        }
    )


def _breakpoint_mutation_json(
    breakpoint_id: str,
    revision: int,
    changed: bool,
    enabled: bool | None,
) -> dict[str, object]:
    return {
        "breakpoint_id": breakpoint_id,
        "revision": revision,
        "changed": changed,
        "enabled": enabled,
    }


def _permission_command_json(
    record: PermissionCommandRecord,
    send_status: Literal["accepted"],
) -> dict[str, object]:
    return {
        "visit_key": record.visit_key,
        "command": record.command,
        "command_state": "PERMIT_RECORDED",
        "recorded_revision": record.recorded_revision,
        "send_status": send_status,
    }
