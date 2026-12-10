# Remote MCP R0-R4 closeout and R5-A evidence

## Acceptance scope

| Phase | Isolated acceptance established | Remaining limit |
| --- | --- | --- |
| R0 | With MCP SDK 2.1.1 and the real `create_app`/Uvicorn/session-manager path, an injected SDK child failure reproduced a stopped session manager while the outer listener still returned `/mcp` 500 responses. | This proves the reproduced failure mode, not the first 2026-12-04 production trigger. |
| R1 | The remote provider owns long-lived SDK context enter/exit and reconnect in one owner task; actual SDK reconnect and cancellation/error paths have regression coverage. | The exact first production event remains unknown. |
| R2 | Lifespan failure requests outer Uvicorn exit before cleanup; cleanup stages are independently bounded and attempted, with errors and timeout categories logged. Real Uvicorn port-0 tests verify listener release after failure. | A cancellation-resistant OS operation or task may still require an external process supervisor to guarantee termination. |
| R3 | Console waits for the managed process and configured listeners, retries launch conflicts finitely, and can terminate only an identity-verified managed process after grace. Windows child-process/ephemeral-listener tests cover the launcher/listener PID split. | Managed identity is session-local. Console restart persistence is not implemented; an unowned/unknown port remains a visible conflict for manual recovery. |
| R4 | Existing structured events now expose the fields needed to join owner, lifespan, cleanup, and Console recovery observations. | There is no single incident ID shared across the Bridge and Console log files; use process identity and timestamps. |
| R5-B1 | The Console receives the detached Bridge PID directly from `subprocess.Popen`; UI readiness now follows the shared Bridge lifecycle, and stop/restart callbacks retain one pending generation through shutdown confirmation. | B3 verifies the isolated normal restart. The 78.9-second Workflow shutdown wait remains unattributed; live acceptance is B4. |
| R5-B2 | Workflow Manager and Bridge/Console shutdown budgets now share one derived manager allowance; persisted ownership verification runs in one read-only daemon scan with a finite wait and incomplete ownership blocks interrupts. The related isolated set passed 498 tests with one Windows permission skip. | B3 verifies idle ownership scan and normal shutdown/relaunch; non-empty ownership and SQLite-lock behavior remain separate B2 tests. The 2026-12-11 78.9-second cause remains unconfirmed. |
| R5-B3 | An opt-in Windows integration test passed with real Popen launch, PySide MainWindow/ApiClient, MCP and UI Uvicorn listeners, Workflow Manager, OS PID/port observation, a local JSON-RPC App Server child, and native MCP reads before and after a Console restart. | Live production restart and actual Codex App Server shutdown are not run in the accepted fixture. Active/non-empty workflow ownership is not part of the idle end-to-end run; Console restart identity persistence and the historical 78.9-second cause remain unresolved. |

The 2026-12-04 chain is not claimed as fully proven. Its first trigger and whether shutdown was
explicit remain unknown. The isolated R0 reproduction establishes one credible failure path, and
R1-R3 mitigate that path at their respective ownership boundaries.

## Diagnostic field audit

- Bridge lifespan and cleanup records include an ISO timestamp, Bridge `process_id`, phase/stage,
  error category, and cleanup duration. `bridge.outer.shutdown_request` distinguishes an explicit
  request from a lifespan failure phase and includes the process ID.
- `mcp.mount.*` records include Bridge `process_id`, `owner_generation`, and
  `connection_generation`; connect/owner outcome and reconnect state are retained. The generation
  fields had been filtered by the structured-log allowlist; the allowlist and type/value checks are
  now covered by `tests/test_logging.py`.
- Console recovery records include the Console PID, managed `bridge_pid`, process creation time,
  launch generation, effective MCP/UI endpoints, listener owner PIDs/states, recovery state,
  error category, grace, kill result, port release, and relaunch result.
- Bridge PID joins `server.py` and `mcp.mount.*` events; Console `bridge_pid` plus creation time and
  endpoint observations join Console recovery to that Bridge process. R1 owner/connection
  generations disambiguate changes within one Bridge process. Log timestamps are timezone-aware.
- The added fields contain no PAT, token, prompt, tool payload, or result payload. The regression
  checks reject arbitrary outcome strings and invalid generation/reconnect types and verify that
  payload fields remain absent.

