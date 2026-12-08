from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import yaml

from codex_bridge.workflows.contracts import canonical_json
from codex_bridge.workflows.d6_agent_runtime import list_d6_owned_agent_handles_v1
from codex_bridge.workflows.d6_tree_projection import (
    D6RootWorkerObservationV1,
    project_d6_tree_status,
)

_D6_TEST_SUPPORT_NAME = "test_workflow_d6_i3a_native_child_execution"
_D6_TEST_SUPPORT_PATH = Path(__file__).with_name(f"{_D6_TEST_SUPPORT_NAME}.py")
_d6_test_support = sys.modules.get(_D6_TEST_SUPPORT_NAME)
if _d6_test_support is None:
    _support_spec = spec_from_file_location(_D6_TEST_SUPPORT_NAME, _D6_TEST_SUPPORT_PATH)
    if _support_spec is None or _support_spec.loader is None:
        raise RuntimeError("D6 native test support could not be loaded")
    _d6_test_support = module_from_spec(_support_spec)
    sys.modules[_D6_TEST_SUPPORT_NAME] = _d6_test_support
    _support_spec.loader.exec_module(_d6_test_support)

_definition = _d6_test_support._definition
_make_fixture = _d6_test_support._make_fixture
_read_child_bindings = _d6_test_support._read_child_bindings
_read_dbos_rows = _d6_test_support._read_dbos_rows
_read_receipts = _d6_test_support._read_receipts
_reopen_snapshot_and_ledger = _d6_test_support._reopen_snapshot_and_ledger
_run_worker = _d6_test_support._run_worker

_D7_I2_RECIPE = (
    Path(__file__).resolve().parents[1]
    / "docs/workflow-design/phases/d7-i2-multi-issue-agent-recipe"
)


