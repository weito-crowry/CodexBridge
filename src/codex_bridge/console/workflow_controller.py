from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, cast

from PySide6.QtCore import QObject, QTimer

from .i18n import tr
from .workflow_execution_projection import ExecutionIdentity, ExecutionLayoutRequestIdentity
from .workflow_messages import workflow_error_message

WorkflowScalar = str | int | float | bool | None


@dataclass(frozen=True, slots=True)
class WorkflowRunSummary:
    workflow_id: str
    run_id: WorkflowScalar = None
    status: WorkflowScalar = None
    business_status: WorkflowScalar = None
    status_verified: bool | None = None
    status_version: WorkflowScalar = None
    created_at: WorkflowScalar = None
    updated_at: WorkflowScalar = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> WorkflowRunSummary:
        workflow_id = payload.get("workflow_id")
        if not isinstance(workflow_id, str):
            raise ValueError("workflow summary is missing its identity")
        verified_value = payload.get("status_verified")
        return cls(
            workflow_id=workflow_id,
            run_id=_snapshot_scalar(payload.get("run_id")),
            status=_snapshot_scalar(payload.get("status")),
            business_status=_snapshot_scalar(payload.get("business_status")),
            status_verified=verified_value if type(verified_value) is bool else None,
            status_version=_snapshot_scalar(payload.get("status_version")),
            created_at=_snapshot_scalar(payload.get("created_at")),
            updated_at=_snapshot_scalar(payload.get("updated_at")),
        )

    def view_mapping(self) -> Mapping[str, object]:
        return {
            "workflow_id": self.workflow_id,
            "run_id": self.run_id,
            "status": self.status,
            "business_status": self.business_status,
            "status_verified": self.status_verified,
            "status_version": self.status_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class WorkflowJobSnapshot:
    task_identity: WorkflowScalar = None
    state: WorkflowScalar = None
    job_id: WorkflowScalar = None
    thread_id: WorkflowScalar = None
    turn_id: WorkflowScalar = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> WorkflowJobSnapshot:
        return cls(
            task_identity=_snapshot_scalar(payload.get("task_identity")),
            state=_snapshot_scalar(payload.get("state")),
            job_id=_snapshot_scalar(payload.get("job_id")),
            thread_id=_snapshot_scalar(payload.get("thread_id")),
            turn_id=_snapshot_scalar(payload.get("turn_id")),
        )

    def view_mapping(self) -> Mapping[str, object]:
        return {
            "task_identity": self.task_identity,
            "state": self.state,
            "job_id": self.job_id,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
        }


@dataclass(frozen=True, slots=True)
class WorkflowDetailSnapshot:
    workflow_id: str
    run_id: WorkflowScalar = None
    status: WorkflowScalar = None
    business_status: WorkflowScalar = None
    status_version: WorkflowScalar = None
    created_at: WorkflowScalar = None
    updated_at: WorkflowScalar = None
    job_id: WorkflowScalar = None
    thread_id: WorkflowScalar = None
    worker_state: WorkflowScalar = None
    terminal: WorkflowScalar = None
    derived_source_run_id: WorkflowScalar = None
    derived_source_workflow_id: WorkflowScalar = None
    derived_mode: WorkflowScalar = None
    derived_plan_digest: WorkflowScalar = None
    max_live_codex_jobs: int | None = None
    jobs: tuple[WorkflowJobSnapshot, ...] = ()

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> WorkflowDetailSnapshot:
        workflow_id = payload.get("workflow_id")
        if not isinstance(workflow_id, str):
            raise ValueError("workflow detail is missing its identity")
        max_jobs = payload.get("max_live_codex_jobs")
        jobs_value = payload.get("jobs")
        jobs = (
            tuple(
                WorkflowJobSnapshot.from_payload(job)
                for job in jobs_value[:2]
                if isinstance(job, Mapping)
            )
            if isinstance(jobs_value, list)
            else ()
        )
        return cls(
            workflow_id=workflow_id,
            run_id=_snapshot_scalar(payload.get("run_id")),
            status=_snapshot_scalar(payload.get("status")),
            business_status=_snapshot_scalar(payload.get("business_status")),
            status_version=_snapshot_scalar(payload.get("status_version")),
            created_at=_snapshot_scalar(payload.get("created_at")),
            updated_at=_snapshot_scalar(payload.get("updated_at")),
            job_id=_snapshot_scalar(payload.get("job_id")),
            thread_id=_snapshot_scalar(payload.get("thread_id")),
            worker_state=_snapshot_scalar(payload.get("worker_state")),
            terminal=_snapshot_scalar(payload.get("terminal")),
            derived_source_run_id=_snapshot_scalar(payload.get("derived_source_run_id")),
            derived_source_workflow_id=_snapshot_scalar(payload.get("derived_source_workflow_id")),
            derived_mode=_snapshot_scalar(payload.get("derived_mode")),
            derived_plan_digest=_snapshot_scalar(payload.get("derived_plan_digest")),
            max_live_codex_jobs=max_jobs if type(max_jobs) is int else None,
            jobs=jobs,
        )

    def view_mapping(self) -> Mapping[str, object]:
        return {
            "workflow_id": self.workflow_id,
            "run_id": self.run_id,
            "status": self.status,
            "business_status": self.business_status,
            "status_version": self.status_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "job_id": self.job_id,
            "thread_id": self.thread_id,
            "worker_state": self.worker_state,
            "terminal": self.terminal,
            "derived_source_run_id": self.derived_source_run_id,
            "derived_source_workflow_id": self.derived_source_workflow_id,
            "derived_mode": self.derived_mode,
            "derived_plan_digest": self.derived_plan_digest,
            "max_live_codex_jobs": self.max_live_codex_jobs,
            "jobs": [job.view_mapping() for job in self.jobs],
        }


@dataclass(frozen=True, slots=True)
class WorkflowListUpdate:
    selected_workflow_id: str | None
    selected_row_changed: bool


@dataclass(frozen=True, slots=True)
class WorkflowGraphSnapshot:
    run_id: str
    workflow_status: str | None = None
    definition_id: str | None = None
    definition_revision: int | None = None


@dataclass(frozen=True, slots=True)
class WorkflowGraphEvents:
    cursor: int
    coverage: str | None = None
    has_more: bool = False
    retry_pending: bool = False
    reset_required: bool = False
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class WorkflowManagementSnapshot:
    workflows: tuple[WorkflowRunSummary, ...]
    selected_workflow_id: str | None
    selection_generation: int
    pending_selected_workflow_id: str | None
    pending_detail_workflow_id: str | None
    manual_detail_refresh_id: str | None
    detail: WorkflowDetailSnapshot | None
    result_loaded_for: str | None
    availability_ready: bool
    epoch: int
    authentication_blocked: bool
    in_flight_kind: str | None
    in_flight_key: str | None
    in_flight_workflow_id: str | None
    in_flight_epoch: int | None
    in_flight_selection_generation: int | None
    in_flight_projection_version: int | None
    in_flight_after_id: int | None
    graph_run_id: str | None
    graph_projection_version: int
    graph_event_cursor: int
    graph_scope_generation: int
    graph_scope_identity: ExecutionIdentity | None
    graph_terminal_complete: bool
    graph_terminal_run_id: str | None
    display_active: bool
    definitions_open: bool
    start_session_open: bool
    start_outcome: Literal["idle", "sending", "unknown", "failed", "accepted"]
    start_retry_available: bool
    status_message: str
    can_start: bool
    can_open_definitions: bool


class WorkflowManagementViewPort(Protocol):
    def set_bridge_ready(self, ready: bool) -> None: ...

    def set_message(self, message: str) -> None: ...

    def set_workflows(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        selected_workflow_id: str | None,
    ) -> WorkflowListUpdate: ...

    def clear_detail(self) -> None: ...

    def clear_result(self) -> None: ...

    def set_detail(self, detail: WorkflowDetailSnapshot) -> None: ...

    def set_error_classification(self, code: str) -> None: ...

    def set_result(self, payload: object) -> None: ...

    def set_start_enabled(self, enabled: bool) -> None: ...

    def set_definitions_enabled(self, enabled: bool) -> None: ...

    def set_saved_definitions_open(self, opened: bool) -> None: ...


class WorkflowGraphPort(Protocol):
    @property
    def active(self) -> bool: ...

    @property
    def selected_scope_identity(self) -> ExecutionIdentity | None: ...

    @property
    def root_graph_request_identity(self) -> tuple[str, int, str] | None: ...

    @property
    def selected_scope_is_child(self) -> bool: ...

    @property
    def layout_request_identity(self) -> ExecutionLayoutRequestIdentity | None: ...

    def event_cursor(self, projection_version: int) -> int: ...

    def has_child_graph(self, definition_id: str, revision: int) -> bool: ...

    def is_child_graph_unavailable(self, definition_id: str, revision: int) -> bool: ...

    def clear_child_graph_unavailable_cache(self) -> None: ...

    def clear_child_graph_cache(self) -> None: ...

    def clear_child_graph_pending(self) -> None: ...

    @property
    def has_snapshot(self) -> bool: ...

    def set_loading(self, projection_version: int) -> None: ...

    def set_snapshot(
        self, workflow_id: str, payload: object, projection_version: int
    ) -> WorkflowGraphSnapshot | None: ...

    def set_events(
        self, projection_version: int, after_id: int, payload: object
    ) -> WorkflowGraphEvents | None: ...

    def set_child_graph(self, definition_id: str, revision: int, payload: object) -> bool: ...

    def set_child_graph_unavailable(self, definition_id: str, revision: int) -> None: ...

    def set_root_graph(self, definition_id: str, revision: int, payload: object) -> bool: ...

    def set_root_graph_unavailable(self, definition_id: str, revision: int) -> None: ...

    def has_root_graph(self, definition_id: str, revision: int) -> bool: ...

    def is_root_graph_unavailable(self, definition_id: str, revision: int) -> bool: ...

    def clear_root_graph_unavailable_cache(self) -> None: ...

    def set_execution_layout(
        self,
        identity: ExecutionLayoutRequestIdentity,
        layout_revision: int,
        layout: object,
    ) -> bool: ...

    def set_execution_layout_unavailable(
        self, identity: ExecutionLayoutRequestIdentity
    ) -> None: ...

    def set_execution_flow_direction(
        self, identity: ExecutionIdentity, flow_direction: str
    ) -> bool: ...

    def set_execution_flow_direction_unavailable(self, identity: ExecutionIdentity) -> None: ...

    def set_stale(self, projection_version: int, message: str) -> None: ...

    def set_error(self, projection_version: int, message: str) -> None: ...

    def clear_projection(self, projection_version: int) -> None: ...

    def clear(self) -> None: ...

    def show_schema(self, version: int) -> None: ...


class WorkflowStartSession(Protocol):
    @property
    def has_unknown_outcome(self) -> bool: ...

    def present(self) -> None: ...

    def hide(self) -> None: ...

    def set_retry_allowed(self, allowed: bool) -> None: ...

    def set_submission_enabled(self, allowed: bool) -> None: ...

    def confirm_console_exit(self) -> bool: ...

    def show_request_failure(
        self, code: str, *, outcome_unknown: bool, retry_allowed: bool
    ) -> None: ...

    def show_request_accepted(self) -> None: ...

    def force_close(self) -> None: ...


class WorkflowStartSessionFactory(Protocol):
    def open(
        self,
        allowed_roots: Sequence[str],
        on_submit: Callable[[str, object], None],
        on_closed: Callable[[WorkflowStartSession], None],
    ) -> WorkflowStartSession: ...


class WorkflowDefinitionPort(Protocol):
    @property
    def is_open(self) -> bool: ...

    def open(self) -> None: ...

    def close(self, *, force: bool = False) -> None: ...

    def notify_readiness_changed(self) -> None: ...

    def shutdown(self) -> None: ...


class WorkflowManagementClient(Protocol):
    @property
    def workflow_succeeded(self) -> object: ...

    @property
    def workflow_failed(self) -> object: ...

    def get_control_workflows(
        self,
        token: str,
        *,
        key: str,
        definition_id: str | None = None,
        revision: int | None = None,
        unassigned: bool = False,
    ) -> bool: ...

    def get_control_workflow_detail(self, workflow_id: str, token: str, *, key: str) -> bool: ...

    def get_control_workflow_result(self, workflow_id: str, token: str, *, key: str) -> bool: ...

    def get_control_workflow_tasks(
        self, workflow_id: str, token: str, *, key: str, projection_version: int
    ) -> bool: ...

    def get_control_workflow_task_events(
        self,
        workflow_id: str,
        token: str,
        *,
        after_id: int,
        limit: int,
        key: str,
        projection_version: int,
    ) -> bool: ...

    def get_control_workflow_definition_graph(
        self, definition_id: str, revision: int, token: str, *, key: str
    ) -> bool: ...

    def get_control_workflow_definition_layout(
        self, definition_id: str, revision: int, token: str, *, key: str
    ) -> bool: ...

    def get_control_workflow_definition_layout_revision(
        self, definition_id: str, revision: int, layout_revision: int, token: str, *, key: str
    ) -> bool: ...

    def post_control_workflow(
        self, token: str, payload: Mapping[str, object], *, key: str
    ) -> bool: ...

    def abort_workflow_request(self, key: str) -> None: ...


def _snapshot_scalar(value: object) -> WorkflowScalar:
    return value if value is None or isinstance(value, (str, int, float, bool)) else None


@dataclass(frozen=True)
class _WorkflowRequest:
    key: str
    kind: str
    epoch: int
    token: str = field(repr=False)
    selection_generation: int
    workflow_id: str | None = None
    projection_version: int | None = None
    after_id: int | None = None
    definition_id: str | None = None
    definition_revision: int | None = None
    execution_id: str | None = None
    graph_scope_generation: int | None = None
    layout_identity: ExecutionLayoutRequestIdentity | None = None
    flow_direction_identity: ExecutionIdentity | None = None


class WorkflowManagementController(QObject):
    """Owns Workflow run state and API request lifecycles independently of a view."""

    def __init__(
        self,
        client: WorkflowManagementClient,
        allowed_roots: Sequence[str],
        readiness_provider: Callable[[], tuple[bool, str | None]],
        view: WorkflowManagementViewPort,
        graph: WorkflowGraphPort,
        start_sessions: WorkflowStartSessionFactory,
        definitions: WorkflowDefinitionPort,
        parent: QObject | None = None,
        retain_graph_on_readiness_loss: bool = False,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._allowed_roots = tuple(allowed_roots)
        self._readiness_provider = readiness_provider
        self._view = view
        self._graph = graph
        self._start_sessions = start_sessions
        self._definitions = definitions
        self._retain_graph_on_readiness_loss = retain_graph_on_readiness_loss
        self._signal_connections: list[tuple[Any, Any]] = []
        self._timer = QTimer(self)
        self._timer.setInterval(3_000)
        self._timer.timeout.connect(self._refresh_if_ready)
        self._epoch = 0
        self._selection_generation = 0
        self._request_number = 0
        self._availability: tuple[bool, str | None] = (False, None)
        self._inflight: _WorkflowRequest | None = None
        self._selected_workflow_id: str | None = None
        self._pending_selected_workflow_id: str | None = None
        self._pending_detail_workflow_id: str | None = None
        self._manual_detail_refresh_id: str | None = None
        self._manual_result_refresh_id: str | None = None
        self._result_loaded_for: str | None = None
        self._workflows: tuple[WorkflowRunSummary, ...] = ()
        self._list_loaded = False
        self._detail: WorkflowDetailSnapshot | None = None
        self._status_message = ""
        self._active_start_dialog: WorkflowStartSession | None = None
        self._start_outcome: Literal["idle", "sending", "unknown", "failed", "accepted"] = "idle"
        self._start_retry_available = False
        self._auth_blocked_token: str | None = None
        self._graph_event_cursor = 0
        self._graph_run_id: str | None = None
        self._graph_projection_version = 2
        self._graph_scope_generation = 0
        self._graph_scope_identity: object | None = None
        self._layout_inflight: _WorkflowRequest | None = None
        self._layout_request_marker: tuple[str, int, int, ExecutionLayoutRequestIdentity] | None = (
            None
        )
        self._flow_direction_inflight: _WorkflowRequest | None = None
        self._flow_direction_request_marker: tuple[str, int, int, ExecutionIdentity] | None = None
        self._applying_graph_snapshot = False
        self._graph_terminal_complete = False
        self._graph_terminal_run_id: str | None = None
        self._shutdown = False
        self._display_active = False
        self._list_refresh_pending = False
        self._history_definition_id: str | None = None
        self._history_revision: int | None = None
        self._history_unassigned = False

    @property
    def timer(self) -> QTimer:
        return self._timer

    @property
    def has_inflight_request(self) -> bool:
        return self._inflight is not None

    @property
    def snapshot(self) -> WorkflowManagementSnapshot:
        request = self._inflight
        definitions_open = self._definitions.is_open
        return WorkflowManagementSnapshot(
            workflows=self._workflows,
            selected_workflow_id=self._selected_workflow_id,
            selection_generation=self._selection_generation,
            pending_selected_workflow_id=self._pending_selected_workflow_id,
            pending_detail_workflow_id=self._pending_detail_workflow_id,
            manual_detail_refresh_id=self._manual_detail_refresh_id,
            detail=self._detail,
            result_loaded_for=self._result_loaded_for,
            availability_ready=self._availability[0],
            epoch=self._epoch,
            authentication_blocked=self._auth_blocked_token == self._availability[1]
            and self._auth_blocked_token is not None,
            in_flight_kind=request.kind if request is not None else None,
            in_flight_key=request.key if request is not None else None,
            in_flight_workflow_id=request.workflow_id if request is not None else None,
            in_flight_epoch=request.epoch if request is not None else None,
            in_flight_selection_generation=(
                request.selection_generation if request is not None else None
            ),
            in_flight_projection_version=(
                request.projection_version if request is not None else None
            ),
            in_flight_after_id=request.after_id if request is not None else None,
            graph_run_id=self._graph_run_id,
            graph_projection_version=self._graph_projection_version,
            graph_event_cursor=self._graph_event_cursor,
            graph_scope_generation=self._graph_scope_generation,
            graph_scope_identity=self._graph.selected_scope_identity,
            graph_terminal_complete=self._graph_terminal_complete,
            graph_terminal_run_id=self._graph_terminal_run_id,
            display_active=self._display_active,
            definitions_open=definitions_open,
            start_session_open=self._active_start_dialog is not None,
            start_outcome=self._start_outcome,
            start_retry_available=self._start_retry_available,
            status_message=self._status_message,
            can_start=self._can_start(),
            can_open_definitions=self._can_open_definitions(),
        )

    def activate(self) -> None:
        if self._shutdown:
            return
        self._display_active = True
        self._layout_request_marker = None
        self._flow_direction_request_marker = None
        self._connect_client_signals()
        self.notify_readiness_changed()
        self._refresh_active(reset_authentication_block=False)

    def deactivate(self) -> None:
        if not self._display_active or self._shutdown:
            return
        self._display_active = False
        self._timer.stop()
        self._flow_direction_request_marker = None
        self._cancel_flow_direction_request()
        self._cancel_layout_request()
        request = self._inflight
        if request is not None and request.kind != "start":
            if request.kind == "list":
                self._list_refresh_pending = True
            elif request.kind in {"detail", "result"}:
                self._pending_detail_workflow_id = request.workflow_id
            self._cancel_inflight()
        if (
            request is not None
            and request.kind == "result"
            and self._view_flag("refresh_result_on_manual_refresh")
            and self._result_loaded_for == self._selected_workflow_id
        ):
            self._manual_result_refresh_id = self._selected_workflow_id
        if self._view_flag("refresh_detail_on_resume") and self._selected_workflow_id is not None:
            self._pending_detail_workflow_id = self._selected_workflow_id
        self._mark_read_feedback_stale(request)
        self._update_buttons()

    def close(self) -> None:
        """Handle a real V1 close, which invalidates reads and clears the selection."""
        if self._shutdown:
            return
        self._display_active = False
        self._timer.stop()
        self._disconnect_client_signals()
        self._epoch += 1
        self._cancel_inflight()
        self._selected_workflow_id = None
        self._detail = None
        self._workflows = ()
        self._list_loaded = False
        self._pending_selected_workflow_id = None
        self._pending_detail_workflow_id = None
        self._manual_detail_refresh_id = None
        self._manual_result_refresh_id = None
        self._result_loaded_for = None
        self._list_refresh_pending = False
        self._reset_graph_state(clear_widget=True)
        active = self._active_start_dialog
        if active is not None:
            active.force_close()
            self._active_start_dialog = None
        self._update_buttons()

    def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._definitions.shutdown()
        self._display_active = False
        self._timer.stop()
        self._epoch += 1
        self._cancel_inflight()
        self._pending_detail_workflow_id = None
        self._manual_detail_refresh_id = None
        self._manual_result_refresh_id = None
        active = self._active_start_dialog
        if active is not None:
            active.force_close()
            self._active_start_dialog = None
        self._reset_graph_state(clear_widget=True)
        self._disconnect_client_signals()

    def _connect_client_signals(self) -> None:
        if self._signal_connections:
            return
        for name, handler in (
            ("workflow_succeeded", self._on_workflow_succeeded),
            ("workflow_failed", self._on_workflow_failed),
        ):
            signal = getattr(self._client, name, None)
            connect = getattr(signal, "connect", None)
            if callable(connect):
                connect(handler)
                self._signal_connections.append((signal, handler))

    def _disconnect_client_signals(self) -> None:
        for signal, handler in self._signal_connections:
            disconnect = getattr(signal, "disconnect", None)
            if callable(disconnect):
                try:
                    disconnect(handler)
                except (RuntimeError, TypeError):
                    pass
        self._signal_connections.clear()

    def _sync_timer(self) -> None:
        if (
            self._shutdown
            or not self._display_active
            or not self._availability[0]
            or self._auth_blocked_token == self._availability[1]
            or self._definitions_block_run_management()
        ):
            self._timer.stop()
        elif not self._timer.isActive():
            self._timer.start()

    def _readiness_snapshot(self) -> tuple[bool, str | None]:
        ready, token = self._readiness_provider()
        has_token = isinstance(token, str) and bool(token.strip())
        return (bool(ready and has_token), token if ready and has_token else None)

    def _set_message(self, message: str) -> None:
        self._status_message = message
        self._view.set_message(message)

    def _view_flag(self, name: str) -> bool:
        return getattr(self._view, name, False) is True

    def _set_read_feedback(
        self,
        kind: str,
        state: str,
        *,
        message: str | None = None,
    ) -> bool:
        callback = getattr(self._view, "set_read_status", None)
        if not callable(callback):
            return False
        callback(kind, state, message=message)
        return True

    def _set_read_failure(self, kind: str, message: str) -> None:
        if not self._set_read_feedback(kind, "failed", message=message):
            self._set_message(message)

    def _mark_read_feedback_stale(self, cancelled_request: _WorkflowRequest | None = None) -> None:
        workflow_id = self._selected_workflow_id
        if workflow_id is None:
            return
        if self._detail is not None:
            self._set_read_feedback("detail", "stale")
        elif (
            cancelled_request is not None
            and cancelled_request.kind == "detail"
            and cancelled_request.workflow_id == workflow_id
        ):
            self._set_read_feedback("detail", "not_loaded")
        if self._result_loaded_for == workflow_id:
            self._set_read_feedback("result", "stale")
        elif (
            cancelled_request is not None
            and cancelled_request.kind == "result"
            and cancelled_request.workflow_id == workflow_id
        ):
            self._set_read_feedback("result", "not_loaded")

    def notify_readiness_changed(self) -> None:
        if self._shutdown:
            return
        snapshot = self._readiness_snapshot()
        if snapshot == self._availability:
            self._definitions.notify_readiness_changed()
            self._update_buttons()
            self._sync_timer()
            return
        old_token = self._availability[1]
        cancelled_request = self._inflight
        self._availability = snapshot
        self._layout_request_marker = None
        self._flow_direction_request_marker = None
        self._epoch += 1
        ready = snapshot[0]
        self._cancel_flow_direction_request()
        self._cancel_layout_request()
        self._cancel_inflight(
            notify_start_outcome=True,
            retry_allowed=ready,
        )
        if (
            cancelled_request is not None
            and cancelled_request.kind == "result"
            and self._view_flag("refresh_result_on_manual_refresh")
            and self._result_loaded_for == self._selected_workflow_id
        ):
            self._manual_result_refresh_id = self._selected_workflow_id
        if self._view_flag("refresh_detail_on_resume") and self._selected_workflow_id is not None:
            self._pending_detail_workflow_id = self._selected_workflow_id
        self._mark_read_feedback_stale(cancelled_request)
        previous_projection_version = self._graph_projection_version
        retain_graph = (
            self._retain_graph_on_readiness_loss
            and not ready
            and bool(getattr(self._graph, "has_snapshot", False))
        )
        self._reset_graph_state(clear_widget=not retain_graph)
        if retain_graph:
            self._graph.clear_child_graph_cache()
            self._graph.set_stale(
                previous_projection_version,
                tr("Bridge readiness changed; the previous execution graph is retained."),
            )
        if self._auth_blocked_token is not None and snapshot[1] != self._auth_blocked_token:
            self._auth_blocked_token = None
        self._view.set_bridge_ready(ready)
        if not ready:
            self._set_list_status("stale" if self._list_loaded else "unavailable")
        self._definitions.notify_readiness_changed()
        self._set_message(tr("Bridge ready for workflows") if ready else tr("Bridge unavailable"))
        self._update_buttons()
        self._sync_timer()
        active = self._active_start_dialog
        if active is not None and active.has_unknown_outcome:
            active.set_retry_allowed(ready)
        if ready and self._display_active and old_token != snapshot[1]:
            self._request_list()

    def refresh(self) -> None:
        self._layout_request_marker = None
        self._flow_direction_request_marker = None
        self._cancel_flow_direction_request()
        self._cancel_layout_request()
        self._refresh_active(reset_authentication_block=True)

    def _refresh_active(self, *, reset_authentication_block: bool) -> None:
        self.notify_readiness_changed()
        if not self._display_active:
            return
        if not self._availability[0]:
            self._set_message(tr("Bridge unavailable"))
            return
        if self._inflight is not None and self._inflight.kind in {
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
        }:
            self._cancel_inflight()
        self._graph.clear_child_graph_unavailable_cache()
        self._graph.clear_root_graph_unavailable_cache()
        self._graph_terminal_complete = False
        self._graph_terminal_run_id = None
        self._manual_detail_refresh_id = self._selected_workflow_id
        self._manual_result_refresh_id = (
            self._selected_workflow_id
            if self._view_flag("refresh_result_on_manual_refresh")
            else None
        )
        # This is an explicit user request. Authentication failures suppress polling,
        # while a manual refresh remains available after reviewing the message.
        if reset_authentication_block:
            self._auth_blocked_token = None
        self._list_refresh_pending = False
        self._sync_timer()
        self._request_list()

    def _refresh_if_ready(self) -> None:
        if self._shutdown or not self._display_active:
            self._timer.stop()
            return
        before = self._availability
        self.notify_readiness_changed()
        if self._availability[0] and before == self._availability:
            if self._inflight is not None:
                return
            self._request_list()

    def _request_list(self) -> None:
        if (
            not self._can_request()
            or self._inflight is not None
            or (
                self._active_start_dialog is not None and self._start_outcome in {"idle", "sending"}
            )
        ):
            return
        self._set_list_status("loading")
        definition_id = self._history_definition_id
        revision = self._history_revision

        def send(key: str, token: str) -> bool:
            if definition_id is not None and revision is not None:
                return self._client.get_control_workflows(
                    token, key=key, definition_id=definition_id, revision=revision
                )
            if self._history_unassigned:
                return self._client.get_control_workflows(token, key=key, unassigned=True)
            return self._client.get_control_workflows(token, key=key)

        self._send_request(
            "list",
            None,
            send,
        )

    def set_workflow_history_filter(
        self,
        definition_id: str | None,
        revision: int | None,
        *,
        unassigned: bool = False,
    ) -> None:
        if (definition_id is None) != (revision is None) or (
            unassigned and definition_id is not None
        ):
            raise ValueError("workflow history filter must identify a revision or unassigned runs")
        if definition_id is not None:
            try:
                if str(uuid.UUID(definition_id)) != definition_id:
                    raise ValueError
            except (ValueError, AttributeError):
                raise ValueError("workflow history definition ID is invalid") from None
            if type(revision) is not int or revision < 1:
                raise ValueError("workflow history revision is invalid")
        if type(unassigned) is not bool:
            raise ValueError("workflow unassigned filter must be a boolean")
        resolved = (definition_id, revision, unassigned)
        if resolved == (
            self._history_definition_id,
            self._history_revision,
            self._history_unassigned,
        ):
            return
        self._history_definition_id, self._history_revision, self._history_unassigned = resolved
        self._selection_generation += 1
        self._clear_workflow_selection()
        self._view.clear_detail()
        self._view.clear_result()
        self._view.set_workflows((), selected_workflow_id=None)
        set_selected = getattr(self._view, "set_selected_workflow_id", None)
        if callable(set_selected):
            set_selected(None)
        if self._inflight is not None and self._inflight.kind != "start":
            self._cancel_inflight()
        if self._inflight is not None:
            self._list_refresh_pending = True
            return
        if self._display_active:
            self._request_list()
        else:
            self._list_refresh_pending = True

    def _set_list_status(self, state: str, **details: object) -> None:
        callback = getattr(self._view, "set_list_status", None)
        if callable(callback):
            callback(state, **details)

    def _select_workflow(self, workflow_id: str) -> None:
        if workflow_id == self._selected_workflow_id:
            return
        self._selection_generation += 1
        self._selected_workflow_id = workflow_id
        self._detail = None
        self._view.clear_detail()
        self._view.clear_result()
        self._reset_graph_state(clear_widget=True)
        self._result_loaded_for = None
        self._manual_result_refresh_id = None
        if self._manual_detail_refresh_id != workflow_id:
            self._manual_detail_refresh_id = None
        if self._inflight is not None and self._inflight.kind in {
            "detail",
            "result",
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
        }:
            self._cancel_inflight()
        if self._inflight is None:
            self._pending_detail_workflow_id = None
            self._request_detail(workflow_id)
        else:
            self._pending_detail_workflow_id = workflow_id

    def _clear_workflow_selection(self) -> None:
        if (
            self._selected_workflow_id is None
            and self._pending_selected_workflow_id is None
            and self._pending_detail_workflow_id is None
            and self._manual_detail_refresh_id is None
            and self._result_loaded_for is None
        ):
            return
        self._selection_generation += 1
        self._selected_workflow_id = None
        self._detail = None
        self._view.clear_detail()
        self._view.clear_result()
        self._reset_graph_state(clear_widget=True)
        set_selected = getattr(self._view, "set_selected_workflow_id", None)
        if callable(set_selected):
            set_selected(None)
        self._pending_selected_workflow_id = None
        self._pending_detail_workflow_id = None
        self._manual_detail_refresh_id = None
        self._manual_result_refresh_id = None
        self._result_loaded_for = None
        if self._inflight is not None and self._inflight.kind in {
            "detail",
            "result",
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
        }:
            self._cancel_inflight()
        self._update_buttons()

    def _request_detail(self, workflow_id: str) -> None:
        if not self._can_request() or self._inflight is not None:
            return
        self._set_read_feedback("detail", "loading")
        self._send_request(
            "detail",
            workflow_id,
            lambda key, token: self._client.get_control_workflow_detail(
                workflow_id, token, key=key
            ),
        )

    def _request_detail_if_idle(self, workflow_id: str) -> None:
        if self._inflight is None:
            self._request_detail(workflow_id)

    def _request_selected_result(self) -> None:
        workflow_id = self._selected_workflow_id
        if workflow_id is not None:
            self._request_result(workflow_id)

    def _request_result(self, workflow_id: str) -> None:
        if self._inflight is not None and self._inflight.kind in {
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
        }:
            self._cancel_inflight()
        if not self._can_request() or self._inflight is not None:
            return
        self._set_read_feedback("result", "loading")
        self._send_request(
            "result",
            workflow_id,
            lambda key, token: self._client.get_control_workflow_result(
                workflow_id, token, key=key
            ),
        )

    def _on_graph_visibility_changed(self, active: bool) -> None:
        if not active:
            self._graph_scope_generation += 1
            self._layout_request_marker = None
            self._cancel_layout_request()
            if self._inflight is not None and self._inflight.kind in {
                "tasks",
                "task_events",
                "child_graph",
                "root_graph",
            }:
                self._cancel_inflight()
            clear_pending = getattr(self._graph, "clear_child_graph_pending", None)
            if callable(clear_pending):
                clear_pending()
            else:
                self._graph.clear_child_graph_cache()
            if bool(getattr(self._graph, "has_snapshot", False)):
                self._graph.set_stale(
                    self._graph_projection_version,
                    tr("Graph monitoring is paused while this view is hidden."),
                )
            return
        self._graph_terminal_complete = False
        self._request_graph_tasks()

    def _request_graph_tasks(self) -> None:
        workflow_id = self._selected_workflow_id
        if (
            workflow_id is None
            or not self._graph.active
            or self._active_start_dialog is not None
            or self._inflight is not None
            or not self._can_request()
            or self._graph_terminal_complete
        ):
            return
        version = self._graph_projection_version
        set_loading = getattr(self._graph, "set_loading", None)
        if callable(set_loading):
            set_loading(version)
        self._graph.show_schema(version)
        self._send_request(
            "tasks",
            workflow_id,
            lambda key, token: self._client.get_control_workflow_tasks(
                workflow_id, token, key=key, projection_version=version
            ),
            projection_version=version,
        )

    def _request_graph_events(self, workflow_id: str) -> None:
        if (
            workflow_id != self._selected_workflow_id
            or not self._graph.active
            or self._active_start_dialog is not None
            or self._inflight is not None
            or not self._can_request()
            or self._graph_terminal_complete
        ):
            return
        version = self._graph_projection_version
        after_id = self._graph.event_cursor(version)
        self._graph_event_cursor = after_id
        self._send_request(
            "task_events",
            workflow_id,
            lambda key, token: self._client.get_control_workflow_task_events(
                workflow_id,
                token,
                after_id=after_id,
                limit=100,
                key=key,
                projection_version=version,
            ),
            projection_version=version,
            after_id=after_id,
        )

    def _request_child_graph(self, definition_id: str, revision: int) -> None:
        identity = self._graph.selected_scope_identity
        if (
            identity is None
            or not self._graph.selected_scope_is_child
            or (identity.definition_id, identity.definition_revision) != (definition_id, revision)
            or self._graph.has_child_graph(definition_id, revision)
            or self._graph.is_child_graph_unavailable(definition_id, revision)
            or self._selected_workflow_id is None
            or not self._graph.active
            or not self._can_request()
        ):
            return
        if self._inflight is not None:
            if self._inflight.kind == "child_graph":
                if (
                    self._inflight.workflow_id == self._selected_workflow_id
                    and self._inflight.definition_id == definition_id
                    and self._inflight.definition_revision == revision
                    and self._inflight.graph_scope_generation == self._graph_scope_generation
                ):
                    return
                self._cancel_inflight()
            else:
                return
        method = getattr(self._client, "get_control_workflow_definition_graph", None)
        if not callable(method):
            self._graph.set_child_graph_unavailable(definition_id, revision)
            return
        self._send_request(
            "child_graph",
            self._selected_workflow_id,
            lambda key, token: method(definition_id, revision, token, key=key),
            definition_id=definition_id,
            definition_revision=revision,
            graph_scope_generation=self._graph_scope_generation,
        )

    def _request_selected_execution_layout(self) -> bool:
        self._request_selected_execution_flow_direction()
        if (
            self._graph_projection_version != 2
            or self._selected_workflow_id is None
            or not self._graph.active
            or not self._can_request()
            or self._layout_inflight is not None
        ):
            return False
        identity = getattr(self._graph, "layout_request_identity", None)
        if not isinstance(identity, ExecutionLayoutRequestIdentity):
            return False
        marker = (
            self._selected_workflow_id,
            self._selection_generation,
            self._graph_scope_generation,
            identity,
        )
        if marker == self._layout_request_marker:
            return False
        self._layout_request_marker = marker
        if identity.source == "unavailable":
            unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
            if callable(unavailable):
                unavailable(identity)
            return False
        if identity.source == "pinned":
            method = getattr(self._client, "get_control_workflow_definition_layout_revision", None)
            if not callable(method) or identity.layout_revision is None:
                unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
                if callable(unavailable):
                    unavailable(identity)
                return False
            layout_method = cast(Callable[..., bool], method)

            def send(key: str, token: str) -> bool:
                return layout_method(
                    identity.definition_id,
                    identity.definition_revision,
                    identity.layout_revision,
                    token,
                    key=key,
                )
        else:
            method = getattr(self._client, "get_control_workflow_definition_layout", None)
            if not callable(method):
                unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
                if callable(unavailable):
                    unavailable(identity)
                return False
            layout_method = cast(Callable[..., bool], method)

            def send(key: str, token: str) -> bool:
                return layout_method(
                    identity.definition_id,
                    identity.definition_revision,
                    token,
                    key=key,
                )

        self._send_request(
            "layout",
            self._selected_workflow_id,
            send,
            definition_id=identity.definition_id,
            definition_revision=identity.definition_revision,
            execution_id=identity.execution_id,
            graph_scope_generation=self._graph_scope_generation,
            layout_identity=identity,
        )
        return True

    def _request_selected_execution_flow_direction(self) -> bool:
        if (
            self._graph_projection_version != 2
            or self._selected_workflow_id is None
            or not self._graph.active
            or not self._can_request()
            or self._flow_direction_inflight is not None
        ):
            return False
        identity = self._graph.selected_scope_identity
        if not isinstance(identity, ExecutionIdentity):
            return False
        marker = (
            self._selected_workflow_id,
            self._selection_generation,
            self._graph_scope_generation,
            identity,
        )
        if marker == self._flow_direction_request_marker:
            return False
        self._flow_direction_request_marker = marker
        method = getattr(self._client, "get_control_workflow_definition_flow_direction", None)
        if not callable(method):
            unavailable = getattr(self._graph, "set_execution_flow_direction_unavailable", None)
            if callable(unavailable):
                unavailable(identity)
            return False
        self._send_request(
            "flow_direction",
            self._selected_workflow_id,
            lambda key, token: method(identity.definition_id, token, key=key),
            definition_id=identity.definition_id,
            definition_revision=identity.definition_revision,
            execution_id=identity.execution_id,
            graph_scope_generation=self._graph_scope_generation,
            flow_direction_identity=identity,
        )
        return True

    def _on_execution_scope_changed(self, _identity: object) -> None:
        if _identity == self._graph_scope_identity:
            return
        self._graph.clear_child_graph_unavailable_cache()
        self._graph.clear_root_graph_unavailable_cache()
        self._graph_scope_identity = _identity
        self._graph_scope_generation += 1
        self._layout_request_marker = None
        self._flow_direction_request_marker = None
        self._cancel_flow_direction_request()
        self._cancel_layout_request()
        if self._inflight is not None and self._inflight.kind in {"child_graph", "root_graph"}:
            cancelled_kind = self._inflight.kind
            self._cancel_inflight()
            if cancelled_kind == "child_graph":
                clear_pending = getattr(self._graph, "clear_child_graph_pending", None)
                if callable(clear_pending):
                    clear_pending()
        if not self._applying_graph_snapshot:
            self._request_selected_execution_layout()
            self._request_selected_definition_graph()

    def _request_selected_child_graph(self) -> None:
        if not self._graph.selected_scope_is_child:
            return
        identity = self._graph.selected_scope_identity
        if identity is not None:
            self._request_child_graph(identity.definition_id, identity.definition_revision)

    def _request_selected_root_graph(self) -> None:
        if self._graph.selected_scope_is_child:
            return
        identity = self._graph.root_graph_request_identity
        if identity is not None:
            self._request_root_graph(identity[0], identity[1], identity[2])

    def _request_selected_definition_graph(self) -> None:
        if self._graph.selected_scope_is_child:
            self._request_selected_child_graph()
        else:
            self._request_selected_root_graph()

    def _request_root_graph(self, definition_id: str, revision: int, execution_id: str) -> None:
        identity = self._graph.root_graph_request_identity
        if (
            identity != (definition_id, revision, execution_id)
            or self._graph.has_root_graph(definition_id, revision)
            or self._graph.is_root_graph_unavailable(definition_id, revision)
            or self._selected_workflow_id is None
            or not self._graph.active
            or not self._can_request()
        ):
            return
        if self._inflight is not None:
            if self._inflight.kind == "root_graph":
                if (
                    self._inflight.workflow_id == self._selected_workflow_id
                    and self._inflight.definition_id == definition_id
                    and self._inflight.definition_revision == revision
                    and self._inflight.execution_id == execution_id
                    and self._inflight.graph_scope_generation == self._graph_scope_generation
                ):
                    return
                self._cancel_inflight()
            else:
                return
        method = getattr(self._client, "get_control_workflow_definition_graph", None)
        if not callable(method):
            self._graph.set_root_graph_unavailable(definition_id, revision)
            return
        self._send_request(
            "root_graph",
            self._selected_workflow_id,
            lambda key, token: method(definition_id, revision, token, key=key),
            definition_id=definition_id,
            definition_revision=revision,
            execution_id=execution_id,
            graph_scope_generation=self._graph_scope_generation,
        )

    def _reload_graph_events(self) -> None:
        workflow_id = self._selected_workflow_id
        self._graph_terminal_complete = False
        self._graph_event_cursor = 0
        if workflow_id is not None and self._graph.active:
            self._request_graph_events(workflow_id)

    def _reset_graph_state(self, *, clear_widget: bool) -> None:
        self._cancel_layout_request()
        self._cancel_flow_direction_request()
        self._flow_direction_request_marker = None
        self._graph_event_cursor = 0
        self._graph_run_id = None
        self._graph_projection_version = 2
        self._graph_scope_generation += 1
        self._graph_scope_identity = None
        self._graph_terminal_complete = False
        self._graph_terminal_run_id = None
        if clear_widget:
            self._graph.clear()
            self._graph.show_schema(1)

    def _send_request(
        self,
        kind: str,
        workflow_id: str | None,
        send: Callable[[str, str], bool],
        *,
        projection_version: int | None = None,
        after_id: int | None = None,
        definition_id: str | None = None,
        definition_revision: int | None = None,
        execution_id: str | None = None,
        graph_scope_generation: int | None = None,
        layout_identity: ExecutionLayoutRequestIdentity | None = None,
        flow_direction_identity: ExecutionIdentity | None = None,
    ) -> None:
        token = self._availability[1]
        if not isinstance(token, str) or not token.strip() or not self._can_request():
            return
        self._request_number += 1
        key = f"workflows:{kind}:{self._request_number}"
        request = _WorkflowRequest(
            key=key,
            kind=kind,
            epoch=self._epoch,
            token=token,
            selection_generation=self._selection_generation,
            workflow_id=workflow_id,
            projection_version=projection_version,
            after_id=after_id,
            definition_id=definition_id,
            definition_revision=definition_revision,
            execution_id=execution_id,
            graph_scope_generation=graph_scope_generation,
            layout_identity=layout_identity,
            flow_direction_identity=flow_direction_identity,
        )
        layout_request = kind == "layout"
        flow_direction_request = kind == "flow_direction"
        if layout_request:
            self._layout_inflight = request
        elif flow_direction_request:
            self._flow_direction_inflight = request
        else:
            self._inflight = request
        self._update_buttons()
        accepted = send(key, token)
        request_is_inflight = (
            self._layout_inflight == request
            if layout_request
            else (
                self._flow_direction_inflight == request
                if flow_direction_request
                else self._inflight == request
            )
        )
        if not accepted and request_is_inflight:
            if layout_request:
                self._layout_inflight = None
            elif flow_direction_request:
                self._flow_direction_inflight = None
            else:
                self._inflight = None
            message = workflow_error_message("invalid_request")
            if kind == "detail" and workflow_id is not None:
                if self._view_flag("retry_failed_detail_on_list_poll"):
                    self._pending_detail_workflow_id = workflow_id
                self._set_read_failure("detail", message)
            elif kind == "result":
                self._set_read_failure("result", message)
            elif kind in {"tasks", "task_events"}:
                self._graph.set_error(
                    projection_version or self._graph_projection_version,
                    message,
                )
            elif kind == "child_graph":
                if definition_id is not None and definition_revision is not None:
                    self._graph.set_child_graph_unavailable(definition_id, definition_revision)
                self._graph.set_stale(2, message)
            elif kind == "root_graph":
                if definition_id is not None and definition_revision is not None:
                    self._graph.set_root_graph_unavailable(definition_id, definition_revision)
                self._graph.set_stale(2, message)
            elif kind == "layout":
                if layout_identity is not None:
                    unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
                    if callable(unavailable):
                        unavailable(layout_identity)
            elif kind == "flow_direction" and flow_direction_identity is not None:
                unavailable = getattr(self._graph, "set_execution_flow_direction_unavailable", None)
                if callable(unavailable):
                    unavailable(flow_direction_identity)
            else:
                self._set_message(message)
            if kind == "list":
                self._set_list_status("failed", message=message)
            self._update_buttons()

    def _can_request(self) -> bool:
        ready, token = self._readiness_snapshot()
        return (
            not self._shutdown
            and self._display_active
            and ready
            and isinstance(token, str)
            and token == self._availability[1]
            and self._auth_blocked_token != token
            and not self._definitions_block_run_management()
        )

    def _definitions_block_run_management(self) -> bool:
        return (
            self._definitions.is_open
            and getattr(self._view, "allow_parallel_definition_requests", False) is not True
        )

    def _request_is_current(self, request: _WorkflowRequest) -> bool:
        ready, token = self._readiness_snapshot()
        if self._shutdown or not ready or token != request.token or request.epoch != self._epoch:
            return False
        if request.kind == "start":
            return self._active_start_dialog is not None
        if not self._display_active or self._definitions_block_run_management():
            return False
        if request.kind in {
            "detail",
            "result",
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
            "layout",
            "flow_direction",
        }:
            if (
                request.kind
                in {
                    "tasks",
                    "task_events",
                    "child_graph",
                    "root_graph",
                    "layout",
                    "flow_direction",
                }
                and not self._graph.active
            ):
                return False
            if request.kind == "child_graph":
                identity = self._graph.selected_scope_identity
                return (
                    request.selection_generation == self._selection_generation
                    and request.workflow_id == self._selected_workflow_id
                    and request.graph_scope_generation == self._graph_scope_generation
                    and identity is not None
                    and (identity.definition_id, identity.definition_revision)
                    == (request.definition_id, request.definition_revision)
                )
            if request.kind == "root_graph":
                return (
                    request.selection_generation == self._selection_generation
                    and request.workflow_id == self._selected_workflow_id
                    and request.graph_scope_generation == self._graph_scope_generation
                    and self._graph.root_graph_request_identity
                    == (
                        request.definition_id,
                        request.definition_revision,
                        request.execution_id,
                    )
                )
            if request.kind == "layout":
                return (
                    request.selection_generation == self._selection_generation
                    and request.workflow_id == self._selected_workflow_id
                    and request.graph_scope_generation == self._graph_scope_generation
                    and getattr(self._graph, "layout_request_identity", None)
                    == request.layout_identity
                )
            if request.kind == "flow_direction":
                return (
                    request.selection_generation == self._selection_generation
                    and request.workflow_id == self._selected_workflow_id
                    and request.graph_scope_generation == self._graph_scope_generation
                    and self._graph.selected_scope_identity == request.flow_direction_identity
                )
            return (
                request.selection_generation == self._selection_generation
                and request.workflow_id == self._selected_workflow_id
            )
        return True

    def _on_workflow_succeeded(self, key: str, status_code: int, payload: object) -> None:
        flow_direction_request = self._flow_direction_inflight
        if flow_direction_request is not None and flow_direction_request.key == key:
            self._flow_direction_inflight = None
            self._update_buttons()
            if self._request_is_current(flow_direction_request):
                self._apply_execution_flow_direction(flow_direction_request, payload)
            return
        layout_request = self._layout_inflight
        if layout_request is not None and layout_request.key == key:
            self._layout_inflight = None
            self._update_buttons()
            if self._request_is_current(layout_request):
                self._apply_execution_layout(layout_request, payload)
            return
        request = self._inflight
        if request is None or request.key != key:
            return
        self._inflight = None
        self._update_buttons()
        if not self._request_is_current(request):
            if request.kind == "layout":
                self._request_selected_execution_layout()
                if self._inflight is None:
                    self._request_selected_definition_graph()
            return
        if request.kind == "list":
            self._apply_workflow_list(payload)
        elif request.kind == "detail":
            self._apply_workflow_detail(request, payload)
        elif request.kind == "result":
            self._apply_workflow_result(request, status_code, payload)
        elif request.kind == "tasks":
            self._apply_workflow_tasks(request, payload)
        elif request.kind == "task_events":
            self._apply_workflow_task_events(request, payload)
        elif request.kind == "child_graph":
            self._apply_child_graph(request, payload)
        elif request.kind == "root_graph":
            self._apply_root_graph(request, payload)
        elif request.kind == "layout":
            self._apply_execution_layout(request, payload)
        elif request.kind == "start":
            self._apply_start_response(payload)
        if self._graph.active:
            self._request_selected_execution_layout()
        if self._inflight is None and self._graph.active:
            self._request_selected_definition_graph()

    def _apply_workflow_list(self, payload: object) -> None:
        rows_value = payload.get("workflows") if isinstance(payload, Mapping) else None
        if not isinstance(rows_value, list):
            message = workflow_error_message("invalid_json")
            self._set_list_status("failed", message=message)
            self._set_message(message)
            return
        rows: list[WorkflowRunSummary] = []
        seen_ids: set[str] = set()
        for row in rows_value[:50]:
            if not isinstance(row, Mapping):
                continue
            workflow_id = row.get("workflow_id")
            if not isinstance(workflow_id, str) or workflow_id in seen_ids:
                continue
            seen_ids.add(workflow_id)
            summary = WorkflowRunSummary.from_payload(row)
            rows.append(summary)
        frozen_rows = tuple(rows)
        self._workflows = frozen_rows
        self._list_loaded = True
        pending_detail_id = self._pending_detail_workflow_id
        self._pending_detail_workflow_id = None
        manual_detail_id = self._manual_detail_refresh_id
        self._manual_detail_refresh_id = None
        selected = self._pending_selected_workflow_id or self._selected_workflow_id
        self._pending_selected_workflow_id = None
        update = self._view.set_workflows(
            tuple(row.view_mapping() for row in frozen_rows),
            selected_workflow_id=selected,
        )
        selected_row_changed = update.selected_row_changed
        selected_after_update = update.selected_workflow_id
        if selected_after_update is None:
            self._clear_workflow_selection()
        elif selected_after_update != self._selected_workflow_id:
            self._select_workflow(selected_after_update)
        if selected_after_update is not None and (
            selected_row_changed
            or selected_after_update == pending_detail_id
            or selected_after_update == manual_detail_id
        ):
            self._request_detail_if_idle(selected_after_update)
        truncated = isinstance(payload, Mapping) and payload.get("truncated") is True
        self._list_refresh_pending = False
        self._set_message(
            tr("Showing the newest 50 workflows") if truncated else tr("Workflow list updated")
        )
        self._set_list_status(
            "loaded" if frozen_rows else "empty",
            count=len(frozen_rows),
            truncated=truncated,
        )
        if self._inflight is None and self._pending_detail_workflow_id is None:
            self._request_graph_tasks()

    def _apply_workflow_detail(self, request: _WorkflowRequest, payload: object) -> None:
        if not isinstance(payload, Mapping) or payload.get("workflow_id") != request.workflow_id:
            message = workflow_error_message("invalid_json")
            if request.workflow_id is not None and self._view_flag(
                "retry_failed_detail_on_list_poll"
            ):
                self._pending_detail_workflow_id = request.workflow_id
            self._set_read_failure("detail", message)
            return
        try:
            detail = WorkflowDetailSnapshot.from_payload(payload)
        except ValueError:
            message = workflow_error_message("invalid_json")
            if request.workflow_id is not None and self._view_flag(
                "retry_failed_detail_on_list_poll"
            ):
                self._pending_detail_workflow_id = request.workflow_id
            self._set_read_failure("detail", message)
            return
        summary = next(
            (row for row in self._workflows if row.workflow_id == detail.workflow_id),
            None,
        )
        summary_has_version = summary is not None and isinstance(summary.status_version, str)
        detail_has_version = isinstance(detail.status_version, str)
        run_identity_matches = (
            summary is not None
            and isinstance(summary.run_id, str)
            and isinstance(detail.run_id, str)
            and summary.run_id == detail.run_id
        )
        if (
            summary is not None
            and isinstance(summary.run_id, str)
            and isinstance(detail.run_id, str)
            and summary.run_id != detail.run_id
        ):
            self._pending_detail_workflow_id = detail.workflow_id
            return
        if (
            summary is not None
            and summary_has_version
            and detail_has_version
            and summary.status_version != detail.status_version
        ):
            self._pending_detail_workflow_id = detail.workflow_id
            return
        if summary_has_version and not detail_has_version and not run_identity_matches:
            self._pending_detail_workflow_id = detail.workflow_id
            return
        run_id = payload.get("run_id")
        if (
            isinstance(run_id, str)
            and self._graph_run_id is not None
            and run_id != self._graph_run_id
        ):
            self._reset_graph_state(clear_widget=True)
        self._detail = detail
        self._share_detail_status_with_list(detail)
        self._view.set_detail(detail)
        self._set_read_feedback("detail", "success")
        status = detail.status
        force_result_refresh = self._manual_result_refresh_id == request.workflow_id
        self._manual_result_refresh_id = None
        if status == "succeeded" and (
            request.workflow_id != self._result_loaded_for or force_result_refresh
        ):
            self._request_result(request.workflow_id or "")
        if self._inflight is None and request.workflow_id is not None:
            self._request_graph_tasks()

    def _share_detail_status_with_list(self, detail: WorkflowDetailSnapshot) -> None:
        if not isinstance(detail.run_id, str) or not detail.run_id:
            return
        for index, row in enumerate(self._workflows):
            if row.workflow_id != detail.workflow_id or row.run_id != detail.run_id:
                continue
            matching_version = (
                isinstance(detail.status_version, str)
                and bool(detail.status_version)
                and row.status_version == detail.status_version
            )
            if not matching_version and detail.terminal is not True:
                continue
            updated = replace(
                row,
                status=detail.status,
                business_status=detail.business_status,
                status_verified=True,
            )
            if updated == row:
                return
            workflows = list(self._workflows)
            workflows[index] = updated
            self._workflows = tuple(workflows)
            self._view.set_workflows(
                tuple(summary.view_mapping() for summary in self._workflows),
                selected_workflow_id=self._selected_workflow_id,
            )
            return

    def _apply_workflow_result(
        self,
        request: _WorkflowRequest,
        status_code: int,
        payload: object,
    ) -> None:
        if status_code == 202:
            message = workflow_error_message("workflow_in_progress")
            if not self._set_read_feedback("result", "loading", message=message):
                self._set_message(message)
            if request.workflow_id is not None:
                self._request_graph_tasks()
            return
        if not isinstance(payload, Mapping):
            self._set_read_failure("result", workflow_error_message("invalid_json"))
            return
        self._view.set_result(payload)
        self._result_loaded_for = request.workflow_id
        if not self._set_read_feedback("result", "success"):
            self._set_message(tr("Workflow result updated"))
        if request.workflow_id is not None:
            self._request_graph_tasks()

    def _apply_workflow_tasks(self, request: _WorkflowRequest, payload: object) -> None:
        workflow_id = request.workflow_id
        if workflow_id is None or not isinstance(payload, Mapping):
            self._graph.set_error(2, workflow_error_message("invalid_response"))
            return
        schema_version = payload.get("schema_version")
        if request.projection_version == 2 and schema_version == 2:
            self._applying_graph_snapshot = True
            try:
                snapshot = self._graph.set_snapshot(workflow_id, payload, 2)
            finally:
                self._applying_graph_snapshot = False
            if snapshot is None:
                return
            self._graph.show_schema(2)
            if self._graph_run_id != snapshot.run_id:
                self._graph_run_id = snapshot.run_id
                self._graph_event_cursor = 0
                self._graph_terminal_complete = False
            self._graph_terminal_run_id = (
                snapshot.run_id
                if snapshot.workflow_status in {"succeeded", "failed", "failed_to_start"}
                else None
            )
            if self._inflight is None:
                self._request_graph_events(workflow_id)
            return
        if schema_version == 1:
            if request.projection_version == 2:
                # Current servers intentionally negotiate schema 1 for legacy and strict v2 runs.
                self._graph_projection_version = 1
                self._graph.clear_projection(2)
            snapshot = self._graph.set_snapshot(workflow_id, payload, 1)
            if snapshot is None:
                return
            self._graph.show_schema(1)
            run_id = snapshot.run_id
            if self._graph_run_id != run_id:
                self._graph_event_cursor = self._graph.event_cursor(1)
                self._graph_run_id = run_id
            self._request_graph_events(workflow_id)
            return
        if type(schema_version) is int and schema_version not in {1, 2}:
            self._graph.set_error(2, tr("This execution graph schema is unsupported."))
        else:
            self._graph.set_error(2, workflow_error_message("invalid_response"))

    def _apply_workflow_task_events(self, request: _WorkflowRequest, payload: object) -> None:
        workflow_id = request.workflow_id
        if workflow_id is None:
            return
        if request.projection_version == 2:
            if isinstance(payload, Mapping) and payload.get("schema_version") == 1:
                self._fall_back_to_schema1(workflow_id)
                return
            after_id = request.after_id
            if after_id is None:
                self._graph.set_error(2, workflow_error_message("invalid_response"))
                return
            page = self._graph.set_events(2, after_id, payload)
            if page is None:
                return
            self._graph_event_cursor = page.cursor
            if (
                self._graph_terminal_run_id == self._graph_run_id
                and page.coverage != "unavailable"
                and not page.has_more
                and not page.retry_pending
                and not page.reset_required
                and not page.truncated
            ):
                self._graph_terminal_complete = True
            return
        page = self._graph.set_events(1, request.after_id or 0, payload)
        if page is None:
            self._graph.set_error(1, workflow_error_message("invalid_response"))
            return
        self._graph_event_cursor = page.cursor

    def _apply_child_graph(self, request: _WorkflowRequest, payload: object) -> None:
        definition_id = request.definition_id
        revision = request.definition_revision
        if definition_id is None or revision is None:
            return
        if not self._graph.set_child_graph(definition_id, revision, payload):
            self._graph.set_child_graph_unavailable(definition_id, revision)
        if self._inflight is None and request.workflow_id is not None:
            self._request_graph_events(request.workflow_id)

    def _apply_root_graph(self, request: _WorkflowRequest, payload: object) -> None:
        definition_id = request.definition_id
        revision = request.definition_revision
        if definition_id is None or revision is None:
            return
        if not self._graph.set_root_graph(definition_id, revision, payload):
            self._graph.set_root_graph_unavailable(definition_id, revision)
        if self._inflight is None and request.workflow_id is not None:
            self._request_graph_events(request.workflow_id)

    def _apply_execution_layout(self, request: _WorkflowRequest, payload: object) -> None:
        identity = request.layout_identity
        if identity is None:
            return
        if (
            not isinstance(payload, Mapping)
            or payload.get("definition_id") != identity.definition_id
            or type(payload.get("definition_revision")) is not int
            or payload.get("definition_revision") != identity.definition_revision
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or not isinstance(payload.get("layout"), Mapping)
        ):
            unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
            if callable(unavailable):
                unavailable(identity)
            return
        layout_revision = payload.get("layout_revision")
        if (
            type(layout_revision) is not int
            or layout_revision < 0
            or (identity.source == "pinned" and layout_revision != identity.layout_revision)
        ):
            unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
            if callable(unavailable):
                unavailable(identity)
            return
        apply_layout = getattr(self._graph, "set_execution_layout", None)
        applied = bool(
            callable(apply_layout)
            and apply_layout(
                identity,
                layout_revision,
                payload["layout"],
            )
        )
        if not applied:
            unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
            if callable(unavailable):
                unavailable(identity)

    def _apply_execution_flow_direction(self, request: _WorkflowRequest, payload: object) -> None:
        identity = request.flow_direction_identity
        if identity is None:
            return
        direction = payload.get("flow_direction") if isinstance(payload, Mapping) else None
        valid = (
            isinstance(payload, Mapping)
            and payload.get("definition_id") == identity.definition_id
            and type(payload.get("version")) is int
            and payload["version"] >= 0
            and isinstance(direction, str)
            and direction in {"top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top"}
        )
        apply_direction = getattr(self._graph, "set_execution_flow_direction", None)
        if not valid or not callable(apply_direction) or not apply_direction(identity, direction):
            unavailable = getattr(self._graph, "set_execution_flow_direction_unavailable", None)
            if callable(unavailable):
                unavailable(identity)

    def _fall_back_to_schema1(self, workflow_id: str | None) -> None:
        if self._graph_projection_version != 2 or workflow_id is None:
            return
        self._graph_projection_version = 1
        self._graph_event_cursor = 0
        self._graph_terminal_complete = False
        self._graph.clear()
        self._graph.show_schema(1)
        self._request_graph_tasks()

    def _on_workflow_failed(self, key: str, status_code: int, code: str) -> None:
        flow_direction_request = self._flow_direction_inflight
        if flow_direction_request is not None and flow_direction_request.key == key:
            self._flow_direction_inflight = None
            if self._request_is_current(flow_direction_request):
                unavailable = getattr(self._graph, "set_execution_flow_direction_unavailable", None)
                if flow_direction_request.flow_direction_identity is not None and callable(
                    unavailable
                ):
                    unavailable(flow_direction_request.flow_direction_identity)
            self._update_buttons()
            return
        layout_request = self._layout_inflight
        if layout_request is not None and layout_request.key == key:
            self._layout_inflight = None
            if self._request_is_current(layout_request):
                unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
                if layout_request.layout_identity is not None and callable(unavailable):
                    unavailable(layout_request.layout_identity)
            self._update_buttons()
            return
        request = self._inflight
        if request is None or request.key != key:
            return
        self._inflight = None
        if not self._request_is_current(request):
            self._update_buttons()
            if request.kind == "layout":
                self._request_selected_execution_layout()
                if self._inflight is None:
                    self._request_selected_definition_graph()
            return
        if code == "forbidden" or status_code == 403:
            self._auth_blocked_token = request.token
        if (
            request.kind in {"tasks", "task_events"}
            and request.projection_version == 2
            and status_code == 400
            and code == "invalid_query"
        ):
            self._fall_back_to_schema1(request.workflow_id)
            return
        message = workflow_error_message(code)
        if request.kind == "list":
            self._set_list_status("failed", message=message)
            self._set_message(message)
        elif request.kind in {"tasks", "task_events"}:
            if code == "forbidden" or status_code == 403:
                self._reset_graph_state(clear_widget=True)
            self._graph.set_stale(self._graph_projection_version, message)
        elif request.kind == "child_graph":
            if request.definition_id is not None and request.definition_revision is not None:
                self._graph.set_child_graph_unavailable(
                    request.definition_id, request.definition_revision
                )
            self._graph.set_stale(2, message)
            if request.workflow_id is not None and self._inflight is None:
                self._request_graph_events(request.workflow_id)
        elif request.kind == "root_graph":
            if request.definition_id is not None and request.definition_revision is not None:
                self._graph.set_root_graph_unavailable(
                    request.definition_id, request.definition_revision
                )
            self._graph.set_stale(2, message)
            if request.workflow_id is not None and self._inflight is None:
                self._request_graph_events(request.workflow_id)
        elif request.kind == "layout":
            if request.layout_identity is not None:
                unavailable = getattr(self._graph, "set_execution_layout_unavailable", None)
                if callable(unavailable):
                    unavailable(request.layout_identity)
        elif request.kind == "detail" and isinstance(request.workflow_id, str):
            if self._view_flag("retry_failed_detail_on_list_poll"):
                self._pending_detail_workflow_id = request.workflow_id
            if not self._set_read_feedback("detail", "failed", message=message):
                self._view.set_error_classification(code)
                self._set_message(message)
        elif request.kind == "result":
            if not self._set_read_feedback("result", "failed", message=message):
                self._set_message(message)
                self._view.set_error_classification(code)
        elif request.kind == "start" and self._active_start_dialog is not None:
            outcome_unknown = (
                code
                in {"timeout", "network_error", "invalid_response", "invalid_json", "http_error"}
                or status_code >= 500
            )
            retry_allowed = status_code != 403 and code != "forbidden"
            self._start_outcome = "unknown" if outcome_unknown else "failed"
            self._start_retry_available = retry_allowed
            self._active_start_dialog.show_request_failure(
                code,
                outcome_unknown=outcome_unknown,
                retry_allowed=retry_allowed,
            )
            if outcome_unknown:
                self._set_message(tr("Workflow start result is unknown"))
            else:
                self._set_message(message)
        else:
            self._set_message(message)
        self._update_buttons()
        self._sync_timer()

    def _start_new_workflow(self) -> None:
        self.notify_readiness_changed()
        if self._definitions_block_run_management():
            self._set_message(tr("Close saved definitions before starting a run"))
            return
        if self._inflight is not None and self._inflight.kind in {
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
        }:
            self._cancel_inflight()
        if self._inflight is not None:
            self._set_message(tr("A workflow request is already in progress"))
            return
        if not self._availability[0] or self._auth_blocked_token == self._availability[1]:
            self._set_message(tr("Bridge unavailable"))
            return
        active = self._active_start_dialog
        if active is not None:
            active.present()
            return
        self._start_outcome = "idle"
        self._start_retry_available = False
        self._active_start_dialog = self._start_sessions.open(
            self._allowed_roots,
            self._submit_workflow,
            self._forget_start_dialog,
        )
        self._update_buttons()

    def _open_saved_definitions(self) -> None:
        self.notify_readiness_changed()
        if self._active_start_dialog is not None or (
            self._inflight is not None and self._inflight.kind == "start"
        ):
            self._set_message(tr("Close the new run dialog before opening definitions"))
            return
        self._definitions.open()

    def definitions_opened(self) -> None:
        self._view.set_saved_definitions_open(True)
        self._timer.stop()
        self._layout_request_marker = None
        self._flow_direction_request_marker = None
        self._cancel_flow_direction_request()
        self._cancel_layout_request()
        if self._inflight is not None and self._inflight.kind != "start":
            if self._inflight.kind in {"detail", "result"}:
                self._pending_detail_workflow_id = self._inflight.workflow_id
            self._list_refresh_pending = True
            self._cancel_inflight()
        self._update_buttons()

    def definitions_closed(self) -> None:
        self._view.set_saved_definitions_open(False)
        self._sync_timer()
        self._request_selected_execution_layout()
        self._request_selected_definition_graph()
        self._update_buttons()
        if self._list_refresh_pending and self._display_active:
            self._request_list()

    def saved_run_accepted(self, workflow_id: str) -> None:
        self._pending_selected_workflow_id = workflow_id
        self._definitions.close()
        if self._display_active:
            self._request_list()

    def _submit_workflow(self, request_id: str, payload: object) -> None:
        session = self._active_start_dialog
        if session is None or not isinstance(payload, Mapping):
            return
        if self._inflight is not None and self._inflight.kind in {
            "tasks",
            "task_events",
            "child_graph",
            "root_graph",
        }:
            self._cancel_inflight()
        if self._inflight is not None:
            if self._inflight.kind == "start":
                return
            self._start_outcome = "failed"
            self._start_retry_available = True
            session.show_request_failure("network_error", outcome_unknown=False, retry_allowed=True)
            self._set_message(workflow_error_message("network_error"))
            return
        token = self._availability[1]
        if not self._can_request() or not isinstance(token, str):
            self._start_outcome = "failed"
            self._start_retry_available = False
            session.show_request_failure(
                "network_error", outcome_unknown=False, retry_allowed=False
            )
            return
        self._request_number += 1
        key = f"workflows:start:{self._request_number}"
        request = _WorkflowRequest(
            key=key,
            kind="start",
            epoch=self._epoch,
            token=token,
            selection_generation=self._selection_generation,
        )
        self._start_outcome = "sending"
        self._start_retry_available = False
        self._inflight = request
        self._update_buttons()
        accepted = self._client.post_control_workflow(token, payload, key=key)
        if not accepted and self._inflight == request:
            self._inflight = None
            self._start_outcome = "failed"
            self._start_retry_available = True
            session.show_request_failure(
                "invalid_request", outcome_unknown=False, retry_allowed=True
            )
            self._set_message(workflow_error_message("invalid_request"))
        self._update_buttons()

    def _apply_start_response(self, payload: object) -> None:
        if not isinstance(payload, Mapping) or not isinstance(payload.get("workflow_id"), str):
            if self._active_start_dialog is not None:
                self._start_outcome = "unknown"
                self._start_retry_available = True
                self._active_start_dialog.show_request_failure(
                    "invalid_response", outcome_unknown=True, retry_allowed=True
                )
            return
        workflow_id = payload["workflow_id"]
        if not workflow_id:
            if self._active_start_dialog is not None:
                self._start_outcome = "unknown"
                self._start_retry_available = True
                self._active_start_dialog.show_request_failure(
                    "invalid_response", outcome_unknown=True, retry_allowed=True
                )
            return
        self._start_outcome = "accepted"
        self._start_retry_available = False
        self._pending_selected_workflow_id = workflow_id
        if self._active_start_dialog is not None:
            self._active_start_dialog.show_request_accepted()
        self._set_message(tr("Workflow request accepted"))
        if self._display_active:
            self._request_list()
        else:
            self._list_refresh_pending = True

    def _forget_start_dialog(self, session: WorkflowStartSession) -> None:
        if self._active_start_dialog is session:
            self._active_start_dialog = None
            self._update_buttons()

    def _update_buttons(self) -> None:
        self._view.set_start_enabled(self._can_start())
        self._view.set_definitions_enabled(self._can_open_definitions())

    def _can_start(self) -> bool:
        return (
            self._availability[0]
            and (
                self._inflight is None
                or self._inflight.kind in {"tasks", "task_events", "child_graph", "root_graph"}
            )
            and self._auth_blocked_token != self._availability[1]
            and self._active_start_dialog is None
            and not self._definitions_block_run_management()
            and not self._shutdown
        )

    def _can_open_definitions(self) -> bool:
        return (
            self._availability[0]
            and self._active_start_dialog is None
            and (self._inflight is None or self._inflight.kind != "start")
            and not self._shutdown
        )

    def _cancel_inflight(
        self,
        *,
        notify_start_outcome: bool = False,
        retry_allowed: bool = False,
    ) -> None:
        request = self._inflight
        self._inflight = None
        if request is not None:
            abort = getattr(self._client, "abort_workflow_request", None)
            if callable(abort):
                abort(request.key)
            if (
                request.kind == "start"
                and notify_start_outcome
                and self._active_start_dialog is not None
            ):
                self._active_start_dialog.show_request_failure(
                    "network_error",
                    outcome_unknown=True,
                    retry_allowed=retry_allowed,
                )
                self._start_outcome = "unknown"
                self._start_retry_available = retry_allowed
                self._set_message(tr("Workflow start result is unknown"))

    def _cancel_layout_request(self) -> None:
        request = self._layout_inflight
        self._layout_inflight = None
        self._layout_request_marker = None
        if request is not None:
            abort = getattr(self._client, "abort_workflow_request", None)
            if callable(abort):
                abort(request.key)

    def _cancel_flow_direction_request(self) -> None:
        request = self._flow_direction_inflight
        self._flow_direction_inflight = None
        if request is not None:
            abort = getattr(self._client, "abort_workflow_request", None)
            if callable(abort):
                abort(request.key)
