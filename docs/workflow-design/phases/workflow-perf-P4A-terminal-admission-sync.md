# Workflow Performance P4-A: Strict Admission Terminal State Synchronization

## Scope and base

- Issue #243 / performance work under #241. Base: `c5b57ef6c84265b442bf0338e9a6c009f276105b` on `codex/workflow-perf-p0-p1-profile`.
- P4-A synchronizes only a raw-active request row whose fresh `_inspect_run` projection has verified an authoritative `succeeded`, `failed`, or `failed_to_start` state, during a new strict saved-run POST admission. It does not change GET projection, worker exit observation, recovery execution, polling, or request schema.
- P3-B's process-local verified-workspace reuse remains in place. P2-B's rejected graph cache was not reintroduced.
- No production request ledger was rescanned or changed in this phase. No operational HTTP POST, worker, Agent, or Codex execution was performed.

## Existing production evidence

P3-B recorded one read-only scan of 16 production raw-active candidates: 15 projected terminal and one `needs_reconciliation`; formats were v2=12, v3=3, legacy/missing=1. The 16-row scan took 62.983 s. Two v2 reserved-verification calls accounted for 44.853 s inclusive wall (20.244 s and 24.609 s). The scan and its limits are documented in [P3-B admission candidate profile](workflow-perf-P3B-admission-candidates.md).

P4-A did not repeat that scan. Based on the P3-B ordering and timings, a later scan after those 15 terminal rows have been synchronized is estimated at about 3.277 s for the remaining uncertain candidate. This is an estimate, not a measured before/after production result; a future admission can also stop earlier on a conflict, and candidate state may change between requests.

## State and verification contract

The existing candidate query remains unchanged: raw `queued`, `starting`, `running`, `needs_reconciliation`, and `unknown` rows, newest first, with the 100-candidate cap. Each candidate still receives a fresh `_inspect_run` projection. Only its three existing authoritative terminal outcomes are eligible for promotion. Raw request state, worker exit code, or one status file alone cannot promote a row. Active, uncertain, invalid, tampered, or `needs_reconciliation` projections remain active for admission accounting and fail closed as before.

- **Strict v2:** the existing readonly reserved-run verification, manifest/request identity checks, and current allowed-root validation must succeed. The inspection carries the verified binding only for a verified terminal result.
- **Strict v3:** readonly format classification, `verify_reserved_d6(historical_readonly=True)`, and manifest identity checks must succeed. The inspection carries the reservation from that same verification only for a verified terminal result.
- **Legacy:** promotion is allowed only when the existing inspection classified the candidate as legacy and supplied no strict metadata or binding. A strict v2/v3 verification failure cannot fall back to legacy.

The verified binding/workspace values are call-local. No result is cached across admission requests. The default `_assert_strict_admission_capacity` mode remains read-only; only `_admit_strict_saved_run` and `_admit_d6_saved_run` explicitly enable promotion for a new request, inside their existing start lock. Existing-request replay returns before this capacity writer and does not spawn another worker.

## Writer and concurrency behavior

`StrictWorkflowRequestStore.promote_terminal_state` opens the existing WAL database in `mode=rw`, verifies the expected schema version and complete schema, and uses a short `BEGIN IMMEDIATE` transaction. It does not initialize or migrate the database, change journal mode, or hold a write transaction during file/DBOS projection.

For strict rows the writer compares the inspected reservation and its source/binding rows, including run/workflow/request identity, definition revision/source hash, contract and input digests, format version, and graph digest where present. For every row the SQL update is a CAS over request ID, workflow ID, run ID, request digest, creation time, observed raw state, and observed `updated_at`. If the row changed, admission ends with a conflict instead of using the stale projection. A row already at the same terminal state is a no-op. A storage/schema failure maps to service unavailable and does not release capacity.

Each verified terminal candidate commits independently before later workspace/capacity checks. Thus a later rejection does not roll back terminal synchronization already observed in the same scan. The existing 100-candidate cap, two-active-workflow limit, overlap checks, replay identity, and fail-closed decisions remain unchanged. A manager record still reporting `running` with no return code blocks promotion during the start/exit transition window.

