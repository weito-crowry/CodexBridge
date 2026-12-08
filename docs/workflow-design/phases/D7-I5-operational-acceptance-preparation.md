# D7-I5-A: 実機受入準備と統合前回帰

- **状態:** I5-A準備・統合前回帰とI5-Bの事前手順を記録。I5-Bの単一実機batchは [別証跡](D7-I5-operational-acceptance-evidence.md) に記録済みで、限定scopeは受入済み。D7 formal designはDRAFTのまま。
- **base:** 46d76b439152c14b2e525c5487a7a162e7e8d675 (codex/workflow-d7-i0-i1-composition)
- **recipe:** [D7-I4 multi-issue Git recipe](d7-i4-multi-issue-git-recipe/README.md)
- **fixture seed/input/helper:** [D7-I5 acceptance recipe](d7-i5-acceptance-recipe/README.md), [input template](d7-i5-acceptance-recipe/input-template.json), [operator helper](../../../scripts/d7_i5_acceptance.ps1)

## Scope and read-only runtime check

I5-A checked nonsecret runtime/config metadata and prepared a dedicated workspace, local bare remote, input plan and I5-B helper. It did not register definitions, call production Workflow API, start an Agent/Codex, write production state/config, or stop/restart Bridge, Console or workers. Existing requests schema is version 2; no migration is needed.

| Item | Observed value |
| --- | --- |
| config source/path | explicit; D:/CodexBridge/config.toml |
| MCP / UI ports | 18000 / 18001 |
| strict runtime / child / Agent | true / true / true |
| requests state root/schema | %LOCALAPPDATA%/CodexBridge/workflows; schema 2 |
| selected existing allowed root | D:/CodexBridge-WorkflowTests |
| Console / listener | Console PID 51984; loopback ports 18000 and 18001 owned by PID 75432 |
| listener Python | Python 3.14.10 from the uv-managed runtime. Its loaded source SHA was not established from process inspection. |
| existing checkout .venv | Python 3.14.10, pytest 9.1.1, DBOS import succeeded, pydantic 2.13.4; no sync/reinstall |

The config read used the existing .venv directly and emitted no config body or secrets. The process and listener were observed read-only. I5-B requires the operator to use the reviewed feature branch/SHA and the normal Console shutdown/start procedure, then recheck flags, schema v2, allowed root, Bridge readiness and absence of old Workflow workers. No config or environment change is needed.

## Dedicated Git fixture

| Item | Value |
| --- | --- |
| workspace | D:/CodexBridge-WorkflowTests/d7i5-665658d4 |
| branch | refs/heads/main |
| baseline commit | 21ba798d1a4ef3f26e173590ee1adb48115dcee5 |
| local bare remote | C:/Users/weito/AppData/Local/Temp/d7i5-665658d4/remote.git |
| initial remote ref | refs/heads/main equals the baseline commit |
| preallocated I5-B run plan | C:/Users/weito/AppData/Local/Temp/d7i5-665658d4/run-plan.json |
| raw baseline logs | baseline-issue-a.txt and baseline-issue-b.txt in that Temp directory |

The fixture is a new repository beneath the observed allowed root. Its Git author/email are configured only in that fixture's local config. The initial commit was sent by ordinary push to its local bare remote; no external remote or GitHub was used.

The seed has two independent Python modules and two stdlib unittest modules. Issue A may change only lower_bound.py; Issue B may change only upper_bound.py. Tests are out of each allowlist and must remain unchanged. Each baseline command exited 1 with exactly one failure and one pass:

- python -B -m unittest discover -s tests -p test_lower_bound.py
- python -B -m unittest discover -s tests -p test_upper_bound.py

Baseline test SHA-256:

| Test file | SHA-256 |
| --- | --- |
| tests/test_lower_bound.py | 509e1f469c4fd8ab297261bdb8b77b9d46ebdd547e4d37a9a18e868eec1d2cff |
| tests/test_upper_bound.py | e207210906ce4d433bff4c330eadc9b467512a7a617ff3cd9dabd9e8bd6aa840 |

