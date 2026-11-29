# D3: 判定・レビューの合成

- **文書状態:** DRAFT（formal design。I1/I2 recipeのisolated composition scopeは留保付きで受入。I3 closeoutは[D3-I3受入証跡](D3-I3-acceptance-evidence.md)、D4以降は未着手）
- **設計基準:** [基本仕様 v0.2](../requirements.md) の2026-11-26最上位原則
- **前提:** D2 closeout PR #208 はmerge済み。設計基準commitは `2e54b41aaa77843c0dbfc337951e3e947d56f9cd`。
- **関連:** [Workflow設計README](../README.md)、[D1契約・変数設計](D1-input-output-variables.md)、[D2 Agentノード設計](D2-agent-nodes.md)、[D2-I0 Agent runtime契約](D2-I0-agent-runtime-contract.md)、[D2-I6B実機受入証跡](D2-I6B-live-acceptance-evidence.md)。

本書は、提示済みのD3設計方針をChatGPT決定済みの設計として記録します。形式上の文書状態はDRAFTです。Codexはこの設計の実装前再承認を求めません。D3は判定・レビューのWorkflow合成を定めます。I3では既存recipeと隔離検証の範囲を留保付きで受け入れましたが、実機D3合成、production rollout、D4以降の完了は主張しません。

## 1. 目的と境界

D3は、Workflowが次の処理を既存の汎用部品から組み立てられるようにします。

1. 型付き入力・変数・contractを使ったMachine判定
2. D2 Agent呼び出しによる判定・レビュー
3. Workflowが定義するCombined集約
4. 判定・理由・findings・証拠参照の保存と後続Agentへの引渡し

Issue修正はWorkflowの表現力を確かめる参照例に限ります。設計例は非Issueの短いデータ品質判定とし、Issue、PR、commitを必須データ型にしません。PolicyはWorkflow、MechanismはCodexBridgeです。Agent/provider/model/reasoning、prompt/bindings、待機期限、判定規則、集約規則、続行・停止はWorkflow側で明示します。

D3はOWS公式Schema、保存済みrevisionの意味、旧D1/D2経路を変更しません。D4のIssue修正・テスト縦断、D5の汎用loop、D6のsubflow、D7のGit連携、D8のGUI/MCP拡張は対象外です。

## 2. 設計方針: 既存機能を合成する

Machine、Agent、Combinedは論理上の判定タスク種別です。専用runtime nodeやcall adapterを最初から追加する要件ではありません。D1の型付きJSON変数とcontract、D2の`codexbridge-agent` call、strict OWSの`set` / `switch` / `input` / `output` / `export`、DBOS pure-task checkpoint、D1 variable mutation ledgerを組み合わせます。

現在のscopeでは以下を新設しません。

- 判定専用ノード、Agent専用review node、固定役割や人数を持つAgent群
- 判定・review専用DB/API、Issue/PR専用データ型
- D3用runtime flag、全Workflow共通の判定Schemaや集約閾値
- 暗黙のAgent再送、Workflow終了、修正実行、承認

既存部品では表現できない受入要件が具体的なfixtureで示された場合に限り、そのwire/runtimeの不足、最小変更範囲、互換性への影響をI0へ追記し、ChatGPTレビューで追加設計を決めます。機能追加を抽象的な将来性だけで先取りしません。

## 3. 共通参照用の判定値

Workflowごとの入出力・変数Schemaに保存する、versioned JSONの参照例です。全Workflowに固定のshapeを強制するものではありません。

```json
{
  "version": 1,
  "verdict": "UNKNOWN",
  "reason": "record.quality_ok is missing",
  "findings": [
    {
      "code": "REQUIRED_DATA_MISSING",
      "message": "A boolean quality flag is required for this evaluation.",
      "evidence_ref": "input:record.quality_ok"
    }
  ]
}
```

参照例の`verdict`は`OK`、`NG`、`UNKNOWN`のいずれかです。`reason`は文字列です。`findings`はWorkflow contractが明示する構造化objectの配列で、少なくとも`code`、`message`を宣言し、必要なら`evidence_ref`等を追加します。証拠参照はWorkflowが選ぶ任意のJSON識別子です。たとえば文字列、pathを含むobject、行キー等を使えます。特定のIssue/PR/commit IDや共有の証拠形式は要求しません。

