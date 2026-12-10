# Remote MCP R3: Console-managed Bridge recovery

## Recovery contract

The Console resolves the MCP endpoint and UI endpoint from the effective `BridgeConfig` source;
`ConsoleConfig.port` supplies the UI port. Before a managed launch, it reads Windows TCP listener
ownership and refuses launch when an endpoint is foreign or cannot be observed. Windows uses
`GetExtendedTcpTable` owner-PID listener tables for IPv4 and IPv6. Other platforms retain the
existing `psutil` observation path for development and tests. The observation distinguishes free,
managed, foreign, and unknown endpoints and includes listener PIDs in the recovery status.

At detached launch, the Console captures the launch PID, creation time, image path when available,
launch generation, effective endpoints, and shutdown grace. Stop and restart first use the normal
authenticated control request. HTTP health/status failure does not prove shutdown: the Console
waits for the managed process to exit and both configured listener endpoints to be free.

The stop deadline is `14 × shutdown_grace_seconds + manager_budget + 10 seconds`. The 14 grace
intervals cover the R2 modeled `13 × grace + manager_budget` lifespan cleanup plus Uvicorn's
separate graceful-request interval; the additional 10 seconds is an explicit allowance for process
exit. If both HTTP checks
remain unavailable after that deadline, the Console may terminate only a process whose identity is
confirmed. The termination helper opens one Windows process handle and validates creation time,
image path when captured, and active state before `TerminateProcess`. A venv launcher may own the
Console-created parent PID while a direct child owns the listener; that child is eligible only when
the exact launch process identity and child parent PID are confirmed, the child creation time is
later than the launch process, and all listener owners resolve to that one child. The child image
is captured and revalidated on its own termination handle because venv launchers may start the
base Python executable. Unknown, reused, foreign, multiple-owner, or access-denied identities are
not terminated.

After forced termination, the Console allows at most 10 more seconds for process exit and listener
release. It relaunches only after process and both-port evidence confirm stop, and launch preflight
must also pass. A healthy HTTP response prevents forced termination. A failed kill, surviving
listener, or ambiguous process remains a visible recovery/port-conflict failure; retry does not
start another process while the previous managed generation is unresolved. Normal Tunnel stop order,
restart recovery, detached Bridge behavior, and workflow ownership remain unchanged.

Managed identity remains in the current Console session only. This phase does not persist PID
records across Console restarts. After a Console restart, a port conflict is reported with owner
PIDs; the Console will not assume an external Bridge is managed or kill it without the current
session's launch identity. A launcher and listener whose parent relationship cannot be verified
also remain a conflict. The 2026-12-04 production trigger remains unconfirmed.

## R2 rollback correction

UI-start rollback now marks App Server and final-answer resources complete independently and only
after successful cleanup. A failed rollback is retried in the later runtime shutdown phase. The
focused regression injects one App Server rollback failure, verifies that later retry occurs, and
verifies successful final-answer cleanup is not repeated.

## Verification evidence

The Windows native regression starts a temporary Python process on an OS-assigned port. It confirms
that the venv launch PID and listener PID can differ, discovers their direct parent relationship,
rejects a mismatched parent generation, terminates only the verified listener process, and confirms
the launcher exits and the ephemeral port stops accepting connections. The Console transition
regression uses fake process/listener adapters to verify the child-target path and that restart waits
for the old generation to exit and release its endpoint. The remaining Console transition cases use
port-0/process fakes and cover grace timing, HTTP availability, foreign listeners, configuration
changes, relaunch fencing, and recovery diagnostics. No live Bridge, Console, Tunnel, production
database/configuration, or production port is used for acceptance. Live R5 dogfood remains unrun.

Final related verification used:

```powershell
uv run python -B -m pytest -q -p no:cacheprovider tests/test_console_main_window_runtime.py tests/test_console_bridge_process_recovery.py tests/test_console_bridge_stop_confirmation.py tests/test_console_bridge_runtime_observer.py tests/test_console_bridge_lifecycle_actions.py tests/test_console_runtime_ui.py tests/test_console_bridge_transition.py tests/test_console_bridge_managed_retry.py tests/test_console_runtime_launcher.py tests/test_console_tray_controller.py tests/test_console_process_lifecycle.py tests/test_console_process_inspection.py tests/test_server.py tests/test_ui_server.py tests/test_mcp_remote_owner_lifecycle.py tests/test_mcp_remote.py tests/test_mcp_router.py tests/test_observability.py
```

Result: 355 passed. `uv run ruff check src tests scripts`,
`uv run ruff format --check src tests scripts`, `uv run mypy src --no-incremental` (203 source
files), `python -B -m compileall -q src tests scripts` with bytecode directed to TEMP, and
`git diff --check` all passed. The full pytest suite was not run; known unrelated Console failures
from the prior R1/R2 record were not changed or reclassified.

## R3 review follow-up and R5-A (2026-12-11)

Automatic recovery now stays terminal after a managed stop failure. Further failed status polls do
not issue another shutdown, reset the stop grace, or repeat a kill. They may perform read-only
process/listener checks; if the managed PID exits and both configured endpoints are free, the
existing pending stop/restart action can complete. A late shutdown failure callback is ignored
unless a shutdown request is still pending, so it cannot restart an active stop confirmation.

Launch preflight conflicts use the existing finite 2/5/10-second retry coordinator. The conflict
state and last observed owner PID remain visible through ordinary polls. After retries are exhausted,
the explicit Retry action performs a new endpoint observation; a released endpoint can then launch.
A newly healthy external Bridge still follows the existing external ownership path. The Japanese
catalog now includes the R3 `unknown endpoint owner` message.

New focused regressions cover repeated poll after terminal stop failure, no repeated termination,
natural process exit and pending restart, finite conflict retries plus explicit retry, and a stale
shutdown failure callback. The R3 Windows child/ephemeral-listener process recovery test remains in
the run. The Windows wrapper run of the original 18 suites plus
`test_workflows_manager.py` and `test_execution_targets.py` completed with **438 passed** in
48.34 seconds. It included the R1 real SDK reconnect test, R2 real Uvicorn port-0 tests, and R3
Windows native child/port-0 recovery test as separate fixtures; it did not compose an injected R2
lifespan fault into one live-console recovery fixture. The isolated end-to-end normal restart is
recorded in [R5-B3](remote-mcp-r5-b3-isolated-restart.md); live R5-B4 dogfood is still unrun.

See [R0-R4 closeout and R5-A evidence](remote-mcp-r0-r4-r5a-closeout.md) for the diagnostic
field audit, full-suite failure names, updated static checks, remaining constraints, and R5-B steps.
