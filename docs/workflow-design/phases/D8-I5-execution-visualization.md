# D8-I5: read-only Workflow execution visualization

- **状態:** 承認済みI5 scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。manual GUI dogfoodと総合受入はI7に残す。
- **基点:** `codex/workflow-d8-i0-design`、I5開始HEAD `40ea84ae1c63d05f41295b2ee7c74edb4b5539c5`。
- **参照:** [I2-D tasks/events schema 2](D8-I2D-execution-projection-api.md)、[I4-A graph editor](D8-I4A-graphical-definition-editor.md)、[I4-B structure editor](D8-I4B-graphical-structure-editing.md)。
- **範囲外:** saved definition編集、DBOS/runtime/journal writer、HTTP/MCP server contract、I6 tool parity、I7実機受入。I2-B2 pickle checkpoint解析はD8範囲外。

## 1. 表示と情報源

Workflow management画面の既存Execution graph tabにschema 2用read-only explorerを追加した。schema 1の既存graph widgetは維持し、responseの`schema_version`に応じてstackを切り替える。schema 2にはroot/child scope、attempt、iteration vector、node occurrence、Agent、checkpoint、journal summaryとevent pageを表示する。

上部には従来のauthoritative workflow status、rootのpinned definition revision、execution coverage、excluded/omitted/truncated件数、stale/errorを分けて表示する。node色は補助観測だけを示し、開始観測・完了観測・失敗観測・制御終了観測・混在・未観測を区別する。root成功から全node成功を推定しない。選択scope/attempt/iterationの複数occurrenceは混在状態として扱い、同じpointerをroot/child/replay間で共有しない。

子scope選択時はscope identityの`definition_id`とpinned `revision`を照合して保存済みgraphを取得する。これはそのrevisionの表示であり、run-local sourceとの同一性を再証明したものではない。取得不能時は最新revisionを代用せず、検証済みoccurrenceから観測pointer一覧を表示する。rootはtasks schema 2のpinned graphを使う。graph attributes、入力・出力値、式、prompt、path、secret、checkpoint本文は表示しない。Agentとcheckpointはscope/node/vector別の証跡として表示し、attempt IDがない記録を特定attemptへ推定結合しない。

## 2. bounded read model

`workflow_execution_projection.py`はschema 2のwireをfrozen value modelへallowlist変換する。workflow/run/snapshot identity、status/coverage、scope/parent/attempt/occurrence identity、Agent/checkpoint要約、event cursorを型・値域・件数で検証する。server上限（scope/attempt/Agent/checkpoint 256、node occurrence 512、static node 256、edge 1024、vector長64、pointer 2048 bytes）を越える値は受け付けず、切り詰められた応答に含まれるparent/attemptのない記録は孤立表示と件数表示に留める。未知fieldは読み捨て、前の正常表示は不正応答で置き換えない。

event cacheは最大500件かつ表示文字列192 KiBまで保持する。HTTP/MCP上のexclusive `after_id`、`next_after_id`、`has_more`、`retry_pending`、`reset_required`/`retry_after_id`をそのまま尊重する。barrier待ちは同じcursorで次のpollへ進め、ページ内再帰pollを行わない。reset指示ではserverが指定したretry cursorより後のcacheを破棄し、同tickで再fetchしない。明示再読込ではcursor 0から読む。表示scope/attempt/vector/nodeのfilterは取得済みeventに限り、未取得範囲を「eventなし」と表示しない。

## 3. transport・polling

tasks/events clientにkeyword-only `projection_version=1|2`を追加した。既定version 1は従来のURL/queryを維持し、version 2だけ`projection_version=2`を送る。schema 2を返さないlegacy/strict v2はschema 1表示へ交渉する。旧serverの明確な`400 invalid_query`もrun/token selection単位で一度schema 1へfallbackする。認証拒否、通信失敗、不正payloadをfallbackで隠さない。run/token/selection変更時はcursorとchild graph cacheを分離または破棄する。

graph tabがvisibleな時だけtasks/events/child graphを読む。3秒timer tickはinflight graph requestを中断せず次周期まで待つ。明示refresh、run/token/selection変更、tab hide、close/shutdown時に必要なrequestをcancelし、epoch/selection/scope generationで古い応答を拒否する。同じterminal runはtasks snapshotと取得可能なevent pageを完了した後、自動pollを止める。unavailable、`retry_pending`、残ページ、truncatedでは周期的な読みを継続し、手動refreshでも再開できる。child graphは同一run/token epoch内の最大16件をcacheする。

## 4. 実装と検証