The I4 input uses gpt-6-luna / medium, 300 seconds per Agent role and max_attempts 2, consistent with the accepted I4 shape and prior D6 model/effort. It requests one-file fixes, prohibits test edits and Git mutation in Agent prompts, and binds each verification Agent to an exact test command and read-only diff command. Operator post-test remains independent of Agent reports. The populated input passed the I4 root JSON Schema. Current I4 sources are 14,223 bytes (root) and 63,737 bytes (child), below the 64 KiB source limit.

The Temp plan contains preallocated child/root definition mutation IDs and a unique client_request_id. The helper's Validate checked initial HEAD/ref equality, clean status, unchanged test hashes and I4 source size. Submit is reserved for I5-B: it saves child then root, reads each exact `/revisions/1` resource to check the returned source and SHA, reads the actual task graph shape to confirm the root call node's `attributes.with.definition_id/revision`, then sends one saved-run POST with only the four fields accepted by `start_saved_run`. It records a journal before each POST and refuses resubmission. If a POST response is ambiguous, use Observe; it checks the request row through SQLite mode=ro/query_only and performs limited authenticated GETs without printing Agent prompt/final text. The UI result endpoint returns the business result object directly; the root v3 Agent invocation reader projects the verified root-and-child tree. No helper API action was run in I5-A.

An unused partial workspace D:/CodexBridge-WorkflowTests/d7i5-cc558966 remains from initial seed tuning; it is not in the run plan and will not be used by I5-B. The active fixture is only d7i5-665658d4.

## I5-B operator acceptance procedure (completed once)

以下はI5-Bに先立つoperator手順の記録であり、再実行しない。実行済みrun、read-only確認、独立fixture testの結果は[I5-B operational evidence](D7-I5-operational-acceptance-evidence.md)を参照。

