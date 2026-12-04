# D6-I5-C2 pytest性能ベースライン

**状態:** 2026-12-04の通常Windowsテスト実行を記録。高速化は行っていない。全体pytestは失敗を含む実測であり、成功扱いではない。

## 実行条件と全体結果

| 項目 | 実測 |
|---|---|
| base SHA | `90e64e12cf2b9956bdfe52ad436cae7dee28072f` |
| 全体実行時の作業差分SHA-256 | `0599bbb7aa70c59d540d2872d297adddbc38898f2408ff63f2a9d49022e0961f` |
| 実行開始・終了 | `2026-12-04T19:42:31.938346+09:00` ～ `2026-12-04T20:14:12.656381+09:00` |
| driver wall time | `1900.718s`（31分40.718秒、monotonic） |
| pytest session elapsed | `1889.761s`（31分29.761秒） |
| 収集数 / 結果 | 4,870件、4,801 passed / 42 failed / 27 skipped、exit 1 |
| 実行環境 | Windows 11 build 22631、Python 3.14.10、pytest 9.1.1、DBOS 3.4.0 |
| 資源 / 実行方式 | 8論理CPU、34,294,751,232 bytes RAM、通常の逐次pytest・既定worker数 |

全体実行は既定のtest selectionと順序を保ち、`-n`等による並列化はしていない。プロファイル対象コードやpytest設定は変更していない。計測run IDは `full-pytest-final-20261204T104232011785Z`。

実際のrunner commandは、専用Tempディレクトリ内の外部 `pytest_runner.py` を経由し、次のpytest引数を渡した。

```powershell
uv run python <専用Temp>\pytest_runner.py `
  --profile-jsonl <専用Temp>\full-pytest-phases.jsonl `
  -q --durations=0 --durations-min=0 `
  --junitxml=<専用Temp>\full-pytest-junit.xml `
  --basetemp <専用Temp>\pytest-basetemp-full
```

`pytest_runtest_logreport`相当の一時pluginが全nodeid、setup/call/teardown、outcome、実行順をJSONLへ逐次flushした。全体実行では長い `--basetemp` pathがWindowsの一部テストを失敗させた。短いpathでの選択再実行を別run IDで行い、対象範囲の原因を切り分けた。

## 全体時間の内訳

| 指標 | setup | call | teardown | 合計 |
|---|---:|---:|---:|---:|
| phase wall sums | 64.348s | 1,729.494s | 66.310s | 1,860.153s |
| test合計時間の比率 | 3.46% | 92.98% | 3.56% | 100% |

phase合計1,860.153秒、pytest session 1,889.761秒、driver wall 1,900.718秒は別の指標である。差分にはcollection・runner処理・phase間時間等が含まれる。計測pluginのcollection-finish記録はhook順序により `collection_seconds=null` だったため、collection時間は未計測。session/phaseからの推定はしていない。

| 分布 | setup | call | teardown | test合計 |
|---|---:|---:|---:|---:|
| p50 | 0.012s | 0.009s | 0.001s | 0.026s |
| p90 | 0.021s | 0.393s | 0.002s | 0.527s |
| p95 | 0.025s | 0.786s | 0.003s | 0.808s |
| p99 | 0.035s | 6.951s | 0.504s | 6.977s |
| max | 0.236s | 211.035s | 0.514s | 211.070s |

test合計時間は各nodeidのsetup/call/teardownを加算した値。phase event数はsetup 4,870 / call 4,869 / teardown 4,870。callが1件少ないのはsetup時にskipされた `tests/test_workflow_d1_i2_windows_guard.py::test_runtime_mutex_fails_closed_without_posix_fallback` にcall phaseがないため。上位10件は全test phase sumの27.67%、上位20件は40.25%を占める。phase合計は逐次実行のtest時間合算であり、全体wall timeではない。

## 遅いtest node上位20

秒数は `total / setup / call / teardown`。長いtestはcall phaseがほぼ全時間を占めた。

