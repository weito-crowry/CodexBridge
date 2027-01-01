from __future__ import annotations

import time
from dataclasses import replace

import pytest
from PySide6.QtCore import QSettings

from codex_bridge.console import bridge_lifecycle_actions as lifecycle_actions_module
from codex_bridge.console import bridge_readiness as bridge_readiness_module
from codex_bridge.console import bridge_runtime_observer as runtime_observer_module
from codex_bridge.console import main_window as main_window_module
from codex_bridge.console.bridge_process_recovery import (
    BridgeEndpoint,
    BridgeRuntimeConfig,
    EndpointListenerObservation,
    ListenerState,
)
from codex_bridge.console.codex_resolver import CodexResolution
from codex_bridge.console.common import runtime as runtime_module
from codex_bridge.console.common.runtime import RuntimeController
from codex_bridge.console.config import ConsoleConfig
from codex_bridge.console.i18n import tr
from codex_bridge.console.main_window import MainWindow
from codex_bridge.console.runtime_launcher import DetachedLaunchResult
from codex_bridge.console.tunnel_resolver import TunnelCandidate, TunnelResolutionError
from codex_bridge.tunnel_profile import TunnelProfileError, TunnelProfileResult
from tests.console_main_window_test_support import (
    FakeClient,
    FakeCodexProbe,
    FakeCodexUpdateProbe,
    FakeLauncher,
    LifecycleTunnel,
    ManagedTunnel,
    RecoveringLifecycleTunnel,
    StableTunnel,
    _application,
    _config,
)


def _managed_tunnel_config(tmp_path):
    profile_path = tmp_path / ".runtime" / "tunnel-profile.yaml"
    profile_settings = {
        "config_version": 1,
        "control_plane": {
            "base_url": "https://control.example.test",
            "tunnel_id": "example-id",
            "api_key": "env:TUNNEL_API_KEY",
        },
    }
    config = ConsoleConfig(
        allowed_roots=_config().allowed_roots,
        config_path=str(tmp_path / "config.toml"),
        config_mode="explicit",
        tunnel_executable="C:/tools/tunnel-client.exe",
        tunnel_executable_source="explicit",
        tunnel_profile_file=str(profile_path),
        tunnel_profile_settings=profile_settings,
    )
    return config, profile_path, profile_settings


def _report_bridge_ready(client: FakeClient, *, key_prefix: str = "") -> None:
    client.result(f"{key_prefix}health", {"status": "ok"})
    client.result(
        f"{key_prefix}status" if key_prefix else "bridge-status",
        {"bridge": "ready", "app_server": "ready"},
    )


def _wait_for_profile(window: MainWindow) -> None:
    app = _application()
    deadline = time.monotonic() + 3
    while window._tunnel_profile_status == "running" and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert window._tunnel_profile_status != "running"


def test_existing_ready_bridge_is_external_and_start_is_disabled() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )

    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "codex_app"))
    client.result("health", {"status": "ok"})
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})

    assert probe.starts == 1
    assert window.codex_status_label.text() == "Codex: 1.2.3 · codex_app"
    assert window.runtime_state == "external"
    assert window.runtime_status_label.text() == "Runtime: external"
    assert not window.start_bridge_button.isEnabled()
    assert launcher.calls == []
    window.close()


def test_valid_detected_codex_enables_start_when_bridge_is_unavailable() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )

    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert window.codex_status_label.text() == "Codex: 1.2.3 · path"
    assert window.runtime_state == "launching"
    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    assert not window.start_bridge_button.isEnabled()
    window.close()


def test_retry_now_while_reprobe_runs_keeps_exactly_one_managed_launch(monkeypatch) -> None:
    _application()
    initial = FakeCodexProbe()
    retry = FakeCodexProbe()
    client = FakeClient()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=initial,
        runtime_launcher=launcher,
        tray_available=False,
    )
    monkeypatch.setattr(window._runtime_controller, "_new_codex_probe", lambda: retry)
    initial.failure()
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    window._retry_now()
    window._retry_now()
    retry.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))

    assert retry.starts == 1
    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    window.close()


def test_managed_config_path_is_passed_to_bridge_launcher() -> None:
    _application()
    config = ConsoleConfig(
        allowed_roots=_config().allowed_roots,
        config_path="C:/repo/config.toml",
        config_mode="managed",
    )
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )

    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert launcher.managed_config_paths == ["C:/repo/config.toml"]
    window.close()


def test_generated_tunnel_profile_is_passed_to_supervisor(tmp_path, monkeypatch) -> None:
    _application()
    config, profile_path, profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    generator_calls = []
    supervisor_options = []
    supervisor_readiness = []
    events = []
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def generate(profile, **kwargs):
        generator_calls.append((profile, kwargs))
        events.append(("generate",))
        return TunnelProfileResult(profile_path, "tunnel-profile")

    def create_supervisor(**kwargs):
        supervisor_options.append(kwargs)
        tunnel = StableTunnel()
        tunnel.set_bridge_ready = lambda ready: (
            supervisor_readiness.append(ready),
            events.append(("supervisor_ready", ready)),
        )
        return tunnel

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", generate)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", create_supervisor)
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )

    assert generator_calls == []
    assert supervisor_options[0]["profile_file"] == str(profile_path)
    assert supervisor_options[0]["executable"] == "C:/tools/tunnel-client.exe"
    assert window._tunnel_profile_status == "not_run"
    assert "Managed profile generation and doctor: Not run" in (
        window.tunnel_init_diagnostics_label.text()
    )

    _report_bridge_ready(client)
    _wait_for_profile(window)

    assert len(generator_calls) == 1
    generated_profile, generate_kwargs = generator_calls[0]
    assert generated_profile is profile_settings
    assert {
        key: value for key, value in generate_kwargs.items() if key != "install_if_current"
    } == {
        "profile_dir": profile_path.parent,
        "profile_name": "tunnel-profile",
        "client_executable": "C:/tools/tunnel-client.exe",
    }
    assert callable(generate_kwargs["install_if_current"])
    assert events.index(("generate",)) < events.index(("supervisor_ready", True))
    assert supervisor_options[0]["profile_file"] == str(profile_path)
    assert supervisor_options[0]["executable"] == "C:/tools/tunnel-client.exe"
    assert window._tunnel_resolution_status == "passed"
    assert window._tunnel_profile_status == "passed"
    assert supervisor_readiness[-1] is True
    assert "Executable resolution: Passed" in window.tunnel_init_diagnostics_label.text()
    assert "Managed profile generation and doctor: Passed" in (
        window.tunnel_init_diagnostics_label.text()
    )

    _report_bridge_ready(client)
    _wait_for_profile(window)
    assert len(generator_calls) == 1
    window.close()


def test_missing_tunnel_executable_is_reported_in_status_dialog(monkeypatch) -> None:
    _application()

    def reject_executable(**_kwargs):
        raise TunnelResolutionError("Configured Tunnel executable was not found")

    monkeypatch.setattr(runtime_module, "enumerate_tunnel", reject_executable)
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )

    diagnostics = window.tunnel_init_diagnostics_label.text()
    assert "Executable resolution: Failed" in diagnostics
    assert "Managed profile generation and doctor: Not run — Executable resolution failed" in (
        diagnostics
    )
    assert "Tunnel Supervisor validation: Not run — Executable unavailable" in diagnostics
    window.close()


def test_failed_tunnel_profile_generation_disables_tunnel_without_fallback(
    tmp_path, monkeypatch
) -> None:
    _application()
    config, profile_path, _profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    generator_calls = []
    supervisor_options = []
    supervisor_readiness = []
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def reject_profile(*_args, **_kwargs):
        generator_calls.append(True)
        raise TunnelProfileError(
            "Tunnel client rejected profile at https://private.example.test "
            "tunnel_id=private-id api_key=private-secret profile: private-body"
        )

    def create_supervisor(**kwargs):
        supervisor_options.append(kwargs)
        tunnel = StableTunnel()
        tunnel.set_bridge_ready = lambda ready: supervisor_readiness.append(ready)
        return tunnel

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", reject_profile)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", create_supervisor)
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )

    assert generator_calls == []
    assert supervisor_options[0]["executable"] == "C:/tools/tunnel-client.exe"
    assert supervisor_options[0]["profile_file"] == str(profile_path)
    assert window._tunnel_profile_status == "not_run"

    _report_bridge_ready(client)
    _wait_for_profile(window)
    _report_bridge_ready(client)
    _wait_for_profile(window)

    assert generator_calls == [True]
    assert not any(supervisor_readiness)
    assert window._tunnel.started == 0
    assert (
        window._tunnel_resolution_error
        == "Managed Tunnel profile generation or doctor validation failed"
    )
    diagnostics = window.tunnel_init_diagnostics_label.text()
    assert "Managed profile generation and doctor: Failed" in diagnostics
    assert "private.example.test" not in diagnostics
    assert "private-id" not in diagnostics
    assert "private-secret" not in diagnostics
    assert "private-body" not in diagnostics
    tooltip = window.tunnel_client_status_label.toolTip()
    assert "private.example.test" not in tooltip
    assert "private-id" not in tooltip
    assert "private-secret" not in tooltip
    assert "private-body" not in tooltip
    window.close()


