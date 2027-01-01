"""DBOS transport for run-local workflow debug boundaries."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from dbos import DBOS

from .contracts import canonical_json, parse_strict_json
from .debug_inspection import (
    DebugInspectionError,
    DebugInspectionSnapshotConflict,
    record_pre_inspection_snapshot,
)
from .debug_session_store import (
    BoundaryVisitResult,
    DebugSessionError,
    DebugSessionStaleRevision,
    DebugSessionStore,
    PermissionCommandRecord,
    PermissionKind,
)
from .execution_checkpoints import ExecutionCheckpointRunBinding, NodeInvocationIdentity
from .strict_variables import _is_symlink_or_junction

_DATABASE_NAME = "debug_session.sqlite"
_INVOCATION_DOMAIN = "codexbridge.debug-node-invocation.v1"
_RECV_POLL_SECONDS = 60.0
_RECV_PREFLIGHT_SECONDS = 0.001


class DebugRuntimeError(RuntimeError):
    """A debug permission did not match the current durable boundary."""

    def __init__(self) -> None:
        super().__init__("workflow debug permission is unavailable")


class WorkflowDebugBoundary:
    """Pause one DBOS workflow at exact, replay-stable interpreter PRE visits."""

    def __init__(
        self,
        store: DebugSessionStore,
        binding: ExecutionCheckpointRunBinding,
        *,
        target_workflow_id: str,
        recv: Callable[..., Any] | None = None,
        recv_poll_seconds: float = _RECV_POLL_SECONDS,
        recv_preflight_seconds: float = _RECV_PREFLIGHT_SECONDS,
        checkpoint_invocation_domain: str | None = None,
    ) -> None:
        self.store = store
        self.binding = binding
        self.run_directory = store._run_directory
        self.target_workflow_id = target_workflow_id
        self.recv = DBOS.recv if recv is None else recv
        self.recv_poll_seconds = recv_poll_seconds
        self.recv_preflight_seconds = recv_preflight_seconds
        self.checkpoint_invocation_domain = checkpoint_invocation_domain

    def before_node(self, payload: Mapping[str, Any]) -> None:
        invocation = _node_invocation_identity(self.binding, payload)
        plan = self.store.prepare_boundary_visit(invocation)
        if plan.capture_snapshot:
            try:
                record_pre_inspection_snapshot(
                    self.run_directory,
                    self.binding,
                    target_workflow_id=self.target_workflow_id,
                    visit_key=plan.visit_key,
                    identity_sha256=plan.identity_sha256,
                    session_revision=plan.recorded_revision,
                    invocation=invocation,
                    payload=dict(payload),
                    checkpoint_invocation_domain=self.checkpoint_invocation_domain,
                )
            except DebugInspectionSnapshotConflict:
                raise DebugRuntimeError() from None
            except DebugInspectionError:
                # Inspection availability must not change the Workflow boundary.
                pass
        visit = self.store.record_boundary_visit(
            invocation,
            expected_revision=plan.expected_revision,
        )
        if visit.visit_key != plan.visit_key or (
            not plan.replay
            and (
                visit.should_pause != plan.should_pause
                or visit.session_revision != plan.recorded_revision
            )
        ):
            raise DebugRuntimeError()
        topic = _visit_topic(visit.visit_key)

        # Every debug PRE has one deterministic preflight recv step. Paused
        # visits then replay the same number of durable poll steps until granted.
        message = self.recv(topic=topic, timeout_seconds=self.recv_preflight_seconds)
        command = self.store.read_permission_command_for_visit(visit.visit_key)
        if message is not None:
            self._verify_received_message(message, visit, invocation, command)
            return
        if command is None and not visit.should_pause:
            return

        while True:
            message = self.recv(topic=topic, timeout_seconds=self.recv_poll_seconds)
            if message is None:
                continue
            command = self.store.read_permission_command_for_visit(visit.visit_key)
            self._verify_received_message(message, visit, invocation, command)
            return

    def _verify_received_message(
        self,
        message: Any,
        visit: BoundaryVisitResult,
        invocation: NodeInvocationIdentity,
        command: PermissionCommandRecord | None,
    ) -> None:
        if command is None:
            raise DebugRuntimeError()
        try:
            parsed = parse_strict_json(command.payload_json)
            if (
                type(parsed) is not dict
                or canonical_json(parsed) != command.payload_json
                or canonical_json(message) != command.payload_json
                or command.visit_key != visit.visit_key
                or command.target_workflow_id != self.target_workflow_id
                or parsed.get("target_workflow_id") != self.target_workflow_id
                or parsed.get("run_id") != self.binding.run_id
                or parsed.get("visit_key") != visit.visit_key
                or parsed.get("identity_sha256") != _identity_sha256(invocation)
                or parsed.get("command") != command.command
                or parsed.get("send_idempotency_key") != command.send_idempotency_key
            ):
                raise ValueError
        except Exception:
            raise DebugRuntimeError() from None


def open_debug_boundary_if_enabled(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
    current_workflow_id: str | None,
    checkpoint_invocation_domain: str | None = None,
) -> WorkflowDebugBoundary | None:
    """Open only a pre-created opt-in store; leave ordinary runs untouched."""
    database = run_directory / _DATABASE_NAME
    if not database.exists() and not _is_symlink_or_junction(database):
        return None
    if (
        type(current_workflow_id) is not str
        or current_workflow_id != target_workflow_id
        or binding.workflow_id != target_workflow_id
    ):
        raise DebugRuntimeError()
    try:
        store = DebugSessionStore.open_existing(
            run_directory,
            binding,
            target_workflow_id=target_workflow_id,
        )
        stored_binding = store.read_binding()
        if (
            stored_binding.run_binding != binding
            or stored_binding.target_workflow_id != target_workflow_id
        ):
            raise DebugRuntimeError()
    except DebugSessionError:
        raise DebugRuntimeError() from None
    return WorkflowDebugBoundary(
        store,
        binding,
        target_workflow_id=target_workflow_id,
        checkpoint_invocation_domain=checkpoint_invocation_domain,
    )


def _send_debug_permission_command(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
    visit_key: str,
    command: PermissionKind,
    expected_revision: int,
    idempotency_key: str,
    send: Callable[..., Any] | None = None,
) -> PermissionCommandRecord:
    """Persist then send the exact authorized command envelope with its fixed key."""
    store = DebugSessionStore.open_existing(
        run_directory,
        binding,
        target_workflow_id=target_workflow_id,
    )
    stored_binding = store.read_binding()
    if (
        stored_binding.run_binding != binding
        or stored_binding.target_workflow_id != target_workflow_id
    ):
        raise DebugRuntimeError()
    try:
        record = store.record_permission_command(
            visit_key,
            command,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
        )
    except DebugSessionStaleRevision:
        # A lost response may be retried after the workflow already advanced.
        # Reuse is allowed only for the same persisted command and request key.
        retry_record = store.read_permission_command_for_visit(
            visit_key,
            idempotency_key=idempotency_key,
        )
        if retry_record is None or retry_record.command != command:
            raise DebugRuntimeError() from None
        record = retry_record
    if record.target_workflow_id != target_workflow_id or record.visit_key != visit_key:
        raise DebugRuntimeError()
    try:
        payload = parse_strict_json(record.payload_json)
        if type(payload) is not dict or canonical_json(payload) != record.payload_json:
            raise ValueError
    except Exception:
        raise DebugRuntimeError() from None
    sender = DBOS.send if send is None else send
    sender(
        target_workflow_id,
        payload,
        topic=_visit_topic(visit_key),
        idempotency_key=record.send_idempotency_key,
    )
    return record


def debug_session_store_exists(run_directory: Path) -> bool:
    """Check the opt-in marker without opening the store or changing normal runs."""
    database = run_directory / _DATABASE_NAME
    return database.exists() or _is_symlink_or_junction(database)


def close_debug_session_after_success(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
) -> bool:
    """Reconcile one verified debug session after its DBOS workflow succeeds."""
    boundary = open_debug_boundary_if_enabled(
        run_directory,
        binding,
        target_workflow_id=target_workflow_id,
        current_workflow_id=target_workflow_id,
    )
    if boundary is None:
        return False
    session = boundary.store.read_session()
    boundary.store.close_after_success(expected_revision=session.revision)
    return True


def _visit_topic(visit_key: str) -> str:
    return f"codexbridge.debug.boundary.v1:{visit_key}"


def _node_invocation_identity(
    binding: ExecutionCheckpointRunBinding,
    payload: Mapping[str, Any],
) -> NodeInvocationIdentity:
    task_identity = payload.get("task_identity")
    node_pointer = payload.get("node_pointer")
    iteration_vector = payload.get("iteration_vector")
    ordinal = payload.get("ordinal")
    scope = payload.get("scope")
    if (
        type(task_identity) is not str
        or not task_identity
        or type(node_pointer) is not str
        or not node_pointer.startswith("/")
        or type(iteration_vector) is not list
        or any(type(index) is not int or index < 0 for index in iteration_vector)
        or type(ordinal) is not int
        or ordinal < 1
        or type(scope) is not str
        or not scope
    ):
        raise DebugRuntimeError()
    invocation_id = _sha256(
        canonical_json(
            {
                "domain": _INVOCATION_DOMAIN,
                "binding_digest": binding.binding_digest,
                "task_identity": task_identity,
                "node_pointer": node_pointer,
                "iteration_vector": iteration_vector,
                "ordinal": ordinal,
                "scope": scope,
            }
        )
    )
    return NodeInvocationIdentity(
        execution_id=binding.execution_id,
        definition_id=binding.definition_id,
        definition_revision=binding.definition_revision,
        node_pointer=node_pointer,
        iteration_vector=tuple(iteration_vector),
        invocation_id=invocation_id,
        ordinal=ordinal,
        scope=scope,
    )


def _identity_sha256(identity: NodeInvocationIdentity) -> str:
    identity_json = canonical_json(
        {
            "execution_id": identity.execution_id,
            "definition_id": identity.definition_id,
            "definition_revision": identity.definition_revision,
            "node_pointer": identity.node_pointer,
            "iteration_vector": list(identity.iteration_vector),
            "invocation_id": identity.invocation_id,
            "ordinal": identity.ordinal,
            "scope": identity.scope,
        }
    )
    return _sha256(identity_json)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
