# Remote MCP R5-B2: Workflow shutdown budget and ownership scan

## Scope and incident evidence

B2 addresses only the Workflow Manager cleanup timeout seen during the reported 2026-12-11 JST
ordinary restart. The observed `runtime.workflow_manager` cleanup took about 78.9 seconds and
timed out; `lifespan.runtime` later timed out at about 80.9 seconds. Workflow ownership was
reported unknown, while both configured listener ports were later observed free. The exact await,
database state, and shutdown grace used by that live process were not established. B2 adds stage
timing to identify the next occurrence; it does not claim the historical 78.9 seconds is explained.
The first trigger of the 2026-12-04 incident also remains unknown.

## Budget contract

For worker graceful wait `W` and configured shutdown grace `G`, the manager allowance is:

`M = W + 1 + 1 + 1 + 10.5 + max(35, G) + 2 seconds`.

The terms are the existing graceful worker wait, fixed 1-second terminate wait, 1-second kill wait,
lifecycle synchronous drain, lifecycle write drain, ownership scan allowance, and a 2-second
coordination margin. The
normal defaults are `W=2` and `G=3`, so the manager budget is 52.5 seconds, including the 35-second
scan allowance and 2-second margin. Existing worker wait and lifecycle drain behavior remains
unchanged; each stage proceeds early when its work finishes early.

The BridgeRuntime allowance replaces its former one grace-sized Workflow Manager slot:
`8 × G + M` (76.5 seconds at the defaults). The Console stop-confirmation deadline likewise
replaces one of its former 15 grace slots and retains the 10-second process-exit allowance:
`14 × G + M + 10` (104.5 seconds at the defaults). For `G=7`, `W=0.5`, the derived values are
`M=51`, BridgeRuntime `107`, and Console stop confirmation `159` seconds. The outer lifespan
model is `13 × G + M`, with Uvicorn's separate active-request graceful wait still `G`.

The 35-second scan allowance is based on the B4 read-only measurement: 8 of 20 historical request
rows were processed in 11.65 seconds after a 3.4-second scan prelude. Linear extrapolation is
about 32.5 seconds; this allowance is provisional until the next B4 live shutdown confirms a
complete scan. The manager reserves the configured scan allowance after worker and lifecycle drain, then keeps
the 2-second margin for report delivery and stage completion. BridgeRuntime uses the same manager
budget for its Workflow Manager stage. This aligns the independent manager task and outer stage
deadline: a caller cancellation leaves the shared manager task running, while the scan deadline
ends before the outer stage deadline.

## Ownership scan and interrupt behavior

Shutdown captures immutable run paths/liveness and allowed roots after acquiring the lifecycle
lock, then runs the existing legacy, strict v2/v3, Codex job, Agent, and D6 ownership verification
as one read-only daemon thread. SQLite connections are opened and closed on that thread. Shutdown
connections cap busy waits by the remaining scan budget and install SQLite progress callbacks
where available; ordinary request-time read/write timeouts are unchanged. The scan checks its
monotonic deadline and cancellation event between request pages, runs, and ownership boundaries.

The manager starts one scan per shutdown task. A timeout preserves already observed owned turns,
marks `ownership_complete=False`, signals cooperative cancellation, and discards any late result.
The late thread cannot change the cached report, manager records, interrupts, or databases. A blocked
filesystem or OS operation, or a nested strict verifier with its existing short bounded SQLite
timeout, may leave the daemon thread alive briefly. It does not hold the event loop and the process
does not join it during `asyncio.run` teardown. There is no guarantee to stop an uninterruptible OS
call; the thread is read-only and cannot delay subsequent cleanup or process exit.

BridgeRuntime skips all active-turn interrupts whenever worker shutdown, lifecycle drain, or
ownership verification is incomplete, even if partial known turns are available. It still attempts
UI, account-auth, App Server, and final-answer cleanup, then reports shutdown failure. Worker stop
failure, lifecycle write/drain failure, and ownership scan failure are logged as separate stages.
No worker termination or database ownership/recovery semantics were changed.

## Verification

The isolated regression set covers shared default/non-default budget calculations, the real SQLite
exclusive-lock path with a live event-loop heartbeat, a deliberately blocked read-only scan and late
result, cancellation plus a second caller sharing the same shutdown task, no adoption of late
ownership, worker termination stages, durable request ownership, strict Agent/D6 readers, and
BridgeRuntime's unknown-ownership interrupt skip with later cleanup. Tests use the existing Windows
venv, a unique temporary environment, and temporary state only. No live Bridge/Console/App Server/
Tunnel/worker, production database/config/log, port 18000/18001, PAT, or GitHub request is used.

For an actual SQLite exclusive-lock sample with `G=0.1`, worker wait `W=0.05`, and 0.1-second scan
allowance, shutdown returned in 122.6 ms. The event loop heartbeat advanced 9 ticks; the report was
incomplete with `persisted workflow ownership scan timed out`; the structured scan record measured
117.8 ms, recorded a 0.1-second budget and `thread_alive=True`. After releasing the fixture lock,
the daemon thread exited before its 2-second observation limit. The late result was not adopted.

The 22 related workflow, server/UI, Console lifecycle, MCP owner/router, observability, and execution
target suites completed with **498 passed, 1 skipped** in 426.47 seconds. The skip is the existing
Windows symlink-permission case. A first attempt used an unnecessarily long temporary root and hit
Windows path-length failures inside nested Codex job working-directory fixtures; the same related
set was rerun with a short isolated `TEMP` and explicit `--basetemp`, and completed as reported.
After the final non-default terminate-wait and logged-budget corrections, the focused B2
budget/scan/server/logging/Console timeout set completed with **15 passed**. Ruff check passed;
Ruff format reported 493 files already formatted; mypy passed for 205 source files; compileall and
`git diff --check` passed.

R1's real SDK reconnect, R2's real Uvicorn port-0 failure supervision, and R3's Windows child and
port-0 process identity checks remain separate isolated fixtures. The later B3 record now covers
an end-to-end normal Console restart with real Popen, both Bridge listeners, Workflow Manager,
Windows PID/port observation, and a local JSON-RPC App Server child; live acceptance is deferred to B4. The
four known Console baseline nodes were rerun and still fail with the same
recorded assertions: the health-poll request keys and three profile-generation readiness cases.
They are unchanged by B2 and are listed in [the B1 record](remote-mcp-r5-b1-console-pid-lifecycle.md).
The full pytest suite was not run.

The exact `78.9`-second attribution remains unknown. See the [B3 isolated restart
record](remote-mcp-r5-b3-isolated-restart.md) for the Windows end-to-end idle restart. Live ordinary
shutdown/restart is reserved for B4 after review and user coordination; no production fault
injection is planned.