def test_retry_now_retries_failed_managed_tunnel_profile_generation_once(
    tmp_path, monkeypatch
) -> None:
    _application()
    config, profile_path, _profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    generator_calls = []
    supervisor_readiness = []
    supervisor_retry_calls = []
    tunnel = LifecycleTunnel()
    tunnel.set_bridge_ready = lambda ready: supervisor_readiness.append(ready)
    tunnel.retry_now = lambda: supervisor_retry_calls.append(True)
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def generate(profile, **kwargs):
        generator_calls.append((profile, kwargs))
        if len(generator_calls) == 1:
            raise TunnelProfileError(
                "doctor failed for https://private.example.test api_key=private-secret"
            )
        return TunnelProfileResult(profile_path, "tunnel-profile")

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", generate)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", lambda **_kwargs: tunnel)
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )
    _report_bridge_ready(client)
    _wait_for_profile(window)
    _report_bridge_ready(client)
    _wait_for_profile(window)

    assert len(generator_calls) == 1
    assert supervisor_readiness and not any(supervisor_readiness)
    assert window._tunnel_profile_status == "failed"
    assert window.retry_now_button.isEnabled()

    window.retry_now_button.click()
    _wait_for_profile(window)

    assert len(generator_calls) == 2
    assert supervisor_readiness[-1] is True
    assert supervisor_readiness.count(True) == 1
    assert supervisor_retry_calls == []
    assert window._tunnel_profile_status == "passed"
    assert "Managed profile generation and doctor: Passed" in (
        window.tunnel_init_diagnostics_label.text()
    )
    assert "private.example.test" not in window.tunnel_init_diagnostics_label.text()
    assert "private-secret" not in window.tunnel_init_diagnostics_label.text()

    _report_bridge_ready(client)
    _wait_for_profile(window)
    assert len(generator_calls) == 2
    window.close()


def test_retry_now_keeps_managed_tunnel_stopped_when_profile_retry_fails(
    tmp_path, monkeypatch
) -> None:
    _application()
    config, _profile_path, _profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    generator_calls = []
    supervisor_readiness = []
    supervisor_retry_calls = []
    tunnel = LifecycleTunnel()
    tunnel.set_bridge_ready = lambda ready: supervisor_readiness.append(ready)
    tunnel.retry_now = lambda: supervisor_retry_calls.append(True)
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def reject_profile(*_args, **_kwargs):
        generator_calls.append(True)
        raise TunnelProfileError("doctor failed with api_key=private-secret")

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", reject_profile)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", lambda **_kwargs: tunnel)
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )

    _report_bridge_ready(client)
    _wait_for_profile(window)
    window._retry_now()
    _wait_for_profile(window)

    assert generator_calls == [True, True]
    assert supervisor_readiness and not any(supervisor_readiness)
    assert supervisor_retry_calls == []
    assert tunnel.started == 0
    assert window._tunnel_profile_status == "failed"
    assert window._tunnel_resolution_error == (
        "Managed Tunnel profile generation or doctor validation failed"
    )
    diagnostics = window.tunnel_init_diagnostics_label.text()
    assert "Managed profile generation and doctor: Failed" in diagnostics
    assert "private-secret" not in diagnostics
    window.close()


def test_retry_now_does_not_retry_failed_managed_profile_when_bridge_unready_or_transitioning(
    tmp_path, monkeypatch
) -> None:
    _application()
    config, _profile_path, _profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    generator_calls = []
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def reject_profile(*_args, **_kwargs):
        generator_calls.append(True)
        raise TunnelProfileError("doctor failed")

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", reject_profile)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", lambda **_kwargs: StableTunnel())
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )

    _report_bridge_ready(client)
    _wait_for_profile(window)
    assert generator_calls == [True]
    window._health_ok = False
    window._retry_now()
    _wait_for_profile(window)
    assert generator_calls == [True]

    window._health_ok = True
    window._bridge_transition = True
    window._retry_now()
    _wait_for_profile(window)

    assert generator_calls == [True]
    window.close()


def test_retry_now_uses_supervisor_for_valid_managed_profile(tmp_path, monkeypatch) -> None:
    _application()
    config, profile_path, _profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    generator_calls = []
    tunnel = LifecycleTunnel()
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def generate(*_args, **_kwargs):
        generator_calls.append(True)
        return TunnelProfileResult(profile_path, "tunnel-profile")

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", generate)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", lambda **_kwargs: tunnel)
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=FakeCodexProbe(),
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=FakeLauncher(),
        tray_available=False,
    )

    _report_bridge_ready(client)
    _wait_for_profile(window)
    assert window._tunnel_profile_status == "passed"
    tunnel.emit_state("failed")

    window._retry_now()
    _wait_for_profile(window)

    assert generator_calls == [True]
    assert tunnel.retry_calls == 1
    window.close()


def test_managed_tunnel_profile_is_rechecked_after_bridge_restart(tmp_path, monkeypatch) -> None:
    _application()
    config, profile_path, profile_settings = _managed_tunnel_config(tmp_path)
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    generator_calls = []
    supervisor_readiness = []
    tunnel = ManagedTunnel()
    tunnel.set_bridge_ready = lambda ready: supervisor_readiness.append(ready)
    monkeypatch.setattr(
        runtime_module,
        "enumerate_tunnel",
        lambda **_kwargs: (TunnelCandidate("C:/tools/tunnel-client.exe", "explicit"),),
    )

    def generate(profile, **kwargs):
        generator_calls.append((profile, kwargs))
        return TunnelProfileResult(profile_path, "tunnel-profile")

    monkeypatch.setattr(runtime_module, "generate_tunnel_profile", generate)
    monkeypatch.setattr(runtime_module, "TunnelSupervisor", lambda **_kwargs: tunnel)
    window = MainWindow(
        config,
        api_client=client,
        codex_probe=probe,
        codex_update_probe=FakeCodexUpdateProbe(),
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "explicit"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    window.start_bridge_button.click()
    _report_bridge_ready(client, key_prefix="launch:")
    _wait_for_profile(window)
    assert len(generator_calls) == 1

    window.restart_bridge_button.click()
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()
    assert len(generator_calls) == 1
    assert window._tunnel_profile_status == "not_run"
    assert "Managed profile generation and doctor: Not run" in (
        window.tunnel_init_diagnostics_label.text()
    )
    _report_bridge_ready(client, key_prefix="launch:")
    _wait_for_profile(window)

    assert len(generator_calls) == 2
    assert window._tunnel_profile_status == "passed"
    assert "Managed profile generation and doctor: Passed" in (
        window.tunnel_init_diagnostics_label.text()
    )
    assert all(call[0] is profile_settings for call in generator_calls)
    assert supervisor_readiness[-1] is True
    assert tunnel.started == 1
    window.close()


def test_empty_allowed_roots_keep_start_disabled_even_with_codex_resolution() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    window = MainWindow(ConsoleConfig(), api_client=client, codex_probe=probe, tray_available=False)
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert not window.start_bridge_button.isEnabled()
    assert "roots" in window.config_status_label.text().casefold()
    window.close()


def test_start_bridge_is_detached_once_and_readiness_marks_console_started() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "explicit"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    window.start_bridge_button.click()

    assert window.runtime_state == "launching"
    assert window.runtime_status_label.text() == "Runtime: launching"
    assert not window.start_bridge_button.isEnabled()
    assert not window.retry_now_button.isEnabled()
    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    assert [key for key, _, _ in client.requests if key.startswith("launch:")] == [
        "launch:1:health",
        "launch:1:status",
    ]

    client.result("launch:health", {"status": "ok"})
    client.result("launch:status", {"bridge": "connected", "app_server": "ready"})

    assert window.runtime_state == "console_started"
    assert window.runtime_status_label.text() == "Runtime: started by Console"
    assert not window.start_bridge_button.isEnabled()
    window.close()


def test_managed_launch_readiness_starts_usage_sequence() -> None:
    window, client, _launcher = _owned_window()

    assert window._usage_ready
    assert window.usage_initial_timer.isActive()
    assert window.usage_poll_timer.isActive()

    window._on_usage_initial_timeout()

    assert sum(key == "usage" for key, _, _ in client.requests) == 1
    window.close()


def test_successful_detached_launch_never_reenables_after_temporary_unavailable() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    window.start_bridge_button.click()

    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert window.runtime_state == "launching"
    assert not window.start_bridge_button.isEnabled()
    window.start_bridge_button.click()
    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    window.close()


def test_managed_launch_readiness_soft_timeout_keeps_owned_launch_waiting(monkeypatch) -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    monkeypatch.setattr(
        lifecycle_actions_module,
        "get_process_identity",
        lambda _pid, include_image_path=False: {
            "creation_time_100ns": 11,
            "active": True,
        },
    )
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    window._readiness_deadline = 0.0
    window._on_readiness_tick()

    assert window.runtime_state == "launching"
    assert window.runtime_status_label.text() == "Runtime: launching"
    assert window.bottom_status_label.text() == "Bridge launch timed out; it may still be starting"
    assert window._launch_in_progress
    assert window._bridge_transition
    assert window._detached_launch_started
    assert window._detached_pid == 1234
    assert window._control_token == launcher.control_tokens[0]
    assert not window.start_bridge_button.isEnabled()
    assert len(launcher.calls) == 1
    assert not window.bridge_start_retry_timer.isActive()
    assert window.readiness_timer.isActive()
    assert client.control_requests == []
    window.close()


def test_close_waits_for_managed_process_and_listener_shutdown(monkeypatch) -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    window.start_bridge_button.click()

    window.close()

    assert client.control_requests
    assert not client.aborted_all
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    assert not client.aborted_all
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()
    assert client.aborted_all
    assert probe.aborts == 1
    assert launcher.closes == 1
    assert not window.readiness_timer.isActive()


def test_start_stays_disabled_until_both_bridge_observations_confirm_unavailable() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))

    assert not window.start_bridge_button.isEnabled()
    client.failure("health", "Bridge unavailable")
    assert not window.start_bridge_button.isEnabled()
    client.failure("bridge-status", "Bridge unavailable")
    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    assert not window.start_bridge_button.isEnabled()
    window.close()


