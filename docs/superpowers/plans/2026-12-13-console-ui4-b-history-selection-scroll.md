# Console UI4-B History, Selection, and Floating Scroll Implementation Plan

> **For agentic workers:** Execute inline in the current Windows checkout. Use test-driven development for each behavior and do not delegate.

**Goal:** Connect V2 thread selection to the existing shared history/session pipeline and display the conversation with an opt-in floating jump-to-newest control.

**Architecture:** Reuse `ThreadSession`, `ThreadSelectionController`, `HistoryRequestCoordinator`, `HistoryStreamCoordinator`, `SelectionResultController`, `HistoryTimelineState`, and `HistoryPane`. Extract a small typed selected-read binding so V1 and V2 share detail/status requests and reject stale Bridge-generation results. V2 owns its own history UI and never creates or subclasses the V1 MainWindow.

**Tech Stack:** Python, PySide6, pytest, the Windows PowerShell test wrapper, Ruff, mypy.

**Spec:** Current UI4-B request; design #930, split #1074, and UI4-A acceptance #1114.

## Global Constraints

- Work on `codex/console-v2-ui2-a` from base `631408c70e29c57a5fde2f598544b79f6e3a36cf`; preserve all pre-existing untracked assets.
- Keep selection identity in the existing `ThreadSession`; only a different selected ID advances its generation.
- Keep the current selection reset order, API paths, selection keys, query values, cursor behavior, debounce, reconnect delay, and shutdown order.
- V2 must not create/use the V1 MainWindow. Keep V1 default display behavior and the current `HistoryPane` constructor behavior.
- Do not add API/core/schema changes, POSTs, Composer/rename/copy/bulk actions, Activity detail/approval actions, or usage polling.
- Do not run the full suite or GUI/EXE acceptance; use scoped Windows-wrapper tests and requested static checks.

## Review Focus

- Same-ID click/current-item/activation notifications: one generation and one read sequence; a different ID resets once.
- Initial no-selection, filtered or missing list rows, and external-candidate disappearance: selected ID and history remain stable.
- Bridge generation changes and late detail/status/items/activity: stale data is discarded while current selection refreshes without resetting history.
- Live refresh, older-page cursor/merge, hidden Workflow mode, and return to Thread mode: loaded history and the selected stream remain intact.
- Floating control: only shown with scrollable non-bottom content; viewport geometry, user scroll, older prepend, mode change, click, and late restore preserve the expected position.

---

### Task 1: Shared selected-read binding and V2 selection pipeline

**Files:** Create `src/codex_bridge/console/selection_read_binding.py`; modify `src/codex_bridge/console/thread_interactions.py`, `src/codex_bridge/console/history_results.py`, `src/codex_bridge/console/api_result_dispatcher.py`, and `src/codex_bridge/console/v2/main_window.py`; test `tests/test_console_selection_read_binding.py`, `tests/test_console_thread_selection.py`, `tests/test_console_selection_results.py`, and `tests/test_console_v2_main_window.py`.

**Interfaces:** The binding wraps selected `get_json` calls, records `(selection_generation, bridge_generation)` by existing request key, exposes `request_snapshot(generation, request_history_snapshot)`, `request_selected_status()`, `is_current_response(key)`, `finish_response(key)`, and `abort_selection_requests()`. V1 compatibility methods delegate to it. V2 composes the existing history coordinators and connects the existing selected status, history refresh, and stream retry timers once.

- [x] Test and verify same-ID selection is a no-op, a different ID preserves the established reset order, and stale Bridge-generation reads are rejected.
- [x] Implement the binding and thin V1 delegates; keep the API key/path/query contract unchanged.
- [x] Connect V2 result/error routing, detail/status/turns/items, selected SSE, notification dedupe, and shutdown cleanup; add offscreen tests for initial no-selection, duplicate notices, stale results, list disappearance, hidden mode, and exact request order.
- [x] Run the focused Windows-wrapper tests and record counts.

### Task 2: V2-only conversation viewport and floating newest control

**Files:** Modify `src/codex_bridge/console/widgets.py` and `src/codex_bridge/console/locales/ja-JP.json`; test `tests/test_console_conversation.py` and `tests/test_console_history_incremental.py`.

**Interfaces:** Add opt-in `HistoryPane` options for a centered content width and floating newest button; defaults retain V1 behavior. The button is an overlay child of the viewport, follows viewport/range/value/render events, and cancels stale scroll restoration when clicked.

- [x] Add failing offscreen checks for visibility, positioning, accessibility, click-to-follow, restore cancellation, and unchanged V1 default behavior.
- [x] Implement the opt-in overlay and translated accessible labels without adding a layout item or scroll-content row.
- [x] Verify live updates while reading, older prepend anchors, mode changes, empty/loading states, and viewport resize.

### Task 3: V2 history presentation and stable projection

**Files:** Modify `src/codex_bridge/console/v2/main_window.py` and the smallest applicable tests in `tests/test_console_v2_main_window.py`.

**Interfaces:** Render the existing `HistoryTimelineState.render()` projection through `HistoryPane`; keep Conversation, Details, Messages, execution details, Markdown, images, attachments, copy, turn metadata, and older-page controls. Keep initial/read/empty/error/last-good/live-error states distinct; hide Activity controls until D.

- [x] Test user/Codex history rendering, detail fallback, empty and failed reads, retained last-good content, metadata, history modes, older cursor/merge/refresh, and notification dedupe.
- [x] Replace the V2 placeholder and connect the shared selection/history projection without adding selection resets on page switches.
- [x] Verify V2-only layout/style scoping and no unsupported write controls.

### Task 4: Scoped verification and handoff

**Files:** No additional production files beyond Tasks 1–3; update this plan's verification record.

- [x] Run the specified V1 history/selection/stream/runtime regressions and V2 offscreen cases through `scripts/test_windows.ps1`.
- [x] Run scoped Ruff check/format, `mypy src`, compileall, locale JSON parsing, and `git diff --check`.
- [x] Review the full diff, report MainWindow line count and protected untracked state, stage only UI4-B files, commit and push normally, then report TaskHub #666 as `review_pending`.
- [x] Do not run UI7 full-suite/EXE/visible GUI acceptance or begin C/D/E/UI5/UI6.

### Verification Record

- Windows wrapper: 23 targeted files, 383 tests passed. The updated V2 main-window file passed 22 tests; the final floating prepend behavior also passed its focused V2 test and the full 47-test V1 widgets file.
- Static checks: scoped Ruff check and format check passed; `uv run mypy src` reported no issues in 227 source files; `uv run python -m compileall -q src tests` passed; Python's standard `json` parser accepted `ja-JP.json`; `git diff --check` passed (Git emitted only line-ending normalization warnings).
- UI7 full suite, formal EXE, and visible GUI acceptance remain out of scope for UI4-B.
- MainWindow source counts at handoff: V1 1,985 lines; V2 1,276 lines.
