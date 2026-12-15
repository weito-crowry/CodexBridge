# Console UI4-D Activity, Approval, and Execution Details Plan

**Scope:** TaskHub #668 under #646. Implement only UI4-D from the approved UI4 design (#930), split (#1074), and UI4-C acceptance (#1191), on `codex/console-v2-ui2-a` at base `2dad4366d23a1dd02034618791b8d1ef2bd389d3`.

## Decisions fixed by the approved specification

- Keep `ActivityState`, `ApprovalController`, `HistoryStreamCoordinator`, `ActivityPane`, `CommandOutputWidget`, and `ProcessMonitorWidget` as the state and display owners.
- V2 applies each validated status snapshot once through its single `ActivityPane`; current selected SSE events continue through `HistoryStreamCoordinator` and the existing notification handoff.
- Put the current pending request and its existing four decision controls in a compact fixed V2 workspace area. Keep execution details in a non-modal on-demand dialog, without duplicate decision controls.
- Share approval request and completion routing through a MainWindow-independent binding used by V1 and V2. Preserve V1 methods and widget API.
- Reset selected activity and pending approval on selection or Bridge generation changes. Keep last-good activity visible after status-read failure while disabling stale approval actions.
- Preserve C's snapshot-no-notification and live selected/global deduplication behavior. Do not alter C send/stop/draft/rename/copy/bulk behavior.

## Implementation steps

1. Add focused tests for common approval routing and stale in-flight invalidation, including all four existing decisions, one POST, ACK/resolved-event ordering, conflict refresh, failure feedback, and late response isolation.
2. Extract the approval-specific `control:approval:*` routing from `main_window_control_events.py` into a common binding. Keep V1's existing slots and route them through the binding; keep V2 runtime callbacks and route approval callbacks through the same binding.
3. Add V2 activity/approval/details regression tests. Connect the existing V2 `ActivityState` and one `ApprovalController` to one `ActivityPane`; use `SelectionReadBinding` and `HistoryStreamCoordinator` for validated snapshot/activity ingress. Wire approval-resolved observation, runtime synchronization, status-error invalidation, and exit cleanup.
4. Add a compact V2 pending-request widget and a non-modal execution-details dialog using the existing `ActivityPane` once. Keep unsupported approval methods and input requests display-only, hide the pending area when empty, and hide old-thread operations during draft/Workflow mode.
5. Run the Windows wrapper for the Activity, Approval, HistoryStream, V1, V2, notification, command-output, process-monitor, and composer regression set. Run targeted Ruff check/format, `mypy src`, compileall, locale JSON parsing, and `git diff --check`. Review only the named diff, stage only UI4-D files, commit and push normally, then report TaskHub #668 as `review_pending`.

## Out of scope

UI4-E integration/layout refinement, UI5 Workflow, UI6 adjacent features, UI7 full-suite/formal-EXE/visible-GUI acceptance, new APIs, and production Bridge/Codex use.
