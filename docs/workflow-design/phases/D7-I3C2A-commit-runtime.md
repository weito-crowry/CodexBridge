# D7-I3-C2-A: D6 v3 Git commit Workflow接続（隔離実証）

- **文書状態:** D7 formal designはDRAFT。I3-C2-Aの`inspect_index` / `commit_staged` D6 v3接続とprepare/apply recoveryを隔離fixtureで検証した。stage operation、push、実運用Gitは未実施。
- **基点:** `d7bf3d0440ec3a6dda84adf814be7b07d91b89cc`（受入済みI3-C1）。
- **関連:** [D7-I0](D7-multi-issue-git-aggregation.md)、[I3-A observation](D7-I3A-git-observation.md)、[I3-B runtime](D7-I3B-git-runtime.md)、[I3-C1 primitive](D7-I3C1-local-commit.md)。
- **実装:** `interpreter.py`、`d6_native_executor.py`、`d6_git_commit_runtime.py`、C1 `git_commit.py`のreceipt binding helper。

## 1. Wireと実行境界

`codexbridge-git`の既存`observe` wireとstep identityは維持した。D6 strict workflowに次のoperationを追加した。

| Operation | `with` keys | 動作 |
| --- | --- | --- |
| `observe` | `operation`, `base_commit` | I3-Bの既存read-only observation checkpoint |
| `inspect_index` | `operation` | C1 `inspect_staged_index`のread-only結果を別domain/step名でcheckpoint |
| `commit_staged` | `operation`, `branch_ref`, `expected_head`, `index_fingerprint`, `staged_paths`, `message` | C1 prepare receiptをcheckpoint後、別DBOS stepでexact candidateをapply |

各operationとkey集合は静的に検証する。`operation`はliteral固定値。commit引数はliteralまたは既存strict jq expressionで、式は保存時にcompileし、実行時に評価してからC1 primitiveがOID/ref/fingerprint/path/messageの形式・一致・サイズを検証する。未知key、`repo_path`、任意revision/command、remote、force、外部commit OID、prepare receiptのWorkflow入力は拒否する。既存OWS schema、MCP Git tool、I3-B `observe` checkpoint identityは変更しない。

Git callは既存と同じstrict D6 opt-inの保存・pinned graph/native executionに限定される。legacy/v2/CLI executionとedgeを持たないstandalone Git leaf startへfallthroughしない。既存の認証・workflow実行権限で保存済みdefinition内の明示mutation nodeを実行する。新flagや承認UIは追加していない。worker launch由来のallowed rootsとpinned root manifest workspaceを使用し、root/child各実行でworkspace authorityを再確認する。

## 2. Durable identityとphase checkpoint

専用module `d6_git_commit_runtime.py` がI3-B観測moduleとC1 primitiveを分離して接続する。step nameはoperation domain、`execution_kind/run_id/workflow_id/node_pointer/iteration_vector`から作り、mutable evaluated argumentsは名前に含めない。従って同じlogical nodeの引数変更は別mutationを作らず、stored envelopeとのdigest不一致で副作用前にrejectする。domain-separated operation identity digestは同じlogical identityから作る。

`inspect_index`、`prepare`、`apply`は別々の安定DBOS stepである。各step envelopeはexecution/source/contract/binding/graph identity、node/iteration、task name/identity/spec digest、evaluated argument digest、workspace/allowed-roots digest、phase、operation identity、result digestを検証する。envelopeにraw commit messageを重複格納しない。prepare stepのDBOS inputには実行時引数が渡り、これは既存DBOS input storage契約の範囲である。

- prepare成功時はC1 sealed receiptのprepared digest、branch/expected HEAD、index fingerprint、staged paths、tree/candidate OID、message digest、workspace/operation bindingを検証して結果に固定する。
- prepare failure DTOはそのままdurable結果として返し、apply stepを呼ばない。
- apply前に同一receiptと元の評価済み引数をC1 helperで照合する。C1 applyはcurrent workspace/ref/indexとcandidate parent/tree/message evidenceを再確認し、ref CASを行う。
- apply結果はstatus/errorを保ち、candidate/tree/branch/previous HEAD/operation identity/prepared digestを含む小さなDTOとする。unknownをsuccessへ変換しない。
- apply step bodyがref CAS後、step output checkpoint前にcrashした場合、replayは保存済みprepare receiptを使う。C1は同じcandidateを`already_applied`としてreconcileする。prepare後・apply前なら同じcandidate receiptからapplyする。prepare checkpoint前はref変更のないunreachable candidate再生成があり得る。

