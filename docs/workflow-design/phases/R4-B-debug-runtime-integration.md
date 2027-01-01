# R4-B: DBOS runtime debug boundary integration

## Purpose and scope

R4-B connects the R4-A `DebugSessionStore` to strict and D6 root/child interpreter PRE boundaries. The runtime can pause at a breakpoint or the boundary after STEP, and resume the same DBOS workflow with a persisted permission command.

This phase is backend-only. It does not add user API, MCP, Console, jq inspector, Step Over/Out, or worker stop management. R3 derived execution is deliberately not connected to same-run debug control.

## Runtime path

- `Interpreter` invokes the optional debug hook from the existing PRE boundary after constructing the node identity and before action execution or dispatch. The identity includes the existing task identity, node pointer, loop iteration vector, ordinal, and scope. Observer/PED events remain observational; only the persisted R4-A session controls pausing.
- Strict and D6 root workflows open a store only when `debug_session.sqlite` already exists in the run-local directory. D6 child workflows use the existing child execution directory and the binding resolved from the D6 child ledger. Root and child stores therefore have distinct workflow targets.
- Each debug-enabled PRE visit performs one deterministic short preflight `DBOS.recv`, including visits that are not paused. That call stays first for the visit on every replay, so DBOS reuses the recorded empty result before any visit-specific permission receive. A running visit then returns immediately; a paused visit waits on its visit-specific topic. Non-debug runs do not install this hook or create receive steps.
- The external control transport persists the R4-A command envelope before `DBOS.send`, then sends that exact envelope with the persisted per-visit idempotency key. A retry reuses the same key and envelope. The receiver compares the received JSON with the persisted command and checks the run, target workflow, visit, node identity, command, and send key.
- The worker extends its timeout only for a matching root or D6 child binding whose verified session is PAUSED or has a validated PERMIT_RECORDED command, while that workflow is still active. Child bindings come from the D6 ledger. Missing, invalid, closed, or active-but-not-paused sessions retain the ordinary timeout. A debug-enabled wait continues to detect the existing shutdown request. The normal worker and DBOS executor/application identity are unchanged.
- After the strict or D6 root result and its existing success checks pass, the worker atomically marks the final visit PASSED and closes the matching session. D6 child sessions are closed only after their ledger-bound child workflow reports success. Repeating this reconciliation after a worker restart is idempotent; the workflow itself receives no new terminal DBOS step. Paused, failed, and uncertain runs are left open.
- Non-debug runs do not open a debug store, install a boundary hook, or add a DBOS receive step. R4-B only opens stores initialized by the authorized caller; store creation and user-facing enablement remain outside this phase.
- The D5 while path now initializes its normal termination value before the first iteration. This fixes the existing unbound-local failure on a normally completed loop body and leaves the existing condition, break, limit, and derived exit branches in place.

## Replay and side-effect boundary

The hook runs before the node action, agent dispatch, or child call. A paused Agent node therefore does not occupy an Agent dispatch slot. The DBOS receive is in the target workflow; `DBOS.send` remains in the outside control path so it does not add a step to the workflow being controlled. A persisted permission alone never releases the node. A received command must exactly match the persisted envelope for that visit.

Already-passed visits retain their recorded receive behavior on replay. A later visit uses its own topic and persisted send key, so an older message cannot grant permission to a different boundary. The short preflight is always the first receive step at a debug PRE, even if a replay observes a later store state. Debug-disabled workflows retain the prior DBOS step order and do not create debug state.

## Verification evidence

Tests used temporary directories and isolated SQLite/DBOS databases.

- `tests/test_workflow_debug_runtime.py tests/test_workflow_debug_session_store.py`: 45 passed, 2 skipped because Windows could not create the requested symlink/junction fixtures. Coverage includes DBOS restart/replay receive ordering, one effect per node, final visit/session closure, atomic retry after terminal persistence interruption, validated root/child timeout extension, and unverified child marker rejection.
- `tests/test_workflow_d6_i3a_native_child_execution.py tests/test_workflow_d6_i0_native_child_recovery.py tests/test_workflow_strict_startup_lifecycle.py`: 52 passed. This also covers normal D6/strict execution without a debug store.
- Changed-file Ruff check and format check passed; `mypy src` passed (298 source files), `compileall -q src tests scripts`, and `git diff --check` passed.
- Whole-repository Ruff checks report existing format/lint errors in untracked workspace assets. Those assets were left untouched; the changed-file checks above passed.

The R4-B PR targeting `dev` starts Windows CI. TaskHub #895 records the PR, exact commit, verification, and remaining scope.

## Out of scope

R4-E owns public control surfaces and creation/enablement of a debug session. Console rendering, jq inspection, Step Over/Out, worker cancellation, and live production acceptance are not included here.
