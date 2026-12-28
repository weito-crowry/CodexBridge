# R2 データインスペクターと固定データ

TaskHub #891 / #893 の方針、調査 #2362、引継ぎ #2363、[ADR 0008](../decisions/0008-run-local-execution-checkpoint-store.md) を引き継ぐ。
R2-A〜D は実装済み。R2-E の隔離検証を末尾に記す。

| 工程 | TaskHub | 範囲 |
| --- | --- | --- |
| R2-A | #920 | 保存済み呼び出しの選択、入出力・変数・由来の読み取り、取込元の再照合 |
| R2-B | #921 | 独立した debug profile の保存、固定値の検証、過去の値の取込 |
| R2-C | #922 | 同じ内部モデルを使う HTTP / MCP 操作 |
| R2-D | #923 | GUI の JSON ツリー、編集、取込、固定・解除 |
| R2-E | #924 | 通常実行との互換性、各層の回帰と受入記録 |

## R2-A の読み取り契約

`DataInspector` は操作ごとに root の run ID、workflow ID、request digest で保存予約を照合する。format 2 は strict の検証済み snapshot、format 3 は D6 の historical read と pinned revision を用いる。復旧判定と共通の処理を `checkpoint_readers.py` に置く。既存の `RecoveryAnalysis` は値を含まない。

- root の execution ID は run ID と同じ。D6 の子は root の予約を確認後、child ledger の一意な execution ID から親との対応、子の workflow ID、定義、revision、入力の digest を検証する。子の保存先は検証した binding から解決する。兄弟の結果や最新 revision で補完しない。
- `list_invocations` は PRE の記録順に識別情報だけを返す。node pointer の絞り込みはページ分割前に行う。既存の上限は 1,000 件。POST が後から記録されても候補は増えない。この段階で個別の値を検証済みとは扱わない。
- `inspect` は execution・定義・revision・node pointer・iteration vector・ordinal・scope・invocation ID が一致する呼び出しを読む。PRE と POST それぞれに保存された値、変数、由来、取込元参照を返す。POST がまだなければ `post=None`。処理結果や外部実行の成否は推定しない。
- `read_source` は選択時の root 予約、execution binding、呼び出し、PRE / POST 種別、checkpoint SHA-256 を再照合し、保存された値を読み直す。未保存の値は取込対象外。画面上で編集した値を保存原文として扱わない。参照は値を持たず、値や変数は repr・診断に含めない。
- 形式が legacy の場合、strict で PED が欠損している場合、binding 不一致、該当記録なし、破損を区別する。旧 Run に DB を追加しない。Run の再開可否や Agent 原文の再解析は [R1 の別の判定](R1-E-acceptance-evidence.md) に残す。

| 保存状態 | 表現 | 取込 |
| --- | --- | --- |
| PRE のみ | `post=None` | INPUT が存在すれば取得可能 |
| 境界はあるが値が欠損 | `present=False` | 値なし |
| JSON null | `present=True, value=None` | null として取得可能 |
| false、0、空文字、空配列など | `present=True` | 元の型と値を維持 |

## R2-A の検証範囲

Windows / Python 3.14.10、基点 `dev` `e7a16fb`。関連 pytest は 109 件成功。対象は `tests/` 配下の次のテスト。

- `test_workflow_data_inspector.py`、`test_workflow_execution_checkpoints.py`、`test_workflow_recovery_analyzer.py`
- `test_workflow_d1_i5b2_reader_gate.py`、`test_workflow_d1_i7c2_execution_checkpoints.py`、`test_workflow_d6_i5c1_reservation_storage.py`
- `test_workflow_d6_i5c2_production_integration.py` の `test_saved_d6_api_runs_native_worker_and_projects_terminal_result` と `test_r1d_analyzer_verifies_format3_binding_read_only`

隔離した D6 worker では revision 2 保存後に revision 1 を実行した。ループ内の子呼び出し 2 回の結果は順に NG、OK。両方の子の同一 node pointer で対応する値を取得し、兄弟の ID と取り違えた指定を拒否した。読み取り前後で保存内容の snapshot は一致した。稼働中の Bridge、運用データ、実 Agent、公開 API と GUI からの閲覧は未検証。

## R2-B〜D の操作

Console V2 では実行画面の「デバッグデータ」で右パネルを開く。プロファイル名を変更したら Enter または「再読込」で開く。ノード、子の実行、反復の選択に応じて呼び出しを絞り込み、INPUT / OUTPUT の保存値と変数を選択できる。「固定用JSON」で値を編集し、「固定して保存」で新しい revision を作る。「保存値を使う」はエディタへのコピーで、保存前の実行履歴は変わらない。固定解除も新 revision になる。JSON ファイルの読込と書出はエディタの値に対して行う。

UI API は既存の認証付き loopback に `POST /ui-api/control/workflow-debug/{operation}` を追加する。次の各操作は同じ JSON 引数を使う。既存の ChatPanelPlus 専用 token からは呼べない。

