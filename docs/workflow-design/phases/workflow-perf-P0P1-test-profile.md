# Workflow pytest 性能プロファイル — Issue #241 P0/P1

## 調査範囲と基点

Issue #241 の P0/P1 について、旧 raw profile の再確認、最新 dev と旧測定時点の差分確認、代表5 nodeの限定計測を行った。#242、#243、#221、#232 の実装は行っていない。製品コード、テスト、pytest設定の変更、全体 pytest、D6受入再実行、xdist、実Agent/Codex、運用workerの起動・再起動は行っていない。

| 項目 | 確認結果 |
|---|---|
| branch | `codex/workflow-perf-p0-p1-profile` |
| base / 実行 HEAD | `origin/dev` / `e264c032b35f0f170c80d6cf5c2030d896679817` |
| 作業開始時の旧 branch / HEAD | `docs/workflow-d6-operational-acceptance` / `fd68d6317b3c26e6370bcc803c3916c6203ae65a` |
| checkout差分 | 追跡ファイルの差分なし。指定の未追跡4資産は保持 |
| 実行環境 | Windows 11 build 22631、Python 3.14.10、pytest 9.1.1、DBOS 3.4.0、論理CPU 8 |

## P0 — 既存 baseline と raw artifact

指定 directory `%LOCALAPPDATA%\\Temp\\codexbridge-d6-i5c2-profile-29594bc458e14939810782bef3048396` は存在した。読み取りだけで確認し、変更していない。

| artifact | サイズ |
|---|---:|
| `full-pytest-phases.jsonl` | 3,495,506 bytes |
| `full-pytest-junit.xml` | 1,007,781 bytes |
| `full-pytest-summary.json` | 19,042 bytes |
| `pytest_runner.py` / `timing_driver.py` / `summarize_full.py` | 3,088 / 5,262 / 5,894 bytes |
| 全体 run stdout / stderr | 2,257,673 / 0 bytes |

raw summary と JUnit を baseline 文書と照合した。2026-12-04の full run は4,870件、4,801 passed / 42 failed / 27 skipped、exit 1、driver wall 1,900.718秒、pytest session 1,889.761秒だった。call phase sumは1,729.494秒（phase sumの92.98%）、上位20 nodeはphase sumの40.25%。この full run は失敗を含むため PASS ではない。

42 failures の内訳は、短い basetemp で通過した path-sensitive C5 27件（read-only projection 17、visible review 10）、同条件の focused rerun で通過した他の Workflow 11件、dev baselineでも再現した既存 Console 4件。38件の短パス依存と4件のConsole既知失敗を区別した。上位moduleは D5-I5 recipe 236.819秒 / 4 nodes、D6-I4 projection 212.038秒 / 11 nodes、D6-I3A native child execution 179.772秒 / 17 nodes、D6-I3B tree projection 93.147秒 / 6 nodes、D4-I1 recipe 72.236秒 / 34 nodes。D6機能群は606.782秒 / 117 nodes、D5は374.714秒 / 166 nodesだった。

raw baseline の実行baseは `90e64e12cf2b9956bdfe52ad436cae7dee28072f`、測定時点のworking diff hashは `0599bbb7aa70c59d540d2872d297adddbc38898f2408ff63f2a9d49022e0961f`。したがって今回の最新dev測定と厳密なA/Bではない。

### 最新devとの差分

`pyproject.toml` のpytest設定は旧測定時点から変更なし（`addopts="-ra"`、`asyncio_mode="auto"`、`testpaths=["tests"]`）。`tests/conftest.py` も差分なし。autouse fixtureには QApplication style、usage history path、QSettings、Console locale、fake client process隔離がある。

#237–239を含む最新devではD6-I6 API/recipe関連テストが追加され、`tests/test_workflow_d6_i3a_native_child_execution.py::_make_fixture` は検証したgraphのpinned revisionだけをsnapshotへmaterializeするようになっている。D6 native/projection計測はこの最新fixtureを使った。旧baseline以降に追加された全体node数は、全体collectionを実行していないため未計測。

