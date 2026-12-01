# D5-I5 recipe evidence

Status: recipe and pure/strict-store checks are recorded below. A later isolated standard-DBOS execution reached DBOS `SUCCESS` and produced the expected two-item business outcomes; its pytest process exited 1 on an incorrect final diff-file expectation, which has been corrected but not rerun through the 1:49:34 DBOS path. See the final run record below. D5-I0 formal design remains DRAFT. No real Agent, operational Bridge, operational database, settings change, or restart was used.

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

## Strict-schema cache and final DBOS run

Profiling the actual I5 recipe before the optimization confirmed that official-schema validation dominated repeated validation of the same saved definition. In the same profiled process, the first `validate_workflow` call took 61.449s (59.148s in official schema validation); the second took 63.652s (62.078s in official schema validation). `jsonschema` `iter_errors`/`descend` accounted for the traversal. These cProfile timings include profiler overhead and are not directly comparable to unprofiled timings.

`validate_official_schema` now uses a bounded `lru_cache(maxsize=16)` for successful official-schema results only. Each call still reads the current schema UTF-8 contents; the key includes those exact contents and a strict JSON representation of the definition. Unsupported/non-JSON/cyclic/non-finite values bypass the cache. Schema, contract, binding, ETag, plan, manifest/request/ledger, authorization, and database state checks remain live and are not cached.

For the same real I5 recipe in one process after the change, cold `validate_workflow` was 31.269s, including 30.226s in schema validation (1 cache miss); warm validation was 1.789s, including 0.008s in schema validation (1 cache hit). This is about 29.5s less per warm validation in this measurement; no fixed performance threshold is asserted. `tests/test_workflow_official_schema_cache.py` initially showed the expected red state, then passed all 5 tests covering same-content reuse, changed definition, invalid definition, current/custom/missing schema contents, strict type distinctions, unsupported values, bounded eviction, and a non-D5 workflow.

The terminal DBOS run still had substantial execution time after that cache change. Read-only timing from its 260 completed operation rows showed 5,195.1 aggregate operation-seconds, median 18.16s, p90 33.56s, p95 39.74s, max 56.8s, and 6,454.9s from first operation start to last completion. This run did not capture per-operation CPU profiles, so these timings do not identify another specific pure computation to optimize. No second optimization was made without that root-cause evidence.

The first post-cache DBOS attempt exposed a deterministic fake-provider harness mismatch: the harness used nonexistent `PreparedProviderRequest.request` instead of its public `.operation` and `.session` fields. That fresh run was `run-39a3f86311194bf8aa0c3e2e0fe02974`, workflow `a8c2d6e3-b9bc-4a3d-a930-29bf53555cf6`; it ended PENDING after the runtime recorded `UNKNOWN/dispatch_uncertain`, with no accepted fake receipt. It is a harness diagnostic, not acceptance, and was not resumed or reused. The harness was corrected and a fresh pytest root was used.

