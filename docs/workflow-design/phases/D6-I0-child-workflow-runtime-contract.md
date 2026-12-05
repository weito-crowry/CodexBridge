# D6-I0 子Workflow実行契約

**状態: DRAFT** — D6-I0で確定した設計境界を記録する。製品実装は含まない。詳細設計のレビュー後にI1へ進む。

- 調査・設計の基準: `origin/dev` `b706fc42156234df5eb8d33ad64cac455a023259`
- DBOS feasibility証跡: [D6-I0 native child PoC](D6-I0-child-workflow-runtime-poc-evidence.md)
- 基本文書: [Workflow requirements](../requirements.md)

## 目的と範囲

親Workflowから保存済みの子Workflow revisionを明示的に呼び出し、DBOSの親子workflow、引数、戻り値、回復を結び付ける。main/subを別の定義種別にせず、D1の共通input/output/変数contractとD2〜D5の実行意味を再利用する。

初期実装対象はstrict opt-inのpure workflowとauthorized Agent workflow（D5 loopを含む）。既存のCodex job/mock-jobとの混在、動的呼出先、再帰、並列child call、新しい任意gotoは対象外。参照関係は保存revisionから静的に解決し、非循環の多階層参照を目標とする。I1/I2では一階層から実装する。業務上の回数・待機時間の固定上限は加えない。技術的資源制約を追加する場合は根拠を示す。

## 現行実装の事実と制約

1. bundled OWS schemaには`run.workflow`があり、namespace/name/version/inputを定義する。versionのschema defaultは`latest`だが、現行interpreterの対応task集合は`do`, `set`, `switch`, `for`, `call`であり、`run`は実行時に拒否される。[workflow.yaml](../../../src/codex_bridge/workflows/schema/workflow.yaml) [interpreter.py](../../../src/codex_bridge/workflows/interpreter.py)
2. strict saved runは明示されたdefinition ID/revisionを取得し、snapshot manifestとrequest bindingへrevision、source/contract/input hashを固定する。D6呼出しはこのpinned revision経路を使う。[service.py](../../../src/codex_bridge/workflows/service.py) [strict_manifest.py](../../../src/codex_bridge/workflows/strict_manifest.py) [strict_requests.py](../../../src/codex_bridge/workflows/strict_requests.py)
3. D5 task identityはtask pointerとiteration vectorで表現され、Agent ledgerのinvocation identityにもpointer/vectorとrun bindingが入る。structured Loop Planはprocess-local content-keyed LRUで再利用される。[interpreter.py](../../../src/codex_bridge/workflows/interpreter.py) [agent_ledger.py](../../../src/codex_bridge/workflows/agent_ledger.py) [structured_loops.py](../../../src/codex_bridge/workflows/structured_loops.py)
4. DBOS 3.4.0のSQLite workerはrun directory内の`dbos.sqlite`をsystem DBとして使う。DBOS native child startは同一instanceのDBにchild status rowと親operationのchild IDを記録する。一方、Bridgeの現行`_read_dbos_status`は最大2行を読み、複数rowを拒否し、run manifestのworkflow ID一つとの一致を要求する。[worker.py](../../../src/codex_bridge/workflows/worker.py) [service.py](../../../src/codex_bridge/workflows/service.py) PoCの実測は別証跡に記録する。
5. 現行strict terminal、manifest binding、変数store、Agent ledger、Codex-job ledgerはrun単位で一つのworkflow identityを検査する。request ledgerのrequest/workflow/run IDはuniqueで、通常の開始はrun directoryとworkerを作る。通常admissionはactive上限2とworkspace overlap gateを適用する。[strict_variable_runtime.py](../../../src/codex_bridge/workflows/strict_variable_runtime.py) [strict_requests.py](../../../src/codex_bridge/workflows/strict_requests.py) [service.py](../../../src/codex_bridge/workflows/service.py)

## 呼出wireと参照revision

OWS公式schemaは変更しない。既存の`call`拡張の形式で、strict opt-in revisionに次のtargetを追加する。

