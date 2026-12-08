# D7-I3-C1: Local staged commit primitive（隔離実証）

- **文書状態:** D7 formal designはDRAFT。I3-C1の同期primitiveとprepare/apply契約をTemp Git fixtureで検証した。Workflow runtime接続、stage操作、pushは未実施。
- **基点:** `4ca4d7b73c0c03b37eef71270ff0981ead4d3a8a`（受入済みI3-B）。
- **関連:** [D7-I0](D7-multi-issue-git-aggregation.md)、[I3-A observation](D7-I3A-git-observation.md)、[I3-B runtime](D7-I3B-git-runtime.md)。
- **実装:** `src/codex_bridge/workflows/git_commit.py`。既存MCP Git toolのwire/動作は変更しない。

## 1. 境界とAPI

I3-C1は、呼出元が検証済みとした`workspace_root`と`allowed_roots`を受け取り、現在のindexに明示的にstageされている内容を一つのlocal commit candidateに固定する同期primitiveである。Workflow inputからrepo pathを選ばせず、任意command、shell、remote、branch作成、checkout、reset、clean、`git add`、自動stageを提供しない。Git観測で使うI3-Aのcanonical exact-root/allowed-root、redirect環境変数の除去、bounded runnerを再利用する。mutation runnerには`GIT_NO_LAZY_FETCH=1`、`GIT_ALLOW_PROTOCOL=""`、`GIT_NO_REPLACE_OBJECTS=1`を設定する。既存MCP向け`git_status`/`git_diff`のwire・semanticsは変更していない。

公開対象ではない内部関数は以下のとおり。

- `inspect_staged_index(workspace_root, allowed_roots=...)`: attached full branch ref、HEAD、index fingerprint、staged/unstaged/untracked/conflicted path一覧を返す。I3-A observation DTO v1は変更せず、index evidenceは別DTOとした。
- `prepare_staged_commit(..., operation_identity_digest, branch_ref, expected_head, index_fingerprint, staged_paths, message)`: 全preconditionを照合し、refを動かさずcandidate receiptを返す。
- `apply_prepared_commit(prepared, workspace_root, ..., operation_identity_digest)`: sealed receipt・workspace・Git object evidence・現在のindex/refを再検証し、full branch refをCAS更新する。

成功prepared receiptはversion 1、`status=prepared`、`operation=commit_staged`、workspace/operation identity digest、full `refs/heads/...`、expected HEAD、index fingerprint、厳密なstaged path list、tree/candidate OID、commit message digest、canonical domain-separated `prepared_digest`を含む。message本文、author/committer email、絶対pathを返さない。resultは既存64 KiB output上限内とする。Failure DTOは固定reasonだけを返す。

Index fingerprintは`git ls-files --stage -z`の厳密parse済みentry bytesにdomain-separated SHA-256を適用したもの。mode、blob OID、stage番号、pathを結び付け、path単位一覧だけで内容を確定したとは扱わない。staged path listは`git status --porcelain=v1 -z --no-renames`と`git diff --cached --name-only -z --no-renames`の整合を確認する。renameは旧pathの削除と新pathの追加として両方記録する。

## 2. Prepare/applyと耐久実行契約

### Prepare

1. exact workspace、現在のattached branch ref/HEAD、進行中merge/rebase/cherry-pick/revert/bisect等のmarker、conflict、index fingerprint、staged path集合を確認する。detached/unborn、bare/nonrepo、split indexは拒否する。
2. `branch_ref`は現在のsymbolic HEADが指す完全な`refs/heads/...`と一致し、`expected_head`は完全40/64 hex OID、index fingerprintは完全SHA-256、staged path listは厳密な相対path集合でなければならない。許可path集合はstage済み集合と完全一致する。空commitを拒否する。
3. 現行Git indexを短い一意のOS Temp directoryへコピーし、その`GIT_INDEX_FILE`だけで`git write-tree`を実行する。real indexには`add`/`reset`/write-treeを実行せず、Temp indexに対するGitのcache-tree更新はTemp終了時に破棄する。split indexは共有indexとの一貫したコピーを保証できないためunsupportedとする。
4. `git commit-tree <tree> -p <expected_head> -F <temp-message-file>`でunreachable candidate commitを生成する。messageは明示UTF-8文字列のUTF-8 bytesそのもの（末尾改行を含む）を使い、NUL、空文字、96 KiB超を拒否する。`commit-tree`に固定file pathで渡すためoption injectionはしない。通常の`GIT_AUTHOR_IDENT`/`GIT_COMMITTER_IDENT`とGit設定を使い、ユーザー設定を変更しない。
5. commitのparent/tree/message digestを読み戻し、HEAD/branch/index/staged pathsが前後で同一であることを再確認してからprepared receiptを返す。prepareでobject databaseにtree/commit objectが増えることは明示副作用だが、branch ref・real index・worktreeは変更しない。checkpoint前crashが別のcandidate objectを残すことはあり得るがrefは動かない。

`commit.gpgsign=true`とUTF-8以外の`i18n.commitEncoding`は`unsupported`で拒否する。plumbingの`commit-tree`は通常の`git commit` porcelain hooksや署名処理を実行しない。署名必須repositoryをunsignedへ黙って切り替えない。`update-ref`のreference-transaction hookはGit標準どおり有効であり、hooksを無効化しない。

### Apply

Applyはprepared digest、operation identity、同一workspace、branch/expected HEAD、candidate objectのparent/tree/messageを再検証する。まだ未適用なら現在のindex fingerprint/staged setと一時indexから作るtreeがprepared値に一致することを確認し、`git update-ref --no-deref <full-current-branch-ref> <candidate_oid> <expected_head>`を一度だけ実行する。強制更新、別ref、別candidate生成、rollbackは行わない。