def test_unavailable_bridge_with_valid_config_auto_starts_once() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )

    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    assert window.runtime_state == "launching"
    window.close()


def test_managed_bridge_launch_failures_use_bounded_retry_schedule() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher(started=False)
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )

    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert len(launcher.calls) == 1
    assert window.bridge_start_retry_timer.isActive()
    assert window.bridge_start_retry_timer.interval() == 2_000

    window._on_bridge_start_retry_timeout()
    assert len(launcher.calls) == 2
    assert window.bridge_start_retry_timer.interval() == 5_000

    window._on_bridge_start_retry_timeout()
    assert len(launcher.calls) == 3
    assert window.bridge_start_retry_timer.interval() == 10_000

    window._on_bridge_start_retry_timeout()
    assert len(launcher.calls) == 4
    assert not window.bridge_start_retry_timer.isActive()
    assert window.runtime_state == "launch_failed"
    window.close()


def test_launch_preflight_conflict_uses_finite_retry_and_explicit_retry(monkeypatch) -> None:
    _application()
    listener_state = [ListenerState.FOREIGN]
    listener_observations = 0

    def observe_listeners(endpoints, *, managed_pid):
        nonlocal listener_observations
        listener_observations += 1
        state = listener_state[0]
        owner_pids = (6543,) if state is ListenerState.FOREIGN else ()
        return tuple(
            EndpointListenerObservation(endpoint, state, owner_pids) for endpoint in endpoints
        )

    monkeypatch.setattr(lifecycle_actions_module, "observe_endpoint_listeners", observe_listeners)
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert listener_observations == 1
    assert window.runtime_state == "port_conflict"
    assert window.bridge_start_retry_timer.interval() == 2_000
    assert window.bridge_start_retry_timer.isActive()

    for _ in range(3):
        client.failure("health", "Bridge unavailable")
        client.failure("bridge-status", "Bridge unavailable")

    assert listener_observations == 1
    assert window.runtime_state == "port_conflict"
    for _ in range(3):
        window._on_bridge_start_retry_timeout()

    assert listener_observations == 4
    assert window._bridge_managed_retry_coordinator.retry_exhausted
    assert window.runtime_state == "port_conflict"

    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    assert listener_observations == 4

    listener_state[0] = ListenerState.FREE
    window._retry_now()

    assert listener_observations == 5
    assert len(launcher.calls) == 1
    assert window.runtime_state == "launching"
    window.close()


def test_retry_now_cancels_managed_bridge_wait_and_attempts_immediately() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher(started=False)
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )

    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    assert window.bridge_start_retry_timer.isActive()

    launcher.started = True
    window._retry_now()

    assert len(launcher.calls) == 2
    assert not window.bridge_start_retry_timer.isActive()
    assert window.runtime_state == "launching"
    window.close()


def _set_ready_components(window: MainWindow, tunnel_state: str = "ready") -> None:
    window._health_ok = True
    window._health_observed = True
    window._status_observed = True
    window._bridge_ready = True
    window._app_server_ready = True
    window._runtime_state = "external"
    window._tunnel_state = tunnel_state


def test_overall_is_starting_during_managed_start_or_tunnel_recovery() -> None:
    _application()
    tunnel = LifecycleTunnel("starting")
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        tunnel_supervisor=tunnel,
        tray_available=False,
    )

    _set_ready_components(window, tunnel_state="starting")
    window._sync_overall_status()
    assert window.overall_status_label.text() == "● Starting"

    window._runtime_state = "launching"
    window._health_ok = False
    window._sync_overall_status()
    assert window.overall_status_label.text() == "● Starting"
    window.close()


def test_overall_is_ready_only_when_bridge_app_server_and_tunnel_are_usable() -> None:
    _application()
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        tunnel_supervisor=LifecycleTunnel("ready"),
        tray_available=False,
    )

    _set_ready_components(window)
    window._sync_overall_status()
    assert window.overall_status_label.text() == "● Ready"

    window._app_server_ready = False
    window._sync_overall_status()
    assert window.overall_status_label.text() != "● Ready"
    window.close()


def test_tunnel_failure_with_local_bridge_ready_is_degraded() -> None:
    _application()
    tunnel = RecoveringLifecycleTunnel("failed")
    tunnel.recovery_timer.start(60_000)
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        tunnel_supervisor=tunnel,
        tray_available=False,
    )

    _set_ready_components(window, tunnel_state="failed")
    window._runtime_state = "console_started"
    window._sync_overall_status()

    assert window.overall_status_label.text() == "● Degraded"
    window.close()


def test_usage_failure_does_not_change_ready_to_degraded() -> None:
    _application()
    client = FakeClient()
    window = MainWindow(
        _config(),
        api_client=client,
        tunnel_supervisor=LifecycleTunnel("ready"),
        tray_available=False,
    )
    _set_ready_components(window)
    window._sync_overall_status()

    client.failure("usage", "Usage unavailable")

    assert window.overall_status_label.text() == "● Ready"
    window.close()


def test_update_check_failure_does_not_change_ready_to_degraded() -> None:
    _application()
    updates = FakeCodexUpdateProbe()
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_update_probe=updates,
        tunnel_supervisor=LifecycleTunnel("ready"),
        tray_available=False,
    )
    _set_ready_components(window)
    window._sync_overall_status()

    updates.failure()

    assert window.overall_status_label.text() == "● Ready"
    window.close()


def test_retry_now_routes_to_bridge_when_bridge_unavailable() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher(started=False)
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tunnel_supervisor=LifecycleTunnel("unavailable"),
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    assert len(launcher.calls) == 1

    window._retry_now()

    assert len(launcher.calls) == 2
    window.close()


def test_retry_now_routes_to_tunnel_when_bridge_ready_but_tunnel_unavailable() -> None:
    _application()
    tunnel = LifecycleTunnel("failed")
    probe = FakeCodexProbe()
    window = MainWindow(
        _config(),
        api_client=FakeClient(),
        codex_probe=probe,
        tunnel_supervisor=tunnel,
        tray_available=False,
    )
    _set_ready_components(window, tunnel_state="failed")
    window._runtime_state = "external"
    window._sync_overall_status()
    assert window._config.tunnel_profile == "codex-bridge"
    assert window._managed_tunnel_profile is None

    window._retry_now()

    assert tunnel.retry_calls == 1
    window.close()


def test_restart_codexbridge_uses_existing_managed_restart_path() -> None:
    window, client, launcher = _owned_window()

    assert window.restart_codexbridge_button.isEnabled()
    window.restart_codexbridge_button.click()

    assert window.runtime_state == "restarting"
    assert not window.retry_now_button.isEnabled()
    assert len(client.control_requests) == 1
    assert len(launcher.calls) == 1
    window.close()


def test_restart_codexbridge_is_disabled_for_ready_external_bridge() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        tunnel_supervisor=LifecycleTunnel("ready"),
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.result("health", {"status": "ok"})
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})

    assert not window.restart_codexbridge_button.isEnabled()
    assert "external" in window.restart_codexbridge_button.toolTip().casefold()
    window.close()


