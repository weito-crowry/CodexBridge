# UI7-E 最終統合・Windows実機受入

更新日: 2026-12-15。対象: UI7-E / TaskHub #776、親 #649。

## 判定概要

- 入力HEAD: C3目視承認済み `4e7305d2e25f568dd63c2790edfc57fd5d032229`。検証source: `c131327a4d8380b5dd4010410f078f73271f129e`。branch `codex/console-v2-ui2-a`、既存PR #253（base `dev`）を維持。
- ユーザー目視はTaskHub #774 / comment #1540で承認済み。C3コードレビュー #1539もPASS。
- Windows包装、EXEのV1/V2切替とV1復帰、隔離worker fixture、Bridge read-only疎通を確認。
- 全pytestは **FAIL**: 4 failed / 5,641 passed / 28 skipped、exit 1。C3関連3件は全suite内で失敗し個別隔離ではPASS、D3 strict DBOS 1件は全suite・単体再試験ともFAIL。
- TaskHub #776は `review_pending` とし、ChatGPTの差分/CI/証跡レビューを待つ。全suite FAILをPASSへ読み替えない。

## 機能同等性matrix

状態: PASS=該当経路を確認、FAIL=自動回帰が失敗、REUSED=runtime不変の既存証跡を再利用、NOT_RUN=未実施。

下表は#935本文の機能カテゴリを照合したもの。#935が参照する#909の周辺機能一覧は本受入では個別取得しておらず、この表をその全項目の独立監査とは扱わない。

| #935の領域 | 証跡 | 状態 |
|---|---|---|
| V1既定、CLI `--ui-version v1/v2`、保存値/不正値fallback、CLI優先、restart argv、internal dispatch | Windows wrapper entry/version/runtime対象36件PASS。実EXE worker fixtureもcompleted | PASS |
| V1/V2独立import、保存切替、再起動、V1復帰 | 実EXE V1→V2→V1。旧PID終了後同EXE子PID起動、画面/UIA状態確認。QSettingsは初期状態へ復元 | PASS |
| Thread/history/Composer、header、copy | C3ユーザー目視承認と既存証跡を継承。全suite内のC3関連3件はFAIL、各nodeid単体再試験はPASS。実EXEはV2画面を表示し実ユーザーThreadは開かず | PASS（目視）/ suite FAIL |
| Workflow保存結果不明時のRetry/Discard | 今回の2行修正でV2 revision detailsを展開。関連2テストPASS | PASS |
| Workflow graph/compact layout/metadata | 全suiteで3件FAIL、単体で各1件PASS。live定義一覧は403で未取得 | FAIL（suite） |
| Workflow revisions/ETag/schema/graph/YAML/saved-ad-hoc run/events/results | Windows全suiteの既存回帰群を実行、総計5,641件PASS。D3 strict saved-run 1件FAIL | PARTIAL（suite FAIL） |
| EXE隔離Workflow/internal worker dispatch | 検証fixtureを実行、exit 0、run completed、lifecycle bootstrap/dbos_ready/workflow_started/result_persisted、結果をfixtureと照合 | PASS |
| Runtime ownership/stop confirmation/two listener release/tunnel/restart/old generation | DのB3証跡を再利用。f559ac4以降Runtime/Workflow service/workerに差分なし | REUSED |
| Diagnostics/Usage/Codex update/Tray/通知設定 | UI7-A/B/CとUI0-6既存証跡を継承。実アカウント、update check、通知音はEで再生・実行せず。通知音は既存Windows OS契約 | REUSED / NOT_RUN |
| Bridge target/status/threads | local target available。read-only `/ui-api/status` 200、native turn `in_progress`。本文・秘密は記録せず | PASS（read-only） |
| 新規実Codex turn | UI7-Eのactive turnがin_progressで競合するため開始せず | NOT_RUN |
| live saved Workflow run | `workflow-definitions-summary` はcontrol tokenなしで403。token取得なし。隔離fixture runはPASS | NOT_RUN（live）/ PASS（fixture） |

## Windows包装・環境

- Windows 11 Pro 10.0.22631、Python 3.14.10、uv 0.13.7、PySide6/Qt 6.11.2、PyInstaller 6.22.3。
- source SHA `c131327a4d8380b5dd4010410f078f73271f129e`。`scripts/build_windows.ps1`の既定出力削除を避け、同じspec・extras・PyInstaller optionsを専用Tempのdist/work pathへ適用。配布方式は維持し、正式releaseではない。

