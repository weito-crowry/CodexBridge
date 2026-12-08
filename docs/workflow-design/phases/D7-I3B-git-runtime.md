# D7-I3-B: D6 v3 Git observation runtime（隔離実証）

- **文書状態:** D7 formal designはDRAFT。I3-Bで`codexbridge-git` read-only observationをverified D6 v3 root/child runtimeへ接続し、Windows nativeの隔離検証を実施した。
- **基点:** `ca556e3c7082a6534233c5d05cdf4c87d68c9d0f`（受入済みI3-A）。
- **実装・証跡commit:** 本文書を含むI3-B実装commit。
- **実行環境:** Windows native、Python 3.14.10、既存locked Temp uv環境（`d7i2uv-73cccea0`、sync/reinstallなし）、`test_windows.ps1 -no-sync`入口、逐次pytest、短い一意のTemp basetemp。
- **関連:** [D7-I0設計記録](D7-multi-issue-git-aggregation.md)、[I3-A observation契約](D7-I3A-git-observation.md)。

## 1. Wireと結果契約

I3-Bが有効にしたWorkflow taskは以下の形に限る。workflow inputからrepository path、shell command、revision式を受け取らない。

```yaml
- observe-git:
    call: codexbridge-git
    with:
      operation: observe
      base_commit: null # または40/64桁完全OID、strict jq式
```

`with`は`operation`と`base_commit`の2 keyを必須とし、operationは`observe`固定。未知key、path/command追加、branch/tag/短縮OID等は保存時に拒否する。式は既存のstrict jq式・D5 variable rewrite/evaluatorで評価し、評価後は`null`またはASCII hexの完全OIDが必要。評価結果が不正なら`{version: 1, ok: false, error: "base_invalid"}`を返す。Gitのread/parse/unavailable理由もI3-Aで定めたversioned failure DTOへ写し、診断やresultへstderr・絶対pathを含めない。DBOS checkpoint identity/envelopeの破損はfailure DTOへ変換せずruntime errorとして扱う。OWS公式schemaおよび既存MCP Git tool wireは変更しない。

成功DTOはI3-Aの`version`, `ok`, `error`, `head`, `branch`, `base_commit`, `base_is_ancestor`, staged/unstaged/untracked/conflicted path lists、base comparison lists、`clean`、domain-separated `observation_digest`を保つ。これは差分path evidenceであり、内容hash、atomic snapshot、Agentのtest成功証明ではない。

## 2. 保存・opt-in境界

既存`definition_has_call_target`経路にD6 runtime call判定を加え、`codexbridge-git`を含むdefinitionだけをD6 strict save/read surfaceへ送る。opt-in D6 APIのvalidate/create/update/get/list、ETag lookup/replay、およびreachable graph validationでGit callを読み取れる。Git callはchild edgeではない。既存strict/v2 readerとlegacy surfaceはこのcallを受け入れず、既存D6 callerと同様のreader境界を維持する。通常のnon-Git定義のdigest・ETag・routingは変わらない。

Git-only leafはD6 surfaceから保存・取得できるが、pinned child edgeを持たない単独definitionのstandalone startは明示的に拒否する。今回実行するのは、少なくとも1本の既存pinned child edgeを持つverified v3 rootと到達childだけであり、dummy childは追加しない。v3 manifest/予約/native graph bindingの既存nonempty-edge契約は維持する。D6 graph resolverではGit leafを検証するが、Git operationをgraph edgeとして数えない。

## 3. Workspace authorityとdurable observation

worker起動時の既存`_verify_d6_worker_runtime`が確認したlaunch allowed rootsを、Gitを含むroot graphに限りnative root workflowへ渡す。root/child handlerはpinned manifestの`workspace_root`を使い、同じallowed-root集合内でcanonical workspace一致を再確認する。childへの伝播はnative runtime引数のみで、Workflow inputから偽造できない。Agent authorityやAgent ledgerをGit-only nodeの要件にはしない。

