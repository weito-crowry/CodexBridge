# D5-I4B production-admission evidence

Status: implementation evidence for I4-B only. The formal D5-I0 contract remains DRAFT.
Baseline: `c994be24cf03bea909c8f89b55f7683466472f2d` (`origin/dev`, includes PR #229 / I4-A).

## Standard pure D5 run

- Isolated state/workspace roots: pytest `tmp_path` (no operational database, settings, or running Bridge were used).
- Workflow: `D5_I4B_PURE_EVIDENCE`
  - workflow ID: `f4a2a9e2-755f-4400-80d0-88adff4edad0`
  - run ID: `run-b447b0fb68c54dc899abe388a30ef7d2`
  - request ID: `d5-i4b-pure-request-0001`
  - standard entry: `WorkflowService.start_saved_workflow` → `WorkflowWorkerManager` → `worker_entry` → `execute_strict_ows_workflow`
  - result: `succeeded`, output `{"values":[4,8]}`, run-local `dbos.sqlite` present
  - readback: service status/list/result reader returned the succeeded result; same request replay returned the same run/workflow IDs; changed input under that request ID raised `WorkflowRequestConflict`.
- Admission used existing `strict_runtime_enabled`; Agent and codex-job flags remained off. The definition was saved through the regular strict store before admission.

## Standard Agent admission and DBOS entry

- Isolated state/workspace roots: pytest `tmp_path`; Agent provider/transport is the existing fake provider fixture.
- Workflow ID: `78429815-3d37-4c41-a969-6032d33fd787`.
- Run ID: `run-955de98526e34202878cae3343e0c6b9`.
- Request ID: `d5-i4b-agent-request-0001`.
- Standard entry: `WorkflowService.start_saved_workflow` → `WorkflowWorkerManager.start_worker` classification/configuration → `_strict_worker_adapter` → `DBOS.start_workflow(execute_strict_ows_workflow, ..., "authorized_agent")`.
- `WorkflowWorkerManager` selected `authorized_agent`, wrote the strict Agent worker configuration, and propagated the existing control token, bridge port, and `strict_agent_enabled=true`. The worker process spawn was replaced with a fake process so the test could inject its fake provider; the standard manager selection/configuration, service reservation, worker adapter, Agent ledger, and DBOS entry ran. The direct pure test above covers the actual worker subprocess path.
- Result: DBOS status `succeeded`; output context retained the normalized input. Agent ledger contained one invocation at vector `[[0]]`; fake provider recorded one POST for `issue=alpha`, `attempt=1`. The subsequent item was not invoked because the planned `break` control ran.
- Existing `strict_runtime_enabled` and `strict_agent_enabled` were on; the codex-job flag remained off. The same test rejected `isolated` worker mode before accepting `authorized_agent`.
- The I4-A nested repeat/For replay test remains in place and continues to assert its four distinct vectors and four fake POSTs, then resumes the failed receipt checkpoint without reposting.

## Handler and compatibility coverage

- The normal HTTP handler and MCP dispatcher validated and saved a marked pure D5 definition, read it, listed it, and updated it through the existing strict definition APIs. Revision 1 remained readable with its original source/ETag after revision 2 was created.
- Public validation rejects D5 without a strict contract, invalid loop control, an out-of-plan scope, and legacy `codex-job`/`mock-job` calls in a D5 task tree. Markerless Agent-under-For rejection remains covered by the existing I4-A regression.
- Existing D1–D4, legacy, authorization, request digest, Agent ledger, result envelope, and worker-mode regressions are run in the I4-B full-suite invocation recorded below.

## Full regression

| Check | Result |
| --- | --- |
| Windows Native `uv run --no-sync pytest -q` | 4,641 passed, 25 skipped, 5 failed in 1:46:17. The five failures were two D4 test hooks passing the removed private `d5_isolated` keyword and three old assertions expecting the normal validator to reject D5 even with a strict contract. The hooks/assertions were updated; all five affected cases passed in a focused rerun. Full suite was not repeated. |
| `uv run --no-sync ruff check src tests scripts` | PASS — all checks passed |
| `uv run --no-sync ruff format --check src tests scripts` | PASS — 405 files already formatted |
| `uv run --no-sync mypy src` | PASS — no issues in 167 source files |
| `uv run --no-sync python -m compileall -q src tests scripts` | PASS |
| `git diff --check` | PASS — no whitespace errors; Git emitted CRLF conversion notices for touched LF files |
| Affected failure rerun | PASS — 5 passed in 57.72s (two D4 parameter cases and three D5 validator compatibility cases) |
