# CodexBridge UI3 UI Version and V2 Shell Implementation Plan

> **For agentic workers:** Execute inline in the current checkout. Use test-driven development for each task and do not delegate.

**Goal:** Add persistent V1/V2 startup selection, shared runtime composition, and the smallest functional V2 shell for UI3.

**Architecture:** `console_entry` resolves `--ui-version` against the shared QSettings value and lazily loads only the selected view. A common runtime binding owns runtime service routing and timer wiring while each view supplies typed callbacks. V2 uses the same RuntimeController and shutdown path, with only health/readiness/exit timers active.

**Tech Stack:** Python, PySide6, QSettings, pytest, Windows PowerShell wrapper, Ruff, mypy.

**Spec:** TaskHub #645 comment #929; MainWindow extraction handoff comment #1051.

## Global Constraints

- Work only on `codex/console-v2-ui2-a` from base `b850f47e58158be301dcbcd1944e420c2fe29d7d`; preserve all pre-existing untracked assets.
- Keep worker/internal-runtime dispatch before GUI parsing/loading, and keep `console_entry` import free of PySide6.
- Select only one V1/V2 view, one QApplication, one ApiClient, one RuntimeController, and one RuntimeTimerCollection.
- Preserve V1 direct construction, injected fake dependencies, all current polling/SSE, settings, tray, restart, and managed-runtime behavior.
- V2 stays a shell with development placeholders; it does not start thread/workflow/usage polling or SSE.
- Do not change the 1490-line MainWindow policy. Make responsibility-driven extractions; report any remaining size work for UI4.
- Run tests through `scripts/test_windows.ps1`; do not run the full suite or visible desktop acceptance.
- Run isolated R5-B3 once against the final code; do not touch other running Bridge, Tunnel, or desktop investigation processes.
- Stage only UI3 plan, source, and test files; commit and push normally without merge, release, or production deployment.

## Review Focus

- Internal worker/runtime dispatch remains ahead of parsing and Qt loading; keep dedicated dispatch tests.
- CLI, valid saved value, invalid/missing value, and CLI-over-saved precedence remain deterministic; test using fake settings only.
- Lazy loading and startup failure never construct the unselected view or silently fall back to another view; test factory call counts and V2 failure.
- Runtime API results/errors, readiness, stop confirmation, generation keys, and restart argument routing remain on one shared path; test existing Runtime regressions and V2 observed status.
- V2 leaves unsupported polling/SSE stopped while preserving active Runtime health, SIGINT, close, and managed-only shutdown; test offscreen with fakes.

---

### Task 1: UI version selection and restart argument helpers

**Files:** Create `src/codex_bridge/console/common/ui_version.py`; test in `tests/test_console_entry.py` and `tests/test_console_ui_version_menu.py`.

**Interfaces:** `resolve_ui_version(cli_value, saved_value) -> Literal["v1", "v2"]`; `read_saved_ui_version(settings)`, `save_ui_version(settings, version) -> bool`, `strip_ui_version_arguments(arguments) -> list[str]`.

- [x] Write tests for CLI > valid saved value > v1, invalid saved value, explicit CLI not mutating settings, save failure, and both old-argument forms preserving unrelated order/values.
- [x] Run the tests and confirm expected failures.
- [x] Implement pure selection/argv helpers and injected QSettings-like read/write helpers without importing PySide6.
- [x] Run the tests and confirm pass, including QSettings `Status.NoError` and sync failure.

### Task 2: Selected-view startup and lazy factory resolution

**Files:** Modify `src/codex_bridge/console_entry.py` and `src/codex_bridge/console/common/application.py`; test startup contracts in `tests/test_console_entry.py`.

**Interfaces:** Keep `_load_gui()` as the V1 default helper; add selected-version loading, injectable settings factory, selected view resolution, and a V2 startup-error presenter. `ConsoleApplication` accepts the selected version and a lazy factory resolver while retaining explicit `main_window_factory` injection.

