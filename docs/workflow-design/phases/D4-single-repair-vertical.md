# D4-I0: 単一修正・検証・受入の縦断実証

- **文書状態:** DRAFT（formal D4-I0 design。D4-I1 recipe/fixtureの隔離記録と、限定されたD4-I2 operational acceptance 13/13 PASS、D4-I3文書closeoutを含む）
- **基準:** D4-I0設計時 dev / 855802db894db0bf3baeb4f2fd61308bffe6b43c。D4-I1実装branchのbaseはdev / 9bf68b53e806e8578a0cb77ede3136e0963d42c9。
- **対象:** D4-I0設計と承認済みD4-I1の保存recipe・専用fixture・隔離検証。提示済みChatGPT方針の再承認は求めない。
- **前提:** [基本仕様](../requirements.md)の最上位設計原則。PolicyはWorkflow、MechanismはCodexBridge。

本書は確定済みの方針をformal DRAFTとして記録する。D4-I1は承認済み実装仕様に従う。brainstorming/planning由来の再承認待ちで停止しない。I1のrecipe、contract、example、fixture seed、隔離検証と資材記録は [D4-I1 README](d4-i1-single-repair-recipe/README.md) に記録する。I1でも実環境config/DB/Bridge/実Codexの操作は行わない。

## 1. 目的と境界

D4は、単一の修正要求（Issue相当の記述、修正設計、受入条件）を入口に、修正Agent、テスト実行Agent、Machine判定、独立review Agent、Combined判定、結果保存・出力までを一度だけ通す汎用Workflowの縦断実証とする。Issue修正は汎用Workflow表現力の参照例であり、実GitHub Issueを作成・更新しない。

この実証はD1のcontract・typed variable、D2のAgent、D3のMachine・review・Combinedを合成する。新規node、DB、flagを追加しないことを第一方針とする。実証に必要な要件を既存wireで表せない場合は、具体的な不足をI1で再現・実証し、必要と判断した場合だけChatGPTへ追加設計を戻す。

一回のWorkflowは修正、検証、reviewを各論理段階で一度だけ行う。Workflow定義が呼出し順序、model/effort、thread/session、timeout、分岐、停止条件を明示する。RuntimeはIssue固有の役割・Agent人数・実行回数・予算・判定規則を固定しない。D5の反復、D6のsubflow、D7のGitHub Issue/Git操作・複数Issue、D8のGUI/MCP拡張は扱わない。

## 2. 責任分担と縦断フロー

- **Workflow:** 入力contract、prompt/binding、Agent設定、判定規則、分岐、保存値、停止条件を定義する。
- **CodexBridge:** 既存D1/D2の実行、状態・結果、DBOS checkpoint、Agent ledger、Workflow結果の保存と公開を担う。同じ論理Agent呼出しを不確実な結果を理由に自動再送しない。
- **Operator:** I2で隔離fixtureを準備し、baseline/post-testとGit差分を独立確認して実機の受入証跡を作る。

~~~mermaid
flowchart TD
    A[入力contract・fixture workspace] --> B[修正Agent]
    B --> C{修正Agent statusとJSONが有効か}
    C -->|いいえ| U[後段をskipしUNKNOWNを保存]
    C -->|はい| V[検証Agentが指定test commandを実行]
    V --> M[Machineが構造化報告を評価]
    M --> R[独立review Agent]
    R --> K[Combined]
    U --> K
    K --> O[個別結果と総合結果を保存・出力]
~~~

修正Agentが未完了・失敗・結果不明、またはJSON contract違反の場合はWorkflow内のswitchで検証とreviewをskipする。Runtimeによる暗黙停止ではない。検証Agentのstatus/errorはMachine結果と分けて保持する。検証結果が不確定でもreviewは明示的に呼び出し、status/errorとUNKNOWN判定を渡す。この場合reviewのOKでMachineのUNKNOWNを覆さない。

## 3. 入力、Agent prompt、保存contract

### 3.1 Workflow入力

