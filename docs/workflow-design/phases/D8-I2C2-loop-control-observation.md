# D8-I2-C2: loop/control observation coverage

- **状態:** 承認済みC2 scopeを実装し、focused verification済み。D8 formal designは **DRAFT** のまま。
- **基点:** C1受入commit `acc0952b704da763b200183738d95faba4103db4`。
- **対象:** D6 native root/childのInterpreterで、反復、分岐、break/continue、C1で不足していたtask failure境界を、best-effortのprivate journalへ追加記録する。
- **範囲外:** I2-C3 journal reader/private evidence接続、I2-D public API/MCP/pagination、I2-B2 checkpoint reader、GUI、DBOS workflow/step変更、live run、Issue close。

## 1. journal schema v2

[`d6_node_observation.py`](../../../src/codex_bridge/workflows/d6_node_observation.py)は、v3 native runのsidecar `d6-node-observations.sqlite`を新規作成する場合にschema version 2を使う。既存schema 1 journalは書換え、削除、migration、上書きをせず、`unsupported_schema`でwriterを無効化する。過去runのbackfillも行わない。schema 1が存在するrunに対する通常recoveryでは、新journalを代わりに作らない。journalが存在しないrunが通常のrecoveryでInterpreterへ入場する場合は、そこでschema 2 journalを新規作成し、その入場を新しいattemptとして記録する。

schema 2はC1のroot binding、append-only attempts/events、event ID/attempt-local sequenceに、branch/loop/controlの固定enum列を加えた。pointer、vector、ordinal、event数・file size、SQLite busy timeoutの上限、regular-file/reparse検査、best-effort failure isolationは維持する。task/iteration/branch/control eventにはnode pointer、vector（空vectorを含む）、task occurrence ordinal、operationが必須で、attempt markerではそれらをnullとする。iteration eventのvectorはloop occurrenceの外側vectorにiteration indexを加えた既存形式で、親child vectorを連結しない。

## 2. 観測eventと意味

| event | 記録する値と意味 |
| --- | --- |
| `task_started` / `task_completed` / `task_failed` | C1の既存task occurrence。C2は不足していたpreparation、operation、nested body、frame close等のfailure hookを追加する。failure phaseは固定enumのみ |
| `iteration_started` / `iteration_completed` | ordinary forとstructured For/While/Repeat-Until。structured loopは既存のiteration-start/end checkpointが検証されたbody境界で記録し、failure時にcompletedを出さない |
| `iteration_controlled` | break/continueでloop bodyを制御終了したiteration。target loop pointer、制御種別、propagated flagで対象loopと伝播を区別 |
| `loop_terminated` | 実際に観測した`exhausted`、`break`、`condition`、`limit`、`control_propagated`。zero iteration loopも含む |
| `branch_selected` | switchの`exit`/`continue`/`jump`、または明示then exit/jump。switch case indexは一意に決まる場合だけ設定し、曖昧な場合はnull。jump先はpinned static node pointerだけを記録 |
| `task_controlled` | break/continueを発生させたnode、および必要な親scopeへの伝播。制御signalはfailureやcompletionとして扱わない |

`task_ordinal`はInterpreter task occurrenceを識別し、同じpointer/vectorへの再訪も区別する。loop iteration eventはそのloop nodeのordinalを使う。iteration vectorは既存値をそのまま保存し、0/1始まりを正規化しない。`event_id`とattempt sequenceはsidecar内のappend順で、DBOS global chronologyではない。観測時刻は実行時刻やworker terminal時刻を保証せず、DBOS replay中の再観測も含む。

`attempt_returned`、`task_completed`、loop termination、branch eventだけからDBOS terminal、business success、全node成功を導出しない。failure hookが届かないkill/`BaseException`やtask start前の失敗はevent欠落またはattempt marker欠落になり得る。input/output/exportの既存markerは重複させず、`_StructuredLoopControlSignal`をfailureにしない。例外本文、task spec、branch条件式、input/output/export、prompt、secret、workspace/path、checkpoint payloadは保存しない。journalは補助telemetryであり、実行制御・認可・authoritative status/resultに使わない。

