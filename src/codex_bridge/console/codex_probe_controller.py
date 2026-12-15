from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .codex_resolver import CodexProbeDiagnostic
from .i18n import tr

if TYPE_CHECKING:
    from .common.runtime import RuntimeController


class CodexProbeController:
    """Own probe generations and the retry-only revalidation route."""

    def __init__(
        self,
        runtime: RuntimeController,
        *,
        update_start_button: Callable[[], None],
        sync_codex_update_controls: Callable[[], None],
        apply_probe_failure: Callable[[str], None] | None = None,
    ) -> None:
        self._runtime = runtime
        self._update_start_button = update_start_button
        self._sync_codex_update_controls = sync_codex_update_controls
        self._apply_probe_failure = apply_probe_failure
        self._generation = 0
        self._active: Any | None = None
        self._initial_failed = False
        self._probing = False

    def attach(self, probe: Any) -> None:
        self._generation += 1
        generation = self._generation
        self._active = probe
        self._probing = True
        probe.resolved.connect(lambda value: self._resolved(probe, generation, value))
        probe.failed.connect(lambda message: self._failed(probe, generation, message))
        if hasattr(probe, "diagnosticChanged"):
            probe.diagnosticChanged.connect(
                lambda diagnostic: self._diagnostic(probe, generation, diagnostic)
            )

    def retry_now(self, retry_existing: Any) -> None:
        runtime = self._runtime
        if runtime._closing:
            return
        bridge_ready = runtime._health_ok and runtime._bridge_ready and runtime._app_server_ready
        if runtime._codex_resolution is not None or bridge_ready:
            retry_existing()
            return
        if self._probing or not self._initial_failed:
            return
        probe = runtime._new_codex_probe()
        runtime.codex_probe = probe
        self._initial_failed = False
        runtime._set_codex_status(tr("Codex: checking"))
        self.attach(probe)
        probe.start()

    def _is_current(self, probe: Any, generation: int) -> bool:
        return (
            not self._runtime._closing and probe is self._active and generation == self._generation
        )

    def _resolved(self, probe: Any, generation: int, value: object) -> None:
        if self._is_current(probe, generation):
            self._probing = False
            self._runtime._apply_codex_resolution(value)  # type: ignore[arg-type]

    def _failed(self, probe: Any, generation: int, message: str) -> None:
        if self._is_current(probe, generation):
            self._probing = False
            self._initial_failed = True
            self.apply_failure()
            if self._apply_probe_failure is not None:
                self._apply_probe_failure(message)

    def _diagnostic(self, probe: Any, generation: int, diagnostic: CodexProbeDiagnostic) -> None:
        if self._is_current(probe, generation):
            parts = [tr("Reason: {p0}", p0=diagnostic.reason)]
            if diagnostic.candidate_source:
                parts.append(
                    tr(
                        "Candidate: {p0} ({p1})",
                        p0=diagnostic.candidate_path,
                        p1=diagnostic.candidate_source,
                    )
                )
            parts.append(tr("Stage: {p0}", p0=diagnostic.stage))
            if diagnostic.process_error is not None:
                parts.append(tr("Process error: {p0}", p0=diagnostic.process_error))
            if diagnostic.exit_code is not None:
                parts.append(tr("Exit code: {p0}", p0=diagnostic.exit_code))
            parts.append(tr("Timeout: {p0}s", p0=diagnostic.timeout_seconds))
            self._runtime._set_codex_status(
                self._runtime.session._codex_status_text or "", "\n".join(parts)
            )

    def apply_failure(self) -> None:
        runtime = self._runtime
        if runtime._closing:
            return
        runtime._codex_resolution = None
        diagnostic = getattr(self._active, "diagnostic", None)
        missing = diagnostic is None or diagnostic.reason == "no_candidate"
        runtime._set_codex_status(
            tr("Codex: not found") if missing else tr("Codex: version verification failed"),
        )
        self._update_start_button()
        self._sync_codex_update_controls()