def test_advanced_controls_are_hidden_by_default_and_preserve_individual_actions() -> None:
    _application()
    window = MainWindow(_config(), api_client=FakeClient(), tray_available=False)

    assert window.advanced_controls.isHidden()
    assert window.start_bridge_button.parentWidget() is window.advanced_controls
    assert window.start_tunnel_button.parentWidget() is window.advanced_controls

    window.advanced_toggle_button.click()

    assert not window.advanced_controls.isHidden()
    assert window.start_bridge_button.text() == "Start Bridge"
    assert window.stop_tunnel_button.text() == "Stop Tunnel"
    window.close()


def _owned_window(
    tunnel: StableTunnel | None = None,
    *,
    pid: int | None = 1234,
    appearance_settings: QSettings | None = None,
) -> tuple[MainWindow, FakeClient, FakeLauncher]:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher(pid=pid)
    tunnel = tunnel or StableTunnel()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tunnel_supervisor=tunnel,
        tray_available=False,
        appearance_settings=appearance_settings,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    window.start_bridge_button.click()
    client.result("launch:health", {"status": "ok"})
    client.result("launch:status", {"bridge": "ready", "app_server": "ready"})
    window._request_health()
    return window, client, launcher


def _patch_monotonic(monkeypatch, clock) -> None:
    monkeypatch.setattr(main_window_module, "monotonic", clock)
    monkeypatch.setattr(runtime_module, "monotonic", clock)


def _mark_managed_process_exited(monkeypatch) -> None:
    monkeypatch.setattr(lifecycle_actions_module, "get_process_identity", lambda *_a, **_k: None)


def test_runtime_owner_is_the_single_source_for_services_state_and_timers() -> None:
    window, client, launcher = _owned_window()
    runtime = window._runtime_controller

    assert runtime.api_client is client
    assert runtime.launcher is launcher
    assert runtime.codex_probe is window._codex_probe
    assert runtime.tunnel is window._tunnel
    assert runtime.timers is not None
    assert runtime.timers.health_timer is window.health_timer
    assert runtime.timers.global_stream_retry_timer is window._global_stream_retry_timer
    assert runtime.timers.selected_stream_retry_timer is window._history_stream_retry_timer
    assert window.health_timer.parent() is runtime
    assert window._history_stream_retry_timer.parent() is runtime
    assert runtime.session.runtime_state == window._runtime_state

    window._runtime_state = "stopped"
    assert runtime.session.runtime_state == "stopped"
    runtime.session.runtime_state = "console_started"
    assert window._runtime_state == "console_started"

    window._control_token = "runtime-token-must-not-appear-in-session-repr"
    assert "runtime-token-must-not-appear-in-session-repr" not in repr(runtime.session)
    window.close()


def test_injected_runtime_api_client_is_reused_when_window_client_is_omitted(monkeypatch) -> None:
    _application()
    client = FakeClient()
    runtime = RuntimeController(
        _config(),
        client,
        codex_probe=FakeCodexProbe(),
        runtime_launcher=FakeLauncher(),
        tunnel_supervisor=StableTunnel(),
    )
    with pytest.raises(ValueError, match="must share one ApiClient"):
        MainWindow(
            _config(),
            api_client=FakeClient(),
            runtime_controller=runtime,
            tray_available=False,
        )
    assert runtime.api_client is client

    def unexpected_api_client(*_args, **_kwargs):
        raise AssertionError("MainWindow must reuse the injected RuntimeController ApiClient")

    monkeypatch.setattr(main_window_module, "ApiClient", unexpected_api_client)
    window = MainWindow(_config(), runtime_controller=runtime, tray_available=False)

    assert window._runtime_controller is runtime
    assert runtime.api_client is client
    assert window._client is client
    window.close()


def test_shared_runtime_service_binding_is_exported() -> None:
    import codex_bridge.console.common as common

    assert callable(getattr(common, "bind_runtime_services", None))


def test_runtime_state_notifies_view_workflow_after_controls_and_status() -> None:
    window, _client, _launcher = _owned_window()
    runtime = window._runtime_controller
    callbacks = runtime._view_callbacks
    assert callbacks is not None
    calls: list[str] = []
    runtime._view_callbacks = replace(
        callbacks,
        runtime_state_changed=lambda _state, _label: calls.append("runtime label"),
        sync_composer_ownership=lambda: calls.append("composer"),
        sync_approval_controls=lambda: calls.append("approval"),
        present_snapshot=lambda _snapshot: calls.append("controls and status"),
        notify_workflow_readiness=lambda: calls.append("workflow readiness"),
    )

    runtime._set_runtime_state("console_started")

    assert calls == [
        "runtime label",
        "composer",
        "approval",
        "controls and status",
        "workflow readiness",
    ]
    window.close()


def test_bridge_status_notifies_auth_in_legacy_order_for_success_failure_and_recovery(
    monkeypatch,
) -> None:
    _application()
    client = FakeClient()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=FakeCodexProbe(),
        runtime_launcher=FakeLauncher(),
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
    )
    runtime = window._runtime_controller
    generation = runtime._bridge_generation
    callbacks = runtime._view_callbacks
    assert callbacks is not None
    events: list[tuple[object, ...]] = []

    runtime._view_callbacks = replace(
        callbacks,
        present_snapshot=lambda _snapshot: None,
        auth_connection_changed=lambda ready: events.append(("auth", ready)),
        begin_usage_sequence=lambda: events.append(("usage", "begin")),
        invalidate_usage_sequence=lambda: events.append(("usage", "invalidate")),
        schedule_codex_update_auto_check=lambda: events.append(("codex_update",)),
        sync_empty_state=lambda: events.append(("empty_state",)),
    )
    monkeypatch.setattr(
        runtime,
        "_apply_runtime_observation",
        lambda: events.append(
            ("runtime_observation", runtime._bridge_ready, runtime._app_server_ready)
        ),
    )
    monkeypatch.setattr(
        runtime,
        "_record_bridge_status_observation",
        lambda available, *, reason: events.append(("status_observation", available, reason)),
    )
    monkeypatch.setattr(runtime, "_sync_overall_status", lambda: events.append(("overall",)))

    window._request_health()
    ready = {"bridge": "ready", "app_server": "ready"}
    client.result(f"bridge-status:{generation}", ready)
    assert events == [
        ("runtime_observation", True, True),
        ("status_observation", True, "app_server_unavailable"),
        ("auth", True),
        ("usage", "begin"),
        ("codex_update",),
        ("overall",),
        ("empty_state",),
    ]

    events.clear()
    client.result(f"bridge-status:{generation}", ["not a status mapping"])
    assert events == [
        ("runtime_observation", False, False),
        ("status_observation", False, "bridge_unavailable"),
        ("auth", False),
        ("usage", "invalidate"),
        ("overall",),
        ("empty_state",),
    ]

    events.clear()
    client.result(f"bridge-status:{generation}", ready)
    assert events == [
        ("runtime_observation", True, True),
        ("status_observation", True, "app_server_unavailable"),
        ("auth", True),
        ("usage", "begin"),
        ("codex_update",),
        ("overall",),
        ("empty_state",),
    ]

    events.clear()
    client.failure(f"bridge-status:{generation}", "offline")
    assert events == [
        ("usage", "invalidate"),
        ("auth", False),
        ("runtime_observation", False, False),
        ("status_observation", False, "status_request_failed"),
        ("overall",),
        ("empty_state",),
    ]

    events.clear()
    runtime._bridge_stop_confirmation.begin(timeout_seconds=10.0)
    client.result(f"bridge-status:{generation}", ready)
    assert events == [("auth", True)]

    events.clear()
    client.result(f"bridge-status:{generation}", ["not a status mapping"])
    assert events == []

    client.failure(f"bridge-status:{generation}", "offline while stopping")
    assert events == [("auth", False)]
    runtime._bridge_stop_confirmation.cancel()
    window.close()


def test_runtime_snapshots_do_not_restore_prior_bottom_status_message() -> None:
    window, _client, _launcher = _owned_window()
    runtime = window._runtime_controller

    runtime._set_bottom_status("Runtime status")
    assert window.bottom_status_label.text() == "Runtime status"

    window._history_stream.apply_status({"thread_id": "thread-a", "state": "completed"})
    history_message = tr("Thread snapshot updated")
    assert window.bottom_status_label.text() == history_message

    runtime.publish_snapshot()
    assert window.bottom_status_label.text() == history_message

    runtime._set_bottom_status("New runtime status")
    assert window.bottom_status_label.text() == "New runtime status"
    window.close()


def test_exit_uses_dynamic_managed_stop_budget_and_extends_active_confirmation(
    monkeypatch,
) -> None:
    now = [500.0]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, _launcher = _owned_window()
    timeout = window._bridge_lifecycle_controller.stop_confirmation_timeout()

    window._begin_exit()

    assert window._exit_shutdown_pending
    assert window._exit_deadline == now[0] + timeout + 1.0
    assert client.control_requests == [(window._control_token, "control:shutdown")]
    client.control_success("control:shutdown")
    stop_deadline = window._bridge_stop_confirmation.deadline
    assert stop_deadline == now[0] + timeout

    now[0] = stop_deadline
    window._on_exit_timeout()

    assert not window._exit_finished
    assert window._exit_deadline == stop_deadline + 1.0
    window._bridge_stop_confirmation.cancel()
    window._finish_exit()
    assert window._exit_finished
    window.close()


