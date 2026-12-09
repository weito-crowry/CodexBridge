# D8-I2-C3: node observation journal reader

- **状態:** 承認済みC3 scopeを実装し、focused verification済み。D8 formal designは **DRAFT** のまま。
- **基点:** C2受入済みcommit `9c987fabb370e1df1173bf304885363392bafec6`。
- **範囲:** schema 1/2の`d6-node-observations.sqlite`をread-onlyで検証・投影し、I2-A/B1のprivate `D6ExecutionEvidenceV1`へ接続。
- **このsliceの範囲外:** I2-D public tasks/events、HTTP/MCP、pagination、GUI、I2-B2 checkpoint拡張、writer/event semantics、DBOS/worker変更、実運用run、migration。I2-D接続結果は[D8-I2-D記録](D8-I2D-execution-projection-api.md)を参照。

## 1. read-only reader

[`d6_node_observation_reader.py`](../../../src/codex_bridge/workflows/d6_node_observation_reader.py)はverified pinned snapshotのrun directoryからsidecarを読み、C1 schema 1はC1時点の固定DDL、C2 schema 2は現行writer DDLを照合する。schema version、table/column/index/trigger、journal mode、root binding（run/workflow/request/graph digest）、event count、foreign keys、`quick_check`、event ID順、既存60,000 event / 24 MiB上限を確認する。v1の欠落列は`None`として扱い、v2専用eventを推測しない。

read connectionは`mode=ro`、`query_only=ON`、250 ms busy timeoutで開き、1 read transaction内でschema・binding・attempt・eventを取得する。`immutable=1`は使わず、SQLiteのhot journalを修復させない。main databaseと`-journal`/`-wal`/`-shm`のregular-file/reparse・sizeを確認する。readerはDB、PRAGMA、sidecarを作成・変更・修復せず、migration/backfillもしない。writerはschema 1を引き続きunsupportedとして扱い、C3は既存schema 1 journalを変更しない。

verified snapshotと同じ最終tree observationのchild bindingからroot/child scopeを作る。attemptのUUID、execution/workflow/definition/revision/binding digest、child invocation hash、作成時刻と開始markerを照合する。task eventはpinned task map上のpointer/operation、vector、ordinal、C2 event field allowlist、loop mode/depth、target scopeおよびattempt-local lifecycle順を検証する。event sequenceはsidecarのevent ID append orderに沿う必要がある。UUIDやrowの不一致は値を返さずreason/countにする。

## 2. evidenceとcoverage

readerの値はfrozen slots private structureで、attempt/event identity、観測時刻、kind、task/loop/branch/control/failureの許可済みenum値だけを持つ。raw SQL row/JSON、prompt、入力・出力、式、例外本文、secret、内部pathは保持しない。attempt状態は`observed_returned`、`observed_raised`、`open`で、attempt end markerはDBOS terminalやbusiness resultを証明しない。iteration vectorとpointerは記録済み値を維持し、child内vectorへ親vectorを連結しない。

| coverage / reason | 扱い |
| --- | --- |
| `partial` + `journal_missing` | sidecarなし。作成せず空evidenceを返す |
| `partial` + `schema1_loop_coverage_missing` | schema 1のattempt/task eventを保持し、schema 2のloop/control記録は不在として表す |
| `partial` + `unverified_scope` | tree取得後のrace等でまだ検証済みでないscopeのattemptを除外し、他scopeを保持 |
| `partial` + `invalid_attempt` / `orphan_event` | 不正attemptまたは孤立eventだけを除外し、他の検証済みattemptを保持 |
| `partial` + `marker_missing` | end markerまたはtask/iteration終端がない観測をopen/partialとして保持 |
| `unavailable` | unsupported schema、unsafe/busy/oversized/corrupt、schema/root binding不整合、verified scope構築不能。journal evidenceのみ空にする |

coverageはこのsliceでは常に`partial`または`unavailable`で、`complete`を返さない。`latest_event_id`は採用eventだけでなくDB内で観測した最大event IDを示し、採用/除外件数を別に持つ。prestartの`include_execution_evidence=True`は`journal_missing`をin-memoryで返し、journal read/createは行わない。default opt-outでは追加reader呼び出しがない。最終validated treeからreaderを一度呼び、reader失敗はjournal fieldだけをunavailableにする。tree status/result、flat Agent record、checkpoint projectionは変更しない。

