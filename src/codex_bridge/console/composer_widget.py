from __future__ import annotations

from collections.abc import Sequence
from math import ceil
from typing import Literal

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QResizeEvent, QTextOption
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .composer_attachments import ComposerAttachmentBar
from .i18n import tr


class ComposerInput(QPlainTextEdit):
    send_requested = Signal()
    height_updated = Signal(int)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        auto_grow: bool = False,
        max_visible_lines: int = 6,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("composerInput")
        self.setPlaceholderText(tr("Work with Codex"))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        option = self.document().defaultTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultTextOption(option)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._auto_grow = auto_grow
        self._max_visible_lines = max(1, max_visible_lines)
        self._height_update_timer: QTimer | None = None
        if auto_grow:
            self.setMinimumHeight(0)
            self.setMaximumHeight(16777215)
            self.setFrameShape(QFrame.Shape.NoFrame)
            self._height_update_timer = QTimer(self)
            self._height_update_timer.setSingleShot(True)
            self._height_update_timer.timeout.connect(self._update_height_to_document)
            self.textChanged.connect(self._queue_height_update)
            self.document().documentLayout().documentSizeChanged.connect(
                self._on_document_size_changed
            )
            self._update_height_to_document()
        else:
            self.setMinimumHeight(70)
            self.setMaximumHeight(150)
        self._preedit_active = False
        self._ime_commit_pending = False

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._auto_grow and event.oldSize().width() != event.size().width():
            self._queue_height_update()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if not self._auto_grow:
            return
        event_types = {
            QEvent.Type.FontChange,
            QEvent.Type.ApplicationFontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.ContentsRectChange,
        }
        for event_name in ("ScreenChangeInternal", "DevicePixelRatioChange"):
            event_type = getattr(QEvent.Type, event_name, None)
            if event_type is not None:
                event_types.add(event_type)
        if event.type() in event_types:
            self._queue_height_update()

    def _queue_height_update(self, *_args: object) -> None:
        timer = self._height_update_timer
        if timer is not None and not timer.isActive():
            timer.start(0)

    def _on_document_size_changed(self, _size: object) -> None:
        self._queue_height_update()

    def _update_height_to_document(self) -> None:
        if not self._auto_grow:
            return
        line_height = max(self.fontMetrics().lineSpacing(), 1)
        document_margin = max(self.document().documentMargin(), 0.0)
        layout_height = self.document().documentLayout().documentSize().height()
        visual_lines = max(1, ceil(layout_height))
        visible_lines = min(visual_lines, self._max_visible_lines)
        margins = self.contentsMargins()
        viewport_margins = self.viewportMargins()
        vertical_padding = 4
        target_height = ceil(
            visible_lines * line_height
            + 2 * document_margin
            + 2 * self.frameWidth()
            + margins.top()
            + margins.bottom()
            + viewport_margins.top()
            + viewport_margins.bottom()
            + vertical_padding
        )
        target_height = max(target_height, 1)
        if self.height() != target_height:
            self.setFixedHeight(target_height)
            self.height_updated.emit(target_height)

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        preedit = event.preeditString()
        if preedit:
            self._preedit_active = True
        else:
            self._preedit_active = False
            if event.commitString():
                self._ime_commit_pending = True
                QTimer.singleShot(0, self._clear_ime_commit_pending)
        super().inputMethodEvent(event)

    def _clear_ime_commit_pending(self) -> None:
        self._ime_commit_pending = False

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            if event.isAutoRepeat():
                event.accept()
                return
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            if self._preedit_active or self._ime_commit_pending:
                self._ime_commit_pending = False
                event.accept()
                return
            self.send_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class ComposerWidget(QWidget):
    send_requested = Signal()
    stop_requested = Signal()
    new_thread_requested = Signal()
    prompt_changed = Signal(str)
    cwd_changed = Signal(str)
    model_changed = Signal(object)
    effort_changed = Signal(object)
    access_changed = Signal(object)
    attachments_changed = Signal(object)
    attachment_notice = Signal(str)

    def __init__(
        self,
        allowed_roots: Sequence[str] = (),
        parent: QWidget | None = None,
        *,
        attachment_staging_directory: str | None = None,
        presentation_mode: Literal["v1", "v2"] = "v1",
    ) -> None:
        super().__init__(parent)
        if presentation_mode not in {"v1", "v2"}:
            raise ValueError(f"Unsupported composer presentation mode: {presentation_mode}")
        self._presentation_mode = presentation_mode
        self.setObjectName("composerRoot")
        self.setProperty("presentationMode", presentation_mode)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._new_draft = False
        self._rendering = False
        self._minimum_height_update_pending = False
        self._minimum_height_update_timer = QTimer(self)
        self._minimum_height_update_timer.setSingleShot(True)
        self._minimum_height_update_timer.timeout.connect(self._apply_v2_minimum_height)
        self._allowed_roots = tuple(allowed_roots)

        self.target_label = QLabel(tr("Select a thread or start a new thread"))
        self.target_label.setObjectName("composerTarget")
        self.target_label.setWordWrap(True)
        self.target_label.setMinimumWidth(0)
        self.target_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.new_thread_button = QPushButton(tr("New thread"))
        self.new_thread_button.setObjectName("composerNewThread")
        self.new_thread_button.clicked.connect(self.new_thread_requested.emit)

        target_row = QHBoxLayout()
        target_row.addWidget(self.target_label, 1)
        target_row.addWidget(self.new_thread_button)

        self.cwd_label = QLabel(tr("CWD"))
        self.cwd_combo = QComboBox()
        self.cwd_combo.setObjectName("composerCwd")
        self.cwd_combo.setEditable(True)
        self.cwd_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.cwd_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.cwd_combo.setMinimumContentsLength(8)
        self.cwd_combo.setMinimumWidth(0)
        cwd_line_edit = self.cwd_combo.lineEdit()
        if cwd_line_edit is not None:
            cwd_line_edit.setPlaceholderText(tr("Select a working folder"))
        self.cwd_combo.currentTextChanged.connect(self._emit_cwd_changed)
        self.cwd_container = QWidget(self)
        cwd_row = QHBoxLayout(self.cwd_container)
        cwd_row.setContentsMargins(0, 0, 0, 0)
        cwd_row.addWidget(self.cwd_label)
        cwd_row.addWidget(self.cwd_combo, 1)
        self.cwd_container.hide()
        self.set_cwd_options(allowed_roots, None)

        self.input = ComposerInput(self, auto_grow=presentation_mode == "v2")
        self.input.send_requested.connect(self.send_requested.emit)
        self.input.textChanged.connect(self._emit_prompt_changed)
        if presentation_mode == "v2":
            self.input.height_updated.connect(self._refresh_v2_minimum_height)
        self.attachment_bar = ComposerAttachmentBar(
            self,
            allowed_roots=self._allowed_roots,
            staging_directory=attachment_staging_directory,
        )
        self.attachment_bar.attachments_changed.connect(self.attachments_changed.emit)
        self.attachment_bar.attachments_changed.connect(self._sync_attachment_bar_visibility)
        self.attachment_bar.validation_notice.connect(self._on_attachment_notice)
        self.attachment_add_button = self.attachment_bar.add_button

        self.access_combo = QComboBox()
        self.access_combo.setObjectName("composerAccess")
        self.access_combo.addItem(tr("Access: Default"), "inherit")
        self.access_combo.addItem(tr("Access: Full Access"), "danger-full-access")
        self.access_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow
        )
        self.access_combo.currentIndexChanged.connect(self._emit_access_changed)

        self.model_combo = QComboBox()
        self.model_combo.setObjectName("composerModel")
        self.model_combo.addItem(tr("Model: Default"), None)
        self.model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        self.model_combo.currentIndexChanged.connect(self._emit_model_changed)

        self.effort_combo = QComboBox()
        self.effort_combo.setObjectName("composerEffort")
        self.effort_combo.addItem(tr("Effort: Default"), None)
        self.effort_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow
        )
        for combo in (self.access_combo, self.model_combo, self.effort_combo):
            combo.setMinimumWidth(0)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.effort_combo.currentIndexChanged.connect(self._emit_effort_changed)

        self.send_button = QPushButton(tr("Send"))
        self.send_button.setObjectName("composerSend")
        self.send_button.setEnabled(False)
        self.send_button.clicked.connect(self.send_requested.emit)
        self.stop_button = QPushButton(tr("Stop"))
        self.stop_button.setObjectName("composerStop")
        self.stop_button.setEnabled(False)
        self.stop_button.setVisible(False)
        self.stop_button.clicked.connect(self.stop_requested.emit)

        self.controls_container = QWidget(self)
        self.controls_container.setObjectName("composerControls")
        self.controls_grid = QGridLayout(self.controls_container)
        self.controls_grid.setContentsMargins(0, 0, 0, 0)
        self.controls_grid.setHorizontalSpacing(4 if presentation_mode == "v2" else 6)
        self.controls_grid.setVerticalSpacing(4 if presentation_mode == "v2" else 6)
        self._v2_options_button: QToolButton | None = None
        self.options_button: QToolButton | None = None
        self.option_summary_label: QLabel | None = None
        self.composer_surface: QWidget | None = None
        self.input_bar_layout: QHBoxLayout | None = None
        if presentation_mode == "v2":
            attachment_layout = self.attachment_bar.layout()
            if attachment_layout is not None:
                attachment_layout.removeWidget(self.attachment_add_button)
            self.attachment_add_button.setFixedSize(32, 30)
            for control, minimum_width in zip(
                (self.access_combo, self.model_combo, self.effort_combo),
                (76, 96, 76),
                strict=True,
            ):
                control.setSizeAdjustPolicy(
                    QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
                )
                control.setMinimumContentsLength(0)
                control.setMinimumWidth(minimum_width)
                control.setMinimumHeight(30)
            self.send_button.setMinimumHeight(30)
            self.stop_button.setMinimumHeight(30)
            self.send_button.setAccessibleName(tr("Send"))
            self.stop_button.setAccessibleName(tr("Stop"))
            self.send_button.setToolTip(tr("Send"))
            self.stop_button.setToolTip(tr("Stop"))
        self._compact_controls: bool | None = None
        self._ultra_compact_controls = False
        self._set_controls_compact(False)

        self.status_label = QLabel("")
        self.status_label.setObjectName("composerStatus")
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumWidth(0)

        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        if presentation_mode == "v1":
            layout.setContentsMargins(10, 8, 10, 8)
            layout.setSpacing(6)
            layout.addLayout(target_row)
            layout.addWidget(self.cwd_container)
            layout.addWidget(self.input)
            layout.addWidget(self.attachment_bar)
            layout.addWidget(self.controls_container)
            layout.addWidget(self.status_label)
        else:
            self.target_label.hide()
            self.new_thread_button.hide()
            self.composer_surface = QWidget(self)
            self.composer_surface.setObjectName("composerSurface")
            self.composer_surface.setProperty("presentationMode", "v2")
            surface_layout = QVBoxLayout(self.composer_surface)
            surface_layout.setContentsMargins(10, 7, 10, 6)
            surface_layout.setSpacing(5)
            input_bar = QHBoxLayout()
            input_bar.setContentsMargins(0, 0, 0, 0)
            input_bar.setSpacing(6)
            input_bar.addWidget(self.attachment_add_button)
            input_bar.addWidget(self.input, 1)
            input_bar.addWidget(self.send_button)
            input_bar.addWidget(self.stop_button)
            surface_layout.addLayout(input_bar)
            self.input_bar_layout = input_bar
            surface_layout.addWidget(self.attachment_bar)

            self.option_summary_label = QLabel(self.composer_surface)
            self.option_summary_label.setObjectName("composerOptionSummary")
            self.option_summary_label.setWordWrap(False)
            self.option_summary_label.setMinimumWidth(0)
            self.option_summary_label.setSizePolicy(
                QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
            )
            self.option_summary_label.setAccessibleName(tr("Composer option values"))
            self.options_button = QToolButton(self.composer_surface)
            self.options_button.setObjectName("composerOptionsButton")
            self.options_button.setText("⋯")
            self.options_button.setCheckable(True)
            self.options_button.setFixedSize(32, 28)
            self.options_button.setAccessibleName(tr("Composer options"))
            self.options_button.setToolTip(tr("Composer options"))
            self._v2_options_button = self.options_button
            options_row = QHBoxLayout()
            options_row.setContentsMargins(0, 0, 0, 0)
            options_row.setSpacing(6)
            options_row.addWidget(self.option_summary_label, 1)
            options_row.addWidget(self.options_button)
            surface_layout.addLayout(options_row)
            surface_layout.addWidget(self.controls_container)
            self.options_button.toggled.connect(self.controls_container.setVisible)
            for combo in (self.access_combo, self.model_combo, self.effort_combo):
                combo.currentTextChanged.connect(self._update_option_summary)
            self.controls_container.hide()

            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(4)
            layout.addWidget(self.cwd_container)
            layout.addWidget(self.composer_surface)
            layout.addWidget(self.status_label)
            self.status_label.hide()
            self._sync_attachment_bar_visibility()
            self._update_option_summary()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_controls_layout(event.size().width())
        self._refresh_v2_minimum_height()

    def minimumSizeHint(self) -> QSize:
        layout = self.layout()
        if self._presentation_mode == "v2" and layout is not None:
            return QSize(0, layout.sizeHint().height())
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def _refresh_v2_minimum_height(self, _height: int | None = None) -> None:
        if self._presentation_mode != "v2":
            return
        if self._minimum_height_update_pending:
            return
        self._minimum_height_update_pending = True
        self._minimum_height_update_timer.start(0)

    def _apply_v2_minimum_height(self) -> None:
        self._minimum_height_update_pending = False
        if self._presentation_mode != "v2":
            return
        layout = self.layout()
        if layout is None:
            return
        layout.invalidate()
        layout.activate()
        required_height = layout.sizeHint().height()
        if self.minimumHeight() != required_height:
            self.setMinimumHeight(required_height)
        self.updateGeometry()

    @staticmethod
    def _refresh_combo_size_hint(combo: QComboBox) -> None:
        # Invalidate the cached hint while retaining expansion into the stretched cell.
        if (
            combo.sizeAdjustPolicy()
            == QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        ):
            combo.updateGeometry()
            return
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        combo.updateGeometry()

    def _update_controls_layout(self, width: int | None = None) -> None:
        available_width = self.width() if width is None else width
        outer_layout = self.layout()
        margins = outer_layout.contentsMargins() if outer_layout is not None else None
        horizontal_margins = margins.left() + margins.right() if margins is not None else 0
        spacing = max(self.controls_grid.horizontalSpacing(), 0)
        if self._presentation_mode == "v2":
            del spacing, horizontal_margins
            self._set_controls_compact(available_width < 300)
            if self.option_summary_label is not None:
                self.option_summary_label.setVisible(available_width >= 300)
            if available_width < 350:
                self.attachment_add_button.setFixedSize(26, 30)
                self.send_button.setFixedSize(28, 30)
                self.stop_button.setFixedSize(28, 30)
                self.send_button.setText("↑")
                self.stop_button.setText("■")
            else:
                self.attachment_add_button.setFixedSize(32, 30)
                self.send_button.setFixedSize(68, 30)
                self.stop_button.setFixedSize(68, 30)
                self.send_button.setText(tr("Send"))
                self.stop_button.setText(tr("Stop"))
            self.send_button.setAccessibleName(tr("Send"))
            self.stop_button.setAccessibleName(tr("Stop"))
            self.send_button.setToolTip(tr("Send"))
            self.stop_button.setToolTip(tr("Stop"))
            return
        controls: list[QWidget] = [self.access_combo, self.model_combo, self.effort_combo]
        if not self.stop_button.isHidden():
            controls.append(self.stop_button)
        controls.append(self.send_button)
        single_row_width = sum(control.sizeHint().width() for control in controls)
        single_row_width += 4 * spacing
        single_row_width += horizontal_margins
        self._set_controls_compact(available_width < single_row_width)

    def _set_controls_compact(self, compact: bool, *, ultra_compact: bool = False) -> None:
        if compact == self._compact_controls and ultra_compact == self._ultra_compact_controls:
            return
        self._compact_controls = compact
        self._ultra_compact_controls = ultra_compact
        while self.controls_grid.count():
            self.controls_grid.takeAt(0)
        column_count = 6 if self._presentation_mode == "v2" else 5
        for column in range(column_count):
            self.controls_grid.setColumnStretch(column, 0)
        if self._presentation_mode == "v2":
            control_height = 30
            self.controls_grid.setVerticalSpacing(4)
            controls_height = 3 * control_height + 8 if compact else control_height
            self.controls_container.setMinimumHeight(controls_height)
            for combo in (self.access_combo, self.model_combo, self.effort_combo):
                combo.setMinimumWidth(0 if compact else 76)
                combo.setFixedHeight(control_height)
            if compact:
                for row, combo in enumerate(
                    (self.access_combo, self.model_combo, self.effort_combo)
                ):
                    self.controls_grid.addWidget(combo, row, 0)
                self.controls_grid.setColumnStretch(0, 1)
            else:
                for column, combo in enumerate(
                    (self.access_combo, self.model_combo, self.effort_combo)
                ):
                    self.controls_grid.addWidget(combo, 0, column)
                    self.controls_grid.setColumnStretch(column, 1)
            self._ultra_compact_controls = self.width() < 230
            return
        if compact:
            self.controls_grid.addWidget(self.access_combo, 0, 0, 1, 2)
            self.controls_grid.addWidget(self.model_combo, 1, 0, 1, 2)
            self.controls_grid.addWidget(self.effort_combo, 2, 0, 1, 2)
            button_row = 3
        else:
            self.controls_grid.addWidget(self.access_combo, 0, 0)
            self.controls_grid.addWidget(self.model_combo, 0, 1)
            self.controls_grid.addWidget(self.effort_combo, 0, 2)
            self.controls_grid.setColumnStretch(0, 1)
            self.controls_grid.setColumnStretch(1, 2)
            self.controls_grid.setColumnStretch(2, 1)
            button_row = 0
        self.controls_grid.addWidget(self.stop_button, button_row, 3 if not compact else 0)
        self.controls_grid.addWidget(self.send_button, button_row, 4 if not compact else 1)

    @property
    def is_new_draft(self) -> bool:
        return self._new_draft

    @property
    def prompt_text(self) -> str:
        return self.input.toPlainText()

    @property
    def attachments(self) -> tuple[str, ...]:
        return self.attachment_bar.attachments

    @property
    def cwd_value(self) -> str:
        return self.cwd_combo.currentText()

    @property
    def selected_model(self) -> str | None:
        value = self.model_combo.currentData()
        return value if isinstance(value, str) else None

    @property
    def selected_effort(self) -> str | None:
        value = self.effort_combo.currentData()
        return value if isinstance(value, str) else None

    @property
    def selected_access(self) -> str:
        value = self.access_combo.currentData()
        return value if isinstance(value, str) else "inherit"

    def _update_option_summary(self, *_args: object) -> None:
        label = self.option_summary_label
        if label is None:
            return
        values = (
            self.access_combo.currentText(),
            self.model_combo.currentText(),
            self.effort_combo.currentText(),
        )
        summary = " · ".join(value for value in values if value)
        label.setText(summary)
        label.setToolTip("\n".join(value for value in values if value))
        if self.options_button is not None:
            self.options_button.setToolTip(f"{tr('Composer options')}\n{summary}")
            self.options_button.setAccessibleDescription(summary)

    def set_prompt_text(self, value: str) -> None:
        if self.input.toPlainText() == value:
            return
        self.input.blockSignals(True)
        self.input.setPlainText(value)
        self.input.blockSignals(False)
        self.input._queue_height_update()

    def set_attachments(self, paths: Sequence[str]) -> None:
        self.attachment_bar.set_attachments(paths)
        self._sync_attachment_bar_visibility()

    def add_attachments(self, paths: Sequence[str]) -> None:
        self.attachment_bar.add_paths(paths)
        self._sync_attachment_bar_visibility()

    def set_target(self, text: str) -> None:
        self.target_label.setText(text)

    def set_draft_mode(self, enabled: bool) -> None:
        self._new_draft = enabled
        self.cwd_container.setVisible(enabled)
        self.access_combo.setEnabled(enabled)
        self.model_combo.setEnabled(enabled and self.model_combo.count() > 1)
        self.effort_combo.setEnabled(enabled and self.selected_model is not None)
        self._update_option_summary()

    def set_cwd_options(self, values: Sequence[str], selected: str | None) -> None:
        self._rendering = True
        self.cwd_combo.blockSignals(True)
        self.cwd_combo.clear()
        self.cwd_combo.addItem("", None)
        for value in dict.fromkeys((*self._allowed_roots, *values)):
            if value:
                self.cwd_combo.addItem(value, value)
        if selected:
            index = self.cwd_combo.findText(selected)
            if index < 0:
                self.cwd_combo.addItem(selected, selected)
                index = self.cwd_combo.count() - 1
            self.cwd_combo.setCurrentIndex(index)
            self.cwd_combo.setEditText(selected)
        else:
            self.cwd_combo.setCurrentIndex(0)
            self.cwd_combo.setEditText("")
        self.cwd_combo.blockSignals(False)
        self._rendering = False

    def set_model_options(
        self, models: Sequence[tuple[str, str]], selected: str | None, *, available: bool
    ) -> None:
        self._rendering = True
        self.model_combo.setToolTip("")
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem(
            tr("Model: Default") if available else tr("Model: Default (catalog unavailable)"), None
        )
        for label, model_id in models:
            self.model_combo.addItem(label, model_id)
        index = self.model_combo.findData(selected)
        self.model_combo.setCurrentIndex(max(index, 0))
        self.model_combo.setEnabled(self._new_draft and available)
        self.model_combo.blockSignals(False)
        self._rendering = False
        self._refresh_combo_size_hint(self.model_combo)
        self._update_option_summary()
        self._update_controls_layout()

    def set_effort_options(self, efforts: Sequence[tuple[str, str]], selected: str | None) -> None:
        self._rendering = True
        self.effort_combo.setToolTip("")
        self.effort_combo.blockSignals(True)
        self.effort_combo.clear()
        self.effort_combo.addItem(tr("Effort: Default"), None)
        for label, effort_id in efforts:
            self.effort_combo.addItem(label, effort_id)
        index = self.effort_combo.findData(selected)
        self.effort_combo.setCurrentIndex(max(index, 0))
        self.effort_combo.setEnabled(self._new_draft and self.selected_model is not None)
        self.effort_combo.blockSignals(False)
        self._rendering = False
        self._refresh_combo_size_hint(self.effort_combo)
        self._update_option_summary()
        self._update_controls_layout()

    def set_access(self, mode: str) -> None:
        self._rendering = True
        self.access_combo.blockSignals(True)
        self.access_combo.setToolTip("")
        if mode not in {"inherit", "danger-full-access"}:
            self.access_combo.clear()
            self.access_combo.addItem(tr("Access: {p0}", p0=mode or tr("Unknown")), None)
            self.access_combo.setEnabled(False)
        else:
            self.access_combo.setItemText(0, tr("Access: Default"))
            self.access_combo.setItemData(0, "inherit")
            if self.access_combo.count() == 1:
                self.access_combo.addItem(tr("Access: Full Access"), "danger-full-access")
            self.access_combo.setEnabled(self._new_draft)
            self.access_combo.setCurrentIndex(0 if mode == "inherit" else 1)
        self.access_combo.blockSignals(False)
        self._rendering = False
        self._refresh_combo_size_hint(self.access_combo)
        self._update_option_summary()
        self._update_controls_layout()

    def set_readonly_metadata(
        self,
        model: str | None,
        effort: str | None,
        sandbox_mode: str | None,
        *,
        model_tooltip: str | None = None,
        effort_tooltip: str | None = None,
        access_tooltip: str | None = None,
    ) -> None:
        self.set_draft_mode(False)
        self.set_model_options([], None, available=False)
        self.model_combo.setItemText(0, tr("Model: {p0}", p0=model or tr("Unknown")))
        self.model_combo.setToolTip(model_tooltip or "")
        self._refresh_combo_size_hint(self.model_combo)
        self.effort_combo.blockSignals(True)
        self.effort_combo.clear()
        self.effort_combo.addItem(tr("Effort: {p0}", p0=effort or tr("Unknown")), None)
        self.effort_combo.setToolTip(effort_tooltip or "")
        self.effort_combo.setEnabled(False)
        self.effort_combo.blockSignals(False)
        self._refresh_combo_size_hint(self.effort_combo)
        self._update_controls_layout()
        self.set_access(sandbox_mode or tr("Unknown"))
        self.access_combo.setToolTip(access_tooltip or "")

    def set_status(self, text: str, *, error: bool = False) -> None:
        self.status_label.setText(text)
        if self._presentation_mode == "v2":
            self.status_label.setVisible(bool(text))
        self.status_label.setProperty("error", error)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def _on_attachment_notice(self, message: str) -> None:
        self.set_status(message, error=True)
        self.attachment_notice.emit(message)

    def _sync_attachment_bar_visibility(self, *_args: object) -> None:
        if self._presentation_mode == "v2":
            self.attachment_bar.setVisible(bool(self.attachments))

    def set_send_enabled(self, enabled: bool) -> None:
        self.send_button.setEnabled(enabled)

    def set_stop_state(self, *, visible: bool, enabled: bool) -> None:
        self.stop_button.setVisible(visible)
        self.stop_button.setEnabled(enabled)
        self._update_controls_layout()

    def _emit_cwd_changed(self, value: str) -> None:
        if not self._rendering:
            self.cwd_changed.emit(value)

    def _emit_prompt_changed(self) -> None:
        self.prompt_changed.emit(self.prompt_text)

    def _emit_model_changed(self, _index: int) -> None:
        if not self._rendering:
            self.model_changed.emit(self.selected_model)

    def _emit_effort_changed(self, _index: int) -> None:
        if not self._rendering:
            self.effort_changed.emit(self.selected_effort)

    def _emit_access_changed(self, _index: int) -> None:
        if not self._rendering:
            self.access_changed.emit(self.selected_access)