- [x] Test GUI parser forms/errors, worker/internal dispatch with `--ui-version`, selected factory laziness, one application/client/view, and V2 failure with no V1 fallback.
- [x] Run the tests and confirm expected failures.
- [x] Implement startup resolution after GUI argument parsing and load the selected factory only once.
- [x] Run the tests and confirm pass.

### Task 3: Shared Runtime service and timer binding

**Files:** Create `src/codex_bridge/console/common/runtime_binding.py`; refactor `src/codex_bridge/console/main_window.py` and `src/codex_bridge/console/timer_bootstrap.py`; test existing runtime/timer suites plus focused V2 binding tests.

**Interfaces:** `RuntimeBinding` routes JSON/control results to one `RuntimeController`; a typed timer callback port builds the existing collection for V1 or runtime-only activity for V2; the service factory installs Lifecycle, Observer, Readiness, StopConfirmation, Transition, ManagedRetry, and CodexProbe controllers on that RuntimeController.

- [x] Test common result/error/control routing and that runtime-only timer mode starts only health and signal polling while keeping TimerCollection ownership on RuntimeController.
- [x] Run the tests and confirm expected failures.
- [x] Move V1 service construction behind the common binding; retain existing V1 timer starts and aliases; add runtime-only mode without unsupported callbacks.
- [x] Run `test_console_timer_bootstrap`, `test_console_main_window_runtime`, and `test_console_main_window_regressions`.

### Task 4: Shared version menu and restart semantics

**Files:** Add `src/codex_bridge/console/common/ui_version.py`; modify V1/V2 settings menus and RuntimeController restart request; update `src/codex_bridge/console/locales/ja-JP.json`; test in `tests/test_console_ui_version_menu.py`, settings, and i18n suites.

**Interfaces:** The menu distinguishes running version from saved next-start version, saves before offering an immediate restart, leaves the current view intact on cancel, and reports QSettings persistence failure. Explicit version restart passes stripped argv to the shared RuntimeController; ordinary config restart keeps existing argv.

- [x] Test failed persistence leaves menu/current state intact; saved next-start choice survives declining restart; explicit restart strips only old version options in both forms; ordinary restart retains argv.
- [x] Run the tests and confirm expected failures.
- [x] Install the common helper in V1 and reuse it in V2; route restart requests through RuntimeController.
- [x] Run the focused settings/appearance/i18n/runtime tests.

### Task 5: Independent V2 shell and UI3 acceptance

**Files:** Create `src/codex_bridge/console/v2/main_window.py` and package initializer; add focused V2 UI/runtime tests and needed resource translations.

**Interfaces:** The shell receives shared settings, ApiClient, RuntimeController, and RuntimeBinding; it exposes thread/workflow placeholder pages, observed connection state, shared settings menu, tray/close, and V1 recovery instructions.

- [x] Test offscreen construction/show/page switching, one shared client/runtime/timer collection, observed ready status, SIGINT, external Bridge read-only behavior, and no unsupported polling/SSE.
- [x] Run tests and confirm expected failures.
- [x] Implement the minimal shell and bind its health/status and exit callbacks to shared Runtime.
- [x] Run the requested related Windows wrapper regressions, one isolated R5-B3 test, Ruff/format, mypy, compileall, and `git diff --check`.
- [x] Review MainWindow physical line count without changing its policy, then report the residual work for UI4: 1969 lines remain, 479 over the 1490 limit; V1 still owns thread/history/stream/composer, workflow, diagnostics, usage, and account view assembly.
- Delivery: commit and push the scoped UI3 changes on the current branch, then report TaskHub #645 as `review_pending`.

## Verification record

- Windows wrapper focused regression aggregate: **437 passed** (entry, UI version menu, V2 shell, timers, MainWindow/runtime, tray, profile readiness, settings, appearance/i18n, API dispatch, Runtime UI, Workflow, Composer).
- Isolated R5-B3 normal restart harness: **1 passed in 32.99s**; one run only.
- Ruff check/format, `mypy src`, `compileall -q src tests`, locale JSON parsing, and `git diff --check`: **passed**.
- MainWindow size sentinel: **1 failed as expected for the outstanding #1051 work** (`1969 > 1490`); threshold unchanged.