## P1 — 計測条件と手法

外部一時runner/pluginを `%LOCALAPPDATA%\\Temp\\wfp241-bfbd5d40` に置き、pytest product behaviorは変更せず、短く一意なbasetemp `...\\wfp241-bfbd5d40\\b` を使って5 nodeを1回ずつ逐次実行した。pytest cache、JUnit、stdout/stderr、JSONLは同じTemp directoryに保存した。runner/pluginの `py_compile` は通過した。

壁時間は `perf_counter_ns`、親pytest process CPUは `process_time_ns`、同一threadの関数CPUは `thread_time_ns` で測定した。親process CPUには親process内のDBOS worker threadが含まれ、子process CPUとは分けた。subprocess生成数・run/wait wall、SQLite connect回数とconnect wall、`time.sleep` の回数/要求時間、DBOS init/launch/start/get_result、定義/Schema/contract/jq/loop-plan/D6 graph/projection関数を外部wrapperで集計した。SQLite statementごとの実行時間は未計測。

計測はcProfileを使わず、関数・pytest hook・importの軽量wrapperを加えている。wrapper overheadは独立runで校正していないため、今回の時間は傾向把握用で、元の無計測baselineと厳密比較しない。関数wallはinclusive aggregateで、ネストまたは並行する呼出しがあるため行同士を加算しない。phase wallとsubprocess wallも入れ子である。

Windowsの `GetProcessTimes` で子process CPU全体の取得も試したが、内部CPU計測があるchildで0秒になる例があり、一貫しなかった。child全体CPUは信頼できる数値として採用しない。child自身が `sitecustomize` 時点で記録したPython bootstrap CPUだけを参考値として残した。D6 crashの `os._exit` childはatexit記録が残らず、そのprocess内計測が欠ける。timeout設定は変更していない。

実行は `2026-12-05 22:38:38+09:00` ～ `22:45:04+09:00`。pytest session wall 383.542秒、親process CPU 82.719秒、runner wall 385.703秒、pytest exit 0。

## P1 — node別結果

baseline列は12月4日 full run の各node call phase、今回列もpytest call phase。異なるsource SHA、basetemp長、計測wrapperを使うため速度差を改善/劣化の因果とは扱わない。

| node | 旧 call wall | 今回 call wall | 今回の親process CPU | 結果 |
|---|---:|---:|---:|---|
| D5-I5 standard recipe `test_saved_recipe_runs_repair_and_initial_ok_through_standard_dbos` | 211.035s | 201.673s | 59.750s | pass |
| D4 fake provider `test_saved_recipe_runs_representative_fake_provider_cases_in_isolated_dbos` | 60.452s | 69.934s | 20.156s | pass |
| D6 native crash `test_native_child_execution_replays_receipts_after_root_crash` | 33.753s | 35.537s | 0.656s | pass |
| D6 tree `test_d6_tree_projection_uses_portable_workflow_outputs` | 31.481s | 29.907s | 0.578s | pass |
| D6 projection race `test_projection_rereads_a_live_cross_database_child_publication_race_once` | 28.590s | 32.820s | 0.594s | pass |

5件すべて pass、fail 0、skip 0。今回のcall phase合計は369.871秒（旧call phase合計365.311秒）。セットアップ/collection込みのpytest sessionは383.542秒。これは選定5件だけの計測で、全体pytestを再実行した結果ではない。

### 支配的な待ち時間とprocess分解