この形をAgentのJSON出力に使う場合の例です。`response.schema`はD2のliteral JSON Schemaであり、D1 validatorの許可語彙と上限に従います。各objectの追加property方針もWorkflow Schemaで明示します。

```yaml
response:
  format: json
  schema:
    type: object
    required: [version, verdict, reason, findings]
    properties:
      version:
        enum: [1]
      verdict:
        type: string
        enum: [OK, NG, UNKNOWN]
      reason:
        type: string
      findings:
        type: array
        items:
          type: object
          required: [code, message]
          properties:
            code: {type: string}
            message: {type: string}
            evidence_ref: {type: string}
          additionalProperties: false
    additionalProperties: false
```

このYAMLはD2 `response.format=json/schema`の既存wireに合わせた設計例です。Workflowがobject型の`evidence_ref`を必要とする場合は、そのWorkflowのSchemaで形を定義します。共有runtimeが参照例を固定・補完することはありません。

### 3.1 verdict、Agent status、Workflow lifecycle

次の三つを別の値として扱います。

| 値 | 意味 | 例 |
| --- | --- | --- |
| 判定`verdict` | 評価条件の結論 | `OK`=条件成立、`NG`=条件不成立、`UNKNOWN`=判定不能 |
| Agent `status` | D2論理呼び出しの状態 | `SUCCEEDED`、`FAILED`、`UNKNOWN`、`BLOCKED`、`TIMED_OUT`、`INTERRUPTED`、`ACCEPTED`、`RUNNING` |
| Workflow lifecycle | Workflow実行自体の状態 | 既存Workflowの成功・失敗・reconciliation状態 |

`NG`はruntime failureと同義ではありません。Agent `FAILED`や`error.code=output_invalid`も自動的に業務上の`NG`にはなりません。Workflow contract違反、strict変数の未初期化、binding/ledger/checkpoint整合性違反等の基盤エラーは判定値へ変換せず、既存のruntime error境界に残します。

## 4. Machine判定

Machine判定はWorkflowが宣言した入力・型付き変数を使う純粋jq式です。Machine判定から外部command、shell、Agent呼び出しを暗黙に実行しません。

### 4.1 参照規則

1. 入力candidateのobject型、必要propertyの存在、値の型を式内で確認します。
2. 参照例では、条件式がboolean `true`なら`OK`、`false`なら`NG`です。
3. JSON propertyのmissing、明示`null`、不正型、評価に必要なデータ不足は`UNKNOWN`にします。
4. top-level input contractが必須とするpropertyの欠落はrun admission時のcontract errorです。`UNKNOWN`を評価したいフィールドは、Workflow Schemaで任意入力として許容し、判定式で存在を検査します。JSON Schema上`null`を許容しなければならないデータでは、対象propertyのSchemaにも`null`を明示します。
5. D1 strict variable自体の未宣言・未初期化・scope不整合はデータ欠損ではなく整合性エラーです。これを`UNKNOWN`に丸めたり、catchしたりしません。

D1 contractはrequired欠落と明示nullを区別し、変数値の型・scopeを検証します。jqの`.missing`だけではmissingとnullを識別できません。Workflow式はobjectの`has("field")`相当の明示確認と値型検査を行い、jqのmissing→null挙動から判定を推測しません。

### 4.2 jq cardinalityとエラー境界

現行`evaluate_jq`はjqの出力数を0件→`null`、1件→値、複数件→配列に正規化します。D2の`evaluate_jq_single_result`は`limit(2; ...)`で0/1/複数を検出し、1件以外を`OwsError`にします。これらの既存動作は変更しません。

Machine recipeでは、評価式を配列内に包み`limit(2; ...)`で最大2件だけ収集すると、0件・複数件もjq taskの単一結果として明示判定できます。条件値がboolean 1件でない場合は参照例では`UNKNOWN`とします。jq式がcompileできない場合は定義/実行エラーであり、`OK`/`NG`へ変換しません。

