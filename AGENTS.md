# CodexBridge 開発指示（AGENTS.md）

## 目的・適用範囲

- 本文はリポジトリ全体に適用する恒常的な開発規約。ユーザーの明示指示、対象タスクで合意済みの仕様、現行コード・公開契約を確認して作業する。個別の進捗、暫定値、障害履歴はIssue・設計書・受入記録に置く。
- CodexBridgeはローカルのCodex App ServerをMCPクライアントから利用するためのlocal-first bridge。Codex自身の実行・sandbox・承認・native thread永続化を置き換えない。Console、remote target、Workflow、外部MCP連携は既存の責務境界に沿って拡張する。
- [README.md](README.md) を製品・開発環境・公開インターフェースの起点とする。Workflowは [docs/workflow-design/README.md](docs/workflow-design/README.md)、requirements、architecture、対象Phase、ADR、受入証跡を必要な範囲で読む。docs/superpowers/の歴史的設計、DRAFT、Proposed、PLANNEDを現行実装や承認済み契約と混同しない。文書と実装の不一致は報告する。

## コミュニケーション・役割・Scope

- 日本語で結果を先に報告する。確認済み事実・推測・未確認事項を分ける。変化し得る状態は現物、Git、実行結果で確認する。
- 原則としてChatGPTが調査・要件・設計・作業分解・レビュー・受入判断を行い、Codexは指定範囲の既存コード確認、実装、テスト、実動確認、commit/pushを担当する。
- 提示された設計を承認済み仕様として扱い、brainstorming/planning由来の再承認待ちで停止しない。通常の実装上の判断は自律的に行う。仕様変更や重大な未決事項のみ具体的に報告する。
- 特段の明示指示がない限り単一エージェントで順次作業する。サブエージェント、multi-agent、delegation、parallel agent work、model escalation、別エージェントによる調査・レビューを禁止する。重複探索や不要な設計案比較を行わない。
- 最小の変更で実害を解消する。無関係なリファクタリング、依存追加、未依頼機能、Phaseの先取りを行わない。安全性を理由に実用上不要なGate・禁止・隔離・再承認を増やさない。既存の認証・権限・データ整合性を維持しつつ、実用的な正常系を優先して検証する。
- 繰り返し発生する不具合は原因を切り分け、関連する回帰テストを追加する。修正を重ねても進まない場合は、目的・費用対効果・実際の阻害要因を再評価する。Scope外の改善はIssue候補または最終報告に留める。

## 開発環境・コード品質

- 通常の開発・実機受入はWindowsネイティブ、PowerShell、uv、既存の.venvを用いる。運用環境ではPython 3.14を使用しているが、対応Pythonの下限・lint/type-check targetはpyproject.tomlを正とする。勝手に引き上げない。WSL、Docker、VM、別OSへの移行を前提にしない。
- 依存関係はpyproject.toml・uv.lock（存在する場合）、既存のextra定義に従う。通常は `uv sync --extra dev --extra console`、Workflow作業では必要に応じて `--extra workflows` を追加する。既存環境を理由なく再作成しない。
- Python製品コードはsrc/codex_bridge、テストはtestsを起点とする。公開API・責務境界に沿って分割し、Ruffやmypy strictを安易に緩めない。巨大モジュールを増やさず、行数だけを理由に意味のない分割をしない。他プロジェクトの数値上限を無断で導入しない。
- Windowsのdrive、UNC、case、separator、reparse point、ファイルロック、プロセス終了を考慮する。異なるdrive間の相対パス計算を同一driveと仮定しない。PowerShellの読み取り専用変数 $PID へ代入しない。
- テスト・サンプルに実運用の認証情報、ユーザーの入力、非公開データ、環境固有の絶対パスを埋め込まない。設定やテストは既存の移植可能な方式に従う。

## Git運用・ユーザー資産の保護

- 着手時に `git status --short --branch`、branch、HEAD、作業差分を確認する。必要に応じてfetchし、origin/dev・対象PR・base SHAを確認する。同じbranch名でも同期済みとみなさない。
- 通常の開発統合先はdev。共有branchからは通常の作業branchを作成し、既存の適切な作業branch・PRがあるなら再利用する。mainへの反映は明示指示に従う。
- 現在のcheckoutが安全に使えるなら使用する。新規worktreeは明示指示がない限り作らない。dirtyであるだけで別worktreeを作らない。
- 作業前からある変更、未追跡ファイル、設定、staging・inbox・tmp、実機証跡、他プロジェクトの研究データをユーザー資産として保護する。無断のreset、clean、stash、破壊的checkout、上書き、削除を禁止する。競合は既存変更を保持して統合し、不可能な場合のみ報告する。
- 変更対象だけを明示的にstageし、差分とgit diff --checkを確認する。実装・検証後はレビュー可能なcommitを作成して通常pushする。read-only調査では不要なcommitをしない。
- merge、force push、公開履歴を書き換えるrebase、tag、release、本番反映、Issue closeは明示依頼または個別に合意済みの範囲に限定する。commit/pushを受入完了とみなさない。

