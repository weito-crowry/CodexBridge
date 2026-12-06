# Workflow 性能 P2-C — pytest-xdist の適性

## 結論

Issue #241 P2-Cの代表selectionをWindows nativeで比較した。逐次は11 passed、session wall 308.96秒だった。`--dist=loadfile` では `-n 2` が219.10秒、`-n 4` が198.32秒、`-n 8` が175.84秒で、8 workerが最短だった。全条件で同じ11 nodeがpassし、fail/skipはなかった。8 workerは逐次比1.76倍、4 worker比1.13倍だった。

pytest-xdistをdev extraへ追加する。parallel実行はREADMEに示すfocused local selection向けのopt-inとし、通常のpytestとCIは逐次defaultのままにする。全suiteのparallel安全性はこのselectionからは結論づけない。

## 基点・環境

| 項目 | 値 |
|---|---|
| Issue / phase | #241 P2-C |
| branch | `codex/workflow-perf-p0-p1-profile` |
| 実験時HEAD | `8991f650474653791f45dc8f574736d335e1146e` |
| `origin/dev` | `e264c032b35f0f170c80d6cf5c2030d896679817` |
| OS / 実行環境 | Windows native、Python 3.14.10、uv、pytest 9.1.1 |
| hardware | 8 logical CPU、約32 GiB RAM |
| CI相当の環境変数 | `QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1` |
| xdist | `uv run --with pytest-xdist` の一時解決で3.8.0 |

