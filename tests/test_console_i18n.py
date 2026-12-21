import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtCore import QSettings


def test_console_baseline_qsettings_uses_the_autouse_tmp_ini_store(tmp_path: Path) -> None:
    from tests.conftest import _isolated_console_settings

    settings = _isolated_console_settings()

    assert settings.format() == QSettings.Format.IniFormat
    assert Path(settings.fileName()).resolve().is_relative_to((tmp_path / "qsettings").resolve())


def test_language_resolution_and_invalid_fallback():
    from codex_bridge.console.i18n import resolve_language

    assert resolve_language("system", "ja_JP") == "ja-JP"
    assert resolve_language("system", "ja") == "ja-JP"
    assert resolve_language("system", "fr_FR") == "en"
    assert resolve_language("ja-JP", "en_US") == "ja-JP"
    assert resolve_language("en", "ja_JP") == "en"
    for invalid in ("fr", "", None, 9):
        assert resolve_language(invalid, "ja_JP") == "en"


def test_language_persistence_is_restart_only(tmp_path: Path):
    from codex_bridge.console.i18n import initialize_language, language, save_language, tr

    settings = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    initialize_language(settings, system_locale="ja_JP")
    assert language() == "ja-JP"
    assert not settings.contains("language")
    assert tr("Settings") == "設定"
    assert save_language(settings, "en")
    assert language() == "ja-JP"
    restored = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    initialize_language(restored, system_locale="ja_JP")
    assert language() == "en"
    assert tr("Settings") == "Settings"


def test_first_start_keeps_system_selected_until_the_user_saves_a_choice(tmp_path: Path):
    from PySide6.QtWidgets import QMenu

    from codex_bridge.console.i18n import initialize_language, install_language_menu, language
    from tests.console_main_window_test_support import _application

    _application()
    settings = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    initialize_language(settings, system_locale="ja_JP")
    menu = QMenu()
    install_language_menu(menu, settings)
    language_menu = menu.actions()[0].menu()

    assert language_menu is not None
    assert language() == "ja-JP"
    assert not settings.contains("language")
    system_action = next(action for action in language_menu.actions() if action.data() == "system")
    assert system_action.isChecked()


def test_windows_bundle_layout_resolves_the_japanese_catalog(tmp_path: Path):
    import importlib.util
    import shutil

    from codex_bridge.console import i18n

    bundled_console = tmp_path / "_MEI-test" / "codex_bridge" / "console"
    bundled_locales = bundled_console / "locales"
    bundled_locales.mkdir(parents=True)
    shutil.copy2(i18n.__file__, bundled_console / "i18n.py")
    shutil.copy2(i18n._CATALOG_PATH, bundled_locales / "ja-JP.json")
    spec = importlib.util.spec_from_file_location(
        "packaged_console_i18n", bundled_console / "i18n.py"
    )
    assert spec is not None and spec.loader is not None
    packaged_i18n = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packaged_i18n)

    assert packaged_i18n._CATALOG_PATH == bundled_locales / "ja-JP.json"
    assert packaged_i18n._CATALOG["Settings"] == "設定"