| 操作 | MCP | 引数 |
| --- | --- | --- |
| invocations | `workflow_invocations_list` | workflow_id、run_id、任意の execution_id、node_pointer、iteration_vector、limit、offset |
| inspect | `workflow_invocation_get` | 同じ実行識別子と一覧で得た invocation。include_variables は既定 false。address_only=true は固定先 address のみ |
| profiles | `workflow_debug_profiles_list` | definition_id、任意の profile_id、limit、offset。値を含まない履歴 |
| profile | `workflow_debug_profile_get` | definition_id、profile_id、任意の revision。省略時は最新の固定値を返す |
| profile_metadata | `workflow_debug_profile_metadata` | definition_id、profile_id、任意の revision。offset で固定キーを100件ずつ取得、または pin_keys で最大2件の一致を確認 |
| preview | `workflow_execution_preview` | workflow_id、run_id、任意の execution_id、profile_id と exact profile_revision、mode、invocation、任意の explicit_inputs |
| save | `workflow_debug_profile_save` | definition_id、definition_revision、profile_id、expected_revision、mutation_id、change |

保存は `write`、ほかは `read`。応答上限は HTTP 256 KiB、MCP 64 KiB。上限超過は `response_too_large`。変数を含められないときは GUI が変数なしで再読込する。実行開始権限を付与しない。

`debug_profiles.sqlite` で definition ID と profile ID ごとに revision を管理する。初回 expected_revision は 0。以降は開いた revision を渡す。応答を失った場合は同じ mutation_id と同じ内容で保存済み revision を取得できる。異なる変更の競合時は再読込する。保存応答はメタデータだけを返す。

保存前に、メタデータ、全固定値、取込元、検証情報を含む完全な profile 応答を計測する。MCP の共通判定は空白を省いた UTF-8 JSON の 64 KiB。保存時はさらに、MCP の構造化データと整形済み互換テキストを含むツール結果に、JSON-RPC と SSE 用の余裕 256 バイトを加えて同じ枠に収める。超過すると HTTP 413 / MCP `debug_profile_too_large` を返し、revision や mutation_id は記録しない。

旧版で保存された上限超過プロファイルでは、`profile_metadata` が revision、digest、作成時刻、定義 revision と `pin_keys` を返す。全キーを列挙するときは同じ revision を指定し、`next_offset` が null になるまで読み進める。キーを指定した場合は存在するものだけが返る。固定キーは address に PRE または POST の kind を入れた正規 JSON の SHA-256。取得した revision とキーを使い、`remove` または `edit` で応答を段階的に縮小できる。各変更は新 revision になり、過去の revision と残りの固定値を保持する。Console は完全な応答が HTTP 上限を超えた場合に選択中の固定キーを確認し、置き換えと解除を受け付ける。保存後は完全な profile の取得を再試行する。容量超過で保存が拒否された場合はエディタの入力を保持する。

| change.action | 追加フィールド |
| --- | --- |
| import | inspect の pre / post の source。編集済みの場合は value も渡す |
| pin | inspect の address と value。kind に PRE または POST を選ぶ |
| edit | profile 内の pins の key と新しい value |
| remove | key |
| migrate | definition_revision に移行先を指定し、保持する値を再検証する |

import / pin の value_schema は任意の検証用 JSON Schema。固定値を持つ profile の内容には実行履歴由来のデータが含まれる。

## R2 の値と実行の境界

### 固定する値の境界

INPUT は `input.from` の評価後にノードへ渡る値。OUTPUT は `output.as` 適用後に後続へ渡る値。固定データはこの境界の JSON を保存する。両者の由来を独立に記録し、実行状態と区別する。

| 場所 | 検証方針 |
| --- | --- |
| 一般ノード、分岐、ループ | strict JSON と該当する effective 値の schema を検証する。個別 schema がない場合は JSON の検証範囲を明示する。workflow 全体の object 制約を中間値に課さない。 |
| Agent | request 引数、応答本文の schema、Agent result envelope、変換後の値を区別する。応答本文の schema は対応する本文だけに用いる。正常に返った失敗 envelope も保存値になり得る。 |
| 子 Workflow | 呼出元の PRE は引数を組み立てる前の値。子の入力は実際の引数境界で pinned contract に従い、既定値を一度だけ適用する。子の出力契約は子の戻り値に適用し、親の変換済み POST に重ねて適用しない。 |
| 変数操作 | 宣言の値とノードの入出力を区別する。変数の schema は該当する変数値に適用する。保存した変数表示から mutation を作らない。 |

### 保存、編集と再利用

