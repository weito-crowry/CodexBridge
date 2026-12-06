# Workflow P3-A admission / start / read projection profile

- Date: 2026-12-06
- Issue: [#242](https://github.com/weito-crowry/CodexBridge/issues/242)
- Base: `39b89fc868fe57a019fac26462ff980da76e0c98` (`codex/workflow-perf-p0-p1-profile`)
- Repository `origin/dev` at investigation start: `e264c032b35f0f170c80d6cf5c2030d896679817`

## Summary

- In the isolated pure-D6 start fixture, the successful start call took about 7.05 s. From `request_reserved` to the HTTP 202 response took 6.07 s. The measured readiness wait was 5.37 s; 12 fixed 50 ms sleeps account for 0.60 s of that interval. Repeated fresh D6 projections during readiness are the dominant measured part of this fixture.
- The zero-candidate capacity query took 3.8 ms. In the existing one- and two-candidate admission fixture, inspecting candidates and checking their active workspaces took 284 ms and 661 ms respectively. The D6 capacity path verifies the same candidate in `_inspect_run` and then again in `_verified_active_workspace`.
- These fixture measurements do not allocate the historical production POST's 81.832 s. In particular, the approximately 69 s before `request_reserved` remains unmeasured. Current production raw candidate rows are below the 100-row scan cap, but their fresh projection was not rescanned in this phase.
- No product code or tests changed. P2-B's rejected cache was not reintroduced. This document records a narrow P3-B candidate: remove duplicate verification within one capacity-check call, while retaining fresh evidence checks and all current admission decisions. Any change to readiness polling needs separate design because each poll currently reads fresh worker and run evidence.

## Environment and boundaries

| Item | Observation |
| --- | --- |
| Windows / shell | Windows native, PowerShell 7 |
| Repository Python | 3.14.10 |
| Repository `.venv` | pytest 9.1.1, DBOS 3.4.0, PySide6 6.11.2; `pytest-xdist` is absent; Console executable exists |
| Locked test environment | Existing `%LOCALAPPDATA%\Temp\p2d-uv-ee003645`, selected with `UV_PROJECT_ENVIRONMENT`; P2-D wrapper ran with `--no-sync` |
| Package import used by the fixture | The test imports `httpx2` as `httpx`; version 2.12.0 in the Temp environment |
| Lockfile | `uv lock --check` passed; this phase did not change dependencies or `uv.lock` |

P2-D records that automatic `uv run --locked` sync attempted to replace `.venv\Scripts\codex-bridge-console.exe` and failed with Access Denied. There was no pre-attempt snapshot to prove that the environment was unchanged. A read-only process check during this phase found a running Console process tree; it was left untouched. This is a possible file-lock explanation, not a confirmed cause. No sync, repair, reinstall, stop, or restart was performed against `.venv` or the running application.

The first external profiler version imported `httpx` instead of the fixture's `httpx2` alias. Its two selected pytest items failed before entering their test bodies. After correcting the profiler import, the full focused selection passed. The runner is external under `%LOCALAPPDATA%\Temp\p3a-0638e6cb`; it is not part of the repository.

No live start POST, worker spawn, Bridge restart, or new live GET was performed. Existing production state was read only through a SQLite Backup API snapshot. The only start and worker spawn in this phase used the existing isolated pure DBOS test fixture. No Agent/Codex call was made.

## Existing production evidence and prior profiles

The D6-I6 operational record reports an 81.832 s start POST and approximately 12.4 s from the `request_reserved` event to the helper response. The remaining interval is before that event and has no per-stage timing; reservation work can be part of it. The record also reports one successful run whose raw request state was `needs_reconciliation` while fresh read-only projection returned `succeeded`, plus one older failed run that remained active. These observations do not establish why the long start occurred or whether readiness timed out. See [D6-I6 operational evidence](D6-I6-operational-acceptance-evidence.md) and [D6-I6 closeout](D6-I6-operational-acceptance-preparation.md).

The earlier #232 D5 checkpoint profile measured repeated definition reads, snapshot verification, plan compilation, and `jq.compile` during adapter reconstruction. The #232 operational profile also recorded a 64.207 s read-only scan across 12 D5 candidates, with two inspections over 20 s. Those runs differ in workflow format, candidate mix, and runtime conditions; they are context for repeated verification cost, not direct measurements of this D6 start. P2-B's content-keyed graph cache was rejected after its tree/race wall-time regressions and remains reverted. This phase made no cache change. See [#232 P0/P1 profile](issue232-P0P1-checkpoint-profile.md) and [#232 P4 operational performance](issue232-P4-operational-performance.md).

## Current production ledger aggregate

A read-only connection opened the current `requests.sqlite` with `mode=ro` and `query_only=ON`, then used SQLite Backup API into Temp. The snapshot timestamp was `2026-12-05T20:54:12Z`. The report contains only aggregate counts; no request/run IDs, payloads, paths, or secrets were written to output.

| Aggregate | Value |
| --- | ---: |
| Request database schema version | 2 |
| Request rows / raw active candidates | 16 / 16 |
| Raw states | `needs_reconciliation`: 5; `running`: 10; `starting`: 1 |
| Manifest versions among the 16 candidate rows | v2: 12; v3: 3; legacy/missing: 1 |
| `_MAX_ACTIVE_CHECKS` / candidate query limit | 100 / 101 |
| Candidate query overflow | No |
| Source WAL / SHM at probe | 0 bytes / present |

The 16 rows are below the scan limit; this does not determine how many project as active for the separate two-workflow capacity limit. The full 16-row set was not projected: it could be costly, and the active process's exact allowed-root configuration was not independently pinned for an offline replay. The existing D6-I6 evidence provides a verified terminal and an active example. No live GET was needed because the recent read-only acceptance already covered list/detail/result and Agent reads.

## Call path inspected

| Stage | Current code path | Work in scope |
| --- | --- | --- |
| Saved start and preparation | `WorkflowService.start_saved_workflow` (`service.py:477`), `_prepare_strict_saved_run` (`:653`) | Fetch exact D6 revision, prepare contract/input/workspace and enter D6 admission |
| Admission lock and candidate scan | `_admit_d6_saved_run` (`:806`), `_assert_strict_admission_capacity` (`:2291`) | Request-store check, start lock, active raw-state query up to 101 rows, projection and workspace/capacity decisions |
| Candidate projection | `_inspect_run` (`:2796`), `_inspect_d6_reserved_run` (`:3130`), `_verified_active_workspace` (`:2549`) | Fresh manifest, binding, snapshot, terminal, and active workspace verification |
| Reservation | `_reserve_d6_root` (`:761`), `D6RootReservationCoordinator.reserve_prepared_root`, `_verify_reserved_after_reservation` | Exact revision, graph, binding, snapshot/manifest/anchor creation and post-reservation verification |
| Worker and response | `WorkflowWorkerManager.start_worker`, `_wait_for_worker_start` (`service.py:1789`), `_snapshot_for_row` (`:1841`) | Spawn call, readiness inspection/polling, final response projection |
| Read routes | `list_workflows`, `get_workflow`, `get_result`, `get_workflow_tasks` (`service.py:1547–1605`); routes in `workflows/api.py` | List, detail, result/status, and task/tree projection (`/tasks`, used for child/tree reads) |

`_assert_strict_admission_capacity` reads the candidate rows in one read-only query. Each row goes through `_inspect_run`; terminal projections are skipped. Active projections then call `_verified_active_workspace`, which re-reads the manifest and performs another strict/D6 verification before overlap and active-count checks. The query cap of 100 and the separate active limit of two are both retained.

## Measurement method

- Ran sequentially through `scripts/test_windows.ps1`, `UV_PROJECT_ENVIRONMENT=%LOCALAPPDATA%\Temp\p2d-uv-ee003645`, and the wrapper's `--no-sync`. The retained pytest basetemp paths were 45 characters (`cb-` plus eight hex characters under OS Temp). No xdist workers were used.
- Full focused command (the profiler and output path are in Temp):

  ```powershell
  $env:UV_PROJECT_ENVIRONMENT = Join-Path $env:LOCALAPPDATA 'Temp\p2d-uv-ee003645'
  Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
  $env:PYTHONPATH = Join-Path $env:LOCALAPPDATA 'Temp\p3a-0638e6cb'
  $env:P3A_METRICS_PATH = Join-Path $env:LOCALAPPDATA 'Temp\p3a-0638e6cb\isolated-metrics.json'
  .\scripts\test_windows.ps1 -PytestArgs @(
      '-p', 'p3a_profiler',
      'tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result',
      'tests/test_workflow_d6_i5c2_production_integration.py::test_d6_manager_flag_and_root_admission_keep_workspace_and_capacity_gates',
      '-q'
  )
  ```

- The short response capture used the first node only, set `P3A_STOP_AFTER_START=1`, and wrote `isolated-start-response.json`; the external profiler stopped that item after the successful 202 so the test's existing cleanup could finish.
- A temporary pytest plugin wrapped selected service, reservation, definition/request store, snapshot, tree projection, HTTP client, SQLite connection, and subprocess callsites using `perf_counter_ns` and `thread_time_ns`. It stored counts, route/status categories, durations, and SQL verb/table counts only. It did not store request bodies, authorization headers, SQL text, workflow IDs, or run paths.
- The profiler added one read-only `GET /ui-api/control/workflows/{id}/tasks` to the isolated ASGI test after a successful detail GET, to measure the tree/child projection endpoint that the test does not otherwise call. It reused the fixture's in-memory authorization header and recorded only status and duration.
- `sqlite3` trace callbacks counted statement categories on the isolated `requests.sqlite` and `definitions.sqlite`. Individual SQL execution time was not captured. SQLite connection setup time and enclosing service method time were measured; they are not additive.
- The full selected run executed the native D6 pure workflow and recovery test plus the existing one/two-candidate admission-gate test once. Both passed. A second bounded timing run stopped the first test after observing its successful HTTP 202 start response; pytest reported one intentional skip from the external profiler. This captured `request_reserved` to response without repeating the long result polling/recovery portion. The full test's earlier PASS remains the assertion evidence.
- The profiler emitted 62 deprecation warnings in the full run and 31 in the shortened run because it used `asyncio.iscoroutinefunction`. The warning is in the external runner, not product code. The added wrappers and SQL trace callback also have overhead; no uninstrumented baseline was run. Treat absolute times as approximate and use the call-count/call-path evidence for prioritization.
- Windows `thread_time_ns` readings appeared quantized at roughly 15.6 ms in small calls. CPU values are therefore coarse; async wrapper CPU is the event-loop thread, synchronous `to_thread` calls are measured on their executing pool thread, and child-worker CPU is not included.

## Isolated start and admission results

| Case | Result | Test-function wall / parent event-loop thread CPU | Child process launches |
| --- | --- | ---: | ---: |
| Full saved D6 start/result/list/detail/tasks/recovery integration | PASS | 39.744 s / 1.625 s | 2 (start and recovery) |
| Existing capacity-gate test | PASS | 4.953 s / 1.219 s | 0 |
| Bounded start-response capture | Intentional SKIP after HTTP 202 | 16.565 s / 0.656 s | 1 |

The full first test includes recipe setup, one successful start, 17 result GETs while the workflow runs, list/detail, and recovery. Its 39.744 s test-function time is not a start latency. It completed with the existing result, DBOS success, child receipts, and recovery assertions passing.

The shortened response capture measured one accepted saved-start call:

| Stage / observation | Count | Wall | Thread CPU | Notes |
| --- | ---: | ---: | ---: | --- |
| `WorkflowService.start_saved_workflow` accepted call | 1 | 7.054 s | Included in two-call aggregate of 93.8 ms | The other call was a 27.8 ms disabled-manager request |
| `_assert_strict_admission_capacity` | 1 | 3.8 ms | below 0.1 ms | Zero candidate rows; allowed |
| `_reserve_d6_root` | 1 | 832.5 ms | 343.8 ms | Includes exact revision, graph, snapshot, and reservation work |
| `reserve_prepared_root` | 1 | 758.7 ms | 296.9 ms | Nested within `_reserve_d6_root`; do not add |
| `snapshot.materialize` | 1 | 255.2 ms | 46.9 ms | Nested within reservation; do not add |
| `WorkflowManager.start_worker` | 1 | 256.3 ms | 78.1 ms | Includes validation and manager work around spawn |
| `asyncio.create_subprocess_exec` | 1 | 4.3 ms | below 0.1 ms | Spawn call only; child bootstrap is not measured here |
| `_wait_for_worker_start` | 1 | 5.373 s | below 0.1 ms at displayed precision | Includes readiness inspections and sleeps |
| Fixed readiness sleeps | 12 | 0.600 s requested | — | Existing 50 ms delay was observed, not changed |
| `_snapshot_for_row` after readiness | 1 | 405.8 ms | below 0.1 ms at displayed precision | Final fresh response projection |
| `request_reserved` to manager start call | 1 | 13.6 ms | — | Event-to-call entry |
| `request_reserved` to `start_worker` return | 1 | 269.9 ms | — | Manager interval includes spawn and validation |
| `request_reserved` to HTTP 202 response | 1 | 6.068 s | — | Measured directly by the HTTP wrapper |
| Start-lock wait / hold | 1 / 1 | 0 ms / 6.915 s | — | No contention; hold includes reservation and readiness |

The short response capture observed 14 `_inspect_run` calls total. One was the final `_snapshot_for_row`; the other 13 were readiness loop inspections, consistent with 12 sleeps and a final no-sleep iteration. Each D6 inspection freshly runs `_inspect_d6_reserved_run`, `verify_reserved_d6`, and pinned snapshot reopening. In this fixture the repeated projection work, not the fixed sleep, accounts for most of the response-after-reservation interval. Worker process bootstrap and DBOS initialization were not separately timed, and the worker's CPU was not measured.

The full integration run's repeated result GETs measured 17 calls: 16 HTTP 202 and one HTTP 200. `WorkflowService.get_result` took 7.013 s inclusive total (about 0.413 s/call on average). The other read measurements were:

| GET | Count/status | Service wall |
| --- | --- | ---: |
| `/workflows/{id}` detail | 1 × 200 | 324 ms |
| `/workflows` list | 1 × 200 | 458 ms |
| `/workflows/{id}/tasks` injected read-only tree/children | 1 × 200 | 357 ms |
| `/workflows/{id}/result` status/result polling | 17 × (16 × 202, 1 × 200) | 7.013 s total |

Result GET time includes fresh projection, while the test's polling loop also spans real workflow execution. Sleep accumulation is not a reducible cost estimate.

### Candidate-count scaling in the existing gate fixture

| Candidates inspected | Projection outcome | Capacity result | Wall | Thread CPU |
| ---: | --- | --- | ---: | ---: |
| 0 | none | allowed | 3.8 ms | below 0.1 ms |
| 1 | `queued → needs_reconciliation` | rejected for workspace overlap | 283.8 ms | 78.1 ms |
| 2 | `queued → needs_reconciliation` for both | rejected at the two-active-workflow limit | 661.1 ms | 109.4 ms |

The one/two-row fixture processes each candidate through `_inspect_run` and `_verified_active_workspace`; it is a valid D6 reservation but has no running worker, so the projection is `needs_reconciliation`. It does not represent a terminal candidate or production's mixed v2/v3 manifest distribution. Across these gate calls, `_verified_active_workspace` ran three times and took 437.7 ms inclusive in total. It reopens the same candidate's verification that `_inspect_d6_reserved_run` already performed in `_inspect_run`.

The full integration test observed 236 `requests.sqlite` connections and 33 `definitions.sqlite` connections across setup, reservation, status/result polling, recovery, and assertions. It counted 658 `workflow_requests` selects, 477 source selects, and 365 binding selects on the request DB; definitions reads included 27 definition, 28 revision, and 28 contract selects. These counts are for the whole fixture, not just the admission call. Measured connection setup summed to about 108 ms across the whole fixture; SQL execution time was not isolated, so no query is claimed as a standalone wall-time cause.

## Root-cause assessment

### Confirmed in the isolated fixture

1. The zero-candidate capacity query is negligible at about 4 ms.
2. The successful saved-start response is dominated after reservation by `_wait_for_worker_start` repeatedly invoking full D6 run projection. The interval was 5.37 s, including 13 readiness inspections and only 0.60 s of requested sleeps. Each projection reopens the pinned snapshot and verifies its binding and tree state.
3. Active candidate admission repeats the same D6 snapshot verification: `_inspect_run` calls `_inspect_d6_reserved_run`, then an active result calls `_verified_active_workspace`, which performs another `verify_reserved_d6`. For the measured 1/2 candidates this is a meaningful fraction of the 284/661 ms admission checks.
4. The worker spawn syscall itself was about 4 ms; `start_worker` validation and manager work was 256 ms. The child Python/DBOS bootstrap remains inside the readiness interval and is not separated from the repeated parent-side inspection.

### Not confirmed for the 81.832 s production POST

The current aggregate has 16 raw candidates and no scan-cap overflow, but their live snapshot projections were not re-run. The fixture has zero candidates at start and one/two synthetic D6 reservations at the gate; it cannot allocate the production pre-`request_reserved` interval. The D6-I6 69 s difference remains unallocated. Do not attribute it to capacity, filesystem I/O, worker initialization, or any individual validator from these fixture values.

The old raw state is not authoritative terminal status: D6-I6 already demonstrated `needs_reconciliation → succeeded` on fresh read-only projection, and one old failed run remained active. This phase made no ledger repair, state transition, or active-capacity assumption from raw state alone.

## P3-B candidates and verification conditions

1. **First candidate: remove duplicate candidate verification within one admission call.** Have the internal candidate assessment carry the freshly verified workspace alongside its projected status, so `_assert_strict_admission_capacity` does not reread and reopen the same D6 snapshot in `_verified_active_workspace`. Keep the candidate query cap, raw-state selection, manifest/request identity checks, fresh binding/snapshot verification, the exact workspace-path policy currently enforced, unknown/reconciliation handling, overlap checks, active limit, and read-only behavior. Confirm the v3 `allowed_roots` boundary before reusing any workspace value. Use only a call-local result; do not cache by run ID across requests or rely on raw state to declare terminal.
2. **Readiness path: preserve freshness before reducing work.** The measured readiness interval is a sequence of separate fresh status projections. P3-B should not carry a previous poll's status/snapshot forward or change the 50 ms sleep/timeout. Any proposal must retain the current ready/terminal/race checks and show which reads can be shared within a single projection or call without reusing stale evidence.
3. **Do not claim the production 69 s is fixed by candidate sharing.** The current production set has only three v3 manifests and 12 v2 manifests; the one/two-candidate D6 measurement is not a representative 16-row replay. Keep the historical timing as unresolved until there is safe stage evidence from a matching isolated reproduction or an explicitly bounded read-only observation.

Suggested focused verification for a P3-B change: zero-candidate admission; one and two fresh valid candidate projections; successful terminal projection with stale raw state; active non-overlap and workspace conflict; unknown or tampered binding rejection; candidate/query cap; request replay identity; and the existing D6 start, tree, race, native crash/replay, and receipt recovery assertions relevant to the edited call path. Verify no ledger write and no cross-request cache. Compare same selection, same Temp environment, sequential execution, and record both status outcomes and call counts.

## Unrun work and raw artifacts

- No production candidate reprojection or GET was run. Recent D6-I6 read-only GET evidence was available, and the production 16-row projection would add material filesystem/ledger work without matching allowed-root configuration pinned for offline replay.
- No full pytest, D6 operational acceptance, D5 long recipe, Agent/Codex job, production POST or worker spawn, production restart, P4/P5, D7, or D8 work was performed.
- The test runner, profiler, aggregate metrics, read-only request DB backup, and pytest outputs remain under `%LOCALAPPDATA%\Temp\p3a-0638e6cb`. The pytest basetemp roots were `cb-ed903c6e` (runner import failure), `cb-d0cfc3c7` (two focused tests passed), and `cb-c0166ee3` (successful 202 early-stop capture). They were not copied into the repository.
- This phase changed only this profile document; it did not modify service code, tests, package files, production state/config, or any of the five pre-existing untracked assets.
