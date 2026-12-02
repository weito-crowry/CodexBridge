# D6-I1-A 子Workflow wire・静的依存グラフcompiler

**状態: 隔離validator/compiler実装済み、D6 formal designはDRAFT。** このsliceは静的検証だけを行う。保存、admission、worker実行、DBOS child dispatchは有効にしていない。

- 実装基準: D6-I0 `6b91a977399379f3f6de39337cac5ed08b85cad8`
- D6-I0設計: [child Workflow runtime contract](D6-I0-child-workflow-runtime-contract.md)
- D6-I0 native DBOS証跡: [runtime PoC evidence](D6-I0-child-workflow-runtime-poc-evidence.md)

## 範囲

I1-Aはstrict definition revisionの静的child参照を検証し、rootから到達できるrevision graphをimmutable planへ変換する。rootと各childは、resolverから固定ID/revisionの検証済み`StrictDefinitionRevision`として受け取る。I1-Aはresolverを隔離validatorへ注入するだけで、保存store、public API、admission、workerから呼び出さない。

次は未実装である。

- I1-B: D6専用root manifest/binding version、graph digestの予約への結合、private child invocation ledgerのschema
- I2: child入力の評価・D1正規化、独立scope、output contractとreturn
- I3以降: DBOS child start/join、multi-row status projection、recovery、cleanup、Agent/D5 runtime統合

旧revision、legacy保存形式、公開API、OWS公式schema、D1-D5 reader/worker/admissionには変更を加えていない。

## Wire

```yaml
call: codexbridge-workflow
with:
  definition_id: "11111111-2222-4333-8444-555555555555"
  revision: 1
  input:
    item: "${ .item }"
```

`with`はexact keys `{definition_id, revision, input}`を要求する。definition IDは小文字canonical UUID、revisionは`bool`を除く正整数である。latest、省略、動的ID/revision、未知key、workspace/provider overrideは拒否する。inputは明示必須で、JSON object templateまたは全体が`${...}`形式のjq expressionを受け付ける。object templateは既存strict JSON parserとset-value jq構文・現在のlexical scopeで検証する。nested JSON null等は許可するが、top-levelのnull/array/scalarは拒否する。

jqは構文と変数名だけを静的にcompileする。I1-Aでは式を評価せず、child input schemaとの値検証もしない。呼出先revisionとcontractの固定・一致検査を行う。callの検出はOWS task treeを走査するため、prompt/schema/data内の同じ文字列はedgeにならない。親taskの通常の`input`/`output`/`export`規則は変わらない。

## Revision graph

`src/codex_bridge/workflows/child_workflow_graph.py`は`validate_d6_definition(root_revision, resolver)`を提供するprivate validation entrypoint。strict contractを必須にし、revision object、source/canonical/contract hash、contract binding digestを検証してから呼出先を処理する。resolverにはliteralの`(definition_id, revision)`だけを渡し、返却revisionのidentityを照合する。latest lookupは行わず、到達しない定義は探索しない。

planはfrozen dataclassとtupleだけを保持する。nodeはdefinition ID/revision、source/canonical hash、contract version/hash、binding digest、`max_live_codex_jobs`、local capabilityを持つ。edgeはcaller revision key、task-tree JSON pointer、callee revision keyを持ち、同じcalleeでもpointerごとのedgeを残す。JSON pointerは既存`task_tree.classify_task_tree`の`~0`/`~1` escape規則を使う。

走査はDFS active setでcycleを検出する。完了済みnodeは再解決しないため、共有DAGをcycleと誤認しない。nodeは`(definition_id, revision)`単位で一度だけ解決する。graph-wide上限は256 nodes / 8192 edges。定義storeのrevision source上限64 KiBを前提に、resolver回数とplan/edge保持量を有限にする技術上限であり、業務上の反復回数・待機時間制限ではない。

serialization version 1は次の値を`canonical_json`で直列化する。nodesはID/revision、edgesはcaller ID/revision/pointer/callee ID/revisionでsortする。

