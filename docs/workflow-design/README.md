# Workflow設計書

## この文書群の位置づけ

本書群は、Workflow機能の基本仕様と段階的な詳細設計を管理する場所です。実装済み機能の説明と今後の設計案を区別します。

- **基本仕様 v0.2** はユーザー合意済みの方針です。正式な要件一覧は [requirements.md](requirements.md) に記録します。
- **D1の詳細設計** はformal design statusとして **DRAFT** を維持します。現行D1 implementationと、今回の明示migration・default-OFF設定のoperator opt-in・実機pure-variable/single Codex-job smokeを含むtested operational scopeは、documented caveats付きで受入済みです。現在のdeploymentでは両strict flagが明示設定で有効ですが、config/codeのdefaultはOFFです。全設計ケースや一般的なproduction rolloutの承認を意味しません。最終証跡は[I8-B evidence](phases/D1-I8B-final-acceptance-evidence.md)を参照してください。
- **D2** のformal design statusは **DRAFT** のままです。D2-I0〜I6の実装と今回のoperational main pathは留保付きで受入済みです。対象範囲、未解決事項、未実施項目は[D2-I6-C closeout / I6-B live acceptance evidence](phases/D2-I6B-live-acceptance-evidence.md)を参照してください。これは全設計ケース、全実機シナリオ、full suiteのPASSを意味しません。D3はI1/I2のrecipe・隔離検証とI3 closeoutを記録し、isolated composition scopeを留保付きで受入済みです。formal designはDRAFT、実機D3合成は未実施です。D4はformal design DRAFTを維持し、I1資材を用いたI2実機受入を13/13 PASSとして記録し、I3の文書closeoutを完了しました。この受入は記録した単一runとoperator条件に限定され、formal design全体の承認ではありません。[D3詳細設計とI3証跡](phases/D3-judgment-review.md)、[D4設計とI3受入証跡](phases/D4-single-repair-vertical.md)、[D4-I3 evidence](phases/D4-I3-acceptance-evidence.md)を参照してください。
- **D5** のformal design statusは引き続き **DRAFT** です。I5のrecipe・隔離検証と、I6の単一実機runによる正常系operational scopeの受入は別々に記録します。I6受入の範囲・証跡・未実施項目は[D5-I6 operational acceptance evidence](phases/D5-I6-operational-acceptance-evidence.md)を参照してください。これはD5 formal design全体、recovery、性能、一般的なproduction rolloutの承認ではありません。D5 formal designの状態と受入範囲に変更はありません。
- **D6** は詳細設計 **DRAFT** です。I0〜I5-C2の実装・隔離検証後、ユーザー実施のrequests schema v1→v2 migrationとBridge再起動を経て、I6でpure root/childの実機受入、Agent root+childの実行、修正後の認証済みread-only Agent list/detail API確認を行いました。記録したruntime scopeは受入済みですが、Agent runの保存済みbusiness resultは`accepted=false`/`review_verdict=UNKNOWN`のままです。保存済みreview応答を修正schemaでoffline再評価すると期待値になりますが、recipe修正後の実Agent再実行やlive `accepted=true`は未確認です。証拠と限界は[D6-I6 operational acceptance evidence](phases/D6-I6-operational-acceptance-evidence.md)に記録し、手順・経緯は[D6-I6 preparation](phases/D6-I6-operational-acceptance-preparation.md)と[recipe](phases/d6-i6-acceptance-recipe/README.md)を参照してください。`strict_child_workflows_enabled`のdefault OFFを維持します。I6の受入は全設計ケースや一般的なrolloutの承認ではなく、formal designもDRAFTのままです。I0 runtime contract、I0 PoC、I1-A/B、I2、I3-A/B、I4、I5-A/B/C1/C2の設計・証跡文書は各リンク先を参照してください。#232 P4の単一実機性能受入は[P4 evidence](phases/issue232-P4-operational-performance.md)に記録済みです。#221のstartup/terminal timing、raw request stateとの不一致は未解決事項としてI6 evidenceに記録しています。
- **D7** はformal design **DRAFT** を維持します。[D7-I0設計記録](phases/D7-multi-issue-git-aggregation.md)にI0–I5境界を記録し、I1 pure composition、I2 fake-provider Agent composition、I3 Git observation/stage/local commit/ordinary pushとcheckpoint recovery、I4 fake-providerのmulti-issue isolated recipeを受入範囲別に記録しました。I5-A full suiteは5,052件収集、5,006 pass・19 fail・27 skip、exit 1で、failure-only serialは15 pass・4既知Console fail、exit 1でした。並列と`PYTHONPATH`の影響は切り分けられていません。I5-Bの単一実機batchは2 Issue accepted、独立fixture test 4/4、local bare remote readbackを確認し、**今回限定scopeは受入済み**です。[I5-B evidence](phases/D7-I5-operational-acceptance-evidence.md)を参照してください。外部remote/credential helper/hooks、一般rollout、厳密remote CAS、source size上限に近いI4 child（63,737 bytes）、既存module-size 46件は残る制約です。#242/#243/#221/#245はopen課題として継続し、D8ではI0–I2-D、I3-A/B、I4-A/B、I5/I6とI7の限定scopeを記録しています。I7-Eで一覧/定義管理とroot/child graphのoperator確認を記録しましたが、I3/I4/I5全機能のGUI操作と一部manual scopeは未確認です。
- **D6-I5-C1** では、D6用のprivate saved-definition経路、明示的requests v1→v2 migration、graph-bound root manifest v3とreadonly reservation verificationを実装し、隔離stateで検証しました。migrationの運用実行、public save/start、worker/admission/status projectionはC2以降であり、実運用では未使用です。[I5-C1 evidence](phases/D6-I5C1-reservation-and-storage.md) を参照してください。
- **D6-I5-C2** では、明示opt-inのproduction execution pathとtemp stateのAPI-to-worker縦断を検証します。全体pytest・計測条件・結果は [I5-C2 evidence](phases/D6-I5C2-production-integration.md) を参照してください。運用migration/Bridge変更/実Agentは本工程の対象外です。
- 現行実装と将来案の差分は [architecture.md](architecture.md) に記載します。
- **D8** はformal design **DRAFT**です。I0–I6の限定scope実装・focused検証に加え、I7-A統合準備、I7-Bのoperator受入、I7-C/Dの一覧性能・Qt transport修正、I7-Eのoperator GUI closeoutを記録しました。Console所有Bridge起動後のrun/definition一覧とroot/child実行graphは限定scopeで実機確認済みです。events tab/child graph drilldown等の手動確認、live MCP parity、loaded source SHAは未確認です。I2-B2は直接観測で目的を満たすためD8範囲から除外し、pickle本文解析を行いません。

  [D8-I0初期設計](phases/D8-I0-gui-mcp-management.md)、[I1-A記録](phases/D8-I1A-v3-task-projection.md)、[I1-B記録](phases/D8-I1B-definition-graph-parity.md)、[I2-A記録](phases/D8-I2A-child-agent-evidence.md)、[I2-B1記録](phases/D8-I2B1-checkpoint-evidence.md)、[I2-C1記録](phases/D8-I2C1-node-observation-journal.md)、[I2-C2記録](phases/D8-I2C2-loop-control-observation.md)、[I2-C3記録](phases/D8-I2C3-node-observation-reader.md)、[I2-D記録](phases/D8-I2D-execution-projection-api.md)、[I3-A記録](phases/D8-I3A-saved-definition-management.md)、[I3-B記録](phases/D8-I3B-saved-run-start.md)、[I4-A記録](phases/D8-I4A-graphical-definition-editor.md)、[I4-B記録](phases/D8-I4B-graphical-structure-editing.md)、[I5実行可視化記録](phases/D8-I5-execution-visualization.md)、[I6 MCP parity記録](phases/D8-I6-mcp-parity.md)、[I7-A統合・受入準備](phases/D8-I7A-integration-acceptance-preparation.md)、[I7-B実機証跡](phases/D8-I7B-live-acceptance-evidence.md)、[I7-C一覧性能・GUI修正](phases/D8-I7C-list-performance-and-gui-fixes.md)、[I7-D2 Console transport確認](phases/D8-I7D2-console-workflow-list-transport.md)、[I7-E operational closeout](phases/D8-I7E-operational-closeout.md)を参照してください。