After a successful state commit, the code appends the existing allowlisted `workflow_state_changed` bridge event. No event is appended for a CAS no-op or failed update. The event is deliberately not part of the SQLite transaction; event-write failure after commit was not fault-injected in this phase.

## Recovery boundary

The service's `start_worker` call sites use `mode="start"`; the current service has no automatic `mode="recover"` call site. `WorkflowWorkerManager` still exposes explicit recover mode. The existing D6 integration test shows a completed DBOS workflow can be attached in recover mode without changing the root/child DBOS rows or child receipt count, but that long integration test was not rerun for P4-A.

The admission scan also reads the current process's worker-manager status and refuses to promote while that manager reports the candidate as running. This prevents a local startup/exit window from being hidden by the request-row update. P4-A does not coordinate an independently invoked recovery worker in another process with the request ledger; the existing service does not expose such a recovery path. P4-B should align worker exit and startup/recovery observations and verify any cross-process lifecycle race before broadening synchronization.

## Verification and measured fixture behavior

Focused Windows-native tests used the P2-D locked Temp environment via `scripts/test_windows.ps1` with `--no-sync` and a unique short basetemp. The existing `.venv`, Console, and Bridge were not synchronized, repaired, stopped, or restarted.

- The mixed isolated candidate fixture covers verified v3 and v2 terminals, legacy terminal, and an uncertain active row. The default helper leaves the ledger unchanged. The POST writer promotes only the three terminal rows; the next scan inspects only the still-active row (4 inspections on the first writer scan, 1 on the next scan). Projection is stubbed in this call-count fixture, so no comparable wall-time claim is made.
- An actual v2 pre-start failure projects to `failed_to_start`, promotes only in explicit writer mode, and is not reinspected on the next admission scan. Allowed-root verification failure and tampered strict identity remain rejected.
- CAS timestamp, request identity, and binding mismatch; writer failure; same-process worker-start window; capacity rejection; and workspace-overlap rejection were covered. In both later-rejection cases, an earlier verified terminal commit remains persisted. Repeated same-request replay skips the writer and worker start.
- Lifecycle events are emitted once after successful promotion for v2, v3, and legacy fixtures; the no-op path emits no second event.
- Existing readonly GET coverage for workflow status/result continues to assert unchanged request database bytes/query-only counts. GET handlers were not modified; the default capacity helper also remains readonly.
- Focused command through the Windows wrapper: P4-A tests, all `test_workflow_d1_i5b1_service_gate.py`, the D6 manager/admission gate, and the strict pre-start failure capacity regression: **71 passed** in 71.79 s after the CAS module extraction. The final wrapper basetemp was `cb-1a8f8344` under the OS Temp directory; raw pytest output remains outside the repository.
- Ruff check, Ruff format check, `mypy src` (180 source files), focused `compileall`, and `git diff --check` passed. `tests/test_python_module_size.py` passed (24 tests). The repository-wide `scripts/check_python_module_size.py --check` remains red with 46 violations across existing files that have no reviewed baseline. At the base, `service.py` was already 5,244 lines / 221,835 bytes and `test_workflow_d6_i5c2_production_integration.py` was 52,464 bytes. After extracting the CAS SQL, `strict_requests.py`, the new terminal writer module, the new P4-A test, and the changed D1 test are below their configured limits; the existing oversized service and D6 integration test remain reported. No size-policy baseline or threshold was changed.

## P4-B handoff and limits

P4-A removes repeat projection of terminal rows on later strict POST admissions, after the first fresh verified projection. It does not reduce the first admission's projection cost, repair the outstanding uncertain candidate, write request state from GET, change worker-exit behavior, add a poller, or solve cross-process recovery races. P4-B should address worker-exit synchronization and delayed/competing observations while retaining fresh projection, reservation identity, CAS, read-only GET, recovery, and replay contracts. P4-C remains the separate #221 timing/race work.

Not run: production rescan or write, operational HTTP POST/worker/Agent/Codex, D6 full operational acceptance, long D5 recipe, full pytest, P4-B/P4-C, or a comparable fixture wall-time benchmark. The 3.277 s next-scan value is estimated only.
