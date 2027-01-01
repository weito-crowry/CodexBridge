from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox

from .codex_resolver import CodexResolution
from .codex_update_controller import CodexUpdatePresentation
from .codex_updates import CodexUpdateInfo
from .common.thread_list_activity import ThreadListProjection
from .i18n import tr
from .runtime_ui import runtime_state_display
from .usage_presentation import UsagePresentation

if TYPE_CHECKING:
    from .main_window import MainWindow


def render_external_running_threads(
    window: MainWindow,
    threads: Mapping[str, Mapping[str, object]],
) -> None:
    normalized = {thread_id: dict(thread) for thread_id, thread in threads.items()}
    window._external_running_threads = normalized
    window.thread_pane.set_external_running_threads(normalized)
    window.thread_pane.restore_selected_thread(window._thread_session.selected_thread_id)


def render_thread_list_projection(window: MainWindow, projection: ThreadListProjection) -> None:
    threads = [dict(thread) for thread in projection.threads]
    window.thread_pane.set_threads(
        threads,
        thread_statuses=projection.session.thread_turn_statuses,
        project_names=projection.project_names,
        has_more=projection.has_more_threads,
        loading_more=projection.loading_more_threads,
        normal_request_id=projection.normal_request_id,
        active_request_id=projection.active_request_id,
    )
    window.thread_pane.restore_selected_thread(projection.session.selected_thread_id)
    if not threads and window.thread_pane.thread_count == 0:
        window.thread_pane.set_empty_state(tr("No threads found."))
    window._sync_empty_state()


def apply_items(
    window: MainWindow,
    payload: object,
    *,
    prepend: bool,
    live_refresh: bool = False,
) -> None:
    if window._history_timeline.apply_items(payload, prepend=prepend, live_refresh=live_refresh):
        window._render_timeline(prepend=prepend)
        thread_id = window._selected_thread_id
        generation = window._selection_generation
        if thread_id is not None:
            window._composer_controller.apply_history_model_metadata(
                thread_id,
                generation,
                tuple(
                    entry.turn_id
                    for entry in window._history_timeline.entries
                    if isinstance(entry.turn_id, str)
                ),
                window._history_timeline.turn_model_metadata,
                turn_access_metadata=window._history_timeline.turn_access_metadata,
            )


def render_timeline(window: MainWindow, *, prepend: bool = False) -> None:
    snapshot = window._history_timeline.render(
        selected_thread_id=window._selected_thread_id,
        usage_snapshots=window._usage_snapshots,
    )
    window.history_pane.set_timeline(
        snapshot.entries,
        has_older=snapshot.has_older,
        turn_statuses=snapshot.turn_statuses,
        turn_model_metadata=snapshot.turn_model_metadata,
        turn_usage_snapshots=snapshot.turn_usage_snapshots,
        prepend=prepend,
    )


def apply_status(window: MainWindow, payload: object) -> None:
    window._history_stream.apply_status(payload)
    if isinstance(payload, Mapping) and isinstance(last := payload.get("last_turn"), Mapping):
        if isinstance(thread_id := payload.get("thread_id"), str):
            window.thread_pane.set_last_turn(thread_id, last)


def update_thread_activity(window: MainWindow, thread_id: str, state: str) -> None:
    window._thread_session.update_thread_activity(thread_id, state)
    window.thread_pane.set_thread_statuses(window._thread_session.snapshot().thread_turn_statuses)


def load_older(window: MainWindow) -> None:
    if window._selected_thread_id is None or window._next_cursor is None:
        return
    window._history_requests.request_older(window._history_request_context())


def apply_activity(window: MainWindow, generation: int, payload: object) -> None:
    if not window._history_stream.apply_activity(generation, payload):
        return
    assert isinstance(payload, Mapping)
    thread_id = payload.get("thread_id")
    if not isinstance(thread_id, str):
        return
    window._notification_controller.handle_activity(payload)
    window._update_thread_status_from_activity(payload)


def observe_approval_resolved_activity(
    window: MainWindow,
    payload: Mapping[str, object],
) -> bool:
    resolved = window._approval_controller.observe_resolved_activity(payload)
    window.activity_pane.refresh_approval_state()
    return resolved


def apply_json_error(window: MainWindow, key: str, message: str) -> None:
    window._api_result_dispatcher.apply_error(key, message)


def present_codex_resolution(window: MainWindow, resolution: CodexResolution) -> None:
    if window._closing:
        return
    window.codex_status_label.setText(
        tr("Codex: {p0} · {p1}", p0=resolution.version, p1=resolution.source)
    )
    window.codex_status_label.setToolTip("")
    window._update_start_button()
    window._sync_codex_update_controls()
    window._schedule_codex_update_auto_check()
    window._maybe_auto_start_bridge()


def present_codex_status(window: MainWindow, message: str, tooltip: str) -> None:
    window.codex_status_label.setText(message)
    window.codex_status_label.setToolTip(tooltip)


def render_codex_update_presentation(
    window: MainWindow,
    presentation: CodexUpdatePresentation,
) -> None:
    window.codex_latest_label.setText(presentation.latest_version)
    window.codex_update_status_label.setText(presentation.status_text)
    window.codex_update_message_label.setText(presentation.message)
    window.codex_update_banner_label.setText(presentation.banner_text)
    window.codex_update_banner_label.setVisible(presentation.banner_visible)
    window.codex_update_check_button.setEnabled(presentation.check_enabled)
    window.codex_update_button.setEnabled(presentation.update_enabled)


def confirm_codex_update_install(
    window: MainWindow,
    _info: CodexUpdateInfo,
    _resolution: CodexResolution,
) -> bool:
    answer = QMessageBox.question(
        window,
        tr("Update Codex"),
        tr("Install the available Codex update now?"),
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def present_runtime_state(window: MainWindow, state: str, label: str | None = None) -> None:
    window.runtime_status_label.setText(runtime_state_display(state, label))


def render_usage_presentation(window: MainWindow, presentation: UsagePresentation) -> None:
    window._usage_view_binding.render(presentation)


def render_usage_status(window: MainWindow) -> None:
    window._usage_presentation.render_usage_status()
