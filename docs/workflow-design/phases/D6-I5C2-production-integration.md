# D6-I5-C2 製品実行経路統合

**状態:** DRAFT。D6の保存/API・admission・worker・status接続を実装し、隔離Windows workerでpure/variable経路を検証する。実運用DB migration、Bridge設定変更、実Agent実行、I6受入は含まない。

## 接続した範囲

- `workflow.strict_child_workflows_enabled` をdefault `false` で追加した。D6 saved definition/runには `strict_runtime_enabled` とこのflagの両方が必要。Agentを含むgraphには従来の `strict_agent_enabled`、pinned root authority、許可workspace、port、max jobs sentinel `1` も必要。request bodyから実行権限を得ない。
- 既存のsaved-definition APIをD6専用repository経路へ接続した。D6 exact revisionのcreate/update/get/listを扱い、legacy・inline・default validatorはD6 callを引き続き拒否する。参照先は保存済みの明示revisionへ固定する。
- requests schema v1/v2とmanifest format v2/v3をreaderで識別する。v3はschema v2のglobal reservation、graph digest、manifest、pinned snapshot、Agent authority artifactを照合してからD6 coordinatorへ渡す。v2 runは既存v2の検証経路を使い、format/schema不一致と未知versionは拒否する。
- schema v1からv2へのmigrationは明示CLI `scripts/migrate_workflow_requests_v2.py` を追加した。起動時migrationはない。v0 databaseは先に従来の明示v0→v1 migrationを行う。
- 既存saved-run start/API、start lock、request replay/conflict、active capacity、workspace overlapを利用する。rootだけがmanager-owned worker/admission slotを持ち、childrenは同じrun-local DBOS database上のnative child workflowとして実行する。worker entryもD6 flag・reservation・trusted Agent設定を独立検証する。
- D6 root/childのstatus、result、list/getはtree projectionで確認する。root DBOS result、child membership/start/join、receipt、Agent evidence、root worker/terminalを成功条件に含める。root terminalが公開済みでworker-entryの`running`公開だけが遅れている場合は、同一runのmanager-owned live workerを確認してresultなしの`running`を返し、完了を早取りしない。
- shutdown ownership scanはD6 root/child Agent ledgerを別経路でinventoryする。D6 runに旧`codex_jobs.sqlite`がないことをCodex-job ownership欠落と誤認しない。Agent不確実性を隠さず、確認できたowned turnだけを保持する。

## 明示migrationと運用手順

本工程では一時stateだけを使い、実運用DBを移行していない。運用適用時は、対象state rootのBridgeとWorkflow workerを停止した状態で、既存backupを上書きしない新しいbackup pathを指定する。schema v0なら既存のv0→v1手順を先に完了し、その後に次を実行する。

```powershell
uv run python scripts/migrate_workflow_requests_v2.py `
  --state-root <明示したstate root> `
  --backup-path <新規backup path> `
  --workers-stopped
```

CLIはschema v1以外を拒否し、`migrate_v1_to_v2`のbackup/transaction/rollback検証を使用する。停止確認flagがない場合はargparseで拒否する。migration後はschema v2とbackupの存在を確認し、Bridge起動時の自動migrationには依存しない。v2には旧request行の意味を保ったままv3 reservationを追加できる。v1を使う旧runtimeはv2を扱えないため、migrationと新runtime起動の間に旧runtimeを再起動しない。

**Rollback:** 新runtimeを起動する前なら、停止状態で検証済みbackupから復元できる。v3 reservation/runを作成した後にschema v1 backupへ戻す手順はサポートしない。request、run directory、DBOS、child ledgerを個別に削除・編集せず、証拠を保持して対応する。

## 隔離検証の確認済み範囲

`tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result` は実HTTP router/ASGI API、保存repository、requests v2、Windows worker subprocess、DBOS native root/child、公開GET/list/result/replayまで通す。rootは2入力要素を通常forで処理し、2つのcall pointerから合計4 child invocationを実行する。確認値は`{"accepted": true, "seen": 2}`、DBOS status rowはroot+childの5件すべて`SUCCESS`、child receiptは4件。同じclient request IDの再送は同じrun IDを返し、run directoryを増やさない。disabled manager/serviceではD6 definitionを拒否し、saved startは予約行・run directoryを作らず503となる。

別の隔離テストでroot admissionの同一workspace競合、active capacity上限、manager/worker flagの不一致を確認する。migration CLIは停止確認なしの拒否と、一時v1 databaseのbackup付きv2 migrationを確認する。C2修正中に検出した次の隙間も回帰テストで確認した。

- tree/resultが成功済みでもworker-entryのterminal publicationが遅れている間はlive manager workerの下で`running`を返す。
- 未開始のD6 reservationをmanager shutdown inventoryで処理し、存在しないlegacy Codex-job databaseのためにownershipを不完全扱いしない。
- 旧run-format reader testはformat 3を未知扱いする期待をformat 4へ更新し、D6 v3を許可しながら未知version拒否を保つ。

詳細な全pytest timing・遅いnode・測定上の制約は [D6-I5-C2 test performance baseline](D6-I5C2-test-performance-baseline.md) に記録する。計測JSONL、JUnit、stdout/stderrはrepo外の専用Temp directoryに置き、commitしない。

## 最終検証記録

- `tests/test_workflow_d1_i5b2_reader_gate.py` とC2 integrationのfocused runは32/32 passed。shutdown ownership回帰を含む同じ対象の再確認も32/32 passed。C2/D6失敗nodeを含むshort-basetemp rerunでは22件中18 passed、選択されたC2/D6 nodeは通過した。
- Ruff check/format、mypy、compileall、module-sizeはexit 0。実行時間と対象差分識別子は性能ベースラインへ記録した。
- 通常選択の全体pytestは4,870件を実行し、4,801 passed / 42 failed / 27 skipped、exit 1。専用basetempが長く、27件で`WinError 206`、2件で`WinError 3`を記録した。短いbasetempでの再実行は選択対象のみであり、全体pytestを成功扱いしない。
- short-basetemp rerunの残る4失敗はConsoleのhealth-poll期待key 1件とprofile-readiness timeout assertion 3件で、C2変更対象のConsole実装ではない。Console readiness単独でも3件が再現した。Phase C5のpath failure nodeは再実行していない。いずれも原因範囲と残件はベースライン資料に記録した。
- 全体pytestの収集時間はplugin hook順により未取得。phase合計はsetup 64.348s / call 1,729.494s / teardown 66.310s、driver wallは1,900.718s。長時間node上位はDBOS/隔離worker/recovery fixtureに集中し、今回の計測は関数単位CPU/I/O profileではない。

## 未実施とI6引継ぎ

- 実運用requests.sqlite migration、`strict_child_workflows_enabled`の実設定、Bridge再起動、実Agent/real Codex dispatch、I6 saved recipe、production stateの変更は未実施。
- I6ではレビュー済みcommitを含むcheckoutをConsole管理起動し、明示backup後にoperatorがmigrationとdefault-off flagを設定する。pure child saved recipeを新規一件で実行し、APIのstart→DBOS root/child→terminal→GET/list/result/replayを独立確認する。Agent-bearing recipeは`strict_agent_enabled`と許可root/portも確認してから単一実行する。start timeout/409時にrequest IDを変えて再送せず、同じreservationをread-only追跡する。#221のstartup pendingは別の状態判定として記録する。
- D6 formal designはDRAFTのまま。I6実機の正常系一回は今回の隔離縦断と別に受入記録を作る。
