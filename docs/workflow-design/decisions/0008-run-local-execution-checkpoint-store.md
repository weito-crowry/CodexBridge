# ADR 0008: run-local execution checkpoint store

- **Status:** R1-A承認済み実装契約（TaskHub #892 comment 2265、#898 comment 2266）
- **対象:** R1-A checkpoint data contract and SQLite store
- **関連:** [R1設計決定](../../workflow-design/README.md)、[ADR 0003: run-local変数DB](0003-run-local-variable-store-and-manifest-v2.md)、[ADR 0004: SQLite DDL](0004-sqlite-ddl-and-schema-migration.md)

このADRはR1-Aの永続データ契約を記録します。R1-Aは新しいrun-local execution_checkpoints.sqlite とその専用store APIだけを実装します。Workflow runtime、worker、DBOS、既存DB/API/MCP/GUIには接続しません。既存DBや旧Runは変更しません。

## Decision

各run directory内の execution_checkpoints.sqlite はschema v1を持ち、store_meta、run_binding、node_invocations、payloads、checkpoints、evidence_refs、run_lineageを所有します。variables.sqlite、Agent ledger、child ledger、DBOSは既存の正本のままです。このstoreはeffective node stateの補助記録であり、他DBと横断するatomic commitや外部副作用の証明を提供しません。

### Binding and invocation identity

run_bindingはrun ID、workflow ID、execution ID、definition ID/revision、source SHA-256、contract SHA-256、binding digest、normalized input SHA-256を記録します。binding全体のcanonical JSONとSHA-256も保存し、open時に期待binding、各identity column、保存digestを照合します。R1-Aは上流から渡されたbinding digestを再導出しません。

各node_invocations rowはexecution ID、definition ID/revision、node pointer、iteration vector、invocation ID、ordinal、scopeをcanonical JSONとして保存します。これら全体のSHA-256をinvocation keyに使います。iteration vector、child execution、scope、同じnode内のordinalが異なるinvocationは別identityになります。runtime固有のinvocation IDをこのstoreで合成しません。

### Payload and checkpoint

payloadsにはcanonical JSONとUTF-8 byte countを保存し、SHA-256をrun-local unique keyにします。同じrun内で同じcanonical JSONは一つだけ保存します。DB NULL referenceは値が欠けていることを示します。JSON nullはcanonical bytes nullを持つpayloadとして保存するため、欠損とnullを区別できます。

checkpointsは一つのinvocationにつきPRE、POSTをそれぞれ一件までappendできます。既存checkpointとcanonical contentが同じappendは既存rowを返します。異なるcontentは競合エラーです。POSTは同じidentityのPREを必要とし、PRE/POST rowとpayload、evidence refsは一つのSQLite BEGIN IMMEDIATE transactionでcommitします。失敗時はすべてrollbackします。

PREにはeffective input、variables、controlとinput provenanceを保存します。POSTにはeffective output、variables、control、next position、evidence refsとoutput provenanceを保存します。入力と出力のprovenanceは独立し、値の出所はEXECUTED、REUSED、PINNED、REPARSED、MOCKED、SKIPPEDのいずれかです。これらはWorkflow実行statusではありません。

controlはversionとstateを持つJSON payloadとして保存します。R1-Aはopaque JSONを保持し、具体的なruntime復元形式を決めたり生成したりしません。evidence refはtype、canonical JSON identity、identity SHA-256、参照先digestを持ちます。参照の存在は外部処理の成功やterminal状態を主張しません。

### Append-only lineage

全domain rowのUPDATE/DELETEをschema triggerで拒否します。run_lineageには元run ID、元binding digest、元checkpoint invocation identity/kind/digestをimmutable referenceとして記録します。lineageの書込は新runのstore内だけで完結し、元run databaseを開いたり変更したりしません。

### Limits and open behavior

初期論理上限はpayload一件あたり16 MiB、run内unique payload合計256 MiB、PRE/POST合計100,000 checkpointです。上限超過は明示的なcapacity errorを返し、既存データを削除しません。境界テストではprivate limit injectionを使えます。

初期化は明示APIのみです。open/read/listは既存databaseをrequiredとして扱い、作成、修復、migrationをしません。read-only openはSQLite mode=roとquery_onlyを使います。run directory、database、WAL/SHM sidecarのsymlink/junction検査、schema v1、binding、SQLite integrityとforeign keysを検査します。checkpointを返す際はidentity、canonical JSON、payload digest、checkpoint digest、evidence digestも検査します。database欠損、schema/binding/integrity不一致、未登録record、容量超過は異なるvalue-free errorで表します。

bounded list APIは一回あたり最大1,000件を返します。DB全履歴を一括返却しません。payload JSONはrepr、log、exception messageへ含めません。

## R1-A scope boundary

この契約はruntime復元可否の判断、旧Runのreparse、既存Runへのstore追加、strict v2/D6/loop/child integrationを行いません。runtimeの具体的なcontrol snapshot、write timing、復元判断はR1-B/C以降の設計契約に従います。既存のlegacy/strict/D6実行挙動はR1-Aで変更しません。

## Consequences

- effective PRE/POST valuesをrun-local DBの一つのtransactionで保存し、payloadはcanonical hashで重複排除できます。
- checkpointは保存済み値とidentityを返しますが、実行結果の正本、外部成功証明、runtime復元可否を示しません。
- 別ledger/DBOSとの複数DB atomicityは提供されません。
- R1-Aの合成store testは実Workflow runtime dogfoodの受入代替ではありません。
