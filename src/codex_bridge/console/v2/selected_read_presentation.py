from __future__ import annotations

from collections.abc import Callable, Mapping

from PySide6.QtWidgets import QLabel

from ..common.thread_session import ThreadSession
from ..history_timeline import HistoryTimelineState
from ..i18n import tr
from ..widgets import HistoryPane


class SelectedReadPresentation:
    """Owns selected-read feedback and response-shape checks for the V2 thread page."""

    _READ_KINDS = {"detail", "turns", "items", "older", "status"}

    def __init__(
        self,
        session: ThreadSession,
        timeline: HistoryTimelineState,
        history_pane: HistoryPane,
        feedback_label: QLabel,
        *,
        is_closing: Callable[[], bool],
    ) -> None:
        self._session = session
        self._timeline = timeline
        self._history_pane = history_pane
        self._feedback_label = feedback_label
        self._is_closing = is_closing
        self._errors: dict[str, str] = {}
        self._items_loaded = False

    @property
    def errors(self) -> dict[str, str]:
        return self._errors

    def reset(self) -> None:
        self._errors.clear()
        self._items_loaded = False

    def show_loading(self) -> None:
        self._items_loaded = False
        self.render_feedback()
        self._history_pane.set_empty_state(tr("Loading history…"))

    def record_error(self, read_kind: str, message: str) -> None:
        if (
            self._is_closing()
            or self._session.selected_thread_id is None
            or read_kind not in self._READ_KINDS
        ):
            return
        self._errors[read_kind] = message
        if read_kind == "items" and not self._items_loaded and not self._timeline.entries:
            self._history_pane.set_error(message)
        self.render_feedback()

    def record_success(self, read_kind: str) -> None:
        if (
            self._is_closing()
            or self._session.selected_thread_id is None
            or read_kind not in self._READ_KINDS
        ):
            return
        self._errors.pop(read_kind, None)
        if read_kind in {"items", "older"}:
            self._items_loaded = True
        if read_kind == "items" and not self._timeline.entries:
            self._history_pane.set_empty_message(tr("No conversation history."))
        self.render_feedback()

    def render_feedback(self) -> None:
        if self._is_closing():
            return
        if self._session.selected_thread_id is None:
            self.set_feedback("")
            return
        messages = list(dict.fromkeys(self._errors.values()))
        if messages:
            self.set_feedback("\n".join(messages))
        elif not self._items_loaded:
            self.set_feedback(tr("Loading history…"))
        else:
            self.set_feedback("")

    def set_feedback(self, message: str) -> None:
        self._feedback_label.setText(message)
        self._feedback_label.setVisible(bool(message))

    def validate_payload(self, key: str, payload: object) -> str | None:
        selection = self._session.current_selection(key)
        thread_id = self._session.selected_thread_id
        if selection is None or thread_id is None:
            return None
        _, suffix = selection
        if suffix.startswith("history:"):
            suffix = suffix.removeprefix("history:")

        if suffix == "detail":
            if not isinstance(payload, Mapping):
                return tr("Invalid thread detail response: expected an object.")
            nested = payload.get("thread")
            if "thread" in payload and not isinstance(nested, Mapping):
                return tr("Invalid thread detail response: thread must be an object.")
            detail = nested if isinstance(nested, Mapping) else payload
            for candidate in (payload, detail):
                for id_field in ("id", "thread_id"):
                    response_id = candidate.get(id_field)
                    if isinstance(response_id, str) and response_id != thread_id:
                        return tr("Thread detail response did not match the selected thread.")
            return None

        if suffix == "status":
            if not isinstance(payload, Mapping):
                return tr("Invalid thread status response: expected an object.")
            for id_field in ("thread_id", "id"):
                response_id = payload.get(id_field)
                if isinstance(response_id, str) and response_id != thread_id:
                    return tr("Thread status response did not match the selected thread.")
            return None

        list_field = "turns" if suffix == "turns" else "items"
        if suffix in {"turns", "items"} or suffix.startswith("older:"):
            if not isinstance(payload, Mapping) or not isinstance(payload.get(list_field), list):
                return tr("Invalid thread {p0} response: expected a list.", p0=list_field)
            if list_field == "items":
                cursor = payload.get("next_cursor")
                if cursor is not None and not isinstance(cursor, str):
                    return tr(
                        "Invalid thread items response: next_cursor must be a string or null."
                    )
                for metadata_field in ("turn_model_metadata", "turn_access_metadata"):
                    metadata = payload.get(metadata_field)
                    if metadata is not None and not isinstance(metadata, Mapping):
                        return tr(
                            "Invalid thread items response: {p0} must be an object or null.",
                            p0=metadata_field,
                        )
        return None
