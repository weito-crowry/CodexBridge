# Workflow Performance P4-B: Worker Exit Terminal Synchronization

## Scope and base

- Issue #243 under #241. Base: `372816d0e46324ce5880f3e4d4ab9b67a2c63cb6` on `codex/workflow-perf-p0-p1-profile`.
- On a managed process exit, the service now performs one fresh authoritative projection and promotes only `succeeded`, `failed`, or `failed_to_start` request rows through the P4-A compare-and-set writer. Exit code alone never determines the request state.
- Recover mode verifies the existing run first, then changes an existing request row to `starting` with a fresh CAS before spawning the worker. This makes an already-promoted terminal row visible to admission while its recovery worker runs. A missing request row remains a no-op.
- GET projection, the default read-only capacity helper, DBOS replay/receipt behavior, persisted schemas, request identity, and worker exit events are unchanged. No polling task, production-state scan/write, operational POST, worker, Agent, or Codex execution was performed.

## Ownership and lifecycle

`WorkflowWorkerManager._observe_exit` still awaits only the process exit, records the manager state and return code, and appends the existing `worker_exited` event. It then schedules a separately tracked lifecycle task. `WorkflowWorkerHandle.wait()` therefore does not await filesystem/SQLite projection work, and shutdown terminate/kill deadlines complete before the bounded lifecycle-task drain begins.

The service lifecycle callback performs a read-only lookup of the existing request row and schema version, then runs `_inspect_run` in `asyncio.to_thread`. It continues only for an existing row with matching run, workflow, and request digest and a verified terminal projection. Missing/unsupported rows, active or uncertain projections, tampering, and read errors do not promote. Strict v2/v3 retain their existing binding and snapshot checks; schema 0 uses the existing legacy identity and projection contract.

Before the short terminal CAS, `sync_if_current_exit` holds the manager lifecycle lock and checks run ID, workflow ID, launch ID, PID, return code, and manager state against the current record. A stale exit from an earlier launch cannot write over a recover generation. The database writer checks schema and identity again and compares the observed state and `updated_at`; a concurrent request-state change becomes a no-op/conflict. Each successful state update emits the existing `workflow_state_changed` event after commit; a no-op does not emit a duplicate event.

The lifecycle task set consumes exceptions without exposing request content. Shutdown waits briefly, cancels outstanding projection tasks, and then gives an in-flight shielded CAS a finite completion window. Projection reads and CAS writes are separate, so cancellation during a `to_thread` read cannot cause a later write. An in-flight CAS is awaited after cancellation to learn its committed result. Tasks that exceed the bounded drain remain referenced until completion and make shutdown ownership incomplete. The additional lifecycle drain is bounded to 1.0 seconds before cancellation plus 10.5 seconds for a shielded write; it begins after worker wait/terminate/kill handling.

## Recovery and startup state

For `mode="recover"`, the manager notifies the service after its existing strict v2/v3 or legacy run verification and after installing the current manager record, but before creating the child process. Strict requests require the manager's successful strict verification marker and schema 1/2 binding revalidation. The service rereads the request row and uses identity/state/`updated_at` CAS; terminal-to-`starting` is allowed only on this verified recovery path. Refreshing an already-active `starting` generation also advances `updated_at`. A failed or uncertain spawn remains active/uncertain for later fresh admission projection and is never called successful from its process return code.

Service lifecycle writes now use the CAS writer rather than unconditional state updates. Late readiness writes compare the worker generation captured by the inspection, and terminal rows cannot be changed back to `starting`, `running`, or `needs_reconciliation`. General `StrictWorkflowRequestStore.update_state` behavior was not changed. Recovery is supported within the same manager/service process; an independent manager process does not share a distributed lock, and the service exposes no public recovery endpoint. A full cross-process recovery protocol remains outside this phase.

The existing worker manager remains the authority for the current launch record. The exit observer's process-wait task remains fast; projection and request-store I/O run in its separate lifecycle task. No startup poller or recurring task was added. Legacy schema 0 receives CAS terminal promotion and CAS recovery activation without schema migration.