- CAS成功後はbranch/HEADがcandidateを指し、candidateのparent/tree/message digestが一致する場合のみ`applied`。
- 応答timeout/CAS失敗後にbranch/HEADとcandidate objectを読み直し、同じbranchが同じcandidateを指しevidenceが一致すれば`already_applied`としてreconcileする。既に適用済みならその後indexが変化していてもindexを触らず、同一commitを返す。
- refがexpected HEADのままならtimeoutは`unknown`、明確なprecondition/CAS不成立は`precondition_failed`。他のHEAD/branch、digest不一致、candidate不在・不整合は失敗し、同一呼出しで盲目的に再prepareしない。
- `update-ref`前の一時index再作成や再確認でstateが変わったらapplyを中止する。作業treeを巻き戻さない。

I3-C2のdurable contractではprepare結果を専用DBOS stepで先にcheckpointし、そのsealed candidateを後続の別apply stepへ渡す。source/contract/binding/graph、run/workflow、node pointer、D5 iteration、評価済みargs digest等のruntime identityはC2が既存v3 step identityへ結び付ける。apply stepのcheckpoint前にcrashした場合も同じprepared candidateだけを再適用・reconcileし、新しいcandidateは作らない。mutationをI3-B read-only observation stepへ混ぜず、schema/ledgerを増やさない。I3-C1自体はDBOS checkpointを作らず、C2 wireも有効化していない。

## 3. 隔離検証

Windows native、Python 3.14、locked Temp uv environment `d7i2uv-73cccea0`、`scripts/test_windows.ps1`の`--no-sync`実行、逐次pytest、basetemp `cb-c61954d7`で以下を実行した。

```powershell
$env:UV_PROJECT_ENVIRONMENT = '<locked Temp environment>'
scripts/test_windows.ps1 -PytestArgs @(
  '-q',
  'tests/test_workflow_git_commit.py',
  'tests/test_workflow_git_observation.py',
  'tests/test_git_tools.py'
)
```

結果: **47 passed、pytest exit 0、122.44秒**。専用の新規test moduleは14件であり、残り33件は既存I3-A/MCP Git tool suiteである。C1 testは全てTemp repoでのみ`git init/add/commit/update-ref`を実行した。

| 検証 | 結果 |
| --- | --- |
| current indexからprepare、ref/real index/worktree不変、candidate parent/tree/messageを独立readback | pass。実Git commit messageのUTF-8 bytesと末尾改行を確認 |
| stage/unstage同一file、untracked、rename old/new、Unicode/空白/記号path | pass。commitにstaged snapshotだけを含め、unstaged/untracked bytesを保持 |
| staged set / index fingerprint不一致、receipt digest改ざん、apply前index変更 | pass、ref更新なし |
| update-ref CAS競合、update-ref後応答timeout、更新前timeout | pass。競合を上書きせず、exact candidate再readでのみreconcileし、曖昧時に再試行しない |
| apply同一receipt再実行・適用後index変更 | pass。`already_applied`、commit数不増、index bytes不変 |
| detached/unborn/in-progress marker、intent-to-add、signing必須、split index | pass、明示error |
| GIT_DIR redirect、protocol/lazy-fetch/replacement制限 | pass。対象repo以外のrefは不変 |

Temp basetempは`cb-f9a87fc8`に保持した。実運用repository、remote、production API/state、実Agent/Codex、Workflow runtime/DBOSは使用していない。

## 4. Static checks

- `ruff check src/codex_bridge/workflows/git_commit.py tests/test_workflow_git_commit.py`: pass。
- `ruff format --check` on the same two Python files: pass。
- `mypy src`: **183 source files pass**。
- `python -m compileall -q src tests scripts`: pass。
- `git diff --check`: 対象差分でpass。
- `python scripts/check_python_module_size.py --report`: exit 1。既存46 findings（既存module-size baseline）のみ。今回の新規production moduleは860 LOC/32,031 bytes、test moduleは19,588 bytesで各上限内、新規findingなし。既存findingは修正していない。

I3-B証跡のstatic checksは同じcloseout記録に基づき追記した。Ruff check/formatは当時の15 changed Python filesでpass、`mypy src`は182 source filesでpass、compileallとdiff checkもpassした。module-size reportは既存46 findingsのみで、新I3-B filesの違反はなかった。

## 5. 制約と次スライス

- real indexをTempへcopyしたfingerprint確認とref CASは、外部processとの完全なatomic snapshot/排他を作らない。final index/branch checkと`update-ref`の間のindex変更やsymbolic HEAD切替、Git object replacement等の同時repo操作を一般にロックしない。refのexpected-old CASのみがatomic。専用checkoutで逐次運用する前提であり、同一checkoutを同時操作するworkflow間のdistributed lockではない。
- Git executable/config/repository/hooksは信頼済みを前提とし、OS sandboxではない。`GIT_ALLOW_PROTOCOL`はGit transportを止めるが、任意hook/filter/processのsandbox保証をしない。
- `commit-tree`ではporcelain pre-commit/commit-msg hooksと署名を実行しない。recipeがtest/review/evidence policyとcommit前条件を明示する。Reference-transaction hookは引き続き動作する。
- I3-C1はstage操作、D6 node/wire、DBOS step、standalone Git-only root、push/remoteを実装していない。I3-C2でverified v3 authority、prepare/apply別checkpoint、同一workspaceの明示stage契約を接続設計し、I3-C3でremote expected OID/leaseを使うpush/reconciliationを別設計する。

formal D7 designはDRAFTのままとする。I3-C1はlocal primitiveのisolated evidenceであり、GitHub/remoteへのcommit/push、Agent報告との整合、I4 business policyの受入ではない。
