# D4-I3 実機運用受入証跡

## 状態と範囲

**D4 current operational scope: ACCEPTED（記録した証跡付き）。** D4-I2第五実機試行はoperator報告で13項目すべてに合格し、独立post-testもPASSしました。D4 formal design statusは**DRAFT**のままです。このcloseoutは設計全体や一般的なproduction rolloutを承認するものではありません。D5 structured loopは未着手、D7 GitHub連携・PR・mergeはD4の範囲外です。

この文書closeoutはoperator報告と、同一runについて以前に記録した限定read-only観測に基づきます。保存definition/contract、source、test、fixture seed、Runtime、Bridge、run stateを変更しません。以前のSTOPPED結果と補足review証跡は別記録として保持します。

## 第五試行の識別情報

| 項目 | 記録値 |
| --- | --- |
| Bridge dev HEAD | `159647ac4910decb4202072b60fea6fb3901280f` |
| 使用Runtime | `90293c08`相当。PR #220はrecipe/docs/testのみ |
| Agent model / effort | `gpt-6-luna` / `low` |
| fixture workspace | `D:\CodexBridge-WorkflowTests\d4-i2-bounds-9e1e8993feaa485689bf11349405e144` |
| baseline commit / exit | `1948e1c410d87e77d18a450e69ff8aba0cd581b1` / 1 |
| post-test exit | 0、独立unittest 3/3 PASS |
| test SHA-256 | 前後とも`986B2970DFEBE75A950B7B7342DB6BA9AD295AB4B0240F8CA2C6E4909328EC99` |
| definition request | `8fd81917-7d76-496b-992e-dbfc79c676c7` |
| definition / revision | `60eab9d9-d8bd-43c8-bc28-41403f3c1d54` / 1 |
| client request | `46cf65fb-bd46-4bad-b4e8-dfc96f5c0897` |
| workflow / run | `581a1ac5-3ce7-4123-ad9f-b8533751e6ff` / `run-0c8d3eb7236a48ee8066a045648dae0b` |
| POST回数 | 初回validate/register/run合計3回。resume時0回。新run・再送なし |

operator報告ではAUTH、BASELINE、DEFINITION_VALIDATION、start acceptanceがPASSでした。最初のresult inspectionが停止した後、同じworkflowのread-only GETから受入を再開しました。最初のPOST記録はそのまま保持しています。

## 13項目の受入check

operator報告で13項目すべてtrueでした。

| check | 結果 | 記録された証跡 |
| --- | --- | --- |
| `workflow_succeeded` | PASS | Workflow result status `succeeded` |
| `repair_accepted` | PASS | Repair status `SUCCEEDED`、gate accepted |
| `verification_succeeded` | PASS | Verification status `SUCCEEDED`、報告exit 0 |
| `exact_test_report` | PASS | Verification reportがrecipe受入項目に一致 |
| `machine_ok` | PASS | Machine verdict `OK` |
| `review_ok` | PASS | Review status `SUCCEEDED`、verdict `OK` |
| `combined_ok` | PASS | Combined verdict `OK` |
| `invocation_count` | PASS | 完了invocationが3件 |
| `null_usage` | PASS | 3 invocationともusage null |
| `independent_post_test` | PASS | operator報告: unittest 3/3 PASS、exit 0 |
| `only_expected_file_changed` | PASS | 変更は`src/bounds.py`のみ |
| `exact_source_change` | PASS | `value < limit`を`value <= limit`へ変更 |
| `test_unchanged` | PASS | test SHA-256がbaselineと一致 |

実行前のbaseline unittestはexit 1で、既知の境界値ケースが失敗しました。実行後、operatorが同じtest commandを独立実行し、3件PASS・exit 0を報告しました。source差分は`src/bounds.py`の比較演算子だけで、`tests/test_bounds.py`は未変更です。

## Agentとreviewの証跡

invocation identityとthread/turn IDはoperator報告から記録しています。Workflow/ledger statusとreport metadataは限定read-only診断で確認した記録に基づきます。raw promptやfinal answerは掲載しません。