```jq
def unknown($reason):
  {version: 1, verdict: "UNKNOWN", reason: $reason, findings: []};
if type != "object" then
  unknown("input is not an object")
elif (.record | type) != "object" then
  unknown("record is not an object")
elif ((.record | has("quality_ok")) | not) then
  unknown("record.quality_ok is missing")
elif (.record.quality_ok | type) != "boolean" then
  unknown("record.quality_ok is not boolean")
else
  # PREDICATE_EXPRはWorkflow固有の純粋なjq式に置換する。
  (try [limit(2; (PREDICATE_EXPR))] catch []) as $values
  | if ($values | length) != 1 then
      unknown("predicate did not yield exactly one value")
    elif ($values[0] | type) != "boolean" then
      unknown("predicate result is not boolean")
    elif $values[0] then
      {version: 1, verdict: "OK", reason: "predicate is true", findings: []}
    else
      {version: 1, verdict: "NG", reason: "predicate is false", findings: []}
    end
end
```

この式は、既存interpreterのjq評価が1個のJSON objectを返す形にします。現行コードでは`limit(2; ...)`を使うstrict-single-result実装と回帰テストを確認済みです。I1隔離fixtureでは保存Machine式のpredicate出力0件、1件、複数件、単一null、単一array、`error("predicate failure")`を評価し、前者からUNKNOWN、booleanだけからOK/NG、局所jq errorから`predicate evaluation failed`のUNKNOWNを得ました。jq構文不正はstrict definition validationで失敗しました。catch範囲は保存式内のpredicateを包む`try {ok: true, values: [limit(2; ...)]} catch {ok: false}`に限り、Python側の変数解決・contract検証・DBOS/ledger整合性検査を包みません。既存strict variable/ledger guardは関連D1回帰テストでも維持を確認しました。predicateが読む必須propertyには式内の存在・型確認を加えます。詳細な保存成果物は[D3-I1 recipe](d3-i1-judgment-recipes/README.md)を参照してください。

## 5. Agent判定とreview

Agent判定・reviewはD2の通常`codexbridge-agent` invokeです。D2が既に定義するprovider/target、prompt/bindings、model/effort/options、wait/timeout、JSON responseをWorkflowが明示します。D3はAgentの人数、固定役割、実行順序、判定回数をruntimeに埋め込みません。

### 5.1 JSON promptと結果の扱い

`response.format=json`を選ぶWorkflowは、promptに以下を明記します。

- 返すkey名を正確に列挙する（例:`version`、`verdict`、`reason`、`findings`）
- `verdict`の許容値を正確に列挙する
- JSON objectだけを返し、Markdown fenceや前置き文を含めない
- 各findingのWorkflow固有フィールドと証拠参照の形

D2-I6Bではresponse schemaが`category`をrequiredとする一方、promptが`classification`を返す実例があり、Runtimeは`output_invalid`として検出しました。D3 promptもrequired keyを正確に指示し、schema validationを通ったstructured `data`だけを判定値として採用します。

参照例の変換規則:

| Agent result | 参照用判定への取込み |
| --- | --- |
| `status=SUCCEEDED`かつschema-valid `data` | `data.verdict/reason/findings`を判定値として使う |
| その他のstatus、`data`不在、不正な判定値 | `UNKNOWN`にし、Agent statusと`error.code`を別fieldに保存する |
| `status=FAILED`かつ`error.code=output_invalid` | `UNKNOWN`にし、契約違反codeを保存する。raw `final_text`はD2の既存契約どおり保持する |

表は参照用規則です。Workflowは別の分岐・保存規則を明示できます。非`SUCCEEDED`を暗黙に`NG`と解釈しません。Agent結果の保存だけでWorkflowを終了したり、Agentを再送したり、修正を実行したりしません。

### 5.2 reviewの合成

Workflowは判定結果、reason、findings、証拠参照、必要な入力contextをD1 contractで宣言した任意のJSON型付き変数へ保存します。後続review AgentはD2 bindingで必要な値を`format: json`として受け取れます。

Reviewを同じAgent、別Agent、またはWorkflowの別段階で作成できます。固定reviewer role、Agent人数、順序、合否閾値をruntimeに要求しません。元のMachine結果、個別Agent結果、review結果、Combined結果は別変数・別JSON値に保持し、後段集約が過去値を書き換えません。

## 6. Combined判定

Combinedは個々の判定値を配列またはWorkflowが宣言する型付き変数から受ける純粋jq集約です。結果型、入力欠落の扱い、優先順位をWorkflowごとに明記します。

参照集約規則:

