# Issue #266: 独立したグラフLayout Revision

## 目的と境界

Issue #266は、実行構造を記録するimmutable definition revisionと、表示上の配置・表示情報を分離して保存する。layout変更はYAML、contract、definition revision/hash/ETag、run binding、実行台帳へ影響しない。各snapshotは`definition_id`と正確な`definition_revision`に結び付け、旧definitionや過去runの表示に最新revisionの配置を流用しない。

### 実装Phase

| Phase | 範囲 | 状態 |
| --- | --- | --- |
| L1 | 独立SQLite snapshot store、座標とshapeのv1 payload、CAS、履歴・exact read REST API | 実装済み |
| L2 | 座標とshapeの保存・復元・reset | L2-A read/apply、L2-B save/discard/resetに加え、scope/loop endpointと表示scope別配置を実装。PR #351反映後のBridge/Console再起動を経た実機受入はユーザー報告でOK |
| L3 | 実行グラフとのlayout共有 | L3-Aはユーザー報告5/5 PASS（Codex再観測なし）。L3-Bは自動テスト済み、Sample-While r2の限定した実機確認はユーザー報告PASS。D6独立pinと旧履歴の追加実機確認は未確認 |
| L4 | 成功したdefinition revision作成時に、明確に対応するnodeとvirtual endpointの最新layoutを新revisionへ一度だけ引き継ぐ | 実装済み。draft graph再投影時の配置保持をフォローアップ中 |
| L5 | Workflow単位の`flow_direction`。座標とは独立し、座標移動では変更しない | 後続 |
| L6 | node-local custom portsとedge endpoint override | L6-A payload/store/API/identity/継承/roundtrip、L6-B輪郭投影と描画、L6-C Graph Edit編集UIを実装。実機ユーザー受入は後続 |
| L7 | 表示名および属性ラベル等の表示専用metadata | 後続 |
| L8 | 型別property UI | 後続 |

L2-Aは保存済みdefinition revisionに結び付いたlayoutを読み取り、正確なlayout revisionと取得済み状態を定義グラフの表示baselineとして保持する。取得中にpreviewやnode-move gestureが変わった応答は適用せず、現在のpreviewを保つ。L2-BはGraph Editから全scope snapshotをCAS保存し、baselineへの変更破棄と空snapshotへの自動配置resetを提供する。競合または保存結果不明のときはpreviewを保持し、明示的にbaselineを再取得してから保存できる。layout previewの差分はdefinition YAMLのdirty状態と独立して扱う。

L2実機受入記録: PR #351反映後にユーザーがBridgeとConsoleを再起動し、L2を実機確認してOKと報告した。個別操作のチェックリストやruntime logはこの記録では追加確認していない。

L2のendpoint拡張では、scope entry/exitとloop start/endを通常nodeと同じdrag、snap、selection、history、CAS保存経路で扱う。表示中scopeにあるvirtual endpointは`@scope:{scope_pointer}:entry`、`@scope:{scope_pointer}:exit`、loop表示点は`@loop:{loop_pointer}:start`、`@loop:{loop_pointer}:end`をlayout keyとして使う。scope markerは座標のみを保存する。loop表示点は通常のpreset shapeを保存できる。

同じnode pointerが親scopeの展開loop内と子scopeの直接表示の両方に現れる場合、layoutは表示scope pointerで分離する。親展開viewで見えるloop descendantは親scope keyに保存し、子scopeを直接開いたviewは子scope keyに保存する。親側の移動は子側へ、子側の移動は親側へ引き継がない。初回自動配置のendpoint位置はnode移動時にpreviewへ固定し、保存後の再構築でnodeに追従して相対配置を変えない。以降のPhase順は承認済みロードマップを維持し、実装sliceを理由に並べ替えない。Issueおよび関連TaskHubコメントで追加された表示名、port、flow direction、property UIの要件はそれぞれのPhaseで接続する。

### L2-B Console操作

- Console clientは`PUT /layout`に`expected_layout_revision`と完全な`layout` snapshotを送る。保存対象は正確なloaded definition ID/revisionとlayout baseline revisionに結び付く。
- 保存可能なのはcleanな保存済みdefinitionのGraph Edit previewで、baseline取得済み、previewに実差分があり、node-move gestureがない場合だけ。shape-only差分は実nodeの現在座標もsnapshotへ含める。
- 保存snapshotはbaselineの未表示scopeも引き継ぐ。shapeの自動presetへの変更はsaved shape overrideの削除として保存し、保存済みshapeへの復元はpreview overrideを取り消す。
- 「変更破棄」はbaselineへ戻す。「自動レイアウトに戻す」は全scopeの座標・shape overrideを空にするpreviewであり、明示保存までは永続化しない。
- 保存中はlayout編集と保存・破棄・resetを止める。409または応答不明時はpreviewを残してbaseline再取得を要求し、GET成功後にユーザーが明示再試行する。自動retryや競合上書きは行わない。
- 保存成功時はresponse identity、schema、revision、snapshotを検証してbaselineを更新し、previewとUndo/Redo履歴を初期化する。選択とpan/zoomを保つ。

