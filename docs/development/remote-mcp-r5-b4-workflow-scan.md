# Remote MCP R5-B4: Workflow ownership scan follow-up

## Production restart evidence

The user-reported 2026-12-11 JST restart confirmed Console recovery, old Bridge exit, release of
both listeners, new Bridge readiness, and MCP reconnection. The old managed process was PID `14832`
with listener PID `87240`; the replacement was PID `75640` with listener PID `72240`.

| Event | JST |
| --- | --- |
| Explicit shutdown accepted (HTTP 202) | 08:45:08.642 |
| Old process exited and both ports were free | 08:45:25.771 |
| Replacement Bridge ready | 08:45:50.737 |
| Tunnel restarted | 08:45:51.389 |

There was no forced termination or repeated restart loop. The old process exit code was not
observed. The runtime build SHA was not proven. The normal shutdown was **not accepted**: its
Workflow ownership scan had a 3-second allowance, timed out after 3.660 seconds with
`complete=False` and `thread_alive=True`, then reported ownership unknown. The scan record had
`worker_count=0`, `run_count=0`, and `owned_turn_count=0`; these values do not prove that no
persisted workflow or worker existed. No App Server-specific cleanup timeout was observed.

## Read-only operational measurement

Read-only database aggregation found 20 request rows: 1 running, 2 failed-to-start, 1 failed, and
16 succeeded; 19 strict binding rows; and 20 linked manifests (12 v2, 7 v3, 1 legacy). The three
ledger stores contained 112 rows across 21 ledger files. No row contents or identifiers were
recorded. A running request row and a zero MCP `running_only` result are not treated as proof of
worker process state.

The pre-change direct shutdown-scan measurements used the configured state root in a separate
Python process, without starting a worker or service:

| Run | Allowance | Elapsed | Progress | Result |
| --- | ---: | ---: | --- | --- |
| Cold process | 3 s | 3.028 s | `run_count=0` | Incomplete, timed out, daemon thread still alive |
| Warm process | 15 s | 15.023 s | `run_count=1` | Incomplete, timed out, daemon thread still alive |

The warm run measured `_persisted_live_run_directories` at 2.529 s, manifest reads at 0.565 s,
four D6 reservation verifications at 5.176 s, four pinned-snapshot reopen operations at 4.752 s,
and 34 strict binding checks at 0.156 s. The evidence supports repeated D6 verification as a
measurable part of scan cost; it does not attribute the earlier 3.660-second live timeout or the
historical 78.9-second shutdown exactly.

After adding phase progress and the narrow duplicate-D6 check described below, another isolated
15-second scan remained incomplete. It had processed 8 of 20 history rows; the
`reserved_agent_ownership` phase had taken 11.650 seconds when the scan allowance expired. This
was still using the former 15-second allowance. It did not test the subsequently derived 35-second
budget, and no production restart was performed by this follow-up.

## Change and budget

The shared ownership scan allowance is now `max(35 seconds, configured shutdown grace)`. The
35-second value is a measured extrapolation from 8 of 20 rows processed in 11.650 seconds, plus the
observed 3.4-second scan prelude and a small margin; it is provisional until a later B4 shutdown
records a complete scan. The scan proceeds immediately and does not sleep for the allowance.

With worker wait `W=2` and grace `G=3`, the shared budgets are manager `52.5 s`, BridgeRuntime
`76.5 s`, and Console stop confirmation `104.5 s`. The 2-second manager coordination margin,
remaining runtime cleanup slots, and Console process-exit margin retain their existing meanings.
For `G=7`, `W=0.5`, the corresponding values are `51 s`, `107 s`, and `159 s`.

Within one shutdown scan, an active D6 run that has already passed the full read-only reservation
verification is not fully verified a second time in the immediately following active-run pass,
and only after worker shutdown and lifecycle synchronization drain both completed. The required
reserved-history pass still checks every request row and re-verifies D6 reservation, authority, and
ledger state. Terminal history is not excluded, and an incomplete or late scan still leaves
ownership unknown and suppresses all turn interrupts.

Shutdown telemetry now reports phase duration and remaining budget, last substage, target and
processed counts, completeness, timeout, process ID, and safe error category. Substages identify
request query, manifest validation, strict verification, D6 root verification, D6 Agent inventory,
and strict Agent ledger reading. It emits aggregate phase records, not per-run records or paths.

