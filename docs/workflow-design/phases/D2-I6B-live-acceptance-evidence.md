# D2-I6-C 文書closeout / D2-I6-B 実機Agent受入証跡

記録日: 2026-11-29

## 判定と範囲

| 項目 | 状態 | 根拠・留保 |
| --- | --- | --- |
| D2-I0〜I6実装 | ACCEPTED with documented caveats | I0のAgent runtime contractからI6の統合・実機受入まで完了。 |
| D2 operational main path | ACCEPTED with documented caveats | Windows Nativeの主経路とJSONの正例・負例を実機で確認。初回scriptはJSON出力契約違反によりoverall FAIL。 |
| D2 formal design | DRAFT | D1と同様、今回の運用範囲の受入はformal designの承認を意味しない。 |
| I6-A full suite | FAIL | 4,280 PASS / 24 SKIP / 1 FAIL。原因未確定。Issue [#206](https://github.com/weito-crowry/CodexBridge/issues/206) はopen。 |
| D3以降 | NOT_STARTED | Judge/review等の後続phaseには着手していない。 |

本closeoutは文書のみです。全suite PASS、全設計ケース受入、すべての実機シナリオPASS、または一般的なproduction rolloutを主張しません。今回追加の実機再試験は不要とのChatGPT判断を採用しますが、下記のNOT_RUN項目は未実施のまま記録します。

## 実機環境と認証

- 実機: Windows Native、実機受入時のHEAD `189b4c14d51685d3db91539c9866e192dceb267a`、UI API loopback port `18001`。
- operatorによるBridge再起動後、`strict_runtime_enabled=true` と `strict_agent_enabled=true` を明示設定。旧 `strict_codex_jobs_enabled` とは独立しており、配布時の既定値はOFFのまま。
- operator Codex thread `01a224bc-9664-7981-a240-61d82d0c40f1` は、環境に正規control tokenがなくPOST 0件でBLOCKED。その後、ユーザーがConsole公式tokenを取得し、PowerShellへローカル入力して認証PASS。token本文は記録していない。
- operator scriptsはChatGPTが作成し、ユーザーが実行。製品コードは変更していない。

## 主経路run

モデルは `gpt-6-luna` / `low`。definition validationはPASS。

| 識別項目 | 観測値 |
| --- | --- |
| definition / revision | `58d3fdb1-8b89-4dc9-ad51-e611e5f1e609` / rev 1 |
| definition request | `0f8e6857-7443-41f1-b4b1-14dcabca6931` |
| seed request | `ab177f41-3615-4463-b7ef-0f66911ae819` |
| seed thread / turn | `01a224cd-d7b6-75a3-a1cd-502cc29d3e97` / `01a224cd-dabb-74f1-be7e-9acb0bd43ceb` |
| run request | `57231f58-01cb-4037-99fc-103c07cd88ef` |
| workflow / run | `77f33dab-7c98-4077-bd1f-75ee3d6e49b5` / `run-6d897c71003f41f58edf309e64e9ebf3` |
| workflow / output | `succeeded` / `accepted=true` |
| operator POST attempts | 4: validate / register / seed / run |
| Agent operations | invoke 3 / observe 1 / wait 1 |

記録されたchecksはすべてtrueでしたが、`invoke_statuses`だけは例外です。このため初回scriptのoverall resultはFAILです。Workflowの`succeeded`はWorkflow自身のlogical statusを表し、各Agent invokeの成功を意味しません。

## JSON output contract違反と正例

主経路のJSON invokeは次の結果でした。

| 項目 | 観測値 |
| --- | --- |
| invocation hash | `07a0b55c742dbeac9b57d75038f15bbbd4974953ace8c07292c101da92934ceb` |
| Agent / remote status | `FAILED` / `output_invalid`、remoteはcompleted |
| thread / turn | `01a224ce-62f0-78f3-8783-f3ed54cbeff1` / `01a224ce-64d5-7c22-8311-04098a11f018` |
| exact final answer | `{"classification":"harmless"}` |

要求schemaは`category`をrequiredとし、`additionalProperties: false`です。回答に`classification`が含まれ、必須の`category`がなかったため、Runtimeは正しく`output_invalid`を検出しました。これは応答契約違反であり、Runtime不具合ではありません。既存の`definition.yaml`の`classify_json` promptが必須キー名を明示していなかったため、同種の正例では「`{"category":"harmless"}`の形式で返す」と具体的に指定します。既存の受入definitionとschemaは証跡の同一性維持のため変更していません。

初回workflowが`succeeded`でも、上記Agent invokeが成功したことにはなりません。logical statusとWorkflow statusの分離は意図された挙動です。

### 非同期invoke / observe / wait / continue

| operation | invocation hash | 結果 | thread / turn |
| --- | --- | --- | --- |
| async invoke | `94fadb683deafc40791a2995437c089e9732a2dcf3da5b3419e1423aff9ad7e8` | ACCEPTED / in_progress | `01a224ce-8a5a-7462-9185-9353860e6bce` / `01a224ce-8c74-7733-9fe2-776abac13203` |
| observe | `907ecbdf97af256f8d9dcc08fd6cca8eb053b5bdc5463f7945c5a837fe4dbf47` | SUCCEEDED / completed | 同じhandle |
| wait | `f4c2813834e8bbbee581757940dbb1b0e3e7227fab1e4263aeec7b98cdd35c48` | SUCCEEDED / completed | observeと同じexact handle |
| continue | `9d3557b790e3ad38b3b26ea881187b9fe166040b641eb45873de1767de8b0f3a` | SUCCEEDED / completed | seed thread `01a224cd-d7b6-75a3-a1cd-502cc29d3e97`、新turn `01a224ce-b04e-7223-ac0a-572112d85c7d` |

記録対象のusage fieldsはすべてnullで、metadata-only checkはPASSです。D2-I5で既決の`usage_supported=false` / `usage=null`制約を維持します。

### JSON positive-only script v1 / v2

v1はChatGPT作成scriptのcontract不備によりdefinition validationがHTTP 400でした。operator POST attemptsは1件（validateのみ）、run・definition・Codex turnは作成されていません。このscript不備を製品不具合とは断定しません。scriptをv2で修正し、次のpositive-only runを受け入れました。

| 項目 | v2の観測値 |
| --- | --- |
| model / reasoning | `gpt-6-luna` / `low` |
| definition / revision | `978f5c54-663a-411e-8a3c-34c30969aaa7` / rev 1 |
| definition request | `dba06d7a-dc5c-4a88-a7b0-ac402c509723` |
| run request | `10ee8e69-1b00-45f6-a3ad-b2c9af26a69a` |
| workflow / run | `6f3a2972-0713-45d8-b795-684f03a3d319` / `run-9c175355dbf94ce4946eac8c2626e79c` |
| workflow | `succeeded` |
| operator POST attempts | 3: validate / register / run |
| checks | `workflow_succeeded`, `exact_json_data`, `agent_succeeded`, `null_usage` はすべてtrue |
| invocation | `aa7c92820e94bb62ec64e29e48715f9d65c862e774a9c37a882bec0171af2c52`、SUCCEEDED / completed |
| thread / turn | `01a224d4-b7b0-7220-96f2-6c499bf07721` / `01a224d4-b966-7a03-8886-c009d0c1c327` |
| error / usage | null / null |
| exact final answer | `{"category":"harmless"}` |

ChatGPTで取得したexact final_answerはrequired keyと一致し、JSONの正例として受入れました。主経路の4 real Codex turnsとこの正例の1 turnで計5 turnです。operator Codex threadはこの数に含めません。

## 検証状況と残件

- I6-A full suiteは4,280 PASS / 24 SKIP / 1 FAIL、baselineは4,277 PASS / 24 SKIP。正常系単体は3回PASS。1件の失敗原因は未確定で、Issue [#206](https://github.com/weito-crowry/CodexBridge/issues/206) は2026-11-29時点でopenです。実機2 workflow runでは同じ失敗を観測しませんでしたが、これを解消扱いしません。
- 隔離OS workerのreceipt保存後kill/recoverと`MAYBE_SENT`後kill/recoverは検証済みです。後者は再POSTせずlogical result `UNKNOWN` / `dispatch_uncertain`を保持します。これらは隔離検証であり、実機障害受入ではありません。
- 実機interrupt / timeout / kill / recoverはNOT_RUN。D1の実機再試験もNOT_RUNで、既存のD1受入記録を継承します。
- D1受入に対する全設計ケースの再評価、full pytest再実行、全Agent statusの一律PASSは今回行っていません。
- 次のD3 Judge/review等は未着手です。

## 証跡の境界

参照: [D2-I0 Agent runtime contract](D2-I0-agent-runtime-contract.md)、[D2-I5 Agent control evidence](D2-I5-agent-control-evidence.md)、[D2-I6-A integration evidence](D2-I6A-integration-evidence.md)、[D2-I6-B operator procedure](D2-I6B-operator-acceptance.md)、[D2 Agent nodes design](D2-agent-nodes.md)、[D1 final acceptance format](D1-I8B-final-acceptance-evidence.md)。

この文書closeoutでは製品コード、実config、実DB、稼働Bridge、既存sessionを変更していません。C5証跡・staging・tmp配下の既存未追跡資材にも触れていません。
