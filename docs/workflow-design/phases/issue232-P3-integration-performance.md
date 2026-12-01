# Issue #232 P3 — 統合性能・全回帰検証

## 結果概要

- 検証対象のbaseはP2-C `f9931cf4c5474a84f8de919193b86b7e036d20c7`、branchは `codex/issue232-checkpoint-profiling`、`origin/dev` は `11a841e7eabd0a94c0681615d6b6c4178286b8a8`。
- Windows Native、既存uv環境、Python 3.14で実施。全テストは一意な一時領域を使用し、実運用Bridge、worker、state、設定には触れていない。実Agentは使っていない。
- I5保存recipe統合試験は4件成功。I5以外の全pytestは `4692 passed, 1 failed, 25 skipped`。失敗はD1-I7C2の隔離strict worker統合試験で、下記のとおり再現したため未解決として記録する。
- P3では製品コードを変更していない。D4の既存テストだけ、P2-A後の実際のchecked-revision安定照合メソッドを計測するよう修正した。状態遷移・immutable request改変の検証と3回目の照合時に変更を注入するassertionは維持している。

## I5 保存recipeの統合実行

再現コマンド（`$base`は毎回新しい短い一時ディレクトリ名にする。Windowsの長いpath制限を避ける）：

```powershell
$base = Join-Path $env:TEMP ('p3i5' + [guid]::NewGuid().ToString('N').Substring(0, 6))
uv run --no-sync pytest -q tests/test_workflow_d5_i5_repair_loop_recipe.py --basetemp $base --durations=20
```

| 項目 | 実測 |
|---|---:|
| 結果 | 4 passed in 209.24s (3:29) |
| DBOS workflow | `214ecd93-6026-4e23-b3a1-38bf4ef409f8` |
| run | `run-13ad9dfa2d684586aedf1a6f0005f882` |
| pinned definition | `29d0ecde-d1db-4010-9d49-1e4ac957f1b5`, revision 1 |
| DBOS status / operation outputs | SUCCESS / 260 completed / 0 errors |
| DBOS first-to-last operation span | 164.127s |
| operation wall duration | sum 147.933s、median 0.548s、p90 0.771s、p95 0.937s、max 1.604s |
| business/test assertions | repair 2 attemptsでACCEPTED、initial OK 1 attempt、3 unittest runs、3 diff runs |
| fake provider | dispatch 9、observation 9、unique turn ID 9 |
| final git diff | `targets/range_repair/src/bounds.py` のみ。`>`/`<` を `>=`/`<=` に修正 |

各vectorは `[0,0]`、`[0,1]`、`[1,0]` がそれぞれ3件。repairのcarryは2回目に `UPPER_BOUND_NOT_FIXED` のみ、他targetへのisolationも既存assertionで確認された。fixture内のテストファイルは不変で、SHA-256は以下のとおり。

| Fixture file | SHA-256 |
|---|---|
| `targets/range_repair/tests/test_bounds.py` | `C735FC43DD7D2C316B0CBA45E17BA04ED078886CB74081A292579ED3B8619602` |
| `targets/range_initial_ok/tests/test_bounds.py` | `3374E424A999DFFFB77EB843F9A780855B4A40918B23F999800BA2932DA1176B` |

### I5のoperation prefix集計

DBOS DBはこの一時run内のsqliteファイルを `mode=ro` と `query_only` で読み取った。action identityを含むハッシュ化operation名は変更せず、指定どおりprefixで集計した。

| operation prefix | count | wall sum | median | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|
| `ows7c1_*` | 233 | 138.850s | 0.557s | 0.804s | 0.941s | 1.604s |
| `agent_i3_dispatch` | 9 | 3.064s | 0.422s | 0.477s | 0.477s | 0.477s |
| `agent_i3_poll` | 9 | 5.495s | 0.590s | 1.115s | 1.115s | 1.115s |
| `agent_i3_prepare` | 9 | 0.524s | 0.055s | 0.090s | 0.090s | 0.090s |

### 過去I5 evidenceとの比較

旧runは最終diff名のassertionだけが誤って失敗し、DBOS自体はSUCCESS、260 outputs、0 errorsだった。旧runは測定条件が完全に同一ではなく、assertion失敗後の記録である。以下は統制されたA/B試験ではなく、記録された同一recipeの参考比較。