| artifact | path | bytes | SHA256 |
|---|---|---:|---|
| EXE | `C:\Users\weito\AppData\Local\Temp\CodexBridge-UI7-E-c131327-dda41bc636754d00b3e352a2aba78049\dist\CodexBridge\CodexBridge.exe` | 18,107,817 | `6667997023DB8E53032A740C0B35B015578325616B2A4F57047EAE3739073C55` |
| ZIP | `C:\Users\weito\AppData\Local\Temp\CodexBridge-UI7-E-c131327-dda41bc636754d00b3e352a2aba78049\CodexBridge-windows.zip` | 81,272,454 | `BECA4D94236562D83C3304161C6D2F173BC33C243FB2E6B842C3AEF1E4DE6607` |

ZIP 1,030 entriesでV1/V2 entry/window、V2 appearance/bindings、Workflow schema/manager/service/worker/internal runtime/DBOS、JA locale、qtbase_ja、icon、setup HTMLを確認。optional-module warningはあったがbuild成功。EXE worker fixtureはimport errorなしでexit 0。

## 実EXE GUI・QSettings復元

- DPI 96（100%）。Win32/UIAでprocess・windowを観測し、ネイティブメニュー操作と画面取得を実施。
- V1初回 PID 25880、window `CodexBridge Console`。V1→V2で旧PID終了、子PID 30080起動、saved value v2。V2 Thread/Workflow画面とExecution detailsを確認。
- V2→V1で旧PID終了、子PID 26044起動。UIAでActivityPane / Recent activities / Read-only command output / Threads、saved value v1を確認。
- Screenshot: 初回V1 `%TEMP%\CodexBridge-UI7-E-GUI-c131327-20261215-v1-initial.png`, SHA256 `2F0CF1E86CD7A88B79EE8CC36BDB07B45AD4BE81F845F19CA989F0679E4088F3`。V2 `%TEMP%\CodexBridge-UI7-E-GUI-c131327-20261215-v2.png`, SHA256 `B423D3A7402AE635E2FB7ED93FFA9B3ABA3F5634460C2D93F13EEDC5DA44BF18`。
- 初期QSettings export `%TEMP%\CodexBridge-UI7-E-QSettings-20261215.reg`: 2,020 bytes、SHA256 `140AD5D59C929F2CEA2DEB7880B94C8DD62C5F7F96384400B7E9AA399C403D32`。試験後exportも同一サイズ・同一SHA256。今回作成したui_version/V2 geometry/navigation値だけを除去し、初期subtreeと完全一致。元ui_versionは未設定。
- 通常closeはtrayへhideする契約を確認後、File→Exitで終了。対象EXEのWaitForExitは25秒以内にtrue。強制終了なし。ExitCodeは取得できず、0とは記録しない。試験EXEは終了し、既存source Console/Bridgeは停止・再起動していない。

## 自動検証

全pytest: `scripts/test_windows.ps1 -PytestArgs @('-q')`。source `c131327a4d8380b5dd4010410f078f73271f129e`、3,112.70秒（51分52.70秒）、**4 failed / 5,641 passed / 28 skipped**、exit 1。log `%TEMP%\CodexBridge-UI7-E-final-c131327-pytest-20261215.log`、retained basetemp `%TEMP%\cb-fe36a4ae`。

| nodeid | 全suite結果 | 個別隔離wrapper再試験 |
|---|---|---|
| `tests/test_console_v2_main_window.py::test_v2_workflow_graph_uses_shared_schema2_projection_and_visibility_lifecycle` | coverage labelがelideされ期待prefixと不一致 | 1 passed / 2.96s |
| `tests/test_console_v2_main_window.py::test_v2_workflow_graph_layout_prioritizes_viewport_and_keeps_inspector_reachable[size2-en]` | 420×540 ENのlabelがelideされ期待値と不一致 | 1 passed / 2.17s |
| `tests/test_console_v2_ui7c3_layout.py::test_v2_user_message_right_aligns_header_body_copy_and_metadata` | metadata幅436pxに対しtext幅444px（8px超過） | 1 passed / 1.57s |
| `tests/test_workflow_d3_i1_judgment_recipes.py::test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos` | `needs_reconciliation`、期待値`succeeded`と不一致 | FAIL / 11.96s |

D3単体のstackは `src/codex_bridge/workflows/service.py:2936` の既存 `_assert_strict_admission_capacity`。worker status再読込時のgeneration比較不一致により `WorkflowConcurrencyConflict: workflow admission state changed`。Workflow service/testはf559ac4以降変更なし。変化したgeneration fieldや根本原因は未特定。前回の隔離PASSを合格根拠に使わずFAILを維持し、D3範囲外のWorkflow改修は行っていない。

静的検査:

