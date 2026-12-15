from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QLabel, QWidget

from ..common.runtime import RuntimeController, RuntimeTimerCollection
from ..i18n import tr
from ..usage import CodexUsage, CodexUsageSnapshot, parse_codex_usage
from ..usage_history import record_usage_sample
from ..usage_history_window import UsageHistoryWindow
from ..usage_presentation import (
    UsageHistoryWindowPort,
    UsagePresentation,
    UsagePresentationController,
    UsagePresentationPorts,
)
from ..usage_requests import UsageRequestCoordinator, UsageRequestPorts, UsageTimerPort
from ..usage_shortcut_label import UsageShortcutLabel
from ..usage_snapshots import (
    UsageSnapshotPorts,
    UsageSnapshotStore,
    UsageSnapshotTimerPort,
)
from ..usage_view_binding import UsagePresentationViewBinding


class V2UsageFeature:
    """Compose V2's compact usage shortcut with the shared usage services."""

    def __init__(
        self,
        *,
        parent: QWidget,
        client: Any,
        runtime: RuntimeController,
        timers: RuntimeTimerCollection,
        history_database_path: Path,
        settings: QSettings,
        appearance: Callable[[], Any | None],
        status_label: UsageShortcutLabel,
        detail_label: QLabel,
        selected_thread_id: Callable[[], str | None],
        has_timeline_entry_for_turns: Callable[[set[str]], bool],
        render_timeline: Callable[[], None],
    ) -> None:
        self._parent = parent
        self._client = client
        self._runtime = runtime
        self._timers = timers
        self._history_database_path = history_database_path
        self._settings = settings
        self._appearance = appearance
        self._selected_thread_id = selected_thread_id
        self._has_timeline_entry_for_turns = has_timeline_entry_for_turns
        self._render_timeline = render_timeline
        self._history_window: UsageHistoryWindow | None = None
        self._last_observed_at: datetime | None = None
        self._last_result_has_usage = False
        self._stale = True
        self._handling_error_mode: str | None = None
        self._request_identity = self._current_identity()

        self._view_binding = UsagePresentationViewBinding(
            status_label,
            detail_label,
            appearance,
        )
        self._presentation = UsagePresentationController(
            UsagePresentationPorts(
                render=self._render_presentation,
                history_database_path=lambda: self._history_database_path,
                history_window=lambda: cast(
                    UsageHistoryWindowPort | None,
                    self._history_window,
                ),
            )
        )
        self._requests: UsageRequestCoordinator
        self._snapshots = UsageSnapshotStore(
            UsageSnapshotPorts(
                snapshot_timer=lambda: cast(
                    UsageSnapshotTimerPort,
                    self._timers.turn_usage_snapshot_timer,
                ),
                is_closing=lambda: self._runtime._closing,
                usage_ready=self._usage_ready,
                request_in_flight=lambda: self._requests.request_in_flight,
                initial_request_pending=lambda: self._timers.usage_initial_timer.isActive(),
                retry_pending=lambda: self._timers.usage_retry_timer.isActive(),
                start_usage_request=self._start_usage_request,
                selected_thread_id=self._selected_thread_id,
                has_timeline_entry_for_turns=self._has_timeline_entry_for_turns,
                render_timeline=self._render_timeline,
            )
        )
        self._requests = UsageRequestCoordinator(
            UsageRequestPorts(
                client=self._client,
                is_closing=lambda: self._runtime._closing,
                usage_ready=self._usage_ready,
                initial_timer=lambda: cast(UsageTimerPort, self._timers.usage_initial_timer),
                retry_timer=lambda: cast(UsageTimerPort, self._timers.usage_retry_timer),
                poll_timer=lambda: cast(UsageTimerPort, self._timers.usage_poll_timer),
                snapshot_timer=lambda: cast(UsageTimerPort, self._timers.turn_usage_snapshot_timer),
                snapshot=self._snapshots,
                apply_usage=self._apply_usage,
                apply_failure=self._apply_failure,
                record_usage_history=self._record_usage_history,
            )
        )
        status_label.activated.connect(self.open_history_window)
        self._presentation.render_usage_status()

    @property
    def history_window(self) -> UsageHistoryWindow | None:
        return self._history_window

    @property
    def presentation_controller(self) -> UsagePresentationController:
        return self._presentation

    @property
    def usage(self) -> CodexUsage:
        return self._presentation.usage

    @property
    def usage_snapshots(self) -> dict[tuple[str, str], CodexUsageSnapshot | None]:
        return self._snapshots.usage_snapshots

    @property
    def request_mode(self) -> str | None:
        return self._requests.request_mode

    @property
    def stale(self) -> bool:
        return self._stale

    def _current_identity(self) -> tuple[int, int | None]:
        token = self._runtime._control_token
        return (
            self._runtime._bridge_generation,
            id(token) if isinstance(token, str) else None,
        )

    def synchronize_identity(self) -> bool:
        identity = self._current_identity()
        if identity == self._request_identity:
            return False
        self.invalidate_sequence()
        self._request_identity = identity
        if self._usage_ready() and not self._runtime._closing:
            self._requests.begin_sequence()
        return True

    def _usage_ready(self) -> bool:
        return self._runtime._bridge_ready and self._runtime._app_server_ready

    def begin_sequence(self) -> None:
        if self.synchronize_identity():
            return
        if self._runtime._closing or not self._usage_ready():
            return
        if self._requests.sequence_active:
            return
        self._requests.begin_sequence()

    def invalidate_sequence(self) -> None:
        self._requests.invalidate_sequence()
        self._snapshots.pending_turns.clear()
        self._snapshots.request_turns.clear()
        self._request_identity = self._current_identity()
        self._last_result_has_usage = False
        self._stale = True
        self._presentation.apply_usage_failure(tr("Unavailable"))

    def request_usage(self, *, force: bool = False) -> None:
        self.synchronize_identity()
        self._last_result_has_usage = False
        self._requests.request_usage(force=force)
        self._capture_request_identity()

    def initial_timeout(self) -> None:
        self.synchronize_identity()
        self._requests.initial_timeout()
        self._capture_request_identity()

    def retry_timeout(self) -> None:
        self.synchronize_identity()
        self._requests.retry_timeout()
        self._capture_request_identity()

    def poll_timeout(self) -> None:
        self.synchronize_identity()
        self._requests.poll_timeout()
        self._capture_request_identity()

    def snapshot_timeout(self) -> None:
        self.synchronize_identity()
        self._snapshots.on_timeout()
        self._capture_request_identity()

    def schedule_turn_snapshot(self, thread_id: str, turn_id: str) -> None:
        self._snapshots.schedule_turn(thread_id, turn_id)

    def _start_usage_request(self, mode: str) -> bool:
        self.synchronize_identity()
        started = self._requests.start_request(mode)
        self._capture_request_identity()
        return started

    def _capture_request_identity(self) -> None:
        if self._requests.request_in_flight:
            self._request_identity = self._current_identity()

    def apply_result(self, payload: object) -> None:
        if not self._requests.request_in_flight:
            return
        if self._request_identity != self._current_identity():
            self.synchronize_identity()
            return
        self._last_result_has_usage = False
        self._requests.apply_result(payload)

    def apply_error(self, message: str) -> None:
        if not self._requests.request_in_flight:
            return
        if self._request_identity != self._current_identity():
            self.synchronize_identity()
            return
        self._handling_error_mode = self._requests.request_mode
        self._last_result_has_usage = False
        try:
            self._requests.apply_error(message)
        finally:
            self._handling_error_mode = None

    def _apply_usage(self, payload: object) -> None:
        usage = parse_codex_usage(payload)
        if usage.five_hour is None and usage.weekly is None:
            self._stale = True
            self._presentation.apply_usage_failure(tr("Unavailable"))
            return
        self._last_result_has_usage = True
        self._last_observed_at = datetime.now().astimezone()
        self._stale = False
        self._presentation.apply_usage(payload)

    def _apply_failure(self, message: str) -> None:
        if self._handling_error_mode == "turn_snapshot":
            return
        self._stale = True
        self._presentation.apply_usage_failure(message)

    def _render_presentation(self, presentation: UsagePresentation) -> None:
        status_text = presentation.status_text
        tooltip = presentation.tooltip
        detail = presentation.detail
        if self._stale:
            stale_text = tr("Stale")
            status_text += f" · {stale_text}"
            tooltip = f"{tooltip}\n{stale_text}"
            detail = f"{detail}\n{stale_text}" if detail else stale_text
        if self._last_observed_at is not None:
            retrieved_at = self._last_observed_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            retrieved_text = tr("Updated: {p0}", p0=retrieved_at)
            tooltip = f"{tooltip}\n{retrieved_text}"
            detail = f"{detail}\n{retrieved_text}" if detail else retrieved_text
        self._view_binding.render(
            UsagePresentation(
                status_text=status_text,
                tooltip=tooltip,
                detail=detail,
                level=presentation.level,
            )
        )
        self._sync_history_window_status()

    def _record_usage_history(self) -> None:
        if not self._last_result_has_usage or self._last_observed_at is None:
            return
        self._presentation.record_usage_history(
            captured_at_epoch=self._last_observed_at.timestamp(),
            record_sample=record_usage_sample,
        )
        self._sync_history_window_status()

    def _sync_history_window_status(self) -> None:
        window = self._history_window
        if window is not None:
            window.set_observation_status(
                captured_at=self._last_observed_at,
                stale=self._stale,
            )

    def open_history_window(self) -> None:
        if self._history_window is None:
            self._history_window = UsageHistoryWindow(
                self._history_database_path,
                settings=self._settings,
                appearance=self._appearance(),
                usage_provider=lambda: self._presentation.usage,
                request_usage=lambda: self.request_usage(force=True),
                track_observation_status=True,
                parent=self._parent,
            )
        else:
            self._history_window.refresh(rolling=True)
        self._history_window.show()
        self._history_window.raise_()
        self._history_window.activateWindow()
        self._sync_history_window_status()

    def hide_for_tray(self) -> None:
        if self._history_window is not None:
            self._history_window.hide()

    def cleanup(self) -> None:
        window, self._history_window = self._history_window, None
        if window is not None:
            window.close()