| # | nodeid | 秒 |
|---:|---|---:|
| 1 | `tests/test_workflow_d5_i5_repair_loop_recipe.py::test_saved_recipe_runs_repair_and_initial_ok_through_standard_dbos` | 211.070 / 0.032 / 211.035 / 0.002 |
| 2 | `tests/test_workflow_d4_i1_recipe.py::test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos` | 60.470 / 0.017 / 60.452 / 0.001 |
| 3 | `tests/test_workflow_d5_i3b_durable_loop_execution.py::test_d5_dbos_process_kill_replays_same_run_and_run_local_ledger` | 35.626 / 0.028 / 35.597 / 0.000 |
| 4 | `tests/test_workflow_d6_i3a_native_child_execution.py::test_native_child_execution_replays_receipts_after_root_crash` | 33.770 / 0.017 / 33.753 / 0.001 |
| 5 | `tests/test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_uses_portable_workflow_outputs` | 31.506 / 0.025 / 31.481 / 0.000 |
| 6 | `tests/test_workflow_d6_i3a_native_child_execution.py::test_d5_loop_child_graph_recovers_after_child_receipt_before_parent_loop_finishes` | 29.854 / 0.017 / 29.837 / 0.001 |
| 7 | `tests/test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_rejects_child_rows_with_missing_parent` | 29.789 / 0.023 / 29.765 / 0.000 |
| 8 | `tests/test_workflow_d6_i4_projection.py::test_projection_rereads_a_live_cross_database_child_publication_race_once` | 28.607 / 0.017 / 28.590 / 0.000 |
| 9 | `tests/test_workflow_d6_i3a_native_child_execution.py::test_d6_agent_dispatch_receipt_recovers_without_duplicate_dispatch` | 27.349 / 0.019 / 27.329 / 0.001 |
| 10 | `tests/test_workflow_d6_i4_projection.py::test_projection_revalidates_root_identity_after_terminal_reread` | 26.622 / 0.021 / 26.600 / 0.000 |
| 11 | `tests/test_workflow_d6_i4_projection.py::test_root_completion_gate_checks_entry_name_and_active_state` | 26.127 / 0.017 / 26.110 / 0.000 |
| 12 | `tests/test_workflow_d3_i1_judgment_recipes.py::test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos` | 25.971 / 0.019 / 25.950 / 0.002 |
| 13 | `tests/test_workflow_d6_i4_projection.py::test_projection_can_accept_success_after_fresh_race_snapshot` | 25.615 / 0.016 / 25.599 / 0.000 |
| 14 | `tests/test_workflow_d6_i4_projection.py::test_root_completion_gate_rejects_an_already_terminal_root` | 25.215 / 0.018 / 25.197 / 0.000 |
| 15 | `tests/test_workflow_d6_i4_recovery.py::test_child_mutation_is_idempotent_after_pending_workflow_crash` | 24.317 / 0.021 / 24.296 / 0.000 |
| 16 | `tests/test_workflow_d5_i5_repair_loop_recipe.py::test_saved_recipe_validates_normalizes_and_registers_through_strict_store` | 23.834 / 0.020 / 23.813 / 0.000 |
| 17 | `tests/test_workflow_d5_i4a_agent_integration.py::test_isolated_dbos_agent_repeat_until_runs_vectors_and_recovers_without_repost` | 23.234 / 0.023 / 23.210 / 0.001 |
| 18 | `tests/test_workflow_d6_i4_projection.py::test_projection_rejects_a_child_join_while_the_child_is_active` | 20.414 / 0.020 / 20.394 / 0.000 |
| 19 | `tests/test_workflow_d6_i4_projection.py::test_persistent_unmatched_child_after_single_reread_stays_uncertain` | 20.045 / 0.023 / 20.021 / 0.001 |
| 20 | `tests/test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_pending_and_integrity_states` | 19.331 / 0.017 / 19.314 / 0.001 |

## 遅いmoduleと機能群

上位moduleはtest phase sum。countは収集node数、failed/skippedは全体run内の件数。

