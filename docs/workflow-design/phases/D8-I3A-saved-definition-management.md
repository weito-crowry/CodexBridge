# D8-I3-A: saved Workflow definition management GUI

- **状態:** 承認済みI3-A scopeを実装し、focused verification済み。D8 formal designは **DRAFT**。
- **基点:** I2-Dの小規模互換修正を含むcommit `9e066318f7b8b7befe2fb850e9d6d4ee0aa3f566`。
- **対象:** 既存Workflow管理画面から開く保存定義一覧・revision参照・YAML/contract編集・validate/create/update。
- **範囲外:** saved run start、graphical editor、execution graphの変更、I6の他MCP parity、I7統合/実機受入。

I3-Aの後続sliceとして、保存済みrevisionのrun startとrun管理画面への接続を[I3-B実装・受入記録](D8-I3B-saved-run-start.md)に記録した。I3-BはI3-Aのdefinition editing機能を変更せず、D8 formal designは引き続きDRAFTである。

## 1. 画面と編集モデル

既存`WorkflowManagementDialog`に「Saved definitions」入口を追加し、専用のnonmodal `WorkflowDefinitionsDialog`とcontrollerを開く。画面は左右`QSplitter`で、一覧側にdocument name、latest revision、definition ID、更新時刻、手動更新、cursorによるLoad more、New definitionを置く。詳細側はID、latest/selected revision、readonly metadata、ETag（画面外で保持）、max live Codex jobs、YAML source、optional contract JSONを表示・編集する。revision selectorで過去revisionを参照し、過去revisionはreadonly。更新draftは最新revisionを基準にする。

YAML editorは入力sourceをそのまま保持し、GUIでparse/reformatして保存しない。contractはraw JSONとして保持し、未知fieldを削らずserver validationに渡す。既存contractを空欄やcheckbox操作で暗黙削除できない。contractなしと明示的contract提供は区別する。semantic validationは既存serverを正本とし、client側ではsource長、JSON形状、request上限などを確認する。Validate結果はdraft fingerprintに結び付き、内容が変わればstale扱いになる。

定義名の別metadata fieldは作らず、YAMLの`document.name`を利用する。GUIが扱えないYAML構造や未知項目を黙って失わない専用graph editorはI4以降の対象であり、この画面はsource編集として扱う。

## 2. APIと競合・再試行

Console API clientは既存UI APIのlist/detail/revision/validate/create/update endpointsを利用する。updateはbodyのserver `etag`と一致するstrong `If-Match`を付ける。GETのresponse cap、mutationのrequest cap、token、timeout、abortと既存workflow signalを再利用する。409/412はHTTP statusと安全なerror codeを保持してdraftを残す。

create/updateを押した時点でmutation UUID、body、ETagをfreezeする。結果不明の通信失敗やuser cancellation後のRetryは同じUUID/body/ETagのみを送る。新IDでの自動再送はしない。412 conflict後にlatestを読み直す場合は明示操作とdraft破棄確認を経る。save成功はresponseのdefinition ID/revision/ETagを照合し、saved revisionを再取得する。成功後のdetail read失敗は再mutationを起こさない。

定義一覧画面は自動pollしない。controllerは手動read、single in-flight、token/selection epoch、stale response拒否、close時abortを持つ。定義dialogが開いている間は既存run一覧のpollingを止め、読み取りrequestだけ必要に応じて中止する。既存run start mutationはabortせず、saved-definition dialogとの同時startを防ぐ。

## 3. focused verification

Windows nativeの`scripts/test_windows.ps1`経由で対象Console/API/UIとdefinition server API、I2-D回帰を実行し **124 passed**（exit 0）を確認した。翻訳カタログの既存focused testも **31 passed**（exit 0）。対象にはAPIのlist/detail/revision/validate/create/update、PUT/ETag/safe error、request/response cap、controller paging、unknown outcomeの同一mutation再試行、412 conflict時draft保持、validate fingerprint失効、token/close時のstale response抑止、新旧画面の相互排他、dialog revision readonly/contract保護を含む。対象Ruff check/format、5 Console moduleのmypy、compileall、ja-JP locale JSON parse、`git diff --check`も通過。

このテストではQt offscreenのfake manager/controllerを使った。手動GUI dogfood、実Bridge接続、full pytest、production Workflow runは実施対象外である。

I2-Dに隣接して次の2件もfocused回帰とともに修正した。極端に長い数字の`projection_version`を`int()`に渡す前に桁数で拒否し、`invalid_version`を維持する。events pageがbyte capに達して`has_more=true`になる場合、barrier待機を意味する`retry_pending`をfalseにする。I2-Dのその他のwire設計は変更していない。

## 4. 残件

- **I3-B:** [saved run start](D8-I3B-saved-run-start.md)はfocused verification済み。manual GUI dogfoodはI7に残る。
- **I4:** graphical editor、構造を損失しないscope/property表現とround-trip。
- **I5:** execution graph/iteration/tree/drilldown UIとI2-D schema 2 opt-in。
- **I6/I7:** 他MCP tool不足の確認、統合・限定実機受入。
- **I2-B2:** C/Dの直接観測で今回の目的を満たすためD8 scopeから除外。pickle本文の解析は実施しない。別の必要性が判明した場合のみ将来再検討する。
- **#245:** I7までopen。#221/#242/#243およびD7受入証跡は変更しない。

## 5. 参照

- [D8-I0初期設計](D8-I0-gui-mcp-management.md)
- [I3-B saved run start](D8-I3B-saved-run-start.md)
- [I2-D execution evidence API](D8-I2D-execution-projection-api.md)
- [Workflow定義API](../../../tests/test_workflow_definition_api.py)