def test_console_restart_relaunches_only_the_console_and_is_single_shot() -> None:
    window, client, launcher = _owned_window()
    runtime = window._runtime_controller
    restart_calls: list[object] = []
    shutdown_workflows: list[bool] = []
    quit_calls: list[bool] = []

    class ConsoleRestartLauncher:
        def launch(self, handoff):
            restart_calls.append(handoff)
            return DetachedLaunchResult(True, 9876)

        def cancel(self, _process_id) -> None:
            raise AssertionError("a successful Console restart must not be cancelled")

    runtime._console_restart_launcher = ConsoleRestartLauncher()
    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime.bind_exit_callbacks(
        replace(
            callbacks,
            shutdown_workflows=lambda: shutdown_workflows.append(True),
            quit_application=lambda: quit_calls.append(True),
        )
    )

    runtime.request_console_restart()
    runtime.request_console_restart()

    assert len(restart_calls) == 1
    handoff = restart_calls[0]
    assert handoff.control_token == runtime._control_token
    assert handoff.managed_launch
    assert handoff.detached_pid == 1234
    assert shutdown_workflows == []
    assert client.control_requests == []
    assert runtime.tunnel.closed == 0
    assert launcher.closes == 1
    assert runtime._closing
    assert runtime._exit_finished
    assert quit_calls == [True]
    window.close()


def test_console_restart_spawn_failure_keeps_the_current_console_running() -> None:
    window, client, launcher = _owned_window()
    runtime = window._runtime_controller
    failure_messages: list[bool] = []
    quit_calls: list[bool] = []

    class FailedConsoleRestartLauncher:
        def launch(self, _handoff):
            return DetachedLaunchResult(False, None)

    runtime._console_restart_launcher = FailedConsoleRestartLauncher()
    callbacks = runtime._exit_callbacks
    assert callbacks is not None
    runtime.bind_exit_callbacks(
        replace(
            callbacks,
            show_console_restart_failure=lambda: failure_messages.append(True),
            quit_application=lambda: quit_calls.append(True),
        )
    )

    runtime.request_console_restart()

    assert failure_messages == [True]
    assert quit_calls == []
    assert not runtime._closing
    assert not runtime._exit_finished
    assert not runtime._console_restart_requested
    assert not client.aborted_all
    assert client.control_requests == []
    assert runtime.tunnel.closed == 0
    assert launcher.closes == 0
    runtime._closing = True
    window.close()


def test_v1_console_restart_preserves_window_geometry(tmp_path) -> None:
    settings = QSettings(str(tmp_path / "console.ini"), QSettings.Format.IniFormat)
    window, _client, _launcher = _owned_window(appearance_settings=settings)
    window.resize(760, 520)
    window.show()
    _application().processEvents()
    expected_geometry = window.saveGeometry()
    runtime = window._runtime_controller

    class ConsoleRestartLauncher:
        def launch(self, _handoff):
            return DetachedLaunchResult(True, 9876)

    runtime._console_restart_launcher = ConsoleRestartLauncher()
    runtime.request_console_restart()

    assert settings.value("console/v1/geometry") == expected_geometry
    restarted_window, _client, _launcher = _owned_window(appearance_settings=settings)
    restarted_window.show()
    _application().processEvents()
    assert restarted_window.size() == window.size()
    window.close()
    restarted_window.close()


def test_owned_ready_bridge_enables_stop_and_restart_with_process_local_token() -> None:
    window, client, launcher = _owned_window()

    assert window.runtime_state == "console_started"
    assert window.stop_bridge_button.isEnabled()
    assert window.restart_bridge_button.isEnabled()
    assert len(launcher.control_tokens) == 1
    assert len(launcher.control_tokens[0]) >= 32
    assert client.control_requests == []

    window.stop_bridge_button.click()

    assert window.runtime_state == "stopping"
    assert len(client.control_requests) == 1
    assert not window.stop_bridge_button.isEnabled()
    window.close()


def test_external_bridge_keeps_bridge_controls_disabled() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.result("health", {"status": "ok"})
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})

    assert window.runtime_state == "external"
    assert not window.start_bridge_button.isEnabled()
    assert not window.stop_bridge_button.isEnabled()
    assert not window.restart_bridge_button.isEnabled()
    assert launcher.calls == []
    window.close()


def _fail_bridge_observation(client: FakeClient) -> None:
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")


def test_one_failed_bridge_status_observation_does_not_restart_owned_bridge() -> None:
    window, client, launcher = _owned_window()

    client.failure("health", "Bridge unavailable")
    assert window._bridge_loss_count == 0
    client.failure("bridge-status", "Bridge unavailable")

    assert window._bridge_loss_count == 1
    assert client.control_requests == []
    assert len(launcher.calls) == 1
    window.close()


def test_two_failed_bridge_status_observations_restart_owned_bridge() -> None:
    window, client, launcher = _owned_window()

    _fail_bridge_observation(client)
    _fail_bridge_observation(client)

    assert window._bridge_loss_count == 2
    assert window.runtime_state == "restarting"
    assert len(client.control_requests) == 1
    assert len(launcher.calls) == 1
    window.close()


def test_successful_bridge_status_observation_resets_loss_counter() -> None:
    window, client, _launcher = _owned_window()

    _fail_bridge_observation(client)
    client.result("health", {"status": "ok"})
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})
    _fail_bridge_observation(client)

    assert window._bridge_loss_count == 1
    assert client.control_requests == []
    window.close()


def test_two_failed_external_bridge_status_observations_take_over_without_shutdown() -> None:
    _application()
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.result("health", {"status": "ok"})
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})

    _fail_bridge_observation(client)
    _fail_bridge_observation(client)

    assert window._bridge_loss_count == 2
    assert window.runtime_state == "launching"
    assert len(launcher.calls) == 1
    assert client.control_requests == []
    assert window._detached_launch_started
    window.close()


def test_stop_requires_process_exit_and_listener_release_after_202(monkeypatch) -> None:
    window, client, launcher = _owned_window()
    old_token = launcher.control_tokens[0]

    window.stop_bridge_button.click()
    client.control_success("control:shutdown")

    assert window.runtime_state == "stopping"
    assert window._control_token == old_token
    client.failure("health", "Bridge unavailable")
    assert window.runtime_state == "stopping"
    client.failure("bridge-status", "Bridge unavailable")
    assert window.runtime_state == "stopping"
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()

    assert window.runtime_state == "stopped"
    assert window._control_token is None
    assert window._detached_pid is None
    assert not window._detached_launch_started
    assert window.start_bridge_button.isEnabled()
    window.start_bridge_button.click()

    assert len(launcher.control_tokens) == 2
    assert launcher.control_tokens[1] != old_token
    window.close()


def test_stop_timeout_is_fail_closed_and_does_not_clear_token_or_relaunch() -> None:
    window, client, launcher = _owned_window()

    window.stop_bridge_button.click()
    client.control_success("control:shutdown")
    window._stop_confirmation_deadline = 0.0
    window._on_stop_confirmation_tick()

    assert window.runtime_state == "stop_timed_out"
    assert window._control_token is not None
    assert window._detached_launch_started
    assert len(launcher.calls) == 1
    assert client.control_requests == [(window._control_token, "control:shutdown")]
    window.close()


