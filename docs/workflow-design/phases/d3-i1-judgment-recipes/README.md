# D3-I1 Machine / Combined 判定レシピ

このdirectoryには、既存のstrict Workflow部品だけで判定を記述する保存可能な例を置いています。各YAMLは対応するcontract JSONと組にして既存のstrict definitionとして登録してください。Workflow固有の判定結果は`version: 1`、`verdict`、`reason`、`findings`のJSON objectで保存・出力します。

## ファイル

| 用途 | Workflow | Contract | 入力例 |
| --- | --- | --- | --- |
| `record.quality_ok`のMachine判定 | [machine.yaml](machine.yaml) | [machine.contract.json](machine.contract.json) | [machine-input.example.json](machine-input.example.json) |
| NG優先のCombined集約 | [combined.yaml](combined.yaml) | [combined.contract.json](combined.contract.json) | [combined-input.example.json](combined-input.example.json) |
| UNKNOWN優先のWorkflow固有集約 | [unknown-first.yaml](unknown-first.yaml) | [combined.contract.json](combined.contract.json) | [unknown-first-input.example.json](unknown-first-input.example.json) |

MachineとCombinedは別々のdefinitionとして使用できます。Combinedの出力は、入力した値を`individual_results`に、集約値を`combined_result`に保持します。Combined入力はcontract上あらゆるJSON値を許容するため、missing、null、空配列、不正型、不完全な判定objectをrun admissionで落とさず、Workflowが`UNKNOWN`として返します。

## 使用手順

1. 使用するYAML、対応contract、入力JSONを選びます。`unknown-first.yaml`には`combined.contract.json`を組み合わせます。
2. 既存の`StrictWorkflowDefinitionRepository.validate`へYAMLとcontractを渡して検証し、既存のstrict definition storeへ保存します。
3. 保存definitionを既存strict runtimeへ渡します。例のWorkflowにはAgent、外部command、shell、network処理はありません。
4. Machine例を別用途にする場合は、`machine.yaml`内の`limit(2; (.record.quality_ok))`のpredicateだけをWorkflow固有の純粋jq式へ置き換え、必要な入力フィールドの存在と型確認を残します。
5. 集約の優先順位が異なるWorkflowでは、`combined.yaml`を書き換えず、`unknown-first.yaml`を参照して別definitionの式として保存します。

Machineの`record`とCombinedの`judgments`は任意propertyです。contractは各fieldについてobject、array、string、integer、number、boolean、nullを明示的に許可します。Machineでは`quality_ok`のmissing、null、boolean以外を別々のreasonで`UNKNOWN`にします。predicateは出力0件、1件、複数件を`limit(2; ...)`で区別し、1件のarrayやnullもboolean以外として`UNKNOWN`にします。

## 検証

保存definitionを読むfixtureと隔離strict runtimeの検証:

```powershell
uv run --no-sync pytest -q tests/test_workflow_d3_i1_judgment_recipes.py
```

predicate置換の試験は保存YAMLの同じwrapper内の1箇所だけを置換します。Workflowを検証・実行するruntimeへ任意predicate文字列を入力する仕組みはありません。
