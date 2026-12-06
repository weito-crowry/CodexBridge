# Workflow Performance P3-B: Admission Candidate Cost and Duplicate Verification

## Scope and base

- Issue #241 / #242; base commit `49b6bbae2066aeba53c0a40cd697aa21d21b75d0` on `codex/workflow-perf-p0-p1-profile`.
- This phase performed one bounded, read-only scan of current production admission candidates and removed repeated workspace verification within one capacity assessment. It did not change the request ledger, GET behavior, worker lifecycle, durable execution, or recovery rules.
- P2-B's process-local graph cache remains rejected and reverted. The change here reuses only a workspace path already verified during the current `_inspect_run` call.

## Runtime and measurement method

- Windows native, Python 3.14.10, pytest 9.1.1, DBOS 3.4.0, PySide6 6.11.2. Tests used the existing locked Temp environment at `%LOCALAPPDATA%\Temp\p2d-uv-ee003645` through `scripts/test_windows.ps1`; the wrapper passed `--no-sync`. Ruff 0.16.5 and mypy 2.3.1 were available there. `uv lock --check` passed. The existing `.venv` was not synchronized, repaired, or reinstalled; the running Console and Bridge were not stopped or restarted.
- Read-only inspection of the active listener process's effective configuration resolved the workflow state root and eight existing allowed roots. The state root existed; no settings values or paths were recorded here. The active runtime was uniquely matched by its configured listening port.
- At `2026-12-06T05:04:04Z` through `05:05:07Z`, an external Temp runner opened the request ledger through `service._connect_read` (`mode=ro`, `query_only=ON`) and issued the same raw-active candidate query as `_assert_strict_admission_capacity`: newest first, `LIMIT 101`. It found and inspected all 16 rows; the 20-candidate cap and 180-second cutoff were not reached.
- For each row, the runner called `_inspect_run(..., worker_status=None)`, as the capacity path does, and called `_verified_active_workspace` only if fresh projection classified the row as active. It measured call counts and inclusive wall/process CPU for the main verification and projection functions. Times are from the diagnostic parent process; child-worker CPU was not measured. Nested function times overlap and must not be summed. The wrappers add measurement overhead that was not separately calibrated.
- The Temp-only summary and runner are under `p3b-a8a8587d` (`scan.py`, `summary.json`, `p3b_profile_plugin.py`, `gate-after.json`). They contain ordinal candidate summaries and timings only; no request/run IDs, workspace paths, configuration values, database rows, secrets, or workflow payloads.
- The scan performed no POST, GET, worker spawn, Agent/Codex call, reconciliation, or ledger write. Projection can observe a changing runtime; this is a 63-second observation window, not a transactionally frozen multi-file snapshot.

## Production read-only candidate scan

The raw state and fresh projection differed substantially. All 16 rows were in raw states included in the admission query, but 15 projected terminal and one projected `needs_reconciliation`:

| Aggregate | Result |
| --- | ---: |
| Raw active candidates returned / inspected | 16 / 16 |
| Manifest formats | v2: 12; v3: 3; legacy or missing: 1 |
| Raw states | `needs_reconciliation`: 5; `running`: 10; `starting`: 1 |
| Fresh projected states | `succeeded`: 12; `failed`: 1; `failed_to_start`: 2; `needs_reconciliation`: 1 |
| Projected terminal / active | 15 / 1 |
| Active workspace verification | 1 successful call, 0.579 s wall, 0.328 s parent CPU |
| Candidate query | 5.7 ms; no truncation |
| Full scan | 62.983 s wall; 21.188 s parent process CPU |

Per-candidate rows are numbered by query order only:

| # | Format | Raw state | Projected state | Wall (s) | Parent CPU (s) |
| ---: | --- | --- | --- | ---: | ---: |
| 1 | v3 | `needs_reconciliation` | `succeeded` | 3.478 | 1.062 |
| 2 | v3 | `running` | `needs_reconciliation` | 3.277 | 1.312 |
| 3 | v3 | `running` | `succeeded` | 1.996 | 0.844 |
| 4 | v2 | `starting` | `succeeded` | 20.723 | 6.172 |
| 5 | v2 | `needs_reconciliation` | `succeeded` | 0.768 | 0.328 |
| 6 | v2 | `running` | `failed` | 0.812 | 0.172 |
| 7 | v2 | `needs_reconciliation` | `succeeded` | 24.853 | 8.984 |
| 8 | v2 | `running` | `succeeded` | 1.424 | 0.516 |
| 9 | v2 | `running` | `succeeded` | 1.034 | 0.297 |
| 10 | v2 | `needs_reconciliation` | `failed_to_start` | 0.276 | 0.078 |
| 11 | v2 | `needs_reconciliation` | `failed_to_start` | 0.275 | 0.016 |
| 12 | v2 | `running` | `succeeded` | 0.642 | 0.156 |
| 13 | v2 | `running` | `succeeded` | 1.584 | 0.625 |
| 14 | v2 | `running` | `succeeded` | 0.785 | 0.219 |
| 15 | v2 | `running` | `succeeded` | 1.024 | 0.406 |
| 16 | legacy or missing | `running` | `succeeded` | 0.024 | <0.016 |

Measured inclusive call totals:

