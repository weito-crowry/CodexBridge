# Issue #232 P2-C — Contract・変数宣言の純粋計算再利用

## 実施内容

process-local bounded LRUを2つ追加した。

1. `compile_contract`は、従来のexact JSON型・UTF-8・depth 128・64 KiB制限を毎回確認したうえで、全内容を`canonical_json`でkey化する。cache missはdetached JSONを既存のschema・default・reference・宣言検証へ通す。validation error時は元入力の順序を使う従来経路を再実行し、dict順序でerror分類が変わらないようにした。成功した`CompiledContract`のみを最大32件保持する。
2. `resolve_variable_declarations`は、exact `CompiledContract`型と全dataclass field（すべてexact `str`）のtupleをkeyにして最大32件保持する。missは既存のcanonical/hash照合、compile、重複・scope・sensitivity検査をすべて実行し、成功したimmutable declaration tupleだけを保持する。subclassや型の異なるfieldはcacheを迂回し、従来経路へ渡す。

P2-Bのstatic jq / Loop Plan cacheは変更していない。request・snapshot・manifest・schema本文・allowed roots・ledger・store構築・frame・実行時variable valueの検証は毎回実行する。store objectやDB検証結果は共有しない。cacheはprocess-localで、上限・hit/missは診断harnessからのみ観測する。

## 環境・再現

- 作業branch: `codex/issue232-checkpoint-profiling`
- 変更前base: `c55ed2e873726c3a9ca13487fa74f5ff3d00e99c`（P2-B）
- `origin/dev`: `11a841e7eabd0a94c0681615d6b6c4178286b8a8`
- 環境: Windows native、既存uv環境、Python 3.14
- fixture: 保存済みD5-I5 recipeを隔離temporary stateに予約。通常計測は4 adapter rebuildと3 `scoped_projection` checkpoint。4 cacheをfixture準備後にclearしてcold missから開始。
- timer: `perf_counter_ns`、`process_time_ns`、`thread_time_ns`。関数内訳は診断harness wrapper。cProfileは使用していない。

```powershell
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --dbos
```

通常harnessはschema benchmarkをadapter計測前に行うため、adapterのcold-firstは4つの明示cacheをclearした後の最初の呼出しだが、official schema cacheはwarmである。OS cacheはflushしていない。cold schema測定は別scope。

## 性能結果

通常計測のadapter warm sampleは`0.330 / 0.393 / 0.476 s`、中央値`0.393 s`。cold-firstは`0.992 s`。checkpoint sampleは`0.313 / 0.339 / 0.376 s`、中央値`0.339 s`だった。

| 測定 | P0 | P2-B | P2-C |
| --- | ---: | ---: | ---: |
| warm adapter中央値 | 3.082 s | 0.881–0.935 s | 0.393 s |
| `scoped_projection` checkpoint中央値 | 3.113 s | 0.967–1.091 s | 0.339 s |

P2-B比でadapterは約55–58%、checkpointは約65–69%短縮した。P0比ではadapter約87%、checkpoint約89%短縮した。adapter warmのprocess CPU中央値は`109 ms`、checkpointは`109 ms`。壁時計とCPUの差から待機種別は特定していない。

別scopeのofficial schema benchmarkはcold 1回`18.630 s` wall / `5.469 s` process CPU、warm 3回の中央値`87 ms`だった。これはadapter/checkpoint計測時間に含めない。cold値はschema全体のvalidationを含む。

## cache・処理回数

| cache | 4 adapter後 | checkpoint 3回後 | miss時の実処理 |
| --- | --- | --- | --- |
| Contract（max 32） | size 2、miss 2、hit 7 | miss 2、hit 13 | `_compile_contract_from_canonical` 2回 |
| Variable declarations（max 32） | size 1、miss 1、hit 11 | miss 1、hit 20 | `_resolve_variable_declarations_uncached` 1回 |
| Loop Plan（max 16、P2-B） | miss 1、hit 15 | miss 1、hit 27 | pure compiler 1回 |
| static jq（max 1,024、P2-B） | miss 117、hit 565 | miss 117、hit 1,072 | `jq.compile` 117回 |

adapter中の公開wrapper呼出しは維持され、`compile_contract`はstrict definitions / structured loops各4回、declaration resolveはMutationStore経由8回とruntime経由4回だった。完全compile/resolutionの再実行は上表のmiss回数に限られた。checkpoint 3回ではcontract/declarationのmissは増えていない。