## Workflow性能改善の完了範囲

Issue #241のP0–P5B性能調査・限定改善・受入は記録済みで、#241はclose済みです。各段階の入口は[P0/P1](phases/workflow-perf-P0P1-test-profile.md)、[P2-A](phases/workflow-perf-P2A-result-wait.md)、[P2-B](phases/workflow-perf-P2B-graph-validation.md)、[P2-C](phases/workflow-perf-P2C-pytest-parallel.md)、[P2-D](phases/workflow-perf-P2D-windows-test-path.md)、[P3-A](phases/workflow-perf-P3A-admission-profile.md)、[P3-B](phases/workflow-perf-P3B-admission-candidates.md)、[P4-A](phases/workflow-perf-P4A-terminal-admission-sync.md)、[P4-B](phases/workflow-perf-P4B-worker-exit-sync.md)、[P4-C](phases/workflow-perf-P4C-readiness-race.md)、[P5-A](phases/workflow-perf-P5A-integrated-test-acceptance.md)、[P5-B実運用限定受入](phases/workflow-perf-P5B-operational-acceptance.md)です。

この完了範囲はWorkflow全体の受入ではありません。formal D1–D8 design statusは引き続きDRAFTです。D7-I0–I3-C3の設計・隔離実証を順次記録しています。P3-C readiness/GET高速化は実運用で効果を確認するまで保留です。残課題は#242（Console専用summaryと実機表示は確認済みだが、verified list latencyは未改善）、#243（不確定raw v3 running候補）、#221（readiness/terminal raceの歴史的原因は未確定）、#245（historical HTTP v1/v2で`run_integrity_invalid`なし・partialを確認済み。merge後にChatGPTがclose判断）で追跡します。

