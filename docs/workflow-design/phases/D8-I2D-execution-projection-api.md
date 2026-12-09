# D8-I2-D: execution evidence tasks/events API

- **状態:** 承認済みI2-D scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。
- **基点:** I2-C3受入済みcommit `c48d4275a325963c17e38b18d0030bf7b57a50d3`。
- **対象:** 既存tasks/events HTTP GETとMCP `workflow_run_tasks` / `workflow_run_events`。
- **範囲外:** I2-B2 checkpoint拡張、definition GUI、I3/I5、GUI/client変更、MCPの他tool、DBOS/worker/serializer/journal writer/schema変更、migration、実運用run、#245 close。

## 1. version negotiationと互換性

HTTP tasks/events query、既存MCP toolsの引数、WorkflowServiceのkeyword-only引数に`projection_version`を追加した。対応値は整数`1`と`2`。HTTP queryは重複・bool表現・範囲外値を`invalid_version`、未知queryを`invalid_query`として拒否する。MCP/serviceもPythonの`bool`を整数として受け付けない。

省略時とversion 1は従来のschema 1を返す。HTTP/MCP adapterはversion 1のときserviceに新しいkeywordを渡さず、旧fake/service署名との互換性を保つ。D6 v3ではversion 1がI2-C3 readerを呼ばない。version 2をlegacyまたはSTRICT_V2 runへ要求した場合は、従来と完全に同じschema 1 payloadへ明示的にfallbackする。consumerは`schema_version`でwire形式を判定する。

version 2のD6 v3 inspectionのみ`include_execution_evidence=True`を既存tree projectionへ伝え、同じ最終validated tree observation由来のprivate evidenceを保持する。status、result、worker liveness、terminal再確認、read authorizationは既存inspectionのまま。reconciliation、integrity invalid、failed-to-startの証跡は公開しない。新規tree scan、追加DBOS inspection、repair、書込み、worker操作は行わない。`_verified_run_source`による既存のpinned source再検証は維持する。

## 2. tasks schema 2

schema 1の`workflow_id`、`run_id`、authoritative `workflow_status`、strict metadata、root pinned static graph、`snapshot_version`を維持し、次を追加する。

- pinned root `root_definition_id` / `root_definition_revision`。
- `execution_scopes`: rootと検証済みchild identity、parent link、childの既存5状態、観測済み時刻。
- `attempts`: scope identity、attempt ID、`observed_returned` / `observed_raised` / `open`、event count。
- `node_executions`: root run、execution/scope/revision、node pointer、iteration vector、attempt ID、task ordinalで区別したtask occurrence。startedと対応するcompleted/failed/controlledのみを集約する。
- scope/attempt/node occurrence/Agent/checkpointのvalue-only allowlistと、`journal_summary`、coverage、reason、total/returned/truncated count。

旧`nodes[].state`は`unknown`、`completion_observed=false`のままで、root成功から全node成功を推定しない。attempt returnはDBOS terminal/business successを意味しない。checkpointのpickle本文、prompt、input/output、result値、workspace path、例外本文は出力しない。Agent/checkpointはC3/A/B1で検証済みのfieldだけをscope identity付きで公開し、node eventとの因果関係を推測しない。

graph上限は256 nodes / 1,024 edges、node occurrenceは512、scope/attempt/Agent/checkpointは各256。全体wire上限は`snapshot_version` overhead込み256 KiB。超過時は古い動的recordから決定的に縮小し、必要ならedge/nodeを縮小してdangling edgeを残さない。totalとreturnedを分け、truncated時はcoverageをpartialにする。最終payloadを含めて既存snapshot version helperで`sha256:`を計算し、同じ観測の再取得は同一versionになる。

## 3. events schema 2とcursor race

eventsは既存exclusive `after_id`とlimit 1–100を使い、C3 root journalの`event_id`順を返す。これはDBOS global chronologyではない。eventはattempt ID/sequence、scope identity、kind、観測時刻、node pointer/vector/ordinal、C2のbranch/loop/control/failure allowlistのみを持つ。Agent/child synthetic eventを作らない。既存128 KiB page cap内で安全なevent prefixを返し、`next_after_id`は返した最後のevent IDに合わせる。`latest_event_id`は採用eventではなくreaderが観測した最大IDを示す。

reader summaryの`retry_from_event_id`は、tree取得後に現れた未検証child scopeの最小event IDである。そのID以上は当pageで返さず、cursorを進めない。未検証attemptより前に返せるeventが尽きた場合は`has_more=false`と`retry_pending=true`を返すため、callerはpoll間隔を置いて同じcursorを再確認する。`after_id >= retry_from_event_id`の場合は`reset_required=true`と`retry_after_id=barrier-1`を示すが、サーバーはcursorを勝手に巻き戻さない。恒久的なinvalid attempt/orphanはreader summaryの除外数に現れ、accepted eventに対する`has_more`判定には含めない。journal unavailable時は入力cursorを保つ。