1. 入力配列がmissing、不正型、空、または判定要素が欠落/不正なら`UNKNOWN`。
2. 1件以上の`NG`があれば`NG`。
3. 全件が`OK`なら`OK`。
4. それ以外（`UNKNOWN`を含み、`NG`がない）は`UNKNOWN`。

従って`NG`と`UNKNOWN`の混在では、この参照例は`NG`優先です。配列が空の場合に`all([])`の空集合結果を`OK`として使わず、先にemptyを検査します。Workflowは`UNKNOWN`優先、重み付き規則、多数決、任意閾値などを純粋jq式で別途定義できます。集約規則・閾値・必要判定数をruntimeへ固定しません。

## 7. 保存、replay、公開境界

- D1のrun-local typed variable state / mutation ledgerに個々の結果と集約結果を保存します。各値はWorkflow contractが宣言するSchemaで検証します。
- pure task actionは既存DBOS named checkpointを再利用します。Agent呼び出しはD2 invocation ledger / DBOS request-preparation checkpointを再利用します。変数更新はD1 mutation execution keyを再利用します。
- 同じDBOS stepをreplayしても同じ判定値を読み戻し、同一mutationを二重適用しません。過去のAgent結果や個々の判定を集約結果で上書きしません。
- 判定・review専用DB、Agent ledgerの新schema、公開API/MCP endpoint、専用flagを追加しません。
- D1/D2の既存公開metadata境界を維持します。通常metadata projectionにprompt/raw answerを新たに公開しません。Workflowが明示exportした値は既存result契約を通します。

## 8. 現行コードとの整合

I0で参照した実装と関連テスト:

| 対象 | 確認内容 | D3での利用 |
| --- | --- | --- |
| [interpreter.py](../../../src/codex_bridge/workflows/interpreter.py) | strict OWS task tree、`set`/`switch`/input/output/export処理、jq評価、`evaluate_jq`と`evaluate_jq_single_result` | Machine/Combined recipeを既存OWS/jqで記述する |
| [strict_executor.py](../../../src/codex_bridge/workflows/strict_executor.py) | pure taskをDBOS `pure-task` stepとしてcheckpoint。strict task mapで`codexbridge-variable`とauthorized Agent経路を識別。Agent callはD2 ledger経由 | 専用判定nodeを置かず既存task checkpointとAgent実行を使う |
| [agent_contracts.py](../../../src/codex_bridge/workflows/agent_contracts.py) | D2 request/result v1、`response.format=text/json`、任意JSON root、schema検証、status/error/data/raw final text | Agent結果をverdictから分離し、JSON responseを検証する |
| [D1 input/output/variables design](D1-input-output-variables.md) と strict variable runtime | declaration value schema、missing/null区別、scope、variable mutation ledgerとreplay規則 | workflow固有の結果・review変数を宣言しdurably保存する |
| [strict_variable_runtime.py](../../../src/codex_bridge/workflows/strict_variable_runtime.py)、[D1-I7B tests](../../../tests/test_workflow_d1_i7b_variable_runtime.py)、[D1-I7C1 tests](../../../tests/test_workflow_d1_i7c1_durable_execution.py) | 未初期化cbvarsはerror、present nullは保持。pure-task checkpointはinput/variable digestに結び付き、commit後のmutation replayは履歴結果を返しlatest valueを巻き戻さない | missing/nullとreplayのD1境界をD3でも維持する |
| [D2 I1 prompt tests](../../../tests/test_workflow_d2_i1_prompt.py) | jq zero/one/multiple、明示null、一般的な`.missing`→null、strict cbvars guard | Machine recipeがcardinalityとmissing/nullを明示する |
| [D2 I2 contract tests](../../../tests/test_workflow_d2_i2_contracts.py) | JSON root type、schema success/failure、`output_invalid`、raw response保持 | D2 Agent status/dataを参照規則に写像する |

確認した制約と対応:

