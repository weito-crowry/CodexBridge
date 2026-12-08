# D7-I3-A: Workflow向けGit read-only observation（DRAFT）

- **D7 formal design:** DRAFT。
- **I3-A状態:** 同期read-only primitiveとDTOを実装し、Tempのlocal Git fixtureで検証済み。
- **基点:** `503a24531500adbf38df4b336e38f1471de6f9c1`（D7-I2受入commit）。
- **対象:** Git状態の限定観測、I3-Bのcandidate wireと接続点の記録。
- **対象外:** Workflow runtime/DBOS接続（I3-B）、明示的Git mutation（I3-C）、recipeのIssue固有policy（I4）。

## 1. 境界

`codex_bridge.workflows.git_observation.observe_git_state` は、呼出側が内部で検証した `workspace_root` と `allowed_roots` を受け、現在のlocal Git状態を読む同期primitiveである。Workflow inputからrepository pathを受け取らない。関数内でも既存の `AllowedPathPolicy` を使って両者を再検証し、Gitが返すcanonical toplevelがcanonical workspaceそのものと一致する場合だけ続行する。workspaceがrepositoryのnested directoryなら `repository_root_mismatch` とする。linked worktreeは正規のrepositoryとして観測できる。

固定argv、`shell=False`、既存 `git_tools._run_git` の8秒command timeout・256 KiB stdout上限を使用する。I3-A呼出だけが `GIT_DIR`、`GIT_WORK_TREE`、`GIT_COMMON_DIR`、`GIT_INDEX_FILE`、object directory、namespace、discovery等のrepository redirect環境変数を除去する。既存MCPのrunner環境と公開wireは変えない。runnerは `GIT_OPTIONAL_LOCKS=0`、prompt無効、pager無効で動き、差分コマンドは `--no-ext-diff --no-textconv` を指定する。ネットワーク、任意shell、Git config変更、index更新、remote操作は行わない。

この境界はローカルGit executable・repository/config・filesystemが信頼できるという既存プロセスの前提に従う。HEAD/branchの前後読取で観測中のref変更は検出するが、ファイル内容を固定したatomic snapshotや、同じHEADのまま同時に起きるworktree編集の排除は保証しない。

## 2. APIと結果契約

内部Python APIは次の形で、`base_commit`は省略時 `None` とする。

```python
observe_git_state(
    workspace_root: str,
    *,
    allowed_roots: tuple[str, ...],
    base_commit: str | None = None,
) -> dict[str, object]
```

成功時のJSON shapeは固定する。`base_commit: null` は開始時のHEADをbaseにし、返却DTOの `base_commit` には解決済みOIDを入れる。`branch: null` はdetached HEADである。

```json
{
  "version": 1,
  "ok": true,
  "error": null,
  "head": "<40-or-64-hex-oid>",
  "branch": "main",
  "base_commit": "<resolved-40-or-64-hex-oid>",
  "base_is_ancestor": true,
  "staged_paths": [],
  "unstaged_paths": [],
  "untracked_paths": [],
  "conflicted_paths": [],
  "base_to_head_paths": [],
  "base_to_worktree_paths": [],
  "clean": true,
  "observation_digest": "<sha256>"
}
```

各path listはNUL区切りで読んだGit相対pathを置換せず保持し、UTF-8として厳密にdecodeする。全listは重複を除いて決定的にsortする。pathが読めない、Git出力形式が不正、stdoutがtruncated、command timeout、結果JSONが既存 `MAX_OUTPUT_BYTES` 64 KiBを超える場合はpathを一部だけ返さず、次の固定reasonだけを含む失敗DTOを返す。

```json
{"version": 1, "ok": false, "error": "output_invalid"}
```

固定reasonは `workspace_invalid`、`workspace_outside_allowed_roots`、`repository_unavailable`、`repository_root_mismatch`、`base_invalid`、`base_unavailable`、`base_not_commit`、`git_unavailable`、`git_timeout`、`git_failed`、`output_truncated`、`output_invalid`、`observation_changed`、`result_too_large`。stderr、絶対path、Gitの自由形式error本文は返さない。non-repo、bare、unborn/HEAD unavailableは `repository_unavailable` となる。

`observation_digest` は、`codexbridge.workflow.git-observation.v1\0` domain prefixと、digest fieldを除いた成功DTOの `canonical_json` UTF-8 bytesを連結しSHA-256で計算する。これはDTO identityであり、全ファイル内容hash、署名、atomic snapshot証明ではない。

## 3. 観測意味

- statusは`--porcelain=v1 -z --no-renames --untracked-files=all --ignore-submodules=none`。strict parserはXY status、space delimiter、NUL終端を検証し、staged/unstaged/untracked/conflictを分ける。renameは`--no-renames`によりold pathのdeleteとnew pathのaddとして両方返す。
- `base_to_head_paths`は `git diff --name-only -z --no-renames --no-ext-diff --no-textconv <base> <HEAD> --` のtracked path集合。
- `base_to_worktree_paths`は同じ固定optionの `git diff ... <base> --` で得るtracked worktree path集合。untracked pathはここに含めず `untracked_paths` で別に返す。
- submoduleはpath単位の変更として扱い、その配下の内容を再帰観測しない。
- `clean`はstaged/unstaged/untracked/conflictedが全て空かを表す。baseからHEADにcommitted changeがあるかは `clean` に含めず、`base_to_head_paths` を参照する。
- base指定はASCII hexの完全OID 40/64桁だけ。rev-parseで解決したOIDが入力OIDと一致し、`cat-file -t`がcommitを返すことを確認する。branch/tag/短縮OID/option/revision expressionは受けない。`base_is_ancestor`は `merge-base --is-ancestor` で取得し、exit 1のみfalse、それ以外の失敗はerror。
- HEADとsymbolic branchを観測の前後で読み直す。いずれかが変われば `observation_changed` とし、部分結果は返さない。

