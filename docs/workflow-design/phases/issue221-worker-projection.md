# Issue #221 — Strict Workflow worker projection

## 現象と確認できた原因

D4-I2では、正常完了したrunが一時的に`needs_reconciliation`と表示され、後のreadで`succeeded`になった。DBOS terminal、strict terminal、worker entryの記録時刻には約0.753秒の差があったが、当時のGET時刻がなく、この実機事象との直接因果は確定していない。

現行workerの公開順序とread-only projectionを確認し、再現テストで次の2つの窓を確認した。

- 起動時、`dbos.sqlite`は作成済みでも、SQLite schemaや`workflow_status`のrowがまだない場合がある。`_read_dbos_status`は正常な空DB/空tableから`None`を返す一方、`_pre_dbos_starting_evidence_is_consistent`はDBOSファイルの存在だけで初期化中の`starting`を拒否していた。
- 終了時、workerはDBOS `SUCCESS`、bound `strict-terminal.json`、`worker-entry-status.json`の`completed`の順に公開する。serviceはentryを先に読み、terminalを後から読むため、その読み取りの間にterminalが公開されると、entryが一時的に`running`のままでもreconciliationへ進んでいた。

加えて、`WorkflowWorkerManager.get_status`は監視taskが`process.wait()`を反映するまでrecordのcached state/returncodeを返していた。実processの終了後、非同期監視taskの反映前にreadすると、manager statusが一時的に古くなり得る。

過去のD4-I2の0.753秒差はこの順序と整合するが、同じraceだったとは断定しない。#221の実機ログだけではGETの読取位置を特定できない。

## 修正

- DBOS初期化中の`starting`は、read-only SQLite検査が正常に完了して空schemaまたは空`workflow_status`を確認し、同一runのmanager所有processが稼働中で、mutation/Agent/job等の先行実行証拠がなく、他のpre-DBOS整合性検査を通る場合に限り投影する。空schema以外の不明なtable構成、DB破損、symlink、wrong workflow UUID、複数row、不明なstatus、SQLite例外は引き続きreconciliationとなる。
- DBOS success後にstrict terminalが未公開、またはterminal公開後もentryが`running`の場合、同一runのmanager-owned workerが生存し、entryにexit/errorがなく、必須job/Agent証拠が揃っている時だけ`running`を返す。resultは返さない。terminalを読んだ後はentryを一度再読し、`completed`なら既存のterminal、binding、DBOS、job/Agent、output contract検証をすべて通してから`succeeded`とする。
- `get_status`はmanagerが保持するprocess handleの現在の`returncode`を読み、終了済みなら既存のshutdown/exit code規則に沿った状態を返す。worker PIDとstartup記録のPID一致は要求しない。

公開status/API、DB schema、worker起動・停止、retry、sleep/timeout、Agent dispatch、永続ledgerは変更していない。manager statusを取得できないoffline scanでは、この変更が扱う一時startup/terminal窓を正常状態へ推定せず、従来どおりreconciliationを維持する。

## 検証

- 追加したdeterministic fixtureで、DBOSなし/空schema/空`workflow_status`、DBOS successからterminal・entry完了までの段階、entry再読中の完了公開、DB破損・wrong UUID・複数row・不明status・無関係table、manager status欠落/終了/別runを確認。
- D1-I7C2の隔離real-worker/replay/recovery test: `1 passed`（14.90秒）。実Agentは使用していない。
- 関連service、startup lifecycle、manager、API、D1 reader gate、D5 admission/Agent projection、module-size suite: `347 passed, 2 skipped, 1 deselected`（157.61秒）。deselectedは同コマンドでの重複を避けたD1-I7C2 real-worker testで、上記の単独実行は成功。skipはWindows上でsymlink作成権限がない2件。
- focused projection回帰は`19 passed`、最後に更新した2つのfocused testも`2 passed`。
- Ruff check、Ruff format check、`mypy src`、`compileall -q src tests scripts`、`git diff --check`を実施。全体pytestは未実施。

通常の非D5 legacy投影、D5 Agent投影、明確なDBOS失敗、壊れたterminal/binding、未確定Agent/job証拠の回帰は関連既存suiteで確認した。real Agent、稼働Bridge、production state、実機再起動は未実施。D6前に実機へ反映する場合は、レビュー後に対象runtimeを更新して再起動し、起動・完了statusをread-onlyで確認する。