```json
{
  "version": 1,
  "root": {"definition_id": "...", "revision": 1},
  "nodes": [{"definition_id": "...", "revision": 1, "source_sha256": "...", "canonical_sha256": "...", "contract_version": 1, "contract_sha256": "...", "binding_digest": "...", "max_live_codex_jobs": 1, "local_capability": "strict_pure"}],
  "edges": [{"caller": {"definition_id": "...", "revision": 1}, "node_pointer": "/do/0/child", "callee": {"definition_id": "...", "revision": 1}}],
  "requires_agent": false
}
```

`graph_sha256`は`sha256_json({"domain":"codexbridge-child-workflow-graph-v1","graph":<serialization>})`で計算する。raw definition、input template/expression、promptはserializationに含めない。definition source hashがwire/inputの変更を、各nodeのcontract/binding hashとedgeが参照先・構造の変更を捕捉する。

## Validation境界と段階制約

- non-D5 strict callerはprivate interpreter modeで既存subset/OWS schema/contract/jq validationを再利用する。公開`validate_workflow`はD6 callを引き続き拒否する。
- child-free D1-D5 revisionは既存validatorで検証する。D5 child-free pure/Agent leafは受け付ける。
- D5 markerを持ち、child callを含むrevisionはI5統合まで明示的に拒否する。D5 loop compiler、task pointer、Agent投影の意味は変更しない。
- `codex-job`と`mock-job`をroot/descendantのどこに含む場合も拒否する。local capabilityは既存`StrictTaskTreeKind`から記録し、transitive `requires_agent`はgraph plan全体から導く。Agentを含むrevisionの既存`max_live_codex_jobs=1` sentinelを維持し、root sentinelも確認する。
- resolverがlegacy/missing revisionまたは要求と異なるidentityを返す場合、hash形状・整合性が不正な場合、cycle/self-referenceがある場合は拒否する。

I1-AはDB、設定、manifest、公開validatorの許可範囲を変更しない。既存のproduction save/read/admissionでは新wireはまだ受け付けられず、実行許可も追加されていない。

## Isolated tests

`tests/test_workflow_d6_i1a_child_graph.py`はhashを計算したstrict revision fixtureとinjected resolverを使用する。正常系はliteral/object/expression input、nested null、for/do pointer escaping、複数edge、共有DAG、多階層、Agent capability伝播、D5 child-free leaf、deterministic serialization/hashを確認する。拒否系はbool/zero/latest/dynamic revision・ID、wire key/type、invalid jq/lexical variable、missing/mismatched/legacy resolver、cycle、legacy job、D5 caller、hash不一致を確認する。call風文字列をprompt/schema/dataに置いたときedgeが作られないこと、通常validator/saveが拒否することも確認する。

最終隔離検証は次のとおり。

- `uv run pytest -q tests/test_workflow_d6_i1a_child_graph.py tests/test_workflow_d5_i1_structured_loops.py tests/test_workflow_d5_i2_structured_loop_execution.py tests/test_workflow_d5_i4b_production_admission.py tests/test_workflow_d1_i7a_variable_call_validation.py tests/test_workflow_definitions.py tests/test_workflow_official_schema_cache.py tests/test_python_module_size.py` — **207 passed, 2 skipped**。skipはWindowsのsymlink作成権限による既存条件。
- `uv run ruff check src/codex_bridge/workflows/interpreter.py src/codex_bridge/workflows/child_workflow_graph.py tests/test_workflow_d6_i1a_child_graph.py` — PASS。
- 同じ3ファイルへの`uv run ruff format --check` — PASS。
- `uv run mypy src` — PASS（169 source files）。
- `uv run python -m compileall -q src tests scripts` — PASS。
- `git diff --check` — PASS。

full pytestとI0 DBOS PoCは再実行していない。I1-AではDBOS、実Agent、運用stateを使用しない。

## I1-Bへの引継ぎ

graph planとdomain-separated digestは静的compiler内で確定したが、root request bindingへの格納、D6 manifestの明示version、private child invocationの永続schema/identity、root/child snapshotのbindingは未接続である。これらをI1-Bで定義し、保存/admissionへ接続する前にversioned compatibility boundaryを確定する。D5 callerのchild edge対応は後続I5の対象として残す。
