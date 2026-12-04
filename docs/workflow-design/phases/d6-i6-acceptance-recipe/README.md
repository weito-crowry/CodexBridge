# D6-I6 受入recipe

このdirectoryはD6のI6に使う保存定義とsample inputを含みます。D6 formal designはDRAFTです。pure recipeの隔離production-path検証はC2 integration testから行います。Agent recipeは今回静的validationまでを確認し、実Agent受入はoperatorが専用workspaceで一度だけ実行します。

## pure variant

- `pure/child.yaml`と`pure/child-contract.json`を先に保存し、返されたdefinition UUIDを`pure/root.yaml`の`__CHILD_DEFINITION_ID__`へ差し込みます。参照revisionは1で固定します。
- rootはD5 bounded While loop、親workflow変数、loop-local `attempt`、明示的なchild input/outputを使います。childは独立したworkflow variableを持ち、`item`から`NG`または`OK`を返します。
- `pure/input.example.json`の`NG`, `OK`を入力するとchildを2回、逐次呼び出し、2回目の`OK`で親がBreakします。期待するroot resultは`{"accepted":true,"seen":2,"verdicts":["NG","OK"]}`です。
- C2 product e2eはsaved-definition HTTP API、root worker subprocess、DBOS root/child、receipt、GET/list/result/replayを通し、完了後にroot variable storeを新しいverified contextで開き直します。

## Agent variant

- `agent/repair-child.yaml`は既存D2 Agent invokeを使い、親のD5 loopから2回まで呼ばれます。`agent/root.yaml`は2回目までのrepair verdictと、その後の別Agent reviewを返します。期待経路はrepair `NG`→`OK`、review `OK`で、Agent invocationは合計3回です。
- `agent/input.example.json`を使い、`fixture-seed`には[D5-I5 repair recipe](../d5-i5-repair-loop-recipe/README.md)内のbaseline fixtureを新しいisolated workspaceへ複製します。baseline testは5件中3件PASS・lower/upper境界の2件FAIL、1回目repair後はupper境界だけFAIL、2回目後は5件PASSとなるfixtureを選びます。test file hashを開始前に記録します。
- `fixture.target_file`、`allowed_changed_files`、test/diff command、test hash、acceptance criteriaは新規workspaceに合わせて入力します。変更許可は`src/bounds.py`のみです。Agent設定には運用時点で利用可能なmodel/effortを指定します。
- Agent root/childは保存・静的D6 graph validationのテスト対象です。自動テストはrunを開始せず、Agent providerや運用workspaceを使いません。

どちらのvariantも`max_live_codex_jobs=1`を使用します。root/childは先に保存し、毎runに新しい`client_request_id`を使います。startの応答が不明な場合は同じrequestをPOSTし直さず、同じIDをGET/listとrequest ledgerで照合します。
