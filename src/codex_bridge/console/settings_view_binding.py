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
from .allowed_roots_dialog import AllowedRootsDialog
from .common.ui_version import UIVersion, install_ui_version_menu
from .config import ConsoleConfig
from .configuration_error_presentation import format_configuration_error
from .control_token_dialog import ControlTokenDialog
from .i18n import install_language_menu, tr
from .notification_controller import NotificationSettingsDialog
from .settings_actions import SettingsActionController

_NO_TOKEN_IDENTITY = object()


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
        menu: QMenu | None,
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
        control_token_identity: Callable[[], object] | None = None,
        allowed_roots_client: Any | None = None,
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
        self._control_token_identity = control_token_identity
        self._allowed_roots_client = allowed_roots_client
        self._allowed_roots_dialog: AllowedRootsDialog | None = None
        self._allowed_roots_signals_bound = False
        self._allowed_roots_request_pending = False
        self._account_auth_controller: AccountAuthController | None = None
        self.actions: dict[str, Any] = {}
        self.apply_pending_action: Any | None = None
        self.control_token_dialog: ControlTokenDialog | None = None
        self._control_token_dialog_identity: object | None = None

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
        was_visible = dialog.isVisible()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        if not was_visible:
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
        SettingsMenuBinding(self).install_v1_menu()

    def populate_v2_settings_menu(self, menu: QMenu) -> None:
        SettingsMenuBinding(self).populate_v2_settings_menu(menu)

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

    def show_allowed_roots(self) -> None:
        token = self._control_token()
        if not self._can_display_control_token() or not isinstance(token, str) or not token:
            QMessageBox.warning(
                self._parent,
                tr("Allowed folders"),
                tr("Start the Console-managed Bridge to manage allowed folders."),
            )
            return
        dialog = self._allowed_roots_dialog
        was_visible = dialog is not None and dialog.isVisible()
        if dialog is None:
            dialog = AllowedRootsDialog(
                self._parent,
                request_refresh=self._request_allowed_roots_refresh,
                request_add=self._request_allowed_root_add,
            )
            self._allowed_roots_dialog = dialog
        if not self._allowed_roots_signals_bound:
            succeeded = getattr(self._allowed_roots_client, "workflow_succeeded", None)
            failed = getattr(self._allowed_roots_client, "workflow_failed", None)
            if succeeded is not None and callable(getattr(succeeded, "connect", None)):
                succeeded.connect(self._allowed_roots_succeeded)
            if failed is not None and callable(getattr(failed, "connect", None)):
                failed.connect(self._allowed_roots_failed)
            self._allowed_roots_signals_bound = True
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        if not was_visible and not self._allowed_roots_request_pending:
            self._request_allowed_roots_refresh()

    def _request_allowed_roots_refresh(self) -> None:
        dialog = self._allowed_roots_dialog
        token = self._control_token()
        getter = getattr(self._allowed_roots_client, "get_control_allowed_roots", None)
        if dialog is None or not isinstance(token, str) or not callable(getter):
            if dialog is not None:
                dialog.set_loading(False)
                dialog.set_error(tr("The allowed-folder Control API is unavailable."))
            return
        dialog.set_loading(True)
        self._allowed_roots_request_pending = True
        if not getter(token, key="allowed-roots-list"):
            self._allowed_roots_request_pending = False
            dialog.set_loading(False)
            dialog.set_error(tr("The allowed-folder request could not be started."))

    def _request_allowed_root_add(self, path: str, persistence: str) -> None:
        dialog = self._allowed_roots_dialog
        token = self._control_token()
        sender = getattr(self._allowed_roots_client, "add_control_allowed_root", None)
        if dialog is None:
            return
        if not path.strip():
            dialog.set_error(tr("Choose an existing folder first."))
            return
        if not isinstance(token, str) or not callable(sender):
            dialog.set_error(tr("The allowed-folder Control API is unavailable."))
            return
        dialog.set_loading(True)
        self._allowed_roots_request_pending = True
        if not sender(path, persistence, token, key="allowed-roots-add"):
            self._allowed_roots_request_pending = False
            dialog.set_loading(False)
            dialog.set_error(tr("The allowed-folder request could not be started."))

    def _allowed_roots_succeeded(self, key: str, _status_code: int, payload: object) -> None:
        if key not in {"allowed-roots-list", "allowed-roots-add"}:
            return
        dialog = self._allowed_roots_dialog
        if dialog is None:
            return
        self._allowed_roots_request_pending = False
        dialog.set_loading(False)
        if not isinstance(payload, dict):
            dialog.set_error(tr("The Bridge returned an invalid allowed-folder list."))
            return
        dialog.set_roots(payload)

    def _allowed_roots_failed(self, key: str, _status_code: int, code: str) -> None:
        if key not in {"allowed-roots-list", "allowed-roots-add"}:
            return
        dialog = self._allowed_roots_dialog
        if dialog is None:
            return
        self._allowed_roots_request_pending = False
        dialog.set_loading(False)
        messages = {
            "invalid_root": tr("Choose an existing absolute folder."),
            "persistent_unavailable": tr(
                "Permanent addition is unavailable for this Bridge configuration."
            ),
            "config_changed": tr(
                "The managed TOML changed outside the Bridge. Reload the Bridge configuration "
                "before adding a permanent folder."
            ),
            "config_invalid": tr("The managed TOML no longer has a valid bridge.allowed_roots."),
            "persist_failed": tr("The managed TOML could not be updated."),
            "invalid_request": tr("The allowed-folder request is invalid."),
            "http_403": tr("Control API authentication was rejected."),
            "network_error": tr("The Bridge Control API is unavailable."),
            "timeout": tr("The Bridge Control API request timed out."),
        }
        dialog.set_error(messages.get(code, tr("Could not update allowed folders: {p0}", p0=code)))

    def control_token_is_current(self, token: str, identity: object = _NO_TOKEN_IDENTITY) -> bool:
        if not self._can_display_control_token() or self._control_token() != token:
            return False
        if identity is _NO_TOKEN_IDENTITY or self._control_token_identity is None:
            return True
        return identity == self._control_token_identity()

    def update_control_token_action(self) -> None:
        action = self.actions.get("Control API token…")
        if action is not None:
            action.setEnabled(self._can_display_control_token())

    def refresh_auth_controls(self) -> None:
        self.update_control_token_action()
        dialog = self.control_token_dialog
        if dialog is None:
            return
        identity_changed = (
            self._control_token_identity is not None
            and self._control_token_dialog_identity != self._control_token_identity()
        )
        if identity_changed or not self._can_display_control_token():
            dialog.close()

    def hide_for_tray(self) -> None:
        self._account_auth_view.status_dialog.hide()
        dialog = self.control_token_dialog
        if dialog is not None:
            dialog.hide()

    def close_for_exit(self) -> None:
        self._account_auth_view.status_dialog.close()
        dialog = self.control_token_dialog
        if dialog is not None:
            dialog.close()

    def show_control_token_dialog(self) -> None:
        if not self._can_display_control_token():
            self.update_control_token_action()
            return
        identity = (
            self._control_token_identity() if self._control_token_identity is not None else None
        )
        active_dialog = self.control_token_dialog
        if active_dialog is not None and active_dialog.isVisible():
            if self._control_token_dialog_identity == identity:
                active_dialog.raise_()
                active_dialog.activateWindow()
                return
            active_dialog.close()
        token = self._control_token()
        if not isinstance(token, str):
            return

        def is_token_current(candidate: str, expected: object = identity) -> bool:
            return self.control_token_is_current(candidate, expected)

        dialog = ControlTokenDialog(
            token,
            is_token_current,
            self._parent,
        )
        self.control_token_dialog = dialog
        self._control_token_dialog_identity = identity
        dialog.finished.connect(
            lambda _result, finished_dialog=dialog: self.forget_control_token_dialog(
                finished_dialog
            )
        )
        dialog.open()

    def forget_control_token_dialog(self, dialog: ControlTokenDialog) -> None:
        if self.control_token_dialog is dialog:
            self.control_token_dialog = None
            self._control_token_dialog_identity = None

    def _require_account_auth_controller(self) -> AccountAuthController:
        controller = self._account_auth_controller
        if controller is None:
            raise RuntimeError("AccountAuthController has not been bound")
        return controller


