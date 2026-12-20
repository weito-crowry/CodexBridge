from __future__ import annotations

from typing import Any

from codex_bridge.console.bridge_process_recovery import (
    BridgeEndpoint,
    BridgeRuntimeConfig,
    ManagedBridgeIdentity,
)
from codex_bridge.console.console_restart import (
    CONSOLE_RESTART_HANDOFF_ENV,
    ConsoleRestartHandoff,
    ConsoleRestartLauncher,
    wait_for_restart_parent_exit,
)
from codex_bridge.console.tunnel_supervisor import TunnelProcessHandoff


def _handoff() -> ConsoleRestartHandoff:
    bridge_config = BridgeRuntimeConfig(
        (
            BridgeEndpoint("mcp", "127.0.0.1", 18_000),
            BridgeEndpoint("ui", "127.0.0.1", 18_001),
        ),
        2.5,
    )
    return ConsoleRestartHandoff(
        parent_pid=123,
        parent_creation_time_100ns=456,
        managed_launch=True,
        control_token="private-runtime-token",
        detached_pid=789,
        detached_process_creation_time_100ns=111,
        managed_bridge_identity=ManagedBridgeIdentity(
            789,
            111,
            "C:/runtime/python.exe",
            4,
            bridge_config,
        ),
        managed_bridge_runtime_config=bridge_config,
        launch_generation=4,
        tunnel=TunnelProcessHandoff(
            321,
            654,
            "C:/tools/tunnel-client.exe",
            42_001,
            "supervisor-1",
            2,
            "readiness",
        ),
    )


def test_handoff_round_trip_preserves_runtime_ownership_and_consumes_environment() -> None:
    original = _handoff()
    environment = {CONSOLE_RESTART_HANDOFF_ENV: original.to_environment_value()}

    restored = ConsoleRestartHandoff.from_environment(environment)

    assert restored == original
    assert environment == {}


def test_restart_launcher_passes_handoff_in_environment_not_command_line() -> None:
    captured: dict[str, Any] = {}

    class Process:
        pid = 9_999

    def process_factory(command: list[str], **options: Any) -> Process:
        captured["command"] = command
        captured["options"] = options
        return Process()

    launcher = ConsoleRestartLauncher(
        process_factory=process_factory,
        environment_factory=lambda: {"KEEP": "value"},
    )

    result = launcher.launch(_handoff(), program="console.exe", arguments=["--ui-version=v2"])

    assert result.started
    assert result.pid == 9_999
    assert captured["command"] == ["console.exe", "--ui-version=v2"]
    options = captured["options"]
    assert options["env"]["KEEP"] == "value"
    assert "private-runtime-token" not in " ".join(captured["command"])
    restored = ConsoleRestartHandoff.from_environment(options["env"])
    assert restored == _handoff()


def test_replacement_waits_for_original_console_process_to_exit() -> None:
    original = _handoff()
    observations = iter(
        (
            {"active": True, "creation_time_100ns": 456},
            {"active": False, "creation_time_100ns": 456},
        )
    )
    sleeps: list[float] = []

    def read_identity(process_id: int, *, include_image_path: bool) -> dict[str, int | bool]:
        assert process_id == original.parent_pid
        assert include_image_path is False
        return next(observations)

    wait_for_restart_parent_exit(
        original,
        process_identity_reader=read_identity,
        sleep=sleeps.append,
    )

    assert sleeps == [0.05]


def test_replacement_does_not_wait_on_a_reused_parent_pid() -> None:
    original = _handoff()
    reads: list[int] = []

    def read_identity(process_id: int, *, include_image_path: bool) -> dict[str, int | bool]:
        assert include_image_path is False
        reads.append(process_id)
        return {"active": True, "creation_time_100ns": 999}

    wait_for_restart_parent_exit(original, process_identity_reader=read_identity)

    assert reads == [original.parent_pid]


def test_application_restores_handoff_before_constructing_the_console_window() -> None:
    from codex_bridge.console.common.application import ConsoleApplication
    from codex_bridge.console.config import ConsoleConfig

    calls: list[str] = []

    class Application:
        def __init__(self, _arguments: list[str]) -> None: ...

        def setStyle(self, _style: str) -> None: ...

        def setWindowIcon(self, _icon: object) -> None: ...

    class Runtime:
        def restore_console_restart_handoff(self, handoff: ConsoleRestartHandoff) -> None:
            assert handoff == _handoff()
            calls.append("restore")

    class Window:
        def __init__(self, _config, *, runtime_controller, **_kwargs) -> None:
            assert runtime_controller is runtime
            calls.append("window")

        def show(self) -> None:
            calls.append("show")

    runtime = Runtime()
    ConsoleApplication(
        ConsoleConfig.from_sources(),
        application_factory=Application,
        main_window_factory=Window,
        api_client_factory=lambda *_args: object(),
        icon_factory=object,
        runtime_controller_factory=lambda *_args, **_kwargs: runtime,
        restart_handoff=_handoff(),
    )

    assert calls == ["restore", "window", "show"]
