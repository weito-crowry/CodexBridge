# Workflow 性能 P2-D — Windows 短 basetemp wrapper

## 結論

Windows開発で短いpytest basetempを簡単に指定する `scripts/test_windows.ps1` を追加した。既定は逐次実行で、`-Workers 2|4|8` の指定時だけ `-n N --dist=loadfile` を付ける。各起動でOS temp直下に `cb-<8桁hex>` の新規ディレクトリを確保し、成功・失敗を問わず削除せず、そのpathを表示する。既存pathの再利用や任意pathの削除はしない。

READMEのWindows手順をwrapper推奨にし、初回またはcheckout更新後にlocked test extrasを同期するコマンドを記載した。通常の `uv run pytest` とCIの逐次focused suiteは維持し、CIは変更していない。

## 基点・環境

| 項目 | 値 |
|---|---|
| Issue / phase | #241 P2-D |
| branch | `codex/workflow-perf-p0-p1-profile` |
| 開始時HEAD | `a50a6a5befd8c185fd6acac4972e1c994aa8083f` |
| `origin/dev` | `e264c032b35f0f170c80d6cf5c2030d896679817` |
| OS / shell | Windows 11 (10.0.22631)、PowerShell 7.6.10 |
| test runtime | CPython 3.14.10、pytest 9.1.1、uv経由 |
| xdist | pytest-xdist 3.8.0、`--dist=loadfile` |
| test環境変数 | `QT_QPA_PLATFORM` と `PYTHONUTF8` は未設定。対象nodeはQtを使わない |

## wrapperの動作

- `$PSScriptRoot` からrepository rootを求め、`[IO.Path]::GetTempPath()` 直下へ `cb-` + GUID先頭8桁の新規basetempを作る。16回まで衝突を避け、作成は `New-Item` の通常動作を使う。既存の固定rootを再利用しない。
- `-Workers` 未指定なら逐次pytest。指定可能値は2、4、8で、wrapperが `-n N --dist=loadfile` を付ける。
- pytest selectionと追加flagsは `-PytestArgs [string[]]` で受け、配列のまま `uv` に渡す。`--basetemp`、`--numprocesses`、`--dist`、`-n` の重複指定（`-n2` を含む）は実行前にexit 2で拒否する。
- `uv` はPATH上で最初に見つかる実行ファイルを使用し、repository rootをcwdとして `uv run --locked --no-sync --no-default-groups --extra dev --extra console --extra workflows pytest --basetemp <new path>` を実行する。`--no-sync` によりテスト起動のたびに既存環境を更新しない。READMEには環境作成時・更新時の `uv sync --locked --no-default-groups --extra dev --extra console --extra workflows` を記した。
- pytest/uvの終了コードをwrapperの終了コードとして返し、実行後にもbasetemp pathを表示する。失敗時もそのrunが作ったpathを保持する。自動cleanup、reparse pointを辿る削除処理、運用state/configへのアクセスはない。

## 確認結果

### 引数転送・終了コード

| 確認 | 結果 |
|---|---|
| PowerShell parser | PASS |
| `--collect-only -q -k <node expression>` | 選択node 1件を収集、exit 0。引数は別要素の配列で転送された。pytestの全suite collectionは行うため、4,883件を収集対象として読み、1 selected / 4,882 deselected、21.79秒。テスト本体は実行していない |
| 重複worker flag `-n2` | basetempを作らず、説明を表示してchild PowerShellのexit 2 |
| pytest不正option `--p2d-invalid-option` | basetemp pathを前後に表示・保持し、pytest exit 4をchild PowerShellでも4として確認 |

### P0のC5 27 node

P0フォローアップの `c5-junit.xml` にある正確な27 nodeを読み、moduleとtest nameからnode IDを復元してwrapperの逐次defaultで一度実行した。27 passed / 0 failed、pytest表示6.38秒、wrapper exit 0。実行selectionは `tests.test_phase_c5_isolated_readonly_projection` 17件と `tests.test_phase_c5_isolated_visible_review` 10件。出典JUnitは `%LOCALAPPDATA%\Temp\codexbridge-d6-c2-followup-20261204T115750Z\c5-junit.xml`。

### 深いD6 pathの2 worker確認

次の3 nodeをwrapperの `-Workers 2` で一度実行した。全件pass、pytest session 91.91秒、wrapper exit 0。

