# D7-I3-C2-B: D6 v3 explicit Git stage Workflow接続

- **文書状態:** formal D7 designはDRAFT。I3-C2-Bの`stage_paths`と既存`inspect_index` / `commit_staged`をD6 v3 root/childへ接続し、隔離Git fixtureでstage apply直後のcrash/recoveryを検証した。
- **基点:** `b127c4c99ea856ecec71aa0f52c8178893afd453`（I3-C2-A review済みscope）。
- **関連:** [D7-I0](D7-multi-issue-git-aggregation.md)、[I3-A observation](D7-I3A-git-observation.md)、[I3-B runtime](D7-I3B-git-runtime.md)、[I3-C1 local commit](D7-I3C1-local-commit.md)、[I3-C2-A commit runtime](D7-I3C2A-commit-runtime.md)。
- **実装:** `interpreter.py`、`d6_native_executor.py`、専用`d6_git_stage_runtime.py`、primitive `git_stage.py`。Git runnerのstdin対応、C2-A apply-result型確認、C1 OID binding修正を含む。

## 1. Wireと権限

既存`codexbridge-git`の`observe`、`inspect_index`、`commit_staged` wireとcheckpoint identityは維持し、strict D6 v3 rootまたはpinned child内に次のoperationを追加した。

| Operation | 必須`with` keys | 動作 |
| --- | --- | --- |
| `stage_paths` | `operation`, `branch_ref`, `expected_head`, `index_fingerprint`, `paths` | 空のstaged indexをpreconditionとして、列挙したpathだけを隔離indexへstageするprepareと、sealed差分をGit標準index lock経由で実indexへ適用するapply |

operation/key集合は保存時に検証し、未知key、空/重複/未整列path、path traversal、`.git`配下、任意repo path/commandは拒否する。各値はliteralまたは既存strict jq expression。評価後のref、OID、SHA-256、path配列はprimitiveで再検証する。legacy/v2/CLI/edgeのないstandalone Git leafは引き続き実行できず、既存認証とsaved Workflow実行権限を使用する。OWS schema、MCP Git wire、`observe` / `inspect_index` / `commit_staged`の公開結果やcheckpoint名は変更していない。

## 2. Prepare/apply契約

`git_stage.py`のprepareはC1のworkspace/allowed-root検証、Git redirect環境除去、transport禁止、bounded runner、index parserを再利用する。attached local branch、expected HEAD、index fingerprintを確認し、開始時のstaged setが空であること、競合やin-progress Git operationがないことを確認する。作業treeの指定pathだけをliteral NUL pathspecとして一時index copyへ`git add -A`し、実index/ref/worktreeは変更しない。差分path集合が入力と完全一致し、非選択entryが変わらない場合だけ、path別mode/OIDまたはdeletionを含むsealed receiptを作る。

Stage対象は通常fileの変更・新規・削除で、renameはold/new pathの両方を明示する。directory展開、symlink、gitlink/submodule、sparse/split/conflicted/intent-to-add index、初期staged差分は拒否する。空のstaged indexを要求する理由は、後段のC1 `commit_staged`がindex全体をcommitするためである。未選択のunstaged/untracked内容はstage/applyで書き換えない。

applyはreceipt digest、logical operation/workspace、ref/HEAD、before fingerprintを照合し、before状態ならreceipt内のexact mode/OID/path deltaだけを`git update-index -z --index-info`で適用する。Git標準index lockを使う。after fingerprintとstage path集合が完全一致なら`applied`、同じdeltaが既に反映済みなら`already_applied`を返す。途中状態・別ref/HEAD/index、結果不明は成功に変換せず`precondition_failed`または`unknown`にする。apply後のworktree編集を再stageしない。Gitのindex lock獲得前後にある外部process競合を完全に排除する契約ではない。

## 3. DBOS checkpoint

`d6_git_stage_runtime.py`はprepare/applyを別domain・安定step名のDBOS stepとして実行する。identityはexecution/run/workflow/node/iterationから作り、source/contract/binding/graph、task identity/spec、評価済み引数、workspace/allowed rootsをenvelopeで照合する。同じlogical nodeで引数が変わったとき、別mutation stepを作らずmismatchとして拒否する。prepare receiptとapply後fingerprintをphase境界に結び、checkpoint破損やdigest不一致はGit操作結果を偽造しない。

prepare成功後、applyがindexを更新してapply step output checkpoint前にcrashしたときは、保存済み同一receiptから再開する。indexが既にafter状態なら二度目のstageやworktree再読込をせず`already_applied`としてreconcileする。prepare checkpoint前のcrashでは隔離index上でGit blob objectが増える可能性があるが、実index/refは変えない。新schema/ledger、D5 pure action混入、任意のGit commandは追加していない。

## 4. Isolated Git/native recovery実証

