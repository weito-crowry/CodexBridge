# R2 データインスペクターと固定データ

TaskHub #891 / #893 の方針、調査 #2362、引継ぎ #2363、[ADR 0008](../decisions/0008-run-local-execution-checkpoint-store.md) を引き継ぐ。
R2-A の実装範囲は内部の読み取りモデルまで。後続の設計と受入条件を以下に分けて記す。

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

## R2-B 以降の設計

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

通常の Full 実行は保存済み profile を参照しない。将来の明示的なデバッグ実行は新 Run に profile revision・digest と値を固定し、明示入力、固定値、継承、通常の上流処理の順で解決する。固定 INPUT ではその値を作る上流処理を省き、固定 OUTPUT では対象の外部処理と出力変換を省く。後続の export と制御には変換済みの値を一度だけ渡す。部分実行計画、dispatch が発生しないことの実証、新 Run への lineage 記録は R3 #894 の対象。
