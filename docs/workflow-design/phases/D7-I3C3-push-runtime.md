# D7-I3-C3: D6 v3 ordinary Git push runtime (isolated evidence)

- **文書状態:** D7 formal designはDRAFT。I3-C3の明示的な通常pushとDBOS apply checkpoint前crash/recoveryをTemp fixtureで検証する。
- **基点:** `006a602494ad8ad03b4233bded26d0a1a8084ba4`（I3-C2-B受入commit）。
- **実装・証跡commit:** 本文書を含むI3-C3 commit。
- **範囲:** `push_commit` primitiveとverified D6 v3 root/child connection。I4 recipe、外部remote、GitHub API、I5実運用受入は含まない。
- **実行環境:** Windows native、locked Temp uv環境`d7i2uv-73cccea0`、`scripts/test_windows.ps1`の`--locked --no-sync`、逐次pytest、短い一意のTemp basetemp。既存`.venv`や稼働Bridge/Console/workerは使わない。

## 1. Wireと状態DTO

Workflow wireは既存call target `codexbridge-git`に追加し、以下の5 keyに限定した。

```yaml
- push-commit:
    call: codexbridge-git
    with:
      operation: push_commit
      remote: origin
      branch_ref: refs/heads/main
      expected_head: "<local commit full OID>"
      expected_remote_head: "<expected remote full OID>" # またはnullで未作成branchを要求
```

全key必須。operationはliteral固定、他の値はliteralまたは既存strict jq式。保存時に未知key、URL/任意command/repo path、option風remote、branch式以外のrevision指定を拒否する。評価後もremote名、完全OID、`refs/heads/...`をprimitiveで検証する。`branch_ref`はattached local branchと一致し、同じremote destination refを指定する。

primitiveのprepare成功DTOはversion 1のsealed receiptであり、operation/workspace identity、remote名、解決済みremote URL digest、branch、local/remote expected OID、observed remote OID、candidate OID、receipt digestを含む。URL本文、credential、絶対path、Gitの生出力はDTOへ含めない。prepare失敗は固定reasonの`precondition_failed`または`unknown` DTOとなる。apply成功DTOにはcandidate、remote、branch、previous remote OID、operation identity、prepared digestを含める。失敗DTOは固定reasonだけを返し、DBOS checkpoint破損はruntime errorとして扱う。

existing `observe` / `inspect_index` / `stage_paths` / `commit_staged` wire・MCP Git tool・OWS公式schemaは変更しない。D6 opt-inのverified v3 rootとpinned child graph内でだけ実行し、legacy/v2とstandalone Git-only startは既存どおり拒否される。既存saved Workflowの実行権限を使い、新しいapproval flagやUIは追加しない。

## 2. Primitiveとremote状態契約

`git_push.py`はC1/C2のworkspace authority、repo root一致、redirect環境除去、bounded subprocessを再利用する。local read用はGit transportを無効にし、`ls-remote`/pushだけ`file`, `https`, `ssh`を許可する。remoteはrepositoryに登録済みの保守的な名前を受け、fetch URLとpush URLが各1件かつ一致することを確認する。mirror、複数URL、push optionsはunsupported。Git credential helper、SSH設定、pre-push hookを尊重し、対話promptは無効にする。

prepareはlocal branch/HEAD/candidate、remote設定、remote対象refを読み、`expected_remote_head`とactual OIDを一致させる。既存remote OIDがcandidateの祖先としてlocal object databaseに存在しない場合はfetchや自動統合をせず拒否する。prepareではremote refを更新しない。

applyはprepared receipt/workspace/remote URL digest/local branch/HEAD/candidateを再確認し、remote refを再読込する。candidateがすでにexact refにある場合は`already_applied`として返す。remoteがprepare時に観測したexpected値のままなら、固定のsingle-refspec `git push --porcelain --no-follow-tags --recurse-submodules=no -- <remote> <candidate_oid>:<branch_ref>`を一度実行し、exit codeだけでは成功扱いせず`ls-remote`でexact refをreadbackする。応答喪失後もcandidate OIDがexact matchした場合だけreadback成功とし、同じcandidateの再適用は二重pushしない。

pushは通常のnonforce Git pushであり、force/force-with-lease、branch/tag作成、merge/reset/checkout、stage/add、任意refspecを呼ばない。staged/unstaged/untracked contentはprimitiveが直接変更しない。Gitのtracking refやpre-push hook等の通常動作は起こり得る。

`ls-remote`のpreflightとpush server advertisementの間にremoteが変化するraceについて、厳密なremote CASは保証しない。Git自身のfast-forward/ref update checkを使い、非fast-forwardをforceで回避しない。remoteのABA、同時push、credential/helper/hook/remote configやGit executableをOS sandboxで隔離する保証もない。trust済みrepository/configと同一checkoutを逐次操作する前提である。post-push readbackが失敗した場合は結果を`unknown`に保つ。GitHub Issue/PR/CIは操作しない。