```yaml
- invoke_child:
    call: codexbridge-workflow
    with:
      definition_id: "11111111-2222-4333-8444-555555555555" # literal UUID
      revision: 1
      input:
        issue_id: "${ .issue_id }" # explicit JSON/jq mapping
```

`definition_id`と正の`revision`は静的なliteralとし、`latest`や式で決める参照先は認めない。`input`は明示し、空object `{}`を渡せる。missingとnullの意味はD1共通input契約に従い、I1でwire詳細を確認する。子の成功JSON resultを通常のtask outputとして返し、親は既存の`output`/`export`境界で明示保存する。親が子のローカル変数、context、loop vectorを暗黙に共有・変更する動作は持たない。

Admission前にrootの保存revisionから参照revisionを再帰的に解決し、参照先のimmutable source/contract hashとedge pointerを固定した静的call graphを検証する。循環、欠落revision、legacy target、未許可targetは予約前に拒否する。子孫にAgent callがある場合はrootの認可分類に反映し、各revisionのlocal task分類とは別に検査する。rootと全参照revisionのsnapshot/bindingを予約時に固定し、recoveryでlatestを解決し直さない。

## 実行トポロジーと権限

- 論理root runは既存admission枠を1つ使い、manager-owned worker、workspace authority、DBOS system SQLiteを各1つ持つ。
- childは同じDBOS instance/system DBでnative child workflowとして開始する。別worker、通常のpublic start/reserve経由のchild runは使わない。これはchildごとのactive枠消費と同一workspace overlap gateによる待ち合わせ阻害を避けるための確定トポロジーである。
- 各childはroot配下private execution namespaceに個別execution identity、入力/result、manifest binding、variable/Agent ledger、event streamを持つ。root admission/request ledgerとchild invocation記録を区別する。I1でD6専用versioned bindingのDDL/fieldを確定する。
- rootのworkspace、allowed roots、Provider authorizationを継承する。child引数から別workspaceや追加権限を指定できない。child descendantsは逐次実行し、root全体で既存Agent同時実行制約を守る。root外の重複workspaceは既存gateで拒否する。
- root shutdown/recovery/owned Agent cleanupの対象はprivate child namespaceを含む。物理workerはroot worker一つとし、child用の偽造worker-entryは作らない。

## Invocation identity、予約、実行、replay

Child invocation identityはdomain-separated/versioned hashとして、検証済みroot binding、直近親execution identity、pinned node pointer、親ローカルの完全なiteration vectorから導く。同じlogical callに対するtarget/input hashも固定bindingとして照合し、入力変更を別callとして再送しない。identityからdeterministic DBOS workflow ID（`SetWorkflowID`）とprivate child execution IDを導く。子自身のiteration vectorはrootから独立して始まる。

親のDBOS workflow bodyでchildのprepared reservationを永続化し、同じbodyからDBOS native child start/joinを行う。DBOS stepの内部にchild startを隠さず、DBOS native child start transactionとreplay記録を使う。概念上の境界は以下のとおりで、内部記録名はI1で確定する。公開status enumは追加しない。

| 段階 | 永続化・照合 |
| --- | --- |
| Child準備 | 親call identity、pinned child revision/graph edge、正規化済みinputとdigestを保存 |
| Child開始 | deterministic DBOS workflow IDでstartし、DBOS child rowと親operationのchild IDを再照合 |
| Child終了 | DBOS result、child identity、child output contractを照合 |
| Receipt | 正規化済みresultとdigestをimmutable receiptとして保存して親へ返す |
| Root終了 | 全発行childのterminal/receipt/ownership整合性を確認後にrootをterminal化 |

Crash後は親のprepared reservation、DBOS operation、child row、receiptを同じroot DBから再照合する。同一logical child IDと結果を再利用し、曖昧な状態からchildやAgentを自動再送しない。子入力は親式をcall時に評価してD1正規化し、正規化値とdigestを永続化してreplay中に変更しない。子resultはchild output contractで検証し、成功receiptを保存してから親へ返す。

