# D3-I3 統合受入・closeout

- **判定:** isolated recipe composition scopeを留保付きで受入。
- **formal design:** DRAFTを維持。
- **実機D3合成 / production rollout:** NOT_RUN。実機合成はD4で扱う。
- **基準:** `e8976c592670eff044891830bba5adf7c441ff37`（PR #211 merge後の`dev`）。
- **範囲:** D3-I3のみ。I1/I2実装変更、製品runtime変更、全pytest suite、#206再調査、D4設計・実装は含まない。

## 受入判断

非IssueのMachine / Agent / Combined / review recipeが、既存D1/D2のcontract、strict OWS、typed variable、Agent ledger、DBOS checkpointを合成するisolated composition scopeを受け入れる。根拠はpure recipe tests、I2のisolated Agent/review DBOS replay、I1の過去の5代表run成功証跡です。

この範囲の留保として、I3でI1/I2 test fileを逐次一括実行した際、81 passed / 1 failed / 0 skippedでした。失敗はI1のsaved recipe isolated DBOS testがWorkflow startup時に`WorkflowReconciliationRequired`を送出したものです。今回の試行はFAILのまま記録し、過去に成功した5 runの証跡もそのまま残します。例外より先のroot causeは特定できていません。現在の失敗を過去のI2 regressionと同じ原因と判断したり、単独実行のPASSを解消扱いしたりしません。

受入は上記のisolated composition evidenceに限ります。全matrixの再実行、実機D3合成、実Agent、実DB、実config、稼働Bridge、全pytest suite、production rolloutの受入を意味しません。

## §11 acceptance matrix

| 領域 | 検証層 | 結果 | 実測と境界 |
| --- | --- | --- | --- |
| Machine positive/negative | pure recipe | PASS | boolean true→OK、false→NGをpure expression fixtureで確認。I1の純粋testは過去66件PASS、今回の逐次一括実行でも当該pure testsはPASS。 |
| Machine unknown | pure recipe | PASS | missing、明示null、不正型、必須データ不足をUNKNOWNにする。 |
| jq出力境界 | pure recipe | PASS | zero / one / multiple、null / array、局所predicate errorを区別。局所errorのみUNKNOWNへ写像し、定義validation errorとruntime boundaryを保持。 |
| Agent positive/negative | pure mapping / schema | PASS | schema-valid `SUCCEEDED` dataのOK / NG / UNKNOWNを参照値として扱う。 |
| Agent unknown | pure mapping / schema | PASS | 非SUCCEEDED status、invalid/missing data、enum/key違反と`output_invalid`をUNKNOWNへ写像し、元status / error codeを保持。 |
| Combined参照集約 | pure recipe | PASS | OK / NG / UNKNOWNの全9組合せ、malformed input、NG優先を確認。 |
| Workflow独自集約 | pure recipe | PASS | UNKNOWN優先のWorkflow固有式を保存fixtureで確認。固定runtime規則には依存しない。 |
| Review保存とbinding | isolated DBOS | PASS | Machine / Agent / Combined / reviewを別変数としてreadbackし、review bindingへcanonical JSON値を渡す。raw prompt / answerは通常outputに含めない。 |
| DBOS replay | isolated DBOS | PASS | 同一workflow IDで既存poll checkpointからrewind。dispatch 4 / observe 4は2 run合計で増えず、receipt/resultとoutputは一致。replay runはpure-task 6件、mutation apply 5件が各1回。5 execution keyに重複なし。 |
| I1 saved recipe isolated DBOS run | isolated DBOS | FAIL（I3再実行） | 過去は5代表run PASS。今回のI3実行では同じ統合testが230.86秒でFAILし、`WorkflowReconciliationRequired: workflow start needs reconciliation`を観測。成功出力まで到達せず、root causeは未確認。 |
| I1/I2関連互換回帰 | pytest | FAIL（I2の既存記録） | I1関連回帰は266 PASS / 2 SKIP（Windows symlink権限）。I2の14対象test fileは459 PASS / 2 SKIP / 1 FAIL（`test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers`のstartup `WorkflowReconciliationRequired`）。単独再実行は83.93秒PASSだが、並行負荷との因果は不明で、解消とは扱わない。 |
| D2-I6-A inherited full suite | historical full-suite result | FAIL（継承） | 4,280 PASS / 24 SKIP / 1 FAIL。`test_acceptance_assets_validate_register_and_run_through_real_worker_process`で`needs_reconciliation` / `worker_state=failed` / `strict_execution_uncertain` / worker exit 1 (`worker_exit_nonzero`)、DBOS status `ERROR`、operation_outputs 0、Agent invocation 0。原因未確定。[既存D2証跡](D2-I6B-live-acceptance-evidence.md)と[詳細記録](D2-I6A-integration-evidence.md)を参照。 |
| 実機D3合成 / production | live | NOT_RUN | D4縦断実証で確認する。 |
| OS process kill/recover、全pytest suite、I1/I2全体の全組合せ | 未実施の拡張検証 | NOT_RUN | このcloseoutで追加実行していない。 |

