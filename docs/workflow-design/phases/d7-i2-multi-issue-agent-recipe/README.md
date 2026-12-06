# D7-I2: 複数IssueのAgent repair recipe

- **状態:** I2 isolated fake-provider composition。D7 formal designはDRAFT。
- **実装基点:** `03697404599dc0afde62f44425d23e2f9b17c43f`（D7-I0/I1受入後）
- **設計記録:** [D7 multi-issue / Git aggregation](../D7-multi-issue-git-aggregation.md)
- **I1 pure composition:** [fixture-only recipe/evidence](../d7-i1-multi-issue-pure-recipe/README.md)
- **元wire:** [D5-I5 repair loop](../d5-i5-repair-loop-recipe/README.md)

## 目的と範囲

I2はD5-I5の単一Issue `Repeat-Until` repair loopをpinned childへ抽出し、I1の複数Issue rootが順次呼び出す隔離recipeである。実行はD6 native DBOSとschema-valid fake Agent providerを使ったローカルtest stateに限る。fake reportはAgent report wire、business判定、scope、dispatch/receiptの組合せを検査する入力であり、実際にtest commandやGit diffを実行した証拠ではない。

I1の`fixture_attempts`はI2のinput contractに含めない。実Agent/Codex、運用Bridge/worker/state、Git commandやGit mutation、GitHub Issue APIは使用しない。既存D5-I5 definitionは変更しない。

## Files

- `root.yaml` / `root-contract.json`: 入力順For、重複ID preflight、childのrevision 1への固定call、result append、ACCEPTED以外で停止、未着手suffix、batch summary。
- `child.yaml` / `child-contract.json`: D5-I5のAgent repair loopを単一Issue childに移したwireと、最小のversioned business result。
- `input-*.example.json`: all accepted、rejected stop、unknown stop、重複ID preflightの例。
- `tests/test_workflow_d7_i2_agent_recipe.py`: contract、保存definition検証、D5 node構成、batch/repair gate/machine/review/combined/loop decisionのrecipe jq。
- `tests/test_workflow_d7_i2_native_agent_recipe.py`: D6 native root/child fake-providerの2つのI2縦断case。既存D6 test fixture/worker harnessを使い、I2 testを既存の大きなD6 test moduleから分離した。D6 runtimeは変更していない。

## Input / identity

Root inputは次の形で、`max_attempts`と3種類のAgent設定はbatch共通である。childには現在のIssue、上限、Agent設定を渡す。

```json
{
  "issues": [
    {
      "issue_id": "stable-id",
      "repair_request": "request text",
      "repair_design": "design text",
      "acceptance_criteria": ["criterion"],
      "expected_change": "expected source change",
      "fixture": {
        "fixture_id": "fixture-id",
        "operator_workspace_id": "operator-selected workspace label",
        "seed_path": "fixture/seed"
      },
      "allowed_changed_files": ["src/example.py"],
      "command_id": "verify-example",
      "command": "python -m pytest -q tests/test_example.py",
      "diff_command": "git diff -- src/example.py"
    }
  ],
  "max_attempts": 2,
  "agents": {
    "repair": {"model": "model-name", "reasoning_effort": "medium", "timeout_seconds": 300},
    "verification": {"model": "model-name", "reasoning_effort": "medium", "timeout_seconds": 300},
    "review": {"model": "model-name", "reasoning_effort": "medium", "timeout_seconds": 300}
  }
}
```

Issue object fields match D5-I5; its historical `id` field is named `issue_id` here. The recipe passes the operator workspace label to Agent prompts but does not enforce OS-level file access. The I2 output is explicitly versioned as `d7-i2.issue-result.v1`; it includes the final combined `last_verdict`, machine/review verdicts, structured final findings, and compact command evidence references. It omits raw Agent text and per-attempt report copies. The child's durable `previous_findings` variable still carries machine/review/combined NG findings between attempts for that Issue only.

## Decision and stop behavior

The child preserves the D5-I5 sequence and reports:

