from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .api_error_presentation import format_api_error
from .i18n import tr
from .usage import (
    CodexUsage,
    format_codex_usage,
    format_codex_usage_detail,
    format_codex_usage_tooltip,
    parse_codex_usage,
    usage_level,
)
from .usage_history import UsageHistorySample


class UsageSampleRecorder(Protocol):
    def __call__(
        self,
        usage: CodexUsage,
        *,
        captured_at_epoch: float,
        database_path: Path | None,
    ) -> UsageHistorySample | None: ...


class UsageHistoryWindowPort(Protocol):
    def isVisible(self) -> bool: ...

    def refresh(self, *, rolling: bool = False) -> None: ...


@dataclass(frozen=True)
class UsagePresentation:
    status_text: str
    tooltip: str
    detail: str
    level: str


@dataclass(frozen=True)
class UsagePresentationPorts:
    render: Callable[[UsagePresentation], None]
    history_database_path: Callable[[], Path | None]
    history_window: Callable[[], UsageHistoryWindowPort | None]


class UsagePresentationController:
    def __init__(self, ports: UsagePresentationPorts) -> None:
        self._ports = ports
        self.usage = CodexUsage()
        self.refresh_error: str | None = None

    def apply_usage(self, payload: object) -> None:
        self.usage = parse_codex_usage(payload)
        self.refresh_error = None
        self.render_usage_status()

    def apply_usage_failure(self, message: str) -> None:
        bounded_message = " ".join(message.split())[:256]
        self.refresh_error = (
            format_api_error(bounded_message) if bounded_message else tr("request failed")
        )
        self.render_usage_status()

    def render_usage_status(self) -> None:
        status_text = format_codex_usage(self.usage)
        tooltip = format_codex_usage_tooltip(self.usage)
        detail = format_codex_usage_detail(self.usage)
        if self.refresh_error is not None:
            failure_detail = tr("Refresh failed: {p0}", p0=self.refresh_error)
            status_text += tr(" · refresh failed")
            tooltip += f"\n{failure_detail}"
            detail += f"\n{failure_detail}"
        self._ports.render(
            UsagePresentation(
                status_text=status_text,
                tooltip=tooltip,
                detail=detail,
                level=usage_level(self.usage),
            )
        )

    def record_usage_history(
        self,
        *,
        captured_at_epoch: float,
        record_sample: UsageSampleRecorder,
    ) -> None:
        try:
            sample = record_sample(
                self.usage,
                captured_at_epoch=captured_at_epoch,
                database_path=self._ports.history_database_path(),
            )
        except (OSError, sqlite3.Error):
            return
        history_window = self._ports.history_window()
        if sample is not None and history_window is not None and history_window.isVisible():
            history_window.refresh(rolling=True)
