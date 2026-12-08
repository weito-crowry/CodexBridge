from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from .i18n import tr
from .workflow_definitions_dialog import (
    WorkflowDefinitionsDialog,
    workflow_definition_error_message,
)

if TYPE_CHECKING:
    from .main_window import MainWindow

_SAFE_ETAG = re.compile(r'^"workflow-definition-v[12]-[0-9a-f]{64}"\Z', re.ASCII)
_SAFE_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_SAFE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.ASCII)
_UNKNOWN_CODES = frozenset(
    {"timeout", "network_error", "invalid_response", "invalid_json", "http_error"}
)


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


class WorkflowDefinitionController(QObject):
    """Owns the manual saved-definition dialog requests and draft safeguards."""

    opened = Signal()
    closed = Signal()

    def __init__(
        self,
        window: MainWindow | QWidget,
        client: Any,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent or window)
        self._window = window
        self._client = client
        self._dialog = WorkflowDefinitionsDialog(parent or window)
        self._dialog.refresh_requested.connect(self.refresh)
        self._dialog.load_more_requested.connect(self.load_more)
        self._dialog.new_definition_requested.connect(self._new_definition)
        self._dialog.definition_selected.connect(self._select_definition)
        self._dialog.revision_requested.connect(self._select_revision)
        self._dialog.latest_requested.connect(self._select_latest)
        self._dialog.reload_requested.connect(self._reload_selected)
        self._dialog.validate_requested.connect(self._validate_draft)
        self._dialog.save_requested.connect(self._save_draft)
        self._dialog.retry_requested.connect(self._retry_pending_mutation)
        self._dialog.discard_pending_requested.connect(self._discard_pending_mutation)
        self._dialog.close_requested.connect(self._on_close_requested)
        self._dialog.finished.connect(self._on_dialog_finished)
        self._signal_connections: list[tuple[Any, Any]] = []
        self._connect_client_signals()
        self._availability: tuple[bool, str | None] = (False, None)
        self._epoch = 0
        self._selection_generation = 0
        self._request_number = 0
        self._inflight: _DefinitionRequest | None = None
        self._definition_rows: dict[str, dict[str, object]] = {}
        self._selected_definition_id: str | None = None
        self._next_cursor: str | None = None
        self._auth_blocked_token: str | None = None
        self._pending_mutation: _DefinitionRequest | None = None
        self._reload_after_save = False
        self._shutdown = False

    @property
    def dialog(self) -> WorkflowDefinitionsDialog:
        return self._dialog

    @property
    def is_open(self) -> bool:
        return self._dialog.isVisible()

    @property
    def has_inflight_mutation(self) -> bool:
        return self._inflight is not None and self._inflight.kind in {"create", "update"}

    def open(self) -> None:
        if self._shutdown:
            return
        if self._dialog.isVisible():
            self._dialog.raise_()
            self._dialog.activateWindow()
            return
        self._dialog.prepare_open()
        self.notify_readiness_changed()
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()
        self.opened.emit()
        if self._pending_mutation is None:
            self.refresh()
        else:
            self._dialog.set_status(
                tr("Save result is unknown. Retry the same save or discard it explicitly.")
            )

    def notify_readiness_changed(self) -> None:
        if self._shutdown:
            return
        snapshot = self._readiness_snapshot()
        if snapshot == self._availability:
            return
        old_token = self._availability[1]
        self._availability = snapshot
        self._epoch += 1
        request = self._inflight
        if request is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        if self._auth_blocked_token is not None and snapshot[1] != self._auth_blocked_token:
            self._auth_blocked_token = None
        self._dialog.set_status(
            tr("Bridge ready for saved definitions") if snapshot[0] else tr("Bridge unavailable")
        )
        if snapshot[0] and self.is_open and old_token != snapshot[1]:
            self._request_list(append=False, cursor=None)

    def refresh(self) -> None:
        self.notify_readiness_changed()
        if not self.is_open or not self._availability[0]:
            self._dialog.set_status(tr("Bridge unavailable"))
            return
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._dialog.set_status(
                tr("Retry or explicitly discard the pending save before continuing.")
            )
            return
        self._auth_blocked_token = None
        if self._inflight is not None:
            self._cancel_inflight()
        self._next_cursor = None
        self._request_list(append=False, cursor=None)

    def load_more(self) -> None:
        if (
            not self.is_open
            or self._next_cursor is None
            or self._pending_mutation is not None
            or self._inflight is not None
        ):
            return
        self._request_list(append=True, cursor=self._next_cursor)

    def _readiness_snapshot(self) -> tuple[bool, str | None]:
        can_use = getattr(self._window, "_can_display_control_token", None)
        token = getattr(self._window, "_control_token", None)
        ready = bool(callable(can_use) and can_use())
        return (ready and isinstance(token, str) and bool(token.strip()), token if ready else None)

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
            and ready
            and isinstance(token, str)
            and token == self._availability[1]
            and self._auth_blocked_token != token
        )

    def _request_list(self, *, append: bool, cursor: str | None) -> None:
        self._send_request(
            "list",
            send=lambda key, token: self._client.get_control_workflow_definitions(
                token, key=key, limit=50, cursor=cursor
            ),
            append=append,
        )

    def _request_detail(
        self, definition_id: str, *, revision: int | None, latest_revision: int
    ) -> None:
        self._dialog.set_definition_busy(True)
        self._send_request(
            "detail",
            definition_id=definition_id,
            revision=revision,
            latest_revision=latest_revision,
            send=lambda key, token: self._client.get_control_workflow_definition(
                definition_id, token, key=key, revision=revision
            ),
        )

    def _send_request(
        self,
        kind: str,
        *,
        send: Any,
        definition_id: str | None = None,
        revision: int | None = None,
        latest_revision: int | None = None,
        fingerprint: str | None = None,
        payload: Mapping[str, object] | None = None,
        etag: str | None = None,
        mutation_id: str | None = None,
        append: bool = False,
    ) -> None:
        token = self._availability[1]
        if not isinstance(token, str) or not self._can_request():
            if kind == "detail":
                self._dialog.set_definition_busy(False)
            self._dialog.set_status(tr("Bridge unavailable"))
            return
        if self._inflight is not None:
            if kind in {"detail", "validate"} and self._inflight.kind in {
                "list",
                "detail",
                "validate",
            }:
                self._cancel_inflight()
            else:
                self._dialog.set_status(tr("A saved definition request is already in progress"))
                return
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
            fingerprint=fingerprint,
            payload=copy.deepcopy(payload) if payload is not None else None,
            etag=etag,
            mutation_id=mutation_id,
        )
        self._inflight = request
        if kind in {"create", "update"}:
            self._dialog.set_mutation_state(in_flight=True)
        self._dialog.set_status(
            tr("Loading saved definitions…") if kind == "list" else tr("Loading saved revision…")
        )
        accepted = send(key, token)
        if not accepted and self._inflight == request:
            self._inflight = None
            if kind in {"create", "update"}:
                self._dialog.clear_mutation_state()
            self._dialog.set_status(workflow_definition_error_message("invalid_request"))

    def _select_definition(self, definition_id: str) -> None:
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._dialog.select_list_definition(self._dialog.current_definition_id)
            return
        if self._dialog.is_dirty and not self._dialog.confirm_discard(tr("changing definitions")):
            self._dialog.select_list_definition(self._dialog.current_definition_id)
            return
        self._dialog.discard_draft()
        row = self._definition_rows.get(definition_id)
        if row is None:
            self._dialog.select_list_definition(self._dialog.current_definition_id)
            return
        latest = row["latest_revision"]
        if type(latest) is not int:
            return
        self._selection_generation += 1
        self._selected_definition_id = definition_id
        self._request_detail(definition_id, revision=None, latest_revision=latest)

    def _select_revision(self, definition_id: str, revision: int) -> None:
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._dialog.restore_revision_selector()
            return
        if self._dialog.is_dirty and not self._dialog.confirm_discard(tr("changing revisions")):
            self._dialog.restore_revision_selector()
            return
        self._dialog.discard_draft()
        latest = self._dialog.latest_revision
        if not 1 <= revision <= latest or definition_id != self._dialog.current_definition_id:
            self._dialog.restore_revision_selector()
            return
        self._selection_generation += 1
        self._selected_definition_id = definition_id
        self._request_detail(definition_id, revision=revision, latest_revision=latest)

    def _select_latest(self) -> None:
        if self._pending_mutation is not None or self.has_inflight_mutation:
            self._dialog.restore_revision_selector()
            return
        definition_id = self._dialog.current_definition_id
        latest = self._dialog.latest_revision
        if definition_id is None or latest < 1:
            return
        if self._dialog.is_dirty and not self._dialog.confirm_discard(
            tr("loading the latest revision")
        ):
            self._dialog.restore_revision_selector()
            return
        if self._inflight is not None:
            self._cancel_inflight()
        self._dialog.discard_draft()
        self._selection_generation += 1
        self._selected_definition_id = definition_id
        self._request_detail(definition_id, revision=None, latest_revision=latest)

    def _new_definition(self) -> None:
        if self._pending_mutation is not None or self.has_inflight_mutation:
            return
        if self._dialog.is_dirty and not self._dialog.confirm_discard(
            tr("starting a new definition")
        ):
            return
        if self._inflight is not None:
            self._cancel_inflight()
        if self._inflight is not None:
            self._cancel_inflight()
        self._selection_generation += 1
        self._selected_definition_id = None
        self._dialog.discard_draft()
        self._dialog.begin_new_draft()

    def _reload_selected(self) -> None:
        if self._pending_mutation is not None or self.has_inflight_mutation:
            return
        if self._dialog.is_dirty and not self._dialog.confirm_discard(
            tr("reloading this revision")
        ):
            return
        self._dialog.discard_draft()
        selection = self._dialog.reload_payload()
        if selection is None:
            return
        definition_id, revision = selection
        self._selection_generation += 1
        self._request_detail(
            definition_id,
            revision=revision,
            latest_revision=self._dialog.latest_revision,
        )

    def _validate_draft(self) -> None:
        if (
            self._pending_mutation is not None
            or self.has_inflight_mutation
            or self._dialog.definition_busy
        ):
            return
        payload, error = self._dialog.draft_payload()
        if error is not None or payload is None:
            self._dialog.set_validation_error(error or "invalid_request")
            return
        fingerprint = self._dialog.draft_fingerprint()
        self._send_request(
            "validate",
            fingerprint=fingerprint,
            payload=payload,
            send=lambda key, token: self._client.validate_control_workflow_definition(
                token, payload, key=key
            ),
        )

    def _save_draft(self) -> None:
        if (
            self._pending_mutation is not None
            or self.has_inflight_mutation
            or self._dialog.definition_busy
        ):
            return
        if self._inflight is not None:
            if self._inflight.kind in {"list", "detail", "validate"}:
                self._cancel_inflight()
            else:
                return
        payload, error = self._dialog.draft_payload()
        if error is not None or payload is None:
            self._dialog.set_status(workflow_definition_error_message(error or "invalid_request"))
            return
        if self._dialog.is_new_draft:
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
            definition_id = self._dialog.current_definition_id
            etag = self._dialog.etag
            if (
                definition_id is None
                or self._dialog.selected_revision != self._dialog.latest_revision
                or etag is None
                or not _SAFE_ETAG.fullmatch(etag)
            ):
                self._dialog.set_status(tr("Load the latest revision before saving"))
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
                revision=self._dialog.latest_revision,
                payload=copy.deepcopy(payload),
                etag=etag,
                mutation_id=mutation_id,
            )
        self._send_mutation(request)

    def _send_mutation(self, frozen: _DefinitionRequest) -> None:
        if not self._can_request() or self._inflight is not None:
            self._dialog.set_status(tr("Bridge unavailable"))
            return
        if frozen.payload is None:
            self._dialog.set_status(workflow_definition_error_message("invalid_request"))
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
        self._dialog.set_mutation_state(in_flight=True)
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
            self._dialog.clear_mutation_state()
            self._dialog.set_status(workflow_definition_error_message("invalid_request"))

    def _retry_pending_mutation(self) -> None:
        if self._pending_mutation is None or self._inflight is not None:
            return
        if not self._can_request():
            self._dialog.set_status(tr("Bridge unavailable"))
            return
        self._send_mutation(self._pending_mutation)

    def _discard_pending_mutation(self) -> None:
        if self._pending_mutation is None:
            return
        answer = QMessageBox.question(
            self._dialog,
            tr("Discard unresolved save"),
            tr("Discard the unresolved save request? The server may already have applied it."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._pending_mutation = None
        self._dialog.clear_mutation_state()
        self._dialog.set_status(tr("Pending save discarded; the draft is still available."))

    def _on_workflow_succeeded(self, key: str, status_code: int, payload: object) -> None:
        request = self._inflight
        if request is None or request.key != key:
            return
        self._inflight = None
        if not self._request_is_current(request):
            if request.kind in {"create", "update"}:
                self._pending_mutation = request
                self._dialog.set_mutation_state(unknown=True, retry_allowed=True)
            return
        if request.kind == "list":
            self._apply_list_response(request, payload)
        elif request.kind == "detail":
            self._dialog.set_definition_busy(False)
            self._apply_detail_response(request, payload)
        elif request.kind == "validate":
            self._dialog.set_validation_result(payload, fingerprint=request.fingerprint or "")
        elif request.kind in {"create", "update"}:
            self._apply_mutation_response(request, status_code, payload)

    def _apply_list_response(self, request: _DefinitionRequest, payload: object) -> None:
        if not isinstance(payload, Mapping):
            self._dialog.set_status(workflow_definition_error_message("invalid_response"))
            return
        definitions = payload.get("definitions")
        cursor = payload.get("next_cursor")
        if (
            not isinstance(definitions, list)
            or len(definitions) > 100
            or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 512))
        ):
            self._dialog.set_status(workflow_definition_error_message("invalid_response"))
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
        self._dialog.set_definition_rows(valid_rows, cursor, append=append)
        self._dialog.set_status(tr("Saved definition list updated"))
        if prior_id is not None and prior_id not in self._definition_rows:
            self._dialog.select_list_definition(None)
        elif prior_id is not None:
            self._dialog.select_list_definition(prior_id)
            current_row = self._definition_rows.get(prior_id)
            latest = current_row.get("latest_revision") if current_row is not None else None
            if type(latest) is int:
                self._dialog.set_latest_revision(latest)
        elif valid_rows:
            first_id = valid_rows[0]["definition_id"]
            if isinstance(first_id, str):
                self._dialog.select_list_definition(first_id)
                self._select_definition(first_id)

    def _apply_detail_response(self, request: _DefinitionRequest, payload: object) -> None:
        if request.definition_id is None or not isinstance(payload, Mapping):
            self._dialog.set_status(workflow_definition_error_message("invalid_response"))
            self._dialog.restore_revision_selector()
            return
        row = self._definition_rows.get(request.definition_id)
        if row is None:
            self._dialog.set_status(workflow_definition_error_message("invalid_response"))
            return
        latest = (
            request.latest_revision
            if request.latest_revision is not None
            else row.get("latest_revision")
        )
        if type(latest) is not int:
            self._dialog.set_status(workflow_definition_error_message("invalid_response"))
            return
        revision = payload.get("revision")
        if request.revision is None:
            if type(revision) is not int or revision < latest:
                self._dialog.set_status(workflow_definition_error_message("invalid_response"))
                return
            selected = revision
            latest = revision
            row["latest_revision"] = revision
        else:
            selected = request.revision
            latest = max(latest, selected)
        if not self._dialog.load_revision(
            payload,
            definition_id=request.definition_id,
            latest_revision=latest,
            selected_revision=selected,
        ):
            self._dialog.set_status(workflow_definition_error_message("invalid_response"))
            self._dialog.restore_revision_selector()
            return
        self._dialog.select_list_definition(request.definition_id)
        self._selected_definition_id = request.definition_id
        self._dialog.set_status(tr("Saved revision loaded"))
        if self._reload_after_save:
            self._reload_after_save = False
            self.refresh()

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
        if (
            not isinstance(definition_id, str)
            or not _SAFE_ID.fullmatch(definition_id)
            or (request.kind == "update" and definition_id != request.definition_id)
            or type(revision) is not int
            or revision != expected_revision
            or not isinstance(etag, str)
            or not _SAFE_ETAG.fullmatch(etag)
            or status_code not in {200, 201}
        ):
            self._mark_mutation_unknown(request)
            return
        self._pending_mutation = None
        self._dialog.clear_mutation_state()
        self._dialog.set_status(tr("Definition saved; reloading the saved revision…"))
        self._definition_rows[definition_id] = {
            **self._definition_rows.get(definition_id, {}),
            "definition_id": definition_id,
            "latest_revision": revision,
        }
        self._dialog.set_definition_rows(
            [self._definition_rows[definition_id]], self._next_cursor, append=True
        )
        self._dialog.select_list_definition(definition_id)
        self._selected_definition_id = definition_id
        self._selection_generation += 1
        self._reload_after_save = True
        self._request_detail(definition_id, revision=revision, latest_revision=revision)

    def _on_workflow_failed(self, key: str, status_code: int, code: str) -> None:
        request = self._inflight
        if request is None or request.key != key:
            return
        self._inflight = None
        if not self._request_is_current(request):
            return
        if code == "forbidden" or status_code == 403:
            self._auth_blocked_token = request.token
        if request.kind in {"create", "update"}:
            outcome_unknown = code in _UNKNOWN_CODES or status_code == 0 or status_code >= 500
            if outcome_unknown:
                self._mark_mutation_unknown(request)
            else:
                self._pending_mutation = None
                self._dialog.clear_mutation_state()
                self._dialog.set_status(workflow_definition_error_message(code))
                if status_code == 412 or code == "precondition_failed":
                    self._dialog.set_latest_available(True)
        elif request.kind == "validate":
            self._dialog.set_validation_error(code)
        else:
            if request.kind == "detail":
                self._dialog.set_definition_busy(False)
            self._dialog.set_status(workflow_definition_error_message(code))
            if request.kind == "detail":
                self._dialog.restore_revision_selector()
            if self._reload_after_save:
                self._reload_after_save = False
                self.refresh()

    def _mark_mutation_unknown(self, request: _DefinitionRequest) -> None:
        self._pending_mutation = request
        self._dialog.set_mutation_state(unknown=True, retry_allowed=True)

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
        if request.kind in {"detail", "validate"}:
            if request.kind == "detail" and request.definition_id != self._selected_definition_id:
                return False
            return request.selection_generation == self._selection_generation
        return True

    def _cancel_inflight(self, *, mark_mutation_unknown: bool = False) -> None:
        request = self._inflight
        self._inflight = None
        if request is None:
            return
        abort = getattr(self._client, "abort_workflow_request", None)
        if callable(abort):
            abort(request.key)
        if request.kind in {"create", "update"}:
            self._pending_mutation = request
            self._dialog.set_mutation_state(unknown=True, retry_allowed=True)
        elif request.kind == "validate":
            self._dialog.set_validation_error("network_error")
        elif request.kind == "detail":
            self._dialog.set_definition_busy(False)

    def _on_close_requested(self) -> None:
        if self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        if self._dialog.is_dirty:
            self._dialog.discard_draft()

    def _on_dialog_finished(self, _result: int) -> None:
        self._epoch += 1
        self._selection_generation += 1
        if self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        self.closed.emit()

    def _valid_summary(self, row: Mapping[str, object]) -> bool:
        definition_id = row.get("definition_id")
        latest = row.get("latest_revision")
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
        if self._dialog.isVisible():
            if force:
                if self._inflight is not None:
                    self._cancel_inflight(mark_mutation_unknown=True)
                self._dialog.force_close()
            else:
                self._dialog.close()

    def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._epoch += 1
        if self._inflight is not None:
            self._cancel_inflight(mark_mutation_unknown=True)
        self._dialog.force_close()
        self._disconnect_client_signals()
