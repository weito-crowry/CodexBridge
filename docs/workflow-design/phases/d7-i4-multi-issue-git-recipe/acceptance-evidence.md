# D7-I4 isolated acceptance evidence

## Scope and environment

- **Base HEAD:** 77d62f43a125e07a2f2a16fbc0b6465c38911154 on codex/workflow-d7-i0-i1-composition.
- **Host:** Windows native, Python 3.14; locked Temp environment C:\Users\weito\AppData\Local\Temp\d7i2uv-73cccea0.
- **Runner:** scripts/test_windows.ps1 with its locked/no-sync invocation, PYTHONUTF8=1, and a fresh short OS-Temp basetemp per command. No pytest xdist workers.
- **Isolation:** D6 native DBOS state, the workspace Git repositories, and local bare remote were all under each test's retained basetemp. No production repository/remote, real Agent/Codex, Bridge/Console/worker, production state/config, public API, or GitHub API was used.
- **Code scope:** I4 adds recipes and fixture tests only. The only product-code edits are the requested I3-C3 review fixes: decode ls-remote ref output as strict UTF-8 and recheck the configured remote URL digest before push and after successful ref readback. Existing C3 wire, checkpoint identity, and ordinary nonforce push behavior are unchanged.

## Recipe contract

The root validates unique stable issue IDs and Git policy before starting a child. It checks the expected attached branch and initial HEAD plus clean worktree/index. Invalid input yields INVALID_INPUT; an unavailable or mismatched initial Git observation yields business UNKNOWN, started_issue_count=0, and an input-ordered NOT_STARTED suffix.

The root calls one statically pinned D6 v3 child revision per Issue. Each child retains the I2/D5 repair, machine verification, read-only review, combined judgment, findings carry, and bounded Repeat-Until semantics. It compares the Agent report against fresh Git path observations and its allowed path set. A disallowed path or uncertain evidence stops that child as UNKNOWN before verification/review or Git mutation. UNKNOWN is not retried; confirmed NG carries findings only within that Issue and is REJECTED at the attempt limit.

After combined OK, the child stages the observed allowed path set, creates one local commit, then independently reads back branch, HEAD, path set, and clean index/worktree. A mutation/postcheck uncertainty is reported as UNKNOWN; existing local changes are retained without rollback. The root appends the typed child result once, advances the expected HEAD only for an accepted commit, and starts the next Issue only after ACCEPTED. Only an all-accepted batch with push_enabled=true invokes one normal push; a push failure keeps the Issue results accepted and marks the batch UNKNOWN. With push disabled, the batch can be accepted locally with NOT_REQUESTED.

The recipe folder contains root/child YAML and contracts, and examples for accepted, rejected, unknown, duplicate-ID, and unauthorized-path cases. commit_evidence is explicitly initialized so an early UNKNOWN can be projected under the strict output contract. Because this adds a task before the loop, the child loop pointer and contract owner scopes consistently use /do/10/repair_loop and /do/10/repair_loop/do.

## Native fixture behavior

The test provider deterministically edits only the fixture's selected source file. Verification checks the requested command ID/string against the fixed tests/d7_i4_verify_fixture.py command, then invokes its fixed argv with shell=False. Review executes the fixture's fixed read-only git status and git diff commands. These are fixture behaviors, not real Agent actions or production test evidence.

The final native module run passed both cases: 2 passed in 644.17s, pytest and wrapper exit 0, retained basetemp C:\Users\weito\AppData\Local\Temp\cb-a0618314.

### Accepted batch

- Issue A was NG to OK over two attempts; Issue B was OK in one attempt. The fixture recorded 9 Agent dispatches, 3 actual fixed verification command executions (exit codes 1, 0, 0), 3 read-only Git reviews (NG, OK, OK), two pinned child invocations, two child receipts, and root plus both children in DBOS SUCCESS.
- A1 findings were carried to A2 and were absent from B1. Each Issue's result and attempt scope remained separate.
- The two local commits formed the exact parent chain: initial 53160fac43ac935e5e942812e1823287c963d71d to Issue A ea69892da1f6b918173d109c571fd0ba478726e6 to Issue B bb735ee9aea23d6c92adf1dec674a9f8c91c564a. Their committed path sets were respectively src/issue_a.py and src/issue_b.py.
- The bare remote's refs/heads/main ended at Issue B's commit. Test-only event records showed exactly one push command (return code 0) and the phases prepare to push-command to apply; prepare/apply used the same prepared digest. The local worktree and index were clean.