| node | 結果 |
|---|---|
| `tests/test_workflow_d6_i3a_native_child_execution.py::test_native_child_execution_replays_receipts_after_root_crash` | PASS |
| `tests/test_workflow_d6_i3b_tree_projection.py::test_d6_tree_projection_uses_portable_workflow_outputs` | PASS |
| `tests/test_workflow_d6_i4_projection.py::test_projection_rereads_a_live_cross_database_child_publication_race_once` | PASS |

| path確認 | 値 |
|---|---|
| wrapper basetemp | `C:\Users\weito\AppData\Local\Temp\cb-e8d06905` |
| basetemp文字数 | 45 |
| 生成されたxdist worker directory | `popen-gw0`, `popen-gw1` |
| basetemp内のentry数 | 221 |
| 走査した最大path | 192文字。`popen-gw1\test_d6_tree_projection_uses_p0\...\revision-metadata.json` |
| run終了後の同basetempを参照するpytest/Python process | 0件 |

今回の最大pathは、P2-Cで別selectionに使った53文字のbasetempと同じ測定ではないため、長さの差を性能比較とは扱わない。wrapperがxdistの `popen-gwN` 階層を含めてもこのselectionを処理できることを確認した。

## 環境差・raw・限界

初期の開発 `.venv` にはpytest-xdistがなく、`-n` が認識されないpytest exit 4を確認した。また、同期を自動で行う `uv run --locked` は `.venv` の `codex-bridge-console.exe` を置換しようとしてAccess Deniedで終了した。失敗原因を実行中processとは断定していない。このためwrapperは `--no-sync` とし、READMEで事前のlocked syncを明記した。xdist検証はrepository `.venv` を同期せず、`%LOCALAPPDATA%\Temp\p2d-uv-ee003645` にlocked extrasを同期した一時uv環境（60 package install、sync exit 0）から行った。lockfileは `uv lock --check` で確認した。

wrapper実行でpytestが作ったbasetempは削除せず、`%LOCALAPPDATA%\Temp\cb-*` に保持している。今回の主要rootはcollect-only `cb-f4f4bf7d`、C5逐次 `cb-53f318fd`、D6 xdist `cb-e8d06905`、exit propagation `cb-71aa6fbd`。失敗した初期smokeのrootも保持される。pytestのstdout/stderrは実行出力として確認し、raw logファイルをrepositoryへ追加していない。

- `[IO.Path]::GetTempPath()` の親自体が長い環境では、wrapperが追加する文字数は短くても十分な短さを保証できない。
- wrapperは成功時もbasetempを残すため、Temp領域に蓄積する。READMEに保持方針を記載した。削除はwrapperに実装していない。
- 代表27 C5 nodeと3 D6 nodeの確認であり、全suiteのxdist安全性、全てのtest fixtureや共有portの挙動を示さない。CI逐次実行も未変更。
- collect-onlyの1 node確認ではpytestがsuite全体をcollection対象として読み込んだが、テスト本体は実行していない。全体pytest、D5長時間recipe、Console既知失敗の再実行は未実施。

## P5への引継ぎ

- Windows local開発ではwrapperを標準入口にし、既定逐次を維持する。小さなselectionはREADME例の `-Workers 2` 程度から使い、11-node P2-C計測の `-n 8` を小selectionへ一般化しない。
- P5で拡大するfocused selectionは、一意basetempと`loadfile`を維持し、Qt/global setting、固定port、SQLite、実subprocess、recovery、残存workerを対象ごとに確認する。全suiteの並列安全性は別証跡が揃うまで主張しない。
- CI、path registry、製品コード、pytest内部API、timeout、test assertion、運用state/configは変更していない。

## 変更・検証

- `scripts/test_windows.ps1`: Windows専用の短basetemp pytest wrapper。
- `README.md`: locked test envの準備、Windows wrapper、逐次default、opt-in xdist、Temp蓄積、worker flag所有権を記載。
- wrapper PowerShell parser: PASS。
- C5 27 node: 27 passed。D6 3 node: `-n 2 --dist=loadfile` で3 passed。
- wrapper argument/exit smoke: collect-only exit 0、duplicate option exit 2、pytest usage error exit 4。
- `uv lock --check`: PASS（68 packages）。`git diff --check`: PASS。
- Python product/testコードを変更していないためRuff、mypy、compileall、全体pytestは未実施。
- CI、実Agent/Codex、実運用Bridge/workerは使用していない。
