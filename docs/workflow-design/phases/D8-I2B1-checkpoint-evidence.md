# D8-I2-B1: pure action / Git observe checkpoint evidence

- **状態:** 承認済みB1 scopeを実装。focused verification済み。D8 formal designは **DRAFT** のまま。
- **基点:** I2-A受入commit `b7e12c74022affb76d50ef6cffcc9220ca0d9069`。
- **対象:** 既存DBOS `operation_outputs`から、厳密検証できるportable pure action / Git `observe` checkpointをprivate value-only evidenceへ射影する。
- **範囲外:** I2-B2（Git mutation prepare/apply、variable/D5 checkpoint。I2-B1実fixtureのpure/Git observe候補10件が全て`py_pickle`で本文取得0件のため、C/D後に必要性を再評価）、I2-C1以外のC scope（C1 journalは別sliceで実装済み）、I2-D public API/MCP/pagination、DBOS serializer/runtime/writer変更、DB/schema、GUI、live/production run、Issue close。

## 1. 実装

新private module [`d6_checkpoint_evidence.py`](../../../src/codex_bridge/workflows/d6_checkpoint_evidence.py)がI2-Aの [`D6ExecutionEvidenceV1`](../../../src/codex_bridge/workflows/d6_execution_evidence.py)へcheckpoint証跡を追加する。`project_d6_tree_status(..., include_execution_evidence=True)`がI2-Aで既に検証した最終tree readの`operation_rows`を渡し、追加DB scanは行わない。default `False`ではcheckpoint parserを呼ばず、既存service caller、tree status/result、flat Agent record、公開wireに変更はない。terminal rereadが起きた場合は最後に検証されたrowsだけを渡す。

証跡はfrozen/slotsのvalue-only型で、次のfieldだけを持つ。

- node identity: root run、root/child execution・workflow、pinned definition/revision、node pointer、既存iteration vector
- `source=dbos_checkpoint`、kind (`pure_action` / `git_observe`)、phase (`action` / `observe`)、`state=checkpoint_completed`
- workflow内順序の`function_id`、task operation名、Git `operation_ok`（checkpoint結果のstrict boolのみ。pure actionは`None`）

DBOS checkpointの`function_id`はworkflow scope内のoperation番号であり、全run共通のevent IDや時刻ではない。`checkpoint_completed`はcheckpoint outputの検証完了を表す。Workflow nodeの成功、skipped、running、実行時刻、node exportの完了は推定しない。Git `ok=false`もcheckpoint完了とbusiness failureを別軸で保持する。I2-Aのcoverageは引き続き`partial`である。

## 2. identityと検証

- Root execution identityはpinned root revisionとverified manifestから既存`_root_execution_identity`で作る。Child identityは最終検証済みchild bindingから既存`_child_checkpoint_identity`で作り、pinned revisionのsource/canonical/contract/binding digest、root request/graph、child invocation/binding hashを照合する。row workflow IDもscopeと一致しなければ採用しない。
- task pointerはpinned revisionから作ったtask mapのexact entryに限る。task name/operation/task spec digestを照合し、existing D5 loop planまたはordinary-for depthから既存vectorの長さと位置を確認する。vector値の正規化やparent/child間の連結はしない。
- Pure actionはversion/allowlist、canonical execution identity、source/spec hash、digest shape、canonical result JSON/hash、`d6-action-` function nameを照合する。input/variablesの元値がcheckpointにないdigestはshapeだけを検証する。
- Git observeはversion/allowlist、pinned source/contract/binding/graph/workspace digest、canonical arguments JSON/hash、node/vector/task spec、`d6-git-observe-` name、canonical result JSON/hashを照合する。既存pure `_verify_observation_result` validatorだけを使い、Git commandやworkspace再観測は行わない。recorded `allowed_roots`の値はこのtree projectionに渡されないため、そのdigestはsha256形式のみ確認し、authorityとの一致を主張しない。

既知prefix以外のDBOS operationは対象外。error/child row、malformed/unsupported row、scope/name/hash不整合はsummary countへ記録する。`portable_json`以外はopaqueとして数え、payloadを一切decodeしない。特にpickle/unpickleや任意型のdeserializeは行わない。行単位の上限はouter JSONで512 KiB（既存`MAX_OUTPUT_BYTES`の8倍）、pure/Git内側のresult JSONは既存64 KiB上限を使う。候補保持数は`min(4096, manifest.max_tasks × verified scope数)`とし、超過を`truncated_count`へ明示する。duplicate node identity/phaseまたはworkflow/function_id collisionでは衝突した証跡を採用しないが、別の有効証跡は残す。