## MCP・Codex App Server・remote target

- Streamable HTTP MCP、ASGI lifecycle、App Server stdio JSON-RPC、UI API、remote routingを異なる層として扱う。Codex native thread ID、remote target affinity、turn IDを保持し、threadとturn、実行結果と表示状態を混同しない。
- 実行状態は必要なfresh readで確認する。通信断、timeout、response loss、MCPエラーだけを根拠に未実行・失敗・終了と断定しない。送信前に拒否された場合と送信後の応答喪失を区別し、既存request/thread/turn IDを照合してから再試行する。結果不明の開始・継続要求を盲目的に再送しない。
- 稼働中のturnへの修正はsteer、停止はinterrupt、状態観測はstatus/waitなど、現行の公開契約に沿う。観測で新規turnを発生させない。ネットワーク復帰後に勝手に新しいturnを開始しない。
- status/list/continue等で巨大な全履歴やcommand output、diff、tool payloadを返さない。必要なID、状態、最終回答を限定取得し、既存のsanitization、応答上限、ページング、互換性を守る。大きなJSONL/HTTP chunk障害は層を切り分け、単に全上限を拡大して済ませない。
- 認証と認可を区別する。allowed_rootsはCodex sandbox/approvalの代替ではない。Full Accessやapproval policyを無断で変更しない。loopback UI/control APIとMCP listenerを分離し、UI APIをtunnel公開しない。
- full MCP tokenとChatPanelPlus専用tokenのprincipal/権限を分離する。後者の許可はcodex_targets、codex_threads、codex_status、codex_waitの4つのread-only toolに限定する。tools/listと実行時認可の両方で維持し、拡張機能にstart/continueや書込権限を与えない。既存のloopback互換、Origin/CORS、LAN設定、proxy trustの契約は意図せず変更しない。
- token、PAT、認証ヘッダー、prompt、内部reasoning、非公開payloadをログ・エラー・公開応答・Gitに流さない。ログは診断に必要な時刻、層、状態、識別子を中心とし、正常なlifecycle情報と異常・致命的エラーを区別する。stderrに出るだけで障害と断定しない。

## Console・運用・ChatPanelPlus連携

- Console（PySide6）は表示・操作の責務を持ち、Bridgeの状態管理・実行ロジックを重複実装しない。Qt event loopを長い同期処理で塞がず、timer、worker、signal、QProcessの所有者と終了順序を明確にする。設定・locale・通知・画面状態は既存の保存契約に従う。
- Qtテストではfake client、隔離されたQApplication設定、timer停止、非同期処理の明示的な終了を利用し、テスト間・終了後の処理漏れを防ぐ。正常系を通すために実際の非同期挙動を隠さない。
- Consoleは自分が起動したBridge/tunnelのみを管理する。外部Bridgeを乗っ取らず、停止は認証付きcontrol API等の正式な経路を優先する。制御失敗を理由に無断でPID killへfallbackしない。
- 稼働調査はprocess/listener、実際のruntime設定・checkout、HTTP/MCP、App Server、認証、thread/turn、永続状態の順で必要な層を確認する。典型的な運用ポートはMCP 18000、UI 18001だが、実際の設定を正とする。GitのHEADだけで稼働中のbinary/sourceを断定しない。
- 認証切れ、ユーザーによるsign-in取消、transport障害、API失敗を区別する。非同期refreshの失敗がtimer再開や次回retryを永久に妨げないようにする。usage snapshotの取得失敗を0や成功として保存せず、既存履歴を保持する。
- ChatPanelPlus等の外部監視ではconnection/target/thread/turnを識別単位として扱う。running_only、終了検出、最終回答取得などの公開契約を維持し、古い応答を新しいturnの完了として扱わない。短時間完了、再起動、重複観測、未取得を区別する。拡張機能側の所有権・通知設定は拡張機能の責務に残す。
- 調査だけで運用中のBridge、App Server、tunnel、Workflow workerを停止・再起動しない。実機dogfoodは必要な範囲で実施し、稼働中の他タスクを中断する場合や設定・永続データを変更する場合は明示指示に従う。隔離実行の成功を運用中runtimeの受入と混同しない。

## Workflow・OWS・DBOS