## 3. focused verification

Windows native `scripts/test_windows.ps1`の一意な短いbasetempで実行した。全pytest、production run、Bridge再起動、migration、config/venv変更は行っていない。

| 検証 | 結果 |
| --- | --- |
| writer、reader、D6 I4 projection、legacy NodeEventWriter focused suite | **53 passed, 1 skipped, exit 0**。このcombined run後に行ったreader hardeningは次行のfinal suiteで再検証。skipはsymlink作成が環境の`OSError`で利用できない既存case |
| reader schema1/2・missing・unsupported・corrupt・root binding・row tamper・scope race・orphan・oversize/unsafe/busy・default offとnative recovery fixture | **16 passed, exit 0**。うちreader 15 cases、D5 structured loop/child receipt recovery 1 case |
| native fixtureのreader read-only確認 | schema 2の6 attempts / 121 events、root+childの5 execution scopeを6/6 attempts・121/121 events採用。recovery前のopen root attemptとrecovery後のreturned root attemptを分離。read前後のmain database hashとrelated sidecar集合・bytesは不変 |
| child binding tamper | 変更したchild attemptだけを除外。authoritative tree status/resultは`succeeded` / `{"accepted": true, "seen": 2}`のまま |
| Ruff check/format check、対象mypy（3 source files）、compileall（変更Python 5 files）、`git diff --check` | すべてpass |

v1 fixtureではattempt start/task start/task complete/attempt returnの4 eventを採用し、ファイルbytesを維持した。実fixtureのevent内訳は`attempt_started` 6、`attempt_returned` 5、`branch_selected` 6、`iteration_started` 7、`iteration_completed` 3、`iteration_controlled` 3、`loop_terminated` 3、`task_started` 45、`task_completed` 40、`task_controlled` 3である。schema 0/unknown version、破損、root binding mismatch、unknown/malformed event、sequence逆転、orphan、未検証scope、oversize、unsafe sidecar、busy接続を検証した。schema 2実fixtureのreader単体時間は独立計測しておらず、性能値は主張しない。

## 4. 後続sliceと制約

- **I2-D:** [I2-D実装・受入記録](D8-I2D-execution-projection-api.md)でprivate evidenceを既存tasks/events HTTP/MCP schema 2へallowlist projectionした。unknown child scopeではjournal readerが`retry_from_event_id`を保持し、wire cursorが未検証eventを飛び越さない。C3自体のtyped private structuresはそのままJSON serializeしない。
- **I2-B2:** 実fixtureのpure/Git observe候補は`py_pickle`だったため保留中。C/D後にGit mutation prepare/applyおよびvariable/D5 checkpoint証跡の必要性を再評価し、opaque pickleは読み取らない。
- C1 journalはbest-effort sidecarで、killやwriter停止でmarkerが欠落し得る。C3はそれをDBOS terminalやnode successへ補完しない。schema 1ではloop/control evidenceがない。
- **#245はopen**。I2-Dはtasks/events schema 2への限定的な証跡公開を実装したが、I3/I5 GUI、I6他MCP tool、I7の統合/限定実機受入は残る。#221/#242/#243、D7既存証跡、I1-AのSQLite/WAL差記録は変更しない。

## 5. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [D8-I2-C1 node observation journal](D8-I2C1-node-observation-journal.md)
- [D8-I2-C2 loop/control observation](D8-I2C2-loop-control-observation.md)
- [D8-I2-D execution projection API](D8-I2D-execution-projection-api.md)
- [D8-I2-A verified child/Agent evidence](D8-I2A-child-agent-evidence.md)
- [D8-I2-B1 checkpoint evidence](D8-I2B1-checkpoint-evidence.md)
- [D6 native root/child tests](../../../tests/test_workflow_d6_i3a_native_child_execution.py)
- [Legacy node event tests](../../../tests/test_workflow_node_events.py)
- [GitHub Issue #245](https://github.com/weito-crowry/CodexBridge/issues/245)