1. repair Agent with the prior NG findings, then normalize the report and run the exact D5 repair admission gate against `allowed_changed_files`;
2. only after an accepted repair report, request verification of the exact `command_id` and `command`, then use the existing machine judgment jq;
3. request a new review session with the exact read-only `diff_command`, preserve D4/D5 `{code,message,evidence_ref}` findings, and run the existing combined judgment and D5 loop decision.

`ACCEPTED` requires the combined verdict `OK`. Known combined `NG` retries within the same Issue and becomes `REJECTED` at the limit. Invalid/admission-failed reports, failed or uncertain verification/review, `UNKNOWN`, and mixed machine `NG` with review uncertainty stop as `UNKNOWN` without another attempt. D4's combined `NG` priority is retained; D5's operational uncertainty check still stops before retry. The root appends one valid child receipt result. Only `ACCEPTED` advances to the next Issue; `REJECTED` and `UNKNOWN` stop the For loop. The remaining suffix is emitted as `NOT_STARTED` with zero attempts. DBOS `SUCCESS`/`ERROR` remains separate from business status.

## Isolated evidence

Windows native / Python 3.14 / locked Temp environment `d7i2uv-73cccea0`; `QT_QPA_PLATFORM=offscreen`, `PYTHONUTF8=1`; short unique wrapper basetemp under OS Temp. Existing `.venv`, running Bridge/Console, production state/config, and real Agent/Codex were not used or modified. The native accepted case uses a 240-second **test-helper subprocess ceiling** for 9 immediate fake dispatch/observe calls; product Agent/readiness timeouts are unchanged.

The final focused command exited 0 (`4 passed in 199.53s`; pytest and wrapper exit 0; basetemp `C:\Users\weito\AppData\Local\Temp\cb-ccf5650b`, retained):

```powershell
$env:UV_PROJECT_ENVIRONMENT = 'C:\Users\weito\AppData\Local\Temp\d7i2uv-73cccea0'
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONUTF8 = '1'
.\scripts\test_windows.ps1 -PytestArgs @(
  '-q',
  'tests/test_workflow_d7_i2_agent_recipe.py',
  'tests/test_workflow_d7_i2_native_agent_recipe.py::test_d7_i2_native_agent_child_composition_and_findings_scope',
  'tests/test_workflow_d7_i2_native_agent_recipe.py::test_d7_i2_native_unknown_stops_repair_and_later_issue'
)
```

Ruff check and format check passed on the four changed Python test files. `mypy src` passed for 180 files and `compileall -q src tests scripts` passed. The repository size checker reports the same 46 existing violations (exit 1); the new I2 test module is 10,581 bytes and introduces no new violation. `git diff --check` passed.

The command covers:

- recipe contracts and static D6 definition validation;
- two native child invocations: Issue A NG→OK (two attempts), then Issue B OK (one attempt);
- exactly nine fake Agent dispatch/observe records, all accepted in the Agent ledger, two child result receipts, and root plus two children in DBOS `SUCCESS`;
- A1 machine findings present in A2 repair prompt and absent from B1; each child's Agent records remain in its own execution ledger;
- a valid verification uncertainty returns business `UNKNOWN`, with one child receipt, no second repair attempt, no Issue B child, and the unstarted suffix at attempt zero;
- recipe jq handling for duplicate IDs, repair gate failure and invalid repair report, rejection at the attempt limit, and combined `NG` with review uncertainty stopping as `UNKNOWN`.

All fake evidence refs are `fake-provider:*`. Fake verification reports do not mean the command ran, and fake reviews do not mean Git diff was inspected. The native test proves composition and typed receipt behavior, not repair correctness or Git state.

## I3 boundary

I2 does not add a Workflow Git adapter. The `command` and `diff_command` fields preserve the D5 Agent prompt contract but are not enforced by the fake provider or I2 core. I3 remains responsible for designing generic read-only Git status/diff/HEAD/base/change-set evidence. Commit/push/merge must not be treated as complete from an Agent report and remains outside this recipe.
