# Issue #206: strict startup lifecycle

## 変更

PR #216適用後のdev `aedb3d89d86712731dfe5ca30626c781684fe7a3`をbaseに、
`codex/issue206-strict-startup-lifecycle`でstrict saved workflowの起動状態projectionを整える。

- strict reservationを`starting`へ保存した後、service内のrowも`starting`へ同期する。
- strict workerのreadiness観測上限10秒は実行期限として扱わない。start後の最後のinspectionが検証済み`starting`で、managerが同一runのworkerを同じPIDで稼働中と確認した場合、HTTP/MCP startを`starting`で受理する。readiness timeout診断や`needs_reconciliation`遷移は行わず、GETで後続状態を投影する。legacy startのreadiness契約は維持する。
- 起動前終了は、worker-entryの非zero exit、単一のstart config、同一run/workflow/launch/PIDに結びついたBridge lifecycleの`launch_requested → spawn_succeeded → worker_exited(failed)`、および実行開始・副作用証跡がないことを検証してから`failed_to_start`へ投影する。既知の`invalid_config`、`missing_workflows_extra`、`missing_control_token`分類は維持する。
- lifecycle JSONLは既存のversion 1 schema、許可field、2 MiB file / 2 KiB record上限でread-onlyに検証する。欠損、破損、超過、reparse path、launch/PID不一致、追加launch/recover/unknown spawnは成功証明に使わない。
- strict variable verifierのframe/state/mutation件数、既存Agent invocation検証、owned handle検証、strict codex-job ledger検証を再利用する。DBOS本体・sidecar、identity/start/recovery、worker lifecycle/bootstrap、heartbeat/task event、terminal/result等があれば起動前終了と判定しない。
- `failed_to_start`は既存GET/capacity判定のread-only projectionであり、request DBの`needs_reconciliation` rowは書き換えない。新API、flag、schema、無条件capacity除外は加えない。

## 既知の実機run

旧D4-I2のrunは変更・再アクセスせず、occupancyも確認していない。

- workflow `bc84ce28-a7f7-4450-a293-044fed71217a` / run `run-0e070815d73a487abef1f0df6f088f52`
- workflow `925bfbec-9a15-4f84-8b49-067bbb6b347f` / run `run-5d01578559cd499885d63b1fd3362388`

PR merge後にoperatorがBridgeを更新・再起動した後、正規GETと新規fixtureで確認する。旧runは、上記の完全なpositive lifecycle、単一start config、entry非zero exit、DBOS/identity/start/recovery/dispatch/variable mutation/owned handle等がない証拠をすべて満たした場合だけ`failed_to_start`へ投影され、capacity枠が解放される。証跡が欠けるか矛盾する場合は`needs_reconciliation`を保つ。今回、実Bridge/DB/config/旧runへのアクセスや状態変更はしていない。

## 検証

隔離temporary stateでHTTP 202 pending受理、GETの`starting → running → failed`、同一request replayでspawn一回、MCP accepted `starting`、strict Agent 2件の起動前失敗projectionとread-only capacity解放、欠損証跡時のreconciliation維持を確認した。最新の状態ガード追加後も関連回帰17件がpass。

- `test_workflow_strict_startup_lifecycle.py`: 8 passed
- `test_workflow_d1_i5b1_service_gate.py`: 26 passed
- lifecycle reader / wait negative cases / prestart proof matrix: 18 passed, 2 skipped（Windows symlink権限なし）
- D4 preflight / lifecycle-binding診断 / D2 Agent reader関連: 4 passed
- 追加の最新回帰（HTTP、MCP、starting guard、失敗証跡、reader等）: 17 passed
- Ruff check/format、workflow source 3ファイルのmypy、compileall、`git diff --check`: pass

既存の隔離fake-provider DBOS subprocess test 1件は5分超の無出力で中断したため、結果は未確定。全suiteおよび実機D4 recipeは実行していない。

## PR前レビュー修正

- DBOS `PENDING` / `ENQUEUED` / `RUNNING` は、request rowのstateやmanager statusに依存しない従来projectionへ戻した。validなstartup evidenceを伴うworker `running` のprojectionも従来どおりとし、capacity/read-only inspectionからのDBOS認識を維持する。
- managerの同一run live確認は、DBOS statusがなく、rowが`starting`のpre-DBOS pending projectionに限定した。単なるlive managerでは古い`needs_reconciliation` rowをpendingにしない。
- pre-DBOS pendingはentry statusの整合、variable mutationゼロ、Agent invocation/owned handleゼロ、job recordゼロ、DBOS本体/sidecar・terminal/result・task eventなし、およびAgent/job ledger混在なしを確認する。既存verified Agent ledger inspectionを利用する。
- 起動前失敗projectionはmanagerが同一runで稼働中なら拒否する。既存i7c2 isolated runtime testは初回statusに`starting`も許可し、最終`succeeded`確認を維持する。
- 隔離worker/reader/API/MCP関連の今回の結果: focused projection 23 passed、i7c2 readiness failureと実OS worker recovery 2 passed、startup lifecycle 10 passed、service gate 40 passed、service 40 passed、saved API/MCP 20 passed、D1-I5B3 reader gate 66 passed / 1 skipped（Windows symlink作成権限なし）。
- 今回の変更対象Ruff check/format、`service.py`のmypy、compileall、`git diff --check`: pass。
- 前回5分超で中断した隔離fake-provider DBOS testは未確定のまま再試行していない。全suite、実Bridge、旧実機runは今回も未実施。
