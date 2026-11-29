# D3-I2 Agent judgment and review recipe

This directory contains a saved strict Workflow example for a non-Issue data quality record. It
composes the existing D1 variable and contract runtime, D2 `codexbridge-agent` invoke, and the I1
Machine and Combined expressions. It adds no runtime node, adapter, database, flag, API, retry, or
fixed model selection.

## Files

| Purpose | File |
| --- | --- |
| Strict Workflow definition | [definition.yaml](definition.yaml) |
| D1 input, output, and variable contract | [contract.json](contract.json) |
| Non-Issue sample input | [input.example.json](input.example.json) |
| Isolated integration and replay tests | [test_workflow_d3_i2_agent_review.py](../../../../tests/test_workflow_d3_i2_agent_review.py) |

## Workflow sequence

1. Preserve the input snapshot in a typed D1 variable so the I1 Machine expression can run unchanged
   and the same input can be bound to the first Agent call.
2. Run the I1 Machine expression, then save its typed `machine_result` value.
3. Invoke a normal D2 Agent call with `wait: true`. The prompt specifies the exact JSON keys,
   verdict enum, finding keys, and JSON-only response requirement. The bound input uses
   `format: json`; the Workflow does not pin a model, so the provider default applies.
4. Keep the Agent `status` and `error_code` alongside a separate normalized `judgment`. Only
   `SUCCEEDED` with schema-valid data supplies a judgment. Every other status, including
   `FAILED/output_invalid`, maps to `UNKNOWN` while retaining the status and error code. Raw
   `final_text` remains governed by the existing D2 result contract and is not copied into these
   variables or the Workflow output.
5. Build a temporary `judgments` value from the separate Machine and Agent variables, then run the
   unchanged I1 Combined expression. The reference rule gives `NG` priority over `UNKNOWN`, returns
   `OK` when all values are `OK`, and returns `UNKNOWN` when there is no `NG` and at least one
   `UNKNOWN`.
6. Invoke a second, independent D2 review call. Its `format: json` bindings read Machine, Agent,
   status/error, and Combined values from D1 variables. The review status/error and normalized
   review judgment are saved separately from the earlier values.

The definition keeps D3 formal design status at DRAFT. The expressions are explicit copies so this
recipe does not depend on runtime imports or subflows.

## Validation

Run the saved recipe tests on Windows with the repository environment:

```powershell
uv run --no-sync pytest -q tests/test_workflow_d3_i2_agent_review.py
```

The test loads the persisted YAML and JSON, validates and registers the strict revision, normalizes
input, and runs it under isolated DBOS with an injected fake provider. It covers Machine/Agent/
Combined/review output, valid JSON verdicts, invalid JSON and schema responses, non-`SUCCEEDED`
statuses, canonical JSON review bindings, and a DBOS rewind of the same execution. The replay case
uses the existing Agent executor fault-injection seam after a terminal result is saved; it does not
add a production fault hook or connect to a Bridge, real database, or real Agent.
