from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..codex_resolver import CodexResolution
from ..codex_update_controller import (
    CodexUpdateController,
    CodexUpdatePorts,
    CodexUpdatePresentation,
    CodexUpdateTimerPort,
)
from ..codex_updates import CodexUpdateInfo, CodexUpdateProbe
from ..common.runtime import RuntimeController
from ..i18n import tr


class CodexUpdateDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("v2CodexUpdateDialog")
        self.setWindowTitle(tr("Codex update"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setModal(False)
        self.setMinimumSize(360, 300)
        self.resize(520, 380)

        root = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.current_version_value = self._value("v2CodexCurrentVersion")
        self.current_source_value = self._value("v2CodexCurrentSource")
        self.current_path_value = self._value("v2CodexCurrentPath")
        self.current_path_value.setWordWrap(True)
        self.latest_version_value = self._value("v2CodexLatestVersion")
        self.status_label = self._value("v2CodexUpdateStatus")
        self.message_label = self._value("v2CodexUpdateMessage")
        self.message_label.setWordWrap(True)
        self.banner_label = QLabel(self)
        self.banner_label.setObjectName("v2CodexUpdateBanner")
        self.banner_label.setWordWrap(True)
        self.banner_label.setVisible(False)
        for title, value in (
            ("Current version", self.current_version_value),
            ("Codex source", self.current_source_value),
            ("Executable path", self.current_path_value),
            ("Latest version", self.latest_version_value),
            ("Status", self.status_label),
            ("Message", self.message_label),
        ):
            form.addRow(tr(title), value)
        root.addLayout(form)
        root.addWidget(self.banner_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.check_button = QPushButton(tr("Check for updates"), self)
        self.check_button.setObjectName("v2CodexUpdateCheck")
        self.update_button = QPushButton(tr("Update Codex"), self)
        self.update_button.setObjectName("v2CodexUpdateInstall")
        self.close_button = QPushButton(tr("Close"), self)
        self.close_button.setObjectName("v2CodexUpdateClose")
        buttons.addWidget(self.check_button)
        buttons.addWidget(self.update_button)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)
        self.close_button.clicked.connect(self.close)

    @staticmethod
    def _value(name: str) -> QLabel:
        label = QLabel()
        label.setObjectName(name)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label


class V2CodexUpdateFeature:
    def __init__(
        self,
        parent: QWidget,
        *,
        probe: CodexUpdateProbe,
        runtime: RuntimeController,
        auto_timer: CodexUpdateTimerPort,
        confirm_parent: QWidget,
    ) -> None:
        self._parent = parent
        self._confirm_parent = confirm_parent
        self._probe = probe
        self._runtime = runtime
        self._auto_timer = auto_timer
        self._resolution = runtime._codex_resolution
        self._resolution_failure = ""
        self._dialog: CodexUpdateDialog | None = None
        self._controller = CodexUpdateController(
            CodexUpdatePorts(
                probe=probe,
                is_closing=lambda: runtime._closing,
                is_ready=lambda: runtime._bridge_ready and runtime._app_server_ready,
                resolution=lambda: self._resolution,
                auto_timer=lambda: self._auto_timer,
                render=self._render,
                confirm_install=self._confirm_install,
            )
        )
        self._disposed = False
        probe.check_succeeded.connect(self._on_check_succeeded)
        probe.check_failed.connect(self._on_check_failed)
        probe.update_succeeded.connect(self._on_update_succeeded)
        probe.update_failed.connect(self._on_update_failed)
        probe.busy_changed.connect(self._on_busy_changed)
        self._controller.invalidate_for_resolution_change(available=self._resolution is not None)

    @property
    def dialog(self) -> CodexUpdateDialog | None:
        return self._dialog

    @property
    def controller(self) -> CodexUpdateController:
        return self._controller

    def open(self) -> None:
        if self._disposed or self._runtime._closing:
            return
        if self._dialog is None:
            dialog = CodexUpdateDialog(self._parent)
            dialog.check_button.clicked.connect(self._controller.check_codex_updates)
            dialog.update_button.clicked.connect(self._controller.update_codex)
            self._dialog = dialog
        self._controller.sync_codex_update_controls()
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()

    def apply_resolution(self, resolution: CodexResolution) -> None:
        if self._disposed or self._runtime._closing:
            return
        self._resolution_failure = ""
        if resolution != self._resolution:
            self._resolution = resolution
            self._controller.invalidate_for_resolution_change(available=True)
        else:
            self._controller.sync_codex_update_controls()
        self._render_resolution()

    def apply_probe_failure(self, message: str) -> None:
        if self._disposed or self._runtime._closing:
            return
        self._resolution = None
        self._resolution_failure = message
        self._controller.invalidate_for_resolution_change(available=False)
        self._render_resolution()

    def schedule_auto_check(self) -> None:
        self._controller.schedule_codex_update_auto_check()

    def auto_check_timeout(self) -> None:
        self._controller.on_codex_update_auto_timeout()

    def abort(self) -> None:
        if not self._disposed:
            self._probe.abort()

    def hide_for_tray(self) -> None:
        if self._dialog is not None:
            self._dialog.hide()

    def cleanup(self) -> None:
        self._disposed = True
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.hide()
            dialog.close()
            dialog.deleteLater()

    def _render(self, presentation: CodexUpdatePresentation) -> None:
        dialog = self._dialog
        if dialog is None:
            return
        self._render_resolution()
        status = presentation.status_text
        if self._controller.update_available_but_not_installable and status == tr(
            "Update available"
        ):
            status = tr("Update installation unavailable")
        dialog.latest_version_value.setText(presentation.latest_version)
        dialog.status_label.setText(status)
        dialog.message_label.setText(presentation.message or self._resolution_failure)
        dialog.banner_label.setText(presentation.banner_text)
        dialog.banner_label.setVisible(presentation.banner_visible)
        dialog.check_button.setEnabled(presentation.check_enabled)
        dialog.update_button.setEnabled(presentation.update_enabled)

    def _render_resolution(self) -> None:
        dialog = self._dialog
        if dialog is None:
            return
        resolution = self._resolution
        unavailable = tr("Unavailable")
        dialog.current_version_value.setText(
            resolution.version or unavailable if resolution is not None else unavailable
        )
        dialog.current_source_value.setText(
            resolution.source if resolution is not None else unavailable
        )
        dialog.current_path_value.setText(
            resolution.path if resolution is not None else unavailable
        )

    def _confirm_install(self, info: CodexUpdateInfo, resolution: CodexResolution) -> bool:
        del info, resolution
        dialog = self._dialog
        if dialog is None or self._runtime._closing:
            return False
        answer = QMessageBox.question(
            dialog,
            tr("Update Codex"),
            tr("Install the available Codex update now?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _on_check_succeeded(self, payload: object) -> None:
        if not self._disposed:
            self._controller.apply_codex_update_check(payload)

    def _on_check_failed(self, message: str) -> None:
        if not self._disposed:
            self._controller.apply_codex_update_check_error(message)

    def _on_update_succeeded(self) -> None:
        if not self._disposed:
            self._controller.apply_codex_update_success()

    def _on_update_failed(self, message: str) -> None:
        if not self._disposed:
            self._controller.apply_codex_update_failure(message)

    def _on_busy_changed(self, busy: bool) -> None:
        if not self._disposed:
            self._controller.apply_codex_update_busy(busy)
