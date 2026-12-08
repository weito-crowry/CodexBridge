# D7-I1: 複数Issue pure composition

- **状態:** I1 isolated pure recipe/evidence。D7 formal designはDRAFT。
- **D7-I0設計:** [D7 multi-issue / Git aggregation](../D7-multi-issue-git-aggregation.md)
- **実装基点:** `b67441b5102a0c348028754e6341e643561cfa86`

## 目的と範囲

I1は既存D5 For/Repeat-Until、D6 exact pinned child call/receipt、D1 variable contractだけで、複数Issueを順番に処理してbusiness結果をまとめられることを隔離stateで確認する。`fixture_attempts`による決定的pure verdictのみを使う。実Agent/Codex、Git command/mutation、GitHub Issue API、運用Bridge/worker/stateは使わない。

`fixture_attempts`はI1のテスト用入力であり、後続の単一Issue Agent child契約には含めない。D7の共有input/output仕様は[D7-I0](../D7-multi-issue-git-aggregation.md)を参照。

## Files

- `root.yaml` / `root-contract.json`: ordered issue batch、duplicate/fixture-length preflight、For、child result append、non-accept break、未着手suffixと集約結果。
- `child.yaml` / `child-contract.json`: 1 Issueに限定したRepeat-Until、fixture verdict、attempt scope、NG findings、accepted/rejected/unknown output。
- `input.*.example.json`: all-accepted、REJECTED stop、UNKNOWN stop、duplicate ID、`max_attempts`より短いfixtureの入力例。
- [`tests/test_workflow_d7_i1_pure_composition.py`](../../../../tests/test_workflow_d7_i1_pure_composition.py): contract/static preflightと隔離native DBOS composition/replay/recover。

## Contracts

Batch root inputは次の形を持つ。

```json
{
  "issues": [
    {
      "issue_id": "stable-id",
      "repair_request": "request text",
      "repair_design": "design text",
      "acceptance_criteria": ["criterion"],
      "fixture_attempts": [
        {"verdict": "NG", "findings": ["example finding"]},
        {"verdict": "OK", "findings": []}
      ]
    }
  ],
  "max_attempts": 2
}
```

`max_attempts`はbatch共通で、既存D5 input contractどおり1以上のinteger。D7専用のglobal capは追加しない。empty issue listや欠落・不正な`max_attempts`はcontractで開始前に拒否する。重複`issue_id`とfixture配列不足はschemaだけに委ねず、rootのpure preflightが`INVALID_INPUT`結果にする。

Root outputはbatch status/termination、stop issue/reason、受信・開始・accepted/rejected/unknown/not_started数、入力順results、invalid input errorsを返す。子の`business_status`は`ACCEPTED`、`REJECTED`、`UNKNOWN`。実行された子のDBOS succeeded状態とbusiness statusは別に扱う。Child outputとroot outputの完全なschema、追加property拒否、variable declarationsは各`*-contract.json`に記載する。

## Recipeの流れ

1. rootは正規化されたinput snapshotを保存し、ID重複とfixture長をpure jqで検査する。不正ならchild loop対象を空にし`INVALID_INPUT`結果を作る。
2. 有効なら入力順Forを回し、現在のIssueとbatch `max_attempts`だけをrevision 1のpinned childへ渡す。
3. childはfixture verdictをattempt scopeへ保存する。OKはACCEPTEDで終了、NGは同じchild内のfindingsへcarryして次attempt、UNKNOWNは追加attemptなしで終了する。上限までNGならREJECTED。
4. rootはchild receiptを一度appendする。ACCEPTEDなら次へ進み、REJECTED/UNKNOWNならForをbreakする。未着手suffixは入力順の`NOT_STARTED`結果として合成する。
5. D5 scope planに未対応だった`/output`の`workflow_output` projectionを避け、root集約を`do`末尾の`set`で作って`output`から返す。

## Recipeの登録方法

隔離検証ではchildを先にsaved definitionとして登録し、返されたchild `definition_id`を`root.yaml`の`__D7_CHILD_DEFINITION_ID__`へ置換してrootを登録する。両方ともrevision 1を使う。保存時には対応するcontract JSONを渡し、D6対応のstrict definition/repository経路を使用する。実運用への登録や実行は本I1で行っていない。

