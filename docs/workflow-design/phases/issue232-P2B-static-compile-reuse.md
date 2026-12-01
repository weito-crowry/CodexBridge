# Issue #232 P2-B — 静的jq検証とLoop Planのcontent-keyed再利用

## 結果

process-localのbounded LRUを2種類追加した。

1. 静的jq検証は、scope rewrite後の式と、jqへ渡す変数名の完全なsorted tupleで成功結果だけを再利用する。compiled jq objectや実行時値は保存しない。
2. strict D5 Loop Planは、順序を保持するdefinition JSONと`CompiledContract`の全dataclass fieldをkeyに再利用する。planはfrozen dataclassとtuple/string等だけから成り、cache hitでも同じ不変planを返す。

`validate_workflow`、snapshot/Definition/request/binding/schema/ledgerの動的検証は毎回実行する。完全verified adapter、DB/worker、API/wire、step identity、永続形式、default flagsはcacheしない。

## 再現条件

- 作業branch: `codex/issue232-checkpoint-profiling`
- 変更前base: `d338dfb0eee42fa5f7807a184ac9e53cc6fdadc7`（P2-A）
- `origin/dev`: `11a841e7eabd0a94c0681615d6b6c4178286b8a8`
- 環境: Windows native、既存uv環境、Python 3.14.10
- fixture: 同じ保存済みD5-I5 recipeを隔離temporary stateへ予約。通常harnessはadapter 4回、`scoped_projection` 3回。cacheはfixture作成後、計測開始前にclearした。
- timer: `perf_counter_ns`、`process_time_ns`、`thread_time_ns`。関数別計測は診断harness wrapperで、cProfileは使わない。
- コマンド:

```powershell
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --dbos
```

## 性能比較

| 測定 | P0中央値 | P2-A実測範囲 | P2-B今回のwarm中央値（2 process） |
| --- | ---: | ---: | ---: |
| adapter再構築 | 3.082 s | 1.555–1.813 s | 0.881 / 0.935 s |
| `scoped_projection` checkpoint | 3.113 s | 1.468–1.570 s | 1.091 / 0.967 s |

P2-A比ではadapterが約40–51%短縮した。checkpointは約26–38%短縮し、中央値は約0.97–1.09秒だった。P0比ではadapterが約70–71%、checkpointが約65–69%短縮した。checkpointの約1秒目標はおおむね達成したが、process間の計測変動があるため固定性能assertionは設けていない。

最後の計測processではadapter warm中央値がwall 935 ms、process CPU 297 ms、checkpoint中央値がwall 967 ms、process CPU 344 msだった。別processではそれぞれwall 881 ms / CPU 391 ms、wall 1,091 ms / CPU 406 ms。CPUとwallの差は確認したが、I/O待ちとは特定していない。

## cache回数とキー

| 処理 | 4 adapter後 | checkpoint 3回後 | 読み方 |
| --- | ---: | ---: | --- |
| `compile_structured_loop_plan` wrapper | 16 calls | 累計28 calls | 既存の再検証呼出しは維持 |
| `_compile_structured_loop_plan` pure compiler | 1 call | 累計1 call | plan cache miss 1、hit 15→27 |
| 静的jq helper wrapper | 682 calls | 累計1,189 calls | interpreter側340、structured loop側342がadapter中に呼出し |
| 実`jq.compile` | 117 calls | 累計117 calls | static jq cache miss 117、hit 565→1,072 |

cache上限/サイズはplan 16/1、static jq 1,024/117。2回目の3 checkpointではplan compilerの再実行と新たな`jq.compile`はなく、wrapper呼出しはcontent-keyed cache hitになった。keyに一致しない入力やmodule候補は既存compilerへ通る。

静的jq cache keyは、既存scope rewrite後の最終expressionと、`None`固定bindingの全variable namesをsorted tupleにしたもの。`import`、`include`、`module`という字句候補が式に含まれるとdirect compileし、成功もcacheしない。失敗例外もcacheしない。`evaluate_jq`、`evaluate_jq_single_result`等の実行時args付きcompileは変更せず、値を変えた評価で異なる結果を確認した。

