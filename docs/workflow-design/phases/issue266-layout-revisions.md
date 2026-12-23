# Issue #266: 独立したグラフLayout Revision

## 目的と境界

Issue #266は、実行構造を記録するimmutable definition revisionと、表示上の配置・表示情報を分離して保存する。layout変更はYAML、contract、definition revision/hash/ETag、run binding、実行台帳へ影響しない。各snapshotは`definition_id`と正確な`definition_revision`に結び付け、旧definitionや過去runの表示に最新revisionの配置を流用しない。

### 実装Phase

| Phase | 範囲 | 状態 |
| --- | --- | --- |
| L1 | 独立SQLite snapshot store、座標とshapeのv1 payload、CAS、履歴・exact read REST API | 実装済み |
| L2 | 座標とshapeの保存・復元・reset | L2-A read/applyとL2-B save/discard/resetを実装 |
| L3 | 実行グラフとのlayout共有 | 後続 |
| L4 | definition revision作成時の明確なnode対応だけを引き継ぐ処理。過去layoutは維持し、未対応nodeは自動配置へ委ねる | 後続 |
| L5 | Workflow単位の`flow_direction`。座標とは独立し、座標移動では変更しない | 後続 |
| L6 | node-local custom portsとedge endpoint override | 後続 |
| L7 | 表示名および属性ラベル等の表示専用metadata | 後続 |
| L8 | 型別property UI | 後続 |

L2-Aは保存済みdefinition revisionに結び付いたlayoutを読み取り、正確なlayout revisionと取得済み状態を定義グラフの表示baselineとして保持する。取得中にpreviewやnode-move gestureが変わった応答は適用せず、現在のpreviewを保つ。L2-BはGraph Editから全scope snapshotをCAS保存し、baselineへの変更破棄と空snapshotへの自動配置resetを提供する。競合または保存結果不明のときはpreviewを保持し、明示的にbaselineを再取得してから保存できる。layout previewの差分はdefinition YAMLのdirty状態と独立して扱う。以降のPhase順は承認済みロードマップを維持し、実装sliceを理由に並べ替えない。Issueおよび関連TaskHubコメントで追加された表示名、port、flow direction、property UIの要件はそれぞれのPhaseで接続する。L1のshapeは既存preset enumのみを扱い、仮想graph要素、edge、自由なportは保存しない。

### L2-B Console操作

- Console clientは`PUT /layout`に`expected_layout_revision`と完全な`layout` snapshotを送る。保存対象は正確なloaded definition ID/revisionとlayout baseline revisionに結び付く。
- 保存可能なのはcleanな保存済みdefinitionのGraph Edit previewで、baseline取得済み、previewに実差分があり、node-move gestureがない場合だけ。shape-only差分は実nodeの現在座標もsnapshotへ含める。
- 保存snapshotはbaselineの未表示scopeも引き継ぐ。shapeの自動presetへの変更はsaved shape overrideの削除として保存し、保存済みshapeへの復元はpreview overrideを取り消す。
- 「変更破棄」はbaselineへ戻す。「自動レイアウトに戻す」は全scopeの座標・shape overrideを空にするpreviewであり、明示保存までは永続化しない。
- 保存中はlayout編集と保存・破棄・resetを止める。409または応答不明時はpreviewを残してbaseline再取得を要求し、GET成功後にユーザーが明示再試行する。自動retryや競合上書きは行わない。
- 保存成功時はresponse identity、schema、revision、snapshotを検証してbaselineを更新し、previewとUndo/Redo履歴を初期化する。選択とpan/zoomを保つ。

## L1 HTTP契約

既存の認証・JSON body size上限・definition error mapping・worker offloadを使う。全routeは`/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}`配下。

| Method / path | 契約 |
| --- | --- |
| `GET /layout` | 最新layout snapshotを取得。保存履歴がない場合はrevision 0の空snapshotを返す。 |
| `PUT /layout` | `{"expected_layout_revision": N, "layout": ...}`を受け取り、layout全体をCASで保存する。 |
| `GET /layouts?limit=50&cursor=N` | 保存済みsnapshotをlayout revision降順で返す。limitは1〜100。 |
| `GET /layouts/{layout_revision}` | 指定layout revisionをexact read。revision 0は空snapshot。 |

PUT bodyは必須fieldが`expected_layout_revision`と`layout`のみ。期待revisionはboolを含まない非負integer。`layout`は次のv1 payloadとする。

```json
{
  "schema_version": 1,
  "scopes": {
    "/do": {
      "/do/0/example": {"x": 20.0, "y": -40.0, "shape": "rounded_rectangle"}
    }
  }
}
```

`scopes`は完全snapshotで、PUTに含めない既存scope/node overrideは削除される。scope pointerとnode pointerは、指定definition revisionを既存のGUI非依存graph projectorで投影した実scope/nodeと照合する。entry/exit等の仮想nodeは受け付けない。node valueは`x`,`y`必須、`shape`任意で未知fieldを拒否する。座標はboolを除く有限int/float、絶対値10,000,000以下。shapeは既存presetの`rectangle`、`rounded_rectangle`、`diamond`、`ellipse`、`hexagon`、`loop_start`、`loop_end`。

- `400 invalid`: body、pointer、shape、座標、queryが不正。
- `404 not_found`: definition/revision/layout revisionが存在しない。revision指定は正確なrepository getterを使い、latestへfallbackしない。
- `409 layout_conflict`: `expected_layout_revision`が最新値と不一致。
- `413 payload_too_large`: 既存のJSON body上限超過。
- `503 repository_unavailable`: layout store、definition graph projection、またはstorage schemaを利用できない。

no-op PUTもBEGIN IMMEDIATE内でexpected revisionを確認し、内容一致時には新しいlayout revisionを発行しない。layout APIはdefinition ETagを返さず、definition ETagとlayout CASを混ぜない。

## L1保存スキーマ

- DB: definition state root内の`definition_layouts.sqlite`。definition/metadata/DBOS databaseと分離。
- `PRAGMA user_version = 1`。未知schemaはfail closed。readはDBやstate rootを新規作成しない。
- table: `workflow_definition_layout_revisions`。
- columns: `definition_id TEXT`, `definition_revision INTEGER`, `layout_revision INTEGER`, `created_at TEXT`, `schema_version INTEGER`, `payload_json TEXT`。
- primary key: `(definition_id, definition_revision, layout_revision)`。保存snapshotはappend-only。
- 保存JSONはUTF-8、key sort、compact separators、NaN禁止のcanonical JSON。
- revision 0は未保存の空layoutで、DB rowを持たない。保存revisionは1から増加し、同一内容はCAS後no-op。
- layout writeは`BEGIN IMMEDIATE`で最新revisionを照合し、WAL/FULL同期を使う。state rootとdatabase pathのsymlink/junctionを拒否し、transaction失敗時はrollbackしてconnectionを閉じる。

`definition_layouts.sqlite`以外のDB、definition hash/ETag/binding、YAML、contract、MCP、Console、実行画面、port、flow directionをこのPhaseで変更しない。APIのD6投影は既存のenable flagとexact D6 revision getter経路を使う。

## L1検証対象

read非作成、revision 0、再open復元、definition/revision間の独立性、immutable history、CAS競合/no-op、全snapshot置換、pointer/shape/number validation、exact revision 404、認証/error mapping、schema failure/rollback、およびdefinition hash/ETag/binding不変を確認する。GUI/MCP接続、実行画面での配置復元、新revision carry-forward、実機Console受入は後続Phase。
