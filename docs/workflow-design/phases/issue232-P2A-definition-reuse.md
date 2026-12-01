# Issue #232 P2-A — reserved snapshot内のDefinition再検証削減

## 結果

`StrictWorkflowSnapshotVerifier.verify_reserved` の1回の検証境界では、pinned strict Definitionの完全検証を3回から1回へ減らした。初回に検証したrevision/contractと全raw row値・型を内部のchecked objectに保持し、後段では同じ検証呼出しの範囲内でDBをfresh readしてそのidentityを照合する。別の`verify_reserved`呼出しでは再び完全検証する。

通常のDefinition取得、公開`verify_normalized_input`、prepare経路、他run、別checkpointの意味は変えていない。request binding/state、manifestとsnapshot bytes/hash、pinned revision、schema、allowed roots、variable/mutation/frame/agent ledger等の既存照合は維持した。step名・数・順序、DB schema、wire、default flag、error codeに変更はない。Plan/jq/adapter cache、ledger最適化、checkpoint粒度変更は行っていない。

## 対象と再現

- 作業branch: `codex/issue232-checkpoint-profiling`
- 変更前base SHA: `bab30805f24476ffad276038c44172147132ebf2`
- `origin/dev`基準: `11a841e7eabd0a94c0681615d6b6c4178286b8a8`
- 環境: Windows native、既存uv環境、Python 3.14.10
- I5計測fixture: 保存済みD5-I5 recipeを隔離temporary stateへ予約し、同一入力でadapterを4回構築、`scoped_projection` checkpointを3回実行。運用stateは使用しない。
- DBOS fixture: 既存の最小pure D5 loop fixtureを隔離temporary stateで1回実行。Agent providerは使わない。
- コマンド:

```powershell
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --dbos
```

timerは`perf_counter_ns`、`process_time_ns`、`thread_time_ns`。関数別計測は診断harnessのwrapで、cProfileは使っていない。nested wall/CPU計測は親子で重なるので合算しない。warm adapterは予約後の同一process内2〜4回目、`adapter_cold_first`も予約後最初のrebuildであり、OS file cache coldを意味しない。

## P0との比較

P0で記録したwarm adapter中央値3.082秒、`scoped_projection`中央値3.113秒を、同じrecipe/harnessによる今回の通常実行と比較した。今回、別processで2回計測したwarm中央値は次の範囲だった。

| 測定 | P0中央値 | P2-Aのprocess内中央値 | P0比 |
| --- | ---: | ---: | ---: |
| adapter再構築（warm、3回/process） | 3.082 s | 1.555 s / 1.813 s | 49.5% / 41.2%短縮 |
| `scoped_projection` checkpoint（3回/process） | 3.113 s | 1.468 s / 1.570 s | 52.8% / 49.6%短縮 |

各process内のばらつきはadapterで約1.40–2.58秒、checkpointで約1.29–2.12秒。複数processの中央値でも暫定目安の30%を超えて短縮した。1回の詳細実行ではadapter warm中央値のprocess CPUは656 ms、wallは1,555 ms、checkpointは625 ms対1,570 msだった。CPUとwallの差は測定したが、その差をI/O待ちとは断定できない。

### 完全検証とfresh read

最後の詳細通常実行で、adapter 4回に対する呼出しは次のとおり。

| 処理 | 回数 | wallの観測値 | 意味 |
| --- | ---: | ---: | --- |
| `StrictWorkflowDefinitionStore._revision_from_row`（完全検証） | 4（1/adapter） | median 996 ms/call | P0の3回/adapterから1回/adapter |
| `WorkflowDefinitionRepository._revision_from_row` | 4 | median 847 ms/call | 上の完全検証に含まれるnested処理 |
| `definitions.validate_workflow` | 4 | median 782 ms/call | workflow/contract/loop validationを含むnested処理 |
| `StrictWorkflowSnapshotVerifier.verify_reserved` | 4 | median 1,291 ms/call | 1回のreserved snapshot検証全体 |
| `_verify_snapshot_files` | 4 | median 1,112 ms/call | snapshot読込と初回Definition完全検証を含む |
| `jq.compile` | 772（193/adapter） | median 2.55 ms/call、累計2.274 s | P0の555回/adapterから減少したが残存 |
| `compile_structured_loop_plan` | 16（4/adapter） | median 16.7 ms/call、累計300 ms | P0の8回/adapterから半減 |
| `MutationStore.construct` | 8（2/adapter） | median 119 ms/call、累計983 ms | 現在残る構築コストの一つ |