plan keyは`sort_keys=False`相当のexact JSON serializationと、正確な`CompiledContract`型のdataclass全fieldを使う。cache missではJSONからdetached definitionを復元し、contract全fieldを再構成して既存pure compilerを通す。定義順序・型、契約内容、式が変われば別key。non-JSON input、contract subclass、D5外、module候補はuncached経路へ戻る。Planのcacheはコンパイル結果だけを保持し、manifestやstateの検証結果は保持しない。

module候補の走査は、definition中の`${...}`式文字列だけに限定した。最初の計測ではdefinition全体の文字列から`include`を探し、Agent用promptの通常文言をmodule候補と誤認してplan cacheをbypassしていたため修正した。現在は通常文言ではbypassせず、式内の候補ではbypassする回帰を確認した。

## 残るコスト

- `_verify_snapshot_files`とDefinition/schema validationは毎回実行される。最後のadapter計測では4回の`verify_reserved` median約730 ms/call、`_verify_snapshot_files` median約552 ms/call、`validate_workflow` median約236 ms/callだった。これらnested wall値は重なるため加算しない。
- `MutationStore.construct`は4 adapterで8回（2回/adapter）、median約115 ms/call、累計約960 ms。今回の対象外。
- static jq cacheはprocess-localで、process終了時に破棄される。module候補の字句判定はfalse positiveならbypassする。module search pathの変更や外部file依存式をcacheしない。
- jq C拡張内部のcompile内訳は分離していない。実行時評価、長いrecipe、real Agentの速度は測定していない。

## 回帰・DBOS

- cache tests: 同内容別objectのplan hit、不変plan、definition order/type/expression差、contract全field差、variable-name集合差、scope rewrite結果差、非JSON/subclass fallback、module候補bypass、失敗非cache、LRU上限/eviction、実行時args分離を確認。
- `tests/test_workflow_official_schema_cache.py`を含むfocused regression commandは`285 passed, 2 skipped`。skipはWindows symlink privilege不足。P2-A manifest/binding testsを含む。
- 通常I5計測: adapter 4回成功、checkpointはdict 7 fields、fake dispatch 0。
- `--dbos`: status `succeeded`、result `[4, 8]`、56 steps、7 frames、4 mutations、fake dispatch 0。追跡SQLite connection 666件は全件close済み。
- full pytest、長時間I5統合、real Agent、運用state/Bridge/workerは未実施。

## 検証コマンド

- `uv run --no-sync pytest -q tests/test_workflow_static_compilation_cache.py tests/test_workflow_official_schema_cache.py tests/test_workflow_d2_i1_prompt.py tests/test_workflow_d3_i2_agent_review.py tests/test_workflow_d5_i1_structured_loops.py tests/test_workflow_d5_i3a_scoped_variables.py tests/test_workflow_d5_i4a_agent_integration.py tests/test_workflow_d5_i3b_durable_loop_execution.py tests/test_workflow_d1_i5a_manifest.py tests/test_workflow_d1_i3c_binding.py` — `285 passed, 2 skipped`。
- 変更Python 5 filesのRuff check / format check — pass。
- `uv run --no-sync mypy src` — pass、168 source files。
- `uv run --no-sync python -m compileall -q src tests scripts` — pass。
- `git diff --check` — pass。

## 参照

- P0 baseline: [issue232-P0P1-checkpoint-profile.md](issue232-P0P1-checkpoint-profile.md)
- P2-A comparison: [issue232-P2A-definition-reuse.md](issue232-P2A-definition-reuse.md)
- [D5-I5 recipe evidence](D5-I5-recipe-evidence.md)
- [D5-I6 operational acceptance evidence](D5-I6-operational-acceptance-evidence.md)