### Unauthorized-path stop

- Issue A completed and remained committed locally: initial affa975d7b7a7e89b9c168bfbeef1b7f66259b65 to Issue A 61cab24782d580a13a99e80d704ff24d41c09ad8.
- Issue B's fake repair wrote src/unauthorized.txt, outside its allowed set. The recipe returned Issue B UNKNOWN after one repair attempt, did not invoke its verification or review, did not run push prepare/apply or a push command, and returned Issue C as NOT_STARTED with attempt count 0. Aggregate counts were accepted 1, unknown 1, not started 1.
- The unauthorized file remained in the isolated worktree, Issue B's tracked source stayed unchanged, and the remote ref stayed at the initial commit. The fixture recorded 7 Agent dispatches total, with only Issue A's two verification runs and two reviews.

An earlier stop run failed only because the test expected three verification/review records, although the unauthorized-path contract correctly skips Issue B's verification/review and produced two each for Issue A. The expectation is now 2/2, and the final two-case native module passed.

## C3 review follow-up

The strict UTF-8 ls-remote parser was exercised against a Unicode branch ref. Remote URL identity is rechecked immediately before the normal push and after matching remote readback; a changed URL before push produces precondition_failed without writing either local fixture remote, and a changed URL after push reports unknown instead of a false success.

Focused C3 regression command passed: 23 passed in 91.74s, wrapper/pytest exit 0, retained basetemp C:\Users\weito\AppData\Local\Temp\cb-b69ce8ff.

## Recipe tests and corrections

Final focused recipe command passed: 4 passed in 18.12s, wrapper/pytest exit 0, retained basetemp C:\Users\weito\AppData\Local\Temp\cb-4b5f1b1d. It checks both contracts and D6 graph validation, duplicate IDs, invalid branch and dirty initial Git policy, allowed/unauthorized paths, stage failure, commit uncertainty preserving candidate identity, REJECTED at the attempt limit, mixed machine NG plus review UNKNOWN, batch push failure/unknown while retaining accepted issue count, push-disabled NOT_REQUESTED, and strict UNKNOWN result projection with initialized commit evidence.

During repair, a first static run exposed stale scope pointers after inserting the commit_evidence initializer: YAML task expressions and contract owner_scope still referred to /do/9/repair_loop. Both were updated to /do/10/repair_loop, after which strict D5 structured-loop compilation/normalization and all four recipe tests passed. A separate initial YAML parse failure from the unquoted inline object was fixed by quoting the expression scalar.

## Verification commands and boundaries

    $env:UV_PROJECT_ENVIRONMENT = 'C:\Users\weito\AppData\Local\Temp\d7i2uv-73cccea0'
    $env:PYTHONUTF8 = '1'
    .\scripts\test_windows.ps1 -PytestArgs @('-q', 'tests/test_workflow_d7_i4_recipe.py')
    .\scripts\test_windows.ps1 -PytestArgs @('-q', 'tests/test_workflow_d7_i4_native_recipe.py')
    .\scripts\test_windows.ps1 -PytestArgs @('-q', 'tests/test_workflow_git_push.py', 'tests/test_workflow_d7_i3c3_push_runtime.py')

The native fixtures assert local Git object/ref/path evidence and typed receipts; fake Agent judgments are not independent product approval. Tests do not cover real Agent/Codex behavior, real remotes/credentials/hooks, GitHub/CI, production startup, I5 operations, content-level proof for same-path edits, or atomic exclusion of concurrent external Git changes. D7 formal design remains DRAFT. I5 and D8 remain outside this acceptance.

Ruff check and format check passed on the eight changed Python files. compileall -q src tests scripts passed. mypy src passed with no issues in 188 source files in a new locked Temp environment, C:\Users\weito\AppData\Local\Temp\d7i4uv-b84c2. In the reused d7i2uv environment, the selected Python and mypy were both under that Temp environment, mypy_extensions had an import spec, and PYTHONPATH/MYPYPATH were unset, but mypy still failed to resolve that module as builtin. A separate Temp environment was created with uv sync --locked --no-install-project and the existing dev/console/workflows extras; no existing .venv or uv.lock was changed.

The indexed module-size checker exited 1 with the repository's 46 existing violations; it listed no changed file and no new violation. The I4 test modules are below the configured review threshold. The checker baseline was not changed. git diff --cached --check passed after staging the intended files.

## I4-R review fixes