## 3. 互換性と障害時

- Interpreterの新しいevent emissionはprivate opt-inで、D6 native root/childだけ有効にする。legacy/v2 observerのevent kind/order/metadataとlegacy `NodeEventWriter` schema 1は維持する。
- DBOS workflow/step名・順序・引数・return、serializer、function ID、checkpoint/recovery semanticsを変更しない。新しいDBOS stepを追加しない。
- event validation、固定enum、bounded pointer/vector/ordinal、append-only、60,000 events / 24 MiB、250 ms busy timeoutを維持する。unsafe/corrupt/unsupported schema、容量、lock、I/Oでwriterが止まってもworkflow resultを失敗させない。
- C3 readerは[I2-C3実装・受入記録](D8-I2C3-node-observation-reader.md)の通りschema 1と2をread-onlyで読み分ける。schema 1では当時のattempt/task記録を保持したままC2のloop/control coverageは欠落として扱い、schema 2でもmarker欠落・writer停止をpartialとして表す。schema 1をschema 2へ移行しない。

## 4. focused verification

Windows native `scripts/test_windows.ps1`と一意の短いbasetempを使った。全pytest、production run、Bridge再起動、migration、設定/venv変更は行っていない。

| 検証 | 結果 |
| --- | --- |
| structured-loop、node observation schema、legacy observer、D5 durable loop、D6 projection/recovery extended focused suites | **133 passed, 1 skipped, exit 0**。skipは既存symlink作成が環境の`OSError`で不可能だったcase |
| 最終変更後のstructured-loop、node observation schema、legacy observer、D6 root/child loop recovery・call failure rerun | **84 passed, 1 skipped, exit 0**。同じsymlink caseがskip |

D5 loop recovery fixtureで読み取り専用に確認したschema 2 journalは**6 attempts / 121 events**だった。event type別内訳は`attempt_started` 6、`attempt_returned` 5、`branch_selected` 6、`iteration_started` 7、`iteration_completed` 3、`iteration_controlled` 3、`loop_terminated` 3、`task_started` 45、`task_completed` 40、`task_controlled` 3。killされたroot attemptにreturn markerはなく、recoveryは別root attemptを追加した。root vectors `[0]`/`[1]`とchild-local vectors `[]`/`[0]`が維持され、parent vectorのchildへの連結はない。read-only fixtureで実行し、運用stateには触れていない。

legacy observerのfocused testsはschema 1 event streamと追加fieldを無視する旧挙動を確認した。拡張schema 2 writer testsでは、schema 1 sidecarの行とfile bytesを保持し`unsupported_schema`で無効化することを確認した。Ruff check、Ruff format check（変更Python 7 files）、対象mypy（3 source files）、compileall（変更Python 7 files）、`git diff --check`はすべてpass。

## 5. 後続slice

- **I2-C3（実装・focused検証済み）:** [I2-C3記録](D8-I2C3-node-observation-reader.md)を参照。schema 1/2、unknown/missing attempt marker、部分coverage、run/child identityをread-onlyに投影し、既存status/resultを変えない。
- **I2-D:** public tasks/eventsとMCP接続、identity/pagination/cursor/caps/permissionを別途扱う。
- **I2-B2:** pure/Git observeの実fixture候補10件が全て`py_pickle`で本文取得0件だったため保留。C/D後に必要性を再評価し、opaque pickleをdecodeしない。
- **#245**はpublic node/child実行証跡read pathが残るためopen。#221/#242/#243、D7既存証跡、I1-A SQLite/WAL差の扱いは変更しない。

## 6. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [D8-I2-C1 node observation journal](D8-I2C1-node-observation-journal.md)
- [D8-I2-B1 checkpoint evidence](D8-I2B1-checkpoint-evidence.md)
- [Interpreter/legacy observer tests](../../../tests/test_workflow_node_events.py)
- [D5 structured-loop tests](../../../tests/test_workflow_d5_i2_structured_loop_execution.py)
- [D6 native root/child tests](../../../tests/test_workflow_d6_i3a_native_child_execution.py)
- [GitHub Issue #245](https://github.com/weito-crowry/CodexBridge/issues/245)
