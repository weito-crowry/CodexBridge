# Issue #117 — Console-managed Bridge slow startup

## Scope and evidence

This change fixes the Console-managed launch lifecycle when Bridge readiness takes
longer than the existing 10 second readiness deadline. It does not change Workflow
runtime behavior or the control API contract. No running Bridge, Console, worker,
turn, configuration, or operational state was stopped or modified for this work.

The supplied runtime log showed launch at `05:27:51.932`, MCP mount readiness at
`05:28:15.271`, Bridge/App Server readiness at `05:28:34.192`, a control shutdown
POST at `05:28:34.413`, and process exit at `05:29:04.276`. The shutdown request
followed readiness by 221 ms. This is consistent with the source-level failure
path below; the log itself is user-provided evidence, not a new runtime reproduction.

At the task start, the checkout was `codex/issue232-checkpoint-profiling` at
`37045196505324d54c6f54dffd2ac9a82d7db3c1`, based on the P4 preflight commit.
`origin/dev` was `11a841e7eabd0a94c0681615d6b6c4178286b8a8`.

## Cause

`BridgeReadinessCoordinator` used to stop polling at the 10 second deadline and
call `BridgeLifecycleController.on_launch_readiness_timeout`. That callback
cleared `_launch_in_progress` and `_bridge_transition`, then scheduled the
existing managed retry. Once those suppression flags were clear,
`BridgeRuntimeObserver` could treat two unavailable status observations as a
post-start connection loss and send a shutdown/restart request to the still-owned
Bridge process. A slow but healthy launch therefore crossed from “starting” into
the recovery path before it had ever become ready.

## Change

- The 10 second deadline is now a one-time soft timeout. The Console keeps the
  current launch generation, PID, control token, launch ownership and transition,
  displays the existing “may still be starting” status, and continues readiness
  polling.
- Readiness requests carry their launch generation. Normal health/status requests
  carry the Bridge generation. The dispatcher ignores stale-generation replies,
  so old failures cannot be applied to a later launch. Stop confirmation continues
  to receive its own health/status observations while closing a pending launch.
- A read-only Windows process identity check uses the existing process helper.
  The Console records the spawned PID's creation time and treats only a missing
  PID or a confirmed inactive/reused identity as a child exit. Missing PID,
  access denied, or an unverifiable identity remains “waiting”. Process identity
  is checked first at the readiness deadline and then at five-second intervals.
  A confirmed pre-ready exit releases launch ownership and enters the existing
  bounded managed retry path; the Console does not issue a shutdown to that PID.
- Late readiness follows the existing successful launch transition once, resetting
  loss/retry state and enabling the normal Console control path. Launch start,
  one-time soft timeout, late-ready and confirmed child exit use allowlisted
  lifecycle metadata only (generation and PID; no token or configuration data).

## Verification

The fake-process/Qt timer regression simulates the 10 second deadline and later
polls without real-time sleeping. It injects multiple stale generic status
failures and launch readiness failures after the soft timeout, verifies there is
no shutdown and only one spawn, and confirms the PID/token and transition remain
owned until late readiness. After readiness, the runtime returns to
`console_started`, the readiness timer stops, the loss counter is reset, and the
normal Bridge control predicate is available.

A separate isolated fake-process test confirms that a definite child exit clears
the owned identity and token and schedules the existing 2 second bounded retry.
An access-denied identity query remains in the waiting state. Existing focused
tests cover close/stop confirmation, explicit restart, post-ready loss recovery,
external Bridge ownership, Tunnel separation and generation filtering.

Focused command:

```powershell
uv run --no-sync pytest -q `
  tests/test_console_bridge_readiness.py `
  tests/test_console_bridge_lifecycle_actions.py `
  tests/test_console_bridge_runtime_observer.py `
  tests/test_console_bridge_managed_retry.py `
  tests/test_console_bridge_transition.py `
  tests/test_console_bridge_stop_confirmation.py `
  tests/test_console_api_result_dispatcher.py `
  tests/test_console_main_window_runtime.py `
  tests/test_console_process_lifecycle.py `
  tests/test_console_runtime_launcher.py `
  tests/test_console_runtime_ui.py `
  tests/test_observability.py
```

Result: **168 passed** in 14.32 seconds. `ruff check` passed on all 11 changed
Python files; `ruff format --check` reported all 11 formatted; `mypy src` found
no issues in 168 source files; `python -m compileall -q src tests scripts` and
`git diff --check` exited successfully. Full pytest and live Console/Bridge
restart were not run. The user will restart the Console-managed Bridge after
ChatGPT review; Issue #221 remains a separate unresolved Workflow worker startup
item.

## Runtime acceptance still pending

After reviewing this change, restart through Console management and confirm a
slow-start launch stays owned past 10 seconds, becomes ready without an automatic
shutdown, and exposes the normal authenticated Console control actions. Record
the runtime source SHA and logs. Do not use direct launch as a substitute for
Console control-plane acceptance.

## Post-review live restart observation — 2026-12-02

The operator reported restarting through Console management with checkout commit
`98fdd205a0878dea563f7ea7eb2723d6e2ffab44`. The current checkout HEAD is that
commit. The CodexBridge `local` target reported `available=true`.

The current Console process was PID `14616` (created 2026-12-02 08:53:22 JST).
Its safe lifecycle events record launch generation `1` at
`2026-12-01T23:53:39.482239Z`, soft timeout at `23:53:49.540244Z` and late-ready
at `23:54:01.079292Z`. Readiness was therefore observed 10.058 seconds after the
launch event and recovered 21.861 seconds after it. The same Console PID and
launch generation appear on the start, timeout and late-ready events.

The Console lifecycle event's `bridge_pid` field was absent. The Bridge
observability log records server PID `23256` starting at
`2026-12-01T23:53:42.331328Z`; its process creation time is 08:53:39 JST, and it
owns the loopback listeners on ports 18000 and 18001. Those timestamps and the
current listener owner correlate PID `23256` with the Console generation, but
the missing `bridge_pid` field means the event record does not directly bind
them. No shutdown or restart event was observed for this Console/Bridge process
after that start. Read-only requests to the UI API returned health `ok`, Bridge
`ready`, App Server `ready`, port `18001`.

The slow path is therefore observed after the operator-reported `98fdd20`
Console checkout. The UI API exposes no runtime source SHA, so process-level
source identity was not independently fingerprinted. The authenticated Workflow
control path was not exercised. The enabled
CodexBridge MCP tools expose target availability but no Workflow definition or
run operations. The Computer Use attempt to inspect the Console window returned
`Computer Use was not approved to use python`. No control token was read, printed
or extracted, and no unauthenticated Control API request was sent. This is a
tool-access limit; it does not establish that the Console's in-process token or
Control API is broken.
