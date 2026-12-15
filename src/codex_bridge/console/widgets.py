from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from typing import Literal

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QHideEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QResizeEvent,
    QShowEvent,
    QTextDocument,
    QTextOption,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .activity_pane import ActivityPane as ActivityPane
from .activity_pane import activity_row as activity_row
from .conversation_widgets import build_conversation_row, build_image_attachment_row
from .history_data import TimelineEntry as TimelineEntry
from .history_data import _safe_epoch_milliseconds, _safe_status
from .history_data import format_thread_content as format_thread_content
from .history_data import timeline_entries as timeline_entries
from .i18n import tr
from .thread_list_pane import ThreadListPane as ThreadListPane
from .usage import CodexUsageSnapshot, format_codex_usage_snapshot
from .widget_helpers import CopyMessageButton
from .widget_helpers import copy_to_clipboard as copy_to_clipboard


@dataclass(frozen=True, slots=True)
class _HistoryRenderRow:
    key: tuple[str, ...]
    kind: str
    value: TimelineEntry | str
    turn_metadata: tuple[str, ...] = ()


_TERMINAL_ITEM_STATUSES = {"completed", "failed", "interrupted", "error"}
_MESSAGES_EXECUTION_KINDS = {
    "Command",
    "MCP",
    "Dynamic tool",
    "Function",
    "Collaboration",
    "Sub-agent",
}
_MESSAGES_EXECUTION_DETAILS_LABEL = "Show execution details"
_EFFECTIVE_SANDBOX_MODES = {
    "danger-full-access",
    "external-sandbox",
    "read-only",
    "workspace-write",
}
_EFFECTIVE_APPROVAL_POLICIES = {"never", "on-request", "untrusted"}
_EFFECTIVE_APPROVALS_REVIEWERS = {"auto_review", "guardian_subagent", "user"}


def _local_datetime(value: object) -> datetime | None:
    timestamp = _safe_epoch_milliseconds(value)
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(timestamp / 1_000)
    except (OSError, OverflowError, ValueError):
        return None


def format_history_timing(started_at_ms: object, completed_at_ms: object) -> str:
    started = _local_datetime(started_at_ms)
    completed = _local_datetime(completed_at_ms)
    show_date = started is not None and completed is not None and started.date() != completed.date()

    def format_one(value: datetime | None) -> str:
        if value is None:
            return "—"
        return value.strftime("%m/%d %H:%M:%S" if show_date else "%H:%M:%S")

    return tr("Start {p0} · End {p1}", p0=format_one(started), p1=format_one(completed))


def _item_is_running(entry: TimelineEntry) -> bool:
    if entry.status in _TERMINAL_ITEM_STATUSES:
        return False
    return entry.status == "in_progress" or (
        entry.started_at_ms is not None and entry.completed_at_ms is None
    )


