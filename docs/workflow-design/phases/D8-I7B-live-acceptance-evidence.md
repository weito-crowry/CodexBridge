# D8-I7-B: 通常再起動後の実機受入証跡

- **状態:** operator報告に基づく限定scopeの実機受入を記録。D8 formal designは **DRAFT**。
- **実施者:** operatorによるGUI操作とread-only HTTP確認。MCP parityは未実施。
- **保護境界:** 既存runの再実行、履歴のbackfill、追加run開始、Agent実行は行っていない。

## 1. #245 historical runのread-only確認

対象の既存D6 v3 runについて、HTTP tasks/eventsのversion 1とversion 2がいずれも200を返した。version 2のinspectionでは`run_integrity_invalid`は再現せず、3 execution scopesを確認した。coverageは`partial`、reasonは`workflow_not_confirmed`、過去runにはnode journalがなく`journal_missing`として扱われた。履歴の補完や修復は行っていない。

これは以前のinvalid projectionが解消したread-only証拠であり、historical node evidenceの完全性やHTTP/MCP parityを示さない。#245はIssue closeを含む最終判定までopenのままとする。

## 2. Saved definition GUIと一回のpure run

operatorは既存許可root内の専用workspaceを使い、新規child definitionとroot definitionのrevision 1/2をGUIから保存した。Graph editorによるnode renameはYAMLへ反映され、root revision 1を明示選択してrunを一度だけ開始した。runは`succeeded`となり、事前に指定したbusiness resultと一致した。後続revisionのrenameがpinned revision 1へ混入していないことを確認した。

read-only schema 2 projectionで、2 child receiptsが`receipt_verified`、execution scopes 3、attempts 3、node occurrences 22、accepted journal events 57、excluded 0、open attempts 0だった。operator報告のHTTP所要時間はtasks 593 ms、events 611 ms、result 351 ms。

これは一回の正常系root/child runに限る。Agent/Git作用、recovery、異常系、MCP実機transportは含まない。MCP Workflow permissionsが未設定だったためMCP parityは**NOT_RUN**。loaded source SHAも独立確認できていない。

## 3. GUIで観測した不具合

同じGUI dogfood中に以下を確認した。

- Workflow run listはlimit 100と1のどちらもtimeoutした。
- Saved definition listは25秒を超えて応答しなかった。
- definition graph nodeが白背景・白文字となり、labelを読めなかった。
- 保存直後のdefinition list rowはnameが空だった一方、選択したdefinition detailには正しい`document.name`があった。

性能・表示の原因調査と限定修正は[D8-I7-C記録](D8-I7C-list-performance-and-gui-fixes.md)に分ける。稼働Bridgeを停止せず、operatorが確認した結果とその後の隔離readonly計測を区別する。

## 4. 受入範囲と残件

- #245のinvalid projection再現は確認されなかったが、historical journalは存在せずpartialのまま。Issue closeはChatGPTのレビュー判断に残す。
- #242は一覧timeoutと今回のGUI専用summary改善を記録する。既存のauthoritative list/MCP経路は変更しておらず、Issue全体はopenのままとする。
- `#221`、`#243`、D7既存証跡、I2-B2除外方針は変更しない。
- I7-C修正後のコードを通常Bridge再起動後に確認する作業は別途残る。今回のI7-B dogfoodを再実行する必要はない。

## 5. 参照

- [D8-I7-A統合試験・準備](D8-I7A-integration-acceptance-preparation.md)
- [D8-I7-C一覧性能・GUI修正](D8-I7C-list-performance-and-gui-fixes.md)
- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [Workflow設計README](../README.md)