No broader logging framework or routine-poll logging was added.

## R5-A isolated verification

The Windows native existing-environment wrapper was used. Each run redirected `TEMP`, `TMP`,
`APPDATA`, `LOCALAPPDATA`, Python/UV/Ruff caches, and pytest basetemp to a unique retained TEMP
directory. Pytest cache and bytecode were disabled. The Console test fixtures isolate QSettings,
usage history, process identity, and endpoint observations. No live Bridge, App Server, Console,
Tunnel, production config/database/log, production port 18000/18001, PAT, or live GitHub request was
used.

- R3/R2/R1 18 related suites plus Workflow manager and execution-target shutdown suites:
  **438 passed** in 48.34 seconds.
- R4 logging, R1 remote owner/provider, R2 server/Uvicorn, observability, and Console i18n follow-up:
  **181 passed** in 39.72 seconds.
- New retry and stale-callback regressions: **4 passed** in their focused run; they are also part of
  the 438-test run.
- Full suite was attempted once through `scripts/test_windows.ps1` with `--maxfail=4`: it stopped at
  23% after **1,235 passed, 3 skipped, 4 failed** in 152.28 seconds. The failures were the missing
  Japanese translation for `unknown endpoint owner` and three known R1 baseline failures. The
  translation was added and its exact coverage test passed. The full suite was not rerun.
- The known status-key test and three profile-generation tests were separately run by exact node
  ID. All four still fail with the same assertions recorded against tracked-only `origin/dev`
  `5de925b18a0978505376b7d6182c684336732c27` in the R1 record. These unrelated status/profile
  failures were not changed. The full-suite maxfail run stopped before the third profile test; that
  test was run separately and failed with its recorded readiness assertion.
- Ruff check and format check passed for tracked `src`, `tests`, and `scripts` (489 Python files);
  mypy passed for 203 source files; compileall and `git diff --check` passed.

The R1 real SDK reconnect, R2 real Uvicorn port-0 supervision, and R3 native Windows child/port-0
recovery are separate hermetic fixtures included in these runs. No single test chains an R2
lifespan failure directly into R3 Console recovery; no oversized composition fixture was added.

## R5-B4 live dogfood handoff

The first ordinary R5-B restart attempt failed before B1: the Console reported the Bridge connected and
App Server ready, then timed out waiting for stop; the UI continued to show restart-in-progress. The
Bridge log reported an explicit shutdown request, then a `runtime.workflow_manager` cleanup timeout
after about 78.9 seconds, followed by outer lifespan failure. Both configured ports were later
observed free. The Console log then repeated `bridge.restart.requested` without reaching a new launch.
Restarting the Console restored the connection. This was user-reported live evidence; no production
restart or fault injection was performed during B1.

R5-B1 fixes the confirmed PID and lifecycle-state causes, B2 aligns shutdown budgets, and B3 passes
the isolated real-process restart described in the [B3 record](remote-mcp-r5-b3-isolated-restart.md).
The exact historical Workflow-manager wait remains unknown. After ChatGPT review and user
coordination, perform one normal live acceptance without fault injection:

1. Start the Bridge and Console normally; verify health and one native MCP operation.
2. Perform a read-only GitHub MCP operation. Do not expose PAT or request contents in diagnostic
   output.
3. Use the ordinary Console restart path and verify that the managed process exits, configured
   endpoints are released, and Console starts the new process.
4. Review sanitized Bridge and Console logs. Correlate by Bridge PID, process creation time,
   launch generation, configured endpoints, timestamps, and the local MCP owner/connection
   generations.
5. Do not inject a deliberate fault into production. The half-dead lifecycle fault has isolated
   regression coverage; B4 checks ordinary operation and log quality only.

R5-B4 live restart is pending. R5-A and B3 are isolated acceptance, not live-runtime acceptance.
See [R5-B1 Console PID and stop lifecycle](remote-mcp-r5-b1-console-pid-lifecycle.md) for the
reported PID/lifecycle failure sequence, and [R5-B2 Workflow shutdown](remote-mcp-r5-b2-workflow-shutdown.md)
for the budget and ownership-scan contract.