D1 strict contractの入力には、少なくとも次を明示する。

- 修正要求、修正設計、受入条件
- fixture識別子、許可する相対ファイル範囲、期待変更範囲
- test command識別子と実行するcommand文字列
- 修正・検証・review各Agentのprovider/target、model/effort、session/thread、timeoutとWorkflowの分岐・停止条件

実際のAgent作業rootは保存runのmanifestにあるworkspace_rootで決まり、許可root内の新規fixture workspaceに限定してD2の既存allowed-root検証を通す。入力上のoperator_workspace_idと選択したworkspaceの対応はoperatorが照合する。Runtimeがその識別子をmanifest.workspace_rootと比較済みとは扱わない。token、auth情報、不要な秘密をpromptや保存結果へ入れない。

各AgentはD2の通常のcodexbridge-agent invokeとする。例えば、それぞれにsession.mode=new、modelとreasoning_effort、timeout_secondsを明示し、独立した新threadを使う。値は実機実行時のProvider catalogとwire制約に合わせる。現行D2 wireではcontinue sessionにmodel/effortを指定できないため、その組合せを暗黙に指定しない。固定モデルをこの文書やRuntime既定にしない。

### 3.2 Agent応答とWorkflow変数

各Agentの論理結果status/errorと、Agentが返したdata、Machine/reviewのverdict、Workflow lifecycleを別々に保存する。Agentの非SUCCEEDED、timeout、unknown、blocked、interruptやoutput_invalidを業務上のNGに変換しない。raw final_textを判定値や公開出力へコピーしない。

| 結果 | JSON-only応答と型 | 取扱い |
| --- | --- | --- |
| 修正Agent | version:integer enum=[1]、summary:string、changed_files:string[]、test_files_changed:boolean | listed keyをrequiredにする。D2 status/errorとdataを修正結果として保存する。修正Agentは許可範囲だけ変更し、testの削除・弱体化、commit/push/mergeをしない。 |
| 検証Agent | version:integer enum=[1]、executed:boolean、command_id:string、command:string、exit_code:integerまたはnull、summary:string、evidence_ref:string、unverifiable_reason:stringまたはnull | listed keyをrequiredにする。対象コードは変更せず、指定testの実行とその実行に必要な操作だけを行う。command_idとcommandを入力契約に照合する。 |
| review Agent | version:integer enum=[1]、verdict:OK/NG/UNKNOWN、reason:string、findings:object[] | 記載keyをrequiredにする。D3のversioned judgment形式を使う。各findingはcode/message/evidence_ref:stringをrequiredにし、追加keyを許さない。 |
| Machine / Combined | version:integer enum=[1]、verdict:OK/NG/UNKNOWN、reason:string、findings:object[] | D3 I1保存recipeのMachine/Combined表現を再利用し、Workflowのcontractで入出力を宣言する。 |

repair_result、verification_state/report、machine_result、review_state/result、combined_resultはD1のWorkflow scope variableとして個別に保存する。最終output contractも各値を個別fieldとして返し、あるAgent結果を後段の結果で上書きしない。Agent promptにはrequired key、型、enum、version=1、JSON-onlyを明記する。

各Agent response schemaは表のkeyをすべてrequiredとし、余分なkeyを許さない。versionは整数1だけを許可する。検証reportのunverifiable_reasonは理由がない場合nullとする。D2 response schema違反はD2のstatus/errorを保持し、構造化dataとして採用しない。Machine/CombinedのfindingsはD3 I1 recipeのcontractに従う。

修正promptは修正要求・設計・受入条件・許可ファイル範囲を明示する。検証promptには同じ入力と指定commandを渡す。review promptには修正設計・受入条件・修正結果・検証結果とstatus/error・必要な差分情報を渡し、対象workspace内の必要ファイルだけを読むよう指示する。三つのpromptとも無関係ファイル、ネットワーク、不要な外部操作を避け、許可範囲を明記する。

## 4. 判定とstatus分岐

### 4.1 Machineによるtest報告の評価