| 指標 | 旧I5記録 | P3 I5 | 差 |
|---|---:|---:|---:|
| pytest wall | 6574.17s | 209.24s | 96.82%減、31.42倍短縮 |
| DBOS first-to-last | 6454.9s | 164.127s | 97.46%減、39.33倍短縮 |
| operation wall sum | 5195.1s | 147.933s | 97.15%減、35.12倍短縮 |
| operation median | 18.16s | 0.548s | 96.98%減 |
| operation p90 | 33.56s | 0.771s | 97.70%減 |
| operation p95 | 39.74s | 0.937s | 97.64%減 |
| operation max | 56.8s | 1.604s | 97.18%減 |

このP3 I5計測ではprocess/thread CPU時間を取得していないため、wall時間のCPU/待機内訳は未確認。wallとCPUの差やI/O要因を推定で確定しない。operation個別wallの総和とfirst-to-lastの差も原因を分類していない。旧Issue #232の92-operation運用記録は条件が異なるため、同一比較には含めない。

## I5を除く全pytest

I5は上で一度実行したため、全体suiteでは除外した。`--basetemp`を短い一意名にして、fixture側が組み立てるWindows pathに余裕を確保した。

```powershell
$base = Join-Path $env:TEMP ('p3all' + [guid]::NewGuid().ToString('N').Substring(0, 6))
$xml = $base + '.xml'
uv run --no-sync pytest -q --ignore=tests/test_workflow_d5_i5_repair_loop_recipe.py --basetemp $base --durations=20 "--junitxml=$xml"
```

最終実行は `4692 passed, 1 failed, 25 skipped in 1244.62s (20:44)`、shell計測1263.36s、exit 1。既定のskip条件を変更していない。Windowsのsymlink権限に依存するskip等が25件あった。

唯一の失敗は `tests/test_workflow_d1_i7c2_isolated_runtime.py::test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers`。全体実行では起動直後のsnapshotが `needs_reconciliation`、`worker_state=running` となり、`starting`/`running`/`succeeded` を期待するassertionで失敗した。該当隔離run `run-310cbac1030144c697bad066528972fc` の後続read-only証跡はDBOS SUCCESS、`strict-terminal.json` succeeded、worker-entry status running、その後test cleanupでworker stoppedだった。従って起動時snapshotと後続terminal証跡が一致していない。

同テストを一度だけ短い一時pathで単独再実行したところ、別の観測結果で失敗した。開始snapshotはstartingだったが、5秒の既存観測window内にterminalへ進まず、`current.status == "succeeded"` のassertionで失敗（170.58s）。隔離run `run-14a0d0763e8147d0a023a94ff068451f` はworker spawn成功後にcleanupで停止し、cleanup前にDBOS DBは作成されていなかった。

どちらも実運用やreal Agentを使わず、P3で製品コードは変更していない。現時点ではworker bootstrap/readinessの時間依存を示唆するが、原因は未確定であり製品回帰とも単なるflakyとも確定しない。追加の繰り返し実行は行わない。

### 一時pathの初回誤設定とD4 test seam

最初の記録可能な全体runは長い説明的なbasetempを使い、`4664 passed, 29 failed, 25 skipped in 1176.35s` だった。29件のうち27件はC5 fixture pathのWinError 206、残る2件はD4 testがP2-A前の `_confirm_stable` をmonkeypatchしており、checked-revision経路の照合を捕捉していない問題だった。短いbasetempへ変更し、D4 testを `_confirm_stable_with_checked_revision` に結び直した。D4のfocused runは2 passed in 10.16s。上の最終全体runではC5群とD4両caseは成功した。

## I5を除く全体suiteのslowest 20

最終全体runの `--durations=20`。時間はpytestのcall phase。

