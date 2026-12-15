from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent, QFontDatabase, QHideEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..diagnostics_panel import (
    DiagnosticsPanelController,
    DiagnosticsPanelPorts,
    DiagnosticsReaderPort,
    DiagnosticsTimerPort,
    QtDiagnosticsPanelView,
)
from ..i18n import tr


class DiagnosticsDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("v2DiagnosticsDialog")
        self.setWindowTitle(tr("Diagnostics"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setModal(False)
        self.setMinimumSize(420, 300)
        self.resize(720, 480)
        self._close_handler: Callable[[], None] | None = None
        self._hidden_handler: Callable[[], None] | None = None

        root = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self.filter_combo = QComboBox(self)
        self.filter_combo.setObjectName("v2DiagnosticsFilter")
        for label, value in (("All", "All"), ("stdout", "stdout"), ("stderr", "stderr")):
            self.filter_combo.addItem(tr(label), value)
        self.clear_button = QPushButton(tr("Clear"), self)
        self.clear_button.setObjectName("v2DiagnosticsClear")
        toolbar.addWidget(self.filter_combo, 1)
        toolbar.addWidget(self.clear_button)
        root.addLayout(toolbar)

        self.text_view = QPlainTextEdit(self)
        self.text_view.setObjectName("v2DiagnosticsText")
        self.text_view.setReadOnly(True)
        self.text_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text_view.setMaximumBlockCount(2000)
        self.text_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        root.addWidget(self.text_view, 1)

    def set_close_handler(self, callback: Callable[[], None]) -> None:
        self._close_handler = callback

    def set_hidden_handler(self, callback: Callable[[], None]) -> None:
        self._hidden_handler = callback

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._close_handler is not None:
            self._close_handler()
        super().closeEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        if self._hidden_handler is not None:
            self._hidden_handler()
        super().hideEvent(event)


class V2DiagnosticsFeature:
    def __init__(
        self,
        parent: QWidget,
        *,
        reader: DiagnosticsReaderPort,
        timer: DiagnosticsTimerPort,
        is_closing: Callable[[], bool],
    ) -> None:
        self._parent = parent
        self._reader = reader
        self._timer = timer
        self._is_closing = is_closing
        self._dialog: DiagnosticsDialog | None = None
        self._controller: DiagnosticsPanelController | None = None
        self._disposed = False

    @property
    def dialog(self) -> DiagnosticsDialog | None:
        return self._dialog

    def open(self) -> None:
        if self._disposed or self._is_closing():
            return
        if self._dialog is None:
            dialog = DiagnosticsDialog(self._parent)
            controller = DiagnosticsPanelController(
                DiagnosticsPanelPorts(
                    reader=self._reader,
                    timer=lambda: self._timer,
                    view=QtDiagnosticsPanelView(
                        dialog,
                        None,
                        dialog.text_view,
                        warning_foreground=lambda: self._parent.palette().color(
                            self._parent.foregroundRole()
                        ),
                    ),
                    is_closing=self._is_closing,
                )
            )
            dialog.filter_combo.currentIndexChanged.connect(
                lambda _index: controller.set_filter(str(dialog.filter_combo.currentData()))
            )
            dialog.clear_button.clicked.connect(controller.clear)
            dialog.set_close_handler(lambda: controller.set_visible(False))
            dialog.set_hidden_handler(controller.stop_polling)
            self._dialog = dialog
            self._controller = controller

        assert self._dialog is not None and self._controller is not None
        self._controller.set_visible(True)
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()

    def on_timeout(self) -> None:
        controller = self._controller
        if not self._disposed and controller is not None:
            controller._on_diagnostics_timeout()

    def hide_for_tray(self) -> None:
        if self._controller is not None:
            self._controller.set_visible(False)

    def cleanup(self) -> None:
        self._disposed = True
        self.hide_for_tray()
        dialog, self._dialog = self._dialog, None
        self._controller = None
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()
