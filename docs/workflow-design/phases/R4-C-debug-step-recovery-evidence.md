# R4-C: Step and replay recovery evidence

## Scope

R4-C verifies the existing R4-A durable session store and R4-B DBOS boundary
transport for same-run STEP and CONTINUE recovery. No production runtime or
SQLite schema change was needed: the tested behavior already follows the
approved R4 contract, and adding another durable state would duplicate the
visit, command, and DBOS receive evidence already retained by R4-A/B.

The regression fixture is isolated under pytest temporary directories. It
starts and terminates separate DBOS worker processes and uses an independent
effect ledger. No production worker, active run, HTTP/MCP surface, Console, or
user state was used.

## Verified behavior

- STEP passes its received visit once and pauses the next actual PRE visit.
  CONTINUE passes its visit and runs until an enabled breakpoint or terminal
  completion.
- Loop invocation identities retain the same node pointer, scope, ordinal, and
  iteration vector across replay. For and while body visits use distinct stable
  vectors. A selected switch branch reaches its own PRE hook; the unselected
  branch does not.
- Root and child workflows use their own run binding, debug store, workflow ID,
  visit topic, and send key. The nested multi-process test uses synthetic DBOS
  root/child workflows around `WorkflowDebugBoundary`: STEP permits the root's
  first PRE, the child pauses at its own first PRE, child STEP pauses its next
  PRE, and after child completion the root pauses at its next PRE. It verifies
  two distinct workflow targets and stores. It does not run the full
  `d6_native_executor` root-to-child workflow; that production integration
  remains covered by the existing R4-B executor/binding tests.
- Recovery was exercised after pause persistence, after permission persistence
  without DBOS.send, after DBOS.recv, after a durable effect step, and after the
  next visit was persisted but before its receive. Effects were recorded once.
  PERMIT_RECORDED alone did not let the workflow pass its receive.
- Re-sending the same request key reused the saved command and send key. A
  different key and an older visit message remain rejected by the existing
  R4-A/B contract tests.
- Startup with a different DBOS executor ID or application version did not
  recover a pending workflow. Recovery under the original worker identity
  succeeded.
- A normal debug-disabled workflow recorded no DBOS.recv operations. Existing
  R4-B timeout-restoration and terminal-closure coverage also passed.

## Verification

- `uv run pytest -q tests/test_workflow_debug_runtime.py tests/test_workflow_debug_session_store.py`
  — 51 passed, 2 skipped. The skips require Windows symlink/junction creation
  privileges unavailable in this environment.
- Baseline confirmation for the D5 defect: `interpreter.py` and the repeat-until
  test file matched `origin/dev` exactly, then the six repeat-until cases failed
  with `UnboundLocalError` for `termination`.
- `_run_d5_repeat_until` now initializes `termination = "condition"`, matching
  the existing while-loop default. This initialization-only fix passed the six
  repeat-until regressions (`6 passed, 45 deselected`) and is committed
  separately from R4-C as `3eaf814`.
- Regression command:

  ```powershell
  uv run pytest -q tests/test_workflow_d5_i2_structured_loop_execution.py tests/test_workflow_d5_i3b_durable_loop_execution.py tests/test_workflow_d6_i3a_native_child_execution.py tests/test_workflow_d6_i0_native_child_recovery.py tests/test_workflow_strict_startup_lifecycle.py
  ```

  Result after the initialization fix: 133 passed, including all six baseline
  failures.
- `uv run ruff check src tests scripts` — passed.
- `uv run ruff format --check src tests scripts` — passed.
- `uv run mypy src` — passed (298 source files).
- `uv run python -m compileall -q src tests scripts` — passed.
- `git diff --check` — passed (Git printed the configured LF-to-CRLF notices
  for the two edited Python tests).
- Windows CI run `53105328309` passed on R4-C code commit
  `7e75d393508ae322f8d2f25a9d209ed838f821b0`; the `windows-checks` job and all
  steps completed successfully. The evidence update will receive its own PR
  run before closeout.

## Files

- `tests/test_workflow_debug_runtime.py` — adds process-crash, nested target,
  stable identity, executor/version, and no-debug-history regressions.
- `tests/r4_b_debug_runtime_worker.py` — adds isolated crash points and nested
  root/child workflows for those tests.
- No production runtime or persistent schema files changed.

Branch: `taskhub/895-r4-c-step-recovery`, based on dev merge
`d0462bb34e30d6f18f1da65b480b13e43e7cdc6f`.
