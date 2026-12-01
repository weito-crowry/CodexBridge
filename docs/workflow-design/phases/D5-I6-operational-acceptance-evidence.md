# D5-I6 operational acceptance evidence

Status: the recorded single-run normal operational scope is accepted with the limits below. D5 formal design remains DRAFT. / 2026-12-01

This record covers one D5-I6 Windows operational run using the D5-I5 repair-loop recipe and its dedicated fixture. It does not accept the full D5 formal design, every branch, restart/recovery behavior, the public status projection, performance, or general production rollout. The repository recipe was not changed; only the saved execution copy's verifier prompt was clarified.

## Decision and run identity

The normal NG-to-OK path is accepted for the exact definition, input, runtime, fixture, and run recorded here. Evidence came from the run's DBOS operation records, worker entry, Agent ledger and command activities, saved outputs, and an independent check of the dedicated fixture.

| Item | Recorded value |
| --- | --- |
| Runtime source | dev, ab77f1b96a9de0b62cba9dc93db9b34fcdb83a7d |
| Workflow | 231887ae-54e4-4c65-9ce3-b4decedfa68a |
| Run | run-7dae14344f334470aba62397b619584a |
| Client request | cce35229-ec2f-4793-93b1-a90553dc488c |
| Saved definition | f0b4fe19-d8dc-440b-b329-73e137c68325, revision 1 |
| Agent model and effort | gpt-6-luna, medium, for all roles |
| DBOS | SUCCESS, 200 operations, 0 errors, 0 incomplete; final read-only snapshot at 2026-12-01 14:03:59Z; completed at 13:45:27.913Z |
| Worker entry | completed, error null |
| Business result | ACCEPTED, attempt_count=2, loop decision done=true |

The start request first returned HTTP 409 workflow_needs_reconciliation during the worker-readiness wait. The same request and run were subsequently observed through the existing run evidence; the worker completed and DBOS reached SUCCESS. This does not resolve the readiness/reconciliation issue or establish that the public API projection was healthy throughout.

The operator restarted the operational Bridge before the I6 execution sequence. This closeout made no runtime configuration or state changes and did not restart the Bridge.

The stored output row did not decode to a readable final JSON object, and a dedicated termination field was not confirmed. The effective break is inferred from the saved loop decision/frame evidence (done=true, ACCEPTED, closed loop frame) together with DBOS SUCCESS. It is not a directly read termination value. A final authenticated Workflow GET was not performed.

## Definition copy and inputs

The repository recipe at d5-i5-repair-loop-recipe/definition.yaml remained unchanged. Its SHA-256 was e4482acb95c2757b3be395b087189bdaac9a20fa876b8a6fb5dafe8a69f48f30 (42,455 bytes). The run-local workflow.yaml SHA-256 was 4044054ac93cccc5a9b4010338a996d07d8e1158ba9c07d0d1ffcbd22755f65f (44,037 bytes), equal to the recorded manifest source/definition digest.

A YAML structural comparison found exactly one semantic value changed in the execution copy: do[1].issues.do[0].repair_loop.do[7].verify_fixture.with.prompt. No other parsed YAML field changed. The original verifier prompt hash was 9f57bf6bee965dc488861d84c03d906d8ab873f608720cd0a46c702e788be782; the execution-copy prompt hash was ed922a3b7ea80c21598f186fb3006269287caa67db3316bb64039ed57f084705 (UTF-8 character counts 1,247 and 2,725 respectively). The full replacement prompt is preserved below so the one-field change can be reconstructed.

The input was one inclusive-range issue with max_attempts=2. Attempt one repaired the lower boundary only; the upper boundary was expected to remain failing. The second repair was to use the verifier finding to fix the upper boundary. The verifier command was python -m unittest discover -s tests -v, command ID python-unittest-range-df0e941fcbc5. The review diff command bound in the input was git diff -- src/bounds.py tests/test_bounds.py. The only allowed changed file was src/bounds.py; test changes were prohibited.

| Input evidence | SHA-256 |
| --- | --- |
| Input | 63a456283539381c6967c2082f3d2ca9abad9d841d74e77b2ae1eb24c50fa5e5 |
| Contract | 1815924f89df51b7b90a40fd5dc5d0b00dae4621a5690dfbcc362479cabd1178 |
| Request digest | fbd039f8ec54697e65d23084ad9c7e1c9adc3a701084c212612b2bb6e6f48c58 |
| Normalized input | 63a456283539381c6967c2082f3d2ca9abad9d841d74e77b2ae1eb24c50fa5e5 |
| Binding digest | a12a074cb8aff6e28181d8099f4cade6d22826df4f40f302e8075ee477e44177 |

## Agent turns and observed activities

The six distinct invocations and turns comprise three roles at each vector. Times below are the recorded turn intervals; command activity times are given separately where available.

