# D8-I7-C: 一覧性能阻害とGUI表示の限定修正

- **状態:** I7-Bで見つかったrun/definition list遅延とGUI表示不具合を限定修正し、isolated testsと同じlocal stateを用いたread-only測定を実施。I7-D1でsummary HTTPを確認し、I7-D2ではQt non-2xx error分類を限定修正。I7-E operator GUI再確認でConsole所有Bridge起動後の一覧・定義名・graph labelを確認した。D8 formal designは **DRAFT**。
- **base:** `39a219ba6cb15bbf2f384420b34038a3a4d47e04`。
- **Issue:** #242は一覧GETの部分改善を記録するがopenのまま。#245は[I7-B証跡](D8-I7B-live-acceptance-evidence.md)をChatGPTがレビューするまでopen。

## 1. 原因の切り分け

I7-Bのoperator dogfoodではrun listのlimit 100/1がtimeoutし、definition listは25秒を超えた。現在のWindows local stateをread-onlyで確認したところ、request ledgerには20 run rows、definition storeには23 definitions/24 revisionsがあった。

従来のrun listは返す各rowについてsnapshot取得と`_inspect_run`を行う。D6 reserved runではreservation verificationがpinned snapshotを開き直し、root/child graphを再検証・再compileする。profileではlimit 1でも`verify_reserved_d6`と`D6PinnedRevisionSnapshot.reopen_from_binding`が時間の大半を占めた。`project_d6_tree_status`自体は比較的小さかった。20件の既存runに対するverified limit-50 readは60秒内に完了せず、read-only呼出しを中断した。DB/manifest/treeを修復する操作は行っていない。

従来のdefinition listは各latest revisionの`_revision_from_row`、official OWS validationおよび`_validate_d6_graph`を通り、D6 nested graphを再帰的にcompile/validateしていた。profileでは`_validate_d6_graph`とschema validationが時間の大半を占めた。

## 2. GUI向けsummary経路

既存のauthoritative HTTP list、MCP list、個別detail、definition graphの意味は変えず、Console専用のsummary GETを分離した。

- Workflow run summaryは既存request ledgerから限られたidentity/timestampだけをreadonlyで読む。ledger stateをstatusとして返さず、`status: unknown`と`status_verified: false`を返す。worker status、manifest、DBOS treeを検証しない一覧表示用であり、run admissionやbusiness result判断には使わない。run detailを開く従来経路はauthoritative inspectionを続ける。
- Definition summaryはread-only strict storeのpaged queryでID/latest revision/timestampsとbounded YAML parseから得た`document.name`のみを返し、`verification_status: unverified`を付ける。source、contract、ETag、graph validityは返さない。選択後の既存detail GETがsource/contract/ETagとrevisionを検証し、latest detailだけがlist rowの名前を更新する。過去revisionの名前はlatest rowを上書きしない。
- Consoleはsummary routeを使うが、既存HTTP/MCP list契約は変更していない。保存成功後は保存revisionのdetailを読み、成功表示とnameを維持する。detail再読込が失敗しても再mutationせず、全definition list refreshで成功表示を消さない。

## 3. 同じlocal stateでのreadonly計測

稼働Bridgeのprocessは更新前コードを保持しているため、改修後のproduction APIを呼び直していない。前後は同じWindows local request/definition databasesに対する直接関数計測であり、transport latencyやproduction processを含まない。JSON bytesはその場で組み立てたsummary payloadのUTF-8 byte countであり、HTTP frame sizeではない。

| 経路 | Limit | Rows | 時間 | JSON bytes | 備考 |
| --- | ---: | ---: | ---: | ---: | --- |
| Verified run list（改修前） | 1 | 1 | cold 10.899 s; 次process 1.817 / 1.631 s | — | 各rowのauthoritative D6 inspectionを含む |
| Verified run list（改修前） | 50 | 20 | 60 s以内に未完了 | — | read-only計測を打ち切り |
| GUI run summary（改修後） | 1 | 1 | 7.6 ms | 313 B | statusはunknown/unverified |
| GUI run summary（改修後） | 50 | 20 | 5.2 ms | 4,818 B | 同じ20-row request ledger |
| Verified definition list（改修前） | 1 | 1 | 12.077 s | — | D6 graph/schema validationを含む |
| GUI definition summary（改修後） | 1 | 1 | 21.8 ms | 483 B | source/contract/ETagなし |
| GUI definition summary（改修後） | 50 | 23 | 650.0 ms | 5,925 B | page末尾、cursorなし |