- `evaluate_jq`単体は0件と明示nullを区別せず、複数結果をarrayにします。D3 recipeでproperty存在確認と`limit(2; ...)` cardinalityを明示します。helper全体や既存Workflowの意味を変更しません。
- `evaluate_jq_single_result`はAgent binding用に1結果を要求しますが、`.missing`はjq上のnull 1件です。これだけを使ってmissing-field判定を実装しません。
- strict cbvarsの未初期化/不正scope guardは既存errorとして維持します。jq `try/catch`はそのPython側errorを捕捉する目的に使いません。
- D2 JSON schema validationはAgent最終回答全体を検証し、provider-native JSON modeを前提にしません。promptのkey名とenumをschemaに合わせます。
- 現行strict task mapには必要なgeneric variable callとAgent callが存在します。I0調査範囲では専用node、DB、flagを必要とする実装ギャップは特定されませんでした。
- `limit(2; ...)`のcardinality wrapperとD3固有の局所jq `try/catch`は、[I1保存fixture](d3-i1-judgment-recipes/README.md)で検証しました。現行bindingで表現でき、Runtime変更を要する具体的ギャップは見つかりませんでした。

## 9. 非Issue参照Workflow

参照例はCSV行の品質判定です。入力`record`はobjectですが、`quality_ok` propertyは任意のJSON値として受け入れ、明示的なMachine式がbooleanのtrue/falseだけを評価します。missing、null、number/string/object値は`UNKNOWN`として理由を記録します。

1. strict input contractとtyped variableで入力行を受ける。
2. Machine jq式で`record`型、`quality_ok`の存在、boolean型を確認して共通参照用判定値を作る。
3. 必要な場合のみ通常D2 Agent invokeで行の記述を分類し、promptとresponse schemaに同じkey/enumを列挙する。
4. Workflowが選んだ集約式でMachine/Agent結果を別値のまま合成する。
5. review Agentを使う場合は必要な判定値をJSON bindingに渡し、review結果を別変数へ保存する。
6. Workflowが定義するoutput/export Schemaに保存した結果を返す。

これは固定必須順序ではなく、既存部品の合成を示す一つの例です。Agentなし、Machineなし、異なる順序・役割・集約規則もWorkflowが記述できます。

## 10. 実装sliceと進捗

各sliceは単一agent・Windows nativeの通常checkoutで進め、ユーザー変更と既存証跡を保護します。D3全体の文書状態はDRAFTを維持します。

### I0: 判定・レビュー設計

- **範囲:** 共通参照値、status/verdict/lifecycle分離、Machine/Agent/Combined/review合成、既存wire照合、受入matrix、D4以降との境界を文書化。
- **完了条件:** DRAFT本文とREADMEが一致し、各例が既存OWS/D1/D2 wireに対応する。実装ギャップと未確認項目を区別して記載する。
- **実装ギャップ時:** acceptance fixtureで再現する要件と現行wireで表現できない具体点を示し、専用機能の追加設計をChatGPTレビューへ戻す。
- **今回:** 本文とREADMEの更新が成果物。runtime/test/DB/configには変更を加えない。

### I1: pure Machine / Combined recipeと検証

- **範囲:** 非Issue品質fixture、Workflow contract、Machine jq recipe、Combined参照規則と少なくとも一つの異なるWorkflow固有集約規則を保存・検証する。
- **完了条件:** property missing/null/wrong type/required data不足、true/false、jq 0/1/複数結果、意図したjq runtime errorを区別し、NG/UNKNOWNの優先規則がfixture上で明示される。jq `try/catch`を採用する場合は現行bindingで構文と局所error境界を検証する。
- **成果物:** [Machine/Combined YAML、contract、入力例、使用方法](d3-i1-judgment-recipes/README.md)、および[保存定義を読むfixture](../../../tests/test_workflow_d3_i1_judgment_recipes.py)。既存interpreter/helper全体の変更はありません。
- **実施結果:** MachineのOK/NG/UNKNOWN、predicate 0/1/複数・null・array・局所error、Combined全9組合せとmalformed precedence、UNKNOWN優先例、saved definition validation/contract compile/normalize、isolated strict DBOS runtimeを確認しました。DBOS `operation_outputs`、型付きvariable readback、switch、output contractがfixtureで通りました。
- **検証記録（2026-11-29、Windows native / uv）:**
  - `uv run --no-sync pytest -q tests/test_workflow_d3_i1_judgment_recipes.py -k 'not saved_machine_and_combined_definitions_run_in_isolated_strict_dbos'` — 66 passed、1 deselected、38.49秒。
  - `uv run --no-sync pytest -vv -s tests/test_workflow_d3_i1_judgment_recipes.py::test_saved_machine_and_combined_definitions_run_in_isolated_strict_dbos` — 1 passed、276.78秒。5つのMachine/Combined runでDBOS `operation_outputs`、strict variable readback、switch、schema-valid resultを確認。
  - `uv run --no-sync pytest -q tests/test_workflow_d1_i1_contract_core.py tests/test_workflow_d1_i4a_variable_schema.py tests/test_workflow_d1_i7b_variable_runtime.py tests/test_workflow_d1_i7c1_durable_execution.py tests/test_workflow_d1_i7c2_isolated_runtime.py tests/test_workflow_d2_i1_prompt.py tests/test_workflow_d2_i2_contracts.py` — 266 passed、2 skipped、410.02秒。skipはWindowsのsymlink作成権限（`SeCreateSymbolicLinkPrivilege`）による2件。
  - `uv run --no-sync ruff check src/codex_bridge/workflows tests/test_workflow_d3_i1_judgment_recipes.py` — passed。
  - `uv run --no-sync ruff format --check src/codex_bridge/workflows tests/test_workflow_d3_i1_judgment_recipes.py` — 48 files already formatted。
  - `uv run --no-sync mypy src/codex_bridge/workflows tests/test_workflow_d3_i1_judgment_recipes.py` — 48 source files、issuesなし。
  - `uv run --no-sync python -m compileall -q src/codex_bridge/workflows tests/test_workflow_d3_i1_judgment_recipes.py` — exit 0。
  - `git diff --check`、`git diff --cached --check` — exit 0。
