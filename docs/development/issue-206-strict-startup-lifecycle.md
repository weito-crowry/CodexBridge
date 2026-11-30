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

## 2026-11-30 実容量診断とallowed_roots比較修正

PR #218適用後のD4-I2第三試行はHTTP 409 `workflow_capacity_reached`。client request `da011f6f-f913-4347-993e-af9ad8c04ed8`の予約rowはなく、workflow/run IDは割り当てられていない。

read-only確認時点でactive-state rowは7件あり、D4旧2runがそれぞれ`needs_reconciliation` / `strict_execution_uncertain`として2枠を占有していた。両方ともentry `failed` / `OwsError` / exit 1、同一launchのspawn成功とexit失敗のBridge lifecycle証拠があり、DBOS、identity/start、worker lifecycle、variable mutation、Agent invocation、owned handleは確認されなかった。workspace overlapはない。残る5件はrowが`running`でもprojectionが`succeeded`で容量外。D1孤立run `run-9bcfc40fcba54e89bb4591c4430137da`はrequest rowがなく容量外で、実行状態は不明。

両D4 runで`_verified_prestart_failure`を最初に拒否したのは、worker configの`allowed_roots`全体が現在の一覧と一致しない条件だった。保存7件に対して現在8件で、正規化後の差は現在側の追加1件、削除0件。保存・現行の両root policyともmanifest workspaceを許可していた。OwsError自体のlive根本原因は未確定。

この比較を、保存root一覧の妥当性検証と、保存・現行の`AllowedPathPolicy`双方でmanifest workspaceが許可され同じcanonical pathになる確認へ置き換えた。保存configのworkspace完全一致、現在の認可、launch/exit、DBOS、identity、ledger、mutation等の既存条件とread-only projectionは維持する。request DB rowは書き換えない。

隔離検証では旧実装の7→8 root追加ケースが`needs_reconciliation`となるREDを確認した。修正後のservice-gate proof matrixは21 passed、追加の非directory root拒否は1 passed。root追加・順番変更・workspaceを許可したroot構成変更で`failed_to_start`へ投影し、不正root、workspace不一致、current policyによる不許可、DBOS sidecar、Agent invocation、exit証拠不一致/欠損ではreconciliationを維持した。Agent prestart失敗2件のcapacity解放/row不変テスト、Agent invocationありの拒否テスト、exit証拠欠損テストは各1 passed。Ruff check/format、service.py mypy、対象3ファイルcompileall、`git diff --check`もpass。全suiteは実行していない。

旧2実機runの修正後projectionと枠解放は未確認。今回の修正を稼働Bridgeへ適用しておらず、再起動・GET・run変更も行っていない。read-only SQLite照会後の`requests.sqlite-shm`は`2026-11-30 01:14:44 UTC`のmtimeを観測したが、読取前の記録がないため更新との因果は不明。復元はしていない。

## 2026-11-30 D4-I2実機完走後のreview証跡

PR #218後の新規実機試行で起動・capacity経路を通過し、workflow `28e25d39-859f-41b3-bbb6-518e369bc8ff` / run `run-ae7df71f82c64d2287ae1390d6c21487`は`succeeded`となった。definition `c26cc04d-a943-41d6-8614-93ca85e620f6` revision 1、client request `a3f9b944-42b3-4e5f-9857-87f42f9289a2`。修正・検証Agentは成功したが、初回review verdictは`UNKNOWN`、Combinedも`UNKNOWN`で、全13 checks中11 PASSに留まり、受入FAILを維持する。

review thread `01a22a5f-a8da-7900-9f69-262c2f59f770`は、read-only diffを確認できていない理由でUNKNOWNを返し、activityにcommand実行はなかった。同じthreadの明示的補足turn `01a22a62-942f-7c20-bba8-42c7ab41761d`では、指定workspaceで`git diff -- src/bounds.py tests/test_bounds.py`を実行したactivity（開始・出力・exit 0）を確認し、`src/bounds.py`の`<`→`<=`一行変更とtest変更なしからreview `OK`を得た。この独立reviewは元Workflow/ledger/resultを変更せず、元runのCombined verdictやFAILを上書きしない。詳細は[D4-I1 recipe証跡](../workflow-design/phases/d4-i1-single-repair-recipe/README.md)を参照。

原因はreview promptの「このread-only commandだけを使ってよい」という表現が実行義務を明確にしていなかったこと。recipeのreview promptに、判断前に指定diffを必ず実行・確認すること、実行失敗時は試行commandと安全な理由を示してUNKNOWNにすることを明記し、契約テストを追加した。JSON/schema・UNKNOWN伝播・read-only制約・model/timeout・Runtimeは変更していない。次のoperator試行はpull後に新しいfixture/definition/runで行う予定であり、今回は実機再試行なし。起動・capacity問題の突破は確認したが、以前のOwsErrorとの原因同一性は未確定。Issue #206は引き続きopen。

## 2026-11-30 D4-I2 operational acceptance closeout

PR #220後のdev `159647ac4910decb4202072b60fea6fb3901280f`で、operatorは新しいfixture・definition・runを使ったD4-I2第五実機試行を完了した。definition `60eab9d9-d8bd-43c8-bc28-41403f3c1d54` revision 1、workflow `581a1ac5-3ce7-4123-ad9f-b8533751e6ff`、run `run-0c8d3eb7236a48ee8066a045648dae0b`。operator報告は全13 checks PASS、独立post unittest 3/3 PASS。runtimeは90293c08相当で、今回のcloseoutは文書だけである。

元のresult inspectionは`needs_reconciliation/strict_execution_uncertain`でSTOPPEDだった。後の限定read-only確認では同じrunが`succeeded`、DBOS `SUCCESS`、strict terminal `succeeded`、entry `completed` / exit 0、Bridge worker exit 0と投影された。operatorは同一runのGETで受入を再開し、追加POSTなしで13/13 PASSを報告した。STOPPED記録は元の証跡として保持し、成功結果で置き換えない。

worker terminal書込03:17:59.388 UTCとentry `completed`03:18:00.141 UTCの間は約0.753秒であり、この間のresult inspectionなら一時的な`strict_execution_uncertain`投影を説明し得る。起動初期化中のDBOS status未確定も候補だが、STOPPED GETの時刻・応答本文がないため直接原因は未確定。旧`OwsError`との根本原因同一性も未確定である。SHM timestamp変化はread-only SQLite調査後に観測されたが、読取りとの因果は不明で、復元していない。

受入checkの全項目、fixture diff/hash、Agent thread/turn、review commandの直接activity確認とoperator報告の区分、旧STOPPED・supplemental review履歴、残件は[D4-I3 acceptance evidence](../workflow-design/phases/D4-I3-acceptance-evidence.md)に記録する。#221はfollow-up、D4 rewind incompleteと中断したisolated fake-provider DBOS testは未解決のまま維持する。Issue #206の原因調査を完了扱いにはしない。