stage/add、`commit --all`、branch作成、reset、checkout、push、mergeは今回接続していない。C1のindex一時copy、`commit-tree`とref CAS、署名必須repoのunsupported、hook/config・外部並行Git操作の限界を維持する。

## 3. Isolated native crash/recovery

Windows Temp内のGit repoで、root workflowが`inspect_index`を実行し、その出力をchild inputとして渡す。pinned childはそのevidenceを使って`commit_staged`を呼ぶ。fixtureにはstage済みの日本語pathとtracked file、後続のunstaged編集、untracked fileを用意した。real Agent/Codex/provider、運用repo/state/config、HTTP API、remoteは使用しない。

test workerはC1 `apply_prepared_commit`が成功してHEAD/refをcandidateへ更新した直後、`_apply_step_body`が返る前に`os._exit(86)`する。markerは`ref-applied-before-apply-step-checkpoint`を示すため、crash位置はDBOS apply output checkpointより前である。新規runの初回後はinspect/prepare各1回、applyは`applied`で1回。recovery後はinspect/prepare bodyが再実行されず、同じcandidateでapplyが2回目の`already_applied`となる。candidateはbaselineの唯一のchild commit、parent/tree/messageは期待値と一致し、root/child DBOS statusは両方`SUCCESS`。index外のunstaged tracked内容とuntracked fileは保持され、reachable commitは1件だけ増える。

## 4. 検証結果

| 検証 | 結果 |
| --- | --- |
| `scripts/test_windows.ps1 -PytestArgs @('-q', 'tests/test_workflow_d7_i3c2a_commit_runtime.py')` | 13 passed（wire、failure時applyなし、success/unknown checkpoint replay、native root/child crash recovery） |
| C1 primitive + I3-B native observation recovery | `tests/test_workflow_git_commit.py`と`test_native_git_observation_is_checkpointed_across_d5_iteration_and_recovery`: 15 passed |
| `mypy src` | 184 source files、成功 |
| Ruff targeted | all checks passed |
| `ruff format --check` targeted | 6 files already formatted |
| `python -m compileall -q src tests scripts` | 成功 |
| `git diff --check` | 成功 |
| module-size | 新規production module 925 LOC / 30,996 bytes、focused test 23,451 bytesで各上限内。repo-wide checkは既存baselineと同じ46 violationでexit 1、新規違反なし |

pytestは`UV_PROJECT_ENVIRONMENT=C:\Users\weito\AppData\Local\Temp\d7i2uv-73cccea0`のlocked Temp環境で、`scripts/test_windows.ps1` `--no-sync`、逐次、短い一意basetempを使用した。`VIRTUAL_ENV=.venv` mismatch warningはuvが無視したことを出力で確認し、実行Pythonは指定Temp環境だった。repository `.venv`、稼働Bridge/Console、運用stateは変更していない。C2-Aのraw test artifactsは`C:\Users\weito\AppData\Local\Temp\cb-ebfeb59e`、C1/I3-B focused artifactsは`C:\Users\weito\AppData\Local\Temp\cb-66e782a2`に保持し、repoへ追加しない。

## 5. 未実施・制約と次slice

- C2-AはTemp native root/child実証であり、運用repo・実機Workflow executionの受入ではない。
- Git observationとcommitの外部filesystem/ref変更はatomic snapshotではない。Git hooks/config/executableのsandbox保証や外部Git processとの全面排他を提供しない。ref CASのみGitのatomic compare-and-swapである。
- inspect/prepare/apply DTOはbusiness node向け証拠で、独立したtest/review結果の証明ではない。recipeがstatus/errorを判定する。
- C2-BはWorkflowからの明示stage操作を別wire/契約で接続する。C3はpushとremote expected OID/lease/reconciliationを別設計する。I4 multi-issue縦断、I5限定実機、D8、#242/#245、P3-Cは未実施または別追跡のまま。
- Formal D7 designはDRAFTのまま。
