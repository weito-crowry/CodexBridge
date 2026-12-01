# Issue #232 P3 follow-up — baseline比較とP4移行判断

## 結論

origin/dev `11a841e7eabd0a94c0681615d6b6c4178286b8a8` の同一テストはPASSし、現branchでは同じテストが異なる起動・terminal観測で2回失敗した。これはbranch間の観測差だが、1回のbaseline PASSだけでは新規回帰を確定できない。両方の失敗症状は既知の [Issue #221](https://github.com/weito-crowry/CodexBridge/issues/221) にあるreadiness timeout後の遅い起動とterminal publication順序に対応する。

service/manager/workerのreadiness・status実装と対象test自体はbaseから未変更。差分はP2-A/B/Cのstrict Definition/Binding/Snapshot検証およびcompile/declaration再利用層に限られる。現時点で原因をそれらの最適化に帰属させる直接証拠はない。

I5性能と全pytestの記録は[Issue #232 P3 evidence](issue232-P3-integration-performance.md)を参照。

従って、#221を未解決として保持したまま、ユーザーがBridgeを更新した後のP4 single real-Agent計測へ進める。現在のD1-I7C2 testをPASS扱いにはしない。readiness timeoutの延長やstatus assertionの緩和は行わず、P4では起動とterminalの実時刻を同一runで記録する。

## 対象とbaseline実行

| 項目 | 値 |
|---|---|
| 作業branch / HEAD | `codex/issue232-checkpoint-profiling` / `c623cb97b794ed38f11ad575b14edcc0f9a9aa7b` |
| base | `origin/dev` = `11a841e7eabd0a94c0681615d6b6c4178286b8a8`（remote refも実行時に一致） |
| test | `tests/test_workflow_d1_i7c2_isolated_runtime.py::test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers` |
| 環境 | Windows Native、既存uv venv Python 3.14.10 |
| baseline結果 | 1 passed in 38.31s。実行は一度のみ |
| workflow / run | `d6519f14-d14f-43ff-a325-066aa3925558` / `run-84896b2516e84620a7f5dd4ce6381d53` |
| DBOS / terminal / worker entry | `SUCCESS`、1 operation output・0 error / `succeeded` / `completed`, exit 0 |

baselineはbranchを切り替えず、指定origin/dev commitをGit archiveとして新規一時領域へ展開した。pytestはarchive rootから起動し、`PYTHONPATH`をarchiveの`src`に設定した。pytest processで`service`、`manager`、`worker_entry`、`worker`のimport元がすべてarchive内であることを確認した。既存venvのPython実行ファイルを使い、同じ実行ファイルで起動するchild probeでも`worker_entry`がarchiveから解決された。managerのchild environment allowlistは`PYTHONPATH`を保持し、実テストでもworker spawn、DBOS ready、worker recovery attachが記録された。これによりテストprocessとworker childのmodule searchはbaseline sourceへ固定された。

baseline runではworker spawnが `2026-12-01T19:54:08.597Z`、DBOS readyが `2026-12-01T19:54:15.481Z`、spawn-to-readyは6.884秒だった。DBOSはSUCCESS、operation errorは0。testのstart、terminal success、replay、worker recovery assertionはすべて通過した。

再現時はGit archiveでorigin/devの指定SHAを一時領域に展開し、短い一意な`--basetemp`、既存Python 3.14環境、`PYTHONPATH=<archive>\src`を用いる。pytest/import originと同じinterpreterのchild import originを先に確認する。今回作成したarchive、tar、test一時DB、logは証跡を抽出後に削除した。

## 現branchで観測した2回

1. P3の全体suite内で失敗。`start_saved_workflow`が返したsnapshotは `needs_reconciliation` / worker `running`。run `run-310cbac1030144c697bad066528972fc` の後続read-only確認ではDBOS SUCCESS、`strict-terminal.json` succeeded、`worker-entry-status.json` runningで、test cleanup時にworkerが停止した。失敗時のsnapshotと後続artifactは別時点の観測である。
2. 同じtestのfocused retry。start snapshotは `starting` だったが、testの既存5秒terminal observation window後も `starting` で失敗。run `run-14a0d0763e8147d0a023a94ff068451f` ではspawn成功後、cleanup前にDBOS DB/`dbos_ready`が現れず、cleanupでworkerを停止した。後からreadyになったという証拠はない。

2回目はserviceが10秒readiness deadlineの後にlive・same-PID workerを確認して`starting`を返し得る経路に合う。testはその後さらに最大5秒だけterminalを待ってcleanupするため、cleanup後のlate-readyは観測されていない。これは遅い起動の可能性を示すが、そのrunが後でreadyになったとは断定できない。

## #221との照合とコード差分

[Issue #221](https://github.com/weito-crowry/CodexBridge/issues/221) は、strict terminalが成功でもworker entry完了前に検査すると一時的に`needs_reconciliation`へ投影される窓と、readiness timeout後もworkerが起動を続ける窓を分けている。[comment 7308294654](https://github.com/weito-crowry/CodexBridge/issues/221#issuecomment-7308294654) では、spawn後10秒でreadiness timeoutとなり、その約36.6秒後に同一runのDBOS readyが確認された。POST再送なしでworkerは処理を継続していた。

現コードの観測箇所は次のとおり。これらのファイルはbaseと現branchで同一。

- `service.py::_wait_for_worker_start`: 10秒deadline、50ms polling。timeout時はstrict verification済み・live worker・同一PIDの条件で`starting`を返し、それ以外は`needs_reconciliation`。
- `service.py::_inspect_strict_reserved_run`: terminal `succeeded`の公開にはworker entry `completed`、startup marker、DBOS SUCCESS/SUCCEEDEDを要求する。terminalファイルだけ先に存在しentryがrunningならreconciliationへ投影される。
- `manager.py::start_worker`: childを`python -m codex_bridge.workflows.worker_entry`でspawnし、child環境で`PYTHONPATH`を保持する。
- `worker.py`: DBOS launch後に`dbos_ready`を記録する。

`git diff origin/dev...HEAD`では対象test、`service.py`、`manager.py`、`worker.py`、`worker_entry.py`、`strict_reader_gate.py`に差分なし。Workflow内の差分は `strict_binding.py`、`strict_definitions.py`、`strict_manifest.py`、`contracts.py`、`strict_variable_logic.py`、`interpreter.py`、`structured_loops.py`、`workflow_compile_cache.py`。P2-Aは同一snapshot検証境界内でchecked revisionを渡しraw identityをfresh照合する変更、P2-B/Cは純粋compile/declaration結果の再利用である。readiness timeout、snapshot status判定、testの5秒観測windowは今回変更していない。

### 事実と推測の境界

- 事実: baselineは同じtestでspawn-to-ready 6.884秒、terminal/entry/DBOS successまでPASS。現branchの2回は別々の起動・terminal観測でFAILした。
- 事実: 全体runの後続snapshotはDBOS SUCCESSかつterminal succeeded、entry runningだった。P3ログはterminal書込みとentry状態の細かい時刻順を保存していない。
- 事実: focused retryでは5秒window終了時にstarting、cleanup前にDBOS readyなし。cleanup後の状態は存在しない。
- 推測に留める: 全体runは#221のterminal publication窓と同じ種類の投影条件に見える。retryは#221のslow-start窓に似るが、遅延の理由やcleanup後の帰結は未観測。
- 未確定: P2-A/B/Cのvalidation差分が実行時間または状態観測に影響したか、Windows上のprocess startup負荷など環境差が影響したか。baseline 1回のPASSだけで新規回帰なしとは言えず、現branch 2回のFAILだけでもP2最適化の因果とは断定しない。

## P4判断と残件

P4はユーザーのBridge更新後にI6相当のsingle real-Agent runで実施する。run単位で、Bridge/runtime SHA、spawn・readiness timeout・`dbos_ready`・entry completed・strict terminalの時刻、同一workflow/run identity、DBOS status、Agent dispatch/turn、最終business resultを記録する。startup snapshotがstarting/reconciliationとなった場合も、その後のprojectionを同一run・新規POSTなしで記録し、live-runの観測とDBOS/terminalの権威を分ける。実行待ちが長い場合は記録された既定期限と状態を報告し、timeout変更や再送はしない。

残存課題は#221で追う。正常なworker startup/terminal publication中の一時projectionと、真のintegrity error・worker exit・曖昧dispatchを区別する設計/再現は別工程。今回は製品コード、timeout、assertion、Issue状態を変更していない。長時間I5、full pytest、追加baseline/current retry、実Agent、運用Bridge/stateは未実施。