| module | phase sum | count | failed | skipped |
|---|---:|---:|---:|---:|
| `tests/test_workflow_d5_i5_repair_loop_recipe.py` | 236.819s | 4 | 0 | 0 |
| `tests/test_workflow_d6_i4_projection.py` | 212.038s | 11 | 1 | 0 |
| `tests/test_workflow_d6_i3a_native_child_execution.py` | 179.772s | 17 | 2 | 0 |
| `tests/test_workflow_d6_i3b_tree_projection.py` | 93.147s | 6 | 0 | 0 |
| `tests/test_workflow_d4_i1_recipe.py` | 72.236s | 34 | 0 | 0 |
| `tests/test_workflow_d6_i4_recovery.py` | 67.465s | 6 | 0 | 0 |
| `tests/test_workflow_d5_i3b_durable_loop_execution.py` | 67.009s | 29 | 0 | 0 |
| `tests/test_workflow_d2_i4b_runtime.py` | 46.460s | 32 | 0 | 0 |
| `tests/test_workflow_task_projection.py` | 34.704s | 62 | 0 | 1 |
| `tests/test_workflow_d5_i4a_agent_integration.py` | 34.263s | 17 | 0 | 0 |
| `tests/test_workflow_d3_i1_judgment_recipes.py` | 34.237s | 67 | 0 | 0 |
| `tests/test_workflow_d2_i3_agent_executor.py` | 34.015s | 50 | 0 | 0 |
| `tests/test_workflow_d2_i3_codex_provider.py` | 32.373s | 59 | 0 | 0 |
| `tests/test_workflow_d2_i6a_integration.py` | 31.036s | 4 | 0 | 0 |
| `tests/test_console_copy_feedback.py` | 30.636s | 23 | 0 | 0 |
| `tests/test_workflow_d1_i7c2_isolated_runtime.py` | 30.207s | 40 | 0 | 0 |
| `tests/test_workflows_multi_api.py` | 30.104s | 85 | 0 | 1 |
| `tests/test_workflow_d1_i8a_integration.py` | 28.066s | 7 | 0 | 0 |
| `tests/test_workflow_strict_startup_lifecycle.py` | 27.908s | 13 | 0 | 0 |
| `tests/test_workflow_d3_i2_agent_review.py` | 19.489s | 15 | 0 | 0 |

機能群集計でもD6が606.782秒/117件で最大、D5が374.714秒/166件、D1が191.046秒/676件。これはnode単位phase sumの分類であり、内部関数のCPU時間ではない。

## C2・focused rerun・静的検査

全体pytest内のC2 API縦断testは長いbasetemp上で失敗した。失敗対象を含む短いbasetempのfocused rerunではC2/D6対象を通過した。