改修前後は同じstateと読取件数で比べた。ただしcold/warm I/Oがそろったbenchmarkではなく、production HTTP stopwatchと同一条件の性能保証ではない。改善値はGUI用summary readに限り、従来のverified API latencyが改善したことを意味しない。対象データで新summary readは概ね1秒未満だった。Bridge再起動後の実機GET確認を次工程に残す。

## 4. GUI表示修正

- Definition graphの`QGraphicsTextItem` labelはPython wrapperの参照が失われ、scene内のnode rectangleだけが表示されるケースがあった。scene label wrapperをwidgetが保持し、plain textと固定contrast foregroundを設定した。node selection、hit testing、rename、child scope、zoomは変えない。
- Execution graphはpaletteに応じてdark/light fillとtext colorを既に選ぶ実装だったため、変更せずoffscreen image testでlight/dark双方を確認した。
- Definition detailの有効なlatest revisionから`document.name`とrevisionをlist rowに反映する。過去revisionはlatest labelを更新しない。保存成功直後のrowはsummary状態として表示し、detail再読込成功でverified markerへ更新する。detail再読込失敗は保存成功と区別したmessageで示し、requestを再送しない。

日本語localeを追加し、既存英語keyと同じUI状態を維持する。

## 5. 検証

Windows native `scripts/test_windows.ps1` focused runで**255 passed、1 skipped**（directory symlink作成に必要なWindows privilegeなし、exit 0）。対象はConsole client/controller/definitions/dialog/graph、workflow service/API、definition HTTP/MCP API、D6 graph API。

別のdark/light paint確認は**2 passed**。変更17 Python filesの`ruff check`はpass、format checkは`workflows/api.py`を除く16 filesでpass。`workflows/api.py`のformat checkは、今回変更していない`_parse_projection_version`の整形差のみでexit 1（I7-A記録の既存format baselineと同じ箇所）。`mypy`は変更10 source filesで問題なし、変更17 Python filesの`compileall`もpass。`ja-JP.json`は重複keyなしのvalid JSON、6文書の相対Markdown linksと`git diff --check`もpassした。

最終のAPI readonly summary、保存後name更新、definition/execution graphのdark/light paintを選んだ5件の再実行も**5 passed**（6.13秒、exit 0）。

実状態計測とtestsはmode=ro/query_only DB readsを使った。production Bridgeへの追加request、definition/run mutation、run/Agent実行、Bridge restart、state migration、venv変更は行っていない。運用中processは修正前codeのままである。

## 6. 残件

- I7-D1の再起動後HTTP計測ではrun summary 20 rows/38.8 ms、definition summary 23 rows/945.9 msだった。対象runのdetail/tasks/events/resultは200で、3 scopes/3 attempts/22 occurrences/57 accepted eventsとpinned revision 1をread-only確認した。後続のI7-EでoperatorがConsole所有Bridge起動後にGUI一覧を再確認し、#242のverified list latencyとは区別してConsole summary表示の実機scopeを確認した。詳細は[I7-D2 transport記録](D8-I7D2-console-workflow-list-transport.md)と[I7-E closeout](D8-I7E-operational-closeout.md)を参照。
- summary status/nameはunverifiedと明示し、選択後detail readがauthorityとなる。既存HTTP/MCP verified list latencyは変更していない。
- I7-Bの実機GUIで観測したrun list limit 1/100のtimeout、definition list timeout、node label不具合と、I7-Eのoperator再確認は[I7-B evidence](D8-I7B-live-acceptance-evidence.md)および[I7-E closeout](D8-I7E-operational-closeout.md)を参照する。既存pure runを再実行していない。
- #242はverified list性能未改善のためopen。#245はmerge後にChatGPTがclose判断する。#221/#243/D7証跡/I2-B2除外方針は維持。formal D8はDRAFT。

## 7. 参照

- [D8-I7-B実機受入証跡](D8-I7B-live-acceptance-evidence.md)
- [D8-I7-A統合試験・受入準備](D8-I7A-integration-acceptance-preparation.md)
- [D8-I7-D2 Console一覧transport確認](D8-I7D2-console-workflow-list-transport.md)
- [D8-I7-E運用closeout](D8-I7E-operational-closeout.md)
- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [Workflow設計README](../README.md)