## Examples

| file | input behavior | expected batch result |
| --- | --- | --- |
| `input.all-accepted.example.json` | Issue AはNG→OK、BはOK | `ACCEPTED`; 2件とも開始 |
| `input-rejected-stop.example.json` | AはNGを上限まで、Bは未着手 | `REJECTED`; `NOT_STARTED` suffix |
| `input-unknown-stop.example.json` | AはUNKNOWN、Bは未着手 | `UNKNOWN`; Aを再試行しない |
| `input-duplicate-id.example.json` | 異なるIssue objectが同じIDを持つ | `INVALID_INPUT`; childなし |
| `input-short-fixture.example.json` | fixture attemptsが共通上限未満 | `INVALID_INPUT`; childなし |

## 検証証跡

Windows native、Python 3.14の既存locked Temp test environmentと`QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1`で実行した。既存`.venv`はsync/reinstallしていない。専用短basetempを使った逐次focused command:

```powershell
.\scripts\test_windows.ps1 -PytestArgs @('-q', 'tests/test_workflow_d7_i1_pure_composition.py')
```

最終実行結果は **2 passed in 244.93s, exit 0**。

- contract schema/static D6 validation、For/Repeat-Until wire、preflightのduplicate IDとfixture length、空batch/欠落・不正`max_attempts`の拒否。
- isolated native DBOS root+childでA NG→OK、B OKが期待したbatch outputに一致。root+2 childの3 workflowがSUCCESSし、child receiptは2件。
- Issue AのNG findingsはAの戻り値だけに残り、Bへ混入しない。childごとの`current_attempt` scopeもrun-local `variables.sqlite`に保存される。
- REJECTEDとUNKNOWNはそれぞれ1 Issueで停止し、次のIssueを`NOT_STARTED`/attempt 0にした。duplicate IDと短いfixtureはchildなしの`INVALID_INPUT`結果。
- accepted requestの同一identity replayとcompleted rootの`mode=recover`を行ってもroot variable stateと2 child receiptsは増えない。
- 各native API resultはDBOS `succeeded`とbusiness verdictを別々に検証した。
- 完了後のTemp variables DBをread-onlyで確認し、Issue A childではattempt scopeの`current_attempt`がNG/OKの2 frame、Issue B childではOKの1 frameに分かれて保存されていた。

最初の隔離実行で判明したrecipe調整は2点。root summaryを`/output`から末尾`set`へ移し、NG findings carryの値を変数call後の`.`ではなく直近保存済み`last_attempt`から読む形にした。最終native実行は全caseを通過した。実行rawはretained pytest Temp配下に残し、repositoryには追加していない。

### Static checks

- `ruff check tests/test_workflow_d7_i1_pure_composition.py`: PASS。
- `ruff format --check tests/test_workflow_d7_i1_pure_composition.py`: PASS。
- `python -m compileall -q src tests scripts`: PASS。
- `git diff --cached --check`と3つの変更Markdown内local-link確認: PASS。
- `scripts/check_python_module_size.py --check`: exit 1、既存baselineと同じ46件のrepository violations。追加したtest moduleは19,549 bytesで50,000-byte review threshold未満となり、新規size violationはなかった。
- `mypy src`: Temp locked environmentのmypyが`Failed to find builtin module "mypy_extensions"`で停止し、srcの型検査は完了しなかった。Temp環境内Pythonから同moduleのimport specは確認できたが、mypy実行はPASSと扱わない。環境修復や依存同期は行っていない。

## I2への引継ぎ

- D5-I5の単一Issue repair loopをchildに抽出する際、input/output contract、scope pointer、D5 plan、Agent resultとbusiness verdictの境界を個別に再確認する。
- D7 rootのFor/pinned child/aggregate/stop suffixを保ち、Agent `UNKNOWN`は再送せずbatchを停止する。
- fixture verdictを実Agent wireへ置き換えるのはI2の隔離fake providerのみ。実Agent/Codex smokeは別途指定があるまで行わない。
- Git連携はI1に含まれない。I3で最初にread-only status/diff/HEAD/base/change-setを扱い、mutationは後続のdurable evidence/reconciliation設計後に判断する。default push/mergeなし。
