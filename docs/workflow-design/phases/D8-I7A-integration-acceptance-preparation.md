# D8-I7-A: 統合試験・実機受入準備

- **状態:** I7-Aの統合検証・I7-B手順に加え、後続のI7-B1/B2 operator実機結果とI7-C修正記録を追記。I7-C修正後のBridge再起動・実機再確認は未実施。D8 formal designは **DRAFT**。
- **branch/base:** `codex/workflow-d8-i0-design` / `cd74eaa9274de7734b817cdbdd4b76882220446c`
- **対象:** I0–I6の累積回帰、隔離fixtureの縦断接続、Windows GUI/Bridge実機受入に向けた準備。
- **I7-Aで実施しなかった操作:** 稼働Bridge/Consoleの停止・再起動、production API呼出し、production definition/run/state/config変更、D7既存runと#245対象runの再実行。後続のI7-B1/B2はread-only確認とoperatorによる一回の新規pure runとして別記録に追記した。

## 1. 現環境のread-only確認

Windows nativeの既存`.venv`と現在のcheckoutを使用した。設定の安全な要約ではstrict runtimeとstrict child workflowsが有効、allowed rootは8件で全て存在、LAN accessは無効だった。稼働listenerはMCP `18000`とUI `18001`で観測した。設定値、token、allowed rootのpathはこの文書に記録していない。稼働中processが実際に読み込んだsource SHAは未確認である。

この確認ではproduction HTTP/MCPを呼び出さず、run/definition stateを読み書きしていない。I7-Bでは通常のoperator再起動後に、review済みcheckout SHA、readiness、effective flags、read permissionを再確認する。

## 2. 全体pytest

既存環境に`pytest-xdist`がなかったため、まずwrapperの4 worker指定はpytest option errorでcollection前に終了した（exit 4、0件）。venvの同期・package追加は行わず、`scripts/test_windows.ps1`の既定sequential profileでfull suiteを一度実行した。環境はPython 3.14.10、pytest 9.1.1、`PYTHONPATH=<checkout>\src`、`QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1`、workers 0。wrapperの`--locked --no-sync --no-default-groups --extra dev --extra console --extra workflows`を使用し、basetempは一意な短い`cb-...` directory、JUnitはOS temp配下に保存した。

| 結果 | 件数 / 時間 |
| --- | ---: |
| collected | 5,208 |
| passed / failed / errors / skipped | 5,169 / 12 / 0 / 27 |
| pytest session | 3,926.769秒（約65分27秒） |
| exit | 1 |

27 skipのうち26件はWindows symlink/reparse testが`SeCreateSymbolicLinkPrivilege`を利用できないため、1件はnon-Windows専用caseだった。full JUnitと環境情報は実行時のOS temp `d8-i7a-20261209-96f19af4`に保持した。

### 失敗の分類

full suite後、同じ環境でfailure-only serialを一度実行し12件が再現した。全node IDと分類は次の通り。

**D8/I3-I5接続による7件。** static testは許可されたdefinition PUTを誤検出し、C5 controller fakesは新projection引数を受けず、親dialogではSaved definitions buttonがcompact幅を広げていた。static invariant/fake/layoutを限定修正し、後述focused batchで再確認した。

- `tests/test_console_docs.py::test_console_source_contains_no_mutation_or_process_ownership_operations`
- `tests/test_phase_c5_controller_visible_review.py::test_real_controller_timer_preserves_synthetic_display_at_both_sizes`
- `tests/test_phase_c5_controller_visible_review.py::test_stale_run_and_selection_responses_are_dropped`
- `tests/test_phase_c5_gui_offline_acceptance.py::test_dialog_layout_supports_regular_and_compact_sizes`
- `tests/test_phase_c5_gui_visible_review.py::test_regular_compact_tabs_node_details_and_start_are_offline`
- `tests/test_phase_c5_isolated_visible_review.py::test_real_dialog_switches_a_b_c_with_readonly_dtos_and_disabled_start[compact-expected1]`
- `tests/test_phase_c5_isolated_visible_review.py::test_event_loop_holds_harness_alive_across_gc_and_selection`

