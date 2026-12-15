from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote

from PySide6.QtWidgets import QInputDialog, QLineEdit, QWidget

from .codex_links import codex_thread_uri
from .common.thread_selection import ThreadSelectionController
from .common.thread_session import ThreadSession
from .i18n import tr
from .widget_helpers import copy_to_clipboard
from .widgets import TimelineEntry, format_thread_content, timeline_entries

if TYPE_CHECKING:
    from .main_window import MainWindow


class ThreadInteractionClientPort(Protocol):
    def get_json(self, path: str, *, key: str, query: dict[str, object] | None = None) -> bool: ...

    def post_json(self, path: str, payload: dict[str, object], *, key: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class ThreadInteractionPorts:
    client: ThreadInteractionClientPort
    parent: QWidget
    thread_name: Callable[[str], str]
    update_thread_name: Callable[[str, str], None]
    open_uri: Callable[[str], bool]
    report_status: Callable[[str], None]
    copy_to_clipboard: Callable[[str], object]


class ThreadInteractionOperations:
    """Shared thread operations behind narrow Console connection ports."""

    def __init__(self, ports: ThreadInteractionPorts) -> None:
        self._ports = ports
        self._pending_rename_names: dict[str, str] = {}
        self._thread_copy_sequence = 0
        self._pending_thread_copies: dict[str, tuple[str, list[TimelineEntry]]] = {}

    def rename_thread(
        self,
        thread_id: str,
        *,
        get_text: Callable[..., tuple[str, bool]] | None = None,
    ) -> None:
        name, accepted = (get_text or QInputDialog.getText)(
            self._ports.parent,
            tr("Rename"),
            tr("Name:"),
            QLineEdit.EchoMode.Normal,
            self._ports.thread_name(thread_id),
        )
        if not accepted or not name.strip():
            return
        key = f"rename:{thread_id}"
        if key in self._pending_rename_names:
            return
        if self._ports.client.post_json(
            f"/ui-api/threads/{quote(thread_id, safe='')}/name",
            {"name": name},
            key=key,
        ):
            self._pending_rename_names[key] = name
        else:
            self._ports.report_status(tr("Could not rename thread"))

    def apply_rename_success(self, key: str) -> None:
        name = self._pending_rename_names.pop(key, None)
        if name is not None:
            self._ports.update_thread_name(key.removeprefix("rename:"), name)

    def discard_rename(self, key: str) -> None:
        if self._pending_rename_names.pop(key, None) is not None:
            self._ports.report_status(tr("Could not rename thread"))

    def open_thread_in_codex(self, thread_id: str) -> None:
        try:
            opened = self._ports.open_uri(codex_thread_uri(thread_id))
        except Exception:
            opened = False
        if not opened:
            self._ports.report_status(
                tr(
                    "Could not open thread in Codex App. Check that the codex:// URI handler "
                    "is available."
                )
            )

    def copy_thread_content(self, thread_id: str) -> None:
        self._thread_copy_sequence += 1
        key = f"copy-thread:{self._thread_copy_sequence}"
        self._pending_thread_copies[key] = (thread_id, [])
        if not self._request_thread_copy_page(key, thread_id):
            self._pending_thread_copies.pop(key, None)
            self._ports.report_status(tr("Could not copy thread content"))

    def _request_thread_copy_page(
        self, key: str, thread_id: str, cursor: str | None = None
    ) -> bool:
        query: dict[str, object] = {"limit": 100, "sort_direction": "desc"}
        if cursor is not None:
            query["cursor"] = cursor
        return self._ports.client.get_json(
            f"/ui-api/threads/{quote(thread_id, safe='')}/items",
            key=key,
            query=query,
        )

    def apply_thread_copy_page(
        self,
        key: str,
        payload: object,
        *,
        copy_to_clipboard_callback: Callable[[str], object] | None = None,
    ) -> None:
        pending = self._pending_thread_copies.get(key)
        if pending is None:
            return
        if not isinstance(payload, Mapping):
            self._pending_thread_copies.pop(key, None)
            self._ports.report_status(tr("Could not copy thread content"))
            return
        thread_id, entries = pending
        existing = {(entry.turn_id, entry.item_id) for entry in entries}
        page_entries = tuple(
            entry
            for entry in timeline_entries(payload)
            if (entry.turn_id, entry.item_id) not in existing
        )
        entries[0:0] = page_entries
        next_cursor = payload.get("next_cursor")
        if isinstance(next_cursor, str) and next_cursor:
            if self._request_thread_copy_page(key, thread_id, next_cursor):
                return
            self._pending_thread_copies.pop(key, None)
            self._ports.report_status(tr("Could not copy thread content"))
            return
        (copy_to_clipboard_callback or self._ports.copy_to_clipboard)(
            format_thread_content(entries)
        )
        self._pending_thread_copies.pop(key, None)

    def discard_copy(self, key: str) -> None:
        if self._pending_thread_copies.pop(key, None) is not None:
            self._ports.report_status(tr("Could not copy thread content"))

    def cancel_pending_copies(self) -> None:
        self._pending_thread_copies.clear()


class ThreadInteractionController:
    def __init__(self, window: MainWindow) -> None:
        self._window = window
        self._operations = ThreadInteractionOperations(
            ThreadInteractionPorts(
                client=window._client,
                parent=window,
                thread_name=window.thread_pane.thread_name,
                update_thread_name=window.thread_pane.update_thread_name,
                open_uri=lambda uri: window._codex_uri_opener(uri),
                report_status=window.bottom_status_label.setText,
                copy_to_clipboard=copy_to_clipboard,
            )
        )
        self._selection_controller = ThreadSelectionController(
            window._thread_session,
            reset_history_requests=lambda: window._history_requests.reset(),
            reset_history_stream=lambda thread_id: window._history_stream.reset_selection(
                thread_id
            ),
            reset_history_timeline=window._history_timeline.reset,
            abort_selection_requests=window._selection_read_binding.abort_selection_requests,
            stop_selected_stream=window._client.stop_stream,
            stop_status_timer=window.selected_status_timer.stop,
            show_empty_state=self._show_empty_selection,
            show_loading_state=self._show_loading_selection,
            start_status_timer=window.selected_status_timer.start,
            request_snapshot=self._request_snapshot,
        )

    @property
    def _pending_rename_names(self) -> dict[str, str]:
        return self._operations._pending_rename_names

    @property
    def _thread_copy_sequence(self) -> int:
        return self._operations._thread_copy_sequence

    @_thread_copy_sequence.setter
    def _thread_copy_sequence(self, value: int) -> None:
        self._operations._thread_copy_sequence = value

    @property
    def _pending_thread_copies(self) -> dict[str, tuple[str, list[TimelineEntry]]]:
        return self._operations._pending_thread_copies

    def _show_empty_selection(self) -> None:
        self._window.stream_status_label.setText(tr("Stream: idle"))
        self._window._sync_empty_state()

    def _show_loading_selection(self) -> None:
        self._window.history_pane.set_empty_state(tr("Loading history…"))
        self._window.activity_pane.set_loading_state(tr("Loading activity…"))

    def _rename_thread(
        self,
        thread_id: str,
        *,
        get_text: Callable[..., tuple[str, bool]] | None = None,
    ) -> None:
        self._operations.rename_thread(thread_id, get_text=get_text)

    def apply_rename_success(self, key: str) -> None:
        self._operations.apply_rename_success(key)

    def discard_rename(self, key: str) -> None:
        self._operations.discard_rename(key)

    def _open_thread_in_codex(self, thread_id: str) -> None:
        self._operations.open_thread_in_codex(thread_id)

    def _copy_thread_content(self, thread_id: str) -> None:
        self._operations.copy_thread_content(thread_id)

    def _request_thread_copy_page(
        self, key: str, thread_id: str, cursor: str | None = None
    ) -> bool:
        return self._operations._request_thread_copy_page(key, thread_id, cursor)

    def _apply_thread_copy_page(
        self,
        key: str,
        payload: object,
        *,
        copy_to_clipboard: Callable[[str], object],
    ) -> None:
        self._operations.apply_thread_copy_page(
            key, payload, copy_to_clipboard_callback=copy_to_clipboard
        )

    def discard_copy(self, key: str) -> None:
        self._operations.discard_copy(key)

    def _thread_path(self, suffix: str = "") -> str:
        return self._window._selection_read_binding.thread_path(suffix)

    def _request_snapshot(self, generation: int) -> None:
        self._window._selection_read_binding.request_snapshot(
            generation,
            self._window._request_history_snapshot,
        )

    def _request_selected_status(self) -> None:
        self._window._selection_read_binding.request_selected_status()

    def on_bridge_generation_changed(self, _previous: int, _current: int) -> None:
        window = self._window
        if window._closing:
            return
        window._history_requests.reset()
        window._history_stream.reset_selection(window._selected_thread_id)
        window._client.stop_stream()
        if window._selected_thread_id is not None:
            window._selection_read_binding.request_refresh(
                window._selection_generation,
                window._request_selected_history,
            )

    def select_thread(self, thread_id: str | None) -> None:
        self._selection_controller.select_thread(thread_id)

    @staticmethod
    def _selection_key(key: str) -> tuple[int, str] | None:
        return ThreadSession.parse_selection_key(key)

    def _is_current_selection(self, key: str) -> tuple[int, str] | None:
        return self._window._thread_session.current_selection(key)
