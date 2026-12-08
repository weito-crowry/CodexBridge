# D7-I5-B: 実機限定受入証跡

- **判定:** D7-I5-Bの今回限定した実機運用scopeを受入済み。D7 formal design全体の承認ではなく、状態はDRAFTを維持する。
- **実行対象SHA:** `46c5fecefd946921ce82886fb72e076586cb2cca` (`codex/workflow-d7-i0-i1-composition`)
- **準備手順:** [D7-I5-A preparation](D7-I5-operational-acceptance-preparation.md)
- **I4 recipe:** [D7-I4 multi-issue Git recipe](d7-i4-multi-issue-git-recipe/README.md)
- **保存先:** `%LOCALAPPDATA%\Temp\d7i5-665658d4\i5b-terminal-summary.json`、`i5b-unittest-output.txt`、`request-journal.json`。この記録には非秘密の識別子・状態・証跡のみを転記した。

## 実行範囲

operatorが通常手順でBridgeを再起動した後、既存のI4参照recipeを一度だけ開始した。保存済みchild/root revisionはそれぞれrevision 1で、Submit時にrevision identityとtask graph上のpinned child callを確認済み。運用POSTはoperatorによる一度だけで、その後は既存runのread-only確認のみを行った。新しいAPI要求、retry、replay、recover、追加Agent起動、サービス再起動は行っていない。

I5-Aで確認したlistenerのloaded source SHAはprocess inspectionから独立には確定していない。operatorはレビュー済みfeature checkoutから通常再起動したと報告しており、本runの実行対象SHAは上記として記録する。

保存journalの`updated_at_utc`は`2026-12-07T23:32:08.3123751Z`で、記録内容はphase `started`、status `starting`、worker `running`、terminal `false`だった。terminal projectionを含むsummaryファイルのOS記録時刻は`2026-12-07T23:50:08.8556583Z`。これはterminalを確認した証跡の保存時刻であって、run完了時刻そのものではない。開始・完了の正確な時刻ペアは保存証跡にないため、実行所要時間は算出していない。

## Runとdefinition

| 項目 | 値 |
| --- | --- |
| client request | `27a78a81-6437-42e0-b02f-e554f278c190` |
| run | `run-f4255e4b35034e0186c57a107594ef37` |
| workflow | `15badbc2-2a67-4edb-b986-e753bddd64cb` |
| root definition / revision | `b3f6d4a3-2c11-417f-a4a1-e848f4b6940e` / 1 |
| pinned child definition / revision | `475c8eed-7757-4aec-ac5e-7b788873e3de` / 1 |
| task graph / revisions verified | yes / yes |

## Terminal、DBOS、Agent証跡

後続確認はSQLite `mode=ro` / `PRAGMA query_only=ON`と既存のread-only projection・manifest・worker・DBOS・receipt・Agent record readerを使用した。保存結果は次のとおり。

| 観測 | 結果 |
| --- | --- |
| request raw state / authoritative projected status | `succeeded` / `succeeded` |
| worker state / worker entry | `completed` / `completed`, exit code 0, errorなし |
| terminal | true |
| DBOS root / child | root `SUCCESS` 1件、child `SUCCESS` 2件 |
| child invocation records / receipts | 2 / 2 |
| workflow rows in the run | 3 |
| Agent invocations | `invoke` 6件すべて`SUCCEEDED` |

以下のAgent thread/turn IDは保存済みinvocation recordから転記した。prompt、final text、token、credentialは記録していない。

| Issue | role | invocation ID | thread ID | turn ID |
| --- | --- | --- | --- | --- |
| D7-I5-A | repair | `dd5f74243e291e3aa0917e6dc03c10da331d5238e58d33004738cba2b7ebeed7` | `01a252da-7c65-7380-bc5f-f0afb098cd96` | `01a252da-7ed7-7851-9e46-eb65332cdeb3` |
| D7-I5-A | verification | `c0e20d13a60fa4d81b47605e774a0f079b0b47ba6ed1ffccfa7ca476d60a9d31` | `01a252da-f14c-7352-a2c1-3e657095e051` | `01a252da-f350-77a0-9231-177daad7cfb7` |
| D7-I5-A | review | `1d7dd06eab0529943ef5b364d65cadb07e1de47365a8380c4011b7865fed69ed` | `01a252db-44c3-7240-b4e6-f6165072ff2b` | `01a252db-4784-78b2-ab59-a8bd103c7881` |
| D7-I5-B | repair | `c953780e2270f59e2b655c51f80af0c656e8736558a94f4b3e23c2f9961d47cf` | `01a252dd-7dec-7e63-8659-db10bc5b4e65` | `01a252dd-81f4-7511-9226-e9807f70d6f3` |
| D7-I5-B | verification | `010e5390bd26cb7a29f8668d5c9df7b09c831fef1d0c025ae7e10c5406e73518` | `01a252de-1501-7002-b220-9277ef94cfdc` | `01a252de-19e2-7741-a425-7a3b4e2baad6` |
| D7-I5-B | review | `c799eff7cfb8cf18db86fdbe989cf179992b8c96548747717b682caf79da267e` | `01a252de-865d-7c90-91a4-055772bbae60` | `01a252de-8af7-75f3-8afe-73da62fa5175` |

