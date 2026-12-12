from __future__ import annotations

from codex_bridge.console.config import ConsoleConfig, ConsoleConfigurationError
from codex_bridge.console.settings_actions import SettingsActionController, SettingsActionState


def _config(**changes: object) -> ConsoleConfig:
    return ConsoleConfig(**changes)  # type: ignore[arg-type]


def _controller(
    active: ConsoleConfig,
    pending: ConsoleConfig | None = None,
) -> tuple[SettingsActionState, SettingsActionController]:
    state = SettingsActionState(
        active_config=active,
        explicit_overrides=dict(active.explicit_overrides),
        pending_config=pending,
    )
    return state, SettingsActionController(state)


def test_reload_failure_preserves_active_and_pending_settings(monkeypatch) -> None:
    active = _config()
    pending = _config(port=8123)
    state, controller = _controller(active, pending)

    def fail(_cls: type[ConsoleConfig], **_overrides: object) -> ConsoleConfig:
        raise ConsoleConfigurationError("invalid settings")

    monkeypatch.setattr(ConsoleConfig, "from_sources", classmethod(fail))

    result = controller.reload_configuration()

    assert result.error == "invalid settings"
    assert state.active_config is active
    assert state.pending_config is pending


def test_reload_without_changes_clears_pending_settings(monkeypatch) -> None:
    active = _config()
    state, controller = _controller(active, _config(port=8123))
    monkeypatch.setattr(ConsoleConfig, "from_sources", classmethod(lambda _cls, **_kw: active))

    result = controller.reload_configuration()

    assert result.changed_names == ()
    assert result.candidate is active
    assert state.pending_config is None


def test_reload_stages_valid_changes_without_mutating_active_config(monkeypatch) -> None:
    active = _config()
    pending = _config(port=8123)
    state, controller = _controller(active)
    monkeypatch.setattr(ConsoleConfig, "from_sources", classmethod(lambda _cls, **_kw: pending))

    result = controller.reload_configuration()

    assert "Console UI port" in result.changed_names
    assert state.active_config is active
    assert state.pending_config is pending


def test_cancelled_pending_apply_has_no_restart_side_effect() -> None:
    pending = _config(port=8123)
    state, controller = _controller(_config(), pending)
    restart_requests: list[ConsoleConfig] = []

    def confirm(_candidate: ConsoleConfig) -> bool:
        return False

    applied = controller.apply_pending_configuration(
        confirm=confirm,
        request_restart=restart_requests.append,
    )

    assert not applied
    assert state.pending_config is pending
    assert restart_requests == []