## 3. DBOS prepare/apply durability

`d6_git_push_runtime.py`はprepareとapplyを別domain・安定step名のDBOS stepとして実行する。identityはexecution/run/workflow/node/iterationから作り、source/contract/binding/graph、task spec/identity、評価済みargs、workspace/allowed roots digestをenvelopeで照合する。同一logical nodeの引数違いは別push stepを生成せずcheckpoint mismatchとして拒否する。

prepareの成功receiptがDBOSに確定してからapplyを呼ぶ。apply前にreceiptと評価済みargsを照合し、primitiveでもremote/local preconditionを再確認する。applyがremote refを更新した後、apply step output checkpointより前にhard crashしたcaseでは、recoveryが同一prepare receiptを再利用してremote refをfresh readする。exact candidateが既にあるためpush commandを再発行せず`already_applied`を返す。durableな`unknown`結果が確定した後は同一logical operationのretryで過去結果を返し、別candidateを作らない。既存DBOS schema/ledger/retry policyは変更しない。

## 4. Temp bare-remote実証とテスト

すべてのpushはOS Temp下の専用fixture repositoryとlocal bare remoteに限定した。実運用repo、既存remote、ネットワーク、Bridge API、Agent/Codexは使っていない。fixtureはnormal fast-forward、null expected OIDによる新規branch、expected mismatch、remote divergence（remote OIDがlocal object databaseにない場合を含む）、push URL不一致/remote URL変更、mirror/push options/unsafe remote拒否、local HEAD変更、timeout後readback、再適用を確認する。prepareではremote refを変えず、通常pushは指定のexact remote branchだけを更新し、local HEAD/index/worktreeと他remote refを保持する。

native D6 fixtureはrootからpinned childの`push_commit`を実行する。harnessは`apply_prepared_push`がremote exact refのreadback成功を得た直後、apply DBOS step bodyが戻る前に`os._exit(86)`する。recover時はprepare receiptが再生成されず、同じcandidateのreadbackでapplyが`already_applied`になる。step eventとbare remote refを独立確認し、push commandは1回、prepare stepは1回、apply bodyは最初のapplyとrecoveryの2回、root/child DBOSは`SUCCESS`となる。remoteには指定branch一つだけが存在する。

最終focused検証はWindows native、逐次、次のコマンドで実行した。wrapperが生成した45文字の専用basetempは保持している。

```powershell
$env:UV_PROJECT_ENVIRONMENT='C:\Users\weito\AppData\Local\Temp\d7i2uv-73cccea0'
$env:QT_QPA_PLATFORM='offscreen'
$env:PYTHONUTF8='1'
& .\scripts\test_windows.ps1 -PytestArgs @(
  '-q',
  'tests/test_workflow_d7_i3c3_push_runtime.py',
  'tests/test_workflow_git_push.py',
  'tests/test_git_tools.py'
)
```

結果は**27 passed, exit 0, 66.32秒**。raw pytest artifactsは`C:\Users\weito\AppData\Local\Temp\cb-39d148e4`に保持した。追加のC2互換確認として、C2-A commit apply前crash/recoveryとC2-B stage apply前crash/recoveryのnative testを各1回実行し、**2 passed, exit 0, 63.22秒**だった（basetemp `cb-1458320e`）。

| 検証 | 結果 |
| --- | --- |
| Push primitive / D6 wire・DBOS envelope・root-child crash recovery / Existing Git MCP compatibility | 上記3 test module、**27 passed** |
| C2-A/B native recovery compatibility | 対象2 test、**2 passed** |
| `ruff check` 対象8 Python files | pass |
| `ruff format --check` 対象8 Python files | pass（8 files already formatted） |
| `mypy src` | pass（188 source files） |
| `python -m compileall -q src tests scripts` | pass |
| `scripts/check_python_module_size.py --check` | exit 1、既存の46件を再確認。新規module/testに違反なし。既存違反対象の`interpreter.py`は今回のwire追加により3,790→3,861 LOC（153,826→156,610 bytes） |
| `git diff --check` | pass |

pytest raw fixtureと一時bare remoteはTemp basetemp以下に保持し、repositoryへcommitしない。

## 5. 残る範囲

- Fixture結果はD6 v3のisolated local remote execution/recovery実証であり、外部remote/credential/helper/remote hookの実機受入ではない。
- remote preflightと通常pushの間の厳密なexpected-OID CASはない。Gitのnonforce更新保護に依存する。
- standalone Git-only root、D7-I4 multi-issue policy/Agent報告とGit証跡の合成、I5限定実機受入、D8 UI/MCPは未実施。
- existing task/task-event projectionのv3 read対応は#245、definition一覧GET timeoutは#242、raw v3 running candidateは#243で別追跡する。
- formal D7 designはDRAFTのまま。
