# D6-I5-C2 製品実行経路統合

**状態:** DRAFT。D6の保存/API・admission・worker・status接続を実装し、隔離Windows workerでpure/variable経路を検証する。実運用DB migration、Bridge設定変更、実Agent実行、I6受入は含まない。

## 接続した範囲

- `workflow.strict_child_workflows_enabled` をdefault `false` で追加した。D6 saved definition/runには `strict_runtime_enabled` とこのflagの両方が必要。Agentを含むgraphには従来の `strict_agent_enabled`、pinned root authority、許可workspace、port、max jobs sentinel `1` も必要。request bodyから実行権限を得ない。
- 既存のsaved-definition APIをD6専用repository経路へ接続した。D6 exact revisionのcreate/update/get/listを扱い、legacy・inline・default validatorはD6 callを引き続き拒否する。参照先は保存済みの明示revisionへ固定する。
- requests schema v1/v2とmanifest format v2/v3をreaderで識別する。v3はschema v2のglobal reservation、graph digest、manifest、pinned snapshot、Agent authority artifactを照合してからD6 coordinatorへ渡す。v2 runは既存v2の検証経路を使い、format/schema不一致と未知versionは拒否する。
- schema v1からv2へのmigrationは明示CLI `scripts/migrate_workflow_requests_v2.py` を追加した。起動時migrationはない。v0 databaseは先に従来の明示v0→v1 migrationを行う。
- 既存saved-run start/API、start lock、request replay/conflict、active capacity、workspace overlapを利用する。rootだけがmanager-owned worker/admission slotを持ち、childrenは同じrun-local DBOS database上のnative child workflowとして実行する。worker entryもD6 flag・reservation・trusted Agent設定を独立検証する。
- D6 root/childのstatus、result、list/getはtree projectionで確認する。root DBOS result、child membership/start/join、receipt、Agent evidence、root worker/terminalを成功条件に含める。root terminalが公開済みでworker-entryの`running`公開だけが遅れている場合は、同一runのmanager-owned live workerを確認してresultなしの`running`を返し、完了を早取りしない。
- shutdown ownership scanはD6 root/child Agent ledgerを別経路でinventoryする。D6 runに旧`codex_jobs.sqlite`がないことをCodex-job ownership欠落と誤認しない。Agent不確実性を隠さず、確認できたowned turnだけを保持する。

## 明示migrationと運用手順

本工程では一時stateだけを使い、実運用DBを移行していない。運用適用時は、対象state rootのBridgeとWorkflow workerを停止した状態で、既存backupを上書きしない新しいbackup pathを指定する。schema v0なら既存のv0→v1手順を先に完了し、その後に次を実行する。

```powershell
uv run python scripts/migrate_workflow_requests_v2.py `
  --state-root <明示したstate root> `
  --backup-path <新規backup path> `
  --workers-stopped
