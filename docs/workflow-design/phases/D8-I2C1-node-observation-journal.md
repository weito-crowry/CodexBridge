# D8-I2-C1: D6 native node observation journal

- **状態:** 承認済みC1 scopeを実装し、focused verification済み。D8 formal designは **DRAFT** のまま。
- **基点:** I2-B1受入commit `31ca33c55ac8c301dab0ea55b2dce961d4945061`。
- **対象:** 今後のD6 v3 root/child workflow bodyがInterpreterへ入場する各attemptと、既存Interpreter observerが発行するtask lifecycleを、別sidecarへappend-onlyで記録する。
- **範囲外:** I2-C2（structured-loop/branch/control/failure coverage補完。後続sliceで実装済み）、I2-C3（journal readerとprivate evidence接続）、I2-D（public API/MCP/pagination）、I2-B2（Git mutation/variable/D5 checkpoint）、新規DBOS step、DBOS serializer/runtime/writer、既存run backfill、GUI、live/production run、Issue close。

## 1. 記録モデル

[`d6_node_observation.py`](../../../src/codex_bridge/workflows/d6_node_observation.py)がroot run directory内の`d6-node-observations.sqlite`をbest-effortで管理する。既存DB、manifest、schema migrationは変更しない。journalにはschema version 1、root singleton binding（root run/workflow、request digest、graph hash）、append-only `attempts`、append-only `events`を置く。rootとchildは同じroot journalを使い、attempt行には実行ID、workflow ID、pinned definition/revision/binding digest、child invocation hash（childのみ）、作成時刻を保存する。root execution IDはrun ID、child execution IDは既存child bindingの値を使う。

各attemptは新しいUUIDで識別し、attempt-local sequenceを1から増やす。eventは`attempt_started`、`attempt_returned`、`attempt_raised`と、実際にInterpreter observerが出した`task_started`、`task_completed`、`task_failed`に限定する。task eventにはstatic node pointer、既存iteration vector、Interpreter全体で単調増加するtask occurrence ordinal、operation、存在するfailure phaseを保持する。同一pointer/vectorを再訪してもordinalで別occurrenceになる。root/childのvectorはそれぞれのInterpreterが渡す値のまま記録し、親vectorをchildへ連結しない。

`event_id`はsidecar内のappend順、sequenceはattempt内のappend順であり、DBOS global chronologyではない。`observed_at`と`created_at`はUTCの観測時刻で、実際の処理開始・完了時刻やworker terminal時刻の保証ではない。DBOS replay中にInterpreterへ再入場した場合も新attemptを記録する。旧attemptやその時刻は統合・上書きしない。

## 2. 実行境界と意味

- verified snapshot、pinned revision、root/child identityを確認した後、Interpreter run直前にattemptを開始する。
- `attempt_returned`はrootのoutput validationとchild completion check、またはchild result envelopeの作成後、workflow bodyがreturnする直前に書く。これはDBOSのcommit、workflow terminal status、business successを証明しない。
- 例外がbodyから伝播する場合は`attempt_raised`を試み、そのまま既存例外処理へ戻す。task failure eventは現行observerが実際に出した範囲だけ記録する。`attempt_raised`から全node失敗は導かない。
- process kill等でfinallyが走らなければend markerがない。後続recoveryは別attemptとなり、その前のeventとattemptを残す。過去のtask履歴をbackfillしない。
- C1時点では既存scope/iteration/branch observer eventを記録せず、それらを受けてもwriter全体を止めず読み飛ばす。C2はschema v2で対象coverageを追加した。C1のschema v1記録は移行せず、v2 writerは既存v1 sidecarを保持して`unsupported_schema`で無効化する。

このjournalは補助telemetryであり、認可、実行制御、status、terminal/business result、成功判定には使用しない。保存するのはidentity/hash、node pointer、列挙値、vector/ordinal、時刻のみ。input/output/export、prompt、secret、task spec、workspace/path、例外本文、checkpoint payloadは保存しない。task pointerは定義由来の既存node pointerであり、payloadや値を含めない。

## 3. 容量・破損・障害時

- 上限は既存node journalに合わせ、events 60,000件・DB file 24 MiB。pointerは2,048 UTF-8 bytes、vectorは64要素・canonical JSON 1 KiB、task ordinal/vector indexは1,000,000以下かつrun task budget内。
- event数はjournal metadata counterを各append transactionで更新し、eventごとの全件COUNT scanを避ける。connection open時に既存schema・root binding・integrity・counterを検査する。SQLite busy timeoutは250 ms。
- 新sidecarとregular-file/reparseを検査する。既存journalのschema/root binding不整合、corruption、unsafe path、capacity、lock、I/Oエラーではwriterを無効化する。既存journalの修復・置換・migrationはしない。writer初期化、observe、marker、closeの失敗で既存workflow評価やstatus/resultを失敗にしない。
- eventまたはattempt markerが書けなければreader側では欠落・partialとして扱う（readerはC3 scope）。writerは失敗reasonを固定enumのmemory stateだけに置き、生例外やpayloadを保存しない。