class _HistoryRunningSpinner(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("historyRunningSpinner")
        self.setFixedSize(16, 16)
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(90)
        self._timer.timeout.connect(self._advance)

    def _advance(self) -> None:
        self._angle = (self._angle + 30) % 360
        self.update()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self.palette().color(QPalette.ColorRole.Highlight))
        pen.setWidthF(2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(QRectF(3.0, 3.0, 10.0, 10.0), self._angle * 16, 250 * 16)
        painter.end()


def _model_summary(metadata: Mapping[str, object] | None) -> str:
    if not isinstance(metadata, Mapping):
        return tr("Model: unavailable")
    raw_candidates = metadata.get("model_candidates")
    if not isinstance(raw_candidates, (list, tuple)):
        return tr("Model: unavailable")
    candidates: list[str] = []
    for raw_candidate in raw_candidates:
        if not isinstance(raw_candidate, Mapping):
            continue
        model = raw_candidate.get("model")
        if not isinstance(model, str) or not model:
            continue
        effort = raw_candidate.get("reasoning_effort")
        rendered = model[:512]
        if isinstance(effort, str) and effort:
            rendered += f" ({effort[:512]})"
        candidates.append(rendered)
    status = metadata.get("model_resolution_status")
    if status == "unavailable" or not candidates:
        return tr("Model: unavailable")
    label = tr("Models") if status == "multiple" or len(candidates) > 1 else tr("Model")
    return f"{label}: {' / '.join(candidates)}"


def _turn_header(status: object, metadata: Mapping[str, object] | None) -> str:
    parts = [tr("Turn")]
    safe_status = _safe_status(status)
    if safe_status:
        parts.append(tr(safe_status))
    parts.append(_model_summary(metadata))
    return " · ".join(parts)


class _HistoryContent(QWidget):
    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        layout = self.layout()
        if layout is None or self.width() <= 0:
            return QSize(0, hint.height())
        height = (
            layout.heightForWidth(self.width()) if layout.hasHeightForWidth() else hint.height()
        )
        return QSize(0, height)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.updateGeometry()


class _HistoryBody(QTextBrowser):
    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setReadOnly(True)
        self.setPlainText(text)
        self.document().setDocumentMargin(0)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._measurement_document = QTextDocument(self)
        self._measurement_document.setDocumentMargin(0)
        self._measurement_document.setDefaultFont(self.document().defaultFont())
        self._measurement_document.setDefaultTextOption(self.document().defaultTextOption())
        self._measurement_document.setPlainText(text)
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        policy.setVerticalPolicy(QSizePolicy.Policy.Minimum)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def hasHeightForWidth(self) -> bool:
        return True

    def minimumSizeHint(self) -> QSize:
        if self.width() <= 0:
            return QSize(0, 0)
        return QSize(0, self.heightForWidth(self.width()))

    def heightForWidth(self, width: int) -> int:
        available_width = max(1, width - self.frameWidth() * 2)
        self._measurement_document.setTextWidth(available_width)
        document_height = self._measurement_document.documentLayout().documentSize().height()
        return max(1, ceil(document_height) + self.frameWidth() * 2)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        available_width = max(1, self.width() - self.frameWidth() * 2)
        document = self.document()
        if document.textWidth() != available_width:
            document.setTextWidth(available_width)
        document_height = document.documentLayout().documentSize().height()
        content_height = max(1, ceil(document_height) + self.frameWidth() * 2)
        if self.minimumHeight() != content_height:
            self.setMinimumHeight(content_height)


class HistoryPane(QWidget):
    older_requested = Signal()
    activity_visibility_requested = Signal()
    _BOTTOM_FOLLOW_THRESHOLD = 20
    _TOP_THRESHOLD = 2

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        floating_newest_button: bool = False,
        center_content_max_width: int | None = None,
        presentation_mode: Literal["v1", "v2"] = "v1",
    ) -> None:
        super().__init__(parent)
        if presentation_mode not in {"v1", "v2"}:
            raise ValueError(f"Unsupported history presentation mode: {presentation_mode}")
        self._presentation_mode = presentation_mode
        self._mode = "Conversation"
        self._expanded_conversation_items: set[tuple[str, str]] = set()
        self._timeline_turn_ids: set[str] = set()
        self._mode_scroll_anchor: tuple[tuple[str, ...], int] | None = None
        self._activity_splitter_sizes: list[int] | None = None
        self._activity_visible = True
        self._pending_request_label = ""
        self.conversation_mode_button = QPushButton(tr("Conversation"))
        self.conversation_mode_button.setObjectName("historyModeButton")
        if presentation_mode == "v2":
            self.conversation_mode_button.setProperty("presentationMode", "v2")
        self.conversation_mode_button.setCheckable(True)
        self.details_mode_button = QPushButton(tr("Details"))
        self.details_mode_button.setObjectName("historyModeButton")
        if presentation_mode == "v2":
            self.details_mode_button.setProperty("presentationMode", "v2")
        self.details_mode_button.setCheckable(True)
        self.messages_mode_button = QPushButton(tr("Messages"))
        self.messages_mode_button.setObjectName("historyModeButton")
        if presentation_mode == "v2":
            self.messages_mode_button.setProperty("presentationMode", "v2")
        self.messages_mode_button.setCheckable(True)
        mode_group = QButtonGroup(self)
        mode_group.setExclusive(True)
        mode_group.addButton(self.conversation_mode_button)
        mode_group.addButton(self.details_mode_button)
        mode_group.addButton(self.messages_mode_button)
        self.conversation_mode_button.setChecked(True)
        self.conversation_mode_button.clicked.connect(lambda: self.set_mode("Conversation"))
        self.details_mode_button.clicked.connect(lambda: self.set_mode("Details"))
        self.messages_mode_button.clicked.connect(lambda: self.set_mode("Messages"))
        self.execution_details_button = QPushButton(tr(_MESSAGES_EXECUTION_DETAILS_LABEL))
        self.execution_details_button.setObjectName("messagesExecutionDetailsButton")
        self.execution_details_button.setCheckable(True)
        self.execution_details_button.toggled.connect(self._execution_details_toggled)
        self.execution_details_button.hide()
        self.activity_toggle_button = QPushButton(tr("Hide Activity"))
        self.activity_toggle_button.setObjectName("activityVisibilityButton")
        self.activity_toggle_button.clicked.connect(self.activity_visibility_requested.emit)
        self.pending_notice_label = QLabel("")
        self.pending_notice_label.setObjectName("activityPendingNotice")
        self.pending_notice_label.setWordWrap(True)
        self.pending_notice_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        mode_bar = QHBoxLayout()
        mode_bar.setContentsMargins(0, 0, 0, 0)
        mode_bar.setSpacing(4)
        mode_bar.addWidget(self.conversation_mode_button)
        mode_bar.addWidget(self.details_mode_button)
        mode_bar.addWidget(self.messages_mode_button)
        mode_bar.addStretch(1)
        mode_bar.addWidget(self.activity_toggle_button)
        self.load_older_button = QPushButton(tr("Load older"))
        self.load_older_button.clicked.connect(self.older_requested.emit)
        self.load_older_button.hide()
        self._empty_label = QLabel(tr("Select a thread to view history."))
        self._empty_label.setWordWrap(True)
        self._content = _HistoryContent()
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._scroll = QScrollArea()
        if presentation_mode == "v2":
            self._scroll.setObjectName("v2HistoryScroll")
            self._scroll.setFrameShape(QFrame.Shape.NoFrame)
            self._scroll.viewport().setObjectName("v2HistoryViewport")
            self._content.setObjectName("v2HistoryContent")
            self._content_layout.setContentsMargins(24, 14, 24, 20)
            self._content_layout.setSpacing(14)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setWidget(self._content)
        if center_content_max_width is not None:
            self._content.setMaximumWidth(max(1, center_content_max_width))
            self._scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self._follow_newest = True
        self._has_older = False
        self._scroll_update_pending = False
        self._programmatic_scroll = False
        self._user_scrolling = False
        self._render_generation = 0
        self._timeline_rows: list[_HistoryRenderRow] = []
        self._timeline_row_widgets: dict[tuple[str, ...], QWidget] = {}
        self._v2_turns_with_user_message: set[str] = set()
        self._timeline_render_signature: tuple[object, ...] | None = None
        self._scroll_restore_state: tuple[int, int, int, bool, bool, bool] | None = None
        self._scroll_restore_stage = 0
        self._scroll_restore_timer = QTimer(self)
        self._scroll_restore_timer.setSingleShot(True)
        self._scroll_restore_timer.timeout.connect(self._advance_timeline_scroll_restore)
        scrollbar = self._scroll.verticalScrollBar()
        scrollbar.valueChanged.connect(self._on_scroll_value_changed)
        scrollbar.rangeChanged.connect(
            lambda _minimum, _maximum: self._update_floating_newest_button()
        )
        scrollbar.sliderPressed.connect(self._on_slider_pressed)
        scrollbar.sliderReleased.connect(self._on_slider_released)
        layout = QVBoxLayout(self)
        if presentation_mode == "v2":
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(8)
        layout.addLayout(mode_bar)
        layout.addWidget(self.execution_details_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.pending_notice_label)
        layout.addWidget(self.load_older_button)
        layout.addWidget(self._empty_label)
        layout.addWidget(self._scroll, 1)
        self._floating_newest_button: QToolButton | None = None
        if floating_newest_button:
            button = QToolButton(self._scroll.viewport())
            button.setObjectName("v2HistoryScrollToNewest")
            button.setText("↓")
            button.setAccessibleName(tr("Scroll to latest"))
            button.setToolTip(tr("Scroll to latest"))
            button.setFixedSize(40, 40)
            button.setAutoRaise(True)
            button.setStyleSheet(
                "QToolButton#v2HistoryScrollToNewest {"
                "border: 1px solid palette(mid); border-radius: 20px;"
                "background: palette(base); color: palette(link);"
                "font-size: 20px; font-weight: bold; padding: 0; min-height: 0; }"
                "QToolButton#v2HistoryScrollToNewest:hover {"
                "background: palette(alternate-base); }"
                "QToolButton#v2HistoryScrollToNewest:focus {"
                "border: 2px solid palette(link); }"
            )
            button.clicked.connect(self._jump_to_newest)
            self._floating_newest_button = button
            self._scroll.viewport().installEventFilter(self)
            button.hide()

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in {"Conversation", "Details", "Messages"}:
            raise ValueError(f"Unsupported history mode: {mode}")
        if mode == self._mode:
            return
        self._mode = mode
        self.conversation_mode_button.setChecked(mode == "Conversation")
        self.details_mode_button.setChecked(mode == "Details")
        self.messages_mode_button.setChecked(mode == "Messages")
        self.execution_details_button.setVisible(mode == "Messages")
        self._refresh_history_view(rebuild_rows=True)

    def _execution_details_toggled(self, checked: bool) -> None:
        del checked
        if self._mode == "Messages":
            self._refresh_history_view(rebuild_rows=False)

    def _refresh_history_view(self, *, rebuild_rows: bool) -> None:
        scrollbar = self._scroll.verticalScrollBar()
        old_value = scrollbar.value()
        old_maximum = scrollbar.maximum()
        should_follow = self._follow_newest and not self._user_scrolling
        self._mode_scroll_anchor = None if should_follow else self._visible_scroll_anchor()
        self._render_generation += 1
        generation = self._render_generation
        self._scroll_update_pending = True
        if rebuild_rows:
            self._render_timeline_rows(tuple(self._timeline_rows))
        else:
            self._update_mode_visibility()
        has_entries = self._has_visible_timeline_entries()
        self._empty_label.setVisible(not has_entries)
        self._scroll.setVisible(has_entries)
        self._content.updateGeometry()
        self._scroll_restore_state = (
            generation,
            old_value,
            old_maximum,
            should_follow,
            False,
            has_entries,
        )
        self._scroll_restore_stage = 0
        self._scroll_restore_timer.start(0)
        self._update_floating_newest_button()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._scroll.viewport() and event.type() in {
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.Hide,
        }:
            self._position_floating_newest_button()
            self._update_floating_newest_button()
        return super().eventFilter(watched, event)

    def _visible_scroll_anchor(self) -> tuple[tuple[str, ...], int] | None:
        scroll_value = self._scroll.verticalScrollBar().value()
        for row in self._timeline_rows:
            widget = self._timeline_row_widgets.get(row.key)
            if (
                widget is not None
                and not widget.isHidden()
                and self._row_is_visible_in_mode(row)
                and row.kind == "card"
                and widget.geometry().bottom() >= scroll_value
            ):
                return row.key, widget.geometry().top() - scroll_value
        return None

    def set_activity_visible(self, visible: bool) -> None:
        self._activity_visible = visible
        self._refresh_activity_toggle_label()

    def remember_activity_splitter_sizes(self, sizes: list[int]) -> None:
        self._activity_splitter_sizes = list(sizes)

    def saved_activity_splitter_sizes(self) -> list[int] | None:
        return list(self._activity_splitter_sizes) if self._activity_splitter_sizes else None

    def set_pending_request_state(self, pending: bool, label: str = "") -> None:
        self._pending_request_label = label if pending else ""
        self._refresh_activity_toggle_label()

    def _refresh_activity_toggle_label(self) -> None:
        text = tr("Hide Activity") if self._activity_visible else tr("Show Activity")
        self.activity_toggle_button.setText(text)
        accessible_name = (
            f"{self._pending_request_label} — {text}"
            if not self._activity_visible and self._pending_request_label
            else text
        )
        self.activity_toggle_button.setAccessibleName(accessible_name)
        self.pending_notice_label.setText(
            self._pending_request_label if not self._activity_visible else ""
        )
        self.pending_notice_label.setVisible(
            not self._activity_visible and bool(self._pending_request_label)
        )
        self.activity_toggle_button.setToolTip(
            self._pending_request_label or tr("Show or hide the Activity pane")
        )

    def _clear_cards(self) -> None:
        while self._content_layout.count():
            item = self._content_layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._timeline_rows.clear()
        self._timeline_row_widgets.clear()

    def _timeline_row_widget(self, row: _HistoryRenderRow) -> QWidget:
        if row.kind == "card":
            assert isinstance(row.value, TimelineEntry)
            if self._mode in {"Conversation", "Messages"}:
                entry = row.value
                item_key = (entry.turn_id, entry.item_id)
                timing = (
                    format_history_timing(entry.started_at_ms, entry.completed_at_ms)
                    if entry.started_at_ms is not None or entry.completed_at_ms is not None
                    else None
                )

                def on_expanded_changed(expanded: bool) -> None:
                    self._set_conversation_item_expanded(item_key, expanded)

                widget = build_conversation_row(
                    entry,
                    expanded=item_key in self._expanded_conversation_items,
                    is_running=_item_is_running(entry),
                    timing=timing,
                    spinner_factory=_HistoryRunningSpinner,
                    copy_text=copy_to_clipboard,
                    on_expanded_changed=on_expanded_changed,
                    presentation_mode=self._presentation_mode,
                    turn_metadata=row.turn_metadata,
                )
                if self._presentation_mode == "v2":
                    widget.setMaximumWidth(840)
                return widget
            return self._card(row.value)
        assert isinstance(row.value, str)
        label = QLabel(row.value)
        if row.kind == "header":
            label.setObjectName("turnSeparator")
        else:
            label.setObjectName("turnUsageSnapshot")
            label.setWordWrap(True)
            snapshot_policy = label.sizePolicy()
            snapshot_policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
            label.setSizePolicy(snapshot_policy)
        return label

    def _set_conversation_item_expanded(self, item_key: tuple[str, str], expanded: bool) -> None:
        if expanded:
            self._expanded_conversation_items.add(item_key)
        else:
            self._expanded_conversation_items.discard(item_key)

    def _can_reconcile_timeline_rows(self, rows: Sequence[_HistoryRenderRow]) -> bool:
        old_keys = [row.key for row in self._timeline_rows]
        new_keys = [row.key for row in rows]
        if len(set(old_keys)) != len(old_keys) or len(set(new_keys)) != len(new_keys):
            return False
        old_key_set = set(old_keys)
        new_key_set = set(new_keys)
        if any(row.kind == "card" and row.key not in new_key_set for row in self._timeline_rows):
            return False
        if old_keys and new_keys and not old_key_set.intersection(new_key_set):
            return False
        return [key for key in old_keys if key in new_key_set] == [
            key for key in new_keys if key in old_key_set
        ]

    def _render_timeline_rows(self, rows: Sequence[_HistoryRenderRow]) -> None:
        self._clear_cards()
        for row in rows:
            widget = self._timeline_row_widget(row)
            self._content_layout.addWidget(widget)
            self._timeline_row_widgets[row.key] = widget
        self._timeline_rows = list(rows)
        self._update_mode_visibility()

    def _row_is_visible_in_mode(self, row: _HistoryRenderRow) -> bool:
        if (
            self._presentation_mode == "v2"
            and self._mode == "Conversation"
            and row.kind in {"header", "usage"}
            and len(row.key) > 1
            and row.key[1] in self._v2_turns_with_user_message
        ):
            return False
        if self._mode != "Messages":
            return True
        return (
            row.kind == "card"
            and isinstance(row.value, TimelineEntry)
            and (
                row.value.kind in {"User", "Commentary", "Agent"}
                or (
                    self.execution_details_button.isChecked()
                    and row.value.kind in _MESSAGES_EXECUTION_KINDS
                )
            )
        )

    def _has_visible_timeline_entries(self) -> bool:
        return any(
            row.kind == "card" and self._row_is_visible_in_mode(row) for row in self._timeline_rows
        )

    def _update_mode_visibility(self) -> None:
        for row in self._timeline_rows:
            widget = self._timeline_row_widgets.get(row.key)
            if widget is not None:
                widget.setVisible(self._row_is_visible_in_mode(row))

    def _layout_index(self, widget: QWidget) -> int | None:
        for index in range(self._content_layout.count()):
            item = self._content_layout.itemAt(index)
            if item is not None and item.widget() is widget:
                return index
        return None

    def _discard_timeline_widget(self, widget: QWidget) -> None:
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()

    def _reconcile_timeline_rows(self, rows: Sequence[_HistoryRenderRow]) -> None:
        old_rows_by_key = {row.key: row for row in self._timeline_rows}
        new_rows_by_key = {row.key: row for row in rows}

        for row in reversed(self._timeline_rows):
            if row.key in new_rows_by_key:
                continue
            widget = self._timeline_row_widgets.pop(row.key)
            index = self._layout_index(widget)
            if index is not None:
                item = self._content_layout.takeAt(index)
                del item
            self._discard_timeline_widget(widget)

        for row in rows:
            previous = old_rows_by_key.get(row.key)
            if previous is None or (
                previous.value == row.value and previous.turn_metadata == row.turn_metadata
            ):
                continue
            widget = self._timeline_row_widgets[row.key]
            if row.kind in {"header", "usage"}:
                assert isinstance(widget, QLabel)
                assert isinstance(row.value, str)
                widget.setText(row.value)
                continue
            index = self._layout_index(widget)
            assert index is not None
            item = self._content_layout.takeAt(index)
            del item
            self._discard_timeline_widget(widget)
            replacement = self._timeline_row_widget(row)
            self._content_layout.insertWidget(index, replacement)
            self._timeline_row_widgets[row.key] = replacement

        for index, row in enumerate(rows):
            if row.key in self._timeline_row_widgets:
                continue
            widget = self._timeline_row_widget(row)
            self._content_layout.insertWidget(index, widget)
            self._timeline_row_widgets[row.key] = widget
        self._timeline_rows = list(rows)
        self._update_mode_visibility()

    def set_timeline(
        self,
        entries: Sequence[TimelineEntry],
        *,
        has_older: bool = False,
        turn_statuses: Mapping[str, str] | None = None,
        turn_model_metadata: Mapping[str, Mapping[str, object]] | None = None,
        turn_usage_snapshots: Mapping[str, CodexUsageSnapshot] | None = None,
        prepend: bool = False,
    ) -> None:
        render_entries = tuple(entries)
        new_turn_ids = {entry.turn_id for entry in render_entries}
        if (
            self._timeline_turn_ids
            and new_turn_ids
            and not self._timeline_turn_ids.intersection(new_turn_ids)
        ):
            self._expanded_conversation_items.clear()
        if new_turn_ids:
            self._timeline_turn_ids = new_turn_ids
        user_item_by_turn: dict[str, str] = {}
        for entry in render_entries:
            if entry.kind == "User" and entry.turn_id not in user_item_by_turn:
                user_item_by_turn[entry.turn_id] = entry.item_id
        self._v2_turns_with_user_message = (
            set(user_item_by_turn) if self._presentation_mode == "v2" else set()
        )
        turn_headers: list[tuple[str, str]] = []
        usage_labels: list[tuple[str, str]] = []
        turn_metadata_by_user: dict[tuple[str, str], tuple[str, ...]] = {}
        for turn_id in dict.fromkeys(entry.turn_id for entry in render_entries):
            status = turn_statuses.get(turn_id) if turn_statuses else None
            metadata = turn_model_metadata.get(turn_id) if turn_model_metadata else None
            header_text = _turn_header(status, metadata)
            turn_headers.append((turn_id, header_text))
            snapshot = turn_usage_snapshots.get(turn_id) if turn_usage_snapshots else None
            if snapshot is not None:
                usage_text = format_codex_usage_snapshot(snapshot)
                usage_labels.append((turn_id, usage_text))
            else:
                usage_text = None
            user_item_id = user_item_by_turn.get(turn_id)
            if self._presentation_mode == "v2" and user_item_id is not None:
                metadata_parts = [header_text]
                if usage_text is not None:
                    metadata_parts.append(usage_text)
                turn_metadata_by_user[(turn_id, user_item_id)] = tuple(metadata_parts)
        header_texts = dict(turn_headers)
        usage_texts = dict(usage_labels)
        render_rows: list[_HistoryRenderRow] = []
        seen_turn_ids: set[str] = set()
        seen_item_ids: set[str] = set()
        previous_turn: str | None = None
        unique_row_keys = True
        for entry in render_entries:
            if entry.turn_id != previous_turn:
                if entry.turn_id in seen_turn_ids:
                    unique_row_keys = False
                else:
                    seen_turn_ids.add(entry.turn_id)
                render_rows.append(
                    _HistoryRenderRow(
                        ("header", entry.turn_id), "header", header_texts[entry.turn_id]
                    )
                )
                usage_text = usage_texts.get(entry.turn_id)
                if usage_text is not None:
                    render_rows.append(
                        _HistoryRenderRow(("usage", entry.turn_id), "usage", usage_text)
                    )
                previous_turn = entry.turn_id
            if entry.item_id in seen_item_ids:
                unique_row_keys = False
            else:
                seen_item_ids.add(entry.item_id)
            render_rows.append(
                _HistoryRenderRow(
                    ("card", entry.turn_id, entry.item_id),
                    "card",
                    entry,
                    turn_metadata_by_user.get((entry.turn_id, entry.item_id), ()),
                )
            )
        render_signature = (
            render_entries,
            has_older,
            tuple(turn_headers),
            tuple(usage_labels),
        )
        if self._timeline_render_signature == render_signature:
            return

        self._mode_scroll_anchor = (
            self._visible_scroll_anchor()
            if prepend and self._floating_newest_button is not None
            else None
        )
        scrollbar = self._scroll.verticalScrollBar()
        old_value = scrollbar.value()
        old_maximum = scrollbar.maximum()
        should_follow = self._follow_newest and not self._user_scrolling
        self._render_generation += 1
        generation = self._render_generation
        self._scroll_update_pending = True
        self._has_older = has_older
        self._update_load_older_visibility()
        if (
            unique_row_keys
            and self._timeline_render_signature is not None
            and self._can_reconcile_timeline_rows(render_rows)
        ):
            self._reconcile_timeline_rows(render_rows)
        else:
            self._render_timeline_rows(render_rows)
        has_visible_entries = self._has_visible_timeline_entries()
        self._empty_label.setVisible(not has_visible_entries)
        self._scroll.setVisible(has_visible_entries)
        if not has_visible_entries:
            should_follow = True
            self._follow_newest = True
        self._timeline_render_signature = render_signature
        self._content.updateGeometry()
        self._scroll_restore_state = (
            generation,
            old_value,
            old_maximum,
            should_follow,
            prepend,
            bool(entries),
        )
        self._scroll_restore_stage = 0
        self._scroll_restore_timer.start(0)
        self._update_floating_newest_button()

    def _advance_timeline_scroll_restore(self) -> None:
        state = self._scroll_restore_state
        if state is None:
            return
        generation, old_value, old_maximum, should_follow, prepend, has_entries = state
        if generation != self._render_generation:
            return
        if self._scroll_restore_stage == 0:
            self._scroll_restore_stage = 1
            self._scroll_restore_timer.start(0)
            return
        if self._scroll_restore_stage == 1:
            self._restore_timeline_scroll(
                generation,
                old_value,
                old_maximum,
                should_follow,
                prepend,
                has_entries,
            )
            self._scroll_restore_stage = 2
            self._scroll_restore_timer.start(0)
            return
        self._finish_timeline_scroll(generation, should_follow, prepend, has_entries)
        self._scroll_restore_state = None
        self._scroll_restore_stage = 0

    def _restore_timeline_scroll(
        self,
        generation: int,
        old_value: int,
        old_maximum: int,
        should_follow: bool,
        prepend: bool,
        has_entries: bool,
    ) -> None:
        if generation != self._render_generation:
            return
        scrollbar = self._scroll.verticalScrollBar()
        if prepend:
            if self._mode_scroll_anchor is not None:
                anchor_key, offset = self._mode_scroll_anchor
                anchor_widget = self._timeline_row_widgets.get(anchor_key)
                target = (
                    anchor_widget.geometry().top() - offset
                    if anchor_widget is not None
                    else old_value
                )
            elif old_value <= self._TOP_THRESHOLD and old_maximum <= self._TOP_THRESHOLD:
                target = 0
            else:
                target = old_value + (scrollbar.maximum() - old_maximum)
        elif should_follow and not self._user_scrolling:
            target = scrollbar.maximum()
        elif self._mode_scroll_anchor is not None:
            anchor_key, offset = self._mode_scroll_anchor
            anchor_widget = self._timeline_row_widgets.get(anchor_key)
            target = (
                anchor_widget.geometry().top() - offset if anchor_widget is not None else old_value
            )
        else:
            target = old_value
        self._set_programmatic_scroll(target)
        if prepend:
            self._update_load_older_visibility()
        QTimer.singleShot(
            0,
            lambda: self._finish_timeline_scroll(generation, should_follow, prepend, has_entries),
        )

    def _finish_timeline_scroll(
        self,
        generation: int,
        should_follow: bool,
        prepend: bool,
        has_entries: bool,
    ) -> None:
        if generation != self._render_generation:
            return
        if prepend and self._mode_scroll_anchor is not None:
            anchor_key, offset = self._mode_scroll_anchor
            anchor_widget = self._timeline_row_widgets.get(anchor_key)
            if anchor_widget is not None:
                self._set_programmatic_scroll(anchor_widget.geometry().top() - offset)
        if not prepend and should_follow and has_entries and not self._user_scrolling:
            self._set_programmatic_scroll(self._scroll.verticalScrollBar().maximum())
            self._follow_newest = True
        elif not has_entries:
            self._follow_newest = True
        self._update_load_older_visibility()
        self._scroll_update_pending = False
        self._mode_scroll_anchor = None
        self._update_floating_newest_button()

    def _jump_to_newest(self) -> None:
        if self._floating_newest_button is None:
            return
        self._render_generation += 1
        generation = self._render_generation
        self._scroll_restore_timer.stop()
        self._scroll_restore_state = None
        self._scroll_restore_stage = 0
        self._scroll_update_pending = False
        self._mode_scroll_anchor = None
        self._user_scrolling = False
        self._follow_newest = True
        self._set_programmatic_scroll(self._scroll.verticalScrollBar().maximum())
        self._update_load_older_visibility()
        self._update_floating_newest_button()
        QTimer.singleShot(0, lambda: self._finish_jump_to_newest(generation))

    def _finish_jump_to_newest(self, generation: int) -> None:
        if generation != self._render_generation or self._floating_newest_button is None:
            return
        self._set_programmatic_scroll(self._scroll.verticalScrollBar().maximum())
        self._follow_newest = True
        self._update_load_older_visibility()
        self._update_floating_newest_button()

    def _position_floating_newest_button(self) -> None:
        button = self._floating_newest_button
        if button is None:
            return
        viewport = self._scroll.viewport()
        button.move(
            QPoint(
                max(0, (viewport.width() - button.width()) // 2),
                max(0, viewport.height() - button.height() - 12),
            )
        )
        button.raise_()

    def _update_floating_newest_button(self) -> None:
        button = self._floating_newest_button
        if button is None:
            return
        scrollbar = self._scroll.verticalScrollBar()
        has_visible_entries = self._has_visible_timeline_entries()
        at_bottom = scrollbar.maximum() - scrollbar.value() <= self._BOTTOM_FOLLOW_THRESHOLD
        should_show = (
            self.isVisible()
            and self._scroll.isVisible()
            and has_visible_entries
            and scrollbar.maximum() > scrollbar.minimum()
            and not at_bottom
        )
        self._position_floating_newest_button()
        button.setVisible(should_show)

    def set_empty_message(self, text: str) -> None:
        self._empty_label.setText(text)

    def _set_programmatic_scroll(self, value: int) -> None:
        scrollbar = self._scroll.verticalScrollBar()
        self._programmatic_scroll = True
        scrollbar.setValue(max(scrollbar.minimum(), min(value, scrollbar.maximum())))
        self._programmatic_scroll = False

    def _on_scroll_value_changed(self, value: int) -> None:
        if self._scroll_update_pending or self._programmatic_scroll:
            return
        scrollbar = self._scroll.verticalScrollBar()
        self._follow_newest = scrollbar.maximum() - value <= self._BOTTOM_FOLLOW_THRESHOLD
        self._update_load_older_visibility()
        self._update_floating_newest_button()

    def _on_slider_pressed(self) -> None:
        self._user_scrolling = True

    def _on_slider_released(self) -> None:
        self._user_scrolling = False
        scrollbar = self._scroll.verticalScrollBar()
        self._follow_newest = (
            scrollbar.maximum() - scrollbar.value() <= self._BOTTOM_FOLLOW_THRESHOLD
        )
        state = self._scroll_restore_state
        if self._scroll_update_pending and state is not None:
            generation, _, _, _, prepend, has_entries = state
            self._scroll_restore_state = (
                generation,
                scrollbar.value(),
                scrollbar.maximum(),
                self._follow_newest,
                prepend,
                has_entries,
            )
        self._update_load_older_visibility()
        self._update_floating_newest_button()

    def _update_load_older_visibility(self) -> None:
        scrollbar = self._scroll.verticalScrollBar()
        at_top = scrollbar.value() <= self._TOP_THRESHOLD
        self.load_older_button.setVisible(self._has_older and at_top)

    def _card(self, entry: TimelineEntry) -> QWidget:
        card = QFrame()
        card.setObjectName("historyCard")
        card.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(card)
        header_parts = [entry.title]
        if entry.status is not None:
            header_parts.append(tr(entry.status))
        header = QHBoxLayout()
        header_label = QLabel(" · ".join(header_parts))
        header_label.setWordWrap(True)
        header_policy = header_label.sizePolicy()
        header_policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        header_label.setSizePolicy(header_policy)
        header.addWidget(header_label, 1)
        spinner = _HistoryRunningSpinner(card)
        header.addWidget(spinner)
        spinner.setVisible(_item_is_running(entry))
        if entry.kind in {"User", "Agent"}:
            copy_button = CopyMessageButton(entry.body, lambda text: copy_to_clipboard(text), card)
            copy_button.setObjectName("copyMessageButton")
            copy_policy = copy_button.sizePolicy()
            copy_policy.setHorizontalPolicy(QSizePolicy.Policy.Fixed)
            copy_button.setSizePolicy(copy_policy)
            header.addWidget(copy_button)
        layout.addLayout(header)
        timing = QLabel(format_history_timing(entry.started_at_ms, entry.completed_at_ms))
        timing.setObjectName("historyTiming")
        layout.addWidget(timing)
        if entry.body:
            layout.addWidget(_HistoryBody(entry.body))
        image_row = build_image_attachment_row(entry.images, card)
        if image_row is not None:
            image_row.setProperty("turnId", entry.turn_id)
            image_row.setProperty("itemId", entry.item_id)
            layout.addWidget(image_row)
        if entry.details:
            layout.addWidget(_HistoryBody(" · ".join(entry.details)))
        return card

    def set_empty_state(self, text: str) -> None:
        self._render_generation += 1
        self._scroll_restore_timer.stop()
        self._scroll_restore_state = None
        self._scroll_restore_stage = 0
        self._scroll_update_pending = False
        self._user_scrolling = False
        self._follow_newest = True
        self._has_older = False
        self._timeline_render_signature = None
        self._timeline_turn_ids.clear()
        self._expanded_conversation_items.clear()
        self._mode_scroll_anchor = None
        self._set_programmatic_scroll(0)
        self._clear_cards()
        self._empty_label.setText(text)
        self._empty_label.show()
        self._scroll.hide()
        self.load_older_button.hide()
        self._content.updateGeometry()
        self._update_floating_newest_button()

    def set_error(self, text: str) -> None:
        self.set_empty_state(text)
