from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from PySide6.QtWidgets import QMenu

UIVersion = Literal["v1", "v2"]
DEFAULT_UI_VERSION: UIVersion = "v2"
UI_VERSION_SETTINGS_KEY = "console/ui_version"
_UI_VERSIONS = frozenset({"v1", "v2"})


class SettingsPort(Protocol):
    def value(self, key: str, default: object = ...) -> object: ...

    def setValue(self, key: str, value: object) -> None: ...

    def remove(self, key: str) -> None: ...

    def sync(self) -> None: ...

    def status(self) -> object: ...


def normalize_ui_version(value: object) -> UIVersion:
    if value == "v2":
        return "v2"
    return "v1"


def read_saved_ui_version(settings: SettingsPort) -> UIVersion:
    saved_value = settings.value(UI_VERSION_SETTINGS_KEY, None)
    if saved_value is None:
        return DEFAULT_UI_VERSION
    return normalize_ui_version(saved_value)


def resolve_ui_version(cli_value: str | None, saved_value: object) -> UIVersion:
    if cli_value is not None:
        if cli_value not in _UI_VERSIONS:
            raise ValueError("UI version must be 'v1' or 'v2'")
        return normalize_ui_version(cli_value)
    if saved_value is None:
        return DEFAULT_UI_VERSION
    return normalize_ui_version(saved_value)


def save_ui_version(settings: SettingsPort, version: UIVersion) -> bool:
    if version not in _UI_VERSIONS:
        raise ValueError("UI version must be 'v1' or 'v2'")
    old_value = settings.value(UI_VERSION_SETTINGS_KEY, None)
    try:
        settings.setValue(UI_VERSION_SETTINGS_KEY, version)
        settings.sync()
        status = settings.status()
    except Exception:
        _restore_ui_version(settings, old_value)
        return False
    if status == 0 or getattr(status, "name", None) == "NoError":
        return True
    _restore_ui_version(settings, old_value)
    return False


def _restore_ui_version(settings: SettingsPort, old_value: object) -> None:
    try:
        if old_value is None:
            settings.remove(UI_VERSION_SETTINGS_KEY)
        else:
            settings.setValue(UI_VERSION_SETTINGS_KEY, old_value)
        settings.sync()
    except Exception:
        return


def strip_ui_version_arguments(arguments: Sequence[str]) -> list[str]:
    result: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--ui-version":
            index += 1
            if index < len(arguments) and not arguments[index].startswith("--"):
                index += 1
            continue
        if argument.startswith("--ui-version="):
            index += 1
            continue
        result.append(argument)
        index += 1
    return result


def install_ui_version_menu(
    menu: QMenu,
    settings: SettingsPort,
    *,
    current_version: UIVersion,
    ask_restart: Callable[[], bool],
    request_restart: Callable[[list[str]], None],
    show_save_error: Callable[[], None],
) -> QMenu:
    from PySide6.QtGui import QActionGroup

    from ..i18n import tr

    version_menu = menu.addMenu(tr("Screen version"))
    group = QActionGroup(version_menu)
    group.setExclusive(True)
    actions: dict[UIVersion, Any] = {}
    choices: tuple[tuple[UIVersion, str], ...] = (
        ("v1", tr("V1")),
        ("v2", tr("V2")),
    )
    for version, label in choices:
        action = version_menu.addAction(label)
        action.setData(version)
        action.setCheckable(True)
        group.addAction(action)
        actions[version] = action

    def update_actions() -> UIVersion:
        saved_version = read_saved_ui_version(settings)
        for version, action in actions.items():
            states: list[str] = []
            if version == current_version:
                states.append(tr("Current"))
            if version == saved_version:
                states.append(tr("Next startup"))
            suffix = tr("Current and next startup") if len(states) == 2 else " · ".join(states)
            action.setText(f"{tr('V1' if version == 'v1' else 'V2')} ({suffix})")
            action.setChecked(version == saved_version)
        return saved_version

    def choose_version(checked: bool, version: UIVersion) -> None:
        if not checked:
            return
        previous_version = read_saved_ui_version(settings)
        if version == previous_version:
            update_actions()
            if current_version != version and ask_restart():
                request_restart(strip_ui_version_arguments(sys.argv[1:]))
            return
        if not save_ui_version(settings, version):
            update_actions()
            show_save_error()
            return
        update_actions()
        if ask_restart():
            request_restart(strip_ui_version_arguments(sys.argv[1:]))

    for version, action in actions.items():
        action.triggered.connect(
            lambda checked=False, selected=version: choose_version(checked, selected)
        )
    update_actions()
    return version_menu