validation関数、`jq.compile`、snapshot検証の時間は親子で重なるため、上表のwall値や累計は足し合わせない。定量的な主因は、P0でDefinitionStore.getが3回/adapterとなり、各経路がcontract compile・workflow validation・jq compileを繰り返していた点である。P2-Aでは初回の完全検証結果を同一reserved verification内で使い、2回の後段再検証だけをraw identityのfresh readに置き換えた。

raw identityはrevision rowの7値とcontract rowの6値を値・実行時型付きで比較する。最後の詳細実行ではexact revision/contract row取得が12回（3回/adapter、累計4.6 ms）、そのうち後段のraw identity照合が8回（2回/adapter、累計46.7 ms）だった。definition親行の存在・`latest_revision >= pinned revision`・schema照合も各DB readで維持した。正常なlatest revisionの前進は許容し、照合したpinned revisionを使う。

## schema cacheと残るコスト

別の同一process validation測定ではschema cacheがcold時`misses=1`、warm時`hits=1,2,3`だった。cold `validate_workflow` wallは23.406秒、warmは0.713–0.834秒（中央値0.828秒）。これはofficial schema関数単体の時間ではなく、schema cache効果を含む`validate_workflow`全体である。OS cacheはflushしていない。warm時にも1回のDefinition validationと他の動的照合は実行している。

SQLiteのexact-row fresh readは小さく、後段の完全再検証を取り除いても新たな支配要因にはならなかった。現在の計測で残る候補は、adapterごとの`jq.compile` 193回とloop plan compile 4回、`MutationStore.construct` 2回である。次の最適化設計では、まず既存validation/plan経路のcompile重複がどの同一境界内で再利用可能かを確認する候補がある。これらの回数だけを根拠にcacheや動的チェックの削除を確定せず、境界ごとに判断する。

## 回帰・実行結果

- reserved verificationの完全検証が1回、fresh raw identity readが2回/呼出しであることを確認。
- source、hash、canonical digest、job limit、revision/contract timestamp、contract本文/hash/binding digest、contract row欠落を検証後に変えた場合に拒否。hash未変更の本文改変も含む。
- 次回verificationでschema欠落/変更を検出。request binding変更を拒否し、request stateの正常な進行とpinned旧revisionに対するlatest revisionの前進を許容。
- 既存の公開BindingVerifier、strict/legacy definition経路を含むfocused suitesは後述のとおり実行。
- I5保存recipeのadapter再構築4回が成功。代表checkpointは`dict`（7 fields）、fake dispatch 0。
- DBOS status `succeeded`、result `[4, 8]`、56 steps、7 frames、4 mutations、fake dispatch 0。
- 実Agent dispatch、長時間D5-I5統合、full pytest、運用state、実機受入は実施していない。

## 検証コマンド

- `uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py` — 完了。通常計測を複数processで実施し、I5 adapterと`scoped_projection`の全反復成功。
- `uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --dbos` — 完了。最小pure D5 fixtureのstatusは`succeeded`。
- `uv run --no-sync pytest -q tests/test_workflow_d1_i5a_manifest.py tests/test_workflow_d1_i3c_binding.py tests/test_workflow_definitions.py tests/test_workflow_d5_i3b_durable_loop_execution.py tests/test_workflow_d5_i4b_production_admission.py` — `166 passed, 4 skipped`。skipはWindows symlink privilege不足によるもの。
- `uv run --no-sync ruff check scripts/diagnose_d5_checkpoint_profile.py src/codex_bridge/workflows/strict_binding.py src/codex_bridge/workflows/strict_definitions.py src/codex_bridge/workflows/strict_manifest.py tests/test_workflow_d1_i5a_manifest.py` — pass。
- 同5ファイルに`uv run --no-sync ruff format --check` — pass、5 files already formatted。
- `uv run --no-sync mypy src` — pass、167 source files。
- `uv run --no-sync python -m compileall -q src tests scripts` — pass。
- `git diff --check` — pass。
- full pytest、長時間I5統合、実Agentは未実施。

## 制約

- harnessの関数wrapが小さな計測overheadを加える。通常計測と同一harnessのP0値で比較し、cProfile値とは比較しない。
- `jq.compile` wrapperはC拡張を含むAPI呼出し全体を計測するが、拡張内部のcompile/evaluation内訳は分離しない。
- ledger件数を増やす比較、実Agent/fake-Agent recipe dispatch、長時間I5/full suiteは対象外。wall/CPU差や未計測部の原因は未確定。

## 参照

- P0 baseline: [issue232-P0P1-checkpoint-profile.md](issue232-P0P1-checkpoint-profile.md)
- [D5-I5 recipe evidence](D5-I5-recipe-evidence.md)
- [D5-I6 operational acceptance evidence](D5-I6-operational-acceptance-evidence.md)
