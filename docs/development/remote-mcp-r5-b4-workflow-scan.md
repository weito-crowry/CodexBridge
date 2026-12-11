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

## Remaining acceptance conditions

The next B4 normal restart must show the Workflow ownership scan completing within 35 seconds with
`complete=True`, `thread_alive=False`, and a fully populated final ownership result; normal Bridge
shutdown must then finish without lifespan failure. Preserve the new phase logs and correlate them
with the managed PID and endpoint. Do not infer the old process exit code or runtime SHA from the
prior report. The exact 78.9-second cause, the first 2026-12-04 trigger, cancellation-resistant OS
operations, and Console-restart-crossing identity persistence remain unresolved.
