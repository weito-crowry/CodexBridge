from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .i18n import tr


class AllowedRootsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        *,
        request_refresh: Callable[[], None],
        request_add: Callable[[str, str], None],
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Allowed folders"))
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(tr("Allowed folders used by the running Bridge"), self))
        self.roots_list = QListWidget(self)
        self.roots_list.setObjectName("allowedRootsList")
        self.roots_list.itemClicked.connect(self._select_root)
        layout.addWidget(self.roots_list)

        self.status_label = QLabel(self)
        self.status_label.setObjectName("allowedRootsStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit(self)
        self.path_edit.setObjectName("allowedRootPath")
        self.path_edit.setPlaceholderText(tr("Choose an existing folder"))
        path_row.addWidget(self.path_edit, 1)
        self.browse_button = QPushButton(tr("Browse…"), self)
        self.browse_button.clicked.connect(self._browse)
        path_row.addWidget(self.browse_button)
        layout.addLayout(path_row)

        self.error_label = QLabel(self)
        self.error_label.setObjectName("allowedRootsError")
        self.error_label.setProperty("status", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        actions = QHBoxLayout()
        self.refresh_button = QPushButton(tr("Refresh"), self)
        self.refresh_button.clicked.connect(request_refresh)
        actions.addWidget(self.refresh_button)
        actions.addStretch(1)
        self.temporary_button = QPushButton(tr("Add temporarily"), self)
        self.temporary_button.clicked.connect(
            lambda: request_add(self.path_edit.text(), "temporary")
        )
        actions.addWidget(self.temporary_button)
        self.permanent_button = QPushButton(tr("Add permanently"), self)
        self.permanent_button.clicked.connect(
            lambda: request_add(self.path_edit.text(), "permanent")
        )
        actions.addWidget(self.permanent_button)
        close_button = QPushButton(tr("Close"), self)
        close_button.clicked.connect(self.close)
        actions.addWidget(close_button)
        layout.addLayout(actions)

    def set_roots(self, payload: Mapping[str, Any]) -> bool:
        roots = payload.get("roots")
        if not isinstance(roots, list):
            self.set_error(tr("The Bridge returned an invalid allowed-folder list."))
            return False
        self.roots_list.clear()
        for entry in roots:
            if not isinstance(entry, Mapping):
                continue
            path = entry.get("path")
            source = entry.get("source")
            if not isinstance(path, str) or not isinstance(source, str):
                continue
            item = QListWidgetItem(f"{path}  ·  {self._source_label(source)}")
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.roots_list.addItem(item)
        persistent = payload.get("persistent_add_available") is True
        self.status_label.setText(
            tr("Permanent additions update the managed TOML.")
            if persistent
            else tr(
                "Permanent addition is unavailable for this Bridge configuration. "
                "Temporary addition is available."
            )
        )
        self.clear_error()
        return True

    def set_loading(self, loading: bool) -> None:
        self.refresh_button.setEnabled(not loading)
        self.temporary_button.setEnabled(not loading)
        self.permanent_button.setEnabled(not loading)
        self.browse_button.setEnabled(not loading)
        self.path_edit.setEnabled(not loading)

    def set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.show()

    def clear_error(self) -> None:
        self.error_label.clear()
        self.error_label.hide()

    def _select_root(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(path, str):
            self.path_edit.setText(path)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self,
            tr("Choose an allowed folder"),
            self.path_edit.text(),
        )
        if path:
            self.path_edit.setText(path)

    @staticmethod
    def _source_label(source: str) -> str:
        return {
            "cli": tr("Command line"),
            "environment": tr("Environment"),
            "managed_toml": tr("Managed TOML"),
            "configuration": tr("Configuration"),
            "temporary": tr("Temporary"),
        }.get(source, source)