Business NG/REJECTED/UNKNOWNは出力contractで表現する通常データとして扱う。技術的failure/uncertaintyは既存strict failure/reconciliation経路へ伝播し、初期版では新しいerror branchや暗黙retryを導入しない。

## Projection、versioning、互換性

Legacyおよび既存strict runの単一workflow-row検査は維持する。D6専用の明示的versioned evidenceだけがrootと検証済みchild treeの複数DBOS rowを許可する。単にroot UUIDで1行だけを選んで未知rowを無視してはならない。全rowのchild membership、parent DBOS ID、child identity、pinned graphを検証し、未知row/不一致/孤児を拒否する。#221のstartup/terminal pending semanticsも維持する。

現行manifest v2の意味は変更しない。D6 root identity、graph digest、private invocation membershipは既存root reservation bindingの検証対象とする。D6専用root/child bindingのformat version（v3または同等の明示version）、field、DDL/migration番号はI1で確定し、I0では未確定のままとする。新しいpublic API/GUIはD8まで扱わない。独立単体実行との契約互換も保つ。

保存済みlegacy revision、D1〜D5の保存形式、既存APIと実行意味、既存workflow DBは維持する。D6は明示opt-inとする。OWS公式schema変更やlegacy定義の読み替えは行わない。

## I1〜I6の段階計画

| Slice | 範囲 |
| --- | --- |
| I1 | `codexbridge-workflow` wire、静的call graph、revision/contract参照検証、D6 versioned binding schemaの設計と隔離検証 |
| I2 | private child reservation、入力正規化、独立scope、result/output contract |
| I3 | DBOS native start/join、root/child複数row projection（pure隔離） |
| I4 | recovery、idempotency、root/child cleanup、capacity整合 |
| I5 | Agent/D5 loop統合、admissionと運用統合 |
| I6 | 保存recipeと実機受入。#221起動/終了projectionの受入状態も確認 |

## 受入条件

- 同じimmutable revision/input/contractで同じstatic graphとchild identityを得る。latest lookup、循環、欠落、legacy/未許可targetをadmission前に拒否する。
- 親引数は明示、子scopeは独立し、子resultのcontract検証後にのみ親へ返す。
- 同一root DB上のchild start/join、distinct child IDs、DBOS parent-child relation、operation receipt、別process replayが隔離環境で実証される。
- Crash窓、UNKNOWN、output-contract違反、root shutdown/recovery、owned Agent cleanupを検証し、重複child/Agent dispatchを起こさない。
- root admissionは一度だけ、workspace/allowed roots/Provider権限はrootから継承し、D1〜D5互換とlegacy単一row projectionを保つ。
- Pure隔離、Agent/D5統合、運用受入を別々の証跡として記録し、未実施条件を明記する。

## I0で未確定・未実証

- D6専用binding format versionとrequest/private child storeのfield、SQLite schema/migration番号。
- 子がpending中に親processが停止した境界での実DBOS recovery。I0 PoCは子の成功result永続化後、親return前のcrashを実測した。
- DBOS multi-row reader、子terminal/receipt projection、Agent/D5、root全子孫cleanupは製品実装・検証前。
- I0では製品コード、DB、設定、公開APIを変更していない。

## I6 operational closeout

D6-I6では、ユーザーがrequests schema v1→v2をverified backup付きで移行しBridgeを起動した後、記録したpure root/child実行、Agent root/child実行、および修正後のread-only Agent list/detail API範囲を受入済みとしました。Agent runの永続business resultは`accepted=false`/`review_verdict=UNKNOWN`であり、修正schemaを用いたoffline再評価とlive resultを区別します。recipe修正後の実Agent再実行とlive `accepted=true`は未確認です。詳細は[D6-I6 operational acceptance evidence](D6-I6-operational-acceptance-evidence.md)を参照してください。これはこのI0文書またはD6 formal designの最終承認ではなく、D6の状態は引き続きDRAFTです。
