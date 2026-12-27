# ADR 0008: run-local execution checkpoint store

- **Status:** R1-A/B/C1/C2実装済み、R1-C3統合検証済み、R1-D read-only解析実装済み、R1-E総合回帰・隔離benchmark・指定旧Run dogfood実施（2026-12-27）。[R1-E受入証跡](../phases/R1-E-acceptance-evidence.md)を参照。
- **対象:** R1-A checkpoint data contract and SQLite store; R1-B/C1/C2 runtime integration; R1-C3 verification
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

## R1-B: strict v2 non-D5 integration

R1-B connects the existing store only to the ordinary format-2 strict executor path. D5, loop, D6, child, legacy, restore, and old-run analysis remain outside this contract.

### New-run initialization and restart behavior

- The service initializes `execution_checkpoints.sqlite` after a new strict-v2 request reservation has been verified and before worker start. It uses the verified manifest binding. Strict v2 has no separate execution identifier, so `execution_id` is the manifest `run_id`.
- The reservation boundary is the only initialization path. An existing run, an idempotent request replay, or a restarted worker never creates or repairs this database. The executor opens it with `open_existing`; a missing or invalid store produces a value-free `execution_checkpoint / observation_unavailable` diagnostic and leaves normal execution unchanged.
- Initialization failure is best effort. The request still follows its existing execution path; the diagnostic is also best effort and cannot change the workflow result.

### Interpreter boundaries

- The interpreter receives an optional internal hook. With no hook, evaluation and control flow are unchanged.
- PRE is emitted after the effective task input and the exact phase variables/projections used by input preparation and operation evaluation are established, immediately before action execution. The PRE control payload records the node and current scope position.
- POST is emitted only after the action returned normally, output transformation and export/context reflection completed, and the branch directive and next position were resolved. `effective_output` is the transformed task output, never the raw action result. POST records the exact phase variables used, plus a verified variable mutation result when that task committed one; it does not reread a latest projection.
- PRE/POST use the manifest-bound execution identity and stable interpreter task identity, node pointer, iteration vector, ordinal, and scope. Invocation IDs are deterministic over those values and the binding digest. Identical replay content is idempotent through the existing store contract.
- A PRE write failure prevents POST for that invocation. Action, output, or export exceptions do not produce a successful POST. A normally returned Agent `FAILED` envelope is still the node's effective output and is not classified as successful Agent work.

### Evidence and failure handling

- POST evidence references contain only identities and digests verified from existing DBOS step envelopes, Agent ledger rows, and strict variable mutation records. Missing ledger evidence is omitted; it is never replaced with an inferred success claim.
- PED storage conflicts, capacity exhaustion, and write errors produce a value-free `execution_checkpoint / observation_unavailable` diagnostic. The diagnostic path is best effort. PED failure does not alter action results, workflow terminal state, or external dispatch count.
- Existing DBOS step definitions, names, order, identity, return values, variable mutation steps, and Agent dispatch behavior remain unchanged. No existing database schema is modified by R1-B.
- Large read/list expansion and append-time aggregate cost remain properties of the R1-A store. R1-B does not add broad scans or new aggregation work; observed isolated measurements belong in the R1-B implementation report.

## R1-C1: format-2 D5 and standard `for` loop integration

R1-C1 extends the existing strict-v2 PED connection to format-2 D5 structured loops and the ordinary non-D5 `for` operation. R1-B task boundaries and payload behavior remain in effect. This contract does not connect D6 or child executions, legacy execution, restoration/replay execution, or a restore API/GUI.

### Initialization and interpreter boundaries

- Only a newly reserved strict-v2 run may initialize its PED database. Existing-run replay and worker restart use `open_existing`; a missing or invalid PED is diagnostic-only and is never created or repaired for that run. The schema and binding contract are unchanged.
- The interpreter records actual invocation identity from its task identity, node pointer, scope, iteration vector, and ordinal. Loop-owner PRE is recorded before loop entry/action. Loop-owner POST is recorded only after the loop result, output/export projection, and next position have been resolved. Body nodes use their actual iteration scope, vector, and ordinal. A zero-iteration loop records the owner boundaries and has no body invocation.
- Control-transfer tasks record PRE before raising the existing signal. If their output or next position was not established, no POST is synthesized; versioned control stores the observed operation, target, source identity, and the explicit unavailable reason. A loop owner records verified result and signal facts, including propagation and the loop boundary that consumed the signal. Switch/branch execution remains an ordinary task boundary and is not classified as loop control.
- A missing or failed PRE prevents that invocation's POST. Recording errors, including serialization and evidence construction errors, are diagnostic-only and cannot alter loop behavior, task results, terminal status, or external dispatch.

