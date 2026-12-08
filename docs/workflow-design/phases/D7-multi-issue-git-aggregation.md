# D7-I0: 複数IssueのWorkflow集約とGit連携（DRAFT）

- **文書状態:** D7 formal design DRAFT。I0–I4の設計・隔離実証に加え、I5-A準備/回帰とI5-Bの単一batch限定実機受入を記録する。今回の限定operational scopeは受入済みであり、formal D7 design全体や一般的なrolloutの承認ではない。
- **基点:** `b67441b5102a0c348028754e6341e643561cfa86`（P5-B document PR #246 merge後のdev）
- **前提:** [基本仕様](../requirements.md)、[現行実装とターゲット構成](../architecture.md)、D4/D5の単一Issue相当recipe、D6のpinned child Workflow契約。
- **I1証跡・recipe:** [D7-I1 pure composition](d7-i1-multi-issue-pure-recipe/README.md)
- **I2証跡・recipe:** [D7-I2 Agent repair composition](d7-i2-multi-issue-agent-recipe/README.md)
- **I3-A証跡:** [汎用Git read-only observation](D7-I3A-git-observation.md)
- **I3-B証跡:** [D6 v3 Git observation runtime](D7-I3B-git-runtime.md)
- **I3-C1証跡:** [local commit primitiveとprepare/apply契約](D7-I3C1-local-commit.md)
- **I3-C2-A証跡:** [D6 v3 commit runtimeとcrash/recovery](D7-I3C2A-commit-runtime.md)
- **I3-C2-B証跡:** [D6 v3 explicit stage runtimeとcrash/recovery](D7-I3C2B-stage-runtime.md)
- **I3-C3証跡:** [D6 v3 ordinary push runtimeとcrash/recovery](D7-I3C3-push-runtime.md)
- **I4 recipe/evidence:** [multi-issue Agent+Git参照recipe](d7-i4-multi-issue-git-recipe/README.md) / [isolated acceptance](d7-i4-multi-issue-git-recipe/acceptance-evidence.md)
- **I5-A preparation/evidence:** [実機受入準備・統合前回帰](D7-I5-operational-acceptance-preparation.md)
- **I5-B operational evidence:** [実機限定受入証跡](D7-I5-operational-acceptance-evidence.md)

## 1. 目的と境界

D7は、対応付け済みの複数Issue入力を順序どおりに処理し、単一Issue用repair Workflowを静的pinned childとして呼び出し、batch結果を集約する参照recipeと、必要な汎用Git連携を扱う。

方針は **Policy = Workflow、Mechanism = Bridge**。Issue固有の業務判定、attempt専用製品型、固定回数をコアruntimeへ追加せず、既存のtyped input/output contract、D5構造化loop、D6 child、variable scope、DBOS receipt/replayを組み合わせる。GitHub Issueの取得・更新は入力提供側の責務であり、D7入口では対応付け済みのordered inputを受け取る。

この記録はformal D1–D6 designの承認を意味しない。P5-Bの実運用受入範囲も変更しない。I1は決定的なfixture verdictを使うpure recipeの隔離実証で、実Agent/Codex、Git変更、運用stateや稼働workerを使わない。D8のUI/MCP、#245のv3 tasks/task-events read API、#242のdefinition一覧GET timeout、#243のraw v3 running候補、#221の歴史的readiness原因は別工程である。

## 2. 入力・child・結果契約

### Batch root input

root inputは非空の順序付き`issues`配列と明示的なbatch共通`max_attempts`を持つ。各Issue itemは安定一意の`issue_id`、`repair_request`、`repair_design`、非空の`acceptance_criteria`を持つ。`max_attempts`は既存D5契約に合わせてbatch単位で指定し、子ごとに同じ上限を渡す。追加のD7専用global capは設けず、D1/D6の既存runtime resource limitsを適用する。既存D1のinput/value制約とserialized output上限64 KiBも適用し、rootには集約に必要な小さな結果・findingsだけを返す。childの大きなreportを全複製しない。

I1では、判定を決定的に再現する`fixture_attempts`配列を各Issueへ加える。これはI1専用fixture入力であり、後続のAgent repair recipeの業務入力や製品のIssue/Attempt型ではない。空batch、欠落・不正な`max_attempts`等のcontract違反は開始前に拒否する。異なるobject同士の重複`issue_id`はJSON Schemaの`uniqueItems`だけでは検出できないため、rootのpure jq preflightでID集合を確認する。fixture配列が`max_attempts`より短い場合もpreflightで`INVALID_INPUT`とし、childを呼び出さない。