Machineは検証Agentの論理statusと構造化dataを確認する。次をすべて満たす場合に限り、testの実行結果を判定材料として受け入れる。

1. 検証AgentのstatusがSUCCEEDEDで、D2 response schemaに適合する。
2. executedがtrue。
3. command_idとcommandが、Workflow入力で指定したtestの識別子・commandに一致する。
4. exit_codeが整数であり、summary:stringと空でないevidence_ref:stringが存在する。

条件を満たしてexit_codeが0なら参照例のverdictはOK、0以外ならNGとする。未実行、exit_code=null、command不一致、status/error不成功、JSON schema違反、report欠落・不正型はUNKNOWNとする。Agentが返すexit_codeはAgent報告値であり、Bridgeが独立取得したOS process exit codeではない。

### 4.2 明示的な分岐とCombined

- 修正AgentがSUCCEEDEDでない、または応答schemaに適合しない場合は検証・reviewへ進まない。未実行を明示するUNKNOWN値を初期化してCombinedへ進み、Workflow結果にstatus/errorを残す。
- 修正Agentが成功した場合は検証Agentを一度呼び出す。検証Agentが失敗・UNKNOWN・JSON違反ならMachineをUNKNOWNにするが、その状態をreview Agentへ渡してreviewを一度行う。
- review Agentの非SUCCEEDED/error/schema違反は、review status/errorを保持したままreview verdictをUNKNOWNにする。
- Combinedの参照例は、入力の欠落・malformedを先にUNKNOWNへ写像し、明示NGがあればNG、必要なMachineとreviewがすべてOKならOK、それ以外はUNKNOWNとする。
- reviewのOKだけで成功にしない。いかなるstatus・schema違反・UNKNOWNもOKへ変えない。NG/UNKNOWNの後に別の修正を自動実行しない。再反復はD5の対象。

修正Agent status、検証Agent status、review Agent status/error、Machine verdict、review verdict、Combined verdict、Workflow lifecycleは別々に残す。Workflowのsucceededは、それだけでは全Agent呼出しのSUCCEEDEDや総合OKを意味しない。

## 5. 具体的な隔離fixture案

I1/I2のfixtureは、許可root内に新規作成する小さな専用Git workspaceとし、D:\CodexBridge本体、他のユーザーrepo、既存tmp、state directoryから分離する。実GitHub Issue・PR・merge・pushは行わない。I2で使うroot、対象ファイル、commandはWorkflow入力またはdefinitionに明示する。

例としてPython標準ライブラリunittestだけを使い、上限境界で1文字の比較演算子を誤った小さな関数を修正する。src/bounds.pyの実装だけが修正対象で、tests/test_bounds.pyには「上限未満、上限値そのもの、上限超過」の期待値を置く。testはbaselineで境界値ケースが失敗し、修正後に成功する。testを削除・弱体化・範囲外変更して成功させてはならない。

候補commandはfixture rootから実行する次の標準ライブラリ呼出しとする。

~~~text
python -m unittest discover -s tests -v
~~~

I2の実機実行前にoperatorがfixtureの初期状態と基準commitを準備し、同じcommandで既知の失敗を確認する。saved Workflowの一回のrun後にoperatorが同じcommandを独立実行する。Git diffでは変更ファイル、許可範囲、test不変、修正内容を確認する。testが失敗から成功へ変化したこと、Workflow/Agent IDs、status/result、必要なmetadata readbackを証跡にする。repair Agentはcommit/push/mergeしない。既存ユーザーrepoを自動選択して変更しない。

## 6. 既存wireとの照合と限界