Windows Tempのfixture repositoryでrootが`inspect_index`を行い、その結果をpinned childへ渡した。childは選択fileを`stage_paths`でstageし、stage結果のHEAD/fingerprint/pathを`commit_staged`に接続した。fixtureでは選択tracked fileとliteral pathspec風の`new [literal].txt`、後からのtracked worktree編集、untracked fileを用意した。実運用repository/state、HTTP、remote、実Agent/Codexは使っていない。

test harnessは`apply_prepared_stage`が成功し、実indexがafter fingerprintへ変わった直後、apply step bodyが結果を返す前に`os._exit(86)`を実行した。marker `index-updated-before-apply-step-checkpoint`とTempのstep eventでcrash位置を確認した。最初の実applyは`applied`、recoveryは同じprepared digestで`already_applied`。DBOS operation outputにはchildのstage prepare/applyとcommit prepare/applyの各stepが一つずつあり、rootのinspectは一度だけで、root/childは`SUCCESS`となった。candidate commitはbaseline HEADを親に持ち、選択fileのprepare時blobを含む。後続のworktree編集とuntracked fileは保持され、commitは一つだけ増えた。

raw pytest/fixture dataはTemp `cb-50c8f145`以下に保持し、repositoryへ追加していない。

## 5. 検証

指定locked Temp UV環境`d7i2uv-73cccea0`、`scripts/test_windows.ps1`の逐次・`--no-sync`で検証した。warningにあった`.venv` mismatchはuvが無視し、指定Temp環境を使った。通常の`.venv`、稼働Bridge/Console、運用state/configは変更していない。

| 検証 | 結果 |
| --- | --- |
| C2-B wire/primitive/checkpoint failure・replay tests | `test_workflow_d7_i3c2b_stage_runtime.py -k not native_stage_apply_recovers_before_step_checkpoint_and_commits_prepared_blob`: 22 passed, 1 deselected, 65.58s |
| C2-B native root/child stage→commit、apply直後crash/recovery | `test_native_stage_apply_recovers_before_step_checkpoint_and_commits_prepared_blob`: 1 passed, 35.27s。crash後に同一receiptを`already_applied`として回復 |
| C1 Git primitive + Git MCP互換 + C2-A bool regression | `test_workflow_git_commit.py`, `test_git_tools.py`, `test_apply_result_rejects_non_boolean_ok`を含むfocused run: 39 passed, 1 deselected, 146.71s |
| Ruff check / format check | 対象11 Python filesでAll checks passed / 11 files already formatted |
| `mypy src` | 186 source files、成功 |
| `python -m compileall -q src tests scripts` | 成功 |
| `git diff --check` | 成功 |
| module-size | `scripts/check_python_module_size.py --check`は既存baselineの46 violationsでexit 1。新規production modules 600/715 LOC, 23,296/23,716 bytes、focused test 33,960 bytesはいずれも各threshold以内で、新規違反なし |

pytestのfocused runは`UV_PROJECT_ENVIRONMENT`をlocked Temp environment `d7i2uv-73cccea0`に設定し、`scripts/test_windows.ps1 -PytestArgs @('-q', ...)`で逐次実行した。wrapperは`--locked --no-sync`を使用する。native crash/recovery raw fixtureはTemp `cb-50c8f145`、最後のC2-B unit runはTemp `cb-78887f6d`以下に保持した。追加依存やlockfile変更はない。

最終C2-B focused test commandは次のとおり。最新unit rawはTemp `cb-73fc922b`以下に保持した。

```powershell
.\scripts\test_windows.ps1 -PytestArgs @(
  '-q',
  'tests/test_workflow_d7_i3c2b_stage_runtime.py',
  '-k',
  'not native_stage_apply_recovers_before_step_checkpoint_and_commits_prepared_blob'
)
.\scripts\test_windows.ps1 -PytestArgs @(
  '-q',
  'tests/test_workflow_d7_i3c2b_stage_runtime.py::test_native_stage_apply_recovers_before_step_checkpoint_and_commits_prepared_blob'
)
```

## 6. 制約と次slice

- C2-BはTemp Git fixtureの隔離実証であり、実運用repositoryや実機Workflow executionの受入ではない。
- Git filter/hook/config/executableのsandbox保証はなく、信頼されたlocal repositoryを前提にする。Git index lockは更新時だけatomicで、外部processとの全競合や作業treeのatomic snapshotを保証しない。
- Stage DTOは明示したpath差分のGit証拠であり、Agent報告、test成功、review承認の証明ではない。business policyはWorkflow recipeで判定する。
- 初期staged差分があるrepositoryは拒否される。C1 commitはindex全体を対象とするため、Stage前に明示stageした変更だけをindexへ置く必要がある。
- I3-C3 push、I4 multi-issue縦断、I5限定実機受入、D8は未実施。formal D7 designはDRAFTのまま。
