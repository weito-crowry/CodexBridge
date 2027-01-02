from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol, cast

from PySide6.QtCore import QObject, Signal

from .i18n import tr
from .workflow_definition_messages import (
    saved_workflow_run_error_message,
    workflow_definition_error_message,
)
from .workflow_definition_session import (
    DefinitionEditingSession,
    SavedWorkflowRevision,
)

_SAFE_ETAG = re.compile(r'^"workflow-definition-v[12]-[0-9a-f]{64}"\Z', re.ASCII)
_SAFE_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_SAFE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.ASCII)
_SAFE_RUN_ID = re.compile(r"run-[0-9a-f]{32}\Z", re.ASCII)
_WORKFLOW_STATES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "succeeded",
        "failed",
        "failed_to_start",
        "needs_reconciliation",
        "unknown",
    }
)
_UNKNOWN_CODES = frozenset(
    {"timeout", "network_error", "invalid_response", "invalid_json", "http_error"}
)


def _layout_response_schema_matches_payload(payload: Mapping[str, object]) -> bool:
    schema_version = payload.get("schema_version")
    layout = payload.get("layout")
    if (
        type(schema_version) is not int
        or schema_version not in {1, 2}
        or not isinstance(layout, Mapping)
    ):
        return False
    layout_schema_version = layout.get("schema_version")
    return type(layout_schema_version) is int and layout_schema_version == schema_version


@dataclass(frozen=True)
class _DefinitionRequest:
    key: str
    kind: str
    epoch: int
    token: str
    selection_generation: int
    definition_id: str | None = None
    revision: int | None = None
    latest_revision: int | None = None
    append: bool = False
    fingerprint: str | None = None
    payload: Mapping[str, object] | None = None
    etag: str | None = None
    mutation_id: str | None = None
    draft_generation: int | None = None
    layout_preview_generation: int | None = None
    layout_refresh: bool = False


@dataclass(frozen=True)
class _PendingRevisionSync:
    definition_id: str
    revision: int
    etag: str
    selection_generation: int
    draft_generation: int


@dataclass(frozen=True)
class _InterruptedRead:
    kind: Literal["list", "detail"]
    selection_generation: int
    definition_id: str | None = None
    revision: int | None = None
    latest_revision: int | None = None
    draft_generation: int | None = None


class WorkflowDefinitionViewPort(Protocol):
    def show(self) -> None: ...

    def raise_(self) -> None: ...

    def activateWindow(self) -> None: ...

    def prepare_open(self) -> None: ...

    def set_status(self, message: str) -> None: ...

    def set_definition_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        next_cursor: str | None,
        *,
        append: bool,
    ) -> None: ...

    def select_list_definition(self, definition_id: str | None) -> None: ...

    def set_latest_revision(self, revision: int) -> None: ...

    def set_latest_available(self, available: bool) -> None: ...

    def set_definition_busy(self, busy: bool) -> None: ...

    def set_saved_run_availability(
        self, *, bridge_ready: bool, busy: bool, reason: str | None = None
    ) -> None: ...

    def saved_run_availability_reason(self) -> str | None: ...

    def restore_revision_selector(self) -> None: ...

    def render_new_draft(self) -> None: ...

    def render_discarded_draft(self) -> None: ...

    def clear_unapplied_graph_fragment(self) -> None: ...

    def render_revision(self, payload: Mapping[str, object]) -> None: ...

    def capture_saved_layout_preview_generation(
        self, definition_id: str, definition_revision: int
    ) -> int | None: ...

    def apply_saved_layout(
        self,
        definition_id: str,
        definition_revision: int,
        layout_revision: int,
        layout: object,
        *,
        expected_preview_generation: int,
    ) -> Literal["applied", "ignored", "invalid"]: ...

    @property
    def has_unsaved_changes(self) -> bool: ...

    @property
    def layout_baseline_loaded(self) -> bool: ...

    @property
    def layout_baseline_revision(self) -> int | None: ...

    @property
    def layout_editing_enabled(self) -> bool: ...

    @property
    def layout_source_eligible(self) -> bool: ...

    @property
    def layout_gesture_active(self) -> bool: ...

    @property
    def layout_save_in_flight(self) -> bool: ...

    @property
    def layout_refresh_required(self) -> bool: ...

    @property
    def layout_preview_generation(self) -> int: ...

    def layout_preview_snapshot(self) -> dict[str, object] | None: ...

    def discard_layout_preview(self) -> bool: ...

    def commit_saved_layout_preview(self) -> None: ...

    def set_saved_layout_request_state(
        self,
        *,
        loading: bool | None = None,
        saving: bool | None = None,
        refresh_required: bool | None = None,
    ) -> None: ...

    def render_validation_result(self, payload: object) -> None: ...

    def set_validation_error(self, code: str) -> None: ...

    def set_mutation_state(
        self,
        *,
        in_flight: bool = False,
        unknown: bool = False,
        retry_allowed: bool = False,
    ) -> None: ...

    def clear_mutation_state(self) -> None: ...

    def set_request_status(self, text: str) -> None: ...

    def close(self, *, force: bool = False) -> bool: ...


class WorkflowSavedRunSession(Protocol):
    @property
    def definition(self) -> SavedWorkflowRevision: ...

    def raise_and_activate(self) -> None: ...

    def show(self) -> None: ...

    def hide(self) -> None: ...

    def confirm_console_exit(self) -> bool: ...

    def set_available(self, available: bool) -> None: ...

    def set_retry_allowed(self, allowed: bool) -> None: ...

    def set_submitting(self) -> None: ...

    def set_unknown(self, *, retry_allowed: bool, message: str) -> None: ...

    def set_failure(self, code: str) -> None: ...

    def accept_run(self) -> None: ...

    def close(self, *, force: bool = False) -> bool: ...


class WorkflowSavedRunSessionFactory(Protocol):
    def open(
        self,
        definition: SavedWorkflowRevision,
        allowed_roots: Sequence[str],
        *,
        on_submit: Callable[[object], None],
        on_retry: Callable[[], None],
        on_discard: Callable[[], None],
        on_closed: Callable[[WorkflowSavedRunSession], None],
    ) -> WorkflowSavedRunSession: ...


