# UI8 V2既定化・Windows実機受入

更新日: 2026-12-16。対象: TaskHub #650、詳細設計 #936、実施方針 #1547。UI7 #649/#776の限定受入、ユーザーのC3目視承認と継続指示を前提にした作業branch上の受入記録。正式release・本番反映ではない。

## 起動選択契約

| 条件 | 起動view | 保存値への影響 |
|---|---|---|
| CLI `--ui-version v1/v2` | CLIで指定したview | 当該起動のみ。保存値は変更しない |
| 有効な保存値 `console/ui_version=v1/v2` | 保存値 | 変更しない |
| 保存値が未設定 | V2 | 未設定のまま |
| 保存値が不正 | V1 | 不正値は書き換えない |

設定メニューで別のV1/V2 viewを選ぶと選択を保存し、確認後に再起動する。再起動argvから旧CLI overrideだけを除き、他の引数を保つ。V1/V2のview importとgeometryは独立し、共通Console data、Runtime、Workflow/internal worker dispatchは既存の共有経路を維持する。Controller、Runtime、DB/schema、Workflow serviceは変更していない。

V1は既存の明示V1利用者とV2 view起動失敗時のfallbackとして維持する。共有Runtime/config修正は両viewに適用し、V2固有UI機能のV1 parityは保証しない。view切替はConsole再起動を伴い、Console-owned Bridge/Tunnelは既存の終了契約に従う。managed/external Runtimeの無停止切替は保証しない。共通層の障害時はV1選択で修復したと見なさず、既知の正常な旧Windows packageへ戻す。

## Sourceとbranch

- 作業開始HEAD/base: `5b4aa39e772af746154077f261515efa9fb5fd4e`。
- `origin/dev`とのmerge-base: `d64c7a74d4c1238982afc44e9dfa937df68f2aa4`。
- branch: `codex/console-v2-ui2-a`。既存PR #253（base `dev`）を維持。
- UI8 source commit: `6f57af738cf85ce431261813f33a69ee74cbe28f`。受入記録commitはTaskHub #650報告に記録する。
- UI7受入履歴は [ui7-e-final-acceptance.md](ui7-e-final-acceptance.md) を変更せず保持した。

## 自動検証

Windows正式wrapperを使い、起動選択、設定menu、CLI、entry、restart argv、V1/V2独立import、worker/runtime dispatch、関連GUI回帰を同一processで実行した。

- `scripts/test_windows.ps1 -PytestArgs @('-q','--tb=short', 'tests/test_console_entry.py', 'tests/test_console_ui_version_menu.py', 'tests/test_console_main_window.py', 'tests/test_console_main_window_layout.py', 'tests/test_console_main_window_regressions.py', 'tests/test_console_main_window_runtime.py', 'tests/test_console_v2_main_window.py', 'tests/test_console_v2_appearance.py')`: **362 passed**, 89.77秒、exit 0。retained basetemp: `%TEMP%\cb-f0ff59c9`。
- 最終entry test変更を反映した再実行 `scripts/test_windows.ps1 -PytestArgs @('-q','--tb=short','tests/test_console_entry.py')`: **23 passed**, 3.81秒、exit 0。retained basetemp: `%TEMP%\cb-2b0e8ff1`。上記362件の範囲を保ったまま、最終entry testも再検証した。
- `ruff check src tests scripts`: PASS。`ruff format --check src tests scripts`: PASS、558 files formatted。
- `mypy src`: PASS、251 source files。`python -m compileall -q src tests scripts`: PASS。`git diff --check`: PASS（GitのLF/CRLF正規化warningのみ）。locale JSONは今回変更していない。
- `scripts/check_python_module_size.py --check`: exit 1、既存55 violationsと3 notices。UI7記録から増加なし。閾値/baselineを変更していない。追加moduleなし。
- 全pytestは今回再実行していない。UI7全suiteのFAIL状態をこの限定検証で置き換えない。

## Windows package

既存build scriptの既定出力削除を避け、同じspec・extras・PyInstaller optionsで専用Temp dist/workへ作成した。build実行時のHEADは開始base `5b4aa39e772af746154077f261515efa9fb5fd4e`で、作業treeには未commitのsource差分があった。build後のsource commit `6f57af738cf85ce431261813f33a69ee74cbe28f`で次の3 source blobがbuild時の作業treeと一致することを確認済み。

| source file | Git blob SHA |
|---|---|
| `src/codex_bridge/console/common/ui_version.py` | `ff6f1a05eb97002eb5d99064e3f7429f091f50d5` |
| `src/codex_bridge/console/common/application.py` | `246b6b2e0cf6066ad70d92e0ef4a95f4a9b48cec` |
| `src/codex_bridge/console_entry.py` | `20e6985aecc950376363b5ea16daa84d17a704b8` |

