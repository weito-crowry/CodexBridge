from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2 as httpx
import pytest
import yaml

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.manager import WorkflowWorkerManager, WorkflowWorkerStatus
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.strict_definition_repository import StrictWorkflowDefinitionRepository
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore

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
_CONTROL_TOKEN = "d6-i6-agent-read-api-test-token"
_AGENT_ROUTE = "/ui-api/control/workflows/{workflow_id}/agent-invocations"


class _ReadyBridge:
    app_server_ready = True
    app_server_os_pid = 12345


def _api_config(tmp_path: Path) -> BridgeConfig:
    config = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),),
        environ={},
        config_data={},
    )
    return replace(
        config,
        ui_port=18001,
        control_token=_CONTROL_TOKEN,
        workflow_strict_runtime_enabled=True,
        workflow_strict_agent_enabled=True,
        workflow_strict_child_workflows_enabled=True,
    )


def _authorized_headers() -> dict[str, str]:
    return {"authorization": f"Bearer {_CONTROL_TOKEN}"}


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


def _run_recipe(
    tmp_path: Path,
    *,
    review_skip: bool,
    review_invalid: bool = False,
) -> tuple[Any, Path, str, Path]:
    assert not (review_skip and review_invalid)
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
    worker_mode = (
        "start-agent-recipe-review-skip"
        if review_skip
        else "start-agent-recipe-invalid-review"
        if review_invalid
        else "start-agent-recipe"
    )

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
    elif review_invalid:
        assert result_value == {
            "accepted": False,
            "attempts": 2,
            "repair_verdicts": ["NG", "OK"],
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
        if review_invalid:
            assert agent_result["status"] == "FAILED"
            assert agent_result["error"]["code"] == "output_invalid"
            assert agent_result["data"] is None
        else:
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


def test_saved_i6_review_schema_declares_structured_finding_strings() -> None:
    root = yaml.safe_load((RECIPE_DIRECTORY / "root.yaml").read_text(encoding="utf-8"))
    task = next(item["review-result"] for item in root["do"] if "review-result" in item)
    prompt = task["with"]["prompt"]
    schema = task["with"]["response"]["schema"]
    finding_schema = schema["properties"]["findings"]["items"]

    assert finding_schema == {
        "type": "object",
        "properties": {
            "check": {"type": "string"},
            "result": {"type": "string"},
            "evidence": {"type": "string"},
        },
        "required": ["check", "result", "evidence"],
        "additionalProperties": False,
    }
    assert all(value in prompt for value in ("check", "result", "evidence"))
    assert "exactly three string fields" in prompt
    assert '"findings":[{"check":"independent tests"' in prompt
    assert '"result":"all tests passed"' in prompt
    assert '"evidence":"5 tests passed and the test hash is unchanged"' in prompt


def test_saved_i6_structured_review_invalid_finding_type_stays_unknown(
    tmp_path: Path,
) -> None:
    result, _root, _run_id, _bootstrap_path = _run_recipe(
        tmp_path,
        review_skip=False,
        review_invalid=True,
    )

    assert result == {
        "accepted": False,
        "attempts": 2,
        "repair_verdicts": ["NG", "OK"],
        "review_verdict": "UNKNOWN",
    }


@pytest.mark.asyncio
async def test_saved_d6_agent_api_reads_root_and_child_ledgers_readonly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import process_identity
    from codex_bridge.workflows import service as service_module
    from codex_bridge.workflows.contracts import canonical_json
    from codex_bridge.workflows.git_worktree import WorktreeClaimStore
    from codex_bridge.workflows.worker import _d6_terminal_envelope, _write_d6_terminal
    from codex_bridge.workflows.worker_entry import _write_status

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    StrictWorkflowRequestStore(state_root).initialize_new_database(schema_version=2)
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    repository = StrictWorkflowDefinitionRepository(state_root, store=definitions)
    child_source = (RECIPE_DIRECTORY / "repair-child.yaml").read_text(encoding="utf-8")
    child = repository.create(
        mutation_request_id="d6-i6-api-child-create-01",
        source_yaml=child_source,
        max_live_codex_jobs=1,
        contract=_recipe_contracts()["child"],
    )
    root_definition, _child_definition, _unused = _recipe_definitions(
        str(uuid4()), child.definition_id, str(uuid4())
    )
    root_source = yaml.safe_dump(root_definition, sort_keys=False, allow_unicode=True)
    root = repository.create_d6(
        mutation_request_id="d6-i6-api-root-create-01",
        source_yaml=root_source,
        max_live_codex_jobs=1,
        contract=_recipe_contracts()["root"],
    )
    manager = WorkflowWorkerManager(
        state_root=state_root,
        allowed_roots=(str(tmp_path),),
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=True,
    )
    service = WorkflowService(
        manager,
        codex_bridge_port=18001,
        enable_isolated_strict_runtime=True,
        enable_strict_agent=True,
        enable_strict_child_workflows=True,
    )
    reserved = service._reserve_d6_root(
        definition_id=root.definition_id,
        revision=1,
        client_request_id="d6-i6-api-agent-request-01",
        input_data=json.loads((RECIPE_DIRECTORY / "input.example.json").read_text()),
        workspace_root=str(workspace.resolve()),
    )
    run_directory = reserved.run_directory
    bootstrap_path = tmp_path / "agent-api-bootstrap.json"
    bootstrap_path.write_text(
        canonical_json(
            {
                "manifest_json": canonical_json(reserved.context.manifest.to_dict()),
                "anchor_json": canonical_json(asdict(reserved.context.root_anchor)),
                "agent_authority_json": (run_directory / "agent-authority.json").read_text(
                    encoding="utf-8"
                ),
            }
        ),
        encoding="utf-8",
    )
    fake_state = str(tmp_path / "fake-agent-state.sqlite")
    worker_result = native._run_worker(
        str(run_directory),
        str(bootstrap_path),
        "start-agent-recipe",
        agent_state_path=fake_state,
    )
    assert worker_result.returncode == 0, worker_result.stdout + worker_result.stderr
    result_line = next(
        line for line in worker_result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    root_result = json.loads(result_line.partition("=")[2])
    assert root_result == {
        "accepted": True,
        "attempts": 2,
        "repair_verdicts": ["NG", "OK"],
        "review_verdict": "OK",
    }
    _write_d6_terminal(
        run_directory,
        _d6_terminal_envelope(
            reserved,
            status="succeeded",
            reason_code=None,
            result=root_result,
        ),
    )
    _write_status(run_directory, state="completed", exit_code=0, error_code=None)
    worker_status = WorkflowWorkerStatus(
        run_id=reserved.reservation.run_id,
        state="completed",
        pid=4321,
        returncode=0,
        workflow_id=reserved.reservation.workflow_id,
    )
    (run_directory / "start-worker.json").write_text(
        canonical_json(
            {
                "mode": "start",
                "pid": 1234,
                "parent_pid": worker_status.pid,
                "run_dir": str(run_directory),
                "workflow_id": reserved.reservation.workflow_id,
                "creation_time_100ns": 123456789,
                "image_path": sys.executable,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(process_identity, "get_process_identity", lambda _pid: None)

    claim_store = WorktreeClaimStore(state_root)
    claim_store.claim(
        run_id=reserved.reservation.run_id,
        workflow_id=reserved.reservation.workflow_id,
        repository_common_dir=str(tmp_path / "saved-agent-repository" / ".git"),
        worktree_path=str(tmp_path / "saved-agent-worktree"),
        branch_ref="refs/heads/topic/saved-agent-terminal-release",
        base_ref="refs/remotes/origin/main",
        base_oid="1" * 40,
        request_digest=reserved.reservation.request_digest,
    )
    claim_store.mark_prepared(
        run_id=reserved.reservation.run_id,
        workflow_id=reserved.reservation.workflow_id,
        request_digest=reserved.reservation.request_digest,
        head_oid="1" * 40,
    )
    request_row = service_module._find_request_base(
        state_root,
        "d6-i6-api-agent-request-01",
    )
    assert request_row is not None
    terminal = service_module._inspect_run(
        state_root,
        request_row,
        allowed_roots=(str(tmp_path),),
        worker_status=worker_status,
        include_execution_evidence=True,
    )
    assert terminal.status == "succeeded"
    assert terminal._execution_occupied is False
    assert terminal._terminal_evidence_verified is True
    assert claim_store.find_run(reserved.reservation.run_id) is None

    claim_store.claim(
        run_id=reserved.reservation.run_id,
        workflow_id=reserved.reservation.workflow_id,
        repository_common_dir=str(tmp_path / "saved-agent-repository" / ".git"),
        worktree_path=str(tmp_path / "saved-agent-worktree"),
        branch_ref="refs/heads/topic/saved-agent-terminal-release",
        base_ref="refs/remotes/origin/main",
        base_oid="1" * 40,
        request_digest=reserved.reservation.request_digest,
    )
    claim_store.mark_unknown(
        run_id=reserved.reservation.run_id,
        workflow_id=reserved.reservation.workflow_id,
        request_digest=reserved.reservation.request_digest,
    )
    unknown = service_module._inspect_run(
        state_root,
        request_row,
        allowed_roots=(str(tmp_path),),
        worker_status=worker_status,
        include_execution_evidence=True,
    )
    retained_claim = claim_store.find_run(reserved.reservation.run_id)
    assert unknown._terminal_evidence_verified is True
    assert retained_claim is not None and retained_claim.state == "unknown"

    app = create_ui_app(
        _ReadyBridge(),
        ActivityStore(),
        _api_config(tmp_path),
        workflow_service=service,
        workflow_definitions=repository,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 2345))
    root_rows = native._read_dbos_rows(run_directory / "dbos.sqlite")
    child_bindings = native._read_child_bindings(run_directory / "child-invocations.sqlite")
    assert len(root_rows) == 3 and all(row[1] == "SUCCESS" for row in root_rows)
    assert len(child_bindings) == 2
    agent_databases = [run_directory / "agent_invocations.sqlite"] + [
        run_directory / "children" / item["child_execution_id"] / "agent_invocations.sqlite"
        for item in child_bindings
    ]
    assert all(path.is_file() for path in agent_databases)
    stable_paths = [
        state_root / "requests.sqlite",
        run_directory / "manifest.json",
        run_directory / "child-invocations.sqlite",
        run_directory / "dbos.sqlite",
        run_directory / "variables.sqlite",
        run_directory / "d6-terminal.json",
        run_directory / "worker-entry-status.json",
        *agent_databases,
    ]
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in stable_paths}
    prefix = _AGENT_ROUTE.format(workflow_id=reserved.context.manifest.workflow_id)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://localhost",
        ) as client:
            denied = await client.get(prefix)
            assert denied.status_code in {401, 403}

            first_two = await client.get(f"{prefix}?limit=2", headers=_authorized_headers())
            assert first_two.status_code == 200, first_two.text
            assert len(first_two.json()["invocations"]) == 2
            cursor = first_two.json()["next_cursor"]
            assert type(cursor) is str and cursor
            last = await client.get(
                f"{prefix}?limit=2&cursor={cursor}",
                headers=_authorized_headers(),
            )
            assert last.status_code == 200, last.text
            assert len(last.json()["invocations"]) == 1
            all_records = first_two.json()["invocations"] + last.json()["invocations"]
            assert len({record["invocation_id"] for record in all_records}) == 3
            assert [
                (record["created_ms"], record["invocation_id"]) for record in all_records
            ] == sorted((record["created_ms"], record["invocation_id"]) for record in all_records)

            single = await client.get(f"{prefix}?limit=1", headers=_authorized_headers())
            assert single.status_code == 200, single.text
            assert len(single.json()["invocations"]) == 1
            assert single.json()["next_cursor"] is not None
            single_pages = [single.json()["invocations"][0]]
            single_cursor = single.json()["next_cursor"]
            while single_cursor is not None and len(single_pages) < len(all_records):
                page = await client.get(
                    f"{prefix}?limit=1&cursor={single_cursor}",
                    headers=_authorized_headers(),
                )
                assert page.status_code == 200, page.text
                assert len(page.json()["invocations"]) == 1
                single_pages.extend(page.json()["invocations"])
                single_cursor = page.json()["next_cursor"]
            assert [item["invocation_id"] for item in single_pages] == [
                item["invocation_id"] for item in all_records
            ]
            for record in all_records:
                detail = await client.get(
                    f"{prefix}/{record['invocation_id']}",
                    headers=_authorized_headers(),
                )
                assert detail.status_code == 200, detail.text
                assert detail.json()["invocation_id"] == record["invocation_id"]
                assert "result_digest" in detail.json()
                assert "Independently review the isolated repair fixture" not in detail.text
                assert "Fake request for" not in detail.text

            missing_detail = await client.get(f"{prefix}/{'a' * 64}", headers=_authorized_headers())
            missing_workflow = await client.get(
                _AGENT_ROUTE.format(workflow_id=str(uuid4())),
                headers=_authorized_headers(),
            )
            assert missing_detail.status_code == 404
            assert missing_workflow.status_code == 404

        after = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in stable_paths}
        assert before == after

        damaged_path = agent_databases[1]
        original_bytes = damaged_path.read_bytes()
        try:
            damaged_path.write_bytes(b"not a database")
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://localhost",
            ) as client:
                damaged = await client.get(prefix, headers=_authorized_headers())
            assert damaged.status_code == 409, damaged.text
            assert damaged.json()["error"] == "workflow_needs_reconciliation"
        finally:
            damaged_path.write_bytes(original_bytes)
    finally:
        await manager.shutdown()
