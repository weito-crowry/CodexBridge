# Remote MCP R5-B3: Isolated Windows Console and Bridge restart

## Acceptance boundary

B3 exercises the ordinary managed restart in an isolated Windows process tree. It does not restart
the user's live Console or Bridge and does not inject a production fault. The Bridge source used by
the run was the unchanged runtime at `38888b12b443a0efe06c4ba016b26932e045bf34`; this commit adds
only the opt-in test and these records.

The test runs a real offscreen PySide `MainWindow` and real `ApiClient` in the pytest host process,
then uses the production `BridgeRuntimeLauncher` Popen path to launch the current venv's
`python.exe -m codex_bridge`. The Bridge uses real `create_app`, outer MCP Uvicorn, inner UI Uvicorn,
WorkflowWorkerManager, and Windows process-identity/listener observation. App Server is a local
stdio JSON-RPC fixture launched as a real `python.exe app-server --stdio` child through the
production `AppServerClient`; the MCP SDK performs real `git_status` calls against a temporary
local Git repository before and after restart.

The Codex resolution/update probes and Tunnel are fakes; GitHub MCP is disabled. No GitHub request,
PAT, App Server authentication, model request, live Bridge/Console/Tunnel/worker, production state,
or port 18000/18001 is used. The test is opt-in with `CODEX_BRIDGE_RUN_B3=1`. Each run directs
TEMP/TMP, APPDATA/LOCALAPPDATA, CODEX_HOME, QSettings, logs, caches, and pytest basetemp into a
unique short temporary root; pytest cache and Python bytecode are disabled. Failed-run logs are
retained. Successful-run artifacts are removed after the Console logger and owned child processes
are closed.

## Windows native result

The final opt-in run passed: **1 passed in 69.29 seconds**. The offscreen Console host was
`python.exe`, PID `89040`, creation time `134414125748155285` (100 ns units). It selected loopback
MCP port `53114` and UI port `53115` from the OS ephemeral range.

| Generation | Popen managed PID | Creation time (100 ns) | Listener child PID | Child creation time (100 ns) | Image |
| --- | ---: | ---: | ---: | ---: | --- |
| Old | 80704 | 134414125953186132 | 65836 | 134414125955419544 | `python.exe` |
| New | 31556 | 134414126283564900 | 74856 | 134414126284598535 | `python.exe` |

Windows process identity confirmed each listener child as a direct child of its corresponding
managed Popen PID. Both MCP and UI listeners belonged to that child. The test observed the old
process exit and both ports free before Console requested the replacement launch. Both Bridge
Popen processes exited naturally with code `0`; both listener children and both JSON-RPC fixture
children exited. Console returned HTTP `202` for restart and final stop, recorded two
launch identities and one successful stop-confirmed relaunch, and issued **0** termination and
**0** automatic-restart-loop requests.

The real MCP `git_status` probe succeeded before and after restart; each connection listed 26 tools.
The first restart took `27.504` seconds from the button action to ready. Its stop confirmation
lasted `1.533` seconds against a `72.5`-second deadline. With the default `G=3` seconds, B2 derives
manager budget `M=20.5` seconds, so the Console deadline is `14G + M + 10 = 72.5` seconds.

Both Workflow Manager shutdowns completed with `worker_count=0`, `run_count=0`,
`owned_turn_count=0`, and `timed_out=False`. Every logged stage was complete. The old/new ownership
scans took `0.0021`/`0.0231` seconds within their 3-second allowances; complete-stage durations
were `0.0045`/`0.0265` seconds within the 20.5-second manager budget. `thread_alive` was false for
the new generation and true in the old generation's scan-completion record; both Bridge processes
exited naturally after returning complete reports. This confirms the idle-workflow normal path.
Non-empty persisted ownership and SQLite-lock
timeout behavior remain covered by B2's separate real SQLite tests, not by this idle restart.

An actual installed Codex App Server was tried during harness calibration. One isolated run each
with `G=1` and `G=3` recorded `runtime.app_server` cleanup `TimeoutError` at approximately 1.01 and
3.01 seconds. The exact blocked sub-await was not identified, so those runs are not counted as
acceptance. The final B3 uses the local JSON-RPC subprocess fixture allowed by scope; real Codex App
Server shutdown remains for B4.

No packaged Console executable or actual Codex App Server shutdown was exercised in the accepted
fixture: the PySide Console UI ran inside the isolated pytest host and App Server was a local
JSON-RPC subprocess. No B3 test composes an injected R2 lifespan failure into R3 recovery; B3 covers
normal shutdown/relaunch only. The reported 2026-12-11 78.9-second wait and the first trigger of the
2026-12-04 incident remain unattributed.

## B4 operator acceptance

After review and user coordination, use the ordinary Console restart once while the reviewed
Bridge/Console build is idle and healthy:

1. Verify the running Bridge and Console build identity against the reviewed commit or packaged
   build. Confirm the effective MCP/UI endpoints and that no workflow turn is in progress.
2. Confirm one native MCP read and, if configured, one read-only GitHub MCP operation. Keep
   credentials and request content out of diagnostic output.
3. Use the normal Console Restart control. Do not inject a failure. Record the old/new managed PID,
   creation time, listener child PID where present, configured ports, HTTP shutdown status,
   Workflow Manager stage durations/completeness, process exit code, and Console relaunch result.
4. Confirm the old process exited and both endpoints were released before the new launch; confirm
   the new Bridge is ready and the native MCP read succeeds.
5. Review the Bridge and Console diagnostic events, correlating by managed PID, creation time,
   launch generation, endpoint, and timestamps. Preserve logs and report the observed result if
   shutdown or readiness does not complete.

R5-B4 live acceptance is **not run** by B3. Console-restart-crossing managed identity persistence
is not implemented; a foreign or unknown listener remains a visible conflict requiring manual
recovery. A cancellation-resistant OS operation still depends on external process supervision.
