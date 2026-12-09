# D8-I7-D2: Console一覧transportの根因調査

- **状態:** run summaryのQt HTTP error分類を限定修正し、focused testで確認。operatorによる通常再起動後のGUI再確認は未実施。D8 formal designは **DRAFT**。
- **branch/base:** `codex/workflow-d8-i0-design` / `d9ceb6aadd72367e59f8736eb61204e996f36cb6`
- **範囲:** Console workflow summary GETのQt transportと選択runの更新経路。運用Bridgeの再起動・設定変更・state変更・追加POST・run再実行は行わない。

## 1. I7-D1の再起動後read-only確認

operatorによる通常再起動後、loopback UI APIへread-only GETを行った。実機MCP権限は空のままなのでMCP parityは**NOT_RUN**。稼働processのloaded source SHAも独立には確認できていない。

| HTTP経路 | 結果 | 応答 | 時間 |
| --- | --- | ---: | ---: |
| run summary `limit=50` | 200、20 rows、unverified summary | 4,818 B | 38.8 ms |
| definition summary `limit=50` | 200、23 rows、正しいlatest name/revision | 5,925 B | 945.9 ms |
| 対象run detail | succeeded | — | 6.537 s |
| 対象run tasks v2 | pinned revision 1、3 scopes、3 attempts、22 occurrences | — | 1.039 s |
| 対象run events v2 | 57 accepted events | — | 0.703 s |
| 対象run result | 期待business resultと一致 | — | 0.387 s |

対象runのread-only証跡はI7-B2で確認済みのroot revision 1、child receipts、期待resultと整合した。D1のenvelope比較方法は結果を不一致と誤判定するものだったため、この結果は不一致ではない。root revision 1/2のgraphも正常だった。I7-B2のrunは再実行していない。

## 2. Console経路の調査結果

実際のQt `QNetworkAccessManager`を使うoffscreen read-only smokeでは、現在のBridge credentialとConsole `ApiClient`でrun/definition summaryを各1回取得し、両方200だった。run summaryは20 rows/83.2 ms、definition summaryは23 rows/702.3 ms。loopback URLのsystem proxy判定は`NoProxy`で、Qt要求に`Origin` headerは付かなかった。UI routeは`Origin`なしを許容する既存契約である。したがって、現在のBridgeと有効なcredentialを使ったQt経路ではroute、proxy、response framing、success payload parsingの障害は再現しなかった。

process snapshotでは現在のdesktop Consoleは稼働Bridgeより後に起動し、Bridgeの親processもConsoleとは異なっていた。Console credentialはmemory-onlyで、Console processから値を抽出していない。Qt smokeで使ったBridge credentialはそのprocessから取得し、同じPowerShell process内だけで使用し出力・ファイル保存していない。実機のConsole windowを介した失敗時の`QNetworkReply` enum/HTTP statusは既存access logに記録されておらず、今回のread-only確認で元screenshotの具体的HTTP statusまでは確定できなかった。BridgeのHTTP 200だけではdesktop Consoleのcredential一致を証明しない。Console/Bridgeのstartup ownershipまたはtokenの不一致は可能性として残るが、確定原因とは扱わない。

その一方、同じQt error handlingを回帰testで再現した。`get_control_workflows()`だけが`preserve_http_status=False`の既定値を使っており、Qtが403/404/500に設定するnonzero `QNetworkReply.error()`をHTTP statusより先に採用して`network_error`へ変換していた。これにより認証拒否やroute/error responseが「Workflow connection failed」と区別不能になる。元screenshotのstatusを記録したものではないが、表示された症状に直結するclient defectとして特定した。

## 3. 限定修正と更新状態

`get_control_workflows()`だけで`preserve_http_status=True`を渡す。HTTP error時は既存safe error bodyとstatusをcontrollerへ渡し、403は既存auth-block動作、404/500は既存safe messageへ流れる。status 0のtimeoutは引き続き`timeout`、接続拒否は`network_error`である。認可、API schema、success path、definition summary、MCP、既存retry条件は変更しない。

summary rowは`updated_at`を持つ。request ledgerのstatus transitionは同時に`updated_at`を更新し、GUI row textにも時刻が含まれるため、選択runのsummaryが更新された場合は既存controllerがそのrunのdetailを取り直す。既存回帰testでこの更新経路を確認し、新しいdetail pollingや高負荷の全件verificationは追加しない。

## 4. 検証と未完了事項

回帰testはQt `ContentAccessDenied`/HTTP 403、`ContentNotFoundError`/404、`InternalServerError`/500を与え、statusとsafe codeが保持されること、timeoutが`timeout`のままであることを確認する。Windows wrapperの最終focused suiteは108 passed（client/controller/dialogとsummary authorization、Python 3.14.10、sequential、exit 0）。修正前のred testはHTTP 403/404/500で3 failed、timeoutで1 passedだった。Ruff check/format、対象mypy、compileall、changed-document links、`git diff --check`もpassした。

一時的なlocal HTTP server + real Qt 403 testは単独では通ったが、同一pytest process内で後続のQt controller fixture teardown時にprocess abortした。このtestは最終suiteに残さず、安定して再現できるQt `NetworkError` enumを使ったclient regressionに置換した。実機Bridgeには有効credentialでのreal QNAM success smokeを別途実施し、運用Bridgeへの403試行は行っていない。修正後のQt success pathは変えていない。元screenshotのConsole credential/HTTP statusは取得していないため、status分類testと元のlive failureを同一の実機イベントとは主張しない。

operatorによるGUI再確認では、Consoleが現在のBridgeを所有する通常の起動手順でrun一覧が表示されることを確認する。再確認時に403が出る場合は認証状態、timeout/connection refusedなら到達性、その他のstatusならserver response codeを切り分ける。MCP workflow permissionが追加されない限りMCP parityはNOT_RUNのまま。#242はsummary経路の部分改善でありopen維持、#245のclose判断はChatGPTに残す。#221/#243、D7証跡、I2-B2除外方針に変更はない。

運用Bridge再起動、production API mutation、POST、saved run start、既存run再実行、Agent/Git action、config/DB/venv変更は行っていない。
