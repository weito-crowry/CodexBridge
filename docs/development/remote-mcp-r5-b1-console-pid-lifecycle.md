# Remote MCP R5-B1: Console PID and stop lifecycle

## Observed failure

The 2026-12-11 JST ordinary restart attempt was reported with Console PID 51820 and Bridge PID
57300. The authenticated shutdown request returned HTTP 202, and Bridge lifespan shutdown began.
After about 78.9 seconds, cleanup timed out in `runtime.workflow_manager`; outer cleanup then failed
after about 80.9 seconds. The inner Uvicorn reported listener shutdown errors, and the lifespan
exited as failed. Both configured ports were subsequently observed free. The Console kept issuing
`bridge.restart.requested` status-loss events without completing a launch. Restarting the Console
restored native MCP access. This path is distinct from the 2026-12-04 event; that incident's first
trigger remains unknown.

The accepted investigation identified three Console defects contributing to this failed
recovery: the PySide6 6.11.2 `QProcess` instance `startDetached()` overload returned only a bool,
so the managed PID was absent; shutdown-time health/status could still report ready; and a
synchronous rejected shutdown request could clear its pending marker before its failure callback
was consumed. When PID identity was absent, stop timing also fell back to 10 seconds rather than
using the configured R2 cleanup budget. The exact Workflow-manager await behind 78.9 seconds is
not established by this phase.

## B1 changes

- `BridgeRuntimeLauncher` uses `subprocess.Popen` with `shell=False`, detached Windows process
  flags, closed inherited descriptors, null stdin, and the existing append/rotation log paths. It
  returns the direct launch PID; `close()` releases the Console reference without terminating the
  detached child. Runtime environment, managed-config filtering, allowed roots, frozen-runtime
  behavior, and token secrecy are retained.
- The Bridge outer app and UI app share one lifecycle value for `starting`, `ready`, `stopping`,
  `failed`, and `stopped`. Authenticated shutdown moves to `stopping` before HTTP 202. Health and UI
  status remain reachable while reporting non-ready lifecycle state. A failed generation cannot
  be overwritten as ready later.
- Shutdown callbacks consume the pending request exactly once for synchronous rejection, callback
  failure, exception, success, and late duplicate results. Acknowledged shutdown is not canceled by
  stale ready polls. Stop confirmation retains its original deadline when a duplicate begin arrives.
- The stop budget uses the launch's resolved `shutdown_grace_seconds` and the B2-derived manager
  budget as `14 × grace + manager_budget + 10 seconds`, even when process identity is unavailable.
  Without identity, a free-port
  observation is logged as port release only; it does not prove that the old process exited, does
  not enable relaunch, and never permits a kill. Recovery remains terminal until an explicit retry
  or verified stop. Existing same-handle identity validation and foreign-process protection remain
  in force.

## Verification

The Windows native launcher regression executes the production `BridgeRuntimeLauncher`/Popen path
with an isolated helper child and temporary output paths. It reads the child PID, creation time,
and image identity, confirms redirected output and token-presence without logging the token,
confirms that `launcher.close()` leaves the detached child alive, then reaps only that fixture
child. The helper uses the base Python executable to avoid a venv redirector; a full packaged GUI
launch plus restart is not part of this test.

Console and server/UI regression runs cover lifecycle state responses, HTTP reachability during
stopping, synchronous request rejection, stale ready observations, configured grace when PID is
unknown, explicit retry, foreign/unknown listener protection, and the existing R1/R2/R3 paths.
The post-B1 live restart remains unrun.

Red/green evidence was recorded during implementation: before the launcher change,
`test_launcher_returns_pid_from_spawned_subprocess` returned `pid=None` instead of the fake spawn
PID; before the transition correction,
`test_synchronous_rejection_invokes_failure_callback_while_request_is_pending` observed the
request as no longer pending inside the failure callback; before deadline fencing,
`test_duplicate_begin_keeps_original_deadline_and_observations` showed that a duplicate begin
reset the existing stop-confirmation state. The Windows Popen child test and lifecycle endpoint
tests were added before their implementation and failed on the missing behavior, then passed after
the changes.

The following four exact-node failures were reproduced unchanged from the previously established
`origin/dev` baseline and remain unrelated to this change:

- `tests/test_console_main_window_history.py::test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh`
- `tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_new_generation_profile`
- `tests/test_console_profile_readiness.py::test_profile_install_succeeds_again_after_generation_advance`
- `tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_profile_after_new_generation_fails`

The consolidated 19-suite run completed with **384 passed** in 59.49 seconds. After the final
Windows fixture adjustment, the launcher unit plus native-child tests completed with **11 passed**
in 4.44 seconds. Ruff check passed; Ruff format reported 491 files already formatted; mypy passed
for 204 source files; compileall and `git diff --check` passed. The four listed baseline nodes were
run separately and failed with the same assertions already recorded for the baseline. The full
pytest suite was not rerun.

B2 now aligns the Workflow Manager, BridgeRuntime, and Console stop deadlines and bounds the
read-only ownership scan without weakening active-workflow ownership protection. The exact cause of
the observed 78.9-second wait and the first trigger of the 2026-12-04 incident remain unconfirmed;
see the [R5-B2 shutdown record](remote-mcp-r5-b2-workflow-shutdown.md).