## Isolated verification

All commands used the existing Windows venv with `-B`, pytest cache disabled, a short isolated
`TEMP`/`APPDATA`/`LOCALAPPDATA`/`CODEX_HOME`, and isolated pytest basetemp.

- Core Workflow/Agent/D6 regression group: **189 passed, 1 failed**. The sole failure expected the
  former `15 s` diagnostic budget after the intentional budget change. The assertion was updated;
  the focused timeout, completion, D6 duplicate-check, SQLite-lock, shared-budget, Console, and
  logging set then passed: **12 passed**.
- Server, UI server, logging, and Console lifecycle suites: **148 passed**.
- Legacy v0 read-only scan regression: **1 passed** after separating logical row preservation from
  SQLite's physical WAL checkpoint header update; the direct live-run enumeration still asserts
  byte-for-byte file stability.
- Non-empty strict Agent history scan: **1 passed in 8.39 s** with a deliberately delayed 3.2-second
  strict verification; the scan completed and preserved the reserved in-progress turn.
- Opt-in B3 real Windows Popen/Console/Bridge restart fixture: **1 passed in 38.91 s**. It used
  ephemeral loopback endpoints, a local App Server fixture, real HTTP shutdown and port observation,
  and a real native MCP read. Tunnel and Codex discovery remained fakes. No production service or
  port 18000/18001 was used.

The full pytest suite was not run. The four previously recorded Console baseline failures remain
outside this change. Tracked-file Ruff check/format, mypy for 205 source files, compileall, and
`git diff --check` passed.

## Latest B4 observation and idle shutdown follow-up

The user-reported 2026-12-11 JST restart began shutdown at 12:02:55.482. The old managed process
(PID `84440`) exited and both endpoints were free at 12:03:32.489. The replacement was PID
`74536`, with listener PID `73108`; it became ready at 12:03:54.930 and the Tunnel started at
12:03:55.207. No forced termination or repeated restart request loop was observed. The old exit
code, exact runtime SHA, and numeric HTTP status for the acknowledged shutdown were not observed.
No App Server-specific timeout was observed. Native and mounted GitHub MCP calls succeeded before
and after the restart according to the user-reported acceptance evidence.

That old Bridge did not complete a normal shutdown: its ownership scan used the unchanged 35-second
allowance and timed out after 35.030 seconds at 16 of 20 history records in `strict_agent_ledger`;
a late progress record reached 17 of 20 and also timed out. The scan reported
`worker_count=0`, `run_count=1`, `owned_turn_count=4`, `complete=False`, and
`thread_alive=True`. Persisted live-run enumeration took 2.887 seconds and active-run handling
0.014 seconds; historical reservation verification dominated. These counts do not establish
whether a worker or turn was active. Console recovery was accepted, but normal Bridge shutdown was
not. The exact reason earlier 12/11 shutdowns took 78.9 seconds and the first 2026-12-04 trigger
remain unknown.

The idle path now snapshots interrupt candidates directly from the Bridge `StateStore` before
Workflow manager shutdown. If that snapshot is empty, this Bridge shutdown explicitly skips the
whole-history ownership scan and sends no interrupt RPC, including for any turn that appears later
in the shutdown. Worker stop and lifecycle drain still run and must report cleanup success; a
cleanup failure remains a shutdown failure. The report records `ownership_scan_skipped=True` and
`ownership_complete=False`, so skipped work is not presented as complete ownership. The ordinary
no-argument `WorkflowWorkerManager.shutdown()` contract still performs the full scan. A nonempty
candidate snapshot or snapshot failure uses the existing full scan, ownership exclusion, and
unknown-ownership interrupt suppression. The scan allowance remains 35 seconds; this change does
not resolve slow history scans when active interrupt candidates exist.

## Isolated verification of the idle path

The focused Windows-venv run used a short isolated TEMP and isolated APPDATA, LOCALAPPDATA,
CODEX_HOME, and cache. Related Workflow manager, strict Agent, Bridge StateStore, BridgeRuntime,
server, and logging suites passed: **158 passed**. This includes a nonempty strict Agent history
fixture proving explicit idle shutdown does not start the scan daemon, plus regressions for the
default full-scan path, late turns, snapshot fallback, cleanup failure, and diagnostic allowlisting.
An initial run with a longer TEMP prefix had one unrelated `WinError 206` while a durable-request
fixture created a nested directory; rerunning the same group under a short TEMP root passed. An
attempt to place the idle assertion inside the D6 production fixture failed earlier in its existing
`_reserve_d6_root` setup; the unmodified base version failed at the same point, so that fixture was
left unchanged. The new nonempty strict Agent regression uses the existing D2 fixture instead.