**D7記録済みConsole failureの4件。** いずれもD7-I5-Aのfailure node IDと一致したため、I7-Aでは変更していない。

- `tests/test_console_main_window_history.py::test_health_poll_also_refreshes_bridge_status_and_recovers_without_refresh`
- `tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_new_generation_profile`
- `tests/test_console_profile_readiness.py::test_profile_install_succeeds_again_after_generation_advance`
- `tests/test_console_profile_readiness.py::test_stale_profile_job_cannot_replace_profile_after_new_generation_fails`

**Workflow isolated fixtureの1件。** `tests/test_workflow_d3_i1_judgment_recipes.py::test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos`は`WorkflowConcurrencyConflict: workflow admission state changed`で失敗した。D7 full-run failure一覧にもあるnodeだが、今回のserial failure-onlyでも再現した。D8変更を加えず、追加再実行もしない。

D8関連7件を修正した後のfull suiteは再実行していない。最初の修正後focused UI batchではoffscreen環境指定を落としたためWindows Qt platformでsetup/layout failureが出た。その後、要求環境を明示して再実行し全件passした。これはfull suiteのfailure countに混ぜていない。

D7-I5-Aは8-worker `loadfile`で5,052件、5,006 pass・19 fail・27 skip、exit 1。failure-only serialは15 pass・4既知Console failだった。今回との差は156件増え、実行はsequential、`PYTHONPATH`は明示設定であり、同一条件の前後比較ではない。4件の既知Console nodeだけが確実に一致する。今回のD3 fixture failureをparallel-onlyとは断定しない。

## 3. 統合focused検証

### GUI回帰

`scripts/test_windows.ps1`、`QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1`で次を実行し**87 passed**（23.57秒、exit 0）。

```text
tests/test_console_docs.py
tests/test_console_workflows_dialog.py
tests/test_console_workflow_definitions.py
tests/test_phase_c5_controller_visible_review.py
tests/test_phase_c5_gui_offline_acceptance.py
tests/test_phase_c5_gui_visible_review.py
tests/test_phase_c5_isolated_visible_review.py
```

Saved definitions entryを加えた親dialogのcompact/regular geometry、既存New run、controllerのstale response、旧schema fallback、GUI test harnessを確認した。一般UIの実機dogfoodは未実施。

### 保存定義からschema 2 GUIまでの隔離縦断

`tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result`をWindows wrapperで実行し**1 passed**（45.38秒、exit 0）。temp-only state、HTTP API、native DBOS root/child worker、MCP read tool、別processのQt offscreen widgetを使った。real Bridgeではなく隔離test fixtureである。

- 既存pure D6 root/childの構造を使い、local graph rename→validate→immutable revision create/update→run startを接続した。runは更新後のlatestではなくrevision 1を明示pinし、tasks上でもrevision 1のpointerを確認した。
- business resultは`{"accepted":true,"seen":2,"verdicts":["NG","OK"]}`。native DBOS treeはroot 1件とchild 2件、全child receipt verified。schema 2は3 attempts、22 node occurrences、57 accepted journal eventsを返し、coverageはpartial、root static nodesはunknownのままだった。event pageはlimit 7で順次取得した。
- HTTP/MCPのschema 2 tasksと最初のevents pageはpayload一致。Qtはnative async fixtureとは別processで同じwire JSONをnormalizer/widgetに渡し、3 attempts/22 occurrences/7表示eventを描画した。
- tasks v1、省略時schema1、tasks/events v2、snapshot安定性、revision pin、event cursorを検証。tasks/events projection前後で隔離state root内の各file SHA-256が不変だった。再起動・recovery確認もtemp fixture内のみ。
- raw contract値、Agent/Git、外部remote、production stateは使っていない。Agent/Git実作用を含むD7 recipeや既存D7/#245 runは実行していない。

このfixtureで計測したAPI-to-workerプロジェクションの参考値（同一ローカルASGI fixture内、1回、性能gateではない）。