| run | 時刻（+09:00） | wall | 結果 |
|---|---|---:|---|
| run ID / command selection | 開始 ～ 終了 | wall / exit | 結果・working diff SHA-256 |
|---|---|---:|---|
| `focused-regression-20261204T101538176175Z`、focused D1/D6 regression selection | `2026-12-04T19:15:38+09:00` ～ `2026-12-04T19:28:52+09:00` | 794.323s / 1 | 518件、513 passed / 2 failed / 3 skipped。reader gateの未知format期待値がformat 3を指定していたため検出。`5819f7b9e73c972b55bb2e984ea5179e7861eb09a235ab3c85a1b637a6e70801` |
| `focused-c2-and-reader-gate-20261204T103601696894Z`、`pytest_runner.py ... tests/test_workflow_d1_i5b2_reader_gate.py tests/test_workflow_d6_i5c2_production_integration.py` | `2026-12-04T19:36:01+09:00` ～ `2026-12-04T19:36:37+09:00` | 36.038s / 0 | 32件、32 passed。`165bacd018ab63c6bbc9bc0caabd1324ebd459234e0df8cb4a06208c82042034` |
| `c2-shutdown-ownership-regression-20261204T103827678197Z`、同reader gate + C2 integration | `2026-12-04T19:38:27+09:00` ～ `2026-12-04T19:38:58+09:00` | 30.679s / 0 | 32件、32 passed。D6 reserved runのshutdown ownership回帰を含む。`1327df108a40235dacdcc7c0061787d0086e3445c3eb2286de707e4a9a6c88be` |
| `full-failure-focused-rerun-short-path-20261204T111707937767Z`、full run失敗nodeの選択再実行（22件、詳細argvは対応JSON） | `2026-12-04T20:17:07+09:00` ～ `2026-12-04T20:19:02+09:00` | 115.418s / 1 | 18 passed / 4 failed。C2/D6選択ケースは通過。`243cb88af00c6cdd9e1f6853e16e9b50f1368d913cdac7035707e3e0d7788b62` |
| `console-profile-readiness-alone-20261204T111941615567Z`、`pytest_runner.py ... tests/test_console_profile_readiness.py` | `2026-12-04T20:19:41+09:00` ～ `2026-12-04T20:19:54+09:00` | 13.042s / 1 | Console readiness 3件がshort basetempでもtimeout assertion。上記focused rerunの残る1件もConsole health-poll期待key assertion。C2差分にConsole実装変更はない。`f1601f5e4f83aa292d0c92208cacc0697d42a0e36114ba2aa0badb2ccf17f7cf` |

全体runではWindows `WinError 206`/path too longが27件、`WinError 3`/path not foundが2件。短いbasetempのfocused rerunにより選択したC2/D6失敗対象が通ることは確認したが、Phase C5の失敗nodeは再実行していないため、そのsubsetは未解決。残るConsole 4失敗もこのbranchのC2差分を原因と確認していない。全体pytestはexit 1のまま記録する。

静的・module-size検査は次のnative Windows commandでexit 0。時刻はUTC、所要時間はmonotonic wall。対象はbase SHA上の上記working diff SHA。

| command | UTC開始 ～ 終了 | wall / exit | working diff SHA-256 |
|---|---|---:|---|
| `uv run ruff check src tests scripts` | `2026-12-04T10:39:44.328697+00:00` ～ `2026-12-04T10:39:44.843198+00:00` | 0.514s / 0 | `e4c6d07b3e9ec7015d7a1192a82aa6589b4704ff0779f8cc6a70b74c1aa4a7d1` |
| `uv run ruff format --check src tests scripts` | `2026-12-04T10:39:53.494974+00:00` ～ `2026-12-04T10:39:54.626811+00:00` | 1.132s / 0 | `e4c6d07b3e9ec7015d7a1192a82aa6589b4704ff0779f8cc6a70b74c1aa4a7d1` |
| `uv run mypy src` | `2026-12-04T10:40:24.536816+00:00` ～ `2026-12-04T10:41:01.080058+00:00` | 36.543s / 0 | `0599bbb7aa70c59d540d2872d297adddbc38898f2408ff63f2a9d49022e0961f` |
| `uv run python -m compileall -q src tests scripts` | `2026-12-04T10:41:12.751830+00:00` ～ `2026-12-04T10:41:18.347706+00:00` | 5.596s / 0 | `0599bbb7aa70c59d540d2872d297adddbc38898f2408ff63f2a9d49022e0961f` |
| `uv run pytest -q tests/test_python_module_size.py` | `2026-12-04T10:40:07.649646+00:00` ～ `2026-12-04T10:40:12.135104+00:00` | 4.485s / 0 | `8b518eb45e612a57e797b7a8a02085acec9ebc0d52034d0ae500e0752286ea88` |
| `git diff --check` | `2026-12-04T10:41:29.003885+00:00` ～ `2026-12-04T10:41:29.239181+00:00` | 0.235s / 0 | `e4c6d07b3e9ec7015d7a1192a82aa6589b4704ff0779f8cc6a70b74c1aa4a7d1` |
| `git diff --cached --check` | `2026-12-04T10:41:37.307454+00:00` ～ `2026-12-04T10:41:37.513050+00:00` | 0.206s / 0 | `e4c6d07b3e9ec7015d7a1192a82aa6589b4704ff0779f8cc6a70b74c1aa4a7d1` |

