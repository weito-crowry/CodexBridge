# Workflow Performance P4-C: Readiness Deadline and Publication Race

## Scope and base

- Issue #221 under #241. Base: `08dcd47b80fde7a4e3bd3bdcdd51fc249d6de796` on `codex/workflow-perf-p0-p1-profile`.
- This phase closes two P4-B review findings, then tightens the readiness deadline boundary and records a bounded lifecycle diagnostic. It does not change the 10-second readiness timeout, 50 ms poll interval, GET projection, worker restart behavior, or persistent schema.
- No production state was read or written. No operational HTTP request, Bridge/Console operation, real worker, Agent, or Codex execution was performed. Native DBOS workers used by the selected tests ran only in isolated temporary fixtures.

## P4-B review closeout

`_activate_recovered_worker` now checks the result of the request-row CAS transition. A false result raises `WorkflowManagerError`, so the manager refuses to spawn a recovery process and restores its prior managed record. The missing-request-row manager-only path remains a no-op. `test_recovery_cas_noop_refuses_spawn_and_restores_previous_record` verifies there is no subprocess spawn, the previous record is restored, and the request row remains unchanged.

`_RunInspection` now carries the request-row generation used for projection: request ID, workflow ID, run ID, request digest, creation time, state, and ledger `updated_at`. `_wait_for_worker_start` reads the current request row before each projection and attaches that exact generation. `_transition_request_row` compares it with a fresh ledger read before any transition. A terminal projection's display `updated_at` may come from files and is no longer compared with the ledger timestamp. The terminal CAS uses the captured ledger generation; a changed row is not promoted. Tests cover a file timestamp distinct from the ledger timestamp and a changed ledger generation that must leave the raw row untouched.

## Existing publication windows

The existing strict projection logic remains authoritative and was not duplicated:

- v2 `_inspect_strict_reserved_run` already keeps a terminal DBOS result pending while worker-entry publication is incomplete, and validates pre-DBOS startup evidence through `_pre_dbos_starting_evidence_is_consistent`.
- v3 `_inspect_d6_reserved_run` already uses the D6 tree projection, refreshes worker-entry publication, and checks root worker ownership before publishing terminal state.
- Existing contracts still reject invalid DBOS state, conflicting Agent/job/child evidence, missing or changed ownership, invalid terminal output, and incomplete entry publication. A live worker alone does not mask those failures.

The historical evidence remains non-causal: D4-I2 recorded about 0.753 s from bound terminal evidence to entry completion and a transient `needs_reconciliation` then `succeeded`; D6-I6 recorded about 10.6 s from spawn to DBOS ready, while the lifecycle/ready event gap was about 6 ms. The exact timeout-boundary inspection and PID were not captured in those runs. This phase does not claim those observations prove a particular historical root cause.

## Readiness deadline behavior

The normal poll path keeps its existing 10 s deadline and 50 ms interval. Each poll obtains a fresh request row before `_inspect_run` and records the worker launch generation and request-row generation used by that projection. Existing running, terminal, and definite worker-failure results continue through their normal path.

At the deadline, `_final_worker_start_inspection` performs at most one additional inspection:

1. Read current worker status and the request row again. The worker must still identify the same run, workflow, launch ID, and PID as the last observation; a changed worker launch discards the old observation and yields `needs_reconciliation`.
2. Use the freshly read request row for one final projection. If the ledger changed since the last poll, the earlier inspection is discarded; the final inspection uses the current row and can resolve to `running` or an authoritative terminal result.
3. Read status and row once more. The full worker generation (including state and return code), schema version, and request-row generation must still match the final projection inputs. A row change during this projection yields `needs_reconciliation`.
4. Return the fresh `running` or authoritative terminal projection. Return `starting` only for a verified v2/v3 candidate, with a `starting` request row and the same positively identified live worker. Integrity failure, unknown ownership, ambiguous dispatch, failed worker, changed generation, or other uncertainty remains `needs_reconciliation`.

This does not add a sleep, retry loop, timeout extension, poll cache, or redispatch. The caller can incur one additional full `_inspect_run` after the deadline; its incremental wall time was not measured separately. The extra final reads and inspection stay within the existing request path.

## Diagnostics