def test_launch_soft_timeout_keeps_polling_until_owned_bridge_is_ready(monkeypatch) -> None:
    _application()
    now = [100.0]
    monkeypatch.setattr(bridge_readiness_module, "monotonic", lambda: now[0])
    events: list[str] = []

    class RecordingObserver:
        def bridge_launch_observation(self, event: str, **_fields: object) -> None:
            events.append(event)

        def bridge_status_observation(self, event: str, **_fields: object) -> None:
            events.append(event)

    monkeypatch.setattr(runtime_observer_module, "get_observer", lambda: RecordingObserver())
    monkeypatch.setattr(
        lifecycle_actions_module,
        "get_process_identity",
        lambda _pid, include_image_path=False: {
            "creation_time_100ns": 22,
            "active": True,
        },
    )
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tunnel_supervisor=StableTunnel(),
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    window.start_bridge_button.click()
    old_token = launcher.control_tokens[0]

    now[0] = 110.0
    window._on_readiness_tick()

    assert window.runtime_state == "launching"
    assert window._launch_in_progress
    assert window._bridge_transition
    assert window.readiness_timer.isActive()
    assert not window.start_bridge_button.isEnabled()
    assert len(launcher.calls) == 1
    assert not window.bridge_start_retry_timer.isActive()
    assert window._detached_pid == 1234
    assert window._control_token == old_token

    stale_status_key = next(
        key for key, _path, _query in client.requests if key.startswith("bridge-status:")
    )
    client.failure(stale_status_key, "stale status failure")
    client.failure(stale_status_key, "stale status failure")
    launch_status_key = next(
        key
        for key, _path, _query in client.requests
        if key.startswith("launch:") and key.endswith(":status")
    )
    client.failure(launch_status_key, "readiness status unavailable")
    client.failure(launch_status_key, "readiness status unavailable")
    now[0] = 125.0
    window._on_readiness_tick()
    now[0] = 145.0
    window._on_readiness_tick()
    assert window._launch_in_progress
    assert window._bridge_transition
    assert window._detached_pid == 1234
    assert window._control_token == old_token
    assert len(launcher.calls) == 1
    assert client.control_requests == []

    assert events.count("bridge.launch.started") == 1
    assert events.count("bridge.launch.readiness_soft_timeout") == 1

    client.failure("bridge-status", "stale pre-launch status failure")
    client.failure("bridge-status", "stale pre-launch status failure")
    assert client.control_requests == []

    client.result("launch:health", {"status": "ok"})
    client.result("launch:status", {"bridge": "ready", "app_server": "ready"})

    assert window.runtime_state == "console_started"
    assert window.stop_bridge_button.isEnabled()
    assert window.restart_bridge_button.isEnabled()
    assert len(launcher.calls) == 1
    assert window._control_token == old_token
    assert not window._launch_in_progress
    assert not window._bridge_transition
    assert not window.readiness_timer.isActive()
    assert not window.bridge_start_retry_timer.isActive()
    assert window._bridge_runtime_observer.loss_count == 0
    assert window._bridge_lifecycle_controller.bridge_control_allowed()
    assert client.control_requests == []
    assert events.count("bridge.launch.late_ready") == 1
    assert len(launcher.calls) == 1
    window.close()


def test_managed_launch_process_exit_releases_owner_and_schedules_bounded_retry(
    monkeypatch,
) -> None:
    _application()
    identities = [
        {"creation_time_100ns": 33, "active": True},
        {"creation_time_100ns": 33, "active": False},
    ]
    events: list[str] = []

    class RecordingObserver:
        def bridge_launch_observation(self, event: str, **_fields: object) -> None:
            events.append(event)

        def bridge_status_observation(self, event: str, **_fields: object) -> None:
            events.append(event)

    monkeypatch.setattr(
        lifecycle_actions_module,
        "get_process_identity",
        lambda _pid, include_image_path=False: identities.pop(0),
    )
    monkeypatch.setattr(runtime_observer_module, "get_observer", lambda: RecordingObserver())
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    assert window._detached_launch_started
    token = window._control_token
    window._readiness_deadline = 0.0

    window._on_readiness_tick()

    assert window.runtime_state == "launch_failed"
    assert not window._launch_in_progress
    assert not window._bridge_transition
    assert not window._detached_launch_started
    assert window._detached_pid is None
    assert window._detached_process_creation_time_100ns is None
    assert window._control_token is None
    assert window.bridge_start_retry_timer.isActive()
    assert window.bridge_start_retry_timer.interval() == 2_000
    assert len(launcher.calls) == 1
    assert client.control_requests == []
    assert events.count("bridge.launch.exited_before_ready") == 1
    assert token is not None
    window.close()


def test_process_identity_access_denied_keeps_slow_launch_waiting(monkeypatch) -> None:
    _application()
    now = [100.0]
    monkeypatch.setattr(bridge_readiness_module, "monotonic", lambda: now[0])
    identity_reads = 0

    def process_identity(_pid, *, include_image_path=False):
        nonlocal identity_reads
        identity_reads += 1
        if identity_reads == 1:
            return {"creation_time_100ns": 44, "active": True}
        raise PermissionError("process query denied")

    monkeypatch.setattr(lifecycle_actions_module, "get_process_identity", process_identity)
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    token = window._control_token

    now[0] = 110.0
    window._on_readiness_tick()
    now[0] = 145.0
    window._on_readiness_tick()

    assert window.runtime_state == "launching"
    assert window._launch_in_progress
    assert window._bridge_transition
    assert window._detached_pid == 1234
    assert window._control_token == token
    assert window.readiness_timer.isActive()
    assert not window.bridge_start_retry_timer.isActive()
    assert len(launcher.calls) == 1
    assert client.control_requests == []
    window.close()


def test_acknowledged_stop_timeout_ignores_ready_poll_until_process_stop_is_proven() -> None:
    window, client, launcher = _owned_window()
    old_token = launcher.control_tokens[0]

    window.stop_bridge_button.click()
    client.control_success("control:shutdown")
    window._stop_confirmation_deadline = 0.0
    window._on_stop_confirmation_tick()

    assert window.runtime_state == "stop_timed_out"
    client.result("health", {"status": "ok", "lifecycle": "ready"})
    client.result(
        "bridge-status",
        {"bridge": "ready", "app_server": "ready", "lifecycle": "ready"},
    )

    assert window.runtime_state == "stop_timed_out"
    assert window._stop_outcome_uncertain
    assert window._control_token == old_token
    assert len(launcher.calls) == 1
    assert window.stop_bridge_button.isEnabled()
    assert window.restart_bridge_button.isEnabled()
    window.close()


def test_stop_timeout_late_unavailable_confirms_stopped_and_allows_start() -> None:
    window, client, launcher = _owned_window()

    window.stop_bridge_button.click()
    client.control_success("control:shutdown")
    window._stop_confirmation_deadline = 0.0
    window._on_stop_confirmation_tick()

    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert window.runtime_state == "stop_timed_out"
    assert window._control_token is not None
    assert window._detached_pid is not None
    assert window._detached_launch_started
    assert not window.start_bridge_button.isEnabled()
    assert len(launcher.calls) == 1
    window.close()


def test_restart_timeout_late_stop_does_not_automatically_relaunch() -> None:
    tunnel = ManagedTunnel()
    window, client, launcher = _owned_window(tunnel)

    window.restart_bridge_button.click()
    client.control_success("control:shutdown")
    window._stop_confirmation_deadline = 0.0
    window._on_stop_confirmation_tick()

    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert window.runtime_state == "stop_timed_out"
    assert len(launcher.calls) == 1
    assert tunnel.started == 0
    assert window._detached_launch_started
    window.close()


def test_terminal_stop_failure_does_not_repeat_restart_or_kill_and_accepts_natural_exit(
    monkeypatch,
) -> None:
    now = [1_000.0]
    alive = [True]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, launcher = _owned_window()
    termination_calls: list[int] = []

    def process_identity(process_id: int, include_image_path: bool = True):
        if not alive[0] or process_id != 1234:
            return None
        return {
            "pid": 1234,
            "creation_time_100ns": 1,
            "image_path": "C:/test/python.exe" if include_image_path else None,
            "active": True,
        }

    def observe_listeners(endpoints, *, managed_pid):
        state = ListenerState.OWNED if alive[0] else ListenerState.FREE
        owners = (1234,) if alive[0] else ()
        return tuple(EndpointListenerObservation(endpoint, state, owners) for endpoint in endpoints)

    monkeypatch.setattr(lifecycle_actions_module, "get_process_identity", process_identity)
    monkeypatch.setattr(lifecycle_actions_module, "observe_endpoint_listeners", observe_listeners)
    monkeypatch.setattr(
        lifecycle_actions_module,
        "terminate_process_if_identity",
        lambda process_id, **_identity: termination_calls.append(process_id) or True,
    )

    window.restart_bridge_button.click()
    client.control_failure("control:shutdown")
    _fail_bridge_observation(client)

    now[0] = window._bridge_stop_confirmation.deadline
    window._on_stop_confirmation_tick()
    assert termination_calls == [1234]
    assert window._bridge_stop_confirmation.active

    now[0] = window._bridge_stop_confirmation.deadline
    window._on_stop_confirmation_tick()
    assert not window._bridge_stop_confirmation.active
    assert window._stop_outcome_uncertain
    assert window._bridge_recovery_failure_state == "recovery_failed"

    for _ in range(3):
        _fail_bridge_observation(client)

    assert len(client.control_requests) == 1
    assert termination_calls == [1234]
    assert len(launcher.calls) == 1
    assert window._stop_outcome_uncertain

    alive[0] = False
    _fail_bridge_observation(client)

    assert len(launcher.calls) == 2
    assert window.runtime_state == "launching"
    assert not window._stop_outcome_uncertain
    window.close()


def test_late_shutdown_failure_does_not_restart_stop_confirmation(monkeypatch) -> None:
    now = [2_000.0]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, _launcher = _owned_window()

    window.restart_bridge_button.click()
    assert window._bridge_transition_coordinator.control_request_pending
    client.control_success("control:shutdown")
    assert window._bridge_stop_confirmation.active
    window._bridge_stop_confirmation.observe_health(False)
    deadline = window._bridge_stop_confirmation.deadline
    assert window._bridge_stop_confirmation.health_unavailable

    client.control_failure("control:shutdown", "late stale failure")

    assert window._bridge_stop_confirmation.active
    assert window._bridge_stop_confirmation.deadline == deadline
    assert window._bridge_stop_confirmation.health_unavailable
    window.close()