| 操作 | 件数 / response bytes | 時間 |
| --- | ---: | ---: |
| definition list | 2 definitions / 1,443 B | 74.625 ms |
| pinned revision 1 graph | 11 nodes / 6,576 B | 94.369 ms |
| tasks v1 | 11 static nodes / 4,111 B | 531.654 ms |
| tasks v2 first / repeat | 22 occurrences / 23,630 B each | 518.830 / 576.570 ms |
| events v2 page 1 / page 2 | 7 events / 4,498 / 4,568 B | 511.436 / 538.343 ms |

これらは本番transport・稼働Bridge・過去P5計測との同条件比較ではない。後続I7-BでGUI dogfoodを行い、一覧timeoutと表示不具合を確認した。I7-CでGUI専用summary経路とpaint/list更新を修正したが、修正後の稼働Bridge上でtimer starvation、terminal停止、child negative cache、#242関連GET総数を再確認していない。

### 静的検査

- tracked Python全体の`ruff check`: pass。保護中untracked資産を対象外として`git ls-files`のfile listで実施。
- tracked Python全体の`ruff format --check`: 522 files pass、未変更の既存`src/codex_bridge/workflows/api.py:539`だけformat差分を報告。変更した5 Python filesはRuff check/format check pass。
- `mypy src`: 202 source files、問題なし。
- `python -m compileall -q src scripts tests`: pass。
- `scripts/test_windows.ps1`で`tests/test_python_module_size.py`: 24 passed。
- `scripts/check_python_module_size.py --report`: exit 1、49既存baseline violation findingsと2 review notice。D7/I0で記録済みのrepo-wide module-size baselineに属する。`tests/test_workflow_d6_i5c2_production_integration.py`はHEAD indexでも既に72,124 bytesで同じreview-threshold failureがあり、今回のstaged blobは79,640 bytes（+7,516）。新moduleやproduction sourceの新規size violationはない。size policy/baselineは変更せず、関連fixtureの追加を既存integration testに限定した。
- locale変更なし。最終`git diff --check`と変更Markdownの相対リンク確認はcloseoutで実施する。

## 4. I7-B operator手順（I7-A時点で準備）

I7-Bはoperatorによる通常のConsole/Bridge再起動を一度行う。別プロセスkill、config/venv変更、migrationは不要。実行対象は新しいD8専用定義と専用temp workspaceのみとし、existing D7 recipe/runを再実行しない。

### 準備するrecipeと値

再利用するtracked pure recipe:

- root source: [`root.yaml`](d6-i6-acceptance-recipe/pure/root.yaml)
- root contract: [`root-contract.json`](d6-i6-acceptance-recipe/pure/root-contract.json)
- exact JSON input: [`input.example.json`](d6-i6-acceptance-recipe/pure/input.example.json)（`{"items":["NG","OK"]}`）
- child source: [`child.yaml`](d6-i6-acceptance-recipe/pure/child.yaml)
- child contract: [`child-contract.json`](d6-i6-acceptance-recipe/pure/child-contract.json)

このfixtureの変数はrun-localで、workspace file、Git、Agent、外部remoteを操作しない。root input contractは2要素のstring array、期待business resultは`{"accepted":true,"seen":2,"verdicts":["NG","OK"]}`。childはinputを読み、`OK`だけをacceptedとして返す。

### Operator操作

