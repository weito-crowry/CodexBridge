# Workflow 性能 P5-A — 総合テスト受入

## 基点と範囲

- Issue #241 P5-A。全suite run時のコードSHAは `980c98ec225b701cc6d1bf136da30caa28b6ca13`、branchは `codex/workflow-perf-p0-p1-profile`。
- P2-Cで確認した11 nodeのn8結果だけでは全suiteの並列安全性を判断できないため、現行suiteをWindows nativeで一度だけ `pytest-xdist -n 8 --dist=loadfile` 実行した。逐次全suiteは重ねていない。
- CI設定は変更していない。既定のpytestは逐次のままで、開発wrapperから選ぶ並列実行を評価した。
- 実運用state/config、実Agent/Codex、運用POST/GET、稼働中Bridge/Consoleは使用・変更していない。DBOS/native subprocessはpytestの隔離fixture内のみ。通常のConsole設定・usage履歴は `tests/conftest.py` の `tmp_path` 分離を確認した。

## 環境と実行コマンド

Windows 11 Pro build 22631、8論理CPU（Intel Core i7-4770K）、RAM 34,294,751,232 bytes。Temp locked environment `p2d-uv-ee003645` はPython 3.14.10、pytest 9.1.1、pytest-xdist 3.8.0。`QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1` をCIと合わせて設定し、`UV_PROJECT_ENVIRONMENT` でこのTemp environmentを選択した。`.venv`のsync/修復は行っていない。wrapperは `--locked --no-sync --no-default-groups --extra dev --extra console --extra workflows` で起動した。

全suiteの選択は `pyproject.toml` の `testpaths = ["tests"]` による既定選択。runnerからのコマンドは次のとおり。

```powershell
$env:UV_PROJECT_ENVIRONMENT = "$env:LOCALAPPDATA\Temp\p2d-uv-ee003645"
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONUTF8 = '1'
$junitXml = Join-Path $env:LOCALAPPDATA 'Temp\p5a-334be773\p5a-junit.xml'
.\scripts\test_windows.ps1 -Workers 8 -PytestArgs @(
  '-q', '--durations=30',
  "--junitxml=$junitXml"
)
```

wrapperは `--basetemp` を所有し、OS Tempに一意のrootを作成して保持した。実root `%LOCALAPPDATA%\Temp\cb-380e0cc2` は45文字で、xdistの `popen-gw0`〜`popen-gw7` 階層を確認した。ログとJUnitは `%LOCALAPPDATA%\Temp\p5a-334be773` に保存し、repositoryには入れていない。

## 全suite結果

| 指標 | 結果 |
|---|---:|
| JUnit収集 | 4,922 |
| pass / fail / error / skip | 4,891 / 4 / 0 / 27 |
| pytest session wall | 685.16 s |
| 外側driver wall | 688.743 s |
| pytest exit / driver exit | 1 / 1 |
| xdist | 8 workers、`loadfile` |

failuresは次の4件で、いずれもD6-I5C2 baseline文書に記録された既存Console failureと同じnodeだった。

- `tests/test_console_main_window_history.py::test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh`
- `tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_new_generation_profile`
- `tests/test_console_profile_readiness.py::test_profile_install_succeeds_again_after_generation_advance`
- `tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_profile_after_new_generation_fails`

既知の4件以外に失敗はなく、xdist特有のport、SQLite、Qt、fixture、timeout、recovery、長パス失敗は観測しなかった。27 skipの内訳はWindows symlink privilege/unavailableが26件、非Windows専用guardが1件。skip/xfail追加、assertion削除、timeout緩和はしていない。

旧D6-I5C2 baselineはSHA `90e64e12cf2b9956bdfe52ad436cae7dee28072f`、4,870件、4,801 pass / 42 fail / 27 skip、逐次driver wall 1,900.718 s。今回のwallから計算すると参考比は約2.76xだが、コードSHAとtest countが異なり、実行方式も逐次からxdistへ変わっているため厳密なA/Bやxdist単独の効果とは扱わない。旧42 failureからの差も短いpath以外の修正を含むため、path短縮だけに帰属させない。CPU/RAM peakは測定していない。

### 全suite内の上位call durations