def test_unexpected_unreachable_owned_bridge_does_not_reenable_start() -> None:
    window, client, _launcher = _owned_window()

    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert window.runtime_state == "console_started_unreachable"
    assert not window.start_bridge_button.isEnabled()
    assert window.stop_bridge_button.isEnabled()
    assert window.restart_bridge_button.isEnabled()
    window.close()


def test_control_failure_does_not_trigger_duplicate_launch() -> None:
    window, client, launcher = _owned_window()

    window.stop_bridge_button.click()
    client.control_failure("control:shutdown")

    assert window.runtime_state == "recovering"
    assert window._bridge_stop_confirmation.active
    assert len(launcher.calls) == 1
    assert not window.start_bridge_button.isEnabled()
    window.close()


def test_missing_launch_pid_uses_resolved_shutdown_grace_and_keeps_control_recovery(
    monkeypatch,
) -> None:
    runtime_config = BridgeRuntimeConfig(
        endpoints=(
            BridgeEndpoint("mcp", "127.0.0.1", 39131),
            BridgeEndpoint("ui", "127.0.0.1", 39132),
        ),
        shutdown_grace_seconds=3.0,
    )
    monkeypatch.setattr(
        lifecycle_actions_module,
        "resolve_bridge_runtime_config",
        lambda _config: runtime_config,
    )
    window, client, launcher = _owned_window(pid=None)
    window._bridge_stop_confirmation._clock = lambda: 100.0

    assert launcher.calls == [("C:/Codex/codex.exe", 8001)]
    assert window._detached_launch_started
    assert window._detached_pid is None
    assert window._managed_bridge_identity is None
    assert window._managed_bridge_runtime_config == runtime_config
    assert window._bridge_lifecycle_controller.stop_confirmation_timeout() == 104.5

    window.stop_bridge_button.click()
    client.control_failure("control:shutdown")

    assert window._bridge_stop_confirmation.active
    assert window._bridge_stop_confirmation.deadline == 204.5
    assert window.runtime_state == "recovering"
    assert len(launcher.calls) == 1
    window.close()


def test_missing_launch_pid_records_free_ports_without_claiming_process_exit(monkeypatch) -> None:
    runtime_config = BridgeRuntimeConfig(
        endpoints=(
            BridgeEndpoint("mcp", "127.0.0.1", 39141),
            BridgeEndpoint("ui", "127.0.0.1", 39142),
        ),
        shutdown_grace_seconds=3.0,
    )
    monkeypatch.setattr(
        lifecycle_actions_module,
        "resolve_bridge_runtime_config",
        lambda _config: runtime_config,
    )
    records: list[tuple[str, dict[str, object]]] = []

    class RecordingObserver:
        def bridge_recovery_observation(self, event: str, **fields: object) -> None:
            records.append((event, fields))

    monkeypatch.setattr(lifecycle_actions_module, "get_observer", lambda: RecordingObserver())
    window, client, launcher = _owned_window(pid=None)
    clock = [100.0]
    window._bridge_stop_confirmation._clock = lambda: clock[0]

    window.stop_bridge_button.click()
    client.control_failure("control:shutdown")
    clock[0] = window._bridge_stop_confirmation.deadline
    window._on_stop_confirmation_tick()

    assert window.runtime_state == "recovery_failed"
    assert window._stop_outcome_uncertain
    assert window._bridge_transition_coordinator.pending_action == "stop"
    assert len(launcher.calls) == 1
    failure = next(
        fields
        for event, fields in records
        if event == "bridge.recovery.failed"
        and fields.get("reason") == "identity_unavailable_ports_free"
    )
    assert failure["port_release"] is True
    assert failure["mcp_port"] == 39141
    assert failure["ui_port"] == 39142
    assert window.retry_now_button.isEnabled()
    assert not window._closing
    assert not window._launch_in_progress
    assert not window._bridge_transition
    assert window._detached_launch_started
    assert window._control_token is not None

    window._retry_now()

    assert len(client.control_requests) == 2
    assert window._bridge_transition_coordinator.pending_action == "restart"
    assert len(launcher.calls) == 1
    window.close()


def test_healthy_ready_observations_prevent_grace_timeout_kill(monkeypatch) -> None:
    window, client, _launcher = _owned_window()
    termination_calls: list[int] = []
    monkeypatch.setattr(
        lifecycle_actions_module,
        "terminate_process_if_identity",
        lambda process_id, **_identity: termination_calls.append(process_id) or True,
    )
    clock = [200.0]
    window._bridge_stop_confirmation._clock = lambda: clock[0]

    window.stop_bridge_button.click()
    client.control_success("control:shutdown")
    client.result("health", {"status": "ok", "lifecycle": "ready"})
    client.result(
        "bridge-status",
        {"bridge": "ready", "app_server": "ready", "lifecycle": "ready"},
    )
    clock[0] = window._bridge_stop_confirmation.deadline
    window._on_stop_confirmation_tick()

    assert termination_calls == []
    assert window.runtime_state == "stop_timed_out"
    assert window._bridge_stop_confirmation.active is False
    window.close()


def test_http_reachable_stopping_state_allows_managed_kill_after_grace(monkeypatch) -> None:
    window, client, _launcher = _owned_window()
    termination_calls: list[tuple[int, dict[str, object]]] = []
    monkeypatch.setattr(
        lifecycle_actions_module,
        "terminate_process_if_identity",
        lambda process_id, **identity: termination_calls.append((process_id, identity)) or True,
    )
    clock = [300.0]
    window._bridge_stop_confirmation._clock = lambda: clock[0]

    window.stop_bridge_button.click()
    client.control_success("control:shutdown")
    client.result("health", {"status": "stopping", "lifecycle": "stopping"})
    client.result(
        "bridge-status",
        {"bridge": "stopping", "app_server": "ready", "lifecycle": "stopping"},
    )
    assert not window._bridge_stop_confirmation.health_unavailable
    assert not window._bridge_stop_confirmation.status_unavailable
    assert not window._bridge_stop_confirmation.health_ready
    assert not window._bridge_stop_confirmation.status_ready

    clock[0] = window._bridge_stop_confirmation.deadline
    window._on_stop_confirmation_tick()

    assert [process_id for process_id, _identity in termination_calls] == [1234]
    assert window._stop_termination_requested
    assert window._bridge_stop_confirmation.active
    window.close()


def test_restart_relaunches_after_confirmed_stop_with_fresh_token(monkeypatch) -> None:
    window, client, launcher = _owned_window()
    old_token = launcher.control_tokens[0]

    window.restart_bridge_button.click()
    assert window.runtime_state == "restarting"
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()

    assert len(launcher.calls) == 2
    assert launcher.control_tokens[1] != old_token
    assert window.runtime_state == "launching"
    client.result("launch:health", {"status": "ok"})
    client.result("launch:status", {"bridge": "ready", "app_server": "ready"})

    assert window.runtime_state == "console_started"
    assert window.stop_bridge_button.isEnabled()
    window.close()


def test_restart_restores_managed_tunnel_once_after_new_bridge_ready(monkeypatch) -> None:
    tunnel = ManagedTunnel()
    window, client, launcher = _owned_window(tunnel)

    window.restart_bridge_button.click()
    assert tunnel.stop_calls == 1
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()
    client.result("launch:health", {"status": "ok"})
    client.result("launch:status", {"bridge": "ready", "app_server": "ready"})

    assert tunnel.started == 1
    assert len(client.control_requests) == 1
    assert len(launcher.control_tokens) == 2
    window.close()


def test_restart_with_stopped_tunnel_does_not_start_it_after_readiness(monkeypatch) -> None:
    window, client, launcher = _owned_window()

    window.restart_bridge_button.click()
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()
    client.result("launch:health", {"status": "ok"})
    client.result("launch:status", {"bridge": "ready", "app_server": "ready"})

    assert window._tunnel.started == 0
    assert len(launcher.control_tokens) == 2
    window.close()


def test_restart_relaunch_failure_does_not_start_managed_tunnel(monkeypatch) -> None:
    tunnel = ManagedTunnel()
    window, client, launcher = _owned_window(tunnel)
    launcher.started = False

    window.restart_bridge_button.click()
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()

    assert window.runtime_state == "launch_failed"
    assert tunnel.started == 0
    assert len(launcher.control_tokens) == 2
    window.close()


