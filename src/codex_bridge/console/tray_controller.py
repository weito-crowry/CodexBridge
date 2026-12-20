from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, cast

from PySide6.QtGui import QAction, QCloseEvent
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from .i18n import tr


class _TraySignalPort(Protocol):
    def connect(self, slot: Callable[..., None]) -> object: ...


class _TrayIconPort(Protocol):
    activated: _TraySignalPort

    def setIcon(self, icon: object) -> None: ...

    def setToolTip(self, tooltip: str) -> None: ...

    def setContextMenu(self, menu: QMenu) -> None: ...

    def show(self) -> None: ...


@dataclass
class TrayState:
    tray_icon: _TrayIconPort | None = None
    tray_menu: QMenu | None = None
    actions: dict[str, QAction] = field(default_factory=dict)
    usable: bool = False
    notified: bool = False


@dataclass(frozen=True)
class TrayControllerPorts:
    parent: QWidget
    state: TrayState
    tray_available: bool
    window_icon: object
    tray_factory: Callable[[QWidget], object]
    is_closing: Callable[[], bool]
    begin_exit: Callable[[], None]
    action_callbacks: tuple[tuple[str, Callable[..., None]], ...]
    message_clicked: Callable[[], None]
    restart_console: Callable[[], None] | None = None
    before_hide: Callable[[], None] | None = None
    keep_visible_on_cancelled_exit: bool = False


class TrayController:
    """Own tray menu and window visibility decisions through explicit view ports."""

    def __init__(self, ports: TrayControllerPorts) -> None:
        self._ports = ports
        self._state = ports.state

    def build(self) -> None:
        if not self._ports.tray_available:
            return
        is_null = getattr(self._ports.window_icon, "isNull", None)
        if callable(is_null) and is_null():
            return
        try:
            tray_icon = cast(_TrayIconPort, self._ports.tray_factory(self._ports.parent))
            set_icon = getattr(tray_icon, "setIcon", None)
            if not callable(set_icon):
                self._state.tray_icon = None
                return
            self._state.tray_icon = tray_icon
            set_icon(self._ports.window_icon)
            tray_icon.setToolTip("CodexBridge Console")
        except Exception:
            self._state.tray_icon = None
            return

        menu = QMenu(self._ports.parent)
        self._state.tray_menu = menu
        for label, callback in (
            ("Show Console", self.show_console),
            ("Hide Console", self.hide_console),
        ):
            action = QAction(tr(label), self._ports.parent)
            action.triggered.connect(callback)
            menu.addAction(action)
            self._state.actions[label] = action
        if self._ports.restart_console is not None:
            menu.addSeparator()
            action = QAction(tr("Restart Console"), self._ports.parent)
            action.triggered.connect(self._ports.restart_console)
            menu.addAction(action)
            self._state.actions["Restart Console"] = action
        for label, callback in self._ports.action_callbacks:
            if label in {"Start Bridge", "Start Tunnel"}:
                menu.addSeparator()
            action = QAction(tr(label), self._ports.parent)
            action.triggered.connect(callback)
            menu.addAction(action)
            self._state.actions[label] = action
        menu.addSeparator()
        exit_action = QAction(tr("Exit"), self._ports.parent)
        exit_action.triggered.connect(self._ports.begin_exit)
        menu.addAction(exit_action)
        self._state.actions["Exit"] = exit_action
        try:
            tray_icon = self._state.tray_icon
            if tray_icon is None:
                return
            tray_icon.setContextMenu(menu)
            tray_icon.activated.connect(self.on_activated)
            message_clicked = getattr(tray_icon, "messageClicked", None)
            if message_clicked is not None:
                cast_signal = message_clicked
                cast_signal.connect(self._ports.message_clicked)
            tray_icon.show()
        except Exception:
            self._clear_tray()
            return
        self._state.usable = True

    def _clear_tray(self) -> None:
        self._state.tray_icon = None
        self._state.tray_menu = None
        self._state.actions.clear()
        self._state.usable = False

    def show_console(self) -> None:
        parent = self._ports.parent
        parent.show()
        parent.raise_()
        parent.activateWindow()

    def hide_console(self) -> None:
        if self._ports.before_hide is not None:
            self._ports.before_hide()
        self._ports.parent.hide()

    def on_activated(self, reason: object) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.show_console()

    def show_notification(self, title: str, body: str) -> None:
        tray_icon = self._state.tray_icon
        if tray_icon is None:
            return
        show_message = getattr(tray_icon, "showMessage", None)
        if callable(show_message):
            show_message(title, body, QSystemTrayIcon.MessageIcon.Information, 5000)

    def handle_close_event(self, event: QCloseEvent) -> None:
        if self._ports.is_closing():
            event.accept()
            return
        if self._state.usable:
            if self._ports.before_hide is not None:
                self._ports.before_hide()
            self._ports.parent.hide()
            if not self._state.notified and self._state.tray_icon is not None:
                show_message = getattr(self._state.tray_icon, "showMessage", None)
                if callable(show_message):
                    try:
                        show_message(
                            "CodexBridge Console",
                            tr("Console is still running in the system tray."),
                        )
                    except Exception:
                        pass
                self._state.notified = True
            event.ignore()
            return
        self._ports.begin_exit()
        if self._ports.keep_visible_on_cancelled_exit and not self._ports.is_closing():
            event.ignore()
            return
        if self._ports.before_hide is not None:
            self._ports.before_hide()
        self._ports.parent.hide()
        event.ignore()
