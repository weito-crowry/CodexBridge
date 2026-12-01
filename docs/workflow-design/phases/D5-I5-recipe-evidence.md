# D5-I5 recipe evidence

Status: recipe and pure/strict-store checks are recorded below. The standard DBOS Agent execution did not reach a terminal result in this turn and is **NOT_RUN for acceptance**. D5-I0 formal design remains DRAFT. No real Agent, operational Bridge, operational database, settings change, or restart was used.

Baseline: `origin/dev` `afb74c7f9d847f4111076cb10ee54abe1612ca5d` (PR #230 merged). Work branch: `codex/workflow-d5-i5-repair-loop-recipe`.

## Recipe

[D5-I5 repair-loop recipe](d5-i5-repair-loop-recipe/README.md) contains the saved definition, strict contract, example input, and isolated I6 seed. It reuses the D4 repair, gate, verification, machine, review, and combined result shapes. Outer marked For items and inner marked Repeat-Until attempts are expressed in OWS; no business logic was added to Bridge runtime code.

The input specifies a positive `max_attempts`, per-role model/effort/timeout, stable issue IDs, repair/acceptance requirements, fixture, allowed files, exact verification command, and exact review diff command. Each issue uses the same saved workspace root. The output projects `issue_id`, `attempt_count`, `business_status`, `termination`, and final D4-shaped evidence. DBOS lifecycle status and business verdict remain separate.

## Completed checks

| Check | Result |
| --- | --- |
| `test_saved_recipe_validates_normalizes_and_registers_through_strict_store` | PASS |
| `test_loop_decision_stops_unknown_before_retry_and_rejects_at_limit` | PASS: NG at limit → REJECTED; initial OK → ACCEPTED; review UNKNOWN with machine NG → UNKNOWN/stop; machine UNKNOWN → stop; repair UNKNOWN → stop |
| `test_staged_fixture_runs_baseline_partial_and_final_tests_and_real_git_diff` | PASS: baseline has two boundary failures; lower-only attempt still fails upper boundary; final change passes 5 tests; real Git diff is checked; test file hash and allowed path are checked |
| Combined focused command for those three tests | Initial run: `3 passed in 121.62s`; final verification run: `3 passed in 406.74s` |
| Existing single-step DBOS control (`test_dbos_retrieval_preserves_safe_strict_reason_code`) | PASS, `1 passed in 15.45s`; diagnostic only, not D5 recipe acceptance |
| Real Agent / operational Bridge / I6 | NOT_RUN, as scoped |

Focused command:

```powershell
uv run --no-sync pytest -q `
  tests/test_workflow_d5_i5_repair_loop_recipe.py::test_saved_recipe_validates_normalizes_and_registers_through_strict_store `
  tests/test_workflow_d5_i5_repair_loop_recipe.py::test_loop_decision_stops_unknown_before_retry_and_rejects_at_limit `
  tests/test_workflow_d5_i5_repair_loop_recipe.py::test_staged_fixture_runs_baseline_partial_and_final_tests_and_real_git_diff
```

Final static checks also passed: `uv run --no-sync ruff check src tests scripts` (`All checks passed!`), `uv run --no-sync ruff format --check src tests scripts` (`406 files already formatted`), `uv run --no-sync mypy src` (`Success: no issues found in 167 source files`), `uv run --no-sync python -m compileall -q src tests scripts` (exit 0), and `git diff --cached --check` (exit 0). No full pytest suite was run.

The staged fixture unit test uses a pytest temporary Git repository and executes the exact input command and exact review diff command. The I6 seed's unchanged test file SHA-256 is `B5B97BA1644305106C18F4D4FD233227FF7B8EA4941598A06A0E6DD4D046CBE4`; `src/bounds.py` seed SHA-256 is `83955163486EF8F2B2D704F2B68219AAAAE32217F9273403AF0E25A6785F4E5E`.

| Requested case | Evidence status |
| --- | --- |
| NG→OK, two attempts, prior findings carried | Fixture/decision pieces PASS in pure tests; recipe-specific DBOS Agent execution NOT_RUN |
| Initial OK, one attempt | Decision expression PASS; recipe-specific DBOS Agent execution NOT_RUN |
| NG at configured attempt limit → REJECTED | PASS in pure decision test (attempt 2 with max 2) |
| repair UNKNOWN stops, and review UNKNOWN + machine NG stops | PASS in pure decision test; no retry is selected |
| Two outer items, independent scope/target/carry | Assertions are in the standard DBOS integration test, but the run was interrupted before any Agent dispatch; NOT_RUN |
| Same-vector replay adds no POST | Reused prior D5-I4A isolated replay evidence; not rerun in I5 |

## Standard DBOS execution attempt

The recipe-specific integration test saves the real recipe, calls `WorkflowService.start_saved_workflow`, uses the existing `WorkflowWorkerManager` and `_strict_worker_adapter`, and enters `execute_strict_ows_workflow` through DBOS with a fake provider. Its bounded two-item fixture covers a staged NG→OK repair followed by an initial OK; the two IDs have independent target paths in the same workspace. Assertions cover carry, the 9 expected Agent calls/turn IDs, 3 exact test commands, 3 exact Git diff commands, test hashes, and nested iteration vectors.

That test did not complete. Isolated state and DBOS evidence was read back from pytest temporary directories; no user workspace or `D:\CodexBridge\tmp` was involved.

| Attempt | Readback | Result |
| --- | --- | --- |
| Five-scenario matrix, before trimming the DBOS fixture | run `run-604ebe12f4824585b5e5cd7f6eaab906`, workflow `f3ceb75d-0f5f-47b8-95a5-a79ead076061`; PENDING, 0 DBOS operation outputs, 0 Agent invocations | Interrupted during initial DBOS scheduling; NOT_RUN |
| Two-item representative matrix | run `run-d12e8074ce494c50a9dc726fea529750`, workflow `2eca4e38-721d-455d-a527-1a1b720683b0`; PENDING, 12 completed DBOS operation outputs, 0 Agent invocations | Interrupted before first Agent dispatch; NOT_RUN |
| Same workflow-ID DBOS resume | Same run/workflow IDs; operation outputs advanced from 12 to 13; status remained PENDING and ledger remained at 0 invocations | Interrupted before Agent dispatch; NOT_RUN |
| Subsequent two-item run | run `run-e67b744ae15644599dc288355825e195`, workflow `89f4b617-d18c-401f-b262-e278e4686ef5`; PENDING, `started_at_epoch_ms` unset, one completed DBOS operation output (62.6 seconds), 0 ledger invocations | Read back after the long run was interrupted; no fake-provider POST; NOT_RUN |
| Final wait-through two-item run | run `run-262fd78d0a7041689d774447885c4534`, workflow `6ab3b404-af49-40ef-b68b-60a08f2f09ce`; PENDING, 15 completed DBOS operation outputs, 0 ledger invocations; no Agent vectors or invocation IDs were recorded | Interrupted after 15 outputs; no dispatch was evidenced; NOT_RUN |
| Same workflow-ID resume | Same run `run-262fd78d0a7041689d774447885c4534` and workflow `6ab3b404-af49-40ef-b68b-60a08f2f09ce`; DBOS recovery attempts `2`; outputs progressed from 15 to 33; PENDING with no workflow result; one ledger record at vector `[0,0]`, invocation `f5b09a65c76cf698f359ec7adb8c562cbd6fa0f940c51e46156f9bcd272c72c2`, state `MAYBE_SENT` | Continued only the existing workflow ID. No second Agent invocation appeared in readback; in-memory fake POST count and final outcome were not established. The local fake resume process was stopped after slow progress; acceptance remains NOT_RUN |
| Schema-trace attempt | No run/workflow ID was allocated; stopped before run reservation after more than 5 minutes. `faulthandler` located the active stack in `jsonschema.validators.descend`; no DBOS database or Agent invocation was created | Diagnostic only; NOT_RUN |

The two-item runs' first DBOS operation outputs took roughly 52–79 seconds to appear. A separate local timing profile measured `validate_workflow` at 33.4 seconds, repository validation at 27.7 seconds, and repository create at 57.2 seconds; schema `check_schema`, contract compilation, and input normalization took under 0.2 seconds each. This is a measured validation/runtime cost, not a recipe acceptance result or a new safety gate. The stack trace shows JSON Schema traversal on the slow path but does not establish that as the sole cause of the PENDING DBOS run. The final attempt reached local `WorkflowService.start_saved_workflow` and manager admission, then remained PENDING. Its later same-ID resume advanced to vector `[0,0]` with `MAYBE_SENT`; that is ambiguous dispatch evidence only, because the fake provider's in-memory POST count, receipt, and reply were not established. Therefore NG→OK, initial OK, and two-item isolation are **not claimed PASS through DBOS**. The pure recipe decision and staged fixture results above remain separate PASS results.

The D5-I4A isolated Agent replay evidence is reused as allowed by the task: its fake run used four distinct outer/inner vectors, four invocation IDs and four fake POSTs, and the targeted checkpoint replay added no POST. The I4A test is `test_isolated_dbos_agent_repeat_until_runs_vectors_and_recovers_without_repost`; this I5 turn did not rerun it. See [D5-I4B production-admission evidence](D5-I4B-production-admission-evidence.md) for the existing I4A replay reference and the standard I4B entry evidence.

## I6 reproduction and expected result

Use the [recipe README](d5-i5-repair-loop-recipe/README.md) to copy `fixture-seed` into a new directory under a currently configured allowed root. The workspace is a dedicated temporary Git repository; baseline commit precedes the Workflow run. Do not use the product checkout, existing workspace, Bridge state, or shared staging/temp assets.

Expected baseline: `python -m unittest discover -s tests -v` exits 1, with only the lower- and upper-equality tests failing. Expected first repair: change `>` to `>=` only; verification still fails on the upper boundary; independent review runs `git diff -- src/bounds.py tests/test_bounds.py` and reports NG. Expected second repair: use the prior upper-bound finding to change `<` to `<=`; the exact command passes all 5 tests, review reports OK, and result is 2 attempts / `ACCEPTED` / `break`.

After the run, independently record the workflow/run IDs, definition revision, Agent invocation/thread/turn IDs, vectors, each attempt verdict, test exit/output, exact diff, `git status`, and before/after test hash. If the first repair fixes both boundaries, or any operation is uncertain, record what happened and do not claim staged NG→OK acceptance. Prompt restrictions are not filesystem authorization; the dedicated workspace and independent file/diff checks provide the fixture evidence.

I6 real-Agent execution, operator Bridge update, independent post-run checks, and any restart/recovery are NOT_RUN in I5.