```

CLIはschema v1以外を拒否し、`migrate_v1_to_v2`のbackup/transaction/rollback検証を使用する。停止確認flagがない場合はargparseで拒否する。migration後はschema v2とbackupの存在を確認し、Bridge起動時の自動migrationには依存しない。v2には旧request行の意味を保ったままv3 reservationを追加できる。v1を使う旧runtimeはv2を扱えないため、migrationと新runtime起動の間に旧runtimeを再起動しない。

**Rollback:** 新runtimeを起動する前なら、停止状態で検証済みbackupから復元できる。v3 reservation/runを作成した後にschema v1 backupへ戻す手順はサポートしない。request、run directory、DBOS、child ledgerを個別に削除・編集せず、証拠を保持して対応する。

## 隔離検証の確認済み範囲

`tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result` は実HTTP router/ASGI API、保存repository、requests v2、Windows worker subprocess、DBOS native root/child、公開GET/list/result/replayまで通す。rootは2入力要素を通常forで処理し、2つのcall pointerから合計4 child invocationを実行する。確認値は`{"accepted": true, "seen": 2}`、DBOS status rowはroot+childの5件すべて`SUCCESS`、child receiptは4件。同じclient request IDの再送は同じrun IDを返し、run directoryを増やさない。disabled manager/serviceではD6 definitionを拒否し、saved startは予約行・run directoryを作らず503となる。

別の隔離テストでroot admissionの同一workspace競合、active capacity上限、manager/worker flagの不一致を確認する。migration CLIは停止確認なしの拒否と、一時v1 databaseのbackup付きv2 migrationを確認する。C2修正中に検出した次の隙間も回帰テストで確認した。

- tree/resultが成功済みでもworker-entryのterminal publicationが遅れている間はlive manager workerの下で`running`を返す。
- 未開始のD6 reservationをmanager shutdown inventoryで処理し、存在しないlegacy Codex-job databaseのためにownershipを不完全扱いしない。
- 旧run-format reader testはformat 3を未知扱いする期待をformat 4へ更新し、D6 v3を許可しながら未知version拒否を保つ。

詳細な全pytest timing・遅いnode・測定上の制約は [D6-I5-C2 test performance baseline](D6-I5C2-test-performance-baseline.md) に記録する。計測JSONL、JUnit、stdout/stderrはrepo外の専用Temp directoryに置き、commitしない。

## 最終検証記録

- `tests/test_workflow_d1_i5b2_reader_gate.py` とC2 integrationのfocused runは32/32 passed。shutdown ownership回帰を含む同じ対象の再確認も32/32 passed。C2/D6失敗nodeを含むshort-basetemp rerunでは22件中18 passed、選択されたC2/D6 nodeは通過した。
- Ruff check/format、mypy、compileall、module-sizeはexit 0。実行時間と対象差分識別子は性能ベースラインへ記録した。
- 通常選択の全体pytestは4,870件を実行し、4,801 passed / 42 failed / 27 skipped、exit 1。専用basetempが長く、27件で`WinError 206`、2件で`WinError 3`を記録した。短いbasetempでの再実行は選択対象のみであり、全体pytestを成功扱いしない。
- 最初のshort-basetemp rerunに残った4件はConsoleのhealth-poll期待key 1件とprofile-readiness timeout assertion 3件で、C2変更対象のConsole実装ではない。Console readiness単独でも3件が再現した。同じrerunではPhase C5 path failure nodeを選択していなかったが、follow-upで27件を短いbasetempで再実行し、結果を下記に追記した。
- 全体pytestの収集時間はplugin hook順により未取得。phase合計はsetup 64.348s / call 1,729.494s / teardown 66.310s、driver wallは1,900.718s。長時間node上位はDBOS/隔離worker/recovery fixtureに集中し、今回の計測は関数単位CPU/I/O profileではない。

## 未実施とI6引継ぎ

- 実運用requests.sqlite migration、`strict_child_workflows_enabled`の実設定、Bridge再起動、実Agent/real Codex dispatch、I6 saved recipe、production stateの変更は未実施。
- I6ではレビュー済みcommitを含むcheckoutをConsole管理起動し、明示backup後にoperatorがmigrationとdefault-off flagを設定する。pure child saved recipeを新規一件で実行し、APIのstart→DBOS root/child→terminal→GET/list/result/replayを独立確認する。Agent-bearing recipeは`strict_agent_enabled`と許可root/portも確認してから単一実行する。start timeout/409時にrequest IDを変えて再送せず、同じreservationをread-only追跡する。#221のstartup pendingは別の状態判定として記録する。
- D6 formal designはDRAFTのまま。I6実機の正常系一回は今回の隔離縦断と別に受入記録を作る。

## 2026-12-04 follow-up: review fixes and bounded verification

The follow-up kept the original full-pytest record unchanged and addressed the reviewed defects on this branch:

- `classify_readonly` now rejects a parsed D6 v3 manifest when the request database is schema v0, even if the legacy request row has matching run/workflow/request identities. The existing v0/v1 format behavior is unchanged. A same-identity v0/v3 collision regression test passes.
- A D6 tree projection that has reached `succeeded` while the terminal file is not yet published now remains `running` with no result only when the worker-entry is a normal `running` record and the same root worker is verified live. A single fresh worker-entry read and fresh ownership observation prevent a concurrent stop or contradictory state from being reported as live. The staged product-path test covers DBOS success with no terminal, terminal published while entry remains running, then terminal plus completed entry; only the final state returns success, with `reason_code=None`. An invalid success reason and a missing terminal with no live worker remain `needs_reconciliation`.
- A confirmed manager spawn failure is projected as `failed_to_start` immediately and on a subsequent read only when no worker, DBOS, terminal, lifecycle, child invocation, or receipt evidence exists. The regression test caught a stale in-memory request row in the immediate failure response; the service now projects the persisted `failed_to_start` state. Existing strict failure and uncertain-start behavior was not relaxed.
- Shutdown inventory verifies root authority first, then evaluates scopes independently. A valid accepted owned handle is retained even when another record in that scope has `MAYBE_SENT` or an unknown result. Per-scope structural/path failures mark that scope uncertain while other verified scopes continue. Duplicate target/handle ownership excludes every conflicting candidate and marks its scopes uncertain; it no longer keeps whichever row happened to be read first. The manager shutdown test covers unique accepted ownership, same-scope uncertainty, a corrupt child scope, an unstarted child, and duplicate ownership. No MAYBE_SENT record is retried and no foreign handle is included.
- Pure D6 manager verification remains compatible with an omitted Bridge port. Current port/flags/roots/token checks remain required for an Agent-bearing dispatch. Historical read-only verification checks the pinned path relationship without requiring a deleted workspace to still exist; it grants no start/recovery permission.

The C2 product integration test also starts the completed D6 root through the manager's production `mode="recover"` path and verifies that the same five DBOS rows and four receipts remain. This is a completed-root recovery-mode check, not a crash during a pending production worker. Pending/crash recovery remains covered by the I4 isolated native-executor tests; a production worker crash/recovery cycle was not simulated in this follow-up. Real Agent dispatch and Agent-bearing production worker recovery remain untested; the shutdown inventory test uses isolated ledger fixtures and no Agent transport.

### Follow-up verification

All commands ran serially. Times below are local ISO-8601 `+09:00`, except rows that only retain a UTC run-ID minute; wall time is measured around the command. The direct focused runs did not rerun the full suite.

The source/test working diff fingerprint for these follow-up checks is SHA-256 `b0d9572880f9287b7419f3d1f6fce04f5d018598742b56762a103ce9dc2fc8a8`, computed from `git diff --binary -- src tests` against base `6d962fadb828d3183eab72399d479fea64f07a1b`. Documentation-only additions after the test commands do not change this source/test fingerprint.

| command / run | start ～ end | pytest / wall | result |
|---|---|---:|---|
| `pytest tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result --basetemp C:/Users/weito/AppData/Local/Temp/d6c2-followup-terminal-fixed` | `2026-12-04T21:37:03+09:00` ～ `2026-12-04T21:37:27+09:00` | 22.61s / 24.41s | 1 passed. The preceding attempt failed only because the added test omitted `import json`; the import was added and this rerun passed. |
| v0/v3 collision, historical Agent authority, v1→v2 migration/v2+v3 reserve, failed-to-start, admission/optional port, shutdown inventory focused selection; basetemp `C:/Users/weito/AppData/Local/Temp/d6c2-followup-focused` | `2026-12-04T21:38:09+09:00` ～ `2026-12-04T21:38:30+09:00` | 19.97s / 21.86s | 6 passed. |
| v2 reserved readers/manager and managed v0/v1 legacy readers; basetemp `C:/Users/weito/AppData/Local/Temp/d6c2-followup-compat` | `2026-12-04T21:41:22+09:00` ～ `2026-12-04T21:41:33+09:00` | 7.72s / 10.25s | 7 passed, including parametrized cases. |
| prestart-failure projection regression; run `prestart-fixed2-20261204T1245Z` | UTC run-ID minute `2026-12-04T12:45Z` (exact timestamp not retained) | 6.57s pytest | 1 passed. |
| D6 accepted-owner shutdown inventory regression; run `agent-inventory-20261204T1248Z` | UTC run-ID minute `2026-12-04T12:48Z` (exact timestamp not retained) | 7.73s pytest | 1 passed. |
| Phase C5 path-sensitive failure nodeids, run `c5-followup-20261204T115750Z` | `2026-12-04T20:57:50.908340+09:00` ～ `2026-12-04T20:57:57.861445+09:00` | 4.95s pytest / 6.951s wall | 27 passed with short basetemp. |

The complete C2 production e2e and selected compatibility tests were rerun after the code changes. Ruff check, Ruff format check, mypy, compileall, and module-size checks passed after the final formatting pass. The overall full-suite result remains the original 4,801 passed / 42 failed / 27 skipped (exit 1); its 42 nodes are classified individually in [the test performance baseline](D6-I5C2-test-performance-baseline.md). Four Console failures also reproduce on the archived `origin/dev` baseline and were left unchanged. No real Agent, operational Bridge, state root, or config was used.

### Root variable-store reopen regression

A further focused check found a C2 boundary defect that the pure product e2e did not exercise: the root variable-store reopen path required one frame and zero states/mutations, so a valid D6 variable mutation made later reservation verification fail. The check now opens the pinned root contract and exact run binding through the existing StrictWorkflowVariableMutationStore and performs its read-only complete-state/history verification. Valid variable progress and D5 frames are no longer rejected solely because they exist; malformed or tampered history remains rejected. The test uses an isolated v3 root reservation and the real D6 variable runtime/mutation store, then corrupts one mutation digest in that temp DB and confirms reopen rejection. It does not start a DBOS worker for variable execution; production worker execution with variable mutations remains unverified.

| test/run | local start ～ end | pytest / wall | result |
|---|---|---:|---|
| RED: test_reserved_d6_root_reopens_after_valid_variable_mutation; basetemp C:/Users/weito/AppData/Local/Temp/d6c2-variable-red | 2026-12-04T21:55:15+09:00 ～ 2026-12-04T21:55:29+09:00 | 8.28s / 13.56s | Expected failure: valid root mutation was rejected by verify_reserved_d6. |
| GREEN: same regression; basetemp C:/Users/weito/AppData/Local/Temp/d6c2-variable-green | 2026-12-04T21:56:23+09:00 ～ 2026-12-04T21:56:32+09:00 | 6.83s / 8.97s | 1 passed; after valid reopen, tampered mutation digest is rejected. |
| reservation reopen + mutation regression + C2 production e2e; basetemp C:/Users/weito/AppData/Local/Temp/d6c2-followup-variable-product | 2026-12-04T21:56:57+09:00 ～ 2026-12-04T21:57:30+09:00 | 30.42s / 32.92s | 3 passed, including Windows worker/API/DBOS pure product path. |
| Final 10-node focused regression set; basetemp `C:/Users/weito/AppData/Local/Temp/d6c2-final-focused-20261204T220000+09/pytest` | `2026-12-04T22:03:18.916356+09:00` ～ `2026-12-04T22:04:11.705553+09:00` | 50.32s pytest / 52.786s wall | 9 passed; the v0/v3 fixture failed during reservation setup under this longer basetemp. JUnit/log/run JSON are retained under the run directory. |
| Same v0/v3 rejection node with short basetemp `C:/Users/weito/AppData/Local/Temp/d6cf1` | `2026-12-04T22:06:49.903192+09:00` ～ `2026-12-04T22:06:58.555648+09:00` | 6.32s pytest / 8.647s wall | 1 passed. Combined with the prior run, all 10 unique focused nodes passed. The long-path fixture failure's inner exception was not exposed by the fixed product error; no more specific cause is asserted. Raw JUnit/log/run JSON are retained under `C:/Users/weito/AppData/Local/Temp/d6c2-v0-reader-short-rerun`. |
| I4 tree-projection regression suite, `tests/test_workflow_d6_i4_projection.py`, short basetemp `C:/Users/weito/AppData/Local/Temp/d6ci4` | `2026-12-04T22:10:44.592018+09:00` ～ `2026-12-04T22:15:00.874331+09:00` | 254.23s pytest / 256.276s wall | 11 passed. Nine DBOS worker fixture cases; see timing baseline for slowest nodeids. Raw output/JUnit/run JSON are under `C:/Users/weito/AppData/Local/Temp/d6c2-i4-projection-focused`. |

The final static/module-size commands were rerun after the latest source edits; all exited 0. One initial Ruff run reported a 110-character line in the new variable-store verification call, which was split before the successful final run.

| command | start ～ end (`+09:00`) | wall | result |
|---|---|---:|---|
| `uv run --no-sync ruff check src tests scripts` | `2026-12-04T22:08:51.715669+09:00` ～ `2026-12-04T22:08:51.972527+09:00` | 0.252s | exit 0 |
| `uv run --no-sync ruff format --check src tests scripts` | `2026-12-04T22:08:52.022549+09:00` ～ `2026-12-04T22:08:52.239516+09:00` | 0.217s | 435 files already formatted; exit 0 |
| `uv run --no-sync mypy src` | `2026-12-04T22:08:52.246967+09:00` ～ `2026-12-04T22:08:58.426039+09:00` | 6.179s | 179 source files; no issues; exit 0 |
| `uv run --no-sync python -m compileall -q src tests scripts` | `2026-12-04T22:08:58.432427+09:00` ～ `2026-12-04T22:08:59.218486+09:00` | 0.786s | exit 0 |
| `uv run --no-sync pytest -q tests/test_python_module_size.py` | `2026-12-04T22:08:59.220474+09:00` ～ `2026-12-04T22:09:04.263147+09:00` | 5.043s wall / 3.21s pytest | 24 passed; exit 0 |
| `git diff --check` | `2026-12-04T22:09:04.266783+09:00` ～ `2026-12-04T22:09:04.466985+09:00` | 0.200s | exit 0 |

Static command stdout and timing metadata are retained at `C:/Users/weito/AppData/Local/Temp/d6c2-final-static2-20261204T221200+09`.

## I6 preparation follow-up

The later I6 preparation change and the runbook are recorded in [D6-I6 operational preparation](D6-I6-operational-acceptance-preparation.md), with the saved recipes in [d6-i6-acceptance-recipe](d6-i6-acceptance-recipe/README.md). It replaces the small C2 product-e2e fixture with a D5 While root that calls its pinned child twice, records `NG` then `OK` in the root variable store, and Breaks on the second result. The same isolated product path checks root variable-store reopen after execution. The Agent variant is saved and statically graph-validated only in this preparation; it does not run an Agent. The prior full-pytest result, per-node classification, Console baseline comparison, and timing artifacts above are unchanged. No operational config/state or request migration was read or changed.