- 合意済み基本仕様と対象Phaseを起点にする。保存済みdefinition revision、入力、contract、digest、run identityの関連を保ち、最新revisionで過去runを再解釈しない。legacyとstrictのwire・ETag・error・保存形式の互換境界を維持する。
- OWS v1.0.3の公式Schemaを独自都合で改変しない。CodexBridge固有のcontract・変数・Agent node・adapterは合意済み境界で実装する。修正反復は構造化ループの設計方針に従い、新規の任意GoToで代用しない。
- DBOS-owned schemaとBridge-owned永続台帳を区別する。request ledger、definition DB、run-local DB、checkpoint、公開status/result projectionを同一の正本・同一transactionとみなさない。食い違いは識別子、revision、digest、terminal evidenceを照合して診断する。
- 外部Codex jobのMAYBE_SENT/NEEDS_RECONCILIATION、WorkflowのUNKNOWN、starting/running/terminalなど、状態機械ごとの意味を維持する。timeoutで起動失敗と断定せず、既存のPID/起動証拠/予約状態を確認する。重複jobや重複mutationを発生させない。
- 冪等なrequest identity、保存済みsnapshot、checkpoint、replay/recoveryの契約を保つ。欠落DBや破損snapshotを勝手に再作成せず、孤立runを自動復活させない。復旧のための直接SQLite書換えや台帳操作は通常手段にしない。
- strict flagsは現行のdefault/opt-in契約を保持する。運用DBのmigrationは対象version、writer停止、バックアップ、互換性、回復手順を対象設計に沿って確認する。新しいstrict run作成後に旧schemaへ無断rollbackしない。運用state rootとテストstate rootを分離する。
- 共通Agent呼出しは既存Codex job adapterと確定済み入出力境界を再利用し、Provider固有の状態・再送条件を隠蔽して失わない。未実装のPhaseを先取りしない。
- 受入は具体的なrecipe、実行条件、定義revision、run/job/thread/turn ID、結果値、終了状態と証跡で行う。unit、隔離composition、実機単体、実機縦断、formal designの承認を別々に記録する。正常系が実証済みなら未実施の異常系を明記して対象範囲の受入を進め、全面承認と誤記しない。

## 検証

変更内容に応じて関連テストを先に実行し、必要な範囲へ広げる。公開契約、認証、永続化、共通runtime等に波及する変更は関連回帰と必要な全体検証を行う。すべての小変更にfull pytestを機械的に要求しない。文書のみならリンク・内容・差分の確認を優先する。

基本コマンド（必要なものを選択）:

```powershell
uv run pytest -q tests/<対象テスト>.py
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m compileall -q src tests scripts
git diff --check
```

- READMEに記載された実Codex smokeは `uv run python scripts/integration_smoke.py`。必要な場合に明示的に実行する。通常のpytestはfake stream/process等を利用し、実Codex・本番データを不用意に使用しない。実MCP dogfoodは対象runtime・target・cwd・実行条件を確認し、小さなタスクで必要な経路を実証する。
- pytestにはtmp_path等の隔離fixtureを優先する。実際のユーザーDB、設定、認証情報、運用inbox、既存Workflow stateをテストから変更しない。既存テストの無関係な失敗は別途報告する。
- timeout・response loss・再起動・重複送信・古い応答・認証権限・互換性・Windows固有path等は変更に関連するケースを回帰テストに含める。網羅目的だけで不要な実装やGateを増やさない。
- 開始した検証は最終終了コード、件数、結果を確認する。途中経過、収集件数、timeout、skip、NOT_RUNをPASSにしない。実機未確認・環境制約・ユーザー報告による受入はそのまま区別する。
- pytestは通常、変更範囲に対応する関連テストのみ実行する。全体pytestはユーザーの明示指示または節目に限り、実施時はwall-clockで経過時間を計測し、`--durations=20`等で遅いテスト情報も記録する。ユーザーから中止指示があれば対象pytestプロセスを直ちに停止し、他タスクやBridgeは停止しない。失敗は原因を調査・修正し、変更箇所の直接回帰だけを再実行する。全体pytestの再実行はユーザーの明示指示がある場合のみ行う。

## 最終報告・知識の蓄積

- 変更点、維持した挙動、検証コマンド・結果、未解決・未実施・既知の制約、指示外の判断を簡潔に報告する。実装済み、検証済み、レビュー済み、merge済みを区別する。
- branch、commit SHA、push先、PR（存在する場合）、実際に変更したファイルを記載する。CodexBridge経由で開始・継続した作業はThread ID、取得できる場合はTurn IDを報告する。ChatGPTからの実行依頼は必要に応じて完了監視をChatPanelPlusへ委ね、同じ状態を過剰pollしない。
- 実機受入はテスト対象のコードSHA/runtimeと証跡を記録し、関連Issue・Phase文書を更新する。再発防止に役立つ恒久的な知見は本ファイル、詳細な操作・障害調査はREADME/関連runbook、個別の残件はIssueへ記録する。毎回の作業履歴をAGENTS.mdへ追加して肥大化させない。