- Ruff check src/tests/scripts: PASS
- Ruff format --check src/tests/scripts: PASS、558 files already formatted
- mypy src: PASS、251 source files
- compileall src/tests/scripts: PASS
- JA locale JSON: PASS、1,426 keys
- git diff --check: PASS
- module size checker: exit 1、既存55 violations、既知3 notices。閾値変更・負債一括修正なし。

## B3証跡再利用

f559ac4以降Runtime/Workflow service/worker source差分がないため、UI7-Dのisolated Windows B3を `REUSED`（再実行なし）。D結果は1 passed / exit 0、restart 13.729s、stop confirmation 1.115s、旧新Bridge正常終了、shutdown HTTP 202/202、listener release、terminate request 0、cleanup complete。

log `%TEMP%\CodexBridge-UI7-D-f559ac4a-f80f9b875e854913be6cdb0b8b831790\b3-isolated-acceptance.log`, SHA256 `0692227ECE007893C40842DBD26CCBD9094B1B9792095663D6AAAC36CC9739B0`。

## Bridge read-only / dogfood

- local target available。確認時listener PID 12100、loopback 18000/18001。`/ui-api/status` HTTP 200。port 18000 `/healthz` は404でhealth endpoint疎通PASSとは扱わない。
- native Codex thread/statusをread-only取得しactive turnを確認。UI7-E turn自体がin_progressのため、実Codex新規応答は競合回避でNOT_RUN。
- Workflow definition summaryはcontrol tokenなしで403。token取得/認証/definition mutationなし。live saved Workflow runはNOT_RUN。
- 隔離EXE worker fixtureはcompleted、結果はfixtureと一致。実アカウント・実認証・実npm update・通知音・実ユーザー履歴への書込みなし。

## 継承したUI0-7・性能証跡

- UI0-6: 既存branch/PR #253の履歴と回帰suiteを継承。Eでは個々の過去手動確認をやり直さず、最終HEADの全pytest集計に含まれる自動回帰として確認。
- UI7-A: TaskHub #719 report #1513/review #1514。V1 1,340行、V2 1,493行、Console regression 1,765 PASS/1 skip、V2 MainWindow 199 PASS。
- UI7-B: TaskHub #773 report #1518/#1519/review #1520。720 offscreen layout cases（3 DPI scale、JA/EN、theme、画面サイズ）、最終関連suite 451 PASS。
- UI7-C/C3: TaskHub #774 report #1523/#1538/review #1539、user acceptance #1540。FakeClient/offscreen、5回中央値、timers停止、OS compositorなし:

| 指標 | V1 | V2 |
|---|---:|---:|
| view construction | 104.96 ms | 79.82 ms |
| first display + grab | 25.46 ms | 38.05 ms |
| 3 history entries | 19.29 ms | 22.17 ms |
| thread selection roundtrip | 2.42 ms | 12.79 ms |
| 200-entry history | 844.42 ms | 838.41 ms |
| 300-thread refresh | 43.11 ms | 34.47 ms |
| shared 50-node graph widget | 19.53 ms | 31.25 ms |
| local update wall / CPU | 272.22 / 171.88 ms | 282.99 / 140.62 ms |
| update中RSS増分中央値 | 3.19 MB | 3.41 MB |

固定性能閾値なし。offscreen値と実GUI体感は別。

## 既知限界・別scope

- #641原画像は直接取得できず、#1521観察仕様とユーザー目視承認を使用。全DPI/theme組合せ・全状態は総当たりしていない。新規gateにはしない。
- 全pytestはFAIL。C3の3件は全suiteでのみ失敗し個別再試験では再現しないが、suite結果はFAILのまま。
- D3 strict saved-runは全suiteと今回の個別再試験でFAIL。generation mismatchの根本fieldは未特定。後続D3 issue範囲で調査する。
- 実Codex新規応答とlive saved Workflow runはNOT_RUN（active Codex turnとの競合、Workflow read endpoint 403）。隔離EXE fixture runはPASS。
- Banked Reset #172、UI8既定化、PR merge、force push、tag/release、本番反映は対象外。
- PR #253 Windows CI run #71（head `b338e14`）の `windows-checks` はsuccess。最終文書commit後の最新CI結果はTaskHub #776最終報告に記録する。

## 変更・配布

UI7-E source修正commit `c131327a4d8380b5dd4010410f078f73271f129e` は2行のみ。受入文書追加後に対象ファイルだけ通常pushする。最終delivery SHAとremote/PR/CI確認はTaskHub #776の最終報告に記録する。

作業前からの未追跡5資産、既存dist/build/ZIP、source Console、Bridge、実行中Codex turnは変更・削除・停止していない。