class SettingsMenuBinding:
    """Compose version-specific menus over the shared settings and account ports."""

    def __init__(self, view: SettingsViewBinding) -> None:
        self._view = view

    def install_v1_menu(self) -> None:
        view = self._view
        menu = view.menu
        if menu is None:
            raise RuntimeError("V1 settings menu is unavailable")
        controller = view._require_account_auth_controller()
        pending = view.apply_pending_action
        pending_enabled = pending.isEnabled() if pending is not None else False
        menu.clear()
        view.actions = {
            "Open settings file": menu.addAction(tr("Open settings file"), view.open_settings_file),
            "Reload settings": menu.addAction(tr("Reload settings"), view.reload_configuration),
            "Allowed folders…": menu.addAction(tr("Allowed folders…"), view.show_allowed_roots),
            "Open settings folder": menu.addAction(
                tr("Open settings folder"), view.open_settings_folder
            ),
        }
        install_language_menu(menu, view._appearance_settings)
        menu.addSeparator()
        appearance_menu_item = menu.addMenu(tr("Appearance"))
        appearance_menu_item.addActions(view._appearance_menu.actions())
        menu.addSeparator()
        view.apply_pending_action = menu.addAction(
            tr("Restart Console to apply pending settings…"), view.apply_pending_configuration
        )
        view.apply_pending_action.setEnabled(pending_enabled)
        install_ui_version_menu(
            menu,
            view._appearance_settings,
            current_version=view._ui_version,
            ask_restart=view.confirm_ui_version_restart,
            request_restart=view.request_ui_version_restart,
            show_save_error=view.show_ui_version_save_error,
        )
        menu.addAction(tr("Notification settings"), view.show_notification_settings)
        account_menu = menu.addMenu(tr("Codex account"))
        view.actions["Sign in / Re-sign in"] = account_menu.addAction(
            tr("Sign in / Re-sign in"), controller.start_chatgpt_login
        )
        view.actions["Sign in with device code"] = account_menu.addAction(
            tr("Sign in with device code"), controller.start_device_code_login
        )
        developer_menu = menu.addMenu(tr("Developer"))
        view.actions["Control API token…"] = developer_menu.addAction(
            tr("Control API token…"), view.show_control_token_dialog
        )
        developer_menu.aboutToShow.connect(view.update_control_token_action)
        view.update_control_token_action()

    def populate_v2_settings_menu(self, menu: QMenu) -> None:
        view = self._view
        view.actions = {
            "Open settings file": menu.addAction(tr("Open settings file"), view.open_settings_file),
            "Open settings folder": menu.addAction(
                tr("Open settings folder"), view.open_settings_folder
            ),
            "Reload settings": menu.addAction(tr("Reload settings"), view.reload_configuration),
            "Allowed folders…": menu.addAction(tr("Allowed folders…"), view.show_allowed_roots),
        }
        view.actions["Open settings file"].setData("open-settings-file")
        view.actions["Open settings folder"].setData("open-settings-folder")
        view.actions["Reload settings"].setData("reload-settings")
        view.actions["Allowed folders…"].setData("allowed-roots")
        menu.addSeparator()
        view.apply_pending_action = menu.addAction(
            tr("Restart Console to apply pending settings…"), view.apply_pending_configuration
        )
        view.apply_pending_action.setData("apply-settings")
        view.apply_pending_action.setEnabled(
            view._settings_controller.state.pending_config is not None
        )
        menu.addAction(tr("Notification settings"), view.show_notification_settings)
        menu.addSeparator()
        developer_menu = menu.addMenu(tr("Developer"))
        view.actions["Control API token…"] = developer_menu.addAction(
            tr("Control API token…"), view.show_control_token_dialog
        )
        view.actions["Control API token…"].setData("control-token")
        developer_menu.aboutToShow.connect(view.update_control_token_action)
        view.update_control_token_action()