- 定義 revision、元 Run、PED から独立して profile の immutable revision を保存する。編集や固定解除は新 revision とする。過去値から取り込むときは検証済み参照と JSON を保存し、編集後も取込元と現在値の由来を区別する。
- 対象は定義 ID・revision・binding、node pointer、INPUT / OUTPUT の別とする。ループでは scope・iteration vector・ordinal、子では親側の呼出位置と反復も維持する。過去 Run の execution ID は参照元の識別に使う。別 Run の新しい ID との一致を前提にしない。
- 同一 revision は保存時の binding を照合する。異なる revision へ移す場合は対象のノード、親子経路、変換と値の契約を照合し、移行先で再検証した結果を新 revision に保存する。履歴を最新定義で解釈し直さない。
- HTTP と MCP は共通の読み取り・保存処理を呼ぶ。既存の read / write 権限、応答サイズ制限、エラー契約を維持する。GUI は実行・ノード・反復の選択に対応する応答だけを表示し、保存履歴の閲覧と編集用の JSON を分ける。

### R3 との分担

通常の Full 実行は保存済み profile を参照しない。R3-A は `workflow_execution_preview` と HTTP `/ui-api/control/workflow-debug/preview` で、同じ読み取り専用 planner の結果を返す。Single は指定 invocation のみ、To は先頭から対象を含む境界まで、From は対象から後続、Resume は検証済み POST `next_position` から計画する。PRE の保存順を scope・call path・iteration・control と照合し、明示入力、固定値、継承、通常評価の順に表示する。JSON null と欠落は区別する。入力 PIN は固定入力値として計画に表示し、呼び出しを含むノードの実行可否は状態証拠に沿って判定する。出力 PIN は POST の出力・由来に加え、変数スナップショットと検証済み control、呼び出し対象では必要な副作用証跡が確認できる場合だけ skip 候補とし、証拠カテゴリごとの不足・不一致・未確認を未解決で返す。分岐・loop・child の未確定な後続経路は推測しない。完了済み副作用は保存結果を再利用候補とし、入力変更や入力未確定で再利用できない場合は未解決にする。Preview は worker を起動せず、run state を書き換えない。

R3-B は `workflow_execution_start` を execute 権限に追加し、解決済み Single／To／From／Resume 計画から新しい strict Run を開始する。元Runとdefinition revisionを固定し、profile revision、plan digest、contract／binding、元Run ID、対象checkpoint identityと参照checkpoint digestを `derived_execution.json` に保存して manifest とrequest digestへ結び付ける。派生Runは保存済みPRE／POSTを再生し、入力、出力、変数、controlを実行時に照合する。完了済み副作用の再利用と出力PINによるskipは元RunのPOSTおよびR3-A証跡が検証できる場合だけ行う。派生Runへのlineage追記を除いて元Runは変更しない。現行interpreterへ固定できない入れ子・分岐・loop・child経路や未解決計画はdispatch前に拒否する。R3-C は追加継承と原文再解析、R3-D はConsole操作を担当する。

## R2-E の隔離検証

Windows、既存の Python 3.14.10 環境。実装は `595fac5`、`8f98c3f`、`cd1efca`、`1715923`。TaskHub #920〜#924 に各段階の結果を記録した。

- `tests/test_workflow_d6_i5c2_production_integration.py::test_saved_d6_api_runs_native_worker_and_projects_terminal_result` が成功。独立した state root、ASGI、実プロセスの DBOS worker と D6 pure recipe を使用した。revision 2 保存後に revision 1 の先頭 PRE に `{"items":["IGNORED"]}` を固定した。通常の保存済み実行の PRE は同じ address に対して `{"items":["NG","OK"]}`、由来は EXECUTED。結果は accepted が true、seen が 2、verdicts が NG・OK。開始の再送で同じ run ID が返り、DBOS の親 1 件、子 2 件が SUCCESS。
- 子の `/do/2/result` の POST を親の profile に別々に取り込んだ。親 `/do/2/repair-loop/do/1/repair-child` の反復 [0] と [1] が NG と OK に対応した。取込前後で元の run directory のファイルと SQLite スナップショットは一致した。
- Qt は offscreen でテストした。V2 の Workflow、デバッグパネル、翻訳、実行表示と関連 API の回帰は 127 件成功。変数付き応答が大きいときに縮小読込し、呼び出し切替で変数表示を復帰するケースを追加してパネル 2 件を再確認した。合成データの画面を #923 に添付した。
- PED・復旧・予約、profile、HTTP・MCP、認可、Qt の関連 15 ファイルをまとめて実行し 306 件成功、1 件 skip。Windows のシンボリックリンク作成権限不足（WinError 1314）のため `test_workflows_api.py` の該当ケースを実行できなかった。個別実行との重複があるため件数は合計しない。
- Ruff check・format --check（src、tests）、mypy src、compileall、git diff --check は成功。

稼働環境の restart、運用データ変更、実 Agent 呼び出し、オペレーターの実機受入は行っていない。固定値で外部処理を省く実行時検証は R3 で行う。
