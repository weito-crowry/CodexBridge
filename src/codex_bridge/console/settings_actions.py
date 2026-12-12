from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any, cast

from .config import ConsoleConfig, ConsoleConfigurationError
from .i18n import tr


@dataclass
class SettingsActionState:
    active_config: ConsoleConfig
    explicit_overrides: Mapping[str, object]
    pending_config: ConsoleConfig | None = None


@dataclass(frozen=True)
class SettingsReloadResult:
    candidate: ConsoleConfig | None
    changed_names: tuple[str, ...] = ()
    error: str | None = None


class SettingsActionController:
    """Validate and stage configuration changes without owning Console widgets."""

    def __init__(self, state: SettingsActionState) -> None:
        self.state = state

    def active_config_path(self) -> Path | None:
        path = self.state.active_config.config_path
        if not path:
            return None
        return Path(path).expanduser()

    def settings_change_names(self, candidate: ConsoleConfig) -> tuple[str, ...]:
        display_names = {
            "host": tr("Host"),
            "codex_executable_source": tr("Codex Executable Source"),
            "tunnel_executable_source": tr("Tunnel Executable Source"),
            "allowed_roots": tr("Allowed roots"),
            "attachment_staging_directory": tr("Attachment staging directory"),
            "codex_executable": tr("Codex executable"),
            "config_mode": tr("Configuration source mode"),
            "config_path": tr("Configuration source path"),
            "port": tr("Console UI port"),
            "tunnel_executable": tr("Tunnel executable"),
            "tunnel_profile": tr("Tunnel profile"),
            "tunnel_profile_dir": tr("Tunnel profile directory"),
            "tunnel_profile_file": tr("Generated Tunnel profile path"),
            "tunnel_profile_settings": tr("Tunnel connection settings"),
        }
        changed: list[str] = []
        for item in dataclass_fields(self.state.active_config):
            if item.name == "explicit_overrides":
                continue
            if getattr(self.state.active_config, item.name) != getattr(candidate, item.name):
                changed.append(display_names.get(item.name, item.name.replace("_", " ").title()))
        return tuple(changed)

    def reload_configuration(self) -> SettingsReloadResult:
        explicit_overrides = cast(dict[str, Any], dict(self.state.explicit_overrides))
        try:
            candidate = ConsoleConfig.from_sources(**explicit_overrides)
        except ConsoleConfigurationError as exc:
            return SettingsReloadResult(candidate=None, error=str(exc))

        changed = self.settings_change_names(candidate)
        self.state.pending_config = candidate if changed else None
        return SettingsReloadResult(candidate=candidate, changed_names=changed)

    def apply_pending_configuration(
        self,
        *,
        confirm: Callable[[ConsoleConfig], bool],
        request_restart: Callable[[ConsoleConfig], None],
    ) -> bool:
        pending = self.state.pending_config
        if pending is None or not confirm(pending):
            return False
        request_restart(pending)
        return True