@pytest.mark.parametrize(
    ("selected", "expected_language", "expected_label", "expected_locale"),
    [("ja-JP", "ja-JP", "設定", "ja_JP"), ("en", "en", "Settings", "en_US")],
)
def test_saved_language_is_loaded_before_console_view_in_fresh_processes(
    tmp_path: Path,
    selected: str,
    expected_language: str,
    expected_label: str,
    expected_locale: str,
):
    settings_path = tmp_path / "console.ini"
    settings = QSettings(str(settings_path), QSettings.Format.IniFormat)

    from codex_bridge.console.i18n import save_language

    assert save_language(settings, selected)
    source = r"""
import json
import sys
from PySide6.QtCore import QSettings, QLocale
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication
from codex_bridge.console.common.application import ConsoleApplication
from codex_bridge.console.config import ConsoleConfig
from codex_bridge.console.i18n import language, tr

settings = QSettings(sys.argv[1], QSettings.Format.IniFormat)
observed = {}

class Runtime:
    def __init__(self, _config, _client, *, parent):
        observed["runtime_language"] = language()

class Window:
    def __init__(self, _config, *, runtime_controller, **_kwargs):
        self._runtime_controller = runtime_controller
        observed["view_language"] = language()
        observed["first_label"] = tr("Settings")

    def show(self):
        return None

ConsoleApplication(
    ConsoleConfig.from_sources(),
    application_factory=QApplication,
    main_window_factory=Window,
    api_client_factory=lambda _url, _parent: object(),
    icon_factory=QIcon,
    runtime_controller_factory=Runtime,
    appearance_settings=settings,
)
observed["qt_locale"] = QLocale().name()
observed["stored_language"] = settings.value("language", "system")
print(json.dumps(observed, ensure_ascii=False))
"""
    environment = dict(os.environ)
    environment["QT_QPA_PLATFORM"] = "offscreen"
    source_root = str(Path(__file__).parents[1] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source_root, environment.get("PYTHONPATH", "")) if part
    )
    for _restart in range(2):
        result = subprocess.run(
            [sys.executable, "-c", source, str(settings_path)],
            check=True,
            capture_output=True,
            text=True,
            cwd=Path(__file__).parents[1],
            env=environment,
        )
        observed = json.loads(result.stdout.splitlines()[-1])
        assert observed == {
            "runtime_language": expected_language,
            "view_language": expected_language,
            "first_label": expected_label,
            "qt_locale": expected_locale,
            "stored_language": selected,
        }


@pytest.mark.skipif(
    sys.platform != "win32", reason="NativeFormat registry coverage is Windows-only"
)
def test_native_format_language_action_persists_to_a_fresh_process(tmp_path: Path) -> None:
    organization = "CodexBridgeDiagnosticsTests"
    application = f"Language-{uuid4().hex}"
    selection_source = r"""
import json, os, sys
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMenu
from codex_bridge.console.i18n import install_language_menu
organization, application = sys.argv[1:3]
app = QApplication(["isolated-native-language-selection"])
settings = QSettings(
    QSettings.Format.NativeFormat,
    QSettings.Scope.UserScope,
    organization,
    application,
)
menu = QMenu()
install_language_menu(menu, settings)
language_menu = menu.actions()[0].menu()
action = next(item for item in language_menu.actions() if item.data() == "ja-JP")
action.trigger()
settings.sync()
print(
    json.dumps(
        {
            "pid": os.getpid(),
            "selected": settings.value("language"),
            "checked": action.isChecked(),
            "status": settings.status().name,
        }
    )
)
"""
    readback_source = r"""
import json, os, sys
from PySide6.QtCore import QLocale, QSettings
from PySide6.QtWidgets import QApplication
from codex_bridge.console.i18n import initialize_language, language, tr
organization, application = sys.argv[1:3]
app = QApplication(["isolated-native-language-restart"])
settings = QSettings(
    QSettings.Format.NativeFormat,
    QSettings.Scope.UserScope,
    organization,
    application,
)
value = settings.value("language", "system")
resolved = initialize_language(settings, system_locale="en_US")
print(
    json.dumps(
        {
            "pid": os.getpid(),
            "stored": value,
            "resolved": resolved,
            "language": language(),
            "locale": QLocale().name(),
            "label": tr("Settings"),
            "status": settings.status().name,
        }
    )
)
"""
    environment = dict(os.environ)
    environment["QT_QPA_PLATFORM"] = "offscreen"
    source_root = str(Path(__file__).parents[1] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source_root, environment.get("PYTHONPATH", "")) if part
    )
    cwd = Path(__file__).parents[1]
    settings = QSettings(
        QSettings.Format.NativeFormat,
        QSettings.Scope.UserScope,
        organization,
        application,
    )
    try:
        selection = subprocess.run(
            [sys.executable, "-c", selection_source, organization, application],
            check=True,
            capture_output=True,
            text=True,
            cwd=cwd,
            env=environment,
        )
        readback = subprocess.run(
            [sys.executable, "-c", readback_source, organization, application],
            check=True,
            capture_output=True,
            text=True,
            cwd=cwd,
            env=environment,
        )
        selected = json.loads(selection.stdout)
        restored = json.loads(readback.stdout)
        assert selected["selected"] == "ja-JP"
        assert selected["checked"] is True
        assert selected["status"] == "NoError"
        assert restored["stored"] == "ja-JP"
        assert restored["resolved"] == "ja-JP"
        assert restored["language"] == "ja-JP"
        assert restored["locale"] == "ja_JP"
        assert restored["label"] == "設定"
        assert restored["status"] == "NoError"
        assert selected["pid"] != restored["pid"]
    finally:
        settings.remove("")
        settings.sync()
    assert settings.status() == QSettings.Status.NoError