| Vector | Role | Invocation | Thread / turn | Recorded activity and result |
| --- | --- | --- | --- | --- |
| [0,0] | repair | 29ea224efde6f509424fc9dfe0f87b27d6e897320fd3540fa38d35c076441c3d | 01a23199-7bd4-7981-82a6-b52a75822352 / 01a23199-835a-7622-9ffa-3506dc8b9ae1 | 12:34:34.254–12:34:46.309Z; actual fixture inspection and source edit activity; lower boundary only was repaired. |
| [0,0] | verify | 61df69087ed3547e69f98da1f098eb56740659172406a30523a90782a9bf9063 | 01a2319d-538a-7e53-b651-39488f235807 / 01a2319d-5b37-7dd3-bdd7-e9603c0278d9 | 12:38:45.903–12:38:55.488Z; actual python -m unittest discover -s tests -v in the dedicated fixture cwd, exit 1; four passed and only the upper endpoint failed. |
| [0,0] | review | 8672dbc1c1b9e6e6156348228848776316a3c09873e8b6fecd66ba63eb0a380a | 01a231a0-9a5f-7a41-8b31-0e69424a91de / 01a231a0-9e42-7231-bc20-296b6b3c9b9e | 12:42:19.670–12:42:38.209Z; review command activity exited 0 and reported NG. Finding: UPPER_ENDPOINT_REJECTED. |
| [0,1] | repair | c0e322088ba62ead615a7ffe9c06f55d1fc5c5b2443d8a1531521e9cd987d4b3 | 01a231b4-11d9-7860-a706-885cef56ddc3 / 01a231b4-188f-76f2-a109-c8dc66856988 | 13:03:36.159–13:03:47.330Z; the prompt carried the UPPER_ENDPOINT_REJECTED finding and its explanation; actual source edit changed the upper-bound comparison to inclusive. |
| [0,1] | verify | fd5de4bb4374288c95f7b5b9ed875700f4386f4c2c242369152d39fd7e2d31bd | 01a231b9-c6ad-70e0-bcf7-2085daf0ea49 / 01a231b9-ca2a-7612-802c-c4457c5a478b | 13:09:49.309–13:10:00.561Z; command activity 13:09:55.596–13:09:56.993Z ran python -m unittest discover -s tests -v in the dedicated fixture cwd, exit 0; five passed. |
| [0,1] | review | b278e9f6cf4d73496748af1b19b7f3172b8de9e43da8d096d92d4844d820c3dc | 01a231be-c1d7-7282-a93c-a3fee4d507a2 / 01a231be-c7ab-7933-a9c5-dc9be611b545 | 13:15:16.341–13:15:24.520Z; command activity 13:15:20.662–13:15:21.716Z exited 0; final JSON verdict OK, findings=[]. The exact command string is absent from the persisted safe activity record. |

Attempt one machine verdict was NG, review verdict was NG, and combined verdict was NG. The review finding and machine nonzero test result were carried into attempt two; the repair prompt included the actual finding code and text (the literal field label previous_findings was not present). Attempt two machine verdict was OK, review verdict was OK, and combined verdict was OK. The six invocation IDs and six turn IDs above are distinct, with vectors [0,0] three times and [0,1] three times.

The final review command string was not recorded. Its command activity and exit 0 were observed, and the independent post-run diff check below confirmed the resulting source-only change. This is a limit on reconstructing the review action, not a claim that its command string was independently verified.

## Independent fixture verification

Dedicated fixture: D:\weito\Documents\src\d5-i6-bounds-5d4e5ef0570f4184afa8ae11a2b57587.

| Check | Result |
| --- | --- |
| Baseline HEAD | e5a059e71157bddb3476dd7b0d5db93ad795565f |
| Test SHA-256 before and after the run | D53F83155F3B179FB31A48D9B2140208A5431CAC00F0D25C3AC821986BA25F45, unchanged |
| Baseline behavior | Five tests: three passed, lower and upper boundary tests failed |
| Independent final test | PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v; exit 0, five passed |
| git diff --check | Exit 0 |
| git diff -- src/bounds.py tests/test_bounds.py | Source-only change: both boundary comparisons became inclusive; tests/test_bounds.py unchanged |
| Fixture HEAD after the run | Still e5a059e71157bddb3476dd7b0d5db93ad795565f |
| Fixture status after the run | master; only src/bounds.py modified |

The independent result verifies the final fixture state and unchanged test file. The operational Agent activity separately establishes the two per-attempt test exits and review outputs.

## Earlier failed runs and smoke evidence

These records remain failures or diagnostic evidence and are not folded into the accepted run.

| Record | Observed outcome |
| --- | --- |
| Initial I6 run: workflow 0aeb181c-a689-47ad-a69d-db73256046df, run run-ff0ed644c50444e59b87a840965de3ae, request f29c17f6-26c2-41c3-ba20-0b8372eb1733 | DBOS SUCCESS, 107 operations, but business status UNKNOWN; three Agent invocations. Verifier returned executed=false, exit_code=null, empty evidence_ref, violating its response contract. Independent fixture check was 4 pass / 1 fail. Not accepted. |
| Verifier smoke: workflow dbfbc040-d734-4e6d-8afb-cc34b92072be, run run-cfbe6ab2067b42fabc4417dd7fb42cef, invocation afa23e9da2c5de72fbee325f4465d93181b86bbfdcc2d78c86e2a84c402a7cd4 | DBOS ERROR, output_contract_violation; the actual unittest command exited 1, but the Agent response omitted three required keys. Not accepted. |