### I3-B candidate wire（まだ無効）

候補wireは汎用taskとして以下に限定する。workspace/allowed rootsはwireに含めない。

```yaml
call: codexbridge-git
with:
  operation: observe
  base_commit: null # またはstrict expressionの評価結果
```

I3-Bではoperationとkey集合を静的に検証し、`base_commit`の式を評価した後に `null` または完全40/64桁OIDを確認する。初期接続scopeはverified **D6 v3 root/child** に限定し、legacy/v2へ暗黙拡張しない。OWS official schema変更は不要である。

実装位置の調査結果:

1. `interpreter._task_action` / `_validate_action` が既知call targetを制限し、`compute_task_action` はcallをpure actionとして扱わない。ここに `codexbridge-git` のoperation/argument schema validationとtyped runtime handlerの分岐が必要になる。
2. `classify_task_tree` と `validate_d6_definition` / `_validate_workflow_for_d6` がD6 graphのcall targetとliteral workflow referenceを検証し、`d6_native_executor._verify_i3a_graph` も既知target allowlistを再確認する。I3-BはGit observationをchild Workflow edgeと誤認させず、D6 v3限定のtarget/with検証を各graph/native境界に追加する必要がある。
3. `compile_structured_loop_plan` がD5 node/scope/iteration planをコンパイルする。Git callの結果を同じnode/iterationのvariablesへ渡す場合も既存planのpointer・scope規則を使い、recipe policyをcompilerへ追加しない。
4. `Interpreter`のD6 native pathはchild call、pure action、Agent actionを別handlerへ渡す。`d6_native_executor`のpure-action DBOS stepは`do/set/for/switch`だけを受け、child callはreceipt path、AgentはAgent ledger pathである。Git readは専用の非pure action handlerとして追加し、raw patchは返さない。
5. D5 `task_action` checkpoint providerは`strict_executor`のDBOS stepから `compute_task_action` を実行し、現状はpure task/variable actionを想定する。I3-Bではこの経路にread-only Git結果を安易にpure jq結果として混ぜず、同じrun identity・definition/source digest・node pointer・iteration vector・evaluated argsに固定した既存DBOS durable step/checkpointを利用する。replayは保存済みobservationを返し、新しいGit状態が必要なら新しいlogical node/iterationで読む。新しいledger/schemaは必要性が証明されない限り追加しない。

このcandidate wireはI3-Aではruntimeから呼べず、graph/interpreter/worker/DBOS接続も未実装である。

## 4. 検証と証跡

Windows nativeで、ロック済みTemp環境を`UV_PROJECT_ENVIRONMENT`に指定し、`QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1`、`scripts/test_windows.ps1 -PytestArgs @('-q','tests/test_workflow_git_observation.py','tests/test_git_tools.py')`を逐次実行した。専用短縮basetemp `cb-bc17c2fa` で**32 passed in 56.35s / pytest exit 0 / wrapper exit 0**を確認した。coverageはclean HEAD/branch/baseとdigest、40/64桁OID、committed/ancestor/non-ancestor、staged・unstaged・untracked複合、rename old/new、空白/日本語/special path、conflict、detached、linked worktree、non-repo/bare/unborn、nested/outside allowed root、redirect environment、HEAD/index/statusが変わらないこと、truncated/timeout/malformed porcelain/invalid UTF-8/oversize result、HEAD/branch変化を含む。既存`git_tools` testsも同じbundleでpassした。

最終静的検査は変更Pythonファイルへの`ruff check`と`ruff format --check`、`mypy src`（181 source files）、`python -m compileall -q src tests scripts`、`git diff --check`が全てexit 0。既存module-size checkerはexit 1でbaselineと同じ46件を報告したが、新規2 moduleは違反一覧に含まれない。full pytest、Workflow runtime接続、Agent/Codex、実運用repositoryの観測は未実施である。

fixture外のrepository・remote・運用stateを使わず、テスト以外のGit mutationは行っていない。statusはread-only、既存MCP `git_status`/`git_diff` wire・semanticsは変更していない。

## 5. I3-B / I3-C / I4への境界

I3-Bは前記wireをverified D6 v3 root/child runtimeに耐久checkpoint付きで接続する。I3-Cは必要なlocal mutationを明示的に別設計し、expected HEAD/index/worktree、commit identity、reconciliationを決める。push/remoteは別の明示操作とし、Agent報告だけで成功扱いにしない。自動merge、force、reset、cleanは許可しない。I4 recipeがallowed changed files、clean要求、base/branch期待値、差分境界、Agent reportとの照合を定める。I3-A観測だけでは、file内容の完全性、独立したtest成功、Issue受入を証明しない。
