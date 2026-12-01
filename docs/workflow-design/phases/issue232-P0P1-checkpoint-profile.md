# Issue #232 P0/P1 — D5 Checkpoint性能のベースラインと診断

## 結論

D5-I5保存recipeを一時stateへ予約し、adapterを4回再構築したところ、1回あたりのwall timeは約3.1秒で、1回目とwarm反復に明確な短縮はなかった。主な時間はSQLiteの実クエリではなく、同一adapter再構築中に繰り返されるdefinition取得・binding検証・workflow/loop再検証とjq式compileに使われていた。

代表checkpoint `scoped_projection` のbodyも3回とも約2.9–3.3秒を要した。実DBOSを使った既存の最小pure D5 fixtureは成功し、56 steps、7 frames、4 mutationsを記録した。D5-I5のAgent dispatchは実行していない。計測範囲に製品コード変更はない。

Issue #232の既存運用記録では `ows7c1_` 92件のwall中央値19.697秒、合計1762.473秒が記録されている。これは運用計測値であり、今回のisolated fixtureとは同一条件ではない。CPU内訳・待機原因はその記録だけからは判定できない。

## 範囲と再現

- 対象base: `11a841e7eabd0a94c0681615d6b6c4178286b8a8` (`origin/dev`、D5 closeout #233 merge)
- 環境: Windows native、既存uv環境、Python 3.14.10
- 診断script: `scripts/diagnose_d5_checkpoint_profile.py`
- I5 fixture: 保存済みD5-I5 recipe、contract、inputを読み、一時ディレクトリにrequest/definition/run snapshotとvariable storeを作成。運用stateは読み書きしない。
- 各コマンドは新しいPython processで実行。schemaのcoldはvalidator cacheをclearした最初の呼出しを指し、OSのfile cacheはflushしていない。
- 実測は `perf_counter_ns`、`process_time_ns`、`thread_time_ns`。cProfileは別実行で `thread_time_ns` を使用する。

再現コマンド:

```powershell
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --cprofile
uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --dbos
```

1つ目はschema cache、4回のadapter再構築、read-onlyの代表checkpointを測る。2つ目は同じ非profile測定に加えてadapter/bodyを別々にcProfileする。3つ目は既存の小さなpure D5 fixtureを一時DBOS SQLiteで実行する。DBOS終了直後にWindowsが一時 `requests.sqlite` のhandleを保持する場合があるため、scriptはそのcleanup errorで測定結果を失わないようにしている。一時ディレクトリはこの作業で削除済み。

## 非profile測定

### Schema cache

| fresh process | cold wall | warm wall（3回） | cold後のcache状態 |
| --- | ---: | ---: | --- |
| 通常実行 | 16.249 s | 0.649 / 0.641 / 0.654 s（median 0.649 s） | cold miss 1、warmでhitが1→3、missは1のまま |
| cProfile併用実行の非profile部分 | 23.081 s | 0.790 / 1.146 / 0.834 s（median 0.834 s） | 同じくcold miss 1、warmでhitが増加 |

cache warmでofficial schema経路は約25–28倍速くなった。ただしこれはprocess内schema validator cacheの効果で、OS cache cold/warmの比較ではない。schema warm後もadapter全体は約3秒であり、schema cacheだけでは残りを説明しない。

### I5 adapterと代表checkpoint

| 測定 | wall | CPU | 結果 |
| --- | ---: | ---: | --- |
| `_verified_d5_adapter` 4回（通常実行） | 3.064 s、warm 3.082 / 3.127 / 3.076 s（warm median 3.082 s） | 約1.1–1.3 s/process | 4回とも再構築成功 |
| `_verified_d5_adapter`（cProfile併用processの非profile部分） | 3.47 / 3.29 / 3.68 / 3.70 s | 同傾向 | 独立process間に変動あり |
| `_d5_checkpoint_body`, `scoped_projection` 3回（通常実行） | 2.888 / 3.113 / 3.265 s（median 3.113 s） | 約1.1–1.3 s/process | 結果はdict、7 fields、fake dispatch 0 |
| 同checkpoint（cProfile併用processの非profile部分） | 4.25 / 3.31 / 3.21 s（median 3.31 s） | 同傾向 | 独立process間に変動あり |

wallとCPUの差は約1.8秒/呼出しに達するが、これをI/O待ちと断定する計測ではない。SQLite計測値は小さく、scheduler、Python runtime、その他の待ちを今回の内訳だけでは分離できない。cold firstとwarm反復のadapter値にも大差はなく、同一processの反復で主要コストは解消しなかった。

## Adapter内の時間と呼出し回数

以下は4回のadapter再構築中に集計したwall時間。関数はnestedであり、inclusive時間が重なるため行を合算して総時間を作らない。

| 処理 | 呼出し数 | 実測 | 重複・解釈 |
| --- | ---: | ---: | --- |
| `StrictWorkflowDefinitionStore.get` | 12（3/adapter） | median 約846 ms/call | definition取得と再検証が再構築ごとに複数回 |
| `BindingVerifier.verify_normalized_input` | 4（1/adapter） | 約1.7 s/call | binding/inputの検証経路。nested計測と重なる |
| `_verify_snapshot_files` | 4（1/adapter） | 約1.0 s/call | manifest/workflow/input bytesの再読込・parse/hashを含む |
| `jq.compile` | 2,220（555/adapter） | 累計約5.82 s、median 約2.3 ms/call、最大約10.6 ms | 多数の式を反復compile |
| `compile_structured_loop_plan` | 32（8/adapter） | median 約15 ms/call | definition検証を含めたplan再構築が重なる |

呼出し経路では、各adapter再構築で `from_manifest_claim` → `_from_reserved_manifest_bytes` → `verify_strict_reserved_readonly` / `StrictWorkflowSnapshotVerifier.verify_reserved` が1回ずつ実行された。予約manifest経路とadapter初期化のplan compileに加え、definition取得・workflow検証の再通過があり、`compile_structured_loop_plan` は計8回/adapterだった。`_verified_d5_adapter` は各checkpoint bodyの入口でadapterを作り直すため、代表checkpointにもこの検証コストが含まれる。

その他の内訳:

- `yaml.safe_load`: 12 calls、median 約56 ms/call。
- `json.loads`: 4,264 calls、累計約491 ms。`json.dumps`: 4,744 calls、累計約57 ms。
- SHA-256: 132 calls、累計約5.6 ms。
- Mutation Store construct: 8 calls、median 約110 ms/call。mutation ledger inspect: 4 calls、median 約8.1 ms。Agent ledger inspect: 4 calls、median 約6.5 ms。
- SQLite: connect 48 calls/累計約15 ms、SELECT 324/約14 ms、PRAGMA 1,008/約95.5 ms、fetchall 940/約12 ms、BEGIN 24/約0.13 ms。計測したSQLite接続・query・transactionは上位時間を占めなかった。
- input normalizationは4 calls/累計約2.95 ms。hash計算やJSON serializationもadapterの支配要因ではなかった。

### cProfile（別実行）

cProfileのwallはadapter約14.4秒、checkpoint約14.6秒で、対応する非profile実測のおよそ4.0–4.4倍だった。したがって以下は候補の順位付けに使い、baseline wallとして扱わない。`self`はexclusive、`cumulative`は子関数を含むinclusiveで、両者を加算しない。

adapter profileのtop self CPUはJSON dict encode約312.5 ms、`interpreter._compile_jq`約250 ms、`contracts._serialize_json`約187.5 ms、`jsonschema.validators.descend`約171.9 ms、`urllib.parse.urljoin`約140.6 msだった。Windows上のthread CPU clockは約15.6 ms単位の粒度が見られたので、絶対値は近似値として扱う。jq C extension内の評価処理は関数単位に分離していない。`jq.compile` wrapperのwallは集計したが、`.input_value(...).all()`の内部はaction全体の時間に含まれる。

## 実DBOS最小pure D5 fixture

既存I3B fixtureを一時stateに作成し、local DBOS SQLite経由で一度実行した。最終statusは `succeeded`、result valuesは `[4, 8]`、frame count 7、mutation count 4、DBOS step count 56、fake dispatch count 0。D5-I5保存recipeの実行やAgent呼出しではない。

| action | count | body wall median | step helper inclusive median |
| --- | ---: | ---: | ---: |
| `condition` | 3 | 368.3 ms | 392.0 ms |
| `frame_close` | 6 | 467.5 ms | 892.1 ms |
| `frame_enter` | 6 | 543.6 ms | 965.6 ms |
| `frame_timestamp` | 12 | 383.2 ms | 392.4 ms |
| `iteration_end` | 4 | 405.8 ms | 415.4 ms |
| `iteration_start` | 4 | 401.3 ms | 409.2 ms |
| `loop_entry` | 2 | 433.0 ms | 441.7 ms |
| `loop_exit` | 2 | 399.2 ms | 407.2 ms |
| `mutation_apply` | 3 | 518.3 ms | 526.8 ms |
| `mutation_prepare` | 3 | 505.7 ms | 513.3 ms |
| `scoped_projection` | 6 | 483.3 ms | 491.7 ms |
| `task_action` | 5 | 449.4 ms | 457.6 ms |

wrapper-inclusive値はDBOS step wrapper・serialization・hashを含む。`frame_enter`/`frame_close`はnested `frame_timestamp`も含むためaction行同士は重なる。outer step間gapは43件、median 1.158 ms、p90 100.403 ms、max 197.693 ms。gapの発生源は特定しておらず、Agent待ちやI/Oと解釈しない。

## 診断と次工程候補

### 実測で確認したこと

1. cold official schema validationは16.2–23.1秒、同process warm medianは0.65–0.83秒。cache効果は大きいが、schema warm後にもadapter再構築が約3.1秒残る。
2. adapter構築はdefinition取得3回/adapter、binding verifier 1回/adapter、snapshot files再検証1回/adapter、plan compile 8回/adapter、jq compile 555回/adapterを伴った。
3. SQLite、hash、基本JSON serializationは測定した内訳では支配的でない。wall/CPU差の原因は未特定。
4. 最小pure D5 fixtureでも多くのcheckpoint action bodyとstep helperが各数百msを要した。frame enter/closeのwrapper-inclusive medianはnested timestampを含め約0.9–1.0秒だった。

### ChatGPTが設計時に最初に評価する候補

同一のadapter検証境界内で、すでに取得・検証済みのdefinition、normalized input、compiled contract/loop planを後段が再取得・再compileしている回数を減らせるかを第一候補とする。定量根拠は `DefinitionStore.get` 3回、`compile_structured_loop_plan` 8回、`jq.compile` 555回/adapterである。今回の作業ではcacheや検証境界を変更していない。

次設計でも毎回のrequest/reservation state、manifestと入力bytes/hash、pinned identity、allowed roots、mutation/frame ledger、存在するAgent ledgerなどの動的・整合性検証がどの境界で必要かを保持する必要がある。上記の重複のうち、どれが安全に同一検証結果を共有できるかは設計課題であり、本計測だけで除去可能と断定しない。

## 未計測・制約

- D5-I5長時間統合recipe、full suite、運用state、実Agent provider、実機再受入は未実施。長時間I5 testは作業指示どおり起動していない。
- small fake-Agent runは未実施。今回のI5 recipe計測はAgentをdispatchしない。
- ledger件数を増やす比較をしていない。今回のI5用Agent ledgerと純粋D5 fixtureの小さなframe/mutation件数だけではledger成長の傾きを判断できない。
- jq C extension内のcompile/evaluation各処理時間を分離していない。wall/CPU差のうち未説明分も原因確定していない。
- cProfileは明確なoverheadがある。SQLite計測wrapも小さな呼出しoverheadを追加するため、baseline判断はwrapperなしの外側timer値を使う。

## 検証と変更範囲

- `uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py` — 完了、I5 adapterと代表read-only checkpointの測定成功。
- `uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --cprofile` — 完了、別実行profile成功。
- `uv run --no-sync python scripts/diagnose_d5_checkpoint_profile.py --dbos` — 完了、最小pure D5 fixture成功。
- `uv run --no-sync ruff check scripts/diagnose_d5_checkpoint_profile.py` — pass。
- `uv run --no-sync ruff format --check scripts/diagnose_d5_checkpoint_profile.py` — pass。
- `uv run --no-sync python -m compileall -q scripts/diagnose_d5_checkpoint_profile.py` — pass。
- pytest、mypy、full suiteは未実施。

製品挙動・永続形式・step名は変更していない。今回の変更は診断scriptと本資料だけ。

## 参照

- [Issue #232](https://github.com/weito-crowry/CodexBridge/issues/232) と comment 7312449182
- [D5-I5 recipe evidence](D5-I5-recipe-evidence.md)
- [D5-I6 operational acceptance evidence](D5-I6-operational-acceptance-evidence.md)
- Base SHA: `11a841e7eabd0a94c0681615d6b6c4178286b8a8`