Git観測専用DBOS stepは既存root/child workflow identityに結び付く。logical step nameはexecution kind/run/workflow、node pointer、D5 iteration vectorから作り、step envelopeはsource/contract/binding/graph digest、task name/identity/spec digest、評価済みargument、workspaceとallowed-roots digest、canonical result JSON/digestを照合する。step名は同じnode/iterationの引数違いを別観測として扱わず、replay envelopeのidentity mismatchとして拒否する。異なるnode、D5 iteration、child executionは新規観測となる。Git自体の失敗DTOもcheckpointに固定され、同一logical step replayで過去結果を返す。fresh observationが必要なら新しいlogical node/iterationを使う。

Git runnerは既存bounded subprocess/output runnerを再利用し、既存の`GIT_OPTIONAL_LOCKS=0`に加えてGit observation subprocessだけ`GIT_NO_LAZY_FETCH=1`、`GIT_ALLOW_PROTOCOL=""`を設定する。既知のrepo redirect environmentを除去し、Git observationから通常transport/lazy fetchを使わない。これは信頼済みGit executable/config/repositoryを前提としたread-only local observationであり、arbitrary repository filter/processのsandbox保証ではない。Git repository外部の同時変更や、同じHEAD中のworktree内容変更はatomic snapshotで排除しない。HEAD/branchの前後再確認とI3-Aの`observation_changed`判定を維持する。

永続DBOS step結果以外の新schema、ledger、poll cacheは追加しない。既存pure action checkpointへGit readを混ぜない。

## 4. 検証結果

Windows native・locked Temp uv環境・`QT_QPA_PLATFORM=offscreen`・`PYTHONUTF8=1`・逐次・短い専用basetempで次を実行した。

```powershell
$env:UV_PROJECT_ENVIRONMENT = '<既存のlocked Temp environment>'
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONUTF8 = '1'
scripts/test_windows.ps1 -PytestArgs @(
  '-q',
  'tests/test_workflow_d7_i3b_git_runtime.py',
  'tests/test_workflow_git_observation.py',
  'tests/test_workflow_d6_i3a_native_child_execution.py::test_native_child_execution_replays_receipts_after_root_crash'
)
```

結果: **36 passed, pytest exit 0, 117.44s**。Temp basetempは`cb-d4e3b527`。このbundleには以下を含む。

- malformed/unknown wire key、unsupported operation、branch-like/invalid base、legacy/v2 rejection、strict expression validation。
- D6 definition validate/save/get/list/update, ETag/replay、Git-only leafのgraph/read境界、standalone start拒否、non-Git D6 compatibility。
- local Git fixtureでclean/staged/unstaged/untracked/rename/conflict/Unicode path/OID/sha256 repository/invalid/truncated/timeout/HEAD change、read-only index/HEAD、lazy-fetch/transport禁止環境の確認。
- native D6 root + pinned child + child内D5 loop。最初のobservation後、isolated fixtureだけに追加commitを作ってnative workerをcrash/recoverした。recoveryでは最初のlogical observation checkpointを再利用し、次iterationは更新後HEADをfreshに観測し、評価後の不正baseは`base_invalid` DTOとして返る。既存D6 non-Git child receipt crash/replay testも同runでpassした。
- Runtimeはfake providerを設定せず、Agent/Codexは起動していない。Git mutationはtest harnessが専用Temp fixtureの回復条件を作るためだけに実施し、observation自体はHEAD/index/repo stateへ書き込まない。

I3-B closeout時のstatic checkは、変更した15 Python filesのRuff check/format、`mypy src`（182 source files）、`compileall -q src tests scripts`、`git diff --check`がpassだった。module-size reportは既存46 findingsのみで、新I3-B source/test fileの違反はなかった。全pytest、長いD5 recipe、I2の9 Agent dispatch、production API/state、実Agent/Codex、実運用Git observationは実施していない。

## 5. 未対応・次段階

- I3-Aと同様、Git path setは同時点の完全なatomic repository snapshotやfile-content proofではない。
- Git-only leafをstandalone rootとして実行するv3拡張は未実装。
- v3 task/task-event projectionは#245の対象で、今回は追加していない。
- local commitのprepare/apply primitiveとdurable契約は[I3-C1](D7-I3C1-local-commit.md)を参照。Workflow runtime接続と明示stage操作はI3-C2、push/remote操作はI3-C3の別設計に残す。multi-issue Git policy/Agent report照合はI4で扱う。
- D7-I4/I5、D8、#242の性能課題は未実施。実運用変更やreal Agent/Codex受入は含まない。
