from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr


class AccountAuthPanel(QWidget):
    """Shared account status and sign-in controls for Console dialogs."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("accountAuthPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.status_label = QLabel(tr("Codex account: status unavailable"), self)
        self.status_label.setObjectName("accountAuthStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.controls = QWidget(self)
        controls_layout = QHBoxLayout(self.controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(6)
        self.login_button = QPushButton(tr("Sign in / Re-sign in"), self.controls)
        self.device_button = QPushButton(tr("Sign in with device code"), self.controls)
        self.cancel_button = QPushButton(tr("Cancel sign-in"), self.controls)
        self.refresh_button = QPushButton(tr("Refresh account status"), self.controls)
        for button in (
            self.login_button,
            self.device_button,
            self.cancel_button,
            self.refresh_button,
        ):
            controls_layout.addWidget(button)
        layout.addWidget(self.controls)


class AccountAuthDialog(QDialog):
    """Reusable nonmodal V2 account details surface."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("v2AccountAuthDialog")
        self.setWindowTitle(tr("Codex account"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setModal(False)
        self.setMinimumSize(360, 170)
        self.resize(560, 190)

        layout = QVBoxLayout(self)
        self.panel = AccountAuthPanel(self)
        layout.addWidget(self.panel)
        self.close_button = QPushButton(tr("Close"), self)
        self.close_button.setObjectName("accountAuthClose")
        self.close_button.clicked.connect(self.close)
        layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignRight)