| 要求 | 既存wire・再利用先 | D4-I0で記録する境界 |
| --- | --- | --- |
| 入出力・結果保存 | D1 strict definition contract、入力正規化、typed variable、variable mutation ledger、output schema | 既存D1の保存・replayを利用する。新DB/schemaを設けない。 |
| Agent実行 | D2 codexbridge-agent、invoke/session/options/response/timeout、Agent ledger、DBOS checkpoint | Agent callを修正・検証・reviewの各Workflow taskとして置く。D2は逐次・非loop Agentを任意数扱い、Agent callをforの下へ置かない。既存max_live_codex_jobs=1は互換sentinelでAgent数上限・予算ではない。 |
| 起動・認可 | 既存strict Agent opt-in、manifest workspace_root、allowed-root検証 | D2の既存経路を使い、D4専用flagや固定Runtime制約を足さない。 |
| 判定・review・集約 | D3 I1 Machine/Combined、D3 I2 Agent/review、set/switch/jq | 判定専用runtime nodeや固定共通schemaを加えず、Workflow固有contractと式で表現する。 |
| 任意commandの実行 | 現行strict interpreter/strict_executorのcall targetに汎用shell/command runnerはない。strict Agent経路はcodexbridge-variableとcodexbridge-agentを許可する | 検証Agentが対象workspaceで指定testを実行しJSON報告を返す参照案とする。Machineはその報告を評価するだけで、BridgeがOS exit codeを取得したものと扱わない。 |
| review Agentの読取専用 | D2 Agent wireはworkspace/sandbox policyを持つが、review専用read-only権限wireはない | prompt上で読み取りと無変更を明示し、I2 operatorが最終Git diffを確認する。このprompt指示だけを強制的な権限境界と主張しない。 |

CodexBridgeがWorkflow内でtest commandを機械実行し、そのOS exit codeを独立証拠として保存する汎用機構は未確認である。これがD4受入に必須だと具体fixtureで示され、I1で既存wireでは満たせないと再現・実証された場合のみChatGPTへ追加設計を戻す。I0では直接shell runnerやHTTP/MCP実行nodeを先取りしない。

確認対象のwire: [architecture](../architecture.md)、[D1 contract/variables](D1-input-output-variables.md)、[D2 Agent設計](D2-agent-nodes.md)、[D2 runtime contract](D2-I0-agent-runtime-contract.md)、[D3判定/review](D3-judgment-review.md)、[I1 Machine/Combined recipe](d3-i1-judgment-recipes/README.md)、[I2 Agent/review recipe](d3-i2-agent-review-recipes/README.md)、[interpreter.py](../../../src/codex_bridge/workflows/interpreter.py)、[task_tree.py](../../../src/codex_bridge/workflows/task_tree.py)、[strict_executor.py](../../../src/codex_bridge/workflows/strict_executor.py)、[agent_contracts.py](../../../src/codex_bridge/workflows/agent_contracts.py)、[codex_agent_provider.py](../../../src/codex_bridge/workflows/codex_agent_provider.py)。

## 7. 受入matrix

| ケース | Workflowでの期待結果 |
| --- | --- |
| 全Agent success、report schema valid、command一致、exit_code=0、review OK | Machine OK、Combined OK。I2 operator post-testもexit 0、Git diffは許可範囲内。 |
| reportのcommand一致、executed=true、整数exit_codeが非0 | Machine NG、reviewがOKでもCombinedはNG。追加修正/retryなし。 |
| executed=false、exit_code=null、command不一致、証拠不確定 | Machine UNKNOWN。UNKNOWNをOKへ変えない。 |
| repair Agent非SUCCEEDEDまたはrepair JSON違反 | status/errorを保存し、検証/reviewをskip。Combined UNKNOWN。 |
| verification Agent非SUCCEEDEDまたはJSON schema違反 | status/errorを保存し、Machine UNKNOWN。Workflow定義どおりreviewを一度呼び、CombinedはOKにならない。 |
| review Agent非SUCCEEDEDまたはJSON schema違反 | review status/errorを保持し、review verdict UNKNOWN、Combined UNKNOWN。 |
| malformed/missing判定入力 | Combined式の入口でUNKNOWN。jq cardinalityやmissing/nullもD3 recipeの明示規則で扱う。 |
| DBOS replay・変数readback | 元のAgent status/error、report、各judgment、Combinedを個別に維持し、dispatchやmutationを重複適用しない。 |
| 修正後の許可範囲外変更またはtest改変 | I2 operatorのGit diff確認で受入NG。Agentの自己申告だけで許可範囲内と判定しない。 |