### D5 evidence and preserved execution contract

- D5 evidence is attached only after the existing DBOS checkpoint step has returned its verified result, or after an existing variable mutation/Agent ledger record has been verified. Historical phase projection uses the value captured for that phase; a later read does not rewrite the earlier checkpoint.
- Existing D5 checkpoint provider calls, DBOS step names/order/identity/results, variable scope, and Agent dispatch sequence remain unchanged. Checkpoint evidence creation follows those calls and does not add or reorder a DBOS step.
- No existing run receives a PED database retroactively. No existing database schema is changed.

### Unsupported boundaries

R1-C1 does not add D6/child PED records, legacy support, restoration/replay behavior or APIs, GUI exposure, database migrations, or inference for unavailable signal-node output/next-position values. It does not treat a missing PRE as permission to fabricate POST data. These boundaries remain excluded from this contract.

## R1-C2: format-3 D6 root and child integration

R1-C2 connects the existing run-local store to new format-3 D6 root and child executions. Root and child each own a separate `execution_checkpoints.sqlite` in their existing execution directory. The root binding uses the verified root manifest identity. A child binding uses the existing child execution/workflow IDs and pinned child revision source, contract, definition binding, and normalized-input digests. The root run ID remains the store run ID; the child execution ID is the node invocation execution ID. Store identity does not change the child invocation digest, deterministic DBOS workflow ID, or child-ledger uniqueness key.

### Initialization and existing-child behavior

- Root PED initialization occurs only after a new format-3 reservation has been verified and before worker start. Idempotent request replay and worker restart never initialize or repair a store. The executor uses `open_existing`; missing or invalid PED produces a value-free diagnostic and does not change normal execution.
- A new child PED is initialized inside `_materialize_child`, after the pinned child manifest, normalized input, variables, and their binding have been materialized and validated, before the stage is atomically published. Initialization is best effort and cannot invalidate the child's existing durable records or alter its workflow identity.
- An existing child directory is only verified and opened. A present PED is inspected against the expected binding; a missing or invalid PED is diagnostic-only and is not created. PED database and SQLite sidecars are the only additional child-directory whitelist entries. Symlink/junction and child-file validation remain in force.

### D6 interpreter boundaries and verified evidence

- Root and child interpreters receive the existing optional checkpoint hook. It records the actual effective input and phase variables/control at PRE. POST follows normal action return, output transformation, export/context reflection, and branch/next-position resolution. Existing iteration vector, scope, and ordinal are used, including nested D5 loop execution. Identical node pointers in distinct root/child executions use distinct execution identities and stores.
- A parent child-call POST may include only evidence added after the existing prepare, materialize, DBOS child start/result/status checks, verified child output envelope, child-ledger receipt, and current child-output readback all succeed. The parent interpreter remains responsible for completing output/export/control and emitting POST. The child independently records its own nodes.
- D6 pure, Agent, and Git handlers keep their existing execution path. No successful external side effect is inferred from an ordinary POST. PED initialization, serialization, append, evidence, conflict, or capacity failures are value-free diagnostics only; they do not change workflow results, DBOS steps, child ledgers, dispatch counts, or terminal state. A missing PRE never produces POST.

R1-C2 does not change D6 observation journals, DBOS steps/schema, root/child manifest or child-ledger schema, contracts, or API/MCP/GUI/legacy paths. It does not backfill old runs or perform restore execution. DBOS replay/child-start fault reconciliation and historical D6 file-digest comparisons were verified in R1-C3.

## R1-C3: 統合検証結果と制限