def test_language_save_diagnostics_record_success_and_failed_readback(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QMenu

    from codex_bridge.console.i18n import (
        install_language_menu,
        save_language,
        use_language_observer,
    )
    from codex_bridge.observability import ObservabilityLogger
    from tests.console_main_window_test_support import _application

    log_path = tmp_path / "console-observability.jsonl"
    observer = ObservabilityLogger(log_path)
    settings = QSettings(str(tmp_path / "language-diagnostics.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "en")

    class NonPersistingSettings:
        def __init__(self) -> None:
            self.values: dict[str, object] = {"language": "en"}

        def value(self, key: str, default: object = None) -> object:
            return self.values.get(key, default)

        def setValue(self, _key: str, _value: object) -> None:
            return None

        def remove(self, key: str) -> None:
            self.values.pop(key, None)

        def sync(self) -> None:
            return None

        def status(self) -> QSettings.Status:
            return QSettings.Status.NoError

    with use_language_observer(observer):
        _application()
        menu = QMenu()
        install_language_menu(menu, settings)
        language_menu = menu.actions()[0].menu()
        japanese = next(action for action in language_menu.actions() if action.data() == "ja-JP")
        japanese.trigger()
        assert settings.value("language") == "ja-JP"
        assert not save_language(NonPersistingSettings(), "ja-JP")

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [record["event"] for record in records] == [
        "console.language.save",
        "console.language.save",
    ]
    assert records[0]["previous_language"] == "en"
    assert records[0]["requested_language"] == "ja-JP"
    assert records[0]["save_result"] == "saved"
    assert records[0]["readback_language"] == "ja-JP"
    assert records[0]["settings_status"] == "NoError"
    assert records[0]["rollback_result"] == "not_needed"
    assert records[0]["caller"] == "language_menu"
    assert records[1]["previous_language"] == "en"
    assert records[1]["requested_language"] == "ja-JP"
    assert records[1]["save_result"] == "readback_mismatch"
    assert records[1]["readback_language"] == "en"
    assert records[1]["rollback_result"] == "readback_matches"
    assert records[1]["caller"] == "direct"
    assert records[1]["pid"] == os.getpid()


def test_language_save_failure_restores_the_stored_choice_and_menu(caplog):
    from PySide6.QtWidgets import QMenu

    from codex_bridge.console.i18n import initialize_language, install_language_menu
    from tests.console_main_window_test_support import _application

    class FailedSettings:
        def __init__(self) -> None:
            self.values: dict[str, object] = {"language": "ja-JP"}

        def value(self, key: str, default: object = None) -> object:
            return self.values.get(key, default)

        def setValue(self, key: str, value: object) -> None:
            self.values[key] = value

        def remove(self, key: str) -> None:
            self.values.pop(key, None)

        def sync(self) -> None:
            return None

        def status(self) -> QSettings.Status:
            return QSettings.Status.AccessError

    _application()
    settings = FailedSettings()
    initialize_language(settings, system_locale="en_US")
    menu = QMenu()
    install_language_menu(menu, settings)
    language_menu = menu.actions()[0].menu()
    assert language_menu is not None

    english = next(action for action in language_menu.actions() if action.data() == "en")
    english.trigger()

    japanese = next(action for action in language_menu.actions() if action.data() == "ja-JP")
    assert settings.value("language") == "ja-JP"
    assert japanese.isChecked()
    assert not english.isChecked()
    assert "Failed to save Console language selection" in caplog.text


def test_language_save_rejects_a_success_status_without_a_matching_readback(caplog):
    from codex_bridge.console.i18n import save_language

    class NonPersistingSettings:
        def __init__(self) -> None:
            self.values: dict[str, object] = {"language": "en"}

        def value(self, key: str, default: object = None) -> object:
            return self.values.get(key, default)

        def setValue(self, _key: str, _value: object) -> None:
            return None

        def remove(self, key: str) -> None:
            self.values.pop(key, None)

        def sync(self) -> None:
            return None

        def status(self) -> QSettings.Status:
            return QSettings.Status.NoError

    settings = NonPersistingSettings()

    assert not save_language(settings, "ja-JP")
    assert settings.value("language") == "en"
    assert "QSettings readback mismatch" in caplog.text


def test_translation_interpolates_data_after_lookup(tmp_path: Path):
    from codex_bridge.console.i18n import initialize_language, tr

    settings = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "ja-JP")
    initialize_language(settings)
    data = "Settings {p0} 日本語 C:/User/Send"
    assert tr("Thread ID: {p0}", p0=data) == "スレッドID: " + data
    assert tr("Uncatalogued {value}", value=data) == "Uncatalogued " + data


@pytest.mark.parametrize("selected", ["ja-JP", "en"])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_major_qt_surfaces_and_raw_data(tmp_path: Path, selected: str, theme: str):
    from PySide6.QtWidgets import QApplication, QMessageBox

    from codex_bridge.console.i18n import tr
    from codex_bridge.console.main_window import MainWindow
    from codex_bridge.console.notification_controller import NotificationSettingsDialog
    from codex_bridge.console.usage_history_window import UsageHistoryWindow
    from tests.console_main_window_test_support import (
        FakeClient,
        FakeCodexProbe,
        FakeCodexUpdateProbe,
        StableTunnel,
        _application,
        _config,
    )

    _application()
    settings = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", selected)
    settings.setValue("appearance/mode", theme)
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
        appearance_settings=settings,
    )
    history = UsageHistoryWindow(tmp_path / "usage.sqlite3", settings=settings)
    notifications = NotificationSettingsDialog(settings)
    try:
        assert [action.text() for action in window.menuBar().actions()] == (
            ["ファイル", "表示", "設定"] if selected == "ja-JP" else ["File", "View", "Settings"]
        )
        assert window.status_button.text() == ("状態" if selected == "ja-JP" else "Status")
        assert window._settings_actions["Open settings file"].text() == tr("Open settings file")
        assert window.composer_widget.send_button.text() == (
            "送信" if selected == "ja-JP" else "Send"
        )
        assert window.history_pane.messages_mode_button.text() == tr("Messages")
        assert window.thread_pane.refresh_button.text() == tr("Refresh")
        assert history.windowTitle() == tr("Usage History · CodexBridge Console")
        assert notifications.windowTitle() == tr("Notification settings")
        language_menu = next(
            a.menu() for a in window.settings_menu.actions() if a.menu() and "Language" in a.text()
        )
        assert language_menu is not None
        assert "system" in [a.data() for a in language_menu.actions()]
        language_menu.actions()[-1].trigger()
        assert window.status_button.text() == tr("Status")  # no mixed live UI
        assert settings.value("language") == "en"
        raw = "Settings / Send / English / 日本語 / {p0}"
        window.composer_widget.input.setPlainText(raw)
        assert window.composer_widget.input.toPlainText() == raw
        window.history_pane.set_mode("Messages")
        assert window.history_pane.mode == "Messages"
        window.resize(760, 600)
        window.composer_widget.resize(350, 250)
        QApplication.processEvents()
        assert window.composer_widget.minimumWidth() == 0
        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr("Settings"),
            raw,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        assert box.text() == raw
        assert box.button(QMessageBox.StandardButton.Yes).text() == (
            "はい(&Y)" if selected == "ja-JP" else "&Yes"
        )
    finally:
        notifications.close()
        history.close()
        window._exit_finished = True
        window.close()


def test_catalog_placeholders_and_explicit_call_coverage():
    import ast
    import json
    from string import Formatter

    import codex_bridge.console.i18n as i18n

    root = Path(i18n.__file__).parent

    def reject_duplicate_keys(entries):
        result = {}
        for key, value in entries:
            assert key not in result, f"duplicate catalog key: {key}"
            result[key] = value
        return result

    catalog = json.loads(
        (root / "locales" / "ja-JP.json").read_text(encoding="utf-8"),
        object_pairs_hook=reject_duplicate_keys,
    )

    def fields(text):
        return sorted(
            (name, spec, conversion)
            for _, name, spec, conversion in Formatter().parse(text)
            if name is not None
        )

    for source, translation in catalog.items():
        assert fields(source) == fields(translation), source
        assert translation, source
    missing = []
    dynamic = []
    for path in root.rglob("*.py"):
        relative_path = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
            ):
                if isinstance(node.args[0], ast.JoinedStr):
                    dynamic.append((relative_path, node.lineno))
                if isinstance(node.args[0], ast.Constant) and node.args[0].value not in catalog:
                    missing.append((relative_path, node.lineno, node.args[0].value))
    assert dynamic == [], dynamic
    assert missing == [], missing


