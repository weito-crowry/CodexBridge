from __future__ import annotations

import builtins
import importlib
import json
import signal
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from codex_bridge.console.common.ui_version import save_ui_version, strip_ui_version_arguments


@pytest.fixture(autouse=True)
def isolated_console_observer(tmp_path, monkeypatch):
    from codex_bridge import observability
    from codex_bridge.observability import ObservabilityLogger

    entry = importlib.import_module("codex_bridge.console_entry")
    observer = ObservabilityLogger(tmp_path / "console-observability.jsonl")
    monkeypatch.setattr(observability, "_observer", observer)
    monkeypatch.setattr(entry, "_load_console_observer", lambda: observer, raising=False)
    return observer


class FakeSettings:
    def __init__(self, values: dict[str, object] | None = None) -> None:
        self.values = {} if values is None else dict(values)
        self._status = 0

    def value(self, key: str, default=None):
        return self.values.get(key, default)

    def setValue(self, key: str, value: object) -> None:
        self.values[key] = value

    def remove(self, key: str) -> None:
        self.values.pop(key, None)

    def sync(self) -> None:
        return None

    def status(self) -> int:
        return self._status


def test_console_entry_import_does_not_import_pyside6() -> None:
    sys.modules.pop("codex_bridge.console_entry", None)
    sys.modules.pop("PySide6", None)

    importlib.import_module("codex_bridge.console_entry")

    assert "PySide6" not in sys.modules


def test_console_english_baseline_fixture_uses_tmp_ini_settings(tmp_path: Path) -> None:
    from PySide6.QtCore import QSettings

    from codex_bridge.console import main_window as main_window_module

    settings = main_window_module.QSettings("CodexBridge", "Console")

    assert settings.format() == QSettings.Format.IniFormat
    assert settings.value("language") == "en"
    assert Path(settings.fileName()).resolve().is_relative_to((tmp_path / "qsettings").resolve())


def test_missing_console_extra_has_bounded_error(monkeypatch, capsys) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")

    def missing_extra(_ui_version="v1"):
        raise entry.ConsoleDependencyError(entry._MISSING_EXTRA_MESSAGE)

    monkeypatch.setattr(entry, "_load_gui", missing_extra)
    monkeypatch.setattr(entry, "_load_ui_settings", lambda: FakeSettings(), raising=False)

    result = entry.main(["--ui-port", "8001"])

    captured = capsys.readouterr()
    assert result == 2
    assert "CodexBridge Console requires the 'console' extra." in captured.err
    assert "uv sync --extra console" in captured.err
    assert "Traceback" not in captured.err


def test_entrypoint_constructs_and_runs_gui_after_configuration(
    monkeypatch, isolated_console_observer
) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    calls: list[object] = []
    app_instances: list[object] = []
    sigint_handler: list[object] = []
    previous_sigint = object()
    client = object()
    icon = object()
    runtime = object()
    settings = FakeSettings({"console/ui_version": "v1", "language": "ja-JP"})

    class FakeApplication:
        def __init__(self, args) -> None:
            calls.append(("application", args))
            app_instances.append(self)

        def setStyle(self, style: str) -> None:
            calls.append(("style", style))

        def setWindowIcon(self, value) -> None:
            calls.append(("icon", value))

        def exec(self) -> int:
            calls.append("exec")
            assert callable(sigint_handler[0])
            sigint_handler[0]()
            return 27

    class FakeWindow:
        def __init__(
            self,
            config,
            *,
            api_client,
            runtime_controller,
            appearance_settings,
            ui_version,
            enable_external_thread_monitor: bool,
        ) -> None:
            assert enable_external_thread_monitor is False
            assert api_client is client
            assert runtime_controller is runtime
            assert appearance_settings is settings
            assert ui_version == "v1"
            calls.append(("window", config.port, api_client))

        def show(self) -> None:
            calls.append("show")

        def request_sigint(self) -> None:
            calls.append("sigint")

    def create_client(base_url: str, parent: object) -> object:
        calls.append(("client", base_url, parent))
        return client

    def create_runtime(config, api_client, *, parent) -> object:
        startup_record = json.loads(
            isolated_console_observer.log_path.read_text(encoding="utf-8").splitlines()[0]
        )
        assert startup_record["event"] == "console.language.startup"
        assert startup_record["stored_language"] == "ja-JP"
        assert startup_record["resolved_language"] == "ja-JP"
        assert startup_record["ui_version"] == "v1"
        assert startup_record["pid"] > 0
        calls.append(("runtime", config.port, api_client, parent))
        return runtime

    def get_signal_handler(signum: int) -> object:
        calls.append(("getsignal", signum))
        return previous_sigint

    def set_signal_handler(signum: int, handler: object) -> object:
        calls.append(("signal", signum, handler))
        if signum == signal.SIGINT and handler is not previous_sigint:
            sigint_handler.append(handler)
        return previous_sigint

    monkeypatch.setattr(entry, "_load_gui", lambda _version="v1": (FakeApplication, FakeWindow))
    monkeypatch.setattr(entry, "_load_ui_settings", lambda: settings, raising=False)
    monkeypatch.setattr(entry, "_load_application_icon", lambda: icon)
    monkeypatch.setattr(entry, "_load_api_client_factory", lambda: create_client, raising=False)
    monkeypatch.setattr(
        entry, "_load_runtime_controller_factory", lambda: create_runtime, raising=False
    )
    monkeypatch.setattr(signal, "getsignal", get_signal_handler)
    monkeypatch.setattr(signal, "signal", set_signal_handler)

    assert entry.main(["--ui-port", "8123"]) == 27
    assert calls[:7] == [
        ("application", [sys.argv[0]]),
        ("style", "Fusion"),
        ("icon", icon),
        ("client", "http://127.0.0.1:8123", app_instances[0]),
        ("runtime", 8123, client, app_instances[0]),
        ("window", 8123, client),
        "show",
    ]
    assert calls[7] == ("getsignal", signal.SIGINT)
    assert calls[8][0:2] == ("signal", signal.SIGINT)
    assert callable(calls[8][2])
    assert calls[9:] == ["exec", "sigint", ("signal", signal.SIGINT, previous_sigint)]


