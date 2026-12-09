# D8-I7-E: operator実機受入と限定scope closeout

- **状態:** I0–I7の記録済み製品scopeを限定受入。formal D8 designは **DRAFT** のまま。
- **branch/base:** `codex/workflow-d8-i0-design` / `a878b7b77201fed632e48c5968f372a3b130beb8`
- **根拠:** operatorの通常起動後のGUI screenshots、I7-B既存run証跡、I7-D1 HTTP readonly測定、I7-D2 Qt client smoke/focused tests。
- **範囲外:** 新規実行、追加API呼出し、Bridgeの停止・再起動、設定/state変更、MCP live parity、Issue close。

## 1. 判定

現在のD8 operational scopeを、記録した条件と範囲に限り受入済みとする。保存定義管理、graph editor、immutable revisionを指定したrun開始、schema 2実行証跡API、root execution graph、一覧性能・表示改善を含む。これは全設計ケースの受入でも、formal D8 design承認でもない。

operatorの最終確認で、I7-D2後も稼働BridgeがConsole外部管理として残り、Mainのready表示とWorkflow API readinessが一致しない状態を確認した。外部Bridge listenerをoperatorが停止して消失を確認した後、checkoutからConsoleを起動すると、run一覧と対象runの管理画面が表示された。これを今回確認できたWorkflow unavailableの起動所有者不一致として記録する。Bridgeが残存した経緯と、I7-D1以前のGUI `network_error`に対応する具体的なHTTP statusは確定していない。

## 2. operator実機確認

以下はoperator報告とscreenshotsによる確認であり、Codexが今回実機を操作した結果ではない。

| 確認項目 | operator確認結果 |
| --- | --- |
| 起動状態 | 最初はMain ready、Workflow unavailable、runtime表示は「外部管理」。MCP/UIの両listenerはD1時と同一のprocessが所有していた |
| 通常のConsole管理へ移行 | operatorがそのlistener ownerを停止し、両portのlistener消失を確認後、checkoutから`uv run codex-bridge-console`を起動 |
| run一覧 | 一覧が表示され、run statusは設計どおりunverified表示 |
| 対象run detail | succeeded、worker completed、terminal=true、errorなし。run ID等は[I7-B証跡](D8-I7B-live-acceptance-evidence.md)を参照 |
| execution graph | pinned root revision 1を表示。coverageは`partial / workflow_not_confirmed`、excluded=0、omitted=0。rootとchild 2件のscope tree、完了観測node、attempt/iteration表示を確認。node labelは読める |
| 保存定義一覧/detail | root、child等の名前を確認。root latest revision 2、selected revision 2、detail `document.name`一致 |
| definition graph editor | root 4 nodeすべてのlabelを確認。fit表示では文字が小さいが描画されている |
| I7-CのGUI不具合 | run list timeout、保存定義名欠落、graph label不可視の3件を再確認し、いずれも解消を確認 |

runのbusiness result、実行ID、revision pin、child receiptの結果値はI7-B2の既存証跡を参照する。I7-Eでは新しいrunを開始していない。

## 3. operatorが今回操作していない領域

events tabの内容、child graph drilldown、全iterationの個別表示、poll間隔、terminal後の自動poll停止は今回のscreenshotsでは確認していない。これらは既存のisolated automated testsの証跡に留まり、手動実機確認済みとは扱わない。MCP workflow permissionsは空のためlive HTTP/MCP parityは **NOT_RUN**。稼働processのloaded source SHAも独立確認されておらず、現在のcheckoutと新summary routeへの応答だけを確認根拠とする。

## 4. I7-D1/D2の測定と経緯

ここに示す値は既存記録値であり、I7-Eで再計測していない。

| 検証 | 記録値 |
| --- | --- |
| I7-D1 HTTP run summary | 200、20 rows、38.8 ms、4,818 B |
| I7-D1 HTTP definition summary | 200、23 rows、945.9 ms、5,925 B |
| I7-D1 HTTP detail/tasks/events/result | 6.537 s / 1.039 s / 0.703 s / 0.387 s。3 scopes、3 attempts、22 occurrences、57 accepted events |
| I7-D2 real Qt `ApiClient` smoke | run/definition summaryとも200。20 rows/83.2 ms、23 rows/702.3 ms |
| I7-D2 client修正 | summary GETの403/404/500を`network_error`へ潰す誤分類を修正。focused suite 108 passed |

I7-D1のresult envelope比較は誤った比較方法だったため、不一致という結論を採らない。期待resultとの一致はI7-B2の保存済み受入証跡を正とする。I7-D2の元GUI失敗に対応するHTTP statusは未記録のため、確定できない。

## 5. 統合検証と限界

I7-Aの全体pytestは5,208 collected、5,169 passed、12 failed、27 skippedだった。12 failureのうち7件はD8変更起因として修正し、その後のfocused suiteはpassしたが、全体pytestは再実行していない。残る5 failure（既知Console 4件とWorkflow D3 isolated fixture 1件）はI7-A時点の再現結果であり、今回のI7-Eで再試験していない。I7-C focused suiteは255 passed/1 skipped、I7-D2 focused suiteは108 passedとして各記録に残す。

したがってI7-Eの運用受入は、operatorが画面で確認した正常表示と既存のisolated automated証跡に限定される。MCP live parity、全体suiteの修正後結果、前節の未操作GUI領域は受入根拠に含めない。

## 6. 継続課題と変更しなかった項目

- **#245:** historical v3のinvalid projection解消、isolated HTTP/MCP parityとtamper回帰、およびI7-B1のread-only確認をclose判断材料として引き継ぐ。merge後にChatGPTがreviewしてclose可否を判断する。このcloseoutではissueを変更しない。
- **#242:** Console summary経路の実用性は確認したが、authoritative verified list性能は未改善のためopenを維持する。
- **#221/#243:** 既存状態を維持する。D7受入証跡は変更しない。
- **I2-B2:** D8範囲から除外した方針を維持する。
- **formal status:** D8は **DRAFT**。

外部管理時のWorkflow unavailable理由をより説明するUI、外部managed Bridgeの残存・通常終了経路の原因、画面全体の横scroll/情報pane幅、graph fit時の文字サイズは別issue候補として記録する。今回修正・issue起票はしない。

## 7. 関連記録

- [I7-A統合試験・受入準備](D8-I7A-integration-acceptance-preparation.md)
- [I7-B実機証跡](D8-I7B-live-acceptance-evidence.md)
- [I7-C一覧性能・GUI修正](D8-I7C-list-performance-and-gui-fixes.md)
- [I7-D2 Console一覧transport](D8-I7D2-console-workflow-list-transport.md)
- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