def test_configuration_error_guidance_preserves_source_name(tmp_path: Path):
    from codex_bridge.console.configuration_error_presentation import format_configuration_error
    from codex_bridge.console.i18n import initialize_language

    settings = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "ja-JP")
    initialize_language(settings)
    assert (
        format_configuration_error("console.port must be an integer between 1 and 65535")
        == "console.portは1～65535の整数にしてください"
    )
    assert format_configuration_error("raw {p0} file Error") == "raw {p0} file Error"
    assert (
        format_configuration_error("allowed roots must be existing directories")
        == "許可フォルダーには存在するフォルダーを指定してください"
    )


def test_ui_sinks_use_explicit_translation_for_static_text():
    import ast
    import re

    import codex_bridge.console.i18n as i18n

    constructors = {"QLabel", "QPushButton", "QCheckBox", "QGroupBox", "QAction"}
    setters = {
        "setText",
        "setWindowTitle",
        "setToolTip",
        "setAccessibleName",
        "setPlaceholderText",
        "addMenu",
        "addAction",
        "addItem",
    }
    brand_names = {"CodexBridge Console", "CodexBridge", "Console"}
    missing = []
    for path in Path(i18n.__file__).parent.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            ui_call = (isinstance(node.func, ast.Name) and node.func.id in constructors) or (
                isinstance(node.func, ast.Attribute) and node.func.attr in setters
            )
            if ui_call and isinstance(node.args[0], ast.Constant):
                value = node.args[0].value
                if (
                    isinstance(value, str)
                    and re.search(r"[A-Za-zぁ-龠]", value)
                    and value not in brand_names
                ):
                    missing.append((path.name, node.lineno, value))
    assert missing == []