def test_restart_entry_waits_for_old_console_before_loading_settings(monkeypatch) -> None:
    from codex_bridge.console.console_restart import (
        CONSOLE_RESTART_HANDOFF_ENV,
        ConsoleRestartHandoff,
    )

    entry = importlib.import_module("codex_bridge.console_entry")
    calls: list[object] = []
    settings = FakeSettings({"console/ui_version": "v2"})
    handoff = ConsoleRestartHandoff(
        parent_pid=123,
        parent_creation_time_100ns=456,
        managed_launch=False,
        control_token=None,
        detached_pid=None,
        detached_process_creation_time_100ns=None,
        managed_bridge_identity=None,
        managed_bridge_runtime_config=None,
        launch_generation=0,
        tunnel=None,
    )
    monkeypatch.setenv(CONSOLE_RESTART_HANDOFF_ENV, handoff.to_environment_value())
    monkeypatch.setattr(
        entry,
        "wait_for_restart_parent_exit",
        lambda value: calls.append(("wait", value)),
    )

    def load_settings() -> FakeSettings:
        calls.append("settings")
        return settings

    class FakeApplication:
        def __init__(self, _config, **kwargs) -> None:
            calls.append(("application", kwargs.get("restart_handoff")))

        def run(self) -> int:
            calls.append("run")
            return 0

    monkeypatch.setattr(entry, "_load_ui_settings", load_settings)
    monkeypatch.setattr(
        entry,
        "_load_gui",
        lambda _version="v1": calls.append("gui") or (object, object),
    )
    monkeypatch.setattr(entry, "_load_application_icon", lambda: "icon")
    monkeypatch.setattr(entry, "_load_api_client_factory", lambda: lambda *_args: object())
    monkeypatch.setattr(entry, "_load_runtime_controller_factory", lambda: object, raising=False)
    monkeypatch.setattr(entry, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(entry, "ConsoleApplication", FakeApplication)
    monkeypatch.setattr(signal, "getsignal", lambda _signal: None)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)

    assert entry.main([]) == 0

    assert calls[0] == ("wait", handoff)
    wait_index = next(index for index, value in enumerate(calls) if isinstance(value, tuple))
    assert wait_index < calls.index("settings") < calls.index("gui")
    assert ("application", handoff) in calls
    assert calls[-1] == "run"