| Callsite | Calls | Wall (s) | Parent CPU (s) |
| --- | ---: | ---: | ---: |
| `_inspect_run` | 16 | 62.396 | 20.859 |
| `verify_strict_reserved_readonly` | 13 | 51.566 | 17.141 |
| `_inspect_strict_reserved_run` | 12 | 2.607 | 0.828 |
| `_inspect_d6_reserved_run` | 3 | 8.164 | 2.891 |
| `D6RootReservationCoordinator.verify_reserved_d6` | 4 | 7.706 | 2.813 |
| `D6PinnedRevisionSnapshot.reopen_from_binding` | 4 | 7.162 | 2.594 |
| `project_d6_tree_status` | 3 | 0.939 | 0.359 |
| `_verified_active_workspace` | 1 | 0.579 | 0.328 |
| `StrictWorkflowRequestStore.read_binding` | 56 | 0.285 | 0.078 |
| `service._connect_read` | 14 | 0.055 | below timer resolution |

The two slow v2 rows (#4 and #7) projected terminal after fresh verification. Their `verify_strict_reserved_readonly` calls took 20.244 s and 24.609 s respectively, about 44.853 s combined inclusive wall. The v3 row #2 projected `needs_reconciliation`; its call to `_inspect_d6_reserved_run` and the subsequent workspace check performed the same historical reservation/snapshot verification twice. The second check took 0.579 s.

The SQLite connection and request-binding counts are high-level call counts, not a full SQL-statement trace. The scan did not instrument every internal database query. No row values or identifiers were retained.

## Local duplicate-verification change

`_RunInspection` now has a private, optional `_verified_workspace` field at its end, preserving existing positional constructors. For v2, `_inspect_run` fills it only when `verify_strict_reserved_readonly` succeeded for the candidate's expected identity and the current `allowed_roots`, and the reservation verification and manifest identity fields match. For v3, `_inspect_d6_reserved_run` fills it only after `classify_readonly`, `verify_reserved_d6(historical_readonly=True)`, and manifest identity checks succeed. Both v3 paths use `historical_readonly=True`, which validates the recorded canonical workspace rather than the current `allowed_roots` set.

`_assert_strict_admission_capacity` still projects every candidate in query order and still skips only rows whose fresh projection is terminal. It reuses `_verified_workspace` only for an active inspection from that same call. Legacy, unknown, invalid identity, or failed verification continues through the previous `_verified_active_workspace` fallback. No value is cached between requests. Query caps, raw-state selection, overlap checks, the two-active limit, and fail-closed behavior remain unchanged.

The same no-worker D6 reservation gate fixture used by P3-A was measured before and after. Timing runners differ, so call counts are the stronger evidence and the wall comparison is approximate:

| Candidate rows | P3-A before wall / thread CPU | P3-B after direct gate wall / parent CPU | Verification calls before → after |
| ---: | ---: | ---: | ---: |
| 1 | 283.8 ms / 78.1 ms | 114.4 ms / 46.9 ms | 2 → 1 |
| 2 | 661.1 ms / 109.4 ms | 284.1 ms / 78.1 ms | 4 → 2 |

Repeated direct one-candidate admission measured 151.3 ms, and the two-candidate service start path measured 257.0 ms. Each subsequent admission ran a fresh projection; test counters confirmed one `verify_reserved_d6` per candidate, not one per process. The extra v2 workspace fallback was also removed after a successful v2 reservation verification.

The P3-A one/two-row gate included three `_verified_active_workspace` calls totaling 437.7 ms. In this production scan's current status mix, local reuse would remove the 0.579 s duplicate call, a small fraction of the 62.983 s full scan. It does not address the slow v2 terminal projections.

## Interpretation and next priority

- The current observation confirms that stale raw-active rows can require expensive fresh projection before admission knows they are terminal. The 15 projected terminal rows include 12 successes, one failure, and two failed-to-start runs. Two v2 rows alone required about 45 seconds of strict reserved verification.
- This is strong evidence to prioritize P4 / Issue #243: define an authoritative terminal-state reconciliation path that reduces repeated full projection after verified completion. Raw request state must not be trusted as terminal evidence, and GET must remain read-only. Preserve identity, binding, workspace, replay, and recovery checks in that design.
- The D6-I6 start POST of 81.832 s and its approximately 69 s pre-`request_reserved` interval remain unallocated. This 63 s scan traversed all 16 rows, while a real admission can stop early on workspace overlap or capacity. It demonstrates plausible candidate cost but does not directly explain or reproduce that POST interval.
- The earlier #232 P4 scan of 12 D5 candidates took 64.207 s. That workflow mix and environment differ from this v2/v3 scan; the two totals are contextual evidence, not an A/B result.
- No readiness sleep, worker polling, GET projection, timeout, terminal ledger repair, graph cache, D7/D8 work, or production state was changed.

## Verification and limits

- `uv lock --check`: passed.
- Focused v2/v3 admission, tamper/allowed-root fallback, legacy fallback, terminal `failed_to_start` skip, overlap, capacity, and read-only ledger checks: passed. The initial v2 test run had one incorrect local inspection-counter expectation because its explicit tamper inspection was also counted; the expectation was corrected and that test passed on rerun. The other five selected tests passed in the first run.
- Focused D6 native-child replay, receipt recovery, tree projection, and cross-database publication race: 5 passed, sequential, in 116.97 s.
- `ruff check` and `ruff format --check` on the four changed Python files: passed. `mypy src`: passed for 179 source files. `compileall -q` on the changed Python files: passed. `tests/test_python_module_size.py`: 24 passed. `git diff --check`: passed. `uv lock --check`: passed; no dependency or lockfile change.
- Full pytest, long D5 recipe, real POST/GET, production worker start, continuous worker-process observation, and a transactional snapshot of all run files were not performed. Child process CPU and per-SQL-statement time remain unmeasured.