## 8. I0〜I3の工程と完了条件

| Slice | 範囲 | 完了条件 |
| --- | --- | --- |
| I0 | 本DRAFTとREADMEのphase status更新。既存wire照合のみ | DRAFT文書、参照先、境界、受入matrix、I1〜I3条件を記録。実装・試験・実環境操作なし。 |
| I1 | 保存Workflow/contract/fixture準備、隔離Fake Provider + 実DBOS検証 | 正常、test NG、不確定、repair失敗時の後段skip、JSON違反、元結果保持、Machine/review/Combined、明示model/effortを検証。fixture schemaと実test baseline/postを別々に確認。必要最小限の既存runtime回帰を行い、既知の失敗を成功扱いしない。 |
| I2 | operatorによる許可root内fixture作成、baseline、saved run一回、独立post-test/diff、metadata readback | 2026-11-30の記録対象runでoperator報告の13/13 checks PASS。Workflow/Agent IDsとstatus、baseline/post、独立post-test、diff/hashを[D4-I3 evidence](D4-I3-acceptance-evidence.md)に記録。過去のSTOPPED attemptも別証跡として保持する。 |
| I3 | closeoutとD5 handoff | 2026-11-30に文書closeoutを完了。受入範囲、証跡の出所、限界、残件を[D4-I3 evidence](D4-I3-acceptance-evidence.md)に記録。D5 structured loopは未着手。 |

### 8.1 D4-I1 artifacts and evidence

D4-I1の保存資材、隔離fixtureのbaseline/post手順、テスト証跡、I2 operator手順、未確認事項は [d4-i1-single-repair-recipe/README.md](d4-i1-single-repair-recipe/README.md) を参照する。D4-I1は既存D1/D2/D3 wireを合成する保存recipeと隔離検証であり、formal design statusは引き続きDRAFT。I2の実Bridge/実Codex runとI3 closeoutの状態を先取りしない。

I0ではI1〜I3を実行しない。実機実行は後続I2のみとする。D4-I2でstartupが不確定になった場合はWorkflow/Agent IDsと既存診断を保全し、同じrunの再送、新しいIDでの再送、成功扱いをしない。

## 9. 継承する未解決証跡と非目標