- D5 の nested `for`/`while`、standard `for`、switch と loop-control の既存回帰で、実際の PRE/POST payload、時系列、scope、iteration vector、ordinal、branch/termination を確認した。checkpoint fault injection でも workflow terminal result と control flow は維持された。
- D6 の隔離実行で root、child、grandchild の独立 PED binding と normalized-input digest、各 execution identity、PRE/POST 値と順序を確認した。verified child receipt の `result_sha256` と DBOS native result digest、child workflow ID、parent binding の照合も確認した。
- D6 root crash 後の recovery で既存 DBOS child workflow ID と child ledger identity が維持され、同じ child result の再利用後に root が terminal success へ進むことを確認した。追加実行で child ledger unique key の重複は発生しなかった。
- Root/child PED の initialization、PRE、POST、evidence failure を注入し、通常の実行結果・terminal 状態を変えないことを確認した。旧 run および既存 child directory へ PED を遡及作成しない既存回帰も通過した。
- C1/C2 の production integration test を `915ae5e1f9d343c860d260726965f2bf38c1b9bb`、C1 merge `d5057abd047f1ed919f863f50c5386a721a5d7ba`、C2 merge `0ae4f17a86ef4e1d77c93312863c48f81fb36d6a` で各々隔離実行した。各 commit で projection 後の file-digest assertion が失敗した。差分は SQLite `-wal/-shm` sidecar の接続寿命による出現または消失で、projection response と terminal assertions はその前に通過していた。
- C3 では比較対象を永続非 SQLite file の byte digest、SQLite main file の byte digest、および query-only transaction から作った SQLite backup の schema・各 table row count・内容 digest に限定した。対応 main database を持つ SQLite `-wal/-shm/-journal` のみ除外する。main-file digest が変化しても SQL snapshot が一致する場合は不変として扱い、PED の `node_invocations`、`checkpoints`、`evidence_refs`、`payloads` の row count と digest は独立して照合する。修正後の production integration test は3回連続で成功した。
- 検証コマンドは `uv run pytest -q tests/test_workflow_execution_checkpoints.py tests/test_workflow_d1_i7c2_execution_checkpoints.py`（41 passed）、`uv run pytest -q tests/test_workflow_d6_i3a_native_child_execution.py`（31 passed）、`uv run pytest -q tests/test_workflow_d6_i5c1_reservation_storage.py`（14 passed）、および `test_saved_d6_api_runs_native_worker_and_projects_terminal_result`（3回、各1 passed）。

これらは隔離fixtureとfake providerによるローカル検証である。実外部 Agent/Git 副作用、稼働 Bridge の再起動、R1-D restore eligibility、R2/UI/API の実機受入は対象外で、実行していない。DBOS、child ledger、manifest、正本 DB の schema/identity/step を変更していない。

## R1-D: read-only recovery analysis

R1-D は指定された一つの既存 run の保存済み evidence を照合し、既存 run の continuation と derived checkpoint restoration を別々に評価する内部解析である。解析は実行許可ではなく、既存の Workflow API/MCP/GUI、worker control、restore、PIN、provider dispatch、ledger write を追加しない。format 2/3 の reservation と manifest、definition、input binding は既存の strict reader gate と D6 reservation verifier で確認する。旧 run は読むだけで、PED を遡及作成しない。

### Evidence sources and result shape

- 結果は指定 run ID、期待 workflow ID/request digest、確認した format、binding status、DBOS status/step summary、PED 件数と境界、variable frame/state/mutation 件数、Agent text reparse、D6 child/receipt summary、各 evidence の `verified` / `missing` / `mismatch` / `unsupported` / `unavailable` と理由コードを返す。raw DBOS payload、Agent final text、variable value は結果 repr、log、exception へ出さない。
- format 2 は strict reader gate が検証した reservation/manifest/definition/input binding と、既存の read-only PED、variable mutation、Agent ledger reader を使う。format 3 は D6 reservation/pinned revision と既存 child tree projection/ledger reader を使い、root/child の execution identity と digest domain を分けて照合する。要求された run/child ID を使い、別 run や latest projection で穴を埋めない。
- DBOS reader は当該 run の `dbos.sqlite` のみを `mode=ro` と `query_only` で開き、既存 path/symlink/junction 保護、schema と workflow identity を検査する。workflow status と operation rows は安定した function ID 順で bounded page として読む。pickle 等の output/error/serialization payload は deserialize せず、存在・hash など限定した metadata のみを返す。step payload digest の canonical domain を照合できない checkpoint evidence は `unsupported` とする。
- PED の read-only binding/schema/payload inspection と paginated listing を使い、PRE-only、POST-only、不整合、PRE/POST pair を個別に報告する。各 evidence reference は Agent ledger、variable mutation、D6 child ledger/receipt、DBOS binding に対応する identity/digest domain で再照合する。未対応 type を成功扱いにしない。
- variable evidence は既存 mutation ledger の frame/state/mutation audit と保存済み after-state digest を照合する。Agent ledger は保存済み request/result canonical digest と binding を確認し、保存 final text を当時の pure parser と response contract validator に渡す。JSON、fenced JSON、invalid JSON、contract mismatch、欠損、MAYBE_SENT の result 欠損を区別し、再解析値はメモリ内で保存済み result と比較する。provider wire bytes の完全一致は主張しない。
- D6 parent receipt evidence は既存 child binding、child workflow/execution identity、receipt result digest と projection facts を合わせて照合する。missing receipt と不一致は独立した finding とする。

