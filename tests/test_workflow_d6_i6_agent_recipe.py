from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

_NATIVE_HELPER_NAME = "d6_i3a_native_child_test_helpers"
_NATIVE_HELPER_SPEC = importlib.util.spec_from_file_location(
    _NATIVE_HELPER_NAME,
    Path(__file__).with_name("test_workflow_d6_i3a_native_child_execution.py"),
)
if _NATIVE_HELPER_SPEC is None or _NATIVE_HELPER_SPEC.loader is None:
    raise RuntimeError("D6 native test helper could not be loaded")
native = importlib.util.module_from_spec(_NATIVE_HELPER_SPEC)
sys.modules[_NATIVE_HELPER_NAME] = native
_NATIVE_HELPER_SPEC.loader.exec_module(native)


RECIPE_DIRECTORY = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "workflow-design"
    / "phases"
    / "d6-i6-acceptance-recipe"
    / "agent"
)


def _replace_child_id(value: Any, child_id: str) -> Any:
    if type(value) is dict:
        return {
            key: child_id
            if key == "definition_id" and item == "__CHILD_DEFINITION_ID__"
            else _replace_child_id(item, child_id)
            for key, item in value.items()
        }
    if type(value) is list:
        return [_replace_child_id(item, child_id) for item in value]
    return value