1. ChatGPTレビュー済みbranch/SHAへ通常のConsole手順で切り替えてBridgeを一度再起動する。既存workerを通常手順で終了させ、readinessが戻るまで待つ。ここでproduction state/configのmigrationや編集はしない。checkout `HEAD`、起動時刻、listener、対象runtimeのSHA確認可否を記録する。PIDだけからloaded source SHAを推定しない。
2. effective configをsecretなしで確認する。strict runtimeとstrict child workflowの両flag、allowed root内の実在workspace、Workflow MCPのread permission、HTTP/UI readinessを確認する。flagまたはpermissionが不足している場合は設定を変更せずI7-Bを中断して不足を報告する。
3. Saved definitions GUIでchild source/contractを開き、`document.name`を`d8-i7b-child-<日付>-01`のように一意化し、validateして新規保存する。返されたdefinition IDとrevision 1を記録する。既存定義をupdateしない。
4. root sourceの`document.name`を別の一意名`d8-i7b-root-<日付>-01`へ変更し、`__CHILD_DEFINITION_ID__`だけを直前のchild IDへ置換する（child revisionは1のまま）。Graph viewで`/do/3/summarize`を`/do/3/summarize_revision_one`へrenameし、validateして新規保存、root revision 1を作る。
5. root latest revisionから`/do/3/summarize_revision_one`を`/do/3/summarize_revision_two`へgraph renameし、validateしてSave revisionする。revision 2を読み直した後、revision 1を明示選択してsourceとgraphがrevision 1の内容に戻ることを確認し、実行前にrevision 1を再選択する。revision 2へ暗黙に更新しない。
6. allowed root内に空の専用workspace `<existing-allowed-root>\D8-I7B\<unique-run-tag>`をoperatorが作成する。Saved revision 1をRunし、profile 1、input `{"items":["NG","OK"]}`、そのworkspaceを指定する。Runを一度だけ送信し、結果不明なら再送せず同一request/runを既存画面/APIで照合する。
7. 期待result、root/child scopesとreceipt、attempt/iteration、event cursor、terminal status、coverage理由をGUIで確認する。state/statusとobservationを別の欄として扱い、coverage partialや未観測nodeを成功に補完しない。eventsは`limit=7`等の小さいpageで読み、`next_after_id`を引き継ぐ。`retry_pending`は次pollまで待ち、`reset_required`の指示だけcursor resetする。
8. definition read parityを確認する。HTTP `GET /ui-api/control/workflow-definitions`とMCP `workflow_definitions_list`、exact revision GETと`workflow_definition_get`、`GET /ui-api/control/workflow-definitions/{definition_id}/graph?revision={revision}`とMCP `workflow_graph_get`を照合する。definition ID/revision/ETag/graph identityだけを比較し、source/contract raw値は証跡にコピーしない。
9. run read parityを確認する。HTTP `GET /ui-api/control/workflows/{workflow_id}/tasks?projection_version=2`とMCP `workflow_run_tasks(projection_version=2)`、HTTP `GET .../task-events?projection_version=2&after_id=0&limit=7`とMCP `workflow_run_events(projection_version=2, after_id=0, limit=7)`を照合する。run list/get/resultも既存`workflow_runs_list`、`workflow_run_get`、`workflow_run_result`とHTTP GETをread-onlyで照合する。次pageでは返却された`next_after_id`をexclusive cursorとして使う。status、schema version、identity、coverage、cursor、同一page payloadを記録し、token/headerは記録しない。
10. #245対象run `run-0fd6c1d10c6341668d1302560ec56aff`（workflow `071ba1af-00a4-4422-87cb-797ef94618dc`）のv1/v2 tasks/eventsをread-onlyで確認する。runが存在しない場合はそのまま記録する。`run_integrity_invalid`が残る場合は#245を受入せず原因調査へ戻す。valid historical runでjournalが存在しないときはAPIのpartial/unavailable reasonをそのまま記録し、履歴をbackfillしない。D7 run `run-f4255e4b35034e0186c57a107594ef37`は必要時のみread-onlyで確認し、再実行しない。
11. saved start GUIは`client_request_id`を画面表示しない。run IDでread-onlyに保存request rowを一意確認できる場合だけ、state rootの`requests.sqlite`をSQLite `mode=ro`・`query_only=ON`で開き、次のSELECT結果からrequest IDを記録する。row値/response payload/secretはdumpしない。

```sql
SELECT client_request_id, workflow_id, run_id, state
FROM workflow_requests
WHERE run_id = ?
LIMIT 2;
```

12. evidenceにはrun/definition/revision/request ID、checkout SHA、loaded SHAが確認できたか、authoritative status、coverage/reason、scope/attempt/node/event counts、取得page/cursor、観測時刻とAPI elapsed timeを記録する。prompt、business input/outputのraw value、token、allowed root/workspaceの絶対pathは公開文書へコピーしない。runは1回を原則とし、曖昧な結果で新IDの再実行をしない。