`MutationStore.construct`は従来どおり8回（2回/adapter）だったが、今回の通常計測では中央値`0.074 ms/call`、合計`10.681 ms`。P2-B記録の約`115 ms/call`から純粋なdeclaration/contract再計算が除かれた。store構築回数とfresh DB検査は変更していない。

`--dbos`は`succeeded`、結果`[4, 8]`、56 steps、7 frames、4 mutations、fake dispatch 0。計測instrumentationを含むend-to-endはwall `7.029 s` / process CPU `1.031 s`。cacheはcontract miss 2/hit 122、declaration miss 2/hit 873、Loop Plan miss 1/hit 180、static jq miss 23/hit 1,207。実contract compiler/declaration resolverは各2回。追跡したstate SQLite connection 666件は全件close済み。

## 残るコストと制約

- 通常adapterの`_verify_snapshot_files`は4回、wall中央値`358 ms/call`。同じ内側にdefinition/snapshot読み取りと`definitions.validate_workflow`（4回、中央値`98 ms`）が含まれる。`yaml.safe_load`は4回、中央値`61 ms`。これらのnested wall値は重なるため加算しない。
- 最初の通常計測は処理後の一時directory削除時にWindowsのSQLite file lockで終了コード1となったため、診断harnessが計測用connectionをcontext終了時にcloseするよう修正した。修正後の通常実行は終了コード0で、隔離temporary stateも削除された。DBOSではDBOS終了後に追跡connectionをcloseする既存経路を使う。
- contract cacheのmiss validationはdetached canonical JSONを使う。失敗時だけ元入力経路を再実行する。成功経路のみを再利用し、異常入力の失敗をcacheしない。
- jq C拡張内訳、長時間I5 integration、real Agent、運用Bridge/state/workerは対象外。process CPUとwallの差をI/O確定根拠にはしていない。

次の計測候補は、freshnessを保つ`_verify_snapshot_files`内の定義/schema本文parse・`validate_workflow`経路。P2-Cではこの境界をcacheしていない。

## 回帰・品質確認

- 新規cache regression: `11 passed`。同内容別object、canonical dict順序同値、schema/default/initial/JSON型の差、invalid非cache、byte上限、非JSON/cycle、LRU eviction、全field key、手製contract不一致拒否、subclass迂回、immutable/detached property、実行時値の毎回validationを確認。
- 関連suite一括: `522 passed, 4 skipped`。skipはWindows symlink privilege不足（variable schema 2、manifest 2）。P2-B static compile cache、D5 compiler/scope/durable/Agent、contract、mutation/runtime、manifest/bindingを含む。
- 通常harness: adapter 4回、checkpoint 3回成功。結果はdict 7 fields、fake dispatch 0。
- `--dbos`:上記の隔離fixtureが成功。
- full pytest、長時間I5 integration、real Agent、運用stateは未実施。

## 検証コマンド

関連pytest command:

```powershell
uv run --no-sync pytest -q tests/test_workflow_contract_declaration_cache.py tests/test_workflow_d1_i1_contract_core.py tests/test_workflow_d2_i2_contracts.py tests/test_workflow_d1_i3a_contract_storage.py tests/test_workflow_d1_i3c_binding.py tests/test_workflow_d1_i4a_variable_schema.py tests/test_workflow_d1_i4b_variable_logic.py tests/test_workflow_d1_i4c_mutations.py tests/test_workflow_d1_i5a_manifest.py tests/test_workflow_d1_i6c_saved_run_contract.py tests/test_workflow_d1_i7b_variable_runtime.py tests/test_workflow_static_compilation_cache.py tests/test_workflow_d5_i1_structured_loops.py tests/test_workflow_d5_i3a_scoped_variables.py tests/test_workflow_d5_i3b_durable_loop_execution.py tests/test_workflow_d5_i4a_agent_integration.py
```

- Ruff check / format check: 変更Python 4 files — pass。
- `uv run --no-sync mypy src` — pass、168 source files。
- `uv run --no-sync python -m compileall -q src tests scripts` — pass。
- `git diff --cached --check` — commit前にpass。

## 参照

- [P0/P1 baseline](issue232-P0P1-checkpoint-profile.md)
- [P2-A definition reuse](issue232-P2A-definition-reuse.md)
- [P2-B static compile reuse](issue232-P2B-static-compile-reuse.md)
- [D5-I5 recipe evidence](D5-I5-recipe-evidence.md)
- [D5-I6 operational acceptance evidence](D5-I6-operational-acceptance-evidence.md)
