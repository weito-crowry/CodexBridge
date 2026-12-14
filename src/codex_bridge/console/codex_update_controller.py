from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .codex_resolver import CodexResolution
from .codex_updates import CodexUpdateInfo, parse_codex_update_info
from .i18n import tr


class CodexUpdateProbePort(Protocol):
    def check_for_updates(self, resolution: CodexResolution) -> bool: ...

    def update(self, resolution: CodexResolution) -> bool: ...


class CodexUpdateTimerPort(Protocol):
    def isActive(self) -> bool: ...

    def start(self) -> None: ...


@dataclass(frozen=True)
class CodexUpdatePresentation:
    latest_version: str
    status_text: str
    message: str
    banner_text: str
    banner_visible: bool
    check_enabled: bool
    update_enabled: bool


@dataclass(frozen=True)
class CodexUpdatePorts:
    probe: CodexUpdateProbePort
    is_closing: Callable[[], bool]
    is_ready: Callable[[], bool]
    resolution: Callable[[], CodexResolution | None]
    auto_timer: Callable[[], CodexUpdateTimerPort]
    render: Callable[[CodexUpdatePresentation], None]
    confirm_install: Callable[[CodexUpdateInfo, CodexResolution], bool]


class CodexUpdateController:
    def __init__(self, ports: CodexUpdatePorts) -> None:
        self._ports = ports
        self._codex_update_info: CodexUpdateInfo | None = None
        self._info_resolution: CodexResolution | None = None
        self._check_resolution: CodexResolution | None = None
        self._update_resolution: CodexResolution | None = None
        self._discard_next_check_result = False
        self._codex_update_busy = False
        self._codex_update_auto_check_started = False
        self._decision_generation = 0
        self._latest_version = tr("Not checked")
        self._status_text = tr("Not checked")
        self._message = ""
        self._banner_text = ""
        self._banner_visible = False
        self.sync_codex_update_controls()

    @property
    def auto_check_started(self) -> bool:
        return self._codex_update_auto_check_started

    @property
    def update_available_but_not_installable(self) -> bool:
        info = self._codex_update_info
        return info is not None and info.update_available and not info.can_update

    def _can_check(self) -> bool:
        return not self._ports.is_closing() and self._ports.resolution() is not None

    def _can_install(self) -> bool:
        info = self._codex_update_info
        return (
            not self._ports.is_closing()
            and self._ports.resolution() is not None
            and self._info_resolution == self._ports.resolution()
            and not self._codex_update_busy
            and info is not None
            and info.can_update
        )

    def sync_codex_update_controls(self) -> None:
        self._ports.render(
            CodexUpdatePresentation(
                latest_version=self._latest_version,
                status_text=self._status_text,
                message=self._message,
                banner_text=self._banner_text,
                banner_visible=self._banner_visible,
                check_enabled=self._can_check() and not self._codex_update_busy,
                update_enabled=self._can_install(),
            )
        )

    def schedule_codex_update_auto_check(self) -> None:
        timer = self._ports.auto_timer()
        if (
            self._ports.is_closing()
            or self._codex_update_auto_check_started
            or not self._ports.is_ready()
            or self._ports.resolution() is None
        ):
            return
        if not timer.isActive():
            timer.start()

    def on_codex_update_auto_timeout(self) -> None:
        if self._codex_update_auto_check_started:
            return
        if not self._ports.is_ready() or self._ports.resolution() is None:
            return
        self._codex_update_auto_check_started = True
        self.check_codex_updates()

    def apply_codex_update_busy(self, busy: bool) -> None:
        if self._ports.is_closing():
            return
        if busy != self._codex_update_busy:
            self._decision_generation += 1
        self._codex_update_busy = busy
        self.sync_codex_update_controls()

    def check_codex_updates(self) -> None:
        resolution = self._ports.resolution()
        if not self._can_check() or resolution is None or self._codex_update_busy:
            return
        self._codex_update_busy = True
        self._check_resolution = resolution
        self._discard_next_check_result = False
        self._decision_generation += 1
        self._status_text = tr("Checking…")
        self._message = ""
        self.sync_codex_update_controls()
        try:
            accepted = self._ports.probe.check_for_updates(resolution)
        except Exception:
            accepted = False
        if not accepted:
            self.apply_codex_update_check_error(tr("Codex update check failed"))

    def apply_codex_update_check(self, payload: object) -> None:
        resolution = self._ports.resolution()
        if self._ports.is_closing() or resolution is None:
            return
        if self._discard_next_check_result or (
            self._check_resolution is not None and resolution != self._check_resolution
        ):
            self._reset_for_current_resolution()
            return
        self._check_resolution = None
        info = (
            payload
            if isinstance(payload, CodexUpdateInfo)
            else parse_codex_update_info(payload, current_version=resolution.version or "")
        )
        if info.current_version != (resolution.version or ""):
            self._reset_for_current_resolution()
            return
        if info != self._codex_update_info:
            self._decision_generation += 1
        self._codex_update_info = info
        self._info_resolution = resolution
        self._latest_version = info.latest_version or tr("Unavailable")
        self._status_text = tr(info.display_status)
        self._message = (
            tr("Last checked: {p0}", p0=info.last_checked_at) if info.last_checked_at else ""
        )
        self._banner_text = tr("↑ Codex update available") if info.update_available else ""
        self._banner_visible = info.update_available
        self.sync_codex_update_controls()

    def apply_codex_update_check_error(self, message: str) -> None:
        if self._ports.is_closing():
            return
        resolution = self._ports.resolution()
        if self._discard_next_check_result or (
            self._check_resolution is not None and resolution != self._check_resolution
        ):
            self._reset_for_current_resolution()
            return
        self._check_resolution = None
        self._decision_generation += 1
        self._codex_update_busy = False
        self._codex_update_info = None
        self._info_resolution = None
        self._latest_version = tr("Unavailable")
        self._status_text = tr("Unavailable")
        self._message = message
        self._banner_text = ""
        self._banner_visible = False
        self.sync_codex_update_controls()

    def invalidate_for_resolution_change(self, *, available: bool) -> None:
        if self._ports.is_closing():
            return
        if self._check_resolution is not None:
            self._discard_next_check_result = True
            self._check_resolution = None
        self._decision_generation += 1
        self._codex_update_info = None
        self._info_resolution = None
        status = tr("Not checked") if available else tr("Unavailable")
        self._latest_version = status
        self._status_text = status
        self._message = ""
        self._banner_text = ""
        self._banner_visible = False
        self.sync_codex_update_controls()

    def _reset_for_current_resolution(self) -> None:
        self._check_resolution = None
        self._discard_next_check_result = False
        self._codex_update_info = None
        self._info_resolution = None
        resolution = self._ports.resolution()
        status = tr("Not checked") if resolution is not None else tr("Unavailable")
        self._latest_version = status
        self._status_text = status
        self._message = ""
        self._banner_text = ""
        self._banner_visible = False
        self._codex_update_busy = False
        self._decision_generation += 1
        self.sync_codex_update_controls()

    def update_codex(self) -> None:
        resolution = self._ports.resolution()
        info = self._codex_update_info
        if not self._can_install() or resolution is None or info is None:
            return
        decision_generation = self._decision_generation
        if not self._ports.confirm_install(info, resolution):
            return

        current_resolution = self._ports.resolution()
        if (
            self._ports.is_closing()
            or current_resolution is None
            or current_resolution != resolution
            or self._info_resolution != resolution
            or self._codex_update_info != info
            or self._codex_update_busy
            or self._decision_generation != decision_generation
        ):
            self.sync_codex_update_controls()
            return

        self._codex_update_busy = True
        self._update_resolution = resolution
        self._decision_generation += 1
        self._status_text = tr("Updating…")
        self._message = ""
        self.sync_codex_update_controls()
        try:
            accepted = self._ports.probe.update(resolution)
        except Exception:
            accepted = False
        if not accepted:
            self.apply_codex_update_failure(tr("Codex update failed"))

    def apply_codex_update_success(self) -> None:
        if self._ports.is_closing():
            return
        if (
            self._update_resolution is not None
            and self._ports.resolution() != self._update_resolution
        ):
            self._update_resolution = None
            self._reset_for_current_resolution()
            return
        self._update_resolution = None
        self._decision_generation += 1
        self._codex_update_busy = False
        self._codex_update_info = None
        self._info_resolution = None
        self._status_text = tr("Update completed; restart required")
        self._message = ""
        self._banner_text = ""
        self._banner_visible = False
        self.sync_codex_update_controls()

    def apply_codex_update_failure(self, message: str) -> None:
        if self._ports.is_closing():
            return
        if (
            self._update_resolution is not None
            and self._ports.resolution() != self._update_resolution
        ):
            self._update_resolution = None
            self._reset_for_current_resolution()
            return
        self._update_resolution = None
        self._decision_generation += 1
        self._codex_update_busy = False
        self._status_text = tr("Update failed")
        self._message = message
        self.sync_codex_update_controls()
