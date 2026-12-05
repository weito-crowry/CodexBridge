# D6-I6 operational acceptance evidence

**状態:** 記録したproduction runtime scopeを留保付きで受入。D6 formal designはDRAFTのまま。Agent runのbusiness resultは`accepted=false`であり、recipe修正後のreal Agent rerunまたはlive `accepted=true`を受入根拠に含めない。

## 対象と実行環境

- dev merge SHA: `e58dd1463a4a0ff64bf1e772fa15e26be8370524`（PR #239、Windows CI success後に通常merge）。operatorはrequests DBをverified backup付きでschema v1からv2へ移行し、Console管理Bridgeを起動したと報告しました。今回のcloseoutではmigration、設定変更、Bridge操作、DB書込みを行っていません。
- flagsはI6開始時にstrict runtime、child workflow、Agentが有効とoperator報告。`strict_child_workflows_enabled`の製品defaultはOFFです。
- 運用結果は既存の保存定義・runから読み取りました。新しいworkflow、Agent、request、replay、POST、resume、recoverは実行していません。

## Pure root/child実機受入

| 項目 | 記録 |
| --- | --- |
| request / run / workflow | `87823047e7354481883360ded3e0dd59` / `run-c3a3882ecb0b46cd9f5ba0c687329371` / `d662528f-28b9-4842-be67-d6efc55d74fa` |
| business result | `accepted=true`, `seen=2`, `verdicts=["NG","OK"]` |
| execution evidence | rootと2 childがDBOS SUCCESS、2 receipts、4 native start/join links、worker-entry completed/exit 0、root terminal succeeded、root/child variable history確認済み |
| graph/replay | exact/latest graph GETとdetail/result/listはHTTP 200。同一request replayはHTTP 202で同じrun/workflowを返し、新規run/child/dispatchなし |

Pure runは一度だけ実行し、後続で再実行・再replayしていません。

## Agent root/child実機受入

| 項目 | 記録 |
| --- | --- |
| request / run / workflow | `6bc50f78d81f4b959a9ad8cf5f2407cc` / `run-9816550727334df7b8ff90adddcae5fe` / `23883eda-e224-4bcc-81fa-52fb1e2c9403` |
| execution evidence | 91.3秒でworker completed/exit 0。DBOS root+2 child SUCCESS、2 receipts、4 native links。3 Agent invocationはACCEPTEDとして保存され、3 turnが完了 |
| repair turns | `01a24440-a947-78c0-af07-e6be6f03b54e`、`01a24441-2427-7ae3-89f1-e0065fbe586d`。repair結果はNG→OK |
| review turn | `01a24441-9353-7c83-84a6-f10c0c90248d`。AgentのJSON verdictはOKだったが、当時のrecipe schemaが`findings`をstring配列として要求し、実応答の3件の`{check,result,evidence}` object（各field string）を`output_invalid`にした |
| 保存されたbusiness result | `accepted=false`, `attempts=2`, `repair_verdicts=["NG","OK"]`, `review_verdict="UNKNOWN"`。この歴史的resultは変更していない |
| fixture検証 | 独立unittest 5/5、test SHA-256 `d53f83155f3b179fb31a48d9b2140208a5431cac00f0d25c3ac821986ba25f45`不変、fixture変更は`src/bounds.py`のみ、`git diff --check`成功 |

PR #239のschema修正を保存済みreview応答へoffline適用し、既存response conversionとrecipe summarize式を通すと`accepted=true`, `attempts=2`, `repair_verdicts=["NG","OK"]`, `review_verdict="OK"`になりました。これはoffline再評価です。修正schemaを使ったreal Agent再実行や、運用runのbusiness result成功を意味しません。

## Agent参照APIの最終read-only GET

2026-12-05T12:17:34.1188951Zに実行された認証済みhelperの非秘密summaryでは、次の8 requestが全てHTTP 200でした。

- workflow list、detail、result: 3 request
- Agent list: 2ページ（2件 + 1件）
- Agent detail: 3 request

rootは`succeeded`、workerは`completed`。3つのAgent invocation IDは次のとおりで、list結果は一意かつ整列され、repair 2件は`SUCCEEDED`、reviewは`FAILED`/`output_invalid`でした。

- `4e8f19a5d9da353654ca5b3b09aa7a006029f7b7a3d37aa284cf28c3ac9512c7` — repair turn `01a24440-a947-78c0-af07-e6be6f03b54e`
- `071daedf89a49aff0ed51dbb1a8597a86b15d885afdcacaebaa23284ea0f659b` — repair turn `01a24441-2427-7ae3-89f1-e0065fbe586d`
- `2074fbffb6b3c1d1d9e9fe4a391e2510e10cf8172cb2e89093f517616bd09d1c` — review turn `01a24441-9353-7c83-84a6-f10c0c90248d`