## L3-A 実行グラフへの適用

- 実行画面はread-onlyのまま、既存`GET /layout`をexecution snapshotにpinnedされた正確な`definition_id`と`definition_revision`で呼び出す。L3-Aではrun開始時layout revision pinを作らず、その定義revisionで現在最新のlayout snapshotを使った。
- rootはexecution snapshotのroot definition identityを使う。D6 childは現在選択中execution identityと、そのexecutionにpinnedされたdefinition identityを使う。同じdefinition revisionのexecution間でlayoutは共有する。identityが取れない場合、旧run、またはchildの保存graphがなく観測pointerへfallbackする表示には適用しない。latest definitionへのfallbackはしない。
- loop候補を含むrootでは既存のexact definition graph GETで同一pinned definition revisionの静的構造を取得し、loop mode、子scope、loop edge routeを定義graphと揃える。取得に失敗した場合は既存の実行projection表示を保つ。通常のloop候補がないrootにはこの静的graph GETを行わない。
- layout取得はrun/scope選択または画面再open/明示refreshに対して行い、通常のstatus/event pollingでは繰り返さない。controllerのepoch、選択generation、graph scope generation、実行identity、definition identityを照合し、遅延responseや認証切替後の結果を捨てる。child graph取得とevent pollingは継続する。
- 座標とshapeはdefinition graphと同じv1 snapshot parserおよび表示scope lookupを使う。通常node、scope entry/exit、loop start/endを適用し、legacy loop pointerの値は所属scopeを直接表示するloop startに限ってfallbackする。expanded loop descendantは画面で直接表示されている最上位scopeのkeyでlookupし、child scopeを直接開いたgraphとは分離する。
- 座標とshapeはedge構築前に適用する。未保存itemは従来の自動配置に残し、edge/label/switch/loopの接続はlayout後のnode geometryから計算する。取得失敗や不正responseはnon-blockingで自動配置へfallbackし、同一definition revisionの有効baselineがすでにあれば保持する。他identityのbaselineは流用しない。
- V1実行graph snapshotにはexact pinned definition identityが含まれないため、L3 layoutを適用しない。既存V1表示を維持する。
- L3-A実機受入: ユーザー報告で5/5 PASS。Codexによる再観測は行っていない。

## L3-B execution Layout Revision pin

- rootおよび各D6 child executionは、開始時に正確なpinned definition ID/revisionに対応する最新Layout Revisionを一度読み取る。`pin_latest`は既存rowがあれば返し、再開・再試行・reconciliation・再起動で再取得しない。childは親pinを使わずchild execution identityでpinする。
- `workflow_execution_layout_pins.sqlite`は表示専用DBで、`user_version=1`、execution/workflow/definition identity、`pin_state`、layout revision、作成時刻を保持する。`pinned`のrevision 0は明示値。read failureは`unavailable`として保存し、業務実行を止めない。過去executionへのbackfillはしない。
- V2 execution snapshotは各root/child scopeにoptionalな`layout_pin`を返す。`pinned`は既存exact `GET /layouts/{layout_revision}`を使用し、revision 0は空snapshotを読む。pin fieldのないexecutionはlatest `GET /layout`へfallbackし、当時の配置ではない旨を表示する。通常これは旧runだが、pin DBへの書込み自体ができずrowが残らない新規runも区別できない。明示unavailableやexact GET失敗でlatestへfallbackしない。
- request/cache identityにはdefinition ID/revision、pinned revisionまたはlegacy-latest/unavailable state、選択execution identityを含める。遅延responseを捨て、同一definition revisionの別run/childが異なるpinを持てるよう分離する。
- 既存L3-A loop graph/overlayを維持する。実行台帳、YAML、definition revision/hash/ETag/binding、既存definition DB、DBOS schema、definition REST契約は変更しない。L4以降は追加しない。