def _d7_i2_definitions(
    root_id: str,
    child_id: str,
    _grandchild_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    root = yaml.safe_load((_D7_I2_RECIPE / "root.yaml").read_text(encoding="utf-8"))
    child = yaml.safe_load((_D7_I2_RECIPE / "child.yaml").read_text(encoding="utf-8"))

    def pin_child(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: pin_child(item) for key, item in value.items()}
        if isinstance(value, list):
            return [pin_child(item) for item in value]
        if isinstance(value, str):
            return value.replace("__D7_CHILD_DEFINITION_ID__", child_id)
        return value

    root = pin_child(root)
    root["document"]["name"] = f"d7-i2-native-root-{root_id[:8]}"
    child["document"]["name"] = f"d7-i2-native-child-{child_id[:8]}"
    grandchild = _definition("d7-i2-unused-grandchild", [{"result": {"set": {"accepted": True}}}])
    return root, child, grandchild


def _d7_i2_native_case(
    tmp_path: Path,
    *,
    mode: str,
    input_name: str,
) -> tuple[Path, Path, str, subprocess.CompletedProcess[str]]:
    root_input = json.loads((_D7_I2_RECIPE / input_name).read_text(encoding="utf-8"))
    contracts = {
        "root": json.loads((_D7_I2_RECIPE / "root-contract.json").read_text(encoding="utf-8")),
        "child": json.loads((_D7_I2_RECIPE / "child-contract.json").read_text(encoding="utf-8")),
    }
    run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / mode,
        definition_factory=_d7_i2_definitions,
        contract_overrides=contracts,
        root_input_override=root_input,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    manifest = json.loads(bootstrap["manifest_json"])
    bootstrap["agent_authority_json"] = canonical_json(
        {
            "version": 1,
            "root_run_id": manifest["run_id"],
            "root_workflow_id": manifest["workflow_id"],
            "root_request_digest": manifest["request_digest"],
            "graph_sha256": manifest["graph_sha256"],
            "workspace_root": manifest["workspace_root"],
            "allowed_roots": [manifest["workspace_root"]],
            "port": 18000,
        }
    )
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    fake_state_path = str(root / "fake-agent-state.sqlite")
    result = _run_worker(
        root_text,
        str(bootstrap_path),
        mode,
        agent_state_path=fake_state_path,
        timeout_seconds=240,
    )
    return root, bootstrap_path, fake_state_path, result


def _d7_prompt_field(prompt: str, name: str) -> str:
    prefix = f"{name}: "
    return next(line[len(prefix) :] for line in prompt.splitlines() if line.startswith(prefix))


def test_d7_i2_native_agent_child_composition_and_findings_scope(tmp_path: Path) -> None:
    root, bootstrap_path, fake_state_path, process = _d7_i2_native_case(
        tmp_path,
        mode="start-agent-d7-i2",
        input_name="input-all-accepted.example.json",
    )
    assert process.returncode == 0, process.stdout + process.stderr
    result_line = next(
        line for line in process.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    output = json.loads(result_line.partition("=")[2])
    assert output["business_status"] == "ACCEPTED"
    assert (
        output["received_issue_count"],
        output["started_issue_count"],
        output["accepted_count"],
    ) == (
        2,
        2,
        2,
    )
    assert [item["issue_id"] for item in output["results"]] == ["issue-a", "issue-b"]
    assert [(item["attempt_count"], item["business_status"]) for item in output["results"]] == [
        (2, "ACCEPTED"),
        (1, "ACCEPTED"),
    ]
    assert [item["last_verdict"] for item in output["results"]] == ["OK", "OK"]
    assert all(
        item["command_evidence"]["evidence_ref"].startswith("fake-provider:verification:")
        for item in output["results"]
    )

    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatch_attempts").fetchone()[0] == 9
        assert connection.execute("SELECT count(*) FROM dispatches").fetchone()[0] == 9
        assert connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 9
        attempts = connection.execute(
            "SELECT client_request_id, count(*) FROM dispatch_attempts "
            "GROUP BY client_request_id ORDER BY client_request_id"
        ).fetchall()
        prompts = [
            row[0] for row in connection.execute("SELECT prompt FROM dispatches ORDER BY rowid")
        ]
    assert len(attempts) == 9 and all(count == 1 for _, count in attempts)
    dispatches = [
        (
            _d7_prompt_field(prompt, "Operation"),
            _d7_prompt_field(prompt, "Issue ID"),
            int(_d7_prompt_field(prompt, "Attempt number")),
            prompt,
        )
        for prompt in prompts
    ]
    assert [(role, issue, attempt) for role, issue, attempt, _ in dispatches] == [
        ("repair", "issue-a", 1),
        ("verification", "issue-a", 1),
        ("review", "issue-a", 1),
        ("repair", "issue-a", 2),
        ("verification", "issue-a", 2),
        ("review", "issue-a", 2),
        ("repair", "issue-b", 1),
        ("verification", "issue-b", 1),
        ("review", "issue-b", 1),
    ]
    assert "TEST_EXIT_NONZERO" in dispatches[3][3]
    assert "TEST_EXIT_NONZERO" not in dispatches[6][3]

    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 2
    receipts = _read_receipts(root / "child-invocations.sqlite")
    assert len(receipts) == 2
    receipt_results = [json.loads(row[2]) for row in receipts]
    assert {item["issue_id"] for item in receipt_results} == {"issue-a", "issue-b"}
    rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(rows) == 3 and {row[1] for row in rows} == {"SUCCESS"}
    for binding, expected_calls in zip(bindings, (6, 3), strict=True):
        with sqlite3.connect(
            root / "children" / binding["child_execution_id"] / "agent_invocations.sqlite"
        ) as connection:
            records = connection.execute(
                "SELECT dispatch_state FROM invocations ORDER BY invocation_id"
            ).fetchall()
        assert len(records) == expected_calls
        assert all(state == "ACCEPTED" for (state,) in records)

    snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
    authority_json = json.loads(bootstrap_path.read_text(encoding="utf-8"))["agent_authority_json"]
    projection = project_d6_tree_status(
        snapshot,
        child_ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
    )
    assert projection.status == "succeeded"
    assert projection.result == output
    assert len(list_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)) == 9


def test_d7_i2_native_unknown_stops_repair_and_later_issue(tmp_path: Path) -> None:
    root, _bootstrap_path, fake_state_path, process = _d7_i2_native_case(
        tmp_path,
        mode="start-agent-d7-i2-unknown",
        input_name="input-unknown-stop.example.json",
    )
    assert process.returncode == 0, process.stdout + process.stderr
    result_line = next(
        line for line in process.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    output = json.loads(result_line.partition("=")[2])
    assert (output["business_status"], output["termination"], output["not_started_count"]) == (
        "UNKNOWN",
        "stopped_on_unknown",
        1,
    )
    assert [
        (item["issue_id"], item["business_status"], item["attempt_count"])
        for item in output["results"]
    ] == [("issue-a", "UNKNOWN", 1), ("issue-b", "NOT_STARTED", 0)]
    with sqlite3.connect(fake_state_path) as connection:
        prompts = [
            row[0] for row in connection.execute("SELECT prompt FROM dispatches ORDER BY rowid")
        ]
        dispatch_count = connection.execute("SELECT count(*) FROM dispatches").fetchone()[0]
    dispatches = [
        (
            _d7_prompt_field(prompt, "Operation"),
            _d7_prompt_field(prompt, "Issue ID"),
            int(_d7_prompt_field(prompt, "Attempt number")),
        )
        for prompt in prompts
    ]
    assert dispatches == [
        ("repair", "issue-a", 1),
        ("verification", "issue-a", 1),
        ("review", "issue-a", 1),
    ]
    assert dispatch_count == 3
    assert len(_read_child_bindings(root / "child-invocations.sqlite")) == 1
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 1
    rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(rows) == 2 and {row[1] for row in rows} == {"SUCCESS"}