pytest-xdist 3.8.0はPython >=3.9、pytest >=7.0を宣言し、Python 3.14.10 / pytest 9.1.1上で実際にimport・実行できた。採用後のdev extraは `pytest-xdist>=3.8,<4` とする。upstreamの[PyPI metadata](https://pypi.org/project/pytest-xdist/)と[distribution docs](https://pytest-xdist.readthedocs.io/en/latest/distribution.html)を参照。

最初の互換性確認と3条件の試験までは `uv run --with pytest-xdist` を使い、pyproject / uv.lock / `.venv`を先に変更しなかった。テスト結果を得た後、dev extraを追加しlockを更新する。

## selectionと実行条件

次の同じ11 nodeを、同じコード・同じ環境変数・同じpytest設定で各条件1回ずつ実行した。並列条件は `--dist=loadfile` とし、同じtest fileのnodeを同一workerへ置いた。

| 用途 | node |
|---|---|
| Qt | `tests/test_console_appearance.py::test_live_switch_reapplies_quota_severity_without_backend_or_probe_activity` |
| Workflow service | `tests/test_workflows_service.py::test_same_request_id_reuses_durable_run_after_service_recreation` |
| Workflow API | `tests/test_workflows_api.py::test_workflow_post_returns_durable_run_and_status_is_redacted` |
| D6 graph | `tests/test_workflow_d6_i1a_child_graph.py::test_static_dag_resolves_shared_revision_once_and_serializes_deterministically` |
| D6 binding | `tests/test_workflow_d6_i1b_child_binding.py::test_v3_digest_roundtrip_and_existing_v2_parser_rejects_v3` |
| D6 snapshot | `tests/test_workflow_d6_i2_child_snapshot.py::test_child_snapshot_and_verified_output_receipt` |
| D6 tree projection | `tests/test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_uses_portable_workflow_outputs` |
| D6 projection race | `tests/test_workflow_d6_i4_projection.py::test_projection_rereads_a_live_cross_database_child_publication_race_once` |
| D6 native crash/replay | `tests/test_workflow_d6_i3a_native_child_execution.py::test_native_child_execution_replays_receipts_after_root_crash` |
| D6 Agent receipt recovery | `tests/test_workflow_d6_i3a_native_child_execution.py::test_d6_agent_dispatch_receipt_recovers_without_duplicate_dispatch` |
| D4 fake provider | `tests/test_workflow_d4_i1_recipe.py::test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos` |

Pytest collection confirmed 11 tests. For each test condition the external runner invoked the same command shape, replacing only the basetemp and worker flags:

```powershell
uv run --with pytest-xdist -- pytest -v --durations=20 --basetemp <unique-short-temp-path> [ -n N --dist=loadfile ] <the 11 node IDs above>
```

The serial run omitted `-n N --dist=loadfile`. Separate basetemp directories were created under `%LOCALAPPDATA%\Temp\p241c-859870\`: `base-s`, `base-2`, `base-4`, and `base-8`. Every run used a new path; no test data was reused. Raw logs, summaries, metrics, runner, and collect-only output remain in that Temp directory.

## A/B results

Session wall is pytest's final session summary. Speedup is `308.96 / session wall`. Parallel process CPU and peak RSS are one-second psutil samples over the `uv`/pytest command tree, including controller, xdist workers, and observed child processes; they are approximate aggregate figures, not per-worker measurements.

| condition | workers observed | result | session wall | speedup | sampled command-tree CPU | sampled peak RSS |
|---|---:|---|---:|---:|---:|---:|
| pytest default sequential | 0 xdist workers | 11 passed, 0 failed, 0 skipped | 308.96 s | 1.00x | NOT_CAPTURED | NOT_CAPTURED |
| `-n 2 --dist=loadfile` | 2/2 | 11 passed, 0 failed, 0 skipped | 219.10 s | 1.41x | 143.9 s | 675.9 MiB |
| `-n 4 --dist=loadfile` | 4/4 | 11 passed, 0 failed, 0 skipped | 198.32 s | 1.56x | 209.9 s | 1,128.5 MiB |
| `-n 8 --dist=loadfile` | 8/8 | 11 passed, 0 failed, 0 skipped | 175.84 s | 1.76x | 266.8 s | 1,742.7 MiB |

Outer runner wall including uv startup was 222.48 / 202.72 / 178.93 seconds for 2 / 4 / 8 workers. Each parallel run ended with an empty list of tracked processes still alive after uv exited. A post-run process query found no test worker or child remaining.

The sequential run printed the complete pytest summary (`11 passed in 308.96s`) but its external metrics wrapper then failed while serializing metrics because `live_after_root_exit` had not been initialized. The wrapper process returned 1 after pytest output; its stored child exit code was not emitted. CPU/RSS were therefore not captured for sequential. No test rerun was made. The corrected wrapper was used for all parallel conditions, whose outer exit codes were 0.

### Long call wall observations

`--durations=20` reported these longer individual call durations (single observation per condition):

| node | sequential | n2 | n4 | n8 |
|---|---:|---:|---:|---:|
| D4 fake-provider recipe | 98.50 s | 108.55 s | 120.04 s | 142.63 s |
| D6 native crash/replay | 54.49 s | 60.90 s | 70.56 s | 71.07 s |
| D6 projection race | 53.58 s | 42.31 s | 60.04 s | 51.74 s |
| D6 tree projection | 41.84 s | 50.94 s | 59.68 s | 59.63 s |
| D6 Agent receipt recovery | 42.15 s | 30.30 s | 31.45 s | 32.80 s |

Some long call durations increased under parallel load, especially the D4 recipe; the single-run measurements do not establish why. The selection's aggregate session wall still fell because file groups ran concurrently. Per-node call durations should not be interpreted as isolated speedups or as evidence that worker parallelism caused the variation.

## 隔離と競合の確認

- `tests/conftest.py` routes `QSettings` user/system paths and the Console usage-history SQLite file under each test's `tmp_path`. Qt `QApplication`, default settings format, monkeypatched environment, and DBOS singleton are process-local; each xdist worker runs in a separate process.
- Selected Workflow API requests use an in-process ASGI transport. The API/service tests pass port values as configuration; they do not bind a shared TCP listener. The selected D4 test uses a fake provider, sets its test bridge port through `monkeypatch`, and initializes its DBOS database under `tmp_path`.
- D6 tree, race, snapshot, native crash/replay, and receipt tests create their DBOS/ledger/snapshot state under `tmp_path`. Native crash/replay subprocesses and receipt/recovery assertions passed at every worker count. The two nodes from `test_workflow_d6_i3a_native_child_execution.py` were assigned to the same worker by `loadfile`.
- No real Agent/Codex, operating Bridge, operational state/config, or non-test worker was used. No fixed-port collision, Qt state leak, SQLite conflict, recovery assertion failure, or residual test process was observed in this selection.
- Test temp roots were unique and short. The runner used pytest's normal project cache; this experiment did not audit every test's use of the pytest cache or prove all modules are safe to parallelize.

## 採否と後続

`pytest-xdist>=3.8,<4` を既存 `dev` extraへ追加し、READMEに `-n 8 --dist=loadfile --basetemp <short unique path>` のopt-in手順を記載する。通常の `uv run pytest -q` とWindows CIの逐次Focused suiteは変更しない。選んだselectionではn8が最速だった。小さなselectionではworker startupの影響があり得るため、常にn8が適切とはしない。

制約と引継ぎ:

- これは代表selectionの測定であり、全suiteのparallel安全性・速度を示さない。CIは現在どおり逐次focused suiteを維持する。
- P5で、さらに広いfocused suiteについて固定port、module/global state、pytest cache、DBOS/recovery、実subprocess、SQLiteとworker間分離を確認する。
- P2-Dの恒久的な短basetemp運用は別作業。各測定の短い一時basetemp以外にpath対策を実装していない。
- P3/P4、D7/D8、timeout緩和、test skip/xfail、test削除、real Agent実行は行っていない。

## 変更と検証

- `pyproject.toml`: xdistをoptional `dev` extraへ追加。
- `uv.lock`: `pytest-xdist 3.8.0`と`execnet 2.1.2`のみを追加し、ほかのlocked versionsは更新していない。
- `README.md`: focused local runだけに適用するopt-inコマンドを追記。defaultとCIは維持。
- 代表11 node: serial / n2 / n4 / n8の各条件で上表の結果。全体pytestは未実施。
- `uv lock --check`: PASS（68 packages）。`git diff --check`: PASS。
- lint / format / compileallはPythonコードを変更していないため未実施。比較済みfocused nodeの再実行も行っていない。
- `.codexbridge-staging/`、`docs/.phase_c5_attempt_budgets/`、指定C5 acceptance md/json、`tmp/`の未追跡5資産は変更・削除・stageしない。
