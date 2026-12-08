# D7-I4: 複数Issue Agent + Git参照recipe

- **状態:** I4の隔離縦断を検証済み。D7 formal designはDRAFT、実機I5は未実施。
- **実装基点:** `77d62f43a125e07a2f2a16fbc0b6465c38911154`（D7-I3-C3受入後）
- **D7設計:** [複数Issue Workflow集約とGit連携](../D7-multi-issue-git-aggregation.md)
- **証跡:** [I4 isolated acceptance](acceptance-evidence.md)
- **元recipe:** [D5-I5 repair loop](../d5-i5-repair-loop-recipe/README.md)、[D7-I2 Agent repair child](../d7-i2-multi-issue-agent-recipe/README.md)

## 構成

- `root.yaml` / `root-contract.json`: 入力順のFor、重複IDの事前検査、clean Git start、pinned childの一回呼び出し、結果append、非ACCEPTED時のsuffix停止、batch-level push。
- `child.yaml` / `child-contract.json`: I2のD5 Agent wireを維持し、Git observation→repair/verification/review→明示stage→local commit→readbackを1 Issue単位に合成する。
- `input-*.example.json`: all-accepted、rejected/unknown stop、unauthorized path、duplicate ID。
- `tests/test_workflow_d7_i4_recipe.py`: schema/definition、実際のrecipe jq gate・状態集約のfocused test。
- `tests/test_workflow_d7_i4_native_recipe.py`: local bare remoteと隔離D6 native DBOS root/childの2つの縦断case。
- `tests/d7_i4_fake_agent.py`: test専用fake provider。許可fixture fileを決定的に編集し、固定検証commandを実行し、read-only Git reviewを行う。
- `tests/d7_i4_verify_fixture.py`: fake verificationが許可する固定fixture command。Agent promptから任意shell commandを実行しない。

## Inputとpolicy

rootはI2の順序付き`issues`、uniqueな`issue_id`、`max_attempts`、Agent settingsを継承する。各IssueはD5-I5のrepair/design/acceptance/expected change/fixture/allowed file/command ID/command/diff commandを持ち、commit messageを明示する。追加のGit policy inputは`expected_branch_ref`、`expected_initial_head`、`push_enabled`、およびpush有効時の`remote`と`expected_remote_head`である。push無効時はremote情報をnullにする。

初期のbranch/HEADを照合し、rootはこの参照recipeのpolicyとしてclean worktree/indexを要求する。条件不一致や初期Git observationの不確定は`UNKNOWN`、started count 0、全Issue `NOT_STARTED`となる。recipeは既存のdirtyなworkspaceを変更・cleanupしない。GitHub Issue/PR API、branch作成、checkout自動化は含まない。

各Issue childは同じworkspace上で逐次実行され、開始時のHEADを明示的に受け取る。repair後はobservationからtracked/untracked/staged/unstaged path集合を集約し、Agent reportと合わせて許可範囲を確認する。許可外変更、HEAD移動、staging/conflict、観測不成立は`UNKNOWN`として、そのIssueの検証・review・attemptおよび後続Issueを起動しない。Agent reportは自己申告であり、Git観測とは別の証拠である。attemptごとのNG findingsは同じchild内だけでcarryし、D4/D5のreport schema、machine/review/combined判定と運用上のUNKNOWN優先を維持する。

combined `OK`の後に限り、直近の実測path setを`stage_paths`へ渡し、`commit_staged`とfresh observation/index readbackでbranch、HEAD、path集合、clean状態を確認する。commit後の検証不成立時はbatchをUNKNOWNにして既存のlocal commit/worktreeをrollbackしない。各IssueがACCEPTEDとなった時だけrootが次へ進み、expected HEADをそのcommitへ更新する。後続Issueは順序付き`NOT_STARTED`、attempt 0で出力する。

全Issue ACCEPTEDの場合のみ、`push_enabled=true`ならbatch末尾で通常nonforce pushを一度行う。push失敗/不確定はbatch UNKNOWNとして出力し、既にACCEPTEDとなったIssueやlocal commitsは取り消さない。push無効時はpush `NOT_REQUESTED`でbatchをlocal受入とする。Agent、DBOS runtime、business statusは別々に扱う。

## Test scopeと制約

native testのfake repairは専用Temp workspaceの指定fixture fileだけを編集する。fake verificationは`command_id`とcommand文字列を照合してから固定Python scriptを`subprocess.run(..., shell=False)`で実行する。fake reviewは固定のread-only `git status`/`git diff`を実行する。これは実Agent/Codexによる修正・独立reviewを意味しない。

Git mutationはTemp fixture repositoryとTemp local bare remoteのみ。実運用repository/remote、Bridge/Console/worker、運用state/config、GitHub API、実Agent/Codexは使用しない。recipeはpath observationで同じpath内の内容差分を独立に証明せず、file-content hashも追加しない。Git primitiveの既存制約（外部並行変更との完全atomic保証なし、commit hooks/signing等のtrust boundary）を維持する。

childの先頭に`commit_evidence`を明示初期化する。初期化task追加後のD5 loop pointerとcontract owner scopesは`/do/10/repair_loop...`へそろえる。I4ではWorkflow runtime/DBOS/schemaを変更しない。既存Interpreter大規模分割は別範囲である。