各runの完全なargv、stdout/stderr path、環境metadataは専用Temp directoryの同名 `.json` にある。これらのrunはコード全体に同一差分が存在した同時刻の連続測定ではないため、working diff SHAを各runごとに記録した。全体pytestのtarget SHAとは区別する。

## 計測限界と候補

- call phaseが全test phase sumの92.98%を占める。上位のD5 recipe、D4 fake-provider DBOS、D5/D6 recovery testsは、それぞれ標準DBOS・隔離worker・別process回復を含む。`tests/test_workflow_d6_i3a_native_child_execution.py`にはsubprocess起動を使う回復fixtureがある。したがって現測定ではfixtureの実処理時間が支配的だが、DBOS起動、Python process起動、poll/wait、pure codeの時間を内部で分解していない。
- `pytest --durations=0`とphase pluginによるwall計測で、cProfile、CPU profiling、関数単位計測はしていない。setup/call/teardownの合算は経過時間でありCPU負荷・I/O待機の内訳を示さない。
- pluginは各test phase eventを逐次flushした。plugin自体のoverheadは別測定していない。collection時間はhook順の問題で取得できなかった。
- 次の高速化候補は、DBOS・child recovery fixtureの起動/終了・wait境界を短いtest単位で計測し、独立fixtureのDBOS bootstrap/process launchが重複する箇所を特定すること。再利用を検討する場合も、crash/recoveryが要求するprocess境界と各testの隔離DBを保持する。長いD5-I5 acceptanceを単に削除・skipする根拠は今回の計測から得られていない。
- path failure再発防止の計測環境候補は、専用の短い `--basetemp` pathを使うこと。test selection、順序、worker数を変えていないため、次回はshort pathの全体runを同じ条件の比較基準にできる。
- 運用Bridge、運用state/config、real Agent、明示migration、I6実機runは使用していない。#221を含む運用再起動・受入も未実施。

## 生データ

raw stdout/stderr、JUnit XML、phase JSONL、runner、summary JSONはcommitせず、次の専用Temp directoryに保持した。

`%LOCALAPPDATA%\Temp\codexbridge-d6-i5c2-profile-29594bc458e14939810782bef3048396`

全体run artifacts: `full-pytest-final-20261204T104232011785Z.stdout.log`, `.stderr.log`, `full-pytest-junit.xml`, `full-pytest-phases.jsonl`, `full-pytest-summary.json`。raw出力をGitや製品ログへ複製していない。

## 2026-12-04 follow-up failure classification

The original full run remains **4,801 passed / 42 failed / 27 skipped, exit 1**. It was not rerun. All 42 failed nodeids from the original JUnit were reconciled against the earlier short-basetemp selection and the later 27-node C5 rerun:

### 27 Phase C5 nodes: short-basetemp PASS

Run c5-followup-20261204T115750Z completed all 27 selected nodes in 4.95s with exit 0. Artifacts remain at C:/Users/weito/AppData/Local/Temp/codexbridge-d6-c2-followup-20261204T115750Z (c5-junit.xml, c5-phases.jsonl, c5-run.json). These original full-run failures were recorded as path-length/path-resolution failures; this targeted result establishes that they pass under a short temp path, not that the original full run passed.