## Verification

Windows-native focused runs used Python 3.14.10, pytest 9.1.1, DBOS 3.4.0 and the P2-D locked Temp environment at `%LOCALAPPDATA%\Temp\p2d-uv-ee003645`. Commands used `UV_PROJECT_ENVIRONMENT` for that Temp environment and `scripts/test_windows.ps1` with `--no-sync`; every pytest run used a unique short retained `cb-*` basetemp. The existing `.venv`, Console, and Bridge were not synchronized, repaired, stopped, or restarted.

The final focused pytest outputs remain outside the repository under `%LOCALAPPDATA%\Temp\cb-7666dbb8`, `cb-c7bda9ef`, `cb-8cb29fb6`, `cb-958edd19`, and `cb-b6d3234c`. No production payload or operational identifier was recorded.

- `tests/test_workflow_p4b_worker_exit_sync.py`: **12 passed** in 2.99 s. Covers legacy/schema-2 CAS, stale CAS and refreshed generation, worker wait independent of a blocked exit-sync task, finite shutdown drain, recover notification before spawn, projected success/failure/failed-to-start/uncertain outcomes, stale launch rejection, no request row, terminal recovery activation, and a late startup transition not overwriting terminal state.
- P4-B + P4-A terminal-admission + existing manager exit focus: **25 passed** in 4.10 s. This also checks P4-A's default read-only helper and terminal CAS/admission boundaries.
- D6 native saved-run execution plus completed-run recovery attach: **1 passed** in 32.45 s on the final adapter path. The integration asserts request state is synchronized after worker exit, recovery attaches without duplicating child work, and the request is terminal again after recovery exits.
- D6 native root-crash receipt replay and Agent dispatch receipt recovery: **2 passed** in 71.25 s. Both retain their existing replay and no-duplicate-dispatch assertions.
- Workflow service lifecycle/replay/failure/readiness/capacity focus: **11 passed** in 3.79 s. Concurrent identical-request/workspace/capacity plus read-only status/result GET: **4 passed** in 3.16 s.
- GET code was not changed.
- `mypy src`: **passed**, 180 source files. Final Ruff check and format check on the six changed Python files passed; `python -m compileall -q src tests scripts` passed. `tests/test_python_module_size.py` passed (24 tests). The repository-wide size checker reported the same 46 existing violations documented in P4-A after the request-state CAS adapter was moved into the terminal writer module; no new size violation remains. `git diff --check` is recorded at commit time.

The blocked-sync manager test proves that process exit wait returns while the exit-sync callback remains blocked; it is a deterministic scheduling assertion, not a production timing benchmark. No child CPU, SQLite statement count, or standalone projection latency was measured. Existing production evidence remains the prior P3-B read-only scan of 16 candidates (15 projected terminal, 1 uncertain; 62.983 s); it was not repeated. That 62.983 s is not attributed to the new exit observer and is not a P4-B before/after measurement. Once a managed worker's terminal row is synchronized, later admission scans can exclude it from the raw-active query. Pre-existing stale rows without a running managed exit still require P4-A's first verified admission projection.

## Limits and P4-C handoff

- Worker exit projection failures are logged by exception class and do not change process exit status. The next strict POST admission retains P4-A's fresh projection fallback.
- Manager-only runs with no request row do not create a ledger or row. No request database initialization or migration was added.
- The same manager serializes current-launch exit CAS with its lifecycle lock. A separate process invoking recovery is not protected by a new distributed lock; the supported service recovery behavior and this limitation should be considered in later operational design.
- Not run: production-state rescan or write, operational POST/GET, real worker/Agent/Codex, full pytest, D5 long recipe, D6 full operational acceptance, and P4-C readiness timeout/race work.

P4-C remains responsible for #221 readiness timing/race behavior and any broader cross-process lifecycle coordination. This phase does not change readiness timeouts, poll intervals, diagnostics allowlists, or operational configuration.
