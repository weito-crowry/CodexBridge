# D6-I2 — Child snapshot, input, variables, and return boundary

**状態: DRAFT。** I2はprivateなsnapshot/preparation/variable/receipt境界を隔離実装した。既存のdefinition save、production admission、strict v2 reader/worker、request schema、DBOS dispatchには接続していない。D6 formal designはDRAFTのまま。

## 実装範囲

- `d6_child_snapshot.py` はI1-Bのverified root contextとI1-A graphからrootおよび全到達revisionのsnapshotを作成・再読する。
- `d6_child_preparation.py` は、pinned edge pointerからの明示input評価、D1 `normalize_input`、I1-B binding/ledger、child-private snapshot、子variable runtime、contract検証済みoutput receiptを扱う。
- 既存のv2 manifest parser、通常のsave/admission/worker経路、public API、DB schema、flags、OWS schemaは変更していない。D6専用モジュールはproduction runtimeから呼ばれない。
- I1-B reservation anchorは隔離valueのまま。global request DBにreservationがあることをI2で検証したとは扱わない。

## Root pinned snapshot

完成snapshotはroot run directory内の固定namespaceへ、同一volume上の新規staging directoryからrenameしてpublishする。既存targetは置き換えない。

```text
d6-pinned-snapshot-v1/
  child-workflow-graph.json
  input.json
  pinned-revisions/<canonical-definition-uuid>/<revision>/
    workflow.yaml
    contract.json
    revision-metadata.json
```

graphのnode setとrevision directory setは完全一致を要求する。source YAMLは元UTF-8 bytesを保持し、contract JSONとgraph/input bytesはcanonical JSONとする。各revisionではsource hash、canonical workflow hash、compiled contract hash、definition binding digest、contract version、max live jobsを再計算し、I1-A graph nodeおよびroot manifest/anchorと照合する。`revision-metadata.json` は元revisionのcreation timestampを保存する。

snapshotの再読はこのnamespace内のexact ID/revisionのみを解決し、definition storeやlatestへのfallbackを持たない。graph bytesがI1-B contextに一致すること、snapshot revisionからgraphを再compileできること、root manifest v3/anchor/graphが同じことを確認する。root `input.json` はroot contractで再正規化し、`input_sha256`と`normalized_input_sha256`の両方へ照合する。

root namespace内の未知・欠落ファイル、source/contract/graph/input改変、symlink/junction/reparse pathは拒否する。既存の完全一致snapshotのみ再利用する。stagingは今回作成したものに限りcleanupする。完成targetの修復・削除・置換はしない。

## Child input、identity、materialization

`D6ChildWorkflowPreparer.prepare_child` はpinned parent revisionと指定pointerをgraph edgeおよびtask treeの両方で照合する。呼出先wireをcallerから受け取らず、exact `definition_id`/revisionとcallのinput templateをsnapshotから取得する。parent task dataとjq variable mappingは明示引数で受け取り、既存 `evaluate_jq_single_result` とstrict contract rewriteでtemplateを評価する。whole jq expressionとobject templateのどちらも最終的に一つのobjectにならなければ失敗する。0件・複数件のjq結果、未知変数、非object、JSON制約違反を拒否する。

評価結果へchild contractの `normalize_input` を適用し、canonical JSONと`sha256_json`を計算する。D1のdefault/null/missing semanticsを使い、parent context・variables・iteration stateはchildへ自動共有しない。親のexact pointer、iteration vector、親execution identityを含むI1-B invocation identity/bindingを作り、prepared rowを先に記録する。同一論理callでinputが異なるとledger conflictになり、別入力のchild identityを追加生成しない。

I3 durable step用の `D6PreparedChildInputV1.to_json` / `restore_prepared_child_input_v1` はbinding、親binding、正規化済みinputをcanonical JSONとして保持する。restoreはpinned child contract/graph/binding/hashを検証し、`prepare_from_saved` は保存値からchildをmaterializeするためparent jq式を再評価しない。saved valueの呼出し時には対応するprepared ledger rowが既に必要である。