- tests.test_phase_c5_isolated_readonly_projection::test_unique_candidate_match_is_readonly_and_exposes_only_request_states
- tests.test_phase_c5_isolated_readonly_projection::test_zero_or_multiple_exact_candidates_block
- tests.test_phase_c5_isolated_readonly_projection::test_duplicate_request_rows_do_not_match
- tests.test_phase_c5_isolated_readonly_projection::test_nonmatching_and_nested_candidates_are_not_selected
- tests.test_phase_c5_isolated_readonly_projection::test_reparse_candidate_is_excluded
- tests.test_phase_c5_isolated_readonly_projection::test_reparse_run_file_blocks_before_product_calls
- tests.test_phase_c5_isolated_readonly_projection::test_inspect_projects_c_raw_running_as_public_succeeded_without_leakage
- tests.test_phase_c5_isolated_readonly_projection::test_event_page_is_capped_at_one_hundred
- tests.test_phase_c5_isolated_readonly_projection::test_event_page_over_limit_is_blocked_by_safe_formatter
- tests.test_phase_c5_isolated_readonly_projection::test_product_typeerrors_are_reported_by_fixed_stage_only[find_workflow-find_workflow]
- tests.test_phase_c5_isolated_readonly_projection::test_product_typeerrors_are_reported_by_fixed_stage_only[inspect_run-inspect_run]
- tests.test_phase_c5_isolated_readonly_projection::test_product_typeerrors_are_reported_by_fixed_stage_only[snapshot-snapshot]
- tests.test_phase_c5_isolated_readonly_projection::test_product_typeerrors_are_reported_by_fixed_stage_only[tasks_projection-tasks_projection]
- tests.test_phase_c5_isolated_readonly_projection::test_product_typeerrors_are_reported_by_fixed_stage_only[events_projection-events_projection]
- tests.test_phase_c5_isolated_readonly_projection::test_safe_formatter_attribute_error_is_separate_from_product_errors
- tests.test_phase_c5_isolated_readonly_projection::test_formatter_rejects_non_int_counts_and_bool_is_not_an_int
- tests.test_phase_c5_isolated_readonly_projection::test_a_failure_stops_before_later_runs
- tests.test_phase_c5_isolated_visible_review::test_synthetic_provenance_uses_a_single_readonly_matching_root
- tests.test_phase_c5_isolated_visible_review::test_default_provenance_requires_the_reviewed_8_4_1_match
- tests.test_phase_c5_isolated_visible_review::test_zero_and_duplicate_matching_roots_fail_closed
- tests.test_phase_c5_isolated_visible_review::test_reparse_candidate_is_not_selected
- tests.test_phase_c5_isolated_visible_review::test_inconsistent_projection_blocks_before_dialog_creation[partial-tasks_projection-task_projection_identity_invalid]
- tests.test_phase_c5_isolated_visible_review::test_inconsistent_projection_blocks_before_dialog_creation[has_more-events_projection-event_projection_identity_invalid]
- tests.test_phase_c5_isolated_visible_review::test_inconsistent_projection_blocks_before_dialog_creation[no_result-inspect_run-result_missing]
- tests.test_phase_c5_isolated_visible_review::test_inconsistent_projection_blocks_before_dialog_creation[wrong_identity-tasks_projection-task_projection_identity_invalid]
- tests.test_phase_c5_isolated_visible_review::test_inconsistent_projection_blocks_before_dialog_creation[wrong_status-snapshot-snapshot_success_contract_mismatch]
- tests.test_phase_c5_isolated_visible_review::test_inconsistent_projection_blocks_before_dialog_creation[short_jobs-snapshot-job_snapshot_count_invalid]

### 11 other nodes: short-basetemp PASS

These nodes passed in the earlier 22-node short-basetemp selection or in the focused follow-up runs listed in the production integration record. Some C5 nodes also appeared in the earlier selection; these groups are disjoint classifications of the 42 original failures.

- tests.test_workflow_d6_i2_child_snapshot::test_snapshot_missing_or_unknown_files_are_not_repaired
- tests.test_workflow_d6_i3a_native_child_execution::test_native_d6_graph_executes_root_and_child_agent_calls_with_fake_provider
- tests.test_workflow_d6_i3a_native_child_execution::test_d5_root_and_child_scopes_call_agents_with_fake_provider
- tests.test_workflow_d6_i4_projection::test_missing_dbos_rejects_prepared_child_and_variable_history
- tests.test_workflow_d6_i5c1_reservation_storage::test_private_d6_reservation_materializes_and_reopens_without_worker_start
- tests.test_workflow_d6_i5c1_reservation_storage::test_agent_descendant_requires_trusted_root_authority_and_stores_no_provider
- tests.test_workflow_d6_i5c1_reservation_storage::test_reader_classifies_v3_only_with_matching_v2_reservation
- tests.test_workflow_d6_i5c2_production_integration::test_saved_d6_api_runs_native_worker_and_projects_terminal_result
- tests.test_workflow_d6_i5c2_production_integration::test_d6_manager_flag_and_root_admission_keep_workspace_and_capacity_gates
- tests.test_workflows_manager::test_shutdown_preserves_turns_from_durable_requests_after_manager_recreation
- tests.test_workflows_service::test_lifecycle_log_tracks_reservation_state_and_replay_without_poll_records