L3-Bはdefinition layout storeへread-onlyで問い合わせる。revision 0の場合はその値をpinし、後日保存されたrevisionへ進めない。layout storeの読取失敗はpin DBに`unavailable`として保存し、Consoleにも開始時取得不能と表示する。pin DB自体の作成・書込みに失敗した場合は実行を続けるため、unavailable rowを永続化できない。pin DBが欠落中、または書込み失敗後も読取可能で該当rowがない場合、後のreadでは旧runのpin欠落と区別できず、latest layoutを表示することがある。この場合は「保存済みrevisionなし・最新表示は実行当時とは限らない」とConsoleに表示する。既存pin DBを読み取れない場合は明示unavailableを表示する。いずれもpin永続化の保証にはならず、自動retryや履歴backfillは行わない。

## L3-B 実機受入closeout (2026-12-24)

### ユーザー報告による実機確認

- 対象はSample-While r2。Run Aのworkflow `af32263d-4843-4c53-8302-e548165889b7` とRun Bのworkflow `5832bb1e-c8d2-48d0-8930-feb2779284a3` は、ユーザー報告でどちらも正常終了。
- ユーザー報告では、配置変更を保存でき、定義revision r2が維持され、Run A/Bを切り替えた際にそれぞれの配置が保持された。ユーザー所感は「大丈夫っぽい」。
- この受入範囲は上記Sample-While r2のroot execution切替に対するユーザー報告PASSであり、Codexによる画面・実行の再観測は行っていない。

### 関連PRと自動テストの位置付け