| 段階 | invocation identity | thread | turn | 記録結果 |
| --- | --- | --- | --- | --- |
| Repair | `f6feeefbbbaa68642b8853edc445d122beb8d0db41976188e35542ccb6e27ee2` | `01a22a72-7080-7ee2-a1ef-d8cdacc21edf` | `01a22a72-7404-79c1-9dee-7cbf15f1f4ad` | `SUCCEEDED`、accepted、test file変更なし |
| Verification | `7ab4569d364208a2e8f96889c430b4dc2d19454589861b230a134595ddf24a1a` | `01a22a73-55bb-7ff0-9608-abc16c56c8bc` | `01a22a73-5784-75c0-9a00-6352a3f961b4` | `SUCCEEDED`、報告command exit 0 |
| Review | `7795bc1a97ea623811b5abccfe211f8e5edafd991d036b6315706d69f245af65` | `01a22a74-5885-7a22-bc53-50175e49cab4` | `01a22a74-5a74-76a0-980c-91458ae4f4dd` | `SUCCEEDED`、report verdict `OK` |

3 invocationともerror null、usage null、remote completedでした。review段階は、限定的な直接activity確認で`git diff -- src/bounds.py tests/test_bounds.py`の実行開始03:16:44.909 UTC、出力03:16:45.484 UTC、完了03:16:45.588 UTC / exit 0を確認しました。出力は期待するsource一行差分で、test fileの差分はありませんでした。operatorの13-check報告と、この直接activity確認は出所を区別しています。

## STOPPED履歴と現在の結果

最初のoperator `result_inspection`はHTTP errorなしで`needs_reconciliation/strict_execution_uncertain`としてSTOPPEDとなり、その時点で独立post-testは行われませんでした。後の同一runへの限定read-only診断では現在projectionが`succeeded`でresultありでした。記録済みRuntime証跡:

- Bridge lifecycle: spawn成功03:14:02 UTC、running 03:14:14、worker exit 0は03:18:00。
- Worker lifecycle: bootstrap、`dbos_ready`、`workflow_started`は03:14:13頃。
- DBOS status `SUCCESS`、strict terminal `succeeded`、worker entry `completed` / exit 0。
- Agent invocationは3件完了し、ledger上のowned handleは3件。

元のSTOPPED結果は保持し、PASSで置き換えません。operatorは後から同じworkflow resultをread-only GETで再開し、validate/register/run POSTを追加しませんでした。その後、独立post-testを含む13/13 PASSを報告しました。

## 原因評価と限界

STOPPEDとなったGETの正確な時刻とresponse bodyはありません。一時的なfinalization窓は候補です。strict terminalは03:17:59.388 UTC、entry statusの`completed`は03:18:00.141 UTCに記録され、差は約0.753秒でした。この間のresult inspectionでは、terminal成功後・entry完了記録前の状態を観測し得ます。DBOS file作成後にstatus schema/rowがまだ読めない起動初期化窓も別候補です。どちらも今回のSTOPPEDの直接原因とは確定していません。

以前のstrict-startup `OwsError`の原因、および他runと原因が共通かも未解決です。follow-upの[Issue #221](https://github.com/weito-crowry/CodexBridge/issues/221)はopenです。D4 rewindは未完了で、以前長時間実行後に中断したisolated fake-provider DBOS testも未解決です。

read-only SQLite調査後にSHM timestampが変化した観測がありますが、読み取りとの因果は不明です。復元はしていません。この文書closeoutのため、稼働Bridge、config、DB、旧run、fixtureへの追加アクセスは行っていません。

## 以前の試行は別証跡として保持

前回のrun `run-ae7df71f82c64d2287ae1390d6c21487`はWorkflow `succeeded`でも、受入は11/13 PASSでFAILでした。初回reviewとCombinedは`UNKNOWN`でした。補足review turn `01a22a62-942f-7c20-bba8-42c7ab41761d`はread-only diff commandを独立実行して`OK`を返しましたが、元runの保存結果は変更していません。元のFAILと補足review証跡は[recipe履歴](d4-i1-single-repair-recipe/README.md)と[Issue #206記録](../../development/issue-206-strict-startup-lifecycle.md)に残しています。

## Closeoutの境界

記録したfixtureとrunに対するD4 current operational scopeは受入済みです。formal design statusはDRAFTのままです。D5 structured loopは未着手、D7 GitHub連携/PR運用は対象外です。このcloseoutで変更したのは文書だけです。Runtime、saved definition/contract、test、fixture、Bridge、DB、runを変更・restart・replay・再送していません。