The D6 product e2e node was rerun once after fixing a test-only missing json import; the corrected run passed. Its exact run and adjacent targeted runs are recorded in the production integration follow-up section. The full-suite version of this test is therefore not an unresolved product failure.

### 4 Console nodes: reproduced on the dev baseline

The same four nodes failed on an archived source export of origin/dev at b706fc42156234df5eb8d33ad64cac455a023259; the import path was verified against that source tree. This shows the failures are present on that baseline but does not identify their root cause. The C2 branch makes no Console change, and no stale assertion or timeout was changed.

- tests.test_console_main_window_history::test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh
- tests.test_console_profile_readiness::test_stale_profile_job_cannot_replace_new_generation_profile
- tests.test_console_profile_readiness::test_profile_install_succeeds_again_after_generation_advance
- tests.test_console_profile_readiness::test_stale_profile_job_cannot_replace_profile_after_new_generation_fails

The baseline comparison JUnit at C:/Users/weito/AppData/Local/Temp/codexbridge-d6-dev-compare-20261204T115841Z/console-dev-junit.xml reports these same four failures. The archived source export is at C:/Users/weito/AppData/Local/Temp/d6dev-20261204T115841Z. Neither artifact was modified by this follow-up.

### Follow-up test/measurement records

| selection | start ～ end (+09:00) | pytest time / command wall | result |
|---|---|---:|---|
| C5 path-sensitive nodes; run c5-followup-20261204T115750Z | 2026-12-04T20:57:50.908340+09:00 ～ 2026-12-04T20:57:57.861445+09:00 | 4.95s / 6.951s | 27 passed, exit 0; short basetemp. |
| C2 native product e2e terminal stages and completed-root mode=recover | 2026-12-04T21:37:03+09:00 ～ 2026-12-04T21:37:27+09:00 | 22.61s / 24.41s | 1 passed, exit 0. |
| C1 migration/v0-v3 collision/history, C2 prestart/admission/Agent inventory | 2026-12-04T21:38:09+09:00 ～ 2026-12-04T21:38:30+09:00 | 19.97s / 21.86s | 6 passed, exit 0. |
| Final focused regression selection (10 unique nodes); run `d6c2-final-focused-20261204T220000+09` | 2026-12-04T22:03:18.916356+09:00 ～ 2026-12-04T22:04:11.705553+09:00 | 50.32s pytest / 52.786s wall | 9 passed; one v0/v3 fixture reservation setup failed with the longer basetemp. |
| Same v0/v3 reader collision node, short basetemp `C:/Users/weito/AppData/Local/Temp/d6cf1` | 2026-12-04T22:06:49.903192+09:00 ～ 2026-12-04T22:06:58.555648+09:00 | 6.32s pytest / 8.647s wall | 1 passed; together the focused runs cover 10 unique nodes, all passing. |
| Final static/module-size checks; run directory `C:/Users/weito/AppData/Local/Temp/d6c2-final-static2-20261204T221200+09` | 2026-12-04T22:08:51.715669+09:00 ～ 2026-12-04T22:09:04.466985+09:00 | 12.75s wall total | Ruff check/format, mypy (179 files), compileall, module-size (24 passed), and diff check all exit 0. |
| I4 D6 tree-projection suite, 11 nodes; run `d6c2-i4-projection-focused` | 2026-12-04T22:10:44.592018+09:00 ～ 2026-12-04T22:15:00.874331+09:00 | 254.23s pytest / 256.276s wall | 11 passed. Raw data: `C:/Users/weito/AppData/Local/Temp/d6c2-i4-projection-focused`; short basetemp `C:/Users/weito/AppData/Local/Temp/d6ci4`. |
| reserved v2 readers/manager plus managed legacy v0/v1 manager and worker gates | 2026-12-04T21:41:22+09:00 ～ 2026-12-04T21:41:33+09:00 | 7.72s / 10.25s | 7 passed, exit 0. |
| static checks and module size after fixes | 2026-12-04T21:42:45+09:00 ～ 2026-12-04T21:44:16+09:00 | Ruff, format, mypy, compileall, module-size all exit 0 | Details are in D6-I5C2-production-integration.md; full-suite rerun not performed. |

