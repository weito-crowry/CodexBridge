from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from typing import Protocol

from PySide6.QtGui import QColor, QPalette, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QPlainTextEdit, QPushButton, QWidget

from .i18n import tr


class DiagnosticsReaderPort(Protocol):
    def reset(self) -> None: ...

    def poll(self) -> list[str]: ...


class DiagnosticsTimerPort(Protocol):
    def start(self, interval: int = ..., /) -> None: ...

    def stop(self) -> None: ...


class DiagnosticsPanelViewPort(Protocol):
    def is_hidden(self) -> bool: ...

    def set_visible(self, visible: bool) -> None: ...

    def set_toggle_label(self, label: str) -> None: ...

    def clear(self) -> None: ...

    def replace(self, lines: list[str]) -> None: ...

    def append(self, lines: list[str]) -> None: ...


@dataclass(frozen=True)
class DiagnosticsPanelPorts:
    reader: DiagnosticsReaderPort
    timer: Callable[[], DiagnosticsTimerPort]
    view: DiagnosticsPanelViewPort
    is_closing: Callable[[], bool] = lambda: False


class QtDiagnosticsPanelView:
    """Qt rendering adapter for the independent diagnostics panel widgets."""

    def __init__(
        self,
        pane: QWidget,
        toggle_button: QPushButton | None,
        text: QPlainTextEdit,
        *,
        warning_foreground: Callable[[], QColor],
    ) -> None:
        self._pane = pane
        self._toggle_button = toggle_button
        self._text = text
        self._warning_foreground = warning_foreground

    def is_hidden(self) -> bool:
        return self._pane.isHidden()

    def set_visible(self, visible: bool) -> None:
        self._pane.setVisible(visible)

    def set_toggle_label(self, label: str) -> None:
        if self._toggle_button is not None:
            self._toggle_button.setText(label)

    def clear(self) -> None:
        self._text.clear()

    def replace(self, lines: list[str]) -> None:
        self.clear()
        self.append(lines)

    def append(self, lines: list[str]) -> None:
        if not lines:
            return
        scrollbar = self._text.verticalScrollBar()
        follow = scrollbar.maximum() - scrollbar.value() <= 1
        previous_value = scrollbar.value()
        normal_format = QTextCharFormat()
        normal_format.setForeground(self._text.palette().color(QPalette.ColorRole.Text))
        cursor = QTextCursor(self._text.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        for line in lines:
            if self._text.document().characterCount() > 1:
                cursor.insertBlock()
            prefix = "[Bridge stderr]"
            if line.startswith(prefix):
                color = self._warning_foreground()
                warning = QColor(190, 135, 45) if color.lightness() > 128 else QColor(230, 185, 105)
                fmt = QTextCharFormat()
                fmt.setForeground(warning)
                cursor.insertText(prefix, fmt)
                cursor.insertText(line[len(prefix) :], normal_format)
            else:
                cursor.insertText(line, normal_format)
        if follow:
            scrollbar.setValue(scrollbar.maximum())
        else:
            scrollbar.setValue(min(previous_value, scrollbar.maximum()))


class DiagnosticsPanelController:
    def __init__(self, ports: DiagnosticsPanelPorts) -> None:
        self._ports = ports
        self._history: deque[str] = deque(maxlen=2000)
        self._filter = "All"

    def set_filter(self, selected: str) -> None:
        self._filter = selected
        self._render_history()

    def clear(self) -> None:
        self._history.clear()
        self._ports.view.clear()

    def toggle_diagnostics(self) -> None:
        self._set_diagnostics_visible(self._ports.view.is_hidden())

    def set_visible(self, visible: bool) -> None:
        self._set_diagnostics_visible(visible)

    def stop_polling(self) -> None:
        self._ports.timer().stop()

    def _set_diagnostics_visible(self, visible: bool) -> None:
        view = self._ports.view
        if visible == (not view.is_hidden()):
            return
        view.set_visible(visible)
        view.set_toggle_label(tr("Hide Diagnostics") if visible else tr("Diagnostics"))
        if visible:
            self.clear()
            self._ports.reader.reset()
            self._on_diagnostics_timeout()
            self._ports.timer().start()
        else:
            self._ports.timer().stop()

    def _on_diagnostics_timeout(self) -> None:
        if self._ports.view.is_hidden() or self._ports.is_closing():
            return
        try:
            lines = self._ports.reader.poll()
        except Exception:
            return
        if lines:
            self._append_diagnostics_lines(lines)

    def _append_diagnostics_lines(self, lines: list[str]) -> None:
        if not lines:
            return
        maxlen = self._history.maxlen or 2000
        evicted_count = max(0, len(self._history) + len(lines) - maxlen)
        relevant_eviction = False
        if evicted_count:
            old_count = len(self._history)
            relevant_eviction = any(
                self._matches_filter(line)
                for line in islice(self._history, min(evicted_count, old_count))
            )
            if not relevant_eviction and evicted_count > old_count:
                relevant_eviction = any(
                    self._matches_filter(line) for line in islice(lines, evicted_count - old_count)
                )
        self._history.extend(lines)
        if relevant_eviction and self._filter != "All":
            self._render_history()
            return
        visible = self._filtered(lines)
        if visible:
            self._ports.view.append(visible)

    def _filtered(self, lines: list[str] | tuple[str, ...]) -> list[str]:
        if self._filter == "stdout":
            return [line for line in lines if line.startswith("[Bridge stdout]")]
        if self._filter == "stderr":
            return [line for line in lines if line.startswith("[Bridge stderr]")]
        return list(lines)

    def _matches_filter(self, line: str) -> bool:
        if self._filter == "stdout":
            return line.startswith("[Bridge stdout]")
        if self._filter == "stderr":
            return line.startswith("[Bridge stderr]")
        return True

    def _render_history(self) -> None:
        self._ports.view.replace(self._filtered(tuple(self._history)))
