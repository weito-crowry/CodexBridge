# D5-I0: 構造化ループ・scope実行契約 v1

Status: DRAFT（formal design。D5-I6単一runの正常系operational scopeは留保付きで受入済み） / 2026-12-01
Baseline: dev facdf590627b71ab561721bb7c9736d420b9511d
Parent: [ADR 0001](../decisions/0001-structured-loops.md)、[D1](D1-input-output-variables.md)、[D2-I0](D2-I0-agent-runtime-contract.md)、[D4](D4-single-repair-vertical.md)。
D1–D4のcurrent operational acceptanceは維持します。D5-I1–I4-B runtime implementation、I5 recipe/isolated evidence、およびI6の特定recipe・input・runに限定した正常系operational acceptanceを区別します。I6は実Agentの段階的NG→OK runと独立post-testを確認しましたが、recovery、全分岐、公開API最終GET、性能受入は含みません。本書のformal design statusはDRAFTのままです。[D5-I5 recipe](d5-i5-repair-loop-recipe/README.md)、[D5-I5 evidence](D5-I5-recipe-evidence.md)、[D5-I6 operational acceptance evidence](D5-I6-operational-acceptance-evidence.md)を参照してください。D6着手前は[#232](https://github.com/weito-crowry/CodexBridge/issues/232)の性能計測・改善を優先します。

## 1. 範囲・現状

PolicyはWorkflow、MechanismはCodexBridge。汎用For/While/Repeat-Until/Break/Continue、入れ子、scope、永続化、Agent反復を追加。Issue/Attempt/OK/NG/UNKNOWN専用runtimeは追加しない。既存legacy、D1–D4定義、codex-job/mock-job、API・結果・hash・既存checkpoint identityを変更しない。D6子Workflow、D7 GitHub、D8 GUI/MCP拡張は対象外。#206/#221の既知の未解決部分は独立管理。

調査結果（baseline）:
- interpreter.py: _run_scopeのForは配列を一回評価し、各item/indexをjq変数として渡し、子の結果を配列化する。stable pointer /do/{index}/{escaped_name}/do と0-based全iteration vectorを既に利用。then: continueは次task、exitは現在のdoの終了。agent_calls_under_forを明示拒否。旧意味を変更しない。
- schema/workflow.yaml: TaskBase.metadataは追加情報objectを許可。ForTaskはfor.in必須、whileはForTaskの兄弟property。独立While/Repeat-Untilの公式task typeはない。公式Schemaの変更は行わない。
- task_tree.py: 実task treeのdo/forとcallのみを辿る。Agent/旧job分類の共用点。
- strict_executor.py: phase/task/prepare/apply/Agent checkpointがpointerとvectorを利用。_pinned_task_mapはdo/forを辿る。Agent ledgerのidentity・dispatch CAS・immutable resultは再利用。
- strict_variable_runtime.py: 現行projectionはworkflowのみ、mutation prepare/restoreはworkflow-root固定。
- strict_variable_mutations.py / strict_variable_frames.py: enter_frame/close_frame、子frame ID、親子scope path prefix、mutation frame binding、ACTIVE/CLOSEDを既に実装。DB schema v1にscope_framesがある。read_currentはACTIVEのみ。enter_frameは閉鎖済みframeの再enterを拒否し、close replayは同じclosed_atを要求する。D5はこの基盤を利用し、別の変数DBを作らない。
- contracts.py: owner_scopeは文字列、宣言ID全体一意、(owner_scope,name)一意。定義との静的対応はD5で検証する。

## 2. Wireと互換性

D5拡張はstrict contract付きrevisionのみ。既存OWS Schemaをそのまま検証した上で、実taskのmetadata内の単一namespace codexbridge-loop を解釈する。拡張値は閉じたobject。versionは整数1（bool不可）、modeはfor/while/repeat-until。Forでは通常のfor+doを用い、条件ループはdo+metadataを用いる。metadataのない既存definitionに新しい制御意味を与えない。拡張を使うrevisionでは全For（無印含む）にD5 frameを提供するが、無印Forの配列出力・item/index・body input等は維持。AgentをForに置く場合はすべてのenclosing Forを明示marker付きにする。D5 controlも最内の対象loopが明示marker付きでなければ拒否。これは旧readerとwireの明示的互換境界であり、運用時の暗黙制限ではない。

例（task list断片）:

    - issues:
        metadata:
          codexbridge-loop: {version: 1, mode: for}
        for:
          each: issue
          in: ${ .issues }
          at: issue_index
        do:
          - repair-loop:
              metadata:
                codexbridge-loop:
                  version: 1
                  mode: repeat-until
                  max_iterations: ${ .max_attempts }
                  condition: ${ $cbvars.workflow.done }
                  at: attempt_index
              do:
                - repair-step:
                    set: {attempt: "${ $attempt_index + 1 }"}
                - decide:
                    switch:
                      - done:
                          when: ${ $cbvars.workflow.done }
                          then: stop-loop
                      - otherwise:
                          then: exit
                - stop-loop:
                    call: codexbridge-loop-control
                    with: {operation: break}

この例は構文説明用。done宣言・入力契約・実際の更新は省略。then: exitは従来通り現在doを終了し、反復制御そのものではない。

    - while-loop:
        metadata:
          codexbridge-loop:
            version: 1
            mode: while
            max_iterations: 10
            condition: ${ $cbvars.workflow.remaining > 0 }
        do:
          - body:
              set: {value: 1}

    - skip-rest:
        call: codexbridge-loop-control
        with: {operation: continue}

For markerはversion/modeのみ。while/repeat-untilはversion/mode/condition/max_iterations必須、at任意（default index）。conditionは既存全体jq式。max_iterationsは正整数literalまたは全体jq式、一回評価、bool/null/小数/0/負数/複数値は不正。Forの上限は確定配列の長さ（必要ならWorkflowが入力をsliceする）。固定の試行上限・暗黙再試行・既定timeoutを導入しない。既存task/DB/resource guardは維持し、超過をWorkflowの通常limit終了に偽装しない。

loop-controlは純粋な内部制御callで外部送信なし。with.operationはliteral break/continueのみ、他keyなし。input/output/export/then/metadata等を許さず入力をそのまま制御結果に保持。switchのforward branchで名前付きcontrol taskへ到達する。then: continue、then: exit、同一do内の既存非循環jumpは変更しない。新規GoTo/後方jump/任意label付きbreakは追加しない。loop外control、markerとtask shapeの不一致、未知field/version、旧codex-job/mock-jobとのD5拡張混在、legacyでの拡張を定義時拒否。通常task metadataを新たに全許可しない。metadataの文字列がprompt/schema/data内にあってもfeature判定しない。

旧readerがD5 revisionを保存/起動/回復時に無視して実行しないことをテスト。実task metadataや未知callは旧subset validatorが拒否する経路を使う。D5非root scopeだけの定義はmarkerなしでは拒否。新規DB migrationやmanifest version変更を前提にしないが、既存reader/recoveryが誤って進むなら有効化前に明示互換gateを追加する。新規flagで既存flagを置換しない。strict_runtime_enabled / strict_agent_enabledを維持。

## 3. 制御意味・データフロー

For: collectionをloop entryで一度だけ評価し、既存通り配列入力・item/index・各body開始時input・出力配列を維持。break時は実行済みbodyの最後の値（制御task入力を含む）まで配列に含め、残要素は処理しない。continueも実行済みbody値を一件含め、次itemへ進む。emptyは[]。
While: 初回前にcondition評価。trueならbodyを実行、falseなら0回でも正常終了。各反復後に次回のpre-conditionを評価する。
Repeat-Until: bodyを最低1回実行し、bodyの通常終了またはContinue後にcondition評価。trueで終了、falseで次回。Break時はconditionを評価しない。
条件ループのbody inputは毎回元loop task input。反復間carryは明示したloop/workflow変数または既存contextによる。条件式のdotはWhile初回でloop input、以後は直前body result、Repeat-Untilは当該body result。$inputは元loop input、$contextは現行context、$cbvarsはそのphaseの可視frame projection、atはWhile preでは候補index、Repeat-Until postでは完了index。外側jq bindingsも可視。atは既存jq名前規則と予約名（context/input/output/cbvars）を守る。nestedで同名indexは内側のみshadowし退出後復元。conditionは厳密に単一boolean、missing/null/文字列/数値/複数/0結果/jq errorを明示実行エラーとする。UNKNOWN文字列はbooleanに変換しない。
max_iterationsはloop entryで一回評価しpinned。Whileは各pre-conditionがfalseならcondition終了、trueかつ上限到達ならlimit終了（body追加実行なし）。Repeat-Untilは最終許容body後もpost-conditionを評価しtrueならcondition終了、falseかつ上限到達ならlimit終了。Break優先。条件ループraw outputは {iterations: 非負整数, termination: "condition"|"break"|"limit", last: 最後のbody resultまたは0回時null}。途中結果の全配列を自動蓄積しない。limitを業務NG/REJECTEDに自動変換せず、Workflowが出力を判定する。通常のloop output/export/thenは終了後に一度実行する。
Break/Continueはtyped internal control signal（ユーザーJSONのmagic keyではない）としてdoを越えて最内loopにのみ伝播。通過する途中の未実行taskやblock output/export/thenを実行しない。正常なnested doのexitは従来意味を維持し、Break/Continueと区別。制御signalは外のloopへ伝播させない。内側loop終了後は外側bodyの次taskへ進む。

## 4. Scopeと変数wire

D5 revisionのみ、workflow-rootに加え全loop instance、各iteration、通常nested doにframeを生成する。scope_pathは既存escaped static node pointerを用い、loop frame = loop node pointer、iteration frame = loop node pointer + "/do"、通常do frame = do node pointer + "/do"。これにより親path prefix規則に適合。loop frameは外側vector、iteration frameは外側vector + [index]、nested doは現在vector。child frame IDは既存run/parent/path/vector hash。owner_scopeはこれらの静的pathまたはworkflowのみ。scope frame IDをYAMLから自由入力させない。

例: /do/0/issues はIssue一覧loopの共有変数、/do/0/issues/do は各Issue iteration、/do/0/issues/do/0/repair-loop は各Issue内の再修正loop、/do/0/issues/do/0/repair-loop/do は各attempt。業務固有scope型ではない。

既存 $cbvars.workflow.<declaration_id> / 既存root shorthandは意味・wireを維持。非root readは $cbvars.scopes["/do/0/issues/do"]["declaration-id"] の静的2段selectorを導入。mutationは既存call/operation/argsでscopeに静的owner_scope文字列を指定（workflowは従来通り）。declaration IDがownerと一致し、現在の字句的可視frame stackから一意に解決できることをvalidate。兄弟/未来/閉じたframe、動的selector、暗黙parent探索、同名shadowによる曖昧解決を拒否。別scope同名可、ID全体一意。外側へのwriteは明示scope指定で可能。root shorthandはrootのみ。局所missingは既存のguarded jq同様nullに変換しない。prompt bindings、set、switch、dataflow、mutation args、conditionに同じ参照規則を適用。
非root frame entryでは、そのscopeの宣言initialを既存initialize mutationとして一度だけ永続化する。ordinalはcontractの宣言順で1から割り当て、通常mutation ordinal 0と分ける。beforeはversion 0 / digest null。initialなしはmissing、null initialはpresent null。entryと初期化の間で中断した場合は同じframe・keyで続行し、記録済みinitialを現在値へ巻き戻さず履歴を照合する。CLOSED frameは初期化しない。workflow-rootは従来通りinitialを自動materializeせず、root projectionは実state行のpresent値だけを返す。

loop共有値は反復間保持、iterationとnested blockは新規entryで独立、退出時閉じる。閉じた値は履歴として残すが実行式から不可視。明示的な親変数更新またはbody output/contextで必要な値を伝える。loop entryのinputとmax/collection式は親scope、loop条件はloop scopeと外側のみ可視（iteration localは条件評価前に明示exportする）、bodyはiteration scopeも可視。loop output/exportは閉鎖後の親scope。通常doのinput/output/exportも親scope。実行異常で途中frameを無条件finally-closeしない（回復可能性保護）。

## 5. 永続化・回復

既存DBOS named step、run/revision binding、canonical digest、stable pointer、全iteration vectorを再利用。D5用の小さなcheckpoint kindを追加し、旧checkpoint payload/nameは無変更。phaseごとにloop node pointer、外側または候補vector、phase名で一意に識別:
- loop_entry: mode、evaluated max/collection、input/context/projection digest（既存task action checkpointを利用可能）
- frame_enter / frame_close: static path、親/子frame ID、vector、永続時刻とbinding。既存enter_frame/close_frameを呼ぶ。時刻は別のdurable stepまたは既存同等の機構で初回確定し、close commit後checkpoint欠落でも同じ時刻で再照合。DBOS checkpoint再生時に閉じたframeを再openしない。未確定entry/closeは一致する既存証跡を検証して返す。無条件にCLOSEDをACTIVEへ戻さない。
- loop_condition_pre / loop_condition_post: pinned式、phase input/projection digest、単一bool。pre候補indexとpost完了indexは別phase。
- iteration_start / iteration_end: index/vector、bodyの完了またはbreak/continue signal、body result digest、次遷移。step結果の再生で進行し、単なるnode-eventを真実源にしない。
- loop_exit: 実行回数、termination、結果digest。既存loop output/exportへ接続。

各checkpointはpinned task map、mode、path、vectorの長さ/構造、bindingと入力digestを検査。過去phaseのprojectionを最新DB値で作り直さない。D5 scoped projectionは既存root-only checkpointから別kind/versionとし、明示可視frame ID/path、present値のsnapshotを保存。storeのread_current/read_root_projectionを必要な範囲で拡張。既存root mutation identityを変えず、local mutationは既存MutationContext.frame_idと全vectorを使い、prepare/restore/applyで同じframeを検証する。既存mutation APIの非root exact-vector規則は維持する。D5静的planと可視ancestor chainを検証した内部経路に限り、target frame vectorが実行nodeの全vectorのprefixである外側scopeへの明示writeを許可する。この場合もmutation identityは全実行vector・target frame ID・ordinalを使うため、別iterationは別keyになる。commit済みmutationを繰り返さない。CLOSED frameでは既存keyの履歴照合だけを許可し、current read、新規mutation、再entryは行わない。frameが閉じた後の正常DBOS replayでは過去の確定checkpoint/ledgerを読み、現在値を巻き戻さない。任意DBOS rewind、消失したcheckpointの捏造は対象外。不一致は既存整合性エラー/needs_reconciliation。制御signalをユーザー結果と混同しない。観測イベントは既存開始/終了/iteration eventsを再利用し、必要に応じてtermination理由を追加、機密値は記録しない。

Agent invoke/observe/wait/interruptのidentity算法、MAYBE_SENT、receipt、result、owned handle、deadlineを変更しない。各反復の同一nodeは別vectorなので別論理操作。同じvectorのreplayは追加POSTなし。UNKNOWNを再送根拠にしない。実行可否は分類と既存認可・flagsを通す。D5 marker付きForでのAgent許可は、I4-Aで検証済みplanを使う隔離実行に限り、I4-Bによる通常公開経路への統合前はvalidator・保存・admission・worker経路で拒否を維持する。外側For/内側repeatの両vectorを検証。既存max_live_codex_jobs=1 sentinelはAgent総数制限ではない。

## 6. 実装スライス

| Slice | 内容 | 主な受入条件 |
| --- | --- | --- |
| I1 | pure構文/静的構造compiler、loop marker/control解析、scope path/lexical map、式位置検証設計 | 公式Schema untouched。既存validatorの外部有効化なし。正/負例、escape、nested、旧directive衝突なし。 |
| I2 | interpreter純粋loop制御、signal伝播、条件strict-single、dataflow | zero/one/many、limit、break/continue、nested、旧For回帰。隔離pure試験。未完成D5をserviceから実行させない。 |
| I3-A | 既存variables.sqliteのscope adapter（`enter_scope_frame` / `close_scope_frame` / `scoped_projection_for_phase` / `prepare_scoped_mutation` / `apply_scoped_prepared`）、initial、scoped jq guard | 初期値・missing・同名・外側明示read/write、旧root/API互換、isolated DB。production validator/admissionは引き続きD5を拒否。 |
| I3-B | I2 pure executorの意味を既存interpreterへ接続し、制御実行とDBOS named step/checkpointを実装 | loop/iteration/do境界、crash再開、同一結果・mutation一回。`structured_loop_executor.py`はtest-onlyのまま、重複interpreterを作らない。 |
| I3-C (必要時) | I3-Bで必要性が確認された隔離回復・reader境界 | 必要な範囲の旧checkpoint/DB互換と隔離回復。 |
| I4-A | 検証済みD5 planに限定した隔離DBOS Agent実行を既存Agent request preparation・ledger・executorへ接続 | marker付きFor×条件loopのnested vector、fake provider/transport、代表DBOS replay、同一vector再POSTなし。通常公開入口は拒否を維持。 |
| I4-B | 公開validator、definition store create/update/get/list、binding/snapshot/reservation、reader、service/admission、worker/HTTP/MCPを統合し全体回帰 | 全pinned reader/実行入口、D1–D4/legacy回帰、既存flags・認可維持。対象異常系と全体suiteを検証。 |
| I5 | D4由来のD5 recipe、隔離統合・回復試験 | NG→OK、初回OK、上限REJECTED、UNKNOWN停止、外For×内repeat、試行review carry。 |
| I6 | Windows Native実機dogfood・独立検証・closeout | 実AgentでNG→OKの実修正、独立testとgit diff、invocation/turn/vector、必要に応じ回復。受入範囲・未実施を記録。 |

各sliceは小さくcommit/pushしChatGPTが差分レビュー。I1はpure parser/planとテストに限定し、production validation/admissionの新規D5有効化をしない。I2/I3の中間も既存入口から未完成D5を実行させない。I4-Aは既存の隔離内部入口だけを使い、通常公開経路を有効化しない。I4-Bで全pinned reader/実行経路を統合し、設定既定値を確認する。不要な設定flag、migration、広範リファクタリングを追加しない。I1で実装可能性のために本書wireを変更する必要が生じた場合は、勝手に別仕様にせず根拠と狭い提案を報告する。

I4-Bの接続点は通常strict経路に限定する。strict contractを持つ実task treeにD5 markerがある場合だけ通常validatorでcompile/normalizeと既存subset/公式schema検証を行い、保存・digestの正本はoriginal YAML/definitionのままとする。definition store、snapshot/binding/reservation、reserved reader、variable runtime adapter、service admission、worker adapter、`execute_strict_ows_workflow`は既存経路でpinned revisionからplanを再検証し、pure/Agentを既存flagsと分類に従って実行する。Agent ledger inspection、status/list/result、request digestとidempotencyを維持し、DB schema・manifest/contract format・新規公開APIや設定flagは追加しない。HTTP/MCP handler/dispatcherと隔離rootのpure worker/DBOS、fake Agent provider/transport/DBOSの記録は[D5-I4B production-admission evidence](D5-I4B-production-admission-evidence.md)に置く。形式設計のstatusは引き続きDRAFTである。

## 7. 受入・残事項

各sliceの対象pytest、Ruff check/format check、関連mypy/compileall。I4-AはAgent dispatch/receiptに関する代表隔離DBOS replayと関連旧Agent ledger回帰、I4-Bで関連既存D1–D4/legacy回帰と全体suiteを行う。実行できない項目はNOT_RUN/理由。DBOS crash境界はsliceの変更範囲と既存受入証跡に応じて対象を選び、意図したdistinct vectorの操作とreplayの同一vectorを区別する。
I3-Cで実施したpure loopの限定DBOS再生とrun-local ledger再開の実測は [D5-I3C recovery evidence](D5-I3C-recovery-evidence.md) に記録する。この限定受入は本書のformal statusを変更せず、引き続きDRAFTとする。
I4-Bの標準保存・予約・実行・結果読取とHTTP/MCPの限定回帰は[D5-I4B production-admission evidence](D5-I4B-production-admission-evidence.md)に記録する。本書はI4-B実装後もformal DRAFTのままとし、I5はこの既存strict入口を前提にする。
D5 recipeは修正Agent・検証Agent・独立review・combined判定をD4から再利用。NG reviewをloop scopeへ明示保存、OK/UNKNOWNはそれぞれ業務結果を明示保存してBreak。UNKNOWNで新規修正を起動しない。上限はWorkflow指定、終了後REJECTEDへの変換もrecipe。実機でNGを制御するためのfixture/プロンプト設計はI5で確定し、test書換えを禁止、実機受入では自然な偶発NGだけに依存しない。Agent model/effort/回数はWorkflow指定。
I5 recipe、隔離検証のPASS/NOT_RUN区分、I6 fixture再現手順は[D5-I5 recipe evidence](D5-I5-recipe-evidence.md)に記録します。I5の限定結果はformal DRAFTを変更せず、I6 Windows Native real-Agent dogfoodを代替しません。
既存resource guardの具体的上限、DBOS checkpointの性能、旧readerの全入口、運用Bridge再起動後の回復は対応sliceで実測する。#206/#221とD4 rewind残件は記録を維持し、D5開始を阻害しない。