Agent records demonstrate invocation and successful operation status. They are not independent test evidence; the fixture test and Git state below were read independently.

## Business resultとGit証跡

Business resultは`ACCEPTED`, termination `all_accepted`。入力順の2 Issueは各1 attemptで`ACCEPTED`となり、rejected / unknown / not-startedは各0件。push resultは`applied`、destinationは`refs/heads/main`、candidateはIssue Bのcommitだった。

| 点 | commit | parent | commit path set |
| --- | --- | --- | --- |
| initial | `21ba798d1a4ef3f26e173590ee1adb48115dcee5` | — | baseline |
| D7-I5-A | `f9c47347cd9f99d05c574ff85130bf504a022f4b` | `21ba798d1a4ef3f26e173590ee1adb48115dcee5` | `lower_bound.py` |
| D7-I5-B | `d879ac0e5c5e92c52cfe36aa59283545560277a3` | `f9c47347cd9f99d05c574ff85130bf504a022f4b` | `upper_bound.py` |

fixtureのworktreeはcleanで、独立したlocal bare remoteの`refs/heads/main`は最終SHA `d879ac0e5c5e92c52cfe36aa59283545560277a3`と一致した。business resultのpush statusとremote readbackは確認したが、push command countは証跡にないため記載しない。Agentの自己申告とは別に、operatorの固定unittestとGit object/ref/pathを確認した。

## Operator独立テスト

fixture内で次を`-B`付きで一度実行した。

```powershell
python -B -m unittest discover -s tests
```

結果は**4 tests, OK**。baseline planと実行前後のtest SHA-256は一致した。

| test file | unchanged SHA-256 |
| --- | --- |
| `tests/test_lower_bound.py` | `509e1f469c4fd8ab297261bdb8b77b9d46ebdd547e4d37a9a18e868eec1d2cff` |
| `tests/test_upper_bound.py` | `e207210906ce4d433bff4c330eadc9b467512a7a617ff3cd9dabd9e8bd6aa840` |

独立test結果はAgent reportだけに依存しないbusiness verificationである。ただしこれは専用fixture内の2つの小さなIssueに対する一回の正常系受入であり、一般的な修正品質や他のworkspaceを保証しない。

## D7全体の受入範囲と残る制約

- I1はpure composition、I2はD5 Agent wireのfake-provider隔離検証。I3-A/B/C1/C2-A/C2-B/C3は汎用Git観測・stage・local commit・通常pushをTemp fixtureで検証し、durable checkpoint/recoveryを含む。I4はfake providerと固定fixture commandを使ったmulti-issue isolated recipe。I5-Bは実Agentを含む単一batchの限定実機正常系である。これらの受入範囲をD7全体のformal approvalへ拡張しない。
- I5-A full suiteは8 worker/loadfileで5,052 collected、5,006 passed・19 failed・27 skipped、pytest exit 1。19 failure-only serial実行は15 passed・4 failed・0 skipped、exit 1。後者では5つのimport/path関連と10のWorkflow launch/recovery nodeがpassし、残る4件は既知Console failuresだった。`PYTHONPATH`の差と並列条件が同時に変わったため、元の失敗に対するxdist固有原因は確定していない。既存module-size 46件はbaselineのままである。
- I4 child sourceは63,737 bytesで64 KiB上限に近い。内容hashによる同一path編集検出、外部Git競合の完全排除、atomicなGit snapshotは保証しない。
- I5-Bは専用workspaceとlocal bare remoteのみ。外部remote、credentials/helper、hooks、GitHub、CIは未検証。通常nonforce pushはremote refの厳密CASを提供しない。
- このrunでraw request stateはterminal `succeeded`へ同期されたが、run限定の観測であり、#243全体を閉じない。#242 definition list GET timeout、#243の他のraw v3状態、#221のhistorical readiness原因、#245 v3 tasks/task-events APIはopen課題として継続する。P3-C readiness/GET高速化は保留、D8 UI/MCPも未実施。
- D7 formal designはDRAFT。今回のACCEPTEDは記録したfeature SHA・専用fixture・単一batchのoperational scopeに限る。

## 変更・再実行範囲

本受入では製品コード、運用config/state、既存fixtureを変更していない。開始後の追加POST/GET、retry/replay/recover、追加Agent、サービス再起動、外部remote操作、全pytestは行っていない。raw prompt/final text、token、credentialはこの文書へ含めていない。