[D2-I6B live acceptance](D2-I6B-live-acceptance-evidence.md)と[D3-I3 closeout](D3-I3-acceptance-evidence.md)の既存結果は再調査せず、その記録のまま継承する。D3-I3のI1/I2一括は81 PASS / 1 FAIL、I2 regressionは459 PASS / 2 SKIP / 1 FAIL、D2-I6-A inherited full suiteは4,280 PASS / 24 SKIP / 1 FAIL。startup不安定性のroot causeは未確定で、[Issue #206](https://github.com/weito-crowry/CodexBridge/issues/206)も解消済みとは扱わない。D4の新しい不確定runは同じ失敗を無視して成功に変えない。

上記のD3-I3/D2-I6B記録とD4-I0時点の境界は履歴として維持する。D4-I2第五実機試行の現在の運用受入statusは13/13 PASSで、最初のSTOPPED観測を隠さず、後続の同一run read-only確認と分けて記録した。詳細は[2026-11-30 D4-I3 evidence](D4-I3-acceptance-evidence.md)を参照する。startup不安定性と過去`OwsError`のroot causeは未確定で、Issue #206自体を解消済みとは扱わない。

D4-I0の非目標:

- 製品コード、test、実Workflowの作成・保存・実行・変更
- 実GitHub Issue/PR作成、更新、close、commit、merge、push
- 任意shell、command、HTTP、MCP汎用実行node
- D5反復、D6 subflow、D7 GitHub/Git操作・複数Issue、D8 GUI/MCP
- #206や既存startup FAILの原因調査・再試験

## 10. Issue #206: D4-I2 startup diagnostic follow-up

2026-11-29の限定診断で、D4-I2 workflow `bc84ce28-a7f7-4450-a293-044fed71217a`、run `run-0e070815d73a487abef1f0df6f088f52` はworker entryで `OwsError` / exit 1となり、DBOS databaseとworker identityは確認されず、Agent invocation 0件・variable mutation 0件だった。これらは失敗runについて前回取得済みの証跡であり、この実装作業では実runを再読せず状態も変更しない。root causeは未確定のまま扱う。

前回のSQLite `mode=ro` 診断後にSHM timestampが変化した可能性があるが、変更の因果関係は確認できない。実DB、WAL/SHM、失敗runを復元・checkpoint・recoverしない。次の実機試行は、この診断修正のmergeとoperatorによるBridge再起動後、別の新規fixture/runで行う。今回その試行は行わない。

今回、既存のD4-I1保存definition/contract/inputを使い、新しいsystem-temp stateと空の隔離workspaceでworker-entry preflightを一度実行した。strict Agent binding/ledger検証を通過し、故障注入したprocess identity `None` でDBOS前に停止した。記録stageは `worker_main_process_identity`、DBOS/identity fileなし、Agent invocation 0件、variable mutation 0件。この制御済み停止はD4 liveの未特定OwsError再現ではなく、実Provider dispatch/Workflow実行も行っていない。

startup調査では、Bridge側のrun-local `startup-diagnostic.json` を最初に確認し、stage/exception class/reasonとworker config write/spawn状態を読む。workerが起動した後の失敗は、既存の厳密3-key契約を持つ `worker-entry-status.json` に加え、run-local `worker-startup-diagnostic-<launch-id>.json` を確認する。launch IDは検証済みworker configの `worker-shutdown-<32-hex>.request` 名から対応付ける。launch IDが使えない場合の診断名は `worker-startup-diagnostic.json`。

worker診断JSON version 1は `run_id`、`mode`、`launch_id`、failureの `stage`、`exception_class`、許可list内の `reason_code`、必要な場合の `errno` / `winerror`、最大8件のpackage相対 `file/function/line` を含み、最大4 KiBで排他的に作成する。例外message、locals、argv/config/env、token、prompt/answer、絶対pathは保存しない。worker entry config/manifest/strict binding/classification/workspace・environment/Agent binding、worker main arguments/run-directory/startup/shutdown path、strict adapter/Agent ledger/process identity/identity write/bootstrap/DBOS configure・launch/workflow startまでの起動段階を示す。workflow started後の実行時失敗はstartup診断へ混ぜない。診断write失敗はworkerの元の結果や `worker-entry-status.json` 契約を変えず、成功起動ではworker診断を作らない。

## 11. D4-I3: 2026-11-30 operational acceptance closeout

D4-I2は対象runについてoperator報告の13/13 checks PASSと独立post-test 3/3 PASSを得た。これは現行D4 operational scopeの受入記録であり、formal D4 design statusはDRAFTのまま維持する。I2/I3の全証跡、original STOPPEDと同一runのresume結果、証跡の出所および限界は[D4-I3 acceptance evidence](D4-I3-acceptance-evidence.md)を参照する。

同一runは最初のresult inspectionで`needs_reconciliation/strict_execution_uncertain`としてSTOPPEDだったが、後のread-only確認では`succeeded`を投影し、operatorが新規POSTなしで同一runのGETから受入を再開した。二つの結果は別証跡として残す。terminal書込からentry `completed`までの約0.753秒窓などが一時的projectionを説明し得るが、STOPPED GETの時刻がないため直接原因は未確定である。過去のstrict startup `OwsError`との根本原因同一性も未確定であり、Issue #221はfollow-upとしてopen、D4 rewind incompleteと中断したisolated fake-provider DBOS testも未解決のまま維持する。

このcloseoutでRuntime、保存definition/contract、test、実Bridge、既存runを変更・再実行していない。D5 structured loop以降は未着手であり、D7のGitHub実連携・PR/mergeはD4 scope外である。