- **未実施:** 全pytest suite、D3-I2 Agent/review/replay統合、D3 recipeのcheckpoint replay確認、I3実機受入。D1-I6-A残Issue #206の再調査は行っていません。
- **実装ギャップ時:** 新機能を足す前に、純粋OWS/型付き変数で表せない個別fixtureとその理由を記録する。

### I2: Agent判定 / review合成と隔離DBOS統合

- **範囲:** D2 invokeのJSON判定、status/error→参照`UNKNOWN`写像、判定保存、後続review Agent binding、DBOS replayと変数mutation ledgerを隔離環境で統合する。
- **完了条件:** schema-valid `SUCCEEDED` dataだけを判定として採用し、他statusと`output_invalid`をUNKNOWNへ写像し、status/error/raw responseの既存契約を保つ。review結果と元判定が別値であり、checkpoint後のreplayが同じ値を返しmutationを二重適用しない。
- **検証境界:** Fake Agent/providerと隔離DBOS/runtimeを用いる。実Agent、実DB、実config、稼働Bridgeは使わない。
- **成果物:** [保存Workflow、strict contract、非Issue入力例、実行手順](d3-i2-agent-review-recipes/README.md)と[保存定義を読むfixture](../../../tests/test_workflow_d3_i2_agent_review.py)。製品コードの変更はありません。
- **実施結果:** 実際の保存YAMLをstrict repositoryでvalidate/registerし、contract compile、input normalizeを確認しました。Machine→D2 Agent判定→Combined→独立D2 review→outputを隔離strict DBOS上で実行し、Agent/reviewの成功結果と invalid JSON/schemaによる`FAILED/output_invalid`を確認しました。成功かつschema-valid dataだけを採用し、両`FAILED/output_invalid`をUNKNOWNへ写像しstatus/errorを保持しました。Machine/Agent/Combined/reviewを別変数として読み戻し、review bindingに各canonical JSON値を渡しました。D2 ledgerのraw `final_text`保持を変えず、通常outputと判定変数にraw prompt/answerを含めませんでした。
- **status fixture境界:** 実行fixtureで観測したD2 statusは`SUCCEEDED`と`FAILED`です。純粋写像fixtureでは`FAILED`、`UNKNOWN`、`BLOCKED`、`TIMED_OUT`、`INTERRUPTED`、`ACCEPTED`、`RUNNING`をUNKNOWNにし、各元status/error codeを保持することを確認しました。schema-valid `SUCCEEDED` dataの`OK`/`NG`/`UNKNOWN`と、Combinedの全`OK`、`NG+UNKNOWN`、`UNKNOWNのみ`も純粋式fixtureで確認しました。
- **DBOS replay:** 同一workflow IDでAgent最終result保存後の既存fault-injection seamを使い、D2 poll checkpointから`DBOS.rewind_workflow`しました。Agent dispatch/observeはreplayで増えず、receipt/resultと判定・review/outputが一致しました。replay対象runではpure-task body 6件、variable mutation apply 5件が各1回、5つのmutation execution keyに重複がないことを確認しました。2 run合計でAgent dispatch 4件、observe 4件です。新runや同一request IDのHTTP重複確認をDBOS replayとして扱っていません。
- **検証記録（2026-11-29、Windows native / uv）:**
  - `uv run --no-sync pytest -q tests/test_workflow_d3_i2_agent_review.py -k 'not runs_fake_agent'` — 14 passed、1 deselected。
  - `uv run --no-sync pytest -q tests/test_workflow_d3_i2_agent_review.py::test_saved_i2_recipe_runs_fake_agent_and_review_in_isolated_dbos_with_replay` — 1 passed、298.21秒。
  - `uv run --no-sync pytest -q tests/test_workflow_d3_i1_judgment_recipes.py -k 'saved_recipes_validate_compile_and_normalize_as_strict_definitions or combined_saved_expression_implements_all_two_result_pairs or combined_handles_single_and_three_or_more_judgments'` — 18 passed、49 deselected。
  - D1 contract/variable/mutation/strict-runtimeとD2 prompt/schema/Agent executor/ledger/runtimeの14対象test fileを一括実行 — 459 passed、2 skipped、1 failed、1206.24秒。skipはWindows symlink作成権限（`SeCreateSymbolicLinkPrivilege`）による2件。失敗は既存`test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers`のstartup `WorkflowReconciliationRequired`。
  - `uv run --no-sync pytest -vv -s tests/test_workflow_d1_i7c2_isolated_runtime.py::test_opted_in_service_runs_reserved_v2_replays_and_worker_recovers` — 上記失敗を単独再実行し、1 passed、83.93秒。初回失敗はI2 DBOS testとの並行実行時に発生し、単独再実行では再現しませんでした。並行負荷との因果は未確定です。
  - `uv run --no-sync ruff check src/codex_bridge/workflows tests/test_workflow_d3_i1_judgment_recipes.py tests/test_workflow_d3_i2_agent_review.py` — passed。`uv run --no-sync ruff format --check` の同じ対象は49 files already formatted。
  - `uv run --no-sync mypy src/codex_bridge/workflows tests/test_workflow_d3_i1_judgment_recipes.py tests/test_workflow_d3_i2_agent_review.py` — 49 source files、issuesなし。`uv run --no-sync python -m compileall -q` の同じPython対象はexit 0。