- 環境: Windows 11 Pro 10.0.22631、Python 3.14.10、uv 0.13.7、PyInstaller 6.22.3、PySide6/Qt 6.11.2、system DPI 96。
- build: 224.30秒。`uv run --extra console --extra package --extra workflows pyinstaller --noconfirm --clean --distpath <Temp>\dist --workpath <Temp>\build packaging/windows/CodexBridge.spec`。
- EXE: `C:\Users\weito\AppData\Local\Temp\CodexBridge-UI8-v2-default-20261216-064820-f248d0df\dist\CodexBridge\CodexBridge.exe`、18,108,571 bytes、SHA256 `0455A82A17FD1A98B1FC3A65483D1621E942240635219ED9F223305652E50196`。
- ZIP: `C:\Users\weito\AppData\Local\Temp\CodexBridge-UI8-v2-default-20261216-064820-f248d0df\CodexBridge-windows.zip`、81,274,042 bytes、SHA256 `AC1282FA6774A0F28DD9CD04749EAF38BFEC1C24E03A68299F19AB3FB7FA1B02`。
- ZIPは1,030 entries。ZIP/PyInstaller archive viewerでV1/V2 main window、V2 appearance/bindings、Workflow manager/service/schema/worker/internal runtime、DBOS、ja-JP locale、`qtbase_ja.qm`、icon、setup HTMLを確認。EXE `--workflow-worker --help` dispatch/importはexit 0、stdout 624 bytes、stderr 0 bytes。
- repositoryの既存`build/windows-package`、`dist/CodexBridge`、既存ZIPは変更していない。

## 実EXE GUI・設定復元

test processは隔離`LOCALAPPDATA`/`APPDATA`/`TEMP`/`CODEX_HOME`と空workspaceを使い、Bridge API用port `19173`にlistenerがないことを確認した。既存source Console（PID 16476）は稼働を維持し、実Bridge/Tunnel/Codex/Workflowを停止・開始していない。

| ケース | 実機観測 | 終了・設定 |
|---|---|---|
| 保存値なし、CLI指定なし | process PID 25524、window `CodexBridge Console` visible、UIA `Thread / Workflow / Settings / Execution details / Threads`。V2画面のscreenshotは `C:\Users\weito\AppData\Local\Temp\CodexBridge-UI8-v2-default-20261216-064820-f248d0df\default-v2-window-recheck.png`（42,932 bytes、SHA256 `70132CC3A916A1A93BB9FA539BAB2D935228564CA4BACD8AF24B1939F210DCA5`）。 | V2既定起動PASS。CloseMainWindow後もtray契約によりprocessが残ったため、PID・StartTime・専用EXE pathを照合したtest processだけ強制cleanup。現source packageの正常exitはNOT_RUN。 |
| CLI `--ui-version=v1`、保存値なし | 最終recheck PID 30212、window visible、UIA `Settings / Recent activities / Read-only command output / Threads`。V1画面のscreenshotは `C:\Users\weito\AppData\Local\Temp\CodexBridge-UI8-v2-default-20261216-064820-f248d0df\cli-v1-window-recheck.png`（76,926 bytes、SHA256 `F8E7CE0660B93368DE0ECBF7DE57F7271537357B28FE794285D70CF98E614A3E`）。 | CLI V1 recovery画面PASS。保存値なしは維持。CloseMainWindow後の強制cleanupはPID・StartTime・専用EXE pathを照合。正常exitはNOT_RUN。 |

初期QSettings NativeFormat subtreeは2,020 bytes、SHA256 `140AD5D59C929F2CEA2DEB7880B94C8DD62C5F7F96384400B7E9AA399C403D32`。開始時`console/ui_version`は未設定だった。V2初回表示でQtがgeometry等を書いたため、事前exportを使ってsubtree全体をrestoreし、復元後exportも2,020 bytes・同一SHA256で一致させた。CLI V1は保存値を作成せず、前後exportも同一SHA256。実運用QSettingsは受入後の状態を維持している。

初回exit-menu UIA探索はdesktop全体の要素走査が応答せず中断し、終了判定には採用しなかった。後続のV1/V2 recheckでwindow/process/UIAを個別に確認し、通常exitは成功扱いしていない。V1/V2のmenu切替と正常終了は、UI7 source `c131327a4d8380b5dd4010410f078f73271f129e`の既存実機証跡をREUSEDとし、UI8 EXEの新規証跡と混同しない。今回のscreen screenshot/Win32/UIA観測でComputer Use座標操作は行っていない。

## 維持したUI7の既知状態・残件

UI7記録を変更せず、次をFAIL/NOT_RUNのまま維持する。

- 2026-12-15最終source full pytest: **FAIL 4 / 5,641 passed / 28 skipped**。このUI8限定テスト結果を全suite PASSとして扱わない。
- D3 #252のUI刷新前baseline比較: 1 PASS / 1 FAIL。UI8ではWorkflow service/CASを変更していない。
- live Workflow一覧read: 403。UI8では実Workflow runを実行していない。
- UI7補修sourceの最新EXE正常終了: 未確認。UI8 packageも通常exit未確認で、上記UI7の既存証跡を置き換えない。
- system DPI 96のみ。per-window DPI値、他のDPI/theme/locale組合せは未網羅。
- UI8の実Bridge/Codex/Workflow dogfoodは未実施。UI8差分は起動view選択のみで、テストは隔離port/profileで完了した。

Banked Reset #172、D3 #252修正、UI8をdefault以外へ変更する作業、PR merge、release、本番反映はこの受入範囲に含めない。