| node | subprocess | DBOS | `time.sleep` wall / 回数 |
|---|---|---|---:|
| D5 standard recipe | 13 process（Python 5、git 8）、run wall合計約2.34秒 | launch/ready 0.472秒、`get_result` 1回 / 170.817秒 | 174.262秒 / 172回 |
| D4 fake provider | 0 subprocess | launch/ready 0.357秒、`get_result` 4回 / 59.226秒 | 60.542秒 / 60回 |
| D6 native crash | Python child 2、subprocess wall合計33.067秒 | recovered child launch/ready 0.046秒 | child 11.056秒 / 11回 |
| D6 tree projection | Python child 1、subprocess wall27.480秒 | launch/ready 0.108秒 | child 26.109秒 / 26回 |
| D6 projection race | Python child 1、subprocess wall30.471秒 | launch/ready 0.174秒 | child 28.248秒 / 28回 |

sleep呼出しはthread CPUがほぼ0秒で、要求秒数の合計が回数と一致した。DBOS 3.4.0 の `DEFAULT_POLLING_INTERVAL` は1.0秒で、`WorkflowHandlePolling.get_result` はsystem DBの結果を再読込し、`await_workflow_result` は未完了時に `time.sleep(polling_interval)` を行う実装になっている（使用中の `.venv/Lib/site-packages/dbos/_core.py` と `_sys_db.py`）。D5/D4の `get_result` wallとsleep wallも近い。よって低CPUの待ち時間が支配要因であり、DBOSの同期結果pollingが有力な原因。ただし今回のwrapperは呼出し元handle classを記録していないため、全sleepがこの経路だと断定しない。

D6 childのbootstrapから `sitecustomize` までのwallは約0.072–0.088秒、process自身が同地点までに消費したCPUは約0.016–0.031秒（Windows時計粒度の近似）。child内のDBOS module importは7 calls合計で約1.29–1.91秒のinclusive wall、DBOS launch/readyは0.046–0.174秒だった。process起動/DBOS readyは待ち時間全体を説明せず、child全体CPUは前述の通り未確定。

### DBOS / validation / SQLite 呼出し

以下のwall/CPUは対象node内の呼出しinterval aggregate。nested/concurrent時間が重なるため総時間に加算しない。SQL statement個別のwallは未計測。

| 処理 | D5 recipe | D4 fake provider | 解釈 |
|---|---:|---:|---|
| `manifest.verify_snapshot_files` | 244 calls / 86.747s wall / 27.281s thread CPU | 169 / 31.792s / 9.922s | inclusive aggregate。#232の既存checkpoint/verification profileと重なる領域 |
| `schema.validate_official` | 295 / 18.035s / 5.922s | 200 / 1.202s / 0.203s | schema validator呼出し |
| `contract.validate_schema_definition` | 2,619 / 14.937s / 5.203s | 1,458 / 7.598s / 2.750s | schema/default検証。schema行と重なる |
| `loop.compile_structured_loop_plan` | 1,069 / 2.004s / 0.344s | 161 / 0.268s / 0.094s | #232で記録したadapter単位の再検証プロファイルと重複調査しない |
| `jq.compile` | 406 / 1.481s / 0.500s | 263 / 0.849s / 0.234s | validation各処理とnestedになる |
| `sqlite3.connect` | 3,464 / 1.375s / 0.281s | 2,378 / 0.931s / 0.281s | connectだけ。statement実行時間は未計測 |

D6 tree/race childでは `validate_d6_definition` が各99 calls、6.787 / 8.188秒inclusive wall（thread CPU 1.828 / 2.375秒）。親側fixtureの同関数は各9 calls、1.928 / 1.849秒。tree/race本体のprojection関数は各1 call、0.122 / 0.078秒だった。child内の `get_result` は複数workflowを待つ呼出しwallの合計で、43–46秒となりtest wallより長い。これらは並行・inclusive値であり、end-to-end wallではない。

### Issue #232との境界

[issue232-P0P1-checkpoint-profile.md](issue232-P0P1-checkpoint-profile.md) はadapter再構築、schema cache、definition/binding/snapshot検証、jq compile、SQLite操作の詳細profile。そこにある definition取得 / loop plan / jq compile の候補とPR #234統合済みcheckpoint改善を再実装・再調査しない。[issue232-P4-operational-performance.md](issue232-P4-operational-performance.md) の実運用/Agent値は今回のisolated fake-provider runへ混ぜていない。

