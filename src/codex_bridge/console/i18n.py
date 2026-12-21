"""Console-owned UI translation. Language changes apply on the next startup.

Only explicit tr() calls are translated. Never pass user/model text or raw output
as a template. Named arguments are interpolated after catalog lookup.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Protocol

from PySide6.QtCore import QCoreApplication, QLibraryInfo, QLocale, QObject, QSettings, QTranslator
from shiboken6 import isValid

_CATALOG_PATH = Path(__file__).with_name("locales") / "ja-JP.json"
_CATALOG: dict[str, str] = json.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
_LOGGER = logging.getLogger(__name__)
_LANGUAGE = "en"
_QT_TRANSLATOR: QTranslator | None = None
_LANGUAGE_OBSERVER: LanguageObserver | None = None

LanguageValue = Literal["system", "ja-JP", "en", "missing", "invalid"]


class LanguageObserver(Protocol):
    def console_language_startup(
        self,
        *,
        stored_language: str,
        resolved_language: str,
        settings_organization: str,
        settings_application: str,
        settings_format: str,
        settings_scope: str,
        ui_version: str,
        build_version: str,
    ) -> None: ...

    def console_language_save(
        self,
        *,
        previous_language: str,
        requested_language: str,
        save_result: str,
        readback_language: str,
        settings_status: str,
        rollback_result: str,
        caller: str,
    ) -> None: ...


@contextmanager
def use_language_observer(observer: LanguageObserver | None) -> Iterator[None]:
    global _LANGUAGE_OBSERVER
    previous = _LANGUAGE_OBSERVER
    _LANGUAGE_OBSERVER = observer
    try:
        yield
    finally:
        _LANGUAGE_OBSERVER = previous


def record_language_startup(settings: Any, resolved_language: str, ui_version: str) -> None:
    observer = _LANGUAGE_OBSERVER
    if observer is None:
        return
    try:
        from .. import __version__

        resolved = resolved_language if resolved_language in ("ja-JP", "en") else "en"
        observer.console_language_startup(
            stored_language=_language_value(_read_language_value(settings)),
            resolved_language=resolved,
            settings_organization=_settings_label(settings, "organizationName", {"CodexBridge"}),
            settings_application=_settings_label(settings, "applicationName", {"Console"}),
            settings_format=_settings_label(
                settings, "format", {"NativeFormat", "IniFormat"}, unknown="Unknown"
            ),
            settings_scope=_settings_label(
                settings, "scope", {"UserScope", "SystemScope"}, unknown="Unknown"
            ),
            ui_version=ui_version if ui_version in ("v1", "v2") else "unknown",
            build_version=__version__,
        )
    except Exception:
        return


def _read_language_value(settings: Any) -> object:
    try:
        return settings.value("language", None)
    except Exception:
        return object()


def _language_value(value: object) -> LanguageValue:
    if value is None:
        return "missing"
    if value in ("system", "ja-JP", "en"):
        return value
    return "invalid"


def _settings_label(
    settings: Any,
    method_name: str,
    allowed: set[str],
    *,
    unknown: str = "unknown",
) -> str:
    try:
        raw_value = getattr(settings, method_name)()
    except Exception:
        return unknown
    value = getattr(raw_value, "name", raw_value)
    if isinstance(value, str) and value in allowed:
        return value
    return "other" if "other" in allowed and isinstance(value, str) else unknown


def _settings_status_label(status: object) -> str:
    name = getattr(status, "name", None)
    return name if name in {"NoError", "AccessError", "FormatError"} else "Unknown"


def _emit_language_save(
    *,
    previous: object,
    requested: object,
    result: str,
    readback: object,
    status: str,
    rollback_result: str,
    caller: str,
) -> None:
    observer = _LANGUAGE_OBSERVER
    if observer is None:
        return
    try:
        observer.console_language_save(
            previous_language=_language_value(previous),
            requested_language=_language_value(requested),
            save_result=result,
            readback_language=(
                "unavailable" if readback is _UNAVAILABLE else _language_value(readback)
            ),
            settings_status=status,
            rollback_result=rollback_result,
            caller=caller if caller in ("language_menu", "direct") else "direct",
        )
    except Exception:
        return


_UNAVAILABLE = object()


def _readback_after_restore(settings: QSettings) -> object:
    try:
        return settings.value("language", None)
    except Exception:
        return _UNAVAILABLE


def resolve_language(setting: object, system_locale: str) -> str:
    if setting == "system":
        return "ja-JP" if system_locale.replace("_", "-").lower().split("-")[0] == "ja" else "en"
    return setting if setting in ("ja-JP", "en") else "en"


def language() -> str:
    return _LANGUAGE


def tr(template: str, **arguments: Any) -> str:
    translated = _CATALOG.get(template, template) if _LANGUAGE == "ja-JP" else template
    return translated.format(**arguments) if arguments else translated


class _StandardButtonTranslator(QTranslator):
    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._qt_base = QTranslator(self)
        translations = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
        self._qt_base.load(str(Path(translations) / "qtbase_ja.qm"))

    def translate(
        self, context: str, sourceText: str, disambiguation: str | None = None, n: int = -1
    ) -> str:
        # Qt-owned standard button/menu labels only; custom data is never translated.
        if (
            context
            in {
                "QPlatformTheme",
                "QDialogButtonBox",
                "QMessageBox",
                "QFileDialog",
                "QLineEdit",
                "QWidgetTextControl",
            }
            and _LANGUAGE == "ja-JP"
        ):
            if sourceText in _CATALOG:
                return _CATALOG[sourceText]
        if _LANGUAGE == "ja-JP":
            translated = self._qt_base.translate(context, sourceText, disambiguation, n)
            if translated:
                return translated
        return sourceText

    def isEmpty(self) -> bool:
        return False


def initialize_language(
    settings: QSettings | None = None, *, system_locale: str | None = None
) -> str:
    global _LANGUAGE, _QT_TRANSLATOR
    store = settings if settings is not None else QSettings("CodexBridge", "Console")
    _LANGUAGE = resolve_language(
        store.value("language", "system"), system_locale or QLocale.system().name()
    )
    QLocale.setDefault(QLocale("ja_JP" if _LANGUAGE == "ja-JP" else "en_US"))
    application = QCoreApplication.instance()
    if application is not None and (_QT_TRANSLATOR is None or not isValid(_QT_TRANSLATOR)):
        _QT_TRANSLATOR = _StandardButtonTranslator(application)
        application.installTranslator(_QT_TRANSLATOR)
    return _LANGUAGE


def save_language(
    settings: QSettings,
    selected: str,
    *,
    caller: Literal["language_menu", "direct"] = "direct",
) -> bool:
    old_value = settings.value("language", None)
    requested_value = selected
    selected_value = selected if selected in ("system", "ja-JP", "en") else "en"
    try:
        settings.setValue("language", selected_value)
        settings.sync()
        status = settings.status()
        saved_value = settings.value("language", None)
    except Exception:
        rollback_restored = _restore_language(settings, old_value)
        _emit_language_save(
            previous=old_value,
            requested=requested_value,
            result="exception",
            readback=_readback_after_restore(settings),
            status="Unknown",
            rollback_result="readback_matches" if rollback_restored else "readback_mismatch",
            caller=caller,
        )
        _LOGGER.error("Failed to save Console language selection.")
        return False
    settings_status = _settings_status_label(status)
    if status == QSettings.Status.NoError and saved_value == selected_value:
        _emit_language_save(
            previous=old_value,
            requested=requested_value,
            result="saved",
            readback=saved_value,
            status=settings_status,
            rollback_result="not_needed",
            caller=caller,
        )
        return True
    rollback_restored = _restore_language(settings, old_value)
    save_result = "settings_error" if status != QSettings.Status.NoError else "readback_mismatch"
    _emit_language_save(
        previous=old_value,
        requested=requested_value,
        result=save_result,
        readback=saved_value,
        status=settings_status,
        rollback_result="readback_matches" if rollback_restored else "readback_mismatch",
        caller=caller,
    )
    if status == QSettings.Status.NoError:
        _LOGGER.error("Failed to save Console language selection: QSettings readback mismatch.")
    else:
        _LOGGER.error("Failed to save Console language selection: QSettings status %s", status)
    return False


def _restore_language(settings: QSettings, old_value: object) -> bool:
    try:
        if old_value is None:
            settings.remove("language")
        else:
            settings.setValue("language", old_value)
        settings.sync()
        return settings.value("language", None) == old_value
    except Exception:
        return False


def install_language_menu(menu: Any, settings: QSettings) -> None:
    from PySide6.QtGui import QActionGroup

    language_menu = menu.addMenu(tr("Language (restart required)"))
    group = QActionGroup(language_menu)
    group.setExclusive(True)
    stored = settings.value("language", "system")
    selected = stored if stored in ("system", "ja-JP", "en") else "en"
    for key, label in (("system", tr("Follow system")), ("ja-JP", "日本語"), ("en", "English")):
        action = language_menu.addAction(label)
        action.setData(key)
        action.setCheckable(True)
        action.setChecked(key == selected)
        group.addAction(action)

        def save_selection(checked: bool = False, value: str = key) -> None:
            if not checked:
                return
            previous = settings.value("language", "system")
            if save_language(settings, value, caller="language_menu"):
                return
            previous = previous if previous in ("system", "ja-JP", "en") else "en"
            for candidate in group.actions():
                candidate.setChecked(candidate.data() == previous)

        action.triggered.connect(save_selection)