## 4. 既存DBOS/Interpreter契約

`_InterpreterEvent`の末尾へoptionalな`iteration_vector`と`task_ordinal`を追加し、既存observerのfield・constructor・legacy `NodeEventWriter` schema v1を維持した。`task_completed`の位置は従来どおりoutput/export後。既存のfailure hook不足をC1で補完せず、新しいobserverでworkflow制御を変えない。

D6 root/child DBOS workflow名、step名・順序・引数・return、`operation_outputs`のfunction name/function ID/child ID/serialization、checkpoint/recovery semanticsは変更しない。新しいDBOS.step、step checkpoint、serializer、run-local既存DBへのwriteは追加していない。isolated root crash/recovery fixtureでDBOS operation identity rowsを前後照合し、recoveryで既存event prefixとattemptを保持し、root再入場に新attemptを作ることを確認した。

## 5. focused verification

Windows nativeの[`scripts/test_windows.ps1`](../../../scripts/test_windows.ps1)をunique short basetempで実行した。

| fixture / verification | 結果 |
| --- | --- |
| D6 pure root/child repeated-call crash-after-body-return + recovery | journal **10 attempts / 9 execution scopes / 192 events**。`attempt_started` 10、`attempt_returned` 10、task start/completed各86。rootはDBOS `PENDING`の間にbody-return markerを持ち、recovery後も旧event prefixを維持し別root attemptが追加された。focused test invocation **36.17秒**（start worker、recovery worker、assertions込み。性能benchmarkではない） |
| D5 structured while child receipt crash + recovery | journal **6 attempts / 5 execution scopes / 96 events**。start 6、returned 5、task start 45、completed 40。killされたroot attemptにterminal markerはなく、recovery rootは別attempt。root vector `[0]`/`[1]`、child local vector `[]`/`[0]`を照合し、`[0,0]`への親子vector連結なし。focused test invocation **31.29秒**（同じく性能benchmarkではない） |
| 新writer unit、Interpreter/legacy observer、i3a recovery/failure/corruption/Agent、I4 projection/recovery、isolated I5-C2 API/process identity | **53 passed, 1 skipped, exit 0**（54 collected、558.31秒）。skipは既存symlink作成がOSにより`OSError`となるcase |
| Ruff check / format、対象mypy、compileall | **pass**（変更Python 6 files、mypy 3 source files、compileall 6 files） |
| 変更文書のlocal link/scope | commit前にlocal linkを検査し、DRAFT・scope・後続sliceの記述を確認 |
| `git diff --check` | unstagedとstagedの対象差分でpass |

unitとisolated native runで、task input/result値がjournalへ混入しないこと、attempt/eventがappend-onlyであること、容量・lock・unsafe/corrupt journalでwriterが無効化されてもnative workflowが続くことを確認した。全pytest、production smoke、実運用run、Bridge再起動、migration、設定/venv変更は行っていない。

## 6. 後続範囲

- **I2-C2:** [loop/control observation記録](D8-I2C2-loop-control-observation.md)。schema v2でstructured loop、branch/control、failure hook coverageを拡張。v1 migrationは行わない。
- **I2-C3:** verified journal readerとprivate execution evidenceへの接続。partial/missing markerの扱いを明示し、read-only status/resultを変えない。
- **I2-D:** private evidenceをpublic tasks/events・MCPへ接続する場合のidentity、pagination/cursor、cap、permission、HTTP/MCP parityを設計・検証する。
- **I2-B2:** pure/Git observeの実fixture候補10件が全て`py_pickle`で、I2-B1で本文取得0件だったため保留。pickle decodeやDBOS serializer変更はせず、C/D後にGit mutation prepare/apply、variable/D5 checkpointの必要性を再評価する。
- #245はC2/C3/Dのnode/child実行証跡read pathが残るためopen。#221/#242/#243、D7既存証跡、I1-A SQLite/WAL hash差は変更・再調査していない。

## 7. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [D8-I2-A child/Agent evidence](D8-I2A-child-agent-evidence.md)
- [D8-I2-B1 checkpoint evidence](D8-I2B1-checkpoint-evidence.md)
- [I3-A native child execution tests](../../../tests/test_workflow_d6_i3a_native_child_execution.py)
- [legacy NodeEventWriter tests](../../../tests/test_workflow_node_events.py)
- [D8-I2-C2 loop/control observation](D8-I2C2-loop-control-observation.md)