D6 saved-run startup now uses the existing `WorkflowStartupDiagnostic` stages and scope around manager startup and readiness wait, matching the v2 strict startup path. A deadline appends an allowlisted `worker_readiness_deadline` lifecycle event. It records final projected state, observed worker/request states, elapsed milliseconds, whether launch and request generations stayed the same, whether the worker is live, and a sanitized inspection reason. It does not include a path, exception text, workflow payload, prompt, token, or request contents.

The lifecycle reason allowlist includes `strict_execution_uncertain`; validated specific integrity reasons are retained where available, and other uncertain deadline outcomes use that category. A final state accepted after the deadline uses `readiness_timeout` to show that the deadline was reached even though the final projection resolved it. `same_request_generation=false` records that the ledger changed since the last poll or during final projection; a change before the final projection can still resolve through that fresh projection. Lifecycle logging remains best effort and GET handlers do not write events.

## Verification

Windows-native runs used the existing P2-D locked Temp environment at `%LOCALAPPDATA%\Temp\p2d-uv-ee003645`, Python 3.14.10, pytest 9.1.1, and `scripts/test_windows.ps1` with `--no-sync`. Each run used a unique retained short `cb-*` basetemp. The existing `.venv`, Console, and Bridge were not synchronized, repaired, stopped, or restarted.

- P4-B CAS/recovery corrections, readiness deadline boundary cases, and the new allowlisted diagnostic event: **14 passed** in the initial focused run. After the final request-row refinement, the generation-change, verified `starting`, terminal, integrity, changed-launch, P4-B ledger CAS, and deadline-diagnostic cases were rerun: **11 passed** in 6.16 s.
- Initial broader selection of existing v2/v3 startup/publication/DBOS tests, v2 service recovery integration, D6 saved API/native worker start and terminal projection, D6 manager failure diagnostics, native child crash/replay, Agent receipt recovery, GET read-only verification, P4-B worker-exit/recovery races, and the diagnostic-log suite: **37 passed, 2 skipped** in 122.26 s. The two skips are existing symlink tests because Windows symlink privilege was unavailable; the D6 and v2 integrations were rerun after the final refinement below.
- The focused `tests/test_workflows_startup_diagnostics.py` suite: **15 passed, 1 skipped**. One old assertion expected the lifecycle event to omit `previous_state`; P4-B's accepted CAS writer records the actual pre-transition row, so the test now verifies `queued` while retaining its secret-redaction and no-retry assertions. Its deadline-specific case was rerun after the final refinement.
- Ruff check and format check passed on the seven changed Python files; `mypy src` passed for 180 files; `python -m compileall -q src tests scripts` passed; `tests/test_python_module_size.py` passed (24 tests); `git diff --check` passed. The repository-wide size checker remains at **46 existing violations** (including the already oversized service and D6 integration test); this change added no new violating file or violation.
- The first attempt at this combined selection contained one incorrect node ID and collected no tests (pytest exit 4); the corrected selection above completed successfully.
- The D6 saved API/native worker projection and v2 service replay/recovery integrations were each rerun after the final deadline refinement: **1 passed in 31.10 s** and **1 passed in 10.47 s**, respectively.
- No P4-C performance A/B was run. The final-inspection incremental wall, exact deadline boundary timing on production, and historical D4-I2/D6-I6 causality remain unmeasured or unknown.

## Limits and handoff

- A request-row generation change before the final inspection discards the earlier inspection and causes one fresh projection on the new row. A further change during that projection yields `needs_reconciliation`; the code does not retry or justify an older projection with a newer row.
- A change during the one final projection is also rejected by the post-inspection generation checks. A later startup response can still race with a separate lifecycle event after those checks; P4-B CAS and worker-exit synchronization prevent stale writes from rolling back terminal state, while returned snapshots are refreshed through the existing projection path.
- Same-manager launch identity is checked. This does not introduce a distributed lock for an independent process recovering the same run.
- P4-C does not change P4-A terminal admission synchronization or P4-B worker-exit synchronization. P4-C is limited to #221 readiness/deadline handling and diagnostics; P3-C, P5, D7, and D8 remain out of scope.
- Pytest output and other raw artifacts remain under OS Temp; none were added to the repository.
