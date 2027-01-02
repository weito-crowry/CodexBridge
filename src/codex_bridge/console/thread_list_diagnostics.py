from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from codex_bridge.observability import ObservabilityLogger

THREAD_LIST_DIAGNOSTICS_ENV = "CODEX_BRIDGE_CONSOLE_ACTIVE_LIST_DIAGNOSTICS"


def console_thread_list_diagnostics_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    values = os.environ if environ is None else environ
    return values.get(THREAD_LIST_DIAGNOSTICS_ENV) == "1"


def new_thread_list_request_id() -> str | None:
    return uuid4().hex if console_thread_list_diagnostics_enabled() else None


def log_thread_list_diagnostic(
    phase: str,
    *,
    observer: ObservabilityLogger | None = None,
    **fields: Any,
) -> None:
    if not console_thread_list_diagnostics_enabled():
        return
    if observer is None:
        from codex_bridge.observability import get_observer

        observer = get_observer()
    record = getattr(observer, "console_thread_list_diagnostic", None)
    if callable(record):
        record(phase, **fields)