I1の正確なinput/output schemaとvariable declarationsは[保存済みroot/child contract](d7-i1-multi-issue-pure-recipe/README.md#contracts)が正本である。schema内の`fixture_attempts`はI1に限る。

### Single-Issue child

rootのFor loopは入力順に1 itemずつ処理する。child definition IDとrevisionはroot YAMLに固定し、実行時にlatest revisionへ解決し直さない。childへは現在のIssue、共通`max_attempts`、repair/verification/reviewのAgent設定を渡す。childは既存D5 Repeat-Untilでattemptを有界実行する。

- `OK`はそのIssueを`ACCEPTED`にする。
- `NG`は同じchild/Issue内の`ng_attempt_findings`へattempt番号付きで保持して次attemptへ進む。
- 上限まで`NG`なら`REJECTED`。
- `UNKNOWN`はその時点でchildを終了し、同じ論理処理を再送・追加attemptしない。
- child runtime failure、reconciliation、invalid receiptは既存D6 runtime状態として扱い、成功outputや偽のbusiness `UNKNOWN` receiptを生成しない。有効なchild outputとして`UNKNOWN`が返った場合のみbatch集約を継続する。

childのworkflow-scoped変数はchild executionごとに分離する。attempt固有値はloop body scopeに保存し、別Issueの修正所見を共有しない。

### Batch結果

childの有効なreturn receiptをroot variableの`issue_results`へ一度だけappendする。既存D6 invocation identityとDBOS replayで同一logical append/child callの重複を避ける。結果は入力順で、各Issueの`issue_id`、attempt count、business status、loop termination、直近verdict/findings、同一IssueのNG findingsを持つ。

childが`ACCEPTED`なら次のIssueへ進む。`REJECTED`または`UNKNOWN`ならForをbreakし、後続suffixは入力順を保った`NOT_STARTED`、`attempt_count=0`として出力する。suffixは実行済みrun/child/receiptとして記録しない。集約結果はreceived/started/accepted/rejected/unknown/not_started counts、stop issue/reason、batch business statusを含む。`ACCEPTED`/`REJECTED`/`UNKNOWN`/`INVALID_INPUT`はbusiness statusであり、DBOS workflowの`SUCCESS`/`ERROR`と区別する。

I1ではroot結果projectionを`do`末尾のpure `set`で作り、`output`はその値を返す。`/output`の`workflow_output` projectionを使わない。隔離実行でこの形式のD5 scope planが当該projectionを扱わないことを確認したためである。

## 3. D7実装スライス

| Slice | 状態 | 実施範囲と受入境界 |
| --- | --- | --- |
| **I0** | 文書化済み / formal DRAFT | 参照recipeのwire、input/output、state/stop/replay、slice境界を記録。formal D7 design全体の承認ではない。 |
| **I1** | isolated scope受入済み | Pure fixture verdictによるroot For + pinned child Repeat-Until、集計・stop/replayを検証。実AgentとGit mutationなし。[I1 evidence](d7-i1-multi-issue-pure-recipe/README.md)。 |
| **I2** | isolated scope受入済み | D5単一Issue repair loopとD4/D5 Agent wireをfake providerで検証。実Agent、独立test実行、Git証跡の検証ではない。[I2 evidence](d7-i2-multi-issue-agent-recipe/README.md)。 |
| **I3-A** | primitive/wire受入済み | Generic read-only Git observation DTOとprimitiveをTemp repositoryで検証。Workflow runtimeには未接続。[I3-A evidence](D7-I3A-git-observation.md)。 |
| **I3-B** | isolated scope受入済み | Observe wireをverified D6 v3 root/childへ接続し、DBOS durable step/checkpoint replayを検証。実運用Git/APIなし。[I3-B evidence](D7-I3B-git-runtime.md)。 |
| **I3-C1** | isolated scope受入済み | Explicitly staged indexからlocal commit candidate prepareとbranch ref CAS applyを検証。C1時点ではWorkflow runtime未接続。[I3-C1 evidence](D7-I3C1-local-commit.md)。 |
| **I3-C2-A** | isolated scope受入済み | `inspect_index` / `commit_staged`をverified D6 v3 root/childへ接続し、prepare/apply分割とcrash recoveryを検証。[I3-C2-A evidence](D7-I3C2A-commit-runtime.md)。 |
| **I3-C2-B** | isolated scope受入済み | `stage_paths`から`commit_staged`を接続し、既存index保護とapply前crash recoveryを検証。[I3-C2-B evidence](D7-I3C2B-stage-runtime.md)。 |
| **I3-C3** | isolated scope受入済み | Explicit ordinary nonforce pushとcheckpoint前crash recoveryをTemp local bare remoteで検証。厳密remote CASなし。[I3-C3 evidence](D7-I3C3-push-runtime.md)。 |
| **I4** | isolated scope受入済み | Fake provider・固定fixture verification・read-only Git review・local bare remoteでmulti-issue accepted/UNKNOWN stopを検証。実Agent/外部remoteなし。[I4 evidence](d7-i4-multi-issue-git-recipe/acceptance-evidence.md)。 |
| **I5-A** | 準備/回帰記録済み | Full suiteはexit 1。failure-only serialは15 pass・4既知Console failでexit 1、parallelと`PYTHONPATH`原因は未分離。[I5-A evidence](D7-I5-operational-acceptance-preparation.md)。 |
| **I5-B** | 今回の限定operational scope受入済み | 一度のsaved batchで実Agent、2 Issue accepted、independent unittest 4/4、exact commit chainとlocal bare remote readbackを確認。一般rollout/外部remote/formal design全体の承認ではない。[I5-B evidence](D7-I5-operational-acceptance-evidence.md)。 |

全sliceで新しいgeneric DBOS mechanism、schema migration、Issue専用core node、固定business判定を先取りしない。既存機能で実現できない場合は既存runtimeと失敗境界を特定し、必要な最小修正を別レビュー可能な変更として提案する。

## 4. I1の隔離証跡と残件

I1はchildを先に固定revisionとして登録し、rootがその正確なdefinition ID/revisionを呼ぶ構成を検証した。2 Issue all-accepted（A: NG→OK、B: OK）、REJECTED/UNKNOWNでのsuffix停止、重複ID・短いfixtureのpreflight、output/receipt/variable scope、same-request replay、およびcompleted native runの代表recoverをTemp隔離stateで確認した。テストと結果の詳細は[I1 evidence](d7-i1-multi-issue-pure-recipe/README.md)に記録する。

I1では実Agent/Codex、実Git連携・mutation、GitHub Issue API、実運用Bridge/worker/state、production POST/GETを使っていない。I2はD5 Agent wireとtyped child receiptsをfake providerで確認しただけで、test commandやGit diffを実行していない。I3-Aのread-only primitiveは[I3-A evidence](D7-I3A-git-observation.md)、verified D6 v3 runtime接続・DBOS checkpoint replayは[I3-B evidence](D7-I3B-git-runtime.md)に記録した。I3-Bも隔離native Git fixtureとfake-free D6 runtimeに限り、実運用Git、Agent/Codex、production API/stateは使っていない。I3-C1ではTemp fixture内だけでlocal candidate prepare/ref CASを実証し、I3-C2-Aではroot `inspect_index`からchild `commit_staged`へつなぐ隔離native crash/recoveryを実証した。I3-C2-Bではroot `inspect_index`からchild `stage_paths`、続いて`commit_staged`へ接続し、Git Temp fixture内で明示stageとDBOS apply前crash/recoveryを実証した。I3-C3ではTemp local bare remoteだけを使い、rootからpinned childの`push_commit`へ接続して通常push後・apply checkpoint前crashをrecoverし、exact remote refのreadbackと同一candidateのalready-appliedを実証した。I4ではI2のD5 Agent wireとGit observe/stage/local commit/ordinary pushを一つの参照recipeに合成し、fake provider・固定fixture verification・read-only Git review・Temp bare remoteで2 Issue accepted batchとunauthorized-path stopを確認した。[I4 evidence](d7-i4-multi-issue-git-recipe/acceptance-evidence.md)を参照。I5-Bでは保存済みroot/child revisionから一度だけ実行した2 Issue batchがbusiness `ACCEPTED`となり、2 child receipt、6 successful Agent invocations、独立4-test pass、二段commit chain、local bare remoteの最終refを確認した。詳細と境界は[I5-B evidence](D7-I5-operational-acceptance-evidence.md)に記録する。この受入は一回の正常系と専用fixtureに限り、外部remote/credentials/hooks/GitHub、一般rollout、formal D7 design全体を承認しない。

### I5-B受入と残る制約

I5-Bの受入対象は、記録したcode SHAでの単一operator-run batchである。raw requestとauthoritative projectionはともに`succeeded`、workerは`completed`/exit 0、DBOS rootと2 childは`SUCCESS`、business resultは2 Issue各1 attemptの`ACCEPTED`だった。I5-A full suiteは5,052件収集、5,006 passed・19 failed・27 skippedでexit 1。failure-only serial実行は19件中15 passed・4 failed・0 skipped、exit 1であり、4件は既知Console failuresだった。並列条件とchild process用`PYTHONPATH`が同時に変わったため、元のfailure群のxdist固有原因は未確定。既存module-size 46件はbaselineのままである。

I4 child sourceは63,737 bytesで64 KiB上限に近い。外部remote/credential helper/hooks/GitHubは未検証で、通常nonforce pushは厳密remote CASを提供しない。#242 definition list GET timeout、#243の他のraw v3状態、#221の歴史的readiness原因、#245 v3 tasks/task-events APIは別のopen課題として継続する。I5-Bのterminal同期観測は当該runのみであり、#243全体の完了ではない。P3-C readiness/GET高速化は保留、D8 UI/MCPは未実施。D7 formal design statusは引き続きDRAFTである。