def test_managed_recovery_waits_for_grace_then_terminates_exact_identity_once(monkeypatch) -> None:
    now = [100.0]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, launcher = _owned_window()
    termination_calls: list[tuple[int, dict[str, object]]] = []

    def terminate(process_id: int, **identity: object) -> bool:
        termination_calls.append((process_id, identity))
        return True

    monkeypatch.setattr(lifecycle_actions_module, "terminate_process_if_identity", terminate)
    timeout = window._bridge_lifecycle_controller.stop_confirmation_timeout()

    window.restart_bridge_button.click()
    client.control_failure("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    now[0] += timeout - 0.01
    window._on_stop_confirmation_tick()

    assert termination_calls == []
    assert window.runtime_state == "recovering"
    assert len(launcher.calls) == 1

    now[0] += 0.02
    window._on_stop_confirmation_tick()

    assert len(termination_calls) == 1
    assert termination_calls[0][0] == 1234
    assert termination_calls[0][1] == {
        "expected_creation_time_100ns": 1,
        "expected_image_path": "C:/test/python.exe",
        "expected_parent_pid": None,
        "expected_parent_creation_time_100ns": None,
    }
    assert window.runtime_state == "recovering"
    assert len(launcher.calls) == 1

    _mark_managed_process_exited(monkeypatch)
    now[0] += 0.35
    window._on_stop_confirmation_tick()

    assert len(termination_calls) == 1
    assert len(launcher.calls) == 2
    assert window.runtime_state == "launching"
    window.close()


def test_healthy_http_observations_prevent_force_termination(monkeypatch) -> None:
    now = [500.0]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, _launcher = _owned_window()
    termination_calls: list[int] = []
    monkeypatch.setattr(
        lifecycle_actions_module,
        "terminate_process_if_identity",
        lambda process_id, **_identity: termination_calls.append(process_id) or True,
    )

    window.restart_bridge_button.click()
    client.control_failure("control:shutdown")
    client.result("health", {"status": "ok"})
    client.result("bridge-status", {"bridge": "ready", "app_server": "ready"})
    now[0] = window._stop_confirmation_deadline
    window._on_stop_confirmation_tick()

    assert termination_calls == []
    assert window._detached_launch_started
    assert window.runtime_state == "stop_timed_out"
    window.close()


def test_managed_venv_listener_child_is_terminated_only_with_verified_parent_identity(
    monkeypatch,
) -> None:
    now = [900.0]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, launcher = _owned_window()
    child_killed = False
    termination_calls: list[tuple[int, dict[str, object]]] = []

    def process_identity(process_id: int, include_image_path: bool = True):
        if child_killed:
            return None
        if process_id == 1234:
            return {
                "pid": 1234,
                "creation_time_100ns": 1,
                "image_path": "C:/test/python.exe" if include_image_path else None,
                "active": True,
            }
        if process_id == 5678:
            return {
                "pid": 5678,
                "creation_time_100ns": 2,
                "image_path": "C:/base/python.exe" if include_image_path else None,
                "active": True,
                "parent_pid": 1234,
            }
        return None

    def observe_listeners(endpoints, *, managed_pid, managed_pids=None):
        if child_killed:
            return tuple(
                EndpointListenerObservation(endpoint, ListenerState.FREE) for endpoint in endpoints
            )
        known = set(managed_pids or ())
        if managed_pid is not None:
            known.add(managed_pid)
        state = ListenerState.OWNED if {5678}.issubset(known) else ListenerState.FOREIGN
        return tuple(
            EndpointListenerObservation(
                endpoint,
                state,
                (5678,),
            )
            for endpoint in endpoints
        )

    def terminate(process_id: int, **identity: object) -> bool:
        nonlocal child_killed
        termination_calls.append((process_id, identity))
        child_killed = True
        return True

    monkeypatch.setattr(lifecycle_actions_module, "get_process_identity", process_identity)
    monkeypatch.setattr(lifecycle_actions_module, "observe_endpoint_listeners", observe_listeners)
    monkeypatch.setattr(lifecycle_actions_module, "terminate_process_if_identity", terminate)
    window.restart_bridge_button.click()
    client.control_failure("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    now[0] = window._stop_confirmation_deadline
    window._on_stop_confirmation_tick()

    assert termination_calls == [
        (
            5678,
            {
                "expected_creation_time_100ns": 2,
                "expected_image_path": "C:/base/python.exe",
                "expected_parent_pid": 1234,
                "expected_parent_creation_time_100ns": 1,
            },
        )
    ]
    assert len(launcher.calls) == 1

    now[0] += 0.1
    window._on_stop_confirmation_tick()

    assert len(launcher.calls) == 2
    assert window.runtime_state == "launching"
    window.close()


def test_foreign_listener_blocks_kill_and_relaunch(monkeypatch) -> None:
    now = [800.0]
    _patch_monotonic(monkeypatch, lambda: now[0])
    window, client, launcher = _owned_window()
    monkeypatch.setattr(
        lifecycle_actions_module,
        "observe_endpoint_listeners",
        lambda endpoints, *, managed_pid: tuple(
            EndpointListenerObservation(endpoint, ListenerState.FOREIGN, (9876,))
            for endpoint in endpoints
        ),
    )
    termination_calls: list[int] = []
    monkeypatch.setattr(
        lifecycle_actions_module,
        "terminate_process_if_identity",
        lambda process_id, **_identity: termination_calls.append(process_id) or True,
    )

    window.restart_bridge_button.click()
    client.control_failure("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    now[0] = window._stop_confirmation_deadline
    window._on_stop_confirmation_tick()

    assert termination_calls == []
    assert window.runtime_state == "port_conflict"
    assert window.restart_bridge_button.isEnabled()
    assert len(launcher.calls) == 1
    assert "9876" in window.bottom_status_label.text()
    window.close()


def test_launch_preflight_reports_foreign_listener_without_starting_process(monkeypatch) -> None:
    monkeypatch.setattr(
        lifecycle_actions_module,
        "observe_endpoint_listeners",
        lambda endpoints, *, managed_pid: tuple(
            EndpointListenerObservation(endpoint, ListenerState.FOREIGN, (6543,))
            for endpoint in endpoints
        ),
    )
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert launcher.calls == []
    assert window.runtime_state == "port_conflict"
    assert "6543" in window.bottom_status_label.text()
    window.close()


def test_recovery_diagnostic_failure_does_not_block_port_conflict_state(monkeypatch) -> None:
    monkeypatch.setattr(
        lifecycle_actions_module,
        "get_observer",
        lambda: (_ for _ in ()).throw(OSError("diagnostic destination unavailable")),
    )
    monkeypatch.setattr(
        lifecycle_actions_module,
        "observe_endpoint_listeners",
        lambda endpoints, *, managed_pid: tuple(
            EndpointListenerObservation(endpoint, ListenerState.FOREIGN, (6543,))
            for endpoint in endpoints
        ),
    )
    client = FakeClient()
    probe = FakeCodexProbe()
    launcher = FakeLauncher()
    window = MainWindow(
        _config(),
        api_client=client,
        codex_probe=probe,
        runtime_launcher=launcher,
        tray_available=False,
    )
    probe.result(CodexResolution("C:/Codex/codex.exe", "1.2.3", "path"))
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")

    assert launcher.calls == []
    assert window.runtime_state == "port_conflict"
    window.close()


def test_config_change_uses_old_endpoints_for_stop_and_new_endpoints_for_relaunch(
    monkeypatch,
) -> None:
    from dataclasses import replace

    old_config = BridgeRuntimeConfig(
        endpoints=(
            BridgeEndpoint("mcp", "127.0.0.1", 39121),
            BridgeEndpoint("ui", "127.0.0.1", 39122),
        ),
        shutdown_grace_seconds=0.2,
    )
    new_config = BridgeRuntimeConfig(
        endpoints=(
            BridgeEndpoint("mcp", "127.0.0.1", 39221),
            BridgeEndpoint("ui", "127.0.0.1", 39222),
        ),
        shutdown_grace_seconds=0.2,
    )
    monkeypatch.setattr(
        lifecycle_actions_module,
        "resolve_bridge_runtime_config",
        lambda config: old_config if config.port == 8001 else new_config,
    )
    window, client, launcher = _owned_window()
    window._config = replace(window._config, port=39222)
    observed_endpoints: list[tuple[BridgeEndpoint, ...]] = []

    def observe(endpoints, *, managed_pid):
        observed_endpoints.append(endpoints)
        state = ListenerState.FREE if endpoints == old_config.endpoints else ListenerState.FOREIGN
        owners = () if state is ListenerState.FREE else (7654,)
        return tuple(EndpointListenerObservation(endpoint, state, owners) for endpoint in endpoints)

    monkeypatch.setattr(lifecycle_actions_module, "observe_endpoint_listeners", observe)
    window.restart_bridge_button.click()
    client.control_success("control:shutdown")
    client.failure("health", "Bridge unavailable")
    client.failure("bridge-status", "Bridge unavailable")
    _mark_managed_process_exited(monkeypatch)
    window._on_stop_confirmation_tick()

    assert old_config.endpoints in observed_endpoints
    assert new_config.endpoints in observed_endpoints
    assert len(launcher.calls) == 1
    assert window.runtime_state == "port_conflict"
    assert "7654" in window.bottom_status_label.text()
    window.close()