def test_internal_runtime_dispatches_before_gui_and_uses_bridge_main(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    bridge_main = importlib.import_module("codex_bridge.__main__")
    calls: list[object] = []
    monkeypatch.setattr(entry, "_parser", lambda: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(entry, "_load_gui", lambda: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(
        entry,
        "_prepare_internal_runtime_stdio",
        lambda: calls.append("stdio"),
    )
    monkeypatch.setattr(bridge_main, "main", lambda args: calls.append(("bridge", args)) or 23)
    monkeypatch.setattr(
        entry,
        "_set_windows_app_user_model_id",
        lambda: (_ for _ in ()).throw(AssertionError()),
    )

    assert entry.main(["--codexbridge-runtime"]) == 23
    assert calls == ["stdio", ("bridge", [])]


def test_internal_runtime_stdio_fallback_opens_utf8_append_logs(tmp_path, monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    stdout_path = tmp_path / "bridge-runtime-stdout.log"
    stderr_path = tmp_path / "bridge-runtime-stderr.log"
    stdout_path.write_text("prior stdout\n", encoding="utf-8")
    stderr_path.write_text("prior stderr\n", encoding="utf-8")
    monkeypatch.setattr(
        entry,
        "_runtime_stdio_log_paths",
        lambda: (stdout_path, stderr_path),
        raising=False,
    )
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    entry._prepare_internal_runtime_stdio()

    assert sys.stdout is not None
    assert sys.stderr is not None
    assert sys.stdout.encoding.lower().replace("-", "") == "utf8"
    assert sys.stderr.encoding.lower().replace("-", "") == "utf8"
    assert sys.stdout.line_buffering
    assert sys.stderr.line_buffering
    sys.stdout.write("new stdout\n")
    sys.stderr.write("new stderr\n")
    sys.stdout.flush()
    sys.stderr.flush()
    sys.stdout.close()
    sys.stderr.close()
    assert stdout_path.read_text(encoding="utf-8") == "prior stdout\nnew stdout\n"
    assert stderr_path.read_text(encoding="utf-8") == "prior stderr\nnew stderr\n"


def test_internal_runtime_stdio_preserves_existing_streams(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    stdout = object()
    stderr = object()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    entry._prepare_internal_runtime_stdio()

    assert sys.stdout is stdout
    assert sys.stderr is stderr


def test_internal_runtime_stdio_log_failure_does_not_raise_secondary_error(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")

    def broken_paths():
        raise OSError("logs unavailable")

    monkeypatch.setattr(entry, "_runtime_stdio_log_paths", broken_paths, raising=False)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    entry._prepare_internal_runtime_stdio()

    assert sys.stdout is not None
    assert sys.stderr is not None
    sys.stdout.write("stdout remains safe")
    sys.stderr.write("stderr remains safe")
    sys.stdout.close()
    sys.stderr.close()


def test_entrypoint_sets_application_icon_before_creating_window(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    icon = object()
    calls: list[object] = []
    settings = FakeSettings()

    class FakeApplication:
        def __init__(self, args) -> None:
            calls.append(("application", args))

        def setStyle(self, style: str) -> None:
            calls.append(("style", style))

        def setWindowIcon(self, value) -> None:
            calls.append(("icon", value))

        def exec(self) -> int:
            calls.append("exec")
            return 0

    class FakeWindow:
        def __init__(
            self,
            config,
            *,
            api_client,
            runtime_controller,
            appearance_settings,
            ui_version,
            enable_external_thread_monitor: bool,
        ) -> None:
            assert enable_external_thread_monitor is False
            assert appearance_settings is settings
            assert ui_version == "v2"
            calls.append(("window", config.port, api_client))

        def show(self) -> None:
            calls.append("show")

    monkeypatch.setattr(entry, "_load_gui", lambda _version="v1": (FakeApplication, FakeWindow))
    monkeypatch.setattr(entry, "_load_ui_settings", lambda: settings, raising=False)
    monkeypatch.setattr(
        entry,
        "_load_runtime_controller_factory",
        lambda: lambda _config, _client, *, parent: calls.append(("runtime", parent)) or object(),
        raising=False,
    )
    monkeypatch.setattr(entry, "_load_application_icon", lambda: icon, raising=False)
    client = object()
    monkeypatch.setattr(
        entry,
        "_load_api_client_factory",
        lambda: lambda _base_url, _parent: calls.append(("client", client)) or client,
        raising=False,
    )
    monkeypatch.setattr(signal, "getsignal", lambda _signum: None)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        entry,
        "_set_windows_app_user_model_id",
        lambda: calls.append("app-id"),
        raising=False,
    )

    assert entry.main(["--ui-port", "8123"]) == 0
    assert calls[0] == "app-id"
    assert calls[1][0] == "application"
    assert calls[2:5] == [("style", "Fusion"), ("icon", icon), ("client", client)]
    assert calls[5][0] == "runtime"
    assert isinstance(calls[5][1], FakeApplication)
    assert calls[6:] == [("window", 8123, client), "show", "exec"]


def test_workflow_worker_dispatches_before_loading_gui(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    worker_module = ModuleType("codex_bridge.workflows.worker_entry")
    calls: list[object] = []
    worker_module.main = lambda arguments: calls.append(arguments) or 31
    monkeypatch.setitem(sys.modules, "codex_bridge.workflows.worker_entry", worker_module)
    monkeypatch.setattr(
        entry,
        "_load_gui",
        lambda: (_ for _ in ()).throw(AssertionError("GUI must remain unloaded")),
    )

    result = entry.main([entry.WORKFLOW_WORKER_FLAG, "--sample"])

    assert result == 31
    assert calls == [["--sample"]]


def test_windows_app_user_model_id_uses_shell32(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    helper = getattr(entry, "_set_windows_app_user_model_id", None)
    assert callable(helper)
    calls: list[str] = []

    class Shell32:
        def SetCurrentProcessExplicitAppUserModelID(self, app_id: str) -> None:
            calls.append(app_id)

    monkeypatch.setattr(entry.sys, "platform", "win32")
    monkeypatch.setattr(
        entry,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(shell32=Shell32())),
        raising=False,
    )

    helper()

    assert calls == ["CodexBridge.Console"]


def test_non_windows_app_user_model_id_does_not_access_windows_api(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    helper = getattr(entry, "_set_windows_app_user_model_id", None)
    assert callable(helper)

    class UnexpectedWindowsApi:
        @property
        def windll(self):
            raise AssertionError("Windows API must not be accessed")

    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "ctypes", UnexpectedWindowsApi(), raising=False)

    helper()


def test_gui_parser_accepts_ui_version_in_both_option_forms() -> None:
    entry = importlib.import_module("codex_bridge.console_entry")

    spaced = entry._parser().parse_args(["--ui-version", "v2"])
    equals = entry._parser().parse_args(["--ui-version=v1"])
    default = entry._parser().parse_args([])

    assert spaced.ui_version == "v2"
    assert equals.ui_version == "v1"
    assert default.ui_version is None


def test_gui_parser_rejects_invalid_ui_version(capsys) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")

    try:
        entry._parser().parse_args(["--ui-version", "v3"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("invalid UI versions must be argparse errors")

    assert "--ui-version" in capsys.readouterr().err


def test_ui_version_resolution_uses_cli_then_saved_setting_then_v2_default() -> None:
    entry = importlib.import_module("codex_bridge.console_entry")

    resolve = getattr(entry, "resolve_ui_version", None)
    assert callable(resolve)
    assert resolve("v2", "v1") == "v2"
    assert resolve("v1", "v2") == "v1"
    assert resolve(None, "v1") == "v1"
    assert resolve(None, "v2") == "v2"
    assert resolve(None, "unsupported") == "v1"
    assert resolve(None, None) == "v2"


def test_ui_version_restart_arguments_remove_only_old_version_option() -> None:
    assert strip_ui_version_arguments(
        ["--ui-port", "8123", "--ui-version", "v1", "--allowed-root", "D:/repo"]
    ) == [
        "--ui-port",
        "8123",
        "--allowed-root",
        "D:/repo",
    ]
    assert strip_ui_version_arguments(
        ["--allowed-root=D:/repo", "--ui-version=v2", "--ui-port=8123"]
    ) == [
        "--allowed-root=D:/repo",
        "--ui-port=8123",
    ]


def test_ui_version_save_checks_settings_status_without_using_real_qsettings() -> None:
    class FakeSettings:
        def __init__(self, status: int = 0) -> None:
            self.values = {"console/ui_version": "v1"}
            self._status = status
            self.synced = False

        def value(self, key: str, default=None):
            return self.values.get(key, default)

        def setValue(self, key: str, value: object) -> None:
            self.values[key] = value

        def remove(self, key: str) -> None:
            self.values.pop(key, None)

        def sync(self) -> None:
            self.synced = True

        def status(self) -> int:
            return self._status

    settings = FakeSettings()
    assert save_ui_version(settings, "v2")
    assert settings.values["console/ui_version"] == "v2"
    assert settings.synced

    failed_settings = FakeSettings(status=1)
    assert not save_ui_version(failed_settings, "v2")
    assert failed_settings.values["console/ui_version"] == "v1"

    class SyncFailureSettings(FakeSettings):
        def sync(self) -> None:
            raise OSError("settings could not be synced")

    sync_failure_settings = SyncFailureSettings()
    assert not save_ui_version(sync_failure_settings, "v2")
    assert sync_failure_settings.values["console/ui_version"] == "v1"


def test_selected_gui_factory_imports_only_its_view_when_invoked(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    imported: list[str] = []
    real_import = builtins.__import__
    v1_module = ModuleType("codex_bridge.console.main_window")
    v1_module.MainWindow = lambda *_args, **_kwargs: "v1"
    v2_module = ModuleType("codex_bridge.console.v2.main_window")
    v2_module.MainWindow = lambda *_args, **_kwargs: "v2"
    monkeypatch.setitem(sys.modules, "codex_bridge.console.main_window", v1_module)
    monkeypatch.setitem(sys.modules, "codex_bridge.console.v2.main_window", v2_module)

    def track_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.endswith("console.main_window") or name.endswith("console.v2.main_window"):
            imported.append(name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", track_import)

    v2_factory = entry._load_main_window_factory("v2")
    assert imported == []
    assert v2_factory() == "v2"
    assert imported == ["console.v2.main_window"]

    imported.clear()
    v1_factory = entry._load_main_window_factory("v1")
    assert imported == []
    assert v1_factory() == "v1"
    assert imported == ["console.main_window"]


@pytest.mark.parametrize(
    ("saved_version", "expected_version"),
    ((None, "v2"), ("v1", "v1"), ("v2", "v2"), ("unsupported", "v1")),
)
def test_entrypoint_uses_saved_or_default_version_and_one_shared_runtime(
    saved_version, expected_version, monkeypatch
) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    calls: list[object] = []
    values = {} if saved_version is None else {"console/ui_version": saved_version}
    settings = SimpleNamespace(values=values)
    settings.value = lambda key, default=None: settings.values.get(key, default)
    settings.setValue = lambda key, value: settings.values.__setitem__(key, value)
    settings.remove = lambda key: settings.values.pop(key, None)
    settings.sync = lambda: None
    settings.status = lambda: 0

    class FakeApplication:
        def __init__(self, args) -> None:
            calls.append(("application", args))

        def setStyle(self, style: str) -> None:
            calls.append(("style", style))

        def setWindowIcon(self, icon: object) -> None:
            calls.append(("icon", icon))

        def exec(self) -> int:
            calls.append("exec")
            return 0

    class FakeRuntime:
        def __init__(self, config, api_client, *, parent) -> None:
            self.api_client = api_client
            calls.append(("runtime", config.port, api_client, parent))

    class FakeWindow:
        def __init__(
            self,
            config,
            *,
            api_client,
            runtime_controller=None,
            appearance_settings=None,
            ui_version="v1",
            enable_external_thread_monitor: bool = False,
        ) -> None:
            calls.append(
                (
                    "window",
                    config.port,
                    api_client,
                    runtime_controller,
                    appearance_settings,
                    ui_version,
                    enable_external_thread_monitor,
                )
            )

        def show(self) -> None:
            calls.append("show")

        def request_sigint(self) -> None:
            calls.append("sigint")

    client = object()
    monkeypatch.setattr(entry, "_load_gui", lambda version="v1": (FakeApplication, FakeWindow))
    monkeypatch.setattr(entry, "_load_ui_settings", lambda: settings, raising=False)
    monkeypatch.setattr(
        entry, "_load_runtime_controller_factory", lambda: FakeRuntime, raising=False
    )
    monkeypatch.setattr(entry, "_load_application_icon", lambda: "icon")
    monkeypatch.setattr(entry, "_load_api_client_factory", lambda: lambda *_args: client)
    monkeypatch.setattr(signal, "getsignal", lambda _signum: None)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)

    assert entry.main([]) == 0

    runtime_call = next(
        (call for call in calls if isinstance(call, tuple) and call[0] == "runtime"), None
    )
    window_call = next(
        (call for call in calls if isinstance(call, tuple) and call[0] == "window"), None
    )
    assert runtime_call is not None
    assert window_call is not None
    assert runtime_call[2] is client
    assert window_call[2] is client
    assert window_call[3] is not None
    assert window_call[4] is settings
    assert window_call[5] == expected_version
    assert window_call[6] is False
    assert settings.values.get("console/ui_version") == saved_version


def test_cli_ui_version_overrides_saved_setting_without_writing_it(monkeypatch) -> None:
    entry = importlib.import_module("codex_bridge.console_entry")
    calls: list[object] = []
    settings = SimpleNamespace(values={"console/ui_version": "v1"})
    settings.value = lambda key, default=None: settings.values.get(key, default)
    settings.setValue = lambda key, value: settings.values.__setitem__(key, value)
    settings.remove = lambda key: settings.values.pop(key, None)
    settings.sync = lambda: None
    settings.status = lambda: 0

    class FakeApplication:
        def __init__(self, _args) -> None: ...

        def setStyle(self, _style: str) -> None: ...

        def setWindowIcon(self, _icon: object) -> None: ...

        def exec(self) -> int:
            return 0

    class FakeWindow:
        def __init__(self, _config, **kwargs) -> None:
            calls.append(("window", kwargs.get("ui_version")))

        def show(self) -> None: ...

        def request_sigint(self) -> None: ...

    monkeypatch.setattr(entry, "_load_gui", lambda version="v1": (FakeApplication, FakeWindow))
    monkeypatch.setattr(entry, "_load_ui_settings", lambda: settings, raising=False)
    monkeypatch.setattr(
        entry, "_load_runtime_controller_factory", lambda: lambda *_a, **_k: object(), raising=False
    )
    monkeypatch.setattr(entry, "_load_application_icon", lambda: "icon")
    monkeypatch.setattr(entry, "_load_api_client_factory", lambda: lambda *_args: object())
    monkeypatch.setattr(signal, "getsignal", lambda _signum: None)
    monkeypatch.setattr(signal, "signal", lambda *_args: None)

    assert entry.main(["--ui-version=v2"]) == 0

    assert calls == [("window", "v2")]
    assert settings.values["console/ui_version"] == "v1"


def test_v2_factory_failure_is_reported_without_constructing_v1() -> None:
    from codex_bridge.console.common.application import ConsoleApplication, ConsoleStartupError

    calls: list[object] = []

    class FakeApplication:
        def __init__(self, _args) -> None: ...

        def setStyle(self, _style: str) -> None: ...

        def setWindowIcon(self, _icon: object) -> None: ...

    class FakeRuntime:
        def __init__(self, _config, _client, *, parent) -> None: ...

    def resolve_factory(version: str):
        calls.append(("resolve", version))
        if version == "v1":
            calls.append("v1-resolved")
        raise ImportError("V2 view unavailable")

    with pytest.raises(ConsoleStartupError, match="--ui-version v1"):
        ConsoleApplication(
            importlib.import_module("codex_bridge.console.config").ConsoleConfig.from_sources(),
            application_factory=FakeApplication,
            main_window_factory_resolver=resolve_factory,
            api_client_factory=lambda *_args: object(),
            icon_factory=lambda: object(),
            runtime_controller_factory=FakeRuntime,
            startup_error_presenter=lambda message: calls.append(("error", message)),
        )

    assert calls[0] == ("resolve", "v2")
    assert not any(call == "v1-resolved" for call in calls)
    assert calls[1][0] == "error"


def test_console_application_initializes_language_before_runtime_and_view() -> None:
    from codex_bridge.console.common.application import ConsoleApplication
    from codex_bridge.console.config import ConsoleConfig
    from codex_bridge.console.i18n import language, tr

    settings = FakeSettings({"language": "ja-JP"})
    calls: list[object] = []

    class FakeApplication:
        def __init__(self, _args) -> None: ...

        def setStyle(self, _style: str) -> None: ...

        def setWindowIcon(self, _icon: object) -> None: ...

    class Runtime:
        def __init__(self, _config, _client, *, parent) -> None:
            calls.append(("runtime", language()))

    class Window:
        def __init__(self, _config, *, runtime_controller, **_kwargs) -> None:
            self._runtime_controller = runtime_controller
            calls.append(("view", tr("Settings")))

        def show(self) -> None: ...

    ConsoleApplication(
        ConsoleConfig.from_sources(),
        application_factory=FakeApplication,
        main_window_factory=Window,
        api_client_factory=lambda *_args: object(),
        icon_factory=object,
        runtime_controller_factory=Runtime,
        appearance_settings=settings,
    )

    assert calls == [("runtime", "ja-JP"), ("view", "設定")]