- **I2時点の未実施:** 実OSプロセスのkill/recover、production/実機接続、全pytest suite、I3 closeout/実機受入。I1全matrixの再実行と#206再調査も行っていません。replayはWindows上のisolated DBOS test runtimeで既存seamを使って実施しました。I3 closeoutの現在の判定は本節と[D3-I3受入証跡](D3-I3-acceptance-evidence.md)を参照してください。
- **実装ギャップ:** 対象のstrict OWS、D1 variable checkpoint、D2 Agent ledger/runtimeに、このI2参照Workflowを表せない再現ギャップは確認されませんでした。専用runtime/adapter/DB/API/flagは追加していません。

### I3: D3受入とcloseout

- **範囲:** 非Issue例でI1/I2の合成、回帰、証跡、残件をまとめる。
- **実施結果:** [D3-I3受入証跡](D3-I3-acceptance-evidence.md)に §11 matrix、過去のI1/I2測定、今回の逐次一括pytest結果、既知のFAILと残件を記録しました。今回の一括実行では81 passed / 1 failed / 0 skipped。I1の隔離DBOS統合テストで`WorkflowReconciliationRequired`を観測し、原因未確定のFAILとして保持します。
- **判定:** Machine/Agent/Combined/reviewのisolated composition scopeを留保付きで受入。I1/I2のpure recipe testと過去のisolated DBOS成功、およびI2の今回のisolated DBOS/replay成功を根拠とし、今回のI1 DBOS再実行FAIL、I2回帰FAIL、SKIP、未実施範囲を受入条件から隠しません。形式上のD3設計状態はDRAFTです。
- **D4 handoff:** Issue修正1回・必要なテスト実行・受入の縦断実証をD4へ渡します。D3は参照recipeと検証証跡を提供しますが、Issue loop、full production acceptance、実機D3合成、全suite PASSを意味しません。引継ぎ条件は[D3-I3受入証跡](D3-I3-acceptance-evidence.md#d4-handoff)を参照してください。

## 11. D3受入シナリオ

| 領域 | 確認するfixture | I3判定 |
| --- | --- | --- |
| Machine positive/negative | boolean true→OK、false→NG | PASS — pure recipe tests |
| Machine unknown | property missing、明示null、不正型、必須評価データ不足・empty | PASS — pure recipe tests |
| jq出力境界 | zero/one/multiple result、評価runtime error。各ケースが明示UNKNOWNまたはruntime errorとなり、暗黙OK/NGにならない | PASS — pure recipe tests |
| Agent positive/negative | JSON Schema適合の判定結果と各verdict | PASS — pure mapping/contract tests |
| Agent unknown | 非SUCCEEDED status、missing data、invalid verdict、required key/enum mismatchと`output_invalid`。Agent error codeを保持し、NGへ誤変換しない | PASS — pure mapping/contract tests |
| Combined参照集約 | 2件の判定値についてOK/NG/UNKNOWNの全9組合せ、空・missing・malformed input。NGとUNKNOWN混在時は参照規則のNG優先を確認 | PASS — pure recipe tests |
| Workflow独自集約 | 少なくとも一つ異なる規則（例: UNKNOWN優先）をWorkflow式で表現でき、固定runtime規則に依存しないこと | PASS — pure recipe tests |
| Review保存とbinding | 判定/reason/findings/evidenceを変数に保存し、後続AgentのJSON bindingから同じ値を読める | PASS — I2 isolated DBOS |
| DBOS replay | 同じpure task/Agent result/variable mutationのreplayで判定値が一致し、mutation重複なし。個別結果は集約結果により書換えられない | PASS — I2 isolated DBOS replay |
| I1 saved recipe isolated DBOS run | Machine/Combinedの5代表run、保存変数、switch、output contract | FAIL — I3一括再実行で`WorkflowReconciliationRequired`。過去の5 run PASSは履歴証跡として保持 |
| 互換回帰 | 対象D1 variable/contract回帰とD2 prompt/Agent schema/runtime回帰 | FAIL — I1関連回帰266 PASS / 2 SKIP。I2の14対象file回帰459 PASS / 2 SKIP / 1 FAIL。失敗の単独83.93秒PASSは記録するが解消扱いしない |
| D2-I6-A inherited full suite | D2全体suiteの既存証跡 | FAIL — 4,280 PASS / 24 SKIP / 1 FAIL、原因未確定。D3-I3では再実行せず、既存受入証跡を継承 |
| I1/I2実機合成、production/live接続 | 実機でのD3合成とproduction運用 | NOT_RUN — D4縦断実証へ |
| OS process kill/recover、I1/I2全体の全組合せ、全pytest suite | 明示した隔離外検証・全組合せ | NOT_RUN |

pure expression、isolated DBOS、実機の結果は別々に判定します。I1の過去の5代表run成功、I2のisolated Agent/review/replay成功、pure recipe testを根拠にisolated composition scopeを留保付きで受け入れました。I3のI1 DBOS再実行FAIL、I2互換回帰FAIL、継承したD2-I6-A full-suite FAIL、SKIP、未実施をPASSに混ぜていません。実機D3合成はD4で確認します。詳細なコマンド・計測時間・失敗範囲は[D3-I3受入証跡](D3-I3-acceptance-evidence.md)を参照してください。

## 12. 後続Phaseへの引継ぎ

- **D4:** 1 Issue・1回修正・必要なテスト実行・受入を縦断する。D3の汎用判定・review recipeを参照例として使用し、prompt/schema/binding、Workflow上でのmodel/effort選択、test execution mechanismの要否を[D3-I3 handoff](D3-I3-acceptance-evidence.md#d4-handoff)に沿って確認する。
- **D5:** while / repeat-until / break / continue、有界反復、Workflow固有停止規則を設計する。D3は判定値から反復を自動生成しない。
- **D6:** subWorkflowのrevision固定、親子引数・戻り値、durable call contextを設計する。D3はsubflow用DB/APIを追加しない。
- **D7:** 複数Issue For、Git操作、結果集計を設計する。D3の証拠参照にGit/Issue識別子を要求しない。
- **D8:** GUI編集・実行表示・MCP管理拡張を設計する。D3は公開projectionや操作画面を変更しない。