既存I1/I2のpure recipe matrix項目はPASSですが、isolated DBOSの今回I1再実行、I2関連回帰、継承したD2-I6-A full suiteは上記FAILとして保持します。`SKIP`はPASS数へ加算していません。I1の以前の代表run成功とI3での失敗は、異なる実行証跡として扱います。

## 実行記録

### 今回の一括実行

- **環境:** Windows native / `uv`。pytestは一つのプロセスで、xdistなし・逐次実行。
- **コマンド:** `uv run --no-sync pytest -q --durations=10 tests/test_workflow_d3_i1_judgment_recipes.py tests/test_workflow_d3_i2_agent_review.py`
- **結果:** 81 passed、1 failed、0 skipped。pytest計547.85秒（9分7.85秒）、PowerShell stopwatch計549.95秒。
- **I1 isolated DBOS test:** `test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos`が230.86秒でFAIL。`WorkflowService`のstartup pathが`WorkflowReconciliationRequired: workflow start needs reconciliation`を送出。試行中にrecipeの成功outputへ到達せず、原因は未確定。
- **I2 isolated DBOS/replay test:** `test_saved_i2_recipe_runs_fake_agent_and_review_in_isolated_dbos_with_replay`は261.06秒でPASS。
- **分類:** I1 test file内の残り66件とI2 test fileの15件はPASS。テストsuiteを再実行していない。
- **実行していない:** 全pytest suite、D2-I6-A full suite、I2の14-file回帰suite、I1の266-test回帰suite、実機/実Codex/稼働Bridge/実DB/config、OS kill/recover、#206再調査。

### 既存I1/I2の証跡（今回の一括実行とは別）

- I1 pure tests 66 PASS、I1 saved DBOS integration 1 PASS。integrationはMachine / Combinedの5代表runを確認。
- I1関連D1/D2回帰は266 PASS / 2 SKIP、410.02秒。SKIP理由はWindowsの`SeCreateSymbolicLinkPrivilege`不足。
- I2 pure tests 14 PASS、I2 saved DBOS/replay integration 1 PASS。別のI1 pure tests 18 PASS / 49 deselected。
- I2の2 runは成功Agent/reviewとAgent `FAILED/output_invalid`。schema-valid成功結果だけを採用し、invalid outputはUNKNOWNとしてstatus/error codeを保持。
- 同一workflow IDをD2 poll checkpointから`DBOS.rewind_workflow`。Agent dispatch/observeは再発生せず、純粋task 6件、mutation apply 5件は各1回。5 mutation execution keyは重複なし。2 run合計dispatch 4 / observe 4。
- I2関連14-file回帰は459 PASS / 2 SKIP / 1 FAIL。失敗した既存D1-I7C2 startup testは単独83.93秒PASS。初回failureとの因果関係は不明。
- D2-I6-A full suiteの未解決FAILも継承。4,280 PASS / 24 SKIP / 1 FAIL。失敗testは`test_acceptance_assets_validate_register_and_run_through_real_worker_process`で、`needs_reconciliation`、`worker_state=failed`、`strict_execution_uncertain`、worker exit 1 (`worker_exit_nonzero`)、DBOS `ERROR`、operation_outputs 0、Agent invocation 0を観測。原因未確定。直後のfocused正常系2回PASSはfull-suite failureを解消しない。既存D2記録の通りIssue #206はopenで、実機2 runでは同じ失敗を観測しなかったが、解消とは扱わない。
- Issue #206には関連観測が既存追記済み。本closeoutでは再調査しておらず、今回のFAILと同一原因とも解消済みとも判断しない。

## D4 handoff

- D4で実機D3合成を縦断シナリオ内で確認する。今回のrecipeとIssueは参照例であり、D4固有の実装仕様や固定Issue schemaとは扱わない。
- Agent judge/reviewを使う場合のpromptでは、`version: 1`の値、`verdict` enum、`findings` array、required keyとその型、JSON-onlyを具体的に指示する。根拠データはWorkflowの明示bindingで渡し、不要なfile / command / network操作を求めない。
- modelとeffortはWorkflowから明示選択できることを確認する。実行失敗・schema不適合・判定不能を業務上のOK/NGと混同せず、status/errorと判定値を区別できることを確認する。
- judge/review schemaと必須keyはWorkflow定義側で持つ。Runtimeに固定role、Agent人数、固定回数、暗黙retryを追加しない。
- Issue loopが必要とするtest execution mechanismの有無はD4で決める。D3-I3では新しい実行機構を設計・実装していない。
- D3で検出したI1 startup FAIL、I2 regression FAIL、継承したD2-I6-A full-suite FAILは未解決の観測として引き継ぐ。#206の再調査結果やroot causeを先取りしない。

## 変更範囲

I3は文書と既存の指定pytest実行に限定しました。製品runtime、D1/D2 recipe、test file、config、実DB、稼働Bridge、実Codex接続は変更・起動・利用していません。