## Separate issues and remaining scope

- **#221 readiness/reconciliation:** the accepted run's start request returned HTTP 409 workflow_needs_reconciliation during readiness wait. The same request later had a completed worker and DBOS SUCCESS. The cause and general projection behavior remain unresolved; see [#221](https://github.com/weito-crowry/CodexBridge/issues/221).
- **#232 performance:** this is separate from functional acceptance and remains open. The same-run interim snapshot at 13:07:53Z was DBOS PENDING with 124 operations and 0 errors. It recorded a 12.871 s overall operation median, p90 28.022 s, max 48.427 s, and 1,832.719 s sum. The 92 ows7c1_ operations accounted for 1,762.473 s of that recorded duration sum (median 19.697 s, p90 29.946 s, max 48.427 s); 22 agent_i3_ operations had median 0.689 s, p90 2.318 s, max 3.505 s; ten DBOS.sleep operations were about 5.002 s each. There were 20 inter-operation gaps of at least one second, with a maximum of 104.890 s. Review completion to the second repair turn start was 20m57.950s. These are recorded wall-time intervals, not CPU time or exclusive end-to-end runtime; hashed operation names do not identify every action. The final run later reached 200 operations. See the existing [#232 measurement comment](https://github.com/weito-crowry/CodexBridge/issues/232#issuecomment-7312449182). Prioritize #232 measurement and improvement before D6.
- **#206:** the independent D2-I6-A strict Agent worker issue remains separate; this I6 run does not close or reproduce it. See [#206](https://github.com/weito-crowry/CodexBridge/issues/206).
- **D5-I5 integration check:** the long standard-DBOS pytest run took 1:49:34 and failed its final diff-file-name assertion. The assertion was corrected and the bounded set of nine tests passed, but the long DBOS path was not rerun. The full pytest suite was not run. This limitation remains recorded in [D5-I5 evidence](D5-I5-recipe-evidence.md).
- **Not covered:** final authenticated Workflow GET, direct confirmation of a serialized termination field, crash/restart/recovery, other loop branches or recipes, readiness/reconciliation remediation, performance acceptance, general production rollout, and the full D5 formal design.

## Closeout checks

This is a documentation-only closeout; product tests were not run because no product code changed. Local Markdown links in the four changed documents were checked, and git diff --check passed.

## Reproducible execution-copy verifier prompt

This is the complete replacement value for the single verifier prompt field identified above. It is the execution-copy prompt; the repository recipe retains its original prompt.

~~~text
Verify the repaired fixture by invoking the actual command-execution tool in this Agent turn exactly once.

Use the specified working directory exactly as the cwd and run only the exact command below. Capture the actual exit code returned by that tool. A nonzero exit code, including exit code 1 when an attempt intentionally leaves one boundary failing, is a valid executed verification result. Do not mark a command as unexecuted merely because it failed.

Do not change source or test files. Do not use the network, access secrets, or start/delegate to another Agent. Do not claim execution without a real command-tool activity and returned result from this turn.

Return exactly one JSON object with all eight required keys: version, executed, command_id, command, exit_code, summary, evidence_ref, and unverifiable_reason. Include every key on both the executed and unexecuted branches. Do not delete a key, omit a nullable key, add another key, or return Markdown.

Executed response template (replace every placeholder with this input's exact value or this turn's observed result; exit_code must be the actual integer, including a nonzero value):
{"version":1,"executed":true,"command_id":"{{command_id}}","command":"{{command}}","exit_code":<actual integer exit code>,"summary":"<concise actual result>","evidence_ref":"<non-empty reference to this turn's real command tool activity/result>","unverifiable_reason":null}

Unexecuted response template (use only if the exact command did not actually run; state the precise reason, do not fabricate a result):
{"version":1,"executed":false,"command_id":"{{command_id}}","command":"{{command}}","exit_code":null,"summary":"<actual reason the command was not run>","evidence_ref":"not-executed: <specific actual reason>","unverifiable_reason":"<same precise actual reason>"}

Before sending the JSON, check that it has exactly these eight keys, correct JSON types, the exact bound command_id and command, the actual integer exit code if executed or null if not executed, a non-empty evidence_ref, and an explicit null or truthful reason for unverifiable_reason. Point evidence_ref to the actual command activity/result from this turn, never an invented reference.

Repair request: {{repair_request}}

Repair design: {{repair_design}}

Acceptance criteria JSON: {{acceptance_criteria_json}}

Fixture JSON: {{fixture_json}}

Operator workspace identifier (operator compares this to the chosen workspace; Runtime does not verify that identifier): {{operator_workspace_id}}

Allowed changed files JSON: {{allowed_changed_files_json}}

Command ID: {{command_id}}

Exact command: {{command}}


Operation: verification

Issue ID: {{issue_id}}

Attempt number: {{attempt_number}}

~~~