P5-Aの全suite実行は8 workerで4,922件収集、4,891 pass・4 fail・27 skip、pytest/driver exit 1でした。4件は既知Console failureです。全体Ruffもexit 1（check 95件、format 10 files）、module-size gateは既存46件でexit 1でした。これらの記録はP5-Bで変更していません。詳細と静的検査結果は各段階の証跡を参照してください。

## 文書目次

| 文書 | 状態 | 内容 |
| --- | --- | --- |
| [Issue #266 L1: 独立したグラフLayout Revision](phases/issue266-layout-revisions.md) | L1 store/APIを実装。L2–L8は後続 | v1 payload、exact graph pointer検証、immutable SQLite history、独立CAS REST契約 |
| [基本仕様 v0.2](requirements.md) | 合意済み | Workflowの構造、修正反復、判定、変数、契約、実行履歴、操作面 |
| [現行実装とターゲット構成](architecture.md) | 現状記録 / 将来構成案 | OWS、DBOS、保存定義、request ledger、MCP、Consoleの現状と拡張境界 |
| [Workflow性能改善 P0–P5B](phases/workflow-perf-P5B-operational-acceptance.md) | #241 close済み（限定scope）。関連open issueは個別追跡 | 計測、限定改善、P5-A総合テストとP5-B実運用限定受入の入口。formal D1–D7設計承認を意味しない |
| [D7-I0: 複数Issue Workflow集約とGit連携](phases/D7-multi-issue-git-aggregation.md) | DRAFT（I0–I4隔離実証、I5-A準備/回帰、I5-B限定実機scope受入） | ordered batch contract、pinned single-Issue child、D6 v3 Git integrationとI4参照recipe。formal D7 design/一般rolloutの承認ではない |
| [D8-I0: Workflow GUI管理・実行表示とMCP拡充](phases/D8-I0-gui-mcp-management.md) | DRAFT（初期設計。後続sliceの限定実装状態を追記） | GUI定義編集と実行graph、D6 v3 read-only projection、MCP/HTTP parityの初期境界 |
| [D8-I1-A: v3 tasks/task-events read-only projection](phases/D8-I1A-v3-task-projection.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | pinned root graphからのpartial tasks、空events cursor、tamper時のunavailable、v2 coverage理由の互換修正 |
| [D8-I1-B: definition graph HTTP/MCP parity](phases/D8-I1B-definition-graph-parity.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | 既存projectorの共通化、D6 capability/flag経路、exact/latest revisionとadapter契約の照合 |
| [D8-I2-A: verified child/Agent evidence内部構造](phases/D8-I2A-child-agent-evidence.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | 同一検証snapshot由来のchild/Agent identityと状態。private型のみ、API wire変更なし |
| [D8-I2-B1: pure/Git observe checkpoint evidence](phases/D8-I2B1-checkpoint-evidence.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | portable JSONのみを検証。現行fixtureのDBOS step serializationは`py_pickle`のため実checkpointはopaque計上 |
| [D8-I2-C1: D6 native node observation journal](phases/D8-I2C1-node-observation-journal.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | root/child attemptとtask lifecycleをappend-only sidecarへ記録。補助telemetry、public API未接続 |
| [D8-I2-C2: loop/control observation coverage](phases/D8-I2C2-loop-control-observation.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | journal schema v2、反復/分岐/control/failure観測。schema v1はmigrationせず、private readerへ接続 |
| [D8-I2-C3: node observation reader](phases/D8-I2C3-node-observation-reader.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | schema 1/2 read-only reader、verified scopeのtyped partial evidence。public API/MCP/page未接続 |
| [D8-I2-D: execution evidence tasks/events API](phases/D8-I2D-execution-projection-api.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | 既存HTTP/MCP tasks/eventsでD6 v3 schema 2を公開。legacy/STRICT_V2はschema 1へfallback。cursor race barrierとresponse capを維持 |
| [D8-I3-A: saved definition management GUI](phases/D8-I3A-saved-definition-management.md) | 限定scopeを実装・focused検証済み。D8 formal designはDRAFT | 保存定義のlist/revision/YAML/contract/validate/create/update。saved run startはI3-B |
| [D8-I3-B: saved run start GUI](phases/D8-I3B-saved-run-start.md) | 限定scopeを実装・focused検証済み。I7-B2 saved revision run、I7-E一覧/detail/graph表示をoperator確認。D8 formal designはDRAFT | immutable revisionからのJSON/workspace入力、同一request retry、成功後のrun list選択 |
| [D8-I4-A: graphical definition editor](phases/D8-I4A-graphical-definition-editor.md) | 限定scopeを実装・focused検証済み。I7-B2/Eでgraph編集/labelの一部をoperator確認。D8 formal designはDRAFT | lossless YAML draft adapter、local node/scope/edge view、限定property fragment編集。構造変更はI4-B |
| [D8-I4-B: graphical structure editing](phases/D8-I4B-graphical-structure-editing.md) | 限定scopeを実装・focused検証済み。I7-B2/Eでrename/save/labelの一部をoperator確認。D8 formal designはDRAFT | source CAS/局所patchによるnode追加/削除/move/rename、continuation/switch case、D5 loop template、1操作undo。曖昧/未対応構造はYAML fallback |
| [D8-I5: read-only execution visualization](phases/D8-I5-execution-visualization.md) | 限定scopeを実装・focused検証済み。I7-B2/Eでroot/child/attempt/iteration表示の一部をoperator確認。D8 formal designはDRAFT | schema2 opt-in、root/child/attempt/iteration drilldown、pinned revision graph、event cursor/barrier、visible polling、child graph failure cache |
| [D8-I6: existing Workflow MCP parity](phases/D8-I6-mcp-parity.md) | 限定scopeを実装・focused検証済み。I7-BのGUI dogfoodは別記録。D8 formal designはDRAFT | definition list/get/validate/create/updateのD6-aware HTTP共通処理、既存tool permission/cap/error差維持、I5小修正。新toolなし |
| [D8-I7-A: integration acceptance preparation](phases/D8-I7A-integration-acceptance-preparation.md) | I7-A時点の統合検証・I7-B準備記録。後続実機結果は別記録。D8 formal designはDRAFT | Windows full/focused results、isolated D6 root/child→HTTP/MCP schema2→Qt、performance sample、operator手順 |
| [D8-I7-B: live acceptance evidence](phases/D8-I7B-live-acceptance-evidence.md) | operator報告による限定実機scope受入。MCP parity/loaded source SHAは未確認。D8 formal designはDRAFT | #245 historical HTTP v1/v2 read-only、saved root/child GUI runとschema2 counts、GUIで発見した遅延・表示問題 |
| [D8-I7-C: list performance and GUI fixes](phases/D8-I7C-list-performance-and-gui-fixes.md) | GUI専用summary経路・表示修正を実装しfocused検証。post-restart HTTPはI7-D1で確認。D8 formal designはDRAFT | verified listのprofile、unverified summary契約、readonly local timing、graph label contrast、definition list metadata |
| [D8-I7-D2: Console workflow list transport](phases/D8-I7D2-console-workflow-list-transport.md) | Qt run-summary HTTP error分類を限定修正しfocused検証。後続I7-EでConsole ownership修正後の一覧表示を確認。D8 formal designはDRAFT | post-restart HTTP/Qt計測、403/404/500分類、外部managed BridgeとWorkflow readinessの切り分け |
| [D8-I7-E: operational closeout](phases/D8-I7E-operational-closeout.md) | operator報告・screenshotsによる限定operational scope受入。formal D8はDRAFT | Console管理Bridge後のrun/definition一覧とroot/child graph、未確認manual scope、Issue判定留保 |
| [D7-I1 pure recipe/evidence](phases/d7-i1-multi-issue-pure-recipe/README.md) | I1 isolated scope tested | root/child YAML/contracts、samples、native DBOS testと受入範囲 |
| [D7-I3-B Git runtime evidence](phases/D7-I3B-git-runtime.md) | I3-B isolated scope tested | verified D6 v3 root/child Git observation、DBOS durable-step replay、制約と未実施範囲 |
| [D7-I3-C1 local commit evidence](phases/D7-I3C1-local-commit.md) | I3-C1 isolated scope tested | staged-index fingerprint、unreachable candidate prepare、exact candidate/ref CAS applyと再適用reconciliation。runtime/stage/pushなし |
| [D7-I3-C2-A commit runtime evidence](phases/D7-I3C2A-commit-runtime.md) | I3-C2-A isolated scope tested | D6 v3 root inspect_index→child commit_staged、分離DBOS prepare/applyとref apply後crash recovery。stage/pushなし |
| [D7-I3-C2-B stage runtime evidence](phases/D7-I3C2B-stage-runtime.md) | I3-C2-B isolated scope tested | D6 v3 root inspect_index→child stage_paths→commit_staged、分離DBOS prepare/applyとindex apply後crash recovery。pushなし |
| [D7-I3-C3 push runtime evidence](phases/D7-I3C3-push-runtime.md) | I3-C3 isolated scope tested | D6 v3 root→pinned child push_commit、通常nonforce push、DBOS apply checkpoint前crash recoveryをTemp bare remoteで検証。I4/I5なし |
| [D7-I4 Agent+Git recipe/evidence](phases/d7-i4-multi-issue-git-recipe/README.md) | I4 isolated scope tested | D5 Agent wire、observed path policy、明示stage/local commit、batch-level ordinary pushをTemp DBOS/Git/local bare remoteで検証。I5-Bは別途単一run限定scopeを受入 |
| [D7-I5-A operational acceptance preparation](phases/D7-I5-operational-acceptance-preparation.md) | 準備・統合前回帰を記録 | allowed-root配下の専用Git fixture、I5-B operator helper、全suite結果とfailure-only serial再確認 |
| [D7-I5-B operational acceptance evidence](phases/D7-I5-operational-acceptance-evidence.md) | 単一batch限定scope accepted | 実Agent 6 invocation、2 Issue accepted、independent unittest、commit chain/local bare remote readback。外部remote等は未検証 |
| [ADR 0001: 構造化ループ](decisions/0001-structured-loops.md) | Accepted（基本方針） | 新規修正ループに任意ジャンプを使わない方針と互換性 |
| [ADR 0002: contractのrevision保存と正規化](decisions/0002-contract-storage-and-normalization.md) | Proposed（レビュー待ち） | contract revision保存、hash binding、strict input normalizationの設計候補 |
| [ADR 0003: run-local変数DBとmanifest v2](decisions/0003-run-local-variable-store-and-manifest-v2.md) | Proposed（レビュー待ち） | run別変数DB、DB移行、request binding、strict v2回復・replayの設計候補 |
| [ADR 0004: SQLite DDLとschema migration](decisions/0004-sqlite-ddl-and-schema-migration.md) | Proposed（レビュー待ち） | definitions/request/variable DBのDDL案、validator、upgrade/rollback gate |
| [ADR 0005: 起動排他・resource cap・Windows ACL](decisions/0005-startup-exclusion-resource-limits-windows-acl.md) | Proposed（レビュー待ち） | controller排他、旧版upgrade gate、NTFS ACL/path保護、strict v1上限案 |
| [ADR 0006: 公開HTTP/MCP契約・ETag v2・エラー互換](decisions/0006-public-api-mcp-etag-error-contract.md) | Proposed（レビュー待ち） | optional contract、legacy/v2 ETag、strict run responseとエラー/status互換の設計案 |
| [ADR 0007: OWS call adapterによるstrict変数操作](decisions/0007-variable-call-adapter.md) | Proposed（レビュー待ち） | OWS Schemaを変更せずstrict revision内のcodexbridge-variable callを許可する案 |
| [ADR 0008: run-local execution checkpoint store](decisions/0008-run-local-execution-checkpoint-store.md) | R1-A〜E 実装・限定検証済み。範囲は [R1-E 証跡](phases/R1-E-acceptance-evidence.md) を参照 | PRE/POST の保存、D5/D6 接続、復旧解析、旧 Run の読み取り |
| [R2 データインスペクターと固定データ](phases/R2-data-inspector-and-debug-profiles.md) | R2-A〜E 実装・隔離検証 | 呼び出しの選択、入出力・変数・由来、固定値の履歴、HTTP・MCP・Console V2 |
| [D1: 共通入出力契約・変数・スコープ](phases/D1-input-output-variables.md) | DRAFT（formal design status。実装と今回tested operational scopeは受入済み） | contract、変数スコープ、永続化、DBOS回復、検証と受入条件の詳細設計案 |
| [D1実装スライス計画](phases/D1-implementation-plan.md) | I0-I8 implementationとcurrent tested operational scope ACCEPTED with documented caveats。D1詳細設計はDRAFT | 実装証跡、運用受入、D1 traceabilityと残件 |
| [D2: 汎用Agent呼び出し・埋め込みプロンプト](phases/D2-agent-nodes.md) | DRAFT（formal design。I0-I6実装とoperational main pathは留保付き受入済み） | 汎用実行方針、Provider契約、永続実行、互換境界、実装工程案 |
| [D3: 判定・レビューの合成](phases/D3-judgment-review.md) | DRAFT（formal design。isolated composition scopeを留保付き受入。実機D3合成・D4未実施） | Machine/Agent/Combined判定、review合成とI3受入証跡 |
| [D4: 単一修正・検証・受入の縦断実証](phases/D4-single-repair-vertical.md) | DRAFT（formal design。I1資材を使ったI2 current operational scopeは13/13 PASS、I3文書closeout済み） | D1/D2/D3既存wireの合成、test実行Agent、判定・review、[I1保存recipeとoperator手順](phases/d4-i1-single-repair-recipe/README.md) |
| [D5-I0: 構造化ループ・scope実行契約](phases/D5-I0-structured-loop-runtime-contract.md) | DRAFT（formal design。I1–I5 implementation/isolated evidenceと、I6単一runの正常系operational acceptanceは留保付きで記録） | For/While/Repeat-Until、Break/Continue、frame、DBOS回復、[D5-I5 recipe](phases/d5-i5-repair-loop-recipe/README.md)、[I5 evidence](phases/D5-I5-recipe-evidence.md)、[I6 evidence](phases/D5-I6-operational-acceptance-evidence.md) |
| [D6-I0: 子Workflow実行契約](phases/D6-I0-child-workflow-runtime-contract.md) | DRAFT（native DBOS child feasibility PoCのみ実証、製品実装なし） | 静的pinned revision参照、root/child identity、native child/replay境界、[I0 PoC evidence](phases/D6-I0-child-workflow-runtime-poc-evidence.md) |
| [D6-I1-A: 子Workflow wire・静的graph](phases/D6-I1A-static-child-graph.md) | DRAFT（private validator/compilerの隔離実装。保存/admission/実行は未接続） | strict pinned revision参照、task-tree wire、immutable graph plan、domain-separated digest |
| [D6-I1-B: versioned root/child bindingとinvocation ledger](phases/D6-I1B-child-binding-and-ledger.md) | DRAFT（private binding/ledgerの隔離実装。production reservation/admission/dispatch未接続） | manifest v3、graph-bound request digest、子invocation identity、root-local immutable prepared rowsとresult receipt |
| [D6-I2: child snapshot・入力正規化・変数・return境界](phases/D6-I2-child-snapshot-and-contract.md) | DRAFT（private snapshot/preparation/variable/receiptを隔離検証。production save/admission/worker/DBOS未接続） | graph到達revisionの固定snapshot、明示入力評価とD1正規化、子専用variables.sqlite、contract検証済みreturn receipt |
| [D6-I3-A: native DBOS child実行](phases/D6-I3A-native-child-execution.md) | DRAFT（隔離DBOS start/joinとpure縦断。production接続なし） | root/child native workflow、pinned pure task実行、child result receipt |
| [D6-I3-B: durable変数・親子状態projection](phases/D6-I3B-durable-variables-and-projection.md) | DRAFT（隔離D1変数durabilityとprivate read-only tree projection。production接続なし） | root/child独立変数scope、DBOS replay hooks、tree status/evidence検証 |
| [D6-I4: native親子実行の障害復旧・冪等性](phases/D6-I4-native-recovery.md) | DRAFT（I4 schema v2とisolated DBOS crash/replay・status整合。production接続なし） | prepared input再利用、child mutation/receipt recovery、limited cross-database reread |
| [D6-I5-A: D5構造化ループとnative child統合](phases/D6-I5A-structured-loop-integration.md) | DRAFT（隔離D5 loop/native child実行とrecoveryのみ。Agent/production接続なし） | D5 plan・scope・durable checkpointを既存Interpreter/native child executorへ接続 |
| [D6-I5-B: Agent統合](phases/D6-I5B-agent-integration.md) | DRAFT（隔離DBOS・fake providerでD2/D5 Agent経路を検証。production接続なし） | root/childごとのAgent ledger、durable dispatch、tree projectionとownership inventory |
| [D6-I5-C1: 保存定義・requests v2・v3 root reservation](phases/D6-I5C1-reservation-and-storage.md) | DRAFT（private saved-definition/repository、明示migration、root reservationを実装。public worker/admission/status未接続） | D6 exact revision保存、requests schema v2、graph-bound root manifest v3とreadonly予約検証 |
| [D6-I5-C2: 製品実行経路統合](phases/D6-I5C2-production-integration.md) | DRAFT（saved APIからworker/statusまで統合、default OFF。実運用migrationとI6未実施） | opt-in設定、admission、DBOS root/child worker、read-only projection、Agent ownership/cleanup |
| [D6-I6: 実機受入・closeout](phases/D6-I6-operational-acceptance-evidence.md) | 記録したpure/Agent実行基盤とread-only Agent API範囲を留保付き受入。保存済みAgent business resultは`accepted=false`、recipe修正後の実Agent再実行なし。formal DRAFT | pure/Agent root-child実行、DBOS/receipt/turn証拠、認証済みGET確認、制約と残件 |

## Phase一覧

各phaseの状態は設計文書の成熟度を表します。PLANNEDは実装済みを意味しません。phase名と境界は、後続の設計レビューで更新できます。

| Phase | 概要 | 状態 |
| --- | --- | --- |
| D1 | Workflow共通入出力契約、変数宣言、Workflow・Issue・Attempt相当のスコープ | **DRAFT（formal design status。current implementationと今回tested operational scopeはdocumented caveats付き受入済み）** |
| D2 | 汎用エージェント呼び出し・埋め込みプロンプト | **DRAFT（formal design。I0-I6実装とoperational main pathは留保付き受入済み）** |
| D3 | 機械判定・エージェント判定・レビュー | **DRAFT（formal design。isolated composition scopeを留保付き受入。実機D3合成・D4未実施）** |
| D4 | 単一Issue相当の修正要求・1回修正・実test検証・review・受入の縦断実証 | **DRAFT（formal design。I1資材を用いたI2 operational acceptance 13/13 PASS、I3文書closeout済み）** |
| D5 | While / Repeat-Until / Break / Continue、有界反復 | **DRAFT（formal design。I6の記録済み単一正常系operational scopeは留保付き受入済み。recovery/performance/general rolloutは未受入）** |
| D6 | サブWorkflow呼び出し・親子永続化・引数戻り値 | **DRAFT（opt-in production pathを統合。ユーザーによるmigration後に記録済みI6 runtime scopeを受入。Agent live business resultはaccepted=falseのまま、recipe修正後のreal rerunなし、一般rollout/recovery/performance未受入）** |
| D7 | 複数Issue For・Git連携・結果集計 | **DRAFT（I0–I4設計/隔離scopeとI5-A/B限定実機scopeを記録。今回のI5-B正常系scopeのみ受入済み。一般rollout、外部remote、formal designは未受入）** |
| D8 | GUI編集・実行表示・MCP管理拡充 | **DRAFT（I0〜I6限定scope、I7-A準備、I7-B〜Eの限定実機scopeと証跡を記録。live MCP parity/一部manual scope未確認、I2-B2除外）** |
| R4 | Workflowデバッガーの境界制御 | [R4-A debug session store](phases/R4-A-debug-session-store.md)、[R4-B DBOS runtime接続](phases/R4-B-debug-runtime-integration.md)、[R4-C Step・復旧証跡](phases/R4-C-debug-step-recovery-evidence.md)、[R4-D read-only inspect・jq preview](phases/R4-D-debug-inspection-evidence.md)、[R4-E1 HTTP control](phases/R4-E1-debug-control-http-api.md)、[R4-E2 MCP control](phases/R4-E2-debug-control-mcp.md)、[R4-E3 Console control](phases/R4-E3-console-debug-control.md)を実装・隔離検証。実機E2EはR4-F |

## 用語と状態

- **合意済み**: 基本仕様 v0.2 に記された製品方針。個々の実装詳細まで確定したことを示しません。
- **Accepted**: ADRが記録する基本方針。ADR 0001は構造化ループを採る方針を示し、既存機能に新しいLoop機能が実装済みであることを意味しません。
- **DRAFT**: 詳細設計案。レビュー・変更の対象であり、最終承認前です。
- **Implementation accepted / isolated GO**: 対象実装と隔離検証の受入状態です。この記載単独ではproduction DB migrationやruntime enablementの実施記録を示しません。今回実施済みのcurrent deployment operational acceptanceは次項と[I8-B evidence](phases/D1-I8B-final-acceptance-evidence.md)に分けて記録します。
- **Current D1 operational acceptance**: 明示移行済みdeploymentと記録済み実機dogfoodを含む、今回の対象範囲の受入です。現在のoperator設定は明示opt-inで有効、他deployment向けのconfig defaultはOFFです。未検証・DEFERRED項目や一般的なrelease判断は[I8-B evidence](phases/D1-I8B-final-acceptance-evidence.md)に残します。
- **Current D4 operational acceptance**: 保存recipeを使った特定の実機runとoperatorの独立post-test、13項目の受入checkを記録した範囲です。formal D4 design statusや一般的なproduction rolloutを承認するものではありません。[D4-I3 evidence](phases/D4-I3-acceptance-evidence.md)に証跡と限界を記録します。
- **Current D5 operational acceptance**: D5-I5 recipeを使った特定のI6実機runで、2回のrepair/verification/reviewによるNG→OK正常系、独立post-test、DBOS/Agent証跡を確認した範囲です。formal D5 design statusはDRAFTのままです。readiness/reconciliation、公開API最終GET、recovery、性能最適化、他recipeや全分岐の受入を含みません。[D5-I6 evidence](phases/D5-I6-operational-acceptance-evidence.md)に限界を記録します。
- **Proposed**: ADRに記録した設計候補。レビュー待ちであり、Acceptedではありません。
- **PLANNED**: 概要のみの予定。詳細設計・実装・受入は未完了です。
- **Legacy mode**: 共通contractが結び付いていない既存Workflow定義を、保存済み内容の従来検証・実行挙動のまま扱う互換モード案です。
- **Strict contract**: revisionに明示的に結び付けた入力Schema、出力Schema、変数宣言を使うopt-in方式の案です。
- **Unknown / UNKNOWN**: 結果を確定できない状態。成功・失敗に読み替えず、再送もしません。

## 依存関係

基本仕様と現在の責務分担をそれぞれ [要件](requirements.md) と [アーキテクチャ](architecture.md) に記します。D1はこれらを前提にする詳細設計案であり、ループ方針は [ADR 0001](decisions/0001-structured-loops.md)、contract保存・正規化は [ADR 0002](decisions/0002-contract-storage-and-normalization.md)、run-local変数DBとmanifest v2は [ADR 0003](decisions/0003-run-local-variable-store-and-manifest-v2.md)、SQLite DDLとmigrationは [ADR 0004](decisions/0004-sqlite-ddl-and-schema-migration.md)、起動排他・ACL・strict上限は [ADR 0005](decisions/0005-startup-exclusion-resource-limits-windows-acl.md)、公開HTTP/MCP契約・ETag・error互換は [ADR 0006](decisions/0006-public-api-mcp-etag-error-contract.md)、R1-A checkpoint storeは [ADR 0008](decisions/0008-run-local-execution-checkpoint-store.md) を参照します。D2〜D8はD1のcontract・scope・return境界を利用する前提ですが、後続設計で詳細な依存関係を定めます。