cursorは`(run_id, projection_version)`に結び付ける。schema 1と2で同じcursorを混用しない。unknown child raceのretryはtight loopにせず、次回pollまで待つ。

## 4. transport

- HTTP: `GET .../{workflow_id}/tasks?projection_version=2`、`GET .../{workflow_id}/task-events?projection_version=2&after_id=...&limit=...`（eventsの実routeは既存`task-events`）。
- MCP: 既存`workflow_run_tasks`と`workflow_run_events`にoptional `projection_version=2`を追加。tool name/countとread permissionは維持。
- HTTP/MCPはいずれも同一WorkflowService/projectorを使い、legacy/STRICT_V2 fallback、D6 v3 schema 2、cursor/page結果を同じpayloadで返す。
- MCPの256 KiB response cap、HTTP認証/routing、既存service error mappingを維持。GUI/clientのversion 2 opt-inはI5。

## 5. focused verification

Windows native `scripts/test_windows.ps1`の一意で短いbasetempを使った。最終focused suiteは **110 passed / 1 skipped**（exit 0、4分13秒）。skipはWindowsでsymlinkを作れなかった既存task projection test。このsuiteは追加のrecovery transport・cursor再検証・snapshot version試験を含む。別途、最終小修正前の広いfocused suiteはD6 I4回帰も含め **125 passed / 1 skipped**（exit 0、10分15秒）。追加したrecovery transport testの初回はMCP `CallToolResult`の誤った属性名`isError`で失敗し、正しい`is_error`へ直して最終suiteで再実行した。

隔離D6 API-to-worker fixtureではroot/child pure runを使い、実WorkflowServiceを通るHTTPとin-process MCPがtasksとeventsのversion 2 payloadを一致して返す。fixtureには3 verified attempts、57 accepted journal events、22 node occurrencesがあり、HTTP/MCP各events先頭pageは7件。schema 2のtasks readは同一`snapshot_version`を再現し、version 1ではreader呼出0、version 2では各要求ごとのreader呼出を確認する。run-local state filesのread前後digestが不変で、static node stateはunknown、child scopeはreceipt verified、result statusはsucceededのまま。入力値`NG`/`OK`、graph attributesはwireに含まれない。

isolated interrupted root/child crash/recovery fixtureでは6 attempts / 121 accepted eventsをreaderが採用し、同じrootの前後attempt IDを別に返す。実journal evidenceを使ったHTTP routeとin-process MCPのtasks payloadは一致し、limit 37のeventsをそれぞれ4ページで取得、両方とも重複なく121件すべてを返し、HTTP/MCP page列も一致した。fixtureのjournal bytesとSQLite sidecar bytesはprojection前後で不変。未検証scopeのbarrier、accepted残page中の`retry_pending=false`、barrier待ちの`retry_pending=true`、cursorがbarrierを越えた場合の明示reset cursorもreader/projection testsで確認する。

この検証はisolated native fixtureに限る。production smoke、Bridge再起動、full pytest、I3/I5 GUI、実運用runは行わない。I2-B2のpickle解析は行わず、I2-B2の必要性もこのsliceでは再評価しない。

## 5.1 I3-A時点の互換修正

I3-A実装に合わせた2件の小さなI2-D回帰修正をcommit `9e066318f7b8b7befe2fb850e9d6d4ee0aa3f566`へ含めた。`projection_version`の極端に長い数字は`int()`変換前に長さ制限で拒否し、query errorを`invalid_version`のままにする。events responseがbyte capに達した時に`has_more=true`なら`retry_pending=false`とし、barrier待機状態と区別する。各回帰を含むI3-A focused suiteは124 passed。I2-Dの他の設計・wire contractは変更していない。

## 6. 残件

- **I3:** 保存定義管理GUI、YAML/contract validation、revision/create/update/saved start。
- **I5:** version 2 opt-in実行GUI、iteration/tree/drilldown、可視時pollingとstale response抑止。
- **I6:** tasks/events以外で不足が確認されたMCP toolのHTTP parity。
- **I7:** 統合/限定実機受入、GUI acceptance、実運用最終read-only確認。
- **I2-B2:** C/Dの直接観測で目的を満たすためD8範囲から除外。pickle本文は読まない。別の必要性が判明した場合のみ将来再検討する。
- **I3-A:** [保存定義管理GUI](D8-I3A-saved-definition-management.md)で一覧・revision・YAML/contract・validate/create/updateまで実装。saved run startはI3-B。
- **#245:** このsliceだけでは実行証跡全範囲や一般受入を扱わないためopenのまま。#221/#242/#243およびD7証跡は変更しない。

## 7. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I2-C3 reader](D8-I2C3-node-observation-reader.md)
- [I2-C2 journal schema v2](D8-I2C2-loop-control-observation.md)
- [D6 native interrupted recovery fixture](../../../tests/test_workflow_d6_i3a_native_child_execution.py)
- [D6 HTTP/MCP integration fixture](../../../tests/test_workflow_d6_i5c2_production_integration.py)
- [GitHub Issue #245](https://github.com/weito-crowry/CodexBridge/issues/245)