Summaryは候補数、採用数、invalid、opaque、unsupported、duplicate、oversized、truncatedの個数だけを持つ。任意のJSON、result/input/arguments/variables、task spec、secret、exception本文、内部pathは証跡にもsummaryにも残さない。任意checkpoint解析が失敗してもchild/Agent evidenceと既存status/resultは維持し、checkpoint summaryだけをunavailableにする。既存tree projectionがneeds-reconciliationとした場合はI2-Aどおりexecution evidence自体を返さない。

## 3. 実fixtureのserializer結果

隔離D6 fixtureの`operation_outputs.serialization`を実行後にread-onlyで集計した。Workflow登録がPORTABLEであっても、現行DBOS step outputは次のとおりopaqueだった。

| fixture | operation outputs全体 | B1候補 | B1取得 |
| --- | --- | --- | --- |
| I4 pure root + repeated child（`root_items=["alpha"]`） | `py_pickle` 81、`NULL` 4 | `d6-action-*` 6（全て`py_pickle`） | 0、opaque 6 |
| D7 Git observe / D5 iteration + recovery | `py_pickle` 33、`NULL` 1 | `d6-action-*` 1と`d6-git-observe-*` 3（全て`py_pickle`） | 0、opaque 4 |

したがって、現行実fixtureからpure/Git checkpoint本文は取得していない。これはB1のreaderをpickle対応に広げたりserializer/runtimeを変更する理由にはしない。portable JSONの厳密decode・verification経路は合成rowで検証し、実fixtureのpy_pickle行はopaque countに留めた。取得可能な証跡がない実runを成功扱いにしていない。

## 4. focused verification

Windows nativeの`[scripts/test_windows.ps1](../../../scripts/test_windows.ps1)`を一意な短いbasetempで使った。

| 検証 | 結果 |
| --- | --- |
| D6 tree projection回帰6件、pure action portable decode・actual `py_pickle` opaque計上、root status/result不変、default off、tamper/duplicate/function ID collision/oversize/unsupported、別valid evidence保持、I2-A child evidence、fake Agent root/child、D7 Git observe recovery fixtureと合成portable Git result (`ok=false`) | **10 passed, exit 0**（`scripts/test_windows.ps1`、unique basetemp、159.15秒）。DBOS status/output rowsはprojection前後で不変 |
| Ruff check / format check | **pass**（変更Python 5 files） |
| 対象source mypy | **pass**（3 files） |
| 対象source/test compileall | **pass**（5 files） |
| `git diff --check`、文書link/scope | commit前に実施 |

全pytest、production smoke、real run、Bridge再起動、migration、設定/venv変更は行っていない。

## 5. 次sliceと制約

- **I2-C1:** [D6 native lifecycle observation journal](D8-I2C1-node-observation-journal.md)を別sliceで実装済み。root/child attemptと既存task lifecycleをappend-only sidecarに記録する。
- **I2-C2/C3:** structured loop/branch/control補完とjournal reader/internal evidence接続を後続scopeに残す。
- **I2-D:** private evidenceをpublic API/MCPへ接続し、pagination/cap/permission/wire互換を検討する。
- **I2-B2:** pure/Git observe実fixture候補本文は全て`py_pickle`で取得0件だった。pickle decode/serializer変更を避けるためC/D後にportable Git mutation/variable/D5 readerの必要性を再評価する。
- `py_pickle`の現行step outputからはcheckpoint valueを抽出できない。既存step serializerを変える設計判断はB1に含まれない。
- #245はnode/child実行証跡の後続scopeが残るためopen。#221/#242/#243、D7証跡、I1-Aで記録したSQLite/WAL hash差は変更・追跡していない。

## 6. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [D8-I2-A child/Agent evidence](D8-I2A-child-agent-evidence.md)
- [D8-I2-C1 node observation journal](D8-I2C1-node-observation-journal.md)
- [DBOS tree projection](../../../src/codex_bridge/workflows/d6_tree_projection.py)
- [D6 pure action checkpoint](../../../src/codex_bridge/workflows/d6_native_executor.py)
- [D6 Git observation checkpoint](../../../src/codex_bridge/workflows/d6_git_runtime.py)
- [I4 projection tests](../../../tests/test_workflow_d6_i4_projection.py)
- [D7 Git runtime tests](../../../tests/test_workflow_d7_i3b_git_runtime.py)