| Final isolated run | Readback |
| --- | --- |
| pytest root | `C:\Users\weito\AppData\Local\Temp\pytest-of-weito\pytest-6677\test_saved_recipe_runs_repair_0` (dedicated fake workspace and state; no operational DB or protected `D:\CodexBridge\tmp`) |
| run / workflow | `run-d8dc2d91efe941d9a2b03637b9e0f141` / `2f8bb74a-03af-490a-a509-01723e779853` |
| DBOS | `SUCCESS`; 260 completed operation outputs, no operation errors, workflow output recorded |
| Workflow request record | The isolated request row remained `starting`: this test deliberately replaces the worker subprocess and directly enters the standard DBOS executor. Worker-supervisor terminal projection is not claimed by this fixture. |
| agent ledger / fake provider | 9 ACCEPTED invocation records with results; 9 dispatches, 9 observations, all remote states COMPLETED; 9 distinct turns; POST-equivalent fake dispatch count 9 |
| vectors and invocations | `[0,0]`: `454917359bc4d919a3be0b107787fb72077cc142acf1020bab7d8f13af6c6285`, `037c6097b3323d5ced41a88ebf4bf832a98e6b9d6e117ad3a927b84be671b624`, `b3c36471ead16cf55c847cedc72b93976eebdc2d9c7cfce3ed40bd8d9cb5dd2c`; `[0,1]`: `fa15a292d84781c7ac1186836d3772f7a8cb1c9e2fbde06164b7717bc7496bca`, `619f1f7c77101a1587fd1a9bd922a2b250677975e573536ef46e70b70b7b336b`, `0337feb35811d5edc4ce9f58bbe91839d53758f055968b784228e24c4d07bfe9`; `[1,0]`: `161c6b50dcadc2b47f2f3f186798598568f7961d1f58e31c05f2da769cb1d4a0`, `88a57e99857110315208548b5cf70d8d96aa41bbea1f81dc2a147ee3ebbb1642`, `f917d5923d1d545cd1ecdfef68921b53202256d9225b3131bd58af0fc8f3e07c` |
| recipe outcomes | Assertions passed before the final assertion: `range-repair` = 2 attempts / `ACCEPTED` / `break` / combined `OK`; `range-initial-ok` = 1 attempt / `ACCEPTED` / `break`; 3 test runs and 3 actual Git diff runs; independent target paths; all 9 turns unique; fixture test-file hashes unchanged; attempt 2 prompt carried `UPPER_BOUND_NOT_FIXED` and initial-OK prompt did not |
| test commands and final diff | The executed verification path produced repair NG then OK and initial-OK; expected exits are `[1,0]` and `[0]` from the terminal business results and fake-provider implementation. The exact exit-code assertion was after the failing diff assertion, so that assertion itself did not execute. Temp-repository readback showed only `targets/range_repair/src/bounds.py` changed; the initially-correct target had no diff. The test had incorrectly expected both files and now expects only the actually changed repair file. |
| pytest process | `1 failed in 6574.17s (1:49:34)`, solely at the incorrect diff-name assertion. The corrected assertion has not been rerun through the full DBOS path because this single run took 1:49:34. Thus the DBOS terminal result and business assertions above are evidenced, while the complete integration pytest is not marked PASS. |

The prior NOT_RUN attempts above remain historical evidence and are not reclassified. The final DBOS result is a later, fresh run; it does not resume or rewrite their request ledgers. After correcting the diff expectation, the bounded command containing the 5 schema-cache tests, recipe strict-store test, pure loop-decision test, real fixture test, and non-D5 baseline schema test passed: `9 passed in 31.35s`. The full DBOS integration test was not rerun after this assertion-only correction. Final checks passed: `uv run --no-sync ruff check src tests scripts` (`All checks passed!`), `uv run --no-sync ruff format --check src tests scripts` (`407 files already formatted`), `uv run --no-sync mypy src` (`Success: no issues found in 167 source files`), `uv run --no-sync python -m compileall -q src tests scripts` (exit 0), and `git diff --check` (exit 0). No full pytest suite was run.

The D5-I4A isolated Agent replay evidence is reused as allowed by the task: its fake run used four distinct outer/inner vectors, four invocation IDs and four fake POSTs, and the targeted checkpoint replay added no POST. The I4A test is `test_isolated_dbos_agent_repeat_until_runs_vectors_and_recovers_without_repost`; this I5 turn did not rerun it. See [D5-I4B production-admission evidence](D5-I4B-production-admission-evidence.md) for the existing I4A replay reference and the standard I4B entry evidence.

## I6 reproduction and expected result

Use the [recipe README](d5-i5-repair-loop-recipe/README.md) to copy `fixture-seed` into a new directory under a currently configured allowed root. The workspace is a dedicated temporary Git repository; baseline commit precedes the Workflow run. Do not use the product checkout, existing workspace, Bridge state, or shared staging/temp assets.

Expected baseline: `python -m unittest discover -s tests -v` exits 1, with only the lower- and upper-equality tests failing. Expected first repair: change `>` to `>=` only; verification still fails on the upper boundary; independent review runs `git diff -- src/bounds.py tests/test_bounds.py` and reports NG. Expected second repair: use the prior upper-bound finding to change `<` to `<=`; the exact command passes all 5 tests, review reports OK, and result is 2 attempts / `ACCEPTED` / `break`.

After the run, independently record the workflow/run IDs, definition revision, Agent invocation/thread/turn IDs, vectors, each attempt verdict, test exit/output, exact diff, `git status`, and before/after test hash. If the first repair fixes both boundaries, or any operation is uncertain, record what happened and do not claim staged NG→OK acceptance. Prompt restrictions are not filesystem authorization; the dedicated workspace and independent file/diff checks provide the fixture evidence.

At the time of I5 closeout, real-Agent I6 execution, operator Bridge update, independent post-run checks, and restart/recovery were NOT_RUN. The later I6 normal-path result is recorded separately in [D5-I6 operational acceptance evidence](D5-I6-operational-acceptance-evidence.md); I5's historical NOT_RUN and full DBOS-path pytest limitation remain unchanged.
