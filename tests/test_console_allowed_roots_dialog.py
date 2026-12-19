from __future__ import annotations

from PySide6.QtWidgets import QApplication, QWidget

from codex_bridge.console.allowed_roots_dialog import AllowedRootsDialog


def _application() -> QApplication:
    application = QApplication.instance()
    return application if application is not None else QApplication([])


def test_allowed_roots_dialog_shows_provenance_and_sends_explicit_add_modes() -> None:
    _application()
    requested: list[tuple[str, str]] = []
    refreshed: list[bool] = []
    parent = QWidget()
    dialog = AllowedRootsDialog(
        parent,
        request_refresh=lambda: refreshed.append(True),
        request_add=lambda path, persistence: requested.append((path, persistence)),
    )

    assert dialog.set_roots(
        {
            "roots": [
                {"path": "C:/work", "source": "managed_toml"},
                {"path": "D:/scratch", "source": "temporary"},
            ],
            "persistent_add_available": True,
        }
    )
    assert dialog.roots_list.count() == 2
    assert "Managed TOML" in dialog.roots_list.item(0).text()
    assert "Temporary" in dialog.roots_list.item(1).text()

    dialog.path_edit.setText("D:/new-work")
    dialog.temporary_button.click()
    dialog.permanent_button.click()
    dialog.refresh_button.click()

    assert requested == [
        ("D:/new-work", "temporary"),
        ("D:/new-work", "permanent"),
    ]
    assert refreshed == [True]

    dialog.set_loading(True)
    assert not dialog.temporary_button.isEnabled()
    dialog.set_loading(False)
    dialog.set_error("save failed")
    assert not dialog.error_label.isHidden()
    dialog.clear_error()
    assert dialog.error_label.isHidden()
