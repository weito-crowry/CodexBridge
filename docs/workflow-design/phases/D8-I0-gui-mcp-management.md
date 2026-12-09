# D8-I0: Workflow GUI管理・実行表示とMCP拡充（初期設計）

- **文書状態:** D8のformal designは **DRAFT**。I0は承認済み基本設計を初期設計として記録した。後続の承認済みI1-A、I1-B、I2-A、I2-B1、I2-C1、I2-C2、I2-C3、I2-D、I3-A、I3-B、I4-A、I4-B、I5、I6はそれぞれ限定scopeで実装・focused検証済み。I2-B2はD8 scopeから除外。I7-BでGUI dogfoodとpure run、I7-C/Dで一覧・Qt transport修正、I7-EでConsole管理Bridge起動後の限定GUI実機受入を記録した。manual未確認領域と最終formal design判断は残る。
- **調査基点:** `dev` / `a358177c21f87d2b989750be14670ddb7e5911ee`。
- **前提:** [Workflow基本仕様 v0.2](../requirements.md)、[現行実装とターゲット構成](../architecture.md)、現行HTTP/MCP/Consoleの公開契約。
- **課題:** [#245: D6 v3 Workflowのtasks/task-events read-only projection対応](https://github.com/weito-crowry/CodexBridge/issues/245)。#221/#242/#243は既存のopen課題として扱い、本書では状態を変更しない。

## 1. 目的と適用範囲

D8では既存の保存定義・Workflow実行・read-only状態取得を土台に、定義管理GUI、グラフィカル編集、実行グラフ表示、必要なMCP管理経路を段階的に整える。OWS YAML、immutable saved revision、既存のHTTP/MCP authorization・エラー・応答上限を正本とする。

この文書が定めるのは初期の責務境界とI0–I7の作業境界である。各sliceの詳細設計、wire、受入条件はI1以降にChatGPTが決める。アプリ全体のV2化、独自Workflow実行形式、新しい認可方式、今回未合意の安全gateは対象にしない。

## 2. 現状の実装と観測した差分

### 2.1 Console

- `WorkflowManagementDialog`（`src/codex_bridge/console/workflows_dialog.py`）はWorkflow/run一覧、選択詳細、result、execution graph、新規runの入口を持つ。定義一覧や定義の編集GUIはない。
- `StartWorkflowDialog`（同ファイル）はYAMLファイルとworkspaceを選び、Codex job数を1または2に設定し、固定のJSON input previewを表示する。結果不明時は同一request identityでの再試行を扱う。
- `WorkflowManagementController` は実際には `src/codex_bridge/console/workflow_controller.py` にあり、dialog widgetとは分離されている。Bridge readinessと画面可視性に応じてQTimerを動かし、inflight requestを1件に保つ。tasks/eventsはgraph tabがactiveなときに取得し、eventsはcursor/limitを使う。選択世代を含むrequest identityで古い応答を適用しない。
- `src/codex_bridge/console/workflow_graph_widget.py` は既存のQt `QGraphicsScene` / `QGraphicsView` / `QGraphicsObject` / `QGraphicsPathItem` を使う。ノード選択、pan/zoom、layout、構造差分と状態更新、event表示がある。定義編集GUIでも既存Qt基盤を再利用する候補とする。外部graph libraryの導入は未決。

### 2.2 HTTP/MCPとWorkflow projection

- `workflows/definition_api.py` にはdefinition list/create/validate/get/revision/update/graph/saved-run startのHTTP経路がある。graph GETはD6対応設定・repository・対象revisionを確認した専用getter/projector分岐を持つ。
- `workflows/definition_mcp.py` の `workflow_graph_get` は `repository.get` 後に共通の `project_workflow_graph` を呼ぶ。共通projectorは `allow_d6_calls=False` であり、現状HTTPとMCPのD6 definition graph経路には差がある。これはgraph toolの差分であって、個別toolを調べずMCP全体のD6対応可否を断定しない。
- `workflows/mcp.py`、`run_mcp.py`、`run_task_mcp.py` には既存run list/get/result/start/tasks/eventsのtoolがある。D8でtoolを追加するのは、必要な操作が既存tool/APIで満たせないと確認した場合に限る。既存のread/write/execute認可、MCP permission、応答上限、エラー互換を保つ。

### 2.3 #245とノード証跡

- #245は、記録済みのD6 v3 runでtasks GETがHTTP 200でも `coverage=unavailable` / `coverage_reason=run_integrity_invalid` となったread-only projection不足を扱う。GitHub上のIssue本文と現行コードの構造から原因を確認しており、対象runの内部例外を取得したという意味ではない。これをrun破損やP5-B性能回帰と断定しない。
- `task_projection.py::_verified_run_source` は `strict_reader_gate.py::verify_strict_reserved_readonly` を呼ぶ。同gateはlegacyを通常経路へ戻し、STRICT_V2のみreserved readonly verificationを行い、STRICT_V3を受け付けない。V3対応ではD6のpinned snapshot/graph/tree/child receiptにある既存のreadonly検証をつなぐ。V2専用gateの型や保証を安易に緩和しない。
- 現行のV2 `_project_strict_static_tasks` はnode stateを `unknown`、coverageを `partial`、event cursorを空のまま返す。V2対応があることをnodeごとの実行履歴が完備している意味に拡張しない。
- `d6_tree_projection.py` は検証済みtree statusとAgent evidenceを扱うが、それ自体は公開node history projectionではない。`node_events.py` は既存Interpreter向けjournalであり、strict v3に同等の完全なdurable event streamがあるとは仮定しない。
- 公開する状態・実行履歴は、既存DBOS checkpoint、variable、Agent/Git ledger、child invocation/receipt等から証明できる範囲に限る。event順序を合成・推測しない。証拠が足りない場合はI2で欠落と理由を表し、必要なら最小durable evidenceの追加を別途設計する。既存runの後付け書換えで履歴を補わない。

## 3. 初期設計

### 3.1 定義管理と編集

- 正本はOWS YAMLと既存contract・保存API。独自の定義/実行フォーマットを追加しない。
- 編集中draftとimmutable saved revisionを明確に分ける。保存revisionの更新は既存ETag等の競合契約に従い、競合時に相手revisionを上書きしない。validationは既存server側validationを正本とする。
- GUIで表現できない構造や未知項目を、保存時に黙って削除・正規化しない。YAML編集へ退避するか、非対応であることを示してsourceを保持する。
- graphical editorでの厳密なround-trip、layout保存、複合node/scope表現はI3/I4の詳細設計に送る。I0では外部libraryを選定しない。

### 3.2 定義graphと実行graph

- 次の対象を混同しない: definition graph（`definition_id` / `revision` / node pointer）、実行にpinnedされたrevision graph、run/child execution instance、反復ごとのnode execution。
- 同じnode pointerがiterationやchildの間で衝突しないよう、公開tasks schema 2ではrun/execution identity、pinned definition revision、node pointer、iteration vector、attempt ID、task ordinalを組み合わせる。events schema 2はroot journal event IDをexclusive cursorとして使い、詳細は[I2-D実装・受入記録](D8-I2D-execution-projection-api.md)に記す。
- 最新definitionではなくrunが参照したpinned sourceを表示する。requestのraw state、authoritative workflow status、business result、projection coverage/evidenceは別々の軸として表示する。
- `unknown`を`skipped`へ置き換えない。Workflowの成功から全nodeの成功を推定しない。node状態とevidenceの出所・coverageを画面で追えるようにする。

### 3.3 実行表示、更新と公開範囲

- 実行画面は閲覧専用とし、選択中のrun/revisionを固定して表示する。graphと親子tree/iterationのdrilldownを提供し、各値の状態源とcoverageを示す。
- 更新は画面が可視でBridgeが利用可能な場合に限定し、既存のsingle-inflight、selection generation、差分更新、page cap、event cursorの仕組みを利用する。#242のdefinition list GET timeoutを踏まえ、必要のない全量GETの反復を増やさない。
- prompt、secret value、生checkpoint、内部pathなどを無制限に公開しない。既存response sanitizer、pagination、上限、認証と認可を維持する。
- read-only GETはrepair、再実行、replay、migration、台帳修正を起こさない。通信失敗やcoverage不足を根拠に結果を補完・成功扱いしない。

## 4. 実装slice案

| Slice | 境界 | 受入の中心 |
| --- | --- | --- |
| I0 | 現状棚卸しと初期設計。本書と索引の更新のみ | 完了。D8 formal DRAFTと実装境界を記録 |
| I1-A | #245のv3 tasks/task-events read-only projection | [I1-A実装・受入記録](D8-I1A-v3-task-projection.md)。限定scopeを実装・focused検証済み。I1-B時にstrict v2のcoverage理由を旧契約へ戻した |
| I1-B | HTTP/MCP definition graph parity | [I1-B実装・受入記録](D8-I1B-definition-graph-parity.md)。GET graphのみ共通化し、D6/legacy/strict v2の限定scopeをfocused検証済み |
| I2-A | verified child/Agent evidenceの内部構造化 | [I2-A実装・受入記録](D8-I2A-child-agent-evidence.md)。同一検証観測からtyped private valueを作り、public APIには未接続 |
| I2-B1 | pure action / Git observe checkpoint証跡 | portable JSONを検証しvalue-only化。現行fixtureのstep outputは`py_pickle`のためopaque計上。pickleは読まない |
| I2-B2 | Git mutation・variable/D5 checkpoint証跡 | **D8範囲から除外:** C/Dの直接観測で目的を満たす。pickle本文解析は行わず、別の必要性が出た場合のみ将来再検討 |
| I2-C1 | D6 native node lifecycle observation journal | [I2-C1実装・受入記録](D8-I2C1-node-observation-journal.md)。root/child attemptとtask lifecycleを補助sidecarへ記録。DBOS step/API wire変更なし |
| I2-C2 | structured loop/branch/control observation補完 | [I2-C2実装・受入記録](D8-I2C2-loop-control-observation.md)。schema v2 sidecarで反復/分岐/control/failureをbest-effort記録。schema v1はmigrationしない |
| I2-C3 | journal readerとprivate evidence接続 | [I2-C3実装・受入記録](D8-I2C3-node-observation-reader.md)。schema 1/2をread-only検証し、verified scopeのattempt/eventをpartial evidenceへ接続 |
| I2-D | public API/MCPとpagination | [I2-D実装・受入記録](D8-I2D-execution-projection-api.md)。既存tasks/events schema 2をHTTP/MCPに公開。legacy/STRICT_V2はschema 1へfallbackし、#245はopen維持 |
| I3-A | 保存済みdefinition管理GUI | [I3-A実装・受入記録](D8-I3A-saved-definition-management.md)。一覧、revision/YAML/contract参照編集、validate/create/update、ETag競合と同一mutation再試行をfocused検証済み |
| I3-B | saved run start | [I3-B実装・受入記録](D8-I3B-saved-run-start.md)。選択revision固定、input JSON、workspace、idempotencyをfocused検証し、I7-B2のrunとI7-Eのrun list/detail表示をoperator確認 |
| I4-A | graphical editorの基盤と既存property編集 | [I4-A実装・受入記録](D8-I4A-graphical-definition-editor.md)。SafeLoader node treeとsource markを使うlocal graph、pointer/scope/edge、限定的なYAML property fragment編集。未知fieldを保持し、編集不能箇所はYAMLへ退避 |
| I4-B | graph構造編集 | [I4-B実装・受入記録](D8-I4B-graphical-structure-editing.md)。YAML source CAS/局所patchを用いたnode追加/削除/move/rename、continuation/switch case編集、D5 scope template、単一Undo。曖昧/未対応箇所はYAMLへfallback |
| I5 | execution GUI | [I5実装・受入記録](D8-I5-execution-visualization.md)。schema2 opt-in、root/child/attempt/iteration drilldown、pinned revision graph、cursor refreshを限定scopeで実装・focused検証済み。I7-B2/Eではroot/child graphの一部をoperator確認 |
| I6 | 既存MCPの不足分とHTTP parity | [I6実装・受入記録](D8-I6-mcp-parity.md)。definition list/get/validate/create/updateをHTTPと同じD6判定へ共通化。既存toolを棚卸しし、追加toolなしと判断。I5のchild graph/HTTP error fallbackを小修正 |
| I7-A | 統合試験と実機受入準備 | [I7-A準備・統合検証記録](D8-I7A-integration-acceptance-preparation.md)。Windows full suite、focused UI/native縦断、性能参考値、I7-B operator手順を記録。A時点ではproduction Bridge/run操作なし |
| I7-B1/B2 | operatorによる通常再起動後の限定実機受入 | [I7-B実機証跡](D8-I7B-live-acceptance-evidence.md)。#245 HTTP v1/v2 read-only確認とpure root/child GUI runを実施。MCP parityはpermission不足でNOT_RUN、loaded source SHA未確認 |
| I7-C | I7-Bで見つかった一覧遅延・GUI表示不具合の限定修正 | [I7-C記録](D8-I7C-list-performance-and-gui-fixes.md)。GUI専用unverified summary経路、definition name反映、graph label contrastを実装。I7-D1で再起動後HTTPを確認 |
| I7-D1/D2 | 再起動後read-only確認とConsole transport修正 | [I7-D2記録](D8-I7D2-console-workflow-list-transport.md)。HTTP/Qt transportを計測し、Qt non-2xx status分類を修正。後続operator確認で外部managed Bridgeの残存を特定 |
| I7-E | operator実機受入・限定scope closeout | [I7-E記録](D8-I7E-operational-closeout.md)。Console所有Bridge起動後のrun/definition一覧とroot/child graphを限定受入。MCP live parity、events/child drilldown等のmanual範囲は未確認 |

I1-A、I1-B、I2-A、I2-B1、I2-C1、I2-C2、I2-C3、I2-D、I3-A、I3-B、I4-A、I4-B、I5、I6はそれぞれ個別に承認された範囲で実装済みである。I2-B2はD8範囲から除外し、pickle本文を読む実装はない。I2-Dは既存tasks/events APIへ限定的に接続した。I3-A/Bは保存定義管理と選択したimmutable revisionの実行開始まで、I4-A/BはOWS YAMLを正本とするlocal graph view/property/構造編集までであり、曖昧なsource spanや未対応構造はYAML editorへfallbackする。I5はschema 2を表示するread-only execution GUIであり、I6では既存MCP toolのHTTP parityを限定対応した。I7-Aではfull suiteと隔離HTTP/MCP/native/Qt縦断、I7-Bではoperator GUI dogfoodと一回のpure run、#245 historical read-only取得を行った。I7-C/Dで一覧性能・GUI表示・Qt error分類を限定修正し、I7-EでConsole管理Bridge後の一覧とroot/child graph表示をoperatorが確認した。I7-Eで手動未確認のevents/child graph drilldown等とlive MCP parityは受入済みに含めない。完了sliceはD8全体の製品実装承認、formal design承認、Issue closeを意味しない。

## 5. focused testと受入の概略

- **I1-A:** legacy/STRICT_V2/STRICT_V3互換、valid v3のpartialと理由、manifest/pinned graph/pinned revision/binding改変時のunavailable、tree receipt不整合時のuncertainty、read-only保持をfocused testで確認する。詳細結果は[I1-A実装・受入記録](D8-I1A-v3-task-projection.md)を参照。
- **I1-B:** [I1-B実装・受入記録](D8-I1B-definition-graph-parity.md)で既存definition graph GETのHTTP/MCP payload parity、D6 flag/capability、read permission、error/ETag/response cap、read-only性をfocused testで確認した。残りのdefinition management MCP parityはI6で実装した。
- **I2-A:** verified child/Agent recordのtyped identity、反復・親子識別、child state、read-only保持、secret/raw payload非混入、default offと既存status/result/flat Agent recordの不変をfocused testで確認した。[I2-A実装・受入記録](D8-I2A-child-agent-evidence.md)を参照。
- **I2-B1:** pure action/Git observeのportable JSONだけをscope/node/vector/hashに照合してprivate valueへ変換する。実fixtureが`py_pickle`ならopaque countだけを返し、serializer変更やpickle decodeは行わない。[I2-B1実装・受入記録](D8-I2B1-checkpoint-evidence.md)を参照。
- **I2-C1:** root/child attemptと既存task lifecycle observerをsidecarへappend-only記録する。attempt returnとDBOS terminalを分け、kill後の欠落markerとrecovery再入場を別attemptとして確認する。[I2-C1実装・受入記録](D8-I2C1-node-observation-journal.md)を参照。
- **I2-C2:** ordinary/structured loop、branch/control、選定failure境界をschema v2 sidecarへbest-effort記録し、legacy observerとDBOS replay契約を維持する。[I2-C2実装・受入記録](D8-I2C2-loop-control-observation.md)を参照。schema v1の移行・上書きはせず、C3 readerがv1/v2と欠落を扱う。
- **I2-C3:** [I2-C3実装・受入記録](D8-I2C3-node-observation-reader.md)の通り、schema 1/2、欠落marker、scope race、tamperをread-onlyで検証し、status/resultを変えない。readerのdefault opt-outも確認する。
- **I2-B2:** pure/Git observe候補本文が実fixtureで全て`py_pickle`だったため保留し、C/D後にGit mutation prepare/apply、variable/D5 checkpointのportable readerが必要か再評価する。
- **I2-D:** [I2-D実装・受入記録](D8-I2D-execution-projection-api.md)に記す通り、version 2 wireのHTTP/MCP parity、legacy/v2 fallback、caps、journal cursor barrier、read-only性をfocused testで確認する。private dataclassを無条件serializeせず、明示allowlistで投影する。
- **I3-A:** [I3-A実装・受入記録](D8-I3A-saved-definition-management.md)の通り、保存定義の一覧・revision参照・raw YAML/contract編集・server validate・create/updateを確認する。mutation outcome不明時は同一UUID/body/ETagでのみ再試行し、saved run startはI3-Bに分離する。
- **I3-B:** [I3-B実装・受入記録](D8-I3B-saved-run-start.md)の通り、選択revision固定、JSON/workspace入力、idempotencyの同一request retry、確定失敗とunknownの区別、成功後のrun list選択をfocused検証する。I7-B2でsaved revision run、I7-Eでrun list/detail/graph表示をoperator確認した。
- **I4-A:** [I4-A実装・受入記録](D8-I4A-graphical-definition-editor.md)の通り、OWS YAML source保持、D7/D6/D5代表構造のlocal graph projection、scope drilldown、局所property editとundo、unknown field/comment保持、過去revision・mutation lock、親dialog close回帰を確認する。I7-B2でgraph rename/save、I7-Eで一覧名とgraph labelを確認したが、全property/構造操作を実機確認したわけではない。
- **I3/I4-A:** server validationとcontract、immutable revision、ETag競合時の非上書き、local YAML graph、限定property edit時のsource保持、未知fieldの保持、定義読み書きとexecute permissionの分離を確認する。
- **I4-B:** [I4-B実装・受入記録](D8-I4B-graphical-structure-editing.md)の通り、source CAS、追加/削除/move/rename、continuation/switch case、template、undoと非対応spanのfallbackをfocused検証した。自由なedge drag、曖昧なcomment境界、nonempty flow-sequence構造操作はYAML editorに残す。
- **I5:** [I5実装・受入記録](D8-I5-execution-visualization.md)の通り、schema 2 bounded read model、root/child/attempt/iteration表示、pinned child revision graph、event cursor/barrier、visible pollingとschema 1 fallbackをfocused検証した。I7-B2/Eでroot/child graph、status、attempt/iteration表示をoperator確認した。events tab、child graph drilldown、全iteration操作、poll頻度、terminal停止は手動未確認。
- **I6:** [I6実装・受入記録](D8-I6-mcp-parity.md)で既存12 Workflow MCP toolのHTTP対応とread/write/execute permissionを棚卸しした。definition list/get/validate/create/updateはHTTP共通helperを利用してD6 flags/capability、contract、revision選択に揃え、graph/start/run/task toolsは既存共通経路を確認した。HTTP-only Agent invocation list/detail APIに対応するMCP toolはなく、今回追加しない。response cap/error name/statusのtransport差、permission、read-only validate、mutation replay/CASを含むfocused batchは174 passed。I5小修正のclient/controller回帰9 passed。
- **I7-A:** [I7-A記録](D8-I7A-integration-acceptance-preparation.md)にfull suiteの12 failure/27 skipとfocused recheck、pure D6 root/childのHTTP/MCP/schema2/Qt隔離縦断、実機手順を記録する。性能値はtemp fixtureの参考値で、本番比較やgateではない。
- **I7-B:** operatorの通常再起動後、GUI保存・revision pin・pure runと#245 historical HTTP v1/v2 read-only確認を実施した。MCP parityはpermission不足で未実施、loaded source SHAも未確認。[I7-B証跡](D8-I7B-live-acceptance-evidence.md)を参照。
- **I7-C/D/E:** [I7-C記録](D8-I7C-list-performance-and-gui-fixes.md)、[I7-D2記録](D8-I7D2-console-workflow-list-transport.md)、[I7-E closeout](D8-I7E-operational-closeout.md)にsummary performance、Qt error分類、外部managed Bridgeの切り分け、operator GUI受入と未確認範囲を記録する。

I0時点の文書化では製品テスト、実機run、Bridge再起動を行わなかった。後続sliceのfocused testと結果は各専用記録に記す。I1-AからI7-Aまでは実運用run/Bridge再起動を行っていない。I2-B1/C1/C2/C3/D、I5/I6、I7-AのD6 API integration確認には隔離fixtureを用いた。I3/I4/I5 GUI dogfoodとpure run、#245 historical read-only確認はI7-B、I7-C修正後のHTTP/Qt確認はI7-Dで行った。I7-EではoperatorがConsole管理Bridge起動後のGUI一覧とroot/child graphを確認した。events tab、child graph drilldown、全iteration操作等は手動確認していない。

## 6. D7受入記録との境界

- D7-I5-A full pytestは5,052件収集、5,006 pass・19 fail・27 skip、exit 1。failure-only serial再試験は15 pass・4既知Console fail、exit 1。xdistと`PYTHONPATH`が同時に異なるため原因は未分離である。
- D7-I5-Bの単一実機batchは記録済みの限定scopeで受入済み。D7 formal design全体やD8の実装承認には広げない。
- module-size既存46件、64 KiB上限に近いI4 child（63,737 bytes）、P3-C保留はD7記録上の制約であり、D8開始の無条件前提や新しいgateにしない。
- #221/#242/#243/#245はこの文書ではcloseしない。D7-I0/I5証跡の意味・数値は変更しない。

## 7. 参照

- [Workflow設計README](../README.md)
- [Workflow基本仕様](../requirements.md)
- [現行実装とターゲット構成](../architecture.md)
- [D7-I0: 複数Issue Workflow集約とGit連携](D7-multi-issue-git-aggregation.md)
- [D7-I5-B operational acceptance evidence](D7-I5-operational-acceptance-evidence.md)
- [D8-I2-A: verified child/Agent evidence](D8-I2A-child-agent-evidence.md)
- [D8-I2-B1: pure/Git observe checkpoint evidence](D8-I2B1-checkpoint-evidence.md)
- [D8-I2-C1: D6 native node observation journal](D8-I2C1-node-observation-journal.md)
- [D8-I2-C2: loop/control observation coverage](D8-I2C2-loop-control-observation.md)
- [D8-I2-C3: read-only journal reader](D8-I2C3-node-observation-reader.md)
- [D8-I4-A: graphical definition editor](D8-I4A-graphical-definition-editor.md)
- [D8-I4-B: graphical structure editing](D8-I4B-graphical-structure-editing.md)
- [D8-I5: read-only execution visualization](D8-I5-execution-visualization.md)
- [D8-I6: Workflow MCP parity](D8-I6-mcp-parity.md)
- [D8-I7-A: integration acceptance preparation](D8-I7A-integration-acceptance-preparation.md)
- [D8-I7-B: live acceptance evidence](D8-I7B-live-acceptance-evidence.md)
- [D8-I7-C: list performance and GUI fixes](D8-I7C-list-performance-and-gui-fixes.md)
- [D8-I7-D2: Console workflow list transport](D8-I7D2-console-workflow-list-transport.md)
- [D8-I7-E: operational closeout](D8-I7E-operational-closeout.md)
- [P5-B operational acceptance](workflow-perf-P5B-operational-acceptance.md)
- [GitHub Issue #245](https://github.com/weito-crowry/CodexBridge/issues/245)