| 秒 | Test |
|---:|---|
| 73.29 | `test_workflow_d4_i1_recipe.py::test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos` |
| 40.64 | `test_workflow_d5_i3b_durable_loop_execution.py::test_d5_dbos_process_kill_replays_same_run_and_run_local_ledger` |
| 35.18 | `test_workflow_d3_i1_judgment_recipes.py::test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos` |
| 25.52 | `test_workflow_d5_i4a_agent_integration.py::test_isolated_dbos_agent_repeat_until_runs_vectors_and_recovers_without_repost` |
| 19.88 | `test_workflow_d3_i2_agent_review.py::test_saved_i2_recipe_runs_fake_agent_and_review_in_isolated_dbos_with_replay` |
| 19.37 | `test_workflow_d1_i8a_integration.py::test_isolated_strict_saved_run_http_and_mcp_replay_use_one_worker_and_one_fake_post` |
| 16.97 | `test_cpp_mcp_auth.py::test_request_identity_survives_shared_session_and_concurrent_calls[sse]` |
| 16.91 | `test_workflow_d1_i8a_integration.py::test_strict_worker_recovers_post_commit_process_death_before_dbos_checkpoint` |
| 16.26 | `test_workflow_d2_i4b_runtime.py::test_shutdown_agent_ownership_pages_past_100_and_ignores_foreign_handles` |
| 14.89 | `test_workflow_d1_i8a_integration.py::test_strict_terminal_failure_with_pending_codex_job_remains_reconciliation[MAYBE_SENT]` |
| 12.19 | `test_phase_c5_controller_visible_review.py::test_real_controller_timer_preserves_synthetic_display_at_both_sizes` |
| 11.62 | `test_workflow_d2_i6a_integration.py::test_acceptance_assets_validate_register_and_run_through_real_worker_process` |
| 11.36 | `test_workflow_d1_i7c1_durable_execution.py::test_dbos_retrieval_preserves_safe_strict_reason_code` |
| 10.65 | `test_workflow_d2_i6a_integration.py::test_process_kill_after_receipt_recovers_same_handle_without_second_post` |
| 10.49 | `test_console_copy_feedback.py::test_copy_success_preserves_source_and_button_geometry_then_resets[Messages]` |
| 10.46 | `test_workflow_d5_i4b_production_admission.py::test_saved_d5_pure_run_uses_standard_admission_worker_dbos_and_result_reader` |
| 10.08 | `test_workflow_d5_i3b_durable_loop_execution.py::test_pure_d5_run_uses_real_dbos_sqlite_checkpoints_and_can_be_retrieved` |
| 10.07 | `test_console_copy_feedback.py::test_copy_success_preserves_source_and_button_geometry_then_resets[Conversation]` |
| 9.80 | `test_workflow_task_projection.py::test_static_node_and_edge_counts_are_preserved_when_capped` |
| 9.43 | `test_workflow_d2_i6a_integration.py::test_process_kill_after_maybe_sent_claim_recovers_unknown_without_repost` |

## 静的検査

| Command | Result |
|---|---|
| `uv run --no-sync ruff check src tests scripts` | passed: All checks passed |
| `uv run --no-sync ruff format --check src tests scripts` | passed: 411 files already formatted |
| `uv run --no-sync mypy src` | passed: no issues found in 168 source files |
| `uv run --no-sync python -m compileall -q src tests scripts` | passed, exit 0 |
| `git diff --check` | passed |

## P4で確認する項目

P4はユーザーがBridgeを更新した後に、I6相当のreal Agent single runを行う。今回の隔離fake provider測定と混ぜず、次をrunごとに保存する。

1. 実行したBridge source SHA、worker/runtime identity、OS/Python、definition revision、workflow/run/Agent invocation/turn identity。
2. DBOS statusとcompleted operation数・operation wall分布・first-to-last、Bridge worker lifecycle、Agent dispatch/observation、最終business verdictを別々に照合する。
3. 一回のAgent dispatch数、accepted record数、observed turn数、ledger/frame/mutation件数、実際の最終diffを確認する。prompt、token、絶対path、provider secretは記録しない。
4. 可能ならperf-counterとprocess CPUを同じ実行で測り、wall/CPU差を記録する。観測だけを目的に同じrunを再dispatchしない。

P4の実Agent、運用worker、#221変更は今回未実施・対象外。

## 参照

- [P0/P1 baseline](issue232-P0P1-checkpoint-profile.md)
- [P2-A definition reuse](issue232-P2A-definition-reuse.md)
- [P2-B static compile reuse](issue232-P2B-static-compile-reuse.md)
- [P2-C contract/declaration reuse](issue232-P2C-contract-declaration-reuse.md)