1. Confirm the ChatGPT-reviewed feature branch and exact SHA. Do not infer the running code SHA from its PID.
2. Through the normal Console shutdown, stop Bridge and its Workflow workers; confirm no old worker remains. Switch the checkout to the reviewed feature SHA and start Console/Bridge by the usual method. Do not force-kill.
3. Read-only check strict runtime/child/Agent flags, requests schema 2, actual allowed root and Bridge readiness. Do not migrate, edit config or resync .venv.
4. Run helper Validate, then Submit once with -ReviewedFeatureSha <reviewed-sha>. Enter the Control API token through its SecureString prompt. The saved definition requests use the IDs already in the Temp plan; child/root sources remain the reviewed I4 YAML and existing contracts. Submit verifies each exact saved revision through `/revisions/1`, comparing definition ID, revision, UTF-8 source SHA and returned `source_yaml`; the graph endpoint is the task graph and its `graph.nodes[].attributes.with` is checked for the pinned child call.
5. Start is one POST. For timeout, conflict or lost response, never submit again. Use helper Observe and read-only identity lookup. If a definition save is ambiguous, do not repeat it.
6. Wait for the single batch root to reach terminal status through the normal operator workflow. Observe makes one bounded read-only snapshot: request raw state, detail `run_id`/status/worker state/terminal, result, list workflow identity, and Agent invocation count plus operation/status counts. The root D6 Agent-invocation reader verifies the root/child tree; Observe does not call `/tasks` (known v3 limitation #245). Repeat only read-only observation if needed.
7. For that one root run, check its two child DBOS states, two child receipts, root-projected Agent dispatch records, terminal and worker-entry completion/exit, projected and raw request states, and business result from canonical records/GET. The UI result route returns the business result object directly; an MCP tool envelope, if used separately, carries that value under `result`.
8. After the single batch is terminal, the operator independently runs `python -B -m unittest discover -s tests`, compares test hashes, checks the two-commit parent chain and exact paths, reads the local bare `refs/heads/main`, and confirms clean status.

The one I5-B run met the recorded limited acceptance criteria: two accepted Issues, two local commits in order, the final bare remote ref at the second commit, all fixture tests passing and both test hashes unchanged. The exact outcome is in the linked evidence. Do not treat Agent self-report as independent test evidence. GitHub/other external remotes, credential helpers and hooks remain outside the acceptance. Do not repair or delete an uncertain run.

## Integrated regression

P5-A used 8 workers with loadfile: 4,922 collected, 4,891 passed, 4 failed, 27 skipped, exit 1. The four baseline Console nodes were:

- tests/test_console_main_window_history.py::test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh
- tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_new_generation_profile
- tests/test_console_profile_readiness.py::test_profile_install_succeeds_again_after_generation_advance
- tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_profile_after_new_generation_fails

For this I5-A, the full suite ran once at SHA `46d76b439152c14b2e525c5487a7a162e7e8d675` with the existing locked Temp env `d7i4uv-b84c2`, `QT_QPA_PLATFORM=offscreen`, `PYTHONUTF8=1`, short unique basetemp, and 8 `loadfile` workers. The checkout added 130 tests since P5-A. The exact command was:

```powershell
$env:UV_PROJECT_ENVIRONMENT = "$env:LOCALAPPDATA\Temp\d7i4uv-b84c2"
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONUTF8 = '1'
.\scripts\test_windows.ps1 -Workers 8 -PytestArgs @(
  '-q', '--durations=30',
  "--junitxml=$env:LOCALAPPDATA\Temp\d7i5-full-cbe0df61\junit.xml"
)
```

The short basetemp was `C:\Users\weito\AppData\Local\Temp\cb-92a70d4a`. JUnit/stdout/stderr and runner metadata are in `C:\Users\weito\AppData\Local\Temp\d7i5-full-cbe0df61`.

| Measure | I5-A result |
| --- | ---: |
| JUnit collected | 5,052 |
| pass / fail / error / skip | 5,006 / 19 / 0 / 27 |
| pytest session wall | 1,718.80 s |
| external driver wall | 1,726.575 s |
| pytest result | exit 1, as reported by the wrapper and JUnit |
| outer PowerShell runner | exit 0; its `invoke-full-suite.ps1` did not propagate the nested wrapper exit code |
| xdist | 8 workers, `loadfile` |

The outer runner's wall timing is usable, but its exit field is not: the wrapper printed `pytest exit code: 1` and the JUnit contains failures, while the parent PowerShell returned 0 because `invoke-full-suite.ps1` ended without `exit $LASTEXITCODE`. This reporting defect did not alter the pytest result. The full suite was not repeated.

The four existing P5-A Console failures were the same exact nodes: `test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh`, `test_stale_profile_job_cannot_replace_new_generation_profile`, `test_profile_install_succeeds_again_after_generation_advance`, and `test_stale_profile_job_cannot_replace_profile_after_new_generation_fails`.

P5-A used a different code SHA and had 4,922 collected tests; this I5-A result is not a same-code A/B comparison.

The other 15 full-run failures fell into two observed groups:

- Five child-process import failures: `tests/test_workflows_entry.py::test_source_worker_entry_runs_an_offline_fixed_workflow`, `tests/test_workflows_entry.py::test_source_worker_process_persists_startup_failure_diagnostic`, `tests/test_logging.py::test_smoke_requires_explicit_opt_in`, `tests/test_logging.py::test_configured_python_and_warning_logs_have_actual_iso_timestamps`, and `tests/test_console_clipboard.py::test_copy_to_clipboard_transfers_text_in_offscreen_qt_process`. Child Python reported `ModuleNotFoundError: No module named 'codex_bridge'`. The locked Temp environment was used with `--no-sync`, and the full run did not set a source `PYTHONPATH` for subprocesses.
- Ten Workflow launch/recovery nodes had the same classes of failure: `tests/test_workflow_d3_i1_judgment_recipes.py::test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos`, `tests/test_workflow_d1_i7c2_isolated_runtime.py::test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers`, `tests/test_workflow_d1_i8a_integration.py::test_isolated_strict_saved_run_http_and_mcp_replay_use_one_worker_and_one_fake_post`, `tests/test_workflow_d5_i4b_production_admission.py::test_saved_d5_pure_run_uses_standard_admission_worker_dbos_and_result_reader`, `tests/test_workflow_d1_i8a_integration.py::test_strict_worker_recovers_post_commit_process_death_before_dbos_checkpoint`, `tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result`, `tests/test_workflow_d2_i6a_integration.py::test_acceptance_assets_validate_register_and_run_through_real_worker_process`, `tests/test_workflow_d2_i6a_integration.py::test_process_kill_after_receipt_recovers_same_handle_without_second_post`, `tests/test_workflow_d7_i1_pure_composition.py::test_native_d7_composition_stops_and_replays_child_receipts`, and `tests/test_workflow_d2_i6a_integration.py::test_process_kill_after_maybe_sent_claim_recovers_unknown_without_repost`. They returned `needs_reconciliation`, did not install a worker hook, or timed out waiting for recovery evidence. These nodes passed in the serial failure-only check below. Since that check both added `PYTHONPATH=D:\CodexBridge\src` and removed xdist concurrency, the full-run cause cannot be attributed to xdist alone or to one factor independently.

The 19 nodes from the JUnit were then rerun once, sequentially, with the same Temp environment and `PYTHONPATH=<checkout>\src`. Results: 19 selected, 15 passed, 4 failed, 0 skipped; pytest wall 275.24 s, external driver wall 279.212 s, exit 1. The 15 passing nodes were the five child-process import cases and all ten Workflow launch/recovery cases. The remaining four failures were exactly the known P5-A Console nodes. This rules out a reproduced product regression in those 15 selected nodes under the corrected child import path and sequential execution, but does not isolate xdist from the original Temp-environment import-path issue.

Top call durations from the full run:

| Seconds | Node |
|---:|---|
| 471.469 | `test_workflow_d7_i4_native_recipe.py::test_d7_i4_native_multi_issue_commit_and_bare_push` |
| 310.966 | `test_workflow_d5_i5_repair_loop_recipe.py::test_saved_recipe_runs_repair_and_initial_ok_through_standard_dbos` |
| 288.877 | `test_workflow_d7_i4_native_recipe.py::test_d7_i4_unauthorized_path_stops_batch_without_push` |
| 242.484 | `test_workflow_d7_i2_native_agent_recipe.py::test_d7_i2_native_agent_child_composition_and_findings_scope` |
| 180.708 | `test_workflow_d4_i1_recipe.py::test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos` |
| 136.336 | `test_workflow_d7_i3c2b_stage_runtime.py::test_native_stage_apply_recovers_before_step_checkpoint_and_commits_prepared_blob` |
| 110.139 | `test_workflow_d7_i2_native_agent_recipe.py::test_d7_i2_native_unknown_stops_repair_and_later_issue` |
| 96.057 | `test_workflow_d6_i4_projection.py::test_projection_can_accept_success_after_fresh_race_snapshot` |
| 92.786 | `test_workflow_d6_i3a_native_child_execution.py::test_d5_root_and_child_scopes_call_agents_with_fake_provider` |
| 91.124 | `test_workflow_d6_i3a_native_child_execution.py::test_native_child_execution_replays_receipts_after_root_crash` |

Both I4 native fixture nodes were included in this one full run and passed. No production Agent, service API, external remote, or operational state was used. No code/test behavior was changed to mask failures.

I5-A did not run a real Agent, production definition registration, production POST/GET, production state/config write, or any service restart. P5-B/I6 operational artifacts were not used as fixtures. I5-B, D8 and separate issues #242/#243/#221/#245 remain outside this slice; formal D7 stays DRAFT.

## Preparation and static verification

- `scripts/d7_i5_acceptance.ps1` PowerShell parsing passed. Its read-only `Validate` action passed against the preallocated Temp plan: clean baseline identity, test hashes, two-Issue input shape, and current I4 source sizes. `Initialize` copied the seed, verified both failing baselines, made the baseline commit and pushed it to the dedicated local bare remote, then hit an initial timestamp-expression error before writing its plan. The corrected plan was assembled in Temp from that fixture and passed `Validate`; `Initialize` was not rerun to avoid creating a second fixture. At I5-A closeout, `Submit` and `Observe` were not run.
- Four seed Python files passed targeted `ruff check` and `ruff format --check`. `mypy src` passed with 188 source files; `python -m compileall -q src tests scripts` passed; `uv lock --check` passed (68 packages); `git diff --check` is recorded after the final document edits.
- `scripts/check_python_module_size.py --check` exited 1 with the existing 46 repository findings. Its output did not list the new I5 helper/fixture files; no new source/test module was added and the baseline was not changed.
- All full-suite and focused raw results remain in OS Temp. The active fixture is `D:/CodexBridge-WorkflowTests/d7i5-665658d4`; the unused partial seed-tuning workspace `D:/CodexBridge-WorkflowTests/d7i5-cc558966` is outside the run plan and was not used. Existing user assets, the five protected untracked repository assets, `.venv`, running services and operational state/config were not changed.

## I5-A-R helper/API contract correction

Base: `1d101629c9057a01ea63fbcea57d345580274c0d` on `codex/workflow-d7-i0-i1-composition`.

The helper now sends the saved-run request with exactly `client_request_id`, `revision`, `workspace_root`, and `input`; `max_live_codex_jobs` remains on both definition-save requests. It checks the create response IDs/revision/source hash, reads each saved `/revisions/1` resource and compares the exact source text plus UTF-8 SHA-256, then checks the actual task graph's call node (`operation=call`, `attributes.call=codexbridge-workflow`, `attributes.with.definition_id/revision`). The graph endpoint is not treated as a pinned revision graph. The root SHA is calculated only after substituting the saved child ID into the source template.

The remaining fields were aligned to the API implementation: the saved-run 202 carries `_snapshot_json` fields plus `definition_id` and `revision`; `/result` returns the business result directly; workflow list returns a `workflows` array; Agent invocation list returns an `invocations` array plus paging fields. The v3 root Agent reader supplies the verified root-and-child invocation projection. Observe reports detail/result/list/Agent shape checks, invocation operation/status counts, and the I4 issue summaries without including Agent prompt or final text. A journaled start is still sent once only; an incomplete 202 is recorded as `start_response_incomplete` and directs the operator to Observe without resubmission.

Isolated HTTP contract run: OS Temp `d7i5-ar-7d6874e0`, using copies of the existing Temp plan and fixture, a local dummy server, and a dummy token. It passed Validate, child/root saves, exact revision reads, pinned task-graph check, one start with the four supported keys, Observe of a direct ACCEPTED business result (2 issues) and root-projected 9 Agent invocations, and a second Submit refusal before any additional HTTP request. The server recorded 10 requests: 3 POSTs and 7 GETs; all dummy auth/Origin checks passed. The Temp copy's journal/evidence were written; the original `d7i5-665658d4` plan hash is unchanged and its journal remains absent. No production endpoint/token, runtime Agent, real fixture mutation, or external remote was used.

The first dummy run exposed one helper-side false negative: PowerShell converts ISO timestamp JSON values to `DateTime`, so requiring strings rejected an otherwise valid 202 after its single dummy POST. The helper now accepts the JSON parser's string/`DateTime`/`DateTimeOffset` representations while still requiring both timestamp fields. A fresh Temp copy then passed the full Submit/Observe path. The existing Initialize-created fixture and plan were not regenerated; the corrected UTC round-trip timestamp expression was also exercised by Submit/Observe journal writes. Full pytest was not repeated. PowerShell parsing, Validate against the existing plan, and `git diff --check` are the scoped final checks.