### 成功基準と判定範囲

- 新規root/child definitionsはGUIからvalidate/create/updateされ、revision 1/2のsourceとcontractが保持される。revision 1でのsaved startが確認でき、Graph local renameを含むrevision 2が実行sourceへ混入しない。
- `{"accepted":true,"seen":2,"verdicts":["NG","OK"]}`をbusiness resultとして確認する。root/childのnative status、receipt、attempt、iteration/eventは別に表示され、完了rootから全node成功を推定しない。
- HTTP/MCPで同じschema 2 tasksと同一events pageが得られる。既存#245 runのhistorical dataはread-onlyで確認され、欠落journalやpartial coverageを捏造・backfillしない。
- この一回の結果だけでD8 formal designを承認しない。I7-B1/B2の現物確認結果と限界は[D8-I7-B証跡](D8-I7B-live-acceptance-evidence.md)に記録した。#245 close可否はChatGPTのレビュー判断に残す。#221/#242/#243は変更しない。

## 5. 残件

- **I7-B1/B2:** operatorの通常再起動後に#245 historical HTTP v1/v2 read-only確認と、新規pure root/child定義のGUI保存・revision 1 runを実施した。MCP parityとloaded source SHA確認はNOT_RUN/未確認。詳細は[D8-I7-B証跡](D8-I7B-live-acceptance-evidence.md)を参照。
- **I7-C:** #242一覧遅延のGUI専用summary経路、definition list name更新、definition graph node contrastを限定修正し、readonly local timingとfocused testsを記録した。修正後の通常Bridge再起動・実機GUI再確認は未実施。
- **I5実測:** timer/terminal/child negative cacheの修正後実機挙動と一覧のpost-restart時間は未確認。
- **全体suite:** 7件のD8関連failureをfocused回帰で直した後のfull suiteは未再実行。D7既知4 Console failureとstrict DBOS admission conflictは残る。
- I2-B2はD8から除外し、pickle checkpoint本文を読まない。#245はread-only evidenceをChatGPTがレビューするまでopen。#242は部分対応でopen。#221/#243とD7の既存証跡は変更しない。D8 formal designはDRAFTを維持する。

## 6. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I6 Workflow MCP parity](D8-I6-mcp-parity.md)
- [D7 pure recipe/evidence](d7-i1-multi-issue-pure-recipe/README.md)
- [D6 pure root/child acceptance recipe](d6-i6-acceptance-recipe/README.md)
- [D8 API-to-worker integration test](../../../tests/test_workflow_d6_i5c2_production_integration.py)
- [Workflow設計README](../README.md)
- [GitHub Issue #245](https://github.com/weito-crowry/CodexBridge/issues/245)
- [D8-I7-B実機受入証跡](D8-I7B-live-acceptance-evidence.md)
- [D8-I7-C一覧性能・GUI修正](D8-I7C-list-performance-and-gui-fixes.md)

## 7. I7-B実施結果とI7-C追記

I7-B1で#245対象のhistorical tasks/eventsをHTTP read-only確認し、version 1/2とも200、`run_integrity_invalid`なし、3 scopes、`partial/workflow_not_confirmed`、journal欠落を確認した。I7-B2ではoperatorが新規pure child/root定義をGUIから保存し、root revision 1を明示選択した一回のrunが成功した。詳細な件数・GUIで観測した問題は[D8-I7-B証跡](D8-I7B-live-acceptance-evidence.md)を参照する。

I7-CでConsole専用unverified summary経路とdefinition/graph表示修正を追加した。修正後codeを稼働Bridgeへ反映していないため、post-fix実機性能・GUI確認は未実施である。性能計測方法、before/after、test結果は[D8-I7-C記録](D8-I7C-list-performance-and-gui-fixes.md)を参照する。MCP permissionsがなかったため実機MCP parityはNOT_RUN、loaded source SHAは未確認。#245はChatGPTレビューまでopen、#242は部分対応でopen、#221/#243とD7証跡は変更しない。