@pytest.mark.parametrize(
    "item_type, kind, title",
    [("userMessage", "User", "ユーザー"), ("agentMessage", "Agent", "エージェント")],
)
def test_japanese_thread_history_process_and_notification_data(
    tmp_path: Path, item_type, kind, title
):
    from PySide6.QtCore import Qt

    from codex_bridge.console.i18n import initialize_language, tr
    from codex_bridge.console.notification_controller import NotificationController
    from codex_bridge.console.process_monitor import ProcessMonitorWidget
    from codex_bridge.console.widgets import ThreadListPane, timeline_entries
    from tests.console_main_window_test_support import _application

    _application()
    settings = QSettings(str(tmp_path / "ja.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "ja-JP")
    initialize_language(settings)
    raw = "Settings Send 日本語 {p0}"
    pane = ThreadListPane()
    pane.set_threads(
        [{"id": "raw-id", "name": raw, "cwd": str(tmp_path)}],
        thread_statuses={"raw-id": "in_progress"},
    )
    running = pane.list_widget.topLevelItem(0)
    assert running.text(0) == "現在処理中"
    assert running.child(0).child(0).data(0, Qt.ItemDataRole.UserRole) == "raw-id"
    assert raw in running.child(0).child(0).text(0)
    entries = timeline_entries(
        {"items": [{"turn_id": "t", "item": {"id": "u", "type": item_type, "text": raw}}]}
    )
    assert entries[0].kind == kind
    assert entries[0].title == title
    assert entries[0].body == raw
    monitor = ProcessMonitorWidget(platform_name="linux")
    assert monitor.toggle_button.text() == "プロセス（読み取り専用）"
    assert monitor.process_text.toPlainText() == "Windowsのみ対応"
    messages = []
    controller = NotificationController(
        settings,
        show_message=lambda title, body: messages.append((title, body)),
        is_window_active=lambda: False,
        activate_console=lambda: None,
        play_sound=lambda: None,
    )
    assert controller.handle_activity(
        {
            "thread_id": "t",
            "turn_id": "turn",
            "type": "turn_completed",
            "status": "completed",
            "details": {},
            "summary": raw,
        }
    )
    assert messages == [(tr("Turn completed"), raw)]
    monitor.shutdown()
    monitor.close()
    pane.close()


def test_dictionary_machine_keys_remain_untranslated():
    import ast

    import codex_bridge.console.i18n as i18n

    translated_keys = []
    for path in Path(i18n.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Dict):
                translated_keys.extend(
                    (path.name, key.lineno)
                    for key in node.keys
                    if isinstance(key, ast.Call)
                    and isinstance(key.func, ast.Name)
                    and key.func.id == "tr"
                )
    assert translated_keys == []


@pytest.mark.parametrize("selected", ["ja-JP", "en"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [240, 360, 720])
def test_translated_composer_controls_fit_narrow_layout(tmp_path: Path, selected, scheme, width):
    from PySide6.QtCore import QPoint

    from codex_bridge.console.appearance import stylesheet_for_theme, theme_for_scheme
    from codex_bridge.console.composer_widget import ComposerWidget
    from codex_bridge.console.i18n import initialize_language
    from tests.console_main_window_test_support import _application

    app = _application()
    settings = QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", selected)
    initialize_language(settings)
    widget = ComposerWidget()
    widget.setStyleSheet(stylesheet_for_theme(theme_for_scheme(scheme)))
    widget.resize(width, 480)
    widget.set_attachments(["D:/raw/Settings 日本語 document.txt"])
    widget.show()
    try:
        for _ in range(3):
            app.processEvents()
        for control in (
            widget.send_button,
            widget.access_combo,
            widget.model_combo,
            widget.effort_combo,
        ):
            position = control.mapTo(widget, QPoint(0, 0))
            assert position.x() >= 0
            assert position.x() + control.width() <= widget.width()
        assert (
            widget.attachment_bar._chips[0]
            .name_label.toolTip()
            .endswith("Settings 日本語 document.txt")
        )
        assert widget.attachment_bar.scroll_area.horizontalScrollBar().maximum() == 0
    finally:
        widget.close()


@pytest.mark.parametrize("selected, expected", [("ja-JP", "ファイル名"), ("en", "File name")])
def test_qt_file_dialog_labels_follow_console_language(tmp_path, selected, expected):
    from PySide6.QtWidgets import QFileDialog, QLabel

    from codex_bridge.console.i18n import initialize_language
    from tests.console_main_window_test_support import _application

    _application()
    settings = QSettings(str(tmp_path / "dialog.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", selected)
    initialize_language(settings)
    dialog = QFileDialog(options=QFileDialog.Option.DontUseNativeDialog)
    try:
        assert any(
            expected in label.text().replace("&", "") for label in dialog.findChildren(QLabel)
        )
    finally:
        dialog.close()


def test_display_maps_and_configuration_templates_have_catalog_entries():
    import ast
    import json

    import codex_bridge.console.i18n as i18n
    from codex_bridge.console.api_error_presentation import _LOCAL_API_MESSAGES
    from codex_bridge.console.configuration_error_presentation import _FIXED, _SUFFIXES

    root = Path(i18n.__file__).parent
    catalog = json.loads((root / "locales" / "ja-JP.json").read_text(encoding="utf-8"))
    for filename, name in [
        ("runtime_ui.py", "_RUNTIME_LABELS"),
        ("tunnel_supervisor.py", "_STATE_LABELS"),
        ("conversation_widgets.py", "_STATUS_LABELS"),
        ("usage_forecast_presentation.py", "_REASON_TEXT"),
    ]:
        tree = ast.parse((root / filename).read_text(encoding="utf-8"))
        mapping = next(
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
        )
        for value in mapping.values:
            assert value.value in catalog, (filename, value.value)
    assert all("{p0}" + suffix in catalog for suffix in _SUFFIXES)
    assert all(message in catalog for message in _FIXED)
    assert all(message in catalog for message in _LOCAL_API_MESSAGES)


def test_api_error_contract_stays_raw_in_japanese(tmp_path):
    from codex_bridge.console.api_client import ApiClientError, parse_json_reply
    from codex_bridge.console.i18n import initialize_language

    settings = QSettings(str(tmp_path / "api.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "ja-JP")
    initialize_language(settings)
    with pytest.raises(ApiClientError, match="Thread not found"):
        parse_json_reply(404, b"{}")


def test_api_error_presentation_preserves_unknown_details(tmp_path):
    from codex_bridge.console.api_error_presentation import format_api_error
    from codex_bridge.console.i18n import initialize_language

    settings = QSettings(str(tmp_path / "api.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "ja-JP")
    initialize_language(settings)
    assert format_api_error("Thread not found") == "スレッドが見つかりません"
    assert format_api_error("Approval already resolved") == "承認は処理済みです"
    assert format_api_error("Settings Send user output {p0}") == "Settings Send user output {p0}"


def test_japanese_already_resolved_approval_uses_existing_control_branch(tmp_path):
    from codex_bridge.console.api_client import ApiClient
    from codex_bridge.console.i18n import tr
    from codex_bridge.console.main_window import MainWindow
    from tests.console_main_window_test_support import (
        FakeClient,
        FakeCodexProbe,
        FakeCodexUpdateProbe,
        StableTunnel,
        _application,
        _config,
    )
    from tests.test_console_api_client import FakeManager, FakeReply

    _application()
    settings = QSettings(str(tmp_path / "approval.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "ja-JP")
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
        appearance_settings=settings,
    )
    reply = FakeReply(b'{"error":"already_resolved"}', status=409)
    client = ApiClient("http://127.0.0.1:8001", manager=FakeManager([reply]))
    client.control_failed.connect(window._apply_control_failure)
    window._selected_thread_id = "thread-1"
    window._selection_generation = 1
    window._runtime_state = "console_started"
    window._control_token = "A" * 32
    window._sync_approval_controls()
    window.activity_pane.set_snapshot(
        {
            "thread_id": "thread-1",
            "state": "needs_approval",
            "pending_request": {
                "request_id": "raw-id",
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-1",
                "turn_id": "turn-1",
            },
        }
    )
    window._resolve_approval("raw-id", "accept")
    request = window._approval_controller.in_flight
    assert request is not None
    try:
        assert client.post_control_approval(
            "A" * 32, request_id="raw-id", decision="accept", key=request.key
        )
        reply.finished.emit()
        assert window._approval_controller.state.resolved
        assert not window._approval_control_pending
        assert window.activity_pane._approval_feedback.text() == tr(
            "Approval already resolved. Refreshing status…"
        )
    finally:
        window._exit_finished = True
        window.close()