| 秒 | node |
|---:|---|
| 237.30 | `test_workflow_d5_i5_repair_loop_recipe.py::test_saved_recipe_runs_repair_and_initial_ok_through_standard_dbos` |
| 142.16 | `test_workflow_d4_i1_recipe.py::test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos` |
| 75.86 | `test_workflow_d6_i3a_native_child_execution.py::test_native_child_execution_replays_receipts_after_root_crash` |
| 72.74 | `test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result` |
| 69.13 | `test_workflow_d6_i3a_native_child_execution.py::test_d5_root_and_child_scopes_call_agents_with_fake_provider` |
| 68.79 | `test_workflow_d6_i4_projection.py::test_projection_rereads_a_live_cross_database_child_publication_race_once` |
| 67.85 | `test_workflow_d6_i4_projection.py::test_projection_can_accept_success_after_fresh_race_snapshot` |
| 65.85 | `test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_rejects_child_rows_with_missing_parent` |
| 65.48 | `test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_uses_portable_workflow_outputs` |
| 64.71 | `test_workflow_d5_i3b_durable_loop_execution.py::test_d5_dbos_process_kill_replays_same_run_and_run_local_ledger` |

長いrecipeやDBOS/recoveryの個別durationは旧baselineより増えたnodeがある。CPU/RAMの同時測定がないため、8 worker負荷との因果は確定しない。全体の参考wall短縮と個別node durationを混同しない。

## stderrの確認とfocused再検証

全suiteのstderrに `FakeWorkerProcess` に `returncode` 属性がないという未回収task exceptionが1件あった。P4-B exit observerは `asyncio.subprocess.Process` と同じ `returncode` を読み取るため、該当する2つのD5テスト内fakeをその契約に合わせ、`wait()`完了時に `returncode = 0` を設定するようにした。製品コード、テストassertion、timeoutは変更していない。

変更した2つのnodeをwrapperで逐次再実行し、**2 passed, 0 failed, 0 skipped**、pytest 188.69 s / driver 192.284 s、exit 0を確認した。focused runner stderrは空で、run固有のpytest process残存は0。rawは `%LOCALAPPDATA%\Temp\p5afix-69ea3cac` とwrapper basetemp `%LOCALAPPDATA%\Temp\cb-1503bf42` に保持した。全suiteはtest-double修正後に再実行していない。

## 判断と限界

- 今回の全suite selectionでは、4件の既知Console failure以外は8 worker `loadfile`でpassし、xdist固有failureは見つからなかった。全suiteの開発用opt-inとして8 workerを使える実証になったが、別host、将来のtest追加、別distribution、全実運用での安全性までは保証しない。
- 通常pytestとCIは逐次defaultのまま。READMEのとおり小さいselectionはworker数を減らす。今回の上位D5/D4 nodeは並列中に長く、peak RAM/CPUと並列による個別遅延の原因は未計測。
- 既知Console 4 failureは本P5-Aの範囲外で修正していない。P5-Bの実運用反映準備・実機受入、D6-I6全受入、P3-C、D7/D8は未実施。

## 静的検査と資産保護

- `ruff check .` はexit 1、95件。出力に保護対象の未追跡directory内の既存Pythonが含まれるため、その資産は変更しなかった。変更した2 test fileに対する `ruff check` はpass。
- `ruff format --check .` はexit 1（10 files would be reformatted / 619 already formatted）。変更した2 test fileはformat check pass。全体checkの報告対象は編集していない。
- `mypy src`: pass、180 source files。`python -m compileall -q src tests scripts`: pass。`uv lock --check`: pass、68 packages。各 `uv run` はTemp locked environmentを使い、継承された`.venv`の `VIRTUAL_ENV` は不一致として無視された。sync/lock変更はない。
- repository-wide `scripts/check_python_module_size.py --check` は既存の46 violationでexit 1。P4-A〜P4-Cに記録されたbaseline数と同じで、新規違反はない。module-size unit tests自体は全suiteの4,891 passに含まれる。
- 最終staged差分に対する `git diff --check` と `git diff --cached --check` はpass。
- 全suiteのraw JUnit/stdout/stderr、focused JUnit/stdout/stderr、basetempはTempに保持し、Gitへ追加していない。開始時にあった保護対象の未追跡5資産は変更・削除・stageしていない。既存`.venv`、稼働中Console/Bridge、運用state/configを変更していない。