- [PR #354](https://github.com/weito-crowry/CodexBridge/pull/354)（merge `8df72f65a15262cd64dde9e747a63c659aca5332`）で、root/D6 child executionのLayout Revision pinとsnapshotへのpin情報伝搬を実装した。pin情報添付後もV2 task response size budgetを満たす修正を含む。pin DB自体へ書き込めず新規runのpin rowが残らない場合、旧runのpin未記録と区別できない既知制約は上記仕様のとおり。
- [PR #355](https://github.com/weito-crowry/CodexBridge/pull/355)（merge `380859d24c67bfbd4b4695487369b0d667c50236`）で、Consoleの要求種別別statusと保存済みrevision実行ボタンの無効理由を表示した。
- [PR #356](https://github.com/weito-crowry/CodexBridge/pull/356)（merge `7369e3e162ee8e0efe36fd75bc703af256d14b85`）では、canonical hash prefix `9912316dcef4`のSample-While r2保存payloadをread-only GETで調べた。`source_yaml`はCRLF 1箇所とLF 54箇所の混在で、Qt editorはCRLFをLFへ正規化する。draftとcontrolsの差はYAML改行だけで、`max_live_codex_jobs=1`、contract有無、contract JSONは一致していた。sessionのdirty判定には改行正規化があった一方、saved-run可否判定はcontrolsとdraftを生比較していたため、未編集の定義を「未適用の変更あり」と判定していた。比較を共通の改行対応判定へ揃えた。
- PR #356のV2 GUI回帰では、mixed-newlineのSample-While形payloadでdefinition load、layout応答、validation後に保存済みrevision実行が有効になること、実編集後は無効のままでrevisionが変わらないことを確認した。PR #354〜#356の自動テストは実機報告と別の証拠であり、今回の文書のみのcloseoutではテストを再実行していない。

### 未確認範囲

- D6 child executionごとの独立pinと配置切替は実機未確認。
- pin未記録の旧履歴がlatest layoutへfallbackする表示、および実行当時の配置ではない旨の追加実機確認は未確認。
- L4には未着手。
- したがって、上記ユーザー報告を全L3-Bケースの実機受入完了とは扱わない。

## L4 definition revision layout carry-forward

- REST、MCP、Consoleのdefinition更新が通る共通revision作成経路で、definition更新commit後にだけ前revisionの最新layoutを読み取る。初回作成、no-op、definition更新失敗では呼び出さない。layout処理の前に新revisionのlayoutを書かない。
- 対応は旧新のprojected graphを使う。node identityは親からの論理scope owner task名・operation・正規loop-modeの連鎖に当該task名・operation・正規loop-modeを加えた組で、一意に対応する場合だけ引き継ぐ。正規loop-modeは`for`、`while`、`repeat-until`または非loopを区別する。pointer、配列index、順番はidentityに使わないため、並べ替え、parameter変更、display name変更は位置を保つ。task名変更、operation変更、loop-mode変更、scope移動、曖昧候補、追加・削除nodeは引き継がず自動配置に任せる。
- 表示scopeもowner連鎖の一意一致で対応付ける。同じdescendant nodeが親のexpanded loop表示と直接child表示にある場合は別々のscope snapshot entryとして扱う。scope entry/exitとloop start/endは対応するscopeまたはloop ownerに従い、legacy loop owner pointerはsourceとtargetの両方に同じloop startが存在する場合に限り保持する。
- コピーsnapshotはtarget graphのlayout API membershipとshape制約で検証し、対応しないscope/node/endpointや無効shapeは除く。コピー結果が空ならlayout revisionを作らない。空でない場合はtarget `layout_revision=0`をexpected値とするCASで新revision 1を作る。既存target layoutは上書きしない。旧layout snapshotとexecution layout pinは変更しない。
- graph projection、source layout read、mapping、target CAS writeの失敗は診断warningを記録し、definition updateを成功のまま返す。そのdefinition revisionへの後続自動retryやbackfillは行わない。layout store schemaやdefinition revision/hash/ETag/API応答契約は変更しない。
- L4実装ではdefinition更新APIを通す自動テストで、並べ替えとparameter変更、削除/追加、rename/type change/曖昧候補、scope/loop endpoint、no-op/失敗、target CAS競合、layout失敗後の非阻害と再試行なしを確認した。実機受入のユーザー報告は次項に分けて記録する。

### L4実機受入報告とdraft graph follow-up

- ユーザー報告で、Sample-While r2から`max_iterations`を変更してr3を作成したときのlayout継承、およびr3の配置変更がr2へ波及しないことを確認した。これは実機の画面確認報告であり、Codexが再観測した結果ではない。
- PR #359反映後、ユーザーはr2選択時に過去Run 3件、未実行r3選択時にRunなしを確認した。新規r2/r3実行グラフでそれぞれのlayoutが反映されることもユーザー報告で確認した。旧Run A/Bの再表示はこの受入では未確認。
- definition revision内でpropertyまたはYAMLを適用してgraphを再投影する際、保存baselineからsemantic identityが一意に一致するnode、表示scope、endpointの座標とshapeをdraft表示へ引き継ぐ。layout draftのpreviewは保存baselineと分離し、draft definitionへのlayout PUTは行わない。追加、削除、rename、operation/loop mode変更、曖昧対応は自動配置または除外とする。definition保存後は新revisionから取得したlayout baselineを正本として使う。
- PR #360のdraft layout semantic mappingに加え、本follow-upでは同じ非None definition ID/revision間の有効なgraph再投影で、scene transform、scroll位置、user-adjusted状態、scope、loop展開、単一/複数nodeまたは仮想端点選択、property pathを一意なsemantic matchに限って維持する。rename、削除、operation/loop mode変更、曖昧対応の選択は解除し、対応scopeが消えた場合はroot scopeへ戻す。edge選択は安全なsemantic mappingがないため再投影時に解除する。
- YAML refreshでは`set_source()`の通常fit経路へ進まずviewを保つ。property applyの後処理は旧pointerを再選択しないため、再配置後の別nodeへ誤選択が移らず、property pathも新graphに一意に存在する場合だけ戻す。明示的な構造編集が返す新規/対象node選択は引き続き適用し、別definition/revision、invalid YAML、明示fit/resetでは既存fallbackを維持する。
- layout baselineとdraft previewは分離したままで、再投影からlayout PUTは行わない。property apply、YAML順序変更、子scope/expanded loop、複数選択、semantic不一致、revision切替、fit状態、および既存layout previewをQt自動テストで確認する。実機目視はこのPRでは未実施とし、merge後のユーザー受入で確認する。

### 承認済み追加要件: 最新Definition Revisionのみ編集可能

- 過去definition revisionは読み取り専用にする。YAML/property編集、nodeの追加・削除・rename・表示名・順序変更、node/endpointのdrag、shape、整列、layout save/reset/undo/redoを無効化し、イベント経路にも編集guardを設ける。
- 過去revisionでも閲覧、選択、pan/zoom、loop展開、scope移動、詳細、検証、保存済みrevisionの実行、履歴閲覧は維持する。
- `session.read_only` / `_selected_revision_read_only`とgraph widgetの`_read_only`を編集可否の正本として再利用する。layout GET/refreshの`layout_source_eligible`はread-onlyから独立させ、過去revisionの保存layout取得を維持する。最新revisionへ戻ると既存guardにより編集が再び有効になる。
- controllerの直接layout-save dispatchもread-onlyを検査する。Graph Editのdrag、shape、arrange、save/reset/discard、undo/redoとdefinition YAML/property/terminal/structure編集は既存guardで拒否する。閲覧操作は維持する。
- Bridgeの外部layout PUTは正確なdefinition revisionの存在を確認し、そのrevisionが最新でなければ`409 definition_revision_not_latest`を返す。これはlayout CASの`409 layout_conflict`と区別し、CAS no-opにも最新revision判定を適用する。internal L4 carry-forwardはこの外部PUT guardを通さない。
- 最新revision判定とlayout snapshot保存は、v1/v2 repositoryが定義revision発行に使う`definitions.sqlite`の既存`BEGIN IMMEDIATE` write transaction内で直列化する。PUTが先に境界を取得すればlayout保存完了後にrevision発行が進み、revision発行が先なら古いrevisionのPUTは409になる。同じSQLite DBに対してこのrepository境界を使うwriter間で保証し、repository外の直接DB書込みとの排他は保証しない。layout storeのCAS transaction、schema、definition revision/hash/ETag、execution pin、GET contractは変更しない。
- #868（PR #361）のview/selection保持修正はmerge済み。2026-12-24にユーザーから実機受入OKの報告があり、TaskHub #868はreport #2157を記録してdoneになった。このfollow-upの自動テストを実機受入として扱わない。
- 本項のGUI/API回帰とPR #361回帰を確認する。実機目視はmerge後に行う。

## L5 flow direction metadata

- Issue #266の2026-12-16追記を正本とし、flow directionをdefinition ID単位の独立表示metadataとして保存する。既存`definition_metadata.sqlite`のschema/ATTACH互換性と`definition_layouts.sqlite` snapshot/pin契約を保つため、専用`definition_flow_directions.sqlite`と独立GET/PUTを使う。routeは`/ui-api/control/workflow-definitions/{definition_id}/flow-direction`。既存認証、definition存在確認、bounded JSON、worker offload、error mappingを再利用する。
- Storeは`user_version=1`。未登録definitionは`top_to_bottom`, version 0, no rowで、GETはstate root/databaseを作らない。更新は`expected_version`によるdefinition単位CASで、競合は専用409 `flow_direction_conflict`。同一値はCAS確認後no-op。永続storeは`top_to_bottom`, `left_to_right`, `right_to_left`, `bottom_to_top`を表せるが、今回の外部PUT/UI選択肢は最初の3方向のみで、`bottom_to_top`の書込みUI/APIは公開しない。
- Direction変更は座標・shape、layout revision、definition revision/hash/ETag/bindingを変えない。保存座標・preview overrideはそのまま使い、未配置itemの自動座標のみ論理layout軸から変換する。node/文字は回転しない。edgeは各shapeの方向portから直角経路を作り、矢印、switch共通幹/枝、loop repeat/exit、loop start/end、scope entry/exitとlabelを同じ方向へ追従させる。従来の`top_to_bottom`配置・接続を維持し、逆向きの手動配置でも実際の輪郭portへ接続する。
- 最新の保存済みdefinition revisionのGraph Editで方向を選択して明示保存する。GET/PUTはdefinition identity/generationで遅延応答を捨て、409は最新値を再取得して選択値を確定値へ戻す。失敗時は最後に確認した方向を維持する。directionの利用可否はlayout snapshotの読込状態と独立し、layout store/APIの失敗がflow directionの設定を妨げない。
- 明示的な「方向に合わせて自動配置」操作は、全表示scopeの座標overrideを消すlayout previewとして扱う。shape overrideは保持し、Undo/Redo可能。保存対象shapeに必要な自動座標を生成し、既存layout全体snapshotとlayout CASでユーザーが明示保存した時だけ新layout revisionになる。既存の「自動レイアウトへ戻す」（全位置・shape overrideをreset）の意味は変えない。方向の保存自体はlayout PUTを行わない。
- Definition graphとV2 execution graph root/D6 childは、正確なpinned definition IDに対応する現在のdirectionを表示に用いる。過去runでもdirectionは現在値だが、pinned layout座標・shapeは変更しない。root/childの方向状態・要求はdefinition/execution/scope identityで分離し、通常のevent/status pollingごとに取得しない。過去revisionおよび実行画面にdirection編集UIを出さない。V1 executionは既存契約にdirection identityがないため従来表示のまま。
- L5の回帰はdefault/no DB作成、CAS/no-op/競合/不正/404、他metadata/layout保存への非干渉、座標・revision/hash/ETag/binding不変、3公開方向の自動配置/分岐/loop/矢印、手動位置維持、再配置preview/undo/save、read-only/遅延応答、root/child/pinned layoutを含む。実機Console受入はmerge後に行い、自動テストと区別する。

### L5着手前のIssue #869受入記録

- TaskHub #869 report #2175（2026-12-24）には、PR #363同期・Console再起動後のユーザー実機確認としてSample-While r2/最新r3のGraph Edit入口無効化を記録した。最新revisionへの復帰はユーザー報告と自動回帰テストに基づき、画像確認はない。TaskHub #869はユーザー受入報告を反映してdoneになった。
- これは過去revisionの編集入口に対する受入であり、今回のL5 direction UI/実行表示の実機受入とは別である。

## L6-A custom ports and edge endpoint payload

L6-Aは保存形式・共通identity・API/store・definition revision carry-forwardと、既存Graph Editのv2座標roundtripを扱う。portの描画、形状との対応判定、端点の輪郭投影はL6-B、port/端点の編集UIはL6-Cで扱う。

- Layout payload v2は従来の`scopes`（表示scopeごとの座標とshape）を保持し、top-levelに`custom_ports_by_scope`と`edge_endpoint_overrides_by_scope`を持つ。v2では両mapを必須とし、未設定は空mapとする。
- `custom_ports_by_scope`は`scope -> node pointer -> canonical lowercase UUID -> {u,v}`。scope/nodeは対象definition graphの表示scope membershipに照合する。u/vはbool以外の有限数で0〜1、`(0.5, 0.5)`は禁止。UUIDはlayout内で重複不可。座標はnode-localで、nodeの移動や表示scopeごとのcopyとは独立する。
- `edge_endpoint_overrides_by_scope`は`scope -> canonical edge key -> {source?,target?}`。端点fieldの省略はautoを表し、明示値は`standard:<semantic port key>`または`custom:<canonical UUID>`。standard keyは`north/east/south/west`と形状固有vertex keyを区別する。vertex keyは`vertex:<shape>:<index>`で、indexはshape pathの開始点から順に0始まり。どのvertexが現在のshapeに有効かはL6-Bで判定する。
- edge keyは既存`WorkflowEdgeSelection`のraw `source,target,kind,label,occurrence`をこの順のJSON arrayとして、UTF-8、非ASCII文字をそのまま保持、余白なしでencodeした文字列。翻訳済みlabel、表示順、座標、表示endpoint投影を含めない。edge endpointの実際の表示先は既存loop/scope投影規則を使う。
- `WorkflowEdgeSelection`、canonical key、occurrence採番とport key grammarは`workflows.layout_types`で純Python共通化し、GUI/backendから共有する。v2のsave/readはscope membership、edge key、UUID/数値、custom endpointと実際のraw edge端点nodeの対応を検証する。不正参照はwriteを拒否する。
- v1 snapshotのreadを維持し、v1 payloadを送る既存client writeも受け付ける。新規writeはv2を保存する。現行rowがv2のときv1形式の座標更新はcustom portとedge overrideを保持する。field削除はv2 payloadで空mapを明示した場合に限る。
- `definition_layouts.sqlite`は初回write時にuser_version 1から2へtransaction内でmigrationする。tableの`schema_version` CHECKは`IN (1, 2)`へ更新し、既存rowのpayload、layout revision、created_atをそのまま保持する。read-only GETはmigrationを開始せず、user_version 1の旧schemaを読み取れる。unknown schemaは従来どおりrejectする。
- Layout CAS、append-only history、execution layout pin、definition revision/hash/ETag/bindingは独立したまま維持する。layout-only変更でdefinition storageを変更しない。
- L4 node/scope semantic mappingを再利用する。custom portは対応nodeが一意なら座標entryの有無に関係なく引き継ぐ。edge overrideは旧新graphでmapped `source,target,kind,label`が各一意の場合だけ新edge occurrence keyへ付け替える。occurrenceだけでは継承しない。参照不能なendpoint fieldだけを落とし、残る有効fieldと他overrideは維持する。
- Graph Editはv2を読み込んだ後、既存の座標・shapeを編集して保存するときもcustom portとedge overrideを含めて送り返す。新しいport/endpoint編集や描画は行わない。
- L6-Aの自動検証対象はv1 read/write compatibility、v2 validationとcanonical identity、migration/rollback/concurrent writer、history/CAS/pin、L4 semantic unique/ambiguous/deleted/port-only carry-forward、D6 exact graph API、GUI v2 coordinate roundtrip、definition hash/ETag不変を含む。L6-B/Cの実機受入とは区別する。

## L6-B port and edge endpoint rendering

- Port候補と端点投影は、通常shapeとloop markerの描画・hit-testで使う`node_shape_path`を輪郭の正本として共用する。標準cardinal keyは画面上の`north/east/south/west`。`vertex:<shape>:<index>`はpath生成と同じpolygon頂点順で、loop markerは既存`_loop_marker_points`の順序と流向変換を使う。ellipseとrounded rectangleにはvertexを作らない。
- 同じ座標の候補は表示上ひとつにまとめ、cardinalを表示keyに優先する。元のvertex keyはaliasとして解決し、既存保存値を有効にする。vertex keyのshapeが表示nodeの現在shapeと一致しない場合、そのedge sideだけautoへ戻す。
- custom UUIDの`u,v`はnode-local bounds上の`(u * width, v * height)`を方向点とし、bounds中心から輪郭の外までrayを延長して`shape_boundary_point`で交点を得る。custom portはnode移動、shape/size、loop流向に追従する。
- 定義graphと実行graphは共通resolverで、scope内のraw canonical edge keyと現在のdisplay endpointを使う。custom UUIDはそのdisplay nodeのscopeにある定義だけを解決する。endpointが非表示、custom UUIDがない、shape固有keyが不一致など解決不能なsideはautoに戻し、保存snapshotは変更しない。execution graphはrunにpinされたLayout Revisionを使う。
- 明示端点は既存orthogonal routingへ接続し、arrow tipをtarget輪郭に置く。端点nodeの内部と他nodeのboundsを通らない候補経路を選ぶ。edge両sideがautoの場合は従来のgeometry経路をそのまま使う。
- Switchのshared trunkは合成edgeで、layout overrideを持たない。raw branchにsource overrideがあればそのbranchだけsource portから独立して描く。他のbranchのshared trunkは維持し、全raw branchが独立した場合だけtrunkとsplit markerを省く。target overrideだけの場合は既存trunkを維持する。
- ordinary edge、Switch branch、loop body/return、scope endpoint、D6 child、過去executionを同じ契約で扱う。ポート候補表示、選択、ドラッグ、新規portの追加/削除といった編集UIはL6-Cの範囲とする。
- L6-Bの回帰は全shapeの非正方形と全flow方向、cardinal/vertex重複とalias、内側u/vの輪郭投影、移動/resize、片側/両側override、無効値のside別fallbackと保存値保持、loop展開、Switch幹のbranch分離、D6 scope、pinned execution snapshot、auto経路不変を含む。

## L6-C Graph Edit port editing

- 編集対象は定義Graphの既存Graph Edit modeに限る。通常閲覧、過去definition revision、実行Graphはread-onlyを保ち、L7/L8、runtime、free waypoint、edge接続先変更は扱わない。
- 選択nodeと選択edgeの両端に、そのscopeで表示中のstandard/custom候補を表示する。standard候補は固定。node右クリックからcustom portを追加し、クリック位置をshape outlineへ投影したnormalized `u/v`をUUID付きで保存する。custom portはoutline上をドラッグでき、右クリックで削除できる。
- edge endpointは同一display nodeの候補へ画面上12px以内でsnapする。最短候補を選び、同距離ではstandardを優先する。候補外dropは開始状態へ戻す。edge右クリックはsource、target、bothのoverrideを個別にautoへ戻す。
- Switch shared trunkは合成edgeのまま編集不可。選択raw branchのsource handleはswitch source outlineに置く。branch sourceを指定したraw branchだけを独立描画する。
- port drag中は該当custom portへ接続したedgeを追従させる。Escで開始状態へ戻し、完了した1 gestureを1つのUndo entryにする。endpoint dragもnode movementやnavigation modeと競合させない。
- custom port/endpoint overrideはL6-Aのscope、display owner、canonical raw edge keyとL6-Bのshape geometry/resolverを使う。deleteは現在scopeの現在display ownerに属するUUIDだけを削除し、そのownerをendpointとするraw edgeの一致UUID sideだけをautoへ戻す。同じraw edgeの別scope表示、同じUUIDを持つ別owner、反対sideは維持する。
- custom port、endpoint override、座標はlayout v2全体snapshotのdirty/discard、Undo/Redo、CAS save、reload、draft reprojectionへ含める。shape変更時はcustomを現在outlineへ再投影し、無効standard endpointの既存side別auto fallbackを維持する。
- 自動回帰はoffscreen GUI eventで追加・移動・削除・cancel、screen distance/tie snap、複数edge、Switch trunk/raw branch、loop/scope virtual endpoint、同一raw edgeの親/子scope投影、Undo/Redo、API write canonicalizationを確認する。関連Graph Edit/layout API/execution pin testsも実行する。Console再起動後の実機ユーザー受入は別途行う。

## L1 HTTP契約

既存の認証・JSON body size上限・definition error mapping・worker offloadを使う。全routeは`/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}`配下。

| Method / path | 契約 |
| --- | --- |
| `GET /layout` | 最新layout snapshotを取得。保存履歴がない場合はrevision 0の空snapshotを返す。 |
| `PUT /layout` | `{"expected_layout_revision": N, "layout": ...}`を受け取り、layout全体をCASで保存する。 |
| `GET /layouts?limit=50&cursor=N` | 保存済みsnapshotをlayout revision降順で返す。limitは1〜100。 |
| `GET /layouts/{layout_revision}` | 指定layout revisionをexact read。revision 0は空snapshot。 |

PUT bodyは必須fieldが`expected_layout_revision`と`layout`のみ。期待revisionはboolを含まない非負integer。v1 payloadを送る既存clientも受理し、保存rowはv2へ正規化する。v2の形は次の通り。

```json
{
  "schema_version": 2,
  "scopes": {
    "/do": {
      "/do/0/example": {"x": 20.0, "y": -40.0, "shape": "rounded_rectangle"}
    }
  },
  "custom_ports_by_scope": {},
  "edge_endpoint_overrides_by_scope": {}
}
```

`scopes`は完全snapshotで、PUTに含めない既存scope/node overrideは削除される。各scope keyは表示scope pointerであり、value keyはそのviewで実際に表示可能なnode/endpoint identityと照合する。既存v1の実node pointer形式はそのnodeの所属scopeを直接表示するとき引き続き有効。親viewにはloop expansionで表示可能なdescendantだけを許可し、別scopeのentry/exitや実在しないloop endpoint、任意IDは拒否する。virtual scope entry/exitのvalueは`x`,`y`のみとする。loop start/endの個別display IDは独立した位置とshapeを持つ。既存の`{loop_pointer: {x,y,shape?}}`は所属scope表示におけるloop startのlegacy保存値として読み込み、明示的な`@loop:{loop_pointer}:start`と同じsnapshot内に重ねて保存することは拒否する。編集後のsnapshotは個別display IDを使う。node valueは`x`,`y`必須で未知fieldを拒否する。座標はboolを除く有限int/float、絶対値10,000,000以下。shapeは既存presetの`rectangle`、`rounded_rectangle`、`diamond`、`ellipse`、`hexagon`、`loop_start`、`loop_end`。

- `400 invalid`: body、pointer、shape、座標、queryが不正。
- `404 not_found`: definition/revision/layout revisionが存在しない。revision指定は正確なrepository getterを使い、latestへfallbackしない。
- `409 layout_conflict`: `expected_layout_revision`が最新値と不一致。
- `409 definition_revision_not_latest`: 対象definition revisionは存在するが、definitionの最新revisionではない。
- `413 payload_too_large`: 既存のJSON body上限超過。
- `503 repository_unavailable`: layout store、definition graph projection、またはstorage schemaを利用できない。

no-op PUTも定義repositoryの最新revision write guardを通過した後、layout storeのBEGIN IMMEDIATE内でexpected revisionを確認し、内容一致時には新しいlayout revisionを発行しない。layout APIはdefinition ETagを返さず、definition ETagとlayout CASを混ぜない。

## L1保存スキーマ

- DB: definition state root内の`definition_layouts.sqlite`。definition/metadata/DBOS databaseと分離。
- `PRAGMA user_version = 2`。旧user_version 1 layout DBはread-onlyで読み、初回write時にatomic migrationする。未知schemaはfail closed。readはDBやstate rootを新規作成しない。
- table: `workflow_definition_layout_revisions`。
- columns: `definition_id TEXT`, `definition_revision INTEGER`, `layout_revision INTEGER`, `created_at TEXT`, `schema_version INTEGER`, `payload_json TEXT`。
- primary key: `(definition_id, definition_revision, layout_revision)`。保存snapshotはappend-only。
- 保存JSONはUTF-8、key sort、compact separators、NaN禁止のcanonical JSON。
- revision 0は未保存の空layoutで、DB rowを持たない。保存revisionは1から増加し、同一内容はCAS後no-op。
- layout writeは`BEGIN IMMEDIATE`で最新revisionを照合し、WAL/FULL同期を使う。state rootとdatabase pathのsymlink/junctionを拒否し、transaction失敗時はrollbackしてconnectionを閉じる。

L1時点のschema v1では`scopes` key domainを、GUI非依存graph projectorで検証した表示scope/endpoint IDへ拡張した。L6-Aではrow payload v2と`schema_version IN (1, 2)`を導入し、旧rowのpayload/revision/created_atは変更せずschemaをtransaction内で更新する。definition hash/ETag/binding、YAML、contract、MCP、実行画面の実行意味は変えない。APIのD6投影は既存のenable flagとexact D6 revision getter経路を使う。

## L1検証対象

read非作成、revision 0、再open復元、definition/revision間の独立性、immutable history、CAS競合/no-op、全snapshot置換、pointer/shape/number validation、exact revision 404、認証/error mapping、schema failure/rollback、およびdefinition hash/ETag/binding不変を確認する。GUI/MCP接続、実行画面での配置復元、新revision carry-forward、実機Console受入は後続Phase。
