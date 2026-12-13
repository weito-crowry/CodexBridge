from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QWidget,
)

from .account_auth_controller import AccountAuthController, AccountAuthPresentation
from .common.ui_version import UIVersion, install_ui_version_menu
from .config import ConsoleConfig
from .configuration_error_presentation import format_configuration_error
from .control_token_dialog import ControlTokenDialog
from .i18n import install_language_menu, tr
from .notification_controller import NotificationSettingsDialog
from .settings_actions import SettingsActionController


@dataclass(frozen=True)
class AccountAuthView:
    status_dialog: QDialog
    status_label: QLabel
    refresh_button: QPushButton
    login_button: QPushButton
    device_button: QPushButton
    cancel_button: QPushButton


class SettingsViewBinding:
    """Owns settings and account UI while their existing controllers own state."""

    def __init__(
        self,
        parent: QWidget,
        menu: QMenu,
        appearance_settings: Any,
        appearance_menu: QMenu,
        ui_version: UIVersion,
        settings_controller: SettingsActionController,
        config_status_label: QLabel,
        bottom_status_label: QLabel,
        account_auth_view: AccountAuthView,
        *,
        can_display_control_token: Callable[[], bool],
        control_token: Callable[[], object],
        request_restart: Callable[[tuple[str, ...]], None],
    ) -> None:
        self._parent = parent
        self.menu = menu
        self._appearance_settings = appearance_settings
        self._appearance_menu = appearance_menu
        self._ui_version = ui_version
        self._settings_controller = settings_controller
        self._config_status_label = config_status_label
        self._bottom_status_label = bottom_status_label
        self._account_auth_view = account_auth_view
        self._can_display_control_token = can_display_control_token
        self._control_token = control_token
        self._request_restart = request_restart
        self._account_auth_controller: AccountAuthController | None = None
        self.actions: dict[str, Any] = {}
        self.apply_pending_action: Any | None = None
        self.control_token_dialog: ControlTokenDialog | None = None

    def bind_account_auth_controller(self, controller: AccountAuthController) -> None:
        self._account_auth_controller = controller
        view = self._account_auth_view
        view.status_dialog.finished.connect(lambda _result: controller.on_status_closed())
        view.refresh_button.clicked.connect(controller.refresh)
        view.login_button.clicked.connect(controller.start_chatgpt_login)
        view.device_button.clicked.connect(controller.start_device_code_login)
        view.cancel_button.clicked.connect(controller.cancel_login)

    def show_status(self) -> None:
        controller = self._require_account_auth_controller()
        dialog = self._account_auth_view.status_dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        controller.on_status_opened()

    def render_account_auth(self, presentation: AccountAuthPresentation) -> None:
        view = self._account_auth_view
        view.status_label.setText(presentation.text)
        view.refresh_button.setEnabled(presentation.refresh_enabled)
        view.login_button.setEnabled(presentation.login_enabled)
        view.device_button.setEnabled(presentation.login_enabled)
        view.cancel_button.setEnabled(presentation.cancel_enabled)
        if presentation.control_tooltip is not None:
            for button in (
                view.refresh_button,
                view.login_button,
                view.device_button,
                view.cancel_button,
            ):
                button.setToolTip(presentation.control_tooltip)
        for action_name in ("Sign in / Re-sign in", "Sign in with device code"):
            action = self.actions.get(action_name)
            if action is not None:
                action.setEnabled(presentation.login_enabled)

    def install_menu(self) -> None:
        controller = self._require_account_auth_controller()
        pending = self.apply_pending_action
        pending_enabled = pending.isEnabled() if pending is not None else False
        self.menu.clear()
        self.actions = {
            "Open settings file": self.menu.addAction(
                tr("Open settings file"), self.open_settings_file
            ),
            "Reload settings": self.menu.addAction(
                tr("Reload settings"), self.reload_configuration
            ),
            "Open settings folder": self.menu.addAction(
                tr("Open settings folder"), self.open_settings_folder
            ),
        }
        install_language_menu(self.menu, self._appearance_settings)
        self.menu.addSeparator()
        appearance_menu_item = self.menu.addMenu(tr("Appearance"))
        appearance_menu_item.addActions(self._appearance_menu.actions())
        self.menu.addSeparator()
        self.apply_pending_action = self.menu.addAction(
            tr("Restart Console to apply pending settings…"), self.apply_pending_configuration
        )
        self.apply_pending_action.setEnabled(pending_enabled)
        install_ui_version_menu(
            self.menu,
            self._appearance_settings,
            current_version=self._ui_version,
            ask_restart=self.confirm_ui_version_restart,
            request_restart=self.request_ui_version_restart,
            show_save_error=self.show_ui_version_save_error,
        )
        self.menu.addAction(tr("Notification settings"), self.show_notification_settings)
        account_menu = self.menu.addMenu(tr("Codex account"))
        self.actions["Sign in / Re-sign in"] = account_menu.addAction(
            tr("Sign in / Re-sign in"), controller.start_chatgpt_login
        )
        self.actions["Sign in with device code"] = account_menu.addAction(
            tr("Sign in with device code"), controller.start_device_code_login
        )
        developer_menu = self.menu.addMenu(tr("Developer"))
        self.actions["Control API token…"] = developer_menu.addAction(
            tr("Control API token…"), self.show_control_token_dialog
        )
        developer_menu.aboutToShow.connect(self.update_control_token_action)
        self.update_control_token_action()

    def active_config_path(self) -> Path | None:
        return self._settings_controller.active_config_path()

    def open_settings_file(self) -> None:
        path = self.active_config_path()
        if path is None:
            QMessageBox.warning(
                self._parent, tr("Settings"), tr("The active configuration file is unavailable.")
            )
            return
        try:
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(os.fspath(path)))
        except Exception:
            opened = False
        if not opened:
            QMessageBox.warning(
                self._parent, tr("Settings"), tr("Could not open the active configuration file.")
            )

    def open_settings_folder(self) -> None:
        path = self.active_config_path()
        if path is None:
            QMessageBox.warning(
                self._parent,
                tr("Settings"),
                tr("The active configuration folder is unavailable."),
            )
            return
        try:
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(os.fspath(path.parent)))
        except Exception:
            opened = False
        if not opened:
            QMessageBox.warning(
                self._parent,
                tr("Settings"),
                tr("Could not open the active configuration folder."),
            )

    def settings_change_names(self, candidate: ConsoleConfig) -> tuple[str, ...]:
        return self._settings_controller.settings_change_names(candidate)

    def reload_configuration(self) -> None:
        result = self._settings_controller.reload_configuration()
        if result.error is not None:
            QMessageBox.warning(
                self._parent, tr("Settings"), format_configuration_error(result.error)
            )
            self._bottom_status_label.setText(
                tr("Settings reload failed; current settings remain active")
            )
            return
        candidate = result.candidate
        if candidate is None:
            return
        changed = result.changed_names
        if self.apply_pending_action is not None:
            self.apply_pending_action.setEnabled(bool(changed))
        if changed:
            changed_text = ", ".join(changed)
            self._config_status_label.setText(
                tr("Config: {p0} · {p1} pending restart", p0=candidate.config_mode, p1=len(changed))
            )
            self._config_status_label.setToolTip(
                tr("Validated pending changes: {p0}. Restart Console to apply.", p0=changed_text)
            )
            message = tr(
                "Settings reloaded and validated. Pending changes: {p0}. Restart Console "
                "to apply them. Bridge and Tunnel were not restarted.",
                p0=changed_text,
            )
            self._bottom_status_label.setText(
                tr("Settings reloaded; restart required to apply changes")
            )
        else:
            self._config_status_label.setText(
                tr("Config: {p0} · roots {p1}", p0=candidate.config_mode, p1=candidate.roots_count)
            )
            self._config_status_label.setToolTip(
                format_configuration_error(candidate.roots_error or "")
                or tr("Allowed roots are ready; settings are current")
            )
            message = tr("Settings reloaded and validated. No restart is required.")
            self._bottom_status_label.setText(tr("Settings reloaded"))
        QMessageBox.information(self._parent, tr("Settings reloaded"), message)

    def apply_pending_configuration(self) -> None:
        self._settings_controller.apply_pending_configuration(
            confirm=self.confirm_pending_configuration,
            request_restart=lambda candidate: self.request_settings_restart(),
        )

    def confirm_pending_configuration(self, _candidate: ConsoleConfig) -> bool:
        answer = QMessageBox.question(
            self._parent,
            tr("Restart Console to apply settings"),
            tr(
                "This closes Console and stops its managed Bridge and Tunnel so the "
                "validated settings can load. Active Codex work may be interrupted. "
                "Continue?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def request_settings_restart(self) -> None:
        self._bottom_status_label.setText(tr("Applying settings and restarting Console…"))
        self._request_restart(tuple(sys.argv[1:]))

    def confirm_ui_version_restart(self) -> bool:
        answer = QMessageBox.question(
            self._parent,
            tr("Screen version"),
            tr("Restart Console in the selected screen version?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def show_ui_version_save_error(self) -> None:
        QMessageBox.warning(
            self._parent,
            tr("Screen version"),
            tr("Could not save the selected screen version."),
        )

    def request_ui_version_restart(self, arguments: list[str]) -> None:
        self._bottom_status_label.setText(tr("Restarting Console in the selected screen version…"))
        self._request_restart(tuple(arguments))

    def show_notification_settings(self) -> None:
        dialog = NotificationSettingsDialog(self._appearance_settings, self._parent)
        dialog.exec()

    def control_token_is_current(self, token: str) -> bool:
        return self._can_display_control_token() and self._control_token() == token

    def update_control_token_action(self) -> None:
        action = self.actions.get("Control API token…")
        if action is not None:
            action.setEnabled(self._can_display_control_token())

    def show_control_token_dialog(self) -> None:
        if not self._can_display_control_token():
            self.update_control_token_action()
            return
        active_dialog = self.control_token_dialog
        if active_dialog is not None and active_dialog.isVisible():
            active_dialog.raise_()
            active_dialog.activateWindow()
            return
        token = self._control_token()
        if not isinstance(token, str):
            return
        dialog = ControlTokenDialog(token, self.control_token_is_current, self._parent)
        self.control_token_dialog = dialog
        dialog.finished.connect(
            lambda _result, finished_dialog=dialog: self.forget_control_token_dialog(
                finished_dialog
            )
        )
        dialog.open()

    def forget_control_token_dialog(self, dialog: ControlTokenDialog) -> None:
        if self.control_token_dialog is dialog:
            self.control_token_dialog = None

    def _require_account_auth_controller(self) -> AccountAuthController:
        controller = self._account_auth_controller
        if controller is None:
            raise RuntimeError("AccountAuthController has not been bound")
        return controller