def _recipe_definitions(
    _root_id: str, child_id: str, _grandchild_id: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    root_definition = yaml.safe_load((RECIPE_DIRECTORY / "root.yaml").read_text(encoding="utf-8"))
    child_definition = yaml.safe_load(
        (RECIPE_DIRECTORY / "repair-child.yaml").read_text(encoding="utf-8")
    )
    root_definition = _replace_child_id(root_definition, child_id)
    unused_leaf = native._definition(
        "i6-unused-leaf",
        [
            {
                "unused-result": {
                    "set": {
                        "accepted": True,
                        "item": "unused",
                        "optional": "default",
                    }
                }
            }
        ],
    )
    return root_definition, child_definition, unused_leaf


def _recipe_contracts() -> dict[str, dict[str, Any]]:
    return {
        "root": json.loads((RECIPE_DIRECTORY / "root-contract.json").read_text(encoding="utf-8")),
        "child": json.loads(
            (RECIPE_DIRECTORY / "repair-child-contract.json").read_text(encoding="utf-8")
        ),
    }


def _run_recipe(tmp_path: Path, *, review_skip: bool) -> tuple[Any, Path, str, Path]:
    root_input = json.loads((RECIPE_DIRECTORY / "input.example.json").read_text(encoding="utf-8"))
    run_id, root_workflow_id, root_text, bootstrap_text, _ = native._make_fixture(
        tmp_path / "run",
        definition_factory=_recipe_definitions,
        contract_overrides=_recipe_contracts(),
        root_input_override=root_input,
    )
    root_directory = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    authority_json = native._write_d6_agent_authority(bootstrap_path)
    fake_state_path = str(root_directory / "fake-agent-state.sqlite")
    worker_mode = "start-agent-recipe-review-skip" if review_skip else "start-agent-recipe"

    result = native._run_worker(
        root_text,
        bootstrap_text,
        worker_mode,
        agent_state_path=fake_state_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    result_line = next(
        line for line in result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    result_value = json.loads(result_line.partition("=")[2])
    dbos_rows = native._read_dbos_rows(root_directory / "dbos.sqlite")
    assert len(dbos_rows) == 3
    assert {row[1] for row in dbos_rows} == {"SUCCESS"}
    assert next(row for row in dbos_rows if row[0] == root_workflow_id)[2] is None
    bindings = native._read_child_bindings(root_directory / "child-invocations.sqlite")
    assert len(bindings) == 2
    root_children = [item for item in bindings if item["parent_execution_id"] == run_id]
    assert len(root_children) == 2
    with sqlite3.connect(root_directory / "dbos.sqlite") as connection:
        native_links = connection.execute(
            "SELECT function_name, child_workflow_id FROM operation_outputs "
            "WHERE child_workflow_id IS NOT NULL ORDER BY function_id"
        ).fetchall()
    assert Counter(name for name, _child_id in native_links) == Counter(
        {"d6.native.child.v1": 2, "DBOS.getResult": 2}
    )
    assert Counter(child_id for _name, child_id in native_links) == Counter(
        {binding["child_workflow_id"]: 2 for binding in root_children}
    )
    with sqlite3.connect(root_directory / "child-invocations.sqlite") as connection:
        receipt_rows = connection.execute(
            "SELECT result_json, result_sha256 FROM child_receipts ORDER BY created_at"
        ).fetchall()
    assert len(receipt_rows) == 2
    receipt_results = [json.loads(result_json) for result_json, _ in receipt_rows]
    assert all(
        type(value.get("summary")) is str and value.get("changed_files") == ["src/bounds.py"]
        for value in receipt_results
    )
    assert {(value["attempt"], value["verdict"]) for value in receipt_results} == (
        {(1, "NG"), (2, "NG")} if review_skip else {(1, "NG"), (2, "OK")}
    )
    assert all(
        native.sha256_json(json.loads(result_json)) == result_sha256
        for result_json, result_sha256 in receipt_rows
    )
    with sqlite3.connect(fake_state_path) as connection:
        dispatch_count = connection.execute("SELECT count(*) FROM dispatches").fetchone()[0]
        observation_count = connection.execute("SELECT count(*) FROM observations").fetchone()[0]
        dispatch_ids = [
            row[0]
            for row in connection.execute("SELECT client_request_id FROM dispatches ORDER BY rowid")
        ]
    expected_dispatches = 2 if review_skip else 3
    assert dispatch_count == observation_count == expected_dispatches
    assert len(set(dispatch_ids)) == expected_dispatches
    if review_skip:
        assert result_value == {
            "accepted": False,
            "attempts": 2,
            "repair_verdicts": ["NG", "NG"],
            "review_verdict": "UNKNOWN",
        }
    else:
        assert result_value == {
            "accepted": True,
            "attempts": 2,
            "repair_verdicts": ["NG", "OK"],
            "review_verdict": "OK",
        }
    snapshot, ledger = native._reopen_snapshot_and_ledger(root_directory, bootstrap_path)
    projection = native.project_d6_tree_status(
        snapshot,
        ledger,
        root_directory / "dbos.sqlite",
        native.D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
    )
    assert projection.status == "succeeded"
    assert projection.result == result_value
    owners = native.list_d6_owned_agent_handles_v1(snapshot, ledger, authority_json)
    assert len(owners) == expected_dispatches
    expected_owner_ids = {item["child_execution_id"] for item in root_children}
    if not review_skip:
        expected_owner_ids.add(run_id)
    assert Counter(item.execution_id for item in owners) == Counter(
        {execution_id: 1 for execution_id in expected_owner_ids}
    )
    with sqlite3.connect(root_directory / "agent_invocations.sqlite") as connection:
        root_agent_rows = connection.execute(
            "SELECT dispatch_state, result_json FROM invocations"
        ).fetchall()
    assert len(root_agent_rows) == (0 if review_skip else 1)
    if root_agent_rows:
        state, raw_result = root_agent_rows[0]
        agent_result = json.loads(raw_result)
        assert state == "ACCEPTED"
        assert agent_result["status"] == "SUCCEEDED"
        assert agent_result["data"]["verdict"] == "OK"
    for binding in root_children:
        agent_database = (
            root_directory / "children" / binding["child_execution_id"] / "agent_invocations.sqlite"
        )
        with sqlite3.connect(agent_database) as connection:
            child_agent_rows = connection.execute(
                "SELECT dispatch_state, result_json FROM invocations"
            ).fetchall()
        assert len(child_agent_rows) == 1
        state, raw_result = child_agent_rows[0]
        agent_result = json.loads(raw_result)
        assert state == "ACCEPTED"
        assert agent_result["status"] == "SUCCEEDED"
        assert type(agent_result["data"]["tests_passed"]) is bool
    return result_value, root_directory, run_id, bootstrap_path


def test_saved_i6_agent_recipe_runs_repair_ng_ok_then_independent_review(
    tmp_path: Path,
) -> None:
    result, _root, _run_id, _bootstrap_path = _run_recipe(tmp_path, review_skip=False)

    assert result == {
        "accepted": True,
        "attempts": 2,
        "repair_verdicts": ["NG", "OK"],
        "review_verdict": "OK",
    }


def test_saved_i6_agent_recipe_skips_review_and_reports_unknown(
    tmp_path: Path,
) -> None:
    result, _root, _run_id, _bootstrap_path = _run_recipe(tmp_path, review_skip=True)

    assert result == {
        "accepted": False,
        "attempts": 2,
        "repair_verdicts": ["NG", "NG"],
        "review_verdict": "UNKNOWN",
    }