The opt-in B3 Windows integration was run once after this change: **1 passed in 33.22 seconds**.
It exercised the real Popen launcher, PySide Console restart controller, HTTP shutdown, Bridge
MCP/UI listeners, PID/port observation, and native MCP probe with ephemeral ports and a local App
Server fixture. Idle Workflow shutdown reported a skipped scan and successful cleanup for each
Bridge generation; old process exit and port release preceded replacement readiness. Tunnel and
Codex discovery remained fakes. This was an isolated integration test, not a production restart.
The final 158-test rerun disabled pytest's cache provider. The earlier B3 invocation did not; the
repository's ignored `.pytest_cache` may have been updated, and was preserved because its initial
contents were not known.

## Final idle production acceptance

**PASS: the 2026-12-11 14:19 JST ordinary idle restart completed successfully.** The observed
sequence was:

| Event | JST |
| --- | --- |
| Shutdown acknowledgement / stop confirmation began | 14:19:07.008 |
| Old managed process exited; both endpoints free | 14:19:07.724 |
| Replacement launch requested | 14:19:07.808 |
| Replacement Bridge ready | 14:19:26.743 |
| Console late-ready observation | 14:19:26.857 |
| Tunnel started | 14:19:27.249 |

Stop confirmation took 0.716 seconds; shutdown start to Tunnel start took 20.241 seconds. The
replacement logged a readiness soft timeout before its later ready observation. No forced
termination or repeated restart request was recorded.

The old managed PID was `19364`, with recorded creation time `134414399154582513`; its Bridge
lifespan PID was `32684`. The replacement managed PID was `66380`, with recorded creation time
`134414399477420839`; its listener PID was `89732`. The old listener PID and old process exit code
were not recorded. A read-only OS check after restart showed PID `89732` listening on both
`127.0.0.1:18000` and `127.0.0.1:18001`. The numeric HTTP status was not logged, although Bridge
shutdown acceptance and Console's `control_shutdown_acknowledged` state were recorded. The running
runtime build SHA was not independently established from logs.

For old Bridge lifespan PID `32684`, the logs showed `interrupt_candidate_count=0`;
`scan_status=skipped`, `ownership_scan_skipped=True`, and `cleanup_complete=True`; manager final
state `skipped`, `ownership_complete=False`, `complete=False`, `timed_out=False`; and successful
worker and lifecycle drain stages. No ownership scan ran. There was no `ownership_unknown`,
`WorkflowShutdownIncomplete`, cleanup failure, lifespan failure, or App Server-specific timeout
for this generation. Bridge shutdown completed and lifespan ended normally. The separately
reported ChatGPT observation
confirmed native `git_status`, mounted GitHub `get_commit` for this checkout, `running_only=0`,
and external execution ready at `2026-12-11T05:19:48.089102Z` (14:19:48.089 JST). No production
fault injection was performed.

Compared with the separate 12:02:55.482 attempt, whose stop confirmation took 37.007 seconds, the
14:19 attempt took 0.716 seconds (98.1% lower). This compares two distinct attempts and is not a
general performance guarantee.

The same log window also contains earlier failures from other generations: PID `73108` had a
35.023-second ownership scan timeout at 16/20 records, and another Console generation had a
control-request failure followed by grace expiry with listener PID `86200`. Those failures remain
part of the incident history and are not attributed to the successful 14:19 generation.

R5-B4 idle normal restart is accepted. Active-candidate shutdown and full-history scan performance
remain outside this acceptance and are tracked in [Issue #251](https://github.com/weito-crowry/CodexBridge/issues/251).
The 2026-12-04 initial trigger, the exact earlier 78.9-second cause, Console-restart-crossing
identity persistence, and cancellation-resistant OS operations remain unresolved. Full pytest was
not run; the known four Console failures and D6 fixture failure reproduced at base remain unchanged.
No isolated end-to-end fixture chaining an R2 lifespan failure into R3 Console recovery was run;
B3's local App Server fixture and fake Tunnel/Codex discovery limits remain as recorded above.