3 detailのdigestとturn identityは一致し、prompt/final text/raw request/resultなどのprivate payloadは露出せず、POSTは送られていません。HTTP body自体は保存されていないため、live bodyのfield値については以下のoffline readとの区別を維持します。

### helperの2つのfalseとoffline確認

保存されたhelper summaryでは`passed=false`でした。falseだったのは`workflow_list_contains_exact_run`と`workflow_result_is_expected_historical_value`のみです。残りのHTTP、status、Agent pagination/detail、digest、identity、非露出、POSTなしのcheckはtrueでした。

- **List:** helperはworkflow list itemに`run_id`がある前提で比較していました。製品の`_list_item_json`は`workflow_id`とstatus等を返し、`run_id`はdetailにあります。read-only service経路で実stateを確認すると、対象workflowはlist queryの先頭50件に含まれ、detailには期待run IDがありました。falseはlist itemのshapeに対するhelperの誤った期待です。live response bodyは保存されていないため、そのbodyを直接確認したとは扱いません。
- **Result:** helperはbusiness fieldsをresult responseのtop-levelで探していました。製品APIは保存済みresult envelopeを返し、business resultは`result`配下です。実stateを読むread-only service経路で、対象runのenvelope identity/statusと、`result`配下の上記歴史値を確認しました。falseはenvelopeの参照階層に対するhelperの誤った期待です。live bodyの具体値は保存されていません。

修正版helperはPowerShell 7から実際のHTTP呼出しコードをlocal dummy HTTP serverへ向け、list/detail/result、Agent 2ページとdetail、成功response、401/403/500、不正JSON、通信失敗を検証しました。これはhelperの隔離HTTP検証で、live Bridgeへの再実行ではありません。初回の8件のlive GET結果とsummaryを保持し、token再入力や追加GETはしていません。

元の非秘密summaryは`%LOCALAPPDATA%\Temp\codexbridge-d6-i6-final-agent-api-e58dd1463a4a0ff64bf1\readonly-summary-final-check.json`にあります。これはHTTP bodyを含まず、helperのcheck結果とstatus/identity等の限定metadataのみを記録します。

## 受入範囲と残件

受入済みなのは、記録したpure実行、Agent実行基盤（実Agent dispatchからroot/child DBOS・receipt・terminalまで）、isolated recipe/test証拠、およびPR #239後の認証済みAgent list/detail APIのread-only範囲です。pure business resultは成功しています。Agent business resultは歴史的に`accepted=false`のままです。修正schema offline結果をlive成功へ読み替えません。D6全設計、全recipe、失敗/回復の全crash窓、一般的rolloutを包括承認したものではありません。

残件:

- recipe schema修正後のAgent real rerun、live `accepted=true` resultは未実施。
- Bridge startは81.832秒、reservationからhelper応答まで12.4秒という過去の観測がある。起動時一時エラーを含め、遅延の因果やどのstart branchかは未確定。readiness timeout延長・故意の停止試験はしていない。
- 成功runのraw request rowは`needs_reconciliation`と観測された一方、fresh read-only projectionは`succeeded`でactive capacityに数えなかった。ledgerは直接修復していない。以前のfailed run 1件はactiveとして残っている。
- 現行diagnostic reason allowlistでは上記start遅延を説明する根拠が不足している。運用DB更新やstatus強制同期は行っていない。
- C2全体pytestの記録は4,801 passed / 42 failed / 27 skipped。42 nodeは個別分類され、4 Console nodeはorigin/devでも再現した。I6 closeoutではfull pytestを再実行していない。テスト性能の計測条件と改善候補は[D6-I5-C2 baseline](D6-I5C2-test-performance-baseline.md)を参照。
- D7/D8は未着手。運用再起動、DB migration、設定変更、run再実行はこのcloseoutで行っていない。

## 証跡と実装参照

- 準備・recipe・時系列: [D6-I6 operational preparation](D6-I6-operational-acceptance-preparation.md)、[D6-I6 recipe](d6-i6-acceptance-recipe/README.md)
- D6 formal design: [D6-I0 runtime contract](D6-I0-child-workflow-runtime-contract.md)（DRAFT維持）
- list shape: `src/codex_bridge/workflows/api.py` の`_list_item_json`; detail shapeは`_snapshot_json`; result routeと`src/codex_bridge/workflows/service.py`のsaved result projectionがresult envelopeを返します。
- 詳細な元artifact・private helper logはrepo外の専用Temp directoryに保持し、raw payload/secretはこの文書へ複製していません。
