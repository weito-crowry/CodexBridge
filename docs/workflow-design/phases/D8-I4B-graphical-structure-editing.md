# D8-I4-B: graphical definition structure editing

- **状態:** 承認済みI4-B scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。manual GUI dogfoodはI7に残す。
- **基点:** `codex/workflow-d8-i0-design`、開始HEAD `9fd97af9f7f2895aa14203c05f01442d341dcb8b`。
- **正本:** OWS YAML。既存`WorkflowDefinitionsDialog.yaml_editor`がdraft sourceを保持する。
- **範囲外:** I5 execution GUI、HTTP/MCP/API、DBOS/runtime、永続layout、外部依存、I2-B2 checkpoint decode。

## 1. source-preserving edit model

`workflow_definition_graph_edit.py`はI4-AのSafeLoader node tree、source mark、pointer、semantic validationを再利用する。scope pointerから元YAML ASTのsequenceをたどり、projectionで省略されたtaskがあるscopeのindexを編集位置に使わない。操作前にgraph source、dialog YAML text、要求時の`expected_source`を完全一致で比較する。

既存source全体を`safe_dump`しない。新しいtask/case fragmentだけを生成し、task/caseのYAML block spanを局所挿入・削除・移動する。移動時は選択task blockのsource bytesをそのまま使う。renameはname spanと同一scopeにある明確な`then`参照だけを書き換える。候補を再parseし、要求したAST semantic変換が成立した場合だけdialogのYAML editorに反映する。QtのUTF-16 cursor位置に変換した一つの最小差分範囲を`QTextCursor.beginEditBlock()`で置換するため、各構造操作を1回undo/redoできる。no-opはeditorを変更しない。

基本task nameは同scopeで一意とし、`continue`/`exit`や制御文字を拒否する。task削除は同scopeの明示`then`/switch target参照が残る場合に拒否して、先に配線を直すよう促す。task block前後のcomment所有が曖昧な個別操作は`comment_boundary_ambiguous`へfallbackする。scope全体は不必要にread-onlyにしない。非empty flow sequence、partial scope、anchor/alias、duplicate key、tag、unsafe/ambiguous span、source 64 KiB超過は該当操作またはdraftをYAML editorへfallbackする。空`do: []`の最初のtask追加は対応する。

## 2. graph operations

- **Add:** 選択taskの直後、またはscope末尾へ追加する。empty scopeでは最初のtaskを追加できる。set/call/do/for/switch、D5 while/repeat-until、D6 child workflow、loop-control break/continue、raw task specification YAMLのtemplateを用意した。structured scopeは初期body taskを含む。
- **Call examples:** mock-job、codex-job、Agent、variable、Gitの既存call targetを選べる。with-mapは既存fixtureに合わせた例を先に表示する。Agent/Git/variable/child workflowはstrict contract、定義profile、variable declaration等の前提があるため、templateだけでvalidate成功とは扱わない。server validationを正本とし、未確定値はYAML/contract側で修正する。
- **Delete:** 対象taskと子task数を確認する。参照中のtaskは削除しない。削除対象task subtree内の内容だけが削除される。
- **Move:** 同一scopeの隣接taskを上下に入れ替える。implicit `continue`の順序が変わるのは明示した構造操作の結果である。
- **Rename:** 同scopeのtask名と、明確な同scope `then`/switch targetだけを更新する。式や未知metadataを文字列検索置換しない。
- **Continuation/branch:** generic `then`は`continue`、`exit`、同scopeのtaskを選べる。switch caseを一覧し、条件/target編集、case追加・削除ができる。default caseは既存defaultの前に挿入し、最後のcaseは削除しない。scopeをまたぐdrag/drop、自由なedge描画、曖昧なjump/branch変更はYAML fallbackにする。
- **Structured loop:** D5の既存marker、`for`、break/continue呼び出し形式を再利用する。while/repeat-untilの既存markerでは`condition`と`max_iterations`のscalar propertyを既存のsource-CAS編集経路で変更できる。`at`などloop構造metadataはproperty editorから変更しない。loop-controlは最寄りのmarked loop bodyだけに候補を出す。repeat-until graphに「zero iterations」exit edgeを表示しない。iteration/branchの実行結果を推定しない。

