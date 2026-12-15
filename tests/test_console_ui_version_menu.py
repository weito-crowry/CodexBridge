from __future__ import annotations

import sys

import pytest
from PySide6.QtWidgets import QApplication, QMenu

from codex_bridge.console.common import ui_version


class FakeSettings:
    def __init__(self, version: object = "v1", *, status: int = 0) -> None:
        self.values = {}
        if version is not None:
            self.values["console/ui_version"] = version
        self._status = status
        self.sync_calls = 0

    def value(self, key: str, default=None):
        return self.values.get(key, default)

    def setValue(self, key: str, value: object) -> None:
        self.values[key] = value

    def remove(self, key: str) -> None:
        self.values.pop(key, None)

    def sync(self) -> None:
        self.sync_calls += 1

    def status(self) -> int:
        return self._status


def _application() -> QApplication:
    application = QApplication.instance()
    return application if isinstance(application, QApplication) else QApplication([])


def _actions(menu: QMenu):
    return {action.data(): action for action in menu.actions() if action.isCheckable()}


def test_screen_version_menu_reports_running_and_next_start_and_keeps_cancelled_choice() -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)

    settings = FakeSettings("v1")
    root = QMenu()
    restart_prompts: list[str] = []
    restart_requests: list[list[str]] = []
    version_menu = install_menu(
        root,
        settings,
        current_version="v2",
        ask_restart=lambda: restart_prompts.append("asked") or False,
        request_restart=restart_requests.append,
        show_save_error=lambda: None,
    )

    actions = _actions(version_menu)
    assert "current" in actions["v2"].text().lower()
    assert "next" in actions["v1"].text().lower()
    assert actions["v1"].isChecked()

    actions["v2"].trigger()

    updated = _actions(version_menu)
    assert settings.value("console/ui_version") == "v2"
    assert "current" in updated["v2"].text().lower()
    assert "next" in updated["v2"].text().lower()
    assert updated["v2"].isChecked()
    assert restart_prompts == ["asked"]
    assert restart_requests == []


def test_screen_version_menu_uses_v2_as_unset_next_start_default() -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)

    settings = FakeSettings(None)
    root = QMenu()
    version_menu = install_menu(
        root,
        settings,
        current_version="v1",
        ask_restart=lambda: False,
        request_restart=lambda _arguments: None,
        show_save_error=lambda: None,
    )

    actions = _actions(version_menu)
    assert "current" in actions["v1"].text().lower()
    assert "next" in actions["v2"].text().lower()
    assert actions["v2"].isChecked()
    assert settings.values == {}
    assert settings.sync_calls == 0


def test_screen_version_menu_save_failure_keeps_saved_choice_and_does_not_restart() -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)

    settings = FakeSettings("v1", status=1)
    errors: list[str] = []
    prompts: list[str] = []
    restarts: list[list[str]] = []
    root = QMenu()
    version_menu = install_menu(
        root,
        settings,
        current_version="v2",
        ask_restart=lambda: prompts.append("asked") or True,
        request_restart=restarts.append,
        show_save_error=lambda: errors.append("save failed"),
    )

    _actions(version_menu)["v2"].trigger()

    assert settings.value("console/ui_version") == "v1"
    assert _actions(version_menu)["v1"].isChecked()
    assert errors == ["save failed"]
    assert prompts == []
    assert restarts == []


def test_explicit_version_restart_strips_only_old_ui_version_arguments(monkeypatch) -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)
    original = ["console.exe", "--allowed-root", "D:/repo", "--ui-version", "v1", "--ui-port=8123"]
    monkeypatch.setattr(sys, "argv", original)
    settings = FakeSettings("v1")
    restarts: list[list[str]] = []
    root = QMenu()
    version_menu = install_menu(
        root,
        settings,
        current_version="v2",
        ask_restart=lambda: True,
        request_restart=restarts.append,
        show_save_error=lambda: None,
    )

    _actions(version_menu)["v2"].trigger()

    assert restarts == [["--allowed-root", "D:/repo", "--ui-port=8123"]]
    assert original == [
        "console.exe",
        "--allowed-root",
        "D:/repo",
        "--ui-version",
        "v1",
        "--ui-port=8123",
    ]


def test_explicit_version_restart_strips_equals_form_and_preserves_other_values(
    monkeypatch,
) -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)
    monkeypatch.setattr(
        sys,
        "argv",
        ["console.exe", "--ui-version=v1", "--allowed-root", "--ui-version", "v2"],
    )
    restarts: list[list[str]] = []
    root = QMenu()
    version_menu = install_menu(
        root,
        FakeSettings("v1"),
        current_version="v2",
        ask_restart=lambda: True,
        request_restart=restarts.append,
        show_save_error=lambda: None,
    )

    _actions(version_menu)["v2"].trigger()

    assert restarts == [["--allowed-root"]]


@pytest.mark.parametrize(
    ("current_version", "saved_version", "argv"),
    (
        ("v2", "v1", ["console.exe", "--ui-version", "v2", "--ui-port", "8123"]),
        ("v1", "v2", ["console.exe", "--ui-version=v1", "--ui-port", "8123"]),
    ),
)
def test_selected_saved_version_restarts_when_cli_override_runs_the_other_version(
    current_version, saved_version, argv, monkeypatch
) -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)
    monkeypatch.setattr(sys, "argv", argv)
    settings = FakeSettings(saved_version)
    prompts: list[str] = []
    restarts: list[list[str]] = []
    root = QMenu()
    version_menu = install_menu(
        root,
        settings,
        current_version=current_version,
        ask_restart=lambda: prompts.append("asked") or True,
        request_restart=restarts.append,
        show_save_error=lambda: None,
    )
    actions = _actions(version_menu)
    assert actions[saved_version].isChecked()

    actions[saved_version].trigger()

    assert prompts == ["asked"]
    assert restarts == [["--ui-port", "8123"]]
    assert settings.sync_calls == 0


def test_saved_version_can_be_reselected_after_cancelled_restart(monkeypatch) -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)
    monkeypatch.setattr(sys, "argv", ["console.exe", "--ui-version", "v1"])
    settings = FakeSettings("v1")
    answers = iter((False, True))
    prompts: list[str] = []
    restarts: list[list[str]] = []
    root = QMenu()
    version_menu = install_menu(
        root,
        settings,
        current_version="v1",
        ask_restart=lambda: prompts.append("asked") or next(answers),
        request_restart=restarts.append,
        show_save_error=lambda: None,
    )
    actions = _actions(version_menu)

    actions["v2"].trigger()
    actions["v2"].trigger()

    assert settings.value("console/ui_version") == "v2"
    assert settings.sync_calls == 1
    assert prompts == ["asked", "asked"]
    assert restarts == [[]]


def test_selecting_the_current_saved_version_is_a_noop() -> None:
    _application()
    install_menu = getattr(ui_version, "install_ui_version_menu", None)
    assert callable(install_menu)
    settings = FakeSettings("v1")
    prompts: list[str] = []
    restarts: list[list[str]] = []
    root = QMenu()
    version_menu = install_menu(
        root,
        settings,
        current_version="v1",
        ask_restart=lambda: prompts.append("asked") or True,
        request_restart=restarts.append,
        show_save_error=lambda: None,
    )

    _actions(version_menu)["v1"].trigger()

    assert settings.sync_calls == 0
    assert prompts == []
    assert restarts == []