class WorkflowDefinitionController(QObject):
    """Owns saved-definition request state independently of any UI generation."""

    opened = Signal()
    closed = Signal()
    saved_run_accepted = Signal(str)
    saved_run_session_changed = Signal()
    definition_selected = Signal(str)
    definition_cleared = Signal()
    definition_created = Signal(str)

    def __init__(
        self,
        client: Any,
        allowed_roots: Sequence[str],
        readiness_provider: Callable[[], tuple[bool, str | None]],
        view: WorkflowDefinitionViewPort,
        session: DefinitionEditingSession,
        confirm_discard: Callable[[str], bool],
        confirm_pending_mutation_discard: Callable[[], bool],
        saved_run_sessions: WorkflowSavedRunSessionFactory,
        saved_run_start_allowed: Callable[[], bool] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._allowed_roots = tuple(allowed_roots)
        self._readiness_provider = readiness_provider
        self._view = view
        self._session = session
        self._confirm_discard = confirm_discard
        self._confirm_pending_mutation_discard = confirm_pending_mutation_discard
        self._saved_run_sessions = saved_run_sessions
        self._saved_run_start_allowed = saved_run_start_allowed or (lambda: True)
        self._signal_connections: list[tuple[Any, Any]] = []
        self._connect_client_signals()
        self._availability: tuple[bool, str | None] = (False, None)
        self._epoch = 0
        self._selection_generation = 0
        self._request_number = 0
        self._inflight: _DefinitionRequest | None = None
        self._definition_rows: dict[str, dict[str, object]] = {}
        self._selected_definition_id: str | None = None
        self._project_filter_id: str | None = None
        self._unassigned_filter = False
        self._next_cursor: str | None = None
        self._auth_blocked_token: str | None = None
        self._pending_mutation: _DefinitionRequest | None = None
        self._pending_saved_run: _DefinitionRequest | None = None
        self._saved_revision: SavedWorkflowRevision | None = None
        self._saved_run_session: WorkflowSavedRunSession | None = None
        self._pending_revision_sync: _PendingRevisionSync | None = None
        self._interrupted_read: _InterruptedRead | None = None
        self._session_alive = False
        self._view_active = True
        self._shutdown = False

    @property
    def is_open(self) -> bool:
        return self._session_alive

    @property
    def has_inflight_mutation(self) -> bool:
        return self._inflight is not None and self._inflight.kind in {"create", "update"}

    @property
    def has_pending_saved_run(self) -> bool:
        return self._pending_saved_run is not None

    def _layout_save_active(self) -> bool:
        view_in_flight = getattr(self._view, "layout_save_in_flight", False)
        return bool(self._inflight is not None and self._inflight.kind == "layout_save") or (
            view_in_flight is True
        )

    def _has_unsaved_changes(self) -> bool:
        view_has_changes = getattr(self._view, "has_unsaved_changes", None)
        return view_has_changes if type(view_has_changes) is bool else self._session.is_dirty

    def _block_during_layout_save(self) -> bool:
        if not self._layout_save_active():
            return False
        self._view.set_status(tr("Layout save is still in progress"))
        return True

    def _saved_run_start_active(self) -> bool:
        return (
            self._saved_run_session is not None
            or self._pending_saved_run is not None
            or (self._inflight is not None and self._inflight.kind == "saved_start")
        )

    def open(self) -> None:
        if self._shutdown:
            return
        if self._session_alive:
            self._view.raise_()
            self._view.activateWindow()
            self.activate_view()
            return
        self._view_active = True
        self._view.prepare_open()
        self.notify_readiness_changed()
        self._session_alive = True
        self._view.show()
        self._view.raise_()
        self._view.activateWindow()
        self.opened.emit()
        self._update_saved_run_availability()
        if self._pending_revision_sync is not None:
            self._continue_pending_revision_reload()
        elif self._interrupted_read is not None:
            self._resume_interrupted_read()
        elif self._pending_mutation is None:
            self.refresh()
        else:
            self._view.set_status(
                tr("Save result is unknown. Retry the same save or discard it explicitly.")
            )

    def notify_readiness_changed(self) -> None:
        if self._shutdown:
            return
        snapshot = self._readiness_snapshot()
        if snapshot == self._availability:
            self._update_saved_run_availability()
            if snapshot[0] and self._view_active and self._session_alive:
                self._resume_pending_reads()
            return
        old_token = self._availability[1]
        self._availability = snapshot
        self._epoch += 1
        request = self._inflight
        if request is not None:
            self._cancel_inflight(
                mark_mutation_unknown=True,
                preserve_read_intent=True,
            )
        if self._auth_blocked_token is not None and snapshot[1] != self._auth_blocked_token:
            self._auth_blocked_token = None
        self._view.set_status(
            tr("Bridge ready for saved definitions") if snapshot[0] else tr("Bridge unavailable")
        )
        self._update_saved_run_availability()
        if snapshot[0] and self._view_active and self._session_alive:
            resumed = self._resume_pending_reads()
            if (
                not resumed
                and self._pending_revision_sync is None
                and old_token != snapshot[1]
                and self._pending_saved_run is None
                and self._inflight is None
                and not self._saved_run_start_active()
            ):
                self._request_list(append=False, cursor=None)

    def activate_view(self) -> None:
        if self._shutdown or not self._session_alive:
            return
        self._view_active = True
        self.notify_readiness_changed()
        self._update_saved_run_availability()
        if self._availability[0]:
            self._resume_pending_reads()

    def deactivate_view(self) -> None:
        if not self._session_alive or not self._view_active:
            return
        self._view_active = False
        request = self._inflight
        if request is not None and request.kind in {"list", "detail", "validate", "layout"}:
            self._cancel_inflight(preserve_read_intent=True)

    def refresh(self) -> None:
        if self._block_during_layout_save():
            return
        self.notify_readiness_changed()
        if self._saved_run_start_active():
            return
        if not self.is_open or not self._view_active or not self._availability[0]:
            self._view.set_status(tr("Bridge unavailable"))
            return
        if self._pending_revision_sync is not None:
            if self._session.definition_sync_state == "failed":
                self._retry_saved_revision_sync()
            else:
                self._continue_pending_revision_reload()
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._view.set_status(
                tr("Retry or explicitly discard the pending save before continuing.")
            )
            return
        self._auth_blocked_token = None
        self._interrupted_read = None
        if self._inflight is not None:
            self._cancel_inflight()
        self._next_cursor = None
        self._request_list(append=False, cursor=None)

    def load_more(self) -> None:
        if (
            self._layout_save_active()
            or self._saved_run_start_active()
            or not self.is_open
            or not self._view_active
            or self._next_cursor is None
            or self._pending_mutation is not None
        ):
            return
        if self._inflight is not None:
            if self._inflight.kind == "layout":
                self._cancel_inflight()
            else:
                return
        self._request_list(append=True, cursor=self._next_cursor)

    def set_project_filter(self, project_id: str | None, *, unassigned: bool = False) -> bool:
        if self._layout_save_active():
            self._view.set_status(tr("Layout save is still in progress"))
            return False
        if (
            (project_id is not None and (not isinstance(project_id, str) or not project_id))
            or type(unassigned) is not bool
            or (unassigned and project_id is not None)
        ):
            return False
        if (project_id, unassigned) == (self._project_filter_id, self._unassigned_filter):
            return True
        if self._saved_run_start_active() or self._pending_mutation is not None:
            return False
        if self._has_unsaved_changes() and not self._confirm_discard(tr("changing projects")):
            return False
        self._project_filter_id = project_id
        self._unassigned_filter = unassigned
        self._selection_generation += 1
        self._abandon_pending_revision_sync()
        self._session.discard_draft()
        self._view.render_discarded_draft()
        self._selected_definition_id = None
        self._definition_rows.clear()
        self._next_cursor = None
        self._view.select_list_definition(None)
        self._view.set_definition_rows((), None, append=False)
        self._update_saved_run_availability()
        self.definition_cleared.emit()
        if self._inflight is not None and self._inflight.kind in {
            "list",
            "detail",
            "validate",
            "layout",
        }:
            self._cancel_inflight(preserve_read_intent=False)
        if self._session_alive and self._view_active and self._availability[0]:
            self._request_list(append=False, cursor=None)
        return True

    @property
    def project_filter(self) -> tuple[str | None, bool]:
        return self._project_filter_id, self._unassigned_filter

    def _readiness_snapshot(self) -> tuple[bool, str | None]:
        ready, token = self._readiness_provider()
        valid_token = isinstance(token, str) and bool(token.strip())
        return ready and valid_token, token if ready and valid_token else None

    def _connect_client_signals(self) -> None:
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

    def _can_request(self) -> bool:
        ready, token = self._readiness_snapshot()
        return (
            not self._shutdown
            and self.is_open
            and self._view_active
            and ready
            and isinstance(token, str)
            and token == self._availability[1]
            and self._auth_blocked_token != token
        )

    def _update_saved_run_availability(self) -> None:
        can_start, reason = self._saved_run_controller_availability()
        busy = self._saved_run_start_active()
        self._session.set_saved_run_availability(bridge_ready=can_start, busy=busy)
        self._view.set_saved_run_availability(
            bridge_ready=can_start,
            busy=busy,
            reason=reason,
        )
        if self._saved_run_session is not None:
            self._saved_run_session.set_available(can_start)
            self._saved_run_session.set_retry_allowed(
                can_start and self._pending_saved_run is not None
            )

    def _saved_run_controller_availability(self) -> tuple[bool, str | None]:
        ready, token = self._readiness_snapshot()
        if not ready or not isinstance(token, str) or token != self._availability[1]:
            return False, "bridge_unavailable"
        if self._auth_blocked_token == token:
            return False, "authentication_unavailable"
        if not self._view_active:
            return False, "definitions_view_inactive"
        if not self._session_alive:
            return False, "definition_session_closed"
        if (
            self._selected_definition_id is None
            or self._selected_definition_id != self._session.current_definition_id
        ):
            return False, "definition_selection_mismatch"
        if not self._saved_run_start_allowed():
            return False, "saved_run_start_blocked"
        if self._inflight is not None and self._inflight.kind == "validate":
            return False, "definition_validation_in_progress"
        if self._inflight is not None and self._inflight.kind not in {"list", "validate", "layout"}:
            return False, "definition_request_in_progress"
        if self._pending_saved_run is not None:
            return True, "pending_saved_run"
        if self._pending_mutation is not None or self.has_inflight_mutation:
            return True, "definition_mutation_pending"
        return True, None

    def _request_list(self, *, append: bool, cursor: str | None) -> None:
        if self._saved_run_start_active():
            return
        filter_kwargs: dict[str, object] = {}
        if self._project_filter_id is not None:
            filter_kwargs["project_id"] = self._project_filter_id
        elif self._unassigned_filter:
            filter_kwargs["unassigned"] = True
        self._send_request(
            "list",
            send=lambda key, token: self._client.get_control_workflow_definitions(
                token, key=key, limit=50, cursor=cursor, **filter_kwargs
            ),
            append=append,
        )

    def _request_detail(
        self,
        definition_id: str,
        *,
        revision: int | None,
        latest_revision: int,
        draft_generation: int | None = None,
    ) -> None:
        if self._saved_run_start_active():
            return
        self._session.set_definition_busy(True)
        self._view.set_definition_busy(True)
        self._send_request(
            "detail",
            definition_id=definition_id,
            revision=revision,
            latest_revision=latest_revision,
            draft_generation=(
                self._session.draft_generation if draft_generation is None else draft_generation
            ),
            send=lambda key, token: self._client.get_control_workflow_definition(
                definition_id, token, key=key, revision=revision
            ),
        )

    def _continue_pending_revision_reload(self) -> bool:
        pending = self._pending_revision_sync
        if (
            self._saved_run_start_active()
            or pending is None
            or self._session.definition_sync_state != "pending"
        ):
            return False
        if (
            pending.selection_generation != self._selection_generation
            or pending.definition_id != self._selected_definition_id
            or pending.definition_id != self._session.current_definition_id
        ):
            self._abandon_pending_revision_sync()
            return False
        if self._inflight is not None or not self._can_request():
            return False
        self._request_detail(
            pending.definition_id,
            revision=pending.revision,
            latest_revision=pending.revision,
            draft_generation=pending.draft_generation,
        )
        return self._inflight is not None and self._inflight.kind == "detail"

    def _resume_interrupted_read(self) -> bool:
        intent = self._interrupted_read
        if (
            self._saved_run_start_active()
            or intent is None
            or self._inflight is not None
            or not self._can_request()
        ):
            return False
        self._interrupted_read = None
        if intent.kind == "list":
            if intent.selection_generation != self._selection_generation:
                return False
            self._request_list(append=False, cursor=None)
            return self._inflight is not None and self._inflight.kind == "list"
        if (
            intent.selection_generation != self._selection_generation
            or intent.definition_id != self._selected_definition_id
            or intent.draft_generation != self._session.draft_generation
        ):
            self._session.set_definition_busy(False)
            self._view.set_definition_busy(False)
            return False
        if intent.definition_id is None or intent.latest_revision is None:
            self._session.set_definition_busy(False)
            self._view.set_definition_busy(False)
            return False
        self._request_detail(
            intent.definition_id,
            revision=intent.revision,
            latest_revision=intent.latest_revision,
            draft_generation=intent.draft_generation,
        )
        return self._inflight is not None and self._inflight.kind == "detail"

    def _resume_pending_reads(self) -> bool:
        if self._saved_run_start_active():
            return False
        if self._pending_revision_sync is not None:
            return self._continue_pending_revision_reload()
        if self._interrupted_read is not None:
            return self._resume_interrupted_read()
        return False

    def _retry_saved_revision_sync(self) -> bool:
        self.notify_readiness_changed()
        pending = self._pending_revision_sync
        if self._saved_run_start_active() or pending is None or not self._can_request():
            return False
        if (
            pending.selection_generation != self._selection_generation
            or pending.definition_id != self._selected_definition_id
            or pending.definition_id != self._session.current_definition_id
        ):
            self._abandon_pending_revision_sync()
            return False
        if self._inflight is not None:
            if self._inflight.kind in {"list", "detail", "validate", "layout"}:
                self._cancel_inflight(preserve_read_intent=False)
            else:
                return False
        self._session.set_definition_sync_state("pending")
        self._session.set_definition_busy(True)
        self._view.set_definition_busy(True)
        return self._continue_pending_revision_reload()

    def _abandon_pending_revision_sync(self) -> None:
        pending = self._pending_revision_sync
        if pending is None:
            return
        self._pending_revision_sync = None
        if self._inflight is not None and self._inflight.kind == "detail":
            self._cancel_inflight(preserve_read_intent=False)
        self._session.set_definition_sync_state("failed")
        self._session.set_definition_busy(False)
        self._view.set_definition_busy(False)

    def _send_request(
        self,
        kind: str,
        *,
        send: Any,
        definition_id: str | None = None,
        revision: int | None = None,
        latest_revision: int | None = None,
        draft_generation: int | None = None,
        fingerprint: str | None = None,
        payload: Mapping[str, object] | None = None,
        etag: str | None = None,
        mutation_id: str | None = None,
        append: bool = False,
        layout_preview_generation: int | None = None,
        layout_refresh: bool = False,
    ) -> bool:
        if self._saved_run_start_active():
            return False
        token = self._availability[1]
        if not isinstance(token, str) or not self._can_request():
            if kind == "detail" and self._pending_revision_sync is None:
                self._session.set_definition_busy(False)
                self._view.set_definition_busy(False)
            self._view.set_status(tr("Bridge unavailable"))
            return False
        if self._inflight is not None:
            if self._inflight.kind == "layout_save":
                self._view.set_status(tr("Layout save is still in progress"))
                return False
            if self._inflight.kind == "layout" or (
                kind in {"detail", "validate"}
                and self._inflight.kind in {"list", "detail", "validate"}
            ):
                self._cancel_inflight()
            else:
                self._view.set_status(tr("A saved definition request is already in progress"))
                return False
        if kind == "layout":
            self._view.set_saved_layout_request_state(loading=True)
        self._request_number += 1
        key = f"workflow_definitions:{kind}:{self._request_number}"
        request = _DefinitionRequest(
            key=key,
            kind=kind,
            epoch=self._epoch,
            token=token,
            selection_generation=self._selection_generation,
            definition_id=definition_id,
            revision=revision,
            latest_revision=latest_revision,
            append=append,
            draft_generation=(
                self._session.draft_generation
                if kind == "detail" and draft_generation is None
                else draft_generation
            ),
            fingerprint=fingerprint,
            payload=copy.deepcopy(payload) if payload is not None else None,
            etag=etag,
            mutation_id=mutation_id,
            layout_preview_generation=layout_preview_generation,
            layout_refresh=layout_refresh,
        )
        self._inflight = request
        if kind in {"create", "update"}:
            self._session.set_mutation_state("in_flight")
            self._view.set_mutation_state(in_flight=True)
        processing_status = {
            "list": "Loading saved definitions…",
            "detail": "Loading saved revision…",
            "validate": "Validating saved definition…",
            "create": "Creating workflow definition…",
            "update": "Saving workflow definition…",
            "layout_save": "Saving layout…",
            "saved_start": "Starting saved revision…",
        }.get(kind)
        if processing_status is not None:
            self._view.set_status(tr(processing_status))
        if kind == "validate":
            self._update_saved_run_availability()
        accepted = bool(send(key, token))
        if not accepted and self._inflight == request:
            self._inflight = None
            if kind in {"create", "update"}:
                self._session.set_mutation_state("idle")
                self._view.clear_mutation_state()
            if kind == "detail":
                self._session.set_definition_busy(False)
                self._view.set_definition_busy(False)
                self._set_detail_response_failure("invalid_request", request)
            elif kind == "layout":
                self._view.set_saved_layout_request_state(loading=False)
                self._view.set_status(
                    tr("Saved layout is unavailable; the current preview is unchanged")
                )
            elif kind == "layout_save":
                self._view.set_saved_layout_request_state(saving=False)
                self._view.set_status(tr("Saved layout could not be saved; preview is unchanged"))
            else:
                self._view.set_status(workflow_definition_error_message("invalid_request"))
            if kind == "validate":
                self._update_saved_run_availability()
        return accepted

    def _select_definition(self, definition_id: str) -> None:
        if self._block_during_layout_save():
            self._view.select_list_definition(self._session.current_definition_id)
            return
        if self._saved_run_start_active():
            self._view.select_list_definition(self._session.current_definition_id)
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._view.select_list_definition(self._session.current_definition_id)
            return
        row = self._definition_rows.get(definition_id)
        if row is None:
            self._view.select_list_definition(self._session.current_definition_id)
            return
        if self._has_unsaved_changes() and not self._confirm_discard(tr("changing definitions")):
            self._view.select_list_definition(self._session.current_definition_id)
            return
        self._abandon_pending_revision_sync()
        self._session.discard_draft()
        self._view.render_discarded_draft()
        latest = row["latest_revision"]
        if type(latest) is not int:
            return
        self._selection_generation += 1
        self._selected_definition_id = definition_id
        self.definition_selected.emit(definition_id)
        self._request_detail(definition_id, revision=None, latest_revision=latest)

    def _select_revision(self, definition_id: str, revision: int) -> None:
        if self._block_during_layout_save():
            self._view.restore_revision_selector()
            return
        if self._saved_run_start_active():
            self._view.restore_revision_selector()
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._view.restore_revision_selector()
            return
        if self._has_unsaved_changes() and not self._confirm_discard(tr("changing revisions")):
            self._view.restore_revision_selector()
            return
        self._abandon_pending_revision_sync()
        self._session.discard_draft()
        self._view.render_discarded_draft()
        latest = self._session.latest_revision
        if not 1 <= revision <= latest or definition_id != self._session.current_definition_id:
            self._view.restore_revision_selector()
            return
        self._selection_generation += 1
        self._selected_definition_id = definition_id
        self._request_detail(definition_id, revision=revision, latest_revision=latest)

    def _select_latest(self) -> None:
        if self._block_during_layout_save():
            self._view.restore_revision_selector()
            return
        if self._saved_run_start_active():
            self._view.restore_revision_selector()
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._view.restore_revision_selector()
            return
        definition_id = self._session.current_definition_id
        latest = self._session.latest_revision
        if definition_id is None or latest < 1:
            return
        if self._has_unsaved_changes() and not self._confirm_discard(
            tr("loading the latest revision")
        ):
            self._view.restore_revision_selector()
            return
        self._abandon_pending_revision_sync()
        if self._inflight is not None:
            self._cancel_inflight()
        self._session.discard_draft()
        self._view.render_discarded_draft()
        self._selection_generation += 1
        self._selected_definition_id = definition_id
        self._request_detail(definition_id, revision=None, latest_revision=latest)

    def _new_definition(self) -> None:
        if self._block_during_layout_save():
            return
        if self._saved_run_start_active():
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            return
        if self._has_unsaved_changes() and not self._confirm_discard(
            tr("starting a new definition")
        ):
            return
        self._abandon_pending_revision_sync()
        if self._inflight is not None:
            self._cancel_inflight()
        self._selection_generation += 1
        self._selected_definition_id = None
        self._session.discard_draft()
        self._session.begin_new_draft()
        self._view.render_new_draft()
        self.definition_cleared.emit()

    def _reload_selected(self) -> None:
        if self._block_during_layout_save():
            return
        if self._saved_run_start_active():
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            return
        if self._pending_revision_sync is not None:
            if self._session.definition_sync_state == "failed":
                self._retry_saved_revision_sync()
            else:
                self._continue_pending_revision_reload()
            return
        if self._has_unsaved_changes() and not self._confirm_discard(tr("reloading this revision")):
            return
        self._session.discard_draft()
        self._view.render_discarded_draft()
        definition_id = self._session.current_definition_id
        revision = self._session.selected_revision
        if definition_id is None or revision < 1:
            return
        self._selection_generation += 1
        self._request_detail(
            definition_id,
            revision=revision,
            latest_revision=self._session.latest_revision,
        )

    def _validate_draft(self) -> None:
        if (
            self._layout_save_active()
            or self._saved_run_start_active()
            or self._pending_mutation is not None
            or self.has_inflight_mutation
            or self._session.definition_busy
            or self._session.definition_sync_state != "ready"
        ):
            return
        payload, error = self._session.draft_payload()
        if error is not None or payload is None:
            self._session.set_validation_error()
            self._view.set_validation_error(error or "invalid_request")
            return
        fingerprint = self._session.draft_fingerprint()
        self._send_request(
            "validate",
            fingerprint=fingerprint,
            payload=payload,
            send=lambda key, token: self._client.validate_control_workflow_definition(
                token, payload, key=key
            ),
        )

    def _open_saved_run_dialog(self) -> None:
        self.notify_readiness_changed()
        if self._saved_run_session is not None:
            self._saved_run_session.raise_and_activate()
            return
        self._update_saved_run_availability()
        unavailable_reason = self._view.saved_run_availability_reason()
        if unavailable_reason is not None:
            self._view.set_status(unavailable_reason)
            return
        revision = self._session.saved_run_revision()
        if revision is None:
            unavailable_reason = self._view.saved_run_availability_reason()
            self._view.set_status(
                unavailable_reason
                or tr("Load a saved revision with no draft changes before running it")
            )
            return
        row = self._definition_rows.get(revision.definition_id)
        if row is not None:
            project_id = row.get("project_id")
            title = row.get("title")
            revision = replace(
                revision,
                project_id=project_id if isinstance(project_id, str) else None,
                title=title if isinstance(title, str) else None,
            )
        if not self._can_request():
            self._view.set_status(tr("Bridge unavailable"))
            return
        if self._inflight is not None:
            if self._inflight.kind in {"list", "validate", "layout"}:
                self._cancel_inflight()
            else:
                self._view.set_status(tr("A saved definition request is already in progress"))
                return
        self._saved_revision = revision
        run_dialog = self._saved_run_sessions.open(
            revision,
            self._allowed_roots,
            on_submit=self._submit_saved_run,
            on_retry=self._retry_pending_saved_run,
            on_discard=self._discard_pending_saved_run,
            on_closed=self._on_saved_run_session_finished,
        )
        self._saved_run_session = run_dialog
        self._update_saved_run_availability()
        self.saved_run_session_changed.emit()
        run_dialog.show()

    def _submit_saved_run(self, collected: object) -> None:
        run_dialog = self._saved_run_session
        revision = self._saved_revision
        if run_dialog is None or revision is None or not isinstance(collected, Mapping):
            return
        if self._pending_saved_run is not None:
            run_dialog.set_failure("invalid_request")
            return
        if self._inflight is not None:
            if self._inflight.kind in {"list", "validate", "layout"}:
                self._cancel_inflight()
            else:
                run_dialog.set_failure("invalid_request")
                return
        workspace = collected.get("workspace_root")
        project_id = collected.get("project_id")
        workspace_id = collected.get("workspace_id")
        input_value = collected.get("input")
        debug_options = collected.get("debug")
        has_project_workspace = isinstance(project_id, str) and isinstance(workspace_id, str)
        if (not has_project_workspace and not isinstance(workspace, str)) or type(
            input_value
        ) is not dict:
            run_dialog.set_failure("invalid_request")
            return
        if not self._can_request() or not self._saved_run_start_allowed():
            run_dialog.set_failure("bridge_not_ready")
            return
        client_request_id = str(uuid.uuid4())
        payload: dict[str, object] = {
            "client_request_id": client_request_id,
            "revision": revision.revision,
            "input": copy.deepcopy(input_value),
        }
        if has_project_workspace:
            payload.update({"project_id": project_id, "workspace_id": workspace_id})
        else:
            payload["workspace_root"] = workspace
        if debug_options is not None:
            if (
                not isinstance(debug_options, Mapping)
                or debug_options.get("enabled") is not True
                or not isinstance(debug_options.get("initial_breakpoints", []), list)
            ):
                run_dialog.set_failure("invalid_request")
                return
            payload["debug"] = copy.deepcopy(dict(debug_options))
        frozen = _DefinitionRequest(
            key="",
            kind="saved_start",
            epoch=self._epoch,
            token=self._availability[1] or "",
            selection_generation=self._selection_generation,
            definition_id=revision.definition_id,
            revision=revision.revision,
            payload=copy.deepcopy(payload),
            mutation_id=client_request_id,
        )
        self._send_saved_start(frozen)

    def _send_saved_start(self, frozen: _DefinitionRequest) -> None:
        run_dialog = self._saved_run_session
        if run_dialog is None or frozen.payload is None or frozen.definition_id is None:
            return
        if not self._can_request() or not self._saved_run_start_allowed():
            if self._pending_saved_run is not None:
                self._mark_saved_run_unknown(
                    self._pending_saved_run,
                    "network_error",
                    retry_allowed=False,
                )
            else:
                run_dialog.set_failure("bridge_not_ready")
            return
        if self._inflight is not None:
            if self._inflight.kind in {"list", "validate", "layout"}:
                self._cancel_inflight()
            else:
                run_dialog.set_unknown(
                    retry_allowed=False,
                    message=saved_workflow_run_error_message("network_error"),
                )
                return
        self._request_number += 1
        key = f"workflow_definitions:saved_start:{self._request_number}"
        request = _DefinitionRequest(
            key=key,
            kind="saved_start",
            epoch=self._epoch,
            token=self._availability[1] or "",
            selection_generation=self._selection_generation,
            definition_id=frozen.definition_id,
            revision=frozen.revision,
            payload=copy.deepcopy(frozen.payload),
            mutation_id=frozen.mutation_id,
        )
        self._inflight = request
        self._pending_saved_run = request
        run_dialog.set_submitting()
        self._update_saved_run_availability()
        accepted = self._client.post_control_saved_workflow(
            request.definition_id,
            request.token,
            request.payload,
            key=request.key,
        )
        if not accepted and self._inflight == request:
            self._inflight = None
            self._pending_saved_run = None
            run_dialog.set_failure("invalid_request")
            self._update_saved_run_availability()

    def _retry_pending_saved_run(self) -> None:
        if self._pending_saved_run is None or self._inflight is not None:
            return
        if not self._can_request() or not self._saved_run_start_allowed():
            if self._saved_run_session is not None:
                self._saved_run_session.set_retry_allowed(False)
            return
        self._send_saved_start(self._pending_saved_run)

    def _discard_pending_saved_run(self) -> None:
        if self._pending_saved_run is None:
            return
        self._pending_saved_run = None
        self._view.set_status(
            tr("Saved run outcome may be unknown. Check the run list before starting another.")
        )
        self._update_saved_run_availability()

    def _on_saved_run_session_finished(self, session: WorkflowSavedRunSession) -> None:
        if self._saved_run_session is session:
            self._saved_run_session = None
            self._saved_revision = None
            self._update_saved_run_availability()
            self.saved_run_session_changed.emit()

    def _save_draft(self) -> None:
        if self._block_during_layout_save():
            return
        if (
            self._saved_run_start_active()
            or self._pending_mutation is not None
            or self.has_inflight_mutation
            or self._session.definition_busy
            or self._session.definition_sync_state != "ready"
        ):
            return
        if self._inflight is not None:
            if self._inflight.kind in {"list", "detail", "validate", "layout"}:
                self._cancel_inflight()
            else:
                return
        payload, error = self._session.draft_payload()
        if error is not None or payload is None:
            self._view.set_status(workflow_definition_error_message(error or "invalid_request"))
            return
        if self._session.is_new_draft:
            mutation_id = str(uuid.uuid4())
            payload["mutation_request_id"] = mutation_id
            request = _DefinitionRequest(
                key="",
                kind="create",
                epoch=self._epoch,
                token=self._availability[1] or "",
                selection_generation=self._selection_generation,
                payload=copy.deepcopy(payload),
                mutation_id=mutation_id,
            )
        else:
            definition_id = self._session.current_definition_id
            etag = self._session.etag
            if (
                definition_id is None
                or self._session.selected_revision != self._session.latest_revision
                or etag is None
                or not _SAFE_ETAG.fullmatch(etag)
            ):
                self._view.set_status(tr("Load the latest revision before saving"))
                return
            mutation_id = str(uuid.uuid4())
            payload["mutation_request_id"] = mutation_id
            request = _DefinitionRequest(
                key="",
                kind="update",
                epoch=self._epoch,
                token=self._availability[1] or "",
                selection_generation=self._selection_generation,
                definition_id=definition_id,
                revision=self._session.latest_revision,
                payload=copy.deepcopy(payload),
                etag=etag,
                mutation_id=mutation_id,
            )
        self._send_mutation(request)

    def _send_mutation(self, frozen: _DefinitionRequest) -> None:
        if self._saved_run_start_active() or not self._can_request() or self._inflight is not None:
            self._view.set_status(tr("Bridge unavailable"))
            return
        if frozen.payload is None:
            self._view.set_status(workflow_definition_error_message("invalid_request"))
            return
        self._request_number += 1
        key = f"workflow_definitions:{frozen.kind}:{self._request_number}"
        request = _DefinitionRequest(
            key=key,
            kind=frozen.kind,
            epoch=self._epoch,
            token=self._availability[1] or "",
            selection_generation=self._selection_generation,
            definition_id=frozen.definition_id,
            revision=frozen.revision,
            payload=copy.deepcopy(frozen.payload),
            etag=frozen.etag,
            mutation_id=frozen.mutation_id,
        )
        self._inflight = request
        self._pending_mutation = request
        self._session.set_mutation_state("in_flight")
        self._view.set_mutation_state(in_flight=True)
        if request.kind == "create":
            accepted = self._client.create_control_workflow_definition(
                request.token, request.payload, key=request.key
            )
        else:
            accepted = self._client.update_control_workflow_definition(
                request.definition_id or "",
                request.token,
                request.payload,
                etag=request.etag or "",
                key=request.key,
            )
        if not accepted and self._inflight == request:
            self._inflight = None
            self._pending_mutation = None
            self._session.set_mutation_state("idle")
            self._view.clear_mutation_state()
            self._view.set_status(workflow_definition_error_message("invalid_request"))

    def _retry_pending_mutation(self) -> None:
        if (
            self._saved_run_start_active()
            or self._pending_mutation is None
            or self._inflight is not None
        ):
            return
        if not self._can_request():
            self._view.set_status(tr("Bridge unavailable"))
            return
        self._send_mutation(self._pending_mutation)

    def _discard_pending_mutation(self) -> None:
        if self._saved_run_start_active() or self._pending_mutation is None:
            return
        if not self._confirm_pending_mutation_discard():
            return
        self._pending_mutation = None
        self._session.set_mutation_state("idle")
        self._view.clear_mutation_state()
        self._view.set_status(tr("Pending save discarded; the draft is still available."))

    def _on_workflow_succeeded(self, key: str, status_code: int, payload: object) -> None:
        request = self._inflight
        if request is None or request.key != key:
            return
        self._inflight = None
        if not self._request_is_current(request):
            if request.kind in {"create", "update"}:
                self._pending_mutation = request
                self._session.set_mutation_state("unknown")
                self._view.set_mutation_state(unknown=True, retry_allowed=True)
            elif request.kind == "saved_start":
                self._mark_saved_run_unknown(request, "invalid_response")
            elif request.kind == "layout_save":
                self._mark_layout_save_unknown(
                    "Saved layout save result is unknown; refresh before retrying"
                )
            elif (
                request.kind == "detail"
                and request.selection_generation == self._selection_generation
                and request.definition_id == self._selected_definition_id
                and self._pending_revision_sync is None
            ):
                self._session.set_definition_busy(False)
                self._view.set_definition_busy(False)
                self._update_saved_run_availability()
            return
        if request.kind == "list":
            self._apply_list_response(request, payload)
        elif request.kind == "detail":
            if not self._is_pending_revision_sync_request(request):
                self._session.set_definition_busy(False)
                self._view.set_definition_busy(False)
            self._apply_detail_response(request, payload)
            self._update_saved_run_availability()
        elif request.kind == "layout":
            self._apply_layout_response(request, payload)
        elif request.kind == "layout_save":
            self._apply_layout_save_response(request, status_code, payload)
        elif request.kind == "validate":
            applied = self._session.apply_validation_response(
                payload, fingerprint=request.fingerprint or ""
            )
            self._view.render_validation_result(payload)
            if applied:
                self._view.set_status(tr("Definition validation succeeded"))
            elif self._session.validation_status == "stale":
                self._view.set_status(tr("Validation result is stale"))
            elif isinstance(payload, Mapping) and payload.get("valid") is False:
                self._view.set_status(tr("Definition validation completed with errors"))
            else:
                self._view.set_status(tr("Definition validation response was invalid"))
            self._update_saved_run_availability()
        elif request.kind in {"create", "update"}:
            self._apply_mutation_response(request, status_code, payload)
        elif request.kind == "saved_start":
            self._apply_saved_start_response(request, status_code, payload)

    def _apply_list_response(self, request: _DefinitionRequest, payload: object) -> None:
        if not isinstance(payload, Mapping):
            self._view.set_status(workflow_definition_error_message("invalid_response"))
            return
        definitions = payload.get("definitions")
        cursor = payload.get("next_cursor")
        if (
            not isinstance(definitions, list)
            or len(definitions) > 100
            or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 512))
        ):
            self._view.set_status(workflow_definition_error_message("invalid_response"))
            return
        valid_rows = [
            row for row in definitions if isinstance(row, Mapping) and self._valid_summary(row)
        ]
        prior_id = self._selected_definition_id
        append = request.append
        if not append:
            self._definition_rows.clear()
        for row in valid_rows:
            definition_id = row["definition_id"]
            assert isinstance(definition_id, str)
            self._definition_rows[definition_id] = dict(row)
        self._next_cursor = cursor
        self._view.set_definition_rows(valid_rows, cursor, append=append)
        self._view.set_status(tr("Saved definition list updated"))
        if prior_id is not None and prior_id not in self._definition_rows:
            self._view.select_list_definition(None)
        elif prior_id is not None:
            self._view.select_list_definition(prior_id)
            current_row = self._definition_rows.get(prior_id)
            latest = current_row.get("latest_revision") if current_row is not None else None
            if type(latest) is int:
                self._session.update_latest_revision(latest)
                self._view.set_latest_revision(latest)
        elif valid_rows and self._session.draft_kind == "none":
            first_id = valid_rows[0]["definition_id"]
            if isinstance(first_id, str):
                self._view.select_list_definition(first_id)
                self._select_definition(first_id)

    def _is_pending_revision_sync_request(self, request: _DefinitionRequest) -> bool:
        pending = self._pending_revision_sync
        return (
            pending is not None
            and request.kind == "detail"
            and request.definition_id == pending.definition_id
            and request.revision == pending.revision
            and request.selection_generation == pending.selection_generation
            and request.draft_generation == pending.draft_generation
        )

    def _apply_detail_response(self, request: _DefinitionRequest, payload: object) -> None:
        sync_request = self._is_pending_revision_sync_request(request)
        pending = self._pending_revision_sync if sync_request else None
        if request.definition_id is None or not isinstance(payload, Mapping):
            self._set_detail_response_failure("invalid_response", request)
            return
        row = self._definition_rows.get(request.definition_id)
        if row is None:
            self._set_detail_response_failure("invalid_response", request)
            return
        latest = (
            request.latest_revision
            if request.latest_revision is not None
            else row.get("latest_revision")
        )
        if type(latest) is not int:
            self._set_detail_response_failure("invalid_response", request)
            return
        revision = payload.get("revision")
        if request.revision is None:
            if type(revision) is not int or revision < latest:
                self._set_detail_response_failure("invalid_response", request)
                return
            selected = revision
            latest = revision
            row["latest_revision"] = revision
        else:
            selected = request.revision
            latest = max(latest, selected)
        if pending is not None and payload.get("etag") != pending.etag:
            self._set_detail_response_failure("invalid_response", request)
            return
        preserve_draft = (
            pending is not None and request.draft_generation != self._session.draft_generation
        )
        if not self._session.load_revision_payload_preserving_draft(
            payload,
            definition_id=request.definition_id,
            latest_revision=latest,
            selected_revision=selected,
            preserve_draft=preserve_draft,
        ):
            self._set_detail_response_failure("invalid_response", request)
            return
        if sync_request:
            self._pending_revision_sync = None
        self._view.render_revision(payload)
        if selected == latest:
            document_name = payload.get("document_name")
            if isinstance(document_name, str) and len(document_name) <= 256:
                row["document_name"] = document_name
                row["latest_revision"] = latest
                row["verification_status"] = "revision_verified"
                self._definition_rows[request.definition_id] = row
                self._view.set_definition_rows([row], self._next_cursor, append=True)
        self._view.select_list_definition(request.definition_id)
        self._selected_definition_id = request.definition_id
        saved_after_mutation = pending is not None
        self._view.set_status(
            tr("Definition saved") if saved_after_mutation else tr("Saved revision loaded")
        )
        if not self._session.is_dirty:
            self._request_layout(request.definition_id, selected)

    def _request_layout(
        self, definition_id: str, revision: int, *, explicit_refresh: bool = False
    ) -> None:
        if (
            type(revision) is not int
            or revision < 1
            or self._session.is_dirty
            or self._session.current_definition_id != definition_id
            or self._session.selected_revision != revision
        ):
            return
        preview_generation = self._view.capture_saved_layout_preview_generation(
            definition_id, revision
        )
        if type(preview_generation) is not int:
            return
        self._view.set_saved_layout_request_state(loading=True)
        accepted = self._send_request(
            "layout",
            definition_id=definition_id,
            revision=revision,
            draft_generation=self._session.draft_generation,
            layout_preview_generation=preview_generation,
            send=lambda key, token: self._client.get_control_workflow_definition_layout(
                definition_id,
                revision,
                token,
                key=key,
            ),
            layout_refresh=explicit_refresh,
        )
        if not accepted:
            self._view.set_saved_layout_request_state(loading=False)

    def refresh_layout(self) -> None:
        if self._block_during_layout_save():
            return
        definition_id = self._session.current_definition_id
        revision = self._session.selected_revision
        if (
            not self.is_open
            or not self._view_active
            or not self._availability[0]
            or definition_id is None
            or revision < 1
            or definition_id != self._selected_definition_id
            or self._session.is_dirty
        ):
            self._view.set_status(
                tr("Saved layout could not be refreshed for this definition revision")
            )
            return
        self._request_layout(definition_id, revision, explicit_refresh=True)

    def save_layout(self) -> None:
        if self._block_during_layout_save():
            return
        definition_id = self._session.current_definition_id
        revision = self._session.selected_revision
        layout_revision = self._view.layout_baseline_revision
        if not self.is_open or not self._view_active or not self._availability[0]:
            self._view.set_status(tr("Bridge unavailable"))
            return
        if not self._view.layout_baseline_loaded:
            self._view.set_status(tr("Load the saved layout baseline before saving layout changes"))
            return
        if self._view.layout_refresh_required:
            self._view.set_status(tr("Refresh the saved layout baseline before saving again"))
            return
        if (
            definition_id is None
            or definition_id != self._selected_definition_id
            or revision < 1
            or self._session.read_only
            or self._session.is_dirty
            or self._session.definition_sync_state != "ready"
            or not self._view.layout_source_eligible
        ):
            self._view.set_status(tr("Save layout only for a clean saved definition"))
            return
        if not self._view.layout_editing_enabled:
            self._view.set_status(tr("Open Graph Edit to save layout changes"))
            return
        if self._view.layout_gesture_active:
            self._view.set_status(tr("Finish node movement before saving layout changes"))
            return
        if type(layout_revision) is not int or layout_revision < 0:
            self._view.set_status(tr("Load the saved layout baseline before saving layout changes"))
            return
        if self._inflight is not None:
            self._view.set_status(tr("A saved definition request is already in progress"))
            return
        preview_generation = self._view.capture_saved_layout_preview_generation(
            definition_id, revision
        )
        snapshot = self._view.layout_preview_snapshot()
        if (
            type(preview_generation) is not int
            or snapshot is None
            or not self._has_unsaved_changes()
        ):
            self._view.set_status(tr("There are no layout changes to save"))
            return
        payload: dict[str, object] = {
            "expected_layout_revision": layout_revision,
            "layout": snapshot,
        }
        self._view.set_saved_layout_request_state(saving=True)
        accepted = self._send_request(
            "layout_save",
            definition_id=definition_id,
            revision=revision,
            draft_generation=self._session.draft_generation,
            layout_preview_generation=preview_generation,
            payload=payload,
            send=lambda key, token: self._client.put_control_workflow_definition_layout(
                definition_id,
                revision,
                token,
                expected_layout_revision=layout_revision,
                layout=snapshot,
                key=key,
            ),
        )
        if not accepted:
            self._view.set_saved_layout_request_state(saving=False)

    def _set_layout_request_failure(self) -> None:
        self._view.set_saved_layout_request_state(loading=False)
        self._view.set_status(tr("Saved layout is unavailable; the current preview is unchanged"))

    def _apply_layout_response(self, request: _DefinitionRequest, payload: object) -> None:
        if not isinstance(payload, Mapping):
            self._set_layout_request_failure()
            return
        raw_layout_revision = payload.get("layout_revision")
        if (
            request.definition_id is None
            or request.revision is None
            or request.layout_preview_generation is None
            or payload.get("definition_id") != request.definition_id
            or type(payload.get("definition_revision")) is not int
            or payload.get("definition_revision") != request.revision
            or type(raw_layout_revision) is not int
            or raw_layout_revision < 0
            or not _layout_response_schema_matches_payload(payload)
        ):
            self._view.set_saved_layout_request_state(loading=False, refresh_required=True)
            self._set_layout_request_failure()
            return
        result = self._view.apply_saved_layout(
            request.definition_id,
            request.revision,
            raw_layout_revision,
            payload["layout"],
            expected_preview_generation=request.layout_preview_generation,
        )
        if result != "applied":
            self._view.set_saved_layout_request_state(loading=False, refresh_required=True)
            self._set_layout_request_failure()
            return
        self._view.set_saved_layout_request_state(loading=False, refresh_required=False)
        if request.layout_refresh:
            self._view.set_status(tr("Saved layout baseline refreshed"))

    def _mark_layout_save_unknown(self, message: str) -> None:
        self._view.set_saved_layout_request_state(saving=False, refresh_required=True)
        self._view.set_status(tr(message))

    def _apply_layout_save_response(
        self, request: _DefinitionRequest, status_code: int, payload: object
    ) -> None:
        request_payload = request.payload
        if (
            status_code != 200
            or request.definition_id is None
            or request.revision is None
            or request.layout_preview_generation is None
            or not isinstance(request_payload, Mapping)
            or type(request_payload.get("expected_layout_revision")) is not int
            or request_payload.get("expected_layout_revision") is None
            or not isinstance(request_payload.get("layout"), Mapping)
            or not isinstance(payload, Mapping)
        ):
            self._mark_layout_save_unknown(
                "Saved layout save result is unknown; refresh before retrying"
            )
            return
        expected_layout_revision = cast(int, request_payload["expected_layout_revision"])
        saved_layout = cast(Mapping[str, object], request_payload["layout"])
        layout_revision = payload.get("layout_revision")
        if (
            payload.get("definition_id") != request.definition_id
            or type(payload.get("definition_revision")) is not int
            or payload.get("definition_revision") != request.revision
            or not _layout_response_schema_matches_payload(payload)
            or type(layout_revision) is not int
            or layout_revision != expected_layout_revision + 1
            or not isinstance(payload.get("layout"), Mapping)
            or payload.get("layout") != saved_layout
        ):
            self._mark_layout_save_unknown(
                "Saved layout save result is unknown; refresh before retrying"
            )
            return
        result = self._view.apply_saved_layout(
            request.definition_id,
            request.revision,
            layout_revision,
            payload["layout"],
            expected_preview_generation=request.layout_preview_generation,
        )
        if result != "applied":
            self._mark_layout_save_unknown(
                "Saved layout save result is unknown; refresh before retrying"
            )
            return
        self._view.commit_saved_layout_preview()
        self._view.set_saved_layout_request_state(saving=False, refresh_required=False)
        self._view.set_status(tr("Layout saved"))

    def _set_detail_response_failure(
        self, code: str, request: _DefinitionRequest | None = None
    ) -> None:
        if request is not None and self._is_pending_revision_sync_request(request):
            self._session.set_definition_sync_state("failed")
            self._session.set_definition_busy(False)
            self._view.set_definition_busy(False)
            self._view.set_status(tr("Definition saved; revision details could not be loaded"))
        else:
            self._view.set_status(workflow_definition_error_message(code))
        self._view.restore_revision_selector()

    def _apply_mutation_response(
        self, request: _DefinitionRequest, status_code: int, payload: object
    ) -> None:
        if not isinstance(payload, Mapping):
            self._mark_mutation_unknown(request)
            return
        definition_id = payload.get("definition_id")
        revision = payload.get("revision")
        etag = payload.get("etag")
        expected_revision = 1 if request.kind == "create" else (request.revision or 0) + 1
        # An unchanged update is acknowledged at the existing revision and ETag.
        is_noop_update_ack = (
            request.kind == "update"
            and type(revision) is int
            and revision == request.revision
            and isinstance(etag, str)
            and etag == request.etag
        )
        if (
            not isinstance(definition_id, str)
            or not _SAFE_ID.fullmatch(definition_id)
            or (request.kind == "update" and definition_id != request.definition_id)
            or type(revision) is not int
            or (revision != expected_revision and not is_noop_update_ack)
            or not isinstance(etag, str)
            or not _SAFE_ETAG.fullmatch(etag)
            or status_code not in {200, 201}
        ):
            self._mark_mutation_unknown(request)
            return
        self._pending_mutation = None
        self._selected_definition_id = definition_id
        if request.kind == "create":
            self.definition_created.emit(definition_id)
        self.definition_selected.emit(definition_id)
        self._selection_generation += 1
        self._session.acknowledge_saved_revision(
            definition_id=definition_id,
            revision=revision,
            etag=etag,
        )
        self._pending_revision_sync = _PendingRevisionSync(
            definition_id=definition_id,
            revision=revision,
            etag=etag,
            selection_generation=self._selection_generation,
            draft_generation=self._session.draft_generation,
        )
        self._interrupted_read = None
        self._session.set_mutation_state("idle")
        self._view.clear_mutation_state()
        self._session.set_definition_busy(True)
        self._view.set_definition_busy(True)
        self._view.set_status(tr("Definition saved; loading the saved revision…"))
        self._definition_rows[definition_id] = {
            **self._definition_rows.get(definition_id, {}),
            "definition_id": definition_id,
            "latest_revision": revision,
            "verification_status": "unverified",
        }
        self._view.set_definition_rows(
            [self._definition_rows[definition_id]], self._next_cursor, append=True
        )
        self._view.select_list_definition(definition_id)
        if self._view_active:
            self._continue_pending_revision_reload()

    def _apply_saved_start_response(
        self, request: _DefinitionRequest, status_code: int, payload: object
    ) -> None:
        if not isinstance(payload, Mapping):
            self._mark_saved_run_unknown(request, "invalid_response")
            return
        workflow_id = payload.get("workflow_id")
        run_id = payload.get("run_id")
        status = payload.get("status")
        if (
            status_code != 202
            or payload.get("definition_id") != request.definition_id
            or type(payload.get("revision")) is not int
            or payload.get("revision") != request.revision
            or not isinstance(workflow_id, str)
            or _SAFE_ID.fullmatch(workflow_id) is None
            or not isinstance(run_id, str)
            or _SAFE_RUN_ID.fullmatch(run_id) is None
            or not isinstance(status, str)
            or status not in _WORKFLOW_STATES
        ):
            self._mark_saved_run_unknown(request, "invalid_response")
            return
        self._pending_saved_run = None
        if self._saved_run_session is not None:
            self._saved_run_session.accept_run()
        self._view.set_status(tr("Saved revision run accepted"))
        self._update_saved_run_availability()
        self.saved_run_accepted.emit(workflow_id)

    def _mark_saved_run_unknown(
        self,
        request: _DefinitionRequest,
        code: str,
        *,
        retry_allowed: bool | None = None,
    ) -> None:
        self._pending_saved_run = request
        can_retry = self._can_request() if retry_allowed is None else retry_allowed
        message = saved_workflow_run_error_message(code)
        if code in {"workflow_needs_reconciliation", "workflow_worker_not_ready"}:
            message = tr("{p0}. The run may still exist; retry only the same request.", p0=message)
        if self._saved_run_session is not None:
            self._saved_run_session.set_unknown(retry_allowed=can_retry, message=message)
        self._update_saved_run_availability()

    def _on_workflow_failed(self, key: str, status_code: int, code: str) -> None:
        request = self._inflight
        if request is None or request.key != key:
            return
        self._inflight = None
        if not self._request_is_current(request):
            if (
                request.kind == "detail"
                and request.selection_generation == self._selection_generation
                and request.definition_id == self._selected_definition_id
                and self._pending_revision_sync is None
            ):
                self._session.set_definition_busy(False)
                self._view.set_definition_busy(False)
            elif request.kind == "layout_save":
                self._mark_layout_save_unknown(
                    "Saved layout save result is unknown; refresh before retrying"
                )
            return
        if code == "forbidden" or status_code == 403:
            self._auth_blocked_token = request.token
        if request.kind == "layout_save":
            if code == "definition_revision_not_latest":
                self._view.set_saved_layout_request_state(saving=False, refresh_required=False)
                self._view.set_status(tr("Load the latest revision before saving"))
                return
            conflict = status_code == 409 or code in {"layout_conflict", "conflict"}
            unknown = (
                conflict
                or status_code == 0
                or status_code >= 500
                or code in _UNKNOWN_CODES
                or code in {"invalid_json", "response_too_large"}
            )
            if conflict:
                self._mark_layout_save_unknown(
                    "Saved layout changed elsewhere; refresh before saving again"
                )
            elif unknown:
                self._mark_layout_save_unknown(
                    "Saved layout save result is unknown; refresh before retrying"
                )
            else:
                self._view.set_saved_layout_request_state(saving=False)
                self._view.set_status(tr("Saved layout could not be saved; preview is unchanged"))
            return
        elif request.kind == "saved_start":
            is_4xx = 400 <= status_code < 500
            unknown_codes = {
                "timeout",
                "network_error",
                "invalid_json",
                "invalid_response",
                "response_too_large",
                "workflow_needs_reconciliation",
                "workflow_worker_not_ready",
                "workflow_service_unavailable",
            }
            local_rejections = {"request_too_large", "invalid_request"}
            outcome_unknown = (
                code in {"workflow_needs_reconciliation", "workflow_worker_not_ready"}
                or status_code >= 500
                or (status_code == 0 and code not in local_rejections)
                or (not is_4xx and code in unknown_codes)
            )
            if outcome_unknown:
                self._mark_saved_run_unknown(request, code)
            else:
                self._pending_saved_run = None
                if self._saved_run_session is not None:
                    self._saved_run_session.set_failure(code)
                self._view.set_status(
                    tr(
                        "Saved revision run failed: {p0}",
                        p0=saved_workflow_run_error_message(code),
                    )
                )
                self._update_saved_run_availability()
            return
        if request.kind in {"create", "update"}:
            outcome_unknown = code in _UNKNOWN_CODES or status_code == 0 or status_code >= 500
            if outcome_unknown:
                self._mark_mutation_unknown(request)
            else:
                self._pending_mutation = None
                self._session.set_mutation_state("idle")
                self._view.clear_mutation_state()
                self._view.set_status(workflow_definition_error_message(code))
                if status_code == 412 or code == "precondition_failed":
                    self._session.set_latest_available(True)
                    self._view.set_latest_available(True)
        elif request.kind == "validate":
            self._session.set_validation_error()
            self._view.set_validation_error(code)
            self._view.set_status(
                tr(
                    "Definition validation failed: {p0}",
                    p0=workflow_definition_error_message(code),
                )
            )
            self._update_saved_run_availability()
        else:
            if request.kind == "detail":
                if self._is_pending_revision_sync_request(request):
                    self._set_detail_response_failure(code, request)
                else:
                    self._session.set_definition_busy(False)
                    self._view.set_definition_busy(False)
                    self._set_detail_response_failure(code, request)
                self._update_saved_run_availability()
            elif request.kind == "layout":
                self._set_layout_request_failure()
                self._update_saved_run_availability()
            else:
                self._view.set_status(workflow_definition_error_message(code))

    def _mark_mutation_unknown(self, request: _DefinitionRequest) -> None:
        self._pending_mutation = request
        self._session.set_mutation_state("unknown")
        self._view.set_mutation_state(unknown=True, retry_allowed=True)

    def _request_is_current(self, request: _DefinitionRequest) -> bool:
        ready, token = self._readiness_snapshot()
        if (
            self._shutdown
            or not self.is_open
            or not ready
            or token != request.token
            or request.epoch != self._epoch
        ):
            return False
        if request.kind in {"detail", "validate", "layout", "layout_save"}:
            if request.selection_generation != self._selection_generation:
                return False
            if request.kind == "detail":
                if request.definition_id != self._selected_definition_id:
                    return False
                if self._is_pending_revision_sync_request(request):
                    pending = self._pending_revision_sync
                    return (
                        pending is not None
                        and request.definition_id == self._session.current_definition_id
                    )
                return request.draft_generation == self._session.draft_generation
            if request.kind == "layout":
                return (
                    request.definition_id == self._selected_definition_id
                    and request.definition_id == self._session.current_definition_id
                    and request.revision == self._session.selected_revision
                    and request.draft_generation == self._session.draft_generation
                    and not self._session.is_dirty
                )
            if request.kind == "layout_save":
                return (
                    request.definition_id == self._selected_definition_id
                    and request.definition_id == self._session.current_definition_id
                    and request.revision == self._session.selected_revision
                    and request.draft_generation == self._session.draft_generation
                    and not self._session.is_dirty
                )
            return True
        if request.kind == "saved_start":
            return (
                self._pending_saved_run is request
                and self._saved_run_session is not None
                and request.selection_generation == self._selection_generation
                and request.definition_id == self._saved_run_session.definition.definition_id
                and request.revision == self._saved_run_session.definition.revision
            )
        return True

    def _cancel_inflight(
        self,
        *,
        mark_mutation_unknown: bool = False,
        preserve_read_intent: bool = False,
    ) -> None:
        request = self._inflight
        self._inflight = None
        if request is None:
            return
        abort = getattr(self._client, "abort_workflow_request", None)
        if callable(abort):
            abort(request.key)
        if request.kind in {"create", "update"}:
            self._pending_mutation = request
            self._session.set_mutation_state("unknown")
            self._view.set_mutation_state(unknown=True, retry_allowed=True)
        elif request.kind == "validate":
            if not preserve_read_intent:
                self._session.set_validation_error()
                self._view.set_validation_error("network_error")
                self._view.set_status(tr("Validation was interrupted"))
        elif request.kind == "detail":
            if not self._is_pending_revision_sync_request(request):
                if preserve_read_intent:
                    self._interrupted_read = _InterruptedRead(
                        kind="detail",
                        selection_generation=request.selection_generation,
                        definition_id=request.definition_id,
                        revision=request.revision,
                        latest_revision=request.latest_revision,
                        draft_generation=request.draft_generation,
                    )
                else:
                    self._session.set_definition_busy(False)
                    self._view.set_definition_busy(False)
        elif request.kind == "list" and preserve_read_intent:
            self._interrupted_read = _InterruptedRead(
                kind="list",
                selection_generation=request.selection_generation,
            )
        elif request.kind == "layout":
            self._view.set_saved_layout_request_state(loading=False)
        elif request.kind == "layout_save":
            self._mark_layout_save_unknown(
                "Saved layout save result is unknown; refresh before retrying"
            )
        elif request.kind == "saved_start":
            self._mark_saved_run_unknown(request, "network_error", retry_allowed=False)
        self._update_saved_run_availability()

    def on_close_confirmed(self) -> None:
        if self._block_during_layout_save():
            return
        if self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        self._view.discard_layout_preview()
        if self._session.is_dirty:
            self._view.clear_unapplied_graph_fragment()
            self._session.discard_draft()
            self._view.render_discarded_draft()

    def on_view_closed(self) -> None:
        if self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        self._epoch += 1
        self._selection_generation += 1
        self._interrupted_read = None
        if self._pending_revision_sync is not None:
            pending = self._pending_revision_sync
            self._pending_revision_sync = _PendingRevisionSync(
                definition_id=pending.definition_id,
                revision=pending.revision,
                etag=pending.etag,
                selection_generation=self._selection_generation,
                draft_generation=pending.draft_generation,
            )
        self._session_alive = False
        self._view_active = False
        self.closed.emit()

    def _valid_summary(self, row: Mapping[str, object]) -> bool:
        definition_id = row.get("definition_id")
        latest = row.get("latest_revision")
        verification_status = row.get("verification_status", "verified")
        if verification_status == "unverified" or verification_status == "revision_verified":
            name = row.get("document_name")
            created_at = row.get("created_at")
            updated_at = row.get("updated_at")
            return (
                isinstance(definition_id, str)
                and _SAFE_ID.fullmatch(definition_id) is not None
                and type(latest) is int
                and latest >= 1
                and (name is None or (isinstance(name, str) and len(name) <= 256))
                and isinstance(created_at, str)
                and len(created_at) <= 64
                and isinstance(updated_at, str)
                and len(updated_at) <= 64
            )
        if verification_status != "verified":
            return False
        etag = row.get("etag")
        name = row.get("document_name")
        updated_at = row.get("updated_at")
        hashes_valid = True
        for key in ("source_sha256", "canonical_sha256"):
            value = row.get(key)
            if not isinstance(value, str) or _SAFE_SHA256.fullmatch(value) is None:
                hashes_valid = False
                break
        return (
            isinstance(definition_id, str)
            and _SAFE_ID.fullmatch(definition_id) is not None
            and type(latest) is int
            and latest >= 1
            and isinstance(etag, str)
            and _SAFE_ETAG.fullmatch(etag) is not None
            and isinstance(name, str)
            and len(name) <= 256
            and isinstance(updated_at, str)
            and len(updated_at) <= 64
            and hashes_valid
        )

    def close(self, *, force: bool = False) -> None:
        if self._layout_save_active() and not force:
            self._view.set_status(tr("Wait for layout save to finish before closing."))
            return
        if self._saved_run_session is not None:
            if not self._saved_run_session.close(force=force):
                return
        if force and self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        self._view.close(force=force)

    def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._epoch += 1
        if self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        if self._saved_run_session is not None:
            self._saved_run_session.close(force=True)
        self._view.close(force=True)
        self._disconnect_client_signals()