- **Review base:** `641305bb507d74c66953fee60f657b1d11ecac6e` on `codex/workflow-d7-i0-i1-composition`.
- Git observation gates now validate the success DTO and required path-array shapes before expanding arrays. A failure DTO becomes an explicit invalid gate result with empty evidence arrays; it cannot become an empty-change success. The before-repair gate also enforces the allowed path set and a clean first attempt. Repair, review, staging, and final readbacks consistently check observed HEAD/branch against the inspect-index HEAD/ref, with `base_is_ancestor=true` required for successful observations.
- Post-stage acceptance requires the returned staged-index fingerprint, HEAD, branch, and paths to match the fresh index observation. `commit_staged` now consumes the fingerprint and path list from the stage result. Finalization retains candidate OID and operation status separately from `commit_sha`; only accepted commits are projected as `commit_sha`. Stage and commit failures retain compact status/error evidence through the child output and the root `issue_results` variable schema. Root sequencing also checks child `issue_id`; recipe OIDs are canonical lowercase.
- The two final native attempts were preceded by two diagnostic failures: the first exposed that `yaml.safe_dump` of the expanded child definition exceeded the existing 65,536-byte source limit; after shortening repeated shape checks, a later native run exposed that the root variable item schema had not yet admitted the child’s new `candidate_oid`, `stage_status`, and `git_error` fields. The recipe was shortened to 65,467 bytes after `yaml.safe_dump` and the root variable schema was aligned with its output issue-result schema. These were corrected without runtime/schema changes.
- Focused command: `scripts/test_windows.ps1 -PytestArgs @('-q','tests/test_workflow_d7_i4_recipe.py')`, using locked Temp environment `C:\Users\weito\AppData\Local\Temp\d7i4uv-b84c2` and sequential workers. Final result: **9 passed in 16.47s**, wrapper and pytest exit 0; retained basetemp `C:\Users\weito\AppData\Local\Temp\cb-1cd59e80`. This covers failure DTO gates, unauthorized paths, branch/index mismatch, staged fingerprint mismatch, final index mismatch, unknown commit/stage projection and root issue identity.
- Final native command: `scripts/test_windows.ps1 -PytestArgs @('-q','tests/test_workflow_d7_i4_native_recipe.py')`, same locked Temp environment, sequential workers. Final result: **2 passed in 815.13s**, wrapper and pytest exit 0; retained basetemp `C:\Users\weito\AppData\Local\Temp\cb-05581bb6`.

### Final native results

- **Accepted batch:** A was NG then OK over 2 attempts; B was OK in 1. The root and both children ended DBOS `SUCCESS`; there were 2 child receipts, 9 fake Agent dispatches, 3 fixed verification-command executions, and 3 fixture read-only reviews. Local commits were `0c912f04a318fab811a714a385fd18e12699ec45` → A `def7c076064624d3591547d4cde0aea1d749e1e3` (`src/issue_a.py`) → B `4813048c51c1a7bc5dbb44aad20779f87a7fb7e3` (`src/issue_b.py`). The isolated bare remote ended at B; one push was recorded; local index/worktree were clean.
- **Unauthorized-path stop:** A remained accepted locally (`0eb00b73eba1150db0ec5e0a1d76f7d35b96dc06` → `16689adac60e536aeb66ff5c95788a66aa213232`). B returned UNKNOWN after one repair with the unauthorized file retained; its verification/review, commit, and push were not run. C was NOT_STARTED with attempt count 0; counts were accepted 1, unknown 1, not started 1. Remote remained at the initial commit and no push event was recorded. Root and both child runs ended DBOS `SUCCESS`.
- C3 review-follow-up code was unchanged in I4-R; its prior 23-pass focused evidence above is retained and was not rerun.
- Static checks after the recipe changes: `ruff check tests/test_workflow_d7_i4_recipe.py`, `ruff format --check tests/test_workflow_d7_i4_recipe.py`, `mypy src` (188 source files), `python -m compileall -q src tests scripts`, and `git diff --check` passed using the locked Temp environment. The test module is 35,151 bytes, below the 50,000-byte review threshold. After staging only the six I4-R files, `scripts/check_python_module_size.py --check` reported the repository's 46 existing violations and no finding for the changed I4 test module; the checker retains its existing nonzero exit status 1 and its baseline was not changed. `git diff --cached --check` passed.
- No product runtime, OWS schema, D5/I1/I2/I3 recipe, C3 implementation, production state/config/API, real Agent/Codex, or external remote was changed or used. D7 formal design remains DRAFT; I5 and D8 were not run.