childは`children/<child_execution_id>/`にflat配置し、child manifest v1、canonical `input.json`、`variables.sqlite`を持つ。manifestはI1-B child binding全field、normalized input digest、ledgerの初回`created_at`、固定store filename/schema versionを含む。definition source/contractはroot pinned namespaceを参照し、childごとには複製しない。child manifestはroot manifest v2/v3を偽装しない。

既存`StrictWorkflowVariableStore`/`StrictWorkflowVariableMutationStore`と`StrictWorkflowVariableRuntimeAdapter`を利用する。child-local物理bindingはvariable storeのrun format v2/schema v1で、child execution/workflow ID、pinned definition/contract/input digestに結び付ける。D6専用runtime wrapperがcheckpoint identityを返し、既存v2 adapter propertyや`from_reserved_run`の意味は変更しない。子は独立root frame（空iteration vector）から開始し、親/兄弟DB・variable frameは共有しない。再open時はvariable DB binding、frame、mutation/state historyをread-only監査し、既存DBをinitializeし直さない。Agent ledgerは作成しない。

完全なchild directoryは同一volumeのowned stagingからnew-only renameする。prepared ledger rowがありchild directoryがまだない場合は同じbindingで生成できる。既存child directoryがpartial/不一致/未知fileを含む場合は拒否し、削除・再初期化しない。staging cleanup以外のcrash recoveryはI4で扱う。

## Return boundary

`record_child_output` はchild bindingとpinned contractを照合し、D1 `validate_output`、JSON resource limit、canonical JSON、result digestを通過した値だけをI1-Bのimmutable `child_receipts`へ記録する。receipt read/replay時もbinding/result digest/output contractを再検証する。親向けに返す値は毎回detached JSON objectである。異なる再記録はI1-B conflict、output contract違反ではreceiptを作らない。

I2のoutputは隔離fixtureから明示的に与えられる。DBOS child terminal successの証拠としては扱わず、I1-Bのtest-only `_verified_child_output_for_isolated_test` factoryもこの経路では使わない。business NG/REJECTED/UNKNOWNはoutput contractが許す通常のJSON値として保持する。

## Failure and replay boundary

| 観測点 | I2の動作 |
| --- | --- |
| input評価/正規化前 | binding row、child directory、child DBを作らない |
| prepared row後、snapshot前 | 同一bindingのsaved inputからsnapshotを作成できる |
| staging中断 | 今回所有するstagingのみcleanupし、prepared rowは残す |
| child final directoryがpartial/不一致 | 拒否し、状態を変更しない |
| variable DBが初期化済み/進捗あり | bindingとhistoryをread-only監査し、再initializeしない |
| output validation失敗 | receiptなし。未知のterminal/dispatch状態はI2対象外 |

DBOS start/join、child pending中のprocess recovery、terminal projection、Agent dispatch、global capacity/admission、実運用migration/cleanupは未実装。これらはI3–I5で接続する。

## 検証

- snapshotのcanonical write/reopen、graph到達revision set、source/contract/graph/input tamper、missing/unknownファイル、reparse path、exact revision/no-latest resolver。
- nested template/whole jq、loop lexical jq variable、multi-result拒否、D1 default/null、変更input conflict、prepared-only rowからのmaterialization、prepared input serialize/restoreと再評価なしreplay。
- partial child directoryの不修復、child-local variable mutationのreopen/idempotent replay、iteration vector別child DBの独立、child-free D5 scope plan。
- invalid outputでreceiptなし、valid outputのreceipt replay・detached result、I1-B test-only output factory非使用。
- `client_request_id` anchor validationを既存`strict_requests._REQUEST_ID` grammarに合わせた。I1-B golden digest/identityは変更していない。
- 実DBOS、外部Agent、production API/admission、運用stateは使用していない。

実行結果:

- I2 + I1-A/I1-B focused: **58 passed, 2 skipped**。skipはWindows symlink作成権限がないため。
- D1 contract/binding/variable/snapshot、D5 loop/frame/durable/admission関連 + module-size: **448 passed, 2 skipped**。skipはWindows symlink privilege条件。
- module-size単独: **24 passed**。
- Ruff check、Ruff format check、`mypy src`（173 source files）、`python -m compileall -q src tests scripts`: **PASS**。
- Full pytest、DBOS native child、Agent、運用root/API: **未実施**。