### Decision boundary

- `existing_run_continuation` は当該 DBOS workflow の既存状態を評価する。確実な terminal status は `NOT_ELIGIBLE`。nonterminal または DBOS/binding evidence 不足は理由付き `UNKNOWN` とし、外部 dispatch 状態を再送で解決しない。
- `derived_checkpoint_restoration` は PED/control snapshot evidence を独立評価する。明確な binding conflict は `NOT_ELIGIBLE`。欠損・未対応・不確定 evidence は `UNKNOWN`。R3 control restore contract が未確定のため、保存 control JSON が読めても restore eligibility にはしない。`ELIGIBLE` は supported boundary の全必須条件を確認した場合に限る。この R1-D 実装では R3 contract 未確定のため `ELIGIBLE` を返さない。
- recovery analysis は全件 `UNKNOWN` に畳まず、確認できた run binding、DBOS status/operation metadata、variable history、Agent reparse、child receipt、PED boundary を個別に返す。解析は既存 DB を書き換えない。

### R1-D verification boundary

R1-D local verification covers strict format 2 and D6 format 3 binding, terminal/nonterminal DBOS states, old runs without PED, PRE/POST gaps, digest mismatch, unknown evidence types, opaque DBOS operation paging, saved Agent text parsing, D6 receipt evidence, and variable history consistency/missing cases. Tests use isolated databases; external provider dispatch and running Bridge restart remain out of scope. Live run analysis is separately recorded only when its configured read-only state root and allowed roots can be established without changing runtime configuration.

- 確認結果: focused recovery/D6 production integration tests は16 passed。関連する reader/PED/Agent/D6 regression batch は220 passed、1 skipped（Windows環境でsymlink作成不可）。最終コードの `ruff check src tests`、`ruff format --check src tests`、`mypy src`、`compileall`、`git diff --check` はすべて成功。
- 実運用run `run-fcb71b07695d41bdab01f961eba27773` のdogfoodは未実施。調査時点でconfigured allowed_rootsと完全reserved manifest verificationが未確認であり、実際の設定pathを特定せずに追加の設定を読み込まないため。Bridge再起動と外部dispatchも未実施。

## R1-E: 総合受入、実測、未確認事項

2026-12-27にdev `735bc2f9b8847a4bc7d381060c7ec3afef74738` を基点としてR1-Eを確認した。対象はR1-A〜Dの回帰・replay/fault injection、read-only旧Run解析、隔離worker recovery、およびPED有無の同一fixture store benchmark。仕様やR2/R3/UI/APIは変更していない。コマンド、実測、受入境界は[R1-E受入証跡](../phases/R1-E-acceptance-evidence.md)に記録する。

- 関連pytest 8ファイルは117 passed。D5/D6 fault injection、保存済みAgent text再解析、missing/corrupt/uncertain evidence、旧RunのPED非作成、D6 root/child recovery、read-only projection不変を隔離fixtureで確認した。
- 稼働設定から解決したstate rootに指定旧Runがあり、RecoveryAnalyzerはformat 2 bindingをverifiedとした。既存PEDは欠損、Agent保存textの再解析はmismatch、DBOSはSUCCESS。解析前後にrun内20ファイルの内容・集合に変化はなかった。ContinuationはterminalのためNOT_ELIGIBLE、checkpoint storeがないためderived restorationはUNKNOWN。state rootには既存PED databaseがなく、PEDありrunの追加dogfoodはNOT_RUN。
- Windows 11 / Python 3.14.10の隔離store benchmarkでは500 node pairs / 1,000 checkpointのappend pair平均30.795ms、p95 36.606ms、elapsed 15.399s、list 1,000件 1,015.351ms、DB 1,871,872 bytes。PEDなしの同じfixture loopは1.791ms、DBなし。#2277のR1-B報告（37.403ms/pair、p95 50.861ms、list 1,000件 1,805ms、DB 1.45MB）と件数・store APIは対応するが、旧payload/variable byte sizeが記録されていないためDB容量の厳密比較はしない。
- 稼働Bridgeは観測のみで再起動せず、外部Agent/Git dispatchは0件。実運用restart、実dispatch、既存PED run dogfoodは受入範囲外または対象なしとして未実施。測定はisolated store benchmarkであり、全Workflow runtime throughputを表さない。