今回のlong recipeで `manifest.verify_snapshot_files` の呼出し回数が多かった点は、recipe全体の負荷確認として記録しただけで、#232の既存改善の欠落や再発と断定しない。P2で触れる場合はPR #234の実装差分を先に対応付ける。

## P2候補の優先順位と期待効果

1. **DBOS同期workflow結果pollingの待ち時間を下げる（最優先候補）** — 5 nodeで`time.sleep`は合計約300.2秒分、ほぼ無CPU。D5/D4では各call phaseの大部分と同時に観測された。結果通知/Future経路が使える境界の確認、または呼出し単位のpoll間隔の調整を比較候補にする。現時点で実測されたsleep wallは上限の参考値であり、workflow間で待ちが重なり実際の削減量は未確定。短いpoll間隔はsystem DB読込を増やすため、タイムアウトやrecovery条件を変えず、呼出し回数・DB負荷・wallを同条件で比較する。timeout変更は禁止。
2. **D6 pinned graph検証の反復回数を減らせるか** — tree/race childで各99回、約6.8–8.2秒inclusive、約1.8–2.4秒thread CPU。1回のreservation/run内で同一graph情報を共有できる境界があればCPU/I/Oを減らせる可能性がある。期待効果は当該fixtureのinclusive時間が上限で、実際のwall削減は小さくなる可能性がある。root/child identity、pinned revision、contract、crash replay、cross-database publication raceのfresh readを維持する。
3. **xdist適性** — 今回は未計測・未導入。5 nodeが短いbasetempで通ったことだけでは全suite並列の適性は示さない。各testのDBOS/state root隔離、worker別path、CPU/SQLite競合を先に確認してから候補化する。

SQLite connect wallはD5 1.375秒、D4 0.931秒で、この5 nodeでは主要因ではなかった。SQL文自体の時間は未計測のため、SQLite全体が非支配と一般化しない。

## P2受入検証案

改善前後を同じWindows build、Python/pytest/DBOS version、同じ5 node、逐次実行、同程度の短いbasetemp pathで比較する。両runで同一の計測方式を使い、nodeごとのpass/fail/skip、pytest phase wall、親process CPU、child bootstrap/CPU、DBOS launch/get_result/sleep回数、graph/contract/schema/SQLite call数を別々に記録する。最初に測定wrapper overheadとchild CPU取得方法を整合させ、nested intervalをwall totalとして足さない。

受入では5 nodeすべてpass、skipなしを維持し、D6 root crash後のreceipt replay、portable projection、cross-database publication raceの1回再読込という既存assertionを保持する。coverage、isolated DBOS state、crash/recovery保証を落とさず、timeout値変更やtest削除/skipを行わない。全体pytestや実D6運用受入は今回のP0/P1範囲外。

## 実施/未実施

- 実施: 旧raw read-only再確認、最新dev差分確認、5 node各1回の計測（5 passed / 0 failed / 0 skipped）、外部runner構文確認。
- 未実施: full pytest、全体collect数比較、D6 operational acceptance、実Agent/Codex、xdist、SQL statement timer、信頼できるchild全体CPUの回収、改善前後A/B。
- 保護資産: `.codexbridge-staging/`、`docs/.phase_c5_attempt_budgets/`、`docs/phase_c5_p2_live_acceptance-9af216ad9a6410c0973582b3eef7a288.md`、`docs/phase_c5_workflow_acceptance-9af216ad9a6410c0973582b3eef7a288.json`、`tmp/` は変更・削除・stageしていない。raw logと一時runnerはTemp配下でrepoへ追加していない。
- この作業で変更する追跡ファイルは本profile文書のみ。