The 42 original failures are accounted for as 27 C5 nodes passing under short basetemp, 11 other nodes passing in focused short-basetemp reruns, and 4 Console nodes reproduced on the dev baseline. This does not convert the original full pytest exit 1 into a pass. All raw JUnit, stdout/stderr, and phase JSONL remain outside the repository. Original profile directory (preserved): C:/Users/weito/AppData/Local/Temp/codexbridge-d6-i5c2-profile-29594bc458e14939810782bef3048396. C5 follow-up and dev comparison artifacts remain in the separate Temp directories above. No full pytest or long D5 recipe was repeated.
The follow-up also found and fixed a D6 root-variable reopen defect outside the original 42 failures: C1 reservation verification incorrectly required zero root variable state/mutations. The real D6 variable runtime/mutation store regression failed before the fix and passed after it, including rejection of a tampered mutation digest. Exact RED/GREEN and combined product-e2e times are in D6-I5C2-production-integration.md. The original 4,801/42/27 full-run counts remain unchanged; no full pytest was rerun.

The final focused regression set covered the v0/v3 reader collision, v3 reservation classification, historical D6 authority after workspace removal, valid root variable-store reopen and tamper rejection, production D6 worker/API/DBOS result projection and completed-root `mode="recover"`, manager prestart/admission, D6 accepted-owner shutdown inventory, and existing v2 service/manager shutdown projections. Nine nodes passed in the first run; the v0/v3 node failed during fixture reservation with the longer basetemp, then passed in isolation with the short `C:/Users/weito/AppData/Local/Temp/d6cf1` basetemp. All ten unique nodes therefore passed across those two runs. The opaque D6 reservation error did not expose its inner fixture exception, so this is recorded as a path-sensitive invocation difference rather than a confirmed WinError cause. Focused JUnit/stdout/run metadata remain in `C:/Users/weito/AppData/Local/Temp/d6c2-final-focused-20261204T220000+09` and `C:/Users/weito/AppData/Local/Temp/d6c2-v0-reader-short-rerun`; no new full-suite run was made.

The I4 tree-projection module was run once because the C2 changes touch D6 read-only projection. All 11 tests passed in 254.23s pytest / 256.276s driver wall. Nine nodes launched isolated DBOS worker fixtures; the slowest were `test_projection_can_accept_success_after_fresh_race_snapshot` 33.33s, `test_projection_revalidates_root_identity_after_terminal_reread` 32.24s, `test_projection_rereads_a_live_cross_database_child_publication_race_once` 30.76s, `test_root_completion_gate_checks_entry_name_and_active_state` 30.70s, and `test_root_completion_gate_rejects_an_already_terminal_root` 26.74s. The next four slowest were child output validation 25.41s, active child join rejection 22.72s, persistent unmatched child 20.43s, and failed root with active child 18.55s. This module's per-test call time is dominated by isolated worker setup/execution; the evidence does not decompose those tests' internal CPU or filesystem time. Its stdout/JUnit/run metadata are preserved outside Git at `C:/Users/weito/AppData/Local/Temp/d6c2-i4-projection-focused`.
