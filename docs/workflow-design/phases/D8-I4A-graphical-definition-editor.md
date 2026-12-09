# D8-I4-A: graphical definition editor foundation

- **状態:** 承認済みI4-A scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。manual GUI dogfoodは未実施でI7に残す。
- **基点:** `codex/workflow-d8-i0-design`、開始HEAD `d13fb06263b0e518248723990a977a4ef7bc4232`。
- **正本:** OWS YAML。既存`WorkflowDefinitionsDialog.yaml_editor`がdraft sourceを保持し、Graph viewはそのsourceから毎回local projectionを作る。
- **I4-A範囲外:** node/edge/branch/scope構造変更（I4-Bで別途実装。詳細は[I4-B記録](D8-I4B-graphical-structure-editing.md)）、I5 execution GUI、保存layout、API/MCP/DBOS/runtime変更、追加YAML依存。

## 1. 実装

### YAML adapterとlocal graph

`workflow_definition_graph_model.py`は`yaml.scan`と`yaml.compose_all(..., Loader=SafeLoader)`を使い、PyYAML node treeのmarkからlocal graphを作る。任意tagのconstruct/evalや`safe_dump`によるsource全体の再生成はしない。sourceはUTF-8で64 KiBまで、task item 256、edge 1,024、scope depth 24に制限する。範囲外や構文不正はsourceを変更せずfallback理由を表示する。

node pointerは既存projectorと同じ`/do/{zero-based order}/{JSON Pointer escaped task name}`形式で、nested `do`/`for` bodyは`/do` suffixを続ける。表示するscopeは一つずつとし、親taskの子task数、`for`/`while`/`repeat-until` badge、call target、scope内のsequence/jump/branch/loop/exit edgeを表示する。switch条件や実行値を再評価・推定しない。D6 child Workflow、Agent、Git、variable callは既存YAML上のcall targetとして表示するだけで、実行やserver readを行わない。

不正/未対応taskは理由を残した部分表示にする。空draftにはYAML入力を促す案内を表示する。anchor/alias、duplicate key、custom tag、complex/non-string mapping key、multiple YAML document、構文不正は編集可能なgraphへ投影せずYAML fallbackにする。block scalar propertyはgraphから参照できるが編集不可。通常の未知fieldは保持し、別の安全なproperty編集まで一律に禁止しない。

### Property edit

I4-Aではtask name、operation、`then`、`do`/`for` body、switch/branch wiring、loop/control metadataをgraphから変更しない。選択taskの`with`、`input`、`output`、`export`、`set` section内にあるsource spanを特定できるscalarか、1行のJSON-compatible flow valueだけをfragment editorへ出す。block scalar、span内comment、非JSON scalar、曖昧な値はread-only表示しYAML editorへ誘導する。

Applyは表示modelのsource fingerprintと現YAML textの完全一致を確認し、対象spanだけを差し替える。候補sourceをSafeLoaderで再parseし、選択propertyを除くsemantic treeとnode/scope/edge topologyが一致する場合だけ反映する。反映は`QTextCursor`の単一edit blockで既存YAML editorへ行い、undoで元sourceへ戻せる。PyYAMLのPython offsetをQt UTF-16 cursor位置へ変換し、emoji等を含むsourceでも対象箇所以外をずらさない。YAML/Contract tabとGraph tabの切替、Refresh、scope drilldownはsourceを変更しない。未適用fragmentはApplyまたはDiscardまで選択/タブ切替で破棄されない。

Apply後は既存`textChanged`処理でdraft dirtyとvalidation fingerprint staleを更新する。Graphから保存・実行は行わない。過去revision、definition detail/validate/save中、unknown mutation、saved run start中はproperty編集を無効にする。未知のcontract field、ETag、save/retry stateはI3経路に残す。

### GUI

既存の保存定義dialogに「YAML / contract」「Graph editor」tabを追加した。Qt `QGraphicsScene`/`QGraphicsView`でnode box、scope entry/exit、edgeを表示し、クリック選択、子scopeへの移動、親scopeへ戻る操作、wheel zoom、middle-button panを提供する。自動配置のみでlayoutは保存しない。Graph tabが表示されている時だけparse/debounce refreshする。実行中Workflow graph widgetは変更していない。

I3-Bの記録に残っていた「I3-B未完了」状態をI0冒頭で実装済みに修正した。定義dialog closeを親画面から要求し、dirty draft確認がキャンセルされた時は親のpending-close markerを解除する。後で定義dialogだけを閉じても親が閉じない回帰testを追加した。

## 2. 検証

Windows `scripts/test_windows.ps1`で次を一度のfocused suiteとして実行し、**137 passed / exit 0**。

- `test_console_workflow_definitions.py`
- `test_console_workflow_definition_controller.py`
- `test_console_workflow_controller.py`
- `test_console_workflow_graph_widget.py`
- `test_workflow_definition_graph_model.py`
- `test_workflow_graph.py`
- `test_workflow_d5_i1_structured_loops.py`

代表確認にはD7 multi-issue pure recipe、legacy OWS fixture、D6 pure/Agent root YAML、D5 repair loop recipeとstructured while metadataを使用した。pointer escape、scope/branch/loop/exit、未知field/commentを保った局所置換、stale source CAS、duplicate/anchor/alias/custom fragment/malformed/oversize/empty-source fallback、block scalar read-only、UTF-16位置、undo、revision/mutation lock、graph hidden時のparse抑止、親close回帰を含む。

Ruff check、Ruff format check、変更4 source fileのmypy、対象source/test compileall、ja-JP locale JSON parse、`git diff --check`を実施した。full pytest、production run、Bridge起動/再起動、migration、manual GUI dogfoodは実施していない。fake/offscreen testを実Bridge/manual acceptanceとして扱わない。

## 3. 残件と境界

- **I4-B:** この記録の後続sliceで構造編集を実装済み。操作範囲とYAML fallback条件は[I4-B graphical structure editing](D8-I4B-graphical-structure-editing.md)を参照。
- **I5:** 実行schema 2のnode/iteration/tree/drilldown表示。
- **I7:** I3/I4 GUIのmanual dogfoodと統合受入。既存D7実機runは再実行しない。
- **I2-B2:** C/Dの直接観測でD8目的を満たすためD8範囲から除外。pickle checkpoint本文を読まない。
- **#245:** I7までopen。#221/#242/#243、D7既存証跡の意味・数値は変更していない。

## 4. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I3-A saved definition management](D8-I3A-saved-definition-management.md)
- [I3-B saved run start](D8-I3B-saved-run-start.md)
- [YAML graph model tests](../../../tests/test_workflow_definition_graph_model.py)
- [saved definitions dialog tests](../../../tests/test_console_workflow_definitions.py)