- `api_client.py`: tasks/events projection versionとexact revision graph GET。
- `workflow_controller.py`: schema 2 negotiation、cursor、stale response guard、可視時poll、terminal stop、child graph読取。
- `workflow_execution_projection.py` / `workflow_execution_v2_widget.py`: schema 2 bounded read modelとscope/attempt/iteration/event explorer。
- `workflow_graph_widget.py` / `workflows_dialog.py`: 既存schema 1 widgetを保ったまま、観測state overlayとstack切替を追加。
- `ja-JP.json`: I5表示文言と観測enumの翻訳。

Windows wrapperによるfocused検証:

- read model/client/controller Qt suite: **70 passed**。
- final locale/i18n and read-model recheck after duplicate-key cleanup: **40 passed**.
- schema 1 graph/dialog、HTTP/MCP task projection/API、D6 projection suite: **151 passed, 1 skipped**。skipはWindowsでtest symlinkを作れない既存環境条件。
- 実isolated recovery fixture: 6 attempts/121 eventsを4ページでHTTP/MCP parity確認し、schema 2 normalizerで各pageを検証。該当I3a caseを再実行して **1 passed**。
- 実isolated API-to-worker fixture: 3 attempts/22 node occurrences/57 eventsのwireをschema 2 normalizerに通し、先頭7 eventを検証。該当I5c2 case **1 passed**。
- closeout: Ruff check/formatは対象11ファイルでPASS、対象6 console moduleのmypyは問題なし、変更source/testのcompileallはPASS。localeは重複なしの1,227 keysでliteral `tr()` keyを欠損なし、README/I0/I4-B/I5文書のlocal linkを確認し、`git diff --check`と保護対象/scope差分監査も実施した。

最初のfixture一括実行では追加テストの引数/cursor assertに2 failuresがあり、該当する二ケースを修正後に個別再実行してpassを確認した。async native fixture内でQt applicationを起動する試みはWindows access violationになったため、実API wireをpure normalizerで検証し、Qt widgetはoffscreen Qt suiteで別に検証した。manual GUI dogfoodは未実施でI7に残す。

## 5. I6で行ったI5小修正

- root scopeでは保存定義graph GETを行わず、tasks payloadのpinned static graphを表示する。child scopeだけがpinned `definition_id/revision`のGET対象となる。
- child graph取得失敗を有限negative cacheに入れ、同じscopeの通常poll/event応答から即時再要求しない。最大16 revisionを成功graphと共有し、明示refreshまたはscope切替後は再試行できる。失敗時はlatest revisionへ置換せず観測pointerにfallbackする。
- projection version 2のtasks/events要求ではHTTP error status/bodyを保持し、旧serverの400 `invalid_query`だけschema 1へfallback可能にした。projection version 1のerror mappingは変えず、403/timeoutではfallbackしない。
- Console client/controllerの関連回帰は**9 passed**。I6の11ファイルfocused batch **174 passed**にも含まれる。詳細は[I6 parity記録](D8-I6-mcp-parity.md)を参照。

## 6. 制約と残件

- 子scopeのgraph表示は保存済みpinned revisionを使うが、run-local YAMLとの同一性を主張しない。GET失敗時は観測pointerにfallbackし、refreshまたはscope切替まで同一scopeを再fetchしない。
- eventsはjournalに記録された補助観測であり、終端状態やbusiness resultではない。取得済み範囲外、open attempt、欠落scope、coverage partialを成功や失敗へ補完しない。
- 実画面の可読性、D7 recipeを使う人手操作、実Bridge上のrefresh/child graph挙動はI7で確認する。製品Bridge、実run、production stateは今回使っていない。
- I6では既存Workflow MCP toolのHTTP対応を棚卸しし、definition managementのD6 parityと上記Console修正をfocused検証した。I7ではI3/I4/I5 GUIを合わせた限定受入を行い、#245を含む総合判定を行う。I2-B2は本来の目的をI2-C/Dの直接観測で満たしたためD8から除外し、pickle checkpoint本文は読まない。
- #245はI7までopen。#221/#242/#243とD7証跡は変更していない。formal D8はDRAFTのまま。

## 7. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I2-D実装・受入記録](D8-I2D-execution-projection-api.md)
- [I3-B saved run start](D8-I3B-saved-run-start.md)
- [I4-A graph editor](D8-I4A-graphical-definition-editor.md)
- [I4-B structure editor](D8-I4B-graphical-structure-editing.md)
- [I6 MCP parity and Console fixes](D8-I6-mcp-parity.md)
- [I5 read model / widget tests](../../../tests/test_console_workflow_execution_projection.py)