node追加・削除・moveは構造からscope entry/exitを再投影する。loop metadataとrepeat/entry/exit edgeはYAML構造から決める。serverのdefinition graph APIは呼ばず、Graph操作で追加のHTTP read/writeを起こさない。

## 3. GUI and I3 integration

既存`WorkflowDefinitionGraphWidget`にAdd/Rename/Delete/Move、continuation、switch case controlsを追加した。操作要求はexpected sourceとともにdialogへ渡し、dialog側で編集可能revision、mutation/saved-run lock、CASを再確認してから純粋edit modelを呼ぶ。更新後はGraphを再parseし、変更後pointerを選択する。I3 save/validate/ETag/retry、saved run startは既存dialog/controller経路を通る。

I4-A property fragmentが未Applyの間は構造操作、node/case/scope選択、Graph refresh、tab切替で内容を捨てない。fragmentをdialogのdirty stateに含め、save/validate/runを無効化し、draft payloadも拒否する。Apply/Discardを求め、definition selection/reload/closeでは既存dirty-confirmationを使う。過去revision、detail/mutation中、unknown mutation、saved-run start中は構造編集できない。

## 4. focused verification

Windows `scripts/test_windows.ps1`で次のfocused suiteを実行し、**148 passed / exit 0**。

- `test_console_workflow_definition_graph_edit.py`
- `test_console_workflow_definitions.py`
- `test_console_workflow_definition_controller.py`
- `test_console_workflow_graph_widget.py`
- `test_workflow_definition_graph_edit.py`
- `test_workflow_definition_graph_model.py`
- `test_workflow_graph.py`
- `test_workflow_d5_i1_structured_loops.py`
- `test_workflow_definition_api.py`
- `test_workflow_saved_api.py`

確認内容はsource CAS、nested scope、comment/unknown field保持、move/rename/明示参照、参照中delete拒否、then/switch edit、case順序/default、empty `do`追加、flow/partial/曖昧span fallback、UTF-8/UTF-16位置、候補semantic再parse、D5 while marker condition/max_iterations property、Qt add/rename/switch dispatch、1操作undo/redo、未適用property fragmentのsave/validate/run/navigation抑止、OWS/D5/D6 fixture由来templateを含む。

Ruff check、Ruff format check、対象4 source moduleのmypy、compileall、locale JSON parse、文書リンク、`git diff --check`を実施済み。full pytest、production run、Bridge再起動、migration、config/venv変更、manual GUI dogfoodは行っていない。GUIの実機操作はI7で受け入れる。

## 5. 残件

- **I5:** [read-only execution visualization](D8-I5-execution-visualization.md)を実装・focused検証済み。実画面のmanual dogfoodはI7に残す。
- **I7:** I3/I4/I5 GUI manual dogfood、D7 recipe代表構造を用いた統合/限定実機受入。D7既存runは再実行しない。
- 表現が曖昧なYAML範囲は引き続きYAML editorを使う。flow styleのnonempty sequence、anchor/alias、duplicate/tag、曖昧なcomment境界、scopeをまたぐ編集、自由edge配置はgraph操作対象外。
- #245はI7までopen。#221/#242/#243、D7既存証跡の意味・数値は変更していない。I2-B2はD8範囲外でpickle checkpointを読まない。

## 6. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I4-A graph editor foundation](D8-I4A-graphical-definition-editor.md)
- [I5 execution visualization](D8-I5-execution-visualization.md)
- [I3-A saved definition management](D8-I3A-saved-definition-management.md)
- [I3-B saved run start](D8-I3B-saved-run-start.md)
- [Graph model tests](../../../tests/test_workflow_definition_graph_model.py)
- [Graph structure model tests](../../../tests/test_workflow_definition_graph_edit.py)
- [Graph structure dialog tests](../../../tests/test_console_workflow_definition_graph_edit.py)
